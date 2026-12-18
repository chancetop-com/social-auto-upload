"""Kill a separate loopback Gateway exactly at a committed release boundary."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import multiprocessing
import os
import signal
import ssl
from types import SimpleNamespace

import httpx
import psycopg
from redis.asyncio import Redis

from gateway_fixture import live_gateway


def run_sender(tls, point, control):
    assert multiprocessing.parent_process() is not None
    route = ContextVar("route", default=None)

    def tag_request(app):
        async def handle(scope, receive, send):
            token = route.set(scope.get("path"))
            try:
                await app(scope, receive, send)
            finally:
                route.reset(token)
        return handle

    def terminate():
        control.send(point)
        os.kill(os.getpid(), signal.SIGKILL)

    commit = psycopg.Connection.commit

    def after_commit(db):
        commit(db)
        if route.get() == "/internal/releases" and point == "registered":
            if observer.execute("SELECT 1 FROM desktop_release").fetchone():
                terminate()
        if route.get() == "/internal/releases" and point == "assigned":
            # Read only to time the fault, before the producer can publish.
            if observer.execute("SELECT 1 FROM desktop_release_batch WHERE phase = 'assigned'").fetchone():
                terminate()
        if route.get() == "/session/release/progress" and point == "ready":
            if observer.execute("SELECT 1 FROM desktop_release_batch WHERE phase = 'ready'").fetchone():
                terminate()

    publish = Redis.publish

    async def after_publish(client, channel, data):
        result = await publish(client, channel, data)
        if point == "notified" and json.loads(data).get("batchId"):
            terminate()
        return result

    with closing(psycopg.connect(os.environ["GATEWAY_DATABASE_URL"], autocommit=True)) as observer:
        psycopg.Connection.commit = after_commit
        Redis.publish = after_publish
        with live_gateway(tls=tls, middleware=tag_request) as gateway:
            control.send((str(gateway.public.base_url), str(gateway.internal.base_url)))
            control.recv()


@contextmanager
def crash_gateway(tls, point):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    sender = ctx.Process(target=run_sender, args=(tls, point, child))
    sender.start()
    child.close()
    try:
        assert parent.poll(12)
        public, internal = parent.recv()
        with httpx.Client(base_url=internal, verify=ssl.create_default_context(cafile=tls[0]),
                          trust_env=False, timeout=10) as client:
            yield SimpleNamespace(public=SimpleNamespace(base_url=public), internal=client,
                                  process=sender, control=parent)
    finally:
        if sender.is_alive():
            sender.kill()
        sender.join(5)
        parent.close()
