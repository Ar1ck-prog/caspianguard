"""Экспорт обученной модели в ONNX (универсальный) и NCNN (быстрый на Raspberry Pi 5).

Запуск:
    .venv\\Scripts\\python.exe training\\export.py                 # models/caspianguard.pt
    .venv\\Scripts\\python.exe training\\export.py --model runs\\...\\best.pt

Результат рядом с моделью: models/caspianguard.onnx и папка models/caspianguard_ncnn_model/
Каждый экспорт проверяется: модель загружается и делает предсказание на тестовом фото.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import load_config, resolve  # noqa: E402
from common.imageio import IMAGE_EXTS  # noqa: E402
from common.log import setup_logging  # noqa: E402

log = setup_logging("export")


def run(model_path: Path | str | None = None, imgsz: int | None = None) -> dict[str, str]:
    from ultralytics import YOLO

    cfg = load_config()
    t = cfg["training"]
    model_path = Path(model_path or resolve(t.get("models_dir", "models")) / "caspianguard.pt")
    imgsz = int(imgsz or t["imgsz"])
    val_dir = resolve(cfg["data"]["merged_dir"]) / "images" / "val"
    sample = next((p for p in sorted(val_dir.iterdir()) if p.suffix.lower() in IMAGE_EXTS), None) \
        if val_dir.is_dir() else None

    out = {}
    for fmt in t.get("export_formats", ["onnx", "ncnn"]):
        log.info("Экспорт в %s...", fmt.upper())
        path = YOLO(str(model_path)).export(format=fmt, imgsz=imgsz, device="cpu", verbose=False)
        out[fmt] = str(path)
        if sample is not None:  # проверка: экспортированная модель реально работает
            m = YOLO(str(path), task="detect")
            m.predict(str(sample), imgsz=imgsz, device="cpu", verbose=False)  # прогрев
            t0 = time.perf_counter()
            r = m.predict(str(sample), imgsz=imgsz, device="cpu", verbose=False)[0]
            log.info("  %s работает: %d объектов на тестовом фото, %.0f мс на процессоре ПК",
                     fmt.upper(), len(r.boxes), (time.perf_counter() - t0) * 1000)
        log.info("  сохранено: %s", path)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Экспорт модели")
    ap.add_argument("--model", help="путь к .pt (по умолчанию models/caspianguard.pt)")
    ap.add_argument("--imgsz", type=int, help="размер входа (по умолчанию как при обучении; для Pi можно 480)")
    args = ap.parse_args()
    run(args.model, args.imgsz)
    return 0


if __name__ == "__main__":
    sys.exit(main())
