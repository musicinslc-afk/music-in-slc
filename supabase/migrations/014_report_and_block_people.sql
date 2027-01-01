-- Report and block people. Run once in the Supabase SQL editor. Safe to run again.
--
-- Block: each person stops seeing the other's name, plans and page while signed in, any friendship ends, and
--   neither can add the other until it is undone. The blocked person isn't told.
-- Report: goes to the admin page. Anyone can send one, signed in or not.
-- Hide: an admin can hide a person, which takes their name, plans and page away from everyone but themselves.

begin;

-- Helpers live outside "public" so the website's API can't call them to find out who blocked whom
create schema if not exists private;
revoke all on schema private from public;
grant usage on schema private to anon, authenticated, service_role;

-- ---------- blocks ----------
create table if not exists blocks (
  blocker    uuid not null references profiles(user_id) on delete cascade,
  blocked    uuid not null references profiles(user_id) on delete cascade,
  created_at timestamptz not null default now(),
  primary key (blocker, blocked),
  check (blocker <> blocked)
);
create index if not exists blocks_blocked_idx on blocks (blocked);
alter table blocks enable row level security;
-- Only the person who blocked can see it, so nobody can check whether they have been blocked
drop policy if exists blocks_own on blocks;
create policy blocks_own on blocks for all using (blocker = auth.uid()) with check (blocker = auth.uid());
revoke all on blocks from anon, authenticated;
grant select, delete on blocks to authenticated;
grant insert (blocker, blocked) on blocks to authenticated;

create or replace function private.end_friendship() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  delete from follows where (follower = new.blocker and followee = new.blocked)
                         or (follower = new.blocked and followee = new.blocker);
  return new;
end $$;
drop trigger if exists blocks_end_friendship on blocks;
create trigger blocks_end_friendship after insert on blocks
for each row execute function private.end_friendship();

-- ---------- people hidden by an admin ----------
create table if not exists hidden_people (
  user_id    uuid primary key references profiles(user_id) on delete cascade,
  created_at timestamptz not null default now()
);
alter table hidden_people enable row level security;
drop policy if exists hidden_people_read on hidden_people;
create policy hidden_people_read on hidden_people for select using (user_id = auth.uid() or is_admin());
drop policy if exists hidden_people_admin on hidden_people;
create policy hidden_people_admin on hidden_people for insert with check (is_admin());
drop policy if exists hidden_people_admin_delete on hidden_people;
create policy hidden_people_admin_delete on hidden_people for delete using (is_admin());
revoke all on hidden_people from anon, authenticated;
grant select, insert, delete on hidden_people to authenticated;

create or replace function private.cut_off(a uuid, b uuid) returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from hidden_people where user_id = a or user_id = b)
      or exists (select 1 from blocks where (blocker = a and blocked = b) or (blocker = b and blocked = a));
$$;
revoke all on function private.cut_off(uuid, uuid) from public;
grant execute on function private.cut_off(uuid, uuid) to anon, authenticated, service_role;

-- ---------- who sees whom ----------
create or replace function can_see_plans(owner uuid) returns boolean
language sql stable security definer set search_path = public as $$
  select owner = auth.uid() or (not private.cut_off(owner, auth.uid()) and exists (
    select 1 from profiles p
    where p.user_id = owner
      and (p.visibility = 'public'
           or (p.visibility = 'friends' and auth.uid() is not null and are_friends(owner, auth.uid())))
  ));
$$;

drop policy if exists profiles_read on profiles;
create policy profiles_read on profiles for select using (
  user_id = auth.uid() or is_admin()
  or ((visibility = 'public' or is_connected(user_id)) and not private.cut_off(user_id, auth.uid()))
);

drop policy if exists follows_insert on follows;
create policy follows_insert on follows for insert
  with check (follower = auth.uid() and not private.cut_off(follower, followee));

-- A page link still opens for the person who did the blocking, so they can undo it there
create or replace function profile_by_handle(h text)
returns table (user_id uuid, handle text, display_name text, visibility text)
language sql stable security definer set search_path = public as $$
  select p.user_id, p.handle, p.display_name, p.visibility from profiles p
  where p.handle = lower(h)
    and (p.user_id = auth.uid() or (
      not exists (select 1 from hidden_people x where x.user_id = p.user_id)
      and not exists (select 1 from blocks b where b.blocker = p.user_id and b.blocked = auth.uid())));
$$;

-- The names of the people you've blocked, for the list under Settings
create or replace function my_blocks()
returns table (user_id uuid, handle text, display_name text)
language sql stable security definer set search_path = public as $$
  select p.user_id, p.handle, p.display_name from blocks b join profiles p on p.user_id = b.blocked
  where b.blocker = auth.uid() order by p.display_name;
$$;
revoke execute on function my_blocks() from public, anon;
grant execute on function my_blocks() to authenticated;

-- ---------- reports about people ----------
create table if not exists person_reports (
  id         uuid primary key default gen_random_uuid(),
  reported   uuid not null references profiles(user_id) on delete cascade,
  reporter   uuid references profiles(user_id) on delete set null,  -- empty when sent signed out
  reason     text not null check (reason in ('name', 'harassment', 'impersonation', 'spam', 'child_safety', 'other')),
  note       text check (char_length(note) <= 500),
  handle     text not null,        -- as it was when reported, in case it is changed
  display_name text not null,
  status     text not null default 'open' check (status in ('open', 'done')),
  created_at timestamptz not null default now()
);
create index if not exists person_reports_open_idx on person_reports (created_at) where status = 'open';
create index if not exists person_reports_reported_idx on person_reports (reported);
alter table person_reports enable row level security;
drop policy if exists person_reports_admin on person_reports;
create policy person_reports_admin on person_reports for select using (is_admin());
drop policy if exists person_reports_admin_update on person_reports;
create policy person_reports_admin_update on person_reports for update using (is_admin()) with check (is_admin());
revoke all on person_reports from anon, authenticated;
grant select on person_reports to authenticated;
grant update (status) on person_reports to authenticated;

-- The only way to send one. Signed in: one open report per person. Signed out: ten open per person, so a flood
-- can't crowd out the rest.
create or replace function report_person(p_handle text, p_reason text, p_note text default null) returns void
language plpgsql security definer set search_path = public as $$
declare
  who profiles%rowtype;
  me  uuid := auth.uid();
  sender uuid;
begin
  select * into who from profiles where handle = lower(p_handle);
  if who.user_id is null then
    raise exception 'That person isn''t on Music in SLC any more.' using errcode = 'P0002';
  end if;
  if who.user_id = me then
    raise exception 'That''s you.' using errcode = '23514';
  end if;
  select user_id into sender from profiles where user_id = me;
  perform pg_advisory_xact_lock(hashtext('report_person'), hashtext(who.user_id::text));
  if sender is not null then
    if exists (select 1 from person_reports where reported = who.user_id and reporter = sender and status = 'open') then
      return;   -- already waiting for review
    end if;
  elsif (select count(*) from person_reports where reported = who.user_id and reporter is null and status = 'open') >= 10 then
    return;
  end if;
  insert into person_reports (reported, reporter, reason, note, handle, display_name)
  values (who.user_id, sender, p_reason, nullif(left(btrim(p_note), 500), ''), who.handle, who.display_name);
end $$;
revoke execute on function report_person(text, text, text) from public;
grant execute on function report_person(text, text, text) to anon, authenticated;

grant select, insert, update, delete on blocks, hidden_people, person_reports to service_role;

commit;

notify pgrst, 'reload schema';
