"""Захват кадров: USB-камера, видеофайл, поток по сети (rtsp/http) или камера Raspberry Pi (picamera2).

Каждая камера читается в своём потоке, наружу отдаётся только САМЫЙ СВЕЖИЙ кадр —
так нет задержки, даже если нейросеть работает медленнее камеры.
"""
from __future__ import annotations

import logging
import os
import platform
import threading
import time
from pathlib import Path

# OpenCV без этого пишет 2 строки предупреждений на каждую попытку открыть отсутствующую камеру
os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")
import cv2  # noqa: E402
import numpy as np

from common.config import resolve

log = logging.getLogger("capture")


class FrameSource(threading.Thread):
    def __init__(self, name: str, source, width: int = 640, height: int = 480, fps: int = 30, loop: bool = True):
        super().__init__(daemon=True, name=f"cam-{name}")
        self.cam_name = name
        self.source = source
        self.width, self.height, self.fps = width, height, fps
        self.loop = loop
        self._lock = threading.Lock()
        self._frame: np.ndarray | None = None
        self._frame_id = 0
        self._ts = 0.0
        self._stop = threading.Event()
        self.is_file = isinstance(source, str) and Path(resolve(source)).suffix.lower() in {
            ".mp4", ".avi", ".mov", ".mkv", ".webm", ".m4v"}
        self.ended = False      # видеофайл закончился (если не по кругу)
        self.connected = False
        self.capture_fps = 0.0
        self._last_warn = 0.0

    # --- открытие источника
    def _open(self):
        src = self.source
        if isinstance(src, str) and src.lower().startswith("picamera"):
            return _PiCamera(self.width, self.height, self.fps, int(src.split(":")[1]) if ":" in src else 0)
        if isinstance(src, int) or (isinstance(src, str) and src.isdigit()):
            idx = int(src)
            backend = cv2.CAP_DSHOW if platform.system() == "Windows" else cv2.CAP_V4L2
            cap = cv2.VideoCapture(idx, backend)
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            cap.set(cv2.CAP_PROP_FPS, self.fps)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            return cap
        path = str(resolve(src)) if self.is_file else src
        return cv2.VideoCapture(path)

    def run(self) -> None:
        cap = None
        delay = 1.0 / self.fps
        n, t_count = 0, time.time()
        while not self._stop.is_set():
            if cap is None:
                cap = self._open()
                if not cap.isOpened():
                    # сообщаем сразу, когда камера пропала, а потом не чаще раза в минуту (не засоряем журнал)
                    if self.connected or time.time() - self._last_warn > 60:
                        self._last_warn = time.time()
                        log.warning("[%s] не могу открыть источник %r, пробую снова каждые 2 с...",
                                    self.cam_name, self.source)
                    self.connected = False
                    cap.release()
                    cap = None
                    time.sleep(2)
                    continue
                if self.is_file:
                    delay = 1.0 / (cap.get(cv2.CAP_PROP_FPS) or self.fps)
                log.info("[%s] источник открыт: %r", self.cam_name, self.source)
                self.connected = True
            t0 = time.time()
            ok, frame = cap.read()
            if not ok or frame is None:
                if self.is_file and self.loop:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    continue
                if self.is_file:
                    self.ended = True
                    log.info("[%s] видеофайл закончился", self.cam_name)
                    break
                log.warning("[%s] кадр не получен — переподключаюсь", self.cam_name)
                self.connected = False
                cap.release()
                cap = None
                time.sleep(1)
                continue
            with self._lock:
                self._frame = frame
                self._frame_id += 1
                self._ts = time.time()
            n += 1
            if time.time() - t_count >= 2:
                self.capture_fps = n / (time.time() - t_count)
                n, t_count = 0, time.time()
            if self.is_file:  # видеофайл отдаём в реальном темпе, а не мгновенно
                time.sleep(max(0.0, delay - (time.time() - t0)))
        if cap is not None:
            cap.release()

    def read(self) -> tuple[np.ndarray | None, int, float]:
        """(кадр, номер кадра, время). Кадр None — пока ничего не получено."""
        with self._lock:
            return self._frame, self._frame_id, self._ts

    def stop(self, timeout: float = 3.0) -> None:
        """Остановить и ДОЖДАТЬСЯ потока: иначе он может остаться внутри OpenCV, пока Python завершается,
        и программа упадёт при выходе ("terminate called without an active exception")."""
        self._stop.set()
        if self.is_alive() and threading.current_thread() is not self:
            self.join(timeout)


class _PiCamera:
    """Обёртка picamera2 с интерфейсом как у cv2.VideoCapture (isOpened/read/release)."""

    def __init__(self, width: int, height: int, fps: int, index: int = 0):
        try:
            from picamera2 import Picamera2
        except ImportError:
            log.error("picamera2 не установлена (sudo apt install python3-picamera2). Используй USB-камеру.")
            self.cam = None
            return
        self.cam = Picamera2(index)
        cfg = self.cam.create_video_configuration(main={"size": (width, height), "format": "RGB888"},
                                                  controls={"FrameRate": fps})
        self.cam.configure(cfg)
        self.cam.start()

    def isOpened(self) -> bool:  # noqa: N802 (как в OpenCV)
        return self.cam is not None

    def read(self):
        if self.cam is None:
            return False, None
        # формат "RGB888" в picamera2 на деле отдаёт порядок BGR — как нужно OpenCV
        return True, self.cam.capture_array()

    def set(self, *_):
        return False

    def release(self) -> None:
        if self.cam is not None:
            self.cam.stop()
            self.cam.close()
            self.cam = None
