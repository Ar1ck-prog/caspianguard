-- =====================================================================
--  CaspianGuard AI — база данных Supabase
--  Таблица detections (найденный мусор и тревоги), бакет для фото, RLS.
--
--  Права доступа:
--    * лодка пишет с СЕКРЕТНЫМ ключом (service_role / sb_secret_...) — он обходит RLS;
--    * сайт читает с ПУБЛИЧНЫМ ключом (anon / sb_publishable_...) — только SELECT;
--    * писать, менять и удалять с публичным ключом НЕЛЬЗЯ (нет политик на insert/update/delete).
--
--  Как применить вручную: Supabase -> SQL Editor -> New query -> вставить весь файл -> Run.
-- =====================================================================

create table if not exists public.detections (
    id           uuid primary key,                 -- генерирует лодка: повторная отправка не создаёт дубль
    boat_id      text        not null,
    event_type   text        not null check (event_type in ('trash', 'alarm')),
    class        text        not null check (class in
                     ('bottle', 'plastic_bag', 'can', 'net_rope', 'other_trash', 'person_in_water')),
    confidence   real        not null check (confidence between 0 and 1),
    camera       text        not null check (camera in ('front', 'under')),
    track_id     integer,
    lat          double precision check (lat between -90 and 90),
    lon          double precision check (lon between -180 and 180),
    gps_source   text,                              -- gps | fake | none
    detected_at  timestamptz not null,
    photo_path   text,                              -- путь в бакете detections
    priority     smallint    not null default 0,    -- 10 = тревога
    created_at   timestamptz not null default now()
);

comment on table public.detections is 'CaspianGuard AI: события лодки (мусор и тревоги "человек в воде")';

create index if not exists detections_detected_at_idx on public.detections (detected_at desc);
create index if not exists detections_type_time_idx   on public.detections (event_type, detected_at desc);

-- ---------------------------------------------------------------- RLS
alter table public.detections enable row level security;

drop policy if exists "site can read detections" on public.detections;
create policy "site can read detections"
    on public.detections for select
    to anon, authenticated
    using (true);

-- на всякий случай явно отбираем права на запись у публичных ролей
revoke insert, update, delete, truncate on public.detections from anon, authenticated;
grant select on public.detections to anon, authenticated;

-- ---------------------------------------------------------------- вид для карты
-- Только точки с координатами + готовый путь к фото (сайт добавляет спереди адрес проекта).
create or replace view public.detections_map
with (security_invoker = true) as
select id, boat_id, event_type, class, confidence, camera, lat, lon, detected_at, priority,
       case when photo_path is not null
            then '/storage/v1/object/public/detections/' || photo_path end as photo_url_path
from public.detections
where lat is not null and lon is not null;

grant select on public.detections_map to anon, authenticated;

-- ---------------------------------------------------------------- бакет для фото
-- Публичный бакет: фото открываются по прямой ссылке (для сайта).
-- Загружать может только секретный ключ лодки (политик на insert для anon нет).
-- Политику SELECT на storage.objects не создаём специально: прямые ссылки работают и без неё,
-- а список всех файлов посторонним не виден.
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('detections', 'detections', true, 5242880, array['image/jpeg', 'image/png'])
on conflict (id) do update
    set public = excluded.public,
        file_size_limit = excluded.file_size_limit,
        allowed_mime_types = excluded.allowed_mime_types;

-- ---------------------------------------------------------------- realtime
-- Сайт может получать тревоги мгновенно (подписка на новые строки).
do $$
begin
    if not exists (select 1 from pg_publication_tables
                   where pubname = 'supabase_realtime' and schemaname = 'public' and tablename = 'detections') then
        alter publication supabase_realtime add table public.detections;
    end if;
end $$;
