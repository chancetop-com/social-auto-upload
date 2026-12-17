"""Signed, loopback Worker coverage for capacity and dispatch measurements."""
import asyncio

import pytest

from dispatch_fixture import dispatch
from test_publish_api import postiz, video


@pytest.mark.asyncio
async def test_single_target_claim_emits_a_wakeup_after_the_empty_check(dispatch, postiz):
    worker = dispatch.worker("target")
    await worker.report()
    task = dict(video("single"), profileId="target")
    postiz[1]["task"] = task
    poll = asyncio.create_task(worker.claim())
    await dispatch.metrics.wait_checks(1)
    assert dispatch.metrics.checked_out == 0
    dispatch.api.internal.post("/internal/occurrences", json=task).raise_for_status()
    record = await poll
    assert record["workflowId"] == "single"
    assert dispatch.metrics.woken == {worker.session_id}
    assert (await worker.finish(record))["state"] == "succeeded"
    assert len(postiz[0]) == len(dispatch.uploads()) == 1


@pytest.mark.asyncio
async def test_heartbeat_and_empty_claim_have_separate_database_costs(dispatch):
    worker = dispatch.worker("idle")
    await worker.report()
    metrics = dispatch.metrics
    metrics.reset()
    await worker.report_session()
    assert await worker.claim(0) is None
    heartbeat = metrics.cost("/session/report")
    claim = metrics.cost("/publish-task/claim")
    assert heartbeat["rows"]["desktop_session"] == 1
    assert heartbeat["rows"]["desktop_installation"] == 1
    for sample in (heartbeat, claim):
        assert sample["sql"] >= sample["transactions"] > 0
        assert sample["pool_peak"] == 1
        assert sample["queue_ms"] >= 0
    assert metrics.checked_out == 0


@pytest.mark.asyncio
async def test_shared_profile_benchmark_reports_one_hit_per_eligible_event(dispatch):
    workers = [dispatch.worker("shared") for _ in range(2)]
    await asyncio.gather(*(worker.report() for worker in workers))
    polls = [asyncio.create_task(worker.claim()) for worker in workers]
    try:
        metrics = dispatch.metrics
        await metrics.wait_checks(2)
        metrics.reset()
        dispatch.api.internal.post("/internal/occurrences", json=dict(video("one"), profileId="shared")).raise_for_status()
        finished, _ = await asyncio.wait(polls, return_when=asyncio.FIRST_COMPLETED)
        assert [p.result()["workflowId"] for p in finished] == ["one"]
        sample = metrics.sample({worker.session_id for worker in workers})
        assert sample["eligible_events"] == sample["hits"] == 1
        assert 1 <= sample["waiters"] <= 2
        assert sample["notified_checks"] >= sample["waiters"]
    finally:
        for poll in polls:
            poll.cancel()
        await asyncio.gather(*polls, return_exceptions=True)
