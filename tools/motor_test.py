"""Проверка ESP32 без камеры: моторы, конвейер, свет и телеметрия (GPS, протечка, температура, pH, аккумулятор).

Перед запуском:
  1) ESP32 прошита (firmware/esp32) и подключена USB-кабелем к этому компьютеру (или к Pi);
  2) аккумулятор подключён к BTS7960, лодка стоит НА ПОДСТАВКЕ, винты не касаются стола и рук.

Запуск:
    .venv\\Scripts\\python.exe tools\\motor_test.py                  # ESP32 по USB, мощность 30%
    .venv\\Scripts\\python.exe tools\\motor_test.py --power 50
    .venv\\Scripts\\python.exe tools\\motor_test.py --port COM5      # если ESP32 не нашлась сама
    .venv\\Scripts\\python.exe tools\\motor_test.py --link udp       # виртуальная ESP32 (tools\\fake_esp32.py)
На Raspberry Pi:  .venv/bin/python tools/motor_test.py
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import load_config  # noqa: E402
from common.log import setup_logging  # noqa: E402
from vision.motor_link import make_link  # noqa: E402
from vision.protocol import Command  # noqa: E402

log = setup_logging("motor_test")


def fmt(t: dict | None) -> str:
    if not t:
        return "НЕТ ТЕЛЕМЕТРИИ"
    v = lambda x, unit="", nd=1: "нет" if x is None else f"{x:.{nd}f}{unit}"  # noqa: E731
    gps = f"{t['lat']:.5f}, {t['lon']:.5f}" if t.get("lat") is not None else "нет спутников"
    return (f"GPS {gps} | вода {v(t.get('temp'), ' °C')} | pH {v(t.get('ph'), '', 2)} | "
            f"АКБ {v(t.get('vbat'), ' В', 2)} | протечка {'ДА!' if t.get('leak') else 'нет'}")


def run_for(link, cmd: Command, seconds: float) -> None:
    t_end = time.time() + seconds
    while time.time() < t_end:
        link.send(cmd)
        link.poll()
        time.sleep(0.02)


def main() -> int:
    cfg = load_config()["motor_link"]
    ap = argparse.ArgumentParser(description="Проверка ESP32: моторы, конвейер, свет, датчики")
    ap.add_argument("--link", choices=["serial", "udp"], default="serial")
    ap.add_argument("--port", help="COM-порт / /dev/ttyUSB0 (по умолчанию — найти ESP32 самому)")
    ap.add_argument("--host", help="адрес для --link udp (по умолчанию из config.yaml)")
    ap.add_argument("--power", type=int, default=30, help="мощность моторов, %% (по умолчанию 30)")
    args = ap.parse_args()
    p = max(5, min(100, args.power))
    if args.port:
        cfg["serial_port"] = args.port
    if args.host:
        cfg["udp_host"] = args.host

    link = make_link(args.link, cfg)
    try:
        log.info("Жду телеметрию от ESP32 (до 5 с)...")
        t_end = time.time() + 5
        while time.time() < t_end and not link.link_ok:
            link.send(Command(0, 0))
            link.poll()
            time.sleep(0.05)
        if not link.link_ok:
            log.error("ESP32 молчит. Проверь: USB-кабель с данными, прошивку, порт (--port COM5).")
            return 1
        log.info("Связь есть. %s", fmt(link.telemetry))
        if link.leak or link.lowbat:
            log.error("ESP32 в аварии (%s) — моторы не поедут. Устрани причину и перезагрузи ESP32 (кнопка EN).",
                      "ПРОТЕЧКА" if link.leak else "АККУМУЛЯТОР")
            return 1

        steps = [
            ("ВПЕРЁД: оба винта толкают лодку вперёд", Command(p, p)),
            ("ПОВОРОТ НАЛЕВО: левый назад, правый вперёд", Command(-p, p)),
            ("ПОВОРОТ НАПРАВО", Command(p, -p)),
            ("НАЗАД", Command(-p, -p)),
            ("КОНВЕЙЕР ВКЛ (моторы стоят)", Command(0, 0, collector=True)),
            ("ПОДВОДНЫЙ СВЕТ 50%", Command(0, 0, light=50)),
        ]
        for title, cmd in steps:
            log.info("%s — 2 секунды", title)
            run_for(link, cmd, 2.0)
            log.info("   %s", fmt(link.telemetry))
            link.stop()
            run_for(link, Command(0, 0), 1.0)
        log.info("Проверка failsafe: молчу 2 секунды. Моторы должны остановиться САМИ через 1 с (смотри глазами).")
        run_for(link, Command(p, p), 1.0)
        time.sleep(2.0)
        link.poll()
    except KeyboardInterrupt:
        log.info("Прервано")
    finally:
        link.close()
    log.info("ГОТОВО. Если мотор крутился не в ту сторону — поменяй INVERT_LEFT / INVERT_RIGHT в прошивке.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
