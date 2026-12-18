import asyncio
from contextlib import asynccontextmanager
import logging
import os
from uuid import UUID, uuid4, uuid5

import httpx

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from .authentication import SignedRoute, session_signed_route, signing_key

from . import leases, releases
from .preparation import enqueue_preparation, take_preparation
from .release_hints import ReleaseHints
from .routing import ProfileNotice, Scope, SessionNotice, TaskNotice
from .wakeups import Wakeups
from .presence import WrongDevice
from .database import Conflict, Missing, Store
from .models import Heartbeat, PreparedStart, CheckTarget, CheckTask, Claim, CreateAuthSession, LeaseCommand, LeaseRelease, Preparation, PublishTask, Result, RevokeOccurrence, Session


claim_log = logging.getLogger("sau_gateway.claim")


def create_apps(stopping: asyncio.Event):
    wakeups = Wakeups(stopping)
    store = Store(os.environ["GATEWAY_DATABASE_URL"], watch_expiry=wakeups.shared)
    hints = ReleaseHints(store.rollout, wakeups.registry)
    options = dict(title="publish-task-gateway-web-api", docs_url=None, redoc_url=None, openapi_url=None,
                   redirect_slashes=False)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cleanup = asyncio.create_task(store.presence.cleanup()) if store.presence.redis is not None else None
        try:
            async with wakeups.lifespan(app, store):
                yield
        finally:
            if cleanup is not None:
                cleanup.cancel()
                await asyncio.gather(cleanup, return_exceptions=True)
            store.close()

    public = FastAPI(lifespan=lifespan, **options)
    internal = FastAPI(**options)
    auth_router = APIRouter(route_class=SignedRoute)
    desktop = APIRouter(route_class=session_signed_route(store))
    releases.register(desktop, internal, store)

    @public.exception_handler(Missing)
    @internal.exception_handler(Missing)
    async def missing(request, exc):
        return JSONResponse({"detail": "Unknown session or occurrence"}, status_code=404)

    @public.exception_handler(Conflict)
    @internal.exception_handler(Conflict)
    async def conflict(request, exc):
        return JSONResponse({"detail": "Session does not hold this claim"}, status_code=409)

    @public.exception_handler(OperationalError)
    @internal.exception_handler(OperationalError)
    @public.exception_handler(PoolTimeout)
    @internal.exception_handler(PoolTimeout)
    async def database_unavailable(request, exc):
        # A refused or severed socket usually has no SQLSTATE. Keep ordinary
        # statement errors visible, and never retry a transaction here.
        state = getattr(getattr(exc, "orig", None), "sqlstate", None)
        if state and not state.startswith("08") and state not in {"53300", "57P01", "57P02", "57P03"}:
            raise exc
        return JSONResponse({"detail": "Database unavailable"}, status_code=503, headers={"Retry-After": "1"})

    @public.get("/health-check")
    @internal.get("/health-check")
    def ready():
        if stopping.is_set():
            raise HTTPException(503, "Gateway is draining")
        signing_key()
        store.ready()
        return {"status": "ready"}

    @auth_router.post("/session", status_code=201)
    def create_auth_session(body: CreateAuthSession):
        session = store.create_auth_session(body.device_id, token=body.token, version=body.version)
        return {"token": session["token"]}

    @desktop.post("/session/report")
    async def report(session: Session, request: Request):
        client_id = request.state.client_id
        if session.installation and session.installation.machineId != client_id:
            raise HTTPException(403, "Installation belongs to another client")
        result, changed = await asyncio.to_thread(store.report, session, client_id)
        if changed:
            await wakeups.publish(SessionNotice(id=uuid4(), kind="session", sessionId=session.sessionId))
        if session.installation and session.mode == "worker":
            await hints.attach(result, client_id, session.sessionId)
        return result

    @desktop.post("/session/heartbeat")
    async def heartbeat(body: Heartbeat, request: Request):
        # A peer unable to publish a replacement fences the Redis generation
        # through the same demand-driven SQL summary. Observe it before renewal.
        await hints.read()
        try:
            reply = await asyncio.to_thread(store.heartbeat, body, request.state.client_id)
        except WrongDevice:
            raise HTTPException(403, "Session belongs to another device")
        if reply is None:
            raise HTTPException(409, "Full session report required")
        await hints.attach(reply, request.state.client_id, body.sessionId)
        return reply

    @internal.get("/internal/sessions/{session_id}")
    def get_session(session_id: UUID):
        return store.session(session_id)

    @internal.post("/internal/sessions/{session_id}/revoke")
    async def revoke_binding(session_id: UUID):
        if await asyncio.to_thread(store.revoke_binding, session_id):
            await wakeups.publish(SessionNotice(id=uuid4(), kind="session", sessionId=session_id))
        return {"revoked": True}

    @internal.get("/internal/browser-windows")
    def browser_windows():
        return store.browser_windows()

    @desktop.post("/session/{session_id}/self-check")
    async def self_check(session_id: UUID, target: CheckTarget, request: Request):
        session = await asyncio.to_thread(store.require_owner, session_id, request.state.client_id, with_report=True)
        if session["mode"] != "self-check":
            raise HTTPException(409, "Use a dedicated self-check session")
        # A dedicated check can lose its enqueue response and retry on another Gateway.
        check_id = uuid5(session_id, target.model_dump_json())
        task = CheckTask(**target.model_dump(), action="check", workflowId=f"check-{check_id}",
                         requiredCapability=f"{target.platform}.check")
        record, inserted, _ = await asyncio.to_thread(store.enqueue, task, target_session=session_id)
        if inserted:
            await wakeups.publish(TaskNotice.for_task(task, session_id=session_id))
        return record

    @internal.post("/internal/occurrences")
    async def enqueue(task: CheckTask | PublishTask):
        record, inserted, holder = await asyncio.to_thread(store.enqueue, task)
        if inserted:
            await wakeups.publish(TaskNotice.for_task(task, holder=holder))
        return record

    @internal.post("/internal/occurrences/revoke")
    def revoke(body: RevokeOccurrence):
        return store.revoke(body)

    @internal.post("/internal/preparations")
    async def prepare(offer: Preparation):
        inserted, holder = await asyncio.to_thread(enqueue_preparation, store, offer)
        if inserted:
            await wakeups.publish(TaskNotice.for_task(offer.task, kind="preparation", holder=holder))
        return {"accepted": True}

    @internal.get("/internal/occurrences/{workflow_id:path}")
    def lookup(workflow_id: str):
        return store.get(workflow_id)

    @desktop.post("/publish-task/claim")
    async def claim(body: Claim, request: Request, response: Response):
        if stopping.is_set():
            raise HTTPException(503, "Gateway is draining")
        scope = Scope.from_report(await asyncio.to_thread(
            store.require_owner, body.sessionId, request.state.client_id, with_report=True, contact=True))
        if scope.machine_id:
            # Recover a committed scheduling request. Only the locked claim
            # check below can decide whether this session may receive work.
            await hints.read()
        if stopping.is_set():
            raise HTTPException(503, "Gateway is draining")
        loop = asyncio.get_running_loop()
        entered = loop.time()
        deadline = entered + body.waitSeconds
        # FastAPI has consumed the claim body. The next ASGI message signals disconnect.
        disconnect = asyncio.create_task(request.receive())
        try:
            with wakeups.registry.register(body.sessionId, scope, body.acceptPreparation) as waiter:
                while not stopping.is_set() and not disconnect.done():
                    notified = waiter.consume()
                    generation = wakeups.registry.work_generation
                    before_check = loop.time()
                    decision = await asyncio.to_thread(store.claim, body.sessionId)
                    task = decision.task
                    if task:
                        # Credit only elapsed time before the winning check. The
                        # transaction and response delay still consume the lease.
                        response.headers["X-SAU-Claim-Wait-Ms"] = str(int((before_check - entered) * 1000))
                    if decision.expiry is not None:
                        wakeups.expiries.arm(decision.expiry)
                    if decision.scope is not None:
                        wakeups.registry.reindex(waiter, decision.scope, generation)
                    if decision.may_prepare and body.acceptPreparation and not stopping.is_set():
                        decision = await asyncio.to_thread(take_preparation, store, body.sessionId)
                        task = decision.task
                    wakeups.registry.outcome(waiter, task)
                    claim_log.debug("Claim check complete", extra={
                        "claim_session": body.sessionId, "waiter_id": id(request), "notified": notified,
                    })
                    if decision.batch_id:
                        return {"task": None, "upgradePending": True, "batchId": decision.batch_id}
                    # An assignment arriving during either query must get a
                    # locked recheck, even if the poll has just timed out.
                    if not task and waiter.upgrade:
                        continue
                    if task or waiter.scope.draining or not await wakeups.wait(
                        waiter, deadline, disconnect, slot_delay=decision.slot_delay
                    ):
                        return {"task": task}
            return {"task": None}
        finally:
            disconnect.cancel()
            await asyncio.gather(disconnect, return_exceptions=True)

    @desktop.post("/publish-task/profile-lease/renew")
    def renew(body: LeaseCommand, request: Request):
        store.require_owner(body.sessionId, request.state.client_id)
        with store.connect() as db:
            expiry = leases.renew(db, body, store.lease_policy)
            if expiry is None:
                raise Conflict()
            return {"expiresAt": expiry}

    def complete_transaction(body):
        with store.connect() as db:
            idle = leases.complete(db, body)
            if idle is None:
                raise Conflict()
            return {"idle": idle}

    @desktop.post("/publish-task/profile-lease/complete")
    async def complete(body: LeaseCommand, request: Request):
        owner = await asyncio.to_thread(store.require_owner, body.sessionId, request.state.client_id, returning_slot=True)
        status = await asyncio.to_thread(complete_transaction, body)
        if owner:
            await asyncio.to_thread(store.record_contact, body.sessionId, request.state.client_id, owner)
        await wakeups.publish(SessionNotice(id=uuid4(), kind="session", sessionId=body.sessionId))
        return status

    def release_transaction(body):
        with store.connect() as db:
            released = leases.release(db, body)
            if not released:
                raise Conflict()
            return ProfileNotice(id=uuid4(), kind="profile", provider=released.provider,
                                 profileId=released.profile_id)

    @desktop.post("/publish-task/profile-lease/release")
    async def release(body: LeaseRelease, request: Request):
        await asyncio.to_thread(store.require_owner, body.sessionId, request.state.client_id)
        notice = await asyncio.to_thread(release_transaction, body)
        await wakeups.publish(notice)
        return {"released": True}

    @desktop.post("/publish-task/start")
    def start(body: PreparedStart, request: Request):
        store.require_owner(body.sessionId, request.state.client_id)
        if stopping.is_set():
            raise HTTPException(503, "Gateway is draining")
        authorization = store.reserve_start(body)
        base = os.environ.get("POSTIZ_INTERNAL_URL", "").rstrip("/")
        if authorization is None:
            raise HTTPException(409, "Desktop no longer eligible")
        if not base:
            raise HTTPException(503, "Postiz authorization is unavailable")
        try:
            with httpx.Client(timeout=10, trust_env=False) as client:
                response = client.post(base + "/internal/browser-publishing/authorize-start",
                                       json={**authorization, "preparedMedia": [m.model_dump() for m in body.preparedMedia],
                                             "mediaFailed": body.mediaFailed})
            if response.status_code == 412:
                refresh = PublishTask.model_validate(response.json()["task"])
                if store.start(body, refresh, refresh=True) is None:
                    raise HTTPException(409, "Target or desktop changed during preparation")
                return {"prepare": refresh.model_dump(mode="json", exclude_unset=True)}
            if response.status_code in (403, 409):
                store.deny_start(body)
                raise HTTPException(response.status_code, "Postiz declined this occurrence")
            response.raise_for_status()
            latest = PublishTask.model_validate(response.json())
        except (httpx.HTTPError, ValueError):
            raise HTTPException(503, "Postiz authorization is uncertain")
        granted = store.start(body, latest)
        if granted is None:
            raise HTTPException(409, "Target or desktop changed before start")
        return {"task": granted}

    @desktop.post("/publish-task/result")
    async def finish(result: Result, request: Request):
        owner = await asyncio.to_thread(store.require_owner, result.sessionId, request.state.client_id, returning_slot=True)
        record, capacity = await asyncio.to_thread(store.finish, result)
        if capacity.session and owner:
            await asyncio.to_thread(store.record_contact, result.sessionId, request.state.client_id, owner)
            await wakeups.publish(SessionNotice(id=uuid4(), kind="session", sessionId=result.sessionId))
        if capacity.profile:
            task = record["task"]
            await wakeups.publish(ProfileNotice(id=uuid4(), kind="profile", provider=task["provider"],
                                                profileId=task["profileId"]))
        return record

    public.include_router(auth_router)
    public.include_router(desktop)
    return public, internal
