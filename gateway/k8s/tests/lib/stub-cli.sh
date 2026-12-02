#!/usr/bin/env bash
# ============================================================
# Stateful, offline stubs for docker, az and kubectl used by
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
mkdir -p "$STUB_STATE/images" "$STUB_STATE/acr"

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
  local tag="$1" id="$2" revision="${3:-}" worktree="${4:-}" dir
  dir="$(image_dir "$tag")"
  mkdir -p "$dir"
  printf '%s\n' "$id" > "$dir/id"
  if [ -n "$revision" ]; then printf '%s\n' "$revision" > "$dir/revision"; fi
  if [ -n "$worktree" ]; then printf '%s\n' "$worktree" > "$dir/worktree"; fi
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
        revision=""
        worktree=""
        file=""
        context=""
        while [ $# -gt 0 ]; do
          case "$1" in
            --tag) tag="$2"; shift 2 ;;
            --iidfile) iid="$2"; shift 2 ;;
            --build-arg|--target) shift 2 ;;
            --file) file="$2"; shift 2 ;;
            --label)
              case "$2" in
                org.opencontainers.image.revision=*) revision="${2#*=}" ;;
                io.publish-task-gateway.worktree=*) worktree="${2#*=}" ;;
              esac
              shift 2
              ;;
            --platform) shift 2 ;;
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
        save_image "$tag" "$id" "$revision" "$worktree"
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
              *'org.opencontainers.image.revision'*)
                if [ -f "$dir/revision" ]; then cat "$dir/revision"; else echo "<no value>"; fi
                ;;
              *'io.publish-task-gateway.worktree'*)
                if [ -f "$dir/worktree" ]; then cat "$dir/worktree"; else echo "<no value>"; fi
                ;;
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
        if [ -f "$srcdir/revision" ]; then cp "$srcdir/revision" "$dstdir/revision"; fi
        if [ -f "$srcdir/worktree" ]; then cp "$srcdir/worktree" "$dstdir/worktree"; fi
        ;;
      push)
        image="$1"
        tag="${image##*:}"
        printf '%s: digest: sha256:%s size: 100\n' "$tag" "$(hash_str "$image")"
        ;;
      buildx)
        sub="${1:-}"
        shift || true
        if [ "$sub" != "imagetools" ]; then
          echo "stub docker: unsupported buildx subcommand: $sub" >&2
          exit 2
        fi
        sub="${1:-}"
        shift || true
        if [ "$sub" != "create" ]; then
          echo "stub docker: unsupported imagetools subcommand: $sub" >&2
          exit 2
        fi
        tags=()
        source_ref=""
        while [ $# -gt 0 ]; do
          case "$1" in
            --tag) tags+=("$2"); shift 2 ;;
            --prefer-index=false) shift ;;
            *) source_ref="$1"; shift ;;
          esac
        done
        id="${source_ref##*@}"
        for tag in ${tags[@]+"${tags[@]}"}; do
          save_image "$tag" "$id"
        done
        ;;
      *)
        echo "stub docker: unsupported command: $cmd" >&2
        exit 2
        ;;
    esac
    ;;

  az)
    cmd="${1:-}"
    sub="${2:-}"
    shift 2 || true
    case "$cmd $sub" in
      "acr login")
        exit 0
        ;;
      "acr show")
        echo "fbrdevacr.azurecr.io"
        ;;
      "acr repository")
        action="${1:-}"
        shift || true
        image=""
        repository=""
        query=""
        while [ $# -gt 0 ]; do
          case "$1" in
            --image) image="$2"; shift 2 ;;
            --repository) repository="$2"; shift 2 ;;
            --query) query="$2"; shift 2 ;;
            --name|--output) shift 2 ;;
            *) shift ;;
          esac
        done
        if [ "$action" = "${STUB_FAIL_ACR_QUERY:-}" ]; then
          echo "ACR query failed: $action" >&2
          exit 17
        fi
        file="$STUB_STATE/acr/${image%:*}/${image##*:}.digest"
        case "$action" in
          list|show-tags)
            value=${query#"length([?@=='"}
            value=${value%"'])"}
            [ "$query" = "length([?@=='$value'])" ] || exit 2
            if [ "$action" = list ]; then
              if [ -d "$STUB_STATE/acr/$value" ]; then echo 1; else echo 0; fi
            else
              [ -d "$STUB_STATE/acr/$repository" ] || exit 1
              if [ -f "$STUB_STATE/acr/$repository/$value.digest" ]; then echo 1; else echo 0; fi
            fi
            ;;
          show)
            if [ -f "$file" ]; then
              cat "$file"
            else
              echo "ERROR: the specified tag does not exist." >&2
              exit 1
            fi
            ;;
          untag)
            rm -f "$file"
            ;;
          *)
            echo "stub az: unsupported repository action: $action" >&2
            exit 2
            ;;
        esac
        ;;
      "acr run")
        file="" image="" context=""
        while [ $# -gt 0 ]; do
          case "$1" in
            --set)
              case "$2" in image=*) image="${2#image=}" ;; esac
              shift 2 ;;
            --registry|--platform|--query|--output|--timeout) shift 2 ;;
            --file) file="$2"; shift 2 ;;
            --no-wait) shift ;;
            -*) echo "unexpected task flag: $1" >&2; exit 2 ;;
            *) context="$1"; shift ;;
          esac
        done
        [ -f "$context/$file" ] && [ -f "$context/pyproject.toml" ] && [ -n "$image" ] || exit 2
        printf 'acr-build-context %s\n' "$(cd -- "$context" && pwd -P)" >> "$STUB_CALLS"
        mkdir -p "$STUB_STATE/runs"
        printf 'sha256:%s\n' "$(hash_str "$image")" > "$STUB_STATE/runs/test42"
        echo 'WARNING: Queued a run with ID: test42' >&2
        ;;
      "acr task")
        action="$1"
        shift
        run_id="" query=""
        while [ $# -gt 0 ]; do
          case "$1" in
            --run-id) run_id="$2"; shift 2 ;;
            --query) query="$2"; shift 2 ;;
            --registry|--output) shift 2 ;;
            *) exit 2 ;;
          esac
        done
        [ "$run_id" = test42 ] || exit 2
        case "$action" in
          logs)
            echo 'streamed build output'
            if [ -n "${STUB_INTERRUPT_STATUS:-}" ]; then kill -INT 0; fi ;;
          cancel-run) [ "${STUB_INTERRUPT_STATUS:-}" = Running ] || exit 2 ;;
          show-run)
            case "$query" in
              status*) if [ -n "${STUB_TASK_FAIL:-}" ]; then echo Failed; else echo "${STUB_INTERRUPT_STATUS:-Succeeded}"; fi ;;
              *outputImages*) if [ -n "${STUB_TASK_DIGEST:-}" ]; then echo "$STUB_TASK_DIGEST"; else cat "$STUB_STATE/runs/test42"; fi ;;
              *) exit 2 ;;
            esac ;;
          *) exit 2 ;;
        esac
        ;;
      *)
        echo "stub az: unsupported command: $cmd $sub" >&2
        exit 2
        ;;
    esac
    ;;

  kubectl)
    while [ $# -gt 0 ]; do
      case "$1" in
        --context|--namespace) shift 2 ;;
        *) break ;;
      esac
    done
    kubectl_containers() {
      if [ -f "$STUB_STATE/kubectl/containers" ]; then
        cat "$STUB_STATE/kubectl/containers"
      else
        printf 'publish-task-gateway-web-api\n'
      fi
    }
    kubectl_init_containers() {
      if [ -f "$STUB_STATE/kubectl/init-containers" ]; then
        cat "$STUB_STATE/kubectl/init-containers"
      else
        printf 'provision\n'
      fi
    }
    case "${1:-}" in
      get)
        shift || true
        if [ "${STUB_KUBECTL_MISSING:-0}" = 1 ]; then
          echo "Error from server (NotFound): deployments.apps not found" >&2
          exit 1
        fi
        case "$*" in
          *jsonpath*)
            case "$*" in
              *initContainers*) kubectl_init_containers ;;
              *) kubectl_containers ;;
            esac
            ;;
          *"-o name"*) echo "deployment/publish-task-gateway-web-api" ;;
          *) echo "NAME READY UP-TO-DATE AVAILABLE AGE" ;;
        esac
        ;;
      patch)
        patch_json=""
        shift || true
        while [ $# -gt 0 ]; do
          case "$1" in
            --type) shift 2 ;;
            --type=*) shift ;;
            --patch) patch_json="$2"; shift 2 ;;
            --patch=*) patch_json="${1#--patch=}"; shift ;;
            -*)
              echo "stub kubectl: unknown patch flag: $1" >&2
              exit 2
              ;;
            *) shift ;;
          esac
        done
        [ -n "$patch_json" ] || { echo "stub kubectl: patch needs --patch" >&2; exit 2; }
        STUB_PATCH_JSON="$patch_json" \
        STUB_CONTAINERS="$(kubectl_containers)" \
        STUB_INIT_CONTAINERS="$(kubectl_init_containers)" \
        python3 - <<'PY' || exit 2
import json
import os
import sys

try:
    patch = json.loads(os.environ['STUB_PATCH_JSON'])
except json.JSONDecodeError as exc:
    sys.exit(f'stub kubectl: invalid patch JSON: {exc}')
spec = patch.get('spec', {}).get('template', {}).get('spec', {})
known = set(os.environ['STUB_CONTAINERS'].split())
known_init = set(os.environ['STUB_INIT_CONTAINERS'].split())
if not spec.get('containers') and not spec.get('initContainers'):
    sys.exit('stub kubectl: patch updates no container')
for container in spec.get('containers', []):
    if container.get('name') not in known:
        sys.exit(f"stub kubectl: patch would add container {container.get('name')!r}")
    if not container.get('image'):
        sys.exit(f"stub kubectl: container {container.get('name')!r} has no image")
for container in spec.get('initContainers', []):
    if container.get('name') not in known_init:
        sys.exit(f"stub kubectl: patch would add initContainer {container.get('name')!r}")
    if not container.get('image'):
        sys.exit(f"stub kubectl: initContainer {container.get('name')!r} has no image")
PY
        ;;
      rollout)
        ;;
      *)
        echo "stub kubectl: unsupported command: ${1:-}" >&2
        exit 2
        ;;
    esac
    ;;

  *)
    echo "stub: unknown tool: $tool" >&2
    exit 2
    ;;
esac
