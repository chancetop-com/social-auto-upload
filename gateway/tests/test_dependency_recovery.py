"""Cut individual Gateway dependencies while real signed clients stay connected."""
import asyncio
from contextlib import contextmanager
from datetime import timedelta
import os
import select
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
import threading

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest
import redis

from dispatch_fixture import dispatch
from gateway_fixture import live_gateway
from test_presence import pulse, report
from test_publish_api import postiz, video
from test_recovery import db_now, lookup, wait_until_cutoff
from test_redis_dispatch import subscriber
from test_release_schedule import register
from test_targeted_dispatch import waiting
from test_releases import manifest


@contextmanager
def postgres_link(dsn, monkeypatch):
    """Relay only this test's loopback PostgreSQL connections. Drop new and pooled sockets."""
    db = conninfo_to_dict(dsn)
    if db.get("host") not in ("127.0.0.1", "localhost", "::1") or "hostaddr" in db:
        pytest.skip("requires a loopback PostgreSQL host without hostaddr")
    up = threading.Event()
    up.set()

    class Relay(BaseRequestHandler):
        def handle(self):
            if not up.is_set():
                return
            try:
                with socket.create_connection((db["host"], int(db.get("port", 5432)))) as upstream:
                    peers = {self.request: upstream, upstream: self.request}
                    while up.is_set():
                        for source in select.select(list(peers), [], [], .05)[0]:
                            data = source.recv(65536)
                            if not data or not up.is_set():
                                return
                            peers[source].sendall(data)
            except ConnectionError:
                return

    with ThreadingTCPServer(("127.0.0.1", 0), Relay) as proxy:
        thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = proxy.server_address
            monkeypatch.setenv("GATEWAY_DATABASE_URL", make_conninfo(dsn, host=host, port=port))
            yield up
        finally:
            up.clear()
            proxy.shutdown()
            thread.join()


@pytest.fixture
def short_lease(monkeypatch):
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "1")
    monkeypatch.setenv("GATEWAY_PROFILE_LEASE_SECONDS", "3")


@pytest.mark.asyncio
async def test_redis_contact_cannot_authorize_a_claim_start_renewal_or_upgrade_without_postgres(
        short_lease, postiz, dispatch, gateway_env, monkeypatch):
    worker = dispatch.worker("operator-approved", capacity=2)
    auth = worker.settings.auth
    with postgres_link(gateway_env, monkeypatch) as link, live_gateway(tls=dispatch.tls) as peer:
        def send(path, body):
            return peer.public.post(path, auth=auth, json=body)

        task = video("prior")
        postiz[1]["task"] = task
        await worker.post("/session/report", report(worker, capacity=2, freeSlots=2))
        peer.internal.post("/internal/occurrences", json=task).raise_for_status()
        grant = await worker.claim(0)
        identity = {key: grant[key] for key in ("sessionId", "workflowId")}
        lease = dict(identity, leaseGrantId=grant["leaseGrantId"])
        start = dict(identity, preparedMedia=task["media"])
        renew = "/publish-task/profile-lease/renew"
        send("/session/heartbeat", pulse(worker)).raise_for_status()

        link.clear()
        # Redis still confirms an existing snapshot and the auth token.
        send("/session/heartbeat", pulse(worker, 2)).raise_for_status()
        for response in (
            send("/publish-task/claim", dict(sessionId=worker.session_id, waitSeconds=0)),
            send("/publish-task/start", start),
            send(renew, lease),
            send("/session/release/discover", worker.installation),
            peer.internal.post("/internal/releases", json=manifest()),
        ):
            assert response.status_code == 503 and response.headers.get("Retry-After")
        assert not postiz[0]
        await wait_until_cutoff(gateway_env, grant["leaseExpiresAt"])
        link.set()
        assert send(renew, lease).status_code == 409
        assert send("/publish-task/start", start).status_code == 409
        assert send("/session/release/discover", worker.installation).json()["assignment"] is None
        assert not postiz[0]
        record = lookup(peer, task["workflowId"])
        assert record["sessionId"] == worker.session_id
        assert record["receipt"]["cliInvoked"] is False


@pytest.mark.asyncio
async def test_recovery_burst_leaves_room_for_renewals_receipts_and_short_polls(
        postiz, dispatch, gateway_env, monkeypatch):
    api = dispatch.api
    waiter = dispatch.worker("urgent")
    holder = dispatch.worker("operator-approved")
    reporters = [dispatch.worker("busy") for _ in range(9)]
    await asyncio.gather(waiter.report(), holder.report(), *(
        node.post("/session/report", report(node, freeSlots=0)) for node in reporters))
    task = video("in-flight")
    api.internal.post("/internal/occurrences", json=task).raise_for_status()
    grant = await holder.claim(0)
    identity = dict(sessionId=holder.session_id, workflowId=grant["workflowId"])
    postiz[1]["task"] = task
    await holder.post("/publish-task/start", dict(identity, preparedMedia=task["media"]))

    async def refresh(node, version=2):
        return await dispatch.client.post(str(api.public.base_url) + "/session/report",
                                          auth=node.settings.auth, json=report(node, version, freeSlots=0))

    def commands_down(*args, **kwargs):
        raise redis.ConnectionError("synthetic command outage")

    async with subscriber(dispatch, monkeypatch) as (claim, disconnect, reconnect):
        async with waiting(dispatch, claim(waiter, 25)) as (poll,):
            disconnect()
            with redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as control:
                keys = list(control.scan_iter(match=os.environ["GATEWAY_REDIS_CHANNEL"] + ":session:*"))
                assert keys and control.unlink(*keys) == len(keys)
            with monkeypatch.context() as fault:
                # Pub/Sub is already disconnected on the subscriber. Suppress
                # synchronous cache/presence commands without stopping Redis.
                fault.setattr(redis.Redis, "execute_command", commands_down)
                unavailable = api.public.post("/session/heartbeat", auth=reporters[0].settings.auth,
                                              json=pulse(reporters[0]))
                assert unavailable.status_code == 409
                async with asyncio.TaskGroup() as burst:
                    with psycopg.connect(gateway_env) as blocker:
                        # Stretch the burst at the real PostgreSQL row lock.
                        blocker.execute("""
                            SELECT 1 FROM desktop_installation
                            WHERE machine_id = ANY(%s::uuid[]) FOR UPDATE
                        """, ([node.installation["machineId"] for node in reporters[:8]],))
                        accepted = [burst.create_task(refresh(node)) for node in reporters[:8]]
                        async with asyncio.timeout(5):
                            while blocker.execute("""
                                SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
                                  AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                            """).fetchone()[0] < 8:
                                blocker.execute("SELECT pg_stat_clear_snapshot()")
                                await asyncio.sleep(.02)
                        limited = await refresh(reporters[-1])
                        assert limited.status_code == 503 and limited.headers["Retry-After"] == "1"

                        cutoff = db_now(gateway_env) + timedelta(seconds=12)
                        urgent = dict(video("eligible"), profileId="urgent", claimDeadlineAt=cutoff.isoformat())
                        api.internal.post("/internal/occurrences", json=urgent).raise_for_status()
                        lease = dict(identity, leaseGrantId=grant["leaseGrantId"])
                        await holder.post("/publish-task/profile-lease/renew", lease)
                        receipt = dict(outcome="published", cliInvoked=True, exitCode=0)
                        result = await holder.post("/publish-task/result", dict(identity, receipt=receipt))
                        assert result["state"] == "succeeded"
                        assert (await asyncio.wait_for(poll, 10))["workflowId"] == "eligible"
                assert all(not response.result().raise_for_status().json()["heartbeatEnabled"]
                           for response in accepted)
                release = register(api, manifest())
                assert release["presenceStatus"] == "unknown" and not release["batches"]
            reconnect.set()
            # Respect Retry-After. Continue full reports until the command
            # circuit reopens, without driving recovery via admin reads.
            version = 2
            async with asyncio.timeout(15):
                while True:
                    await asyncio.sleep(1)
                    restored = await refresh(reporters[-1], version)
                    if restored.raise_for_status().json()["heartbeatEnabled"]:
                        break
                    version += 1
            confirmed = await reporters[-1].post("/session/heartbeat", pulse(reporters[-1], 2, version))
            assert confirmed["snapshotVersion"] == version
            assert len(postiz[0]) == 1
