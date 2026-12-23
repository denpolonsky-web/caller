"""Очередь обработки: по одному звонку за раз, каждый в своём процессе."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque

from . import audio, llm, local_ai, screen, store
from .config import IS_WIN, ROOT, data_dir, load, read_json, write_json


def _kill(process: subprocess.Popen | None) -> None:
    """Вместе с дочерними: голоса делит отдельный процесс, один он ещё долго занимал бы компьютер."""
    if process is None or process.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=10,
                           creationflags=subprocess.CREATE_NO_WINDOW)  # fmt: skip
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        pass
    if process.poll() is None:
        process.terminate()


class Queue:
    def __init__(self, command=None):
        self._command = command or [sys.executable.replace("pythonw.exe", "python.exe"), "-m", "protokol.worker"]
        self._items: deque[tuple[str, ...]] = deque()
        self._ready = threading.Condition()
        self._process: subprocess.Popen | None = None
        self._closing = False
        self.current: tuple[str, ...] | None = None
        self.last: str = ""  # последний законченный звонок, для уведомления
        self.ask: str = ""  # запись, про которую окно спрашивает: распознать?
        self._dropped: tuple[str, ...] | None = None  # работу заменили более полной
        self._stopped: tuple[str, ...] | None = None  # работу остановили кнопкой
        self._unnamed: set[str] = set()  # чьи файлы пора назвать по-новому
        self.before = self.after = lambda: None  # кого предупредить до и после работы
        threading.Thread(target=self._loop, daemon=True).start()

    def finished(self, call_id: str) -> None:
        """Запись закончена: распознать сразу или пока только сохранить звук. Выбирают это в окне."""
        mode = load()["recognize"]
        self.add_call(call_id, "audio" if mode == "auto" else "sound")
        self.ask = call_id if mode == "ask" else ""

    def add_call(self, call_id: str, start="audio") -> None:
        """start: sound — только звук, audio — распознать, voices — заново разделить голоса, text — разобрать расшифровку."""
        path = store.call_path(call_id)
        with self._ready:
            waiting = [i for i in self._items if i[:2] == ("call", call_id)]
            now = self.current if (self.current or ())[:2] == ("call", call_id) else None
            if any(i[2] != "sound" or start == "sound" for i in [*waiting, *([now] if now else [])]):
                raise ValueError("Этот звонок уже обрабатывается")
            for item in waiting:  # попросили распознать, пока звук ещё ждал очереди: сделаем всё разом
                self._items.remove(item)
            if now:
                self._dropped = now
                _kill(self._process)
            if self.ask == call_id:
                self.ask = ""
            store.set_status(path, state="queued", stage="", progress=0, error="", start=start)
            self._items.append(("call", call_id, start))
            self._ready.notify()

    def stop(self, call_id: str = "") -> int:
        """Остановить распознавание или саммари: одной записи, а без id — всех. Сохранение звука не прерываем."""

        def ours(item) -> bool:
            return bool(item) and item[0] == "call" and item[2] != "sound" and call_id in ("", item[1])

        with self._ready:
            waiting = [i for i in self._items if ours(i)]
            for item in waiting:
                self._items.remove(item)
            now = self.current if ours(self.current) else None
            if now:
                self._stopped = now
                _kill(self._process)
        for item in waiting:
            self._settle(item[1])
        for _ in range(50):  # очередь записывает, на чём остановились
            if not now or self.current is not now:
                break
            time.sleep(0.1)
        return len(waiting) + bool(now)

    def _settle(self, call_id: str) -> None:
        """После остановки остаётся всё, что уже готово: текст по ролям или хотя бы звук, который можно слушать."""
        path = store.call_path(call_id)
        for file in store.files(path):
            if file.suffix in (".part", ".spare"):
                file.unlink(missing_ok=True)
        transcript = read_json(path / "transcript.json")
        if transcript:
            analysis = read_json(path / "analysis.json")
            if not analysis:
                from . import worker

                write_json(path / "analysis.json", analysis := worker.numbers(path, transcript))
            unread = bool(transcript["turns"]) and not analysis.get("structure")
            store.set_status(path, state="done", stage="", progress=1, error="", need_ai=unread)
        elif store.media(path, ".mp3").exists() and not any(audio._raw(path, name) for name in store.TRACKS):
            store.set_status(path, state="saved", stage="", progress=1, error="")
        else:
            store.set_status(path, state="queued", stage="", progress=0, error="", start="sound")
            with self._ready:
                self._items.append(("call", call_id, "sound"))
                self._ready.notify()

    def add_lab(self, job_id: str) -> None:
        with self._ready:
            self._items.append(("lab", job_id))
            self._ready.notify()

    def resume(self) -> None:
        """После перезапуска программы продолжить то, что не успели."""
        for path in reversed(store.all_paths()):
            status = store.status(path)
            if status.get("state") in ("queued", "running"):
                listened = status.get("stage") in ("analyze", "tension", "clean")  # стенограмма уже готова
                self.add_call(path.name, "text" if listened else status.get("start") or "audio")

    def add_waiting(self) -> int:
        """Модель появилась — разобрать всё, что ждало её."""
        found = [p for p in store.all_paths() if store.needs_ai(p)]
        for path in reversed(found):
            try:
                self.add_call(path.name, "text")
            except ValueError:
                pass
        return len(found)

    def name(self, call_id: str) -> None:
        """Название изменилось — файлы называются так же. Пока идёт обработка, их не трогаем: переименуем после неё."""
        with self._ready:
            self._unnamed.add(call_id)
            if not self.current:
                self._rename()

    def _rename(self) -> None:
        if self._unnamed:
            screen.view.close()  # открытое видео Windows не даст переименовать
        for call_id in list(self._unnamed):
            try:
                if store.rename(store.call_path(call_id)):
                    self._unnamed.discard(call_id)
            except KeyError:  # запись удалили
                self._unnamed.discard(call_id)
            except Exception as e:
                print(f"Не переименовалось {call_id}: {e}", file=sys.stderr)

    def busy(self, call_id: str) -> bool:
        with self._ready:
            return any(i[1] == call_id for i in [*self._items, self.current or ("", "")])

    def _loop(self) -> None:
        while True:
            with self._ready:
                while not self._items:
                    self._ready.wait()
                if self._closing:
                    return
                self.current = self._items.popleft()
            try:
                if self.current[2:] != ("sound",) and any(
                    ref.startswith("ollama:") for task, ref in load()["models"].items() if task != "talk"
                ):
                    local_ai.ensure()
                if self.current[2:] != ("sound",):
                    self.before()
                self._run(self.current)
            except Exception as e:
                print(f"Очередь: {e}", file=sys.stderr)
            finally:
                with self._ready:
                    if self.current[0] == "call" and self.current[2:] != ("sound",) and not self._stopped:
                        self.last = self.current[1]
                    if self.current[0] == "call" and not self._closing:
                        self._unnamed.add(self.current[1])  # распознали — теперь известна тема
                    self.current = self._dropped = self._stopped = None
                    if not self._closing:
                        self._rename()
                self.after()

    def _run(self, item: tuple[str, ...]) -> None:
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW if IS_WIN else 0
        with open(data_dir() / "worker.log", "a", encoding="utf-8") as log:
            log.write(f"\n=== {' '.join(item)}\n")
            log.flush()
            with self._ready:
                if self._dropped:
                    return
                self._process = None if self._stopped else subprocess.Popen(
                    [*self._command, *item], cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    creationflags=flags, start_new_session=not IS_WIN,
                )  # fmt: skip
            code = self._process.wait() if self._process else 0
        if self._stopped:
            self._settle(item[1])
            for name in {ref.partition(":")[2] for ref in load()["models"].values() if ref.startswith("ollama:")}:
                threading.Thread(target=llm.ollama_unload, args=(name,), daemon=True).start()  # освобождаем видеопамять
            return
        if self._dropped:
            store.set_status(store.call_path(item[1]), state="queued", stage="", start="audio")
            return
        if self._closing:  # закрыли программу посреди обработки: продолжим при следующем запуске
            if code and item[0] == "call":
                store.set_status(store.call_path(item[1]), state="queued")
        elif code and item[0] == "call":
            path = store.call_path(item[1])
            if store.status(path).get("state") == "running":  # процесс упал, не успев записать причину
                store.set_status(path, state="error", error=f"Обработка прервалась (код {code}). Подробности в worker.log")
        elif code:
            from . import lab

            if lab.get(item[1])["state"] != "error":
                lab.fail(item[1], f"Тест прервался (код {code}). Подробности в worker.log")

    def shutdown(self) -> None:
        self._closing = True
        if self._process and self._process.poll() is None:
            _kill(self._process)
            for _ in range(20):  # дать очереди записать, на чём остановились
                if self.current is None:
                    break
                time.sleep(0.1)
