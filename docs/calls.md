# Основные вызовы

Одна запись проходит путь `jobs.Queue` → отдельный процесс `worker` → шаги ниже. Очередь берёт по одной записи, процесс завершается после каждой и освобождает видеопамять.

```
кнопка «Стоп» в окне
      │
jobs.Queue.add_call(id)          одна запись за раз, её можно остановить
      │  python -m protokol.worker call <id> audio
worker.process
      ├─ audio.finalize           дорожки 16 кГц: микрофон отдельно, собеседники отдельно
      ├─ worker.listen
      │    ├─ asr.transcribe      слова со временем, видеокарта  ┐ одновременно
      │    └─ voices.diarize_apart  кто говорит, процессор       ┘
      ├─ turns.assemble           слова и голоса → реплики, без эха из колонок
      ├─ audio.polish             MP3 для прослушивания
      ├─ metrics.compute          доли речи, перебивания, темп
      ├─ tension.compute          напряжённость по отрезкам
      └─ analyze.*                саммари, если его включили
```

Слова со временем остаются в `words.json`. Поэтому `call <id> voices` делит голоса заново, не распознавая речь второй раз.

`pace.Pace` слушает ход шагов и говорит, сколько осталось. `store.set_status` записывает это, а окно показывает.

## Что вызывает ядро и чего здесь нет

Модули из таблицы в репозиторий не входят. Подписи приведены, чтобы было понятно, как устроены границы.

| Вызов | Что возвращает |
|---|---|
| `audio.finalize(call, duration)` | дорожки 16 кГц по именам |
| `audio.polish(call, tracks, mine, echo, keep=False)` | ничего, рядом с записью появляется MP3 |
| `asr.transcribe(tracks, ref, ctx, progress)` | слова по дорожкам и замечание о режиме |
| `voices.diarize_apart(x, count, exact, progress)` | отрезки «начало, конец, голос»; `exact` — со второй проверкой по отпечаткам |
| `voices.recognize(vectors, library)` | голос → имя и сходство |
| `turns.assemble(words, segments)` | реплики и сколько эха убрано |
| `metrics.compute(turns, duration)` | цифры о разговоре |
| `tension.compute(turns, duration, cuts, text, weights)` | индекс 0–100 по отрезкам |
| `analyze.structure(turns, names, marks, ref, ctx, progress)` | суть, решения, предложенные задачи |
| `analyze.clean(turns, names, ref, ctx, progress)` | номер реплики → причёсанный текст |
| `store.set_status(path, **fields)` | состояние записи |
| `screen.add_sound(call)` | ничего, звук добавлен в видео экрана |

Окно, рекордер, поиск по смыслу, список задач, системные промпты и сборка для Mac тоже закрыты, ядро их не вызывает.
