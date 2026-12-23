"""Сколько осталось до готового текста: по длине записи и по тому, как быстро этот компьютер работает на самом деле."""

from __future__ import annotations

import time

from .config import data_dir, read_json, write_json

# секунд работы на секунду записи, пока компьютер себя не показал; дальше берём измеренное
GUESS = {"audio": 0.003, "asr": 0.12, "voices": 0.03, "assemble": 0.015, "analyze": 0.15, "tension": 0.02, "clean": 0.1}
LEARN_FROM = 60  # на записях короче минуты больше времени уходит на запуск, чем на работу


def _file():
    return data_dir() / "speed.json"


class Pace:
    """steps — предстоящие шаги: имя → чем делаем (модель). Скорость у каждой модели своя."""

    def __init__(self, length: float, steps: dict[str, str], clock=time.monotonic):
        self.length, self.clock = max(1.0, length), clock
        self.speed = read_json(_file(), {}) or {}
        self.steps = dict(steps)
        self.waiting = [s for s in steps if s != "voices" or "asr" not in steps]  # голоса идут рядом с распознаванием
        self.running: dict[str, list[float]] = {}  # шаг → когда начали, когда должен закончиться

    def _key(self, step: str) -> str:
        return f"{step}|{self.steps.get(step, '')}"

    def usual(self, step: str) -> float:
        return self.speed.get(self._key(step), GUESS.get(step, 0.05)) * self.length

    def begin(self, step: str) -> None:
        if step in self.waiting:
            self.waiting.remove(step)
        now = self.clock()
        self.running[step] = [now, now + self.usual(step)]

    def move(self, step: str, part: float) -> None:
        """Чем дальше шаг продвинулся, тем больше верим его собственной скорости, а не обычной."""
        if step not in self.running or part <= 0:
            return
        now, began = self.clock(), self.running[step][0]
        trust = min(1.0, part * 4) ** 2  # в самом начале время уходит на запуск, скорости по нему не видно
        whole = (now - began) / min(1.0, part) * trust + self.usual(step) * (1 - trust)
        self.running[step][1] = max(now, began + whole)

    def end(self, step: str) -> None:
        if step not in self.running:
            return
        spent = self.clock() - self.running.pop(step)[0]
        if self.length >= LEARN_FROM:
            rate, old = spent / self.length, self.speed.get(self._key(step))
            self.speed[self._key(step)] = round(rate if old is None else (old + rate) / 2, 5)

    def save(self) -> None:
        write_json(_file(), self.speed)

    def left(self) -> float:
        """Секунд до конца. Шаги, которые идут одновременно, считаем по самому долгому."""
        now = self.clock()
        return max([0.0, *(end - now for _, end in self.running.values())]) + sum(map(self.usual, self.waiting))
