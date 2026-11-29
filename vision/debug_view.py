"""Окно отладки: видео с рамками, FPS, текущая команда моторам, связь, GPS.

Клавиши в окне:
    ПРОБЕЛ — аварийный СТОП (моторы 0) / снять стоп
    L      — подводный свет вкл/выкл
    S      — сохранить снимок экрана в runs/
    Q, Esc — выход
"""
from __future__ import annotations

import time
from pathlib import Path

import cv2
import numpy as np

from common.config import ROOT, resolve

from .detector import Detection
from .protocol import Command

COLORS = {"bottle": (0, 200, 255), "plastic_bag": (255, 140, 0), "can": (220, 220, 220),
          "net_rope": (0, 220, 0), "other_trash": (220, 0, 220), "person_in_water": (0, 0, 255)}
STATE_COLORS = {"ALARM": (0, 0, 255), "COLLECT": (0, 220, 0), "APPROACH": (0, 200, 255),
                "LOST": (0, 160, 255), "PATROL": (200, 200, 200), "STOP": (0, 0, 255), "IDLE": (150, 150, 150),
                "LEAK": (0, 0, 255), "LOWBAT": (0, 0, 255), "NOFRAME": (0, 120, 255)}
WIN = "CaspianGuard AI"


def draw_dets(img: np.ndarray, dets: list[Detection], target_id: int | None = None) -> None:
    for d in dets:
        x1, y1, x2, y2 = (int(v) for v in d.xyxy)
        col = COLORS.get(d.name, (255, 255, 255))
        thick = 4 if (target_id is not None and d.track_id == target_id and d.camera == "front") else 2
        cv2.rectangle(img, (x1, y1), (x2, y2), col, thick)
        label = f"{d.name} {d.conf:.2f}" + (f" #{d.track_id}" if d.track_id is not None else "")
        (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
        cv2.rectangle(img, (x1, max(0, y1 - th - 6)), (x1 + tw + 4, y1), col, -1)
        cv2.putText(img, label, (x1 + 2, y1 - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 1)


class DebugView:
    def __init__(self, max_width: int = 1600, record: str = ""):
        self.max_width = max_width
        self.record_path = str(resolve(record)) if record else ""
        self.writer = None
        cv2.namedWindow(WIN, cv2.WINDOW_NORMAL)

    def compose(self, frames: dict[str, np.ndarray | None], dets: dict[str, list[Detection]], cmd: Command,
                info: dict, target_id: int | None) -> np.ndarray:
        h = 480
        tiles = []
        for name, frame in frames.items():
            if frame is None:
                tile = np.zeros((h, 640, 3), np.uint8)
                cv2.putText(tile, f"{name}: no signal", (20, h // 2), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 0, 255), 2)
            else:
                tile = frame.copy()
                draw_dets(tile, dets.get(name, []), target_id)
                tile = cv2.resize(tile, (int(tile.shape[1] * h / tile.shape[0]), h))
                fps = info.get("fps", {}).get(name, 0)
                cv2.putText(tile, f"{name.upper()}  {fps:.1f} FPS", (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                            (0, 0, 0), 4)
                cv2.putText(tile, f"{name.upper()}  {fps:.1f} FPS", (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                            (255, 255, 255), 2)
            tiles.append(tile)
        view = np.hstack(tiles)
        if next(iter(frames), None) == "front":  # прицел по центру передней камеры
            cx = tiles[0].shape[1] // 2
            cv2.line(view, (cx, h // 2 - 15), (cx, h // 2 + 15), (255, 255, 255), 1)

        # --- панель состояния
        panel = np.full((110, view.shape[1], 3), 25, np.uint8)
        scol = STATE_COLORS.get(cmd.state, (255, 255, 255))
        cv2.putText(panel, cmd.state, (12, 42), cv2.FONT_HERSHEY_SIMPLEX, 1.3, scol, 3)
        cv2.putText(panel, cmd.reason[:60], (12, 75), cv2.FONT_HERSHEY_SIMPLEX, 0.6, scol, 1)
        x = 330
        cv2.putText(panel, f"L {cmd.left:+4d}   R {cmd.right:+4d}", (x, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                    (255, 255, 255), 2)
        cv2.putText(panel, f"conveyor {'ON' if cmd.collector else 'off'}  light {cmd.light}%  "
                    f"alarm {'ON' if cmd.alarm else 'off'}",
                    (x, 62), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1)
        self._bar(panel, x, 75, cmd.left, "L")
        self._bar(panel, x + 160, 75, cmd.right, "R")
        x2 = x + 380
        link_col = (0, 220, 0) if info.get("link_ok") else (0, 0, 255)
        cv2.putText(panel, f"{info.get('mode', '')} | link {info.get('link', '')}: "
                    f"{'OK' if info.get('link_ok') else 'NO REPLY'}", (x2, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                    link_col, 1)
        g = info.get("gps")
        gps_txt = f"GPS {g.source}: {g.lat:.5f}, {g.lon:.5f}" if g and g.fix else "GPS: no fix"
        t = info.get("telemetry")
        if t:
            f = lambda v, unit, nd=1: "--" if v is None else f"{v:.{nd}f}{unit}"  # noqa: E731
            gps_txt += f" | water {f(t.get('temp'), 'C')} pH {f(t.get('ph'), '', 2)} bat {f(t.get('vbat'), 'V', 2)}"
        cv2.putText(panel, gps_txt[:95], (x2, 52), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
        cv2.putText(panel, f"events {info.get('events', 0)} (queue {info.get('pending', 0)})  "
                    f"counts {info.get('counts', '')}"[:90], (x2, 76), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                    (200, 200, 200), 1)
        cv2.putText(panel, "SPACE = emergency stop   L = light   S = screenshot   Q = quit", (x2, 100),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (150, 150, 150), 1)
        out = np.vstack([view, panel])
        if cmd.state in ("ALARM", "STOP", "LEAK", "LOWBAT") and int(time.time() * 3) % 2 == 0:  # мигающая рамка
            cv2.rectangle(out, (0, 0), (out.shape[1] - 1, out.shape[0] - 1), (0, 0, 255), 12)
        if out.shape[1] > self.max_width:
            k = self.max_width / out.shape[1]
            out = cv2.resize(out, (self.max_width, int(out.shape[0] * k)))
        return out

    @staticmethod
    def _bar(img, x, y, value, label):
        w = 140
        cv2.rectangle(img, (x, y), (x + w, y + 14), (80, 80, 80), 1)
        mid = x + w // 2
        end = int(mid + value / 100 * (w // 2))
        cv2.rectangle(img, (min(mid, end), y + 2), (max(mid, end), y + 12),
                      (0, 200, 0) if value >= 0 else (0, 120, 255), -1)
        cv2.line(img, (mid, y), (mid, y + 14), (255, 255, 255), 1)

    def show(self, img: np.ndarray) -> str | None:
        """Показать кадр. Возвращает 'quit' / 'stop' / None по нажатой клавише."""
        if self.record_path:
            if self.writer is None:
                Path(self.record_path).parent.mkdir(parents=True, exist_ok=True)
                self.writer = cv2.VideoWriter(self.record_path, cv2.VideoWriter_fourcc(*"mp4v"), 15,
                                              (img.shape[1], img.shape[0]))
            self.writer.write(img)
        cv2.imshow(WIN, img)
        key = cv2.waitKey(1) & 0xFF
        if key in (ord("q"), 27) or cv2.getWindowProperty(WIN, cv2.WND_PROP_VISIBLE) < 1:
            return "quit"
        if key == ord(" "):
            return "stop"
        if key == ord("l"):
            return "light"
        if key == ord("s"):
            p = ROOT / "runs" / f"screenshot_{time.strftime('%Y%m%d_%H%M%S')}.jpg"
            p.parent.mkdir(exist_ok=True)
            cv2.imwrite(str(p), img)
        return None

    def close(self) -> None:
        if self.writer is not None:
            self.writer.release()
        cv2.destroyAllWindows()
