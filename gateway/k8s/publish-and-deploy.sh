#!/usr/bin/env bash
# ============================================================
# Publish only. Use the appropriate Jenkins gateway job for deployment.
# Use --dry-run to print the publish plan without contacting ACR.
#   ./gateway/k8s/publish-and-deploy.sh --namespace dev <git_tag>            # explicit image tag
#   ./gateway/k8s/publish-and-deploy.sh --namespace dev --allow-dirty        # allow dirty tree (-dirty tag; skips :latest)
#   ./gateway/k8s/publish-and-deploy.sh --namespace dev --rebuild-cache      # build all stages with --no-cache --pull
#   ./gateway/k8s/publish-and-deploy.sh --namespace dev --local <image>      # push an image built by build-local.sh
#   ./gateway/k8s/publish-and-deploy.sh --namespace dev --dry-run            # print the plan, run nothing
#   ./gateway/k8s/publish-and-deploy.sh --namespace dev --platform linux/amd64
#
# An explicit tag cannot be combined with --local, and --rebuild-cache cannot
# be combined with --local (rebuild through build-local.sh instead).
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null || true)"

if [ -z "$REPO_ROOT" ]; then
  echo "publish-and-deploy: not inside a git work tree: $SCRIPT_DIR" >&2
  exit 2
fi

if [ ! -f "$SCRIPT_DIR/lib/build-cache.sh" ]; then
  echo "publish-and-deploy: missing helper $SCRIPT_DIR/lib/build-cache.sh" >&2
  exit 2
fi
# shellcheck source=lib/build-cache.sh
. "$SCRIPT_DIR/lib/build-cache.sh"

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
    --namespace)
      [[ -n ${2:-} && $2 != -* ]] || { echo "--namespace needs a value" >&2; exit 2; }
      NAMESPACE="$2"
      shift ;;
    --deploy|--context|--container|--timeout)
      echo "Deployment now requires the Jenkins gateway job and its database stage." >&2
      exit 2 ;;
    --dry-run)
      DRY_RUN=1
      ;;
    --allow-dirty)
      ALLOW_DIRTY=1
      ;;
    --rebuild-cache)
      REBUILD_CACHE=1
      ;;
    --local)
      LOCAL_MODE=1
      shift
      if [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; then
        LOCAL_IMAGE="$1"
        shift
      fi
      continue
      ;;
    --platform)
      shift
      [ $# -gt 0 ] || { echo "publish-and-deploy: --platform needs a value" >&2; exit 2; }
      PLATFORM="$1"
      ;;
    -h|--help)
      sed -n '2,${/^#/!q;p;}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    -*)
      echo "publish-and-deploy: unknown argument: $1" >&2
      exit 2
      ;;
    *)
      if [ "$EXPLICIT_TAG" -eq 1 ]; then
        echo "publish-and-deploy: multiple image tags specified ($GIT_TAG and $1)" >&2
        exit 2
      fi
      GIT_TAG="$1"
      EXPLICIT_TAG=1
      ;;
  esac
  shift
done

if [ "$LOCAL_MODE" -eq 1 ] && [ -z "$LOCAL_IMAGE" ]; then
  echo "publish-and-deploy: --local needs an image name" >&2
  exit 2
fi
if [ "$LOCAL_MODE" -eq 1 ] && [ "$EXPLICIT_TAG" -eq 1 ]; then
  echo "publish-and-deploy: an explicit tag cannot be combined with --local" >&2
  exit 2
fi
if [ "$LOCAL_MODE" -eq 1 ] && [ "$REBUILD_CACHE" -eq 1 ]; then
  echo "publish-and-deploy: --rebuild-cache has no effect with --local; use build-local.sh --rebuild-cache" >&2
  exit 2
fi
IMAGE_NAME="$(build_cache_gateway_repository "$NAMESPACE")"
build_cache_validate_inputs "$REPO_ROOT"
build_cache_validate_platform "$PLATFORM" || exit $?

PUBLISH_CMD=("$SCRIPT_DIR/build-gateway.sh" --namespace "$NAMESPACE")
if [ "$LOCAL_MODE" -eq 1 ]; then
  PUBLISH_CMD+=(--local "$LOCAL_IMAGE")
else
  if [ "$EXPLICIT_TAG" -eq 1 ]; then
    PUBLISH_CMD+=("$GIT_TAG")
  fi
fi
if [ "$ALLOW_DIRTY" -eq 1 ]; then
  PUBLISH_CMD+=(--allow-dirty)
fi
if [ "$REBUILD_CACHE" -eq 1 ]; then
  PUBLISH_CMD+=(--rebuild-cache)
fi
PUBLISH_CMD+=(--platform "$PLATFORM")

if [ "$DRY_RUN" -eq 1 ]; then
  ACR_HOST="$(build_cache_acr_host --offline)" || exit $?
  if [ "$LOCAL_MODE" -eq 1 ]; then
    local_meta="$(build_cache_local_image_meta "$LOCAL_IMAGE")" || exit $?
    read -r LOCAL_REV WORKTREE_STATE <<< "$local_meta"
    if [ "$WORKTREE_STATE" = dirty ] && [ "$ALLOW_DIRTY" -ne 1 ]; then
      echo "publish-and-deploy: publishing a dirty candidate requires --allow-dirty" >&2
      exit 2
    fi
    GIT_TAG="$LOCAL_REV"
    if [ "$WORKTREE_STATE" = dirty ]; then GIT_TAG="$GIT_TAG-dirty"; fi
    build_cache_validate_publish_tag "$GIT_TAG" "$WORKTREE_STATE"
  else
    WORKTREE_STATE="$(build_cache_check_worktree "$REPO_ROOT" "$ALLOW_DIRTY")"
    build_cache_python_pin "$REPO_ROOT" >/dev/null
    if [ -z "$GIT_TAG" ]; then GIT_TAG="$(build_cache_default_tag "$REPO_ROOT" "$ALLOW_DIRTY")"; fi
    build_cache_validate_publish_tag "$GIT_TAG" "$WORKTREE_STATE"
  fi
  IMAGE_REF="$ACR_HOST/$IMAGE_NAME:$GIT_TAG"
  echo " publish      : $IMAGE_REF"
  if [ "$LOCAL_MODE" -eq 0 ]; then echo " build        : one ACR task (k8s/Dockerfile), classic Docker builder"; fi
  echo " platform     : $PLATFORM"
  echo "would run: ${PUBLISH_CMD[*]}"
  exit 0
fi

exec "${PUBLISH_CMD[@]}"
