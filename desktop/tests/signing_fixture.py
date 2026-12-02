"""Synthetic credentials and independent verifier for desktop HTTP fixtures."""
import base64
import hmac
import time


CLIENT_ID = "4ef8de56-fed4-40c6-9ca8-06aeba17dc51"
SIGNING_KEY = b"local-test-signature"
SESSION_TOKEN = "22222222-2222-4222-8222-222222222222"
CREDENTIALS = {
    "SAU_CLIENT_ID": CLIENT_ID,
    "SAU_CLIENT_SECRET": base64.b64encode(SIGNING_KEY).decode(),
    "SAU_SESSION_TOKEN": SESSION_TOKEN,
}


def assert_signed(headers, method, host, path, body):
    assert headers.get("Authorization") is None
    if "x-client-id" in headers:
        assert headers["x-client-id"] == CLIENT_ID
    timestamp = headers["x-timestamp"]
    assert abs(time.time_ns() // 1_000_000 - int(timestamp)) <= 300_000
    message = "\n".join([method, host, path, timestamp]).encode()
    if body:
        message += b"\n" + body
    assert base64.b64decode(headers["x-hmac"], validate=True) == hmac.digest(SIGNING_KEY, message, "sha256")
