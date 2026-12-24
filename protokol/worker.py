"""Обработка одного звонка, запускается отдельным процессом.

    python -m protokol.worker call <id> [sound | audio | voices | text]
    python -m protokol.worker lab <id>
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
import traceback
from pathlib import Path

from . import analyze, asr, audio, edit, lab, ledger, llm, metrics, screen, store, tension, voices
from .pace import Pace
from .config import IS_WIN, load, read_json, write_json
from .turns import assemble

STAGES = ("import", "audio", "asr", "assemble", "clean", "analyze", "tension")


class Progress:
    """Статус обработки: шаг, доля, время шагов и остаток. Пишется не чаще двух раз в секунду."""

    def __init__(self, path, pace: Pace | None = None):
        self.path, self.times, self.warnings, self.pace = path, {}, [], pace
        self._stage, self._began, self._last = "", time.monotonic(), 0.0
        self._lock = threading.Lock()  # stage и beside вызываются из разных потоков
        self._write(state="running", stage="", progress=0, error="", warnings=[], times={}, need_ai=False, began=time.time())

    def _write(self, **fields) -> None:
        with self._lock:
            # left_at нужен окну, чтобы самому отсчитывать время между обновлениями
            store.set_status(self.path, **fields, left=self.pace and round(self.pace.left(), 1), left_at=time.time())

    def stage(self, name: str) -> None:
        self._close()
        self._stage, self._began = name, time.monotonic()
        if self.pace:
            self.pace.begin(name)
        self._write(stage=name, progress=0, times=self.times, warnings=self.warnings)

    def _close(self) -> None:
        if self._stage:
            self.times[self._stage] = round(time.monotonic() - self._began, 1)
            if self.pace:
                self.pace.end(self._stage)

    def __call__(self, value: float) -> None:
        if self.pace:
            self.pace.move(self._stage, value)
        if time.monotonic() - self._last > 0.5:
            self._last = time.monotonic()
            self._write(progress=round(min(1.0, value), 3))

    def beside(self, name: str, value: float) -> None:
        """Прогресс параллельного шага: 0 начало, 1 конец."""
        if self.pace:
            self.pace.begin(name) if not value else self.pace.end(name) if value >= 1 else self.pace.move(name, value)
            self._write()

    def warn(self, text: str) -> None:
        if text and text not in self.warnings:
            self.warnings.append(text)
            self._write(warnings=self.warnings)

    def need_ai(self) -> None:
        self._write(need_ai=True)

    def finish(self, state="done") -> None:
        self._close()
        if self.pace:
            self.pace.save()
        self.pace = None
        self._write(state=state, stage="", progress=1, times=self.times, warnings=self.warnings)


def listen(path, tracks, ctx, progress, words=None, ref="") -> tuple[list[dict], dict, dict, bool]:
    """Распознавание и разделение голосов в двух потоках.

    Если words передан, распознавание пропускается. ref: другая модель вместо выбранной в настройках."""
    cfg, meta, again = load(), store.meta(path), words is not None
    voice_track = "others" if "others" in tracks else "all" if "all" in tracks else None
    box: dict = {"segments": [], "error": ""}
    alone = voice_track == "others" and meta["others_count"] == 1

    def told(part: float) -> None:
        progress(part) if again else progress.beside("voices", part)

    def split():
        try:
            if voices.ready():
                count = meta["others_count"] + (1 if voice_track == "all" and meta["others_count"] else 0)
                told(0)
                box["segments"] = voices.diarize_apart(
                    tracks[voice_track], count, cfg["voices"] == "exact", lambda part: told(min(max(part, 0.001), 0.999))
                )
                told(1)
            else:
                box["error"] = "Модели голосов не скачаны, собеседники не разделены. Запустите установку ещё раз."
        except Exception as e:
            box["error"] = f"Не удалось разделить собеседников: {e}"

    thread = None
    if voice_track and not alone:
        thread = threading.Thread(target=split, daemon=True)
        thread.start()
    if not again:
        words, note = asr.transcribe(tracks, ref or cfg["models"]["asr"], ctx, progress)
        progress.beside("asr", 1)
        progress.warn(note)
        write_json(path / "words.json", words)  # нужны для start=voices
    if thread:
        thread.join()
        progress.warn(box["error"])

    progress.stage("assemble")
    turns, echo = assemble(words, box["segments"])
    if echo >= 3:
        progress.warn("Микрофон слышал звук из колонок, повторы убраны. В наушниках ваш голос будет чище.")

    keys = sorted({t["speaker"] for t in turns}, key=lambda k: (k != "me", k))
    prints: dict = {}
    if voices.EMBEDDING.exists():
        try:
            maker = voices.Prints()
            for key in keys:
                own = [t for t in turns if t["speaker"] == key]
                vector = maker.of(tracks[own[0]["track"]], [(t["start"], t["end"]) for t in own])
                if vector:
                    prints[key] = vector
        except Exception as e:
            progress.warn(f"Голоса не удалось сравнить со знакомыми: {e}")
    return turns, prints, name_speakers(keys, prints, cfg["my_name"]), echo > 0


def name_speakers(keys: list[str], prints: dict, my_name: str, library=None) -> dict:
    found = voices.recognize({k: v for k, v in prints.items() if k != "me"}, library)
    out, n = {}, 0
    for key in keys:
        if key == "me":
            out[key] = {"name": my_name, "known": True}
            continue
        n += 1
        name, score = found.get(key, ("", 0))
        name = my_name if name == voices.ME else name
        # свой голос уже на дорожке микрофона
        if name == my_name and "me" in keys:
            name, score = "", 0
        sure = score >= voices.SURE
        out[key] = {"name": name if sure else f"Спикер {n}", "known": sure, "guess": "" if sure else name, "score": score}
    return out


def numbers(path, transcript: dict) -> dict:
    """Статистика и напряжённость без языковой модели."""
    turns, duration = transcript["turns"], store.meta(path)["duration"]
    out = {"metrics": metrics.compute(turns, duration)}
    out["tension"] = tension.compute(turns, duration, out["metrics"]["interruptions"], None, load()["tension_weights"])
    return out


def fetch_sound(path, source: Path, progress) -> dict:
    """Звук из файла папки «На расшифровку»."""
    if IS_WIN:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # пока считаем, компьютер не засыпает
    if not source.exists():
        raise RuntimeError("Файла уже нет в папке")
    progress.stage("import")
    return store.update_meta(path, duration=round(audio.import_file(source, path, progress), 1))


def process(call_id: str, start: str = "audio") -> None:
    path = store.call_path(call_id)
    meta, cfg, ctx = store.meta(path), load(), llm.Context(call_id)
    transcript = read_json(path / "transcript.json")
    words = read_json(path / "words.json") if start == "voices" else None
    if start == "voices" and not (words and transcript):
        start = "audio"
    ref, origin = meta.get("asr") or cfg["models"]["asr"], meta.get("origin")
    outside = bool(origin) and start == "audio" and not store.track(path, "all", ".flac").exists()  # звук ещё в исходном файле
    steps = {} if start == "text" and transcript else {"audio": "", "assemble": "", "voices": cfg["voices"]}
    if steps and not words:
        steps["asr"] = f"{ref}|{cfg['asr_device']}"
    if steps and origin:
        steps |= {"audio": "file", "assemble": "file"}
    if outside:
        steps["import"] = ""
    steps |= {t: cfg["models"][t] for t in ("analyze", "tension", "clean") if not cfg["models"][t].startswith("off:")}
    progress = Progress(path, Pace(meta["duration"] or 0, steps) if steps and start != "sound" else None)

    if start == "sound":  # только подготовить звук для прослушивания
        progress.stage("audio")
        tracks = audio.finalize(path, meta["duration"])
        mine, strip = audio.outline(tracks)
        audio.polish(path, tracks, mine, echo=False, keep=True)
        screen.add_sound(path)
        store.update_meta(path, duration=round(max(len(t) for t in tracks.values()) / audio.RATE, 1), strip=strip)
        return progress.finish("done" if transcript else "saved")

    if start in ("audio", "voices") or not transcript:
        if outside:
            meta = fetch_sound(path, Path(origin["path"]), progress)
        progress.stage("audio")
        tracks = audio.finalize(path, meta["duration"])
        meta = store.update_meta(path, duration=round(max(len(t) for t in tracks.values()) / audio.RATE, 1))
        progress.stage("voices" if words else "asr")
        turns, prints, speakers, echo = listen(path, tracks, ctx, progress, words, ref)
        if not words:
            audio.polish(path, tracks, [(t["start"], t["end"]) for t in turns if t["speaker"] == "me"], echo)
            screen.add_sound(path)
        metrics.acoustics(turns, tracks)
        write_json(path / "voiceprints.json", prints)
        if "me" in prints:
            voices.learn(voices.ME, prints["me"])
        transcript = {"asr": transcript["asr"] if words else ref, "speakers": speakers, "turns": turns}
        (path / "analysis.json").unlink(missing_ok=True)  # старый анализ ссылается на старые реплики
        write_json(path / "transcript.json", transcript)
        store.index_call(path)
        del tracks

    turns = transcript["turns"]
    names = {k: v["name"] for k, v in transcript["speakers"].items()}
    analysis = numbers(path, transcript)
    cuts = analysis["metrics"]["interruptions"]
    # старое саммари остаётся, пока не готово новое
    if start == "text" and (old := (read_json(path / "analysis.json", {}) or {}).get("structure")):
        analysis["structure"] = old
    write_json(path / "analysis.json", analysis)  # окно покажет текст, не дожидаясь саммари
    if not turns:
        progress.warn("В записи не нашлось речи.")
        return progress.finish()

    offline = False

    def step(task, title, run):
        """Ошибка шага попадает в предупреждения и не прерывает остальные."""
        nonlocal offline
        ref = cfg["models"][task]
        if ref.startswith("off:") or (offline and ref.startswith("ollama:")):
            return None
        progress.stage(task)
        try:
            return run(ref)
        except llm.Offline:  # Ollama не запущена, окно предложит включить
            offline = True
            progress.need_ai()
            return None
        except (llm.ModelError, llm.keys.KeyError_, ledger.LimitReached) as e:
            progress.warn(f"{title}: {e}")
            return None

    found = step("analyze", "Решения и задачи не выделены",
                 lambda ref: analyze.structure(turns, names, meta["marks"], ref, ctx, progress))  # fmt: skip
    if found:
        analysis["structure"] = found
        write_json(path / "analysis.json", analysis)
    scores = step("tension", "Напряжённость посчитана только по голосу и перебиваниям",
                  lambda ref: analyze.tension_text(turns, names, meta["duration"], ref, ctx))  # fmt: skip
    if scores:
        analysis["tension"] = tension.compute(turns, meta["duration"], cuts, scores, cfg["tension_weights"])
        write_json(path / "analysis.json", analysis)
    cleaned = step("clean", "Причёсанный текст не готов",
                   lambda ref: analyze.clean(turns, names, ref, ctx, progress))  # fmt: skip
    if cleaned:
        # текст могли поправить во время обработки
        fresh = read_json(path / "transcript.json")
        before = {t["id"]: t["text"] for t in turns}
        for t in fresh["turns"]:
            if t["id"] in cleaned and t["text"] == before.get(t["id"]):
                t["clean"] = cleaned[t["id"]]
        write_json(path / "transcript.json", fresh)
    for ref in {cfg["models"][t] for t in ("clean", "analyze", "tension")}:
        if ref.startswith("ollama:"):
            llm.ollama_unload(llm.split_ref(ref)[1])
    analysis["models"] = dict(cfg["models"])
    write_json(path / "analysis.json", analysis)
    for key, speaker in read_json(path / "transcript.json")["speakers"].items():
        if key in names and speaker["name"] != names[key]:  # имя поменяли во время обработки
            edit.rename_structure(path, names[key], speaker["name"])
    if cfg["models"]["analyze"].startswith("off:") and "structure" not in analysis:
        progress.need_ai()  # окно предложит дописать саммари, если его включат
    progress.finish()


def main() -> int:
    kind, target = sys.argv[1], sys.argv[2]
    try:
        if kind == "lab":
            lab.execute(target)
        else:
            process(target, sys.argv[3] if len(sys.argv) > 3 else "audio")
        return 0
    except Exception as e:
        traceback.print_exc()
        if kind == "call":
            store.set_status(store.call_path(target), state="error", error=str(e) or type(e).__name__)
        else:
            lab.fail(target, str(e) or type(e).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())
