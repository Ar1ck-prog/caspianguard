"""GPS: от ESP32 (основной вариант — NEO-6M подключён к ESP32), NEO-6M напрямую через pyserial,
или фейковые координаты у берега Актау (испытания без лодки).

NEO-6M по умолчанию шлёт строки вида:
    $GPRMC,123519,A,4338.760,N,05109.480,E,0.5,054.7,281126,,,A*hh
Мы читаем RMC (координаты, скорость) и GGA (число спутников). Контрольная сумма проверяется.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass

log = logging.getLogger("gps")


@dataclass
class GpsFix:
    lat: float | None = None
    lon: float | None = None
    fix: bool = False
    sats: int = 0
    speed_mps: float = 0.0
    ts: float = 0.0
    source: str = "none"


# ----------------------------------------------------------------------------- разбор NMEA
def nmea_checksum_ok(line: str) -> bool:
    line = line.strip()
    if not line.startswith("$") or "*" not in line:
        return False
    body, _, cs = line[1:].partition("*")
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    try:
        return calc == int(cs[:2], 16)
    except ValueError:
        return False


def _coord(value: str, hemi: str) -> float | None:
    """'4338.760','N' -> 43.6460 (формат NMEA: градусы и минуты ГГММ.ммм)."""
    if not value or not hemi:
        return None
    v = float(value)
    deg = int(v // 100)
    res = deg + (v - deg * 100) / 60
    return -res if hemi in ("S", "W") else res


def parse_nmea(line: str, fix: GpsFix) -> bool:
    """Обновляет fix по строке NMEA. True — если строка понята."""
    if not nmea_checksum_ok(line):
        return False
    parts = line.strip().split("*")[0].split(",")
    kind = parts[0][3:]  # $GPRMC / $GNRMC -> RMC
    try:
        if kind == "RMC" and len(parts) >= 8:
            fix.fix = parts[2] == "A"
            if fix.fix:
                fix.lat, fix.lon = _coord(parts[3], parts[4]), _coord(parts[5], parts[6])
                fix.speed_mps = float(parts[7] or 0) * 0.514444  # узлы -> м/с
            fix.ts = time.time()
            return True
        if kind == "GGA" and len(parts) >= 8:
            fix.sats = int(parts[7] or 0)
            if parts[6] not in ("", "0") and parts[2]:
                fix.lat, fix.lon = _coord(parts[2], parts[3]), _coord(parts[4], parts[5])
            return True
    except (ValueError, IndexError):
        return False
    return False


class SerialGps(threading.Thread):
    def __init__(self, port: str, baud: int = 9600):
        super().__init__(daemon=True, name="gps")
        self.port, self.baud = port, baud
        self._fix = GpsFix(source="gps")
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def run(self) -> None:
        import serial

        while not self._stop.is_set():
            try:
                with serial.Serial(self.port, self.baud, timeout=1) as ser:
                    log.info("GPS: читаю %s", self.port)
                    while not self._stop.is_set():
                        line = ser.readline().decode("ascii", errors="ignore")
                        if line:
                            with self._lock:
                                parse_nmea(line, self._fix)
            except Exception as e:
                log.warning("GPS (%s): %s — повтор через 5 с", self.port, e)
                time.sleep(5)

    def get(self) -> GpsFix:
        with self._lock:
            f = GpsFix(**self._fix.__dict__)
        if time.time() - f.ts > 5:  # давно нет данных — считаем, что координат нет
            f.fix = False
        return f

    def update_motion(self, *_):  # у настоящего GPS не нужно
        pass

    def stop(self) -> None:
        self._stop.set()


class Esp32Gps:
    """GPS подключён к ESP32 (UART2, пины 16/17): координаты приходят в телеметрии T раз в секунду."""

    def __init__(self, link):
        self.link = link   # vision.motor_link.MotorLink

    def get(self) -> GpsFix:
        t = getattr(self.link, "telemetry", None)
        ts = getattr(self.link, "telemetry_ts", 0.0)
        if not t or t.get("lat") is None or t.get("lon") is None or time.time() - ts > 5:
            return GpsFix(source="esp32")
        return GpsFix(t["lat"], t["lon"], True, 0, 0.0, ts, "esp32")

    def update_motion(self, *_):
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class FakeGps:
    """Фейковый GPS: лодка "плывёт" от берега Актау согласно командам моторам (для режима shore)."""

    def __init__(self, start: tuple[float, float], max_speed_mps: float = 0.6):
        self.lat, self.lon = float(start[0]), float(start[1])
        self.heading = 250.0  # градусы: от берега в море (на запад-юго-запад)
        self.max_speed = max_speed_mps
        self._t = time.time()
        self.speed = 0.0

    def update_motion(self, left: int, right: int) -> None:
        now = time.time()
        dt, self._t = min(1.0, now - self._t), now
        self.speed = (left + right) / 200 * self.max_speed
        self.heading = (self.heading + (left - right) / 100 * 40 * dt) % 360  # до 40 град/с
        d = self.speed * dt
        self.lat += d * math.cos(math.radians(self.heading)) / 111_320
        self.lon += d * math.sin(math.radians(self.heading)) / (111_320 * math.cos(math.radians(self.lat)))

    def get(self) -> GpsFix:
        return GpsFix(self.lat, self.lon, True, 8, abs(self.speed), time.time(), "fake")

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass
