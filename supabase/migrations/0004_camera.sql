-- =====================================================================
--  CaspianGuard AI — живые кадры с камер для страницы "Панель лодки" (site/index.html).
--   * бакет camera: front.jpg и under.jpg, лодка перезаписывает их раз в 3 секунды (vision/snapshots.py).
--
--  Права — как у бакета detections (0001): бакет публичный, кадры открываются по прямой ссылке
--  /storage/v1/object/public/camera/front.jpg. Загружать может только секретный ключ лодки
--  (он обходит RLS); политик insert/update/delete на storage.objects для anon нет — публичный ключ
--  и посторонние писать не могут. Политику SELECT не создаём: прямые ссылки работают и без неё,
--  а список файлов посторонним не виден.
--  Можно запускать повторно — ничего не сломается.
--  Как применить: Supabase -> SQL Editor -> New query -> вставить весь файл -> Run.
-- =====================================================================

insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('camera', 'camera', true, 524288, array['image/jpeg'])      -- кадр 640x480, качество 60: ~30-60 КБ
on conflict (id) do update
    set public = excluded.public,
        file_size_limit = excluded.file_size_limit,
        allowed_mime_types = excluded.allowed_mime_types;
