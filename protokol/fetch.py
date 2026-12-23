"""Скачивание больших файлов: продолжаем после обрыва и сверяем контрольную сумму."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path

import httpx


def download(url: str, target: Path, digest: str, tell=lambda part: None) -> None:
    """tell получает долю скачанного и может прервать загрузку исключением: скачанное останется на диске."""
    part = target.with_suffix(target.suffix + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(5):
        have = part.stat().st_size if part.exists() else 0
        try:
            headers = {"Range": f"bytes={have}-"} if have else {}
            with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=60) as r:
                if r.status_code != 416:  # 416: файл уже скачан целиком
                    r.raise_for_status()
                    if r.status_code != 206:
                        have = 0
                    total = have + int(r.headers.get("content-length") or 0)
                    with open(part, "ab" if have else "wb") as f:
                        for chunk in r.iter_bytes(1 << 20):
                            f.write(chunk)
                            have += len(chunk)
                            tell(have / max(1, total))
            break
        except httpx.HTTPError:
            if attempt == 4:
                raise
            time.sleep(2)
    with open(part, "rb") as f:
        same = hashlib.file_digest(f, "sha256").hexdigest() == digest
    if not same:
        part.unlink()
        raise RuntimeError("Файл скачался с ошибкой, попробуйте ещё раз")
    part.replace(target)
