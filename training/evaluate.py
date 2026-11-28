"""Отчёт после обучения: mAP по каждому классу + примеры ошибок модели.

Запуск:
    .venv\\Scripts\\python.exe training\\evaluate.py                       # models/caspianguard.pt
    .venv\\Scripts\\python.exe training\\evaluate.py --model runs\\...\\best.pt

Результат: training/reports/<имя модели>/
    report.md               — таблица mAP по классам (откроется в любом редакторе)
    report.json             — то же для программ
    confusion_matrix.png    — какие классы модель путает
    errors/missed/          — объекты, которые модель НЕ нашла (зелёная рамка без красной)
    errors/false_positive/  — модель нашла то, чего нет (красная рамка без зелёной)
    errors/wrong_class/     — нашла, но перепутала класс
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from common.config import ROOT, load_config, resolve  # noqa: E402
from common.imageio import IMAGE_EXTS, imread, imwrite  # noqa: E402
from common.log import setup_logging  # noqa: E402
from common.yolo_labels import read_labels  # noqa: E402

log = setup_logging("evaluate")
GT_COLOR, PRED_COLOR = (0, 220, 0), (0, 0, 255)


def iou_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """IoU между всеми парами рамок (x1,y1,x2,y2)."""
    if len(a) == 0 or len(b) == 0:
        return np.zeros((len(a), len(b)))
    x1 = np.maximum(a[:, None, 0], b[None, :, 0])
    y1 = np.maximum(a[:, None, 1], b[None, :, 1])
    x2 = np.minimum(a[:, None, 2], b[None, :, 2])
    y2 = np.minimum(a[:, None, 3], b[None, :, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    area_a = (a[:, 2] - a[:, 0]) * (a[:, 3] - a[:, 1])
    area_b = (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1])
    return inter / (area_a[:, None] + area_b[None, :] - inter + 1e-9)


def match(gt_xyxy, gt_cls, pr_xyxy, pr_cls, pr_conf, thr=0.5):
    """Сопоставляет предсказания с разметкой. Возвращает списки ошибок."""
    ious = iou_matrix(pr_xyxy, gt_xyxy)
    gt_used = np.zeros(len(gt_xyxy), bool)
    fp, wrong = [], []
    for i in np.argsort(-pr_conf):
        if len(gt_xyxy) == 0:
            fp.append(i)
            continue
        same = np.where((gt_cls == pr_cls[i]) & ~gt_used)[0]
        if len(same) and ious[i, same].max() >= thr:
            gt_used[same[ious[i, same].argmax()]] = True
            continue
        j = int(ious[i].argmax())
        if ious[i, j] >= thr and gt_cls[j] != pr_cls[i]:
            wrong.append((i, j))
        else:
            fp.append(i)
    wrong_gt = {j for _, j in wrong}
    missed = [j for j in range(len(gt_xyxy)) if not gt_used[j] and j not in wrong_gt]
    return missed, fp, wrong


def draw(img, gt_xyxy, gt_cls, pr_xyxy, pr_cls, pr_conf, names):
    out = img.copy()
    t = max(2, img.shape[1] // 400)
    fs = max(0.5, img.shape[1] / 1400)
    for (x1, y1, x2, y2), c in zip(gt_xyxy.astype(int), gt_cls):
        cv2.rectangle(out, (x1, y1), (x2, y2), GT_COLOR, t)
        cv2.putText(out, f"GT {names[c]}", (x1, max(15, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, fs, GT_COLOR, t // 2 + 1)
    for (x1, y1, x2, y2), c, s in zip(pr_xyxy.astype(int), pr_cls, pr_conf):
        cv2.rectangle(out, (x1, y1), (x2, y2), PRED_COLOR, t)
        cv2.putText(out, f"{names[c]} {s:.2f}", (x1, min(out.shape[0] - 4, y2 + 16)),
                    cv2.FONT_HERSHEY_SIMPLEX, fs, PRED_COLOR, t // 2 + 1)
    return out


def collect_errors(model, img_dir: Path, lbl_dir: Path, names, out_dir: Path, per_type: int,
                   imgsz: int, max_images: int = 2000, seed: int = 0) -> dict:
    imgs = sorted(p for p in img_dir.iterdir() if p.suffix.lower() in IMAGE_EXTS)
    random.Random(seed).shuffle(imgs)
    imgs = imgs[:max_images]
    found = {"missed": [], "false_positive": [], "wrong_class": []}
    counts = {"missed": {}, "false_positive": {}, "wrong_class": {}}
    for k in range(0, len(imgs), 32):
        batch = imgs[k:k + 32]
        results = model.predict([str(p) for p in batch], imgsz=imgsz, conf=0.25, verbose=False)
        for p, r in zip(batch, results):
            h, w = r.orig_shape
            gts = read_labels(lbl_dir / (p.stem + ".txt"))
            gt_xyxy = np.array([g.to_xyxy(w, h) for g in gts], float).reshape(-1, 4)
            gt_cls = np.array([g.cls for g in gts], int)
            pr_xyxy = r.boxes.xyxy.cpu().numpy().reshape(-1, 4)
            pr_cls = r.boxes.cls.cpu().numpy().astype(int)
            pr_conf = r.boxes.conf.cpu().numpy()
            missed, fp, wrong = match(gt_xyxy, gt_cls, pr_xyxy, pr_cls, pr_conf)
            for j in missed:
                counts["missed"][names[gt_cls[j]]] = counts["missed"].get(names[gt_cls[j]], 0) + 1
            for i in fp:
                counts["false_positive"][names[pr_cls[i]]] = counts["false_positive"].get(names[pr_cls[i]], 0) + 1
            for i, j in wrong:
                key = f"{names[gt_cls[j]]} -> {names[pr_cls[i]]}"
                counts["wrong_class"][key] = counts["wrong_class"].get(key, 0) + 1
            data = (p, gt_xyxy, gt_cls, pr_xyxy, pr_cls, pr_conf)
            # "серьёзность" ошибки: для пропусков — число пропущенных, для ложных — уверенность модели
            if missed:
                found["missed"].append((len(missed), data))
            if fp:
                found["false_positive"].append((float(pr_conf[fp].max()), data))
            if wrong:
                found["wrong_class"].append((float(max(pr_conf[i] for i, _ in wrong)), data))
    for kind, items in found.items():
        d = out_dir / kind
        d.mkdir(parents=True, exist_ok=True)
        for rank, (score, (p, *rest)) in enumerate(sorted(items, key=lambda x: -x[0])[:per_type], 1):
            img = imread(p)
            if img is not None:
                imwrite(d / f"{rank:03d}_{p.stem[:60]}.jpg", draw(img, *rest, names), quality=85)
    log.info("Примеры ошибок сохранены в %s (проверено %d фото)", out_dir, len(imgs))
    return counts


def run(model_path: Path | str | None = None) -> dict:
    from ultralytics import YOLO

    cfg = load_config()
    t = cfg["training"]
    model_path = Path(model_path or resolve(t.get("models_dir", "models")) / "caspianguard.pt")
    merged = resolve(cfg["data"]["merged_dir"])
    names = cfg["classes"]
    split = "test" if (merged / "images" / "test").is_dir() else "val"
    report_dir = resolve(t["report_dir"]) / model_path.stem
    if report_dir.exists():
        shutil.rmtree(report_dir)
    report_dir.mkdir(parents=True)

    model = YOLO(str(model_path))
    results = {}
    for sp in dict.fromkeys(["val", split]):
        log.info("Проверка на части '%s'...", sp)
        m = model.val(data=str(merged / "data.yaml"), split=sp, imgsz=int(t["imgsz"]), batch=int(t["batch"]),
                      device=t["device"], project=str(ROOT / "runs"), name=f"eval_{model_path.stem}_{sp}",
                      exist_ok=True, plots=True, verbose=False)
        per_class = {}
        for k, ci in enumerate(m.box.ap_class_index):
            p, r, ap50, ap = m.box.class_result(k)
            per_class[names[int(ci)]] = {"precision": round(float(p), 3), "recall": round(float(r), 3),
                                         "mAP50": round(float(ap50), 3), "mAP50_95": round(float(ap), 3)}
        results[sp] = {
            "mAP50": round(float(m.box.map50), 3),
            "mAP50_95": round(float(m.box.map), 3),
            "per_class": per_class,
            "speed_ms": {k: round(v, 2) for k, v in m.speed.items()},
        }
        for f in ("confusion_matrix_normalized.png", "confusion_matrix.png", "BoxPR_curve.png", "PR_curve.png"):
            src = Path(m.save_dir) / f
            if src.exists():
                shutil.copy2(src, report_dir / f"{sp}_{f}")

    errors = collect_errors(model, merged / "images" / split, merged / "labels" / split, names,
                            report_dir / "errors", int(t.get("errors_per_type", 40)), int(t["imgsz"]))
    results["error_counts"] = errors
    (report_dir / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    # --- report.md
    L = [f"# Отчёт по модели `{model_path.name}`\n"]
    for sp in (s for s in results if s != "error_counts"):
        r = results[sp]
        L += [f"## Часть данных: {sp}\n", f"**mAP50 = {r['mAP50']:.3f}**, mAP50-95 = {r['mAP50_95']:.3f}, "
              f"скорость на видеокарте: {r['speed_ms'].get('inference', 0):.1f} мс/кадр\n",
              "| класс | precision | recall | mAP50 | mAP50-95 |", "|---|---:|---:|---:|---:|"]
        for c, v in r["per_class"].items():
            L.append(f"| {c} | {v['precision']:.3f} | {v['recall']:.3f} | {v['mAP50']:.3f} | {v['mAP50_95']:.3f} |")
        L.append("")
    L += ["## Ошибки модели (порог уверенности 0.25)\n"]
    for kind, title in (("missed", "Пропущено (модель не нашла)"), ("false_positive", "Ложные срабатывания"),
                        ("wrong_class", "Перепутан класс (было -> сказала)")):
        top = sorted(errors[kind].items(), key=lambda x: -x[1])
        L.append(f"**{title}:** " + (", ".join(f"{k}: {v}" for k, v in top) or "нет"))
        L.append("")
    L += ["Примеры — в папке `errors/`: зелёная рамка = правильный ответ, красная = ответ модели.\n",
          "### Как читать\n",
          "- **precision** — из того, что модель нашла, какая доля правильная (мало ложных тревог).",
          "- **recall** — какую долю настоящих объектов модель нашла (мало пропусков).",
          "- **mAP50** — общая оценка качества от 0 до 1 (выше — лучше). Для nano-модели 0.5+ — хорошо.",
          "- **mAP50-95** — то же, но строже к точности рамки."]
    (report_dir / "report.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    log.info("Отчёт: %s", report_dir / "report.md")
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description="Отчёт по модели")
    ap.add_argument("--model", help="путь к .pt (по умолчанию models/caspianguard.pt)")
    args = ap.parse_args()
    run(args.model)
    return 0


if __name__ == "__main__":
    sys.exit(main())
