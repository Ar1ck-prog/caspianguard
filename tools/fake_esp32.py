"""Виртуальная ESP32: ведёт себя как настоящая прошивка (протокол, failsafe, телеметрия, протечка, аккумулятор).

Связь — по UDP (настоящая ESP32 подключается USB-кабелем, а виртуальной кабель не нужен):
    окно 1:  .venv\\Scripts\\python.exe tools\\fake_esp32.py
    окно 2:  .venv\\Scripts\\python.exe -m vision.main --front видео.mp4 --link udp --udp-host 127.0.0.1

Проверка аварий:
    tools\\fake_esp32.py --leak 20     # через 20 секунд "протечка"
    tools\\fake_esp32.py --lowbat 30   # через 30 секунд аккумулятор "сел"
"""
from __future__ import annotations

import argparse
import math
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vision.protocol import parse_line  # noqa: E402

FAILSAFE_S = 1.0


def _f(v: float | None, nd: int) -> str:
    return "nan" if v is None else f"{v:.{nd}f}"


class FakeEsp32:
    def __init__(self, lat: float = 43.6460, lon: float = 51.1580):
        self.left = self.right = 0
        self.conveyor = False
        self.light = 0
        self.last_cmd = 0.0
        self.failsafe = True
        self.leak = False
        self.lowbat = False
        self.received = 0
        self.lat, self.lon = lat, lon
        self.temp, self.ph, self.vbat = 14.5, None, 12.4

    def handle(self, text: str, now: float) -> None:
        for line in text.splitlines():
            msg = parse_line(line)
            if msg is None or msg["type"] in ("T", "LEAK", "LOWBAT"):
                continue
            self.received += 1
            self.last_cmd = now
            if msg["type"] == "M":
                self.left, self.right = msg["left"], msg["right"]
            elif msg["type"] == "C":
                self.conveyor = msg["on"]
            elif msg["type"] == "L":
                self.light = msg["level"]
            elif msg["type"] == "S":
                self.left = self.right = 0
                self.conveyor = False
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
            print("\n!!! FAILSAFE: команд нет больше 1 секунды — моторы СТОП")

    def trigger_leak(self) -> bytes:
        self.leak = True
        self.left = self.right = 0
        self.conveyor = False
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


def main() -> int:
    ap = argparse.ArgumentParser(description="Виртуальная ESP32 (UDP)")
    ap.add_argument("--port", type=int, default=4210)
    ap.add_argument("--seconds", type=float, default=0, help="выйти через N секунд (0 = работать всегда)")
    ap.add_argument("--leak", type=float, default=0, help="имитировать протечку через N секунд")
    ap.add_argument("--lowbat", type=float, default=0, help="имитировать разряд аккумулятора через N секунд")
    args = ap.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", args.port))
    sock.settimeout(0.05)
    esp = FakeEsp32()
    peer = None
    t0 = time.time()
    t_tel = 0.0
    t_end = t0 + args.seconds if args.seconds else None
    print(f"Виртуальная ESP32 слушает UDP порт {args.port}. Ctrl+C — выход.")

    def send(data: bytes) -> None:
        if peer:
            try:
                sock.sendto(data, peer)
            except OSError:
                pass

    try:
        while t_end is None or time.time() < t_end:
            try:
                data, peer = sock.recvfrom(1024)
                esp.handle(data.decode("ascii", errors="ignore"), time.time())
            except (socket.timeout, ConnectionResetError):
                pass
            now = time.time()
            esp.tick(now)
            if args.leak and not esp.leak and now - t0 >= args.leak:
                send(esp.trigger_leak())
            if args.lowbat and not esp.lowbat and now - t0 >= args.lowbat:
                send(esp.trigger_lowbat())
            if peer and now - t_tel >= 1.0:
                t_tel = now
                send(esp.telemetry(now))
                print(f"\rL={esp.left:+4d} R={esp.right:+4d} конвейер={'ВКЛ ' if esp.conveyor else 'выкл'} "
                      f"свет={esp.light:3d}% failsafe={'ДА ' if esp.failsafe else 'нет'} "
                      f"протечка={'ДА!' if esp.leak else 'нет'} АКБ={esp.vbat:.1f}В принято={esp.received}   ",
                      end="", flush=True)
    except KeyboardInterrupt:
        pass
    print(f"\nВсего принято команд: {esp.received}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
