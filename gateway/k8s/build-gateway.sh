#!/usr/bin/env bash
# ============================================================
# Gateway ACR publish (publish only, never deploys)
#
# Publishes the Gateway image to ACR using the two-layer cache chain:
#   1. ops/publish-task-gateway-web-api-deps:<deps-hash>-<platform>
#   2. app/publish-task-gateway-web-api:<tag> (+ :latest on clean worktree)
#
# Usage:
#   ./gateway/k8s/build-gateway.sh                    # ACR layered build for HEAD
#   ./gateway/k8s/build-gateway.sh <git_tag>          # explicit image tag
#   ./gateway/k8s/build-gateway.sh --allow-dirty      # allow dirty tree (-dirty tag; skips :latest)
#   ./gateway/k8s/build-gateway.sh --rebuild-cache    # force rebuilding the deps cache layer
#   ./gateway/k8s/build-gateway.sh --local <image>    # push a locally built image
#   ./gateway/k8s/build-gateway.sh --platform linux/amd64
#
# Builds upload a snapshot taken after the worktree check (the resolved commit
# for clean trees, tracked and non-ignored files for --allow-dirty), and the
# dependency cache tag is derived from that snapshot, so the cache key and the
# built content always describe the same source. --local and --rebuild-cache
# cannot be combined.
# Set BUILD_ACR / BUILD_ACR_HOST to publish to another registry. Deployment is a
# separate action: ./gateway/k8s/deploy-gateway.sh
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null || true)"

if [ -z "$REPO_ROOT" ]; then
  echo "build-gateway: not inside a git work tree: $SCRIPT_DIR" >&2
  exit 2
fi

# The wrapper captures the exact published reference while keeping progress visible.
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
ALLOW_DIRTY=0
REBUILD_CACHE=0
PLATFORM="${DOCKER_DEFAULT_PLATFORM:-$BUILD_CACHE_DEFAULT_PLATFORM}"

while [ $# -gt 0 ]; do
  case "$1" in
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
build_cache_validate_inputs "$REPO_ROOT"

build_cache_validate_platform "$PLATFORM" || exit $?

ACR_NAME="${BUILD_ACR:-$BUILD_CACHE_ACR_NAME_DEFAULT}"
IMAGE_NAME="$BUILD_CACHE_APP_REPO"
DEPS_CACHE_REPO="$BUILD_CACHE_DEPS_REPO"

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

if [ -z "$GIT_TAG" ]; then
  GIT_TAG="$SOURCE_COMMIT"
  if [ "$WORKTREE_STATE" = dirty ]; then GIT_TAG="$GIT_TAG-dirty"; fi
fi
build_cache_validate_publish_tag "$GIT_TAG" "$WORKTREE_STATE"

PUSH_LATEST=1
if [ "$WORKTREE_STATE" = dirty ] || [ "$GIT_TAG" = latest ]; then PUSH_LATEST=0; fi

ACR_HOST="$(build_cache_acr_host)" || exit $?
if [[ ! "$ACR_HOST" =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*(:[0-9]+)?$ ]]; then
  echo "build-gateway: invalid ACR login server" >&2
  exit 2
fi
ACR_IMAGE="$ACR_HOST/$IMAGE_NAME:$GIT_TAG"

BUILD_TMP="$(mktemp -d)"
ERROR_FILE="$BUILD_TMP/acr-error"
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
# the inputs first, then derive the dependency cache tag from that snapshot so
# the cache key and the built content always describe the same source.
if [ "$LOCAL_MODE" -eq 0 ]; then
  build_cache_snapshot "$REPO_ROOT" "$SOURCE_COMMIT" "$WORKTREE_STATE" "$BUILD_TMP" >/dev/null || exit $?
  CONTEXT_DIR="$BUILD_TMP/context/$BUILD_CACHE_GATEWAY_SUBDIR"
  # The platform suffix keeps one architecture's cache from masking another's.
  DEPS_TAG="$(build_cache_deps_tag "$BUILD_TMP/context" "$PLATFORM")" || exit $?
fi

# Print the manifest digest for an ACR tag, or an empty line on a confirmed
# repository/tag miss. Every other failure stops the publish.
cache_digest() {
  local ref="$1" digest message
  if digest="$(az acr repository show --name "$ACR_NAME" --image "$ref" \
      --query digest --output tsv --only-show-errors 2>"$ERROR_FILE")"; then
    if [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
      printf '%s\n' "$digest"
      return 0
    fi
    echo "build-gateway: invalid manifest digest for $ref" >&2
    return 2
  fi
  message="$(cat "$ERROR_FILE")"
  case "$message" in
    *MANIFEST_UNKNOWN*|*NAME_UNKNOWN*|*"manifest unknown"*|*"repository name not known"*|*"The requested data does not exist."*|*"Error: repository not found"*|*"Error: tag not found"*|*"could not be found"*|*"is not found"*)
      return 0 ;;
  esac
  echo "build-gateway: failed to query $ref: $message" >&2
  return 2
}

if [ "$LOCAL_MODE" -eq 1 ]; then
  echo "============================================"
  echo " Gateway publish (local image push)"
  echo "============================================"
  echo " registry : $ACR_HOST"
  echo " image    : $IMAGE_NAME:$GIT_TAG"
  echo " local    : $LOCAL_IMAGE"
  echo " commit   : $SOURCE_COMMIT ($WORKTREE_STATE)"
  if [ "$PUSH_LATEST" -eq 0 ]; then
    echo " latest   : skipped"
  fi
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
  if [ "$PUSH_LATEST" -eq 1 ]; then tags+=(--tag "$ACR_HOST/$IMAGE_NAME:latest"); fi
  docker buildx imagetools create --prefer-index=false "${tags[@]}" "$ACR_HOST/$IMAGE_NAME@$PUBLISHED_DIGEST"
else
  # ------------------------------------------------------------
  # Layer 1: dependency cache in ACR
  # ------------------------------------------------------------
  az acr login --name "$ACR_NAME"
  DEPS_REF="$DEPS_CACHE_REPO:$DEPS_TAG"
  DEPS_DIGEST=""
  if [ "$REBUILD_CACHE" -eq 0 ]; then
    DEPS_DIGEST="$(cache_digest "$DEPS_REF")" || exit $?
  fi
  if [ -z "$DEPS_DIGEST" ]; then
    echo "Building dependency cache: $DEPS_REF"
    (cd "$CONTEXT_DIR" && az acr build --registry "$ACR_NAME" --platform "$PLATFORM" \
      --image "$DEPS_REF" --file k8s/Dockerfile.deps --timeout 3600 .) >&2
    DEPS_DIGEST="$(cache_digest "$DEPS_REF")" || exit $?
    if [ -z "$DEPS_DIGEST" ]; then
      echo "build-gateway: built $DEPS_REF but could not resolve its manifest" >&2
      exit 1
    fi
  else
    echo "Cache HIT: $DEPS_REF"
  fi

  # ------------------------------------------------------------
  # Layer 2: application image
  # ------------------------------------------------------------
  latest=skip
  if [ "$PUSH_LATEST" -eq 1 ]; then latest=publish; fi
  echo "Building $ACR_IMAGE"
  app_args=(az acr build --registry "$ACR_NAME" --platform "$PLATFORM" \
    --file k8s/Dockerfile --image "$IMAGE_NAME:$GIT_TAG" \
    --build-arg "DEPS_IMAGE=$ACR_HOST/$DEPS_CACHE_REPO@$DEPS_DIGEST" \
    --build-arg "SOURCE_REVISION=$SOURCE_COMMIT" \
    --timeout 3600)
  if [ "$PUSH_LATEST" -eq 1 ]; then
    app_args+=(--image "$IMAGE_NAME:latest")
  fi
  (cd "$CONTEXT_DIR" && "${app_args[@]}" .) >&2
  PUBLISHED_DIGEST="$(cache_digest "$IMAGE_NAME:$GIT_TAG")" || exit $?
  if [ -z "$PUBLISHED_DIGEST" ]; then
    echo "build-gateway: publish did not return a manifest digest for $ACR_IMAGE" >&2
    exit 1
  fi
  echo "latest: $latest"
fi

if [[ ! "$PUBLISHED_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "build-gateway: publish did not return a manifest digest for $ACR_IMAGE" >&2
  exit 1
fi
echo "Published ${ACR_IMAGE}@$PUBLISHED_DIGEST"
if [ "${GATEWAY_PRINT_PUBLISHED_IMAGE:-0}" = 1 ]; then
  printf '%s@%s\n' "$ACR_IMAGE" "$PUBLISHED_DIGEST" >&3
fi
