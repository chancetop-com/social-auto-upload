"""Shared profiles across signed HTTPS requests and isolated Gateway instances."""
import asyncio
import json
from contextlib import AsyncExitStack
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from test_publish_api import postiz, session_report, video
from test_targeted_dispatch import observe, offer, targeted, waiting


@pytest.mark.asyncio
async def test_shared_profile_claim_stops_after_first_hit(targeted, dispatch):
    workers = [dispatch.worker("operator-approved") for _ in range(8)]
    await asyncio.gather(*(w.report() for w in workers))
    async with waiting(dispatch, *(w.claim(15) for w in workers)) as polls:
        dispatch.api.internal.post("/internal/occurrences", json=video("shared")).raise_for_status()
        ready, _ = await asyncio.wait(polls, timeout=3, return_when=asyncio.FIRST_COMPLETED)
        assert len(ready) == 1
        claimed = ready.pop().result()
        assert claimed["workflowId"] == "shared"
        await asyncio.sleep(.15)
        assert dispatch.metrics.woken == {claimed["sessionId"]}
        assert len(dispatch.metrics.checks) == 1


@pytest.mark.asyncio
async def test_empty_rechecks_expand_to_a_bounded_subset_once_per_event(targeted, dispatch):
    workers = [dispatch.worker("operator-approved") for _ in range(12)]
    await asyncio.gather(*(w.report() for w in workers))
    with observe() as (client, channel, messages):
        # Simulate a delayed message observed after revocation.
        dispatch.api.internal.post("/internal/occurrences", json=video("late")).raise_for_status()
        data = messages.get_message(timeout=2)["data"]
        dispatch.api.internal.post("/internal/occurrences/revoke", json={
            "workflowId": "late", "organizationId": "org", "postId": "post"}).raise_for_status()
        with live_gateway(tls=dispatch.tls) as waiting_gateway:
            for w in workers:
                w.settings.gateway = str(waiting_gateway.public.base_url)
            async with waiting(dispatch, *(w.claim(15) for w in workers)):
                for _ in range(10):
                    client.publish(channel, data)
                await dispatch.metrics.wait_checks(2, timeout=2)
                await asyncio.sleep(.15)
                assert 2 <= len(dispatch.metrics.woken) == len(dispatch.metrics.checks) <= 4
            await dispatch.client.aclose()


@pytest.mark.asyncio
async def test_disconnected_first_candidate_passes_on_work_arriving_during_its_lookup(
        targeted, dispatch, gateway_env):
    first, next_worker = [dispatch.worker("operator-approved") for _ in range(2)]
    await asyncio.gather(first.report(), next_worker.report())
    with psycopg.connect(gateway_env) as lock:
        lock.execute("LOCK TABLE media_preparation IN ACCESS EXCLUSIVE MODE")
        preferred = asyncio.create_task(first.claim(15))
        try:
            async with asyncio.timeout(3):
                while not lock.execute("""
                    SELECT 1 FROM pg_locks WHERE relation = 'media_preparation'::regclass AND NOT granted
                """).fetchone():
                    await asyncio.sleep(.01)
            legacy = asyncio.create_task(next_worker.post("/publish-task/claim", {
                "sessionId": next_worker.session_id, "waitSeconds": 15}))
            try:
                await dispatch.metrics.wait_checks(1)
                dispatch.api.internal.post("/internal/occurrences", json=video("handoff")).raise_for_status()
                await asyncio.sleep(.1)
                assert not legacy.done()
                preferred.cancel()
                await asyncio.gather(preferred, return_exceptions=True)
                await asyncio.sleep(.1)
                lock.commit()
                assert (await asyncio.wait_for(legacy, timeout=3))["task"]["workflowId"] == "handoff"
            finally:
                legacy.cancel()
                await asyncio.gather(legacy, return_exceptions=True)
        finally:
            preferred.cancel()
            await asyncio.gather(preferred, return_exceptions=True)


@pytest.mark.asyncio
async def test_claiming_another_profile_does_not_consume_a_shared_notification(targeted, dispatch, gateway_env):
    first = dispatch.worker("operator-approved,exclusive")
    second = dispatch.worker("operator-approved")
    await asyncio.gather(first.report(), second.report())
    async with waiting(dispatch, first.claim(15)) as (preferred,):
        async with waiting(dispatch, second.claim(15)) as (backup,):
            with psycopg.connect(gateway_env) as lock:
                lock.execute("SELECT 1 FROM desktop_session WHERE session_id = %s FOR UPDATE", (first.session_id,))
                for task in [dict(video("other"), profileId="exclusive"), video("shared")]:
                    dispatch.api.internal.post("/internal/occurrences", json=task).raise_for_status()
            assert (await asyncio.wait_for(preferred, timeout=3))["workflowId"] == "other"
            assert (await asyncio.wait_for(backup, timeout=3))["workflowId"] == "shared"


@pytest.mark.asyncio
async def test_valid_holder_precedes_older_candidates_for_another_platform(targeted, dispatch):
    owner = dispatch.worker("operator-approved", capacity=2)
    other = dispatch.worker("operator-approved")
    await asyncio.gather(owner.report(), other.report())
    dispatch.api.internal.post("/internal/occurrences", json=video("merchant-A")).raise_for_status()
    first = await owner.claim(0)
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, other.claim(15)) as (older,):
            async with waiting(dispatch, owner.claim(15)) as (preferred,):
                task = {"workflowId": "instagram-check", "provider": "local-chrome",
                        "profileId": "operator-approved", "platform": "instagram", "action": "check",
                        "requiredCapability": "instagram.check"}
                publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
                second = await asyncio.wait_for(preferred, timeout=3)
                assert second["task"] == task
                assert second["leaseGrantId"] == first["leaseGrantId"]
                assert dispatch.metrics.woken == {owner.session_id}
                assert not older.done()


@pytest.mark.asyncio
async def test_warm_the_holders_cache_when_it_accepts_preparation(targeted, dispatch):
    owner = dispatch.worker("operator-approved", capacity=2)
    other = dispatch.worker("operator-approved")
    await asyncio.gather(owner.report(), other.report())
    dispatch.api.internal.post("/internal/occurrences", json=video("merchant-A")).raise_for_status()
    assert await owner.claim(0)
    async with waiting(dispatch, other.claim(15)) as (older,):
        async with waiting(dispatch, owner.claim(15)) as (preferred,):
            dispatch.api.internal.post("/internal/preparations", json=offer("merchant-B")).raise_for_status()
            ready, _ = await asyncio.wait([preferred, older], timeout=3, return_when=asyncio.FIRST_COMPLETED)
            assert ready == {preferred}
            assert preferred.result()["operation"] == "prepare"
            assert dispatch.metrics.woken == {owner.session_id}


def lease_event(publisher, worker, record, action, **fields):
    body = {k: record[k] for k in ("workflowId", "sessionId", "leaseGrantId")}
    return publisher.public.post("/publish-task/profile-lease/" + action, json={**body, **fields},
                                 auth=worker.settings.auth)


@pytest.mark.asyncio
async def test_returning_one_platform_only_wakes_holder_and_preserves_other_commands(targeted, dispatch):
    owner = dispatch.worker("operator-approved", capacity=3)
    other = dispatch.worker("operator-approved")
    await asyncio.gather(owner.report(), other.report())
    instagram = {"workflowId": "ig", "provider": "local-chrome", "profileId": "operator-approved",
                 "platform": "instagram", "action": "check", "requiredCapability": "instagram.check"}
    blocked = dict(instagram, workflowId="tiktok-check", platform="tiktok", requiredCapability="tiktok.check")
    for task in [video("A"), instagram, blocked, dict(instagram, workflowId="following")]:
        dispatch.api.internal.post("/internal/occurrences", json=task).raise_for_status()
    first, second = await owner.claim(0), await owner.claim(0)
    assert [first["workflowId"], second["workflowId"]] == ["A", "ig"]
    # A spare slot cannot start either check on a busy platform.
    assert await owner.claim(0) is None
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, owner.claim(15), other.claim(15)) as (holder, competitor):
            assert lease_event(publisher, owner, second, "complete").json() == {"idle": False}
            following = await asyncio.wait_for(holder, timeout=3)
            assert following["workflowId"] == "following"
            assert following["leaseGrantId"] == first["leaseGrantId"]
            assert lease_event(publisher, owner, second, "release", windowClosed=True).status_code == 409
            lease_event(publisher, owner, first, "renew").raise_for_status()
            await asyncio.sleep(.1)
            assert dispatch.metrics.woken == {owner.session_id}
            assert not competitor.done()


@pytest.mark.asyncio
async def test_confirmed_close_exposes_instagram_backlog_to_the_only_capable_worker(targeted, dispatch):
    owner = dispatch.worker("operator-approved")
    await owner.post("/session/report", session_report(owner.session_id))
    dispatch.api.internal.post("/internal/occurrences", json=video("A")).raise_for_status()
    active = await owner.claim(0)
    task = {"workflowId": "B", "provider": "local-chrome", "profileId": "operator-approved",
            "platform": "instagram", "action": "check", "requiredCapability": "instagram.check"}
    dispatch.api.internal.post("/internal/occurrences", json=task).raise_for_status()
    instagram = dispatch.worker("operator-approved")
    bystander = dispatch.worker("unrelated")
    tiktok = [dispatch.worker("operator-approved") for _ in range(6)]
    await asyncio.gather(instagram.report(), bystander.report(),
                         *(w.post("/session/report", session_report(w.session_id)) for w in tiktok))
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, bystander.claim(15), *(w.claim(15) for w in tiktok)):
            async with waiting(dispatch, instagram.claim(15)) as (pending,):
                assert lease_event(publisher, owner, active, "complete").json() == {"idle": True}
                assert lease_event(publisher, owner, active, "release", windowClosed=False).status_code == 422
                await asyncio.sleep(.1)
                assert not pending.done()
                assert not dispatch.metrics.checks
                assert lease_event(publisher, owner, active, "release", windowClosed=True).json() == {"released": True}
                claimed = await asyncio.wait_for(pending, timeout=3)
                assert claimed["task"] == task and claimed["leaseGrantId"] != active["leaseGrantId"]
                await asyncio.sleep(.1)
                assert bystander.session_id not in dispatch.metrics.woken
                assert len(dispatch.metrics.woken) <= 2


@pytest.mark.asyncio
async def test_receipt_without_a_returned_slot_or_release_is_silent(targeted, dispatch):
    owner = dispatch.worker("operator-approved")
    other = dispatch.worker("operator-approved")
    await asyncio.gather(owner.report(), other.report())
    check = {"workflowId": "ig", "provider": "local-chrome", "profileId": "operator-approved",
             "platform": "instagram", "action": "check", "requiredCapability": "instagram.check"}
    dispatch.api.internal.post("/internal/occurrences", json=check).raise_for_status()
    assert (await owner.claim(0))["workflowId"] == "ig"
    identity = {"workflowId": "ig", "sessionId": owner.session_id}
    receipt = {"cloudConnected": True, "cliInvoked": True, "profileVisible": True,
               "platformLogin": "valid", "exitCode": 0}
    async with waiting(dispatch, owner.claim(15), other.claim(15)):
        for _ in range(2):
            result = await owner.post("/publish-task/result", {**identity, "receipt": receipt})
            assert result["state"] == "succeeded"
        await asyncio.sleep(.1)
        assert not dispatch.metrics.checks


@pytest.mark.asyncio
async def test_legacy_receipt_returns_both_profile_and_session_capacity_once(targeted, dispatch, gateway_env):
    owner = dispatch.worker("elsewhere,legacy")
    other = dispatch.worker("legacy")
    bystander = dispatch.worker("unrelated")
    await asyncio.gather(owner.report(), other.report(), bystander.report())
    with psycopg.connect(gateway_env) as db:
        db.execute("""
            INSERT INTO occurrence (workflow_id, task, session_id, state, claimed_at, publish_started_at,
                                    lease_expires_at, result_deadline)
            VALUES ('legacy', %s, %s, 'started', now(), now(), now() + interval '5 min', now() + interval '10 min')
        """, (Jsonb(dict(video("legacy"), profileId="legacy")), owner.session_id))
    for name in ("elsewhere", "legacy"):
        dispatch.api.internal.post("/internal/occurrences", json=dict(video("next-" + name), profileId=name)
                                   ).raise_for_status()
    receipt = {"workflowId": "legacy", "sessionId": owner.session_id,
               "receipt": {"outcome": "published", "cliInvoked": True, "exitCode": 0}}
    async with waiting(dispatch, owner.claim(15), other.claim(15), bystander.claim(15)) as (a, b, _):
        result = await owner.post("/publish-task/result", receipt)
        assert result["state"] == "succeeded"
        assert (await asyncio.wait_for(a, timeout=3))["workflowId"] == "next-elsewhere"
        assert (await asyncio.wait_for(b, timeout=3))["workflowId"] == "next-legacy"
        assert await owner.post("/publish-task/result", receipt) == result
        await asyncio.sleep(.1)
        assert dispatch.metrics.woken == {owner.session_id, other.session_id}


@pytest.mark.asyncio
async def test_two_gateways_race_for_one_command_then_transfer_the_next_merchant(targeted, dispatch, postiz):
    tasks = [dict(video(org), organizationId=org, bindingId=org + "-binding") for org in ("a", "b")]
    workers = [dispatch.worker("operator-approved") for _ in range(2)]
    with live_gateway(tls=dispatch.tls) as second:
        workers[1].settings.gateway = str(second.public.base_url)
        await asyncio.gather(*(worker.report() for worker in workers))
        async with waiting(dispatch, *(w.claim(15) for w in workers)) as polls:
            dispatch.api.internal.post("/internal/occurrences", json=tasks[0]).raise_for_status()
            await dispatch.metrics.wait_checks(2, timeout=3)
            ready, blocked = await asyncio.wait(polls, timeout=3, return_when=asyncio.FIRST_COMPLETED)
            assert len(ready) == len(blocked) == 1
            assert dispatch.metrics.woken == {w.session_id for w in workers}
            winner = ready.pop()
            owned = winner.result()
            assert owned["task"] == tasks[0]
            holder = workers[polls.index(winner)]
            pending = blocked.pop()
            contender = workers[polls.index(pending)]
            second.internal.post("/internal/occurrences", json=tasks[1]).raise_for_status()
            assert not pending.done()
            assert await holder.claim(0) is None
            postiz[1]["task"] = tasks[0]
            assert (await holder.finish(owned))["state"] == "succeeded"
            assert len(dispatch.uploads()) == 1
            transfer = await asyncio.wait_for(pending, timeout=3)
            assert transfer["task"] == tasks[1] and transfer["leaseGrantId"] != owned["leaseGrantId"]
            postiz[1]["task"] = tasks[1]
            assert (await contender.finish(transfer))["state"] == "succeeded"
            assert [call[2]["workflowId"] for call in postiz[0]] == ["a", "b"]
            assert len(dispatch.uploads()) == 2
        await dispatch.client.aclose()


@pytest.mark.asyncio
async def test_release_covers_each_capability_before_retrying_equivalent_candidates(targeted, dispatch):
    capabilities = [
        ("tiktok", "check"), ("tiktok", "upload-video"), ("instagram", "upload-note"),
        ("rednote", "upload-note"), ("rednote", "upload-note"), ("xiaohongshu", "check"),
    ]
    represented = {}
    with observe() as (client, channel, _):
        async with AsyncExitStack() as waits:
            for platform, action in capabilities:
                worker = dispatch.worker("operator-approved")
                represented[worker.session_id] = (platform, action)
                report = session_report(worker.session_id)
                report["capabilities"] = [{"platform": platform, "action": action}]
                await worker.post("/session/report", report)
                await waits.enter_async_context(waiting(dispatch, worker.claim(15)))
            client.publish(channel, json.dumps({"kind": "profile", "id": str(uuid4()),
                                                "provider": "local-chrome", "profileId": "operator-approved"}))
            await dispatch.metrics.wait_checks(5, timeout=2)
            assert {represented[session] for session in dispatch.metrics.woken} == set(capabilities)
            assert len(dispatch.metrics.checks) == 5


@pytest.mark.asyncio
async def test_pending_handoff_survives_eviction_from_recent_event_history(targeted, dispatch, gateway_env):
    workers = [dispatch.worker("operator-approved") for _ in range(5)]
    marker = dispatch.worker("marker")
    await asyncio.gather(marker.report(), *(w.report() for w in workers))
    notice = {"id": str(uuid4()), "kind": "task", "provider": "local-chrome",
              "profileId": "operator-approved", "platform": "tiktok", "action": "upload-video"}
    async with waiting(dispatch, workers[0].claim(15)):
        async with waiting(dispatch, marker.claim(15), *(w.claim(15) for w in workers[1:])):
            with psycopg.connect(gateway_env) as lock, observe() as (client, channel, _):
                lock.execute("SELECT 1 FROM desktop_session WHERE session_id = %s FOR UPDATE", (workers[0].session_id,))
                client.publish(channel, json.dumps(notice))
                async with asyncio.timeout(3):
                    while not lock.execute("""
                        SELECT 1 FROM pg_stat_activity WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))
                    """).fetchone():
                        lock.execute("SELECT pg_stat_clear_snapshot()")
                        await asyncio.sleep(.01)
                with client.pipeline(transaction=False) as replay:
                    for _ in range(4100):
                        replay.publish(channel, json.dumps(dict(notice, id=str(uuid4()), profileId="absent")))
                    replay.publish(channel, json.dumps(notice))
                    replay.publish(channel, json.dumps(dict(notice, id=str(uuid4()), profileId="marker")))
                    replay.execute()
                await dispatch.metrics.wait_checks(1, timeout=3)
                assert dispatch.metrics.woken == {marker.session_id}
            await dispatch.metrics.wait_checks(3, timeout=3)
            await asyncio.sleep(.15)
            assert len(dispatch.metrics.woken) == len(dispatch.metrics.checks) <= 5


@pytest.mark.asyncio
async def test_completed_upload_returns_capacity_for_another_profiles_check(targeted, dispatch):
    owner = dispatch.worker("operator-approved,other")
    await owner.report()
    dispatch.api.internal.post("/internal/occurrences", json=video("TikTok")).raise_for_status()
    active = await owner.claim(0)
    next_check = {"workflowId": "Instagram", "provider": "local-chrome", "profileId": "other",
                  "platform": "instagram", "action": "check", "requiredCapability": "instagram.check"}
    dispatch.api.internal.post("/internal/occurrences", json=next_check).raise_for_status()
    with live_gateway(tls=dispatch.tls) as publisher:
        async with waiting(dispatch, owner.claim(15)) as (pending,):
            assert lease_event(publisher, owner, active, "complete").json() == {"idle": True}
            claimed = await asyncio.wait_for(pending, timeout=3)
            assert claimed["task"] == next_check
            assert claimed["leaseGrantId"] != active["leaseGrantId"]


@pytest.mark.asyncio
async def test_repeated_notices_reach_a_fifth_waiter_past_four_stale_slot_reports(targeted, dispatch):
    busy = [dispatch.worker(f"operator-approved,busy-{i}") for i in range(4)]
    free = dispatch.worker("operator-approved")
    await asyncio.gather(free.report(), *(worker.report() for worker in busy))
    enqueue = dispatch.api.internal.post
    for i, worker in enumerate(busy):
        task = dict(video(f"active-{i}"), profileId=f"busy-{i}")
        enqueue("/internal/occurrences", json=task).raise_for_status()
        assert (await worker.claim(0))["workflowId"] == task["workflowId"]
        await worker.report_session()  # Inventory predates the command, still advertises one free slot.
    async with waiting(dispatch, *(worker.claim(15) for worker in busy)):
        async with waiting(dispatch, free.claim(15)) as (poll,):
            enqueue("/internal/occurrences", json=video("shared")).raise_for_status()
            await dispatch.metrics.wait_checks(4, timeout=2)
            assert dispatch.metrics.woken == {worker.session_id for worker in busy}
            enqueue("/internal/occurrences", json=video("shared-next")).raise_for_status()
            assert (await asyncio.wait_for(poll, timeout=2))["workflowId"] == "shared"
            assert len(dispatch.metrics.checks) <= 8
