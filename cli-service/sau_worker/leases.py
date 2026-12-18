"""Keep a claimed command's grant alive until its worker finishes."""
import asyncio
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

import httpx

from .children import Deadline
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


class LeasedClaim(dict):
    """Keep the local request origin out of the wire record."""

    def __init__(self, record, sent):
        super().__init__(record)
        # All expiries use the same DB clock as claimedAt. Anchor their
        # differences to the request origin plus any verified pre-check wait.
        self.sent = sent
        self.claimed_at = expiry(record.get("claimedAt"))
        expires = expiry(record.get("leaseExpiresAt"))
        # The advertised first renewal must fit within the issued grant.
        if expires - self.claimed_at <= record["renewAfterSeconds"]:
            raise httpx.RemoteProtocolError("Gateway returned an invalid Profile lease lifetime")
        self.deadline = self.until(expires)

    def until(self, server_expiry):
        return self.sent.after(server_expiry - self.claimed_at)


def validate_lease(record, sent):
    if record.get("leaseGrantId") is None and "renewAfterSeconds" not in record:
        return record  # A command claimed before the Gateway's lease migration.
    try:
        UUID(record.get("leaseGrantId"))
    except (ValueError, TypeError, AttributeError):
        raise httpx.RemoteProtocolError("Gateway returned an invalid Profile grant") from None
    interval = record.get("renewAfterSeconds")
    if type(interval) is not int or interval <= 0:
        raise httpx.RemoteProtocolError("Gateway returned an invalid Profile renewal interval")
    return LeasedClaim(record, sent)


class Grant:
    def __init__(self, expires, directory):
        self.directory = directory
        self.stop = None
        self.child_deadline = None
        self.finished = False
        self.timer = None
        self.confirm(expires)

    def confirm(self, expires):
        if self.timer is not None:
            self.timer.cancel()
        self.expires = expires
        self.timer = asyncio.get_running_loop().call_later(expires.remaining(), self.revoke)
        if (deadline := self.child_deadline) is not None:
            try:
                write(deadline, expires)
            except OSError:
                self.revoke()  # No safe way to propagate ownership to this CLI.

    @property
    def remaining(self):
        return self.expires.remaining()

    def revoke(self):
        self.timer.cancel()
        self.expires = Deadline(0, 0)
        if (stop := self.stop) is not None:
            stop()

    def attach(self, stop, child_deadline):
        # to_thread can still be launching when the renewal fails. Check again
        # after attaching so neither side can miss the loss of ownership.
        self.stop = stop
        self.child_deadline = child_deadline
        write(child_deadline, self.expires)
        if self.remaining <= 0:
            stop()


async def heartbeat(worker, body, record, grant):
    interval = record["renewAfterSeconds"]

    async def wait_for_auth(delay):
        if grant.remaining <= delay + GATEWAY_TIMEOUT:
            return False
        await asyncio.sleep(delay)
        return not grant.finished and grant.remaining > GATEWAY_TIMEOUT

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
            grant.confirm(record.until(expiry(reply.get("expiresAt"))))
        except (httpx.HTTPError, asyncio.TimeoutError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 409:
                grant.revoke()
                return
            if grant.finished or grant.remaining <= GATEWAY_TIMEOUT:
                return  # Even an immediate retry after authentication cannot fit.
            delay = await retry.failed(exc, auth=worker.settings.auth, client=worker.client,
                                       wait_for_auth=wait_for_auth)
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
    if not record.get("leaseGrantId"):
        yield
        return
    if not isinstance(record, LeasedClaim):
        raise httpx.RemoteProtocolError("Missing lease request origin")
    body = {"workflowId": record["workflowId"], "sessionId": worker.session_id,
            "leaseGrantId": record["leaseGrantId"]}
    task = record["task"]
    with TemporaryDirectory(prefix="sau-close-") as directory:
        grant = Grant(record.deadline, Path(directory))
        renewal = asyncio.create_task(heartbeat(worker, body, record, grant))
        marker = grant.directory / "closed"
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
