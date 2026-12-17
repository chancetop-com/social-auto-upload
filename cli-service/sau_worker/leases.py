"""Keep a claimed command's grant alive until its worker finishes."""
import asyncio
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from uuid import UUID

import httpx

from .gateway_retry import GATEWAY_TIMEOUT, GatewayRetry
from .providers import window_closed
from .state import write


local_close_marker = ContextVar("local_close_marker", default=None)
current_grant = ContextVar("current_grant", default=None)


def lease_valid():
    grant = current_grant.get()
    return grant is None or grant.remaining > 0


def expiry(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError
        return stamp.timestamp()
    except (ValueError, AttributeError, OverflowError):
        raise httpx.RemoteProtocolError("Gateway returned an invalid Profile lease expiration") from None


def validate_lease(record):
    if record.get("leaseGrantId") is None and "renewAfterSeconds" not in record:
        return  # A command claimed before the Gateway's lease migration.
    try:
        UUID(record.get("leaseGrantId"))
    except (ValueError, TypeError, AttributeError):
        raise httpx.RemoteProtocolError("Gateway returned an invalid Profile grant") from None
    interval = record.get("renewAfterSeconds")
    if type(interval) not in (float, int) or not 0 < interval < float("inf"):
        raise httpx.RemoteProtocolError("Gateway returned an invalid Profile renewal interval")
    return interval, expiry(record.get("leaseExpiresAt"))


class Grant:
    def __init__(self, expires):
        self.process = None
        self.child_deadline = None
        self.finished = False
        self.timer = None
        self.confirm(expires)

    def confirm(self, expires):
        if self.timer is not None:
            self.timer.cancel()
        self.expires = expires
        self.timer = asyncio.get_running_loop().call_later(expires - time.time(), self.revoke)
        if (deadline := self.child_deadline) is not None:
            try:
                write(deadline, expires)
            except OSError:
                self.revoke()  # No safe way to propagate ownership to this CLI.

    @property
    def remaining(self):
        return min(self.expires - time.time(), self.timer.when() - time.monotonic())

    def revoke(self):
        self.timer.cancel()
        self.expires = 0
        if self.process is not None:
            self.process.kill()

    def attach(self, process, child_deadline=None):
        # to_thread can still be launching when the renewal fails. Check again
        # after attaching so neither side can miss the loss of ownership.
        self.process = process
        self.child_deadline = child_deadline
        if child_deadline is not None:
            write(child_deadline, self.expires)
        if self.remaining <= 0:
            process.kill()


async def heartbeat(worker, body, interval, grant):
    retry = GatewayRetry(worker.settings.polling)
    delay = interval
    retrying = False
    while not grant.finished:
        await asyncio.sleep(delay)
        if grant.remaining <= (GATEWAY_TIMEOUT if retrying else 0):
            return
        identity = worker._gateway_identity()
        try:
            reply = await asyncio.wait_for(worker.post("/publish-task/profile-lease/renew", body),
                                           timeout=min(GATEWAY_TIMEOUT, grant.remaining))
            if grant.remaining <= 0:
                return  # A late reply cannot revive a grant after its confirmed deadline.
            grant.confirm(expiry(reply.get("expiresAt")))
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 409:
                grant.revoke()
                return
            if grant.finished or grant.remaining <= GATEWAY_TIMEOUT:
                return  # Even an immediate retry after authentication cannot fit.
            delay = await retry.failed(exc, auth=worker.settings.auth, client=worker.client)
            if delay is None:
                print(f"Gateway lease renewal paused (HTTP {retry.status}). Check configuration or request.",
                      file=sys.stderr, flush=True)
                while identity == worker._gateway_identity() and grant.remaining > GATEWAY_TIMEOUT:
                    await asyncio.sleep(1)
                retry.corrected()
                delay = 0
            if delay + GATEWAY_TIMEOUT >= grant.remaining:
                return
            retrying = True
        else:
            retry.succeeded()
            retrying = False
            delay = interval


async def complete(worker, body, task, marker, grant):
    reply = await worker.post("/publish-task/profile-lease/complete", body)
    if reply.get("idle") is not True or grant.remaining <= 0:
        return
    if task["provider"] == "local-chrome":
        closed = marker.is_file()
    else:
        closed = await window_closed(worker.client, worker.settings.providers, task)
    if closed and grant.remaining > 0:
        await worker.post("/publish-task/profile-lease/release", {**body, "windowClosed": True})


@asynccontextmanager
async def command_lease(worker, record):
    lease = validate_lease(record)
    if lease is None:
        yield
        return
    body = {"workflowId": record["workflowId"], "sessionId": worker.session_id,
            "leaseGrantId": record["leaseGrantId"]}
    task = record["task"]
    interval, expires = lease
    grant = Grant(expires)
    renewal = asyncio.create_task(heartbeat(worker, body, interval, grant))
    with TemporaryDirectory(prefix="sau-close-") as directory:
        marker = Path(directory) / "closed"
        token = local_close_marker.set(marker if task["provider"] == "local-chrome" else None)
        scope = current_grant.set(grant)
        cancelled = False
        try:
            yield
        except asyncio.CancelledError:
            # Cancelling to_thread alone does not stop a browser command.
            grant.revoke()
            cancelled = True
            raise
        finally:
            # wait_for can deliver a just-completed reply concurrently with
            # cancellation. Never begin another interval once the CLI returned.
            grant.finished = True
            renewal.cancel()
            with suppress(asyncio.CancelledError):
                await renewal
            grant.timer.cancel()
            local_close_marker.reset(token)
            current_grant.reset(scope)
            if not cancelled and grant.remaining > 0:
                try:
                    await asyncio.wait_for(complete(worker, body, task, marker, grant), timeout=grant.remaining)
                except (httpx.HTTPError, asyncio.TimeoutError):
                    pass  # A lost completion or observation falls back to expiry.
