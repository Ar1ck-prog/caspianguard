"""Единое логирование: в консоль и в файл logs/<имя>.log."""
from __future__ import annotations

import logging
import sys

from .config import load_config, resolve


def setup_logging(name: str) -> logging.Logger:
    cfg = load_config().get("project", {})
    level = getattr(logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO)
    log_dir = resolve(cfg.get("log_dir", "logs"))
    log_dir.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(level)
    if not getattr(root, "_cg_configured", False):
        # На Windows консоль может быть не в UTF-8 — не падаем на русских буквах.
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
        root._cg_configured = True  # type: ignore[attr-defined]
    fh = logging.FileHandler(log_dir / f"{name}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    return logging.getLogger(name)
