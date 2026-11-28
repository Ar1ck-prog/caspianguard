"""Тесты этапа 3: протокол, логика решений, GPS (NMEA), очередь событий, трекинг, виртуальный ESP32."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import load_config  # noqa: E402
from tools.fake_esp32 import FakeEsp32  # noqa: E402
from vision.decision import DecisionMaker  # noqa: E402
from vision.detector import Detection  # noqa: E402
from vision.events import Event, EventStore, now_iso  # noqa: E402
from vision.gps import GpsFix, parse_nmea  # noqa: E402
from vision.protocol import Command, encode, parse_line  # noqa: E402
from vision.tracker import TrackRegistry  # noqa: E402

W, H = 640, 480


def det(name, x1, y1, x2, y2, conf=0.8, tid=1, cam="front"):
    return Detection(0, name, conf, (x1, y1, x2, y2), tid, cam)


# ----------------------------------------------------------------------------- протокол
def test_protocol_roundtrip_and_clamp():
    data = encode(Command(150, -40, True, False)).decode()
    assert data == "M,L100,R-40\nC,1\nA,0\n"
    msgs = [parse_line(x) for x in data.splitlines()]
    assert msgs[0] == {"type": "M", "left": 100, "right": -40}
    assert msgs[1] == {"type": "C", "on": True}
    assert parse_line("S") == {"type": "S"}
    assert parse_line("ST,10,20,1,0,1")["failsafe"] is True
    for bad in ["", "M,60,40", "C,2", "X,1", "M,Lxx,R1"]:
        assert parse_line(bad) is None


# ----------------------------------------------------------------------------- решения
def make_dm():
    return DecisionMaker(load_config()["decision"], hfov_deg=70)


def test_patrol_when_nothing_seen():
    dm = make_dm()
    c = dm.update([], [], W, H, now=100.0)
    assert c.state == "PATROL" and c.left == c.right > 0 and not c.alarm
    p = load_config()["decision"]["patrol"]
    c2 = dm.update([], [], W, H, now=100.0 + p["leg_s"] + 0.1)  # вторая фаза — поворот налево
    assert c2.right > c2.left


def test_approach_turns_toward_target():
    dm = make_dm()
    right = dm.update([det("bottle", 500, 200, 540, 230)], [], W, H, now=1.0)
    assert right.state == "APPROACH" and right.left > right.right  # цель справа -> поворот вправо
    dm2 = make_dm()
    left = dm2.update([det("can", 60, 200, 100, 230)], [], W, H, now=1.0)
    assert left.right > left.left
    dm3 = make_dm()
    center = dm3.update([det("can", 300, 200, 340, 230)], [], W, H, now=1.0)
    assert abs(center.left - center.right) <= 2


def test_close_target_triggers_collect_for_collect_s():
    dm = make_dm()
    c = dm.update([det("plastic_bag", 200, 300, 450, 470)], [], W, H, now=10.0)
    assert c.state == "COLLECT" and c.collector
    c = dm.update([], [], W, H, now=10.0 + load_config()["decision"]["collect_s"] - 0.1)
    assert c.state == "COLLECT" and c.collector
    c = dm.update([], [], W, H, now=10.0 + load_config()["decision"]["collect_s"] + 5)
    assert c.state == "PATROL"


def test_person_alarm_needs_frames_and_holds():
    dm = make_dm()
    cfg = load_config()["decision"]
    person = [det("person_in_water", 100, 100, 200, 300, tid=7)]
    trash = [det("bottle", 500, 200, 540, 230)]
    for i in range(cfg["alarm_frames"] - 1):
        c = dm.update(person + trash, [], W, H, now=1.0 + i * 0.1)
        assert c.state != "ALARM"  # одного-двух кадров мало
    c = dm.update(person + trash, [], W, H, now=2.0)
    assert c.state == "ALARM" and c.alarm and c.left == c.right == 0 and not c.collector
    c = dm.update(trash, [], W, H, now=2.0 + cfg["alarm_hold_s"] - 0.5)  # человек пропал, но держим стоп
    assert c.state == "ALARM"
    c = dm.update(trash, [], W, H, now=2.0 + cfg["alarm_hold_s"] + 0.5)
    assert c.state == "APPROACH" and not c.alarm


def test_under_camera_turns_on_collector():
    dm = make_dm()
    c = dm.update([], [det("can", 10, 10, 50, 50, cam="under")], W, H, now=1.0)
    assert c.state == "PATROL" and c.collector


def test_target_lost_keeps_course_then_patrol():
    dm = make_dm()
    dm.update([det("bottle", 500, 200, 540, 230)], [], W, H, now=1.0)
    c = dm.update([], [], W, H, now=1.5)
    assert c.state == "LOST" and c.left > c.right
    c = dm.update([], [], W, H, now=1.0 + load_config()["decision"]["lost_s"] + 0.5)
    assert c.state == "PATROL"


# ----------------------------------------------------------------------------- GPS
def nmea(body: str) -> str:
    cs = 0
    for ch in body:
        cs ^= ord(ch)
    return f"${body}*{cs:02X}"


def test_nmea_rmc_gga():
    fix = GpsFix()
    assert parse_nmea(nmea("GPRMC,123519,A,4338.760,N,05109.480,E,1.0,054.7,281126,,,A"), fix)
    assert fix.fix and abs(fix.lat - 43.646) < 1e-4 and abs(fix.lon - 51.158) < 1e-4
    assert abs(fix.speed_mps - 0.514) < 0.01
    assert parse_nmea(nmea("GNGGA,123520,4338.760,N,05109.480,E,1,07,1.2,10.0,M,0,M,,"), fix)
    assert fix.sats == 7
    assert not parse_nmea("$GPRMC,123519,A,4338.760,N,05109.480,E,1.0,054.7,281126,,,A*00", fix)  # плохая сумма
    nofix = GpsFix()
    parse_nmea(nmea("GPRMC,123519,V,,,,,,,281126,,,N"), nofix)
    assert not nofix.fix and nofix.lat is None


# ----------------------------------------------------------------------------- трекинг
def test_registry_reports_each_object_once():
    reg = TrackRegistry(min_conf=0.4, min_frames=3)
    frame = np.zeros((H, W, 3), np.uint8)
    new = []
    for i in range(10):
        new += reg.update([det("bottle", 10, 10, 50, 50, conf=0.5 + i * 0.01, tid=3)], frame, now=float(i))
    assert len(new) == 1 and reg.counts["bottle"] == 1
    assert new[0].best_crop is not None and new[0].best_crop.size > 0
    new = reg.update([det("can", 100, 100, 150, 150, conf=0.9, tid=4)], frame, now=11.0)
    assert new == []  # один кадр — ещё не событие


# ----------------------------------------------------------------------------- очередь событий
class _FakeSupabase(BaseHTTPRequestHandler):
    received = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        _FakeSupabase.received.append((self.path, self.headers.get("apikey"), body))
        self.send_response(201 if "/rest/v1/" in self.path else 200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def _event(**kw):
    return Event("trash", "bottle", 0.81, "front", 3, 43.6, 51.1, "fake", now_iso(), **kw)


def test_event_queue_offline_then_upload(tmp_path):
    store = EventStore(tmp_path / "ev.sqlite", tmp_path / "crops", "test-boat")
    store.url, store.key = "http://127.0.0.1:9", "sb_secret_test"  # порт 9: никто не слушает = "нет интернета"
    store.add(_event(), np.full((20, 20, 3), 200, np.uint8))
    store.add(_event(priority=10), None)
    assert store.upload_pending() == 0 and store.pending_count() == 2 and store.online is False

    srv = HTTPServer(("127.0.0.1", 0), _FakeSupabase)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    store.url = f"http://127.0.0.1:{srv.server_port}"
    _FakeSupabase.received.clear()
    assert store.upload_pending() == 2 and store.pending_count() == 0
    paths = [p for p, _, _ in _FakeSupabase.received]
    assert any(p.startswith("/storage/v1/object/detections/test-boat/") for p in paths)
    rows = [json.loads(b) for p, _, b in _FakeSupabase.received if p.startswith("/rest/v1/detections")]
    assert rows[0]["priority"] == 10  # тревога отправляется первой
    assert all(k == "sb_secret_test" for _, k, _ in _FakeSupabase.received)
    srv.shutdown()
    store.close()


# ----------------------------------------------------------------------------- виртуальный ESP32
def test_fake_esp32_failsafe():
    esp = FakeEsp32()
    esp.handle("M,L60,R40\nC,1\n", now=10.0)
    esp.tick(10.5)
    assert (esp.left, esp.right, esp.collector, esp.failsafe) == (60, 40, True, False)
    esp.tick(11.2)  # > 1 с без команд
    assert (esp.left, esp.right, esp.collector, esp.failsafe) == (0, 0, False, True)
