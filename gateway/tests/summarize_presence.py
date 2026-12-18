"""Summarize short replay batches. Scenario files keep their phase-specific schemas."""

import csv
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

root = Path(sys.argv[1])
data = [json.loads(p.read_text()) for p in sorted(root.glob("*.json")) if p.stat().st_size]
trials = defaultdict(list)
paths = []
summary = []
for r in data:
    if "total_http" not in r:
        continue
    trials[(r["mode"], r["nodes"])].append(r)
    http = r["total_http"]
    desc = {k: r[k] for k in ("mode", "nodes", "trial", "started_utc", "window_s", "elapsed_s", "overrun_s", "cpu_s")}
    summary.append(
        dict(
            desc,
            **{k: v for k, v in http.items() if not isinstance(v, dict)},
            **{
                k: r[k]
                for k in (
                    "sql",
                    "transactions",
                    "writes",
                    "inflight_peak",
                    "pool_peak",
                    "pool_blocks",
                    "queue_ms",
                    "lock_calls",
                    "lock_sql_ms",
                    "lock_wait_estimate_ms",
                    "lock_waiters_peak",
                    "redis_packed_sends",
                    "redis_server_after_bytes",
                    "evictions",
                    "waiter_peak",
                    "waiters_end",
                    "pool_held_end",
                )
            },
            **{"peak_" + k: v for k, v in r["peak"].items()},
        )
    )
    for path, stats in r["paths"].items():
        row = dict(desc, path=path)
        for k, v in stats.items():
            if k in {"rows", "redis_commands"}:
                row[k] = json.dumps(v, sort_keys=True)
            elif isinstance(v, dict):
                row.update({k + "_" + sub: val for sub, val in v.items()})
            else:
                row[k] = v
        paths.append(row)
for name, rows in [("summary", summary), ("paths", paths)]:
    if not rows:
        continue
    with (root / f"{name}.csv").open("w") as f:
        w = csv.DictWriter(f, lineterminator="\n", fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        w.writeheader()
        w.writerows(rows)
print(
    "mode, n, trials, elapsed, CPU, 5s entered/done, SQL, tx, DML, pool_peak, queue_s, locks_s, HTTP / arrival P95 C H D"
)
for key, runs in sorted(trials.items()):

    def med(f, runs=runs):
        return round(statistics.median(f(r) for r in runs), 3)

    print(
        *key,
        len(runs),
        med(lambda r: r["elapsed_s"]),
        med(lambda r: r["cpu_s"]),
        med(lambda r: r["total_http"]["entered_by_5s"]),
        med(lambda r: r["total_http"]["finished_by_5s"]),
        *(med(lambda r, k=k: r[k]) for k in ["sql", "transactions", "writes", "pool_peak"]),
        med(lambda r: r["queue_ms"] / 1000),
        med(lambda r: r["lock_wait_estimate_ms"] / 1000),
        *[
            [med(lambda r, path=path, k=k: r["paths"][path][k]["p95"]) for k in ["latency_ms", "arrival_to_finish_ms"]]
            for path in ("/publish-task/claim", "/session/report", "/session/heartbeat", "/session/release/discover")
            if path in runs[0]["paths"]
        ],
    )
