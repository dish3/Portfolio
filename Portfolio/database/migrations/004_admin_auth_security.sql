-- ==============================================================================
-- NOVA AI Portfolio OS — Admin Session Revocation & Distributed Rate Limiting
-- Phase C2-E.5-D:
--   1. admin_revoked_sessions: persistent server-validated jti revocation list
--      enforced across all application instances and restarts.
--   2. admin_auth_rate_limits: distributed fixed-window + lockout rate limiter
--      keyed by SHA-256 bucket digests for admin login brute-force protection.
-- ==============================================================================

create table if not exists admin_revoked_sessions (
  jti uuid primary key,
  subject text not null,
  reason text not null default 'logout',
  revoked_at timestamptz not null default now(),
  expires_at timestamptz not null,
  constraint chk_admin_revoked_sessions_subject_nonempty check (length(btrim(subject)) > 0),
  constraint chk_admin_revoked_sessions_reason_nonempty check (length(btrim(reason)) > 0)
);

create index if not exists idx_admin_revoked_sessions_expires_at
  on admin_revoked_sessions (expires_at);

create table if not exists admin_auth_rate_limits (
  bucket_key text primary key,
  attempt_count integer not null default 0,
  window_started_at timestamptz not null default now(),
  locked_until timestamptz,
  updated_at timestamptz not null default now(),
  constraint chk_admin_auth_rate_limits_bucket_hex check (bucket_key ~ '^[0-9a-f]{64}$'),
  constraint chk_admin_auth_rate_limits_attempt_count check (attempt_count >= 0)
);

create index if not exists idx_admin_auth_rate_limits_locked_until
  on admin_auth_rate_limits (locked_until);
