-- SLC Live: concert calendar for Salt Lake County
-- Run this once in the Supabase SQL editor (Project > SQL Editor > New query).

create extension if not exists pgcrypto;

-- ---------------------------------------------------------------------------
-- Venues
-- ---------------------------------------------------------------------------
create table if not exists venues (
  id            uuid primary key default gen_random_uuid(),
  slug          text unique not null,
  name          text not null,
  address       text,
  city          text,
  lat           double precision,
  lng           double precision,
  website       text,
  age_policy    text,              -- 'all_ages', '21_plus', 'varies'
  default_genres text[] default '{}',
  aliases       text[] default '{}', -- other spellings seen in source data
  created_at    timestamptz default now()
);

-- ---------------------------------------------------------------------------
-- Events: one table for published shows, pending submissions and email finds
-- ---------------------------------------------------------------------------
create table if not exists events (
  id              uuid primary key default gen_random_uuid(),
  fingerprint     text unique not null,      -- venue + local date + headliner, for dedupe
  title           text not null,
  artists         text[] default '{}',       -- headliner first
  venue_id        uuid references venues(id) on delete set null,
  venue_name      text not null,
  city            text,
  starts_at       timestamptz not null,
  doors_at        timestamptz,
  price_min       numeric,
  price_max       numeric,
  is_free         boolean default false,
  age_restriction text,                      -- 'all_ages', '18_plus', '21_plus'
  genres          text[] default '{}',       -- normalized site genres (see web/genres.js)
  raw_genres      text[] default '{}',       -- whatever the source said
  description     text,
  ticket_url      text,
  image_url       text,
  image_kind      text check (image_kind in ('flyer','photo')),  -- flyers replace artist photos
  image_checked_at timestamptz,              -- when the flyer finder read the event page
  artist_url      text,                      -- headliner link offered by a submitter or email
  status          text not null default 'pending'
                  check (status in ('published','pending','rejected','cancelled')),
  source          text not null,             -- 'jsonld:kilby-court', 'ticketmaster', 'email', 'submission', ...
  source_url      text,
  sources         text[] default '{}',       -- every source that has reported this show
  submitter_name  text,
  submitter_email text,
  submitter_notes text,
  review_notes    text,
  last_seen_at    timestamptz default now(),
  created_at      timestamptz default now(),
  updated_at      timestamptz default now()
);

create index if not exists events_starts_at_idx on events (starts_at);
create index if not exists events_status_idx on events (status);
create index if not exists events_genres_idx on events using gin (genres);
create index if not exists events_artists_idx on events using gin (artists);

create or replace function touch_updated_at() returns trigger language plpgsql as $$
begin new.updated_at = now(); return new; end $$;

drop trigger if exists events_touch on events;
create trigger events_touch before update on events
for each row execute function touch_updated_at();

-- ---------------------------------------------------------------------------
-- Scraper health: one row per source per run, so broken scrapers are visible
-- ---------------------------------------------------------------------------
create table if not exists source_runs (
  id          bigserial primary key,
  source      text not null,
  ran_at      timestamptz default now(),
  ok          boolean not null,
  found       int default 0,
  inserted    int default 0,
  updated     int default 0,
  error       text,
  content_hash text               -- lets the AI page reader skip unchanged pages
);
create index if not exists source_runs_source_idx on source_runs (source, ran_at desc);

-- Emails already processed, so the inbox job never double-ingests
create table if not exists processed_emails (
  message_id  text primary key,
  subject     text,
  sender      text,
  shows_found int default 0,
  processed_at timestamptz default now()
);

-- ---------------------------------------------------------------------------
-- Admins: Supabase Auth users allowed to moderate
-- ---------------------------------------------------------------------------
create table if not exists admins (
  user_id uuid primary key references auth.users(id) on delete cascade,
  email   text
);

create or replace function is_admin() returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from admins where user_id = auth.uid());
$$;

-- ---------------------------------------------------------------------------
-- Row level security
-- The ingest jobs use the service-role key, which bypasses RLS.
-- The website uses the anon key, which is limited by these policies.
-- ---------------------------------------------------------------------------
alter table venues enable row level security;
alter table events enable row level security;
alter table source_runs enable row level security;
alter table processed_emails enable row level security;
alter table admins enable row level security;

drop policy if exists venues_read on venues;
create policy venues_read on venues for select using (true);
drop policy if exists venues_admin on venues;
create policy venues_admin on venues for all using (is_admin()) with check (is_admin());

-- Anyone can read published shows
drop policy if exists events_public_read on events;
create policy events_public_read on events for select
  using (status = 'published' or is_admin());

-- Anyone can submit a show, but only as a pending submission
drop policy if exists events_public_submit on events;
create policy events_public_submit on events for insert
  with check (
    status = 'pending'
    and source = 'submission'
    and char_length(title) between 2 and 200
    and starts_at > now() - interval '1 day'
    and starts_at < now() + interval '2 years'
    and image_url is null
    and (artist_url is null or (artist_url ~* '^https?://' and char_length(artist_url) <= 500))
  );

drop policy if exists events_admin_write on events;
create policy events_admin_write on events for update using (is_admin()) with check (is_admin());
drop policy if exists events_admin_delete on events;
create policy events_admin_delete on events for delete using (is_admin());

drop policy if exists source_runs_admin on source_runs;
create policy source_runs_admin on source_runs for select using (is_admin());

drop policy if exists admins_self on admins;
create policy admins_self on admins for select using (user_id = auth.uid());

-- Public submissions can't choose their own fingerprint collision target:
-- give them a random one so a spam insert can never overwrite a real show.
create or replace function submission_fingerprint() returns trigger language plpgsql as $$
begin
  if new.source = 'submission' then
    new.fingerprint := 'submission:' || gen_random_uuid()::text;
    new.sources := array['submission'];
  end if;
  return new;
end $$;

drop trigger if exists events_submission_fp on events;
create trigger events_submission_fp before insert on events
for each row execute function submission_fingerprint();

-- ---------------------------------------------------------------------------
-- Band links, one row per artist, matched to shows by a normalized name
-- (artist_key in ingest/slclive/links.py, artistKey in web/data.js)
-- ---------------------------------------------------------------------------
create table if not exists artists (
  key        text primary key,
  name       text not null,
  homepage   text,
  links      jsonb not null default '{}',   -- {"bandcamp": url, "instagram": url, ...}
  source     text,                         -- ticketmaster, musicbrainz, email, admin
  locked     boolean not null default false, -- set by an admin; the ingest jobs leave it alone
  checked_at timestamptz,                  -- last MusicBrainz lookup, found or not
  updated_at timestamptz default now()
);

drop trigger if exists artists_touch on artists;
create trigger artists_touch before update on artists
for each row execute function touch_updated_at();

alter table artists enable row level security;
drop policy if exists artists_read on artists;
create policy artists_read on artists for select using (true);
drop policy if exists artists_admin on artists;
create policy artists_admin on artists for all using (is_admin()) with check (is_admin());

-- Flyers attached to emails are stored here and served from a public address
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('flyers', 'flyers', true, 6291456, array['image/jpeg', 'image/png', 'image/gif', 'image/webp'])
on conflict (id) do update set public = true, file_size_limit = excluded.file_size_limit,
  allowed_mime_types = excluded.allowed_mime_types;

-- Health summary for the admin page
create or replace view source_health with (security_invoker = true) as
select distinct on (source)
  source, ran_at, ok, found, inserted, updated, error
from source_runs
order by source, ran_at desc;

-- After creating your own login (admin page > "Email me a login link"),
-- make yourself an admin by running:
--   insert into admins (user_id, email)
--   select id, email from auth.users where email = 'you@example.com';

-- ---------------------------------------------------------------------------
-- You: profiles, Maybe and Going, friends (same as migrations/003)
-- ---------------------------------------------------------------------------
create table if not exists profiles (
  user_id      uuid primary key references auth.users(id) on delete cascade,
  handle       text unique not null check (handle ~ '^[a-z0-9_]{3,24}$'),
  display_name text not null check (char_length(display_name) between 1 and 40),
  visibility   text not null default 'friends' check (visibility in ('private', 'friends', 'public')),
  created_at   timestamptz default now(),
  updated_at   timestamptz default now()
);
drop trigger if exists profiles_touch on profiles;
create trigger profiles_touch before update on profiles
for each row execute function touch_updated_at();

create table if not exists rsvps (
  user_id    uuid not null references profiles(user_id) on delete cascade,
  event_id   uuid not null references events(id) on delete cascade,
  status     text not null check (status in ('maybe', 'going')),
  updated_at timestamptz default now(),
  primary key (user_id, event_id)
);
create index if not exists rsvps_event_idx on rsvps (event_id);

-- A friendship is two follows, one each way: adding someone sends a request, adding back accepts it.
create table if not exists follows (
  follower   uuid not null references profiles(user_id) on delete cascade,
  followee   uuid not null references profiles(user_id) on delete cascade,
  created_at timestamptz default now(),
  primary key (follower, followee),
  check (follower <> followee)
);
create index if not exists follows_followee_idx on follows (followee);

create or replace function are_friends(a uuid, b uuid) returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from follows where follower = a and followee = b)
     and exists (select 1 from follows where follower = b and followee = a);
$$;

create or replace function can_see_plans(owner uuid) returns boolean
language sql stable security definer set search_path = public as $$
  select owner = auth.uid() or exists (
    select 1 from profiles p
    where p.user_id = owner
      and (p.visibility = 'public'
           or (p.visibility = 'friends' and auth.uid() is not null and are_friends(owner, auth.uid())))
  );
$$;

alter table profiles enable row level security;
alter table rsvps enable row level security;
alter table follows enable row level security;

-- Profiles: your own, public ones, and anyone you have added or who has added you
create or replace function is_connected(other uuid) returns boolean
language sql stable security definer set search_path = public as $$
  select auth.uid() is not null and exists (
    select 1 from follows f
    where (f.follower = auth.uid() and f.followee = other)
       or (f.followee = auth.uid() and f.follower = other)
  );
$$;
drop policy if exists profiles_read on profiles;
create policy profiles_read on profiles for select using (
  user_id = auth.uid() or visibility = 'public' or is_connected(user_id)
);
drop policy if exists profiles_own on profiles;
create policy profiles_own on profiles for insert with check (user_id = auth.uid());
drop policy if exists profiles_update on profiles;
create policy profiles_update on profiles for update using (user_id = auth.uid()) with check (user_id = auth.uid());
drop policy if exists profiles_delete on profiles;
create policy profiles_delete on profiles for delete using (user_id = auth.uid());

-- Plans: readable as the owner's visibility allows, written only by the owner
drop policy if exists rsvps_read on rsvps;
create policy rsvps_read on rsvps for select using (can_see_plans(user_id));
drop policy if exists rsvps_insert on rsvps;
create policy rsvps_insert on rsvps for insert with check (user_id = auth.uid());
drop policy if exists rsvps_update on rsvps;
create policy rsvps_update on rsvps for update using (user_id = auth.uid()) with check (user_id = auth.uid());
drop policy if exists rsvps_delete on rsvps;
create policy rsvps_delete on rsvps for delete using (user_id = auth.uid());

-- Follows: you see the ones you're part of, add your own, and can remove either direction
drop policy if exists follows_read on follows;
create policy follows_read on follows for select using (follower = auth.uid() or followee = auth.uid());
drop policy if exists follows_insert on follows;
create policy follows_insert on follows for insert with check (follower = auth.uid());
drop policy if exists follows_delete on follows;
create policy follows_delete on follows for delete using (follower = auth.uid() or followee = auth.uid());

-- Totals for every upcoming show, without names
create or replace function rsvp_counts(since timestamptz default now() - interval '6 hours')
returns table (event_id uuid, going int, maybe int)
language sql stable security definer set search_path = public as $$
  select r.event_id,
         (count(*) filter (where r.status = 'going'))::int,
         (count(*) filter (where r.status = 'maybe'))::int
  from rsvps r join events e on e.id = r.event_id
  where e.starts_at >= since and e.status in ('published', 'cancelled')
  group by r.event_id;
$$;

-- A shared profile link (?u=handle) needs the name even before you're friends
create or replace function profile_by_handle(h text)
returns table (user_id uuid, handle text, display_name text, visibility text)
language sql stable security definer set search_path = public as $$
  select p.user_id, p.handle, p.display_name, p.visibility from profiles p where p.handle = lower(h);
$$;

grant select, insert, update, delete on profiles, rsvps, follows to authenticated;
grant select on profiles, rsvps to anon;
grant execute on function rsvp_counts(timestamptz) to anon, authenticated;
grant execute on function profile_by_handle(text) to anon, authenticated;

-- ---------------------------------------------------------------------------
-- Submit page requests (same as migrations/005)
-- ---------------------------------------------------------------------------
create table if not exists requests (
  id             uuid primary key default gen_random_uuid(),
  kind           text not null check (kind in ('show_list', 'venue', 'special_event', 'question')),
  submitter_role text not null check (submitter_role in ('artist', 'venue', 'promoter', 'fan')),
  name           text not null check (char_length(name) between 1 and 100),
  email          text not null check (char_length(email) between 3 and 254),
  subject        text not null check (char_length(subject) between 1 and 200),
  message        text check (char_length(message) <= 8000),
  details        jsonb not null default '{}' check (octet_length(details::text) <= 20000),
  status         text not null default 'open' check (status in ('open', 'done')),
  created_at     timestamptz default now()
);
create index if not exists requests_status_idx on requests (status, created_at);

-- Anyone can send one; only admins can read, close or delete them
alter table requests enable row level security;
drop policy if exists requests_public_send on requests;
create policy requests_public_send on requests for insert with check (status = 'open');
drop policy if exists requests_admin_read on requests;
create policy requests_admin_read on requests for select using (is_admin());
drop policy if exists requests_admin_update on requests;
create policy requests_admin_update on requests for update using (is_admin()) with check (is_admin());
drop policy if exists requests_admin_delete on requests;
create policy requests_admin_delete on requests for delete using (is_admin());

grant insert on requests to anon, authenticated;
grant select, update, delete on requests to authenticated;

-- ---------------------------------------------------------------------------
-- Private submitter details (same as migrations/006)
-- ---------------------------------------------------------------------------
begin;

revoke select on events from public, anon, authenticated;
grant select (
  id, fingerprint, title, artists, venue_id, venue_name, city, starts_at, doors_at,
  price_min, price_max, is_free, age_restriction, genres, raw_genres, description,
  ticket_url, image_url, image_kind, image_checked_at, artist_url, status, source,
  source_url, sources, last_seen_at, created_at, updated_at
) on events to anon, authenticated;

create or replace function admin_review_queue() returns setof events
language sql stable security definer set search_path = public as $$
  select * from events where status = 'pending' and is_admin() order by starts_at limit 200;
$$;
revoke execute on function admin_review_queue() from public, anon;
grant execute on function admin_review_queue() to authenticated;

commit;

notify pgrst, 'reload schema';

-- ---------------------------------------------------------------------------
-- Self-service account deletion (same as migrations/007)
-- ---------------------------------------------------------------------------
create or replace function delete_my_account() returns void
language plpgsql security definer set search_path = public as $$
declare
  me uuid := auth.uid();
  my_email text;
begin
  if me is null then
    raise exception 'Sign in to delete your account.' using errcode = '42501';
  end if;
  if exists (select 1 from admins where user_id = me) then
    raise exception 'Admin accounts can''t be deleted here.' using errcode = '42501';
  end if;

  -- Match on email only once the address has been confirmed as theirs
  select lower(email) into my_email from auth.users where id = me and email_confirmed_at is not null;

  if coalesce(my_email, '') <> '' then
    delete from requests where lower(trim(email)) = my_email;
    update events set submitter_name = null, submitter_email = null, submitter_notes = null
      where lower(trim(submitter_email)) = my_email;
    update processed_emails set sender = null, subject = null where lower(trim(sender)) = my_email;
  end if;

  delete from auth.users where id = me;
end $$;

revoke execute on function delete_my_account() from public, anon;
grant execute on function delete_my_account() to authenticated;

notify pgrst, 'reload schema';

-- ============ 009: problem reports, followed venues, Utah bands ============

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

-- Merged listings: the removed one's page forwards to the one that was kept (migration 012)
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

-- ============ 014: report and block people ============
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
