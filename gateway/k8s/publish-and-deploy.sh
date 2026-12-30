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

build_cache_publish_options "${BASH_SOURCE[0]}" "$@"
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
  publish_source="$(build_cache_publish_source "$REPO_ROOT" "$LOCAL_IMAGE" "$ALLOW_DIRTY" "$GIT_TAG")" || exit $?
  read -r _ _ GIT_TAG _ <<< "$publish_source"
  if [ "$LOCAL_MODE" -eq 0 ]; then build_cache_python_pin "$REPO_ROOT" >/dev/null; fi
  ACR_HOST="$(build_cache_acr_host --offline)" || exit $?
  IMAGE_REF="$ACR_HOST/$IMAGE_NAME:$GIT_TAG"
  echo " publish      : $IMAGE_REF"
  if [ "$LOCAL_MODE" -eq 0 ]; then echo " build        : one ACR task (k8s/Dockerfile), classic Docker builder"; fi
  echo " platform     : $PLATFORM"
  echo "would run: ${PUBLISH_CMD[*]}"
  exit 0
fi

exec "${PUBLISH_CMD[@]}"
