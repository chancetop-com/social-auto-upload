#!/usr/bin/env bash
# ============================================================
# Gateway deployment (deploy only)
#
# Sets the image on the existing Deployment and waits for rollout. The
# provision initContainer is updated with the same image, so the database
# preparation and the server always run the same revision. Never builds and
# never publishes.
#
# The Deployment must already exist, and it must already contain the server
# container this script targets: the script fails instead of letting a
# strategic-merge patch append a second container. Apply the FBR manifests for
# the target namespace on first deployment (see .scratch/postiz-sau-gateway/
# dev-apply.md or uat-apply.md in the handoff repo); routine image-only releases
# can use this script.
#
# Usage:
#   ./gateway/k8s/deploy-gateway.sh --image fbrdevacr.azurecr.io/app/publish-task-gateway-web-api@sha256:...
#   ./gateway/k8s/deploy-gateway.sh --image <ref> --namespace dev --context FBRDevAKSCluster
#   ./gateway/k8s/deploy-gateway.sh --image <ref> --namespace uat --context FBRDevAKSCluster
#   ./gateway/k8s/deploy-gateway.sh --image <ref> --deployment NAME --container NAME
#   ./gateway/k8s/deploy-gateway.sh --image <ref> --dry-run
#
# Both the server container and the provision initContainer are required: a
# missing initContainer would leave the old preparation code in place, so the
# script fails unless --allow-missing-provision is passed.
#
# Environment defaults:
#   DEPLOY_NAMESPACE, DEPLOY_DEPLOYMENT, DEPLOY_CONTEXT,
#   DEPLOY_CONTAINER, DEPLOY_PROVISION_CONTAINER, DEPLOY_TIMEOUT_SECONDS
# ============================================================
set -euo pipefail

NAMESPACE="${DEPLOY_NAMESPACE:-dev}"
DEPLOYMENT="${DEPLOY_DEPLOYMENT:-publish-task-gateway-web-api}"
CONTAINER="${DEPLOY_CONTAINER:-publish-task-gateway-web-api}"
PROVISION_CONTAINER="${DEPLOY_PROVISION_CONTAINER:-provision}"
CONTEXT="${DEPLOY_CONTEXT:-}"
TIMEOUT="${DEPLOY_TIMEOUT_SECONDS:-600}"
IMAGE=""
DRY_RUN=0
ALLOW_MISSING_PROVISION=0

while [ $# -gt 0 ]; do
  case "$1" in
    --image)
      shift
      [ $# -gt 0 ] || { echo "deploy-gateway: --image needs a value" >&2; exit 2; }
      IMAGE="$1"
      ;;
    --namespace)
      shift
      [ $# -gt 0 ] || { echo "deploy-gateway: --namespace needs a value" >&2; exit 2; }
      NAMESPACE="$1"
      ;;
    --deployment)
      shift
      [ $# -gt 0 ] || { echo "deploy-gateway: --deployment needs a value" >&2; exit 2; }
      DEPLOYMENT="$1"
      ;;
    --container)
      shift
      [ $# -gt 0 ] || { echo "deploy-gateway: --container needs a value" >&2; exit 2; }
      CONTAINER="$1"
      ;;
    --context)
      shift
      [[ -n ${1:-} && $1 != -* ]] || { echo "deploy-gateway: --context needs a value" >&2; exit 2; }
      CONTEXT="$1"
      ;;
    --timeout)
      shift
      [ $# -gt 0 ] || { echo "deploy-gateway: --timeout needs a value" >&2; exit 2; }
      TIMEOUT="$1"
      ;;
    --dry-run)
      DRY_RUN=1
      ;;
    --allow-missing-provision)
      ALLOW_MISSING_PROVISION=1
      ;;
    -h|--help)
      sed -n '2,${/^#/!q;p;}' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "deploy-gateway: unknown argument: $1" >&2
      exit 2
      ;;
  esac
  shift
done

if [ -z "$IMAGE" ]; then
  echo "deploy-gateway: --image is required" >&2
  exit 2
fi
if [[ ! "$IMAGE" =~ ^[A-Za-z0-9][A-Za-z0-9._/:@-]*$ ]]; then
  echo "deploy-gateway: invalid image reference: $IMAGE" >&2
  exit 2
fi
if [[ ! "$TIMEOUT" =~ ^[0-9]+$ ]] || [ "$TIMEOUT" -lt 1 ]; then
  echo "deploy-gateway: --timeout must be a positive number of seconds" >&2
  exit 2
fi
validate_name() {
  local label="$1" value="$2"
  if [[ ! "$value" =~ ^[a-z0-9]([-a-z0-9]*[a-z0-9])?$ ]]; then
    echo "deploy-gateway: invalid ${label}: $value" >&2
    exit 2
  fi
}
validate_name namespace "$NAMESPACE"
validate_name "deployment name" "$DEPLOYMENT"
validate_name "container name" "$CONTAINER"
validate_name "provision container name" "$PROVISION_CONTAINER"

KUBECTL=(kubectl)
if [ -n "$CONTEXT" ]; then
  KUBECTL+=(--context "$CONTEXT")
fi
KUBECTL+=(--namespace "$NAMESPACE")

echo "Deploying ${IMAGE}"
echo "  deployment: ${NAMESPACE}/${DEPLOYMENT}"
echo "  container : ${CONTAINER}"
echo "  provision : ${PROVISION_CONTAINER}"
if [ -n "$CONTEXT" ]; then
  echo "  context   : ${CONTEXT}"
fi

if [ "$DRY_RUN" -eq 1 ]; then
  echo "would run: ${KUBECTL[*]} get deployment/${DEPLOYMENT} -o name"
  echo "would run: ${KUBECTL[*]} get deployment/${DEPLOYMENT} -o jsonpath=<container names>"
  echo "would run: ${KUBECTL[*]} patch deployment/${DEPLOYMENT} --type=strategic --patch <image patch>"
  echo "would run: ${KUBECTL[*]} rollout status deployment/${DEPLOYMENT} --timeout=${TIMEOUT}s"
  exit 0
fi

if ! "${KUBECTL[@]}" get "deployment/$DEPLOYMENT" -o name >/dev/null 2>&1; then
  echo "deploy-gateway: deployment ${NAMESPACE}/${DEPLOYMENT} not found." >&2
  echo "deploy-gateway: apply the FBR ${NAMESPACE} Gateway manifests first; see gateway/k8s/README.md." >&2
  exit 2
fi

# A strategic-merge patch keyed by name adds any container it cannot find, so
# verify the target exists before patching.
container_names="$("${KUBECTL[@]}" get "deployment/$DEPLOYMENT" \
  -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"\n"}{end}')"
if ! printf '%s\n' "$container_names" | grep -qx -- "$CONTAINER"; then
  echo "deploy-gateway: deployment ${NAMESPACE}/${DEPLOYMENT} has no container named ${CONTAINER}." >&2
  echo "deploy-gateway: containers present: $(printf '%s' "$container_names" | tr '\n' ' ')" >&2
  echo "deploy-gateway: pass --container with the correct name; not patching." >&2
  exit 2
fi

init_names="$("${KUBECTL[@]}" get "deployment/$DEPLOYMENT" \
  -o jsonpath='{range .spec.template.spec.initContainers[*]}{.name}{"\n"}{end}')"
init_patch=""
if printf '%s\n' "$init_names" | grep -qx "$PROVISION_CONTAINER"; then
  init_patch=",\"initContainers\":[{\"name\":\"$PROVISION_CONTAINER\",\"image\":\"$IMAGE\"}]"
elif [ "$ALLOW_MISSING_PROVISION" -eq 1 ]; then
  echo "deploy-gateway: warning: no initContainer named $PROVISION_CONTAINER; only the server image is updated" >&2
else
  echo "deploy-gateway: deployment ${NAMESPACE}/${DEPLOYMENT} has no initContainer named ${PROVISION_CONTAINER}." >&2
  echo "deploy-gateway: initContainers present: $(printf '%s' "$init_names" | tr '\n' ' ')" >&2
  echo "deploy-gateway: pass --allow-missing-provision to update only the server; not patching." >&2
  exit 2
fi

patch="{\"spec\":{\"template\":{\"spec\":{\"containers\":[{\"name\":\"$CONTAINER\",\"image\":\"$IMAGE\"}]$init_patch}}}}"
"${KUBECTL[@]}" patch "deployment/$DEPLOYMENT" --type=strategic --patch "$patch"

"${KUBECTL[@]}" rollout status "deployment/$DEPLOYMENT" --timeout="${TIMEOUT}s"

echo ""
"${KUBECTL[@]}" get "deployment/$DEPLOYMENT" -o wide
"${KUBECTL[@]}" get pods -l "app.kubernetes.io/name=$DEPLOYMENT" -o wide
