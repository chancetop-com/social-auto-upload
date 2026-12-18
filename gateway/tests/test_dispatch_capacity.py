"""Signed, loopback Worker coverage for occupied-slot accounting across migrations."""
import asyncio

import psycopg
from psycopg.types.json import Jsonb
import pytest

from sau_gateway.database import downgrade, migrate

from dispatch_fixture import dispatch_lab
from test_publish_api import postiz, video


@pytest.mark.asyncio
async def test_capacity_survives_upgrade_with_legacy_and_live_commands(gateway_env, postiz, tmp_path, monkeypatch):
    tasks = {name: dict(video(name), profileId=name) for name in ("done", "active", "legacy", "next", "last")}

    def snapshot(api):
        return {name: api.get("/internal/occurrences/" + name).raise_for_status().json()
                for name in tasks if name != "legacy"}

    # Use real claims, grant clocks and receipts to seed the historical schema.
    # Neither V3 listener may serve requests against the old revision.
    async with dispatch_lab(monkeypatch, tmp_path) as original:
        api = original.api.internal
        worker = original.worker("done,active,legacy,next,last", capacity=2)
        await worker.report()
        for name in ("done", "active", "next", "last"):
            api.post("/internal/occurrences", json=tasks[name]).raise_for_status()
        postiz[1]["task"] = tasks["done"]
        done = await worker.finish(await worker.claim(0))
        assert done["state"] == "succeeded" and done["receipt"]["cliInvoked"]
        active = await worker.claim(0)
        before = snapshot(api)

    downgrade(gateway_env, "0003_desktop_session_reported_at")
    # The old lease format has a deadline on the occurrence and no grant row.
    with psycopg.connect(gateway_env) as db:
        db.execute("""
            INSERT INTO occurrence (workflow_id, task, session_id, state, claimed_at,
                                    lease_expires_at, result_deadline)
            VALUES ('legacy', %s, %s, 'started', now(), now() + interval '5 min', now() + interval '10 min')
        """, (Jsonb(tasks["legacy"]), worker.session_id))
    migrate(gateway_env)

    async with dispatch_lab(monkeypatch, tmp_path) as restored:
        api = restored.api.internal
        worker.settings.gateway = str(restored.api.public.base_url)
        worker.client = restored.client
        assert snapshot(api) == before
        legacy = api.get("/internal/occurrences/legacy").raise_for_status().json()
        assert legacy["sessionId"] == worker.session_id and legacy["state"] == "started"
        await worker.report_session()  # A stale full-capacity snapshot cannot erase actual occupancy.
        assert await worker.claim(0) is None

        postiz[1]["task"] = tasks["active"]
        assert (await worker.finish(active))["state"] == "succeeded"
        # Two requests racing for the one genuinely free slot.
        race = await asyncio.gather(worker.claim(0), worker.claim(0))
        assert [r["workflowId"] for r in race if r] == ["next"]
        following = next(r for r in race if r)
        assert await worker.claim(0) is None
        with psycopg.connect(gateway_env) as db:
            db.execute("UPDATE profile_lease SET expires_at=now() WHERE grant_id=%s",
                       (following["leaseGrantId"],))
        assert (await worker.claim(0))["workflowId"] == "last"
        assert snapshot(api)["next"]["sessionId"] == worker.session_id
