"""Two verified loopback listeners and disposable macOS installations."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
from urllib.parse import urlsplit

from psycopg.conninfo import conninfo_to_dict
import pytest
import redis

from desktop.tests.native_login_fixture import stub_commands
from gateway_fixture import MACHINES, credentials, isolated_channel, live_gateway, loopback_tls
from interrupted_gateway import crash_gateway
from sau_worker import volume_login
from sau_worker.supervisor import local_status
from test_publish_api import video
from test_release_command import ROOT


VERSIONS = {"v1": "7.4.1", "v2": "7.5.0"}
STUBS = Path(__file__).with_name("installed")
GIT = {"GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def wait_for(check, timeout=20):
    until = time.monotonic() + timeout
    while not (result := check()):
        assert time.monotonic() < until, f"timeout waiting for {check}"
        time.sleep(.03)
    return result


def build_source(repo):
    repo.mkdir()
    env = {**GIT, "HOME": str(repo), "PATH": os.defpath}

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], env=env, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "Rollout Test")
    git("config", "user.email", "rollout@example.test")
    for name in ("desktop/requirements.lock", "desktop/release.py",
                 "desktop/register-desktop-release.sh", "cli-service/pyproject.toml"):
        (repo / name).parent.mkdir(exist_ok=True)
        shutil.copy(ROOT / name, repo / name)
    (repo / "cli").mkdir()
    pins = {}
    for label, version in VERSIONS.items():
        worker = repo / "cli-service/sau_worker"
        if worker.is_dir():
            shutil.rmtree(worker)
        worker.mkdir()
        for file in (ROOT / "cli-service/sau_worker").iterdir():
            if file.suffix in (".py", ".sh", ".ps1", ".js"):
                shutil.copy(file, worker)
        shutil.copy(STUBS / "switch_fault.py", repo / "cli")
        (repo / "label").write_text(label)
        (repo / "fixture-version").write_text(version)
        cli = (STUBS / "cli.py").read_text().replace("__REVISION__", label)
        (repo / "cli/sau_cli.py").write_text(cli.replace("__VERSION__", version))
        for name, field in (("pyproject.toml", "version"), ("cli-service/sau_worker/__init__.py", "__version__")):
            source, updates = re.subn(rf"^{field}\s*=.*$", f'{field} = "{version}"',
                                     (ROOT / name).read_text(), flags=re.MULTILINE)
            assert updates == 1, f"expected one {field} declaration in {name}"
            (repo / name).write_text(source)
        git("add", ".")
        git("commit", "-qm", label)
        pins[label] = git("rev-parse", "HEAD")
    return pins


class Desktop:
    def __init__(self, lab, machine, alias, url):
        self.lab, self.machine = lab, machine
        self.home = lab.tmp / alias
        self.root = self.home / "Worker"
        self.state = self.root / "state"
        self.state.mkdir(parents=True)
        (self.state / "machine-id").write_text(machine)
        self.env = {
            **GIT, **credentials(machine),
            "PATH": stub_commands(self.home / "bin", defer_app=True),
            "HOME": str(self.home), "TMPDIR": str(self.home), "UV_OFFLINE": "1",
            "SAU_REPO_URL": str(lab.repo), "SAU_UV_BIN": str(lab.uv),
            "SAU_GATEWAY_URL": str(url), "SAU_GATEWAY_CA_FILE": str(lab.tls[0]),
            "SAU_DEV_CHROME_ALIASES": alias, "WORKER_MAX_CONCURRENCY": "1",
            "SAU_RELEASE_CHECK_PROVIDER": "local-chrome", "SAU_RELEASE_CHECK_PROFILE": alias,
            "SAU_RELEASE_CHECK_PLATFORM": "tiktok",
        }
        self.host = None

    def install(self, approved):
        marker = self.home / "launch"
        choice = "--approved" if approved else self.lab.pins["v1"]
        cmd = ["/bin/sh", ROOT / "desktop/bootstrap.sh", choice, self.root]
        with (self.home / "bootstrap.log").open("wb") as log:
            installer = subprocess.Popen(cmd, env=self.env, cwd=self.home, stdout=log, stderr=log,
                                         stdin=subprocess.DEVNULL, start_new_session=True)
            try:
                wait_for(lambda: marker.exists() or installer.poll() is not None)
                assert marker.exists(), (self.home / "bootstrap.log").read_text()
                self.start()
                assert installer.wait(20) == 0, (self.home / "bootstrap.log").read_text()
            finally:
                if installer.poll() is None:
                    os.killpg(installer.pid, signal.SIGKILL)
                    installer.wait(5)

    def start(self):
        generation = (self.home / "launch").read_text()
        assert generation and (not self.host or self.host.poll() is not None)
        with (self.home / "host.log").open("ab") as log:
            self.host = subprocess.Popen(
                [self.root / "cli-service", "run"], cwd=self.root, start_new_session=True,
                stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                env={**self.env, volume_login.GENERATION: generation},
            )

    def status(self):
        return local_status(self.root)

    def hold(self, command):
        (self.home / ("hold-" + command)).touch()

    def release(self, command):
        (self.home / ("hold-" + command)).unlink()

    def signal(self, process, sig):
        pid = self.status()[process]
        assert pid and self.host.poll() is None and os.getpgid(pid) == self.host.pid
        os.kill(pid, sig)

    def crash(self):
        assert self.host.poll() is None
        os.killpg(self.host.pid, signal.SIGKILL)
        self.host.wait(5)
        wait_for(lambda: not self.status()["running"] and not self.status()["workerPid"])

    def stop(self):
        for path in self.home.glob("hold-*"):
            path.unlink()
        if self.host and self.host.poll() is None:
            try:
                pid = local_status(self.root)["pid"]
                if pid and os.getpgid(pid) == self.host.pid:
                    os.kill(pid, signal.SIGCONT)
                    os.kill(pid, signal.SIGTERM)
                    self.host.wait(8)
            finally:
                if self.host.poll() is None:
                    os.killpg(self.host.pid, signal.SIGKILL)
                    self.host.wait(5)

        if self.host:
            wait_for(lambda: not self.status()["running"] and not self.status()["activeCount"])

    def calls(self, action):
        path = self.home / "calls"
        lines = path.read_text().splitlines() if path.exists() else []
        return [version for version, cmd, _, _ in map(json.loads, lines) if cmd == action]

    def installs(self):
        return (self.home / "installs").read_text().splitlines()

    def await_ready(self, label):
        def ready():
            status = local_status(self.root)
            revision = self.lab.pins[label]
            if (status["revision"] == revision and status["claimReady"] and not status["upgrade"]
                    and not (self.root / ".versions").exists()):
                return status["sessionId"]

        try:
            return wait_for(ready)
        except AssertionError:
            print(local_status(self.root), self.lab.trace[-12:])
            for log in (self.home / "host.log", self.state / "worker.log"):
                if log.exists():
                    print(log.read_text()[-1000:])
            raise


class Fleet:
    def __init__(self, tmp, cleanup, scenario):
        self.point = scenario if scenario in ("registered", "assigned", "notified", "ready") else None
        self.tmp, self.cleanup = tmp, cleanup
        self.repo, self.uv = tmp / "source", tmp / "uv"
        self.pins = build_source(self.repo)
        self.uv.write_text(f"#!{sys.executable} -I\n" + (STUBS / "uv.py").read_text())
        self.uv.chmod(0o700)
        self.trace = []
        self.nodes = []
        namespace = os.environ.get("GATEWAY_RELEASE_NAMESPACE")
        self.releases = (f"/internal/namespaces/{namespace}/releases"
                         if namespace is not None else "/internal/releases")
        self.tls = loopback_tls(tmp)
        self.a = cleanup.enter_context(crash_gateway(self.tls, self.point) if self.point else
                                       live_gateway(tls=self.tls, middleware=self.observe))
        self.b = cleanup.enter_context(live_gateway(tls=self.tls, middleware=self.observe))

    def verify_crash(self):
        assert self.a.control.poll(15) and self.a.control.recv() == self.point
        self.a.process.join(5)
        assert self.a.process.exitcode == -signal.SIGKILL

    def lose_binding(self, session):
        with redis.Redis.from_url(os.environ["GATEWAY_TEST_REDIS_URL"]) as cache:
            key, = cache.scan_iter(match="*:" + session)
            assert cache.delete(key)

    def observe(self, app):
        async def inspect(scope, receive, send):
            if scope["type"] != "http" or not scope["path"].startswith(("/session/", "/publish-task/")):
                return await app(scope, receive, send)
            entry = {"path": scope["path"], "start": time.monotonic()}
            data = bytearray()

            async def incoming():
                message = await receive()
                if message["type"] == "http.request":
                    data.extend(message["body"])
                    if not message.get("more_body"):
                        body = json.loads(data)
                        for key in ("machineId", "sessionId", "revision", "batchId", "phase", "workflowId", "releaseId"):
                            if key in body:
                                entry[key] = body[key]
                        self.trace.append(entry)
                return message

            async def outgoing(message):
                if message["type"] == "http.response.body" and message.get("body"):
                    reply = json.loads(message["body"])
                    if pin := reply.get("assignment"):
                        entry["assigned"] = pin["revision"]
                    if "task" in reply:
                        entry["hasTask"] = reply["task"] is not None
                    if reply.get("upgradePending"):
                        entry["hint"] = reply["batchId"]
                    if "confirmed" in reply:
                        entry["confirmed"] = reply["confirmed"]
                    entry["end"] = time.monotonic()
                await send(message)

            await app(scope, incoming, outgoing)
        return inspect

    def events(self, endpoint):
        return [row for row in self.trace if row["path"].endswith("/" + endpoint)]

    def install(self, *, approved=False, heartbeat=None, gateway=None, check=True, alias=None):
        index = len(self.nodes)
        node = Desktop(self, MACHINES[index], alias or f"desktop-{index}", (gateway or self.b).public.base_url)
        if not check:
            for key in ("PROVIDER", "PROFILE", "PLATFORM"):
                del node.env["SAU_RELEASE_CHECK_" + key]
        if heartbeat:
            node.env["WORKER_HEARTBEAT_INTERVAL_SECONDS"] = str(heartbeat)
        self.nodes.append(node)
        self.cleanup.callback(node.stop)
        node.install(approved)
        return node

    def publish(self, node, postiz, workflow):
        task = {**video(workflow), "profileId": node.home.name}
        postiz[1]["task"] = task
        self.a.internal.post("/internal/occurrences", json=task).raise_for_status()

    def session(self, session_id):
        response = self.a.internal.get("/internal/sessions/" + session_id)
        return None if response.status_code == 404 else response.raise_for_status().json()

    def receipt(self, workflow):
        return self.a.internal.get("/internal/occurrences/" + workflow).raise_for_status().json()

    def release(self, label):
        manifest = {"revision": self.pins[label], "version": VERSIONS[label]}
        return self.a.internal.post(self.releases, json=manifest).raise_for_status().json()

    def status(self, release):
        response = self.a.internal.get(self.releases + "/" + release["releaseId"])
        response.raise_for_status()
        return response.json()


def local_services():
    redis_url = os.getenv("GATEWAY_TEST_REDIS_URL")
    db = os.getenv("GATEWAY_TEST_DATABASE_URL")
    if sys.platform != "darwin" or not db or not redis_url:
        pytest.skip("requires macOS and disposable PostgreSQL and Redis")
    local = ("127.0.0.1", "::1", "localhost")
    params = conninfo_to_dict(db)
    if (params.get("hostaddr", params.get("host")) not in local or urlsplit(redis_url).hostname not in local):
        pytest.skip("the native rollout fixture only uses loopback services")
    return redis_url


@pytest.fixture
def fleet(tmp_path, monkeypatch, request):
    redis_url = local_services()
    request.getfixturevalue("gateway_env")  # Only create the schema after checking both endpoints.
    channel = isolated_channel("rollout")
    monkeypatch.setenv("GATEWAY_REDIS_URL", redis_url)
    monkeypatch.setenv("GATEWAY_REDIS_CHANNEL", channel)
    monkeypatch.setenv("GATEWAY_PRESENCE_NAMESPACE", channel)
    with ExitStack() as cleanup:
        lab = Fleet(tmp_path, cleanup, getattr(request, "param", None))
        with redis.Redis.from_url(redis_url) as observer:
            wait_for(lambda: observer.pubsub_numsub(channel)[0][1] == 2)
        yield lab
