ALTER TABLE desktop_session ADD COLUMN client_id uuid;

-- Installed workers already recorded their machine identity. Older standalone
-- sessions have no attributable owner and restart with a fresh session UUID.
UPDATE desktop_session SET client_id = (report->'installation'->>'machineId')::uuid
WHERE report->'installation'->>'machineId' IS NOT NULL;
