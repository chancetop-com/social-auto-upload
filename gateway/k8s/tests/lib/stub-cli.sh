#!/usr/bin/env bash
# ============================================================
# Offline Docker double and guards against az and kubectl for
# gateway/k8s/tests/pipeline.test.sh.
#
# Wrappers pass the tool name as the first argument. All calls are appended to
# $STUB_CALLS. State lives under $STUB_STATE. Never touches a real registry,
# cluster, or Docker daemon.
# ============================================================
set -u

tool="$1"
shift || true

: "${STUB_CALLS:?set STUB_CALLS}"
: "${STUB_STATE:?set STUB_STATE}"
mkdir -p "$STUB_STATE/images"

printf '%s %s\n' "$tool" "$*" >> "$STUB_CALLS"

sha256_hex() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum | awk '{print $1}'
  else
    echo "stub: need shasum or sha256sum" >&2
    exit 2
  fi
}

hash_str() {
  printf '%s' "$1" | sha256_hex
}

safe() {
  printf '%s' "$1" | tr '/:@ ' '_____'
}

image_dir() {
  printf '%s/images/%s' "$STUB_STATE" "$(safe "$1")"
}

find_image_dir() {
  local target="$1" dir
  if [[ "$target" == sha256:* ]]; then
    for dir in "$STUB_STATE"/images/*; do
      if [ -f "$dir/id" ] && [ "$(cat "$dir/id")" = "$target" ]; then
        printf '%s' "$dir"
        return 0
      fi
    done
    return 1
  fi
  dir="$(image_dir "$target")"
  if [ -f "$dir/id" ]; then
    printf '%s' "$dir"
    return 0
  fi
  return 1
}

save_image() {
  local tag="$1" id="$2" dir
  dir="$(image_dir "$tag")"
  mkdir -p "$dir"
  printf '%s\n' "$id" > "$dir/id"
  return 0
}

case "$tool" in
  docker)
    cmd="${1:-}"
    shift || true
    case "$cmd" in
      version)
        echo "linux/arm64"
        ;;
      build)
        [ "${DOCKER_BUILDKIT:-}" = 0 ] || { echo "expected classic builder" >&2; exit 1; }
        tag=""
        iid=""
        file=""
        context=""
        while [ $# -gt 0 ]; do
          case "$1" in
            --tag) tag="$2"; shift 2 ;;
            --iidfile) iid="$2"; shift 2 ;;
            --build-arg|--target|--label|--platform) shift 2 ;;
            --file) file="$2"; shift 2 ;;
            --no-cache|--pull) shift ;;
            -*)
              echo "stub docker: unknown build flag: $1" >&2
              exit 2
              ;;
            *)
              context="$1"
              shift
              ;;
          esac
        done
        [ -n "$tag" ] || { echo "stub docker: build needs --tag" >&2; exit 2; }
        [ -n "$context" ] || { echo "stub docker: build needs a context" >&2; exit 2; }
        [ -d "$context" ] || { echo "stub docker: context not found: $context" >&2; exit 2; }
        case "$file" in
          "") file="$context/Dockerfile" ;;
          /*) ;;
          *) file="$context/$file" ;;
        esac
        [ -f "$file" ] || { echo "stub docker: Dockerfile not found: $file" >&2; exit 2; }
        [ -f "$context/pyproject.toml" ] ||
          { echo "stub docker: context has no pyproject.toml: $context" >&2; exit 2; }
        id="sha256:$(hash_str "$tag")"
        save_image "$tag" "$id"
        [ -n "$iid" ] && printf '%s\n' "$id" > "$iid"
        echo "Successfully built $id"
        ;;
      image)
        sub="${1:-}"
        shift || true
        case "$sub" in
          inspect)
            format=""
            target=""
            while [ $# -gt 0 ]; do
              case "$1" in
                --format|-f) format="$2"; shift 2 ;;
                *) target="$1"; shift ;;
              esac
            done
            dir="$(find_image_dir "$target")" || {
              echo "Error: No such image: $target" >&2
              exit 1
            }
            case "$format" in
              '{{.Id}}') cat "$dir/id" ;;
              '{{.Architecture}}') echo "amd64" ;;
              '{{.Os}}') echo "linux" ;;
              *) cat "$dir/id" ;;
            esac
            ;;
          rm)
            for target in "$@"; do
              dir="$(find_image_dir "$target" 2>/dev/null)" && rm -rf "$dir"
            done
            ;;
          *)
            echo "stub docker: unsupported image subcommand: $sub" >&2
            exit 2
            ;;
        esac
        ;;
      tag)
        src="$1"
        dst="$2"
        srcdir="$(find_image_dir "$src")" || {
          echo "Error: No such image: $src" >&2
          exit 1
        }
        dstdir="$(image_dir "$dst")"
        mkdir -p "$dstdir"
        cp "$srcdir/id" "$dstdir/id"
        ;;
      *)
        echo "stub docker: unsupported command: $cmd" >&2
        exit 2
        ;;
    esac
    ;;

  *)
    echo "stub: unknown tool: $tool" >&2
    exit 2
    ;;
esac
