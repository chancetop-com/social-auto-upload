# Gateway Build & Deployment (`gateway/k8s/`)

This directory contains the layered Docker definitions, build/publish/deploy
scripts, shared cache helpers (`lib/`), and offline contract tests (`tests/`)
for the Gateway image (`publish-task-gateway-web-api`).

All local builds and remote Azure Container Registry (ACR) publishes use the
`gateway/` directory as the build context and `gateway/.dockerignore` rules.
The standalone multi-stage `gateway/Dockerfile` remains the self-contained
image used by the built-image test; the scripts here build the same runtime
through the cached dependency layer.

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
  image without them (for example the standalone verification image) is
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

## Two-Layer Cache Architecture

1. **`k8s/Dockerfile.deps`** — creates `/opt/gateway` from the digest-pinned
   `python:3.11-slim-bookworm` base and installs `gateway/pyproject.toml`
   dependencies plus the project, then discards `/build`. The tag is a
   16-character SHA-256 over the Python digest, `gateway/pyproject.toml`, and
   `k8s/Dockerfile.deps`, plus the platform.
2. **`k8s/Dockerfile`** — inherits the dependency image, deletes its entire
   `/build` tree, and reinstalls only the project
   (`pip install --no-deps --force-reinstall .`) from a fresh copy, then applies
   the runtime contract (non-root UID 65532, ports 8080/8081, `serve`
   entrypoint). Deleting the tree first matters because `COPY` merges
   directories and setuptools reuses any `build/lib` it finds: without the
   cleanup, modules, alembic migrations and entry points removed or renamed
   since the dependency image was built survive and are packaged.

| Layer | Local tag | ACR repository & tag | Invalidated when |
| --- | --- | --- | --- |
| Python deps | `publish-task-gateway-deps:<deps-hash>-<platform>` | `ops/publish-task-gateway-web-api-deps:<deps-hash>-<platform>` | `PYTHON_IMAGE` pin, `gateway/pyproject.toml`, or `k8s/Dockerfile.deps` changes |
| Application | `publish-task-gateway-candidate:<commit>` | `app/publish-task-gateway-web-api:<tag>` (+ `:latest` on clean tree only) | every application build; reuses the cached deps layer |

Both dependency-cache tags carry the Docker platform suffix, so an arm64 cache
image can never be reused for an amd64 build. Application tags are not
platform-scoped: publishing the same commit for two architectures under one
`--platform` setting overwrites the previous tag (and `:latest`), so publish one
platform per tag.

The local application build retags the resolved dependency image by its image
ID (`publish-task-gateway-deps:id-<sha>-<tmp>`) and builds from that reference,
so a concurrent `--rebuild-cache` cannot swap the parent between resolution and
build; the temporary tag is removed afterwards (best effort).

Normal `sau_gateway` source edits keep the deps layer and rebuild only the
application layer. `--rebuild-cache` skips the ACR deps lookup and rebuilds
the same deps tag (or rebuilds the local deps image with `--no-cache --pull`).
It cannot be combined with `--local`; rebuild the candidate with
`build-local.sh --rebuild-cache` first.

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
  through a private Git index and object directory. The dependency cache tag is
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
(`azure/dev/kube/resource/app/postiz/05-publish-task-gateway-web-api.yml`).
Apply those once for a first deployment; see the handoff runbook
`.scratch/postiz-sau-gateway/dev-apply.md` in the home repository.

For routine image releases, the deploy script patches both containers so the
`provision` initContainer and the server always run the same revision. It
verifies the Deployment and the named server container exist first; pass
`--container` when the container is not named after the Deployment:

```sh
./gateway/k8s/deploy-gateway.sh \
  --image fbrdevacr.azurecr.io/app/publish-task-gateway-web-api@sha256:... \
  --context FBRDevAKSCluster \
  --namespace dev
```

Environment defaults: `DEPLOY_NAMESPACE` (dev), `DEPLOY_DEPLOYMENT`
(`publish-task-gateway-web-api`), `DEPLOY_CONTEXT`, `DEPLOY_CONTAINER`
(`publish-task-gateway-web-api`, independent of `DEPLOY_DEPLOYMENT`),
`DEPLOY_PROVISION_CONTAINER` (`provision`), `DEPLOY_TIMEOUT_SECONDS` (600).
A Deployment without the `provision` initContainer is rejected; pass
`--allow-missing-provision` to update only the server container deliberately.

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

The self-contained image test continues to use `gateway/Dockerfile`:

```sh
docker build --platform linux/amd64 --build-arg SOURCE_REVISION="$(git rev-parse HEAD)" \
  -t gateway-local:verify gateway
GATEWAY_TEST_IMAGE=gateway-local:verify python -m pytest -q gateway/tests/test_linux_image.py
```

The same test also runs against a layered candidate, which exercises the image
the scripts actually publish:

```sh
./gateway/k8s/build-local.sh --platform linux/amd64
GATEWAY_TEST_IMAGE="publish-task-gateway-candidate:$(git rev-parse HEAD)" \
  python -m pytest -q gateway/tests/test_linux_image.py
```

## Tests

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
