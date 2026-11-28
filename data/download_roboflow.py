"""Скачивает датасеты из data/datasets.yaml с Roboflow Universe (формат YOLO).

Запуск (из папки проекта):
    .venv\\Scripts\\python.exe data\\download_roboflow.py            # все датасеты
    .venv\\Scripts\\python.exe data\\download_roboflow.py --only trashcan
    .venv\\Scripts\\python.exe data\\download_roboflow.py --force    # скачать заново

Ключ берётся из .env (ROBOFLOW_API_KEY). Уже скачанные датасеты пропускаются.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests  # noqa: E402
import yaml  # noqa: E402

from common.config import env, load_config, resolve  # noqa: E402
from common.log import setup_logging  # noqa: E402

log = setup_logging("download")
API = "https://api.roboflow.com"


def slug(ds: dict) -> str:
    ws, proj = ds["id"].split("/")
    return f"{ws}__{proj}__v{ds['version']}"


def load_datasets(cfg: dict) -> list[dict]:
    with open(resolve(cfg["data"]["datasets_file"]), encoding="utf-8") as f:
        items = yaml.safe_load(f)["datasets"]
    return [d for d in items if d.get("enabled", True)]


def get_export_link(ds: dict, fmt: str, key: str, timeout_s: int = 900) -> tuple[str, dict]:
    """Просит Roboflow подготовить архив и ждёт ссылку. Возвращает (ссылка, информация о проекте)."""
    url = f"{API}/{ds['id']}/{ds['version']}/{fmt}"
    t0 = time.time()
    while True:
        r = requests.get(url, params={"api_key": key}, timeout=60)
        if r.status_code == 401:
            raise RuntimeError("Roboflow не принял ключ (401). Проверь ROBOFLOW_API_KEY в .env.")
        if r.status_code == 404:
            raise RuntimeError(f"Датасет или версия не найдены: {ds['id']} v{ds['version']}")
        r.raise_for_status()
        data = r.json()
        link = (data.get("export") or {}).get("link")
        if link:
            return link, data
        if time.time() - t0 > timeout_s:
            raise TimeoutError(f"Roboflow слишком долго готовит архив {ds['id']}")
        log.info("  Roboflow готовит архив, жду... (%s)", data.get("progress", "?"))
        time.sleep(5)


def download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        done, last = 0, 0.0
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)
                done += len(chunk)
                if time.time() - last > 3:
                    last = time.time()
                    pct = f"{done * 100 / total:.0f}%" if total else ""
                    log.info("  скачано %.0f МБ %s", done / 2**20, pct)
    tmp.replace(dest)


def short_name(filename: str, max_stem: int = 60) -> str:
    """Windows не любит пути длиннее 260 символов. Длинное имя сокращаем одинаково
    для картинки и её разметки (одинаковое начало -> одинаковый результат).
    Часть '.rf.<код>' от Roboflow сохраняем — по ней группируются копии одного фото."""
    p = Path(filename)
    stem, ext = p.stem, p.suffix
    if len(stem) <= max_stem:
        return filename
    base, _, rf = stem.partition(".rf.")
    short = base[:40] + "_" + hashlib.md5(base.encode()).hexdigest()[:8]
    if rf:
        short += ".rf." + rf[:12]
    return short + ext


def safe_extract(zip_path: Path, out_dir: Path) -> None:
    """Распаковка с защитой от "вредных" путей вида ../../ и от слишком длинных имён."""
    out_dir = out_dir.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for m in zf.infolist():
            if m.is_dir():
                continue
            parts = Path(m.filename).parts
            target = out_dir.joinpath(*parts[:-1], short_name(parts[-1])).resolve()
            if out_dir not in target.parents:
                raise RuntimeError(f"Подозрительный путь в архиве: {m.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(m) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)


def count_images(folder: Path) -> int:
    return sum(1 for p in folder.rglob("*") if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".bmp", ".webp"})


def main() -> int:
    ap = argparse.ArgumentParser(description="Скачать датасеты с Roboflow Universe")
    ap.add_argument("--only", help="скачать только датасеты, в id которых есть этот текст")
    ap.add_argument("--force", action="store_true", help="скачать заново, даже если уже есть")
    args = ap.parse_args()

    cfg = load_config()
    key = env("ROBOFLOW_API_KEY")
    fmt = cfg["data"].get("export_format", "yolov8")
    raw_dir = resolve(cfg["data"]["raw_dir"])
    zips = raw_dir / "_zips"

    datasets = load_datasets(cfg)
    if args.only:
        datasets = [d for d in datasets if args.only.lower() in d["id"].lower()]
    log.info("Датасетов к загрузке: %d", len(datasets))

    failed = []
    for i, ds in enumerate(datasets, 1):
        out = raw_dir / slug(ds)
        done_flag = out / ".done"
        log.info("[%d/%d] %s v%s", i, len(datasets), ds["id"], ds["version"])
        if done_flag.exists() and not args.force:
            log.info("  уже скачан, пропускаю (%d фото)", count_images(out))
            continue
        try:
            link, info = get_export_link(ds, fmt, key)
            zip_path = zips / f"{slug(ds)}.zip"
            if zip_path.exists() and not args.force:  # архив уже скачан целиком (недокачанный — это .part)
                log.info("  архив уже есть, распаковываю")
            else:
                download_file(link, zip_path)
            if out.exists():
                shutil.rmtree(out)
            safe_extract(zip_path, out)
            if not cfg["data"].get("keep_zips", False):
                zip_path.unlink(missing_ok=True)
            proj = info.get("project", {})
            source = {
                "id": ds["id"],
                "version": ds["version"],
                "name": proj.get("name"),
                "license": proj.get("license"),
                "url": f"https://universe.roboflow.com/{ds['id']}/dataset/{ds['version']}",
            }
            (out / "source.json").write_text(json.dumps(source, ensure_ascii=False, indent=2), encoding="utf-8")
            done_flag.write_text("ok", encoding="utf-8")
            log.info("  готово: %d фото, лицензия %s", count_images(out), source["license"])
        except Exception as e:  # один сломанный датасет не должен останавливать остальные
            log.error("  ОШИБКА: %s", e)
            failed.append(ds["id"])

    if zips.exists() and not any(zips.iterdir()):
        zips.rmdir()
    if failed:
        log.error("Не скачались: %s", ", ".join(failed))
        return 1
    log.info("Все датасеты скачаны в %s", raw_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
