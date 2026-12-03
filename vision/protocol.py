"""Текстовый протокол "мозг (Raspberry Pi / ПК) <-> ESP32 / REV Control Hub". Одна строка = одно сообщение, '\\n'.

Основная схема — два канала (vision/motor_link.py):
    Pi -> Control Hub (UDP 4210):  M, C, A, S       хаб -> Pi: T,nan,nan,0,nan,nan,<АКБ хаба> раз в 0,5 с
    Pi -> ESP32 (USB Serial):      L, A             ESP32 -> Pi: T, E, B, LEAK, LOWBAT (датчики)
Старый режим — всё через одну ESP32 (или один UDP-адрес): M, C, L, A, S.

Мозг -> ESP32:
    M,<лев>,<прав>   моторы, мощность -100..100 (минус = назад)     пример: M,60,-40
    C,<0|1>          конвейер выкл/вкл                               пример: C,1
    L,<0..100>       яркость подводного света, %                     пример: L,70
    A,<0|1>          тревога "человек в воде": ESP32 — мигалка и зуммер, хаб — красный светодиод и вибрация геймпада
    S                стоп: моторы 0 сразу, конвейер выкл

ESP32 -> мозг:
    T,<lat>,<lon>,<leak 0|1>,<temp>,<ph>,<vbat>   раз в секунду, нет значения = nan
    E,<hum1>,<hum2>,<hum3>,<gas1>,<gas2>,<water1>,<water2>,<water3>
                     раз в секунду (через 0,5 с после T): влажность DHT11 ×3 (%), газ MQ ×2 (В на выходе
                     датчика, 0..5), water sensor ×3 (В, 0..3,3). Нет датчика = nan
    B,<pct>,<cm>     уровень бункера HC-SR04 (если включён в прошивке): заполнение % и расстояние, см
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
    alarm: bool = False    # тревога "человек в воде": команда A (мигалка и зуммер на ESP32, светодиод хаба)
    state: str = "IDLE"
    reason: str = ""
    light: int = 0         # подводный свет 0..100

    def clamped(self) -> "Command":
        c = lambda v, lo=-100: int(max(lo, min(100, round(v))))  # noqa: E731
        return Command(c(self.left), c(self.right), self.collector, self.alarm, self.state, self.reason,
                       c(self.light, 0))


# Какие строки уходят в какой канал:
#   all    — старый режим "всё через одну ESP32" (или один UDP): M, C, L, A
#   motors — REV Control Hub: моторы движения и конвейер (M, C) + тревога (A: красный светодиод хаба)
#   aux    — ESP32 в режиме двух каналов: подводный свет (L) + тревога (A: мигалка и зуммер)
PARTS = ("all", "motors", "aux")


def encode(cmd: Command, parts: str = "all") -> bytes:
    """Command -> байты для отправки (все команды одним пакетом)."""
    c = cmd.clamped()
    lines = []
    if parts in ("all", "motors"):
        lines += [f"M,{c.left},{c.right}", f"C,{int(c.collector)}"]
    if parts in ("all", "aux"):
        lines.append(f"L,{c.light}")
    lines.append(f"A,{int(c.alarm)}")
    return ("\n".join(lines) + "\n").encode("ascii")


def encode_stop() -> bytes:
    return b"S\n"


E_FIELDS = ("hum1", "hum2", "hum3", "gas1", "gas2", "water1", "water2", "water3")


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
        if kind == "A" and len(parts) == 2 and parts[1].strip() in ("0", "1"):
            return {"type": "A", "on": parts[1].strip() == "1"}
        if kind == "L" and len(parts) == 2:
            v = _int(parts[1])
            return {"type": "L", "level": v} if 0 <= v <= 100 else None
        if kind == "S" and len(parts) == 1:
            return {"type": "S"}
        if kind == "T" and len(parts) == 7:
            return {"type": "T", "lat": _num(parts[1]), "lon": _num(parts[2]), "leak": parts[3].strip() == "1",
                    "temp": _num(parts[4]), "ph": _num(parts[5]), "vbat": _num(parts[6])}
        if kind == "E" and len(parts) == 1 + len(E_FIELDS):
            return {"type": "E", **{k: _num(v) for k, v in zip(E_FIELDS, parts[1:])}}
        if kind == "B" and len(parts) == 3:
            return {"type": "B", "hopper_pct": _num(parts[1]), "hopper_cm": _num(parts[2])}
        if kind in ("LEAK", "LOWBAT") and len(parts) == 1:
            return {"type": kind}
    except ValueError:
        return None
    return None
