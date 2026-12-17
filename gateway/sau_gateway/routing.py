"""In-process hints only. PostgreSQL decides which work can be claimed."""
import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import count
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from pydantic import TypeAdapter, ValidationError

from .handoff import Handoffs
from .models import Action, CheckTarget, Identifier, Provider, WireModel


class TaskNotice(CheckTarget):
    id: UUID
    kind: Literal["task", "preparation"]
    action: Action
    sessionId: UUID | None = None
    holderId: UUID | None = None

    def fulfilled_by(self, record):
        task = record["task"]
        return (self.provider == task["provider"] and self.profileId == task["profileId"]
                and self.platform == task["platform"] and self.action == task["action"]
                and (self.kind == "preparation") == (record.get("operation") == "prepare"))

    @classmethod
    def for_task(cls, task, *, kind="task", session_id=None, holder=None):
        # Explicit allowlist, independent of the task payload and future fields.
        return cls(id=uuid4(), kind=kind, provider=task.provider, profileId=task.profileId,
                   platform=task.platform, action=task.action, sessionId=session_id, holderId=holder)


class SessionNotice(WireModel):
    id: UUID
    kind: Literal["session"]
    sessionId: UUID


class ProfileNotice(WireModel):
    id: UUID
    kind: Literal["profile"]
    provider: Provider
    profileId: Identifier

    def fulfilled_by(self, record):
        task = record["task"]
        return (self.provider == task["provider"] and self.profileId == task["profileId"]
                and record.get("operation") != "prepare")


NOTICE = TypeAdapter(TaskNotice | SessionNotice | ProfileNotice)


@dataclass(frozen=True, slots=True)
class Scope:
    profiles: frozenset[tuple[str, str]]
    capabilities: frozenset[tuple[str, str]]
    free_slots: int
    prepared_starts: bool

    @classmethod
    def from_report(cls, report):
        return cls(
            frozenset((p["provider"], w["profileId"]) for p in report["providers"]
                      if p["available"] and report["mode"] == "worker" for w in p["profiles"]),
            frozenset((c["platform"], c["action"]) for c in report["capabilities"]),
            report["freeSlots"], report.get("preparedStarts", False),
        )


@dataclass(eq=False, slots=True)
class Waiter:
    session_id: UUID
    scope: Scope
    accept_preparation: bool
    order: int
    pending: set[UUID] = field(default_factory=set)
    check: int = 0
    signal: asyncio.Event = field(default_factory=asyncio.Event)

    def consume(self):
        # Always consume before the DB call. New work may arrive during the query.
        notified = self.signal.is_set()
        self.signal.clear()
        self.check += 1
        return notified

    def runnable(self):
        return {pair for pair in self.scope.capabilities if pair[1] == "check" or self.scope.prepared_starts}

    def matches(self, notice: TaskNotice | ProfileNotice):
        if not self.scope.free_slots or (notice.kind == "preparation" and not self.accept_preparation):
            return False
        if isinstance(notice, ProfileNotice):
            return bool(self.runnable())
        if notice.sessionId:
            return self.session_id == notice.sessionId
        return ((notice.action == "check" or self.scope.prepared_starts)
                and (notice.platform, notice.action) in self.scope.capabilities)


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
        self.arrivals = count()
        self.handoffs = Handoffs(self.candidates)
        self.waiters: set[Waiter] = set()
        self.profiles = Index()
        self.sessions = Index()
        self.seen: OrderedDict[UUID, float] = OrderedDict()

    @contextmanager
    def register(self, session_id, scope, accept_preparation):
        waiter = Waiter(session_id, scope, accept_preparation, next(self.arrivals))
        self.waiters.add(waiter)
        self.sessions.add(session_id, waiter)
        for key in scope.profiles:
            self.profiles.add(key, waiter)
        try:
            yield waiter
        finally:
            self.waiters.remove(waiter)
            self.sessions.remove(session_id, waiter)
            for key in waiter.scope.profiles:
                self.profiles.remove(key, waiter)
            self.handoffs.outcome(waiter, None, leaving=True)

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
        else:
            self.handoffs.start(notice)

    def candidates(self, notice):
        if isinstance(notice, TaskNotice) and notice.sessionId:
            routes = self.sessions.lookup(notice.sessionId)
        else:
            routes = self.profiles.lookup((notice.provider, notice.profileId))
        return (waiter for waiter in routes if waiter.matches(notice))

    def receive(self, data):
        if data in (b"ready", "ready"):
            self.notify()
            return
        try:
            notice = NOTICE.validate_json(data)
        except ValidationError:
            return
        self.notify(notice)
