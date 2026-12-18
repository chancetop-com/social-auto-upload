"""Sign outgoing HTTP requests and manage the kiosk-style Gateway session token."""

import base64
from dataclasses import dataclass, field
import hmac
from pathlib import Path
import time
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx

from . import __version__
from .state import atomic_write


_TEMPORARY_DEVICE_ID = str(uuid4())


def _canonical_uuid(value: str, label: str) -> str:
    try:
        canonical = str(UUID(value))
    except ValueError as exc:
        raise ValueError(f"{label} must be a canonical lowercase UUID") from exc
    if value != canonical:
        raise ValueError(f"{label} must be a canonical lowercase UUID")
    return canonical


@dataclass
class GatewayAuth(httpx.Auth):
    key: bytes = field(repr=False)
    client_id: str | None = None
    device_id: str = _TEMPORARY_DEVICE_ID
    session_token: str | None = None
    state_dir: Path | None = None
    _session_synced: bool = field(default=False, init=False, repr=False)

    requires_request_body = True
    requires_response_body = True

    @classmethod
    def from_env(cls, env):
        client_id = (env.get("SAU_CLIENT_ID") or "").strip() or None
        try:
            key = base64.b64decode(env.get("SAU_CLIENT_SECRET", ""), validate=True)
        except ValueError:
            key = b""
        if not key:
            raise ValueError("SAU_CLIENT_SECRET must contain a Base64-encoded signing key")

        install_root = env.get("SAU_INSTALL_ROOT")
        state_dir = Path(install_root) / "state" if install_root else None

        device_id = None
        if state_dir and (state_dir / "machine-id").is_file():
            device_id = (state_dir / "machine-id").read_text(encoding="utf-8").strip()
        if not device_id:
            device_id = (env.get("SAU_DEVICE_ID") or env.get("SAU_BOOTSTRAP_MACHINE_ID") or "").strip()
            device_id = device_id or _TEMPORARY_DEVICE_ID
        device_id = _canonical_uuid(device_id, "SAU_DEVICE_ID")

        session_token = None
        if state_dir and (state_dir / "session-token").is_file():
            session_token = (state_dir / "session-token").read_text(encoding="utf-8").strip() or None
        if not session_token:
            session_token = (env.get("SAU_SESSION_TOKEN") or env.get("SAU_BOOTSTRAP_SESSION_TOKEN") or "").strip() or None
        if session_token is not None:
            session_token = _canonical_uuid(session_token, "SAU_SESSION_TOKEN")

        return cls(
            key=key,
            client_id=client_id,
            device_id=device_id,
            session_token=session_token,
            state_dir=state_dir,
        )

    def _sign(self, request):
        timestamp = str(time.time_ns() // 1_000_000)
        url = request.url
        path = url.raw_path.split(b"?", 1)[0].decode("ascii")
        parts = [request.method, url.raw_host.decode("ascii"), path, timestamp]
        if url.params:
            # Location Hub / Kiosk sorts the decoded names with Java TreeMap and takes
            # the first value for a repeated parameter. Only values are escaped.
            query = []
            for name in sorted(url.params, key=lambda text: text.encode("utf-16-be")):
                value = url.params[name]
                # Java String.isBlank excludes these four Unicode space characters.
                blank = all(c.isspace() and c not in "\u0085\u00a0\u2007\u202f" for c in value)
                encoded = "" if blank else quote(value, safe="-_.!~*'()")
                query.append(f"{name}={encoded}")
            parts.append("&".join(query))
        message = "\n".join(parts).encode("utf-8")
        if request.content:
            message += b"\n" + request.content
        signature = hmac.digest(self.key, message, "sha256")
        headers = {
            "x-timestamp": timestamp,
            "x-hmac": base64.b64encode(signature).decode("ascii"),
        }
        if self.client_id:
            headers["x-client-id"] = self.client_id
        request.headers.update(headers)

    def _session_request(self, request):
        auth_url = request.url.copy_with(raw_path=b"/session", query=None)
        body = {"device_id": self.device_id, "version": __version__}
        if self.session_token is not None:
            body["token"] = self.session_token
        auth_request = httpx.Request("POST", auth_url, json=body)
        self._sign(auth_request)
        return auth_request

    def _accept_session(self, response):
        try:
            token = _canonical_uuid(response.json()["token"], "token")
        except (KeyError, TypeError, ValueError, AttributeError):
            raise httpx.RemoteProtocolError("Gateway returned an invalid session", request=response.request) from None
        self._session_synced = True
        if token != self.session_token:
            self.session_token = token
            if self.state_dir is not None and self.state_dir.is_dir():
                atomic_write(self.state_dir / "session-token", token)

    async def reauthenticate(self, client, request):
        """Exchange only the rejected token. Leave other operations signed in on failure."""
        if request.url.path != "/session" and request.headers.get("x-session-token") != self.session_token:
            return  # A concurrent exchange already replaced this token.
        response = await client.send(self._session_request(request), auth=None, follow_redirects=False)
        response.raise_for_status()
        self._accept_session(response)

    def refresh_on_next_request(self):
        """Re-exchange the saved token on the serialized Supervisor client."""
        self._session_synced = False

    def auth_flow(self, request):
        # Kiosk clients exchange their stored token on startup so the server can
        # refresh device_id/version (or issue a new token if the old one is unknown).
        if not self._session_synced and request.url.path != "/session":
            response = yield self._session_request(request)
            if response.status_code not in (200, 201):
                return
            self._accept_session(response)
        self._sign(request)
        if self.session_token is not None and request.url.path != "/session":
            request.headers["x-session-token"] = self.session_token
        yield request
