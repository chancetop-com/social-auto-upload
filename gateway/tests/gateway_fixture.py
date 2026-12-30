"""Exercise both gateway listeners with ordinary httpx clients and synthetic enrollments."""
from asyncio import Event
import base64
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import hashlib
import json
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ssl
import subprocess
import socket
import threading
import time
from uuid import UUID, uuid4

import httpx
import pytest
import redis

from sau_gateway.__main__ import GatewayServer
from sau_worker.auth import GatewayAuth


MACHINES = tuple(str(UUID(int=i)) for i in range(1, 9))
SHARED_CLIENT_ID = "00000000-0000-4000-8000-000000000001"
SHARED_SECRET_KEY = base64.b64encode(b"gateway-fixture-shared-secret-32").decode()


@contextmanager
def independent_redis_servers(urls):
    """Call after validating both loopback URLs. Logical DBs share Pub/Sub."""
    with ExitStack() as stack:
        servers = [stack.enter_context(redis.Redis.from_url(url)) for url in urls]
        if len({server.info("server")["run_id"] for server in servers}) != 2:
            pytest.fail("DEV and UAT must use separate Redis servers")
        yield servers


def isolated_channel(purpose, identifier=None):
    return f"postiz:test:{purpose}:{identifier or uuid4().hex}"


def credentials(machine=MACHINES[0]):
    return {
        "SAU_CLIENT_ID": SHARED_CLIENT_ID,
        "SAU_CLIENT_SECRET": SHARED_SECRET_KEY,
        "SAU_DEVICE_ID": machine,
    }


def desktop_auth(machine=MACHINES[0]):
    return GatewayAuth.from_env(credentials(machine))


@dataclass
class GatewayClients:
    public: httpx.Client
    internal: httpx.Client
    stopping: Event


@contextmanager
def live_gateway(*, tls=None, middleware=None):
    with ExitStack() as resources:
        public = resources.enter_context(socket.create_server(("127.0.0.1", 0)))
        internal = resources.enter_context(socket.create_server(("127.0.0.1", 0)))
        server = GatewayServer(internal.getsockname()[1])
        scheme, verify = "http", True
        if tls:
            cert, key = tls
            server.config.ssl_certfile = str(cert)
            server.config.ssl_keyfile = str(key)
            server.config.access_log = False
            server.config.configure_logging()
            scheme, verify = "https", ssl.create_default_context(cafile=cert)
        if middleware:
            server.config.app = middleware(server.config.app)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [public, internal]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "gateway listeners did not start"
                time.sleep(.01)
            public_url, internal_url = [f"{scheme}://127.0.0.1:{s.getsockname()[1]}" for s in (public, internal)]
            with httpx.Client(verify=verify, base_url=public_url, auth=desktop_auth(), trust_env=False, timeout=40) as signed:
                with httpx.Client(verify=verify, base_url=internal_url, trust_env=False, timeout=30) as private:
                    yield GatewayClients(signed, private, server.stopping)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def loopback_tls(tmp):
    cert, key = tmp / 'loopback.crt', tmp / 'loopback.key'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1',
                    '-keyout', key, '-out', cert], check=True, capture_output=True)

    return cert, key


@contextmanager
def tls_ingress(port, tmp):
    cert, key = loopback_tls(tmp)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            connection = HTTPConnection('127.0.0.1', port, timeout=40)
            try:
                body = self.rfile.read(int(self.headers['Content-Length']))
                connection.request('POST', self.path, body, dict(self.headers))
                response = connection.getresponse()
                self.send_response(response.status)
                self.end_headers()
                self.wfile.write(response.read())
            finally:
                connection.close()

        def log_message(self, *args):
            pass

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=f'https://127.0.0.1:{server.server_port}',
                              verify=ssl.create_default_context(cafile=cert), trust_env=False, timeout=40) as client:
                yield client, cert
        finally:
            server.shutdown()
            thread.join()
