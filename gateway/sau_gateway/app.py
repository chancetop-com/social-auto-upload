import asyncio
from contextlib import asynccontextmanager
import os
from uuid import UUID, uuid4

import httpx

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from .authentication import SignedRoute, session_signed_route, signing_key

from . import leases, releases
from .preparation import enqueue_preparation, take_preparation
from .wakeups import Wakeups
from .database import Conflict, DeviceMismatch, DeviceRevoked, InvalidSessionToken, Missing, Store
from .models import PreparedStart, CheckTarget, CheckTask, Claim, CreateAuthSession, LeaseCommand, LeaseRelease, Preparation, PublishTask, Result, RevokeOccurrence, Session


def create_apps(stopping: asyncio.Event):
    store = Store(os.environ["GATEWAY_DATABASE_URL"])
    wakeups = Wakeups()
    options = dict(title="publish-task-gateway-web-api", docs_url=None, redoc_url=None, openapi_url=None,
                   redirect_slashes=False)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            async with wakeups.lifespan(app):
                yield
        finally:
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

    @public.exception_handler(InvalidSessionToken)
    async def invalid_session_token(request, exc):
        return JSONResponse(
            {"error_code": "INVALID_SESSION_TOKEN", "error_message": "Invalid session token", "status_code": 401},
            status_code=401,
        )

    @public.exception_handler(DeviceMismatch)
    async def device_mismatch(request, exc):
        return JSONResponse(
            {"error_code": "DEVICE_ID_NOT_MATCH", "error_message": "Device ID does not match session token", "status_code": 400},
            status_code=400,
        )

    @public.exception_handler(DeviceRevoked)
    async def device_revoked(request, exc):
        return JSONResponse(
            {"error_code": "DEVICE_REVOKED", "error_message": "Device is revoked", "status_code": 401},
            status_code=401,
        )

    @public.get("/health-check")
    @internal.get("/health-check")
    def ready():
        if stopping.is_set():
            raise HTTPException(503, "Gateway is draining")
        signing_key()
        store.ready()
        return {"status": "ready"}

    @auth_router.post("/auth/session")
    def create_auth_session(body: CreateAuthSession):
        return store.create_auth_session(body.deviceId, token=body.token, version=body.version)

    @desktop.post("/session")
    def report(session: Session, request: Request):
        client_id = request.state.client_id
        if session.installation and session.installation.machineId != client_id:
            raise HTTPException(403, "Installation belongs to another client")
        return store.report(session, client_id)

    @internal.get("/internal/sessions/{session_id}")
    def get_session(session_id: UUID):
        return store.session(session_id)

    @desktop.post("/session/{session_id}/self-check")
    async def self_check(session_id: UUID, target: CheckTarget, request: Request):
        await asyncio.to_thread(store.require_owner, session_id, request.state.client_id)
        session = await asyncio.to_thread(store.session, session_id)
        if session["mode"] != "self-check":
            raise HTTPException(409, "Use a dedicated self-check session")
        task = CheckTask(**target.model_dump(), action="check", workflowId=f"check-{uuid4()}",
                    requiredCapability=f"{target.platform}.check", contractVersion=1, release=session["release"])
        record = await asyncio.to_thread(store.enqueue, task, target_session=session_id)
        await wakeups.publish()
        return record

    @internal.post("/internal/occurrences")
    async def enqueue(task: CheckTask | PublishTask):
        record = await asyncio.to_thread(store.enqueue, task)
        await wakeups.publish()
        return record

    @internal.post("/internal/occurrences/revoke")
    def revoke(body: RevokeOccurrence):
        return store.revoke(body)

    @internal.post("/internal/preparations")
    async def prepare(offer: Preparation):
        await asyncio.to_thread(enqueue_preparation, store, offer)
        await wakeups.publish()
        return {"accepted": True}

    @internal.get("/internal/occurrences/{workflow_id:path}")
    def lookup(workflow_id: str):
        return store.get(workflow_id)

    @desktop.post("/publish-task/claim")
    async def claim(body: Claim, request: Request):
        await asyncio.to_thread(store.require_owner, body.sessionId, request.state.client_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + body.waitSeconds
        # FastAPI has consumed the claim body. The next ASGI message signals disconnect.
        disconnect = asyncio.create_task(request.receive())
        stop = asyncio.create_task(stopping.wait())
        try:
            with wakeups.register() as event:
                while not stopping.is_set() and not disconnect.done():
                    event.clear()  # A notification during the query remains set when it returns.
                    task = await asyncio.to_thread(store.claim, body.sessionId)
                    if not task and body.acceptPreparation:
                        task = await asyncio.to_thread(take_preparation, store, body.sessionId)
                    remaining = deadline - loop.time()
                    if task or remaining <= 0:
                        return {"task": task}
                    notice = asyncio.create_task(event.wait())
                    try:
                        await asyncio.wait((notice, disconnect, stop), timeout=min(remaining, wakeups.recheck),
                                           return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        notice.cancel()
                        await asyncio.gather(notice, return_exceptions=True)
            return {"task": None}
        finally:
            disconnect.cancel()
            stop.cancel()
            await asyncio.gather(disconnect, stop, return_exceptions=True)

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
        await asyncio.to_thread(store.require_owner, body.sessionId, request.state.client_id)
        status = await asyncio.to_thread(complete_transaction, body)
        await wakeups.publish()
        return status

    def release_transaction(body):
        with store.connect() as db:
            if not leases.release(db, body):
                raise Conflict()
            return {"released": True}

    @desktop.post("/publish-task/profile-lease/release")
    async def release(body: LeaseRelease, request: Request):
        await asyncio.to_thread(store.require_owner, body.sessionId, request.state.client_id)
        status = await asyncio.to_thread(release_transaction, body)
        await wakeups.publish()
        return status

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
        await asyncio.to_thread(store.require_owner, result.sessionId, request.state.client_id)
        record = await asyncio.to_thread(store.finish, result)
        await wakeups.publish()
        return record

    public.include_router(auth_router)
    public.include_router(desktop)
    return public, internal
