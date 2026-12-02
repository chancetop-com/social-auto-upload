#!/bin/sh
# Usage: bootstrap.sh [--migrate] REVISION [INSTALL_ROOT]
#        bootstrap.sh [--migrate] --approved [INSTALL_ROOT]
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

# uv nests integrity errors under a generic "Failed to download" header. Report
# a deterministic lock/source defect as 65 so the approved bootstrap pauses the
# release. A solver failure only counts as a defect when no transient marker
# shows the index was unreachable, the cache was cold or the network disabled.
uv_lock_defect='hash mismatch|hashes are required|missing a hash|does not match the hashes|does not match the expected hash|invalid requirement|failed to parse'
uv_source_defect='failed to parse|pyproject\.toml|build backend returned an error|syntaxerror|importerror|modulenotfounderror|attributeerror|does not appear to be a python project|invalid metadata'
uv_solver_defect='no solution found|no wheels with a matching|no matching distribution|unsatisfiable'
uv_transient='failed to fetch|failed to download|error sending request|request failed|client error|timed out|timeout|temporary failure|name or service not known|nodename nor servname|network is unreachable|network was disabled|connection refused|connection reset|broken pipe|could not connect|proxy|ssl|tls|certificate|no cached|not found in the cache|offline|failed to resolve requirements from `build-system\.requires`|failed to resolve requirements from build-system\.requires|failed to install build dependencies|http status 429|http status 500|http status 502|http status 503|http status 504|502 bad gateway|503 service unavailable|504 gateway timeout'

uv_install() {
    kind=$1
    shift
    err=$stage/uv.err
    if "$@" 2>"$err"; then cat "$err" >&2; return 0; fi
    cat "$err" >&2
    if [ "$kind" = source ]; then
        if grep -Eiq "$uv_source_defect" "$err"; then exit 65; fi
    elif grep -Eiq "$uv_lock_defect" "$err"; then
        exit 65
    fi
    if [ "$kind" = lock ] && ! grep -Eiq "$uv_transient" "$err" && grep -Eiq "$uv_solver_defect" "$err"; then
        exit 65
    fi
    exit 1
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
    if [ -n "${SAU_REPO_URL:-}" ]; then
        repo_url=$SAU_REPO_URL
    elif [ -n "${SAU_GITHUB_TOKEN:-}" ] && [ -z "${SAU_GIT_SSH_KEY:-}" ]; then
        repo_url=https://github.com/chancetop-com/social-auto-upload.git
    else
        repo_url=git@github.com:chancetop-com/social-auto-upload.git
    fi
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
    "$uv_bin" venv --managed-python --no-config --python "${SAU_PYTHON_VERSION:-3.11}" "$stage/image/runtime"
    py="$stage/image/runtime/bin/python"
    /usr/bin/perl -MCwd=abs_path -e '
        my ($py, $dir) = map { abs_path($_) } @ARGV;
        die "Worker Python is outside UV_PYTHON_INSTALL_DIR\n" unless defined($py) && defined($dir) && index($py, "$dir/") == 0;
    ' "$py" "$UV_PYTHON_INSTALL_DIR"
    if [ -n "${SAU_PIP_INDEX_URL:-}" ]; then
        uv_install lock "$uv_bin" pip install --no-config --python "$py" --only-binary :all: --require-hashes --default-index "$SAU_PIP_INDEX_URL" -r "$stage/source/desktop/requirements.lock"
        uv_install source "$uv_bin" pip install --no-config --python "$py" --no-deps --default-index "$SAU_PIP_INDEX_URL" "$stage/source" "$stage/source/cli-service"
    else
        uv_install lock "$uv_bin" pip install --no-config --python "$py" --only-binary :all: --require-hashes -r "$stage/source/desktop/requirements.lock"
        uv_install source "$uv_bin" pip install --no-config --python "$py" --no-deps "$stage/source" "$stage/source/cli-service"
    fi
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

SAU_BOOTSTRAP_MIGRATE=${SAU_BOOTSTRAP_MIGRATE:-0}
mode=auto
arg1=
arg2=
count=0
for arg in "$@"; do
    case "$arg" in
        --migrate) SAU_BOOTSTRAP_MIGRATE=1 ;;
        --approved) mode=approved ;;
        *)
            count=$((count + 1))
            if [ "$count" = 1 ]; then
                arg1=$arg
            elif [ "$count" = 2 ]; then
                arg2=$arg
            else
                echo "Expected REVISION [INSTALL_ROOT]" >&2
                exit 2
            fi
            ;;
    esac
done
export SAU_BOOTSTRAP_MIGRATE
if [ "$mode" = approved ]; then env_root=$arg1; else env_root=$arg2; fi
install_state="${env_root:-$HOME/Library/Application Support/social-auto-upload}/state"
env_file="$install_state/.env"
case "$install_state" in /*) ;; *) install_state="$PWD/$install_state" ;; esac
if [ -f "$env_file" ] && [ "${SAU_BOOTSTRAP_ENV_LOADED:-}" != 1 ]; then
    exec /usr/bin/perl "$(dirname "$0")/bootstrap_env.pl" "$env_file" /bin/sh "$0" "$@"
fi
export UV_CACHE_DIR="${UV_CACHE_DIR:-$install_state/uv-cache}"
export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$install_state/uv-python}"
if [ "$mode" = approved ] || [ "$count" = 0 ]; then
    [ "$count" -le 1 ] || exit 2
    if [ "$count" = 1 ]; then set -- "$arg1"; else set --; fi
    . "$(dirname "$0")/approved.sh"
    exit $?
fi
if [ "$count" = 2 ]; then
    install_pinned "$arg1" "$arg2"
else
    install_pinned "$arg1"
fi
