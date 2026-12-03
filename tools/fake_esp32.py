"""Виртуальные устройства лодки по UDP: ESP32 (датчики) и REV Control Hub (моторы). Ведут себя как настоящие:
протокол, failsafe 1 с, телеметрия, протечка, аккумулятор.

Основная схема (два канала) на одном ПК, без железа:
    окно 1:  .venv\\Scripts\\python.exe tools\\fake_esp32.py --role both        # хаб :4210 + ESP32 :4211
    окно 2:  .venv\\Scripts\\python.exe tools\\motor_test.py --hub 127.0.0.1 --esp32-udp 127.0.0.1:4211
       или:  .venv\\Scripts\\python.exe -m vision.main --front видео.mp4 --udp-host 127.0.0.1 --esp32-udp 127.0.0.1:4211

Старый режим (всё через одну ESP32):
    окно 1:  .venv\\Scripts\\python.exe tools\\fake_esp32.py                    # ESP32 на UDP :4210
    окно 2:  .venv\\Scripts\\python.exe -m vision.main --front видео.mp4 --link udp --udp-host 127.0.0.1

Проверка аварий:
    --leak 20      через 20 секунд "протечка" (ESP32)
    --lowbat 30    через 30 секунд аккумулятор "сел" (ESP32)
    --die 15       через 15 секунд ESP32 "отключается" (молчит) — хаб должен получить S и остановиться
    --hub-die 15   то же для хаба
"""
from __future__ import annotations

import argparse
import math
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vision.protocol import parse_line  # noqa: E402

FAILSAFE_S = 1.0


def _f(v: float | None, nd: int) -> str:
    return "nan" if v is None else f"{v:.{nd}f}"


class FakeEsp32:
    """ESP32: в режиме двух каналов — датчики (T раз в 1 с, E через 0,5 с после T), в старом режиме — ещё и моторы."""

    PERIOD_S = 1.0          # T раз в секунду
    SENSOR_OFFSET_S = 0.5   # E — между строками T: ESP32 "подаёт голос" каждые 0,5 с

    def __init__(self, lat: float = 43.6460, lon: float = 51.1580):
        self.left = self.right = 0
        self.conveyor = False
        self.light = 0
        self.alarm = False
        self.last_cmd = 0.0
        self.failsafe = True
        self.leak = False
        self.lowbat = False
        self.received = 0
        self.stops = 0
        self.lat, self.lon = lat, lon
        self.temp, self.ph, self.vbat = 14.5, None, 12.4
        self.hum = [55.0, 58.0, None]          # третий DHT11 "не подключён"
        self.gas = [0.45, 0.52]
        self.water = [0.0, 0.0, None]
        self.hopper_pct: float | None = None   # HC-SR04 по умолчанию выключен
        self._next_t = 0.0
        self._next_e = 0.0

    def _apply(self, msg: dict) -> None:
        if msg["type"] == "M":
            self.left, self.right = msg["left"], msg["right"]
        elif msg["type"] == "C":
            self.conveyor = msg["on"]
        elif msg["type"] == "L":
            self.light = msg["level"]
        elif msg["type"] == "A":
            self.alarm = msg["on"]
        elif msg["type"] == "S":
            self.left = self.right = 0
            self.conveyor = False
            self.stops += 1

    def refreshes_failsafe(self, msg: dict) -> bool:
        return True

    def handle(self, text: str, now: float) -> None:
        for line in text.splitlines():
            msg = parse_line(line)
            if msg is None or msg["type"] in ("T", "E", "B", "LEAK", "LOWBAT"):
                continue
            self.received += 1
            if self.refreshes_failsafe(msg):
                self.last_cmd = now
            self._apply(msg)
        if self.leak or self.lowbat:      # "защёлка", как в прошивке
            self.left = self.right = 0
            self.conveyor = False
            if self.lowbat:
                self.light = 0

    def tick(self, now: float) -> None:
        was = self.failsafe
        self.failsafe = now - self.last_cmd > FAILSAFE_S
        if self.failsafe:
            self.left = self.right = 0
            self.conveyor = False
        if self.failsafe and not was:
            print(f"\n!!! {self.__class__.__name__} FAILSAFE: команд нет больше 1 секунды — моторы СТОП")

    def trigger_leak(self) -> bytes:
        self.leak = True
        self.left = self.right = 0
        self.conveyor = False
        self.water[0] = 2.9
        print("\n!!! ПРОТЕЧКА (имитация)")
        return b"LEAK\n"

    def trigger_lowbat(self) -> bytes:
        self.lowbat = True
        self.vbat = 11.2
        self.left = self.right = 0
        self.conveyor = False
        self.light = 0
        print("\n!!! АККУМУЛЯТОР РАЗРЯЖЕН (имитация)")
        return b"LOWBAT\n"

    def telemetry(self, now: float) -> bytes:
        temp = self.temp + 0.3 * math.sin(now / 60)   # чуть "гуляет", как настоящая
        out = (f"T,{_f(self.lat, 6)},{_f(self.lon, 6)},{int(self.leak)},{_f(temp, 2)},"
               f"{_f(self.ph, 2)},{_f(self.vbat, 2)}\n")
        if self.leak:
            out += "LEAK\n"
        if self.lowbat:
            out += "LOWBAT\n"
        return out.encode()

    # старое имя (тесты/совместимость)
    status = telemetry

    def sensor_line(self, now: float) -> bytes:
        g = [None if v is None else v + 0.03 * math.sin(now / 7 + i) for i, v in enumerate(self.gas)]
        vals = [_f(h, 0) for h in self.hum] + [_f(v, 2) for v in g] + [_f(w, 2) for w in self.water]
        out = "E," + ",".join(vals) + "\n"
        if self.hopper_pct is not None:
            out += f"B,{self.hopper_pct:.0f},{30 - 0.25 * self.hopper_pct:.1f}\n"
        return out.encode()

    def due(self, now: float) -> bytes:
        """Что "плата" должна отправить сейчас (по своему расписанию)."""
        out = b""
        if now >= self._next_t:
            self._next_t = now + self.PERIOD_S
            self._next_e = now + self.SENSOR_OFFSET_S
            out += self.telemetry(now)
        elif self._next_e and now >= self._next_e:
            self._next_e = 0.0
            out += self.sensor_line(now)
        return out

    def status_text(self) -> str:
        return (f"ESP32: свет={self.light:3d}% тревога={'ВКЛ' if self.alarm else 'выкл'} "
                f"протечка={'ДА!' if self.leak else 'нет'} АКБ={self.vbat:.1f}В принято={self.received}")


class FakeHub(FakeEsp32):
    """REV Control Hub с программой firmware/control_hub/CaspianGuardBoat.java.

    Как в Java: failsafe продлевают только M и S; L игнорирует; A — тревога (мигает красным);
    ответ T,nan,nan,0,nan,nan,<АКБ хаба> раз в 0,5 с тому, кто прислал последний пакет.
    """

    PERIOD_S = 0.5

    def __init__(self):
        super().__init__(lat=None, lon=None)
        self.vbat = 12.8

    def refreshes_failsafe(self, msg: dict) -> bool:
        return msg["type"] in ("M", "S")

    def _apply(self, msg: dict) -> None:
        if msg["type"] != "L":          # подводного света у хаба нет
            super()._apply(msg)

    def telemetry(self, now: float) -> bytes:
        return f"T,nan,nan,0,nan,nan,{self.vbat:.2f}\n".encode()

    def due(self, now: float) -> bytes:
        if now >= self._next_t:
            self._next_t = now + self.PERIOD_S
            return self.telemetry(now)
        return b""

    def status_text(self) -> str:
        return (f"ХАБ: L={self.left:+4d} R={self.right:+4d} конвейер={'ВКЛ ' if self.conveyor else 'выкл'} "
                f"failsafe={'ДА ' if self.failsafe else 'нет'} S={self.stops} принято={self.received}")


class UdpDevice(threading.Thread):
    """Виртуальное устройство на UDP-порту (можно запускать в потоке — так делают тесты)."""

    def __init__(self, dev: FakeEsp32, port: int, host: str = "0.0.0.0"):
        super().__init__(daemon=True, name=f"fake-{dev.__class__.__name__}")
        self.dev = dev
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((host, port))
        self.port = self.sock.getsockname()[1]
        self.sock.settimeout(0.01)
        self.peer = None
        self.silent = False             # True — "отключили": не отвечает и не принимает
        self._stop_ev = threading.Event()

    def send(self, data: bytes) -> None:
        if self.peer and data and not self.silent:
            try:
                self.sock.sendto(data, self.peer)
            except OSError:
                pass

    def step(self) -> None:
        try:
            data, peer = self.sock.recvfrom(1024)
            if not self.silent:
                self.peer = peer
                self.dev.handle(data.decode("ascii", errors="ignore"), time.time())
        except (socket.timeout, ConnectionResetError, OSError):
            pass
        now = time.time()
        self.dev.tick(now)
        if self.peer:
            self.send(self.dev.due(now))

    def run(self) -> None:
        while not self._stop_ev.is_set():
            self.step()
        self.sock.close()

    def stop(self) -> None:
        self._stop_ev.set()
        self.join(timeout=1)


def main() -> int:
    ap = argparse.ArgumentParser(description="Виртуальные ESP32 и REV Control Hub (UDP)")
    ap.add_argument("--role", choices=["esp32", "hub", "both"], default="esp32",
                    help="esp32 — плата датчиков (старый режим: и моторы); hub — Control Hub; both — оба сразу")
    ap.add_argument("--port", type=int, default=4210, help="порт (для both — порт хаба)")
    ap.add_argument("--esp32-port", type=int, default=4211, help="порт ESP32 при --role both")
    ap.add_argument("--seconds", type=float, default=0, help="выйти через N секунд (0 = работать всегда)")
    ap.add_argument("--leak", type=float, default=0, help="имитировать протечку через N секунд")
    ap.add_argument("--lowbat", type=float, default=0, help="имитировать разряд аккумулятора через N секунд")
    ap.add_argument("--die", type=float, default=0, help="ESP32 замолкает через N секунд")
    ap.add_argument("--hub-die", type=float, default=0, help="хаб замолкает через N секунд")
    ap.add_argument("--hopper", type=float, default=None, help="включить имитацию HC-SR04: заполнение бункера, %%")
    args = ap.parse_args()

    devices: list[UdpDevice] = []
    esp = hub = None
    if args.role in ("hub", "both"):
        hub = UdpDevice(FakeHub(), args.port)
        devices.append(hub)
    if args.role in ("esp32", "both"):
        e = FakeEsp32()
        e.hopper_pct = args.hopper
        esp = UdpDevice(e, args.esp32_port if args.role == "both" else args.port)
        devices.append(esp)
    for d in devices:
        print(f"{d.dev.__class__.__name__} слушает UDP порт {d.port}")
    print("Ctrl+C — выход.")

    t0 = time.time()
    t_end = t0 + args.seconds if args.seconds else None
    t_print = 0.0
    try:
        while t_end is None or time.time() < t_end:
            for d in devices:
                d.step()
            now = time.time()
            if esp:
                e = esp.dev
                if args.leak and not e.leak and now - t0 >= args.leak:
                    esp.send(e.trigger_leak())
                if args.lowbat and not e.lowbat and now - t0 >= args.lowbat:
                    esp.send(e.trigger_lowbat())
                if args.die and not esp.silent and now - t0 >= args.die:
                    esp.silent = True
                    print("\n!!! ESP32 замолчала (имитация обрыва USB)")
            if hub and args.hub_die and not hub.silent and now - t0 >= args.hub_die:
                hub.silent = True
                print("\n!!! Хаб замолчал (имитация обрыва Wi-Fi)")
            if now - t_print >= 1.0:
                t_print = now
                print("\r" + " | ".join(d.dev.status_text() for d in devices) + "   ", end="", flush=True)
    except KeyboardInterrupt:
        pass
    print("\nВсего принято команд: " + ", ".join(f"{d.dev.__class__.__name__} {d.dev.received}" for d in devices))
    for d in devices:
        d.sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
