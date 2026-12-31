#!/usr/bin/env bash
# Run from the clean application checkout on the linux/amd64 Jenkins agent.
set -euo pipefail
if [[ $# != 1 || ${WORKSPACE:-} != /* || "$WORKSPACE" == / || "$1" != "$WORKSPACE/image" ]]; then
  echo 'Usage: bash gateway/k8s/jenkins/build.sh "$WORKSPACE/image"' >&2
  exit 2
fi
if [[ $(uname -sm) != 'Linux x86_64' ]]; then
  echo 'The gateway image requires a Linux x86_64 wheel builder.' >&2
  exit 2
fi

image=$1
tools="$WORKSPACE/gateway-tools"
venv="$WORKSPACE/gateway-venv"
rm -rf -- "$image"
mkdir -p "$tools" "$image/wheelhouse"
export UV_CACHE_DIR="$tools/uv-cache" UV_PYTHON_INSTALL_DIR="$tools/python" UV_NO_CONFIG=1
export PIP_CACHE_DIR="$tools/pip-cache" PIP_CONFIG_FILE=/dev/null PIP_DISABLE_PIP_VERSION_CHECK=1

# Bootstrap without pip, ensurepip, a compiler or changes to the agent.
version=0.11.32
if [[ $(uv --version 2>/dev/null | cut -d ' ' -f 2 || true) != "$version" ]]; then
  archive="uv-x86_64-unknown-linux-gnu"
  bundle="$tools/uv-$version.tar.gz"
  if [[ ! -f $bundle ]]; then
    curl --disable --fail --silent --show-error --location --proto '=https' \
      "https://github.com/astral-sh/uv/releases/download/$version/$archive.tar.gz" \
      --output "$bundle.part"
    mv "$bundle.part" "$bundle"
  fi
  echo "aab924fd522efd06f1c5f3b93a243864fc453132c94b2dc49f1371b528a4b967  $bundle" | sha256sum -c - || {
    rm -f "$bundle"
    exit 1
  }
  tar -xzf "$bundle" -C "$tools" --strip-components=1 "$archive/uv"
  export PATH="$tools:$PATH"
fi
python=python3.11
if ! command -v "$python" >/dev/null; then
  # uv verifies the standalone interpreter against its bundled release metadata.
  python=3.11.15
  uv python install --no-bin "$python"
fi
uv venv --clear --no-project --python "$python" "$venv"
python="$venv/bin/python"
uv pip install --python "$python" --only-binary :all: --require-hashes -r gateway/k8s/jenkins/tools.lock

uv build --offline --python "$python" --wheel --no-build-isolation --no-create-gitignore \
  --out-dir "$image/wheelhouse" gateway
"$python" -m pip download --only-binary :all: --require-hashes --no-deps \
  -r gateway/requirements.lock --dest "$image/wheelhouse"

# The later database stage uses exactly the wheels sent to ACR.
"$python" -m pip --isolated install --no-index --find-links "$image/wheelhouse" publish-task-gateway-web-api
cp gateway/k8s/jenkins/Dockerfile "$image/Dockerfile"
