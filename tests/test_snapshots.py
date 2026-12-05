"""Живые кадры для сайта: vision/snapshots.py (JPEG раз в 3 с -> Supabase Storage, бакет camera)."""
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import load_config  # noqa: E402
from vision.snapshots import SnapshotUploader, make_jpeg  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class FakeStorage(BaseHTTPRequestHandler):
    received: list = []
    status = 200

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        FakeStorage.received.append((self.path, dict(self.headers), body))
        self.send_response(FakeStorage.status)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


@pytest.fixture
def storage():
    srv = HTTPServer(("127.0.0.1", 0), FakeStorage)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeStorage.received.clear()
    FakeStorage.status = 200
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


class Cam:
    """Подмена FrameSource: read() -> (кадр, номер, время)."""
    def __init__(self, frame, fid=1, ts=None):
        self.frame, self.fid, self.ts = frame, fid, time.time() if ts is None else ts
        self.reads = 0

    def read(self):
        self.reads += 1
        return self.frame, self.fid, self.ts


def frame(w=1280, h=720):
    f = np.zeros((h, w, 3), np.uint8)
    f[:, : w // 2] = (40, 120, 200)
    return f


def test_make_jpeg_downscales_and_keeps_original():
    src = frame(1280, 720)
    before = src.copy()
    jpg = make_jpeg(src, 640, 480, 60, stamp="front 05.12 09:30:00")
    img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
    assert img.shape[:2] == (360, 640)                   # пропорции сохранены, не больше 640x480
    assert np.array_equal(src, before)                   # подпись не попала в кадр детектора
    assert len(jpg) < 60_000
    small = frame(320, 240)
    img = cv2.imdecode(np.frombuffer(make_jpeg(small, 640, 480, 60), np.uint8), cv2.IMREAD_COLOR)
    assert img.shape[:2] == (240, 320)                   # маленький кадр не растягиваем
    assert make_jpeg(None) is None


def test_upload_both_cameras_overwrite(storage):
    up = SnapshotUploader({"front": Cam(frame()), "under": Cam(frame(640, 480))}, storage, "sb_secret_test")
    assert up.upload_once() == 2
    paths = sorted(p for p, _, _ in FakeStorage.received)
    assert paths == ["/storage/v1/object/camera/front.jpg", "/storage/v1/object/camera/under.jpg"]
    _, h, body = FakeStorage.received[0]
    hl = {k.lower(): v for k, v in h.items()}
    assert hl["x-upsert"] == "true" and hl["content-type"] == "image/jpeg" and hl["apikey"] == "sb_secret_test"
    assert "authorization" not in hl                     # новый ключ sb_ — без Bearer, как в events.py
    assert body[:2] == b"\xff\xd8"                       # это JPEG


def test_offline_skips_quickly_without_error():
    up = SnapshotUploader({"front": Cam(frame()), "under": Cam(frame())}, "http://127.0.0.1:9", "sb_secret_test",
                          timeout_s=1.0)
    t0 = time.time()
    assert up.upload_once() == 0 and up.online is False
    assert time.time() - t0 < 3                          # первая неудача — остальные камеры не пробуем


def test_stale_or_missing_frames_not_sent(storage):
    old = Cam(frame(), ts=time.time() - 60)              # камера пропала минуту назад
    none = Cam(None, fid=0)
    up = SnapshotUploader({"front": old, "under": none}, storage, "sb_secret_test")
    assert up.upload_once() == 0 and FakeStorage.received == []


def test_disabled_without_key_or_interval(storage):
    cam = Cam(frame())
    assert not SnapshotUploader({"front": cam}, storage, "").enabled
    assert not SnapshotUploader({"front": cam}, "", "sb_secret_test").enabled
    assert not SnapshotUploader({"front": cam}, storage, "sb_secret_test", interval_s=0).enabled
    assert SnapshotUploader({"front": cam}, storage, "", interval_s=3).upload_once() == 0 and cam.reads == 0


def test_http_error_logged_once(storage, caplog):
    FakeStorage.status = 400                              # например, бакета camera ещё нет
    up = SnapshotUploader({"front": Cam(frame())}, storage, "sb_secret_test")
    with caplog.at_level("WARNING", logger="vision.snapshots"):
        for _ in range(3):
            assert up.upload_once() == 0
    assert sum("Supabase отклонил front.jpg" in r.getMessage() for r in caplog.records) == 1


def test_config_and_migration():
    ev = load_config()["events"]
    assert ev["snapshot_bucket"] == "camera" and ev["snapshot_interval_s"] == 3 and ev["snapshot_quality"] == 60
    sql = (ROOT / "supabase" / "migrations" / "0004_camera.sql").read_text(encoding="utf-8")
    assert "'camera', 'camera', true" in sql
    low = sql.lower()
    assert "create policy" not in low and "grant insert" not in low   # писать публичным ключом нельзя


def test_site_reads_public_camera_without_secret():
    html = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    assert "/storage/v1/object/public/camera/" in html and "front" in html and "under" in html
    assert "CAM_EVERY_MS = 3000" in html
    assert "sb_secret" not in html and "service_role" not in html and "SUPABASE_SERVICE_KEY" not in html
