# Основные вызовы

`jobs.Queue` держит очередь и обрабатывает по одной записи. На каждую запись запускается отдельный процесс `python -m protokol.worker call <id> audio`, после него память освобождается.

Порядок в `worker.process`:

1. `audio.finalize` готовит дорожки 16 кГц, микрофон и собеседники отдельно.
2. `worker.listen` параллельно запускает `asr.transcribe` (слова со временем) и `voices.diarize_apart` (кто говорит).
3. `turns.assemble` собирает из слов и голосов реплики и убирает эхо из колонок.
4. `audio.polish` пишет MP3 для прослушивания.
5. `metrics.compute` и `tension.compute` считают доли речи, перебивания, темп и напряжённость.
6. `analyze.*` пишет саммари, если оно включено.

Слова со временем сохраняются в `words.json`, поэтому `call <id> voices` может разделить голоса заново без повторного распознавания.

Остаток времени считает `pace.Pace`, в статус записи его кладёт `store.set_status`.

## Закрытые модули

Этих модулей в репозитории нет, здесь только их вызовы.

| Вызов | Что возвращает |
|---|---|
| `audio.finalize(call, duration)` | дорожки 16 кГц по именам |
| `audio.polish(call, tracks, mine, echo, keep=False)` | ничего, создаёт MP3 рядом с записью |
| `asr.transcribe(tracks, ref, ctx, progress)` | слова по дорожкам и предупреждение, если есть |
| `voices.diarize_apart(x, count, exact, progress)` | список (начало, конец, голос), `exact` включает сверку по отпечаткам |
| `voices.recognize(vectors, library)` | имя и сходство для каждого голоса |
| `turns.assemble(words, segments)` | реплики и число убранных повторов |
| `metrics.compute(turns, duration)` | статистика разговора |
| `tension.compute(turns, duration, cuts, text, weights)` | индекс 0-100 по отрезкам |
| `analyze.structure(turns, names, marks, ref, ctx, progress)` | саммари, решения, возможные задачи |
| `analyze.clean(turns, names, ref, ctx, progress)` | причёсанный текст по номерам реплик |
| `store.set_status(path, **fields)` | статус записи |
| `screen.add_sound(call)` | ничего, добавляет звук в видео экрана |
