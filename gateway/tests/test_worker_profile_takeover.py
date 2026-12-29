"""Two local worker sessions, real PostgreSQL and HTTP, controlled browser commands."""
import asyncio
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import threading
import time
from uuid import uuid4

import httpx
import pytest

from sau_worker.worker import Settings, Worker
from dispatch_fixture import dispatch
from gateway_fixture import MACHINES, credentials, live_gateway, loopback_tls
from test_profile_leases import enqueue_video
from test_publish_api import postiz, video


@contextmanager
def provider_api(refuse):
    opened = []
    windows = set()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            status = 200
            if self.path == '/browser/list':
                data = {'list': [{'id': 'shared', 'name': 'Fixture'}]}
            elif self.path == '/browser/pids/alive':
                assert body == {'ids': ['shared']}
                data = ['shared'] if windows else []
            elif self.path == '/open':
                opened.append(body['desktop'])
                status = 429 if refuse and windows else 200
                if status == 200:
                    windows.add(body['desktop'])
                data = {}
            elif self.path == '/close':
                windows.discard(body['desktop'])
                data = {}
            else:
                raise ValueError(self.path)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps({'success': status == 200, 'data': data}).encode())

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', opened
        finally:
            server.shutdown()
            thread.join()


async def wait_for_file(path):
    async with asyncio.timeout(30):
        while not path.exists():
            await asyncio.sleep(.025)


def paired_cli(root):
    script = root / 'fixture_cli.py'
    script.write_text("""
import json, os, sys, time, urllib.error, urllib.request
from datetime import datetime
from pathlib import Path
desktop = sys.argv[1]
if sys.argv[2:] == ['--version']:
    print('sau 0.1.0')
    sys.exit()
root = Path(__file__).parent
cache = next(arg for arg in sys.argv if arg.startswith('--task-id='))
prepared = root / (desktop + '.prepared')
if sys.argv[2:4] == ['media', 'predownload']:
    assert '--wait' in sys.argv
    with prepared.open('x') as marker:
        marker.write(cache)
    sys.exit(0)
assert sys.argv[2:4] == ['tiktok', 'upload-video']
assert '--prepared-media-only' in sys.argv and prepared.read_text() == cache
base = os.environ['BITBROWSER_API_BASE']
def call(path):
    req = urllib.request.Request(base + path, data=json.dumps({'desktop': desktop}).encode())
    with urllib.request.urlopen(req, timeout=2) as response:
        return response.status
try:
    call('/open')
    refused = False
except urllib.error.HTTPError as exc:
    assert exc.code == 429
    refused = True
(root / (desktop + '.waiting')).touch()
deadline = time.monotonic() + 90
not_before = next((arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--not-before=')), None)
if desktop == 'A':
    assert not_before
target = datetime.fromisoformat(not_before.replace('Z', '+00:00')).timestamp() if not_before else 0
while time.time() < target or not (root / (desktop + '.finish')).exists():
    assert time.monotonic() < deadline
    time.sleep(.025)
if refused:
    sys.exit(11)
call('/close')
print('TikTok video upload submitted: fixture.mp4')
""")
    return script


class MobileNetwork(httpx.AsyncHTTPTransport):
    offline = False

    def __init__(self, verify):
        super().__init__(verify=verify, trust_env=False)
        self.renewed = asyncio.Event()
        self.deliver_result = asyncio.Event()

    async def handle_async_request(self, request):
        # FBR dev publishes only these two path prefixes for desktop traffic.
        if ("x-hmac" in request.headers
                and request.url.path.split("/")[1] not in ("auth", "session", "publish-task")):
            return httpx.Response(404, request=request)
        if self.offline:
            if request.url.path.startswith('/publish-task/profile-lease/'):
                raise httpx.ConnectError('fixture disconnect', request=request)
            if request.url.path == '/publish-task/result':
                await self.deliver_result.wait()
        response = await super().handle_async_request(request)
        if request.url.path == '/publish-task/profile-lease/renew' and response.is_success:
            self.renewed.set()
        return response


@pytest.mark.asyncio
@pytest.mark.parametrize('refuse', [False, True], ids=['provider-opens', 'provider-refuses'])
async def test_worker_renews_while_waiting_then_only_next_merchant_transfers(postiz, gateway_env, tmp_path, monkeypatch, refuse):
    if url := os.environ.get('GATEWAY_TEST_REDIS_URL'):
        monkeypatch.setenv('GATEWAY_REDIS_URL', url)
        monkeypatch.setenv('GATEWAY_REDIS_CHANNEL', 'postiz:test:lease-takeover:' + uuid4().hex)
    monkeypatch.setenv('GATEWAY_PROFILE_RENEW_SECONDS', '1')
    monkeypatch.setenv('GATEWAY_PROFILE_LEASE_SECONDS', '8')
    script = paired_cli(tmp_path)
    tls = loopback_tls(tmp_path)
    verify = ssl.create_default_context(cafile=tls[0])
    with provider_api(refuse) as (provider, opened), live_gateway(tls=tls) as api:
        network = MobileNetwork(verify)
        async with httpx.AsyncClient(transport=network) as client_a, httpx.AsyncClient(verify=verify, trust_env=False) as client_b:
            settings = {'SAU_GATEWAY_URL': str(api.public.base_url), 'BITBROWSER_API_KEY': 'fixture',
                        'BITBROWSER_API_BASE': provider}
            a = Worker(replace(Settings.from_env({**settings, **credentials(MACHINES[0])}),
                               cli=(sys.executable, str(script), 'A')), client_a)
            b = Worker(replace(Settings.from_env({**settings, **credentials(MACHINES[1])}),
                               cli=(sys.executable, str(script), 'B')), client_b)
            await asyncio.gather(a.report(), b.report())
            earliest = (datetime.now(timezone.utc) + timedelta(seconds=10)).strftime('%Y-%m-%dT%H:%M:%SZ')
            original = await asyncio.to_thread(enqueue_video, api, 'merchant-A', earliest=earliest)
            postiz[1]['task'] = original
            first = await a.claim(0)
            job_a = asyncio.create_task(a.finish(first))
            job_b = None
            try:
                await wait_for_file(tmp_path / 'A.waiting')
                network.renewed.clear()
                following = await asyncio.to_thread(enqueue_video, api, 'merchant-B')
                await asyncio.wait_for(network.renewed.wait(), timeout=12)
                # This exceeds the initial validity. The child is still waiting for a scheduled click.
                initial_expiry = datetime.fromisoformat(first['leaseExpiresAt'].replace('Z', '+00:00'))
                await asyncio.sleep(max(0, (initial_expiry - datetime.now(timezone.utc)).total_seconds()) + .1)
                assert await b.claim(0) is None
                network.offline = True
                if not refuse:
                    # The CLI completes under a live grant. Only its signed receipt is delayed.
                    (tmp_path / 'A.finish').touch()
                async with asyncio.timeout(25):
                    while not (second := await b.claim(0)):
                        await asyncio.sleep(.05)
                assert second['workflowId'] == following['workflowId']
                assert second['leaseGrantId'] != first['leaseGrantId']
                postiz[1]['task'] = following
                job_b = asyncio.create_task(b.finish(second))
                await wait_for_file(tmp_path / 'B.waiting')
                late = {k: first[k] for k in ('sessionId', 'workflowId', 'leaseGrantId')}
                for method in ('renew', 'complete', 'release'):
                    event = {**late, 'windowClosed': True} if method == 'release' else late
                    stale = await asyncio.to_thread(api.public.post, '/publish-task/profile-lease/' + method, json=event)
                    assert stale.status_code == 409
                network.deliver_result.set()
                old_result = await asyncio.wait_for(asyncio.shield(job_a), timeout=3)
                if refuse:
                    # A was interrupted at expiry. B encountered its abandoned window.
                    assert old_result['state'] == 'unknown' and old_result['receipt']['cliInvoked']
                    # Simulate an operator closing that window and reconciling A's original post.
                    await client_a.post(provider + '/close', json={'desktop': 'A'})
                    old_result = await a.post('/publish-task/result', {
                        'workflowId': first['workflowId'], 'sessionId': a.session_id,
                        'receipt': {'outcome': 'published', 'cliInvoked': True, 'exitCode': 0}})
                    assert [r['outcome'] for r in old_result['receiptHistory']] == ['unknown', 'published']
                assert old_result['state'] == 'succeeded'
                assert old_result['sessionId'] == a.session_id
                assert first['resultDeadlineAt']
                assert old_result['resultDeadlineAt'] == first['resultDeadlineAt']
                assert await a.claim(0) is None
                (tmp_path / 'B.finish').touch()
                result = await job_b
                assert old_result['workflowId'] == 'merchant-A' and result['workflowId'] == 'merchant-B'
                assert result['sessionId'] == b.session_id and result['receipt']['cliInvoked']
                assert result['state'] == ('failed' if refuse else 'succeeded')
                assert result['receipt']['exitCode'] == (11 if refuse else 0)
                await asyncio.to_thread(enqueue_video, api, 'merchant-C')
                assert (await a.claim(0))['workflowId'] == 'merchant-C'
                assert opened == ['A', 'B']
                print(f"{refuse=} A={a.session_id}/{first['workflowId']}/{first['leaseGrantId']} "
                      f"B={b.session_id}/{second['workflowId']}/{second['leaseGrantId']} commands={len(opened)}")
            finally:
                network.deliver_result.set()
                for name in ('A.finish', 'B.finish'):
                    (tmp_path / name).touch()
                await asyncio.gather(*(j for j in (job_a, job_b) if j is not None), return_exceptions=True)


@pytest.mark.asyncio
async def test_renewal_conflict_stops_the_cli_before_old_expiry(postiz, gateway_env, tmp_path, monkeypatch):
    monkeypatch.setenv('GATEWAY_PROFILE_RENEW_SECONDS', '2')
    monkeypatch.setenv('GATEWAY_PROFILE_LEASE_SECONDS', '60')
    script = paired_cli(tmp_path)
    tls = loopback_tls(tmp_path)
    rejected = asyncio.Event()
    lease_requests = []

    async def observe(response):
        path = response.request.url.path
        if path.startswith('/publish-task/profile-lease/'):
            lease_requests.append((path.split('/')[-1], response.status_code))
            if path.endswith('/renew') and response.status_code == 409:
                rejected.set()

    with provider_api(False) as (provider, opened), live_gateway(tls=tls) as api:
        async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=tls[0]), trust_env=False,
                                     event_hooks={'response': [observe]}) as client:
            settings = Settings.from_env({**credentials(), 'SAU_GATEWAY_URL': str(api.public.base_url),
                                          'BITBROWSER_API_KEY': 'fixture', 'BITBROWSER_API_BASE': provider})
            worker = Worker(replace(settings, cli=(sys.executable, str(script), 'A')), client)
            await worker.report()
            earliest = (datetime.now(timezone.utc) + timedelta(seconds=30)).strftime('%Y-%m-%dT%H:%M:%SZ')
            postiz[1]['task'] = await asyncio.to_thread(enqueue_video, api, 'ended', earliest=earliest)
            first = await worker.claim(0)
            job = asyncio.create_task(worker.finish(first))
            try:
                await wait_for_file(tmp_path / 'A.waiting')
                # End membership on the server while the desktop is still waiting to click.
                body = {k: first[k] for k in ('sessionId', 'workflowId', 'leaseGrantId')}
                await worker.post('/publish-task/profile-lease/complete', body)
                await asyncio.wait_for(rejected.wait(), timeout=6)
                result = await asyncio.wait_for(asyncio.shield(job), timeout=3)
                assert result['state'] == 'unknown' and result['receipt']['cliInvoked']
                assert lease_requests[-1] == ('renew', 409)
                assert opened == ['A'] and await worker.claim(0) is None
            finally:
                (tmp_path / 'A.finish').touch()
                await asyncio.gather(job, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("installed,external", [(True, False), (True, True), (False, True), (False, False)])
async def test_cli_loses_its_last_confirmed_grant_even_if_worker_crashes(
        gateway_env, tmp_path, monkeypatch, installed, external):
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "2")
    monkeypatch.setenv("GATEWAY_PROFILE_LEASE_SECONDS", "5")
    if installed:
        monkeypatch.setenv("SAU_INSTALL_ROOT", str(tmp_path))
        (tmp_path / "state").mkdir()
    else:
        monkeypatch.delenv("SAU_INSTALL_ROOT", raising=False)
    task = {"workflowId": "orphan", "platform": "tiktok", "action": "check", "requiredCapability": "tiktok.check",
            "provider": "local-chrome", "profileId": "one"}
    script = tmp_path / "sau_cli.py"
    script.write_text(f"#!{sys.executable}\n" + """
import sys, time
from pathlib import Path
if '--version' in sys.argv:
    print('sau 0.1.0')
else:
    Path('running').touch()
    stop = time.monotonic() + 15
    while not Path('finish').exists() and time.monotonic() < stop:
        time.sleep(.03)
    Path('escaped').touch()
""")
    script.chmod(0o700)
    # A console entry point may keep a wrapper process waiting on Python.
    # Killing just that direct child must not let the actual command escape.
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(f"#!{sys.executable}\n" + """
import subprocess, sys
sys.exit(subprocess.call([sys.executable, 'sau_cli.py', *sys.argv[1:]]))
""")
    wrapper.chmod(0o700)
    launcher = tmp_path / "desktop.py"
    launcher.write_text("""
import asyncio, httpx, os, ssl, sys
from pathlib import Path
from sau_worker.worker import Worker, Settings

async def run():
    settings = Settings.from_env(os.environ)
    if not os.environ.get('SAU_CLI_PATH'):
        settings.cli = (sys.executable, '-m', 'sau_cli')
    elif os.name == 'nt':
        settings.cli = (sys.executable, 'wrapper.py')
    async def observe(response):
        if response.request.url.path.endswith('/renew'):
            if Path('renewed').exists():
                os._exit(0)  # Lose the second reply after the Gateway committed it.
            await response.aread()
            Path('renewed').write_text(response.json()['expiresAt'])
    async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=sys.argv[1]), trust_env=False,
                                 event_hooks={'response': [observe]}) as client:
        worker = Worker(settings, client)
        await worker.report()
        record = await worker.claim(0)
        Path('initial').write_text(record['leaseExpiresAt'])
        await worker.finish(record)
    raise RuntimeError('Expected Worker crash during renewal')
asyncio.run(run())
""")
    tls = loopback_tls(tmp_path)
    with live_gateway(tls=tls) as api:
        api.internal.post("/internal/occurrences", json=task).raise_for_status()
        package = Path(__file__).resolve().parents[2] / "cli-service"
        env = {**credentials(), "SAU_GATEWAY_URL": str(api.public.base_url), "SAU_DEV_CHROME_ALIASES": "one",
               "HOME": str(tmp_path), "PYTHONPATH": str(package)}
        if installed:
            env["SAU_INSTALL_ROOT"] = str(tmp_path)
        if external:
            env["SAU_CLI_PATH"] = str(wrapper if installed else script)
        try:
            await asyncio.to_thread(subprocess.run, [sys.executable, str(launcher), str(tls[0])],
                                    check=True, env=env, cwd=tmp_path, timeout=10)
            assert (tmp_path / "running").exists()
            async with httpx.AsyncClient(trust_env=False) as client:
                restarted = Worker(Settings.from_env(env), client)
                for marker, slots in (("initial", 0), ("renewed", 1)):
                    deadline = datetime.fromisoformat((tmp_path / marker).read_text().replace("Z", "+00:00"))
                    await asyncio.sleep(max(0, deadline.timestamp() - time.time() + .5))
                    if installed:
                        assert restarted.free_slots == slots
        finally:
            (tmp_path / "finish").touch()
        await asyncio.sleep(.25)
        assert not (tmp_path / "escaped").exists()


@pytest.fixture
def rapid_renewal(monkeypatch):
    monkeypatch.setenv("GATEWAY_PROFILE_RENEW_SECONDS", "1")
    monkeypatch.setenv("GATEWAY_PROFILE_LEASE_SECONDS", "90")


@pytest.mark.asyncio
async def test_signed_renewal_retry_and_receipt_during_session_recovery(postiz, rapid_renewal, dispatch):
    task = video("renew-under-recovery")
    postiz[1]["task"] = task
    dispatch.api.internal.post("/internal/occurrences", json=task).raise_for_status()
    worker = dispatch.worker("operator-approved", WORKER_HEARTBEAT_INTERVAL_SECONDS="1",
                             WORKER_RETRY_INITIAL_SECONDS="1")
    started, recovering, renewed, finished = (asyncio.Event() for _ in range(4))
    reports, renewals, results = [], [], []

    async def interrupt(response):
        await response.aread()
        path = response.request.url.path
        if path == "/publish-task/start":
            response.raise_for_status()
            started.set()
            await renewed.wait()  # Hold the original start response until a retry succeeds.
        if path == "/session/heartbeat" and started.is_set() and not reports:
            response.raise_for_status()
            reports.append(response.json()["sessionId"])
            response.status_code = 503
        elif path in ("/session/report", "/session/heartbeat") and reports and not recovering.is_set():
            response.raise_for_status()
            assert path == "/session/report"
            reports.append(response.json()["sessionId"])
            recovering.set()
            await finished.wait()  # Neither renewal nor the final receipt may need this ACK.
        if path == "/publish-task/profile-lease/renew":
            response.raise_for_status()
            await recovering.wait()
            if not renewals:
                response.status_code = 503
            else:
                renewed.set()
            renewals.append(response.status_code)
        if path == "/publish-task/result":
            response.raise_for_status()
            results.append(response.json())
            finished.set()

    dispatch.client.event_hooks["response"].append(interrupt)
    poll = asyncio.create_task(worker.poll())
    try:
        await asyncio.wait_for(finished.wait(), timeout=12)
    finally:
        poll.cancel()
        with suppress(asyncio.CancelledError):
            await poll
    assert reports[:2] == [worker.session_id, worker.session_id]
    assert renewals[:2] == [503, 200]
    result, = results
    assert result["state"] == "succeeded" and result["sessionId"] == worker.session_id
    assert len(dispatch.uploads()) == len(postiz[0]) == 1
