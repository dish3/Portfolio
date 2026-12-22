-- ==============================================================================
-- NOVA AI Portfolio OS — Persistent GitHub Webhook Replay Protection
-- Phase C2-E.5-B:
--   1. github_webhook_payloads: globally unique raw-body SHA-256 fingerprint
--      tracking, first-seen event_type binding, bounded processing lease, and
--      explicit delivery lifecycle state machine.
--   2. github_webhook_deliveries: unique X-GitHub-Delivery UUID mapping to a
--      tracked payload fingerprint (indefinite retention; no raw bodies/secrets).
-- ==============================================================================

create table if not exists github_webhook_payloads (
  payload_sha256 text primary key,
  event_type text not null,
  status text not null,
  attempt_count integer not null default 0,
  lease_token uuid,
  lease_expires_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  completed_at timestamptz,
  last_error_code text,
  constraint chk_github_webhook_payloads_sha256_hex check (payload_sha256 ~ '^[0-9a-f]{64}$'),
  constraint chk_github_webhook_payloads_event_type_nonempty check (length(btrim(event_type)) > 0),
  constraint chk_github_webhook_payloads_status check (status in ('processing', 'processed', 'ignored', 'failed')),
  constraint chk_github_webhook_payloads_attempt_count check (attempt_count >= 0),
  constraint chk_github_webhook_payloads_lease_consistency check ((status = 'processing' and lease_token is not null and lease_expires_at is not null) or (status in ('processed', 'ignored', 'failed') and lease_token is null and lease_expires_at is null))
);

create table if not exists github_webhook_deliveries (
  delivery_id uuid primary key,
  payload_sha256 text not null references github_webhook_payloads(payload_sha256) on delete cascade,
  received_at timestamptz not null default now()
);

create index if not exists idx_github_webhook_payloads_status_lease
  on github_webhook_payloads (status, lease_expires_at);

create index if not exists idx_github_webhook_payloads_active_lease_expires
  on github_webhook_payloads (lease_expires_at)
  where status = 'processing';

create index if not exists idx_github_webhook_deliveries_payload_sha256
  on github_webhook_deliveries (payload_sha256);

create index if not exists idx_github_webhook_deliveries_received_at
  on github_webhook_deliveries (received_at desc);
