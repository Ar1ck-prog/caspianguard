"""Чтение и запись разметки YOLO: каждая строка `класс cx cy w h` (всё от 0 до 1)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass
class Box:
    cls: int
    cx: float
    cy: float
    w: float
    h: float

    def to_xyxy(self, img_w: int, img_h: int) -> tuple[int, int, int, int]:
        x1 = (self.cx - self.w / 2) * img_w
        y1 = (self.cy - self.h / 2) * img_h
        x2 = (self.cx + self.w / 2) * img_w
        y2 = (self.cy + self.h / 2) * img_h
        return int(round(x1)), int(round(y1)), int(round(x2)), int(round(y2))

    @staticmethod
    def from_xyxy(cls: int, x1: float, y1: float, x2: float, y2: float, img_w: int, img_h: int) -> "Box":
        x1, x2 = sorted((max(0.0, min(x1, img_w)), max(0.0, min(x2, img_w))))
        y1, y2 = sorted((max(0.0, min(y1, img_h)), max(0.0, min(y2, img_h))))
        return Box(cls, (x1 + x2) / 2 / img_w, (y1 + y2) / 2 / img_h, (x2 - x1) / img_w, (y2 - y1) / img_h)


def parse_line(line: str) -> Box | None:
    """Строка YOLO -> Box. Полигоны (сегментация) превращаются в описанный прямоугольник."""
    parts = line.split()
    if len(parts) < 5:
        return None
    try:
        cls = int(float(parts[0]))
        vals = [float(v) for v in parts[1:]]
    except ValueError:
        return None
    if len(vals) == 4:
        cx, cy, w, h = vals
    elif len(vals) >= 6 and len(vals) % 2 == 0:
        xs, ys = vals[0::2], vals[1::2]
        x1, x2, y1, y2 = min(xs), max(xs), min(ys), max(ys)
        cx, cy, w, h = (x1 + x2) / 2, (y1 + y2) / 2, x2 - x1, y2 - y1
    else:
        return None
    # Обрезаем до кадра и выкидываем вырожденные рамки.
    x1, y1 = max(0.0, cx - w / 2), max(0.0, cy - h / 2)
    x2, y2 = min(1.0, cx + w / 2), min(1.0, cy + h / 2)
    if x2 - x1 <= 1e-4 or y2 - y1 <= 1e-4:
        return None
    return Box(cls, (x1 + x2) / 2, (y1 + y2) / 2, x2 - x1, y2 - y1)


def read_labels(path: str | Path) -> list[Box]:
    path = Path(path)
    if not path.exists():
        return []
    boxes = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        b = parse_line(line)
        if b is not None:
            boxes.append(b)
    return boxes


def write_labels(path: str | Path, boxes: list[Box]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(f"{b.cls} {b.cx:.6f} {b.cy:.6f} {b.w:.6f} {b.h:.6f}\n" for b in boxes)
    path.write_text(text, encoding="utf-8")
