"""Тесты этапа 3: строка E -> telemetry, счётчики собранного, пульс boat_status, миграция 0003, очередь без интернета."""
import json
import re
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_links import boat, wait_until  # noqa: E402,F401  (фикстура: виртуальные хаб + ESP32)
from tests.test_vision import det, make_dm, W, H  # noqa: E402
from vision.events import TELEMETRY_EXTRA, EventStore  # noqa: E402
from vision.main import sensor_fields  # noqa: E402
from vision.protocol import Command  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "0003_dashboard.sql"


class FakeSupabase(BaseHTTPRequestHandler):
    received: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        FakeSupabase.received.append((self.path, self.headers.get("apikey"), body))
        self.send_response(201)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


@pytest.fixture
def supabase():
    srv = HTTPServer(("127.0.0.1", 0), FakeSupabase)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeSupabase.received.clear()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def offline_store(tmp_path) -> EventStore:
    store = EventStore(tmp_path / "ev.sqlite", tmp_path / "crops", "test-boat")
    store.url, store.key = "http://127.0.0.1:9", "sb_secret_test"     # порт 9: "нет интернета"
    return store


# ----------------------------------------------------------------------------- E -> поля телеметрии
def test_sensor_fields_from_e_line():
    f = sensor_fields({"hum1": 50.0, "hum2": 61.0, "hum3": None, "gas1": 0.45, "gas2": None,
                       "water1": 0.0, "water2": 2.9, "water3": None})
    assert f["humidity_pct"] == 55.5 and f["gas1"] == 0.45 and f["gas2"] is None
    assert f["water2"] == 2.9 and f["hopper_pct"] is None
    assert set(f) <= set(TELEMETRY_EXTRA)
    assert sensor_fields({})["humidity_pct"] is None       # ESP32 молчит — пусто, но без ошибок


# ----------------------------------------------------------------------------- собрано
def test_collect_counted_once_per_track():
    dm = make_dm()
    close = [det("bottle", 200, 300, 450, 470, tid=5)]
    dm.update(close, [], W, H, now=10.0)
    assert dm.pop_collected() == ["bottle"] and dm.pop_collected() == []
    cs = dm.c["collect_s"]
    dm.update(close, [], W, H, now=10.0 + cs + 0.5)        # та же бутылка всё ещё рядом — второй раз не считаем
    assert dm.pop_collected() == []
    dm.update([det("can", 200, 300, 450, 470, tid=6)], [], W, H, now=10.0 + 2 * cs + 1)
    assert dm.pop_collected() == ["can"]


def test_collected_counters_survive_restart(tmp_path):
    store = offline_store(tmp_path)
    store.add_collected("bottle")
    store.add_collected("bottle")
    store.add_collected("can")
    store.close()
    store = offline_store(tmp_path)
    assert store.collected_counts() == {"bottle": 2, "can": 1}
    store.close()


# ----------------------------------------------------------------------------- телеметрия
def test_telemetry_with_dashboard_fields_offline_then_upload(tmp_path, supabase):
    store = offline_store(tmp_path)
    store.add_collected("bottle", 3)
    store.add_collected("can")
    store.add_telemetry(43.6, 51.1, "esp32", 14.2, 7.9, 12.4, False, humidity_pct=55.5, gas1=0.45, water1=0.0,
                        hopper_pct=40.0)
    assert store.upload_telemetry() == 0 and store.online is False       # нет интернета — ждёт в очереди
    store.url = supabase
    assert store.upload_telemetry() == 1
    (path, key, body), = FakeSupabase.received
    row = json.loads(body)[0]
    assert path.startswith("/rest/v1/telemetry?on_conflict=id") and key == "sb_secret_test"
    assert row["humidity_pct"] == 55.5 and row["gas1"] == 0.45 and row["gas2"] is None and row["hopper_pct"] == 40.0
    assert row["collected_total"] == 4 and row["collected_by_class"] == {"bottle": 3, "can": 1}
    assert row["water_temp_c"] == 14.2 and row["boat_id"] == "test-boat"
    with pytest.raises(ValueError):
        store.add_telemetry(None, None, "none", None, None, None, False, nonsense=1)
    store.close()


def test_old_pi_database_gets_new_columns(tmp_path, supabase):
    """На Pi уже лежит events.sqlite старого вида — новые колонки добавляются, старые строки уходят."""
    db = tmp_path / "ev.sqlite"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE telemetry (id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, lat REAL, lon REAL, gps_source TEXT,
            water_temp_c REAL, ph REAL, vbat_v REAL, leak INTEGER NOT NULL DEFAULT 0,
            uploaded INTEGER NOT NULL DEFAULT 0);
        INSERT INTO telemetry (id, recorded_at, water_temp_c) VALUES ('old-1', '2026-12-01T10:00:00Z', 13.5);
    """)
    con.commit()
    con.close()
    store = EventStore(db, tmp_path / "crops", "test-boat")
    store.url, store.key = supabase, "sb_secret_test"
    assert store.upload_telemetry() == 1
    row = json.loads(FakeSupabase.received[0][2])[0]
    assert row["id"] == "old-1" and row["water_temp_c"] == 13.5 and row["humidity_pct"] is None
    store.close()


# ----------------------------------------------------------------------------- пульс
def test_heartbeat_keeps_only_latest_and_survives_offline(tmp_path, supabase):
    store = offline_store(tmp_path)
    store.set_status("PATROL", 12.4, 17.3, last_seen="2026-12-04T01:00:00.000+00:00")
    assert store.upload_status() is False                   # нет интернета
    store.set_status("COLLECT", 12.3, 16.0, last_seen="2026-12-04T01:00:10.000+00:00")
    store.url = supabase
    assert store.upload_status() is True and store.upload_status() is False   # второй раз — нечего слать
    (path, _, body), = FakeSupabase.received
    assert path == "/rest/v1/boat_status?on_conflict=boat_id"
    assert json.loads(body) == {"boat_id": "test-boat", "last_seen": "2026-12-04T01:00:10.000+00:00",
                                "mode": "COLLECT", "battery": 12.3, "fps": 16.0}
    store.close()


def test_uploader_thread_sends_heartbeat_right_away(tmp_path, supabase):
    store = EventStore(tmp_path / "ev.sqlite", tmp_path / "crops", "test-boat", upload_interval_s=60)
    store.url, store.key = supabase, "sb_secret_test"
    store.start()
    time.sleep(0.2)
    store.set_status("PATROL", None, 0.0)                   # будит поток, не ждём 60 с
    t_end = time.time() + 3
    while time.time() < t_end and not any("/boat_status" in p for p, _, _ in FakeSupabase.received):
        time.sleep(0.05)
    store.close()
    assert any("/boat_status" in p for p, _, _ in FakeSupabase.received)


# ----------------------------------------------------------------------------- симулятор -> очередь -> Supabase
def test_simulated_esp32_sensors_reach_supabase(boat, tmp_path, supabase):
    link, hub, esp = boat
    esp.dev.hopper_pct = 35
    assert wait_until(link, lambda: link.link_ok and "hopper_pct" in link.sensors, timeout=4.0)
    store = EventStore(tmp_path / "ev.sqlite", tmp_path / "crops", "sim-boat")
    store.url, store.key = supabase, "sb_secret_test"
    t = link.telemetry
    store.add_telemetry(t["lat"], t["lon"], "esp32", t["temp"], t["ph"], link.battery_v, link.leak,
                        **sensor_fields(link.sensors))
    store.set_status("PATROL", link.battery_v, 15.0)
    assert store.upload_telemetry() == 1 and store.upload_status()
    rows = {p.split("?")[0]: json.loads(b) for p, _, b in FakeSupabase.received}
    tel = rows["/rest/v1/telemetry"][0]
    assert tel["humidity_pct"] == 56.5 and 0.3 < tel["gas1"] < 0.6 and tel["water1"] == 0.0
    assert tel["water3"] is None and tel["hopper_pct"] == 35 and tel["vbat_v"] == 12.4
    assert rows["/rest/v1/boat_status"]["battery"] == 12.4
    link.send(Command(0, 0))
    store.close()


# ----------------------------------------------------------------------------- миграция 0003
def test_migration_0003_columns_and_rights():
    sql = MIGRATION.read_text(encoding="utf-8").lower()
    for col in TELEMETRY_EXTRA:                                # всё, что шлёт лодка, есть в базе
        assert re.search(rf"add column if not exists {col}\b", sql), col
    assert "collected_by_class jsonb" in sql
    for col in ("boat_id    text primary key", "last_seen  timestamptz", "mode", "battery", "fps"):
        assert col in sql, col
    # права как в 0002: RLS, сайт только читает, запись публичным ключом запрещена
    assert "alter table public.boat_status enable row level security" in sql
    assert re.search(r'create policy "[^"]+"\s+on public\.boat_status for select\s+to anon, authenticated', sql)
    assert "revoke insert, update, delete, truncate on public.boat_status from anon, authenticated" in sql
    assert "for insert" not in sql and "for update" not in sql and "for all" not in sql
    assert "alter publication supabase_realtime add table public.boat_status" in sql
    assert "alter publication supabase_realtime add table public.telemetry" in sql
    assert "service_role" not in sql and "sb_secret" not in sql
