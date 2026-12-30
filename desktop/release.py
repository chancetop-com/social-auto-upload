"""Register or inspect a Git-revision-pinned desktop release through the Gateway internal API."""
import argparse
import ast
import http.client
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import time
from urllib.parse import urlsplit
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
ORIGINS = {
    "git@github.com:chancetop-com/social-auto-upload",
    "ssh://git@github.com/chancetop-com/social-auto-upload",
    "https://github.com/chancetop-com/social-auto-upload",
}


def commit(ref):
    def git(*args):
        return subprocess.check_output(["git", "-C", ROOT, *args], text=True, stderr=subprocess.DEVNULL).strip()

    if git("remote", "get-url", "origin").removesuffix(".git") not in ORIGINS:
        raise ValueError("Expected the chancetop-com/social-auto-upload repository origin")
    if not ref or ref.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._/-]+", ref):
        raise ValueError("Specify a local Git branch or commit")
    revision = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Could not resolve a complete repository SHA")
    return revision


def release_version(revision):
    for required in ("pyproject.toml", "cli-service/pyproject.toml", "desktop/requirements.lock"):
        subprocess.run(
            ["git", "-C", ROOT, "cat-file", "-e", f"{revision}:{required}"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    source = subprocess.check_output(
        ["git", "-C", ROOT, "show", f"{revision}:cli-service/sau_worker/__init__.py"],
        text=True,
        stderr=subprocess.DEVNULL,
    )
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    value = ast.literal_eval(node.value)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    raise ValueError("Selected commit is missing sau_worker.__version__")


class Gateway:
    def __init__(self):
        address = urlsplit(os.environ.get("SAU_RELEASE_GATEWAY_URL", ""))
        if (
            address.hostname not in ("localhost", "127.0.0.1", "::1")
            or address.scheme not in ("http", "https")
            or address.username
            or address.password
            or address.query
            or address.fragment
            or address.path not in ("", "/")
        ):
            raise ValueError("Set SAU_RELEASE_GATEWAY_URL to a loopback port-forward to the Gateway internal port")
        self.address = address

    def request(self, method, path, *, body=None):
        address = self.address
        if address.scheme == "https":
            context = ssl.create_default_context(cafile=os.environ.get("SAU_GATEWAY_CA_FILE"))
            client = http.client.HTTPSConnection(address.hostname, address.port, context=context, timeout=120)
        else:
            client = http.client.HTTPConnection(address.hostname, address.port, timeout=120)
        try:
            headers = {"Content-Type": "application/json"}
            client.request(method, path, body=body, headers=headers)
            response = client.getresponse()
            if not 200 <= response.status < 300:
                raise ValueError(f"Gateway {method} {path} returned HTTP {response.status}")
            return json.load(response)
        finally:
            client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    worker = commands.add_parser("worker")
    status = commands.add_parser("status")
    for command in (worker, status):
        command.add_argument("--namespace", choices=("dev", "uat"), help="expected FBR Gateway namespace")
        command.add_argument("--watch", action="store_true", help="print changed progress until validated or paused")
    worker.add_argument("--ref", default="main")
    status.add_argument("--release-id", type=UUID, required=True)
    args = parser.parse_args()
    try:
        gateway = Gateway()
        releases = "/internal/releases"
        if args.namespace:
            target = gateway.request("GET", "/internal/release-target")
            if target != {"namespace": args.namespace}:
                raise ValueError("Gateway namespace does not match the selected release target")
            releases = f"/internal/namespaces/{args.namespace}/releases"
        if args.command == "worker":
            revision = commit(args.ref)
            version = release_version(revision)
            manifest = {
                "revision": revision,
                "version": version,
            }
            info = gateway.request("POST", releases, body=json.dumps(manifest).encode())
            release_id = info["releaseId"]
        else:
            release_id = str(args.release_id)
            info = gateway.request("GET", releases + "/" + release_id)
        last = None
        while True:
            if info.get("releaseId") != release_id or (args.namespace and info.get("namespace") != args.namespace):
                raise ValueError("Unexpected Gateway release identity")
            if info != last:
                print(json.dumps(info, ensure_ascii=False), flush=True)
                last = info
            if not args.watch or info["onlineReady"] or info["pauseReason"] or info["superseded"]:
                return
            time.sleep(3)
            info = gateway.request("GET", releases + "/" + release_id)
    except (OSError, ValueError, subprocess.CalledProcessError, http.client.HTTPException) as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
