"""Kiosk-style HMAC + non-expiring session token authentication for public desktop routes."""
import base64
import hmac
import os
import time
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool


def signing_key():
    raw = os.environ.get("GATEWAY_AUTH_SECRET_KEY", "")
    try:
        key = base64.b64decode(raw, validate=True)
    except (ValueError, TypeError) as exc:
        raise HTTPException(503, "Gateway auth secret is unavailable") from exc
    if not key:
        raise HTTPException(503, "Gateway auth secret is unavailable")
    return key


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


async def verify_hmac(request: Request):
    key = signing_key()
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
    return None


class SignedRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def authenticated(request: Request):
            failure = await verify_hmac(request)
            if failure is not None:
                return failure
            return await handler(request)

        return authenticated


def session_signed_route(store):
    class SessionSignedRoute(APIRoute):
        def get_route_handler(self):
            handler = super().get_route_handler()

            async def authenticated(request: Request):
                failure = await verify_hmac(request)
                if failure is not None:
                    return failure
                token_header = request.headers.get("x-session-token")
                if token_header is None:
                    return unauthorized("MISSING_SESSION_TOKEN", "Missing x-session-token")
                try:
                    token = UUID(token_header)
                except ValueError:
                    return unauthorized("INVALID_SESSION_TOKEN", "Invalid session token")
                if str(token) != token_header:
                    return unauthorized("INVALID_SESSION_TOKEN", "Invalid session token")
                session = await run_in_threadpool(store.auth_session, token)
                if session is None:
                    return unauthorized("INVALID_SESSION_TOKEN", "Invalid session token")
                request.state.client_id = session["deviceId"]
                request.state.session_token = session["token"]
                return await handler(request)

            return authenticated

    return SessionSignedRoute
