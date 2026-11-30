"""Location Hub client authentication for the public desktop routes."""
import base64
import hmac
import json
import os
import time
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool


def read_clients():
    path = Path(os.environ.get("GATEWAY_CLIENTS_FILE", "/etc/gateway-auth/clients.json"))
    try:
        clients = json.loads(path.read_bytes())
        if not isinstance(clients, dict):
            raise ValueError("expected a client map")
        return clients
    except FileNotFoundError:
        # The dev Deployment mounts an optional Secret before its first enrollment.
        return {}
    except (OSError, ValueError) as exc:
        raise HTTPException(503, "Client registry unavailable") from exc


def active_key(client_id):
    client = read_clients().get(client_id)
    if not isinstance(client, dict) or client.get("active") is not True or client.get("id") != client_id:
        return None
    try:
        if str(UUID(client_id)) != client_id:
            raise ValueError("expected a canonical installation ID")
        key = base64.b64decode(client["secret_key"], validate=True)
        if not key:
            raise ValueError("missing client key")
        return key
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, "Invalid client registry entry") from exc


def blank(value):
    # Java String.isBlank uses Character.isWhitespace, excluding nonbreaking spaces and NEL.
    return all(c.isspace() and c not in "\u0085\u00a0\u2007\u202f" for c in value)


def request_message(request, timestamp, body):
    host = request.headers.get("x-forwarded-host", "")
    if blank(host):
        host = request.url.hostname
    # core-ng disables Undertow's URL decoding for the path.
    path = request.scope["raw_path"].decode("ascii") or "/"
    parts = [request.method, host, path, timestamp]
    params = {}
    for key, value in request.query_params.multi_items():
        params.setdefault(key, value)
    if params:
        ordered = sorted(params.items(), key=lambda item: item[0].encode("utf-16-be"))
        safe = "-_.!~*'()"
        parts.append("&".join(f"{key}={'' if blank(value) else quote(value, safe=safe)}" for key, value in ordered))
    if body:
        parts.append(body.decode("utf-8", errors="replace"))
    return "\n".join(parts).encode("utf-8")


def unauthorized(code, message):
    return JSONResponse({"error_code": code, "error_message": message, "status_code": 401}, status_code=401)


class SignedRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def authenticated(request: Request):
            client_id = request.headers.get("x-client-id")
            if client_id is None:
                return unauthorized("MISSING_CLIENT_ID", "Missing x-client-id")
            key = await run_in_threadpool(active_key, client_id)
            if key is None:
                return unauthorized("INVALID_CLIENT", "Invalid client")
            signature = request.headers.get("x-hmac")
            if signature is None:
                return unauthorized("MISSING_HMAC", "Missing x-hmac")
            timestamp = request.headers.get("x-timestamp")
            if timestamp is None:
                return unauthorized("MISSING_TIMESTAMP", "Missing x-timestamp")
            if not timestamp.isascii() or not timestamp.isdecimal() or len(timestamp) > 19:
                return unauthorized("INVALID_TIMESTAMP", "Invalid timestamp")
            if abs(time.time_ns() // 1_000_000 - int(timestamp)) > 300_000:
                return unauthorized("INVALID_TIMESTAMP", "Invalid timestamp")
            message = request_message(request, timestamp, await request.body())
            expected = base64.b64encode(hmac.digest(key, message, "sha256")).decode("ascii")
            if not signature.isascii() or not hmac.compare_digest(expected, signature):
                return unauthorized("INVALID_HMAC", "Invalid HMAC")
            request.state.client_id = UUID(client_id)
            return await handler(request)

        return authenticated
