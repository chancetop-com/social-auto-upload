#!/bin/sh
set -eu
cd -- "$(dirname "$0")"
versions=.versions
# rename(2) treats the destination as an exact path if a concurrent start wins.
move_dir() { /usr/bin/perl -e 'rename($ARGV[0],$ARGV[1]) or die "rename: $!"' "$1" "$2"; }
while :; do
    if [ -f "$versions/rollback" ]; then
        if [ -d "$versions/previous" ]; then
            if [ -d program ]; then move_dir program "$versions/rejected"; fi
            move_dir "$versions/previous" program
        fi
    elif [ -f "$versions/switch" ]; then
        if [ -d "$versions/next" ]; then
            if [ -d program ]; then test ! -e "$versions/previous"; move_dir program "$versions/previous"; fi
            move_dir "$versions/next" program
        fi
        if [ ! -f program/release.revision ] || [ "$(cat program/release.revision)" != "$(cat "$versions/switch")" ]; then
            [ -d "$versions/previous" ] || [ -f program/release.revision ] || exit 1
            touch "$versions/repair" "$versions/rollback"
            continue
        fi
    fi
    [ "${1:-}" != recover ] || exit 0
    if [ -f state/disabled ] || [ -f state/uninstalled ]; then exit 0; fi
    if [ -d "$versions/previous" ] && ! program/runtime/bin/python -IB -m sau_worker.desktop _probe-install; then
        touch "$versions/rollback"
        continue
    fi
    rc=0
    program/runtime/bin/python -IB -m sau_worker.desktop _supervise || rc=$?
    [ "$rc" = 75 ] || exit "$rc"
done
