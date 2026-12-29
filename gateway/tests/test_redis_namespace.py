"""Only run with two isolated loopback Redis servers and a disposable PostgreSQL."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import os
import re
import time
from uuid import uuid4

import pytest
import redis

from dispatch_fixture import Metrics
from gateway_fixture import live_gateway
from test_publish_api import claim, register, session_report
from sau_gateway.session_cache import SessionCache
from sau_gateway.wakeups import Wakeups


CHANNEL = "postiz:publish-task-gateway-web-api:publish-task"
SESSION = str(uuid4())


@pytest.mark.parametrize("channel", [CHANNEL.removeprefix("postiz:"), "postiz:" + CHANNEL, "dev:old", ""])
def test_gateway_rejects_ambiguous_channels_before_subscribing(monkeypatch, channel):
    monkeypatch.setenv("GATEWAY_REDIS_URL", "redis://127.0.0.1:1/0")
    monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", channel)
    with pytest.raises(ValueError, match="GATEWAY_REDIS_CHANNEL"):
        Wakeups(asyncio.Event())


@pytest.fixture
def instances(monkeypatch):
    urls = [os.getenv("GATEWAY_TEST_REDIS_URL"), os.getenv("GATEWAY_TEST_REDIS_OTHER_URL")]
    if not all(urls):
        pytest.skip("set both GATEWAY_TEST_REDIS_URL and GATEWAY_TEST_REDIS_OTHER_URL")
    if not all(re.fullmatch(r"redis://127\.0\.0\.1:[1-9]\d{0,4}/0", url) for url in urls):
        pytest.fail("only use two disposable loopback Redis instances, DB 0")
    monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", CHANNEL)
    monkeypatch.delenv("GATEWAY_PRESENCE_NAMESPACE", raising=False)
    monkeypatch.delenv("GATEWAY_SESSION_CACHE_SECONDS", raising=False)
    with ExitStack() as stack:
        servers = [stack.enter_context(redis.Redis.from_url(url)) for url in urls]
        if len({server.info("server")["run_id"] for server in servers}) != 2:
            pytest.fail("DEV and UAT must use separate Redis servers")
        yield list(zip(urls, servers))


def test_session_cache_uses_the_full_channel_even_with_a_legacy_override(instances, monkeypatch):
    token = uuid4()
    key = CHANNEL + ":session:" + str(token)
    old = "old:" + str(token)
    monkeypatch.setenv("GATEWAY_SESSION_CACHE_PREFIX", "old:")
    for index, (url, server) in enumerate(instances):
        monkeypatch.setenv("GATEWAY_REDIS_URL", url)
        server.set(old, "untouched")
        cache = SessionCache()
        try:
            session = {"token": token, "deviceId": uuid4()}
            cache.put(session)
            assert 1795 <= server.ttl(key) <= 1800
            assert cache.get(token) == session
            assert server.get(old) == b"untouched" and server.ttl(old) == -1
            assert not server.exists("postiz:" + key)
            if index == 0:
                assert not instances[1][1].exists(key)
        finally:
            cache.close()
            server.delete(key, old)


@pytest.mark.parametrize("index", [0, 1])
def test_a_missed_wakeup_and_expired_presence_do_not_lose_the_claim_or_receipt(
        instances, index, gateway_env, monkeypatch):
    # Same IDs in two separate PostgreSQL schemas and Redis instances.
    session = SESSION
    task = {"workflowId": "redis-recovery", "action": "check", "platform": "tiktok",
            "provider": "local-chrome", "profileId": "operator-approved", "requiredCapability": "tiktok.check"}
    path = "/internal/occurrences/redis-recovery"
    report = dict(session_report(session, actions=["check"]), reportSequence=1)
    # SHA-256 of the complete, explicitly configured channel.
    tag = "{89465c5a20b35cb422cdff509f0a64d17a29f1bd029f928c72617130e584f61e}"
    prefix = "postiz:gateway:" + tag + ":presence:"
    binding = prefix + session
    unrelated = binding.removeprefix("postiz:")
    url, server = instances[index]
    monkeypatch.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "1")
    monkeypatch.setenv("GATEWAY_REDIS_URL", url)
    server.set(unrelated, "other")
    with live_gateway() as gateway:
        gateway.public.post("/session/report", json=report).raise_for_status()
        assert 0 < server.pttl(binding) <= 1000
        assert server.zscore(prefix + "sessions", session) is not None
        assert server.hexists(prefix + "confirmed", session)
        assert not server.exists("postiz:" + binding)
        assert not instances[1-index][1].exists(binding)
        # A separate publisher commits with only in-process notifications.
        with monkeypatch.context() as offline, server.pubsub() as observer:
            offline.delenv("GATEWAY_REDIS_URL")
            observer.subscribe(CHANNEL)
            assert observer.get_message(timeout=2)["type"] == "subscribe"
            with live_gateway() as silent:
                pending = silent.internal.post("/internal/occurrences", json=task).raise_for_status().json()
                assert pending["state"] == "pending"
            assert observer.get_message(timeout=.1) is None
        assert gateway.internal.get(path).json() == pending
        grant = claim(gateway, session)
        original = gateway.internal.get(path).raise_for_status().json()
        assert original["leaseGrantId"] == grant["leaseGrantId"]
        assert original["state"] == "claimed" and original["sessionId"] == session
        assert original["task"] == task
        deadline = time.monotonic() + 4
        while server.exists(binding):
            assert time.monotonic() < deadline
            time.sleep(.025)
        pulse = {"sessionId": session, "snapshotVersion": 1, "heartbeatSeq": 1}
        assert gateway.public.post("/session/heartbeat", json=pulse).status_code == 409
    assert server.get(unrelated) == b"other" and server.ttl(unrelated) == -1
    server.delete(unrelated)

    # Restart without any Redis reads. PostgreSQL must still hold the original grant.
    monkeypatch.delenv("GATEWAY_REDIS_URL")
    receipt = {"cloudConnected": True, "cliInvoked": True, "profileVisible": True,
               "platformLogin": "valid", "exitCode": 0}
    with live_gateway() as restarted:
        assert restarted.internal.get(path).json() == original
        assert claim(restarted, session) is None
        result = {"sessionId": session, "workflowId": task["workflowId"], "receipt": receipt}
        saved = restarted.public.post("/publish-task/result", json=result).raise_for_status().json()
        assert saved["state"] == "succeeded" and saved["receipt"] == receipt
    with live_gateway() as final:
        assert final.internal.get(path).json() == saved
        assert final.internal.post("/internal/occurrences", json=task).json() == saved
        assert claim(final, session) is None


@pytest.mark.parametrize("index", [0, 1])
def test_a_remote_peer_receives_the_precise_wakeup_only_on_its_instance(
        instances, index, gateway_env, monkeypatch, dispatch_defaults):
    url, server = instances[index]
    monkeypatch.setenv("GATEWAY_REDIS_URL", url)
    monkeypatch.setenv("GATEWAY_RECHECK_SECONDS", "30")
    metrics = Metrics()
    with live_gateway() as subscriber, live_gateway() as publisher, ExitStack() as stack:
        session = register(subscriber, actions=["check"])
        deadline = time.monotonic() + 3
        while server.pubsub_numsub(CHANNEL)[0][1] < 2:
            assert time.monotonic() < deadline
            time.sleep(.01)
        probes = [stack.enter_context(store.pubsub()) for _, store in instances]
        for probe in probes:
            probe.subscribe(CHANNEL, CHANNEL.removeprefix("postiz:"), "postiz:" + CHANNEL)
            for _ in range(3):
                assert probe.get_message(timeout=2)["type"] == "subscribe"

        with metrics.observe(), ThreadPoolExecutor(1) as pool:
            poll = pool.submit(subscriber.public.post, "/publish-task/claim",
                               json={"sessionId": session, "waitSeconds": 8})
            deadline = time.monotonic() + 3
            while not metrics.checks:
                assert time.monotonic() < deadline
                time.sleep(.01)
            assert not metrics.woken
            task = {"workflowId": "event-" + str(index), "action": "check", "platform": "tiktok",
                    "provider": "local-chrome", "profileId": "operator-approved", "requiredCapability": "tiktok.check"}
            publisher.internal.post("/internal/occurrences", json=task).raise_for_status()
            message = probes[index].get_message(timeout=2)
            assert message and message["channel"] == CHANNEL.encode()
            notice = json.loads(message["data"])
            assert notice["kind"] == "task" and notice["action"] == "check"
            assert notice["profileId"] == "operator-approved"
            assert poll.result(timeout=3).raise_for_status().json()["task"]["task"] == task
            # Only a received notification can set this flag, never a timer recheck.
            assert metrics.woken == {session}
            for probe in probes:
                assert probe.get_message(timeout=.15) is None
