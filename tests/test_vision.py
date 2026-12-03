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
    data = encode(Command(150, -40, True, False, light=130)).decode()
    assert data == "M,100,-40\nC,1\nL,100\nA,0\n"
    msgs = [parse_line(x) for x in data.splitlines()]
    assert msgs[0] == {"type": "M", "left": 100, "right": -40}
    assert msgs[1] == {"type": "C", "on": True}
    assert msgs[2] == {"type": "L", "level": 100}
    assert msgs[3] == {"type": "A", "on": False}
    assert parse_line("A,1") == {"type": "A", "on": True} and parse_line("A,2") is None
    assert parse_line("S") == {"type": "S"}
    for bad in ["", "M,L60,R40", "M,60", "C,2", "L,101", "X,1", "M,xx,1", "# комментарий ESP32"]:
        assert parse_line(bad) is None, bad


def test_protocol_telemetry_and_alarms():
    t = parse_line("T,43.646012,51.158034,0,14.25,nan,12.31")
    assert t["type"] == "T" and abs(t["lat"] - 43.646012) < 1e-9 and t["ph"] is None and not t["leak"]
    assert t["temp"] == 14.25 and t["vbat"] == 12.31
    t = parse_line("T,nan,nan,1,nan,nan,nan")
    assert t["lat"] is None and t["leak"] is True and t["vbat"] is None
    assert parse_line("LEAK") == {"type": "LEAK"} and parse_line("LOWBAT") == {"type": "LOWBAT"}


def test_link_tracks_telemetry_leak_and_lowbat():
    from vision.motor_link import DryRunMotorLink
    link = DryRunMotorLink()
    link.feed(b"# === CaspianGuard ESP32 ===\nT,43.6,51.1,0,15.0,nan,12.5\n")
    assert link.telemetry["temp"] == 15.0 and not link.leak and not link.lowbat
    link.feed(b"T,43.6,51.1,0,15.0,nan,12.5\nLE")   # строка пришла по кусочкам
    assert not link.leak
    link.feed(b"AK\n")
    assert link.leak
    link.feed(b"LOWBAT\n")
    assert link.lowbat
    link._leak_ts = link._lowbat_ts = 0.0       # ESP32 перезагрузили: LEAK/LOWBAT больше не приходят
    assert not link.leak and not link.lowbat


def test_safety_overrides_everything():
    from vision.decision import apply_safety
    c = Command(60, 60, True, False, "APPROACH", "x", 50)
    s = apply_safety(c, leak=True, lowbat=False)
    assert (s.left, s.right, s.collector, s.state) == (0, 0, False, "LEAK")
    s = apply_safety(c, leak=False, lowbat=True)
    assert (s.left, s.right, s.collector, s.light, s.state) == (0, 0, False, 0, "LOWBAT")
    assert apply_safety(c, False, False) is c


def test_light_level_from_config():
    dm = make_dm()
    c = dm.update([], [], W, H, now=1.0)
    assert c.light == load_config()["decision"].get("light_level", 0)
    dm.light_on = False
    assert dm.update([], [], W, H, now=1.1).light == 0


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


def test_alarm_event_with_low_confidence():
    """Человек с уверенностью 0.3: тревога срабатывает (порог 0.25) — значит и событие должно записаться."""
    ecfg = load_config()["events"]
    reg = TrackRegistry(ecfg["min_conf"], ecfg["min_frames"], class_min_conf=ecfg.get("class_min_conf"))
    frame = np.zeros((H, W, 3), np.uint8)
    new = []
    for i in range(3):
        new += reg.update([det("person_in_water", 10, 10, 80, 120, conf=0.30, tid=9)], frame, now=float(i))
        new += reg.update([det("bottle", 200, 10, 240, 50, conf=0.30, tid=10)], frame, now=float(i))
    assert [t.name for t in new] == ["person_in_water"]   # бутылка с 0.30 — ниже обычного порога 0.40


def test_person_alarm_at_detector_threshold():
    dm = make_dm()
    cfg = load_config()
    assert cfg["detector"]["class_conf"]["person_in_water"] == 0.25
    person = [det("person_in_water", 100, 100, 200, 300, conf=0.26, tid=7)]
    states = [dm.update(person, [], W, H, now=1.0 + i * 0.1).state for i in range(cfg["decision"]["alarm_frames"])]
    assert states[-1] == "ALARM" and "ALARM" not in states[:-1]
    # прервалась серия — счёт с нуля
    dm2 = make_dm()
    seq = [person, person, [], person, person]
    assert all(dm2.update(d, [], W, H, now=1.0 + i * 0.1).state != "ALARM" for i, d in enumerate(seq))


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


def test_telemetry_queue_upload(tmp_path):
    store = EventStore(tmp_path / "ev.sqlite", tmp_path / "crops", "test-boat")
    store.url, store.key = "http://127.0.0.1:9", "sb_secret_test"
    store.add_telemetry(43.6, 51.1, "esp32", 14.2, None, 12.4, False)
    store.add_telemetry(None, None, "esp32", None, 7.9, 12.3, True)
    assert store.upload_telemetry() == 0   # нет связи — ждут в очереди
    srv = HTTPServer(("127.0.0.1", 0), _FakeSupabase)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    store.url = f"http://127.0.0.1:{srv.server_port}"
    _FakeSupabase.received.clear()
    assert store.upload_telemetry() == 2 and store.upload_telemetry() == 0
    (path, _, body), = _FakeSupabase.received
    rows = json.loads(body)
    assert path.startswith("/rest/v1/telemetry") and len(rows) == 2
    assert rows[0]["water_temp_c"] == 14.2 and rows[0]["boat_id"] == "test-boat" and rows[1]["leak"] is True
    srv.shutdown()
    store.close()


# ----------------------------------------------------------------------------- виртуальный ESP32
def test_fake_esp32_failsafe():
    esp = FakeEsp32()
    esp.handle("M,60,40\nC,1\nL,30\n", now=10.0)
    esp.tick(10.5)
    assert (esp.left, esp.right, esp.conveyor, esp.light, esp.failsafe) == (60, 40, True, 30, False)
    esp.tick(11.2)  # > 1 с без команд
    assert (esp.left, esp.right, esp.conveyor, esp.failsafe) == (0, 0, False, True)


def test_esp32_sim_protocol_gps_and_failsafe():
    from tools.esp32_sim import Esp32Sim
    sim = Esp32Sim(gps_delay=2.0)
    t0 = sim.t0
    assert sim.feed(b"M,60,5", t0) == []                 # строка пришла не целиком
    sim.feed(b"0\nC,1\nL,40\n", t0 + 0.1)
    sim.step(t0 + 0.2)
    e = sim.esp
    assert (e.left, e.right, e.conveyor, e.light) == (60, 50, True, 40)
    tel = parse_line(e.telemetry(t0 + 0.2).decode().splitlines()[0])
    assert tel["lat"] is None and 10 < tel["temp"] < 20 and 11 < tel["vbat"] < 13   # спутники ещё не найдены
    sim.feed(b"M,60,50\n", t0 + 2.5)
    sim.step(t0 + 2.6)
    tel = parse_line(e.telemetry(t0 + 2.6).decode().splitlines()[0])
    assert tel["lat"] is not None and abs(tel["lat"] - 43.646) < 0.01
    diag = sim.feed(b"?\n", t0 + 2.7)
    assert diag and diag[0].startswith(b"# diag:") and parse_line(diag[0].decode()) is None
    sim.step(t0 + 4.0)                                     # > 1 с без команд
    assert (e.left, e.right, e.conveyor, e.failsafe) == (0, 0, False, True)


def test_fake_esp32_leak_latches():
    esp = FakeEsp32()
    esp.handle("M,60,40\n", now=1.0)
    assert esp.trigger_leak() == b"LEAK\n"
    esp.handle("M,60,40\nC,1\n", now=1.1)            # команды после протечки не двигают моторы
    assert (esp.left, esp.right, esp.conveyor) == (0, 0, False)
    tel = esp.telemetry(2.0).decode().splitlines()
    assert parse_line(tel[0])["leak"] is True and tel[1] == "LEAK"
