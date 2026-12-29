#!/usr/bin/env bash
# Update just the main gateway container after the Jenkins database stage or
# during verified manual recovery. Requires an existing Deployment.
# Usage: deploy-gateway.sh --context CONTEXT --namespace dev|uat --image REF [--dry-run]
set -euo pipefail

service=publish-task-gateway-web-api
context=
namespace=
image=
dry_run=0
while (( $# )); do
  case "$1" in
    --image|--namespace|--context)
      [[ -n ${2:-} && $2 != -* ]] || { echo "deploy-gateway: $1 needs a value" >&2; exit 2; }
      case "$1" in
        --image) image="$2" ;;
        --namespace) namespace="$2" ;;
        --context) context="$2" ;;
      esac
      shift ;;
    --dry-run) dry_run=1 ;;
    --help|-h) sed -n '2,4s/^# //p' "$0"; exit 0 ;;
    *) echo "deploy-gateway: unknown argument: $1" >&2; exit 2 ;;
  esac
  shift
done

if [[ -z "$context" || -z "$namespace" || -z "$image" ]]; then
  echo "deploy-gateway: --context, --namespace and --image are required" >&2
  exit 2
fi

# shellcheck source=lib/build-cache.sh
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/build-cache.sh"
repository="$(build_cache_gateway_repository "$namespace")"
if [[ ! "$image" =~ ^"$BUILD_CACHE_ACR_HOST_DEFAULT/$repository:"[0-9a-f]{7,40}@sha256:[0-9a-f]{64}$ ]]; then
  echo "deploy-gateway: expected the $namespace gateway image with Git tag and digest" >&2
  exit 2
fi

client=(kubectl --context "$context" --namespace "$namespace")
update=("${client[@]}" set image "deployment/$service" "$service=$image")
if (( dry_run )); then
  printf 'would run: %s\n' "${update[*]}"
  exit 0
fi

if ! containers="$("${client[@]}" get "deployment/$service" \
  -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"\n"}{end}')"; then
  echo "deploy-gateway: cannot read $namespace/$service. Stop and check the operator handoff." >&2
  exit 2
fi
if ! grep -qx -- "$service" <<< "$containers"; then
  echo "deploy-gateway: $namespace/$service has no container named $service." >&2
  exit 2
fi

exec "${update[@]}"
