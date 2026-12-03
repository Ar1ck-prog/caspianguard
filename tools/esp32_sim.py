"""Симулятор ESP32 по Serial: притворяется настоящей платой, пока её нет.

Говорит тем же протоколом, что и прошивка firmware/esp32 (M, C, L, A, S, ? -> T, E, LEAK, LOWBAT, failsafe 1 с),
двигает фейковый GPS по командам моторам (старый режим) и "меряет" температуру воды, аккумулятор,
влажность, газ и water sensor.

1) На Raspberry Pi (или любом Linux) — БЕЗ проводов, через виртуальный порт:
       окно 1:  .venv/bin/python tools/esp32_sim.py                       # создаст порт /tmp/esp32_sim
       окно 2:  .venv/bin/python tools/fake_esp32.py --role hub           # виртуальный Control Hub на UDP :4210
       окно 3:  sudo -n systemctl stop caspianguard
                .venv/bin/python -m vision.main --mode onboard --serial-port /tmp/esp32_sim --udp-host 127.0.0.1 \\
                     --front видео.mp4 --under off --no-upload
       или:     .venv/bin/python tools/motor_test.py --port /tmp/esp32_sim --hub 127.0.0.1
   Старый режим (моторы на ESP32, хаб не нужен): добавь --link serial к vision.main / motor_test.

2) С ПК по настоящему проводу (USB-UART переходник ПК <-> переходник Pi, TX/RX крест-накрест, общий GND):
       .venv\\Scripts\\python.exe tools\\esp32_sim.py --port COM5
   а на Pi: --serial-port /dev/ttyUSB0
   На Windows без проводов можно сделать пару виртуальных портов программой com0com (COM10 <-> COM11).

Аварии для проверки:  --leak 20  (через 20 с протечка),  --lowbat 30  (через 30 с аккумулятор "сел").
"""
from __future__ import annotations

import argparse
import math
import os
import platform
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.fake_esp32 import FakeEsp32  # noqa: E402
from vision.gps import FakeGps  # noqa: E402

BANNER = (b"# === CaspianGuard ESP32 (BTS7960) === SIMULATOR\n"
          b"# leak: on, DS18B20: on, pH: off\n"
          b"# waiting for commands from Raspberry Pi...\n")


# ----------------------------------------------------------------------------- транспорт
class PtyPort:
    """Виртуальный последовательный порт (Linux/macOS): программа на Pi открывает его как обычный /dev/tty..."""

    def __init__(self, link: str):
        import pty  # noqa: F401  (только Unix)
        import tty

        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)            # без эха и преобразований — как настоящий USB-порт
        tty.setraw(self.master)
        os.set_blocking(self.master, False)
        self.name = os.ttyname(self.slave)
        self.link = link
        if link:
            try:
                if os.path.islink(link) or os.path.exists(link):
                    os.remove(link)
                os.symlink(self.name, link)
            except OSError as e:
                print(f"Не смог создать ссылку {link}: {e}. Используй порт {self.name}")
                self.link = ""

    def read(self) -> bytes:
        try:
            return os.read(self.master, 1024)
        except (BlockingIOError, OSError):
            return b""

    def write(self, data: bytes) -> None:
        try:
            os.write(self.master, data)
        except OSError:
            pass   # программа на той стороне ещё не открыла порт — не страшно

    def close(self) -> None:
        if self.link and os.path.islink(self.link):
            os.remove(self.link)
        os.close(self.master)
        os.close(self.slave)


class RealPort:
    """Настоящий порт: USB-UART переходник или виртуальная пара com0com на Windows."""

    def __init__(self, port: str, baud: int):
        import serial

        self.ser = serial.Serial(port, baud, timeout=0, write_timeout=0.5)
        self.name = port

    def read(self) -> bytes:
        return self.ser.read(self.ser.in_waiting or 0)

    def write(self, data: bytes) -> None:
        try:
            self.ser.write(data)
        except Exception:
            pass

    def close(self) -> None:
        self.ser.close()


# ----------------------------------------------------------------------------- "физика" платы
class Esp32Sim:
    """FakeEsp32 (протокол, failsafe, защёлки) + движущийся GPS, температура воды, разряд аккумулятора."""

    def __init__(self, start=(43.6460, 51.1580), gps_delay: float = 5.0, gps: bool = True):
        self.esp = FakeEsp32()
        self.gps = FakeGps(start, max_speed_mps=0.4)   # гребные колёса — медленно
        self.gps_delay = gps_delay
        self.gps_on = gps
        self.t0 = time.time()
        self.vbat = 12.6
        self._buf = ""

    def feed(self, data: bytes, now: float) -> list[bytes]:
        """Принять байты от Pi. Возвращает ответы, которые надо отправить сразу (диагностика)."""
        out = []
        self._buf += data.decode("ascii", errors="ignore")
        *lines, self._buf = self._buf.split("\n")
        if len(self._buf) > 64:
            self._buf = ""
        for line in lines:
            if line.strip() == "?":
                e = self.esp
                out.append((f"# diag: SIMULATOR leak={int(e.leak)} vbat={self.vbat:.2f} temp={e.temp:.2f} "
                            f"L={e.left} R={e.right} conv={int(e.conveyor)} light={e.light} "
                            f"failsafe={int(e.failsafe)} lowbat={int(e.lowbat)} alarm={int(e.alarm)}\n").encode())
            else:
                self.esp.handle(line, now)
        return out

    def step(self, now: float) -> None:
        e = self.esp
        e.tick(now)
        self.gps.update_motion(e.left, e.right)
        load = (abs(e.left) + abs(e.right)) / 200 + (0.3 if e.conveyor else 0)
        if not e.lowbat:
            self.vbat = max(11.0, self.vbat - 0.00002 * load)     # медленно садится под нагрузкой
        e.vbat = self.vbat - 0.25 * load                          # просадка под нагрузкой
        e.temp = 14.5 + 0.4 * math.sin((now - self.t0) / 90)
        has_fix = self.gps_on and now - self.t0 >= self.gps_delay
        e.lat, e.lon = (self.gps.lat, self.gps.lon) if has_fix else (None, None)


def main() -> int:
    ap = argparse.ArgumentParser(description="Симулятор ESP32 по Serial")
    ap.add_argument("--port", help="настоящий порт (COM5, /dev/ttyUSB0). Без него на Linux — виртуальный порт")
    ap.add_argument("--link", default="/tmp/esp32_sim", help="ссылка на виртуальный порт (Linux)")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--seconds", type=float, default=0, help="выйти через N секунд (0 = работать всегда)")
    ap.add_argument("--leak", type=float, default=0, help="имитировать протечку через N секунд")
    ap.add_argument("--lowbat", type=float, default=0, help="имитировать разряд аккумулятора через N секунд")
    ap.add_argument("--gps-delay", type=float, default=5, help="через сколько секунд 'найдутся спутники'")
    ap.add_argument("--no-gps", action="store_true", help="GPS без спутников (lat/lon = nan)")
    ap.add_argument("--quiet", action="store_true", help="не печатать строку состояния")
    args = ap.parse_args()

    if args.port:
        port = RealPort(args.port, args.baud)
    elif platform.system() == "Windows":
        print("На Windows нужен порт: --port COM5 (USB-UART переходник) или пара виртуальных портов com0com.")
        return 2
    else:
        port = PtyPort(args.link)
    shown = f"{port.name}" + (f"  (ссылка {port.link})" if getattr(port, "link", "") else "")
    print(f"Симулятор ESP32 на порту {shown}, {args.baud} бод. Ctrl+C — выход.")

    sim = Esp32Sim(gps_delay=args.gps_delay, gps=not args.no_gps)
    port.write(BANNER)
    t_end = time.time() + args.seconds if args.seconds else None
    t_tel = 0.0
    try:
        while t_end is None or time.time() < t_end:
            now = time.time()
            data = port.read()
            if data:
                for reply in sim.feed(data, now):
                    port.write(reply)
            sim.step(now)
            if args.leak and not sim.esp.leak and now - sim.t0 >= args.leak:
                port.write(sim.esp.trigger_leak())
            if args.lowbat and not sim.esp.lowbat and now - sim.t0 >= args.lowbat:
                sim.esp.trigger_lowbat()
                sim.vbat = 11.2
                port.write(b"LOWBAT\n")
            out = sim.esp.due(now)          # T раз в 1 с, E через 0,5 с после T (как прошивка)
            if out:
                port.write(out)
            if now - t_tel >= 1.0:
                t_tel = now
                if not args.quiet:
                    e = sim.esp
                    gps = f"{e.lat:.5f},{e.lon:.5f}" if e.lat is not None else "нет спутников"
                    print(f"\rL={e.left:+4d} R={e.right:+4d} конвейер={'ВКЛ ' if e.conveyor else 'выкл'} "
                          f"свет={e.light:3d}% failsafe={'ДА ' if e.failsafe else 'нет'} "
                          f"протечка={'ДА!' if e.leak else 'нет'} АКБ={e.vbat:5.2f}В GPS {gps} "
                          f"команд={e.received}   ", end="", flush=True)
            time.sleep(0.01)
    except KeyboardInterrupt:
        pass
    finally:
        port.close()
    print(f"\nВсего принято команд: {sim.esp.received}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
