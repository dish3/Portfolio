-- ==============================================================================
-- NOVA AI Portfolio OS — Pending Changes Deduplication & Concurrency Hardening
-- Phase C2-C / C2-D:
--   1. Adds nullable proposal_key and source_version columns to pending_changes.
--   2. Backfills proposal_key ONLY for rows whose diff->>'github_repo_url'
--      unambiguously identifies a github.com/owner/repo target (and for open rows,
--      only when it does not collide with another open row).
--      Never invents source_version or guesses ambiguous identities.
--   3. Creates partial unique index uq_pending_changes_open_proposal_key so at most
--      one open (decision IS NULL) proposal exists per (entity_type, proposal_key),
--      while allowing future updates once earlier proposals are reviewed.
-- ==============================================================================

alter table pending_changes
  add column if not exists proposal_key text,
  add column if not exists source_version text;

with parsed_candidates as (
  select
    id,
    decision,
    created_at,
    'github:' || regexp_replace(
      lower(
        (regexp_match(
          trim(diff->>'github_repo_url'),
          '^https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/?$'
        ))[1]
      ),
      '\.git$',
      ''
    ) as candidate_key
  from pending_changes
  where entity_type = 'project'
    and proposal_key is null
    and jsonb_typeof(diff::jsonb) = 'object'
    and diff->>'github_repo_url' is not null
),
ranked_open as (
  select
    id,
    candidate_key,
    count(*) over (partition by candidate_key) as open_count
  from parsed_candidates
  where candidate_key is not null
    and decision is null
)
update pending_changes as pc
set proposal_key = c.candidate_key
from parsed_candidates as c
left join ranked_open as ro on ro.id = c.id
where pc.id = c.id
  and c.candidate_key is not null
  and (
    pc.decision is not null
    or (ro.open_count = 1 and not exists (
      select 1
      from pending_changes as existing_open
      where existing_open.entity_type = 'project'
        and existing_open.decision is null
        and existing_open.proposal_key = c.candidate_key
    ))
  );

create unique index if not exists uq_pending_changes_open_proposal_key
  on pending_changes (entity_type, proposal_key)
  where decision is null and proposal_key is not null;

create index if not exists idx_pending_changes_proposal_lookup
  on pending_changes (entity_type, proposal_key, decision, source_version);
