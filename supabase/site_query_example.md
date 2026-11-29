# Пример для сайта: карта с найденным мусором и тревогами

Сайт читает данные **публичным ключом** (`sb_publishable_...` или старый `anon`). Найти его можно в Supabase: **Project Settings → API Keys**.
Публичный ключ можно вставлять в код сайта: RLS разрешает с ним только чтение.
**Секретный ключ (`sb_secret_...` / `service_role`) в сайт вставлять нельзя никогда.**

## 1. Минимальная страница с картой (Leaflet + supabase-js)

Сохрани как `map.html`, впиши свой адрес проекта и публичный ключ, затем открой файл в браузере.

```html
<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>CaspianGuard — карта</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
  <style> html, body, #map { height: 100%; margin: 0; } </style>
</head>
<body>
<div id="map"></div>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<script type="module">
  import { createClient } from "https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2.45.4/+esm";

  const SUPABASE_URL = "https://tefhozczhcdtorjprrtj.supabase.co";
  const SUPABASE_KEY = "sb_publishable_KJEB5k3P2w7tOW2e_nVNAg_2kdQWXij";  // ПУБЛИЧНЫЙ ключ (только чтение)
  const supabase = createClient(SUPABASE_URL, SUPABASE_KEY);

  const map = L.map("map").setView([43.646, 51.158], 14);   // Актау
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png",
              { attribution: "© OpenStreetMap" }).addTo(map);

  const NAMES = { bottle: "Бутылка", plastic_bag: "Пакет", can: "Банка",
                  net_rope: "Сеть/верёвка", other_trash: "Мусор", person_in_water: "ЧЕЛОВЕК В ВОДЕ" };

  function addPoint(d) {
    const alarm = d.event_type === "alarm";
    const marker = L.circleMarker([d.lat, d.lon], {
      radius: alarm ? 10 : 6, color: alarm ? "#d00" : "#0a7", fillOpacity: 0.8,
    }).addTo(map);
    const photo = d.photo_url_path ? `<br><img src="${SUPABASE_URL}${d.photo_url_path}" width="160">` : "";
    marker.bindPopup(`<b>${NAMES[d.class] ?? d.class}</b> (${Math.round(d.confidence * 100)}%)<br>` +
                     `${new Date(d.detected_at).toLocaleString("ru-RU")}<br>камера: ${d.camera}${photo}`);
    if (alarm) marker.openPopup();
  }

  // Точки за последние 7 дней
  const since = new Date(Date.now() - 7 * 24 * 3600 * 1000).toISOString();
  const { data, error } = await supabase
    .from("detections_map")
    .select("*")
    .gte("detected_at", since)
    .order("detected_at", { ascending: false })
    .limit(2000);
  if (error) console.error(error); else data.forEach(addPoint);

  // Новые события и тревоги — мгновенно (realtime)
  supabase.channel("detections")
    .on("postgres_changes", { event: "INSERT", schema: "public", table: "detections" }, (p) => {
      const d = p.new;
      if (d.lat == null) return;
      d.photo_url_path = d.photo_path ? `/storage/v1/object/public/detections/${d.photo_path}` : null;
      addPoint(d);
      if (d.event_type === "alarm") alert("ТРЕВОГА: человек в воде!");
    })
    .subscribe();
</script>
</body>
</html>
```

## 2. То же через обычный HTTP-запрос (без библиотек)

```
GET https://tefhozczhcdtorjprrtj.supabase.co/rest/v1/detections_map?select=*&detected_at=gte.2026-11-01&order=detected_at.desc
apikey: sb_publishable_KJEB5k3P2w7tOW2e_nVNAg_2kdQWXij
```

Только тревоги:

```
GET .../rest/v1/detections_map?select=*&event_type=eq.alarm&order=detected_at.desc&limit=50
```

## 3. Полезные SQL-запросы (Supabase → SQL Editor)

Сколько мусора каждого вида найдено за всё время:

```sql
select class, count(*) as found, round(avg(confidence)::numeric, 2) as avg_conf
from detections
where event_type = 'trash'
group by class
order by found desc;
```

Мусор по дням (для графика в презентации):

```sql
select date_trunc('day', detected_at) as day, count(*) as items
from detections
where event_type = 'trash'
group by 1 order by 1;
```

Последние тревоги:

```sql
select detected_at, lat, lon, confidence, camera
from detections
where event_type = 'alarm'
order by detected_at desc
limit 20;
```

## 4. Карта температуры и pH воды (телеметрия, для исследования BioGlow)

Лодка раз в 10 секунд пишет в таблицу `telemetry` координаты, температуру воды (DS18B20), pH, напряжение аккумулятора и флаг протечки.
Вид `water_map` содержит только точки с координатами и хотя бы одним замером воды.

В странице из раздела 1 добавь перед `</script>`:

```js
  const { data: water } = await supabase
    .from("water_map")
    .select("*")
    .gte("recorded_at", since)
    .order("recorded_at", { ascending: true })
    .limit(5000);
  // цвет точки по температуре: синий — холодно (10 °C), красный — тепло (30 °C)
  const color = (t) => {
    const k = Math.max(0, Math.min(1, ((t ?? 20) - 10) / 20));
    return `rgb(${Math.round(255 * k)}, 80, ${Math.round(255 * (1 - k))})`;
  };
  (water ?? []).forEach((w) => L.circleMarker([w.lat, w.lon], {
      radius: 4, color: color(w.water_temp_c), fillOpacity: 0.7, stroke: false,
    }).addTo(map).bindPopup(
      `вода ${w.water_temp_c?.toFixed(1) ?? "—"} °C, pH ${w.ph?.toFixed(2) ?? "—"}<br>` +
      new Date(w.recorded_at).toLocaleString("ru-RU")));
```

SQL для презентации — средняя температура и pH по дням:

```sql
select date_trunc('day', recorded_at) as day,
       round(avg(water_temp_c)::numeric, 1) as temp_c,
       round(avg(ph)::numeric, 2)           as ph,
       count(*)                              as points
from telemetry
group by 1 order by 1;
```

## 5. Проверка прав (RLS)

С публичным ключом **запись должна не проходить**:

```
POST https://tefhozczhcdtorjprrtj.supabase.co/rest/v1/detections
apikey: sb_publishable_KJEB5k3P2w7tOW2e_nVNAg_2kdQWXij
Content-Type: application/json

{"id":"00000000-0000-0000-0000-000000000000","boat_id":"x","event_type":"trash","class":"can","confidence":0.5,"camera":"front","detected_at":"2026-11-29T00:00:00Z"}
```

Ожидаемый ответ — ошибка `401`/`403` (`permission denied` или `new row violates row-level security policy`).
