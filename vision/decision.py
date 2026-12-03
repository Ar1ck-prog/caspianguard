"""Модуль решений: что делать лодке по тому, что видят камеры.

Приоритеты (сверху — важнее):
  1. ALARM   — человек в воде (на любой камере N кадров подряд): моторы СТОП, тревога. Держится
               alarm_hold_s секунд после того, как человек пропал.
  2. COLLECT — мусор рядом: плывём прямо collect_s секунд со включённым сборщиком.
  3. APPROACH— мусор впереди: поворачиваем к нему (угол по положению рамки по горизонтали) и плывём.
  4. LOST    — цель только что пропала (< lost_s): продолжаем последнюю команду.
  5. PATROL  — ничего не видно: зигзаг (прямо, влево, прямо, вправо...).
Нижняя камера видит мусор — сборщик включается (кроме тревоги).
Поверх всего — apply_safety(): ПРОТЕЧКА (LEAK) и РАЗРЯЖЕННЫЙ АККУМУЛЯТОР (LOWBAT) от ESP32 = всё стоп.
Подводный свет: decision.light_level из config.yaml, вкл/выкл клавишей L в окне отладки.

Знак поворота: цель справа -> левый мотор сильнее правого -> лодка поворачивает вправо.
"""
from __future__ import annotations

from .detector import Detection
from .protocol import Command


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def apply_safety(cmd: Command, leak: bool, lowbat: bool) -> Command:
    """Сигналы ESP32 важнее всего: протечка или разряженный аккумулятор — моторы и конвейер стоп.
    (ESP32 и сама уже всё остановила — здесь мы просто не спорим с ней и показываем причину.)"""
    if leak:
        return Command(0, 0, False, cmd.alarm, "LEAK", "WATER INSIDE THE HULL", cmd.light)
    if lowbat:
        return Command(0, 0, False, cmd.alarm, "LOWBAT", "battery low - charge it", 0)
    return cmd


class DecisionMaker:
    def __init__(self, dcfg: dict, hfov_deg: float = 70.0):
        self.c = dcfg
        self.hfov = float(hfov_deg)
        self.targets = set(dcfg["target_classes"])
        self.alarm_class = dcfg["alarm_class"]
        self.alarm_streak = 0
        self.alarm_until = -1.0
        self.collect_until = -1.0
        self.target_id: int | None = None
        self.last_target_time = -1e9
        self.last_cmd = Command(state="IDLE")
        self.patrol_t0: float | None = None
        self.state = "IDLE"
        self.light_level = int(dcfg.get("light_level", 0))
        self.light_on = True
        # "собрано": лодка подошла к мусору вплотную и включила конвейер (вход в COLLECT). Это оценка —
        # камера не видит, что предмет действительно заехал на конвейер. Один трек считается один раз.
        self._collected: list[str] = []
        self._counted: set[int | None] = set()

    def pop_collected(self) -> list[str]:
        """Классы мусора, собранного с прошлого вызова (для счётчиков и Supabase)."""
        out, self._collected = self._collected, []
        return out

    # ---------------------------------------------------------------- помощники
    def angle_to(self, det: Detection, frame_w: int) -> float:
        """Угол до цели в градусах: минус — слева, плюс — справа."""
        return (det.cx / frame_w - 0.5) * self.hfov

    def steer(self, speed: float, angle: float) -> tuple[float, float]:
        turn = clamp(float(self.c["turn_gain"]) * angle, -float(self.c["max_turn"]), float(self.c["max_turn"]))
        return speed + turn, speed - turn

    def is_close(self, det: Detection, w: int, h: int) -> bool:
        return det.area / (w * h) >= float(self.c["close_area"]) or det.xyxy[3] / h >= float(self.c["close_bottom"])

    def pick_target(self, dets: list[Detection], w: int, h: int) -> Detection | None:
        cands = [d for d in dets if d.name in self.targets]
        if not cands:
            return None
        for d in cands:  # держимся за ту же цель, пока она видна (не дёргаемся между объектами)
            if self.target_id is not None and d.track_id == self.target_id:
                return d
        # иначе — ближайшая: большая рамка и низко в кадре
        return max(cands, key=lambda d: d.area / (w * h) + 0.3 * d.xyxy[3] / h)

    def patrol(self, now: float) -> Command:
        p = self.c["patrol"]
        if self.patrol_t0 is None:
            self.patrol_t0 = now
        leg, turn_s = float(p["leg_s"]), float(p["turn_s"])
        speed, turn = float(p["speed"]), float(p["turn"])
        t = (now - self.patrol_t0) % (2 * (leg + turn_s))
        if t < leg:
            return Command(speed, speed, state="PATROL", reason="zigzag: straight")
        if t < leg + turn_s:
            return Command(speed - turn, speed + turn, state="PATROL", reason="zigzag: turn left")
        if t < 2 * leg + turn_s:
            return Command(speed, speed, state="PATROL", reason="zigzag: straight")
        return Command(speed + turn, speed - turn, state="PATROL", reason="zigzag: turn right")

    # ---------------------------------------------------------------- главный метод
    def update(self, front: list[Detection], under: list[Detection],
               frame_w: int | None, frame_h: int | None, now: float) -> Command:
        c = self.c
        # 1. тревога
        person = [d for d in front + under if d.name == self.alarm_class]
        self.alarm_streak = self.alarm_streak + 1 if person else 0
        if self.alarm_streak >= int(c["alarm_frames"]):
            self.alarm_until = now + float(c["alarm_hold_s"])
        if now < self.alarm_until:
            self.collect_until = -1.0
            self.patrol_t0 = None
            where = person[0].camera if person else "lost"
            return self._out(Command(0, 0, False, True, "ALARM", f"PERSON IN WATER ({where})"))

        under_trash = bool(c.get("under_collect", True)) and any(d.name in self.targets for d in under)
        target = self.pick_target(front, frame_w, frame_h) if frame_w and frame_h else None

        # 2. сбор
        if now < self.collect_until:
            speed = float(c["collect_speed"])
            l, r = self.steer(speed, self.angle_to(target, frame_w) * 0.5) if target else (speed, speed)
            return self._out(Command(l, r, True, False, "COLLECT", "collecting"))

        # 3. подход к цели
        if target is not None:
            self.patrol_t0 = None
            self.target_id = target.track_id
            self.last_target_time = now
            angle = self.angle_to(target, frame_w)
            if self.is_close(target, frame_w, frame_h):
                self.collect_until = now + float(c["collect_s"])
                if target.track_id is None or target.track_id not in self._counted:
                    self._collected.append(target.name)
                    if target.track_id is not None:
                        self._counted.add(target.track_id)
                        if len(self._counted) > 1000:
                            self._counted.clear()
                speed = float(c["collect_speed"])
                return self._out(Command(speed, speed, True, False, "COLLECT", f"{target.name} close"))
            l, r = self.steer(float(c["approach_speed"]), angle)
            return self._out(Command(l, r, under_trash, False, "APPROACH",
                                     f"{target.name} #{target.track_id} {angle:+.0f}deg"))

        # 4. цель только что пропала — продолжаем
        if now - self.last_target_time < float(c["lost_s"]) and self.last_cmd.state in ("APPROACH", "LOST"):
            lc = self.last_cmd
            return self._out(Command(lc.left, lc.right, under_trash, False, "LOST", "target lost, keep course"))

        # 5. патруль
        self.target_id = None
        cmd = self.patrol(now)
        cmd.collector = under_trash
        return self._out(cmd)

    def _out(self, cmd: Command) -> Command:
        cmd.light = self.light_level if self.light_on else 0
        cmd = cmd.clamped()
        self.last_cmd = cmd
        self.state = cmd.state
        return cmd
