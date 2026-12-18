"""An expiring cache hint, independent of the durable publish occurrence and profile lease."""
from sqlalchemy import bindparam, delete, func, text
from sqlalchemy.dialects.postgresql import JSONB

from . import leases
from .database import ClaimDecision
from .schema import MediaPreparation


def enqueue_preparation(store, offer):
    with store.connect() as db:
        db.execute(
            delete(MediaPreparation).where(MediaPreparation.expires_at <= func.clock_timestamp())
        )
        inserted = db.scalar(
            text(
                """
                INSERT INTO media_preparation(workflow_id, task, expires_at)
                SELECT :workflow_id, :task, :expires_at WHERE :expires_at > clock_timestamp()
                ON CONFLICT (workflow_id) DO NOTHING
                RETURNING workflow_id
                """
            ).bindparams(bindparam("task", type_=JSONB)),
            {
                "workflow_id": offer.task.workflowId,
                "task": offer.task.model_dump(mode="json", exclude_unset=True),
                "expires_at": offer.expiresAt,
            },
        )
        return inserted is not None, leases.holder(db, offer.task) if inserted is not None else None


def take_preparation(store, session_id):
    with store.connect() as db:
        row = db.execute(
            text(
                """
                SELECT p.workflow_id, p.task FROM media_preparation p JOIN desktop_session s
                ON s.session_id = :session_id
                WHERE p.offered_at IS NULL AND p.expires_at > clock_timestamp()
                  AND s.report->>'mode' = 'worker' AND (s.report->>'freeSlots')::integer > 0
                  AND (s.report->'capabilities') @> jsonb_build_array(jsonb_build_object(
                       'platform', p.task->'platform', 'action', p.task->'action'))
                  AND EXISTS (SELECT 1 FROM jsonb_array_elements(s.report->'providers') provider
                      WHERE provider->'available' = 'true'::jsonb AND provider->'provider' = p.task->'provider'
                      AND (provider->'profiles') @> jsonb_build_array(jsonb_build_object('profileId', p.task->'profileId')))
                  AND NOT EXISTS (SELECT 1 FROM occurrence o WHERE o.workflow_id = p.workflow_id)
                ORDER BY p.expires_at LIMIT 1 FOR UPDATE OF p SKIP LOCKED
                """
            ),
            {"session_id": session_id},
        ).mappings().first()
        if row is None:
            return ClaimDecision()
        # The formal query committed separately. Recheck both the release
        # fence and actual slots while holding the session lock.
        report = store._locked_report(db, session_id)
        if denied := store._admission_block(db, session_id, report):
            return denied
        if not store._can_run(report, row["task"]):
            return ClaimDecision()
        # The session lock and release check may have taken us past the
        # deadline. Fence the write and its timestamp at one DB instant.
        offered = db.scalar(text("""
            WITH decision AS MATERIALIZED (SELECT clock_timestamp() AS at)
            UPDATE media_preparation p SET offered_at = decision.at
            FROM decision WHERE p.workflow_id = :workflow AND p.offered_at IS NULL
              AND p.expires_at > decision.at
              AND NOT EXISTS (SELECT 1 FROM occurrence o WHERE o.workflow_id = p.workflow_id)
            RETURNING p.workflow_id
        """), {"workflow": row["workflow_id"]})
        if offered is None:
            return ClaimDecision()
        return ClaimDecision(task={"operation": "prepare", "workflowId": offered, "task": row["task"]})
