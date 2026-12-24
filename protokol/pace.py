"""Оценка оставшегося времени по длине записи и скорости прошлых запусков."""

from __future__ import annotations

import time

from .config import data_dir, read_json, write_json

# секунд обработки на секунду записи, пока нет своих замеров
GUESS = {"import": 0.003, "audio": 0.003, "asr": 0.06, "voices": 0.03, "assemble": 0.015, "analyze": 0.15, "tension": 0.02, "clean": 0.1}
# у файлов со стороны одна дорожка, готовить её быстрее, чем запись с микрофоном: считаем их отдельно
FILE = {"audio": 0.0005, "assemble": 0.007}
ASR = {"local:gigaam-v4": 0.04, "local:large-v3": 0.07, "local:large-v3-turbo": 0.03}  # то же для моделей речи
NO_CARD = 10  # во столько раз Whisper медленнее без видеокарты
LEARN_FROM = 60  # на коротких записях почти всё время занимает запуск
START = 6.0  # с, запуск обработки и загрузка модели


def _file():
    return data_dir() / "speed.json"


def usual(speed: dict, step: str, model: str) -> float:
    """Секунд работы шага на секунду записи: по прошлым запускам, а пока их нет, прикидка."""
    if (known := speed.get(f"{step}|{model}")) is not None:
        return known
    if model == "file" and step in FILE:
        return FILE[step]
    ref, _, device = model.partition("|")
    if step != "asr" or ref not in ASR:
        return GUESS.get(step, 0.05)
    from .asr import GIGA, IS_MAC, video_free

    slow = ref != f"local:{GIGA}" and not IS_MAC and (device == "cpu" or video_free() is None)
    return ASR[ref] * (NO_CARD if slow else 1)


def forecast(ref: str, device: str, voices: str) -> tuple[float, float]:
    """Сколько займёт файл из папки: (секунд на запуск, секунд на каждую секунду файла)."""
    speed = read_json(_file(), {}) or {}
    side = max(usual(speed, "asr", f"{ref}|{device}"), usual(speed, "voices", voices))  # речь и голоса считаются одновременно
    return START, round(side + usual(speed, "import", "") + sum(usual(speed, step, "file") for step in FILE), 5)


class Pace:
    """steps: шаг -> модель. Скорость запоминается отдельно для каждой модели."""

    def __init__(self, length: float, steps: dict[str, str], clock=time.monotonic):
        self.length, self.clock = max(1.0, length), clock
        self.speed = read_json(_file(), {}) or {}
        self.steps = dict(steps)
        self.waiting = [s for s in steps if s != "voices" or "asr" not in steps]  # голоса считаются параллельно с распознаванием
        self.running: dict[str, list[float]] = {}  # шаг -> [начало, ожидаемый конец]

    def _key(self, step: str) -> str:
        return f"{step}|{self.steps.get(step, '')}"

    def usual(self, step: str) -> float:
        return usual(self.speed, step, self.steps.get(step, "")) * self.length

    def begin(self, step: str) -> None:
        if step in self.waiting:
            self.waiting.remove(step)
        now = self.clock()
        self.running[step] = [now, now + self.usual(step)]

    def move(self, step: str, part: float) -> None:
        """part: доля шага от 0 до 1. Чем она больше, тем больше вес текущей скорости."""
        if step not in self.running or part <= 0:
            return
        now, began = self.clock(), self.running[step][0]
        trust = min(1.0, part * 4) ** 2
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
        """Секунд до конца. Из параллельных шагов берётся самый долгий."""
        now = self.clock()
        return max([0.0, *(end - now for _, end in self.running.values())]) + sum(map(self.usual, self.waiting))
