"""Виртуальный ESP32: принимает команды по UDP так же, как настоящая прошивка.

Нужен, чтобы проверить программу зрения без лодки:
    окно 1:  .venv\\Scripts\\python.exe tools\\fake_esp32.py
    окно 2:  .venv\\Scripts\\python.exe -m vision.main --front видео.mp4   (в config.yaml: udp_host: 127.0.0.1)
или проще:  .venv\\Scripts\\python.exe -m vision.main ... и в config.yaml поставить udp_host: 127.0.0.1

Показывает текущие команды, срабатывание failsafe (нет команд > 1 с) и отвечает статусом "ST,...".
"""
from __future__ import annotations

import argparse
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vision.protocol import parse_line  # noqa: E402

FAILSAFE_S = 1.0


class FakeEsp32:
    def __init__(self):
        self.left = self.right = 0
        self.collector = self.alarm = False
        self.last_cmd = 0.0
        self.failsafe = True
        self.received = 0

    def handle(self, text: str, now: float) -> None:
        for line in text.splitlines():
            msg = parse_line(line)
            if msg is None:
                continue
            self.received += 1
            self.last_cmd = now
            if msg["type"] == "M":
                self.left, self.right = msg["left"], msg["right"]
            elif msg["type"] == "C":
                self.collector = msg["on"]
            elif msg["type"] == "A":
                self.alarm = msg["on"]
            elif msg["type"] == "S":
                self.left = self.right = 0
                self.collector = False

    def tick(self, now: float) -> None:
        was = self.failsafe
        self.failsafe = now - self.last_cmd > FAILSAFE_S
        if self.failsafe:
            self.left = self.right = 0
            self.collector = False
        if self.failsafe and not was:
            print("\n!!! FAILSAFE: команд нет больше 1 секунды — моторы СТОП")

    def status(self) -> bytes:
        return (f"ST,{self.left},{self.right},{int(self.collector)},{int(self.alarm)},"
                f"{int(self.failsafe)}\n").encode()


def main() -> int:
    ap = argparse.ArgumentParser(description="Виртуальный ESP32 (UDP)")
    ap.add_argument("--port", type=int, default=4210)
    ap.add_argument("--seconds", type=float, default=0, help="выйти через N секунд (0 = работать всегда)")
    args = ap.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", args.port))
    sock.settimeout(0.05)
    esp = FakeEsp32()
    peer = None
    t_status = 0.0
    t_end = time.time() + args.seconds if args.seconds else None
    print(f"Виртуальный ESP32 слушает UDP порт {args.port}. Ctrl+C — выход.")
    try:
        while t_end is None or time.time() < t_end:
            try:
                data, peer = sock.recvfrom(1024)
                esp.handle(data.decode("ascii", errors="ignore"), time.time())
            except (socket.timeout, ConnectionResetError):
                pass
            now = time.time()
            esp.tick(now)
            if peer and now - t_status >= 0.5:
                t_status = now
                try:
                    sock.sendto(esp.status(), peer)
                except OSError:
                    pass
                print(f"\rL={esp.left:+4d} R={esp.right:+4d} сборщик={'ВКЛ ' if esp.collector else 'выкл'} "
                      f"тревога={'ВКЛ!' if esp.alarm else 'нет '} failsafe={'ДА ' if esp.failsafe else 'нет'} "
                      f"принято={esp.received}   ", end="", flush=True)
    except KeyboardInterrupt:
        pass
    print(f"\nВсего принято команд: {esp.received}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
