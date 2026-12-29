#!/usr/bin/env bash
# ============================================================
# Offline tests for the Gateway build cache digest and worktree validation.
#
# Never talks to a registry, a cluster, or the Docker daemon.
#
# Usage: ./gateway/k8s/tests/cache-layers.test.sh
# ============================================================
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
K8S_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
REPO_ROOT="$(cd -- "$K8S_DIR/../.." && pwd)"

# shellcheck source=lib/assert.sh
. "$SCRIPT_DIR/lib/assert.sh"
# shellcheck source=lib/fixture.sh
. "$SCRIPT_DIR/lib/fixture.sh"

HELPER="$K8S_DIR/lib/build-cache.sh"

echo "gateway/k8s/lib/build-cache.sh (public CLI contract)"
assert_file "$HELPER" "build-cache.sh exists"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/gateway-cache-layers-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

FIXTURE="$WORK/repo"
setup_gateway_fixture_repo "$FIXTURE" "cache test" "$REPO_ROOT"
FIXTURE="$(cd "$FIXTURE" && pwd -P)"
# Exercise escape directives, continued stage headers and heredoc contents.
awk 'NR == 1 { print "# escape=\\" }
     /^FROM .* AS / {
       split($0, header, " AS ")
       print header[1] " \\\n  AS " header[2]
     }
     !/^FROM .* AS / { print }
     !inserted && /^FROM .* AS deps$/ {
       print "COPY <<EOF /stage-example"; print "FROM scratch AS example"; print "EOF"; inserted = 1
     }' "$FIXTURE/gateway/k8s/Dockerfile" > "$WORK/Dockerfile.syntax"
cp "$WORK/Dockerfile.syntax" "$FIXTURE/gateway/k8s/Dockerfile"
git -C "$FIXTURE" commit -qam "fixture: exercise Dockerfile syntax"
FIXTURE_HEAD="$(git -C "$FIXTURE" rev-parse HEAD)"
FIXTURE_TAG="$(git -C "$FIXTURE" rev-parse --short=7 HEAD)"

# --- deps-hash determinism and invalidation ---
deps_hash_1="$("$HELPER" deps-hash --repo "$FIXTURE" 2>&1)"
deps_hash_rc=$?
deps_hash_2="$("$HELPER" deps-hash --repo "$FIXTURE" 2>&1)"
assert_eq "deps-hash exits 0 on a valid fixture" "$deps_hash_rc" "0"
assert_eq "deps-hash is deterministic across repeated calls" "$deps_hash_1" "$deps_hash_2"
if [[ "$deps_hash_1" =~ ^[0-9a-f]{16}$ ]]; then
  ok "deps-hash is a 16-char lowercase hex digest ($deps_hash_1)"
else
  no "deps-hash is a 16-char lowercase hex digest (got [$deps_hash_1])"
fi

# An image built with a previous migration environment is not reusable.
printf 'alembic==1.13.0\n' > "$FIXTURE/gateway/requirements.lock"
mutated="$("$HELPER" deps-hash --repo "$FIXTURE")"
if [[ "$mutated" =~ ^[0-9a-f]{16}$ && "$mutated" != "$deps_hash_1" ]]; then
  ok "changing the migration dependency lock invalidates the image cache"
else
  no "changing the migration dependency lock invalidates the image cache"
fi
git -C "$FIXTURE" checkout -- gateway/requirements.lock

cp "$FIXTURE/gateway/pyproject.toml" "$WORK/pyproject.orig"
printf '\n# mutating dependency input\n' >> "$FIXTURE/gateway/pyproject.toml"
mutated="$("$HELPER" deps-hash --repo "$FIXTURE" 2>&1)"
if [ "$mutated" != "$deps_hash_1" ]; then
  ok "mutating gateway/pyproject.toml changes deps-hash"
else
  no "mutating gateway/pyproject.toml changes deps-hash"
fi
cp "$WORK/pyproject.orig" "$FIXTURE/gateway/pyproject.toml"

cp "$FIXTURE/gateway/k8s/Dockerfile" "$WORK/Dockerfile.orig"
sed 's/EXPOSE 8080 8081/EXPOSE 8081 8080/' "$WORK/Dockerfile.orig" > "$FIXTURE/gateway/k8s/Dockerfile"
assert_eq "runtime port declaration leaves deps unchanged" "$("$HELPER" deps-hash --repo "$FIXTURE")" "$deps_hash_1"

sed 's/python -m venv/python -m venv --copies/' "$WORK/Dockerfile.orig" > "$FIXTURE/gateway/k8s/Dockerfile"
mutated="$("$HELPER" deps-hash --repo "$FIXTURE" 2>&1)"
if [[ "$mutated" =~ ^[0-9a-f]{16}$ && "$mutated" != "$deps_hash_1" ]]; then
  ok "mutating k8s/Dockerfile changes deps-hash"
else
  no "mutating k8s/Dockerfile changes deps-hash"
fi
cp "$WORK/Dockerfile.orig" "$FIXTURE/gateway/k8s/Dockerfile"

git -C "$FIXTURE" checkout -- gateway/sau_gateway/app.py 2>/dev/null || true
printf '\n# application source edit\n' >> "$FIXTURE/gateway/sau_gateway/app.py"
mutated="$("$HELPER" deps-hash --repo "$FIXTURE" 2>&1)"
assert_eq "mutating application source leaves deps-hash unchanged" "$mutated" "$deps_hash_1"
git -C "$FIXTURE" checkout -- gateway/sau_gateway/app.py

# --- platform-tagged cache key ---
tag_amd64="$("$HELPER" deps-tag --repo "$FIXTURE" --platform linux/amd64)"
tag_arm64="$("$HELPER" deps-tag --repo "$FIXTURE" --platform linux/arm64)"
assert_eq "deps-tag appends the platform to the deps hash" "$tag_amd64" "$deps_hash_1-linux-amd64"
if [ "$tag_amd64" != "$tag_arm64" ]; then
  ok "deps-tag differs per platform ($tag_amd64 vs $tag_arm64)"
else
  no "deps-tag differs per platform (both [$tag_amd64])"
fi

# --- registry resolution ---
assert_eq "acr-host defaults to the dev registry" "$("$HELPER" acr-host)" "fbrdevacr.azurecr.io"
assert_eq "acr-host honours BUILD_ACR_HOST" \
  "$(BUILD_ACR_HOST=registry.example.test "$HELPER" acr-host)" "registry.example.test"
assert_eq "acr-host --offline names a non-default registry without calling az" \
  "$(BUILD_ACR=otherregistry "$HELPER" acr-host --offline)" "<login server for otherregistry>"

# --- pinned toolchain metadata ---
expected_pin="$(grep -oE 'sha256:[0-9a-f]{64}' "$FIXTURE/gateway/k8s/Dockerfile" | head -n 1)"
assert_eq "python-pin reports the pinned Python base digest" "$("$HELPER" python-pin --repo "$FIXTURE")" "$expected_pin"

expected_version="$(awk -F'"' '/^version = / { print $2; exit }' "$FIXTURE/gateway/pyproject.toml")"
assert_eq "gateway-version reports the packaged version" "$("$HELPER" gateway-version --repo "$FIXTURE")" "$expected_version"

# --- required input validation ---
"$HELPER" validate-inputs --repo "$FIXTURE" >/dev/null 2>&1
assert_eq "validate-inputs exits 0 when all required files exist" "$?" "0"
"$HELPER" validate-inputs --repo "$REPO_ROOT" >/dev/null 2>&1
assert_eq "validate-inputs exits 0 on the real repository root" "$?" "0"

rm -f "$FIXTURE/gateway/sau_gateway/database.py"
"$HELPER" validate-inputs --repo "$FIXTURE" >/dev/null 2>&1
assert_eq "validate-inputs exits 1 when a required file is missing" "$?" "1"
git -C "$FIXTURE" checkout -- gateway/sau_gateway/database.py

# --- worktree guard and default tag ---
assert_eq "check-worktree reports clean" "$("$HELPER" check-worktree --repo "$FIXTURE")" "clean"
assert_eq "default-tag is the requested short HEAD commit" "$("$HELPER" default-tag --repo "$FIXTURE")" "$FIXTURE_TAG"

printf '\n# dirty\n' >> "$FIXTURE/gateway/sau_gateway/app.py"
"$HELPER" check-worktree --repo "$FIXTURE" >/dev/null 2>&1
assert_eq "check-worktree exits 2 on a dirty tree without --allow-dirty" "$?" "2"
assert_eq "check-worktree accepts a dirty tree with --allow-dirty" \
  "$("$HELPER" check-worktree --repo "$FIXTURE" --allow-dirty)" "dirty"
"$HELPER" default-tag --repo "$FIXTURE" >/dev/null 2>&1
assert_eq "default-tag exits 2 on a dirty tree without --allow-dirty" "$?" "2"
assert_eq "default-tag appends -dirty when allowed" \
  "$("$HELPER" default-tag --repo "$FIXTURE" --allow-dirty)" "$FIXTURE_TAG-dirty"
git -C "$FIXTURE" checkout -- gateway/sau_gateway/app.py

# --- publish tag validation (sourced helper) ---
# shellcheck source=lib/build-cache.sh
. "$FIXTURE/gateway/k8s/lib/build-cache.sh"
build_cache_validate_publish_tag latest dirty >/dev/null 2>&1
assert_eq "a dirty build cannot publish latest" "$?" "2"
build_cache_validate_publish_tag latest clean >/dev/null 2>&1
assert_eq "a clean build may publish latest" "$?" "0"
build_cache_validate_publish_tag 'bad tag' clean >/dev/null 2>&1
assert_eq "invalid image tags are rejected" "$?" "2"
build_cache_validate_tag_syntax latest >/dev/null 2>&1
assert_eq "tag syntax ignores publish-only rules" "$?" "0"
build_cache_validate_tag_syntax 'bad tag' >/dev/null 2>&1
assert_eq "tag syntax rejects invalid tags" "$?" "2"
build_cache_validate_platform linux/arm64 >/dev/null 2>&1
assert_eq "a valid target platform is accepted" "$?" "0"
build_cache_validate_platform linux >/dev/null 2>&1
assert_eq "an invalid target platform is rejected" "$?" "2"

# --- effective image tag ---
assert_eq "image-tag reads an explicit tag" \
  "$(build_cache_image_tag 'registry.example:5000/app:dev')" "dev"
assert_eq "image-tag ignores a registry port" \
  "$(build_cache_image_tag 'registry.example:5000/app')" "latest"
assert_eq "image-tag defaults a bare repository name" "$(build_cache_image_tag 'app')" "latest"
build_cache_image_tag 'app@sha256:00' >/dev/null 2>&1
assert_eq "image-tag rejects a digest reference" "$?" "2"

# --- source snapshots ---
mkdir -p "$WORK/snap-clean"
clean_digest="$(build_cache_snapshot "$FIXTURE" "$FIXTURE_HEAD" clean "$WORK/snap-clean")"
assert_eq "a clean snapshot succeeds" "$?" "0"
assert_eq "a clean snapshot prints no worktree digest" "$clean_digest" ""
assert_file "$WORK/snap-clean/context/gateway/pyproject.toml" \
  "a clean snapshot contains pyproject.toml"
assert_file "$WORK/snap-clean/context/gateway/k8s/Dockerfile" \
  "a clean snapshot contains the application Dockerfile"
if [ -e "$WORK/snap-clean/context/.gitignore" ]; then
  no "a clean snapshot is limited to gateway/ (found .gitignore)"
else
  ok "a clean snapshot is limited to gateway/"
fi

printf '\n# dirty snapshot marker\n' >> "$FIXTURE/gateway/sau_gateway/app.py"
mkdir -p "$WORK/snap-dirty"
dirty_digest="$(build_cache_snapshot "$FIXTURE" "$FIXTURE_HEAD" dirty "$WORK/snap-dirty")"
assert_eq "a dirty snapshot succeeds" "$?" "0"
if [[ "$dirty_digest" =~ ^[0-9a-f]{40}$ || "$dirty_digest" =~ ^[0-9a-f]{64}$ ]]; then
  ok "a dirty snapshot prints a Git tree digest ($dirty_digest)"
else
  no "a dirty snapshot prints a Git tree digest (got [$dirty_digest])"
fi
assert_contains "a dirty snapshot captures uncommitted edits" \
  "$WORK/snap-dirty/context/gateway/sau_gateway/app.py" "# dirty snapshot marker"
git -C "$FIXTURE" checkout -- gateway/sau_gateway/app.py

report_and_exit "cache-layers"
