#!/usr/bin/env python3
"""Переходник `qa` — единая точка запуска инструментов.

Ищет инструмент по действию в трёх уровнях в порядке приоритета:
    1. <папка проекта>/.local/tools/<действие>
    2. <папка проекта>/tools/<действие>
    3. <склад storage>/tools/<действие>

Перед работой проверяет:
    - помощник открыт из корня папки проекта desktop/<имя проекта>
      (в папке запуска есть AGENTS.md, opencode.json и .local);
    - рядом со столом есть склад storage.

Точка входа инструмента внутри папки: run.py, main.py или <действие>.py
(если в папке ровно один .py — используется он).
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

SKLAD_ROOT = Path(__file__).resolve().parent.parent

ACTION_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

MSG_WRONG_ROOT = (
    "Помощник открыт не из корня папки проекта `desktop/<имя проекта>`. "
    "Откройте папку `{path}` и запустите помощника снова."
)
MSG_NO_STORAGE = "Склад не найден. Обратитесь к владельцам склада (роль `Maintainer`)"


def _setup_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _usage() -> str:
    return (
        "Использование: qa <действие> [аргументы...]\n"
        "\n"
        "Запускает инструмент из .local/tools, tools проекта или склада storage.\n"
        "  qa --help   эта справка\n"
        "  qa --list   список доступных действий на трёх уровнях\n"
    )


def _is_project_root(path: Path) -> bool:
    return (
        path.is_dir()
        and (path / "AGENTS.md").is_file()
        and (path / "opencode.json").is_file()
        and (path / ".local").is_dir()
    )


def _find_project_root(cwd: Path) -> Path | None:
    current = cwd
    while True:
        if _is_project_root(current):
            return current
        if current.parent == current:
            return None
        current = current.parent


def _tool_levels(project_root: Path) -> list[tuple[str, Path]]:
    return [
        (".local", project_root / ".local" / "tools"),
        ("project", project_root / "tools"),
        ("sklad", SKLAD_ROOT / "tools"),
    ]


def _available_actions(project_root: Path) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for level, base in _tool_levels(project_root):
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir(), key=lambda p: p.name):
            if child.is_dir() and not child.name.startswith("."):
                result.setdefault(child.name, []).append(level)
    return result


def _find_tool(project_root: Path, action: str) -> tuple[str, Path] | None:
    for level, base in _tool_levels(project_root):
        candidate = base / action
        if candidate.is_dir():
            return level, candidate
    return None


def _find_entry(tool_dir: Path, action: str) -> Path | None:
    for name in ("run.py", "main.py", f"{action}.py"):
        candidate = tool_dir / name
        if candidate.is_file():
            return candidate
    py_files = [p for p in tool_dir.glob("*.py") if p.is_file()]
    if len(py_files) == 1:
        return py_files[0]
    return None


def _fail(message: str, code: int = 2) -> int:
    print(f"qa: {message}", file=sys.stderr)
    return code


def _check_environment(cwd: Path) -> tuple[Path | None, int]:
    """Проверки перед работой (REQ-RUN-008, REQ-RUN-018)."""
    project_root = cwd if _is_project_root(cwd) else _find_project_root(cwd)
    if project_root is None:
        suggestion = SKLAD_ROOT.parent / "desktop" / "<имя проекта>"
        desk_dir = SKLAD_ROOT.parent / "desktop"
        if desk_dir.is_dir():
            candidates = [
                child for child in sorted(desk_dir.iterdir(), key=lambda p: p.name)
                if _is_project_root(child)
            ]
            if candidates:
                suggestion = candidates[0]
        print(f"qa: {MSG_WRONG_ROOT.format(path=suggestion)}", file=sys.stderr)
        return None, 2

    if project_root != cwd:
        print(f"qa: {MSG_WRONG_ROOT.format(path=project_root)}", file=sys.stderr)
        return None, 2

    # Склад storage лежит рядом с рабочим столом desktop (на уровень выше desktop).
    expected_storage = project_root.parent.parent / "storage"
    storage_ok = (
        expected_storage.is_dir()
        and (expected_storage / "AGENTS.md").is_file()
        and (expected_storage / "VERSION").is_file()
    )
    if not storage_ok:
        print(f"qa: {MSG_NO_STORAGE}", file=sys.stderr)
        return None, 2
    return project_root, 0


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    args = list(sys.argv[1:] if argv is None else argv)
    cwd = Path.cwd().resolve()

    if not args or args[0] in ("-h", "--help", "help"):
        print(_usage())
        return 0

    if args[0] == "--list":
        project_root = cwd if _is_project_root(cwd) else _find_project_root(cwd)
        if project_root is None:
            project_root = cwd
        actions = _available_actions(project_root)
        if not actions:
            print("Доступных действий нет.")
            return 0
        for action, levels in actions.items():
            print(f"{action}: {', '.join(levels)}")
        return 0

    action, rest = args[0], args[1:]

    project_root, code = _check_environment(cwd)
    if project_root is None:
        return code

    if not ACTION_RE.match(action):
        return _fail(
            f"недопустимое имя действия '{action}'. Имя действия записывается строчными "
            "латинскими буквами, цифрами, '_' и '-' и совпадает с именем папки инструмента.",
            code=2,
        )

    found = _find_tool(project_root, action)
    if found is None:
        return _fail(
            f"действие '{action}' не найдено в .local/tools, tools проекта или складе storage. "
            "Проверьте название действия или добавьте инструмент и памятку к нему.",
            code=2,
        )

    level, tool_dir = found
    entry = _find_entry(tool_dir, action)
    if entry is None:
        return _fail(
            f"инструмент '{action}' ({level}) не содержит точки входа (run.py, main.py или {action}.py). "
            "Добавьте точку входа в папку инструмента.",
            code=2,
        )

    try:
        completed = subprocess.run([sys.executable, str(entry), *rest], cwd=str(project_root))
    except OSError as exc:
        return _fail(f"не удалось запустить инструмент '{action}': {exc}. Обратитесь к владельцу инструмента.", code=2)
    return completed.returncode


if __name__ == "__main__":
    sys.exit(main())
