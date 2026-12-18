"""Session eligibility across signed loopback HTTPS listeners sharing PostgreSQL and Redis."""
import asyncio
from contextlib import contextmanager
from datetime import timedelta
import json
import os
import time
from uuid import UUID, uuid4

import psycopg
from psycopg.types.json import Jsonb
import pytest
import redis

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from test_publish_api import session_report, video
from test_recovery import db_now, enqueue, lookup
from test_releases import manifest, poll, progress
from test_targeted_dispatch import observe, targeted, waiting


@contextmanager
def peer(dispatch):
    with live_gateway(tls=dispatch.tls) as reporter, redis.Redis.from_url(
            os.environ["GATEWAY_TEST_REDIS_URL"]) as observer:
        # A late Redis subscription acknowledgement can overlap startup
        # recovery on the peer's own event loop. Keep the normal strict
        # zero-checkout assertion at every subsequent measurement boundary.
        deadline = time.monotonic() + 3
        while observer.pubsub_numsub(os.environ["GATEWAY_REDIS_CHANNEL"])[0][1] != 2:
            assert time.monotonic() < deadline
            time.sleep(.005)
        reporter.internal.get("/health-check").raise_for_status()
        deadline = time.monotonic() + 1
        while dispatch.metrics.checked_out:
            assert time.monotonic() < deadline
            time.sleep(.005)
        yield reporter


@pytest.mark.asyncio
async def test_changed_report_wakes_only_the_matching_session_with_backlog(targeted, dispatch):
    worker = dispatch.worker("original")
    bystander = dispatch.worker("other")
    await asyncio.gather(worker.report(), bystander.report())
    dispatch.api.internal.post("/internal/occurrences", json=video("pending")).raise_for_status()
    with peer(dispatch) as reporter:
        async with waiting(dispatch, worker.claim(15), bystander.claim(15)) as polls:
            with observe() as (_, _, messages):
                await worker.report_session()
                assert dispatch.metrics.cost("/session/report")["sql"] <= 4
                assert messages.get_message(timeout=.15) is None
                assert not dispatch.metrics.checks
            reporter.public.post("/session/report", auth=worker.settings.auth,
                                 json=dict(session_report(worker.session_id),
                                           installation=worker.installation, reportSequence=10)).raise_for_status()
            assert (await asyncio.wait_for(polls[0], timeout=2))["workflowId"] == "pending"
            assert dispatch.metrics.woken == {worker.session_id}
            assert not polls[1].done()


@pytest.mark.asyncio
async def test_replaced_profile_is_removed_and_new_profile_can_receive_later_enqueues(targeted, dispatch):
    worker = dispatch.worker("original")
    await worker.report()
    with peer(dispatch) as reporter:
        async with waiting(dispatch, worker.claim(15)) as polls:
            reporter.public.post("/session/report", auth=worker.settings.auth,
                                 json=dict(session_report(worker.session_id),
                                           installation=worker.installation, reportSequence=10)).raise_for_status()
            await dispatch.metrics.wait_checks(1)
            dispatch.metrics.reset()
            old = dict(video("revoked"), profileId="original")
            reporter.internal.post("/internal/occurrences", json=old).raise_for_status()
            await asyncio.sleep(.15)
            assert not dispatch.metrics.checks
            reporter.internal.post("/internal/occurrences", json=video("accepted")).raise_for_status()
            assert (await asyncio.wait_for(polls[0], timeout=2))["workflowId"] == "accepted"


@pytest.mark.asyncio
async def test_capacity_increase_frees_an_unrelated_slot_despite_unchanged_reported_free_slots(targeted, dispatch):
    worker = dispatch.worker("operator-approved,second")
    report = session_report(worker.session_id)
    report["providers"][0]["profiles"].append({"name": "second", "profileId": "second"})
    report["capabilities"].append({"platform": "instagram", "action": "check"})
    await worker.post("/session/report", report)
    dispatch.api.internal.post("/internal/occurrences", json=video("running")).raise_for_status()
    assert (await worker.claim(0))["workflowId"] == "running"
    # A late heartbeat advertises a free slot, but the active grant still fills the desktop.
    await worker.post("/session/report", report)
    check = dict(workflowId="check", platform="instagram", requiredCapability="instagram.check",
                 action="check", provider="local-chrome", profileId="second")
    dispatch.api.internal.post("/internal/occurrences", json=check).raise_for_status()
    with peer(dispatch) as reporter:
        async with waiting(dispatch, worker.claim(15)) as polls:
            reporter.public.post("/session/report", auth=worker.settings.auth,
                                 json=dict(report, capacity=2)).raise_for_status()
            assert (await asyncio.wait_for(polls[0], timeout=2))["task"] == check


@pytest.mark.asyncio
async def test_enqueue_while_refreshing_a_new_window_survives_an_expired_first_match(targeted, dispatch, gateway_env):
    worker = dispatch.worker("original")
    report = session_report(worker.session_id)
    await worker.post("/session/report", dict(report, providers=[]))
    with peer(dispatch) as reporter:
        async with waiting(dispatch, worker.claim(15)) as polls:
            cutoff = db_now(gateway_env) + timedelta(seconds=1)
            assert enqueue(reporter, "expires", cutoff)["state"] == "pending"
            with psycopg.connect(gateway_env) as lock:
                # Delay acquisition after the first match, before the claim commits.
                lock.execute("LOCK TABLE profile_lease IN SHARE MODE")
                reporter.public.post("/session/report", auth=worker.settings.auth, json=report).raise_for_status()
                until = asyncio.get_running_loop().time() + 3
                while not lock.execute("""
                    SELECT 1 FROM pg_locks WHERE relation = 'profile_lease'::regclass AND NOT granted
                """).fetchone():
                    assert asyncio.get_running_loop().time() < until
                    await asyncio.sleep(.01)
                reporter.internal.post("/internal/occurrences", json=video("second")).raise_for_status()
                lock.execute("SELECT pg_sleep(greatest(0, extract(epoch from %s::timestamptz-clock_timestamp())))",
                             (cutoff,))
            assert (await asyncio.wait_for(polls[0], timeout=3))["workflowId"] == "second"
            assert lookup(reporter, "expires")["state"] == "timed_out"


@pytest.mark.asyncio
async def test_newer_report_waiting_for_first_registration_is_accepted(targeted, dispatch, gateway_env):
    worker = dispatch.worker("original")
    report = session_report(worker.session_id)
    with psycopg.connect(gateway_env) as db:
        # An in-flight first registration is not in the second request's snapshot.
        db.execute("INSERT INTO desktop_session(session_id, client_id, report) VALUES (%s, %s, %s)",
                   (worker.session_id, worker.installation["machineId"],
                    Jsonb(dict(report, reportSequence=1, providers=[]))))
        second = asyncio.create_task(worker.post("/session/report", dict(report, reportSequence=2)))
        until = asyncio.get_running_loop().time() + 3
        while not db.execute("""
            SELECT 1 FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
        """).fetchone():
            assert asyncio.get_running_loop().time() < until
            await asyncio.sleep(.01)
    assert (await second)["reportSequence"] == 2
    dispatch.api.internal.post("/internal/occurrences", json=video("new")).raise_for_status()
    assert (await worker.claim(0))["workflowId"] == "new"


@pytest.mark.asyncio
async def test_cosmetic_and_unusable_capabilities_do_not_change_dispatch(targeted, dispatch):
    worker = dispatch.worker("operator-approved")
    report = session_report(worker.session_id, actions=("check", "upload-video"), prepared=False)
    report["providers"][0]["profiles"].append({"profileId": "second", "name": "Second"})
    await worker.post("/session/report", dict(report, reportSequence=1))
    async with waiting(dispatch, worker.claim(15)):
        with observe() as (_, _, messages):
            report["providers"][0]["profiles"].reverse()
            report["providers"][0]["profiles"][0]["name"] = "Renamed"
            report["capabilities"].reverse()
            await worker.post("/session/report", dict(report, reportSequence=2))
            # Neither upload action can be claimed without prepared starts.
            report["capabilities"].append({"platform": "instagram", "action": "upload-note"})
            await worker.post("/session/report", dict(report, reportSequence=3))
            assert messages.get_message(timeout=.15) is None
            assert not dispatch.metrics.checks


@pytest.mark.asyncio
@pytest.mark.parametrize("restriction", [
    pytest.param({"providers": []}, id="removed-window"),
    pytest.param({"providers": [{"provider": "local-chrome", "available": False,
                                "profiles": [{"profileId": "operator-approved", "name": "Offline"}]}]},
                 id="offline-provider"),
    pytest.param({"capabilities": [{"platform": "instagram", "action": "upload-video"}]}, id="platform"),
    pytest.param({"capabilities": [{"platform": "tiktok", "action": "upload-note"}]}, id="action"),
    pytest.param({"preparedStarts": False}, id="prepared-starts"),
    pytest.param({"freeSlots": 0}, id="capacity"),
])
async def test_only_a_fresh_restoration_can_deliver_backlog(targeted, dispatch, restriction):
    worker = dispatch.worker("operator-approved")
    report = session_report(worker.session_id)
    await worker.post("/session/report", dict(report, reportSequence=1))
    with peer(dispatch) as reporter, observe() as (client, channel, messages):
        def update(seq, **changes):
            return reporter.public.post("/session/report", auth=worker.settings.auth,
                                        json=dict(report, reportSequence=seq, **changes))

        async with waiting(dispatch, worker.claim(15)) as polls:
            update(3, **restriction).raise_for_status()
            notice = json.loads(messages.get_message(timeout=2)["data"])
            assert UUID(notice["id"])
            assert notice == {"id": notice["id"], "kind": "session", "sessionId": worker.session_id}
            await dispatch.metrics.wait_checks(1)
            dispatch.metrics.reset()
            for seq in (2, 3):
                assert update(seq).status_code == 409
            client.publish(channel, json.dumps(notice))
            reporter.internal.post("/internal/occurrences", json=video("pending")).raise_for_status()
            await asyncio.sleep(.15)
            assert not dispatch.metrics.checks
            # An older, previously unseen invalidation still consults the latest report.
            client.publish(channel, json.dumps(dict(notice, id=str(uuid4()))))
            await dispatch.metrics.wait_checks(1)
            assert lookup(reporter, "pending")["state"] == "pending"
            update(4).raise_for_status()
            assert (await asyncio.wait_for(polls[0], timeout=3))["workflowId"] == "pending"


@pytest.mark.asyncio
async def test_other_provider_keeps_receiving_work_after_an_outage(targeted, dispatch):
    worker = dispatch.worker("operator-approved")
    report = session_report(worker.session_id)
    report["providers"].extend(session_report(worker.session_id, provider="adspower")["providers"])
    await worker.post("/session/report", report)
    async with waiting(dispatch, worker.claim(15)) as polls:
        report["providers"][1]["available"] = False
        await worker.post("/session/report", report)
        await dispatch.metrics.wait_checks(1)
        offline = dict(video("offline"), provider="adspower")
        dispatch.api.internal.post("/internal/occurrences", json=offline).raise_for_status()
        dispatch.api.internal.post("/internal/occurrences", json=video("live")).raise_for_status()
        assert (await asyncio.wait_for(polls[0], timeout=3))["workflowId"] == "live"
        assert lookup(dispatch.api, "offline")["state"] == "pending"


@pytest.mark.asyncio
async def test_restored_capacity_during_upgrade_does_not_bypass_drain(targeted, dispatch):
    worker = dispatch.worker("operator-approved")
    worker.state.mkdir(exist_ok=True)
    report = dict(session_report(worker.session_id), installation=worker.installation)
    await worker.post("/session/report", dict(report, freeSlots=0))
    dispatch.api.internal.post("/internal/occurrences", json=video("pending")).raise_for_status()
    with peer(dispatch) as reporter:
        async with waiting(dispatch, worker.claim(15)) as polls:
            reporter.internal.post("/internal/releases", json=manifest()).raise_for_status()
            machine = worker.installation["machineId"]
            batch = poll(reporter, machine, sessionId=worker.session_id,
                         revision=worker.installation["revision"])["assignment"]
            assert progress(reporter, machine, batch, "draining")["active"]
            reporter.public.post("/session/report", auth=worker.settings.auth, json=report).raise_for_status()
            await dispatch.metrics.wait_checks(1)
            assert await asyncio.wait_for(polls[0], 2) is None
            assert json.loads((worker.state / "upgrade-hint.json").read_text()) == {
                "sessionId": worker.session_id, "batchId": batch["batchId"],
            }
            assert lookup(reporter, "pending")["state"] == "pending"
