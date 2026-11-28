"""Тесты этапа 1: разметка YOLO и логика окна проверки (без открытия окна)."""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.imageio import imread, imwrite  # noqa: E402
from common.yolo_labels import Box, parse_line, read_labels, write_labels  # noqa: E402
from tools.review import ReviewSession  # noqa: E402

CLASSES = ["bottle", "plastic_bag", "can", "net_rope", "other_trash", "person_in_water"]


def test_parse_box_and_polygon():
    b = parse_line("2 0.5 0.5 0.2 0.4")
    assert b.cls == 2 and abs(b.w - 0.2) < 1e-9
    p = parse_line("1 0.1 0.1 0.3 0.1 0.3 0.5 0.1 0.5")  # полигон -> прямоугольник
    assert p.cls == 1 and abs(p.cx - 0.2) < 1e-9 and abs(p.h - 0.4) < 1e-9
    assert parse_line("0 0.5 0.5 0 0") is None  # вырожденная
    assert parse_line("garbage") is None
    clipped = parse_line("0 0.95 0.5 0.2 0.2")  # вылезает за край — обрезается
    assert clipped.cx + clipped.w / 2 <= 1.0 + 1e-9


def test_xyxy_roundtrip(tmp_path):
    b = Box.from_xyxy(3, 10, 20, 110, 220, 200, 400)
    assert b.to_xyxy(200, 400) == (10, 20, 110, 220)
    write_labels(tmp_path / "a.txt", [b])
    r = read_labels(tmp_path / "a.txt")
    assert len(r) == 1 and r[0].cls == 3


def test_unicode_path_image(tmp_path):
    p = tmp_path / "фото берег.jpg"
    assert imwrite(p, np.full((40, 60, 3), 128, np.uint8))
    img = imread(p)
    assert img is not None and img.shape == (40, 60, 3)


def test_short_name_keeps_pairs_and_groups():
    from data.download_roboflow import short_name
    from data.merge_datasets import group_key

    long_base = "an-empty-beer-bottle-floating-in-a-pond-" * 4
    img = short_name(f"{long_base}_jpg.rf.91e8e66df231b82ca33a6a3d6d70163f.jpg")
    lbl = short_name(f"{long_base}_jpg.rf.91e8e66df231b82ca33a6a3d6d70163f.txt")
    other_copy = short_name(f"{long_base}_jpg.rf.00000000000000000000000000000000.jpg")
    assert Path(img).stem == Path(lbl).stem          # картинка и разметка совпадают
    assert len(img) < 80
    assert group_key(Path(img)) == group_key(Path(other_copy))  # копии одного фото — одна группа
    assert short_name("short.jpg") == "short.jpg"


def _make_folder(root: Path, n: int) -> Path:
    for i in range(n):
        imwrite(root / "images" / f"img{i}.jpg", np.zeros((100, 100, 3), np.uint8))
        write_labels(root / "labels" / f"img{i}.txt", [Box(0, 0.5, 0.5, 0.2, 0.2)])
    return root


def test_review_session_flow(tmp_path):
    src = _make_folder(tmp_path / "auto", 3)
    s = ReviewSession(src, tmp_path / "ok", tmp_path / "bad", CLASSES)
    assert len(s.items) == 3 and len(s.boxes) == 1

    # правка: выбрать рамку, сменить класс, добавить новую, отменить
    s.selected = s.hit(0.5, 0.5)
    assert s.selected == 0
    s.set_class(5)
    assert s.boxes[0].cls == 5
    s.add_box(Box(2, 0.2, 0.2, 0.1, 0.1))
    assert len(s.boxes) == 2
    s.undo()
    assert len(s.boxes) == 1
    s.add_box(Box(2, 0.2, 0.2, 0.001, 0.001))  # случайный клик — не рамка
    assert len(s.boxes) == 1

    s.accept()
    assert (tmp_path / "ok" / "images" / "img0.jpg").exists()
    assert read_labels(tmp_path / "ok" / "labels" / "img0.txt")[0].cls == 5
    assert len(s.items) == 2

    s.reject()
    assert (tmp_path / "bad" / "images" / "img1.jpg").exists()
    assert len(s.items) == 1

    s.delete_box(0)
    s.go(+1)  # сохраняет пустую разметку
    assert read_labels(src / "labels" / "img2.txt") == []
