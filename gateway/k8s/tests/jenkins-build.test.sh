#!/usr/bin/env bash
# Offline, using the same Python 3.11 and uv as the Jenkins agent.
# Pass a local directory of wheels for requirements.lock and jenkins/tools.lock.
set -euo pipefail
cd "$(dirname "$0")/../../.."
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
export WORKSPACE="$work/gateway job"
mkdir -p "$WORKSPACE/image" "$WORKSPACE/source/gateway" "$WORKSPACE/bin"
touch "$WORKSPACE/image/stale.whl"
cp -R gateway/{sau_gateway,pyproject.toml,requirements.lock} "$WORKSPACE/source/gateway/"
mkdir "$WORKSPACE/source/gateway/k8s"
cp -R gateway/k8s/jenkins "$WORKSPACE/source/gateway/k8s/"
cd "$WORKSPACE/source"

export PIP_NO_INDEX=1 UV_NO_INDEX=1 UV_OFFLINE=1
export PIP_FIND_LINKS="${1:?pass an absolute path to an offline wheel directory}"
export UV_FIND_LINKS="$PIP_FIND_LINKS"
printf '#!/bin/sh\nexit 82\n' > "$WORKSPACE/bin/curl"
chmod +x "$WORKSPACE/bin/curl"
export PATH="$WORKSPACE/bin:$PATH"

bash gateway/k8s/jenkins/build.sh "$WORKSPACE/image"
cd "$WORKSPACE"
cmp source/gateway/k8s/jenkins/Dockerfile image/Dockerfile
python3.11 -I - <<'PY'
from pathlib import Path
import re
import tomllib

image = Path('image')
assert sorted(p.name for p in image.iterdir()) == ['Dockerfile', 'wheelhouse']
packages = set()
for wheel in (image / 'wheelhouse').iterdir():
    assert wheel.is_file() and wheel.suffix == '.whl'
    name, version, *_ = wheel.name.split('-')
    packages.add((name.replace('_', '-').lower(), version))
locked = Path('source/gateway/requirements.lock').read_text()
expected = set(re.findall(r'^([\w-]+)==([^\s]+)', locked, re.M))
project = tomllib.loads(Path('source/gateway/pyproject.toml').read_text())['project']
assert packages == expected | {(project['name'], project['version'])}
PY
gateway-venv/bin/publish-task-gateway-web-api --help >/dev/null
echo "Jenkins output contains the fixed Dockerfile and only locked wheels. CLI runs outside source."

# An available package outside the lock must not fill a hole in the migration
# environment. The same incomplete context would fail to install inside ACR.
cd source
awk '/^[a-z]/ {skip = /^alembic==/} !skip' gateway/requirements.lock > "$work/incomplete"
mv "$work/incomplete" gateway/requirements.lock
if bash gateway/k8s/jenkins/build.sh "$WORKSPACE/image" > "$work/missing.log" 2>&1; then
  echo "Unexpectedly installed a dependency missing from the lock." >&2
  exit 1
fi
grep -Ei '^ERROR: .*alembic' "$work/missing.log" >/dev/null
echo "Missing locked dependency stops packaging."
