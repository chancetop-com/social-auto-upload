"""One demand-driven rollout summary per Gateway. Never an admission decision."""
import asyncio
import logging
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError


log = logging.getLogger(__name__)
SUMMARY_SECONDS = 10


class ReleaseHints:
    def __init__(self, rollout, registry):
        self.rollout = rollout
        self.registry = registry
        self.lock = asyncio.Lock()
        self.state = None
        self.sequence = -1
        self.refresh_at = 0
        self.backoff = 1

    async def attach(self, reply, machine_id, session_id):
        state = await self.read()
        if (state and state.batch_id and state.machine_id == machine_id
                and state.session_id == session_id):
            reply.update(upgradePending=True, batchId=state.batch_id)

    def _fresh(self):
        return self.sequence >= self.registry.upgrade_sequence and monotonic() < self.refresh_at

    def _load(self):
        state = self.rollout.summary()
        if state.pending or (state.batch_id and state.deadline <= state.now):
            # The committing process may have exited before dispatch. Recovery
            # arbitrates under the database lock and owns any further retries.
            self.rollout.recover()
            state = self.rollout.summary()
        self.rollout.watch(state)
        return state

    async def read(self):
        if self._fresh():
            return self.state
        async with self.lock:
            if self._fresh():
                return self.state
            # Bound the delay to this request during a burst of registrations.
            for attempt in range(3):
                sequence = self.registry.upgrade_sequence
                started = monotonic()
                try:
                    state = await asyncio.to_thread(self._load)
                except SQLAlchemyError:
                    if self.registry.upgrade_sequence > sequence and attempt < 2:
                        continue
                    # Unknown is distinct from a successfully read empty schedule.
                    self.sequence = sequence
                    self.state = None
                    self.refresh_at = monotonic() + self.backoff
                    self.backoff = min(self.backoff * 2, 30)
                    log.warning("Release summary unavailable, backing off", exc_info=True)
                    return None
                if self.registry.upgrade_sequence > max(sequence, state.sequence):
                    # A newer commit arrived during the read. Keep coalescing
                    # callers until we can answer from a post-commit snapshot.
                    continue
                if (state.sequence > self.registry.upgrade_sequence and self.rollout.notify
                        and state.batch_id and state.deadline > state.now):
                    # A peer can still be holding this session's poll. Relay a
                    # missed commit once, never on a normal TTL refresh.
                    self.rollout.notify(state.machine_id, state.session_id, state.batch_id, state.sequence)
                self.sequence = max(sequence, state.sequence)
                self.backoff = 1
                self.state = state
                self.refresh_at = started + SUMMARY_SECONDS
                if state.batch_id:
                    deadline = started + (state.deadline - state.now).total_seconds()
                    if deadline <= monotonic():
                        self.state = None
                    else:
                        self.refresh_at = min(self.refresh_at, deadline)
                return self.state
            return None
