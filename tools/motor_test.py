"""Проверка лодки без камеры: моторы и конвейер (REV Control Hub), свет, тревога и датчики (ESP32).

Перед запуском:
  1) Control Hub: программа CaspianGuard запущена (INIT -> START), моторы left (порт 0), right (порт 1),
     collector (порт 2). Этот компьютер / Pi подключён к Wi-Fi хаба.
  2) ESP32 прошита (firmware/esp32) и подключена USB-кабелем к этому компьютеру (или к Pi).
  3) Лодка стоит НА ПОДСТАВКЕ, колёса / винты не касаются стола и рук.

Запуск (два канала, настройки из config.yaml: motor_link + telemetry_link):
    .venv\\Scripts\\python.exe tools\\motor_test.py                     # хаб 192.168.43.1 + ESP32 по USB, мощность 30%
    .venv\\Scripts\\python.exe tools\\motor_test.py --power 50
    .venv\\Scripts\\python.exe tools\\motor_test.py --port COM5         # если ESP32 не нашлась сама
    .venv\\Scripts\\python.exe tools\\motor_test.py --no-esp32          # только хаб (ESP32 ещё не прошита)
    .venv\\Scripts\\python.exe tools\\motor_test.py --hub 127.0.0.1 --esp32-udp 127.0.0.1:4211
                                                          # виртуальные хаб и ESP32 (tools\\fake_esp32.py --role both)
Старый режим (моторы на ESP32):
    .venv\\Scripts\\python.exe tools\\motor_test.py --link serial
    .venv\\Scripts\\python.exe tools\\motor_test.py --link udp --hub 127.0.0.1   # виртуальная ESP32 (fake_esp32.py)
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
from vision.motor_link import apply_link_args, make_links  # noqa: E402
from vision.protocol import Command  # noqa: E402

log = setup_logging("motor_test")


def fmt(t: dict | None, sensors: dict | None = None, hub_vbat: float | None = None) -> str:
    v = lambda x, unit="", nd=1: "нет" if x is None else f"{x:.{nd}f}{unit}"  # noqa: E731
    parts = []
    if t:
        gps = f"{t['lat']:.5f}, {t['lon']:.5f}" if t.get("lat") is not None else "нет спутников"
        parts.append(f"GPS {gps} | вода {v(t.get('temp'), ' °C')} | pH {v(t.get('ph'), '', 2)} | "
                     f"АКБ {v(t.get('vbat'), ' В', 2)} | протечка {'ДА!' if t.get('leak') else 'нет'}")
    else:
        parts.append("НЕТ ТЕЛЕМЕТРИИ ESP32")
    if sensors:
        hum = "/".join(v(sensors.get(f"hum{i}"), "", 0) for i in (1, 2, 3))
        gas = "/".join(v(sensors.get(f"gas{i}"), "", 2) for i in (1, 2))
        water = "/".join(v(sensors.get(f"water{i}"), "", 2) for i in (1, 2, 3))
        s = f"влажность {hum} % | газ {gas} В | water {water} В"
        if sensors.get("hopper_pct") is not None:
            s += f" | бункер {sensors['hopper_pct']:.0f} %"
        parts.append(s)
    if hub_vbat is not None:
        parts.append(f"АКБ хаба {hub_vbat:.2f} В")
    return " || ".join(parts)


def run_for(link, cmd: Command, seconds: float) -> None:
    t_end = time.time() + seconds
    while time.time() < t_end:
        link.send(cmd)
        link.poll()
        time.sleep(0.02)


def main() -> int:
    cfg = load_config()
    ap = argparse.ArgumentParser(description="Проверка лодки: моторы, конвейер, свет, датчики")
    ap.add_argument("--link", choices=["serial", "udp"], help="СТАРЫЙ режим: всё через один канал")
    ap.add_argument("--port", dest="serial_port", help="порт ESP32: COM5 / /dev/ttyUSB0 (по умолчанию — найти самому)")
    ap.add_argument("--hub", "--host", dest="udp_host", help="адрес Control Hub (по умолчанию из config.yaml)")
    ap.add_argument("--esp32-udp", metavar="HOST[:PORT]", help="виртуальная ESP32 по UDP, например 127.0.0.1:4211")
    ap.add_argument("--no-esp32", action="store_true", help="только хаб: ESP32 ещё не подключена")
    ap.add_argument("--power", type=int, default=30, help="мощность моторов, %% (по умолчанию 30)")
    args = ap.parse_args()
    p = max(5, min(100, args.power))
    apply_link_args(cfg, args)
    if args.no_esp32:
        cfg["telemetry_link"]["type"] = "none"
        if not args.link:
            args.link = "udp"      # один канал — хаб; правило "нет T от хаба > 2,5 с = стоп" остаётся
    link = make_links(cfg, legacy=args.link)

    def status() -> str:
        return fmt(link.telemetry if link.telem_ok else None, link.sensors, link.hub_vbat)

    try:
        log.info("Жду ответ от %s (до 5 с)...", link.name)
        t_end = time.time() + 5
        while time.time() < t_end and not link.link_ok:
            link.send(Command(0, 0))   # пока связи нет, уйдёт S — хаб узнает наш адрес и начнёт отвечать
            link.poll()
            time.sleep(0.05)
        if not link.link_ok:
            for ch in link.lost_channels():
                if ch == "Control Hub" or (ch == "UDP" and not link.dual):
                    log.error("Хаб молчит. Проверь: программа CaspianGuard на Driver Station запущена (INIT -> START), "
                              "этот компьютер в Wi-Fi хаба, адрес %s.", cfg["motor_link"]["udp_host"])
                else:
                    log.error("ESP32 молчит. Проверь: USB-кабель с данными, прошивку, порт (--port COM5). "
                              "Проверить только хаб: --no-esp32")
            return 1
        log.info("Связь есть. %s", status())
        if link.leak or link.lowbat:
            log.error("ESP32 в аварии (%s) — моторы не поедут. Устрани причину и перезагрузи ESP32 (кнопка EN).",
                      "ПРОТЕЧКА" if link.leak else "АККУМУЛЯТОР")
            return 1

        steps = [
            ("ВПЕРЁД: оба колеса толкают лодку вперёд", Command(p, p)),
            ("ПОВОРОТ НАЛЕВО: левое назад, правое вперёд", Command(-p, p)),
            ("ПОВОРОТ НАПРАВО", Command(p, -p)),
            ("НАЗАД", Command(-p, -p)),
            ("КОНВЕЙЕР ВКЛ (хаб, порт 2 collector; моторы стоят)", Command(0, 0, collector=True)),
            ("ПОДВОДНЫЙ СВЕТ 50% (ESP32)", Command(0, 0, light=50)),
            ("ТРЕВОГА: мигалка и зуммер (ESP32), красный светодиод хаба", Command(0, 0, alarm=True)),
        ]
        for title, cmd in steps:
            log.info("%s — 2 секунды", title)
            run_for(link, cmd, 2.0)
            log.info("   %s", status())
            if not link.link_ok:
                log.error("   Связь пропала (%s) — на хаб ушёл S", ", ".join(link.lost_channels()))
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
    log.info("ГОТОВО. Колесо крутилось не в ту сторону — поменяй REVERSE_LEFT / REVERSE_RIGHT в программе хаба "
             "(старый режим: INVERT_LEFT / INVERT_RIGHT в прошивке ESP32).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
