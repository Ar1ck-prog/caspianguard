"""Детекция + трекинг ByteTrack для одной камеры.

У каждой камеры свой экземпляр модели — у каждой свой трекер (номера объектов не путаются).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

from common.config import resolve

log = logging.getLogger("detector")


@dataclass
class Detection:
    cls: int
    name: str
    conf: float
    xyxy: tuple[float, float, float, float]   # пиксели
    track_id: int | None
    camera: str

    @property
    def cx(self) -> float:
        return (self.xyxy[0] + self.xyxy[2]) / 2

    @property
    def area(self) -> float:
        return max(0.0, self.xyxy[2] - self.xyxy[0]) * max(0.0, self.xyxy[3] - self.xyxy[1])


class Detector:
    def __init__(self, camera: str, model_path: str, device, conf: float, imgsz: int = 640,
                 tracker: str = "bytetrack.yaml", class_conf: dict[str, float] | None = None):
        from ultralytics import YOLO

        self.camera = camera
        self.model = YOLO(str(resolve(model_path)), task="detect")
        self.names: dict[int, str] = self.model.names
        self.device = device
        self.conf = conf
        self.imgsz = imgsz
        self.tracker = tracker
        self.class_conf = {k: float(v) for k, v in (class_conf or {}).items()}
        # трекеру отдаём рамки с самым низким из порогов, а потом фильтруем по классам
        self._min_conf = min([conf, *self.class_conf.values()]) if self.class_conf else conf
        log.info("[%s] модель %s, порог %.2f, устройство %s", camera, model_path, conf, device)

    def __call__(self, frame: np.ndarray) -> list[Detection]:
        r = self.model.track(frame, persist=True, tracker=self.tracker, conf=self._min_conf,
                             imgsz=self.imgsz, device=self.device, verbose=False)[0]
        b = r.boxes
        if b is None or len(b) == 0:
            return []
        ids = b.id.int().tolist() if b.id is not None else [None] * len(b)
        out = []
        for xyxy, c, s, tid in zip(b.xyxy.tolist(), b.cls.int().tolist(), b.conf.tolist(), ids):
            name = self.names.get(c, str(c))
            if s < self.class_conf.get(name, self.conf):
                continue
            out.append(Detection(c, name, float(s), tuple(xyxy), tid, self.camera))
        return out
