-- Pin catalog undo commit steps on forward rows (compensation.use / compensation.version).
ALTER TABLE saga_step_instances
  ADD COLUMN IF NOT EXISTS compensation_definition_name VARCHAR(128) NULL;

ALTER TABLE saga_step_instances
  ADD COLUMN IF NOT EXISTS compensation_definition_version VARCHAR(50) NULL;
