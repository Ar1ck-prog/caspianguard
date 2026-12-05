"""CaspianGuard AI — главная программа зрения.

Запуск (из папки проекта):
    .venv\\Scripts\\python.exe -m vision.main                       # режим из config.yaml (shore/onboard)
    .venv\\Scripts\\python.exe -m vision.main --front video.mp4 --under video2.mp4   # тест на видеофайлах
    .venv\\Scripts\\python.exe -m vision.main --dry-run             # без отправки команд на лодку
    .venv\\Scripts\\python.exe -m vision.main --udp-host 127.0.0.1 --esp32-udp 127.0.0.1:4211 --front video.mp4
                                         # виртуальные хаб и ESP32: tools\\fake_esp32.py --role both
    .venv\\Scripts\\python.exe -m vision.main --benchmark 300 --no-view   # замер FPS
На Raspberry Pi:
    python -m vision.main --mode onboard
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.config import load_config  # noqa: E402
from common.log import setup_logging  # noqa: E402
from vision.capture import FrameSource  # noqa: E402
from vision.decision import DecisionMaker, apply_safety  # noqa: E402
from vision.detector import Detector  # noqa: E402
from vision.events import Event, EventStore, now_iso  # noqa: E402
from vision.gps import Esp32Gps, FakeGps, SerialGps  # noqa: E402
from vision.motor_link import apply_link_args, make_links  # noqa: E402
from vision.protocol import Command  # noqa: E402
from vision.snapshots import SnapshotUploader  # noqa: E402
from vision.tracker import TrackRegistry  # noqa: E402


def parse_source(src):
    if isinstance(src, str) and src.strip().lstrip("-").isdigit():
        return int(src)
    return src


def sensor_fields(s: dict) -> dict:
    """Строки E / B от ESP32 -> колонки телеметрии (supabase/migrations/0003_dashboard.sql)."""
    hums = [s[k] for k in ("hum1", "hum2", "hum3") if s.get(k) is not None]
    out = {k: s.get(k) for k in ("gas1", "gas2", "water1", "water2", "water3", "hopper_pct")}
    out["humidity_pct"] = round(sum(hums) / len(hums), 1) if hums else None
    return out


class InferLimiter:
    """Не чаще hz распознаваний в секунду на каждую камеру (0 / None = без ограничения).

    Кадр, пришедший раньше срока, просто ждёт: следующий цикл возьмёт самый свежий кадр камеры.
    Меньше распознаваний — меньше нагрузка и нагрев Raspberry Pi.
    """

    def __init__(self, hz: float | None):
        self.period = 1.0 / float(hz) if hz and float(hz) > 0 else 0.0
        self._last: dict[str, float] = {}

    def ready(self, camera: str, now: float) -> bool:
        if not self.period:
            return True
        last = self._last.get(camera)
        if last is not None and now - last < self.period - 1e-3:   # допуск: кадр ровно через период не пропускать
            return False
        self._last[camera] = now
        return True


def main() -> int:
    ap = argparse.ArgumentParser(description="CaspianGuard AI — зрение и управление лодкой")
    ap.add_argument("--mode", choices=["shore", "onboard"], help="переопределить mode из config.yaml")
    ap.add_argument("--front", help="источник верхней камеры: номер, файл или URL")
    ap.add_argument("--under", help="источник нижней камеры: номер, файл, URL или 'off'")
    ap.add_argument("--model", help="другая модель (.pt / .onnx / папка _ncnn_model)")
    ap.add_argument("--dry-run", action="store_true", help="не отправлять команды на лодку")
    ap.add_argument("--no-view", action="store_true", help="без окна отладки")
    ap.add_argument("--benchmark", type=int, default=0, help="обработать N кадров и показать FPS")
    ap.add_argument("--link", choices=["serial", "udp", "dry"],
                    help="СТАРЫЙ режим: всё через один канал (serial — ESP32 по USB, udp — один UDP-адрес). "
                         "Без флага — два канала из config.yaml (motor_link + telemetry_link)")
    ap.add_argument("--serial-port", help="порт ESP32 вместо автопоиска: COM5, /dev/ttyUSB0, "
                                          "/tmp/esp32_sim (симулятор tools/esp32_sim.py)")
    ap.add_argument("--udp-host", help="адрес Control Hub (по умолчанию 192.168.43.1; 127.0.0.1 — виртуальный хаб)")
    ap.add_argument("--esp32-udp", metavar="HOST[:PORT]",
                    help="ESP32 по UDP вместо USB: виртуальная ESP32 (tools/fake_esp32.py), например 127.0.0.1:4211")
    ap.add_argument("--seconds", type=float, default=0, help="завершить работу через N секунд")
    ap.add_argument("--record", help="записать окно отладки в видеофайл, например runs/demo.mp4")
    ap.add_argument("--no-upload", action="store_true",
                    help="испытания: не отправлять события в Supabase (и писать их в отдельную тестовую базу)")
    args = ap.parse_args()

    log = setup_logging("vision")
    cfg = load_config()
    mode = args.mode or cfg.get("mode", "shore")
    mcfg = cfg[mode]
    log.info("=== CaspianGuard AI, режим %s ===", mode.upper())

    # ---------------- камеры и детекторы
    overrides = {"front": args.front, "under": args.under}
    sources, detectors = {}, {}
    dcfg = cfg["detector"]
    for name, cc in cfg["cameras"].items():
        src = overrides.get(name) or cc.get("source")
        if isinstance(src, dict):
            src = src.get(mode)
        if not cc.get("enabled", True) or src is None or str(src).lower() in ("", "off", "none"):
            log.info("Камера %s выключена", name)
            continue
        sources[name] = FrameSource(name, parse_source(src), cc.get("width", 640), cc.get("height", 480),
                                    cc.get("fps", 30), loop=bool(dcfg.get("loop_video", True)) and not args.benchmark)
        imgsz = int(mcfg.get("imgsz", dcfg["imgsz"]))   # свой размер входа у режима (на Pi — 480)
        detectors[name] = Detector(name, args.model or mcfg["model"], mcfg["device"], float(cc["conf"]),
                                   imgsz, dcfg.get("tracker", "bytetrack.yaml"), dcfg.get("class_conf"))
    if not sources:
        log.error("Ни одной камеры не включено — проверь раздел cameras в config.yaml")
        return 1
    max_hz = 0.0 if args.benchmark else float(dcfg.get("max_infer_hz") or 0)   # замер FPS — без ограничения
    limiter = InferLimiter(max_hz)
    if max_hz:
        log.info("Распознавание: не чаще %.1f раз/с на камеру (detector.max_infer_hz)", max_hz)
    noframe_s = max(1.0, 2.0 * limiter.period)   # "нет кадров" — не путать с паузой ограничителя

    decision = DecisionMaker(cfg["decision"], cfg["cameras"]["front"].get("hfov_deg", 70))
    apply_link_args(cfg, args)
    link = make_links(cfg, legacy="dry" if args.dry_run else (args.link or mcfg.get("link")))
    gcfg = cfg["gps"]
    if mcfg["gps"] == "fake":
        gps = FakeGps(gcfg["fake_start"], gcfg.get("fake_max_speed_mps", 0.6))
    elif mcfg["gps"] == "esp32":
        gps = Esp32Gps(link)
    else:
        gps = SerialGps(gcfg["serial_port"], int(gcfg["baud"]))
    ecfg = cfg["events"]
    db_path, crops_dir = ecfg["db_path"], ecfg["crops_dir"]
    if args.no_upload:  # тестовые события не смешиваем с настоящими: отдельная база, без отправки
        db_path, crops_dir = "runs/test_events.sqlite", "runs/test_crops"
    store = EventStore(db_path, crops_dir, ecfg["boat_id"], ecfg["table"], ecfg["bucket"],
                       float(ecfg["upload_interval_s"]), ecfg.get("telemetry_table", "telemetry"),
                       ecfg.get("status_table", "boat_status"))
    if args.no_upload:
        store.url = ""
        log.info("Испытание: события пишутся в %s и в Supabase НЕ отправляются", db_path)
    registry = TrackRegistry(float(ecfg["min_conf"]), int(ecfg["min_frames"]),
                             class_min_conf=ecfg.get("class_min_conf"))
    telemetry_every = float(ecfg.get("telemetry_interval_s", 10))
    status_every = float(ecfg.get("status_interval_s", 10))
    t_telemetry = t_status = 0.0
    view = None
    if mcfg.get("view", True) and not args.no_view and not args.benchmark:
        from vision.debug_view import DebugView
        view = DebugView(int(cfg["debug_view"].get("max_width", 1600)),
                         args.record or cfg["debug_view"].get("record", ""))

    for s in sources.values():
        s.start()
    gps.start()
    store.start()
    # живые кадры для сайта: свой поток, берёт уже прочитанные камерой кадры — детектор не ждёт
    snaps = SnapshotUploader(sources, store.url, store.key, ecfg.get("snapshot_bucket", "camera"),
                             float(ecfg.get("snapshot_interval_s", 3)), quality=int(ecfg.get("snapshot_quality", 60)),
                             max_w=int(ecfg.get("snapshot_max_w", 640)), max_h=int(ecfg.get("snapshot_max_h", 480)))
    if snaps.enabled and not args.benchmark:
        snaps.start()

    alarm_class = cfg["decision"]["alarm_class"]
    last_fid = {n: 0 for n in sources}
    frames = {n: None for n in sources}
    dets = {n: [] for n in sources}
    fps = {n: 0.0 for n in sources}
    last_t = {n: 0.0 for n in sources}
    infer_ms = {n: [] for n in sources}
    loop_times = []
    processed = 0
    estop = False
    last_state = None
    cmd = Command(state="IDLE")
    t_last_frame = time.time()
    t_start = time.time()
    info_cache = {"t": 0.0, "pending": 0, "events": 0}

    def info() -> dict:
        """Данные для панели окна отладки (счётчики из базы обновляем раз в секунду)."""
        if time.time() - info_cache["t"] > 1:
            info_cache.update(t=time.time(), pending=store.pending_count(), events=store.total_count())
        counts = " ".join(f"{k}:{v}" for k, v in registry.counts.items())
        return {"mode": mode, "link": link.name, "link_ok": link.link_ok, "gps": gps.get(), "fps": fps,
                "events": info_cache["events"], "pending": info_cache["pending"], "counts": counts,
                "telemetry": link.telemetry if link.telem_ok else None}

    def save_telemetry(now: float) -> None:
        """Раз в telemetry_every секунд: GPS, вода, АКБ, влажность, газ, вода в корпусе, бункер, собрано -> Supabase."""
        nonlocal t_telemetry, t_status
        if now - t_status >= status_every:   # пульс: сайт показывает "в сети" и режим лодки
            t_status = now
            store.set_status(cmd.state, link.battery_v, sum(fps.values()))
        t = link.telemetry
        if now - t_telemetry < telemetry_every or not t or not link.telem_ok:
            return
        t_telemetry = now
        g = gps.get()
        store.add_telemetry(g.lat if g.fix else None, g.lon if g.fix else None, g.source,
                            t.get("temp"), t.get("ph"), link.battery_v, link.leak,
                            **sensor_fields(link.sensors))
    log.info("Работаю. %s", "Окно: ПРОБЕЛ = аварийный стоп, L = свет, Q = выход." if view else "Ctrl+C = выход.")

    try:
        while True:
            now = time.time()
            if args.seconds and now - t_start > args.seconds:
                break
            got_new = False
            for name, src in sources.items():
                frame, fid, _ = src.read()
                if frame is None or fid == last_fid[name] or not limiter.ready(name, now):
                    continue
                last_fid[name] = fid
                got_new = True
                t0 = time.perf_counter()
                dets[name] = detectors[name](frame)
                infer_ms[name].append((time.perf_counter() - t0) * 1000)
                frames[name] = frame
                if last_t[name]:
                    fps[name] = 0.9 * fps[name] + 0.1 / max(1e-3, now - last_t[name])
                last_t[name] = now
                processed += 1
                # новые объекты -> события
                for t in registry.update(dets[name], frame, now):
                    g = gps.get()
                    alarm = t.name == alarm_class
                    ev = Event("alarm" if alarm else "trash", t.name, t.best_conf, t.camera, t.track_id,
                               g.lat if g.fix else None, g.lon if g.fix else None, g.source, now_iso(),
                               priority=10 if alarm else 0)
                    store.add(ev, t.best_crop)
                    (log.warning if alarm else log.info)("СОБЫТИЕ: %s %.2f камера %s #%s  GPS %s",
                                                         t.name, t.best_conf, t.camera, t.track_id,
                                                         f"{g.lat:.5f},{g.lon:.5f}" if g.fix else "нет")

            if not got_new:
                if now - t_last_frame > noframe_s and cmd.state != "NOFRAME":
                    log.warning("Нет кадров с камер > 1 с — стоп моторов")
                    cmd = Command(state="NOFRAME", reason="no camera frames")
                    link.stop()
                link.poll()
                save_telemetry(now)
                if link.leak or link.lowbat:   # ESP32 сообщила о беде, а камер нет — всё равно показываем
                    cmd = apply_safety(cmd, link.leak, link.lowbat)
                if view:
                    if view.show(view.compose(frames, dets, cmd, info(), decision.target_id)) == "quit":
                        break
                time.sleep(0.003)
                if args.benchmark and all(s.ended or not s.is_alive() for s in sources.values()):
                    break
                continue
            t_last_frame = now

            # ---------------- решение и команда
            fw = fh = None
            if "front" in frames and frames["front"] is not None:
                fh, fw = frames["front"].shape[:2]
            cmd = decision.update(dets.get("front", []), dets.get("under", []), fw, fh, now)
            collected = decision.pop_collected()
            if estop:
                cmd = Command(0, 0, False, cmd.alarm, "STOP", "emergency stop (SPACE)", cmd.light)
            cmd = apply_safety(cmd, link.leak, link.lowbat)   # протечка / аккумулятор — важнее всего
            if link.gate and not link.link_ok:                # нет связи с хабом или ESP32 — стоп (S на хаб)
                cmd = Command(0, 0, False, cmd.alarm, "NOLINK", "no link: " + ", ".join(link.lost_channels()),
                              cmd.light)
            # "собрано" — только если конвейер правда включился (не стоим из-за связи, протечки, СТОПа; не dry-run)
            if cmd.state == "COLLECT" and link.gate:
                for cls in collected:
                    store.add_collected(cls)
                    log.info("СОБРАНО: %s (всего %d)", cls, sum(store.collected_counts().values()))
            link.send(cmd)
            link.poll()
            save_telemetry(now)
            gps.update_motion(cmd.left, cmd.right)
            if cmd.state != last_state:
                level = log.error if cmd.state in ("LEAK", "LOWBAT") else (
                    log.warning if cmd.state == "ALARM" else log.info)
                level(
                    "Состояние: %s (%s) -> L%+d R%+d, сборщик %s", cmd.state, cmd.reason, cmd.left, cmd.right,
                    "ВКЛ" if cmd.collector else "выкл")
                last_state = cmd.state

            if view:
                key = view.show(view.compose(frames, dets, cmd, info(), decision.target_id))
                if key == "quit":
                    break
                if key == "stop":
                    estop = not estop
                    log.warning("АВАРИЙНЫЙ СТОП %s", "ВКЛЮЧЁН" if estop else "снят")
                    if estop:
                        link.stop()
                if key == "light":
                    decision.light_on = not decision.light_on
                    log.info("Подводный свет %s", f"ВКЛ ({decision.light_level}%)" if decision.light_on else "ВЫКЛ")

            loop_times.append(time.time() - now)
            if args.benchmark and processed >= args.benchmark:
                break
    except KeyboardInterrupt:
        log.info("Остановка по Ctrl+C")
    finally:
        log.info("Останавливаю моторы и закрываю программу...")
        snaps.stop()
        link.close()
        for s in sources.values():
            s.stop()
        gps.stop()
        store.close()
        if view:
            view.close()

    if args.benchmark:
        dt = time.time() - t_start
        log.info("=" * 60)
        log.info("ЗАМЕР FPS: обработано %d кадров за %.1f с", processed, dt)
        for n in sources:
            ms = infer_ms[n][5:] or infer_ms[n]  # первые кадры — прогрев, не считаем
            if ms:
                log.info("  камера %-6s: детекция+трекинг %.1f мс/кадр (медиана) -> до %.1f FPS",
                         n, statistics.median(ms), 1000 / statistics.median(ms))
        log.info("  всего кадров в секунду (обе камеры): %.1f", processed / dt)
        log.info("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
