-- =====================================================================
--  CaspianGuard AI — телеметрия лодки: координаты + температура воды, pH, аккумулятор, протечка.
--  Лодка пишет строку раз в events.telemetry_interval_s секунд (config.yaml).
--  Для исследования BioGlow: карта температуры и pH воды по маршруту лодки.
--
--  Права — как у detections: пишет только секретный ключ лодки, сайт (публичный ключ) только читает.
--  Как применить вручную: Supabase -> SQL Editor -> New query -> вставить весь файл -> Run.
-- =====================================================================

create table if not exists public.telemetry (
    id           uuid primary key,                 -- генерирует лодка: повторная отправка не создаёт дубль
    boat_id      text        not null,
    recorded_at  timestamptz not null,
    lat          double precision check (lat between -90 and 90),
    lon          double precision check (lon between -180 and 180),
    gps_source   text,                              -- esp32 | gps | fake | none
    water_temp_c real        check (water_temp_c between -5 and 60),
    ph           real        check (ph between 0 and 14),
    vbat_v       real        check (vbat_v between 0 and 30),
    leak         boolean     not null default false,
    created_at   timestamptz not null default now()
);

comment on table public.telemetry is 'CaspianGuard AI: телеметрия лодки (GPS, температура воды, pH, аккумулятор, протечка)';

create index if not exists telemetry_recorded_at_idx on public.telemetry (recorded_at desc);
create index if not exists telemetry_boat_time_idx   on public.telemetry (boat_id, recorded_at desc);

-- ---------------------------------------------------------------- RLS
alter table public.telemetry enable row level security;

drop policy if exists "site can read telemetry" on public.telemetry;
create policy "site can read telemetry"
    on public.telemetry for select
    to anon, authenticated
    using (true);

revoke insert, update, delete, truncate on public.telemetry from anon, authenticated;
grant select on public.telemetry to anon, authenticated;

-- ---------------------------------------------------------------- вид для карты
-- Только точки с координатами и хотя бы одним замером воды.
create or replace view public.water_map
with (security_invoker = true) as
select id, boat_id, recorded_at, lat, lon, water_temp_c, ph
from public.telemetry
where lat is not null and lon is not null and (water_temp_c is not null or ph is not null);

grant select on public.water_map to anon, authenticated;
