"""Real installed entry points and disposable processes; only login and HTTP peers are fixtures."""
import contextlib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
import venv

import pytest

from sau_worker.host import write_host
from sau_worker.login import label

from desktop.tests.test_supervision import wait_for
from desktop.tests.signing_fixture import CREDENTIALS, assert_signed
from desktop.tests.native_login_fixture import stub_commands


pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="native macOS launcher fixture")


def login_registered(root):
    plist = root.parent / "home/Library/LaunchAgents" / (label(root) + ".plist")
    return plist.is_file()


@pytest.fixture
def installation(tmp_path, request):
    root = tmp_path / "Worker root"
    runtime = root / "program/runtime"
    venv.EnvBuilder(symlinks=True).create(runtime)
    site = next((runtime / "lib").glob("python*/site-packages"))
    code = Path(__file__).resolve().parents[2] / "cli-service"
    site.joinpath("worker.pth").write_text(str(code) + "\n" + str(Path(pytest.__file__).resolve().parents[1]) + "\n")
    release = root / "finish"
    site.joinpath("sau_cli.py").write_text(
        "import sys,time,os\nfrom pathlib import Path\nif sys.argv[1:] == ['--version']:\n    print('sau 0.1.0')\n"
        "elif sys.argv[1] == 'media' and '--wait' in sys.argv: sys.exit(0)\n"
        "else:\n"
        "    root = Path(sys.prefix).parents[1]\n"
        "    with (root / 'calls').open('a') as f: print(str(os.getpid())+' '+sys.argv[2],file=f)\n"
        "    while not (root / 'finish').exists(): time.sleep(.03)\n"
        "    print('TikTok video upload submitted: fixture.mp4')\n")
    (root / "program/release.json").write_text(json.dumps(dict(revision="b"*40, version="0.1.0", target="macos-arm64")))
    write_host(root, windows=False)
    from sau_worker.desktop import launcher_script
    launcher = root / "cli-service"
    launcher.write_text(launcher_script(windows=False))
    launcher.chmod(0o700)
    (root / "state").mkdir()
    (root / "state/machine-id").write_text("d2035b11-8239-414a-af0e-5ed02878bb90")
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "native"
    env = {"HOME": str(home), "PATH": stub_commands(bin_dir)}

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            data = json.loads(body)
            if self.path == "/session":
                assert_signed(self.headers, "POST", "127.0.0.1", self.path, body)
                assert self.headers.get("x-session-token") is None
            elif self.path.startswith(("/session/", "/publish-task")):
                assert_signed(self.headers, "POST", "127.0.0.1", self.path, body)
                assert self.headers.get("x-session-token") == CREDENTIALS["SAU_SESSION_TOKEN"]
            if self.path == "/browser/list":
                assert self.headers.get("x-hmac") is None
                reply = {"success": True, "data": {"list": [{"id": "win"}]}} if local.ready else {"success": False}
            elif not local.online:
                self.send_error(503)
                return
            elif self.path == "/session":
                reply = {"token": CREDENTIALS["SAU_SESSION_TOKEN"]}
            elif self.path == "/session/release/discover":
                local.discoveries.append(data)
                local.allow_discovery.wait(6)
                reply = {"approved": None, "assignment": local.assignment}
            elif self.path == "/session/release/progress":
                local.progress.append(data)
                confirmed = data["phase"] == "ready"
                if confirmed:
                    local.assignment = None
                reply = {"active": not confirmed, "confirmed": confirmed}
            elif self.path == "/session/report":
                local.reports.append(data)
                reply = {"sessionId": data["sessionId"]}
            elif self.path == "/publish-task/claim":
                reply = {"task": None}
                with local.mutex:
                    local.waits.append(data["waitSeconds"])
                    local.poll_sessions.add(data["sessionId"])
                    if local.pending:
                        local.pending = False
                        local.claims.append(data["sessionId"])
                        reply = {"task": {"workflowId": "occ", "task": task}}
                        if local.leased:
                            expires = datetime.now(timezone.utc) + timedelta(seconds=900)
                            reply["task"].update(leaseGrantId="10000000-0000-4000-8000-000000000001", renewAfterSeconds=.2,
                                                 claimedAt=datetime.now(timezone.utc).isoformat(),
                                                 leaseExpiresAt=expires.isoformat())
                if not reply["task"]:
                    local.poll_entered.set()
                    local.allow_poll.wait(6)
                    time.sleep(.15)
            elif self.path == "/publish-task/start":
                local.starts.append(data)
                reply = {"task": task}
            elif self.path in {"/publish-task/profile-lease/renew", "/publish-task/profile-lease/complete"}:
                local.leases.append((self.path, data))
                expires = datetime.now(timezone.utc) + timedelta(seconds=900)
                reply = {"expiresAt": expires.isoformat()} if self.path.endswith("/renew") else {"idle": False}
            elif self.path == "/publish-task/result":
                local.results.append(data)
                while not local.ack.wait(.05):
                    pass
                reply = {}
            else:
                self.send_error(404)
                return
            body = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    task = dict(workflowId="occ", postId="p", channelId="c", organizationId="o", bindingId="b",
                provider="bitbrowser", profileId="win", platform="tiktok", action="upload-video", noPublish=False,
                requiredCapability="tiktok.upload-video", settings={}, earliestPublishAt=None,
                media=[{"url": "https://media.test/demo.mp4", "role": "video"}], caption="fixture")
    from types import SimpleNamespace
    local = SimpleNamespace(ready=False, online=True, pending=False, reports=[], claims=[], starts=[],
                            results=[], leased=False, leases=[], poll_sessions=set(), mutex=threading.Lock(), ack=threading.Event(),
                            poll_entered=threading.Event(), allow_poll=threading.Event())
    local.waits = []
    local.discoveries = []
    local.progress = []
    local.assignment = None
    local.allow_discovery = threading.Event()
    local.allow_discovery.set()
    local.allow_poll.set()
    with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        url = "http://127.0.0.1:" + str(http.server_port)
        config = {"SAU_GATEWAY_URL": url, **CREDENTIALS, "BITBROWSER_API_KEY": "test",
                  "BITBROWSER_API_BASE": url, "SAU_PROVIDERS": "bitbrowser", **getattr(request, "param", {})}
        (root / "state/.env").write_text("".join(f"{key}={value}\n" for key, value in config.items()))
        def control(*args, wait=True, install_root=root, overrides=None):
            py = install_root / "program/runtime/bin/python"
            command = ([py, "-IB", "-m", "sau_worker.desktop"] if args[0].startswith("_")
                       else [install_root / "cli-service"])
            p = subprocess.Popen([*command, *args], env={**env, **(overrides or {})}, cwd=install_root,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            if not wait:
                return p
            try:
                out, err = p.communicate(timeout=18)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                raise
            assert p.returncode == 0, err
            return json.loads(out) if out.strip() else None
        try:
            yield root, local, control
        finally:
            release.touch()
            local.allow_discovery.set()
            local.ack.set()
            local.allow_poll.set()
            with contextlib.suppress(Exception):
                control("stop")
            http.shutdown()


@pytest.mark.parametrize("installation", [{"WORKER_CLAIM_WAIT_SECONDS": "7"}], indirect=True)
def test_restart_forwards_timing_overrides_for_one_supervisor_only(installation):
    root, api, cli = installation
    api.ready = True
    cli("restart", overrides={"WORKER_CLAIM_WAIT_SECONDS": "23"})
    wait_for(lambda: api.waits)
    assert api.waits[0] == 23
    cli("stop")
    api.waits.clear()
    cli("start")
    wait_for(lambda: api.waits)
    assert api.waits[0] == 7


def test_stop_waits_through_authorized_publish_and_result_then_allows_next_login(installation):
    root, api, cli = installation
    assert not cli("status")["running"]
    assert api.reports == []
    first = cli("start")
    assert cli("start") == first
    wait_for(lambda: api.reports)
    native = [json.loads(line) for line in (root.parent / "home/commands").read_text().splitlines()]
    assert ["open", "-g", "-a", "BitBrowser"] in native
    assert sum(cmd[:2] == ["launchctl", "bootstrap"] for cmd in native) == 1
    assert not cli("status")["claimReady"] and api.claims == []
    api.ready = True
    wait_for(lambda: cli("status")["claimReady"])
    api.pending = True
    wait_for(lambda: (root / "calls").exists())
    stopping = cli("stop", wait=False)
    wait_for(lambda: not cli("status")["claimReady"])
    assert cli("status")["activeCount"] == 1
    (root / "finish").touch()
    wait_for(lambda: api.results)
    assert stopping.poll() is None
    api.ack.set()
    assert stopping.wait(6) == 0
    assert api.results == [{"sessionId": api.claims[0], "workflowId": "occ",
                            "receipt": {"outcome": "published", "cliInvoked": True, "exitCode": 0}}]
    stopped = cli("status")
    assert stopped["enabled"] and not stopped["running"] and not stopped["activeCount"]
    assert login_registered(root)
    login = cli("_supervise", wait=False)
    try:
        wait_for(lambda: len(set(r["sessionId"] for r in api.reports)) == 2)
        assert len(api.starts) == len(api.results) == len((root / "calls").read_text().splitlines()) == 1
    finally:
        cli("stop")
        login.wait(6)


def test_crash_survivor_holds_capacity_and_force_restart_never_replays(installation):
    root, api, cli = installation
    api.ready = True
    api.pending = True
    cli("start")
    wait_for(lambda: (root / "calls").exists())
    before = cli("status")
    assert before["activeCount"] == 1 and not before["claimReady"]
    os.kill(before["workerPid"], signal.SIGKILL)
    wait_for(lambda: any(r["sessionId"] != before["sessionId"] for r in api.reports))
    surviving = cli("status")
    assert surviving["sessionId"] != before["sessionId"] and surviving["activeCount"] == 1
    assert not surviving["claimReady"] and surviving["lastExit"]["reason"] == "unexpected"
    assert all(r["freeSlots"] == 0 for r in api.reports if r["sessionId"] != before["sessionId"])
    cli("restart", "--force")
    wait_for(lambda: cli("status")["claimReady"])
    after = cli("status")
    assert after["sessionId"] not in {before["sessionId"], surviving["sessionId"]}
    assert after["activeCount"] == 0
    assert len(api.claims) == len(api.starts) == len((root / "calls").read_text().splitlines()) == 1
    assert api.results == []


def test_idle_crash_reconnect_disable_reboot_and_enable(installation):
    root, api, cli = installation
    api.ready = True
    cli("start")
    wait_for(lambda: cli("status")["claimReady"])
    initial = cli("status")
    api.online = False
    wait_for(lambda: not cli("status")["claimReady"])
    api.online = True
    wait_for(lambda: cli("status")["claimReady"])
    assert cli("status")["sessionId"] == initial["sessionId"]
    os.kill(initial["workerPid"], signal.SIGKILL)
    wait_for(lambda: cli("status")["claimReady"] and cli("status")["sessionId"] != initial["sessionId"])
    next_pid = cli("status")["workerPid"]
    os.kill(next_pid, signal.SIGKILL)
    wait_for(lambda: cli("status")["nextAttempt"])
    assert 0 < cli("status")["nextAttempt"] - time.time() <= 10
    cli("disable")
    assert not cli("status")["enabled"] and not cli("status")["running"]
    assert not login_registered(root)
    cli("_supervise")
    cli("start")
    assert not cli("status")["running"]
    cli("enable")
    wait_for(lambda: cli("status")["claimReady"])
    assert cli("status")["enabled"]
    assert login_registered(root)


def test_force_can_recover_a_busy_worker_after_supervisor_itself_dies(installation):
    root, api, cli = installation
    api.ready = api.pending = True
    cli("start")
    wait_for(lambda: (root / "calls").exists())
    before = cli("status")
    os.kill(before["pid"], signal.SIGKILL)
    wait_for(lambda: not cli("status")["running"])
    cli("restart", "--force")
    wait_for(lambda: cli("status")["claimReady"])
    assert before["sessionId"] != cli("status")["sessionId"]
    assert api.results == [] and len(api.starts) == 1


def test_uninstall_waits_for_report_then_removes_owned_program_only(installation):
    from sau_worker.desktop import launcher_script
    root, api, cli = installation
    env = {"HOME": str(root.parent / "home"), "PATH": str(root.parent / "native") + ":/usr/bin:/bin"}
    launcher = root / "cli-service"
    launcher.write_text(launcher_script(windows=False))
    launcher.chmod(0o700)
    api.ready = api.pending = True
    cli("start")
    wait_for(lambda: (root / "calls").exists())
    uninstall = subprocess.Popen([launcher, "uninstall"], env=env)
    (root / "finish").touch()
    wait_for(lambda: api.results)
    assert uninstall.poll() is None and (root / "program").is_dir()
    api.ack.set()
    assert uninstall.wait(6) == 0
    assert not launcher.exists() and not (root / "program").exists()
    assert not login_registered(root)
    assert (root / "state/.env").is_file() and (root / "finish").exists()


def test_stop_withdraws_slots_while_existing_long_poll_is_still_open(installation):
    root, api, cli = installation
    api.ready = True
    api.allow_poll.clear()
    cli("start")
    assert api.poll_entered.wait(4)
    stopping = cli("stop", wait=False)
    try:
        wait_for(lambda: api.reports[-1]["freeSlots"] == 0, timeout=3)
        assert stopping.poll() is None
    finally:
        api.allow_poll.set()
        stopping.wait(8)


# Exercise sleep/wake inventory changes within the fixture's 12-second observation window.
@pytest.mark.parametrize("installation", [{"WORKER_PROFILE_SYNC_INTERVAL_SECONDS": "2"}], indirect=True)
def test_wake_rechecks_profiles_and_capacity_within_the_same_login(installation):
    root, api, cli = installation
    api.ready = True
    cli("start")
    wait_for(lambda: cli("status")["claimReady"])
    before = cli("status")
    # Simulate a paused desktop with this worker only. A screen lock keeps the
    # interactive login and its process alive, while sleep suspends execution.
    os.kill(before["workerPid"], signal.SIGSTOP)
    try:
        api.ready = False
    finally:
        os.kill(before["workerPid"], signal.SIGCONT)
    wait_for(lambda: not cli("status")["claimReady"])
    api.ready = True
    wait_for(lambda: cli("status")["claimReady"])
    assert cli("status")["sessionId"] == before["sessionId"]
    assert cli("status")["activeCount"] == 0 and cli("status")["capacity"] == 1


def test_install_roots_claim_and_stop_independently_in_the_same_login(installation):
    root, api, cli = installation
    other = root.parent / "Other install"
    # Copy the fresh fixture before either root generates its identity or takes a lock.
    shutil.copytree(root, other, symlinks=True)
    api.ready = True
    first = cli("start")
    try:
        second = cli("start", install_root=other)
        assert first["pid"] != second["pid"]
        wait_for(lambda: len(api.poll_sessions) == 2)
        assert cli("start") == first
        assert cli("start", install_root=other) == second
        survivor = cli("status", install_root=other)
        assert survivor["claimReady"] and cli("status")["claimReady"]

        assert login_registered(root) and login_registered(other)
        cli("disable")
        assert not cli("status")["running"]
        assert not login_registered(root)
        assert login_registered(other)
        api.ack.set()
        (other / "finish").touch()
        api.pending = True
        wait_for(lambda: api.results)
        assert api.claims == [survivor["sessionId"]]
        assert api.results[0]["receipt"]["outcome"] == "published"
        assert cli("status", install_root=other)["workerPid"] == survivor["workerPid"]
        assert (other / "calls").is_file() and not (root / "calls").exists()
    finally:
        api.ack.set()
        (other / "finish").touch()
        cli("stop", install_root=other)


def test_draining_worker_keeps_original_lease_until_its_cli_finishes(installation):
    root, api, cli = installation
    api.leased = api.ready = api.pending = True
    cli("start")
    wait_for(lambda: (root / "calls").exists())
    stop = cli("stop", wait=False)
    try:
        wait_for(lambda: api.reports[-1]["freeSlots"] == 0)
        count = len(api.leases)
        wait_for(lambda: len(api.leases) >= count + 2)
        grant = {"workflowId": "occ", "sessionId": api.claims[0], "leaseGrantId": "10000000-0000-4000-8000-000000000001"}
        assert all(path == "/publish-task/profile-lease/renew" and body == grant for path, body in api.leases)
        (root / "finish").touch()
        wait_for(lambda: api.results)
        assert api.leases[-1] == ("/publish-task/profile-lease/complete", grant) and stop.poll() is None
    finally:
        (root / "finish").touch()
        api.ack.set()
        stop.wait(timeout=8)


def test_healthy_installed_supervisor_checks_once_then_waits_for_a_hint(installation):
    root, api, cli = installation
    (root / "program/release.revision").write_text("b" * 40)
    api.ready = True
    cli("start")
    wait_for(lambda: api.discoveries and api.waits)
    assert api.discoveries == [{
        "machineId": "d2035b11-8239-414a-af0e-5ed02878bb90",
        "target": "macos-arm64",
        "revision": "b" * 40,
    }]
    time.sleep(5.5)
    assert len(api.discoveries) == 1


def test_superseded_hint_acknowledgement_preserves_newer_notification(installation):
    from uuid import uuid4
    from sau_worker.state import write

    root, api, cli = installation
    (root / "program/release.revision").write_text("b" * 40)
    api.ready = True
    cli("start")
    wait_for(lambda: api.discoveries and api.waits)
    session = api.reports[0]["sessionId"]
    hint = root / "state/upgrade-hint.json"
    api.allow_discovery.clear()
    write(hint, {"batchId": str(uuid4()), "sessionId": str(uuid4())})
    wait_for(lambda: len(api.discoveries) == 2, timeout=2)
    assert hint.exists() and api.discoveries[-1]["sessionId"] == session
    assert "batchId" not in api.discoveries[-1]
    write(hint, {"batchId": str(uuid4()), "sessionId": session})
    api.allow_discovery.set()
    wait_for(lambda: len(api.discoveries) == 3 and not hint.exists(), timeout=2)
    status = cli("status")
    assert status["upgrade"] is None and status["claimReady"]
    assert status["sessionId"] == session


def test_restarted_supervisor_rechecks_interrupted_drain_before_staging(installation):
    from uuid import uuid4
    from sau_worker.state import write

    root, api, cli = installation
    (root / "program/release.revision").write_text("b" * 40)
    batch = {"batchId": str(uuid4()), "releaseId": str(uuid4()), "target": "macos-arm64",
             "revision": "b" * 40, "step": "draining"}
    write(root / "state/upgrade.json", batch)
    api.ready = True
    api.allow_discovery.clear()
    cli("start")
    wait_for(lambda: api.discoveries)
    assert api.discoveries[0].get("batchId") == batch["batchId"]
    assert "sessionId" not in api.discoveries[0] and not api.progress
    api.allow_discovery.set()  # The signed reply has no active assignment.
    wait_for(lambda: api.waits)
    assert not api.progress
    assert not (root / ".versions/switch").exists()
    assert cli("status")["upgrade"] is None


def test_crash_discovery_is_immediate_then_staggered_until_worker_health_returns(installation):
    root, api, cli = installation
    (root / "program/release.revision").write_text("b" * 40)
    clock = root / "advance"
    clock.write_text("0")
    # Advance just the disposable supervisor's monotonic clock, leaving HTTP
    # signing, external assertions and the worker's report timestamps intact.
    site = next((root / "program/runtime/lib").glob("python*/site-packages"))
    (site / "clock.pth").write_text("import fixture_clock\n")
    (site / "fixture_clock.py").write_text(
        "import os, sys, time, pathlib\n"
        f"if '_worker' in sys.argv and pathlib.Path({str(root / 'fail')!r}).exists(): os._exit(1)\n"
        "if '_supervise' in sys.argv:\n"
        "    original = time.monotonic\n"
        f"    jump = pathlib.Path({str(clock)!r})\n"
        "    time.monotonic = lambda: original() + float(jump.read_text())\n"
    )
    from sau_worker.state import atomic_write
    api.ready = True
    cli("start")
    wait_for(lambda: api.discoveries and api.waits)
    # Keep every replacement from reaching its first successful report.
    worker_pid = cli("status")["workerPid"]
    (root / "fail").touch()
    try:
        os.kill(worker_pid, signal.SIGKILL)
        wait_for(lambda: len(api.discoveries) >= 2, timeout=2)
        atomic_write(clock, "15")
        time.sleep(.5)
        assert len(api.discoveries) == 2
        atomic_write(clock, "36")
        time.sleep(.4)
        wait_for(lambda: len(api.discoveries) == 3, timeout=2)
        assert all("batchId" not in body for body in api.discoveries)
    finally:
        (root / "fail").unlink()
    atomic_write(clock, "400")
    wait_for(lambda: len(api.poll_sessions) == 2)
    wait_for(lambda: cli("status")["claimReady"])
    before = len(api.discoveries)
    atomic_write(clock, "800")
    time.sleep(.5)
    assert len(api.discoveries) == before


def test_busy_drain_renews_until_result_and_new_session_immediately_confirms(installation):
    from uuid import uuid4
    from sau_worker.state import write

    root, api, cli = installation
    (root / "program/release.revision").write_text("b" * 40)
    api.ready = api.pending = True
    cli("start")
    wait_for(lambda: api.discoveries and (root / "calls").exists())
    old = api.claims[0]
    batch = {"batchId": str(uuid4()), "releaseId": str(uuid4()), "target": "macos-arm64",
             "revision": "b" * 40, "version": "0.1.0"}
    api.assignment = batch
    write(root / "state/upgrade-hint.json", {"sessionId": old, "batchId": batch["batchId"]})
    wait_for(lambda: api.progress, timeout=2)
    (root / "finish").touch()
    wait_for(lambda: api.results)
    wait_for(lambda: any(d.get("batchId") == batch["batchId"] for d in api.discoveries), timeout=7)
    assert [p["phase"] for p in api.progress] == ["draining"]
    assert api.results[0]["sessionId"] == old
    api.ack.set()
    wait_for(lambda: (root / "state/release-check-result.json").exists() or
             any(p["phase"] == "ready" for p in api.progress))
    wait_for(lambda: api.progress[-1]["phase"] == "ready", timeout=2)
    assert list(dict.fromkeys(p["phase"] for p in api.progress)) == ["draining", "staging", "switched", "ready"]
    assert all(p["batchId"] == batch["batchId"] for p in api.progress)
    assert api.progress[-1]["sessionId"] != old
    assert api.progress[-1]["checkWorkflowId"] is None
    assert cli("status")["upgrade"] is None
