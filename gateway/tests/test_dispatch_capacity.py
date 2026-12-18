"""Signed, loopback Worker coverage for capacity and dispatch measurements."""
import asyncio

import psycopg
from psycopg.types.json import Jsonb
import pytest

from sau_gateway.database import downgrade, migrate

from dispatch_fixture import dispatch, dispatch_lab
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
    full = await worker.report_session()
    assert full["heartbeatEnabled"]
    await worker.post("/session/heartbeat", {
        "sessionId": worker.session_id, "snapshotVersion": full["reportSequence"], "heartbeatSeq": 1,
    })
    assert await worker.claim(0) is None
    snapshot = metrics.cost("/session/report")
    heartbeat = metrics.cost("/session/heartbeat")
    claim = metrics.cost("/publish-task/claim")
    assert snapshot["rows"] == {"desktop_session": 1}
    assert heartbeat["sql"] == heartbeat["transactions"] == heartbeat["writes"] == 0
    assert claim["writes"] == 0
    for sample in (snapshot, claim):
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


@pytest.mark.asyncio
async def test_capacity_survives_upgrade_with_legacy_and_live_commands(gateway_env, postiz, tmp_path, monkeypatch):
    tasks = {name: dict(video(name), profileId=name) for name in ("done", "active", "legacy", "next", "last")}

    def snapshot(api):
        return {name: api.get("/internal/occurrences/" + name).raise_for_status().json()
                for name in tasks if name != "legacy"}

    # Use real claims, grant clocks and receipts to seed the historical schema.
    # Neither V3 listener may serve requests against the old revision.
    async with dispatch_lab(monkeypatch, tmp_path) as original:
        api = original.api.internal
        worker = original.worker("done,active,legacy,next,last", capacity=2)
        await worker.report()
        for name in ("done", "active", "next", "last"):
            api.post("/internal/occurrences", json=tasks[name]).raise_for_status()
        postiz[1]["task"] = tasks["done"]
        done = await worker.finish(await worker.claim(0))
        assert done["state"] == "succeeded" and done["receipt"]["cliInvoked"]
        active = await worker.claim(0)
        before = snapshot(api)

    downgrade(gateway_env, "0003_desktop_session_reported_at")
    # The old lease format has a deadline on the occurrence and no grant row.
    with psycopg.connect(gateway_env) as db:
        db.execute("""
            INSERT INTO occurrence (workflow_id, task, session_id, state, claimed_at,
                                    lease_expires_at, result_deadline)
            VALUES ('legacy', %s, %s, 'started', now(), now() + interval '5 min', now() + interval '10 min')
        """, (Jsonb(tasks["legacy"]), worker.session_id))
    migrate(gateway_env)

    async with dispatch_lab(monkeypatch, tmp_path) as restored:
        api = restored.api.internal
        worker.settings.gateway = str(restored.api.public.base_url)
        worker.client = restored.client
        assert snapshot(api) == before
        legacy = api.get("/internal/occurrences/legacy").raise_for_status().json()
        assert legacy["sessionId"] == worker.session_id and legacy["state"] == "started"
        await worker.report_session()  # A stale full-capacity snapshot cannot erase actual occupancy.
        assert await worker.claim(0) is None

        postiz[1]["task"] = tasks["active"]
        assert (await worker.finish(active))["state"] == "succeeded"
        # Two requests racing for the one genuinely free slot.
        race = await asyncio.gather(worker.claim(0), worker.claim(0))
        assert [r["workflowId"] for r in race if r] == ["next"]
        following = next(r for r in race if r)
        assert await worker.claim(0) is None
        with psycopg.connect(gateway_env) as db:
            db.execute("UPDATE profile_lease SET expires_at=now() WHERE grant_id=%s",
                       (following["leaseGrantId"],))
        assert (await worker.claim(0))["workflowId"] == "last"
        assert snapshot(api)["next"]["sessionId"] == worker.session_id
