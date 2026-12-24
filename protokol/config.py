"""Настройки программы (system/config.json). Ключи хранятся отдельно, см. keys.py."""

from __future__ import annotations

import copy
import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # папка system
PROJECT = ROOT.parent  # папка Caller с записями и выгрузками
CONFIG_PATH = Path(os.environ.get("PROTOKOL_CONFIG", ROOT / "config.json"))
MODELS_DIR = ROOT / "models"
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

# Модель задаётся строкой "<где>:<имя>":
#   local:gigaam-v4           локальное распознавание
#   ollama:qwen3:8b           локальная языковая модель
#   openrouter:<модель>       OpenRouter
#   openrouter-chat:<модель>  распознавание чат-моделью с аудиовходом
#   off:                      шаг выключен
DEFAULTS: dict = {
    "port": 8765,
    "my_name": "Я",
    "data_dir": "",  # пусто: папка «Записи» рядом с программой
    "language": "ru",
    "glossary": [],
    "mic_device": "",  # пусто: микрофон по умолчанию
    "system_device": "",  # Mac: виртуальное устройство вместо встроенного захвата
    "recognize": "ask",  # auto | ask | manual
    "login_asked": False,  # уже спрашивали про автозапуск
    "voices": "exact",  # exact | fast
    "asr_device": "auto",  # auto | cpu, только для Whisper на Windows
    "files_dir": "",  # пусто: папка «На расшифровку» рядом с программой
    "files_asr": "local:gigaam-v4",  # модель для файлов из этой папки, только локальная
    "files_format": "docx",  # docx | txt
    "models": {
        "asr": "local:gigaam-v4",
        "clean": "off:",  # саммари по умолчанию выключено
        "analyze": "off:",
        "tension": "off:",
        "talk": "ollama:qwen3:8b",  # ответы в «Поиске»
    },
    "prompts": {},  # только изменённые, стандартные в prompts.py
    "ollama_url": "http://127.0.0.1:11434",
    "ollama_ctx": 12288,
    "openrouter": {
        "deny_training": True,
        "zdr": False,  # zero data retention
        "monthly_limit_usd": 0,  # 0: без лимита
    },
    "tension_weights": {"voice": 0.30, "interaction": 0.25, "text": 0.45},
}

_lock = threading.Lock()


def read_json(path: Path, default=None):
    for attempt in range(20):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except PermissionError:  # Windows: файл занят другим процессом
            if attempt == 19:
                raise
            time.sleep(0.05)


def write_json(path: Path, data) -> None:
    """Атомарная запись через временный файл."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: файл занят другим процессом
            if attempt == 19:
                raise
            time.sleep(0.05)


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if key not in base:
            continue
        if isinstance(base[key], dict) and isinstance(value, dict) and key != "prompts":
            out[key] = _merge(base[key], value)
        else:
            out[key] = value
    return out


def load() -> dict:
    return _merge(DEFAULTS, read_json(CONFIG_PATH, {}) or {})


def save(patch: dict) -> dict:
    """Обновляет часть настроек, возвращает все."""
    with _lock:
        cfg = _merge(load(), patch)
        write_json(CONFIG_PATH, cfg)
        return cfg


def records_dir(cfg: dict | None = None) -> Path:
    """Папка с записями, внутри папки по дням."""
    cfg = cfg or load()
    path = Path(cfg["data_dir"]).expanduser() if cfg["data_dir"] else PROJECT / "Записи"
    path.mkdir(parents=True, exist_ok=True)
    return path


def data_dir(cfg: dict | None = None) -> Path:
    """Тексты, анализ, индекс поиска, расходы. При своей папке записей лежит в ней."""
    cfg = cfg or load()
    path = records_dir(cfg) / "_data" if cfg["data_dir"] else ROOT / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


def inbox_dir(cfg: dict | None = None) -> Path:
    """Сюда кладут видео и звук, которые нужно расшифровать."""
    cfg = cfg or load()
    path = Path(cfg["files_dir"]).expanduser() if cfg["files_dir"] else PROJECT / "На расшифровку"
    path.mkdir(parents=True, exist_ok=True)
    return path


def validate(patch: dict) -> str | None:
    """Возвращает текст ошибки или None."""
    for key, value in patch.items():
        if key not in DEFAULTS:
            return f"Неизвестная настройка: {key}"
        kind = type(DEFAULTS[key])
        ok = isinstance(value, (int, float)) if kind in (int, float) else isinstance(value, kind)
        if not ok or (kind is not bool and isinstance(value, bool)):
            return f"Неверный тип значения: {key}"
    if "data_dir" in patch and patch["data_dir"]:
        path = Path(patch["data_dir"]).expanduser()
        if not path.is_absolute():
            return "Укажите полный путь к папке записей"
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return f"Не получается создать папку записей: {e}"
    if patch.get("asr_device", "auto") not in ("auto", "cpu"):
        return "Распознавание идёт на видеокарте или на процессоре"
    if patch.get("voices", "exact") not in ("exact", "fast"):
        return "Голоса можно разделять точно или быстро"
    if not patch.get("files_asr", "local:").startswith("local:"):
        return "Файлы из папки распознаёт только модель на этом компьютере"
    if patch.get("files_format", "docx") not in ("docx", "txt"):
        return "Текст можно сохранять в Word или простым файлом"
    if patch.get("recognize", "ask") not in ("auto", "ask", "manual"):
        return "Распознавать можно сразу, по вопросу или вручную"
    if "ollama_url" in patch and not patch["ollama_url"].startswith(("http://", "https://")):
        return "Адрес Ollama должен начинаться с http://"
    if "models" in patch:
        for task, ref in patch["models"].items():
            allowed = (
                ("local:", "openrouter:", "openrouter-chat:")
                if task == "asr"
                else ("ollama:", "openrouter:", "off:")
            )
            if task not in DEFAULTS["models"] or not str(ref).startswith(allowed):
                return f"Неверная модель для «{task}»: {ref}"
    if any(not isinstance(w, (int, float)) or w < 0 for w in patch.get("tension_weights", {}).values()):
        return "Веса напряжённости должны быть числами от нуля"
    return None
