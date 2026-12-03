"""Тесты связи: два канала (Control Hub по UDP + ESP32), правило "нет любого канала > 1 с = S на хаб",
старый режим "всё через одну ESP32". Виртуальные устройства — tools/fake_esp32.py (UDP, в потоках)."""
import copy
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import load_config  # noqa: E402
from tools.fake_esp32 import FakeEsp32, FakeHub, UdpDevice  # noqa: E402
from vision.motor_link import BoatLink, DryRunMotorLink, apply_link_args, make_links  # noqa: E402
from vision.protocol import Command, encode, parse_line  # noqa: E402


def cfg_copy() -> dict:
    return copy.deepcopy(load_config())


def run(link, cmd: Command, seconds: float) -> None:
    t_end = time.time() + seconds
    while time.time() < t_end:
        link.send(cmd)
        link.poll()
        time.sleep(0.01)


def wait_until(link, cond, timeout: float = 3.0, cmd: Command | None = None) -> bool:
    t_end = time.time() + timeout
    while time.time() < t_end:
        link.send(cmd or Command(0, 0))
        link.poll()
        if cond():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def boat():
    """Виртуальные хаб и ESP32 на свободных портах + BoatLink по настройкам из config.yaml."""
    hub = UdpDevice(FakeHub(), 0, host="127.0.0.1")
    esp = UdpDevice(FakeEsp32(), 0, host="127.0.0.1")
    hub.start()
    esp.start()
    cfg = cfg_copy()
    apply_link_args(cfg, SimpleNamespace(udp_host="127.0.0.1", esp32_udp=f"127.0.0.1:{esp.port}"))
    cfg["motor_link"]["udp_port"] = hub.port
    link = make_links(cfg)
    yield link, hub, esp
    link.close()
    hub.stop()
    esp.stop()


# ----------------------------------------------------------------------------- протокол
def test_encode_parts_split_between_hub_and_esp32():
    c = Command(50, -20, True, light=70)
    assert encode(c) == b"M,50,-20\nC,1\nL,70\nA,0\n"      # старый режим — всё одной ESP32
    assert encode(c, "motors") == b"M,50,-20\nC,1\nA,0\n"  # хаб: моторы движения, конвейер, тревога
    assert encode(c, "aux") == b"L,70\nA,0\n"              # ESP32: свет, мигалка и зуммер
    assert encode(Command(alarm=True), "aux").endswith(b"A,1\n")


def test_parse_sensor_lines():
    e = parse_line("E,55,58,nan,0.45,1.20,0.00,2.91,nan")
    assert e["type"] == "E" and e["hum1"] == 55 and e["hum3"] is None and e["gas2"] == 1.2
    assert e["water2"] == 2.91 and e["water3"] is None
    assert parse_line("E,1,2,3") is None                   # не та длина
    assert parse_line("B,42,18.5") == {"type": "B", "hopper_pct": 42.0, "hopper_cm": 18.5}


def test_config_has_two_channels():
    cfg = load_config()
    assert cfg["motor_link"]["type"] == "udp" and cfg["motor_link"]["udp_host"] == "192.168.43.1"
    assert cfg["motor_link"]["udp_port"] == 4210 and cfg["motor_link"]["link_loss_s"] == 1.0
    assert cfg["telemetry_link"]["type"] == "serial"


def test_fake_esp32_schedule_t_then_e_every_half_second():
    esp = FakeEsp32()
    out = [esp.due(t / 100).decode() for t in range(0, 301, 5)]    # 3 с по 50 мс
    lines = [x for x in out if x]
    kinds = [x.split(",")[0] for x in lines]
    assert kinds[:6] == ["T", "E", "T", "E", "T", "E"]


# ----------------------------------------------------------------------------- два канала
def test_dual_commands_go_to_right_devices(boat):
    link, hub, esp = boat
    assert link.dual and wait_until(link, lambda: link.link_ok)
    run(link, Command(40, 30, True, light=60), 0.4)
    assert (hub.dev.left, hub.dev.right, hub.dev.conveyor) == (40, 30, True)
    assert esp.dev.light == 60                       # свет — на ESP32
    assert (esp.dev.left, esp.dev.right) == (0, 0)   # моторы на ESP32 не уходят
    assert wait_until(link, lambda: bool(link.sensors), cmd=Command(40, 30))
    assert link.telemetry["temp"] is not None and link.sensors["hum1"] == 55
    assert link.hub_vbat == 12.8 and link.battery_v == 12.4   # АКБ: делитель ESP32 важнее АКБ хаба


def test_esp32_lost_sends_stop_to_hub_and_recovers(boat):
    link, hub, esp = boat
    assert wait_until(link, lambda: link.link_ok)
    run(link, Command(50, 50), 0.3)
    assert hub.dev.left == 50
    stops0 = hub.dev.stops
    esp.silent = True                                # ESP32 "выдернули"
    t0 = time.time()
    assert wait_until(link, lambda: not link.link_ok, timeout=2.5, cmd=Command(50, 50))
    lost_after = time.time() - t0
    assert 0.4 < lost_after < 1.7                    # ~1 с (плюс фаза расписания T/E)
    assert link.lost_channels() == ["ESP32"]
    run(link, Command(50, 50), 0.5)                  # мозг продолжает просить 50%...
    assert hub.dev.stops > stops0                    # ...но на хаб уходит S
    assert (hub.dev.left, hub.dev.right) == (0, 0)
    esp.silent = False                               # ESP32 вернулась — команды снова идут
    assert wait_until(link, lambda: link.link_ok, timeout=2.5, cmd=Command(50, 50))
    run(link, Command(50, 50), 0.3)
    assert hub.dev.left == 50


def test_hub_lost_is_detected_and_esp32_still_gets_light(boat):
    link, hub, esp = boat
    assert wait_until(link, lambda: link.link_ok)
    hub.silent = True
    assert wait_until(link, lambda: not link.link_ok, timeout=2.5, cmd=Command(30, 30, light=40))
    assert link.lost_channels() == ["Control Hub"]
    run(link, Command(30, 30, light=40), 0.3)
    assert esp.dev.light == 40                       # подводный свет и датчики живут без хаба
    assert link.telem_ok and not link.motor_ok


def test_leak_from_esp32_is_seen_in_dual_mode(boat):
    link, hub, esp = boat
    assert wait_until(link, lambda: link.link_ok)
    esp.send(esp.dev.trigger_leak())
    assert wait_until(link, lambda: link.leak, timeout=2.0)


# ----------------------------------------------------------------------------- старый режим
def test_legacy_single_esp32_over_udp():
    esp = UdpDevice(FakeEsp32(), 0, host="127.0.0.1")
    esp.start()
    cfg = cfg_copy()
    apply_link_args(cfg, SimpleNamespace(udp_host="127.0.0.1"))
    cfg["motor_link"]["udp_port"] = esp.port
    link = make_links(cfg, legacy="udp")
    try:
        assert not link.dual and link.motor.status_timeout_s == 2.5
        assert wait_until(link, lambda: link.link_ok)
        run(link, Command(60, 40, True, light=30), 0.3)
        assert (esp.dev.left, esp.dev.right, esp.dev.conveyor, esp.dev.light) == (60, 40, True, 30)
        assert link.telemetry["vbat"] == 12.4
        esp.silent = True                            # старая ESP32 пропала: S через 2,5 с
        assert wait_until(link, lambda: not link.link_ok, timeout=4.0, cmd=Command(60, 40))
        assert link.lost_channels() == ["UDP"]
    finally:
        link.close()
        esp.stop()


def test_legacy_config_serial_only_esp32():
    cfg = cfg_copy()
    cfg["motor_link"]["type"] = "serial"
    cfg["telemetry_link"]["type"] = "none"
    cfg["telemetry_link"]["serial_port"] = "auto"
    link = make_links(cfg)                           # ESP32 нет — ищет её, но не падает
    try:
        assert not link.dual and link.motor.label == "ESP32" and link.gate
        assert not link.link_ok and link.lost_channels() == ["ESP32"]
        link.feed(b"T,43.6,51.1,0,15.0,nan,12.5\n")   # телеметрия старого режима читается как раньше
        assert link.telemetry["temp"] == 15.0 and link.link_ok
    finally:
        link.close()


def test_dry_run_never_gates():
    link = make_links(cfg_copy(), legacy="dry")
    assert isinstance(link, BoatLink) and isinstance(link.motor, DryRunMotorLink) and not link.gate
    assert link.send(Command(30, 30), force=True)    # "отправилось" (в никуда), без стопа


def test_alarm_reaches_esp32_and_hub_even_without_hub(boat):
    link, hub, esp = boat
    assert wait_until(link, lambda: link.link_ok)
    run(link, Command(0, 0, alarm=True), 0.3)
    assert esp.dev.alarm and hub.dev.alarm            # мигалка/зуммер на ESP32 и красный светодиод хаба
    hub.silent = True                                 # хаб пропал — тревога на ESP32 всё равно работает
    assert wait_until(link, lambda: not link.link_ok, timeout=2.5, cmd=Command(0, 0, alarm=True))
    run(link, Command(0, 0, alarm=False), 0.3)
    assert not esp.dev.alarm
