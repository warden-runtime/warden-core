-- Saga start idempotency lookup: one query by (namespace, start_idempotency_key) finds a key's
-- existing instance for the same definition *and* detects reuse by another definition
-- (409 START_IDEMPOTENCY_CONFLICT). The (namespace, definition_id, start_idempotency_key)
-- unique index cannot serve the cross-definition check without scanning every keyed instance
-- of the namespace (O(instances) on every new keyed start / child spawn).
-- Plain CREATE INDEX (migrations run in a transaction): it blocks writes to saga_instances
-- while it builds — on very large tables, pre-create it CONCURRENTLY before migrating.
CREATE INDEX IF NOT EXISTS idx_saga_instances_namespace_start_idempotency_key
  ON saga_instances (namespace, start_idempotency_key)
  WHERE start_idempotency_key IS NOT NULL;
