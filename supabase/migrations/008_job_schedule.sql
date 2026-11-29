-- Start the calendar updates on time. GitHub's own scheduler often runs hours late, so Supabase asks
-- GitHub to run each job. The schedules in .github/workflows stay on as a backup.
--
-- First store a GitHub fine-grained token (this repository only, Actions: Read and write). Run this
-- once in the SQL editor with the token in place of the placeholder, and don't save it in a file:
--
--   select vault.create_secret('PASTE_TOKEN_HERE', 'github_actions_token');
--
-- Then run this whole file. It is safe to run again.

create extension if not exists pg_cron;
create extension if not exists pg_net;

create or replace function public.run_github_workflow(workflow text)
returns bigint
language plpgsql
security definer
set search_path = ''
as $$
declare
  token text;
begin
  select decrypted_secret into token from vault.decrypted_secrets where name = 'github_actions_token';
  if token is null then
    raise exception 'No github_actions_token in the vault';
  end if;
  return net.http_post(
    url := 'https://api.github.com/repos/musicinslc-afk/music-in-slc/actions/workflows/' || workflow || '/dispatches',
    body := jsonb_build_object('ref', 'main'),
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || token,
      'Accept', 'application/vnd.github+json',
      'Content-Type', 'application/json',
      'User-Agent', 'musicinslc-scheduler')
  );
end;
$$;

-- Only the database owner (the scheduler) may call it
revoke all on function public.run_github_workflow(text) from public, anon, authenticated;

-- Same times as the workflow files (UTC). Scheduling a name again replaces it.
select cron.schedule('read-inbox', '41 * * * *', $$select public.run_github_workflow('inbox.yml')$$);
select cron.schedule('scrape-venues', '17 */6 * * *', $$select public.run_github_workflow('scrape.yml')$$);

-- To check, a few minutes after :41 look for status 204:
--   select status_code, content, created from net._http_response order by created desc limit 5;
