"""Explicit local benchmark. Run with pytest -s gateway/tests/dispatch_load.py."""
import asyncio
import json
import math
import os
import time

import pytest

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from test_publish_api import postiz, video


def percentiles(values):
    samples = sorted(values)
    return {f"p{p}": round(samples[math.ceil(p * len(samples) / 100) - 1], 3)
            for p in (50, 95, 99)}


async def timed(awaitable):
    start = time.monotonic()
    result = await awaitable
    return result, (time.monotonic() - start) * 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [int(n) for n in os.getenv("DISPATCH_NODES", "10,100").split(",")])
async def test_dispatch_load(dispatch, postiz, count):
    # Limit simultaneous cold TLS handshakes. Separate enrollment from measured work.
    workers = [dispatch.worker(f"worker-{i}") for i in range(count)]
    metrics = dispatch.metrics
    for i in range(0, count, 32):
        await asyncio.gather(*(w.report() for w in workers[i:i + 32]))
    metrics.reset()
    heartbeat = await asyncio.gather(*(timed(w.report_session()) for w in workers))
    result = {"nodes": count, "heartbeat": {**metrics.sample(),
              "latency_ms": percentiles([elapsed for _, elapsed in heartbeat])}}

    metrics.reset()
    idle = await asyncio.gather(*(timed(w.claim()) for w in workers))
    assert all(record is None for record, _ in idle)
    result["idle"] = {**metrics.sample(), "latency_ms": percentiles([ms for _, ms in idle])}

    target = workers[0]
    task = dict(video("single"), profileId="worker-0")
    postiz[1]["task"] = task
    with live_gateway(tls=dispatch.tls, middleware=metrics.middleware) as publisher:
        metrics.reset()
        polls = [asyncio.create_task(w.claim(30)) for w in workers]
        try:
            await metrics.wait_checks(count, timeout=25)
            assert {s for s, _, _ in metrics.checks} == {w.session_id for w in workers}
            result["entrance"] = metrics.sample()
            metrics.reset()
            publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
            record = await polls[0]
            elapsed = (time.monotonic() - metrics.started) * 1000
            assert record and record["workflowId"] == "single"
            # Wait for unrelated broadcast work to settle before isolating finish/release.
            while True:
                snapshot = len(metrics.checks)
                await asyncio.sleep(.25)
                if snapshot == len(metrics.checks) and metrics.checked_out == 0:
                    break
            result["event"] = {**metrics.sample({target.session_id}), "latency_ms": round(elapsed, 3)}
            assert not any(poll.done() for poll in polls[1:])
        finally:
            for poll in polls:
                poll.cancel()
            await asyncio.gather(*polls, return_exceptions=True)
    assert (await target.finish(record))["state"] == "succeeded"
    assert len(dispatch.uploads()) == len(postiz[0]) == 1
    print("DISPATCH", json.dumps(result))


def history(dsn, owners):
    """10k completed commands per synthetic desktop. No writes to the live lease table."""
    import psycopg
    from psycopg.types.json import Jsonb

    with psycopg.connect(dsn) as db:
        db.execute("""
            INSERT INTO occurrence (workflow_id, session_id, task, state, command_ended_at,
                                    claimed_at, completed_at, receipt, receipt_history)
            SELECT id, (%s::uuid[])[1 + (i %% 10)], %s::jsonb || jsonb_build_object('workflowId', id),
                   'succeeded', now(), now() - interval '1 minute', now(), receipt, jsonb_build_array(receipt)
            FROM generate_series(1, 100000) i,
                 LATERAL (SELECT 'past-' || i AS id) x,
                 (SELECT '{"cliInvoked":true,"exitCode":0,"outcome":"published"}'::jsonb AS receipt) r
        """, (owners, Jsonb(video("history"))))
        db.execute("ANALYZE occurrence")


def capacity_plan(dsn, session):
    """Capture the capacity statement on a dedicated connection. Replay without binding any times in tests."""
    from sqlalchemy import event
    from sau_gateway.leases import occupied_slots
    from sau_gateway.schema import build_engine

    engine = build_engine(dsn, null_pool=True)
    try:
        with engine.connect() as db:
            capture = []

            def remember(connection, cursor, sql, params, *args):
                capture.append((sql, params))

            event.listen(db, "before_cursor_execute", remember)
            assert occupied_slots(db, session) == 2
            event.remove(db, "before_cursor_execute", remember)
            statement, params = capture[-1]
            query = "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement
            samples = [db.exec_driver_sql(query, params).scalar_one()[0] for _ in range(20)]
            plan = samples[-1]["Plan"]

            def nodes(item):
                yield item["Node Type"] + " " + item.get("Index Name", item.get("Relation Name", ""))
                for child in item.get("Plans", []):
                    yield from nodes(child)

            return {"ms": percentiles([s["Execution Time"] for s in samples]),
                    "plan": list(nodes(plan)), "shared_hits": plan["Shared Hit Blocks"]}
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_history_upgrade(dispatch, gateway_env):
    import psycopg
    from sau_gateway.database import downgrade, migrate

    downgrade(gateway_env, "0003_desktop_session_reported_at")
    api = dispatch.api.internal
    workers = [dispatch.worker(f"probe-{i}") for i in range(10)]
    busy = dispatch.worker("busy-1,busy-2", capacity=3)
    await asyncio.gather(*(worker.report() for worker in [busy, *workers]))
    for i in (1, 2):
        task = dict(video(f"busy-{i}"), profileId=f"busy-{i}")
        api.post("/internal/occurrences", json=task).raise_for_status()
        assert (await busy.claim(0))["workflowId"] == task["workflowId"]
    history(gateway_env, [w.session_id for w in workers])
    result = {"before": capacity_plan(gateway_env, busy.session_id)}

    async def upgrade():
        start = time.monotonic()
        await asyncio.to_thread(migrate, gateway_env)
        return start, time.monotonic()

    async def wave(phase):
        for i in range(len(workers)):
            task = dict(workflowId=f"{phase}-{i}", provider="local-chrome", profileId=f"probe-{i}",
                        platform="tiktok", action="check", requiredCapability="tiktok.check")
            api.post("/internal/occurrences", json=task).raise_for_status()

        async def probe(worker):
            start = time.monotonic()
            record = await worker.claim(0)
            return start, time.monotonic(), record

        probes = [probe(w) for w in workers]
        if phase == "during":
            (begin, end), *samples = await asyncio.gather(upgrade(), *probes)
            result["migration_ms"] = round((end - begin) * 1000, 2)
            result["overlapping_requests"] = sum(start < end and stop > begin for start, stop, _ in samples)
        else:
            samples = await asyncio.gather(*probes)
        result[phase + "_claim_ms"] = percentiles([(stop - start) * 1000 for start, stop, _ in samples])
        for i, (worker, (_, _, record)) in enumerate(zip(workers, samples)):
            assert record["workflowId"] == f"{phase}-{i}"
            assert (await worker.finish(record))["state"] == "succeeded"

    await wave("before")
    await wave("during")
    with psycopg.connect(gateway_env) as db:
        db.execute("ANALYZE occurrence")
    result["after"] = capacity_plan(gateway_env, busy.session_id)
    await wave("after")
    print("HISTORY", json.dumps(result))
