#!/usr/bin/env bash
# ============================================================
# Offline stubbed-CLI fixture tests for the Gateway local build, ACR publish,
# deploy and publish-and-deploy pipeline.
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
reset_acr() { rm -rf "$STATE/acr"; mkdir -p "$STATE/acr"; }
build_count() { grep -c '^docker build ' "$CALLS" || true; }
acr_build_count() { grep -Ec '^az acr (build|run) ' "$CALLS" || true; }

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

# ------------------------------------------------------------
# build-gateway.sh
# ------------------------------------------------------------
echo ""
echo "build-gateway.sh: cold ACR publish"
short="$(git -C "$FIXTURE" rev-parse --short=7 HEAD)"
reset_calls
reset_acr
run "$FIXTURE_K8S/build-gateway.sh" --namespace dev >"$WORK/acr-cold.log" 2>&1
rc=$?
assert_eq "cold ACR publish exits 0" "$rc" "0"
if [ "$rc" -ne 0 ]; then sed 's/^/       | /' "$WORK/acr-cold.log"; fi

assert_not_regex "publish skips intermediate repositories" "$CALLS" 'ops/|^az acr (build|repository) '
assert_contains "publish builds the application tag" "$CALLS" "--set image=fbrdevacr.azurecr.io/app/publish-task-gateway-web-api:$short"
assert_not_contains "clean publish skips latest" "$CALLS" "--set latestImage=fbrdevacr.azurecr.io/app/publish-task-gateway-web-api:latest"
assert_contains "publish prints the digest-pinned reference" "$WORK/acr-cold.log" \
  "Published fbrdevacr.azurecr.io/app/publish-task-gateway-web-api:$short@sha256:"
assert_eq "cold ACR publish submits one task" "$(acr_build_count)" "1"
assert_not_regex "publish never deploys" "$CALLS" '^kubectl '

publish_context="$(awk '/^acr-build-context / { print $2; exit }' "$CALLS")"
case "$publish_context" in
  "$FIXTURE"/*) no "publish builds from a snapshot, not the live worktree (got $publish_context)" ;;
  */gateway) ok "publish builds from a snapshot, not the live worktree" ;;
  *) no "publish builds from a snapshot, not the live worktree (got [$publish_context])" ;;
esac

echo ""
echo "Gateway Jenkins candidates use separate repositories for the same short tag"
for target in dev uat; do
  prefix=app
  if [ "$target" = uat ]; then prefix=uat/app; fi
  short="$(git -C "$FIXTURE" rev-parse --short=7 HEAD)"
  ref="fbrdevacr.azurecr.io/$prefix/publish-task-gateway-web-api:$short"
  reset_calls
  GATEWAY_PRINT_PUBLISHED_IMAGE=1 run "$FIXTURE_K8S/build-gateway.sh" --namespace "$target" \
    >"$WORK/reference" 2>"$WORK/build.log"
  assert_eq "$target builds once" "$(acr_build_count)" 1
  assert_eq "$target returns its task's immutable image" "$(cat "$WORK/reference")" "$ref@sha256:$(printf %s "$ref" | sha256_hex)"
  assert_contains "$target records full source" "$CALLS" "--set revision=$HEAD"
  assert_not_regex "$target avoids shared tags, deployments and local Docker" "$CALLS" ':latest|^kubectl |^docker '
done
reset_calls
run "$FIXTURE_K8S/build-gateway.sh" >"$WORK/no-target.log" 2>&1
assert_eq "publishing requires an explicit environment" "$?" 2
assert_eq "no build with implicit environment" "$(cat "$CALLS")" ""
reset_calls
SOURCE_SHA="$(printf '%040d' 1)" run "$FIXTURE_K8S/build-gateway.sh" --namespace uat "$short" \
  >"$WORK/stale-source.log" 2>&1
assert_eq "checkout moved after source selection" "$?" 2
assert_eq "no publish after source mismatch" "$(acr_build_count)" 0

for mode in checkout candidate; do
  source_args=(--platform linux/amd64)
  if [ "$mode" = candidate ]; then source_args=(--local "publish-task-gateway-candidate:$HEAD"); fi
  reset_calls
  SOURCE_SHA="$(printf '%040d' 1)" run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace uat --dry-run \
    "${source_args[@]}" >"$WORK/stale-preview.log" 2>&1
  assert_eq "$mode preview rejects a mismatched selected source" "$?" 2
  assert_contains "$mode explains the source mismatch" "$WORK/stale-preview.log" "SOURCE_SHA"
  assert_not_contains "$mode offers no stale publish plan" "$WORK/stale-preview.log" "would run"
  assert_not_regex "$mode preview makes no external calls" "$CALLS" '^(az|kubectl|docker push) '
done
reset_calls
SOURCE_SHA="$HEAD" run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace uat --dry-run \
  >"$WORK/matching-preview.log" 2>&1
assert_eq "matching checkout can be previewed" "$?" 0
assert_contains "checkout preview uses the exact publish tag" "$WORK/matching-preview.log" "publish      : $ref"
assert_eq "preview remains offline" "$(cat "$CALLS")" ""

echo "build-gateway.sh: platform and rebuild"
reset_calls
run "$FIXTURE_K8S/build-gateway.sh" --namespace dev --platform linux/arm64 --rebuild-cache >"$WORK/acr-rebuild.log" 2>&1
assert_eq "forced rebuild succeeds" "$?" 0
assert_eq "forced rebuild submits one task" "$(acr_build_count)" 1
assert_contains "requested platform reaches ACR" "$CALLS" "--platform linux/arm64"
assert_contains "forced rebuild reaches task" "$CALLS" "--set refresh=force"

for status in Running Succeeded Failed; do
  : > "$CALLS"
  # Put the publisher in its own process group, as in an interactive terminal.
  (set -m; STUB_INTERRUPT_STATUS="$status" run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev) >"$WORK/interrupt.log" 2>&1
  assert_eq "interrupt during $status exits the publisher" "$?" 130
  if [ "$status" = Running ]; then
    assert_regex "interrupt cancels only this run" "$CALLS" '^az acr task cancel-run --registry [^ ]+ --run-id test42 '
  else
    assert_not_regex "interrupt skips a $status run" "$CALLS" '^az acr task cancel-run '
  fi
  assert_not_regex "interrupt stops before rollout" "$CALLS" '^kubectl '
done

for failure in STUB_TASK_FAIL=1 STUB_TASK_DIGEST=invalid; do
  reset_calls
  export "$failure"
  run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev >"$WORK/acr-failed.log" 2>&1
  assert_eq "$failure fails publish" "$?" 1
  assert_not_regex "$failure skips rollout" "$CALLS" '^kubectl '
  unset "${failure%%=*}"
done

echo ""
echo "build-gateway.sh: dirty worktree guard"
printf '\n# dirty application source\n' >> "$FIXTURE/gateway/sau_gateway/app.py"
run "$FIXTURE_K8S/build-gateway.sh" --namespace dev >"$WORK/acr-dirty.log" 2>&1
assert_eq "dirty ACR publish exits 2 without --allow-dirty" "$?" "2"
reset_calls
run "$FIXTURE_K8S/build-gateway.sh" --namespace dev --allow-dirty >"$WORK/acr-dirty-allowed.log" 2>&1
assert_eq "dirty ACR publish exits 0 with --allow-dirty" "$?" "0"
assert_contains "dirty publish tags the image -dirty" "$WORK/acr-dirty-allowed.log" "$short-dirty"
assert_not_contains "dirty publish never pushes latest" "$CALLS" "app/publish-task-gateway-web-api:latest"
git -C "$FIXTURE" checkout -- gateway/sau_gateway/app.py

echo ""
echo "build-gateway.sh: --local image promotion"
reset_calls
run "$FIXTURE_K8S/build-local.sh" >/dev/null 2>&1
run "$FIXTURE_K8S/build-gateway.sh" --namespace dev --local "publish-task-gateway-candidate:$HEAD" >"$WORK/acr-local.log" 2>&1
rc=$?
assert_eq "local promotion exits 0" "$rc" "0"
if [ "$rc" -ne 0 ]; then sed 's/^/       | /' "$WORK/acr-local.log"; fi
assert_contains "local promotion pushes a staging tag" "$CALLS" \
  "docker push fbrdevacr.azurecr.io/app/publish-task-gateway-web-api:stage-"
assert_contains "local promotion retags the registry digest" "$CALLS" "docker buildx imagetools create"
assert_contains "local promotion creates the release tag" "$CALLS" \
  "--tag fbrdevacr.azurecr.io/app/publish-task-gateway-web-api:$HEAD"
assert_not_contains "clean local promotion skips latest" "$CALLS" \
  "--tag fbrdevacr.azurecr.io/app/publish-task-gateway-web-api:latest"
assert_contains "local promotion prints the digest" "$WORK/acr-local.log" "@sha256:"
assert_contains "local promotion removes the staging tag" "$CALLS" "az acr repository untag"

echo ""
echo "build-gateway.sh: --local requires build-local provenance labels"
run env DOCKER_BUILDKIT=0 docker build --label "org.opencontainers.image.revision=$HEAD" \
  --file "$FIXTURE/gateway/k8s/Dockerfile" \
  --tag gw-unlabeled:1 "$FIXTURE/gateway" >/dev/null 2>&1
reset_calls
run "$FIXTURE_K8S/build-gateway.sh" --namespace dev --local gw-unlabeled:1 >"$WORK/acr-local-unlabeled.log" 2>&1
assert_eq "an image without a worktree label is rejected" "$?" "2"
assert_contains "the rejection names the missing worktree label" \
  "$WORK/acr-local-unlabeled.log" "carries no worktree label"
assert_not_contains "an unlabeled image never pushes latest" "$CALLS" \
  "app/publish-task-gateway-web-api:latest"

echo ""
echo "build-gateway.sh: --local dirty candidate guard"
printf '\n# dirty application source\n' >> "$FIXTURE/gateway/sau_gateway/app.py"
run "$FIXTURE_K8S/build-local.sh" --allow-dirty >/dev/null 2>&1
reset_calls
run "$FIXTURE_K8S/build-gateway.sh" --namespace dev --local "publish-task-gateway-candidate:$HEAD-dirty" \
  >"$WORK/acr-local-dirty.log" 2>&1
assert_eq "publishing a dirty candidate needs --allow-dirty" "$?" "2"
assert_contains "the dirty rejection explains itself" "$WORK/acr-local-dirty.log" \
  "publishing a dirty candidate requires --allow-dirty"
reset_calls
SOURCE_SHA="$HEAD" run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev --dry-run \
  --local "publish-task-gateway-candidate:$HEAD-dirty" --allow-dirty >"$WORK/dirty-preview.log" 2>&1
assert_eq "matching SHA still rejects a dirty candidate preview" "$?" 2
assert_contains "a dirty candidate cannot satisfy SOURCE_SHA" "$WORK/dirty-preview.log" "SOURCE_SHA"
run "$FIXTURE_K8S/build-gateway.sh" --namespace dev --local "publish-task-gateway-candidate:$HEAD-dirty" \
  --allow-dirty >"$WORK/acr-local-dirty-allowed.log" 2>&1
assert_eq "a dirty candidate publishes with --allow-dirty" "$?" "0"
assert_contains "a dirty candidate keeps the -dirty tag" "$WORK/acr-local-dirty-allowed.log" "$HEAD-dirty"
assert_not_contains "a dirty candidate never pushes latest" "$CALLS" \
  "app/publish-task-gateway-web-api:latest"
git -C "$FIXTURE" checkout -- gateway/sau_gateway/app.py

echo ""
echo "build-gateway.sh: --local rejects --rebuild-cache"
run "$FIXTURE_K8S/build-gateway.sh" --namespace dev --local "publish-task-gateway-candidate:$HEAD" --rebuild-cache \
  >"$WORK/acr-local-rebuild.log" 2>&1
assert_eq "--local --rebuild-cache exits 2" "$?" "2"
assert_contains "--local --rebuild-cache explains the rejection" "$WORK/acr-local-rebuild.log" \
  "rebuild with build-local.sh --rebuild-cache"

# ------------------------------------------------------------
# deploy-gateway.sh
# ------------------------------------------------------------
DEPLOY_IMAGE="fbrdevacr.azurecr.io/app/publish-task-gateway-web-api:1a2b3c4@sha256:$(printf 'deploy' | sha256_hex)"

echo ""
echo "deploy-gateway.sh: only the existing main container, with no rollout wait"
name=publish-task-gateway-web-api
for target in dev uat; do
  image="$DEPLOY_IMAGE"
  if [ "$target" = uat ]; then image="fbrdevacr.azurecr.io/uat/app/publish-task-gateway-web-api:1a2b3c4@sha256:$(printf deploy | sha256_hex)"; fi
  args=(--image "$image" --context FBRDevAKSCluster --namespace "$target")
  reset_calls
  run "$FIXTURE_K8S/deploy-gateway.sh" "${args[@]}" --dry-run >"$WORK/preview.log" 2>&1
  assert_eq "$target previews the image update" "$?" 0
  assert_eq "$target preview makes no cluster calls" "$(cat "$CALLS")" ""

  run "$FIXTURE_K8S/deploy-gateway.sh" "${args[@]}" >"$WORK/deploy.log" 2>&1
  assert_eq "$target updates an existing gateway without a provisioning container" "$?" 0
  assert_eq "$target ends with just the main image update" "$(tail -n 1 "$CALLS")" \
    "kubectl --context FBRDevAKSCluster --namespace $target set image deployment/$name $name=$image"
  assert_contains "$target preview matches the requested update" "$WORK/preview.log" "$(tail -n 1 "$CALLS")"
  assert_not_regex "$target skips patches, waits and other workloads" "$CALLS" ' patch | rollout | get pods |initContainers'

  STUB_SET_IMAGE_STATUS=37 run "$FIXTURE_K8S/deploy-gateway.sh" "${args[@]}" >"$WORK/deploy-rejected.log" 2>&1
  assert_eq "$target propagates the failed image update" "$?" 37

  reset_calls
  STUB_KUBECTL_MISSING=1 run "$FIXTURE_K8S/deploy-gateway.sh" "${args[@]}" >"$WORK/deploy-missing.log" 2>&1
  assert_eq "$target fails if deployment is absent" "$?" 2
  assert_not_regex "$target never provisions a missing deployment" "$CALLS" ' create | apply | set image | patch '
done

mkdir -p "$STATE/kubectl"
printf 'some-other-container\n' > "$STATE/kubectl/containers"
reset_calls
run "$FIXTURE_K8S/deploy-gateway.sh" "${args[@]}" >"$WORK/deploy-bad-container.log" 2>&1
assert_eq "deploy fails when the server container is absent" "$?" 2
assert_contains "deploy names the missing container" "$WORK/deploy-bad-container.log" \
  "has no container named publish-task-gateway-web-api"
assert_not_regex "deploy never creates a missing container" "$CALLS" ' set image | patch '
rm -f "$STATE/kubectl/containers"

# ------------------------------------------------------------
echo "deploy-gateway.sh: reject mixed, implicit or mutable targets before accessing the cluster"
for invalid in '--namespace uat --context FBRDevAKSCluster' '--namespace dev' '--context FBRDevAKSCluster' \
  '--namespace staging --context FBRDevAKSCluster' '--namespace dev --context FBRDevAKSCluster --allow-missing-provision'; do
  reset_calls
  run "$FIXTURE_K8S/deploy-gateway.sh" --image "$DEPLOY_IMAGE" $invalid >"$WORK/bad-target.log" 2>&1
  assert_eq "reject $invalid" "$?" 2
  assert_eq "no cluster access for $invalid" "$(cat "$CALLS")" ""
done
reset_calls
run "$FIXTURE_K8S/deploy-gateway.sh" --namespace dev --context FBRDevAKSCluster \
  --image "${DEPLOY_IMAGE%@*}" >"$WORK/mutable.log" 2>&1
assert_eq "reject tag-only image" "$?" 2
assert_eq "no cluster access for tag-only image" "$(cat "$CALLS")" ""

# ------------------------------------------------------------
# publish-and-deploy.sh
# ------------------------------------------------------------
echo ""
echo "Gateway deployment commands reject missing context values"
for invalid in missing empty flag; do
  case $invalid in
    missing) set -- --context ;;
    empty) set -- --context "" ;;
    flag) set -- --context --deploy ;;
  esac
  reset_calls
  run "$FIXTURE_K8S/deploy-gateway.sh" --image "$DEPLOY_IMAGE" --namespace dev "$@" >"$WORK/invalid-context.log" 2>&1
  assert_eq "rejects $invalid context" "$?" 2
  assert_contains "explains $invalid context" "$WORK/invalid-context.log" "--context"
  assert_eq "no external calls for $invalid context" "$(cat "$CALLS")" ""
done

echo "publish-and-deploy.sh: legacy deployment cannot bypass the database stage"
for target in dev uat; do
  reset_calls
  run "$FIXTURE_K8S/publish-and-deploy.sh" --deploy --context FBRDevAKSCluster --namespace "$target" >"$WORK/bypass.log" 2>&1
  assert_eq "$target blocks the legacy deployment path" "$?" 2
  assert_contains "$target refers the operator to Jenkins" "$WORK/bypass.log" "Jenkins"
  assert_eq "$target stops before publishing or deploying" "$(cat "$CALLS")" ""
done

echo "publish-and-deploy.sh: dry-run validates the platform"
reset_calls
run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev --dry-run --platform linux >"$WORK/wrapper-bad-platform.log" 2>&1
assert_eq "wrapper dry-run rejects an invalid platform" "$?" "2"
assert_contains "the platform rejection explains itself" "$WORK/wrapper-bad-platform.log" \
  "invalid Docker target platform"
assert_eq "the platform rejection runs nothing" "$(wc -l < "$CALLS" | tr -d ' ')" "0"

echo ""
echo "publish-and-deploy.sh: publish only"
reset_calls
run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev >"$WORK/wrapper-publish.log" 2>&1
assert_eq "wrapper publish exits 0" "$?" "0"
assert_contains "wrapper displays the remote log" "$WORK/wrapper-publish.log" "streamed build output"
assert_not_regex "a completed task is never canceled" "$CALLS" '^az acr task cancel-run '
assert_contains "wrapper publishes the image" "$CALLS" "az acr run"
assert_not_contains "wrapper never suggests bypassing Jenkins" "$WORK/wrapper-publish.log" "deploy-gateway.sh"
assert_not_regex "wrapper publish never calls kubectl" "$CALLS" '^kubectl '

echo ""
echo "publish-and-deploy.sh: --local"
reset_calls
run "$FIXTURE_K8S/build-local.sh" >/dev/null 2>&1
run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev --local "publish-task-gateway-candidate:$HEAD" \
  >"$WORK/wrapper-local.log" 2>&1
rc=$?
assert_eq "wrapper --local exits 0" "$rc" "0"
if [ "$rc" -ne 0 ]; then sed 's/^/       | /' "$WORK/wrapper-local.log"; fi
assert_contains "wrapper --local promotes the candidate" "$CALLS" \
  "docker push fbrdevacr.azurecr.io/app/publish-task-gateway-web-api:stage-"
assert_not_contains "wrapper --local gives no deployment command" "$WORK/wrapper-local.log" "deploy-gateway.sh"

echo ""
echo "publish-and-deploy.sh: --local --dry-run"
reset_calls
run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev --local "publish-task-gateway-candidate:$HEAD" \
  --dry-run >"$WORK/wrapper-local-dry.log" 2>&1
assert_eq "wrapper local dry-run exits 0" "$?" "0"
assert_contains "wrapper local dry-run resolves the candidate revision" \
  "$WORK/wrapper-local-dry.log" \
  "publish      : fbrdevacr.azurecr.io/app/publish-task-gateway-web-api:$HEAD"
assert_not_contains "wrapper local dry-run pushes nothing" "$CALLS" "docker push"

run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev --local "publish-task-gateway-candidate:missing" \
  --dry-run >"$WORK/wrapper-local-dry-missing.log" 2>&1
assert_eq "wrapper local dry-run fails for a missing candidate" "$?" "2"
assert_contains "wrapper local dry-run names the missing candidate" \
  "$WORK/wrapper-local-dry-missing.log" "local image not found"

echo ""
echo "publish-and-deploy.sh: --local rejects --rebuild-cache"
run "$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev --local "publish-task-gateway-candidate:$HEAD" \
  --rebuild-cache >"$WORK/wrapper-local-rebuild.log" 2>&1
assert_eq "wrapper --local --rebuild-cache exits 2" "$?" "2"
assert_contains "wrapper --local --rebuild-cache explains the rejection" \
  "$WORK/wrapper-local-rebuild.log" "build-local.sh --rebuild-cache"

echo ""
# The source publish validates the actual frozen Dockerfile before resolving
# even a non-default ACR. A --local promotion uses the existing candidate.
cp "$FIXTURE_K8S/Dockerfile" "$WORK/Dockerfile.pinned"
for input in arg deps runtime; do
  if [ "$input" = arg ]; then
    sed 's/@sha256:[0-9a-f]*//' "$WORK/Dockerfile.pinned" > "$FIXTURE_K8S/Dockerfile"
    reason="must be pinned by digest"
  else
    sed "s/^FROM .* AS $input$/FROM python:3.11-slim-bookworm AS $input/" \
      "$WORK/Dockerfile.pinned" > "$FIXTURE_K8S/Dockerfile"
    reason="must use the global PYTHON_IMAGE"
  fi
  git -C "$FIXTURE" commit -qam "fixture: unpin $input"
  for mode in plan publish; do
    reset_calls
    cmd=("$FIXTURE_K8S/publish-and-deploy.sh" --namespace dev)
    if [ "$mode" = plan ]; then cmd+=(--dry-run); fi
    BUILD_ACR=TestAcr BUILD_ACR_HOST="" run "${cmd[@]}" >"$WORK/unpinned.log" 2>&1
    assert_eq "$mode rejects a mutable $input Python base" "$?" 1
    assert_contains "$mode explains the failure" "$WORK/unpinned.log" "$reason"
    assert_not_regex "$mode fails before external calls" "$CALLS" '^(az|docker|kubectl) '
  done
done
report_and_exit "pipeline"
