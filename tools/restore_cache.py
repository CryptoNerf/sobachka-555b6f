#!/usr/bin/env python3
"""Забирает с сайта уже пережатые звуки, чтобы не пережимать их заново.

Тогда файлы остаются прежними до байта, и собачка не качает их второй раз.
Любая неудача не страшна: звук просто пережмётся ещё раз.
"""
import hashlib
import re
import sys
import urllib.request
from pathlib import Path


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.read()


base = sys.argv[1].rstrip("/") + "/"
cache = Path(sys.argv[2])
cache.mkdir(exist_ok=True)
try:
    lines = fetch(base + "cache-index.txt").decode("ascii").splitlines()
except Exception as e:  # noqa: BLE001 — первый запуск или сайт недоступен
    print(f"Прошлых звуков нет ({e}), пережму всё заново")
    sys.exit(0)
for line in lines:
    m = re.fullmatch(r"([0-9a-f]{16}-\d+-[01]-q0) ([0-9a-f]{12}\.mp3)", line)
    if not m:
        continue
    try:
        data = fetch(base + "sounds/" + m[2])
        if hashlib.sha256(data).hexdigest()[:12] + ".mp3" != m[2]:
            raise ValueError("файл повреждён")
        (cache / f"{m[1]}.mp3").write_bytes(data)
        print("Уже готов:", m[2])
    except Exception as e:  # noqa: BLE001
        print(f"Не скачал {m[2]}: {e}")
