"""Живые кадры для сайта: раз в N секунд по одному JPEG с каждой камеры -> Supabase Storage.

Бакет camera (supabase/migrations/0004_camera.sql), файлы front.jpg и under.jpg перезаписываются каждый раз.
Работает в своём потоке и берёт последний кадр, который камера уже прочитала (FrameSource.read):
детектор не ждёт и не делает лишней работы. Сжатие JPEG 640x480 — несколько миллисекунд раз в 3 секунды.
Нет интернета или Supabase не настроен — кадр просто пропускается, очереди нет (старые кадры никому не нужны).
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

import cv2
import numpy as np
import requests

log = logging.getLogger(__name__)

CAMERA_LABEL = {"front": "front", "under": "under"}


def make_jpeg(frame: np.ndarray, max_w: int = 640, max_h: int = 480, quality: int = 60,
              stamp: str | None = None) -> bytes | None:
    """Уменьшить до max_w x max_h (с сохранением пропорций), подписать время в углу, сжать в JPEG."""
    if frame is None or frame.size == 0:
        return None
    h, w = frame.shape[:2]
    k = min(1.0, max_w / w, max_h / h)
    img = cv2.resize(frame, (max(1, round(w * k)), max(1, round(h * k))), interpolation=cv2.INTER_AREA) \
        if k < 1.0 else frame.copy()   # копия: подпись не должна попасть в кадр детектора
    if stamp:
        org = (8, 20)   # левый верхний угол: внизу кадра на сайте лежит подпись камеры
        cv2.putText(img, stamp, org, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3, cv2.LINE_AA)
        cv2.putText(img, stamp, org, cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    return buf.tobytes() if ok else None


class SnapshotUploader(threading.Thread):
    """sources: {"front": FrameSource, "under": FrameSource}. interval_s <= 0 или нет url/key — выключено."""

    def __init__(self, sources: dict, url: str, key: str, bucket: str = "camera", interval_s: float = 3.0,
                 max_w: int = 640, max_h: int = 480, quality: int = 60, max_age_s: float = 10.0,
                 timeout_s: float = 4.0):
        super().__init__(daemon=True, name="snapshots")
        self.sources = sources
        self.url, self.key = (url or "").rstrip("/"), key or ""
        self.bucket, self.interval = bucket, float(interval_s)
        self.max_w, self.max_h, self.quality = int(max_w), int(max_h), int(quality)
        self.max_age_s, self.timeout_s = float(max_age_s), float(timeout_s)
        self._stop = threading.Event()
        self._session = requests.Session()
        self.online: bool | None = None
        self._http_err: dict[int, float] = {}
        self.sent = 0

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.key and self.interval > 0 and self.sources)

    def _headers(self) -> dict:
        h = {"apikey": self.key, "Content-Type": "image/jpeg", "x-upsert": "true",
             "cache-control": "max-age=0"}   # сайт всегда получает свежий кадр, а не копию из кэша CDN
        if not self.key.startswith("sb_"):
            h["Authorization"] = f"Bearer {self.key}"
        return h

    def upload_once(self, now: float | None = None) -> int:
        """Отправить по кадру с каждой камеры. Возвращает число отправленных."""
        if not self.enabled:
            return 0
        now = time.time() if now is None else now
        sent = 0
        for name, src in self.sources.items():
            frame, fid, ts = src.read()
            if frame is None or fid == 0 or now - ts > self.max_age_s:
                continue   # камера ещё не дала кадр или пропала — старый кадр не шлём
            stamp = f"{CAMERA_LABEL.get(name, name)}  {datetime.fromtimestamp(ts).strftime('%d.%m %H:%M:%S')}"
            jpg = make_jpeg(frame, self.max_w, self.max_h, self.quality, stamp)
            if not jpg:
                continue
            try:
                r = self._session.post(f"{self.url}/storage/v1/object/{self.bucket}/{name}.jpg", data=jpg,
                                       headers=self._headers(), timeout=self.timeout_s)
                r.raise_for_status()
            except (requests.ConnectionError, requests.Timeout) as e:
                if self.online is not False:
                    log.info("Кадры для сайта: нет связи (%s) — пропускаю, пока не вернётся", type(e).__name__)
                self.online = False
                return sent   # нет интернета — остальные камеры тоже не пробуем
            except requests.HTTPError as e:
                code = e.response.status_code
                if now - self._http_err.get(code, -1e9) > 600:   # одна и та же ошибка — не чаще раза в 10 мин
                    self._http_err[code] = now
                    log.warning("Кадры для сайта: Supabase отклонил %s.jpg: %s: %s (бакет %s есть? "
                                "supabase/migrations/0004_camera.sql)", name, code, e.response.text[:150], self.bucket)
                continue
            if self.online is False:
                log.info("Кадры для сайта: связь вернулась")
            self.online = True
            sent += 1
        self.sent += sent
        return sent

    def run(self) -> None:
        log.info("Кадры для сайта: раз в %.0f с, бакет %s (%s)", self.interval, self.bucket,
                 ", ".join(f"{n}.jpg" for n in self.sources))
        while not self._stop.wait(self.interval):
            try:
                self.upload_once()
            except Exception as e:   # поток кадров не должен ронять программу
                log.exception("Кадры для сайта: ошибка %s", e)

    def stop(self) -> None:
        self._stop.set()
