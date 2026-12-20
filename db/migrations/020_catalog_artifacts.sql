-- Intern prompt/skill/policy/schema documents at step deploy; pin instance rows.
CREATE TABLE IF NOT EXISTS catalog_artifacts (
  id UUID PRIMARY KEY,
  namespace VARCHAR(50) NOT NULL,
  kind VARCHAR(32) NOT NULL,
  content_hash VARCHAR(64) NOT NULL,
  ref VARCHAR(512) NOT NULL,
  body JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS catalog_artifacts_namespace_kind_hash_uniq
  ON catalog_artifacts (namespace, kind, content_hash);

CREATE INDEX IF NOT EXISTS catalog_artifacts_namespace_idx
  ON catalog_artifacts (namespace);

ALTER TABLE saga_step_instances
  ADD COLUMN IF NOT EXISTS prompt_artifact_id UUID NULL;

ALTER TABLE saga_step_instances
  ADD COLUMN IF NOT EXISTS skills_artifact_ids JSONB NULL;

ALTER TABLE saga_step_instances
  ADD COLUMN IF NOT EXISTS policy_artifact_id UUID NULL;

ALTER TABLE saga_step_instances
  ADD COLUMN IF NOT EXISTS output_schema_artifact_id UUID NULL;

ALTER TABLE saga_step_instances
  ADD COLUMN IF NOT EXISTS output_schema_ref VARCHAR(512) NULL;

ALTER TABLE saga_step_instances DROP COLUMN IF EXISTS prompt_definition;
ALTER TABLE saga_step_instances DROP COLUMN IF EXISTS skills_definition;
ALTER TABLE saga_step_instances DROP COLUMN IF EXISTS policy_definition;
ALTER TABLE saga_step_instances DROP COLUMN IF EXISTS output_schema;
