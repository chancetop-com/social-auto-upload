#!/usr/bin/env bash
# ============================================================
# Gateway one-command pipeline (publish [+ deploy])
#
# Convenience wrapper around the separate build/publish and deployment scripts.
# Publishing always runs; Kubernetes deployment runs only when --deploy is
# passed. --dry-run validates inputs, the worktree and the tag and prints the
# plan without contacting Docker, ACR or Kubernetes; with --local it
# additionally reads the candidate image's labels from the local Docker daemon.
#
# Usage:
#   ./gateway/k8s/publish-and-deploy.sh                      # single ACR task, publish only
#   ./gateway/k8s/publish-and-deploy.sh --deploy             # publish + deploy
#   ./gateway/k8s/publish-and-deploy.sh <git_tag>            # explicit image tag
#   ./gateway/k8s/publish-and-deploy.sh --allow-dirty        # allow dirty tree (-dirty tag; skips :latest)
#   ./gateway/k8s/publish-and-deploy.sh --rebuild-cache      # build all stages with --no-cache --pull
#   ./gateway/k8s/publish-and-deploy.sh --local <image>      # push an image built by build-local.sh
#   ./gateway/k8s/publish-and-deploy.sh --namespace NAME     # deployment namespace (default dev)
#   ./gateway/k8s/publish-and-deploy.sh --context CONTEXT    # kubectl context (default current)
#   ./gateway/k8s/publish-and-deploy.sh --container NAME     # server container to patch
#   ./gateway/k8s/publish-and-deploy.sh --timeout SECONDS    # rollout timeout (default 600)
#   ./gateway/k8s/publish-and-deploy.sh --dry-run            # print the plan, run nothing
#   ./gateway/k8s/publish-and-deploy.sh --platform linux/amd64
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

DO_DEPLOY=0
DRY_RUN=0
ALLOW_DIRTY=0
REBUILD_CACHE=0
LOCAL_MODE=0
LOCAL_IMAGE=""
GIT_TAG=""
EXPLICIT_TAG=0
NAMESPACE="${DEPLOY_NAMESPACE:-dev}"
CONTAINER="${DEPLOY_CONTAINER:-}"
CONTEXT="${DEPLOY_CONTEXT:-}"
TIMEOUT="${DEPLOY_TIMEOUT_SECONDS:-600}"
PLATFORM="${DOCKER_DEFAULT_PLATFORM:-$BUILD_CACHE_DEFAULT_PLATFORM}"

while [ $# -gt 0 ]; do
  case "$1" in
    --deploy)
      DO_DEPLOY=1
      ;;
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
    --namespace)
      shift
      [ $# -gt 0 ] || { echo "publish-and-deploy: --namespace needs a value" >&2; exit 2; }
      NAMESPACE="$1"
      ;;
    --context)
      shift
      [[ -n ${1:-} && $1 != -* ]] || { echo "publish-and-deploy: --context needs a value" >&2; exit 2; }
      CONTEXT="$1"
      ;;
    --container)
      shift
      [ $# -gt 0 ] || { echo "publish-and-deploy: --container needs a value" >&2; exit 2; }
      CONTAINER="$1"
      ;;
    --timeout)
      shift
      [ $# -gt 0 ] || { echo "publish-and-deploy: --timeout needs a value" >&2; exit 2; }
      TIMEOUT="$1"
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
build_cache_validate_inputs "$REPO_ROOT"
build_cache_validate_platform "$PLATFORM" || exit $?

PUBLISH_CMD=("$SCRIPT_DIR/build-gateway.sh")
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

DEPLOY_CMD=("$SCRIPT_DIR/deploy-gateway.sh" --namespace "$NAMESPACE" --timeout "$TIMEOUT")
if [ -n "$CONTAINER" ]; then
  DEPLOY_CMD+=(--container "$CONTAINER")
fi
if [ -n "$CONTEXT" ]; then
  DEPLOY_CMD+=(--context "$CONTEXT")
fi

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
  IMAGE_REF="$ACR_HOST/$BUILD_CACHE_APP_REPO:$GIT_TAG"
  echo " publish      : $IMAGE_REF"
  if [ "$LOCAL_MODE" -eq 0 ]; then echo " build        : one ACR task (k8s/Dockerfile), classic Docker builder"; fi
  echo " platform     : $PLATFORM"
  echo "would run: ${PUBLISH_CMD[*]}"
  if [ "$DO_DEPLOY" -eq 1 ]; then
    echo "would run: ${DEPLOY_CMD[*]} --image $IMAGE_REF"
  fi
  exit 0
fi

# Keep the publisher in the foreground so it can finish handling terminal signals.
published_ref_file="$(mktemp)"
trap 'rm -f "$published_ref_file"' EXIT
GATEWAY_PRINT_PUBLISHED_IMAGE=1 "${PUBLISH_CMD[@]}" > "$published_ref_file"
IFS= read -r IMAGE_REF < "$published_ref_file"
if [ "$DO_DEPLOY" -eq 1 ]; then
  "${DEPLOY_CMD[@]}" --image "$IMAGE_REF"
else
  echo ""
  echo "To roll out this image:"
  echo "  ${DEPLOY_CMD[*]} --image $IMAGE_REF"
fi
