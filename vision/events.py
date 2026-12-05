"""События (найден мусор / тревога), телеметрия и пульс лодки: локальная очередь SQLite + отправка в Supabase.

Как это работает:
  1. Событие СРАЗУ пишется в файл vision/events.sqlite, обрезанное фото — в vision/crops/.
     Телеметрия (GPS, вода, АКБ, влажность, газ, вода в корпусе, бункер, собрано) — туда же раз в 10 с.
     Пульс лодки (boat_status: в сети, режим, АКБ, FPS) — раз в 10 с, в очереди хранится только последний.
  2. Отдельный поток раз в upload_interval_s (а при тревоге и пульсе — сразу) пробует отправить
     неотправленное в Supabase: фото -> Storage, записи -> таблицы detections, telemetry, boat_status.
  3. Нет интернета или нет ключей — всё просто ждёт в очереди. Ничего не теряется,
     даже если выключить программу: при следующем запуске отправка продолжится.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import requests

from common.config import env, resolve
from common.imageio import imwrite

log = logging.getLogger("events")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          TEXT PRIMARY KEY,        -- uuid, он же id в Supabase (повторная отправка не создаст дубль)
    event_type  TEXT NOT NULL,           -- trash | alarm
    class       TEXT NOT NULL,
    confidence  REAL NOT NULL,
    camera      TEXT NOT NULL,
    track_id    INTEGER,
    lat         REAL,
    lon         REAL,
    gps_source  TEXT,
    detected_at TEXT NOT NULL,           -- время UTC в формате ISO
    crop_path   TEXT,
    priority    INTEGER NOT NULL DEFAULT 0,  -- 10 = тревога
    uploaded    INTEGER NOT NULL DEFAULT 0,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_pending ON events(uploaded, priority DESC, detected_at);
CREATE TABLE IF NOT EXISTS telemetry (       -- раз в telemetry_interval_s: GPS, температура воды, pH, аккумулятор
    id           TEXT PRIMARY KEY,
    recorded_at  TEXT NOT NULL,
    lat          REAL,
    lon          REAL,
    gps_source   TEXT,
    water_temp_c REAL,
    ph           REAL,
    vbat_v       REAL,
    leak         INTEGER NOT NULL DEFAULT 0,
    uploaded     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_telemetry_pending ON telemetry(uploaded, recorded_at);
CREATE TABLE IF NOT EXISTS collected (       -- счётчики собранного мусора по классам (переживают перезапуск)
    class TEXT PRIMARY KEY,
    n     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS boat_status (     -- пульс: одна строка на лодку, отправляется последняя
    boat_id   TEXT PRIMARY KEY,
    last_seen TEXT NOT NULL,
    mode      TEXT,
    battery   REAL,
    fps       REAL,
    uploaded  INTEGER NOT NULL DEFAULT 0
);
"""

# Колонки телеметрии из supabase/migrations/0003_dashboard.sql. В старой базе на Pi их нет — добавляем при запуске.
TELEMETRY_EXTRA = {
    "humidity_pct": "REAL", "gas1": "REAL", "gas2": "REAL", "water1": "REAL", "water2": "REAL", "water3": "REAL",
    "collected_total": "INTEGER", "collected_by_class": "TEXT", "hopper_pct": "REAL",
}
TELEMETRY_COLS = ("id", "recorded_at", "lat", "lon", "gps_source", "water_temp_c", "ph", "vbat_v", "leak",
                  *TELEMETRY_EXTRA)


@dataclass
class Event:
    event_type: str
    cls: str
    confidence: float
    camera: str
    track_id: int | None
    lat: float | None
    lon: float | None
    gps_source: str
    detected_at: str
    priority: int = 0
    id: str = ""


class EventStore:
    def __init__(self, db_path: str | Path, crops_dir: str | Path, boat_id: str,
                 table: str = "detections", bucket: str = "detections", upload_interval_s: float = 15,
                 telemetry_table: str = "telemetry", status_table: str = "boat_status"):
        self.db_path, self.crops_dir = resolve(db_path), resolve(crops_dir)
        self.crops_dir.mkdir(parents=True, exist_ok=True)
        self.boat_id, self.table, self.bucket = boat_id, table, bucket
        self.telemetry_table = telemetry_table
        self.status_table = status_table
        self.interval = upload_interval_s
        self._lock = threading.Lock()
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        have = {r[1] for r in self.db.execute("PRAGMA table_info(telemetry)")}
        for col, typ in TELEMETRY_EXTRA.items():
            if col not in have:
                self.db.execute(f"ALTER TABLE telemetry ADD COLUMN {col} {typ}")
        self.db.commit()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.online: bool | None = None  # None = ещё не пробовали
        self.report_every_s = 60.0       # раз в минуту строка в лог: сколько телеметрии и пульсов ушло
        self._sent = {"telemetry": 0, "status": 0, "events": 0}
        self._t_report = time.monotonic()
        self.url = (env("SUPABASE_URL", required=False) or "").rstrip("/")
        self.key = env("SUPABASE_SERVICE_KEY", required=False) or ""
        if not (self.url and self.key):
            log.info("Supabase не настроен (.env) — события копятся локально в %s", self.db_path)

    # ------------------------------------------------------------------ запись
    def add(self, ev: Event, crop_img: np.ndarray | None) -> str:
        ev.id = ev.id or str(uuid.uuid4())
        crop_path = None
        if crop_img is not None and crop_img.size:
            p = self.crops_dir / f"{ev.id}.jpg"
            if imwrite(p, crop_img, quality=88):
                crop_path = str(p)
        with self._lock:
            self.db.execute(
                "INSERT OR IGNORE INTO events (id, event_type, class, confidence, camera, track_id, lat, lon,"
                " gps_source, detected_at, crop_path, priority) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (ev.id, ev.event_type, ev.cls, round(ev.confidence, 3), ev.camera, ev.track_id, ev.lat, ev.lon,
                 ev.gps_source, ev.detected_at, crop_path, ev.priority))
            self.db.commit()
        if ev.priority > 0:
            self._wake.set()  # тревогу отправляем сразу
        return ev.id

    def add_telemetry(self, lat: float | None, lon: float | None, gps_source: str, water_temp_c: float | None,
                      ph: float | None, vbat_v: float | None, leak: bool, recorded_at: str | None = None,
                      **extra) -> str:
        """extra — колонки TELEMETRY_EXTRA: humidity_pct, gas1, gas2, water1..3, hopper_pct.
        collected_total / collected_by_class подставляются сами из счётчиков, если не переданы."""
        unknown = set(extra) - set(TELEMETRY_EXTRA)
        if unknown:
            raise ValueError(f"неизвестные поля телеметрии: {sorted(unknown)}")
        if "collected_by_class" not in extra:
            by_class = self.collected_counts()
            extra["collected_by_class"] = by_class
            extra.setdefault("collected_total", sum(by_class.values()))
        if isinstance(extra.get("collected_by_class"), dict):
            extra["collected_by_class"] = json.dumps(extra["collected_by_class"], ensure_ascii=False)
        tid = str(uuid.uuid4())
        row = {"id": tid, "recorded_at": recorded_at or now_iso(), "lat": lat, "lon": lon, "gps_source": gps_source,
               "water_temp_c": water_temp_c, "ph": ph, "vbat_v": vbat_v, "leak": int(leak), **extra}
        cols = ", ".join(row)
        with self._lock:
            self.db.execute(f"INSERT INTO telemetry ({cols}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
            self.db.commit()
        return tid

    # ------------------------------------------------------------------ собрано
    def add_collected(self, cls: str, n: int = 1) -> None:
        with self._lock:
            self.db.execute("INSERT INTO collected (class, n) VALUES (?, ?) "
                            "ON CONFLICT(class) DO UPDATE SET n = n + excluded.n", (cls, n))
            self.db.commit()

    def collected_counts(self) -> dict[str, int]:
        with self._lock:
            return {c: n for c, n in self.db.execute("SELECT class, n FROM collected ORDER BY class")}

    # ------------------------------------------------------------------ пульс
    def set_status(self, mode: str, battery: float | None, fps: float | None, last_seen: str | None = None) -> None:
        """Пульс лодки. В очереди хранится только последний (сайту нужен "последний раз в сети")."""
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO boat_status (boat_id, last_seen, mode, battery, fps, uploaded)"
                            " VALUES (?,?,?,?,?,0)",
                            (self.boat_id, last_seen or now_iso(), mode,
                             None if battery is None else round(float(battery), 2),
                             None if fps is None else round(float(fps), 1)))
            self.db.commit()
        self._wake.set()   # пульс отправляем сразу: сайт считает лодку "нет связи" через 30 с

    def pending_count(self) -> int:
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM events WHERE uploaded=0").fetchone()[0]

    def total_count(self) -> int:
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    # ------------------------------------------------------------------ отправка
    def _headers(self, extra: dict | None = None) -> dict:
        h = {"apikey": self.key}
        if not self.key.startswith("sb_"):  # старый формат ключа (JWT) нужно передавать и так
            h["Authorization"] = f"Bearer {self.key}"
        h.update(extra or {})
        return h

    def _set_online(self, ok: bool, err: Exception | None = None) -> None:
        """Связь с Supabase пропала / вернулась — одна строка в лог при каждой смене."""
        if not ok and self.online is not False:
            log.warning("Supabase: нет связи (нет интернета или сервер недоступен: %s) — "
                        "события, телеметрия и пульс копятся в очереди %s",
                        type(err).__name__ if err else "?", self.db_path)
        elif ok and self.online is False:
            log.info("Supabase: связь восстановлена — отправляю очередь")
        self.online = ok

    def report(self, now: float | None = None) -> str | None:
        """Раз в report_every_s: «Supabase: телеметрия и пульс отправлены» со счётчиками. Возвращает строку или None."""
        now = time.monotonic() if now is None else now
        if now - self._t_report < self.report_every_s:
            return None
        self._t_report = now
        s, self._sent = self._sent, {"telemetry": 0, "status": 0, "events": 0}
        if not (s["telemetry"] or s["status"] or s["events"]):
            return None   # за минуту ничего не ушло: про потерю связи уже написано отдельно
        with self._lock:
            waiting = self.db.execute("SELECT COUNT(*) FROM telemetry WHERE uploaded=0").fetchone()[0]
        msg = (f"Supabase: телеметрия и пульс отправлены (за минуту: телеметрия {s['telemetry']} строк, "
               f"пульс {s['status']}, находки {s['events']}; в очереди: находки {self.pending_count()}, "
               f"телеметрия {waiting})")
        log.info(msg)
        return msg

    def upload_pending(self, limit: int = 20) -> int:
        """Отправить до limit событий. Возвращает число отправленных."""
        if not (self.url and self.key):
            return 0
        with self._lock:
            rows = self.db.execute(
                "SELECT id, event_type, class, confidence, camera, track_id, lat, lon, gps_source, detected_at,"
                " crop_path, priority FROM events WHERE uploaded=0 ORDER BY priority DESC, detected_at LIMIT ?",
                (limit,)).fetchall()
        sent = 0
        for (eid, etype, cls, conf, cam, tid, lat, lon, gsrc, ts, crop_path, prio) in rows:
            try:
                photo_path = None
                if crop_path and Path(crop_path).exists():
                    photo_path = f"{self.boat_id}/{ts[:10]}/{eid}.jpg"
                    r = requests.post(f"{self.url}/storage/v1/object/{self.bucket}/{photo_path}",
                                      data=Path(crop_path).read_bytes(), timeout=20,
                                      headers=self._headers({"Content-Type": "image/jpeg", "x-upsert": "true"}))
                    r.raise_for_status()
                row = {"id": eid, "boat_id": self.boat_id, "event_type": etype, "class": cls, "confidence": conf,
                       "camera": cam, "track_id": tid, "lat": lat, "lon": lon, "gps_source": gsrc,
                       "detected_at": ts, "photo_path": photo_path, "priority": prio}
                r = requests.post(f"{self.url}/rest/v1/{self.table}?on_conflict=id", json=row, timeout=20,
                                  headers=self._headers({"Prefer": "resolution=merge-duplicates,return=minimal"}))
                r.raise_for_status()
            except (requests.ConnectionError, requests.Timeout) as e:
                self._set_online(False, e)
                return sent
            except requests.HTTPError as e:
                msg = f"{e.response.status_code}: {e.response.text[:200]}"
                log.error("Supabase отклонил событие %s: %s", eid, msg)
                with self._lock:
                    self.db.execute("UPDATE events SET attempts=attempts+1, last_error=? WHERE id=?", (msg, eid))
                    self.db.commit()
                self._set_online(True)
                continue
            with self._lock:
                self.db.execute("UPDATE events SET uploaded=1, last_error=NULL WHERE id=?", (eid,))
                self.db.commit()
            self._set_online(True)
            sent += 1
        self._sent["events"] += sent
        return sent

    def upload_telemetry(self, limit: int = 200) -> int:
        """Отправить до limit строк телеметрии одним запросом. Возвращает число отправленных."""
        if not (self.url and self.key):
            return 0
        with self._lock:
            rows = self.db.execute(
                f"SELECT {', '.join(TELEMETRY_COLS)} FROM telemetry"
                " WHERE uploaded=0 ORDER BY recorded_at LIMIT ?", (limit,)).fetchall()
        if not rows:
            return 0
        body = []
        for r in rows:
            d = dict(zip(TELEMETRY_COLS, r)) | {"boat_id": self.boat_id, "leak": bool(r[8])}
            if d.get("collected_by_class"):
                d["collected_by_class"] = json.loads(d["collected_by_class"])
            body.append(d)
        try:
            r = requests.post(f"{self.url}/rest/v1/{self.telemetry_table}?on_conflict=id", json=body, timeout=20,
                              headers=self._headers({"Prefer": "resolution=merge-duplicates,return=minimal"}))
            r.raise_for_status()
        except (requests.ConnectionError, requests.Timeout) as e:
            self._set_online(False, e)
            return 0
        except requests.HTTPError as e:
            log.error("Supabase отклонил телеметрию: %s: %s", e.response.status_code, e.response.text[:200])
            return 0
        with self._lock:
            self.db.executemany("UPDATE telemetry SET uploaded=1 WHERE id=?", [(r[0],) for r in rows])
            self.db.commit()
        self._set_online(True)
        self._sent["telemetry"] += len(rows)
        return len(rows)

    def upload_status(self) -> bool:
        """Отправить последний пульс (upsert по boat_id). True — отправлен."""
        if not (self.url and self.key):
            return False
        with self._lock:
            row = self.db.execute("SELECT boat_id, last_seen, mode, battery, fps FROM boat_status"
                                  " WHERE boat_id=? AND uploaded=0", (self.boat_id,)).fetchone()
        if not row:
            return False
        body = dict(zip(("boat_id", "last_seen", "mode", "battery", "fps"), row))
        try:
            r = requests.post(f"{self.url}/rest/v1/{self.status_table}?on_conflict=boat_id", json=body, timeout=10,
                              headers=self._headers({"Prefer": "resolution=merge-duplicates,return=minimal"}))
            r.raise_for_status()
        except (requests.ConnectionError, requests.Timeout) as e:
            self._set_online(False, e)
            return False
        except requests.HTTPError as e:
            log.error("Supabase отклонил пульс: %s: %s", e.response.status_code, e.response.text[:200])
            return False
        with self._lock:   # пока отправляли, мог прийти новый пульс — его не трогаем
            self.db.execute("UPDATE boat_status SET uploaded=1 WHERE boat_id=? AND last_seen=?",
                            (self.boat_id, body["last_seen"]))
            self.db.commit()
        self._set_online(True)
        self._sent["status"] += 1
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.upload_status()
                n = self.upload_pending()
                nt = self.upload_telemetry()
                if n:
                    log.info("Отправлено в Supabase: %d, в очереди: %d", n, self.pending_count())
                if nt:
                    log.debug("Телеметрия отправлена: %d строк", nt)
                self.report()
                if n >= 20 or nt >= 200:
                    continue  # очередь большая — сразу следующую порцию
            except Exception as e:  # поток отправки не должен умирать
                log.exception("Ошибка отправки: %s", e)
            self._wake.wait(self.interval)
            self._wake.clear()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="uploader")
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=3)
        with self._lock:
            self.db.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
