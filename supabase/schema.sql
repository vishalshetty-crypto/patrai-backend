-- Optional: keep scheme data in Supabase instead of the bundled file.
-- Run this once in Supabase > SQL Editor. It creates a read-only public table.

create table if not exists public.schemes (
  scheme_id  text primary key,
  status     text not null,
  data       jsonb not null,
  updated_at timestamptz not null default now()
);

alter table public.schemes enable row level security;

-- Anyone (the API, using the anon key) may READ active schemes. Nobody may write with the anon key.
drop policy if exists "read active schemes" on public.schemes;
create policy "read active schemes" on public.schemes
  for select to anon using (status = 'active');

-- No insert/update/delete policies on purpose. Upload data with scripts/upload_to_supabase.py,
-- which uses the service-role key from YOUR computer only.

-- PatrAI v2 does not store user answers, so there is no user_profiles table here.
-- If an old user_profiles table exists from v1, check what is in it and delete it if not needed.
