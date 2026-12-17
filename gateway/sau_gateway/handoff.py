"""Bounded, process-local retries for a shared profile. No claim authority."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from heapq import nsmallest
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from .routing import ProfileNotice, TaskNotice, Waiter


@dataclass(slots=True)
class Delivery:
    notice: TaskNotice | ProfileNotice
    expires: float
    attempted: set[int] = field(default_factory=set)
    covered: set[tuple[str, str]] = field(default_factory=set)

    def priority(self, waiter):
        if self.notice.kind == "profile":
            # A release can unblock any platform, even a different operation.
            return -len(waiter.scope.capabilities - self.covered), waiter.last_attempt, waiter.order
        return waiter.session_id != self.notice.holderId, waiter.last_attempt, waiter.order


@dataclass(slots=True)
class Attempt:
    waiter: Waiter
    check: int
    delivery: Delivery
    timeout: asyncio.TimerHandle


class Handoffs:
    """Retain only the current candidate and request numbers already tried."""

    def __init__(self, candidates):
        self.candidates = candidates
        self.pending: OrderedDict[UUID, Attempt] = OrderedDict()

    def start(self, notice):
        # A burst can evict an ID from the recent history while its first
        # candidate is still querying. Never restart that in-flight delivery.
        if notice.id not in self.pending:
            self._attempt(Delivery(notice, monotonic() + 30))

    def _attempt(self, delivery):
        eligible = (w for w in self.candidates(delivery.notice) if w.order not in delivery.attempted)
        first = nsmallest(2, eligible, key=delivery.priority)
        if not first:
            return
        waiter = first[0]
        # At most four ordinary attempts. For a release, extend only
        # for previously uncovered pairs (at most 4 platforms x 3 actions).
        if len(delivery.attempted) >= 4 and (
                delivery.notice.kind != "profile" or waiter.scope.capabilities <= delivery.covered):
            return
        # Preserve holder / uncovered capability priority, then rotate through
        # peers across independent notices, including repeated deadline scans.
        waiter.last_attempt = monotonic()
        waiter.signal.set()
        delivery.attempted.add(waiter.order)
        if delivery.notice.kind == "profile":
            delivery.covered.update(waiter.scope.capabilities)
        if len(first) == 1:
            return
        if len(self.pending) >= 4096:
            self._remove(next(iter(self.pending)))
        key = delivery.notice.id
        timeout = asyncio.get_running_loop().call_later(delivery.expires - monotonic(), self._remove, key)
        self.pending[key] = Attempt(waiter, waiter.check, delivery, timeout)
        waiter.pending.add(key)

    def _remove(self, key):
        attempt = self.pending.pop(key)
        attempt.timeout.cancel()
        attempt.waiter.pending.remove(key)
        return attempt.delivery

    def outcome(self, waiter, task, *, leaving=False):
        # A claim can satisfy at most one coalesced notice. The others
        # need another candidate even though the selected request succeeded.
        matched = False
        for key in tuple(waiter.pending):
            # A notification arriving during this lookup belongs to the next check.
            if not leaving and not task and self.pending[key].check == waiter.check:
                continue
            delivery = self._remove(key)
            if task and not matched and delivery.notice.fulfilled_by(task):
                matched = True
            elif delivery.expires > monotonic():
                self._attempt(delivery)
