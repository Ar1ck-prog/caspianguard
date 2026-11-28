"""Подводные аугментации: оттенок воды, мутность, блики, размытие, шум.

Меняется только цвет/резкость, геометрия кадра — нет, поэтому рамки остаются те же.
Делает "подводные" копии части train-фото в data/merged/images/train_uw (+ labels/train_uw).

Запуск отдельно (обычно его вызывает train.py сам):
    .venv\\Scripts\\python.exe training\\underwater_aug.py
    .venv\\Scripts\\python.exe training\\underwater_aug.py --preview 12   # картинка-пример в training/reports
"""
from __future__ import annotations

import argparse
import random
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from common.config import load_config, resolve  # noqa: E402
from common.imageio import IMAGE_EXTS, imread, imwrite  # noqa: E402
from common.log import setup_logging  # noqa: E402

log = setup_logging("underwater_aug")


# ----------------------------------------------------------------------------- отдельные эффекты
def tint(img: np.ndarray, rng: random.Random) -> np.ndarray:
    """Вода поглощает красный цвет: картинка уходит в синий или зелёный."""
    f = img.astype(np.float32)
    green = rng.random() < 0.5
    red_k = rng.uniform(0.45, 0.8)
    f[..., 2] *= red_k                                   # R (в OpenCV порядок BGR)
    f[..., 1] *= rng.uniform(1.0, 1.25) if green else rng.uniform(0.85, 1.05)
    f[..., 0] *= rng.uniform(0.9, 1.05) if green else rng.uniform(1.05, 1.3)
    return np.clip(f, 0, 255).astype(np.uint8)


def turbidity(img: np.ndarray, rng: random.Random) -> np.ndarray:
    """Мутная вода: смешиваем с цветом взвеси, падает контраст, немного размываем."""
    h, w = img.shape[:2]
    haze_color = np.array([rng.uniform(90, 160), rng.uniform(110, 170), rng.uniform(60, 120)], np.float32)
    strength = rng.uniform(0.2, 0.55)
    # неравномерная мутность: сильнее вдали (вверху кадра)
    grad = np.linspace(1.0, 0.5, h, dtype=np.float32)[:, None, None]
    alpha = strength * grad
    out = img.astype(np.float32) * (1 - alpha) + haze_color * alpha
    k = rng.choice([3, 5])
    return cv2.GaussianBlur(np.clip(out, 0, 255).astype(np.uint8), (k, k), 0)


def glare(img: np.ndarray, rng: random.Random) -> np.ndarray:
    """Солнечные блики на воде: яркие пятна и мелкие искры."""
    h, w = img.shape[:2]
    mask = np.zeros((h, w), np.float32)
    for _ in range(rng.randint(1, 3)):  # крупные пятна
        cx, cy = rng.randint(0, w), rng.randint(0, h // 2 + h // 4)
        ax, ay = rng.randint(w // 12, w // 4), rng.randint(h // 30, h // 10)
        cv2.ellipse(mask, (cx, cy), (ax, ay), rng.uniform(-20, 20), 0, 360, rng.uniform(0.5, 1.0), -1)
    for _ in range(rng.randint(20, 80)):  # искры
        cv2.circle(mask, (rng.randint(0, w), rng.randint(0, h)), rng.randint(1, 3), 1.0, -1)
    mask = cv2.GaussianBlur(mask, (0, 0), sigmaX=max(3, w / 80))
    mask = np.clip(mask * rng.uniform(0.4, 0.75), 0, 1)[..., None]  # полупрозрачно: объект под бликом виден
    out = img.astype(np.float32) * (1 - mask) + 255 * mask
    return np.clip(out, 0, 255).astype(np.uint8)


def blur(img: np.ndarray, rng: random.Random) -> np.ndarray:
    """Размытие: либо от движения (качка), либо расфокус."""
    if rng.random() < 0.5:
        k = rng.choice([5, 7, 9, 11])
        kernel = np.zeros((k, k), np.float32)
        kernel[k // 2, :] = 1.0 / k
        M = cv2.getRotationMatrix2D((k / 2 - 0.5, k / 2 - 0.5), rng.uniform(0, 180), 1.0)
        kernel = cv2.warpAffine(kernel, M, (k, k))
        kernel /= max(kernel.sum(), 1e-6)
        return cv2.filter2D(img, -1, kernel)
    k = rng.choice([3, 5, 7])
    return cv2.GaussianBlur(img, (k, k), 0)


def noise(img: np.ndarray, rng: random.Random) -> np.ndarray:
    sigma = rng.uniform(4, 12)
    n = np.random.default_rng(rng.randint(0, 2**31)).normal(0, sigma, img.shape).astype(np.float32)
    return np.clip(img.astype(np.float32) + n, 0, 255).astype(np.uint8)


EFFECTS = [("tint", tint), ("turbidity", turbidity), ("glare", glare), ("blur", blur), ("noise", noise)]


def augment(img: np.ndarray, ucfg: dict, rng: random.Random) -> tuple[np.ndarray, list[str]]:
    applied = []
    for name, fn in EFFECTS:
        if rng.random() < float(ucfg.get(f"p_{name}", 0.5)):
            img = fn(img, rng)
            applied.append(name)
    if not applied:  # хотя бы один эффект всегда
        name, fn = rng.choice(EFFECTS)
        img = fn(img, rng)
        applied.append(name)
    return img, applied


# ----------------------------------------------------------------------------- пакетная обработка
def build(merged: Path, ucfg: dict, seed: int, force: bool = False) -> int:
    src_img, src_lbl = merged / "images" / "train", merged / "labels" / "train"
    dst_img, dst_lbl = merged / "images" / "train_uw", merged / "labels" / "train_uw"
    done = dst_img / ".done"
    if done.exists() and not force:
        n = sum(1 for _ in dst_img.glob("*.*")) - 1
        log.info("Подводные копии уже есть (%d шт.), пропускаю", n)
        return n
    for d in (dst_img, dst_lbl):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)

    rng = random.Random(seed)
    imgs = sorted(p for p in src_img.iterdir() if p.suffix.lower() in IMAGE_EXTS)
    chosen = rng.sample(imgs, int(len(imgs) * float(ucfg.get("fraction", 0.3))))
    log.info("Делаю подводные копии: %d из %d train-фото", len(chosen), len(imgs))

    def work(args):
        i, p = args
        r = random.Random(seed * 100003 + i)
        img = imread(p)
        if img is None:
            return 0
        out, _ = augment(img, ucfg, r)
        name = f"uw_{p.stem}"
        imwrite(dst_img / f"{name}.jpg", out, quality=90)
        lbl = src_lbl / f"{p.stem}.txt"
        (dst_lbl / f"{name}.txt").write_bytes(lbl.read_bytes() if lbl.exists() else b"")
        return 1

    made = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for k, ok in enumerate(ex.map(work, enumerate(chosen)), 1):
            made += ok
            if k % 1000 == 0:
                log.info("  %d / %d", k, len(chosen))
    done.write_text("ok", encoding="utf-8")
    log.info("Готово: %d подводных копий", made)
    return made


def preview(merged: Path, ucfg: dict, out_path: Path, n: int, seed: int) -> None:
    rng = random.Random(seed)
    imgs = sorted((merged / "images" / "train").iterdir())
    tiles = []
    for p in rng.sample(imgs, n):
        img = imread(p)
        aug, applied = augment(img, ucfg, rng)
        pair = np.hstack([cv2.resize(img, (320, 320)), cv2.resize(aug, (320, 320))])
        cv2.putText(pair, "+".join(applied), (325, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
        tiles.append(pair)
    rows = [np.hstack(tiles[i:i + 2]) for i in range(0, len(tiles) - 1, 2)]
    imwrite(out_path, np.vstack(rows))
    log.info("Пример сохранён: %s (слева оригинал, справа подводная версия)", out_path)


def main() -> int:
    cfg = load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--preview", type=int, default=0, help="сохранить картинку-пример из N пар")
    args = ap.parse_args()
    merged = resolve(cfg["data"]["merged_dir"])
    ucfg = cfg["training"]["underwater"]
    seed = int(cfg["data"].get("seed", 42))
    if args.preview:
        out = resolve(cfg["training"]["report_dir"]) / "underwater_aug_preview.jpg"
        preview(merged, ucfg, out, args.preview, seed)
        return 0
    build(merged, ucfg, seed, args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())
