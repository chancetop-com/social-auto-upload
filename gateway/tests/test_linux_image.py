"""Verify the released Linux entrypoint over HTTP and a loopback TLS terminator."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
import socket
import subprocess
import time
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from gateway_fixture import SHARED_CLIENT_ID, SHARED_SECRET_KEY, desktop_auth, tls_ingress


@pytest.fixture
def image_fixture(tmp_path):
    image = os.environ.get('GATEWAY_TEST_IMAGE')
    if not image:
        pytest.skip('set GATEWAY_TEST_IMAGE to run the built-image test')
    admin = os.environ['GATEWAY_TEST_DATABASE_URL']
    container = 'gateway-test-' + uuid4().hex
    owner = 'gateway_' + uuid4().hex
    password = uuid4().hex
    docker_host = os.environ.get('GATEWAY_TEST_PG_HOST', 'host.docker.internal')
    docker_port = os.environ.get('GATEWAY_TEST_PG_PORT', conninfo_to_dict(admin).get('port', '5432'))
    dsn = make_conninfo(host=docker_host, port=docker_port, dbname=owner, user=owner, password=password)
    env = dict(
        os.environ,
        GATEWAY_DATABASE_URL=dsn,
        GATEWAY_AUTH_CLIENT_ID=SHARED_CLIENT_ID,
        GATEWAY_AUTH_SECRET_KEY=SHARED_SECRET_KEY,
    )

    def docker(*args, check=True):
        return subprocess.run(['docker', *args], env=env, capture_output=True, text=True, check=check).stdout.strip()

    args = ['-e', 'GATEWAY_DATABASE_URL', '-e', 'GATEWAY_AUTH_CLIENT_ID', '-e', 'GATEWAY_AUTH_SECRET_KEY']
    if os.environ.get('GATEWAY_TEST_IMAGE_REDIS_URL'):
        env.update(GATEWAY_REDIS_URL=os.environ['GATEWAY_TEST_IMAGE_REDIS_URL'],
                   GATEWAY_REDIS_CHANNEL='test:publish-task-gateway-web-api:' + container)
        args.extend(['-e', 'GATEWAY_REDIS_URL', '-e', 'GATEWAY_REDIS_CHANNEL'])
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(sql.Identifier(owner), sql.Literal(password)))
        try:
            conn.execute(sql.SQL('CREATE DATABASE {} OWNER {}').format(sql.Identifier(owner), sql.Identifier(owner)))
            assert docker('image', 'inspect', '-f', '{{.Os}}/{{.Architecture}}', image) == 'linux/amd64'
            # Default `serve` auto-migrates a fresh database on startup, and `migrate` remains idempotent.
            docker('run', '-d', '--name', container, '-p', '127.0.0.1::8080', '-p', '127.0.0.1::8081', *args, image)
            yield docker, container
            for _ in range(2):
                docker('run', '--rm', *args, image, 'migrate')
        finally:
            docker('rm', '-f', container, check=False)
            conn.execute(sql.SQL('DROP DATABASE IF EXISTS {}').format(sql.Identifier(owner)))
            conn.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(owner)))


def ready_client(docker, name):
    port = int(docker('port', name, '8080/tcp').rsplit(':', 1)[1])
    client = httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False, timeout=8)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if client.get('/health-check').json() == {'status': 'ready'}:
                return port, client
        except (httpx.TransportError, ValueError):
            pass
        time.sleep(0.1)
    client.close()
    pytest.fail('packaged service did not become ready')


def test_packaged_check_disconnect_and_shutdown(image_fixture, tmp_path):
    docker, name = image_fixture
    desktop = desktop_auth()
    session = str(uuid4())
    report = {'sessionId': session, 'mode': 'self-check', 'release': '0.1.0', 'contractVersion': 1,
              'capacity': 1, 'freeSlots': 1, 'capabilities': [], 'providers': []}
    target = {'provider': 'bitbrowser', 'profileId': 'test-window', 'platform': 'tiktok'}
    claim = {'sessionId': session, 'waitSeconds': 1}
    receipt = {'cloudConnected': True, 'profileVisible': False, 'cliInvoked': False,
               'platformLogin': 'unknown', 'exitCode': None}
    port, client = ready_client(docker, name)
    internal_port = int(docker('port', name, '8081/tcp').rsplit(':', 1)[1])
    with closing(client), tls_ingress(port, tmp_path) as (tls, _), httpx.Client(
            base_url=f'http://127.0.0.1:{internal_port}', trust_env=False) as internal:
        tls.post('/session/report', json=report, auth=desktop).raise_for_status()
        start = time.monotonic()
        assert tls.post('/publish-task/claim', json=claim, auth=desktop).json() == {'task': None}
        assert time.monotonic() - start >= 0.9
        request = client.build_request('POST', '/publish-task/claim', json={**claim, 'waitSeconds': 30})
        signed = next(desktop.sync_auth_flow(request))
        lines = [b'POST /publish-task/claim HTTP/1.1', *(k + b': ' + v for k, v in signed.headers.raw), b'', signed.content]
        with socket.create_connection(('127.0.0.1', port)) as abandoned:
            abandoned.sendall(b'\r\n'.join(lines))
            time.sleep(0.3)
        time.sleep(1)
        record = tls.post(f'/session/{session}/self-check', json=target, auth=desktop).json()
        lookup = '/internal/occurrences/' + record['workflowId']
        time.sleep(1)
        assert internal.get(lookup).json()['state'] == 'pending'
        assert tls.post('/publish-task/claim', json=claim, auth=desktop).json()['task']['workflowId'] == record['workflowId']
        result = {'sessionId': session, 'workflowId': record['workflowId'], 'receipt': receipt}
        stored = tls.post('/publish-task/result', json=result, auth=desktop).json()
        assert stored['receipt'] == receipt
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(client.post, '/publish-task/claim', json={**claim, 'waitSeconds': 30}, auth=desktop)
            time.sleep(0.5)
            stop = pool.submit(docker, 'stop', '--time', '10', name)
            assert pending.result(timeout=5).json() == {'task': None}
            stop.result(timeout=10)
        assert docker('inspect', '-f', '{{.State.ExitCode}}', name) in {'0', '143'}
        docker('start', name)
        _, restarted = ready_client(docker, name)
        # Docker can allocate new host ports when restarting a stopped container.
        restarted_port = int(docker('port', name, '8081/tcp').rsplit(':', 1)[1])
        with closing(restarted), httpx.Client(base_url=f'http://127.0.0.1:{restarted_port}',
                                              trust_env=False) as restarted_internal:
            assert restarted.get(lookup).status_code == 404
            assert restarted_internal.get(lookup).json() == stored
