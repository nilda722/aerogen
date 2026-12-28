-- AeroGen tables. Run once in the Supabase SQL editor.
create table if not exists public.aerogen_logs (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  "timestamp" timestamptz not null unique,
  mode text,
  turbine_current double precision,
  solar_current double precision,
  battery_voltage double precision,
  battery_soc double precision
);

create table if not exists public.aerogen_energy (
  day date primary key,
  solar_wh double precision not null default 0,
  turbine_wh double precision not null default 0
);

-- Only the Pi, using the secret key, may read or write.
alter table public.aerogen_logs enable row level security;
alter table public.aerogen_energy enable row level security;
revoke all on public.aerogen_logs, public.aerogen_energy from anon, authenticated;
grant select, insert, update on public.aerogen_logs, public.aerogen_energy to service_role;
