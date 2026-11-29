"""Дообучение YOLO nano на нашем датасете (локально на RTX 5070).

Запуск:
    .venv\\Scripts\\python.exe training\\train.py               # полное обучение по config.yaml
    .venv\\Scripts\\python.exe training\\train.py --quick       # проверка: 1 эпоха на 5% данных
    .venv\\Scripts\\python.exe training\\train.py --resume      # продолжить прерванное обучение
    .venv\\Scripts\\python.exe training\\train.py --base models\\caspianguard.pt --name caspianguard_v2 --epochs 50
                                                               # дообучить готовую модель на новых данных

После обучения автоматически:
    1) лучшая модель копируется в models/caspianguard.pt
    2) запускается отчёт (training/evaluate.py) и экспорт (training/export.py)
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

from common.config import ROOT, load_config, resolve  # noqa: E402
from common.log import setup_logging  # noqa: E402

log = setup_logging("train")


def prepare_data_yaml(cfg: dict) -> Path:
    """data.yaml для обучения: обычные train-фото + подводные копии."""
    from training.underwater_aug import build

    merged = resolve(cfg["data"]["merged_dir"])
    src = merged / "data.yaml"
    if not src.exists():
        raise FileNotFoundError("Нет data/merged/data.yaml — сначала запусти data\\merge_datasets.py")
    n_uw = build(merged, cfg["training"]["underwater"], int(cfg["data"].get("seed", 42)))
    d = yaml.safe_load(src.read_text(encoding="utf-8"))
    d["train"] = ["images/train", "images/train_uw"] if n_uw else "images/train"
    out = merged / "data_train.yaml"
    out.write_text(yaml.safe_dump(d, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Обучение YOLO")
    ap.add_argument("--quick", action="store_true", help="быстрая проверка: 1 эпоха, 5%% данных")
    ap.add_argument("--resume", action="store_true", help="продолжить последнее обучение")
    ap.add_argument("--epochs", type=int, help="переопределить число эпох")
    ap.add_argument("--base", help="стартовая модель вместо training.base_model (например models\\caspianguard.pt)")
    ap.add_argument("--name", help="имя папки в runs/ вместо training.run_name")
    ap.add_argument("--no-post", action="store_true", help="не запускать отчёт и экспорт после обучения")
    args = ap.parse_args()

    import torch
    from ultralytics import YOLO

    cfg = load_config()
    t = cfg["training"]
    if str(t.get("device", 0)) != "cpu" and not torch.cuda.is_available():
        log.error("Видеокарта не найдена. Проверь: .venv\\Scripts\\python.exe setup\\check_gpu.py")
        return 1

    runs = ROOT / "runs"
    name = (args.name or t["run_name"]) + ("_quick" if args.quick else "")
    models_dir = resolve(t.get("models_dir", "models"))
    models_dir.mkdir(exist_ok=True)

    if args.resume:
        last = runs / name / "weights" / "last.pt"
        if not last.exists():
            log.error("Нечего продолжать: нет %s", last)
            return 1
        log.info("Продолжаю обучение с %s", last)
        # workers можно поменять при продолжении: меньше процессов = меньше оперативной памяти
        YOLO(str(last)).train(resume=True, workers=int(t["workers"]))
    else:
        data_yaml = prepare_data_yaml(cfg)
        base = resolve(args.base) if args.base else models_dir / t["base_model"]
        if args.base:
            # работаем с копией: models/caspianguard.pt перезапишется в конце обучения
            start = runs / name / "start.pt"
            start.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(base, start)
            base = start
        model = YOLO(str(base))  # если файла нет — Ultralytics сам скачает его в models/
        params = dict(
            data=str(data_yaml),
            epochs=1 if args.quick else (args.epochs or int(t["epochs"])),
            fraction=0.05 if args.quick else 1.0,
            patience=int(t["patience"]),
            imgsz=int(t["imgsz"]),
            batch=int(t["batch"]),
            workers=int(t["workers"]),
            device=t["device"],
            project=str(runs),
            name=name,
            exist_ok=True,
            seed=int(cfg["data"].get("seed", 42)),
            hsv_h=float(t["hsv_h"]),
            hsv_s=float(t["hsv_s"]),
            hsv_v=float(t["hsv_v"]),
            degrees=float(t["degrees"]),
            fliplr=float(t["fliplr"]),
            mosaic=float(t["mosaic"]),
            plots=True,
            verbose=False,
        )
        log.info("Старт обучения: %s, эпох %d, batch %d, imgsz %d",
                 base.name, params["epochs"], params["batch"], params["imgsz"])
        t0 = time.time()
        model.train(**params)
        log.info("Обучение заняло %.1f мин", (time.time() - t0) / 60)

    best = runs / name / "weights" / "best.pt"
    if not best.exists():
        log.error("Не найден %s — обучение не завершилось", best)
        return 1
    if args.quick:
        log.info("Быстрая проверка прошла. Модель: %s", best)
        return 0

    final = models_dir / "caspianguard.pt"
    shutil.copy2(best, final)
    log.info("Лучшая модель скопирована в %s", final)

    if not args.no_post:
        from training import evaluate, export
        evaluate.run(final)
        export.run(final)
    return 0


if __name__ == "__main__":  # обязательно на Windows: загрузчик данных запускает отдельные процессы
    sys.exit(main())
