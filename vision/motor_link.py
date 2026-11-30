"""Связь с ESP32: класс MotorLink и реализации — USB Serial (основная), UDP (виртуальный ESP32 / Control Hub)
и "сухой" режим.

Команды отправляются не чаще send_hz раз в секунду. Если программа зависнет и команды перестанут
приходить, ESP32 сама остановит моторы через 1 секунду (failsafe в прошивке).
Обратно ESP32 раз в секунду присылает телеметрию T (GPS, протечка, температура, pH, аккумулятор),
а при беде — LEAK / LOWBAT. Эти флаги "защёлкиваются" (как и в прошивке): сброс — перезагрузка ESP32.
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
    def __init__(self, send_hz: float = 10, status_timeout_s: float = 2.5):
        self.min_interval = 1.0 / send_hz
        self.status_timeout_s = status_timeout_s
        self._last_send = 0.0
        self.telemetry: dict | None = None   # последнее сообщение T
        self.telemetry_ts = 0.0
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
        """ESP32 (или Control Hub) присылала телеметрию недавно?"""
        return time.time() - self.last_rx < self.status_timeout_s

    def send(self, cmd: Command, force: bool = False) -> bool:
        now = time.time()
        if not force and now - self._last_send < self.min_interval:
            return False
        self._last_send = now
        try:
            self._write(encode(cmd))
            self.sent += 1
            return True
        except OSError as e:
            log.warning("Не удалось отправить команду: %s", e)
            return False

    def stop(self) -> None:
        for _ in range(3):  # на всякий случай несколько раз (UDP может потерять пакет)
            try:
                self._write(encode_stop())
            except OSError:
                pass
            time.sleep(0.05)

    def poll(self) -> None:
        """Прочитать сообщения ESP32, не блокируя программу."""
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
                    log.debug("ESP32: %s", line.strip())
                continue
            now = time.time()
            self.last_rx = now
            if msg["type"] == "T":
                self.telemetry, self.telemetry_ts = msg, now
                if msg["leak"]:
                    self._set_leak(now)
            elif msg["type"] == "LEAK":
                self._set_leak(now)
            elif msg["type"] == "LOWBAT":
                if not self.lowbat:
                    log.error("ESP32: АККУМУЛЯТОР РАЗРЯЖЕН — всё остановлено. Заряди аккумулятор и перезагрузи ESP32.")
                self._lowbat_ts = now

    def _set_leak(self, now: float) -> None:
        if not self.leak:
            log.error("ESP32: ПРОТЕЧКА! Моторы остановлены. Вытащи лодку и проверь корпус.")
        self._leak_ts = now

    @abstractmethod
    def _write(self, data: bytes) -> None: ...

    @abstractmethod
    def _read(self) -> bytes: ...

    def close(self) -> None:
        pass


class UdpMotorLink(MotorLink):
    """UDP по сети: виртуальный ESP32 (tools/fake_esp32.py) или запасной вариант — REV Control Hub."""

    def __init__(self, host: str, port: int, **kw):
        super().__init__(**kw)
        self.addr = (host, int(port))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        log.info("UDP -> %s:%d", host, port)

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
    """Основной вариант: ESP32 подключена USB-кабелем к Raspberry Pi (или к ПК для испытаний)."""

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


def make_link(kind: str, mcfg: dict) -> MotorLink:
    kw = dict(send_hz=float(mcfg.get("send_hz", 10)), status_timeout_s=float(mcfg.get("status_timeout_s", 2.5)))
    if kind == "udp":
        return UdpMotorLink(mcfg["udp_host"], mcfg["udp_port"], **kw)
    if kind == "serial":
        return SerialMotorLink(mcfg["serial_port"], mcfg["serial_baud"], **kw)
    return DryRunMotorLink(**kw)
