#!/usr/bin/env bash
# Submit one ACR task. Progress goes to stderr, its published digest to stdout.
set -euo pipefail
registry="$1" repository="$2" tag="$3"
shift 3

queue_log="$(mktemp)"
trap 'rm -f "$queue_log"' EXIT
interrupted=0
trap 'interrupted=130' INT
trap 'interrupted=129' HUP
trap 'interrupted=143' TERM

# Azure CLI suppresses its result with --no-wait and reports the run ID on
# stderr. Finish the submission handshake so an interrupt can target that ID.
(
  trap '' INT HUP TERM
  AZURE_CORE_ONLY_SHOW_ERRORS=false AZURE_CORE_NO_COLOR=true \
    az acr run --registry "$registry" --no-wait --output none "$@" 2>&1 | tee "$queue_log" >&2
)
run_id="$(sed -nE 's/^(WARNING: )?Queued a run with ID: ([A-Za-z0-9_-]+)[[:space:]]*$/\2/p' "$queue_log")"
if [[ ! "$run_id" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "Could not identify the queued ACR run. Check the submission output above." >&2
  exit 1
fi
run=(--registry "$registry" --run-id "$run_id")
run_status() {
  az acr task show-run "${run[@]}" --query 'status || properties.status' --output tsv
}

log_pid=""
stop_run() {
  local code="$1" status
  trap '' INT HUP TERM
  if [ -n "$log_pid" ]; then kill "$log_pid" 2>/dev/null || true; fi
  status="$(run_status)" || status=Unknown
  case "$status" in
    Queued|Started|Running)
      echo "Canceling ACR run $run_id ($status)." >&2
      az acr task cancel-run "${run[@]}" --output none >&2 ||
        echo "Could not confirm cancellation. Check ACR run $run_id in $registry." >&2 ;;
    Succeeded|Failed|Canceled|Error|Timeout)
      echo "ACR run $run_id already finished ($status)." >&2 ;;
    *) echo "Could not confirm the status of ACR run $run_id in $registry. Check this run manually." >&2 ;;
  esac
  exit "$code"
}
trap 'stop_run 130' INT
trap 'stop_run 129' HUP
trap 'stop_run 143' TERM
if [ "$interrupted" -ne 0 ]; then stop_run "$interrupted"; fi

PYTHONUNBUFFERED=1 az acr task logs "${run[@]}" >&2 &
log_pid=$!
if ! wait "$log_pid"; then
  echo "Log stream ended. Checking ACR run $run_id." >&2
fi
log_pid=""

# Logs may end before the run record reaches its terminal state.
while true; do
  status="$(run_status)"
  case "$status" in
    Succeeded) break ;;
    Queued|Started|Running) sleep 5 ;;
    *) echo "ACR run $run_id finished with status ${status:-unknown}." >&2; exit 1 ;;
  esac
done
az acr task show-run "${run[@]}" \
  --query "(outputImages || properties.outputImages)[?repository=='$repository' && tag=='$tag'].digest | [0]" --output tsv
