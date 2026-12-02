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
DOCKERIGNORE="$GATEWAY_DIR/.dockerignore"
BUILD_LOCAL="$K8S_DIR/build-local.sh"
BUILD_GATEWAY="$K8S_DIR/build-gateway.sh"
DEPLOY="$K8S_DIR/deploy-gateway.sh"

echo "Gateway image layers"
assert_regex "Dockerfile pins the Python base by digest" "$DOCKERFILE" \
  '^ARG PYTHON_IMAGE=python:[0-9.]+-slim-bookworm@sha256:[0-9a-f]{64}$'
assert_contains "cloud dependencies are an internal stage" "$DOCKERFILE" 'ARG DEPS_IMAGE=deps'
assert_contains "runtime gets the packaged environment" "$DOCKERFILE" 'COPY --from=package /opt/gateway /opt/gateway'
assert_contains "application install uses the installed dependencies" "$DOCKERFILE" 'pip install --no-cache-dir --no-deps .'
assert_contains "application layer uses the non-root UID" "$DOCKERFILE" "USER 65532:65532"
assert_contains "application layer exposes both Gateway ports" "$DOCKERFILE" "EXPOSE 8080 8081"
assert_contains "application layer runs the packaged entrypoint" "$DOCKERFILE" \
  'ENTRYPOINT ["publish-task-gateway-web-api"]'
assert_contains "application layer defaults to serve" "$DOCKERFILE" 'CMD ["serve"]'
assert_contains "application layer records the source revision" "$DOCKERFILE" \
  "org.opencontainers.image.revision=\$SOURCE_REVISION"

echo "build context"
assert_contains ".dockerignore keeps the ACR task" "$DOCKERIGNORE" "!k8s/build-app.yaml"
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
assert_contains "publish help documents one final image" "$HELP_TMP" \
  "one ACR task"
"$K8S_DIR/publish-and-deploy.sh" --help > "$HELP_TMP" 2>&1
assert_contains "wrapper help documents --container" "$HELP_TMP" "--container"
assert_contains "wrapper help documents --timeout" "$HELP_TMP" "--timeout"
rm -f "$HELP_TMP"

report_and_exit "runtime-contract"
