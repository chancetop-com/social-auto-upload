#!/bin/sh
# Usage: bootstrap.sh REVISION [INSTALL_ROOT]
#        bootstrap.sh --approved [INSTALL_ROOT]
set -eu
umask 077
test "$(/usr/bin/uname -s)" = Darwin || { echo "Requires macOS" >&2; exit 1; }
# Report hardware even when Terminal runs under Rosetta.
if [ "$(/usr/bin/uname -m)" = arm64 ] || [ "$(/usr/sbin/sysctl -n hw.optional.arm64 2>/dev/null || :)" = 1 ]; then
    target=macos-arm64
else
    target=macos-x86_64
fi

find_uv() {
    if [ -n "${SAU_UV_BIN:-}" ] && [ -x "$SAU_UV_BIN" ]; then
        printf '%s\n' "$SAU_UV_BIN"; return 0
    fi
    if command -v uv >/dev/null 2>&1; then
        command -v uv; return 0
    fi
    for candidate in "$HOME/.local/bin/uv" "/opt/homebrew/bin/uv" "/usr/local/bin/uv"; do
        if [ -x "$candidate" ]; then printf '%s\n' "$candidate"; return 0; fi
    done
    echo "uv not found; install uv or set SAU_UV_BIN" >&2
    return 1
}

install_pinned() (
    set -e
    test "$#" -ge 1 && test "$#" -le 2 || { echo "Expected REVISION [INSTALL_ROOT]" >&2; exit 2; }
    revision=$1
    case "$revision" in *[!0-9a-f]*) echo "Expected lowercase hex commit SHA" >&2; exit 2;; esac
    test "${#revision}" = 40 || { echo "Invalid commit SHA length" >&2; exit 2; }
    root=${2:-"$HOME/Library/Application Support/social-auto-upload"}
    mkdir -p -- "$root/state"
    root=$(cd -- "$root" && pwd -P)
    stage=$(/usr/bin/mktemp -d "$root/.bootstrap.XXXXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    trap 'exit 1' HUP INT TERM

    uv_bin=$(find_uv)
    repo_url=${SAU_REPO_URL:-git@github.com:chancetop-com/social-auto-upload.git}
    cache="$root/state/repo.git"
    export GIT_TERMINAL_PROMPT=0
    if [ -n "${SAU_GIT_SSH_KEY:-}" ]; then
        escaped_key=$(printf "%s" "$SAU_GIT_SSH_KEY" | sed "s/'/'\\\\''/g")
        export GIT_SSH_COMMAND="ssh -i '$escaped_key' -o IdentitiesOnly=yes -o BatchMode=yes"
    fi
    if [ -n "${SAU_GITHUB_TOKEN:-}" ]; then
        b64=$(printf "x-access-token:%s" "$SAU_GITHUB_TOKEN" | /usr/bin/base64 | tr -d '\n')
        export GIT_CONFIG_COUNT=1
        export GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader"
        export GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $b64"
    fi

    if [ ! -f "$cache/HEAD" ]; then
        git init --bare "$cache" >/dev/null
    fi
    if ! git --git-dir "$cache" cat-file -e "$revision^{commit}" 2>/dev/null; then
        if ! git --git-dir "$cache" fetch --depth=1 "$repo_url" "$revision" 2>/dev/null; then
            git --git-dir "$cache" fetch "$repo_url" "+refs/heads/*:refs/remotes/origin/*" "+refs/tags/*:refs/tags/*"
        fi
        git --git-dir "$cache" cat-file -e "$revision^{commit}"
    fi

    mkdir -p "$stage/source" "$stage/image"
    git --git-dir "$cache" archive --format=tar "$revision" | /usr/bin/tar -xf - -C "$stage/source"
    test -f "$stage/source/desktop/requirements.lock" && test -f "$stage/source/pyproject.toml" && test -f "$stage/source/cli-service/pyproject.toml" || {
        echo "Selected commit is missing desktop/requirements.lock or project manifests" >&2; exit 65
    }

    export PYTHONDONTWRITEBYTECODE=1
    "$uv_bin" venv --no-config --python "${SAU_PYTHON_VERSION:-3.11}" "$stage/image/runtime"
    py="$stage/image/runtime/bin/python"
    if [ -n "${SAU_PIP_INDEX_URL:-}" ]; then
        "$uv_bin" pip install --no-config --python "$py" --only-binary :all: --require-hashes --default-index "$SAU_PIP_INDEX_URL" -r "$stage/source/desktop/requirements.lock"
    else
        "$uv_bin" pip install --no-config --python "$py" --only-binary :all: --require-hashes -r "$stage/source/desktop/requirements.lock"
    fi
    "$uv_bin" pip install --no-config --python "$py" --no-deps "$stage/source" "$stage/source/cli-service"
    "$py" -IB - "$stage/image/release.json" "$revision" "$target" <<'PY'
import json, sys
import sau_worker
with open(sys.argv[1], "w", encoding="utf-8") as fh:
    json.dump({"schema": 1, "revision": sys.argv[2], "target": sys.argv[3], "version": sau_worker.__version__}, fh, sort_keys=True)
PY
    if [ -n "${SAU_BOOTSTRAP_ASSIGNMENT:-}" ]; then
        "$py" -IB -m sau_worker.desktop _verify "$revision" "$target" || exit 65
    fi
    "$py" -IB -m sau_worker.desktop install "$root" "$revision" "$target"
)

if [ "$#" = 0 ] || [ "${1:-}" = --approved ]; then
    [ "$#" -le 2 ] || exit 2
    if [ "$#" -gt 0 ]; then shift; fi
    . "$(dirname "$0")/approved.sh"
    exit $?
fi
install_pinned "$@"
