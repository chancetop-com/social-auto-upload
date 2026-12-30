"""Loopback release endpoints for the desktop CLI's tunnel lifecycle tests."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import signal
import sys


def gateway_server(port, release_id, record, *, namespace="dev", online_ready=True, conflict=False):
    release = {}
    releases = f"/internal/namespaces/{namespace}/releases"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def reply(self, status, body):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            record("GET", self.path)
            if self.path == "/health-check":
                self.reply(200, {"status": "ready"})
            elif self.path == "/internal/release-target":
                self.reply(200, {"namespace": namespace})
            elif release and self.path == f"{releases}/{release_id}":
                self.reply(200, {**release, "onlineReady": online_ready})
            else:
                self.reply(404, {})

        def do_POST(self):
            record("POST", self.path)
            if self.path != releases:
                return self.reply(404, {})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            except ValueError:
                return self.reply(422, {})
            if not isinstance(body, dict):
                return self.reply(422, {})
            revision, version = body.get("revision"), body.get("version")
            if not (isinstance(revision, str) and re.fullmatch("[0-9a-f]{40}", revision)
                    and isinstance(version, str) and 1 <= len(version) <= 512):
                return self.reply(422, {})
            if conflict or (release and release["revision"] == revision and release["version"] != version):
                return self.reply(409, {"detail": "Revision already pinned to another manifest"})
            release.update(namespace=namespace, releaseId=release_id, revision=revision, version=version,
                           presenceStatus="ready", onlineReady=False, pauseReason=None, superseded=False)
            self.reply(200, release)

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    port, release_id, log, ready, namespace = sys.argv[1:]

    def record(method, path):
        with Path(log).open("a", encoding="utf-8") as output:
            print(method, path, file=output)

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    with gateway_server(int(port), release_id, record, namespace=namespace, online_ready=ready == "1") as server:
        print(f"Forwarding from 127.0.0.1:{port} -> 8081", flush=True)
        server.serve_forever()
