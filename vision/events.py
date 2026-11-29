"""События (найден мусор / тревога): локальная очередь SQLite + отправка в Supabase.

Как это работает:
  1. Событие СРАЗУ пишется в файл vision/events.sqlite, обрезанное фото — в vision/crops/.
  2. Отдельный поток раз в upload_interval_s (а при тревоге — немедленно) пробует отправить
     неотправленные события в Supabase: фото -> Storage, запись -> таблица detections.
  3. Нет интернета или нет ключей — события просто ждут в очереди. Ничего не теряется,
     даже если выключить программу: при следующем запуске отправка продолжится.
"""
from __future__ import annotations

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
"""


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
                 telemetry_table: str = "telemetry"):
        self.db_path, self.crops_dir = resolve(db_path), resolve(crops_dir)
        self.crops_dir.mkdir(parents=True, exist_ok=True)
        self.boat_id, self.table, self.bucket = boat_id, table, bucket
        self.telemetry_table = telemetry_table
        self.interval = upload_interval_s
        self._lock = threading.Lock()
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.online: bool | None = None  # None = ещё не пробовали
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
                      ph: float | None, vbat_v: float | None, leak: bool, recorded_at: str | None = None) -> str:
        tid = str(uuid.uuid4())
        with self._lock:
            self.db.execute(
                "INSERT INTO telemetry (id, recorded_at, lat, lon, gps_source, water_temp_c, ph, vbat_v, leak)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (tid, recorded_at or now_iso(), lat, lon, gps_source, water_temp_c, ph, vbat_v, int(leak)))
            self.db.commit()
        return tid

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
                if self.online is not False:
                    log.info("Нет интернета/Supabase недоступен — события ждут в очереди (%s)", type(e).__name__)
                self.online = False
                return sent
            except requests.HTTPError as e:
                msg = f"{e.response.status_code}: {e.response.text[:200]}"
                log.error("Supabase отклонил событие %s: %s", eid, msg)
                with self._lock:
                    self.db.execute("UPDATE events SET attempts=attempts+1, last_error=? WHERE id=?", (msg, eid))
                    self.db.commit()
                self.online = True
                continue
            with self._lock:
                self.db.execute("UPDATE events SET uploaded=1, last_error=NULL WHERE id=?", (eid,))
                self.db.commit()
            if self.online is not True:
                log.info("Связь с Supabase есть — отправляю очередь")
            self.online = True
            sent += 1
        return sent

    def upload_telemetry(self, limit: int = 200) -> int:
        """Отправить до limit строк телеметрии одним запросом. Возвращает число отправленных."""
        if not (self.url and self.key):
            return 0
        with self._lock:
            rows = self.db.execute(
                "SELECT id, recorded_at, lat, lon, gps_source, water_temp_c, ph, vbat_v, leak FROM telemetry"
                " WHERE uploaded=0 ORDER BY recorded_at LIMIT ?", (limit,)).fetchall()
        if not rows:
            return 0
        cols = ("id", "recorded_at", "lat", "lon", "gps_source", "water_temp_c", "ph", "vbat_v", "leak")
        body = [dict(zip(cols, r)) | {"boat_id": self.boat_id, "leak": bool(r[8])} for r in rows]
        try:
            r = requests.post(f"{self.url}/rest/v1/{self.telemetry_table}?on_conflict=id", json=body, timeout=20,
                              headers=self._headers({"Prefer": "resolution=merge-duplicates,return=minimal"}))
            r.raise_for_status()
        except (requests.ConnectionError, requests.Timeout):
            self.online = False
            return 0
        except requests.HTTPError as e:
            log.error("Supabase отклонил телеметрию: %s: %s", e.response.status_code, e.response.text[:200])
            return 0
        with self._lock:
            self.db.executemany("UPDATE telemetry SET uploaded=1 WHERE id=?", [(r[0],) for r in rows])
            self.db.commit()
        self.online = True
        return len(rows)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                n = self.upload_pending()
                nt = self.upload_telemetry()
                if n:
                    log.info("Отправлено в Supabase: %d, в очереди: %d", n, self.pending_count())
                if nt:
                    log.debug("Телеметрия отправлена: %d строк", nt)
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
