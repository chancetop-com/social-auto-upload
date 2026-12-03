# Gateway Build & Deployment (`gateway/k8s/`)

This directory contains the multi-stage Dockerfile, build/publish/deploy
scripts, shared cache helpers (`lib/`), and offline contract tests (`tests/`)
for the Gateway image (`publish-task-gateway-web-api`).

All local builds and remote Azure Container Registry (ACR) publishes use the
`gateway/` directory as the build context and `gateway/.dockerignore` rules.
The local build and ACR task use the same runtime stage.

## Actions & Manual Boundary

These are separate actions on purpose. None of them implies the next one.

| Action | Command | Touches |
| --- | --- | --- |
| local build | `./gateway/k8s/build-local.sh [--tag REF] [--allow-dirty] [--rebuild-cache] [--platform ARCH]` | local Docker daemon only |
| publish | `./gateway/k8s/build-gateway.sh [tag] [--allow-dirty] [--rebuild-cache] [--platform ARCH]` or `--local <image>` | ACR (`FBRDevAcr`) |
| deploy | `./gateway/k8s/deploy-gateway.sh --image <ref> [--namespace NAME] [--context NAME] [--deployment NAME] [--container NAME] [--timeout SECONDS] [--dry-run]` | Kubernetes cluster |
| one-command wrapper | `./gateway/k8s/publish-and-deploy.sh [--deploy] [--dry-run] [--allow-dirty] [--rebuild-cache] [--local <image>] [--namespace NAME] [--context NAME] [--container NAME] [--timeout SECONDS] [--platform ARCH] [tag]` | publish (→ deploy only with `--deploy`) |

- **`build-local.sh`** operates strictly against the local Docker daemon. It
  never logs in to a registry, never pushes images, and never touches
  Kubernetes.
- **`build-gateway.sh`** publishes to ACR only and never deploys to Kubernetes.
  It prints `Published <ref>@sha256:<digest>` and, with
  `GATEWAY_PRINT_PUBLISHED_IMAGE=1`, the digest-pinned reference on fd 3 for
  the wrapper. `--local` and `--rebuild-cache` cannot be combined; rebuild the
  candidate with `build-local.sh --rebuild-cache` first. A `--local` candidate
  must carry the revision and worktree labels written by `build-local.sh`; an
  image without them (for example one built outside `build-local.sh`) is
  rejected rather than assumed clean, so it can never overwrite `:latest`.
- **`deploy-gateway.sh`** verifies that the deployment, its server container and
  its `provision` initContainer exist, patches both to the same image, waits for
  rollout, and never builds or publishes. It fails with a pointer to the FBR
  manifests when the Deployment does not exist yet, refuses to patch when the
  container name is absent (a strategic-merge patch would otherwise append a
  second container), and requires the initContainer unless
  `--allow-missing-provision` is passed.
- **`publish-and-deploy.sh`** runs publish by default and deploys only when
  `--deploy` is explicitly passed. `--dry-run` validates inputs, the worktree
  and the tag and prints the plan without contacting Docker, ACR or Kubernetes;
  with `--local` it additionally reads the candidate's labels from the local
  Docker daemon so a missing or unlabeled image fails before publishing.

Real remote ACR publishes and live cluster rollouts are manual operator
actions. The offline test suites never log in to ACR, push images, or mutate
Kubernetes.

## Cloud build and local cache

`build-gateway.sh` submits one ACR task from the frozen `gateway/` context.
Local and ACR builds use the classic Docker builder. The task builds `k8s/Dockerfile` and pushes `app/publish-task-gateway-web-api:<tag>`.
Clean publishes also tag the same image as `latest`. The wrapper deploys the digest
returned by that specific task.
The publisher streams the build log. Press Ctrl+C to cancel this run while it
is queued or running. You can reopen its log with `az acr task logs -r FBRDevAcr --run-id <id>`.

The `deps` stage installs the Python dependencies declared in `pyproject.toml`
into a virtual environment. The `package` stage installs the Gateway source.
The runtime stage copies the completed environment onto the same digest-pinned
Python base. The server and provision init container use this final image.

Source publishing and dry-run validate the Python base digest.
Locally, `build-local.sh` caches the `deps` target by builder, recipe, dependency inputs and
platform and pins its image ID while building the candidate. The first classic build creates a fresh
cache, so it can also run on Docker Desktop with an older BuildKit cache. `--rebuild-cache`
refreshes this target locally or passes `--no-cache --pull` to the single cloud
build. Publish each target architecture under its own release tag when keeping
multiple architectures.

Set `BUILD_ACR` / `BUILD_ACR_HOST` to publish to another registry. The
publisher looks up the login server when `BUILD_ACR` is not the default.

## Worktree Guards & Tags

- Clean tree by default: uncommitted changes or non-ignored untracked files
  make the scripts exit `2`.
- `--allow-dirty` permits building or publishing and appends `-dirty` to the
  default full-commit tag. Dirty ACR publishes never push
  `app/publish-task-gateway-web-api:latest`.
- The default image tag is the full 40-character HEAD SHA (plus `-dirty` when
  allowed), matching the release handoff's revision pinning.
- ACR uploads the build context asynchronously, so both build scripts freeze
  their inputs first: clean builds archive the resolved commit, and
  `--allow-dirty` builds capture tracked plus non-ignored untracked files
  through a private Git index and object directory. The local dependency cache tag is
  computed from that snapshot, so the cache key and the built content describe
  the same source, and edits made while a build is running cannot reach the
  image.
- `build-local.sh` writes `gateway/k8s/BUILD_PROVENANCE.json` (schema 2) with
  the source commit, worktree state and digest, deps hash, image IDs, inputs
  and toolchain. `worktreeDigest` is the snapshot tree's SHA for dirty builds
  and `null` for clean ones. The file is Git-ignored.

## Deployment

The Deployment, ConfigMap, public Ingress, private Service port, NetworkPolicy
and SOPS secrets live in `fbr-env-project`
(`azure/dev/kube/resource/app/postiz/05-publish-task-gateway-web-api.yml` for dev,
`azure/uat/kube/resource/app/postiz/05-publish-task-gateway-web-api.yml` for uat).
For the first deployment, follow `.scratch/postiz-sau-gateway/dev-apply.md` or
`.scratch/postiz-sau-gateway/uat-apply.md` in the home repository. In UAT,
apply the runbook's rendered manifests so the first database migration runs
with the selected release digest.

For routine image releases, the deploy script patches both containers so the
`provision` initContainer and the server always run the same revision. It
verifies the Deployment and the named server container exist first; pass
`--container` when the container is not named after the Deployment:

```sh
./gateway/k8s/deploy-gateway.sh \
  --image fbrdevacr.azurecr.io/app/publish-task-gateway-web-api@sha256:... \
  --context FBRDevAKSCluster \
  --namespace dev

./gateway/k8s/deploy-gateway.sh \
  --image fbrdevacr.azurecr.io/app/publish-task-gateway-web-api@sha256:... \
  --context FBRDevAKSCluster \
  --namespace uat
```

Environment defaults: `DEPLOY_NAMESPACE` (dev), `DEPLOY_DEPLOYMENT`
(`publish-task-gateway-web-api`), `DEPLOY_CONTEXT`, `DEPLOY_CONTAINER`
(`publish-task-gateway-web-api`, independent of `DEPLOY_DEPLOYMENT`),
`DEPLOY_PROVISION_CONTAINER` (`provision`), `DEPLOY_TIMEOUT_SECONDS` (600).
A Deployment without the `provision` initContainer is rejected; pass
`--allow-missing-provision` to update only the server container deliberately.

## Rolling back across a schema release

The dev Gateway has one replica and uses `Recreate`. For the 0002 → 0001
rollback, schedule a Gateway outage and pause other deployments for the duration.
From the repository root, set `MIGRATION_IMAGE` to the digest-pinned newer image
that contains the downgrade command and `OLD_IMAGE` to the digest-pinned image
that serves 0001. Use the release records for both, including when the Deployment
has already been switched to the old image and is crash-looping.

Run the whole block in Bash. It stops the server, runs an independent Job with
the Gateway database Secret reference, and restores the target replica after the
Job completes and both Deployment images have been updated. Set
`DEPLOY_NAMESPACE=uat` and `DEPLOY_ENVPOOL=uatapp` when rolling back UAT.

```bash
(
  set -euo pipefail
  : "${MIGRATION_IMAGE:?Set the newer image digest}" "${OLD_IMAGE:?Set the older image digest}"
  digest='^[a-zA-Z0-9._:/-]+@sha256:[a-f0-9]{64}$'
  [[ $MIGRATION_IMAGE =~ $digest && $OLD_IMAGE =~ $digest && ${MIGRATION_IMAGE##*@} != "${OLD_IMAGE##*@}" ]] ||
    { echo 'Set two distinct repository@sha256:... image references' >&2; exit 1; }
  gateway=publish-task-gateway-web-api
  namespace=${DEPLOY_NAMESPACE:-dev}
  envpool=${DEPLOY_ENVPOOL:-app}
  k() { kubectl --context FBRDevAKSCluster --namespace "$namespace" "$@"; }
  wait_for_controller() {
    local generation
    generation=$(k get "deployment/$gateway" -o jsonpath='{.metadata.generation}') || return 1
    k wait "deployment/$gateway" --for="jsonpath={.status.observedGeneration}=$generation" --timeout=3m
  }

  k scale "deployment/$gateway" --replicas=0
  wait_for_controller
  deadline=$((SECONDS + 180))
  while true; do
    pods=$(k get pods -l "app.kubernetes.io/name=$gateway" -o name)
    [[ -z $pods ]] && break
    (( SECONDS < deadline )) || { echo 'Gateway pods still exist' >&2; exit 1; }
    sleep 2
  done

  job=$(k create -o name -f - <<YAML
apiVersion: batch/v1
kind: Job
metadata:
  generateName: gateway-downgrade-
spec:
  backoffLimit: 0
  activeDeadlineSeconds: 300
  ttlSecondsAfterFinished: 86400
  template:
    spec:
      restartPolicy: Never
      nodeSelector: {envpool: "$envpool"}
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, seccompProfile: {type: RuntimeDefault}}
      containers:
        - name: downgrade
          image: "$MIGRATION_IMAGE"
          args: ["downgrade", "--revision", "0001_initial_schema"]
          env:
            - name: GATEWAY_DATABASE_URL
              valueFrom:
                secretKeyRef: {name: publish-task-gateway-secret, key: GATEWAY_DATABASE_URL}
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: {drop: ["ALL"]}
YAML
  )
  echo "Waiting for $job"
  k wait --for=condition=complete --timeout=6m "$job"
  k set image "deployment/$gateway" "$gateway=$OLD_IMAGE" "provision=$OLD_IMAGE"
  k scale "deployment/$gateway" --replicas=1
  wait_for_controller
  k wait "deployment/$gateway" --for='jsonpath={.status.availableReplicas}=1' --timeout=10m
)
```

If a step fails, the block exits. Keep the Deployment at zero while resolving
a migration or image-patch failure. Use `kubectl describe` and `kubectl logs`
for the printed Job in the same context and namespace. Before retrying, wait
for that Job to finish or terminate it and wait for its Pod to exit. The
0002 → 0001 downgrade can be repeated at 0001 and preserves releases, batches
and sessions. Supply a full revision ID at or above `0001_initial_schema`.

## One-command publish and deploy

```sh
# Publish only, then print the deploy command.
./gateway/k8s/publish-and-deploy.sh

# Publish and roll out in one command.
./gateway/k8s/publish-and-deploy.sh --deploy --context FBRDevAKSCluster

# Review the plan without contacting ACR, Docker or Kubernetes.
./gateway/k8s/publish-and-deploy.sh --deploy --dry-run
```

`--deploy` rolls out an existing Deployment only; the first deployment still
applies the FBR manifests. `--dry-run --local <image>` reads that candidate's
labels from the local Docker daemon (a read-only call) so the printed tag and
dirty-state check match what publishing would do.

## Local verification

```sh
./gateway/k8s/build-local.sh --tag gateway-local:dev
docker run --rm -p 8080:8080 -p 8081:8081 \
  -e GATEWAY_DATABASE_URL=postgresql://gateway_app:...@host.docker.internal:5432/gateway \
  -e GATEWAY_AUTH_SECRET_KEY=... \
  gateway-local:dev
```

The built-image test runs against the layered candidate, which exercises the
image the scripts actually publish:

```sh
./gateway/k8s/build-local.sh --platform linux/amd64
GATEWAY_TEST_IMAGE="publish-task-gateway-candidate:$(git rev-parse HEAD)" \
  python -m pytest -q gateway/tests/test_linux_image.py
```

## Tests

Run `ruby gateway/k8s/tests/acr-task.test.rb` to verify the rendered ACR task with Ruby and kubectl.

These three suites are offline (temp Git fixtures, stubbed `docker`, `az` and
`kubectl`; no registry, cluster or Docker daemon):

```sh
bash gateway/k8s/tests/cache-layers.test.sh
bash gateway/k8s/tests/pipeline.test.sh
bash gateway/k8s/tests/runtime-contract.test.sh
```

`docker-context.test.sh` exercises Docker's own `.dockerignore` filtering with a
synthetic workspace. It needs a local Docker daemon and skips itself when none
is reachable:

```sh
bash gateway/k8s/tests/docker-context.test.sh
```
