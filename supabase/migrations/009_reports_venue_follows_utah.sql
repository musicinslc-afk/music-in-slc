-- Problem reports on shows, followed venues, and verified Utah bands.
-- Run once in the Supabase SQL editor. Safe to run again.

begin;

-- ---------- problem reports ----------
-- No name or email is asked for. Anyone can send one; only admins can read or close them.
create table if not exists show_reports (
  id         uuid primary key default gen_random_uuid(),
  event_id   uuid not null references events(id) on delete cascade,
  kind       text not null check (kind in ('wrong_time', 'cancelled', 'sold_out')),
  note       text check (char_length(note) <= 300),
  status     text not null default 'open' check (status in ('open', 'done')),
  created_at timestamptz not null default now()
);
create index if not exists show_reports_open_idx on show_reports (created_at) where status = 'open';
create index if not exists show_reports_event_idx on show_reports (event_id, kind);

-- Limits how far one show can be flooded: 20 open reports of each kind
create or replace function limit_show_reports() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  if not exists (select 1 from events where id = new.event_id and status in ('published', 'cancelled')) then
    raise exception 'That show isn''t on the calendar.' using errcode = '23514';
  end if;
  if (select count(*) from show_reports
      where event_id = new.event_id and kind = new.kind and status = 'open') >= 20 then
    raise exception 'This has already been reported.' using errcode = '23514';
  end if;
  new.created_at := now();
  return new;
end $$;
drop trigger if exists show_reports_limit on show_reports;
create trigger show_reports_limit before insert on show_reports
for each row execute function limit_show_reports();

alter table show_reports enable row level security;
drop policy if exists show_reports_send on show_reports;
create policy show_reports_send on show_reports for insert with check (status = 'open');
drop policy if exists show_reports_admin_read on show_reports;
create policy show_reports_admin_read on show_reports for select using (is_admin());
drop policy if exists show_reports_admin_update on show_reports;
create policy show_reports_admin_update on show_reports for update using (is_admin()) with check (is_admin());
drop policy if exists show_reports_admin_delete on show_reports;
create policy show_reports_admin_delete on show_reports for delete using (is_admin());

revoke all on show_reports from anon, authenticated;
grant insert (event_id, kind, note) on show_reports to anon, authenticated;
grant select, update, delete on show_reports to authenticated;

-- ---------- followed venues ----------
-- Private to the person. Deleting an account removes them along with the profile.
create table if not exists venue_follows (
  user_id    uuid not null references profiles(user_id) on delete cascade,
  venue_slug text not null check (venue_slug ~ '^[a-z0-9-]{1,80}$'),
  created_at timestamptz not null default now(),
  primary key (user_id, venue_slug)
);
alter table venue_follows enable row level security;
drop policy if exists venue_follows_own on venue_follows;
create policy venue_follows_own on venue_follows for all
  using (user_id = auth.uid()) with check (user_id = auth.uid());

revoke all on venue_follows from anon, authenticated;
grant select, insert, delete on venue_follows to authenticated;

-- ---------- Utah bands ----------
-- Set only by an admin. The ingest jobs never write this column.
alter table artists add column if not exists utah boolean not null default false;

commit;

notify pgrst, 'reload schema';

-- Check: all four should be false
select has_table_privilege('anon', 'show_reports', 'select')  as anon_reads_reports,
       has_table_privilege('anon', 'venue_follows', 'select') as anon_reads_follows,
       has_table_privilege('anon', 'show_reports', 'update')  as anon_edits_reports,
       has_column_privilege('anon', 'show_reports', 'status', 'insert') as anon_sets_status;
