"""Учёт объектов по номерам трекера ByteTrack: один объект = одно событие.

ByteTrack (внутри Ultralytics) присваивает каждому объекту номер (track_id), который сохраняется
от кадра к кадру. Здесь мы:
  * считаем, сколько уникальных объектов каждого класса видели;
  * выпускаем событие ОДИН раз на объект — когда он виден >= min_frames кадров
    с уверенностью >= min_conf (защита от случайных срабатываний на 1 кадр);
  * запоминаем лучший (самый уверенный) кадр объекта для фото.
"""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from .detector import Detection


@dataclass
class Track:
    camera: str
    track_id: int
    name: str
    first_seen: float
    last_seen: float
    frames: int = 0
    best_conf: float = 0.0
    best_det: Detection | None = None
    best_crop: np.ndarray | None = None
    reported: bool = False
    class_votes: Counter = field(default_factory=Counter)


def crop(frame: np.ndarray, xyxy, pad: float = 0.15) -> np.ndarray:
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = xyxy
    px, py = (x2 - x1) * pad, (y2 - y1) * pad
    x1, y1 = int(max(0, x1 - px)), int(max(0, y1 - py))
    x2, y2 = int(min(w, x2 + px)), int(min(h, y2 + py))
    return frame[y1:y2, x1:x2].copy()


class TrackRegistry:
    def __init__(self, min_conf: float = 0.4, min_frames: int = 3, forget_s: float = 10.0,
                 class_min_conf: dict[str, float] | None = None):
        self.min_conf, self.min_frames, self.forget_s = min_conf, min_frames, forget_s
        # свой порог для отдельных классов: например, тревога "человек в воде" пишется уже с 0.25
        self.class_min_conf = {k: float(v) for k, v in (class_min_conf or {}).items()}
        self.tracks: dict[tuple[str, int], Track] = {}
        self.counts: Counter = Counter()   # уникальные объекты по классам (то, что уже стало событием)

    def update(self, dets: list[Detection], frame: np.ndarray, now: float | None = None) -> list[Track]:
        """Обновить по кадру одной камеры. Возвращает треки, которые ТОЛЬКО ЧТО стали событиями."""
        now = time.time() if now is None else now
        new_events = []
        for d in dets:
            if d.track_id is None:
                continue
            key = (d.camera, d.track_id)
            t = self.tracks.get(key)
            if t is None:
                t = self.tracks[key] = Track(d.camera, d.track_id, d.name, now, now)
            t.last_seen = now
            t.frames += 1
            t.class_votes[d.name] += d.conf
            t.name = t.class_votes.most_common(1)[0][0]  # класс — по "голосованию" за все кадры
            if d.conf > t.best_conf:
                t.best_conf, t.best_det = d.conf, d
                t.best_crop = crop(frame, d.xyxy)
            thr = self.class_min_conf.get(t.name, self.min_conf)
            if not t.reported and t.frames >= self.min_frames and t.best_conf >= thr:
                t.reported = True
                self.counts[t.name] += 1
                new_events.append(t)
        # забываем давно пропавшие объекты
        for key in [k for k, t in self.tracks.items() if now - t.last_seen > self.forget_s]:
            del self.tracks[key]
        return new_events
