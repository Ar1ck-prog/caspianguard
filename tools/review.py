"""Окно проверки авторазметки. Листаешь фото, принимаешь / удаляешь / правишь рамки.

Запуск:
    .venv\\Scripts\\python.exe tools\\review.py                 # проверять data/autolabeled
    .venv\\Scripts\\python.exe tools\\review.py --folder data/reviewed   # перепроверить принятые

КЛАВИШИ
    Enter или Пробел   ПРИНЯТЬ фото (уходит в data/reviewed -> в обучение)
    Delete или X       УДАЛИТЬ фото (уходит в data/rejected)
    -> или D           следующее фото (без решения)
    <- или A           предыдущее фото
    1..6               класс: для выбранной рамки — поменять, иначе — класс для новых рамок
    C                  стереть все рамки на фото
    Z                  отменить последнее изменение рамок
    H                  показать/скрыть подсказку
    Q или Esc          выход (всё сохраняется)
МЫШЬ
    левая кнопка + тянуть     нарисовать новую рамку
    левый клик по рамке       выбрать рамку
    правый клик по рамке      удалить рамку
"""
from __future__ import annotations

import argparse
import copy
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from common.config import load_config, resolve  # noqa: E402
from common.imageio import IMAGE_EXTS, imread  # noqa: E402
from common.log import setup_logging  # noqa: E402
from common.yolo_labels import Box, read_labels, write_labels  # noqa: E402

log = setup_logging("review")

WIN = "CaspianGuard review"
# Коды клавиш cv2.waitKeyEx на Windows
K_LEFT, K_RIGHT, K_DELETE = 2424832, 2555904, 3014656
K_ENTER, K_SPACE, K_ESC = 13, 32, 27
COLORS = [(0, 200, 255), (255, 120, 0), (180, 180, 180), (0, 220, 0), (200, 0, 200), (0, 0, 255)]
MAX_W, MAX_H = 1400, 850


# ----------------------------------------------------------------------------- логика (без окна)
class ReviewSession:
    """Вся логика проверки отдельно от окна — так её можно тестировать."""

    def __init__(self, folder: Path, accepted_dir: Path, rejected_dir: Path, classes: list[str]):
        self.folder, self.accepted_dir, self.rejected_dir = folder, accepted_dir, rejected_dir
        self.classes = classes
        img_dir = folder / "images"
        self.items: list[Path] = sorted(p for p in img_dir.iterdir() if p.suffix.lower() in IMAGE_EXTS) \
            if img_dir.is_dir() else []
        self.idx = 0
        self.boxes: list[Box] = []
        self.history: list[list[Box]] = []
        self.selected: int | None = None
        self.new_cls = 0
        self.accepted = self.rejected = 0
        if self.items:
            self.load()

    # --- файлы
    def label_path(self, img: Path) -> Path:
        return img.parent.parent / "labels" / (img.stem + ".txt")

    @property
    def current(self) -> Path | None:
        return self.items[self.idx] if self.items else None

    def load(self) -> None:
        self.boxes = read_labels(self.label_path(self.current))
        self.history, self.selected = [], None

    def save(self) -> None:
        if self.current is not None:
            write_labels(self.label_path(self.current), self.boxes)

    def _move_current(self, dest_root: Path) -> None:
        img = self.current
        self.save()
        if dest_root.resolve() == self.folder.resolve():  # перепроверка уже принятых: просто дальше
            self.go(+1)
            return
        for src, sub in ((img, "images"), (self.label_path(img), "labels")):
            dst = dest_root / sub / src.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.exists():
                shutil.move(str(src), str(dst))
        self.items.pop(self.idx)
        if self.idx >= len(self.items):
            self.idx = max(0, len(self.items) - 1)
        if self.items:
            self.load()

    # --- действия
    def accept(self) -> None:
        if self.current is not None:
            log.info("ПРИНЯТО  %s (%d рамок)", self.current.name, len(self.boxes))
            self._move_current(self.accepted_dir)
            self.accepted += 1

    def reject(self) -> None:
        if self.current is not None:
            log.info("УДАЛЕНО  %s", self.current.name)
            self._move_current(self.rejected_dir)
            self.rejected += 1

    def go(self, step: int) -> None:
        if not self.items:
            return
        self.save()
        self.idx = (self.idx + step) % len(self.items)
        self.load()

    def _snapshot(self) -> None:
        self.history.append(copy.deepcopy(self.boxes))

    def undo(self) -> None:
        if self.history:
            self.boxes = self.history.pop()
            self.selected = None

    def add_box(self, box: Box) -> None:
        if box.w < 0.004 or box.h < 0.004:  # случайный клик, а не рамка
            return
        self._snapshot()
        self.boxes.append(box)
        self.selected = len(self.boxes) - 1

    def delete_box(self, i: int) -> None:
        self._snapshot()
        self.boxes.pop(i)
        self.selected = None

    def clear(self) -> None:
        if self.boxes:
            self._snapshot()
            self.boxes, self.selected = [], None

    def set_class(self, c: int) -> None:
        if not 0 <= c < len(self.classes):
            return
        if self.selected is not None:
            self._snapshot()
            self.boxes[self.selected].cls = c
        self.new_cls = c

    def hit(self, x: float, y: float) -> int | None:
        """Какая рамка под точкой (x, y в долях 0..1)? Если несколько — самая маленькая."""
        best, best_area = None, 9.0
        for i, b in enumerate(self.boxes):
            if abs(x - b.cx) <= b.w / 2 and abs(y - b.cy) <= b.h / 2 and b.w * b.h < best_area:
                best, best_area = i, b.w * b.h
        return best


# ----------------------------------------------------------------------------- окно
class ReviewWindow:
    def __init__(self, s: ReviewSession):
        self.s = s
        self.img = None
        self.scale = 1.0
        self.drag_start = None
        self.drag_now = None
        self.show_help = True
        self.cache_name = None

    def _img(self):
        if self.cache_name != self.s.current:
            self.cache_name = self.s.current
            self.img = imread(self.s.current)
            if self.img is None:
                self.img = np.zeros((480, 640, 3), np.uint8)
            h, w = self.img.shape[:2]
            self.scale = min(MAX_W / w, MAX_H / h, 1.0)
        return self.img

    def on_mouse(self, event, x, y, flags, _):
        if self.s.current is None or self.img is None:
            return
        h, w = self.img.shape[:2]
        fx, fy = x / self.scale / w, y / self.scale / h
        if event == cv2.EVENT_LBUTTONDOWN:
            self.drag_start, self.drag_now = (x, y), (x, y)
        elif event == cv2.EVENT_MOUSEMOVE and self.drag_start:
            self.drag_now = (x, y)
        elif event == cv2.EVENT_LBUTTONUP and self.drag_start:
            (x0, y0), self.drag_start = self.drag_start, None
            if abs(x - x0) < 4 and abs(y - y0) < 4:  # это клик, а не рамка
                self.s.selected = self.s.hit(fx, fy)
            else:
                k = 1 / self.scale
                self.s.add_box(Box.from_xyxy(self.s.new_cls, x0 * k, y0 * k, x * k, y * k, w, h))
        elif event == cv2.EVENT_RBUTTONDOWN:
            i = self.s.hit(fx, fy)
            if i is not None:
                self.s.delete_box(i)

    def render(self) -> np.ndarray:
        s = self.s
        img = self._img()
        h, w = img.shape[:2]
        view = cv2.resize(img, (int(w * self.scale), int(h * self.scale))) if self.scale < 1 else img.copy()
        for i, b in enumerate(s.boxes):
            x1, y1, x2, y2 = (int(v * self.scale) for v in b.to_xyxy(w, h))
            col = COLORS[b.cls % len(COLORS)]
            thick = 4 if i == s.selected else 2
            cv2.rectangle(view, (x1, y1), (x2, y2), col, thick)
            label = f"{b.cls + 1}:{s.classes[b.cls]}"
            cv2.putText(view, label, (x1 + 2, max(14, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3)
            cv2.putText(view, label, (x1 + 2, max(14, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, col, 1)
        if self.drag_start and self.drag_now:
            cv2.rectangle(view, self.drag_start, self.drag_now, COLORS[s.new_cls % len(COLORS)], 1)
        bar = np.full((52, view.shape[1], 3), 30, np.uint8)
        line1 = f"[{s.idx + 1}/{len(s.items)}] {s.current.name}"
        line2 = (f"new box class: {s.new_cls + 1}:{s.classes[s.new_cls]}   |   "
                 f"accepted {s.accepted}  rejected {s.rejected}   |   H = help")
        cv2.putText(bar, line1[:120], (8, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1)
        cv2.putText(bar, line2, (8, 42), cv2.FONT_HERSHEY_SIMPLEX, 0.5, COLORS[s.new_cls % len(COLORS)], 1)
        view = np.vstack([bar, view])
        if self.show_help:
            lines = ["ENTER/SPACE accept   DEL/X reject   <- -> navigate",
                     "1-6 class   C clear   Z undo   Q quit",
                     "mouse: drag = new box, L-click = select, R-click = delete",
                     "classes: " + "  ".join(f"{i + 1}:{c}" for i, c in enumerate(s.classes))]
            y0 = view.shape[0] - 18 * len(lines) - 10
            cv2.rectangle(view, (0, y0 - 6), (view.shape[1], view.shape[0]), (0, 0, 0), -1)
            for k, t in enumerate(lines):
                cv2.putText(view, t, (8, y0 + 12 + 18 * k), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (200, 255, 200), 1)
        return view

    def run(self) -> None:
        cv2.namedWindow(WIN, cv2.WINDOW_AUTOSIZE)
        cv2.setMouseCallback(WIN, lambda *a: self._mouse_offset(*a))
        while self.s.items:
            cv2.imshow(WIN, self.render())
            key = cv2.waitKeyEx(30)
            if cv2.getWindowProperty(WIN, cv2.WND_PROP_VISIBLE) < 1:
                break
            if key == -1:
                continue
            ch = chr(key).lower() if 0 <= key < 256 else ""
            if key in (K_ESC,) or ch == "q":
                break
            elif key in (K_ENTER, K_SPACE):
                self.s.accept()
            elif key == K_DELETE or ch == "x":
                self.s.reject()
            elif key == K_RIGHT or ch == "d":
                self.s.go(+1)
            elif key == K_LEFT or ch == "a":
                self.s.go(-1)
            elif ch.isdigit() and ch != "0":
                self.s.set_class(int(ch) - 1)
            elif ch == "c":
                self.s.clear()
            elif ch == "z":
                self.s.undo()
            elif ch == "h":
                self.show_help = not self.show_help
        self.s.save()
        cv2.destroyAllWindows()

    def _mouse_offset(self, event, x, y, flags, param):
        # сверху окна полоса статуса 52 px — вычитаем её
        self.on_mouse(event, x, max(0, y - 52), flags, param)


def main() -> int:
    cfg = load_config()
    d = cfg["data"]
    ap = argparse.ArgumentParser(description="Проверка разметки")
    ap.add_argument("--folder", default=d["autolabeled_dir"], help="папка с images/ и labels/")
    args = ap.parse_args()

    s = ReviewSession(resolve(args.folder), resolve(d["reviewed_dir"]), resolve(d["rejected_dir"]), cfg["classes"])
    if not s.items:
        log.info("Нет фото для проверки в %s. Сначала запусти tools\\autolabel.py", resolve(args.folder))
        return 0
    log.info("Фото на проверку: %d. Подсказка по клавишам — в окне (H).", len(s.items))
    ReviewWindow(s).run()
    log.info("Итог: принято %d, удалено %d, осталось %d", s.accepted, s.rejected, len(s.items))
    return 0


if __name__ == "__main__":
    sys.exit(main())
