"""Test-only desktop enrollment and verification of outbound JSON posts."""

import base64
import hmac

CLIENT_ENV = {
    "SAU_CLIENT_ID": "80737bbb-a7ed-4810-b165-3df1cd43a041",
    "SAU_CLIENT_SECRET": base64.b64encode(b"sample desktop key").decode(),
}


def assert_signed_post(request):
    assert request.headers["x-client-id"] == CLIENT_ENV["SAU_CLIENT_ID"]
    assert "authorization" not in request.headers
    timestamp = request.headers["x-timestamp"]
    message = f"POST\ngateway.test\n{request.url.path}\n{timestamp}\n".encode() + request.content
    signature = hmac.digest(b"sample desktop key", message, "sha256")
    assert base64.b64decode(request.headers["x-hmac"], validate=True) == signature
