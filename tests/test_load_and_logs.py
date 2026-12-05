"""Нагрузка на Pi (ограничение частоты распознавания) и строки лога про Supabase."""
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import load_config  # noqa: E402
from tests.test_dashboard import FakeSupabase, offline_store, supabase  # noqa: E402,F401  (фикстура)
from vision.main import InferLimiter  # noqa: E402


# ----------------------------------------------------------------------------- ограничение распознавания
def test_infer_limiter_5hz_per_camera():
    lim = InferLimiter(5)
    assert lim.ready("front", 10.00)
    assert not lim.ready("front", 10.05) and not lim.ready("front", 10.19)   # раньше 0,2 с — пропуск
    assert lim.ready("under", 10.05)                                       # у каждой камеры свой счёт
    assert lim.ready("front", 10.20)
    # 30 кадров/с в течение 2 с -> не больше 5 распознаваний в секунду
    lim = InferLimiter(5)
    done = sum(lim.ready("front", 100 + i / 30) for i in range(60))
    assert 9 <= done <= 11


def test_infer_limiter_off():
    for hz in (0, None, -1):
        lim = InferLimiter(hz)
        assert all(lim.ready("front", 1.0) for _ in range(5))


def test_config_load_settings():
    cfg = load_config()
    assert cfg["detector"]["max_infer_hz"] == 5
    assert cfg["cameras"]["front"]["fps"] == 10 and cfg["cameras"]["under"]["fps"] == 5


# ----------------------------------------------------------------------------- лог Supabase
def test_log_lost_and_restored_once(tmp_path, supabase, caplog):  # noqa: F811
    store = offline_store(tmp_path)
    store.add_telemetry(None, None, "esp32", None, None, None, False, humidity_pct=50.0)
    store.set_status("NOLINK", None, 9.5)
    with caplog.at_level(logging.INFO, logger="vision.events"):
        store.upload_status()
        store.upload_telemetry()
        store.upload_pending()
    lost = [r for r in caplog.records if "Supabase: нет связи" in r.getMessage()]
    assert len(lost) == 1 and lost[0].levelno == logging.WARNING      # одна строка, а не на каждую попытку
    caplog.clear()
    store.url = supabase
    with caplog.at_level(logging.INFO, logger="vision.events"):
        assert store.upload_status() and store.upload_telemetry() == 1
    msgs = [r.getMessage() for r in caplog.records]
    assert sum("связь восстановлена" in m for m in msgs) == 1
    store.close()


def test_report_once_per_minute(tmp_path, supabase, caplog):  # noqa: F811
    store = offline_store(tmp_path)
    store.url = supabase
    t0 = store._t_report
    assert store.report(t0 + 61) is None                 # за минуту ничего не ушло — молчим
    for _ in range(3):
        store.add_telemetry(None, None, "esp32", None, None, None, False, gas1=1.4)
    store.set_status("NOLINK", None, 9.5)
    assert store.upload_telemetry() == 3 and store.upload_status()
    assert store.report(t0 + 90) is None                 # минута с прошлой строки ещё не прошла
    with caplog.at_level(logging.INFO, logger="vision.events"):
        msg = store.report(t0 + 122)
    assert msg and msg.startswith("Supabase: телеметрия и пульс отправлены")
    assert "телеметрия 3 строк" in msg and "пульс 1" in msg
    assert any(r.getMessage() == msg for r in caplog.records)
    assert store.report(t0 + 183) is None                # счётчики сброшены
    store.close()
