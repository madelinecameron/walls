-- Hermes collects queued requests and withdrawals; a row stays in the outbox until it confirms.
ALTER TABLE owner_requests ADD COLUMN confirmed_at timestamptz;
UPDATE owner_requests SET confirmed_at = created_at;
