-- Weekly email signups from the Me page.
-- Run once in the Supabase SQL editor. Safe to run again.
--
-- Visitors can't read or change the list. They can only call subscribe_weekly_email(), which adds an
-- address once and says nothing about whether it was already there. Only admins can read the list.

begin;

create table if not exists email_signups (
  id               uuid primary key default gen_random_uuid(),
  email            text not null check (char_length(email) <= 254),
  source           text not null default 'me' check (source ~ '^[a-z0-9-]{1,40}$'),
  unsubscribe_token uuid not null default gen_random_uuid(),
  created_at       timestamptz not null default now(),
  unsubscribed_at  timestamptz
);
create unique index if not exists email_signups_email_idx on email_signups (lower(email));

alter table email_signups enable row level security;
drop policy if exists email_signups_admin_read on email_signups;
create policy email_signups_admin_read on email_signups for select using (is_admin());
drop policy if exists email_signups_admin_update on email_signups;
create policy email_signups_admin_update on email_signups for update using (is_admin()) with check (is_admin());
drop policy if exists email_signups_admin_delete on email_signups;
create policy email_signups_admin_delete on email_signups for delete using (is_admin());

revoke all on email_signups from anon, authenticated;
grant select, update, delete on email_signups to authenticated;

create or replace function subscribe_weekly_email(p_email text, p_source text default 'me') returns void
language plpgsql security definer set search_path = public as $$
declare
  addr text := lower(btrim(coalesce(p_email, '')));
  src  text := coalesce(nullif(p_source, ''), 'me');
begin
  if char_length(addr) > 254 or addr !~ '^[^@\s]+@[^@\s]+\.[a-z]{2,}$' then
    raise exception 'That doesn''t look like an email address.' using errcode = '22023';
  end if;
  if src !~ '^[a-z0-9-]{1,40}$' then
    src := 'me';
  end if;
  -- Flood guard: a burst far beyond normal signups is refused for the rest of the hour
  if (select count(*) from email_signups where created_at > now() - interval '1 hour') >= 300 then
    raise exception 'Too many signups right now. Please try again later.' using errcode = '53400';
  end if;
  insert into email_signups (email, source) values (addr, src)
  on conflict (lower(email)) do update
    set unsubscribed_at = null
    where email_signups.unsubscribed_at is not null;
end $$;

revoke all on function subscribe_weekly_email(text, text) from public;
grant execute on function subscribe_weekly_email(text, text) to anon, authenticated;

-- Deleting an account also removes that address from the list
create or replace function remove_signup_for_user() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  delete from email_signups where lower(email) = lower(old.email);
  return old;
end $$;
drop trigger if exists auth_user_remove_signup on auth.users;
create trigger auth_user_remove_signup after delete on auth.users
for each row execute function remove_signup_for_user();

commit;
