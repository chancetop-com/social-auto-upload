"""An expiring cache hint, independent of the durable publish occurrence and profile lease."""
from sqlalchemy import bindparam, delete, func, text, update
from sqlalchemy.dialects.postgresql import JSONB

from .releases import blocked_claim
from .schema import MediaPreparation


def enqueue_preparation(store, offer):
    with store.connect() as db:
        db.execute(
            delete(MediaPreparation).where(MediaPreparation.expires_at <= func.clock_timestamp())
        )
        db.execute(
            text(
                """
                INSERT INTO media_preparation(workflow_id, task, expires_at)
                SELECT :workflow_id, :task, :expires_at WHERE :expires_at > clock_timestamp()
                ON CONFLICT (workflow_id) DO NOTHING
                """
            ).bindparams(bindparam("task", type_=JSONB)),
            {
                "workflow_id": offer.task.workflowId,
                "task": offer.task.model_dump(mode="json", exclude_unset=True),
                "expires_at": offer.expiresAt,
            },
        )


def take_preparation(store, session_id):
    with store.connect() as db:
        row = db.execute(
            text(
                """
                SELECT p.workflow_id, p.task, s.report FROM media_preparation p JOIN desktop_session s
                ON s.session_id = :session_id
                WHERE p.offered_at IS NULL AND p.expires_at > clock_timestamp()
                  AND s.report->>'mode' = 'worker' AND (s.report->>'freeSlots')::integer > 0
                  AND s.report->'release' = p.task->'release' AND s.report->'cliRelease' = p.task->'release'
                  AND s.report->'contractVersion' = p.task->'contractVersion'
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
        if row is None or blocked_claim(db, row["report"]) or not store._can_run(db, session_id, row["task"]):
            return None
        db.execute(
            update(MediaPreparation)
            .where(MediaPreparation.workflow_id == row["workflow_id"])
            .values(offered_at=func.clock_timestamp())
        )
        return {"operation": "prepare", "workflowId": row["workflow_id"], "task": row["task"]}
