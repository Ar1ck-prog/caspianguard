-- =====================================================================
--  CaspianGuard AI — страница "Панель лодки" (site/index.html).
--   * telemetry: + влажность, газ MQ, water sensor, собрано мусора (всего и по классам), бункер;
--   * boat_status: пульс лодки, одна строка на лодку (в сети / режим / аккумулятор / FPS), раз в 10 с;
--   * realtime для telemetry и boat_status (detections уже в realtime из 0001).
--
--  Права — как в 0001 и 0002: пишет только секретный ключ лодки (он обходит RLS),
--  сайт с публичным ключом только читает (политика SELECT), запись публичным ключом запрещена.
--  Применять ПОСЛЕ 0001 и 0002. Можно запускать повторно — ничего не сломается.
--  Как применить вручную: Supabase -> SQL Editor -> New query -> вставить весь файл -> Run.
--
--  ВАЖНО: пока этот файл не применён, Supabase отклоняет новую телеметрию и пульс лодки (нет таких колонок).
--  Ничего не теряется: строки ждут в очереди vision/events.sqlite и уйдут сразу после применения.
-- =====================================================================

-- ---------------------------------------------------------------- telemetry: новые поля
alter table public.telemetry
    add column if not exists humidity_pct       real    check (humidity_pct between 0 and 100),   -- среднее по DHT11
    add column if not exists gas1               real    check (gas1 between 0 and 6),             -- В на выходе MQ №1
    add column if not exists gas2               real    check (gas2 between 0 and 6),
    add column if not exists water1             real    check (water1 between 0 and 4),           -- В, water sensor
    add column if not exists water2             real    check (water2 between 0 and 4),
    add column if not exists water3             real    check (water3 between 0 and 4),
    add column if not exists collected_total    integer check (collected_total >= 0),             -- собрано всего
    add column if not exists collected_by_class jsonb,                                            -- {"bottle": 3, ...}
    add column if not exists hopper_pct         real    check (hopper_pct between 0 and 100);     -- заполнение бункера

comment on column public.telemetry.humidity_pct is 'Влажность воздуха, %: среднее по работающим DHT11';
comment on column public.telemetry.gas1 is 'Газ MQ №1: напряжение на выходе датчика, В (0..5). Больше — больше газа';
comment on column public.telemetry.gas2 is 'Газ MQ №2: напряжение на выходе датчика, В (0..5)';
comment on column public.telemetry.water1 is 'Water sensor №1: напряжение, В (0..3,3). Около 0 — сухо';
comment on column public.telemetry.collected_total is
    'Собрано мусора всего (оценка: лодка подошла вплотную и включила конвейер)';
comment on column public.telemetry.collected_by_class is 'Собрано по классам: {"bottle": 3, "can": 1, ...}';
comment on column public.telemetry.hopper_pct is 'Заполнение бункера, % (HC-SR04; null — датчика нет)';

-- ---------------------------------------------------------------- boat_status: пульс
create table if not exists public.boat_status (
    boat_id    text primary key,
    last_seen  timestamptz not null,                -- время последнего пульса (часы лодки, UTC)
    mode       text,                                 -- что лодка делает: PATROL, APPROACH, COLLECT, ALARM, LEAK, NOLINK...
    battery    real check (battery between 0 and 30),   -- аккумулятор, В
    fps        real check (fps >= 0),                -- кадров в секунду (все камеры вместе)
    updated_at timestamptz not null default now()    -- время записи в базу (часы сервера)
);

comment on table public.boat_status is
    'CaspianGuard AI: пульс лодки раз в 10 с. Сайт: пульса нет дольше 30 с — "нет связи"';

-- updated_at = время сервера при каждой записи (по нему сайт не зависит от часов Pi)
create or replace function public.boat_status_touch() returns trigger
language plpgsql set search_path = '' as $$
begin
    new.updated_at := now();
    return new;
end $$;

drop trigger if exists boat_status_touch on public.boat_status;
create trigger boat_status_touch before insert or update on public.boat_status
    for each row execute function public.boat_status_touch();

-- ---------------------------------------------------------------- RLS
alter table public.boat_status enable row level security;

drop policy if exists "site can read boat_status" on public.boat_status;
create policy "site can read boat_status"
    on public.boat_status for select
    to anon, authenticated
    using (true);

revoke insert, update, delete, truncate on public.boat_status from anon, authenticated;
grant select on public.boat_status to anon, authenticated;

-- функция триггера — служебная, вызывать её напрямую сайту незачем
revoke all on function public.boat_status_touch() from public, anon, authenticated;

-- ---------------------------------------------------------------- realtime
-- Панель обновляется сама: новые строки telemetry и изменения boat_status приходят на сайт сразу.
do $$
begin
    if not exists (select 1 from pg_publication_tables
                   where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = 'telemetry') then
        alter publication supabase_realtime add table public.telemetry;
    end if;
    if not exists (select 1 from pg_publication_tables
                   where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = 'boat_status') then
        alter publication supabase_realtime add table public.boat_status;
    end if;
end $$;
