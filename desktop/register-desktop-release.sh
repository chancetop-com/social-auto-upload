#!/usr/bin/env bash
# Register this checkout's desktop revision with the Gateway internal API and
# print the resulting RELEASE_ID. Automates the registration step of the
# desktop release runbook; requires bash and is meant for the release manager's
# machine, not for installed desktops.
#
# Tunnel ownership: only --watch and --close-forward open a tunnel (and stop
# it on exit). A plain run (or --reuse-forward) opens nothing and expects a
# tunnel the caller already opened on --port, so it can never leave a stray
# forward behind.
#
# Safe to re-run: the Gateway returns the existing release for a revision that is
# already registered, and rejects one revision under two versions (409).
set -euo pipefail

ok=0
failure=1
poll=1

usage() {
  cat >&2 <<USAGE
Usage: bash desktop/register-desktop-release.sh --context NAME --namespace NAME [options]

Options:
 --sau PATH social-auto-upload checkout (default: the repository holding this script)
 --ref REF revision to register (default: HEAD)
 --context NAME kubectl context (required)
 --namespace NAME namespace (required)
 --port PORT loopback port for the tunnel (default: 18081 for dev, 18082 otherwise)
 --evidence DIR directory for logs and JSON (default: \$sau/.release-evidence for dev, \$sau/.release-evidence/<namespace> otherwise)
 --timeout SECONDS wait for the tunnel and /health-check (default: ${timeout})
 --close-forward open the tunnel for registration and stop it on exit (incompatible with --watch/--reuse-forward)
 --watch open the tunnel, watch the rollout until ready, paused or superseded, then stop it
 --reuse-forward reuse an existing tunnel on --port (same as default; with --watch, watch without opening a tunnel)
 --allow-unpushed skip the check that the revision is on an origin branch
 -h, --help show this message

This script only opens a tunnel with --watch or --close-forward (unless
--reuse-forward is also given). Without either it expects a tunnel already
listening on --port and leaves it alone. A tunnel this script opened is always
stopped when the script exits.
Opening a tunnel requires lsof to verify the registration connection.
USAGE
}

die() {
  printf '%s\n' "$*" >&2
  exit "$failure"
}

sau=
ref=HEAD
context=
namespace=
port=
evidence=
timeout=30
close_forward=0
watch=0
reuse_forward=0
allow_unpushed=0

while (($#)); do
  case $1 in
    --sau|--ref|--context|--namespace|--port|--evidence|--timeout)
      [[ -n ${2:-} && $2 != -* ]] || die "$1 needs a value"
      case $1 in
        --sau) sau=$2 ;;
        --ref) ref=$2 ;;
        --context) context=$2 ;;
        --namespace) namespace=$2 ;;
        --port) port=$2 ;;
        --evidence) evidence=$2 ;;
        --timeout) timeout=$2 ;;
      esac
      shift
      ;;
    --watch) watch=1 ;;
    --close-forward) close_forward=1 ;;
    --reuse-forward) reuse_forward=1 ;;
    --allow-unpushed) allow_unpushed=1 ;;
    -h|--help) usage; exit "$ok" ;;
    *) usage; die "Unknown option: $1" ;;
  esac
  shift
done

[[ -n $context && -n $namespace ]] || die "Specify both --context and --namespace explicitly"
[[ $namespace =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]] ||
  die "Invalid --namespace (expected Kubernetes DNS label): $namespace"
if [[ -z $port ]]; then
  if [[ $namespace == dev ]]; then
    port=18081
  else
    port=18082
  fi
fi

# The checkout is the parent of desktop/, matching ROOT in desktop/release.py.
if [[ -z $sau ]]; then
  sau=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd -P)
fi
[[ -d $sau ]] || die "Not a directory: $sau"
[[ $port =~ ^[1-9][0-9]{0,4}$ ]] && (( port <= 65535 )) || die "--port must be a number between 1 and 65535"
[[ $timeout =~ ^[0-9]+$ ]] || die "--timeout must be a number"
if (( watch && close_forward )); then
  die "--watch and --close-forward cannot be combined; --watch closes the tunnel when the watch ends"
fi
if (( close_forward && reuse_forward )); then
  die "--close-forward and --reuse-forward cannot be combined"
fi

open_tunnel=0
if (( (watch || close_forward) && ! reuse_forward )); then
  open_tunnel=1
fi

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

#3. The remaining steps need the release CLI (and kubectl when opening a tunnel).
tools=(git python3 jq curl)
if (( open_tunnel )); then
  tools+=(kubectl lsof)
fi
for tool in "${tools[@]}"; do
  command -v "$tool" &>/dev/null || die "Required tool not found on PATH: $tool"
done

# The tunnel targets the Service: pod names change on every rollout.
service=publish-task-gateway-web-api

#4. Keep every artifact for the handoff. The default directory sits inside the
# checkout but is ignored by git, so evidence survives reboots and stays out of
# `git status`.
if [[ -z $evidence ]]; then
  if [[ $namespace == dev ]]; then
    evidence=$sau/.release-evidence
  else
    evidence=$sau/.release-evidence/$namespace
  fi
fi
mkdir -p "$evidence"
evidence=$(cd "$evidence" && pwd -P)
forward_log=$evidence/gateway-forward.log
response=$evidence/worker-release.json

#5. Forward the internal listener. The /internal routes exist on the private
# port only, never on the public ingress.
port_in_use() {
  python3 -c 'import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(0.5)
try:
    sys.exit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
finally:
    s.close()' "$1"
}

forward_pid=
stop_forward() {
  if [[ -n $forward_pid ]]; then
    kill "$forward_pid" &>/dev/null || true
    wait "$forward_pid" &>/dev/null || true
    forward_pid=
    # Remove any legacy pid file left by an older version of this script once
    # we stop a tunnel we opened.
    if [[ -n $evidence ]]; then
      rm -f "$evidence/gateway-forward.pid"
    fi
  fi
}
on_exit() {
  # forward_pid is only set when this script opened a tunnel, so plain and
  # --reuse-forward runs are no-ops and leave any caller-owned tunnel intact.
  stop_forward
}

trap on_exit EXIT

export SAU_RELEASE_GATEWAY_URL="http://127.0.0.1:$port"
if (( open_tunnel )); then
  if port_in_use "$port"; then
    if (( watch )); then
      die "Port 127.0.0.1:$port is already in use, so this script will not open a new tunnel there.
Pass --port PORT to use a different port, or add --reuse-forward to watch through the existing listener."
    else
      die "Port 127.0.0.1:$port is already in use, so this script will not open a new tunnel there.
Pass --port PORT to use a different port, or omit --close-forward to register through the existing listener without closing it."
    fi
  fi
  kubectl --context "$context" --namespace "$namespace" \
    port-forward "--address" "127.0.0.1" "service/$service" "$port:8081" \
    &>"$forward_log" &
  forward_pid=$!
elif (( reuse_forward )); then
  printf 'Reusing the tunnel already listening on port %s\n' "$port" >&2
else
  printf 'Not opening a tunnel (no --watch/--close-forward); expecting one already listening on port %s\n' "$port" >&2
fi

# The tunnel process starts before its connection exists, so poll it. A ready
# /health-check also proves the database and the signing key are usable.
deadline=$((SECONDS + 10#$timeout))
while true; do
  if (( open_tunnel )) && ! kill -0 "$forward_pid" &>/dev/null; then
    printf 'kubectl port-forward exited before port %s became ready\n' "$port" >&2
    if [[ -s $forward_log ]]; then
      sed -n '1,20p' "$forward_log" >&2
    fi
    die "Check that deploy/$service is Ready in $namespace on $context and that kubectl can access it."
  fi
  if (( ! open_tunnel )) || grep -Fxq "Forwarding from 127.0.0.1:$port -> 8081" "$forward_log" 2>/dev/null; then
    if curl --noproxy '*' -fsS --max-time 2 "$SAU_RELEASE_GATEWAY_URL/health-check" 2>/dev/null |
        jq -se 'length == 1 and .[0].status == "ready"' >/dev/null; then
      break
    fi
  fi
  if (( SECONDS >= deadline )); then
    printf 'Gateway internal port did not answer within %ss\n' "$timeout" >&2
    if (( open_tunnel )); then
      if [[ -s $forward_log ]]; then
        sed -n '1,20p' "$forward_log" >&2
      fi
      die "Check that deploy/$service is Ready in $namespace on $context and that kubectl can forward port $port."
    elif (( watch )); then
      die "No tunnel answered on port $port. Open one yourself with:
  kubectl --context $context --namespace $namespace port-forward --address 127.0.0.1 service/$service $port:8081
or omit --reuse-forward to let --watch open and close it.
Also check that deploy/$service is Ready in $namespace on $context."
    else
      die "No tunnel answered on port $port. Open one yourself with:
  kubectl --context $context --namespace $namespace port-forward --address 127.0.0.1 service/$service $port:8081
or rerun with --watch (or --close-forward) to let this script open and close it.
Also check that deploy/$service is Ready in $namespace on $context."
    fi
  fi
  sleep "$poll"
done
if (( open_tunnel )) && ! kill -0 "$forward_pid" &>/dev/null; then
  if [[ -s $forward_log ]]; then
    sed -n '1,20p' "$forward_log" >&2
  fi
  die "kubectl port-forward exited unexpectedly; refusing to use an unowned listener on port $port."
fi

#6. Register. Comparing the revision catches a stale record from an earlier
# release masquerading as success. A checkout that predates the environment
# removal still requires --env, so ask the CLI that --sau points at rather than
# assuming which side of that change it is on.
env_args=
if (cd "$sau" && python3 desktop/release.py worker --help) 2>/dev/null | grep -q -- '--env'; then
  if [[ $namespace != dev ]]; then
    die "Commit/checkout $sau still requires --env (dev-only) and cannot register releases for namespace $namespace"
  fi
  env_args='--env dev'
fi
# Run the checkout's release CLI, including older versions that require --env.
register_worker() (
  cd "$sau"
  if [[ -z $forward_pid ]]; then
    exec python3 desktop/release.py worker "$@" --ref "$sha"
  fi
  python3 - "$forward_pid" desktop/release.py worker "$@" --ref "$sha" <<'PYTHON'
import runpy
import subprocess
import sys
import time

pid = sys.argv.pop(1)
sys.argv.pop(0)
verified_socket = None


def verify_forward(event, args):
    global verified_socket
    if event != "http.client.send":
        return
    # http.client has connected but has not written these request bytes yet.
    # Verify the server end of this exact connection belongs to our kubectl.
    sock = args[0].sock
    if sock is verified_socket:
        return
    server, client = sock.getpeername(), sock.getsockname()
    peer = f"n{server[0]}:{server[1]}->{client[0]}:{client[1]}"
    deadline = time.monotonic() + 3
    while True:
        connections = subprocess.run(
            ["lsof", "-nP", "-a", "-p", pid, "-iTCP", "-Fn"],
            stdout=subprocess.PIPE, text=True, timeout=3,
        )
        if connections.returncode == 0 and peer in connections.stdout.splitlines():
            verified_socket = sock
            return
        if time.monotonic() >= deadline:
            raise OSError("kubectl port-forward does not own the registration connection")
        # The TCP handshake can complete before kubectl accepts the connection.
        time.sleep(0.05)


sys.addaudithook(verify_forward)
runpy.run_path(sys.argv[0], run_name="__main__")
PYTHON
)
if [[ -n $env_args ]]; then
  registration=$(register_worker --env dev)
else
  registration=$(register_worker)
fi

# Keep this call's reply private until validated. Another run may share the
# archive, and a failed registration must leave the last good reply intact.
jq -e --arg sha "$sha" 'select(.revision == $sha) |
  {releaseId, revision, version, presenceStatus, onlineReady, superseded, paused: (.pauseReason != null)}' <<<"$registration" ||
  die "Gateway returned a release whose revision is not $sha"

release_id=$(jq -er '.releaseId' <<<"$registration")
version=$(jq -er '.version' <<<"$registration")

#7. Persist the handle so later steps and reopened shells can find it.
# Keep the target and complete pin for every registration, even when a later
# release replaces the convenient latest-response and shell files.
jq -c --arg context "$context" --arg namespace "$namespace" \
  '{context: $context, namespace: $namespace, releaseId, revision, version}' \
  <<<"$registration" >>"$evidence/registrations.jsonl"
printf '%s\n' "$registration" >"$response"
{
  printf 'RELEASE_ID=%q\n' "$release_id"
  printf 'SAU_SHA=%q\n' "$sha"
  printf 'RELEASE_VERSION=%q\n' "$version"
  printf 'SAU_RELEASE_NAMESPACE=%q\n' "$namespace"
  printf 'SAU_RELEASE_CONTEXT=%q\n' "$context"
  printf 'export SAU_RELEASE_GATEWAY_URL=%q\n' "$SAU_RELEASE_GATEWAY_URL"
} >"$evidence/release.env"

printf '\nRegistered %s version %s\n' "${sha:0:10}" "$version"
printf 'RELEASE_ID=%s\n' "$release_id"
printf 'Evidence: %s\n' "$evidence"
printf ' source %q\n' "$evidence/release.env"
if (( watch )); then
  if (( open_tunnel )); then
    printf 'Watching the rollout below; the tunnel closes when the watch ends.\n'
  else
    printf 'Tunnel reused on %s:%s; the caller owns it and it stays open.\n' "127.0.0.1" "$port"
  fi
elif (( close_forward )); then
  stop_forward
  printf 'Tunnel closed.\n'
else
  # Plain run or --reuse-forward: this script opened nothing, so the tunnel
  # already listening on --port belongs to the caller and stays open.
  printf 'Using the tunnel already listening on %s:%s; the caller owns it and it stays open.\n' "127.0.0.1" "$port"
fi
if jq -e '.superseded' <<<"$registration" >/dev/null; then
  printf 'This release was superseded. Looking it up does not restore its revision.\n'
elif jq -e '.pauseReason' <<<"$registration" >/dev/null; then
  printf 'This release is paused. Check the original batch before scheduling a recovery.\n'
fi

#8. Optionally watch in-process while the tunnel is still up. SAU_RELEASE_GATEWAY_URL
# is already exported above. status --watch exits once the release is ready,
# paused or superseded; under set -e any failure (including Ctrl+C in the child)
# exits this script with that status, and the EXIT trap stops the tunnel.
if (( watch )); then
  if (( open_tunnel )); then
    printf '\nWatching release %s (Ctrl+C stops the watch and closes the tunnel):\n' "$release_id"
  else
    printf '\nWatching release %s (Ctrl+C stops the watch; the caller'\''s tunnel stays open):\n' "$release_id"
  fi
  # shellcheck disable=SC2086 # The value is the fixed literal above, split on purpose.
  (cd "$sau" && python3 desktop/release.py status $env_args --release-id "$release_id" --watch)
fi
