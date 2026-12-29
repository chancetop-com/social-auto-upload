#!/usr/bin/env bash
# ============================================================
# Gateway ACR publish (publish only, never deploys)
#
# Runs one ACR task and publishes the final Gateway image.
#
# Usage (substitute --namespace uat for UAT):
#   ./gateway/k8s/build-gateway.sh --namespace dev                    # single ACR build for HEAD
#   ./gateway/k8s/build-gateway.sh --namespace dev <git_tag>          # explicit image tag
#   ./gateway/k8s/build-gateway.sh --namespace dev --allow-dirty      # allow dirty tree (-dirty tag; skips :latest)
#   ./gateway/k8s/build-gateway.sh --namespace dev --rebuild-cache    # build all stages with --no-cache --pull
#   ./gateway/k8s/build-gateway.sh --namespace dev --local <image>    # push a locally built image
#   ./gateway/k8s/build-gateway.sh --namespace dev --platform linux/amd64
#
# Builds upload a snapshot taken after the worktree check (the resolved commit
# for clean trees, tracked and non-ignored files for --allow-dirty).
# --local and --rebuild-cache cannot be combined.
# Set BUILD_ACR / BUILD_ACR_HOST to publish to another registry. Use the Jenkins
# gateway job for migration and deployment.
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null || true)"

if [ -z "$REPO_ROOT" ]; then
  echo "build-gateway: not inside a git work tree: $SCRIPT_DIR" >&2
  exit 2
fi

# Jenkins captures the exact published reference while keeping progress visible.
if [ "${GATEWAY_PRINT_PUBLISHED_IMAGE:-0}" = 1 ]; then
  exec 3>&1 1>&2
fi

if [ ! -f "$SCRIPT_DIR/lib/build-cache.sh" ]; then
  echo "build-gateway: missing helper $SCRIPT_DIR/lib/build-cache.sh" >&2
  exit 2
fi
# shellcheck source=lib/build-cache.sh
. "$SCRIPT_DIR/lib/build-cache.sh"

GATEWAY_DIR="$REPO_ROOT/gateway"
LOCAL_MODE=0
LOCAL_IMAGE=""
GIT_TAG=""
NAMESPACE=""
ALLOW_DIRTY=0
REBUILD_CACHE=0
PLATFORM="${DOCKER_DEFAULT_PLATFORM:-$BUILD_CACHE_DEFAULT_PLATFORM}"

while [ $# -gt 0 ]; do
  case "$1" in
    --namespace)
      [[ -n ${2:-} && $2 != -* ]] || { echo "--namespace needs a value" >&2; exit 2; }
      NAMESPACE="$2"
      shift ;;
    --local)
      LOCAL_MODE=1
      shift
      if [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; then
        LOCAL_IMAGE="$1"
        shift
      fi
      # The optional value was consumed above; skip the loop's own shift so
      # `--local <image>` as the last argument does not shift past the end.
      continue
      ;;
    --allow-dirty)
      ALLOW_DIRTY=1
      ;;
    --rebuild-cache)
      REBUILD_CACHE=1
      ;;
    --platform)
      shift
      [ $# -gt 0 ] || { echo "build-gateway: --platform needs a value" >&2; exit 2; }
      PLATFORM="$1"
      ;;
    -h|--help)
      sed -n '2,${/^#/!q;p;}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    -*)
      echo "build-gateway: unknown argument: $1" >&2
      exit 2
      ;;
    *)
      if [ -n "$GIT_TAG" ]; then
        echo "build-gateway: multiple image tags specified ($GIT_TAG and $1)" >&2
        exit 2
      fi
      GIT_TAG="$1"
      ;;
  esac
  shift
done

if [ "$LOCAL_MODE" -eq 1 ] && [ -z "$LOCAL_IMAGE" ]; then
  echo "build-gateway: --local needs an image name" >&2
  exit 2
fi
if [ "$LOCAL_MODE" -eq 1 ] && [ "$REBUILD_CACHE" -eq 1 ]; then
  echo "build-gateway: --rebuild-cache has no effect with --local; rebuild with build-local.sh --rebuild-cache" >&2
  exit 2
fi
if [ ! -d "$GATEWAY_DIR" ]; then
  echo "build-gateway: missing gateway directory: $GATEWAY_DIR" >&2
  exit 2
fi
IMAGE_NAME="$(build_cache_gateway_repository "$NAMESPACE")"
build_cache_validate_inputs "$REPO_ROOT"

build_cache_validate_platform "$PLATFORM" || exit $?

ACR_NAME="${BUILD_ACR:-$BUILD_CACHE_ACR_NAME_DEFAULT}"

# ------------------------------------------------------------
# Resolve source state and the immutable tag before touching ACR.
# ------------------------------------------------------------
if [ "$LOCAL_MODE" -eq 1 ]; then
  local_meta="$(build_cache_local_image_meta "$LOCAL_IMAGE")" || exit $?
  read -r SOURCE_COMMIT WORKTREE_STATE <<< "$local_meta"
  LOCAL_IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$LOCAL_IMAGE")" || exit $?
  if [ "$WORKTREE_STATE" = dirty ] && [ "$ALLOW_DIRTY" -ne 1 ]; then
    echo "build-gateway: publishing a dirty candidate requires --allow-dirty" >&2
    exit 2
  fi
else
  SOURCE_COMMIT="$(git -C "$REPO_ROOT" rev-parse HEAD)"
  WORKTREE_STATE="$(build_cache_check_worktree "$REPO_ROOT" "$ALLOW_DIRTY")"
fi

if [[ -n "${SOURCE_SHA:-}" && ( "$SOURCE_COMMIT" != "$SOURCE_SHA" || "$WORKTREE_STATE" != clean ) ]]; then
  echo "build-gateway: source does not match the selected clean SOURCE_SHA" >&2
  exit 2
fi

if [ -z "$GIT_TAG" ]; then
  if [ "$LOCAL_MODE" -eq 1 ]; then
    GIT_TAG="$SOURCE_COMMIT"
  else
    GIT_TAG="$(git -C "$REPO_ROOT" rev-parse --short=7 "$SOURCE_COMMIT")"
  fi
  if [ "$WORKTREE_STATE" = dirty ]; then GIT_TAG="$GIT_TAG-dirty"; fi
fi
build_cache_validate_publish_tag "$GIT_TAG" "$WORKTREE_STATE"


BUILD_TMP="$(mktemp -d)"
CONTEXT_DIR=""
staging_tag=""
staging_image=""
staging_pushed=0

cleanup_publish() {
  if [ "${staging_pushed:-0}" = 1 ] && [ -n "${staging_tag:-}" ]; then
    az acr repository untag --name "$ACR_NAME" --image "$IMAGE_NAME:$staging_tag" >&2 ||
      echo "build-gateway: could not remove temporary ACR tag $IMAGE_NAME:$staging_tag" >&2
  fi
  if [ -n "${staging_image:-}" ]; then
    docker image rm "$staging_image" >/dev/null 2>&1 || true
  fi
  rm -rf "$BUILD_TMP"
}
trap cleanup_publish EXIT

# ACR uploads the build context asynchronously, so building straight from the
# live gateway/ tree lets edits made during the upload reach the image. Freeze
# the inputs once for the full task.
if [ "$LOCAL_MODE" -eq 0 ]; then
  build_cache_snapshot "$REPO_ROOT" "$SOURCE_COMMIT" "$WORKTREE_STATE" "$BUILD_TMP" >/dev/null || exit $?
  build_cache_python_pin "$BUILD_TMP/context" >/dev/null
  CONTEXT_DIR="$BUILD_TMP/context/$BUILD_CACHE_GATEWAY_SUBDIR"
fi

ACR_HOST="$(build_cache_acr_host)" || exit $?
if [[ ! "$ACR_HOST" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*(:[0-9]+)?$ ]]; then
  echo "build-gateway: invalid ACR login server" >&2
  exit 2
fi
ACR_IMAGE="$ACR_HOST/$IMAGE_NAME:$GIT_TAG"

if [ "$LOCAL_MODE" -eq 1 ]; then
  echo "============================================"
  echo " Gateway publish (local image push)"
  echo "============================================"
  echo " registry : $ACR_HOST"
  echo " image    : $IMAGE_NAME:$GIT_TAG"
  echo " local    : $LOCAL_IMAGE"
  echo " commit   : $SOURCE_COMMIT ($WORKTREE_STATE)"
  echo "============================================"

  az acr login --name "$ACR_NAME"

  # Only this invocation owns the staging tag. All public tags are created
  # from the resulting registry digest, even when local candidates race.
  staging_tag="stage-$( (openssl rand -hex 16 2>/dev/null || date +%s-$$) | head -n 1)"
  staging_image="$ACR_HOST/$IMAGE_NAME:$staging_tag"
  docker tag "$LOCAL_IMAGE_ID" "$staging_image"
  docker push "$staging_image" 2>&1 | tee "$BUILD_TMP/push.log"
  staging_pushed=1
  PUBLISHED_DIGEST="$(awk -v tag="$staging_tag:" '$1 == tag && $2 == "digest:" { print $3 }' "$BUILD_TMP/push.log")"
  if [[ ! "$PUBLISHED_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "build-gateway: push did not return a valid manifest digest" >&2
    exit 1
  fi
  tags=(--tag "$ACR_IMAGE")
  docker buildx imagetools create --prefer-index=false "${tags[@]}" "$ACR_HOST/$IMAGE_NAME@$PUBLISHED_DIGEST"
else
  task=(bash "$SCRIPT_DIR/lib/acr-run.sh" "$ACR_NAME" "$IMAGE_NAME" "$GIT_TAG" --platform "$PLATFORM"
    --file k8s/build-app.yaml --timeout 3600
    --set "revision=$SOURCE_COMMIT" --set "image=$ACR_IMAGE")
  if [ "$REBUILD_CACHE" -eq 1 ]; then task+=(--set refresh=force); fi
  echo "Building $ACR_IMAGE"
  (cd "$CONTEXT_DIR" && exec "${task[@]}" .) > "$BUILD_TMP/acr.digest"
  PUBLISHED_DIGEST="$(cat "$BUILD_TMP/acr.digest")"
fi

if [[ ! "$PUBLISHED_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "build-gateway: publish did not return a manifest digest for $ACR_IMAGE" >&2
  exit 1
fi
echo "Published ${ACR_IMAGE}@$PUBLISHED_DIGEST"
if [ "${GATEWAY_PRINT_PUBLISHED_IMAGE:-0}" = 1 ]; then
  printf '%s@%s\n' "$ACR_IMAGE" "$PUBLISHED_DIGEST" >&3
fi
