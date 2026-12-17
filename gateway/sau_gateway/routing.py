"""In-process hints only. PostgreSQL decides which work can be claimed."""
import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from pydantic import TypeAdapter, ValidationError

from .models import Action, CheckTarget, WireModel


class TaskNotice(CheckTarget):
    id: UUID
    kind: Literal["task", "preparation"]
    action: Action
    sessionId: UUID | None = None

    @classmethod
    def for_task(cls, task, *, kind="task", session_id=None):
        # Explicit allowlist, independent of the task payload and future fields.
        return cls(id=uuid4(), kind=kind, provider=task.provider, profileId=task.profileId,
                   platform=task.platform, action=task.action, sessionId=session_id)


class SessionNotice(WireModel):
    id: UUID
    kind: Literal["session"]
    sessionId: UUID


NOTICES = TypeAdapter(TaskNotice | SessionNotice)


@dataclass(frozen=True, slots=True)
class Scope:
    profiles: frozenset[tuple[str, str]]
    capabilities: frozenset[tuple[str, str]]
    capacity: int
    free_slots: int

    @classmethod
    def from_report(cls, report):
        worker = report["mode"] == "worker"
        return cls(
            frozenset((p["provider"], w["profileId"]) for p in report["providers"]
                      if worker and p["available"] for w in p["profiles"]),
            frozenset((c["platform"], c["action"]) for c in report["capabilities"]
                      if worker and (c["action"] == "check" or report.get("preparedStarts", False))),
            report["capacity"], report["freeSlots"],
        )


@dataclass(eq=False, slots=True)
class Waiter:
    session_id: UUID
    scope: Scope
    accept_preparation: bool
    signal: asyncio.Event = field(default_factory=asyncio.Event)
    tick: asyncio.Future = field(default_factory=asyncio.Future)
    recheck: asyncio.TimerHandle | None = None

    def consume(self):
        # Always consume before the DB call. New work may arrive during the query.
        notified = self.signal.is_set()
        self.signal.clear()
        return notified

    def matches(self, notice: TaskNotice):
        if not self.scope.free_slots or (notice.kind == "preparation" and not self.accept_preparation):
            return False
        if notice.sessionId:
            return self.session_id == notice.sessionId
        return (notice.platform, notice.action) in self.scope.capabilities


class Index:
    """A single waiter per key is common. Only shared keys need a set."""

    def __init__(self):
        self.entries = {}

    def add(self, key, waiter):
        current = self.entries.get(key)
        if isinstance(current, set):
            current.add(waiter)
        else:
            self.entries[key] = waiter if current is None else {current, waiter}

    def remove(self, key, waiter):
        current = self.entries[key]
        if isinstance(current, set):
            current.remove(waiter)
            if len(current) == 1:
                self.entries[key] = next(iter(current))
        else:
            del self.entries[key]

    def lookup(self, key):
        current = self.entries.get(key, ())
        return (current,) if isinstance(current, Waiter) else current


class Registry:
    """All mutations are synchronous on the Gateway event loop."""

    def __init__(self):
        self.waiters: set[Waiter] = set()
        self.profiles = Index()
        self.sessions = Index()
        self.seen: OrderedDict[UUID, float] = OrderedDict()
        self.work_generation = 0

    @contextmanager
    def register(self, session_id, scope, accept_preparation):
        waiter = Waiter(session_id, scope, accept_preparation)
        self.waiters.add(waiter)
        self.sessions.add(session_id, waiter)
        for key in scope.profiles:
            self.profiles.add(key, waiter)
        try:
            yield waiter
        finally:
            if waiter.recheck:
                waiter.recheck.cancel()
            self.waiters.remove(waiter)
            self.sessions.remove(session_id, waiter)
            for key in waiter.scope.profiles:
                self.profiles.remove(key, waiter)

    def reindex(self, waiter, scope, generation):
        if scope == waiter.scope:
            return
        # A notice received during the query may have missed a newly eligible
        # route in the old index. Coalesce it with any already pending wakeup.
        if generation != self.work_generation and scope.free_slots and (
            not waiter.scope.free_slots or not scope.profiles <= waiter.scope.profiles
            or not scope.capabilities <= waiter.scope.capabilities
        ):
            waiter.signal.set()
        for key in waiter.scope.profiles - scope.profiles:
            self.profiles.remove(key, waiter)
        for key in scope.profiles - waiter.scope.profiles:
            self.profiles.add(key, waiter)
        waiter.scope = scope

    def notify(self, notice=None):
        if notice is None:
            for waiter in self.waiters:
                waiter.signal.set()
            return
        # Remember IDs only, for at most two full poll windows. Never extend on replay.
        now = monotonic()
        while self.seen and next(iter(self.seen.values())) <= now:
            self.seen.popitem(last=False)
        if notice.id in self.seen:
            return
        if len(self.seen) >= 4096:
            self.seen.popitem(last=False)
        self.seen[notice.id] = now + 60
        if isinstance(notice, SessionNotice):
            for waiter in self.sessions.lookup(notice.sessionId):
                waiter.signal.set()
            return
        self.work_generation += 1
        for waiter in self.candidates(notice):
            waiter.signal.set()

    def candidates(self, notice):
        routes = (self.sessions.lookup(notice.sessionId) if notice.sessionId else
                  self.profiles.lookup((notice.provider, notice.profileId)))
        return (waiter for waiter in routes if waiter.matches(notice))

    def receive(self, data):
        if data in (b"ready", "ready"):
            self.notify()
            return
        try:
            notice = NOTICES.validate_json(data)
        except ValidationError:
            return
        self.notify(notice)
