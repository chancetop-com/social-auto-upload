#!/usr/bin/env bash
# ============================================================
# Shared throwaway Git fixture setup for offline gateway/k8s/tests/ suites.
#
# Creates an isolated Git repository populated with the Gateway build inputs
# without touching the real repository.
# ============================================================

GATEWAY_FIXTURE_FILES=(
  .gitignore
  gateway/.dockerignore
  gateway/pyproject.toml
  gateway/requirements.lock
  gateway/sau_gateway/__init__.py
  gateway/sau_gateway/__main__.py
  gateway/sau_gateway/app.py
  gateway/sau_gateway/database.py
  gateway/sau_gateway/alembic/__init__.py
  gateway/sau_gateway/alembic/env.py
  gateway/sau_gateway/alembic/script.py.mako
  gateway/sau_gateway/alembic/versions/__init__.py
  gateway/k8s/Dockerfile
  gateway/k8s/build-app.yaml
  gateway/k8s/build-local.sh
  gateway/k8s/build-gateway.sh
  gateway/k8s/deploy-gateway.sh
  gateway/k8s/verify-database.py
  gateway/k8s/publish-and-deploy.sh
  gateway/k8s/lib/build-cache.sh
  gateway/k8s/lib/acr-run.sh
  gateway/k8s/lib/json.sh
)

# Usage: setup_gateway_fixture_repo <dest_dir> <test_name>
setup_gateway_fixture_repo() {
  local dest="$1"
  local author_name="$2"
  local repo_root="$3"
  local rel

  mkdir -p "$dest"
  git -C "$dest" init -q
  git -C "$dest" config user.email "test@example.invalid"
  git -C "$dest" config user.name "$author_name"

  for rel in "${GATEWAY_FIXTURE_FILES[@]}"; do
    mkdir -p "$dest/$(dirname -- "$rel")"
    cp -p "$repo_root/$rel" "$dest/$rel"
  done
  chmod +x \
    "$dest/gateway/k8s/build-local.sh" \
    "$dest/gateway/k8s/build-gateway.sh" \
    "$dest/gateway/k8s/deploy-gateway.sh" \
    "$dest/gateway/k8s/publish-and-deploy.sh" \
    "$dest/gateway/k8s/lib/build-cache.sh" \
    "$dest/gateway/k8s/lib/json.sh"

  git -C "$dest" add -A
  git -C "$dest" commit -q -m "fixture initial"
}
