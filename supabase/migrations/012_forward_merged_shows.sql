-- When two listings for one show are merged, the removed one's page forwards to the one that was kept.
-- Run once in the Supabase SQL editor. Safe to run again.

begin;

create table if not exists event_redirects (
  old_id     uuid primary key,               -- the removed listing; its row no longer exists
  new_id     uuid not null references events(id) on delete cascade,
  created_at timestamptz not null default now(),
  check (old_id <> new_id)
);
create index if not exists event_redirects_new_idx on event_redirects (new_id);

-- Only ids, no show details. The publish job reads it with the public key; only the ingest jobs write it.
alter table event_redirects enable row level security;
drop policy if exists event_redirects_read on event_redirects;
create policy event_redirects_read on event_redirects for select using (true);
revoke all on event_redirects from anon, authenticated;
grant select on event_redirects to anon, authenticated;
grant all on event_redirects to service_role;

commit;

notify pgrst, 'reload schema';

-- Check: should be true, false
select has_table_privilege('anon', 'event_redirects', 'select') as anon_reads,
       has_table_privilege('anon', 'event_redirects', 'insert') as anon_writes;
