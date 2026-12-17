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
