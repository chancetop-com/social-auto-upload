#!/usr/bin/env bash
# ============================================================
# Shared build-cache constants, digest, and validation helpers for the
# publish-task-gateway-web-api image.
#
# Sourced as a library by gateway/k8s/build-local.sh,
# gateway/k8s/build-gateway.sh and gateway/k8s/publish-and-deploy.sh, or
# executed directly as a CLI:
#
#   ./gateway/k8s/lib/build-cache.sh deps-hash [--repo DIR]
#   ./gateway/k8s/lib/build-cache.sh deps-tag [--repo DIR] [--platform OS/ARCH]
#   ./gateway/k8s/lib/build-cache.sh acr-host [--offline]
#   ./gateway/k8s/lib/build-cache.sh python-pin [--repo DIR]
#   ./gateway/k8s/lib/build-cache.sh python-image [--repo DIR]
#   ./gateway/k8s/lib/build-cache.sh gateway-version [--repo DIR]
#   ./gateway/k8s/lib/build-cache.sh validate-inputs [--repo DIR]
#   ./gateway/k8s/lib/build-cache.sh check-worktree [--repo DIR] [--allow-dirty]
#   ./gateway/k8s/lib/build-cache.sh default-tag [--repo DIR] [--allow-dirty]
#
# Exit codes:
#   0  success
#   1  missing required build input or invalid metadata
#   2  usage error, non-git repository, dirty worktree without --allow-dirty
# ============================================================

# Centralized ACR and local repository names. The dependency cache lives in a
# separate ACR repository so per-repository retention policies never evict it
# while an application image still references it.
BUILD_CACHE_ACR_NAME_DEFAULT="FBRDevAcr"
BUILD_CACHE_ACR_HOST_DEFAULT="fbrdevacr.azurecr.io"
build_cache_gateway_repository() {
  case "$1" in
    dev) echo "app/publish-task-gateway-web-api" ;;
    uat) echo "uat/app/publish-task-gateway-web-api" ;;
    *) echo "Specify --namespace dev or --namespace uat." >&2; return 2 ;;
  esac
}

BUILD_CACHE_LOCAL_APP_REPO="publish-task-gateway-candidate"
BUILD_CACHE_LOCAL_DEPS_REPO="publish-task-gateway-deps"

BUILD_CACHE_DEFAULT_PLATFORM="linux/amd64"
BUILD_CACHE_GATEWAY_SUBDIR="gateway"

# Required repository files for the Gateway build pipeline.
BUILD_CACHE_REQUIRED_INPUTS=(
  gateway/pyproject.toml
  gateway/requirements.lock
  gateway/.dockerignore
  gateway/sau_gateway/__init__.py
  gateway/sau_gateway/__main__.py
  gateway/sau_gateway/app.py
  gateway/sau_gateway/database.py
  gateway/sau_gateway/alembic/env.py
  gateway/sau_gateway/alembic/script.py.mako
  gateway/k8s/Dockerfile
  gateway/k8s/build-app.yaml
)

_build_cache_default_repo_root() {
  local helper_dir repo_root
  helper_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
  repo_root="$(git -C "$helper_dir" rev-parse --show-toplevel 2>/dev/null || true)"
  if [ -n "$repo_root" ]; then
    printf '%s' "$repo_root"
  else
    pwd
  fi
}

_build_cache_sha256_stdin() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum | awk '{print $1}'
  else
    echo "build-cache: need shasum or sha256sum" >&2
    return 2
  fi
}

# Print the 64-character lowercase hex SHA-256 digest of a file.
build_cache_sha256_file() {
  local file="${1:-}"
  if [ -z "$file" ] || [ ! -f "$file" ]; then
    echo "build-cache: missing file for sha256: ${file:-<empty>}" >&2
    return 1
  fi
  _build_cache_sha256_stdin < "$file"
}

# Print the 64-character lowercase hex SHA-256 digest of a string.
build_cache_sha256_string() {
  printf '%s' "${1:-}" | _build_cache_sha256_stdin
}

# Emit the starting line, stage name and base of each FROM instruction.
# Join Dockerfile continuations before interpreting the stage header.
_build_cache_stage_headers() {
  awk '
    BEGIN { escape = "\\" }
    tolower($0) ~ /^#[[:space:]]*escape[[:space:]]*=/ {
      directive = $0
      gsub(/[[:space:]]/, "", directive)
      escape = substr(directive, length(directive))
    }
    /^[[:space:]]*(#|$)/ { next }
    {
      if (!continued) { first = NR; instruction = "" }
      line = $0
      sub(/[[:space:]]+$/, "", line)
      continued = (substr(line, length(line), 1) == escape)
      if (continued) {
        instruction = instruction substr(line, 1, length(line) - 1)
        next
      }
      $0 = instruction line
      if (toupper($1) != "FROM") next
      if (NF >= 4 && toupper($(NF-1)) == "AS") print first, tolower($NF), $(NF-2)
      else print first, "-", $NF
    }
  ' "$1"
}

# Print the pinned Python base image reference from Dockerfile.
build_cache_python_image() {
  local repo_root="${1:-$(_build_cache_default_repo_root)}"
  local dockerfile="$repo_root/$BUILD_CACHE_GATEWAY_SUBDIR/k8s/Dockerfile"
  local image
  if [ ! -f "$dockerfile" ]; then
    echo "build-cache: missing $dockerfile" >&2
    return 1
  fi
  image="$(awk '
    toupper($1) == "FROM" { exit }
    toupper($1) == "ARG" && $2 ~ /^PYTHON_IMAGE(=|$)/ {
      image = substr($2, length("PYTHON_IMAGE=") + 1)
    }
    END { print image }
  ' "$dockerfile")" || return 1
  if [ -z "$image" ]; then
    echo "build-cache: Dockerfile does not declare ARG PYTHON_IMAGE" >&2
    return 1
  fi
  if ! _build_cache_stage_headers "$dockerfile" | awk -v image="$image" '
    $2 == "deps" || $2 == "runtime" {
      if ($3 != "${PYTHON_IMAGE}" && $3 != "$PYTHON_IMAGE" && $3 != image) exit 1
      seen[$2]++
    }
    END { if (seen["deps"] != 1 || seen["runtime"] != 1) exit 1 }
  '; then
    echo "build-cache: deps and runtime must use the global PYTHON_IMAGE in $dockerfile" >&2
    return 1
  fi
  printf '%s\n' "$image"
}

# Print the pinned Python base image digest (sha256:...) from Dockerfile.
build_cache_python_pin() {
  local repo_root="${1:-$(_build_cache_default_repo_root)}"
  local image
  image="$(build_cache_python_image "$repo_root")" || return 1
  if [[ ! "$image" =~ ^[^@[:space:]]+@sha256:[0-9a-f]{64}$ ]]; then
    echo "build-cache: PYTHON_IMAGE must be pinned by digest in Dockerfile" >&2
    return 1
  fi
  printf '%s\n' "${image##*@}"
}

# Print the Gateway package version from gateway/pyproject.toml.
build_cache_gateway_version() {
  local repo_root="${1:-$(_build_cache_default_repo_root)}"
  local pyproject="$repo_root/$BUILD_CACHE_GATEWAY_SUBDIR/pyproject.toml"
  local version
  if [ ! -f "$pyproject" ]; then
    echo "build-cache: missing $pyproject" >&2
    return 1
  fi
  version="$(awk -F'"' '/^version = / { print $2; exit }' "$pyproject")"
  if [ -z "$version" ]; then
    echo "build-cache: pyproject.toml does not declare a version" >&2
    return 1
  fi
  printf '%s\n' "$version"
}

# The classic builder executes every stage before its target. When earlier
# stages already have pinned local images, keep the global ARGs and start at
# the first stage this build needs.
build_cache_local_recipe() {
  local file="$1" stage="$2" bounds first start
  bounds="$(_build_cache_stage_headers "$file" | awk -v stage="$stage" '
    NR == 1 { first = $1 }
    $2 == stage { start = $1; matches++ }
    END { if (matches != 1) exit 1; print first, start }
  ')" || { echo "build-cache: cannot locate stage $stage in $file" >&2; return 1; }
  read -r first start <<< "$bounds"
  awk -v first="$first" -v start="$start" 'NR < first || NR >= start' "$file"
}

# Cache targets precede their consumers. Hash through the line before the
# next named stage. Require one matching header to avoid ambiguous boundaries.
_build_cache_digest_before_stage() {
  local dockerfile="$1" next_stage="$2" boundary recipe
  boundary="$(_build_cache_stage_headers "$dockerfile" | awk -v stage="$next_stage" '
    $2 == stage { line = $1; matches++ }
    END { if (matches != 1) exit 1; print line }
  ')" || {
    echo "build-cache: expected one FROM header for stage $next_stage in $dockerfile" >&2
    return 1
  }
  recipe="$(head -n "$((boundary - 1))" "$dockerfile")" || return 1
  build_cache_sha256_string "$recipe"
}

# Print a 16-character dependencies-cache tag. It changes only when the Python
# base digest, dependency manifest, or dependency Dockerfile changes; normal
# application source edits keep the cached layer.
build_cache_deps_hash() {
  local repo_root="${1:-$(_build_cache_default_repo_root)}"
  local gateway="$repo_root/$BUILD_CACHE_GATEWAY_SUBDIR"
  local pin pyproject lock dockerfile dockerignore payload digest
  pin="$(build_cache_python_pin "$repo_root")" || return 1
  pyproject="$(build_cache_sha256_file "$gateway/pyproject.toml")" || return 1
  lock="$(build_cache_sha256_file "$gateway/requirements.lock")" || return 1
  dockerfile="$(_build_cache_digest_before_stage "$gateway/k8s/Dockerfile" package)" || return 1
  dockerignore="$(build_cache_sha256_file "$gateway/.dockerignore")" || return 1
  payload="gateway-deps-v1
builder=classic
python=$pin
pyproject=$pyproject
lock=$lock
dockerfile=$dockerfile
dockerignore=$dockerignore"
  digest="$(build_cache_sha256_string "$payload")" || return 1
  printf '%s\n' "${digest:0:16}"
}

# Print the dependency cache tag shared by local builds and ACR publishes:
# <deps-hash>-<platform>. The platform suffix is part of the tag so a cache
# image built for one architecture can never be reused for another.
build_cache_deps_tag() {
  local repo_root="${1:-$(_build_cache_default_repo_root)}"
  local platform="${2:-$BUILD_CACHE_DEFAULT_PLATFORM}"
  local hash
  hash="$(build_cache_deps_hash "$repo_root")" || return 1
  printf '%s-%s\n' "$hash" "${platform//\//-}"
}

# Print the ACR login server: BUILD_ACR_HOST when set, the default host for the
# default registry, otherwise the registry's own login server. With --offline,
# a non-default registry without BUILD_ACR_HOST prints a placeholder instead of
# calling Azure, so --dry-run never reaches the network.
build_cache_acr_host() {
  local offline=0 arg name host
  for arg in "$@"; do
    case "$arg" in
      --offline) offline=1 ;;
      *)
        echo "build-cache: unknown acr-host argument: $arg" >&2
        return 2
        ;;
    esac
  done
  name="${BUILD_ACR:-$BUILD_CACHE_ACR_NAME_DEFAULT}"
  host="${BUILD_ACR_HOST:-}"
  if [ -z "$host" ]; then
    if [ "$name" = "$BUILD_CACHE_ACR_NAME_DEFAULT" ]; then
      host="$BUILD_CACHE_ACR_HOST_DEFAULT"
    elif [ "$offline" = 1 ]; then
      host="<login server for $name>"
    else
      host="$(az acr show --name "$name" --query loginServer --output tsv)" || return $?
    fi
  fi
  printf '%s\n' "$host"
}

# Print "<revision> <worktree-state> <image-id>" from a locally built candidate image's
# OCI labels. Fails when the image is missing, or when either label is absent
# or invalid (for example an image built outside build-local.sh): an unknown
# worktree state must never be treated as clean, because publishing a dirty
# candidate would overwrite :latest.
build_cache_local_image_meta() {
  local image="${1:-}"
  local image_id revision state
  if [ -z "$image" ]; then
    echo "build-cache: no local image given" >&2
    return 2
  fi
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    echo "build-cache: local image not found: $image" >&2
    return 2
  fi
  image_id="$(docker image inspect --format '{{.Id}}' "$image")"
  revision="$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")"
  state="$(docker image inspect --format '{{index .Config.Labels "io.publish-task-gateway.worktree"}}' "$image")"
  [ "$revision" = "<no value>" ] && revision=""
  [ "$state" = "<no value>" ] && state=""
  if [[ ! "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "build-cache: cannot identify $image by image ID" >&2
    return 2
  fi
  if [[ ! "$revision" =~ ^[0-9a-f]{40}$ && ! "$revision" =~ ^[0-9a-f]{64}$ ]]; then
    echo "build-cache: $image carries no valid source revision label; build it with build-local.sh" >&2
    return 2
  fi
  if [ "$state" != clean ] && [ "$state" != dirty ]; then
    echo "build-cache: $image carries no worktree label; build it with build-local.sh" >&2
    return 2
  fi
  printf '%s %s %s\n' "$revision" "$state" "$image_id"
}

build_cache_validate_tag_syntax() {
  local tag="$1"
  if [[ ! "$tag" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]]; then
    echo "build-cache: invalid image tag: $tag" >&2
    return 2
  fi
}

build_cache_validate_publish_tag() {
  local tag="$1" state="$2"
  build_cache_validate_tag_syntax "$tag" || return $?
  if [ "$state" = dirty ] && [ "$tag" = latest ]; then
    echo "build-cache: a dirty build cannot be published as latest" >&2
    return 2
  fi
}

# Validate a Docker target platform (os/arch[/variant]).
build_cache_validate_platform() {
  local platform="${1:-}"
  if [[ ! "$platform" =~ ^[a-z0-9]+/[a-z0-9_]+(/[a-z0-9]+)?$ ]]; then
    echo "build-cache: invalid Docker target platform: $platform" >&2
    return 2
  fi
}

# Print the effective tag of an image reference, applying Docker's implicit
# ":latest" when the last path segment carries no tag. Splitting on the last
# colon instead would mistake "registry:5000/app" for a tag.
build_cache_image_tag() {
  local ref="${1:-}" last
  if [ -z "$ref" ]; then
    echo "build-cache: empty image reference" >&2
    return 1
  fi
  case "$ref" in
    *@*)
      echo "build-cache: a digest reference cannot be tagged: $ref" >&2
      return 2
      ;;
  esac
  last="${ref##*/}"
  case "$last" in
    *:*) printf '%s\n' "${last#*:}" ;;
    *) printf 'latest\n' ;;
  esac
}

# Export an exact snapshot of the Gateway build inputs into <temp>/context and
# print a worktree digest. Clean builds archive the resolved commit; dirty
# builds capture tracked and non-ignored untracked files through a private Git
# index and object directory, so a file changing during the capture cannot leak
# into the context. The digest is empty for clean builds and the snapshot
# tree's SHA for dirty builds.
# Usage: build_cache_snapshot <repo_root> <commit> <clean|dirty> <temp_dir>
build_cache_snapshot() (
  set -euo pipefail
  local repo="$1" commit="$2" state="$3" temp="$4"
  local context="$temp/context" prefix="$BUILD_CACHE_GATEWAY_SUBDIR"
  local tree objects
  mkdir -p "$context"
  cd "$repo"
  if [ "$state" = dirty ]; then
    objects="$(git rev-parse --git-path objects)"
    case "$objects" in /*) ;; *) objects="$repo/$objects" ;; esac
    git ls-files --cached --others --exclude-standard -z -- "$prefix" > "$temp/paths"
    export GIT_INDEX_FILE="$temp/index"
    export GIT_OBJECT_DIRECTORY="$temp/objects"
    export GIT_ALTERNATE_OBJECT_DIRECTORIES="$objects"
    mkdir -p "$GIT_OBJECT_DIRECTORY"
    git -c core.splitIndex=false update-index --add --remove -z --stdin < "$temp/paths"
    tree="$(git write-tree)"
    git archive --format=tar "$tree" | tar -xf - -C "$context"
    if [ "$(git rev-parse HEAD)" != "$commit" ]; then
      echo "build-cache: HEAD changed while capturing dirty inputs; retry the build" >&2
      exit 2
    fi
    build_cache_sha256_string "$tree"
  else
    git archive --format=tar "$commit" -- "$prefix" | tar -xf - -C "$context"
  fi
  build_cache_require_inputs "$context"
)

# Verify every required build input exists under <root>. Works for a plain
# directory (a build snapshot) as well as a repository.
build_cache_require_inputs() {
  local root="${1:-$(_build_cache_default_repo_root)}"
  local rel
  for rel in "${BUILD_CACHE_REQUIRED_INPUTS[@]}"; do
    if [ ! -f "$root/$rel" ]; then
      echo "build-cache: missing required build input: $rel" >&2
      return 1
    fi
  done
}

# Verify every required build input exists in a Git work tree.
build_cache_validate_inputs() {
  local repo_root="${1:-$(_build_cache_default_repo_root)}"
  if ! git -C "$repo_root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "build-cache: not inside a git work tree: $repo_root" >&2
    return 2
  fi
  build_cache_require_inputs "$repo_root"
}

# Print clean or dirty, and refuse a dirty tree unless --allow-dirty was given.
build_cache_check_worktree() {
  local repo_root="${1:-$(_build_cache_default_repo_root)}"
  local allow_dirty="${2:-0}"
  local status
  status="$(git -C "$repo_root" status --porcelain --untracked-files=normal)" || {
    echo "build-cache: not inside a git work tree: $repo_root" >&2
    return 2
  }
  if [ -z "$status" ]; then
    printf 'clean\n'
    return 0
  fi
  if [ "$allow_dirty" != 1 ]; then
    echo "build-cache: worktree is dirty; commit or stash changes, or pass --allow-dirty" >&2
    printf '%s\n' "$status" | sed 's/^/  /' >&2
    return 2
  fi
  printf 'dirty\n'
}

# Both entry points consume these same options. Only the preview wrapper
# accepts --dry-run, and it always delegates publication to build-gateway.
build_cache_publish_options() {
  local script=$1 command=${1##*/}
  command=${command%.sh}
  shift
  DRY_RUN=0
  ALLOW_DIRTY=0
  REBUILD_CACHE=0
  LOCAL_MODE=0
  LOCAL_IMAGE=""
  GIT_TAG=""
  NAMESPACE=""
  EXPLICIT_TAG=0
  PLATFORM="${DOCKER_DEFAULT_PLATFORM:-$BUILD_CACHE_DEFAULT_PLATFORM}"

  while [ $# -gt 0 ]; do
    case "$1" in
      --namespace|--local|--platform)
        [[ -n ${2:-} && $2 != -* ]] || { echo "$command: $1 needs a value" >&2; return 2; }
        case "$1" in
          --namespace) NAMESPACE="$2" ;;
          --local) LOCAL_MODE=1; LOCAL_IMAGE="$2" ;;
          --platform) PLATFORM="$2" ;;
        esac
        shift ;;
      --allow-dirty) ALLOW_DIRTY=1 ;;
      --rebuild-cache) REBUILD_CACHE=1 ;;
      --dry-run)
        if [ "$command" != publish-and-deploy ]; then
          echo "$command: unknown argument: $1" >&2
          return 2
        fi
        DRY_RUN=1 ;;
      --deploy|--context|--container|--timeout)
        echo "Deployment now requires the Jenkins gateway job and its database stage." >&2
        return 2 ;;
      -h|--help)
        sed -n '2,${/^#/!q;p;}' "$script" | sed 's/^# \{0,1\}//'
        exit 0 ;;
      -*)
        echo "$command: unknown argument: $1" >&2
        return 2 ;;
      *)
        if [ "$EXPLICIT_TAG" = 1 ]; then
          echo "$command: multiple image tags specified ($GIT_TAG and $1)" >&2
          return 2
        fi
        GIT_TAG="$1"
        EXPLICIT_TAG=1 ;;
    esac
    shift
  done
  if [ "$LOCAL_MODE" = 1 ] && [ "$REBUILD_CACHE" = 1 ]; then
    echo "$command: --rebuild-cache has no effect with --local; rebuild with build-local.sh --rebuild-cache" >&2
    return 2
  fi
  if [ "$command" = publish-and-deploy ] && [ "$LOCAL_MODE" = 1 ] && [ "$EXPLICIT_TAG" = 1 ]; then
    echo "$command: an explicit tag cannot be combined with --local" >&2
    return 2
  fi
}

# A local image may have been built outside this checkout. Keep its full
# recorded commit. For a checkout, let Git disambiguate the short tag.
build_cache_source_tag() {
  local repo_root="$1" commit="$2" state="$3" local_image="${4:-0}" tag
  tag="$commit"
  if [ "$local_image" = 0 ]; then
    tag="$(git -C "$repo_root" rev-parse --short=7 "$commit")" || return 2
  fi
  if [ "$state" = dirty ]; then tag="$tag-dirty"; fi
  printf '%s\n' "$tag"
}

# Preview and publish use the same checkout or local image and the same selected
# source constraint. Print commit, state, publish tag and optional local image ID.
build_cache_publish_source() {
  local repo="$1" image="$2" allow_dirty="$3" tag="$4"
  local commit state meta image_id="" local_mode=0
  if [ -n "$image" ]; then
    local_mode=1
    meta="$(build_cache_local_image_meta "$image")" || return $?
    read -r commit state image_id <<< "$meta"
    if [ "$state" = dirty ] && [ "$allow_dirty" != 1 ]; then
      echo "build-cache: publishing a dirty candidate requires --allow-dirty" >&2
      return 2
    fi
  else
    commit="$(git -C "$repo" rev-parse HEAD)" || return 2
    state="$(build_cache_check_worktree "$repo" "$allow_dirty")" || return $?
  fi
  if [[ -n "${SOURCE_SHA:-}" && ( "$commit" != "$SOURCE_SHA" || "$state" != clean ) ]]; then
    echo "build-cache: source does not match the selected clean SOURCE_SHA" >&2
    return 2
  fi
  if [ -z "$tag" ]; then
    tag="$(build_cache_source_tag "$repo" "$commit" "$state" "$local_mode")" || return $?
  fi
  build_cache_validate_publish_tag "$tag" "$state" || return $?
  printf '%s %s %s %s\n' "$commit" "$state" "$tag" "$image_id"
}

build_cache_default_tag() {
  local repo_root="${1:-$(_build_cache_default_repo_root)}"
  local allow_dirty="${2:-0}"
  local commit state
  commit="$(git -C "$repo_root" rev-parse HEAD 2>/dev/null)" || {
    echo "build-cache: not inside a git work tree: $repo_root" >&2
    return 2
  }
  state="$(build_cache_check_worktree "$repo_root" "$allow_dirty")" || return $?
  build_cache_source_tag "$repo_root" "$commit" "$state"
}

build_cache_usage() {
  sed -n '2,${/^#/!q;p;}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

build_cache_cli() {
  local command="${1:-}"
  shift || true
  local repo_root platform_arg="" repo_set=0 allow_dirty=0 offline=0 arg
  while [ $# -gt 0 ]; do
    arg="$1"
    case "$arg" in
      --repo)
        shift
        [ $# -gt 0 ] || { echo "build-cache: --repo needs a value" >&2; return 2; }
        repo_root="$1"
        repo_set=1
        ;;
      --platform)
        shift
        [ $# -gt 0 ] || { echo "build-cache: --platform needs a value" >&2; return 2; }
        platform_arg="$1"
        ;;
      --allow-dirty)
        allow_dirty=1
        ;;
      --offline)
        offline=1
        ;;
      -h|--help)
        build_cache_usage
        return 0
        ;;
      *)
        echo "build-cache: unknown argument: $arg" >&2
        return 2
        ;;
    esac
    shift
  done
  if [ "$repo_set" -eq 0 ]; then
    repo_root="$(_build_cache_default_repo_root)"
  fi

  case "$command" in
    deps-hash) build_cache_deps_hash "$repo_root" ;;
    deps-tag) build_cache_deps_tag "$repo_root" "$platform_arg" ;;
    acr-host)
      if [ "$offline" -eq 1 ]; then
        build_cache_acr_host --offline
      else
        build_cache_acr_host
      fi
      ;;
    python-pin) build_cache_python_pin "$repo_root" ;;
    python-image) build_cache_python_image "$repo_root" ;;
    gateway-version) build_cache_gateway_version "$repo_root" ;;
    validate-inputs) build_cache_validate_inputs "$repo_root" ;;
    check-worktree) build_cache_check_worktree "$repo_root" "$allow_dirty" ;;
    default-tag) build_cache_default_tag "$repo_root" "$allow_dirty" ;;
    help|-h|--help|'') build_cache_usage ;;
    *)
      echo "build-cache: unknown command: $command" >&2
      return 2
      ;;
  esac
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  build_cache_cli "$@"
  exit $?
fi
