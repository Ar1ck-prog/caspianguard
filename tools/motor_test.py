"""Проверка моторов лодки без камеры: короткая программа движений + ответы контроллера.

Перед запуском:
  1) ПК подключён к Wi-Fi Control Hub (или ESP32);
  2) на Driver Station запущена программа CaspianGuard (INIT -> START);
  3) лодка стоит НА ПОДСТАВКЕ, винты не касаются стола и рук.

Запуск:
    .venv\\Scripts\\python.exe tools\\motor_test.py              # мощность 30%
    .venv\\Scripts\\python.exe tools\\motor_test.py --power 50
    .venv\\Scripts\\python.exe tools\\motor_test.py --host 127.0.0.1   # с виртуальным контроллером (tools\\fake_esp32.py)
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import load_config  # noqa: E402
from common.log import setup_logging  # noqa: E402
from vision.motor_link import UdpMotorLink  # noqa: E402
from vision.protocol import Command  # noqa: E402

log = setup_logging("motor_test")


def main() -> int:
    cfg = load_config()["motor_link"]
    ap = argparse.ArgumentParser(description="Проверка моторов")
    ap.add_argument("--host", default=cfg["udp_host"])
    ap.add_argument("--port", type=int, default=int(cfg["udp_port"]))
    ap.add_argument("--power", type=int, default=30, help="мощность, %% (по умолчанию 30)")
    args = ap.parse_args()
    p = max(5, min(100, args.power))

    steps = [
        ("ВПЕРЁД: оба винта должны толкать лодку вперёд", p, p),
        ("ПОВОРОТ НАЛЕВО: левый медленнее/назад", -p, p),
        ("ПОВОРОТ НАПРАВО", p, -p),
        ("НАЗАД", -p, -p),
    ]
    link = UdpMotorLink(args.host, args.port, send_hz=10)
    ok = True
    try:
        for title, l, r in steps:
            log.info("%s  (L=%d, R=%d) — 2 секунды", title, l, r)
            t_end = time.time() + 2.0
            while time.time() < t_end:
                link.send(Command(l, r))
                link.poll()
                time.sleep(0.02)
            st = link.last_status
            log.info("   ответ контроллера: %s", st if st else "НЕТ ОТВЕТА")
            if not link.link_ok:
                ok = False
            link.stop()
            time.sleep(1.0)
        log.info("Проверка failsafe: перестаю слать команды на 2 секунды — моторы должны остановиться сами")
        link.send(Command(p, p), force=True)
        time.sleep(2.0)
        link.poll()
        fs = bool(link.last_status and link.last_status.get("failsafe"))
        log.info("   failsafe сработал: %s", "ДА" if fs else "НЕТ (!)")
        ok = ok and fs
    except KeyboardInterrupt:
        log.info("Прервано")
    finally:
        link.close()
    if ok:
        log.info("ГОТОВО: связь есть, failsafe работает.")
        log.info("Если лодка ехала не туда — поменяй REVERSE_LEFT / REVERSE_RIGHT в CaspianGuardBoat.java.")
        return 0
    log.error("Контроллер не отвечает. Проверь: Wi-Fi Control Hub, программа CaspianGuard запущена (START), порт %d.",
              args.port)
    return 1


if __name__ == "__main__":
    sys.exit(main())
