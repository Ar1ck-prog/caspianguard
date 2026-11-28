"""Текстовый протокол "мозг -> ESP32". Одна команда = одна строка, конец строки '\\n'.

    M,L<лев>,R<прав>   моторы, мощность от -100 до 100 (минус = назад)   пример: M,L60,R40
    C,<0|1>            сборщик мусора (конвейер) выкл/вкл                пример: C,1
    A,<0|1>            тревога (светодиод/пищалка) выкл/вкл              пример: A,1
    S                  стоп всего (моторы 0, сборщик 0)

ESP32 -> мозг (раз в 0.5 с, тому, кто последним прислал команду):
    ST,<L>,<R>,<C>,<A>,<failsafe 0|1>                                    пример: ST,60,40,1,0,0

Если ESP32 не получает команд больше 1 секунды — моторы стоп (failsafe).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Command:
    left: int = 0          # -100..100
    right: int = 0         # -100..100
    collector: bool = False
    alarm: bool = False
    state: str = "IDLE"    # для окна отладки и логов (на ESP32 не отправляется)
    reason: str = ""

    def clamped(self) -> "Command":
        c = lambda v: int(max(-100, min(100, round(v))))  # noqa: E731
        return Command(c(self.left), c(self.right), self.collector, self.alarm, self.state, self.reason)


def encode(cmd: Command) -> bytes:
    """Command -> байты для отправки (все три команды одним пакетом)."""
    c = cmd.clamped()
    return f"M,L{c.left},R{c.right}\nC,{int(c.collector)}\nA,{int(c.alarm)}\n".encode("ascii")


def encode_stop() -> bytes:
    return b"S\n"


def parse_line(line: str) -> dict | None:
    """Разбор одной строки (так же, как это делает прошивка). Для тестов и виртуального ESP32."""
    line = line.strip()
    if not line:
        return None
    parts = line.split(",")
    kind = parts[0].upper()
    try:
        if kind == "M" and len(parts) == 3 and parts[1][:1].upper() == "L" and parts[2][:1].upper() == "R":
            l, r = int(parts[1][1:]), int(parts[2][1:])
            return {"type": "M", "left": max(-100, min(100, l)), "right": max(-100, min(100, r))}
        if kind in ("C", "A") and len(parts) == 2 and parts[1] in ("0", "1"):
            return {"type": kind, "on": parts[1] == "1"}
        if kind == "S" and len(parts) == 1:
            return {"type": "S"}
        if kind == "ST" and len(parts) == 6:
            l, r, c, a, f = (int(p) for p in parts[1:])
            return {"type": "ST", "left": l, "right": r, "collector": bool(c), "alarm": bool(a), "failsafe": bool(f)}
    except ValueError:
        return None
    return None
