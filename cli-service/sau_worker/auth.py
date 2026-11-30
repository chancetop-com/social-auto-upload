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
    device_id: str = field(default_factory=lambda: str(uuid4()))
    session_token: str | None = None
    state_dir: Path | None = None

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
            device_id = (env.get("SAU_DEVICE_ID") or env.get("SAU_BOOTSTRAP_MACHINE_ID") or "").strip() or str(uuid4())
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

    def auth_flow(self, request):
        if self.session_token is None and request.url.path != "/auth/session":
            auth_url = request.url.copy_with(raw_path=b"/auth/session", query=None)
            auth_request = httpx.Request(
                "POST",
                auth_url,
                json={"deviceId": self.device_id, "version": __version__},
            )
            self._sign(auth_request)
            response = yield auth_request
            if response.status_code != 200:
                return
            token = _canonical_uuid(response.json()["token"], "token")
            self.session_token = token
            if self.state_dir is not None and self.state_dir.is_dir():
                atomic_write(self.state_dir / "session-token", token)
        self._sign(request)
        if self.session_token is not None and request.url.path != "/auth/session":
            request.headers["x-session-token"] = self.session_token
        yield request
