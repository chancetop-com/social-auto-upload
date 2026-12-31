#!/usr/bin/env bash
# ============================================================
# Static runtime-contract checks for the Gateway image layers.
#
# Never talks to a registry, a cluster or the Docker daemon.
#
# Usage: ./gateway/k8s/tests/runtime-contract.test.sh
# ============================================================
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
K8S_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"

# shellcheck source=lib/assert.sh
. "$SCRIPT_DIR/lib/assert.sh"

for recipe in Dockerfile jenkins/Dockerfile; do
  dockerfile="$K8S_DIR/$recipe"
  echo "Gateway runtime from $recipe"
  assert_regex "Python 3.11 base pinned by digest" "$dockerfile" \
    '^ARG PYTHON_IMAGE=python:3\.11-slim-bookworm@sha256:[0-9a-f]{64}$'
  assert_contains "runtime gets the packaged environment" "$dockerfile" 'COPY --from=package /opt/gateway /opt/gateway'
  assert_contains "application layer uses the non-root UID" "$dockerfile" "USER 65532:65532"
  assert_contains "application layer exposes both Gateway ports" "$dockerfile" "EXPOSE 8080 8081"
  assert_contains "application layer runs the packaged entrypoint" "$dockerfile" \
    'ENTRYPOINT ["publish-task-gateway-web-api"]'
  assert_contains "application layer defaults to serve" "$dockerfile" 'CMD ["serve"]'
done

assert_contains "manual build keeps its dependency stage" "$K8S_DIR/Dockerfile" 'ARG DEPS_IMAGE=deps'
assert_contains "manual build installs the generated lock" "$K8S_DIR/Dockerfile" '--require-hashes -r requirements.lock'
assert_contains "manual build records the source revision" "$K8S_DIR/Dockerfile" \
  "org.opencontainers.image.revision=\$SOURCE_REVISION"
assert_contains "ACR installs offline" "$K8S_DIR/jenkins/Dockerfile" '--no-index --find-links=/wheelhouse'
assert_eq "one dependency check during image assembly" "$(grep -c 'pip check' "$K8S_DIR/jenkins/Dockerfile")" 1
assert_not_contains "packaging does not repeat the image dependency check" "$K8S_DIR/jenkins/build.sh" 'pip check'

report_and_exit "runtime-contract"
