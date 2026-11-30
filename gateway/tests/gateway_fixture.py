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
from uuid import UUID

import httpx

from sau_gateway.__main__ import GatewayServer
from sau_worker.auth import GatewayAuth


MACHINES = tuple(str(UUID(int=i)) for i in range(1, 9))


def credentials(machine=MACHINES[0]):
    # Give every synthetic machine its own reproducible test signing key.
    key = base64.b64encode(hashlib.sha256(machine.encode()).digest()).decode()
    return {"SAU_CLIENT_ID": machine, "SAU_CLIENT_SECRET": key}


def desktop_auth(machine=MACHINES[0]):
    return GatewayAuth.from_env(credentials(machine))


def write_registry(path):
    clients = {machine: {"id": machine, "secret_key": credentials(machine)["SAU_CLIENT_SECRET"],
                         "platform": "DESKTOP", "active": True} for machine in MACHINES}
    path.write_text(json.dumps(clients))
    return path


@dataclass
class GatewayClients:
    public: httpx.Client
    internal: httpx.Client
    stopping: Event


@contextmanager
def live_gateway():
    with ExitStack() as resources:
        public = resources.enter_context(socket.create_server(("127.0.0.1", 0)))
        internal = resources.enter_context(socket.create_server(("127.0.0.1", 0)))
        server = GatewayServer(internal.getsockname()[1])
        thread = threading.Thread(target=server.run, kwargs={"sockets": [public, internal]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "gateway listeners did not start"
                time.sleep(.01)
            public_url, internal_url = [f"http://127.0.0.1:{s.getsockname()[1]}" for s in (public, internal)]
            yield GatewayClients(
                resources.enter_context(httpx.Client(base_url=public_url, auth=desktop_auth(), trust_env=False, timeout=30)),
                resources.enter_context(httpx.Client(base_url=internal_url, trust_env=False, timeout=30)),
                server.stopping)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


@contextmanager
def tls_ingress(port, tmp):
    cert, key = tmp / 'loopback.crt', tmp / 'loopback.key'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1',
                    '-keyout', key, '-out', cert], check=True, capture_output=True)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            connection = HTTPConnection('127.0.0.1', port, timeout=8)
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
                              verify=ssl.create_default_context(cafile=cert), trust_env=False) as client:
                yield client, cert
        finally:
            server.shutdown()
            thread.join()
