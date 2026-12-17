"""Worker scheduling policy. All operator-facing intervals are in seconds."""
import asyncio
from dataclasses import dataclass, fields
import random
import time

STATUS_EXPIRY_SECONDS = 60


@dataclass(frozen=True)
class Polling:
    claim_wait: int | None = None
    heartbeat_interval: int = 30
    profile_sync_interval: int = 60
    retry_initial: int = 2
    retry_max: int = 60
    provider_retry_max: int = 30

    def next_claim_wait(self):
        return self.claim_wait if self.claim_wait is not None else random.randint(25, 30)

    @classmethod
    def from_env(cls, env):
        overrides = {}
        for key, name in POLLING_KEYS.items():
            if key not in env:
                continue
            try:
                value = int(env[key])
            except (ValueError, TypeError):
                raise ValueError(f"{key} must be a positive integer") from None
            if value <= 0:
                raise ValueError(f"{key} must be a positive integer")
            overrides[name] = value
        settings = cls(**overrides)
        if settings.claim_wait is not None and settings.claim_wait > 30:
            raise ValueError("WORKER_CLAIM_WAIT_SECONDS must be at most 30")
        if settings.heartbeat_interval >= STATUS_EXPIRY_SECONDS:
            raise ValueError(f"WORKER_HEARTBEAT_INTERVAL_SECONDS must be below {STATUS_EXPIRY_SECONDS}")
        for key in ("WORKER_RETRY_MAX_SECONDS", "WORKER_PROVIDER_RETRY_MAX_SECONDS"):
            if getattr(settings, POLLING_KEYS[key]) < settings.retry_initial:
                raise ValueError(f"{key} must be at least WORKER_RETRY_INITIAL_SECONDS")
        return settings


POLLING_KEYS = {f"WORKER_{item.name.upper()}_SECONDS": item.name for item in fields(Polling)}


def timing_overrides(env):
    """Forward only worker polling settings across the native login boundary."""
    return {key: env[key] for key in POLLING_KEYS if key in env}


async def wait_for_change(event, seconds):
    """Wake the single consumer on a change or a deadline. The consumer clears the event."""
    if seconds <= 0 or event.is_set():
        return
    timer = asyncio.get_running_loop().call_later(seconds, event.set)
    try:
        await event.wait()
    finally:
        timer.cancel()


class Retry:
    """One independent deadline with capped exponential delay and downward jitter."""

    def __init__(self, initial, maximum):
        self.initial = initial
        self.maximum = maximum
        self.delay = initial
        self.due = 0

    def failed(self):
        self.due = time.monotonic() + random.uniform(0.8 * self.delay, self.delay)
        self.delay = min(self.maximum, self.delay * 2)

    def succeeded(self, interval=0):
        self.due = time.monotonic() + interval
        self.delay = self.initial
