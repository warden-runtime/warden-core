-- Why a step failed gets its own column, and so does the record that a tool call was sent.
ALTER TABLE saga_step_instances
  ADD COLUMN IF NOT EXISTS error_code VARCHAR(64) NULL,
  ADD COLUMN IF NOT EXISTS call_sent_at TIMESTAMPTZ NULL;

-- A timeout is a reason, not a place in the lifecycle.
UPDATE saga_step_instances
SET status = 'FAILED', error_code = 'STEP_TIMEOUT'
WHERE status = 'TIMED_OUT';

UPDATE saga_step_instances
SET error_code = LEFT(UPPER(error_details ->> 'code'), 64)
WHERE error_code IS NULL
  AND jsonb_typeof(error_details) = 'object'
  AND error_details ->> 'code' <> '';

UPDATE saga_step_instances
SET error_code = 'STEP_FAILED'
WHERE error_code IS NULL AND status = 'FAILED';

UPDATE saga_step_instances
SET error_details = error_details - 'code'
WHERE jsonb_typeof(error_details) = 'object' AND error_details ? 'code';

-- Older steps did not record their calls. Assume that one was sent unless it cannot have been:
-- a commit in review has not called its tool yet, and the engine runs spawns and joins itself.
UPDATE saga_step_instances
SET call_sent_at = COALESCE(end_time, started_at, NOW())
WHERE call_sent_at IS NULL
  AND step_kind IN ('reason', 'commit')
  AND status NOT IN ('PENDING', 'SKIPPED')
  AND NOT (step_kind = 'commit' AND status = 'AWAITING_HUMAN');
