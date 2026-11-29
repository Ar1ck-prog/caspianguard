"""Замер скорости модели: сколько миллисекунд уходит на один кадр (без камер).

Запуск:
    Raspberry Pi:  .venv/bin/python tools/benchmark_model.py
    ПК:            .venv\\Scripts\\python.exe tools\\benchmark_model.py --device 0 --model models/caspianguard.pt

По умолчанию меряет обе NCNN-модели (вход 640 и 480), если они есть в models/.
Результат печатается и дописывается в logs/benchmark.log.
"""
from __future__ import annotations

import argparse
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import ROOT  # noqa: E402
from common.log import setup_logging  # noqa: E402

log = setup_logging("benchmark")

DEFAULT_MODELS = [("models/caspianguard_ncnn_model", 640), ("models/caspianguard_480_ncnn_model", 480)]


def cpu_temp() -> str:
    try:
        return subprocess.run(["vcgencmd", "measure_temp"], capture_output=True, text=True, timeout=3).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def bench(model_path: str, imgsz: int, device, n: int, track: bool) -> dict:
    import numpy as np
    from ultralytics import YOLO
    from ultralytics.utils import ASSETS

    from common.imageio import imread

    img = imread(ASSETS / "bus.jpg")
    if img is None:
        img = np.random.randint(0, 255, (480, 640, 3), np.uint8)
    m = YOLO(str(ROOT / model_path) if not Path(model_path).is_absolute() else model_path, task="detect")
    run = (lambda: m.track(img, persist=True, imgsz=imgsz, device=device, verbose=False)) if track \
        else (lambda: m.predict(img, imgsz=imgsz, device=device, verbose=False))
    for _ in range(5):  # прогрев
        run()
    ms = []
    for _ in range(n):
        t0 = time.perf_counter()
        run()
        ms.append((time.perf_counter() - t0) * 1000)
    ms.sort()
    return {"median": statistics.median(ms), "p90": ms[int(len(ms) * 0.9) - 1], "min": ms[0]}


def main() -> int:
    ap = argparse.ArgumentParser(description="Замер скорости модели")
    ap.add_argument("--model", action="append", help="путь к модели (можно несколько раз)")
    ap.add_argument("--imgsz", type=int, default=640)
    ap.add_argument("--device", default="cpu")
    ap.add_argument("-n", type=int, default=100, help="сколько кадров мерить")
    ap.add_argument("--track", action="store_true", help="мерить вместе с трекером ByteTrack (как в vision.main)")
    args = ap.parse_args()

    models = [(m, args.imgsz) for m in args.model] if args.model else \
        [(m, s) for m, s in DEFAULT_MODELS if (ROOT / m).exists()]
    if not models:
        log.error("Модели не найдены. Скопируй models/caspianguard_ncnn_model (tools/deploy_pi.ps1 делает это сам)")
        return 1
    device = int(args.device) if str(args.device).isdigit() else args.device
    log.info("Машина: %s %s, Python %s %s", platform.node(), platform.machine(), platform.python_version(), cpu_temp())
    for path, imgsz in models:
        r = bench(path, imgsz, device, args.n, args.track)
        log.info("%-38s вход %d: %.1f мс/кадр (медиана), p90 %.1f, мин %.1f  ->  до %.1f кадров/с на одну камеру",
                 path, imgsz, r["median"], r["p90"], r["min"], 1000 / r["median"])
    t = cpu_temp()
    if t:
        log.info("Температура процессора после замера: %s (выше 80'C Pi сбрасывает частоту — нужен радиатор/кулер)", t)
    return 0


if __name__ == "__main__":
    sys.exit(main())
