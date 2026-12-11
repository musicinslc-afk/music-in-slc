-- Paste a list (admin page): start the inbox reader right away, so a pasted list of shows reaches
-- the review queue in a few minutes instead of at the next hourly run.
-- Needs migration 008 and its github_actions_token. Without them, pasted lists are still read hourly.
-- Run once in the Supabase SQL editor. Safe to run again.

create or replace function public.admin_read_pasted_now()
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
  if not public.is_admin() then
    raise exception 'Admins only';
  end if;
  perform public.run_github_workflow('inbox.yml');
end;
$$;

revoke all on function public.admin_read_pasted_now() from public, anon;
grant execute on function public.admin_read_pasted_now() to authenticated;
