-- Which command sent the step's last tool call, so that a redelivery of it can be recognised.
-- Null for calls sent before this migration: a redelivery of those still calls again.
ALTER TABLE saga_step_instances
  ADD COLUMN IF NOT EXISTS call_sent_key VARCHAR(128) NULL;
