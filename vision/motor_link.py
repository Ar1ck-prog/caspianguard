"""Связь "мозга" с лодкой: моторы (REV Control Hub) и датчики (ESP32).

ОСНОВНАЯ СХЕМА — два канала одновременно (BoatLink с двумя MotorLink внутри):
    * motor_link     — REV Control Hub по Wi-Fi (UDP 192.168.43.1:4210): команды M (моторы движения),
                       C (мотор конвейера), S (стоп). Хаб отвечает T раз в 0,5 с — это "пульс" канала.
    * telemetry_link — ESP32 по USB Serial: телеметрия T, датчики, LEAK / LOWBAT. ESP32 получает только L (свет).
    Если ЛЮБОЙ канал молчит дольше motor_link.link_loss_s (1 с), на хаб идёт S (стоп) вместо команд,
    пока оба канала снова не заработают. Хаб и сам остановит моторы, если команды перестанут приходить (failsafe 1 с).

СТАРЫЙ РЕЖИМ — всё через одну ESP32 (USB Serial) или один UDP-адрес (telemetry_link.type: none).
    Канал считается потерянным через status_timeout_s (2,5 с): старая прошивка шлёт T раз в 1 с.

Флаги LEAK / LOWBAT "защёлкиваются" (как и в прошивке): сброс — перезагрузка ESP32.
"""
from __future__ import annotations

import logging
import socket
import threading
import time
from abc import ABC, abstractmethod

from .protocol import Command, encode, encode_stop, parse_line

log = logging.getLogger("motor_link")

# USB-UART микросхемы, которые стоят на платах ESP32 (VID): CP210x, CH340/CH9102, FTDI, родной USB ESP32-S3/C3
ESP32_USB_VIDS = {0x10C4, 0x1A86, 0x0403, 0x303A}


class MotorLink(ABC):
    """Один канал связи (ESP32 или Control Hub). Сам по себе ничего не решает про безопасность — это делает BoatLink."""

    def __init__(self, send_hz: float = 10, status_timeout_s: float = 2.5, label: str = ""):
        self.min_interval = 1.0 / send_hz
        self.status_timeout_s = status_timeout_s
        self.label = label or self.__class__.__name__.replace("MotorLink", "")
        self._last_send = 0.0
        self.telemetry: dict | None = None   # последнее сообщение T
        self.telemetry_ts = 0.0
        self.sensors: dict = {}               # последние E (влажность, газ, вода) и B (бункер), без поля type
        self.sensors_ts = 0.0
        self.last_rx = 0.0
        self._leak_ts = 0.0     # когда ESP32 последний раз сообщала о протечке (LEAK или T с leak=1)
        self._lowbat_ts = 0.0
        self.sent = 0
        self._buf = ""

    @property
    def last_status(self) -> dict | None:  # старое имя (окно отладки, motor_test)
        return self.telemetry

    # ESP32 повторяет LEAK/LOWBAT каждую секунду, пока "защёлка" стоит. Поэтому флаг = "сообщала за последние 3 с":
    # после перезагрузки ESP32 он сам сбросится.
    @property
    def leak(self) -> bool:
        return time.time() - self._leak_ts < 3.0

    @property
    def lowbat(self) -> bool:
        return time.time() - self._lowbat_ts < 3.0

    @property
    def name(self) -> str:
        return self.__class__.__name__.replace("MotorLink", "")

    @property
    def link_ok(self) -> bool:
        """Устройство присылало что-нибудь осмысленное недавно?"""
        return time.time() - self.last_rx < self.status_timeout_s

    def send(self, cmd: Command, force: bool = False, parts: str = "all") -> bool:
        return self._send_bytes(encode(cmd, parts), force)

    def send_stop(self, force: bool = False) -> bool:
        return self._send_bytes(encode_stop(), force)

    def _send_bytes(self, data: bytes, force: bool) -> bool:
        now = time.time()
        if not force and now - self._last_send < self.min_interval:
            return False
        self._last_send = now
        try:
            self._write(data)
            self.sent += 1
            return True
        except OSError as e:
            log.debug("%s: не удалось отправить: %s", self.label, e)
            return False

    def stop(self) -> None:
        for _ in range(3):  # на всякий случай несколько раз (UDP может потерять пакет)
            try:
                self._write(encode_stop())
            except OSError:
                pass
            time.sleep(0.05)

    def poll(self) -> None:
        """Прочитать сообщения устройства, не блокируя программу."""
        try:
            data = self._read()
        except OSError:
            return
        if data:
            self.feed(data)

    def feed(self, data: bytes) -> None:
        """Разобрать пришедшие байты (вынесено отдельно — удобно для тестов)."""
        self._buf += data.decode("utf-8", errors="replace")
        *lines, self._buf = self._buf.split("\n")
        if len(self._buf) > 512:  # мусор без конца строки
            self._buf = ""
        for line in lines:
            msg = parse_line(line)
            if msg is None:
                if line.strip():
                    log.debug("%s: %s", self.label, line.strip())
                continue
            now = time.time()
            self.last_rx = now
            self._handle(msg, now)

    def _handle(self, msg: dict, now: float) -> None:
        if msg["type"] == "T":
            self.telemetry, self.telemetry_ts = msg, now
            if msg["leak"]:
                self._set_leak(now)
        elif msg["type"] in ("E", "B"):
            self.sensors.update({k: v for k, v in msg.items() if k != "type"})
            self.sensors_ts = now
        elif msg["type"] == "LEAK":
            self._set_leak(now)
        elif msg["type"] == "LOWBAT":
            if not self.lowbat:
                log.error("%s: АККУМУЛЯТОР РАЗРЯЖЕН — всё остановлено. Заряди аккумулятор и перезагрузи ESP32.",
                          self.label)
            self._lowbat_ts = now

    def _set_leak(self, now: float) -> None:
        if not self.leak:
            log.error("%s: ПРОТЕЧКА! Моторы остановлены. Вытащи лодку и проверь корпус.", self.label)
        self._leak_ts = now

    @abstractmethod
    def _write(self, data: bytes) -> None: ...

    @abstractmethod
    def _read(self) -> bytes: ...

    def close(self) -> None:
        pass


class UdpMotorLink(MotorLink):
    """UDP по сети: REV Control Hub (192.168.43.1) или виртуальные хаб / ESP32 (tools/fake_esp32.py)."""

    def __init__(self, host: str, port: int, **kw):
        super().__init__(**kw)
        self.addr = (host, int(port))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        log.info("%s: UDP -> %s:%d", self.label, host, int(port))

    def _write(self, data: bytes) -> None:
        self.sock.sendto(data, self.addr)

    def _read(self) -> bytes:
        chunks = b""
        while True:
            try:
                data, _ = self.sock.recvfrom(1024)
                chunks += data
            except (BlockingIOError, ConnectionResetError):  # на Windows ICMP "порт недоступен" = Reset
                return chunks
            except OSError:   # сеть пропала (Wi-Fi хаба отключился) — просто нет данных
                return chunks

    def close(self) -> None:
        self.stop()
        self.sock.close()


def find_esp32_port() -> str | None:
    from serial.tools import list_ports

    ports = list(list_ports.comports())
    for p in ports:
        if p.vid in ESP32_USB_VIDS:
            return p.device
    return None


class SerialMotorLink(MotorLink):
    """ESP32 подключена USB-кабелем к Raspberry Pi (или к ПК для испытаний)."""

    def __init__(self, port: str, baud: int = 115200, **kw):
        super().__init__(**kw)
        self.port_cfg, self.baud = port, int(baud)
        self.ser = None
        self._lock = threading.Lock()
        self._next_try = 0.0
        self._last_warn = 0.0
        self._connect()

    def _connect(self) -> None:
        import serial

        if time.time() < self._next_try:
            return
        port = find_esp32_port() if str(self.port_cfg).lower() == "auto" else self.port_cfg
        if not port:
            if time.time() - self._last_warn > 60:   # не чаще раза в минуту — не засоряем журнал
                self._last_warn = time.time()
                log.warning("ESP32 не найдена среди USB-портов. Проверь кабель (нужен кабель С ДАННЫМИ, не только "
                            "зарядка). Ищу каждые 3 с...")
            self._next_try = time.time() + 3
            return
        try:
            self.ser = serial.Serial(port, self.baud, timeout=0, write_timeout=0.2)
            time.sleep(2.0)  # при открытии порта ESP32 перезагружается — ждём старта прошивки
            self.ser.reset_input_buffer()
            log.info("Serial: ESP32 на %s, %d бод", port, self.baud)
        except Exception as e:
            log.warning("Не могу открыть %s: %s", port, e)
            self.ser = None
            self._next_try = time.time() + 3

    def _write(self, data: bytes) -> None:
        if self.ser is None:
            self._connect()
            if self.ser is None:
                raise OSError("нет соединения с ESP32")
        try:
            self.ser.write(data)
        except Exception as e:
            self.ser = None
            raise OSError(str(e)) from e

    def _read(self) -> bytes:
        if self.ser is None:
            return b""
        try:
            return self.ser.read(self.ser.in_waiting or 0)
        except Exception:
            self.ser = None
            return b""

    def close(self) -> None:
        self.stop()
        if self.ser is not None:
            self.ser.close()


class DryRunMotorLink(MotorLink):
    """Ничего не отправляет — для проверки зрения без лодки."""

    def _write(self, data: bytes) -> None:
        log.debug("DRY: %s", data.decode().replace("\n", " | "))

    def _read(self) -> bytes:
        return b""

    @property
    def link_ok(self) -> bool:
        return False


class BoatLink:
    """То, с чем работают vision.main и motor_test: один или два канала + правило "нет связи = стоп".

    motor — канал моторов (Control Hub; в старом режиме — ESP32).
    telem — канал датчиков (ESP32). None = старый режим: телеметрия приходит по каналу моторов.
    """

    def __init__(self, motor: MotorLink, telem: MotorLink | None = None, gate: bool = True):
        self.motor, self.telem = motor, telem
        self.dual = telem is not None
        self.gate = gate              # False — "сухой" режим: ничего не стопорим (некуда)
        self._lost_logged = False
        self._ever_ok = False

    # ---------------------------------------------------------------- данные
    @property
    def _src(self) -> MotorLink:
        return self.telem if self.telem is not None else self.motor

    @property
    def telemetry(self) -> dict | None:
        return self._src.telemetry

    @property
    def telemetry_ts(self) -> float:
        return self._src.telemetry_ts

    @property
    def last_status(self) -> dict | None:
        return self.telemetry

    @property
    def sensors(self) -> dict:
        """Последние E / B от ESP32 (пустой словарь, если ESP32 давно молчит)."""
        src = self._src
        return dict(src.sensors) if src.sensors and src.link_ok and time.time() - src.sensors_ts < 5 else {}

    @property
    def hub_vbat(self) -> float | None:
        """Напряжение аккумулятора хаба (его T: T,nan,nan,0,nan,nan,<В>). Только в режиме двух каналов."""
        if not self.dual or not self.motor.link_ok or not self.motor.telemetry:
            return None
        return self.motor.telemetry.get("vbat")

    @property
    def battery_v(self) -> float | None:
        """Аккумулятор лодки: делитель на ESP32, а если его нет — АКБ хаба."""
        t = self.telemetry if self._src.link_ok else None
        v = t.get("vbat") if t else None
        return v if v is not None else self.hub_vbat

    @property
    def leak(self) -> bool:
        return self.motor.leak or (self.telem is not None and self.telem.leak)

    @property
    def lowbat(self) -> bool:
        return self.motor.lowbat or (self.telem is not None and self.telem.lowbat)

    @property
    def sent(self) -> int:
        return self.motor.sent

    # ---------------------------------------------------------------- состояние связи
    @property
    def name(self) -> str:
        return f"hub {self.motor.name} + esp32 {self.telem.name}" if self.dual else self.motor.name

    @property
    def motor_ok(self) -> bool:
        return self.motor.link_ok

    @property
    def telem_ok(self) -> bool:
        return self.telem.link_ok if self.telem is not None else self.motor.link_ok

    @property
    def link_ok(self) -> bool:
        return self.motor_ok and self.telem_ok

    def lost_channels(self) -> list[str]:
        if not self.dual:
            return [] if self.motor.link_ok else ["ESP32" if isinstance(self.motor, SerialMotorLink) else "UDP"]
        out = []
        if not self.motor.link_ok:
            out.append("Control Hub")
        if not self.telem.link_ok:
            out.append("ESP32")
        return out

    # ---------------------------------------------------------------- команды
    def send(self, cmd: Command, force: bool = False) -> bool:
        """Отправить команду. Если какой-то канал молчит — вместо неё S на канал моторов."""
        if self.dual:   # свет / прочее для ESP32 — всегда, даже если хаб пропал
            self.telem.send(cmd, force, parts="aux")
        if self.gate and not self.link_ok:
            if not self._lost_logged:
                self._lost_logged = True
                where = "хаб" if self.dual else "ESP32"
                if self._ever_ok:
                    log.warning("НЕТ СВЯЗИ: %s — моторы СТОП (шлю S на %s), жду, пока связь вернётся",
                                ", ".join(self.lost_channels()), where)
                else:
                    log.info("Жду ответ: %s. Пока связи нет, на %s идёт S (стоп)",
                             ", ".join(self.lost_channels()), where)
                return self.motor.send_stop(force=True)
            self.motor.send_stop(force)
            return False
        if self._lost_logged:
            self._lost_logged = False
            log.info("Связь %s (%s) — команды идут", "восстановлена" if self._ever_ok else "есть", self.name)
        self._ever_ok = True
        return self.motor.send(cmd, force, parts="motors" if self.dual else "all")

    def stop(self) -> None:
        self.motor.stop()

    def poll(self) -> None:
        self.motor.poll()
        if self.telem is not None:
            self.telem.poll()

    def feed(self, data: bytes) -> None:   # старый интерфейс (тесты): данные от ESP32
        self._src.feed(data)

    def close(self) -> None:
        self.motor.close()
        if self.telem is not None:
            self.telem.close()


# ----------------------------------------------------------------------------- создание по config.yaml
def make_link(kind: str, mcfg: dict, label: str = "", status_timeout_s: float | None = None,
              send_hz: float | None = None) -> MotorLink:
    """Один канал: kind = udp | serial | dry. mcfg — раздел config.yaml с udp_host/udp_port/serial_port/serial_baud."""
    kw = dict(send_hz=float(send_hz or mcfg.get("send_hz", 10)),
              status_timeout_s=float(status_timeout_s or mcfg.get("status_timeout_s", 2.5)), label=label)
    if kind == "udp":
        return UdpMotorLink(mcfg["udp_host"], mcfg["udp_port"], **kw)
    if kind == "serial":
        return SerialMotorLink(mcfg["serial_port"], mcfg.get("serial_baud", 115200), **kw)
    return DryRunMotorLink(**kw)


def make_links(cfg: dict, legacy: str | None = None) -> BoatLink:
    """Каналы по config.yaml (разделы motor_link и telemetry_link).

    legacy = serial | udp | dry — принудительно старый режим "всё через один канал" (флаг --link).
    """
    m = dict(cfg["motor_link"])
    t = dict(cfg.get("telemetry_link") or {"type": "none"})
    # старый config.yaml: настройки ESP32 лежали в motor_link
    for k in ("serial_port", "serial_baud"):
        t.setdefault(k, m.get(k, "auto" if k == "serial_port" else 115200))
    send_hz = float(m.get("send_hz", 10))
    m_kind = legacy or m.get("type", "udp")
    t_kind = "none" if legacy else t.get("type", "none")

    if m_kind == "dry":
        return BoatLink(DryRunMotorLink(send_hz=send_hz, label="dry"), gate=False)
    if t_kind in ("", "none", None):   # старый режим: один канал
        src = t if m_kind == "serial" else m     # ESP32 по USB — её настройки в telemetry_link
        link = make_link(m_kind, src | {"udp_host": m.get("udp_host"), "udp_port": m.get("udp_port")},
                         label="ESP32" if m_kind == "serial" else "UDP", send_hz=send_hz,
                         status_timeout_s=float(m.get("status_timeout_s", 2.5)))
        log.info("Связь: один канал (%s) — старый режим", link.label)
        return BoatLink(link)
    loss = float(m.get("link_loss_s", 1.0))
    motor = make_link(m_kind, m, label="Control Hub", status_timeout_s=loss, send_hz=send_hz)
    telem = make_link(t_kind, t, label="ESP32", status_timeout_s=float(t.get("timeout_s", loss)), send_hz=send_hz)
    log.info("Связь: моторы -> %s (%s), датчики <- ESP32 (%s); нет любого канала > %.1f с = стоп",
             motor.label, m_kind, t_kind, loss)
    return BoatLink(motor, telem)


def apply_link_args(cfg: dict, args) -> None:
    """Флаги командной строки -> разделы motor_link / telemetry_link (общие для vision.main и motor_test)."""
    tl = cfg.setdefault("telemetry_link", {"type": "none"})
    if getattr(args, "serial_port", None):
        tl["serial_port"] = cfg["motor_link"]["serial_port"] = args.serial_port
    if getattr(args, "udp_host", None):
        cfg["motor_link"]["udp_host"] = args.udp_host
    if getattr(args, "esp32_udp", None):
        host, _, port = args.esp32_udp.partition(":")
        tl.update(type="udp", udp_host=host or "127.0.0.1", udp_port=int(port or tl.get("udp_port", 4211)))
