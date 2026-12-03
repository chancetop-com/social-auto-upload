#!/usr/bin/env bash
# Register this checkout's desktop revision with the Gateway internal API and
# print the resulting RELEASE_ID. Automates the registration step of the
# desktop release runbook; requires bash and is meant for the release manager's
# machine, not for installed desktops.
#
# Safe to re-run: the Gateway returns the existing release for a revision that is
# already registered, and rejects one revision under two versions (409).
set -euo pipefail

ok=0
failure=1
poll=1
arg_count=2

usage() {
  cat >&2 <<USAGE
Usage: bash desktop/register-desktop-release.sh [options]

Options:
 --sau PATH social-auto-upload checkout (default: the repository holding this script)
 --ref REF revision to register (default: HEAD)
 --context NAME kubectl context (default: FBRDevAKSCluster)
 --namespace NAME namespace (default: dev)
 --port PORT loopback port for the tunnel (default: ${port})
 --evidence DIR directory for logs and JSON (default: ${evidence_dir})
 --timeout SECONDS wait for the tunnel and /health-check (default: ${timeout})
 --close-forward stop the tunnel on exit instead of leaving it running
 --reuse-forward use a tunnel already listening on --port
 --allow-unpushed skip the check that the revision is on an origin branch
 -h, --help show this message

The tunnel is always stopped when this script fails.
USAGE
}

die() {
  printf '%s\n' "$*" >&2
  exit "$failure"
}

sau=
ref=HEAD
context=FBRDevAKSCluster
namespace=dev
port=18081
evidence=
evidence_dir='$sau/.release-evidence'
timeout=30
close_forward=0
reuse_forward=0
allow_unpushed=0

while (($#)); do
  case $1 in
  --sau) sau=$2; shift "$arg_count" ;;
  --ref) ref=$2; shift "$arg_count" ;;
  --context) context=$2; shift "$arg_count" ;;
  --namespace) namespace=$2; shift "$arg_count" ;;
  --port) port=$2; shift "$arg_count" ;;
  --evidence) evidence=$2; shift "$arg_count" ;;
  --timeout) timeout=$2; shift "$arg_count" ;;
  --close-forward) close_forward=1; shift ;;
  --reuse-forward) reuse_forward=1; shift ;;
  --allow-unpushed) allow_unpushed=1; shift ;;
  -h|--help) usage; exit "$ok" ;;
  *) usage; die "Unknown option: $1" ;;
  esac
done

# The checkout is the parent of desktop/, matching ROOT in desktop/release.py.
if [[ -z $sau ]]; then
  sau=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd -P)
fi
[[ -d $sau ]] || die "Not a directory: $sau"
[[ $port =~ ^[0-9]+$ ]] || die "--port must be a number"
[[ $timeout =~ ^[0-9]+$ ]] || die "--timeout must be a number"

#1. Resolve the revision with local git only, so a wrong SHA or a missing file
# is reported before any tunnel or cluster access is needed.
sha=$(git -C "$sau" rev-parse --verify --end-of-options "$ref^{commit}") ||
  die "Cannot resolve $ref in $sau"
[[ $sha =~ ^[0-9a-f]{40}$ ]] || die "Resolved $ref to something that is not a commit: $sha"

if [[ -n $(git -C "$sau" status --porcelain --untracked-files=no) ]]; then
  printf 'warning: %s has uncommitted changes; registering %s, not the worktree\n' \
    "$sau" "${sha:0:10}" >&2
fi

for path in pyproject.toml cli-service/pyproject.toml desktop/requirements.lock \
  desktop/release.py cli-service/sau_worker/__init__.py; do
  git -C "$sau" cat-file -e "$sha:$path" &>/dev/null ||
    die "Commit ${sha:0:10} is missing $path; check that $sau is on the release branch"
done

#2. Desktops stage this revision with git fetch, so an unpushed commit
# registers fine here and then fails on every machine. Catch that now.
if (( ! allow_unpushed )); then
  git -C "$sau" fetch --quiet --no-tags origin &>/dev/null ||
    printf 'warning: could not fetch origin; checking existing remote refs\n' >&2
  ahead=$(git -C "$sau" rev-list --count "$sha" --not --remotes)
  if (( ahead )); then
    die "Commit ${sha:0:10} is not on any origin branch, so desktops cannot fetch it.
Push it to chancetop-com/social-auto-upload first, or pass --allow-unpushed."
  fi
fi

#3. The remaining steps need the cluster and the release CLI.
for tool in git python3 jq curl kubectl; do
  command -v "$tool" &>/dev/null || die "Required tool not found on PATH: $tool"
done

# The tunnel targets the Service: pod names change on every rollout.
service=publish-task-gateway-web-api

#4. Keep every artifact for the handoff. The default directory sits inside the
# checkout but is ignored by git, so evidence survives reboots and stays out of
# `git status`.
if [[ -z $evidence ]]; then
 evidence=$sau/.release-evidence
fi
mkdir -p "$evidence"
evidence=$(cd "$evidence" && pwd -P)
forward_log=$evidence/gateway-forward.log
response=$evidence/worker-release.json

#5. Forward the internal listener. The /internal routes exist on the private
# port only, never on the public ingress.
forward_pid=
stop_forward() {
  if [[ -n $forward_pid ]]; then
    kill "$forward_pid" &>/dev/null || true
    wait "$forward_pid" &>/dev/null || true
    forward_pid=
  fi
}
on_exit() {
  local status=$?
  # Keep the tunnel up on success so the status watch can reuse it.
  if (( status )) || (( close_forward )); then
    stop_forward
  fi
}

trap on_exit EXIT

export SAU_RELEASE_GATEWAY_URL="http://127.0.0.1:$port"
if (( reuse_forward )); then
  printf 'Reusing the tunnel already listening on port %s\n' "$port" >&2
else
  kubectl --context "$context" --namespace "$namespace" \
    port-forward "--address" "127.0.0.1" "service/$service" "$port:8081" \
    &>"$forward_log" &
  forward_pid=$!
fi

# The tunnel process starts before its connection exists, so poll it. A ready
# /health-check also proves the database and the signing key are usable.
deadline=$((SECONDS + timeout))
until curl -fsS "$SAU_RELEASE_GATEWAY_URL/health-check" &>/dev/null; do
  if (( SECONDS >= deadline )); then
    printf 'Gateway internal port did not answer within %ss\n' "$timeout" >&2
    if [[ -s $forward_log ]]; then
      sed -n '1,20p' "$forward_log" >&2
    fi
    die "Check that deploy/$service is Ready in $namespace on $context.
If an earlier run left a tunnel open, add --reuse-forward."
  fi
  sleep "$poll"
done
curl -fsS "$SAU_RELEASE_GATEWAY_URL/health-check" | jq -e '.status == "ready"' &>/dev/null ||
  die "Gateway answered /health-check without status=ready"

#6. Register. Comparing the revision catches a stale record from an earlier
# release masquerading as success. A checkout that predates the environment
# removal still requires --env, so ask the CLI that --sau points at rather than
# assuming which side of that change it is on.
env_args=
if (cd "$sau" && python3 desktop/release.py worker --help) 2>/dev/null | grep -q -- '--env'; then
  env_args='--env dev'
fi
# shellcheck disable=SC2086 # The value is the fixed literal above, split on purpose.
(cd "$sau" && python3 desktop/release.py worker $env_args --ref "$sha") >"$response"

jq -e --arg sha "$sha" 'select(.revision == $sha) | {releaseId, revision, version}' "$response" ||
  die "Gateway returned a release whose revision is not $sha; see $response"

release_id=$(jq -er '.releaseId' "$response")
version=$(jq -er '.version' "$response")

#7. Persist the handle so later steps and reopened shells can find it.
cat >"$evidence/release.env" <<EOF
RELEASE_ID=$release_id
SAU_SHA=$sha
RELEASE_VERSION=$version
export SAU_RELEASE_GATEWAY_URL=$SAU_RELEASE_GATEWAY_URL
EOF

if [[ -n $forward_pid ]] && (( ! close_forward )); then
  printf '%s\n' "$forward_pid" >"$evidence/gateway-forward.pid"
fi

printf '\nRegistered %s version %s\n' "${sha:0:10}" "$version"
printf 'RELEASE_ID=%s\n' "$release_id"
printf 'Evidence: %s\n' "$evidence"
printf ' source %q\n' "$evidence/release.env"
if (( close_forward )); then
  printf 'Tunnel closed.\n'
elif [[ -n $forward_pid ]]; then
  printf 'Tunnel still open on %s:%s (pid %s).\n' "127.0.0.1" "$port" "$forward_pid"
  printf 'Watch the rollout, then stop it:\n'
  printf ' (cd %q && python3 desktop/release.py status%s --release-id "$RELEASE_ID" --watch)\n' "$sau" "${env_args:+ $env_args}"
  printf ' kill %s\n' "$forward_pid"
else
  printf 'Tunnel reused on %s:%s; the caller owns it.\n' "127.0.0.1" "$port"
fi
printf '\nNo target is approved yet: batches start empty, and each machine validates\n'
printf 'its own target the first time it contacts the Gateway, so onlineReady\n'
printf 'stays false until that happens.\n'
