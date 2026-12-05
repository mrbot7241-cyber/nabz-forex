-- nabz_v116_upgrade.sql — v1.16 upgrade for the Nabz Forex journal (نبض فارکس).
-- Run ONCE in Supabase → SQL Editor. Safe to re-run (idempotent).
--
-- What it adds:
--   1) Extended trade fields (emotion, strategy, commission, swap, spread) so
--      the import/export data syncs across devices through the cloud.
--      The app auto-detects these columns (cheap REST probe) and starts
--      sending them the next time it syncs — no app update needed.
--   2) The `instruments` table: user-specific custom symbols and per-broker
--      contract specs (digits / pip size / contract size), synced by the app.

-- 1) Extended trade columns -------------------------------------------------
alter table public.trades add column if not exists emotion text;
alter table public.trades add column if not exists strategy text;
alter table public.trades add column if not exists commission numeric;
alter table public.trades add column if not exists swap numeric;
alter table public.trades add column if not exists spread numeric;

-- 2) Symbol catalog (custom symbols + broker spec overrides) ----------------
create table if not exists public.instruments (
  user_id uuid not null references auth.users (id) on delete cascade,
  symbol text not null,
  category text not null default 'custom',
  label text,
  digits integer not null default 5,
  pip_size numeric not null default 0.0001,
  contract_size numeric not null default 100000,
  custom boolean not null default true,
  updated_at timestamptz not null default now(),
  primary key (user_id, symbol)
);

alter table public.instruments enable row level security;

drop policy if exists "instruments_select_own" on public.instruments;
drop policy if exists "instruments_insert_own" on public.instruments;
drop policy if exists "instruments_update_own" on public.instruments;
drop policy if exists "instruments_delete_own" on public.instruments;

create policy "instruments_select_own" on public.instruments
  for select using (auth.uid() = user_id);
create policy "instruments_insert_own" on public.instruments
  for insert with check (auth.uid() = user_id);
create policy "instruments_update_own" on public.instruments
  for update using (auth.uid() = user_id) with check (auth.uid() = user_id);
create policy "instruments_delete_own" on public.instruments
  for delete using (auth.uid() = user_id);

-- Same grants pattern as the base setup (anon/authenticated role access).
grant usage on schema public to anon, authenticated;
grant select, insert, update, delete on table public.instruments to anon, authenticated;

-- done — the app detects everything automatically on the next login/sync.
