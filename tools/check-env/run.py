#!/usr/bin/env python3
"""Инструмент check-env: проверяет формат .env проекта.

Выполняет одно действие: проверяет файл .env в корне папки проекта
(UTF-8 без BOM, строки KEY=VALUE, допустимые имена ключей, без export,
без комментариев в конце строки, без дублей и пробелов вокруг '=').
Значения ключей не выводятся.
"""
from __future__ import annotations

import codecs
import re
import sys
from pathlib import Path

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _setup_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def parse_env_text(text: str) -> dict[str, str]:
    if text.startswith("\ufeff"):
        raise ValueError("Файл .env содержит BOM (нужен UTF-8 без BOM).")
    entries: dict[str, str] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if line == "" or line.startswith("#"):
            continue
        if line.strip() == "":
            raise ValueError(f"Строка {lineno}: строка из одних пробелов не допускается.")
        if line.startswith("export "):
            raise ValueError(f"Строка {lineno}: 'export' не поддерживается.")
        if "=" not in line:
            raise ValueError(f"Строка {lineno}: ожидается строка вида KEY=VALUE.")
        key, value = line.split("=", 1)
        if key != key.strip() or value != value.strip():
            raise ValueError(f"Строка {lineno}: пробелы вокруг '=' и по краям не допускаются.")
        if not KEY_RE.match(key):
            raise ValueError(
                f"Строка {lineno}: имя ключа должно соответствовать ^[A-Za-z_][A-Za-z0-9_]*$."
            )
        if "#" in value:
            raise ValueError(f"Строка {lineno}: комментарии в конце строки не поддерживаются.")
        if key in entries:
            raise ValueError(f"Строка {lineno}: ключ '{key}' указан повторно.")
        entries[key] = value
    return entries


def main() -> int:
    _setup_stdout()
    env_path = Path.cwd() / ".env"
    if not env_path.is_file():
        print("Ошибка: файл .env не найден в корне папки проекта. Создайте .env по образцу config/env.example.")
        return 1
    try:
        raw = env_path.read_bytes()
    except OSError as exc:
        print(f"Ошибка: не удалось прочитать .env: {exc}")
        return 1
    if raw.startswith(codecs.BOM_UTF8):
        print("Ошибка: файл .env содержит BOM (нужен UTF-8 без BOM).")
        return 1
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        print("Ошибка: файл .env должен быть в кодировке UTF-8 без BOM.")
        return 1
    try:
        entries = parse_env_text(text)
    except ValueError as exc:
        print(f"Ошибка: {exc}")
        return 1

    print(f"Проверено ключей: {len(entries)}. Значения не выводились.")
    for key in sorted(entries):
        state = "задан" if entries[key] else "не задан"
        print(f"Ключ {key}: {state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
