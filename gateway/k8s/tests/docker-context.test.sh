#!/usr/bin/env bash
# ============================================================
# Exercise Docker's own .dockerignore filtering for the Gateway build context.
#
# Builds a synthetic workspace with gateway/.dockerignore and a scratch image
# that copies the whole context, then checks which files Docker actually sent.
# Needs a local Docker daemon; prints a skip line and exits 0 when none is
# reachable. Never contacts a registry.
#
# Usage: ./gateway/k8s/tests/docker-context.test.sh
# ============================================================
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
GATEWAY_DIR="$(cd -- "$SCRIPT_DIR/../.." && pwd)"

# shellcheck source=lib/assert.sh
. "$SCRIPT_DIR/lib/assert.sh"

if ! docker info >/dev/null 2>&1; then
  echo "docker-context: skipped (no Docker daemon reachable)"
  exit 0
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/gateway-docker-context.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

CONTEXT="$WORK/context"
OUT="$WORK/out"
mkdir -p "$CONTEXT"
cp "$GATEWAY_DIR/.dockerignore" "$CONTEXT/.dockerignore"

# "yes" files must reach the image; "no" files must be filtered out.
CASES="$WORK/cases"
cat > "$CASES" <<'CASES'
yes pyproject.toml
yes requirements.lock
yes k8s/Dockerfile
no k8s/jenkins/Dockerfile
yes sau_gateway/__init__.py
yes sau_gateway/app.py
yes sau_gateway/alembic/env.py
yes sau_gateway/alembic/script.py.mako
yes sau_gateway/alembic/versions/0001_initial.py
no k8s/README.md
no k8s/build-local.sh
no k8s/BUILD_PROVENANCE.json
no sau_gateway/tests/test_app.py
no sau_gateway/py.typed
no sau_gateway/alembic.ini
no README.md
no .env
no __pycache__/app.cpython-311.pyc
no publish_task_gateway_web_api.egg-info/PKG-INFO
no .pytest_cache/v/cache/lastfailed
CASES

while read -r _expected file; do
  mkdir -p "$CONTEXT/$(dirname -- "$file")"
  printf 'x\n' > "$CONTEXT/$file"
done < "$CASES"

printf 'FROM scratch\nCOPY . /\n' > "$WORK/copy.Dockerfile"

echo "gateway/k8s/tests/docker-context.test.sh"
if ! docker build --network=none --progress=plain \
    --file "$WORK/copy.Dockerfile" --output "type=local,dest=$OUT" "$CONTEXT" \
    >"$WORK/build.log" 2>&1; then
  sed 's/^/       | /' "$WORK/build.log" >&2
  no "docker context build succeeds"
  report_and_exit "docker-context"
fi
ok "docker context build succeeds"

while read -r expected file; do
  actual=no
  if [ -f "$OUT/$file" ]; then actual=yes; fi
  if [ "$actual" = "$expected" ]; then
    ok "context $([ "$expected" = yes ] && echo includes || echo excludes) $file"
  else
    no "context $([ "$expected" = yes ] && echo includes || echo excludes) $file (got $actual)"
  fi
done < "$CASES"

report_and_exit "docker-context"
