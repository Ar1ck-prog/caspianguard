"""Авторазметка твоих фото: сам находит мусор/людей и сохраняет рамки в формате YOLO.

Основной способ — YOLO-World локально на видеокарте (без интернета, бесплатно).
Запасной — Gemini API (нужен GEMINI_API_KEY в .env и интернет).

Запуск:
    .venv\\Scripts\\python.exe tools\\autolabel.py                         # фото из data/my_photos
    .venv\\Scripts\\python.exe tools\\autolabel.py --input D:\\фото_с_берега
    .venv\\Scripts\\python.exe tools\\autolabel.py --backend gemini

Результат: data/autolabeled/images + data/autolabeled/labels.
Дальше ОБЯЗАТЕЛЬНО проверь разметку:  .venv\\Scripts\\python.exe tools\\review.py
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2  # noqa: E402
import requests  # noqa: E402

from common.config import env, load_config, resolve  # noqa: E402
from common.imageio import imread, list_images  # noqa: E402
from common.log import setup_logging  # noqa: E402
from common.yolo_labels import Box, write_labels  # noqa: E402

log = setup_logging("autolabel")


# ----------------------------------------------------------------------------- YOLO-World
class YoloWorldLabeler:
    name = "yoloworld"

    PERSON = "person_in_water"

    def __init__(self, acfg: dict, classes: list[str]):
        import torch
        from ultralytics import YOLO, YOLOWorld

        if not torch.cuda.is_available():
            log.warning("CUDA недоступна — YOLO-World будет работать на процессоре (медленно)")
        self.device = 0 if torch.cuda.is_available() else "cpu"
        self.prompts: list[str] = []
        self.prompt_cls: list[int] = []
        for ci, c in enumerate(classes):
            if c == self.PERSON:
                continue  # людей ищет отдельная модель (см. ниже)
            for p in acfg.get("prompts", {}).get(c, [c.replace("_", " ")]):
                self.prompts.append(p)
                self.prompt_cls.append(ci)
        weights_dir = resolve("models")
        weights_dir.mkdir(exist_ok=True)
        self.model = YOLOWorld(str(weights_dir / acfg.get("yoloworld_model", "yolov8l-worldv2.pt")))
        self.model.set_classes(self.prompts)
        self.conf = float(acfg.get("conf", 0.05))
        self.iou = float(acfg.get("iou", 0.5))
        self.imgsz = int(acfg.get("imgsz", 960))

        self.person_cls = classes.index(self.PERSON) if self.PERSON in classes else None
        self.person_model = None
        if self.person_cls is not None and acfg.get("person_model"):
            self.person_model = YOLO(str(weights_dir / acfg["person_model"]))
            self.person_conf = float(acfg.get("person_conf", 0.35))
        log.info("YOLO-World готов, подсказок: %d, поиск людей: %s, устройство: %s",
                 len(self.prompts), "да" if self.person_model else "нет", self.device)

    def label(self, img) -> list[Box]:
        h, w = img.shape[:2]
        r = self.model.predict(img, conf=self.conf, iou=self.iou, imgsz=self.imgsz,
                               agnostic_nms=True, device=self.device, verbose=False)[0]
        boxes = []
        for (x1, y1, x2, y2), k in zip(r.boxes.xyxy.tolist(), r.boxes.cls.tolist()):
            boxes.append(Box.from_xyxy(self.prompt_cls[int(k)], x1, y1, x2, y2, w, h))
        if self.person_model is not None:
            rp = self.person_model.predict(img, conf=self.person_conf, imgsz=self.imgsz, classes=[0],
                                           device=self.device, verbose=False)[0]  # COCO класс 0 = person
            for x1, y1, x2, y2 in rp.boxes.xyxy.tolist():
                boxes.append(Box.from_xyxy(self.person_cls, x1, y1, x2, y2, w, h))
        return boxes


# ----------------------------------------------------------------------------- наша модель
class TrainedLabeler:
    """Наша обученная модель (этап 2). На фото с воды она точнее YOLO-World — классы те же."""
    name = "trained"

    def __init__(self, acfg: dict, classes: list[str]):
        import torch
        from ultralytics import YOLO

        path = resolve(acfg.get("trained_model", "models/caspianguard.pt"))
        if not path.exists():
            raise FileNotFoundError(f"нет обученной модели {path} (сначала этап 2: training\\train.py)")
        self.model = YOLO(str(path))
        if list(self.model.names.values()) != classes:
            raise ValueError("классы модели не совпадают с config.yaml — переобучи модель")
        self.device = 0 if torch.cuda.is_available() else "cpu"
        self.conf = float(acfg.get("trained_conf", 0.25))
        self.imgsz = int(acfg.get("imgsz", 960))
        log.info("Разметка нашей моделью %s (порог %.2f)", path.name, self.conf)

    def label(self, img) -> list[Box]:
        h, w = img.shape[:2]
        r = self.model.predict(img, conf=self.conf, imgsz=self.imgsz, device=self.device, verbose=False)[0]
        return [Box.from_xyxy(int(k), *xyxy, w, h) for xyxy, k in zip(r.boxes.xyxy.tolist(), r.boxes.cls.tolist())]


# ----------------------------------------------------------------------------- Gemini
class GeminiLabeler:
    name = "gemini"
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def __init__(self, acfg: dict, classes: list[str]):
        self.key = env("GEMINI_API_KEY")
        self.model = acfg.get("gemini_model", "gemini-flash-latest")
        self.classes = classes
        hints = "; ".join(f"{c} = {', '.join(acfg.get('prompts', {}).get(c, [c]))}" for c in classes)
        self.prompt = (
            "You label images for a trash-collecting boat. Detect every visible object of these classes "
            f"(class = examples): {hints}. Do not label natural objects (wood, algae, fish, foam, waves). "
            'Return ONLY a JSON list like [{"label": "bottle", "box_2d": [ymin, xmin, ymax, xmax]}] '
            "with coordinates normalized to 0-1000. Return [] if nothing is found."
        )

    def label(self, img) -> list[Box]:
        h, w = img.shape[:2]
        scale = 1024 / max(h, w)
        small = cv2.resize(img, (int(w * scale), int(h * scale))) if scale < 1 else img
        ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 88])
        body = {
            "contents": [{"parts": [
                {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(buf.tobytes()).decode()}},
                {"text": self.prompt},
            ]}],
            "generationConfig": {"temperature": 0, "response_mime_type": "application/json"},
        }
        for attempt in range(5):
            r = requests.post(self.URL.format(model=self.model), json=body, timeout=120,
                              headers={"x-goog-api-key": self.key})
            if r.status_code in (429, 500, 503):  # лимит запросов или сервер занят — подождать
                wait = 10 * (attempt + 1)
                log.warning("Gemini ответил %d, жду %d с", r.status_code, wait)
                time.sleep(wait)
                continue
            r.raise_for_status()
            break
        else:
            raise RuntimeError("Gemini не отвечает")
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        text = re.sub(r"^```(json)?|```$", "", text.strip(), flags=re.M)
        boxes = []
        for obj in json.loads(text or "[]"):
            label = str(obj.get("label", "")).strip().lower()
            if label not in self.classes or len(obj.get("box_2d", [])) != 4:
                continue
            y1, x1, y2, x2 = (float(v) / 1000 for v in obj["box_2d"])
            b = Box.from_xyxy(self.classes.index(label), x1 * w, y1 * h, x2 * w, y2 * h, w, h)
            if b.w > 0.003 and b.h > 0.003:
                boxes.append(b)
        return boxes


def make_labeler(kind: str, acfg: dict, classes: list[str]):
    return {"trained": TrainedLabeler, "yoloworld": YoloWorldLabeler, "gemini": GeminiLabeler}[kind](acfg, classes)


def main() -> int:
    cfg = load_config()
    acfg, dcfg, classes = cfg["autolabel"], cfg["data"], cfg["classes"]

    ap = argparse.ArgumentParser(description="Авторазметка фото")
    ap.add_argument("--input", default=dcfg["my_photos_dir"], help="папка с фото (ищет и в подпапках)")
    ap.add_argument("--backend", default=acfg.get("backend", "auto"),
                    choices=["auto", "trained", "yoloworld", "gemini"])
    ap.add_argument("--conf", type=float, help="порог уверенности YOLO-World")
    ap.add_argument("--output", default=dcfg["autolabeled_dir"], help="куда сохранить результат")
    ap.add_argument("--limit", type=int, help="разметить только первые N фото (для пробы)")
    ap.add_argument("--force", action="store_true", help="переразметить уже размеченные")
    args = ap.parse_args()
    if args.conf is not None:
        acfg["conf"] = args.conf

    src = resolve(args.input)
    out = resolve(args.output)
    done_dirs = [resolve(dcfg["reviewed_dir"]), resolve(dcfg["rejected_dir"])]
    images = list_images(src)
    if not images:
        log.error("В папке %s нет фото (jpg/png). Положи туда фото и запусти снова.", src)
        return 1
    if args.limit:
        images = images[: args.limit]

    # --- выбор способа
    # auto: наша модель -> YOLO-World -> Gemini (первый, который запустится)
    primary, fallback = None, None
    order = ["trained", "yoloworld"] if args.backend == "auto" else [args.backend]
    for kind in order:
        if kind == "gemini":
            break
        try:
            primary = make_labeler(kind, acfg, classes)
            break
        except Exception as e:
            if args.backend != "auto":
                raise
            log.warning("%s не запустился (%s) — пробую следующий способ", kind, e)
    if primary is None:
        primary = make_labeler("gemini", acfg, classes)
    elif acfg.get("gemini_when_empty") and env("GEMINI_API_KEY", required=False):
        fallback = make_labeler("gemini", acfg, classes)

    meta_path = out / "autolabel_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    stats = {"done": 0, "skipped": 0, "empty": 0, "boxes": 0, "errors": 0}
    t0 = time.time()
    for i, p in enumerate(images, 1):
        rel = p.relative_to(src)
        stem = "_".join(rel.with_suffix("").parts)  # подпапки -> в имя файла
        name = stem + p.suffix.lower()
        lbl_path = out / "labels" / f"{stem}.txt"
        already = lbl_path.exists() or any((d / "images" / name).exists() for d in done_dirs)
        if already and not args.force:
            stats["skipped"] += 1
            continue
        img = imread(p)
        if img is None:
            log.warning("Не могу прочитать %s (HEIC? сохрани как JPG)", p.name)
            stats["errors"] += 1
            continue
        try:
            boxes, used = primary.label(img), primary.name
            if not boxes and fallback is not None:
                boxes, used = fallback.label(img), fallback.name
        except Exception as e:
            log.error("%s: ошибка разметки: %s", p.name, e)
            stats["errors"] += 1
            continue
        (out / "images").mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out / "images" / name)
        write_labels(lbl_path, boxes)
        meta[name] = {"backend": used, "boxes": len(boxes), "source": str(p)}
        stats["done"] += 1
        stats["boxes"] += len(boxes)
        stats["empty"] += 0 if boxes else 1
        if i % 10 == 0 or i == len(images):
            log.info("[%d/%d] %s: %d рамок (%s)", i, len(images), name, len(boxes), used)

    out.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "classes.txt").write_text("\n".join(classes) + "\n", encoding="utf-8")
    dt = time.time() - t0
    log.info("Готово за %.0f с: размечено %d, пропущено (уже было) %d, без объектов %d, рамок %d, ошибок %d",
             dt, stats["done"], stats["skipped"], stats["empty"], stats["boxes"], stats["errors"])
    log.info("Теперь проверь разметку:  .venv\\Scripts\\python.exe tools\\review.py")
    return 0 if stats["errors"] == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
