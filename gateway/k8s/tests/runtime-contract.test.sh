#!/usr/bin/env bash
# ============================================================
# Static runtime-contract checks for the Gateway image layers and scripts.
#
# Never talks to a registry, a cluster or the Docker daemon.
#
# Usage: ./gateway/k8s/tests/runtime-contract.test.sh
# ============================================================
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
K8S_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
GATEWAY_DIR="$(cd -- "$K8S_DIR/.." && pwd)"

# shellcheck source=lib/assert.sh
. "$SCRIPT_DIR/lib/assert.sh"

DOCKERFILE="$K8S_DIR/Dockerfile"
DOCKERFILE_DEPS="$K8S_DIR/Dockerfile.deps"
STANDALONE="$GATEWAY_DIR/Dockerfile"
DOCKERIGNORE="$GATEWAY_DIR/.dockerignore"
BUILD_LOCAL="$K8S_DIR/build-local.sh"
BUILD_GATEWAY="$K8S_DIR/build-gateway.sh"
DEPLOY="$K8S_DIR/deploy-gateway.sh"

echo "Gateway image layers"
assert_regex "Dockerfile.deps pins the Python base by digest" "$DOCKERFILE_DEPS" \
  '^ARG PYTHON_IMAGE=python:[0-9.]+-slim-bookworm@sha256:[0-9a-f]{64}$'
assert_regex "Dockerfile.deps installs the project dependencies" "$DOCKERFILE_DEPS" \
  'pip install --no-cache-dir \.'
assert_contains "Dockerfile.deps discards the build tree" "$DOCKERFILE_DEPS" "&& rm -rf /build"
assert_regex "application layer inherits DEPS_IMAGE" "$DOCKERFILE" \
  '^FROM[[:space:]]+\$\{DEPS_IMAGE\}'
assert_contains "application layer reinstalls only the project" "$DOCKERFILE" \
  "pip install --no-cache-dir --no-deps --force-reinstall ."
assert_contains "application layer removes the build source" "$DOCKERFILE" "rm -rf /build"
assert_contains "application layer rebuilds /build from scratch" "$DOCKERFILE" \
  "RUN rm -rf /build && mkdir -p /build"
assert_contains "application layer uses the non-root UID" "$DOCKERFILE" "USER 65532:65532"
assert_contains "application layer exposes both Gateway ports" "$DOCKERFILE" "EXPOSE 8080 8081"
assert_contains "application layer runs the packaged entrypoint" "$DOCKERFILE" \
  'ENTRYPOINT ["publish-task-gateway-web-api"]'
assert_contains "application layer defaults to serve" "$DOCKERFILE" 'CMD ["serve"]'
assert_contains "application layer records the source revision" "$DOCKERFILE" \
  "org.opencontainers.image.revision=\$SOURCE_REVISION"

echo "standalone image parity"
assert_contains "standalone image uses the same UID" "$STANDALONE" "USER 65532:65532"
assert_contains "standalone image exposes both Gateway ports" "$STANDALONE" "EXPOSE 8080 8081"
assert_contains "standalone image runs the packaged entrypoint" "$STANDALONE" \
  'ENTRYPOINT ["publish-task-gateway-web-api"]'
assert_contains "standalone image defaults to serve" "$STANDALONE" 'CMD ["serve"]'

echo "build context"
assert_contains ".dockerignore keeps the cached deps Dockerfile" "$DOCKERIGNORE" "!k8s/Dockerfile.deps"
assert_contains ".dockerignore keeps the application Dockerfile" "$DOCKERIGNORE" "!k8s/Dockerfile"

echo "action separation"
assert_not_regex "build-local never pushes or deploys" "$BUILD_LOCAL" \
  '^[[:space:]]*(az |kubectl |docker (push|login))'
assert_not_regex "build-gateway never deploys" "$BUILD_GATEWAY" 'kubectl'
assert_not_regex "deploy-gateway never builds or publishes" "$DEPLOY" \
  '^[[:space:]]*(docker build|az acr (build|login))'

echo "help text"
HELP_TMP="$(mktemp)"
"$DEPLOY" --help > "$HELP_TMP" 2>&1
assert_contains "deploy help documents --deployment" "$HELP_TMP" "--deployment"
assert_contains "deploy help documents --container" "$HELP_TMP" "--container"
assert_contains "deploy help documents --dry-run" "$HELP_TMP" "--dry-run"
assert_contains "deploy help documents --allow-missing-provision" "$HELP_TMP" \
  "--allow-missing-provision"
"$BUILD_GATEWAY" --help > "$HELP_TMP" 2>&1
assert_contains "publish help documents the platform-tagged deps cache" "$HELP_TMP" \
  "deps-hash>-<platform>"
"$K8S_DIR/publish-and-deploy.sh" --help > "$HELP_TMP" 2>&1
assert_contains "wrapper help documents --container" "$HELP_TMP" "--container"
assert_contains "wrapper help documents --timeout" "$HELP_TMP" "--timeout"
rm -f "$HELP_TMP"

report_and_exit "runtime-contract"
