"""Sign the outgoing HTTP request using the Location Hub client protocol."""

import base64
from dataclasses import dataclass, field
import hmac
import time
from urllib.parse import quote
from uuid import UUID

import httpx


@dataclass(frozen=True)
class GatewayAuth(httpx.Auth):
    client_id: str
    key: bytes = field(repr=False)

    requires_request_body = True

    @classmethod
    def from_env(cls, env):
        client_id = env.get("SAU_CLIENT_ID", "")
        try:
            canonical = str(UUID(client_id))
        except ValueError:
            canonical = None
        if client_id != canonical:
            raise ValueError("SAU_CLIENT_ID must be the enrolled machine's canonical UUID")
        try:
            key = base64.b64decode(env.get("SAU_CLIENT_SECRET", ""), validate=True)
        except ValueError:
            key = b""
        if not key:
            raise ValueError("SAU_CLIENT_SECRET must contain a Base64-encoded signing key")
        return cls(client_id, key)

    def auth_flow(self, request):
        timestamp = str(time.time_ns() // 1_000_000)
        url = request.url
        path = url.raw_path.split(b"?", 1)[0].decode("ascii")
        parts = [request.method, url.raw_host.decode("ascii"), path, timestamp]
        if url.params:
            # Location Hub sorts the decoded names with Java TreeMap and takes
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
        request.headers.update({
            "x-client-id": self.client_id,
            "x-timestamp": timestamp,
            "x-hmac": base64.b64encode(signature).decode("ascii"),
        })
        yield request
