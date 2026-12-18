"""Validate recorded signed traffic and service counters for each replay."""

import json
import sys
from pathlib import Path


def validate_batch(run):
    n, mode = run["nodes"], run["mode"]
    c, h, d = round(n / 5.5), round(n / 6), n if mode == "installed" else 0
    assert run["total_http"]["requests"] == c + h + d
    assert run["claim_checks"] == c
    assert run["paths"]["/publish-task/claim"]["requests"] == c
    assert run["paths"].get("/session/release/discover", {}).get("requests", 0) == d
    path = "/session/heartbeat" if mode == "v3" else "/session/report"
    assert run["paths"][path]["requests"] == h
    assert run["pool_peak"] <= 15
    assert run["waiters_end"] == run["pool_held_end"] == run["evictions"] == 0
    if mode == "v3":
        assert run["writes"] == run["lock_calls"] == 0
        # One shared refresh can coincide with a healthy 5 s sample.
        assert run["sql"] <= 7 * c + 1
        assert run["transactions"] <= 3 * c + 1
        assert run["paths"][path]["transactions"] <= 1
    else:
        assert run["writes"] == c + 2 * h + d
        assert run["sql"] == 7 * c + 4 * h + 9 * d
        assert run["transactions"] == 3 * c + h + d


def validate_duration(run):
    assert not run.get("interrupted"), run["interrupted"]
    n, mode, elapsed = run["nodes"], run["mode"], run["elapsed_s"]
    if "client_pools" in run:  # older captures asserted the same in the live driver
        assert run["nodes_after_cancel"] == run["online_after_cancel"] == run["ready_after_cancel"] == n
        assert run["all_ready_after_cancel"]
    assert elapsed >= run["duration"] >= 180 and run["warm_s"] >= 30
    assert run["remaining_waiters"] == run["remaining_connections"] == run["evictions"] == 0
    assert run["pool_peak"] <= 15 and 0 < run["waiter_peak"] <= n
    paths = run["paths"]
    claim = paths["/publish-task/claim"]
    update = paths["/session/heartbeat" if mode == "v3" else "/session/report"]
    assert not any(path["errors"] for path in paths.values())
    assert claim["finished"] >= 5 * n and update["finished"] >= 5 * n
    assert ("/session/release/discover" in paths) == (mode == "installed")
    assert ("/session/heartbeat" in paths) == (mode == "v3")
    assert ("/session/report" in paths) == (mode != "v3")
    if mode == "installed":
        assert paths["/session/release/discover"]["finished"] >= n
    if mode == "v3":
        assert not run.get("server_heartbeat_failures") and not run.get("redis_failures")
        assert not any(path["writes"] or path["lock_calls"] for path in paths.values())
        assert abs(paths["background"]["transactions"] - elapsed / 5) <= 1
        assert run["parked_without_db"] > 0
        # Requests on either edge may have arrived before their SQL, or may
        # still be completing. Already parked requests need no more SQL.
        claims = claim["started"] + n - run["initial_waiters"]
        refresh = 1 + int(elapsed / 10)
        assert update["sql"] == update["transactions"] <= refresh
        assert claim["transactions"] + update["transactions"] <= 3 * claims + refresh
        assert claim["sql"] + update["sql"] <= 6 * claims + refresh


def validate_steady(run):
    n = run["nodes"]
    s = run["elapsed_s"]
    assert s >= 180
    assert run["waiter_peak"] == n
    assert run["waiters_end"] == run["pool_held_end"] == 0
    assert run["parked_without_db"] > 0
    paths = run["paths"]
    assert not any(p.get("writes") or p.get("lock_calls") for p in paths.values())
    assert not paths.get("/session/release/discover") and not paths.get("/session/report")
    c = paths["/publish-task/claim"]
    h = paths["/session/heartbeat"]
    assert c["started"] == c["finished"] == run["claim_checks"]
    assert h["finished"] >= 5 * n and c["finished"] >= 5 * n
    assert not any(p.get("errors") for p in paths.values())
    assert abs(paths["background"]["transactions"] - s / 5) <= 1
    assert c["transactions"] - 3 * c["started"] + h["transactions"] <= 1 + int(s / 10)


def validate_parked(run):
    n = run["nodes"]
    assert run["claim_checks"] == run["waiter_peak"] == run["parked_without_db"] == n
    assert run["waiters_end"] == run["pool_held_end"] == 0
    assert run["paths"]["/publish-task/claim"]["started"] == n
    assert run["paths"]["/publish-task/claim"]["writes"] == 0
    assert run["peak"]["sockets"] >= 2 * n
    assert run["after"]["sockets"] < run["peak"]["sockets"] - n


def validate_quiet(run):
    idle = run["silent"]
    assert idle["elapsed_s"] > 10
    assert not any(p["transactions"] for p in idle["paths"].values())
    for key in ["heartbeats", "full"]:
        phase = run[key]
        assert not phase["claim_checks"] and not phase["waiter_peak"]
        assert not phase["paths"].get("background", {}).get("sql")
        path = phase["paths"]["/session/heartbeat"]
        assert path["started"] == path["finished"] == run["nodes"]
        assert path["writes"] == path["errors"] == 0
        assert 1 <= path["sql"] == path["transactions"] <= 2


def validate_dual(run):
    n = run["nodes"] // 2
    for cycle in run["cycles"]:
        for side in ("driver", "gateway"):
            r = cycle[side]
            assert r["waiter_peak"] == r["parked_without_db"] == r["claim_checks"] == n
            assert not r["waiters_end"] and not r["pool_held_end"]
            assert r["held"] == r["paths"]["/publish-task/claim"]["writes"] == 0
            assert r["peak"]["sockets"] >= n
            assert r["after"]["sockets"] < r["peak"]["sockets"] - n // 2
            assert r["paths"]["background"]["transactions"] >= 2
            paths = r["paths"]
            extra = paths["/publish-task/claim"]["transactions"] - 3 * n
            assert 1 <= extra + paths["/session/heartbeat"]["transactions"] <= 2


def validate_fault(run):
    n = run["nodes"]
    for key in ("timeout", "disconnect", "drain"):
        phase = run[key]
        assert phase["waiter_peak"] == n
        assert phase["closed"]["sockets"] < phase["peak"]["sockets"] - n
        assert phase["waiters_end"] == phase["pool_held_end"] == 0
        assert phase["paths"]["/publish-task/claim"]["started"] == n
    assert run["disconnect"]["lost"] == n
    assert run["timeout"]["paths"]["/publish-task/claim"]["finished"] == n
    assert run["drain"]["paths"]["/publish-task/claim"]["finished"] == n
    assert run["recovery"]["reports"] == n
    assert run["recovery"]["claim_checks"] > n
    assert run["recovery"]["status"] == "rebuilding"


def validate_load(run):
    n = run["nodes"]
    backlog, upgrade = run["backlog"], run["upgrade"]
    assert backlog["claimed"] == n and not backlog["expired"]
    assert upgrade["confirmed"] == n and not upgrade["duplicates"]
    assert upgrade["online_ready"]
    assert 0 < upgrade["missed_notice_ms"] < 40000
    for sample in [backlog, upgrade]:
        assert sample["pool_peak"] <= 15
        assert not sample["waiters_end"] and not sample["pool_held_end"]


if __name__ == "__main__":
    validators = {
        "steady": validate_steady,
        "parked": validate_parked,
        "dual": validate_dual,
        "quiet": validate_quiet,
        "fault": validate_fault,
        "load": validate_load,
    }
    if not __debug__ or not sys.argv[1:]:
        raise SystemExit("Supply at least one recorded JSON file and enable assertions")
    for name in sys.argv[1:]:
        run = json.loads(Path(name).read_text())
        if run.get("duration"):
            validate_duration(run)
        else:
            validators.get(run["mode"], validate_batch)(run)
        print("PASS", name)
