"""Текстовый протокол "мозг (Raspberry Pi / ПК) <-> ESP32". Одна строка = одно сообщение, конец '\\n'.

Мозг -> ESP32:
    M,<лев>,<прав>   моторы, мощность -100..100 (минус = назад)     пример: M,60,-40
    C,<0|1>          конвейер выкл/вкл                               пример: C,1
    L,<0..100>       яркость подводного света, %                     пример: L,70
    S                стоп: моторы 0 сразу, конвейер выкл

ESP32 -> мозг:
    T,<lat>,<lon>,<leak 0|1>,<temp>,<ph>,<vbat>   раз в секунду, нет значения = nan
    LEAK             протечка (моторы стоят до перезагрузки ESP32)
    LOWBAT           аккумулятор разряжен (всё стоит до перезагрузки ESP32)
    # ...            текст для человека — пропускаем

Если ESP32 не получает команд больше 1 секунды — моторы стоп (failsafe).
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Command:
    left: int = 0          # -100..100
    right: int = 0         # -100..100
    collector: bool = False
    alarm: bool = False    # тревога "человек в воде" — для окна отладки, событий и логов (на ESP32 не отправляется)
    state: str = "IDLE"
    reason: str = ""
    light: int = 0         # подводный свет 0..100

    def clamped(self) -> "Command":
        c = lambda v, lo=-100: int(max(lo, min(100, round(v))))  # noqa: E731
        return Command(c(self.left), c(self.right), self.collector, self.alarm, self.state, self.reason,
                       c(self.light, 0))


def encode(cmd: Command) -> bytes:
    """Command -> байты для отправки (все команды одним пакетом)."""
    c = cmd.clamped()
    return f"M,{c.left},{c.right}\nC,{int(c.collector)}\nL,{c.light}\n".encode("ascii")


def encode_stop() -> bytes:
    return b"S\n"


def _int(s: str) -> int:
    s = s.strip()
    if not s or len(s) > 6 or not s.lstrip("+-").isdigit():
        raise ValueError(s)
    return int(s)


def _num(s: str) -> float | None:
    """'43.646' -> 43.646; 'nan' / '' -> None."""
    s = s.strip().lower()
    if s in ("", "nan", "-nan", "inf", "-inf"):
        return None
    v = float(s)
    return None if math.isnan(v) or math.isinf(v) else v


def parse_line(line: str) -> dict | None:
    """Разбор одной строки (так же, как прошивка). Для связи, тестов и виртуального ESP32."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    parts = line.split(",")
    kind = parts[0].upper()
    try:
        if kind == "M" and len(parts) == 3:
            return {"type": "M", "left": max(-100, min(100, _int(parts[1]))),
                    "right": max(-100, min(100, _int(parts[2])))}
        if kind == "C" and len(parts) == 2 and parts[1].strip() in ("0", "1"):
            return {"type": "C", "on": parts[1].strip() == "1"}
        if kind == "L" and len(parts) == 2:
            v = _int(parts[1])
            return {"type": "L", "level": v} if 0 <= v <= 100 else None
        if kind == "S" and len(parts) == 1:
            return {"type": "S"}
        if kind == "T" and len(parts) == 7:
            return {"type": "T", "lat": _num(parts[1]), "lon": _num(parts[2]), "leak": parts[3].strip() == "1",
                    "temp": _num(parts[4]), "ph": _num(parts[5]), "vbat": _num(parts[6])}
        if kind in ("LEAK", "LOWBAT") and len(parts) == 1:
            return {"type": kind}
    except ValueError:
        return None
    return None
