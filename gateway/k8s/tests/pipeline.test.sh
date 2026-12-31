#!/usr/bin/env bash
# ============================================================
# Offline stubbed-CLI fixture tests for the Gateway local build.
#
# Runs entirely inside a throwaway Git repository with stubbed `docker`, `az`,
# and `kubectl` binaries ahead on PATH. Never talks to a real registry,
# cluster, or Docker daemon.
#
# Usage: ./gateway/k8s/tests/pipeline.test.sh
# ============================================================
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
K8S_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd -- "$K8S_DIR/../.." && pwd)"

# shellcheck source=lib/assert.sh
. "$SCRIPT_DIR/lib/assert.sh"
# shellcheck source=lib/fixture.sh
. "$SCRIPT_DIR/lib/fixture.sh"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/gateway-pipeline-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

FIXTURE="$WORK/repo"
setup_gateway_fixture_repo "$FIXTURE" "pipeline test" "$REPO_ROOT"
FIXTURE="$(cd "$FIXTURE" && pwd -P)"
FIXTURE_K8S="$FIXTURE/gateway/k8s"
HEAD="$(git -C "$FIXTURE" rev-parse HEAD)"
DEPS_HASH="$("$FIXTURE_K8S/lib/build-cache.sh" deps-hash --repo "$FIXTURE")"
DEPS_TAG="$DEPS_HASH-linux-amd64"

sha256_hex() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum | awk '{print $1}'
  else
    echo "pipeline test: need shasum or sha256sum" >&2
    exit 2
  fi
}
DEPS_IMAGE_ID="sha256:$(printf '%s' "publish-task-gateway-deps:$DEPS_TAG" | sha256_hex)"

STUB="$WORK/stubs"
mkdir -p "$STUB"
for tool in docker az kubectl; do
  cat > "$STUB/$tool" <<EOF
#!/usr/bin/env bash
exec "$SCRIPT_DIR/lib/stub-cli.sh" "$tool" "\$@"
EOF
  chmod +x "$STUB/$tool"
done

CALLS="$WORK/calls.log"
STATE="$WORK/stub-state"
mkdir -p "$STATE"
: > "$CALLS"

run() {
  PATH="$STUB:$PATH" STUB_CALLS="$CALLS" STUB_STATE="$STATE" "$@"
}

reset_calls() { : > "$CALLS"; }
reset_images() { rm -rf "$STATE/images"; mkdir -p "$STATE/images"; }
build_count() { grep -c '^docker build ' "$CALLS" || true; }

assert_provenance() {
  if python3 -I - "$FIXTURE_K8S/BUILD_PROVENANCE.json" "$HEAD" "$DEPS_HASH" "$1" "$2" <<'PY'
import json
import re
import sys

path, commit, deps_hash, state, cache = sys.argv[1:]
with open(path, encoding="utf-8") as stream:
    build = json.load(stream)
assert build["schemaVersion"] == 2 and build["published"] is False
source = build["source"]
assert source["commit"] == commit and source["worktreeState"] == state
if state == "dirty":
    assert re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source["worktreeDigest"])
else:
    assert source["worktreeDigest"] is None
assert build["cacheLayers"]["depsHash"] == deps_hash
assert build["cacheLayers"]["deps"]["cacheStatus"] == cache
PY
  then
    ok "local build provenance ($1, $2)"
  else
    no "local build provenance ($1, $2)"
  fi
}

# ------------------------------------------------------------
# build-local.sh
# ------------------------------------------------------------
echo ""
echo "build-local.sh: cold local two-layer build"
reset_calls
reset_images
rm -f "$FIXTURE_K8S/BUILD_PROVENANCE.json"

run "$FIXTURE_K8S/build-local.sh" >"$WORK/local-cold.log" 2>&1
rc=$?
assert_eq "build-local cold build exits 0" "$rc" "0"
if [ "$rc" -ne 0 ]; then sed 's/^/       | /' "$WORK/local-cold.log"; fi

assert_eq "cold build runs two docker builds" "$(build_count)" "2"
assert_contains "cold build builds the dependency layer" "$CALLS" "--target deps"
assert_contains "app layer inherits the pinned deps image" "$CALLS" \
  "--build-arg DEPS_IMAGE=publish-task-gateway-deps:id-${DEPS_IMAGE_ID#sha256:}"
assert_contains "the temporary deps pin tag is removed" "$CALLS" \
  "docker image rm publish-task-gateway-deps:id-"
assert_contains "default candidate tag uses the full commit" "$CALLS" \
  "--tag publish-task-gateway-candidate:$HEAD"

assert_not_regex "local build never publishes or deploys" "$CALLS" '^(az |kubectl |docker (login|push|image push) )'
assert_provenance clean built

echo ""
echo "build-local.sh: warm local cache hit"
reset_calls
run "$FIXTURE_K8S/build-local.sh" >"$WORK/local-warm.log" 2>&1
assert_eq "warm build exits 0" "$?" "0"
assert_eq "warm build runs only the application layer" "$(build_count)" "1"
assert_not_contains "warm build skips --target deps" "$CALLS" "--target deps"
assert_provenance clean hit

echo ""
echo "build-local.sh: --rebuild-cache"
reset_calls
run "$FIXTURE_K8S/build-local.sh" --rebuild-cache >"$WORK/local-rebuild.log" 2>&1
assert_eq "rebuild exits 0" "$?" "0"
assert_eq "rebuild runs both layers" "$(build_count)" "2"
assert_contains "rebuild passes --no-cache to the deps layer" "$CALLS" "--no-cache"

echo ""
echo "build-local.sh: dirty worktree guard"
printf '\n# dirty application source\n' >> "$FIXTURE/gateway/sau_gateway/app.py"
run "$FIXTURE_K8S/build-local.sh" >"$WORK/local-dirty.log" 2>&1
assert_eq "dirty build exits 2 without --allow-dirty" "$?" "2"
reset_calls
run "$FIXTURE_K8S/build-local.sh" --allow-dirty >"$WORK/local-dirty-allowed.log" 2>&1
assert_eq "dirty build exits 0 with --allow-dirty" "$?" "0"
assert_contains "dirty build appends -dirty to the tag" "$CALLS" "$HEAD-dirty"
assert_provenance dirty hit
git -C "$FIXTURE" checkout -- gateway/sau_gateway/app.py

echo ""
echo "build-local.sh: --tag accepts full image references"
reset_calls
run "$FIXTURE_K8S/build-local.sh" --tag registry.example:5000/gw >"$WORK/local-tag-port.log" 2>&1
assert_eq "build-local accepts a registry:port reference" "$?" "0"
assert_contains "build-local tags the registry:port reference" "$CALLS" \
  "--tag registry.example:5000/gw"
reset_calls
run "$FIXTURE_K8S/build-local.sh" --tag myrepo/myimg >"$WORK/local-tag-repo.log" 2>&1
assert_eq "build-local accepts an untagged repository reference" "$?" "0"
assert_contains "build-local tags the repository reference" "$CALLS" "--tag myrepo/myimg"

echo ""
echo "build-local.sh: --tag is not a publish"
printf '\n# dirty application source\n' >> "$FIXTURE/gateway/sau_gateway/app.py"
reset_calls
run "$FIXTURE_K8S/build-local.sh" --allow-dirty --tag myrepo/myimg \
  >"$WORK/local-tag-dirty.log" 2>&1
assert_eq "a dirty local build may use an implicit :latest tag" "$?" "0"
assert_contains "a dirty local build still tags the reference" "$CALLS" "--tag myrepo/myimg"
git -C "$FIXTURE" checkout -- gateway/sau_gateway/app.py

report_and_exit "pipeline"
