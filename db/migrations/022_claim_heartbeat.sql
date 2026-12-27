-- Workers renew their claim while a step runs; a claim is stale when renewals stop.
ALTER TABLE processed_commands
  ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
