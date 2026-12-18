"""Opt-in loopback drill. Requires the local pre-V3 commit and disposable services."""
from contextlib import contextmanager
import io
import os
from pathlib import Path
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import httpx
from psycopg.conninfo import conninfo_to_dict
import pytest

from gateway_fixture import GatewayClients, MACHINES, live_gateway, loopback_tls
from sau_gateway.database import downgrade, migrate
from test_publish_api import claim, postiz, session_report, start_upload, video
from test_recovery import lookup
from test_release_presence import status
from test_release_schedule import register
from test_releases import manifest, poll, post, progress, session


LEGACY = "143a4c8bac1ccc753daf1ac5cb0b4643b6e8d1e8"
BASE = "0004_live_session_commands"


@pytest.fixture
def isolated(request, monkeypatch):
    local = {"127.0.0.1", "localhost", "::1"}
    db = conninfo_to_dict(os.environ["GATEWAY_TEST_DATABASE_URL"])
    cache = os.environ["GATEWAY_TEST_REDIS_URL"]
    assert db.get("host") in local and db.get("hostaddr", "127.0.0.1") in local
    assert urlsplit(cache).hostname in local
    namespace = "test:cutover:" + uuid4().hex
    monkeypatch.setenv("GATEWAY_REDIS_URL", cache)
    monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", namespace)
    monkeypatch.setenv("GATEWAY_SESSION_CACHE_PREFIX", namespace + ":")
    monkeypatch.setenv("GATEWAY_PRESENCE_NAMESPACE", namespace)
    return request.getfixturevalue("gateway_env")


# Keep the archived server out of the interpreter running the current release.
# Use the same ephemeral TLS pair and disposable schema on both sides of the cut.
SERVER = """
import sys
from pathlib import Path
sys.path[:0] = ["gateway", "cli-service", sys.argv[1]]
from gateway_fixture import live_gateway
import sau_gateway
assert Path(sau_gateway.__file__).resolve().is_relative_to(Path.cwd())
with live_gateway(tls=sys.argv[2:4]) as api:
    Path("ports.tmp").write_text(f"{api.public.base_url} {api.internal.base_url}")
    Path("ports.tmp").replace(sys.argv[4])
    sys.stdin.read()
"""


@pytest.fixture
def legacy(isolated, tmp_path):
    source = subprocess.check_output([
        "git", "archive", "--format=zip", LEGACY,
        "gateway/sau_gateway/*.py", "cli-service/sau_worker/*.py",
    ], cwd=Path(__file__).resolve().parents[2])
    with ZipFile(io.BytesIO(source)) as archive:
        archive.extractall(tmp_path)

    @contextmanager
    def gateway(tls):
        ports = tmp_path / uuid4().hex
        args = [sys.executable, "-I", "-c", SERVER, Path(__file__).parent, *tls, ports]
        names = ("DATABASE_URL", "AUTH_CLIENT_ID", "AUTH_SECRET_KEY", "REDIS_URL",
                 "REDIS_CHANNEL", "SESSION_CACHE_PREFIX")
        env = {"GATEWAY_" + key: os.environ["GATEWAY_" + key] for key in names}
        env.update(HOME=str(tmp_path), POSTIZ_INTERNAL_URL=os.environ["POSTIZ_INTERNAL_URL"])
        with subprocess.Popen(args, cwd=tmp_path, env=env, stdin=subprocess.PIPE) as server:
            try:
                deadline = time.monotonic() + 15
                while not ports.exists():
                    assert server.poll() is None and time.monotonic() < deadline
                    time.sleep(.02)
                public, private = ports.read_text().split()
                verify = ssl.create_default_context(cafile=tls[0])
                with (httpx.Client(base_url=public, verify=verify, trust_env=False) as signed,
                      httpx.Client(base_url=private, verify=verify, trust_env=False) as internal):
                    yield GatewayClients(signed, internal, None)
            finally:
                server.stdin.close()
                try:
                    assert server.wait(timeout=15) == 0
                except subprocess.TimeoutExpired:
                    server.kill()
                    raise

    return gateway


def test_rollback_restores_only_current_reports_and_resumes_the_same_grants(
        isolated, legacy, postiz, tmp_path, monkeypatch):
    tls = loopback_tls(tmp_path)
    owner, retired = MACHINES[:2]
    task = dict(video("same-occurrence"), profileId="fixture")
    downgrade(isolated, BASE)
    with legacy(tls) as old:
        first = register(old, manifest())
        trial = poll(old, owner, revision="0" * 40)["assignment"]
        for phase in ("draining", "staging", "switched"):
            assert progress(old, owner, trial, phase)["active"]
        sid = session(old, owner, trial, "worker", releaseCheckConfigured=False, reportSequence=1)
        assert progress(old, owner, trial, "ready", sessionId=sid)["confirmed"]
        history, = status(old, first)["batches"]
        old.internal.post("/internal/occurrences", json=task).raise_for_status()
        work = claim(old, sid, owner)
        identity = dict(sessionId=sid, workflowId=work["workflowId"])
        lease = dict(identity, leaseGrantId=work["leaseGrantId"])
        release = register(old, manifest("2" * 40))
        upgrade = poll(old, owner, sessionId=sid, revision=trial["revision"])["assignment"]
        assert progress(old, owner, upgrade, "draining")["active"]
        active, = status(old, release)["batches"]
        report = old.internal.get("/internal/sessions/" + sid).raise_for_status().json()
        old_contact = report.pop("lastContactAt")

    migrate(isolated)
    # Shorten only the index observation window, never the claim or lease.
    monkeypatch.setenv("GATEWAY_RELEASE_ONLINE_SECONDS", "2")
    with live_gateway(tls=tls) as gateway, live_gateway(tls=tls) as peer:
        initial = status(gateway, release)
        assert initial["batches"] == [active] and not initial["onlineReady"]
        assert initial["presenceStatus"] == "rebuilding"
        assert status(peer, first)["batches"] == [history]
        report.update(reportSequence=2, freeSlots=0, draining=True)
        hint = post(gateway, "/session/report", report, owner)
        assert hint["upgradePending"] and hint["batchId"] == active["batchId"]
        assert hint["heartbeatEnabled"]
        assert claim(peer, sid, owner) is None
        # The original claimant may still obtain exactly one start, with edited content.
        latest = dict(task, caption="After cutover")
        postiz[1]["task"] = latest
        assert start_upload(peer, identity, task, owner).raise_for_status().json()["task"] == latest
        # A revocation crossing the start cannot replace the actual result.
        ref = {key: task[key] for key in ("workflowId", "organizationId", "postId")}
        gateway.internal.post("/internal/occurrences/revoke", json=ref).raise_for_status()
        assert lookup(peer, task["workflowId"])["state"] == "started"
        renewed = post(gateway, "/publish-task/profile-lease/renew", lease, owner)
        assert renewed["expiresAt"] > work["leaseExpiresAt"]
        assert lookup(gateway, task["workflowId"])["resultDeadlineAt"] == work["resultDeadlineAt"]
        time.sleep(2.05)
        report["reportSequence"] = 3
        post(peer, "/session/report", report, owner)
        ready = status(gateway, release)
        assert ready["presenceStatus"] == "ready" and not ready["onlineReady"]
        node, = ready["nodes"]
        assert node["workerOnline"] and node["online"]
        pulse = dict(sessionId=sid, snapshotVersion=3, heartbeatSeq=1)
        assert post(gateway, "/session/heartbeat", pulse, owner)["batchId"] == active["batchId"]

        dead = dict(session_report(str(uuid4())), installation=dict(
            machineId=retired, target=trial["target"], revision=trial["revision"]))
        post(peer, "/session/report", dead, retired)
        peer.internal.post("/internal/sessions/" + dead["sessionId"] + "/revoke").raise_for_status()
        # Reconfirm at the rollback boundary. The old image cannot interpret Redis evidence.
        report["reportSequence"] = 4
        rebuilt = post(gateway, "/session/report", report, owner)["lastContactAt"]
        assert rebuilt > old_contact

    downgrade(isolated, BASE)
    with legacy(tls) as restored:
        assert status(restored, first)["batches"] == [history]
        current = status(restored, release)
        assert current["batches"] == [active]
        live = restored.internal.get("/internal/sessions/" + sid).raise_for_status().json()
        assert live["lastContactAt"] == rebuilt
        assert [(node["machineId"], node["online"]) for node in current["nodes"]] == [
            (owner, True), (retired, False)]
        assert current["nodes"][0]["lastContactAt"] == rebuilt
        windows = restored.internal.get("/internal/browser-windows").raise_for_status().json()
        assert [item["profileId"] for item in windows["windows"]] == ["fixture"]
        assert poll(restored, owner, sessionId=sid, revision=trial["revision"])["assignment"] == upgrade
        assert post(restored, "/publish-task/profile-lease/renew", lease, owner)["expiresAt"] > renewed["expiresAt"]
        assert start_upload(restored, identity, task, owner).status_code == 409
        assert len(postiz[0]) == 1
        receipt = dict(outcome="unknown", cliInvoked=True, exitCode=9, publishAttempted=True)
        result = post(restored, "/publish-task/result", dict(identity, receipt=receipt), owner)
        assert result["state"] == "unknown" and result["receipt"] == receipt
        post(restored, "/publish-task/profile-lease/complete", lease, owner)
        post(restored, "/publish-task/profile-lease/release", dict(lease, windowClosed=True), owner)
        assert restored.internal.post("/internal/occurrences", json=task).json()["state"] == "unknown"
        assert claim(restored, sid, owner) is None
