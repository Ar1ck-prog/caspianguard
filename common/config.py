"""Загрузка config.yaml и секретов из .env."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
_cache: dict[str, Any] | None = None


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Читает config.yaml (по умолчанию из корня проекта) и подгружает .env."""
    global _cache
    if path is None and _cache is not None:
        return _cache
    load_dotenv(ROOT / ".env")
    cfg_path = Path(path) if path else ROOT / "config.yaml"
    with open(cfg_path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    if path is None:
        _cache = cfg
    return cfg


def resolve(p: str | Path) -> Path:
    """Относительный путь из конфига -> абсолютный (от папки проекта)."""
    p = Path(p)
    return p if p.is_absolute() else ROOT / p


def env(name: str, required: bool = True) -> str | None:
    """Секрет из .env. Если обязательный и пустой — понятная ошибка."""
    load_dotenv(ROOT / ".env")
    val = os.environ.get(name, "").strip()
    if not val and required:
        raise RuntimeError(
            f"Не задан {name} в файле .env. Открой C:\\caspianguard\\.env в Блокноте и впиши значение."
        )
    return val or None
