"""Independent retry policy for a single Gateway operation."""
from datetime import timezone
from email.utils import parsedate_to_datetime
import random
import re
import time

import httpx


GATEWAY_TIMEOUT = 40


def _retry_after(response):
    value = response.headers.get("Retry-After", "").strip()
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            # Only the obsolete asctime HTTP date omits its UTC zone.
            if not re.fullmatch(r"[A-Za-z]{3} [A-Za-z]{3} [ 0-9]\d \d\d:\d\d:\d\d \d{4}", value):
                return None
            date = date.replace(tzinfo=timezone.utc)
        return date.timestamp() - time.time()
    except (ValueError, TypeError, OverflowError):
        return None


class GatewayRetry:
    def __init__(self, policy):
        self.initial = policy.retry_initial
        self.maximum = policy.retry_max
        self.succeeded()

    def succeeded(self):
        self.limit = self.initial
        self.corrected()

    def corrected(self):
        """A different request may authenticate again. Keep the transient failure count."""
        self.auth_attempted = False
        self.status = None

    async def failed(self, error, *, auth, client) -> float | None:
        """Seconds until the next attempt, or None to await a corrected request."""
        self.status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
        if self.status == 401 and not self.auth_attempted:
            self.auth_attempted = True
            try:
                await auth.reauthenticate(client, error.request)
            except httpx.HTTPError as exchange_error:
                return await self.failed(exchange_error, auth=auth, client=client)
            return 0
        if self.status in (400, 401, 403, 422):
            return None
        delay = random.uniform(0, self.limit)
        self.limit = min(self.maximum, 2 * self.limit)
        if self.status in (429, 503):
            server = _retry_after(error.response)
            if server is not None:
                return max(delay, server) + random.uniform(.1, 1)
        return delay
