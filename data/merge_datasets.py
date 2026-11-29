"""Объединяет скачанные датасеты (+ твои проверенные фото) в один датасет YOLO с нашими 6 классами.

Запуск:
    .venv\\Scripts\\python.exe data\\merge_datasets.py

Результат: data/merged/
    images/{train,val,test}/   labels/{train,val,test}/
    data.yaml        — файл для обучения YOLO
    stats.json       — сколько фото и рамок каждого класса
    ATTRIBUTION.md   — авторы датасетов (требование лицензии CC BY 4.0)

Папка data/merged каждый раз собирается заново.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

from common.config import ROOT, load_config, resolve  # noqa: E402
from common.imageio import IMAGE_EXTS  # noqa: E402
from common.log import setup_logging  # noqa: E402
from common.yolo_labels import read_labels, write_labels  # noqa: E402

log = setup_logging("merge")
SPLIT_ALIASES = {"train": "train", "valid": "val", "val": "val", "test": "test"}


def norm(name: str) -> str:
    return str(name).strip().lower()


def group_key(img: Path) -> str:
    """Roboflow делает копии одного фото с аугментациями: 'x_jpg.rf.<hash>.jpg'.
    Все копии одного фото должны попасть в одну часть (train или val), иначе проверка будет нечестной."""
    return img.name.split(".rf.")[0]


def to_val(key: str, ratio: float, seed: int) -> bool:
    h = int(hashlib.md5(f"{seed}:{key}".encode()).hexdigest()[:8], 16)
    return (h % 10_000) < ratio * 10_000


def link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)  # жёсткая ссылка: не занимает место на диске
    except OSError:
        shutil.copy2(src, dst)


def read_names(ds_dir: Path) -> list[str]:
    with open(ds_dir / "data.yaml", encoding="utf-8") as f:
        y = yaml.safe_load(f)
    names = y["names"]
    if isinstance(names, dict):
        names = [names[k] for k in sorted(names, key=int)]
    return [str(n) for n in names]


def find_items(ds_dir: Path) -> dict[str, list[tuple[Path, Path]]]:
    """{'train': [(картинка, разметка), ...], 'val': [...], 'test': [...]}"""
    items: dict[str, list[tuple[Path, Path]]] = defaultdict(list)
    for split_dir in ds_dir.iterdir():
        split = SPLIT_ALIASES.get(split_dir.name.lower())
        if not split or not (split_dir / "images").is_dir():
            continue
        for img in sorted((split_dir / "images").iterdir()):
            if img.suffix.lower() in IMAGE_EXTS:
                items[split].append((img, split_dir / "labels" / (img.stem + ".txt")))
    return items


def main() -> int:
    cfg = load_config()
    dcfg = cfg["data"]
    classes: list[str] = cfg["classes"]
    cls_idx = {c: i for i, c in enumerate(classes)}
    seed = int(dcfg.get("seed", 42))
    val_ratio = float(dcfg.get("val_ratio", 0.15))
    bg_frac = float(dcfg.get("background_fraction", 0.10))
    rng = random.Random(seed)

    raw_dir = resolve(dcfg["raw_dir"])
    out = resolve(dcfg["merged_dir"])
    if out.exists():
        assert (ROOT / "data") in out.resolve().parents, f"Странный путь merged_dir: {out}"
        shutil.rmtree(out)
    log.info("Собираю датасет в %s", out)

    with open(resolve(dcfg["datasets_file"]), encoding="utf-8") as f:
        datasets = [d for d in yaml.safe_load(f)["datasets"] if d.get("enabled", True)]

    split_stats = {s: {"images": 0, "background": 0, "boxes": Counter()} for s in ("train", "val", "test")}
    ds_stats = {}
    attributions = []

    def emit(img: Path, boxes, split: str, name: str) -> None:
        link_or_copy(img, out / "images" / split / (name + img.suffix.lower()))
        write_labels(out / "labels" / split / (name + ".txt"), boxes)
        st = split_stats[split]
        st["images"] += 1
        st["background"] += 0 if boxes else 1
        st["boxes"].update(classes[b.cls] for b in boxes)

    for di, ds in enumerate(datasets, 1):
        ws, proj = ds["id"].split("/")
        ds_dir = raw_dir / f"{ws}__{proj}__v{ds['version']}"
        if not (ds_dir / ".done").exists():
            log.warning("[%s] не скачан — пропускаю. Запусти data\\download_roboflow.py", ds["id"])
            continue

        # --- маппинг классов: номер в чужом датасете -> наш номер (или None)
        src_names = read_names(ds_dir)
        cmap = {norm(k): v for k, v in (ds.get("map") or {}).items()}
        idx_map: dict[int, int | None] = {}
        for i, n in enumerate(src_names):
            if norm(n) not in cmap:
                log.warning("[%s] класс '%s' не описан в map — его рамки выброшены", ds["id"], n)
                idx_map[i] = None
                continue
            target = cmap[norm(n)]
            if target is not None and target not in cls_idx:
                raise ValueError(f"[{ds['id']}] '{n}' -> '{target}': такого класса нет в config.yaml")
            idx_map[i] = None if target is None else cls_idx[target]

        # --- разбиение на train/val/test
        items = find_items(ds_dir)
        if not items.get("val"):
            moved_train, moved_val = [], []
            for it in items.get("train", []):
                (moved_val if to_val(group_key(it[0]), val_ratio, seed) else moved_train).append(it)
            items["train"], items["val"] = moved_train, moved_val
            log.info("[%s] своей валидации нет — выделил %d фото", ds["id"], len(moved_val))

        all_items = [(s, it) for s in items for it in items[s]]
        cap = ds.get("max_images")
        if cap and len(all_items) > cap:
            rng.shuffle(all_items)
            all_items = all_items[:cap]

        # --- перевод разметки
        kept = Counter()
        dropped = 0
        per_split_bg: dict[str, list] = defaultdict(list)
        per_split_n: Counter = Counter()
        for split, (img, lbl) in all_items:
            boxes = []
            for b in read_labels(lbl):
                t = idx_map.get(b.cls)
                if t is None:
                    dropped += 1
                    continue
                b.cls = t
                boxes.append(b)
            name = f"d{di:02d}_{img.stem}"
            if boxes:
                emit(img, boxes, split, name)
                per_split_n[split] += 1
                kept.update(classes[b.cls] for b in boxes)
            else:
                per_split_bg[split].append((img, name))
        # фото без объектов (фон) — оставляем немного, чтобы модель училась не видеть мусор там, где его нет
        # background_images: N в datasets.yaml — взять ровно N фото фона (для датасетов-"отрицательных
        # примеров": буи, лодки, волны — модель учится НЕ считать их мусором)
        n_bg = 0
        bg_total = sum(len(b) for b in per_split_bg.values())
        bg_fixed = ds.get("background_images")
        for split, bgs in per_split_bg.items():
            rng.shuffle(bgs)
            if bg_fixed is not None:
                limit = round(int(bg_fixed) * len(bgs) / max(1, bg_total))
            else:
                limit = int(per_split_n[split] * bg_frac)
            for img, name in bgs[:limit]:
                emit(img, [], split, name)
                n_bg += 1

        ds_stats[ds["id"]] = {
            "images": sum(per_split_n.values()) + n_bg,
            "background": n_bg,
            "boxes": dict(kept),
            "dropped_boxes": dropped,
        }
        log.info("[%s] фото: %d (фон %d), рамки: %s, выброшено рамок: %d",
                 ds["id"], ds_stats[ds["id"]]["images"], n_bg, dict(kept), dropped)

        src = ds_dir / "source.json"
        if src.exists():
            attributions.append(json.loads(src.read_text(encoding="utf-8")))

    # --- твои проверенные фото
    reviewed = resolve(dcfg["reviewed_dir"])
    over = max(1, int(dcfg.get("my_photos_oversample", 1)))
    n_mine = 0
    if (reviewed / "images").is_dir():
        for img in sorted((reviewed / "images").iterdir()):
            if img.suffix.lower() not in IMAGE_EXTS:
                continue
            boxes = read_labels(reviewed / "labels" / (img.stem + ".txt"))
            if any(b.cls >= len(classes) for b in boxes):
                log.warning("Пропускаю %s: неизвестный номер класса", img.name)
                continue
            if to_val(img.stem, val_ratio, seed):
                emit(img, boxes, "val", f"mine_{img.stem}")
            else:
                for k in range(over):
                    emit(img, boxes, "train", f"mine_{img.stem}_r{k}")
            n_mine += 1
    log.info("Твоих проверенных фото: %d (в train каждое повторено %d раз)", n_mine, over)

    # --- data.yaml для YOLO
    data_yaml = {
        "path": str(out),
        "train": "images/train",
        "val": "images/val",
        "names": {i: c for i, c in enumerate(classes)},
    }
    if split_stats["test"]["images"]:
        data_yaml["test"] = "images/test"
    (out / "data.yaml").write_text(yaml.safe_dump(data_yaml, allow_unicode=True, sort_keys=False), encoding="utf-8")

    stats = {
        "splits": {s: {**v, "boxes": dict(v["boxes"])} for s, v in split_stats.items()},
        "datasets": ds_stats,
        "my_photos": n_mine,
    }
    (out / "stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = ["# Источники данных\n", "Датасеты с Roboflow Universe, использованные для обучения CaspianGuard AI:\n"]
    for a in attributions:
        lines.append(f"- **{a.get('name') or a['id']}** — {a['url']} — лицензия {a.get('license')}")
    (out / "ATTRIBUTION.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # --- итоговая таблица
    log.info("=" * 70)
    header = f"{'класс':<17}" + "".join(f"{s:>10}" for s in ("train", "val", "test"))
    log.info(header)
    for c in classes:
        log.info(f"{c:<17}" + "".join(f"{split_stats[s]['boxes'][c]:>10}" for s in ("train", "val", "test")))
    log.info(f"{'ФОТО всего':<17}" + "".join(f"{split_stats[s]['images']:>10}" for s in ("train", "val", "test")))
    log.info(f"{'  из них фон':<17}" + "".join(f"{split_stats[s]['background']:>10}" for s in ("train", "val", "test")))
    log.info("=" * 70)
    weak = [c for c in classes if split_stats["train"]["boxes"][c] < 500]
    if weak:
        log.warning("Мало примеров (<500 рамок в train) у классов: %s — добавь свои фото!", ", ".join(weak))
    log.info("Готово: %s", out / "data.yaml")
    return 0


if __name__ == "__main__":
    sys.exit(main())
