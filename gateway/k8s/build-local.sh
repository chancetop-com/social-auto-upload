#!/usr/bin/env bash
# ============================================================
# Gateway local layered image build (local Docker daemon only)
#
# Builds the candidate image from gateway/ using the two-layer cache chain:
#   1. publish-task-gateway-deps:<deps-hash>-<platform>  (Dockerfile target deps)
#   2. publish-task-gateway-candidate:<commit>           (k8s/Dockerfile)
#
# The build context is a snapshot taken after the worktree check (the resolved
# commit for clean trees, tracked and non-ignored files for --allow-dirty), so
# edits made while the build runs cannot reach the image.
#
# Never logs in to a registry, never pulls private remote images, never pushes,
# and never touches Kubernetes.
#
# Usage:
#   ./gateway/k8s/build-local.sh                      # build publish-task-gateway-candidate:<full-sha>
#   ./gateway/k8s/build-local.sh --tag REF            # override final image reference
#   ./gateway/k8s/build-local.sh --allow-dirty        # allow dirty tree (-dirty tag)
#   ./gateway/k8s/build-local.sh --rebuild-cache      # rebuild the dependency layer
#   ./gateway/k8s/build-local.sh --platform linux/amd64
#
# For publishing use ./gateway/k8s/build-gateway.sh, for deployment
# ./gateway/k8s/deploy-gateway.sh. Neither is implied by this script.
# ============================================================
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null || true)"

if [ -z "$REPO_ROOT" ]; then
  echo "build-local: not inside a git work tree: $SCRIPT_DIR" >&2
  exit 2
fi

if [ ! -f "$SCRIPT_DIR/lib/build-cache.sh" ] || [ ! -f "$SCRIPT_DIR/lib/json.sh" ]; then
  echo "build-local: missing helpers under $SCRIPT_DIR/lib" >&2
  exit 2
fi
# shellcheck source=lib/build-cache.sh
. "$SCRIPT_DIR/lib/build-cache.sh"
# shellcheck source=lib/json.sh
. "$SCRIPT_DIR/lib/json.sh"

GATEWAY_DIR="$REPO_ROOT/gateway"
TAG=""
ALLOW_DIRTY=0
REBUILD_CACHE=0
PLATFORM="${DOCKER_DEFAULT_PLATFORM:-$BUILD_CACHE_DEFAULT_PLATFORM}"

while [ $# -gt 0 ]; do
  case "$1" in
    --tag)
      shift
      [ $# -gt 0 ] || { echo "build-local: --tag needs a value" >&2; exit 2; }
      TAG="$1"
      ;;
    --allow-dirty)
      ALLOW_DIRTY=1
      ;;
    --rebuild-cache)
      REBUILD_CACHE=1
      ;;
    --platform)
      shift
      [ $# -gt 0 ] || { echo "build-local: --platform needs a value" >&2; exit 2; }
      PLATFORM="$1"
      ;;
    -h|--help)
      sed -n '2,${/^#/!q;p;}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "build-local: unknown argument: $1" >&2
      exit 2
      ;;
  esac
  shift
done

if [ ! -d "$GATEWAY_DIR" ]; then
  echo "build-local: missing gateway directory: $GATEWAY_DIR" >&2
  exit 2
fi
build_cache_validate_inputs "$REPO_ROOT"

build_cache_validate_platform "$PLATFORM" || exit $?

SOURCE_COMMIT="$(git -C "$REPO_ROOT" rev-parse HEAD)"
SOURCE_REF="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD)"
WORKTREE_STATE="$(build_cache_check_worktree "$REPO_ROOT" "$ALLOW_DIRTY")"

BUILD_TMP="$(mktemp -d)"
provenance_tmp=""
DEPS_REF=""
cleanup_local_build() {
  if [ -n "$DEPS_REF" ]; then docker image rm "$DEPS_REF" >/dev/null 2>&1 || true; fi
  if [ -n "$provenance_tmp" ]; then rm -f "$provenance_tmp"; fi
  rm -rf "$BUILD_TMP"
}
trap cleanup_local_build EXIT

# Freeze the inputs once: the dependency hash, the build contexts and the
# provenance all describe the same snapshot, so edits made while the build runs
# cannot change what gets built.
WORKTREE_DIGEST="$(build_cache_snapshot "$REPO_ROOT" "$SOURCE_COMMIT" "$WORKTREE_STATE" "$BUILD_TMP")" || exit $?
CONTEXT_DIR="$BUILD_TMP/context/$BUILD_CACHE_GATEWAY_SUBDIR"
DEPS_HASH="$(build_cache_deps_hash "$BUILD_TMP/context")"
DEPS_TAG="$(build_cache_deps_tag "$BUILD_TMP/context" "$PLATFORM")"

if [ -z "$TAG" ]; then
  TAG="$BUILD_CACHE_LOCAL_APP_REPO:$SOURCE_COMMIT"
  if [ "$WORKTREE_STATE" = dirty ]; then TAG="$TAG-dirty"; fi
fi
build_cache_validate_tag_syntax "$(build_cache_image_tag "$TAG")" || exit $?

DEPS_IMAGE="$BUILD_CACHE_LOCAL_DEPS_REPO:$DEPS_TAG"

echo "============================================"
echo " Gateway local layered image build"
echo "============================================"
echo " context      : $CONTEXT_DIR (snapshot of $SOURCE_COMMIT)"
echo " image        : $TAG"
echo " commit       : $SOURCE_COMMIT ($WORKTREE_STATE)"
echo " platform     : $PLATFORM"
echo " deps cache   : $DEPS_IMAGE"
if [ "$REBUILD_CACHE" -eq 1 ]; then
  echo " cache mode   : force rebuild (--rebuild-cache, --no-cache on deps)"
fi
echo "============================================"

# ------------------------------------------------------------
# Layer 1: Python dependencies
# ------------------------------------------------------------
DEPS_STATUS=""
if [ "$REBUILD_CACHE" -eq 1 ]; then
  echo "[1/2] Rebuilding dependency layer: $DEPS_IMAGE"
  DEPS_STATUS="rebuilt"
  DOCKER_BUILDKIT=0 docker build --platform "$PLATFORM" --no-cache --pull \
    --file "$CONTEXT_DIR/k8s/Dockerfile" --target deps \
    --tag "$DEPS_IMAGE" "$CONTEXT_DIR"
elif docker image inspect "$DEPS_IMAGE" >/dev/null 2>&1; then
  echo "[1/2] Cache HIT : $DEPS_IMAGE"
  DEPS_STATUS="hit"
else
  echo "[1/2] Cache MISS: building $DEPS_IMAGE"
  DEPS_STATUS="built"
  DOCKER_BUILDKIT=0 docker build --platform "$PLATFORM" \
    --file "$CONTEXT_DIR/k8s/Dockerfile" --target deps \
    --tag "$DEPS_IMAGE" "$CONTEXT_DIR"
fi

# ------------------------------------------------------------
# Layer 2: Application image
# ------------------------------------------------------------
# Local images have no registry digest, and the cache tag is mutable: a
# concurrent --rebuild-cache can retag it between this resolution and the app
# build. Tag the resolved ID once and build from that stable reference so the
# provenance ID is the layer the image actually inherited.
DEPS_IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$DEPS_IMAGE")"
DEPS_REF="$BUILD_CACHE_LOCAL_DEPS_REPO:id-${DEPS_IMAGE_ID#sha256:}-${BUILD_TMP##*/}"
docker tag "$DEPS_IMAGE_ID" "$DEPS_REF" || exit $?

echo "[2/2] Building application image: $TAG"
IMAGE_ID_FILE="$BUILD_TMP/image-id"
build_cache_local_recipe "$CONTEXT_DIR/k8s/Dockerfile" package > "$BUILD_TMP/Dockerfile.app"
DOCKER_BUILDKIT=0 docker build --platform "$PLATFORM" \
  --file "$BUILD_TMP/Dockerfile.app" \
  --build-arg "DEPS_IMAGE=$DEPS_REF" \
  --build-arg "SOURCE_REVISION=$SOURCE_COMMIT" \
  --label "org.opencontainers.image.revision=$SOURCE_COMMIT" \
  --label "io.publish-task-gateway.worktree=$WORKTREE_STATE" \
  --iidfile "$IMAGE_ID_FILE" \
  --tag "$TAG" "$CONTEXT_DIR"

IMAGE_ID="$(cat "$IMAGE_ID_FILE")"
IMAGE_ARCH="$(docker image inspect --format '{{.Architecture}}' "$IMAGE_ID")"
IMAGE_OS="$(docker image inspect --format '{{.Os}}' "$IMAGE_ID")"
GATEWAY_VERSION="$(build_cache_gateway_version "$BUILD_TMP/context")"
PYTHON_IMAGE="$(build_cache_python_image "$BUILD_TMP/context")"

# ------------------------------------------------------------
# Provenance: what was built, from which repository inputs and cache layers.
# The registry digest only exists after a publish, which this script never does.
# ------------------------------------------------------------
PROVENANCE="$SCRIPT_DIR/BUILD_PROVENANCE.json"
provenance_tmp="$(mktemp "$SCRIPT_DIR/.build-provenance.XXXXXXXX")"

{
  printf '{\n'
  printf '  "schemaVersion": 2,\n'
  printf '  "imageTag": "%s",\n' "$(json_escape "$TAG")"
  printf '  "imageId": "%s",\n' "$(json_escape "$IMAGE_ID")"
  printf '  "builtAt": "%s",\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf '  "published": false,\n'
  printf '  "registryDigest": null,\n'
  printf '  "note": "Local candidate image built from a snapshot of gateway/ using the two-layer cache chain. No registry digest exists because nothing was pushed; the image ID is local to this Docker daemon.",\n'
  printf '  "target": { "os": "%s", "architecture": "%s" },\n' \
    "$(json_escape "$IMAGE_OS")" "$(json_escape "$IMAGE_ARCH")"
  printf '  "source": {\n'
  printf '    "commit": "%s",\n' "$(json_escape "$SOURCE_COMMIT")"
  printf '    "ref": "%s",\n' "$(json_escape "$SOURCE_REF")"
  printf '    "worktreeState": "%s",\n' "$(json_escape "$WORKTREE_STATE")"
  if [ -n "$WORKTREE_DIGEST" ]; then
    printf '    "worktreeDigest": "%s",\n' "$(json_escape "$WORKTREE_DIGEST")"
  else
    printf '    "worktreeDigest": null,\n'
  fi
  printf '    "buildContext": "gateway"\n'
  printf '  },\n'
  printf '  "gatewayVersion": "%s",\n' "$(json_escape "$GATEWAY_VERSION")"
  printf '  "cacheLayers": {\n'
  printf '    "depsHash": "%s",\n' "$(json_escape "$DEPS_HASH")"
  printf '    "deps": { "image": "%s", "id": "%s", "cacheStatus": "%s" }\n' \
    "$(json_escape "$DEPS_IMAGE")" "$(json_escape "$DEPS_IMAGE_ID")" "$(json_escape "$DEPS_STATUS")"
  printf '  },\n'
  printf '  "inputs": {\n'
  printf '    "pyproject": { "path": "gateway/pyproject.toml", "sha256": "%s" },\n' \
    "$(build_cache_sha256_file "$CONTEXT_DIR/pyproject.toml")"
  printf '    "dockerfile": { "path": "gateway/k8s/Dockerfile", "sha256": "%s" }\n' \
    "$(build_cache_sha256_file "$CONTEXT_DIR/k8s/Dockerfile")"
  printf '  },\n'
  printf '  "toolchain": { "pythonImage": "%s" }\n' "$(json_escape "$PYTHON_IMAGE")"
  printf '}\n'
} > "$provenance_tmp"
mv -f "$provenance_tmp" "$PROVENANCE"

echo ""
echo "Built $TAG"
echo "Image ID  : $IMAGE_ID"
echo "Provenance: $PROVENANCE"
echo ""
echo "This script did not publish or deploy anything."
echo "Publish: ./gateway/k8s/build-gateway.sh --local $TAG"
echo "Deploy : publish first, then ./gateway/k8s/deploy-gateway.sh --image <published digest-pinned ref>"
