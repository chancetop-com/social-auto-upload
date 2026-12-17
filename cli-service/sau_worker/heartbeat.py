"""Anchor heartbeat slots to UTC and wait for them on the monotonic clock."""
from hashlib import sha256
import time

from .polling import STATUS_EXPIRY_SECONDS


class Heartbeat:
    def __init__(self, device_id, interval):
        self.period_ms = interval * 1000
        digest = sha256(device_id.encode()).digest()
        self.phase_ms = int.from_bytes(digest[:8], "big") % self.period_ms
        self.due = 0
        self.covered = False
        self.last_sent = None

    def required(self, unchanged):
        now = time.monotonic()
        if now < self.due:
            return not unchanged

        elapsed = (int(time.time() * 1000) - self.phase_ms) % self.period_ms
        self.due = now + (self.period_ms - elapsed) / 1000
        # A matching change report from the final second may cover one slot.
        self.covered = (unchanged and not self.covered and self.last_sent is not None
                        and now - self.last_sent <= min(1, self.period_ms / 2000)
                        # The local validity window is stricter than Gateway's 90s.
                        and self.due - self.last_sent < STATUS_EXPIRY_SECONDS)
        return not self.covered
