"""Обработка звонка в отдельном процессе: не тормозит панель и освобождает видеопамять по завершении.

    python -m protokol.worker call <id> [что делать: sound — только звук, audio — распознать,
                                         voices — заново разделить голоса, text — разобрать смысл]
    python -m protokol.worker lab <id задания>
"""

from __future__ import annotations

import sys
import threading
import time
import traceback

from . import analyze, asr, audio, edit, lab, ledger, llm, metrics, screen, store, tension, voices
from .pace import Pace
from .config import load, read_json, write_json
from .turns import assemble

STAGES = ("audio", "asr", "assemble", "clean", "analyze", "tension")


class Progress:
    """Пишет статус не чаще двух раз в секунду, считает время шагов и сколько осталось.

    pace — расчёт времени; без него (сохранение звука занимает секунды) остаток не показываем."""

    def __init__(self, path, pace: Pace | None = None):
        self.path, self.times, self.warnings, self.pace = path, {}, [], pace
        self._stage, self._began, self._last = "", time.monotonic(), 0.0
        self._lock = threading.Lock()  # распознавание и голоса сообщают о себе из разных потоков
        self._write(state="running", stage="", progress=0, error="", warnings=[], times={}, need_ai=False, began=time.time())

    def _write(self, **fields) -> None:
        with self._lock:
            # остаток запоминаем вместе с моментом расчёта: между сообщениями окно отсчитывает его само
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
        """Работа, которая идёт одновременно с текущим шагом: 0 — началась, 1 — закончилась."""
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


def listen(path, tracks, ctx, progress, words=None) -> tuple[list[dict], dict, dict, bool]:
    """Распознавание (видеокарта) и разделение голосов (процессор) идут одновременно.

    words — слова уже распознаны, осталось разделить голоса."""
    cfg, meta, again = load(), store.meta(path), words is not None
    voice_track = "others" if "others" in tracks else "all" if "all" in tracks else None
    box: dict = {"segments": [], "error": ""}
    # один собеседник на отдельной дорожке — разделять нечего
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
                box["error"] = "Модели голосов не скачаны — собеседники не разделены. Запустите установку ещё раз."
        except Exception as e:
            box["error"] = f"Не удалось разделить собеседников: {e}"

    thread = None
    if voice_track and not alone:
        thread = threading.Thread(target=split, daemon=True)
        thread.start()
    if not again:
        words, note = asr.transcribe(tracks, cfg["models"]["asr"], ctx, progress)
        progress.beside("asr", 1)  # дальше ждём только голоса
        progress.warn(note)
        write_json(path / "words.json", words)  # по ним голоса можно разделить заново, не распознавая речь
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
        # на отдельной дорожке собеседников себя быть не может
        if name == my_name and "me" in keys:
            name, score = "", 0
        sure = score >= voices.SURE
        out[key] = {"name": name if sure else f"Спикер {n}", "known": sure, "guess": "" if sure else name, "score": score}
    return out


def numbers(path, transcript: dict) -> dict:
    """Цифры и напряжённость по голосу. Языковая модель для них не нужна."""
    turns, duration = transcript["turns"], store.meta(path)["duration"]
    out = {"metrics": metrics.compute(turns, duration)}
    out["tension"] = tension.compute(turns, duration, out["metrics"]["interruptions"], None, load()["tension_weights"])
    return out


def process(call_id: str, start: str = "audio") -> None:
    path = store.call_path(call_id)
    meta, cfg, ctx = store.meta(path), load(), llm.Context(call_id)
    transcript = read_json(path / "transcript.json")
    words = read_json(path / "words.json") if start == "voices" else None
    if start == "voices" and not (words and transcript):
        start = "audio"
    steps = {} if start == "text" and transcript else {"audio": "", "assemble": "", "voices": cfg["voices"]}
    if steps and not words:
        steps["asr"] = f"{cfg['models']['asr']}|{cfg['asr_device']}"
    steps |= {t: cfg["models"][t] for t in ("analyze", "tension", "clean") if not cfg["models"][t].startswith("off:")}
    progress = Progress(path, Pace(meta["duration"] or 0, steps) if steps and start != "sound" else None)

    if start == "sound":  # распознавать пока не просили: приводим в порядок звук, чтобы запись можно было слушать
        progress.stage("audio")
        tracks = audio.finalize(path, meta["duration"])
        mine, strip = audio.outline(tracks)
        audio.polish(path, tracks, mine, echo=False, keep=True)
        screen.add_sound(path)
        store.update_meta(path, duration=round(max(len(t) for t in tracks.values()) / audio.RATE, 1), strip=strip)
        return progress.finish("done" if transcript else "saved")

    if start in ("audio", "voices") or not transcript:
        progress.stage("audio")
        tracks = audio.finalize(path, meta["duration"])
        meta = store.update_meta(path, duration=round(max(len(t) for t in tracks.values()) / audio.RATE, 1))
        progress.stage("voices" if words else "asr")
        turns, prints, speakers, echo = listen(path, tracks, ctx, progress, words)
        if not words:  # звук уже приведён в порядок
            audio.polish(path, tracks, [(t["start"], t["end"]) for t in turns if t["speaker"] == "me"], echo)
            screen.add_sound(path)
        metrics.acoustics(turns, tracks)
        write_json(path / "voiceprints.json", prints)
        if "me" in prints:
            voices.learn(voices.ME, prints["me"])
        transcript = {"asr": transcript["asr"] if words else cfg["models"]["asr"], "speakers": speakers, "turns": turns}
        (path / "analysis.json").unlink(missing_ok=True)  # прежний разбор ссылался на прежние реплики
        write_json(path / "transcript.json", transcript)
        store.index_call(path)
        del tracks

    turns = transcript["turns"]
    names = {k: v["name"] for k, v in transcript["speakers"].items()}
    analysis = numbers(path, transcript)
    cuts = analysis["metrics"]["interruptions"]
    # при повторном анализе прежний разбор остаётся, пока не готов новый
    if start == "text" and (old := (read_json(path / "analysis.json", {}) or {}).get("structure")):
        analysis["structure"] = old
    write_json(path / "analysis.json", analysis)  # текст и цифры видны сразу, не дожидаясь языковой модели
    if not turns:
        progress.warn("В записи не нашлось речи.")
        return progress.finish()

    offline = False

    def step(task, title, run):
        """Сбой одного шага не должен отменять остальные."""
        nonlocal offline
        ref = cfg["models"][task]
        if ref.startswith("off:") or (offline and ref.startswith("ollama:")):
            return None
        progress.stage(task)
        try:
            return run(ref)
        except llm.Offline:  # не ошибка: окно предложит включить модель и разберёт звонок потом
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
        # перечитываем: пока шла обработка, вы могли переименовать собеседника или поправить текст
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
        if key in names and speaker["name"] != names[key]:  # переименовали во время обработки
            edit.rename_structure(path, names[key], speaker["name"])
    if cfg["models"]["analyze"].startswith("off:") and "structure" not in analysis:
        progress.need_ai()  # включат саммари позже — окно предложит дописать и эту запись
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
