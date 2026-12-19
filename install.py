#!/usr/bin/env python3
"""Установщик склада storage и проверка состояния рабочего стола (verify).

Действия:
  python install.py                 интерактивная установка (три вопроса)
  python install.py --yes [...]     установка без вопросов
  python install.py --verify [DIR]  проверка состояния рабочего стола (verify)
  python install.py --copy-keys FROM KEYS TO
                                    перенос указанных ключей между локальными столами
                                    (значения ключей не выводятся)

Структура рабочего стола: desktop/<имя проекта>/...
Склад storage лежит рядом с рабочим столом desktop и используется напрямую;
выданная копия склада на стол не создаётся.
"""
from __future__ import annotations

import argparse
import codecs
import json
import os
import re
import sys
from pathlib import Path

SKLAD_ROOT = Path(__file__).resolve().parent

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
VERSIONS_LINE_RE = re.compile(
    r"^(skills|tools|agents|processes)/([a-z0-9][a-z0-9_-]*) ([1-9]\d*)$"
)
LOCAL_VERSION_RE = re.compile(r"^[1-9]\d*(-[1-9]\d*)?$")
ACTIVE_KINDS = ("skills", "tools", "agents", "processes")

DESK_GITIGNORE = """# Личные файлы проектов рабочего стола desktop: в историю не попадают.
.local/
.env
.cache/
"""

PROJECT_AGENTS_MD = """# AGENTS.md — проект «{project}»

Правила проекта дополняют общие правила склада `storage` и не отменяют общие запреты склада.

- Проект: {project}
- Номер проекта в TestOps: {testops}
- Помощник открывается из корня этой папки.

## Локальные правила

- Ключи, пароли и токены — только в `.env` этой папки; в чат, команды, файлы и логи не выводятся.
- Адреса, доступы и заметки — в `docs/`; пишется место получения доступа, а не сам доступ.
- Личные активы — в `.local/` (`skills`, `tools`, `agents`, `processes`).
- Проектные активы (`skills/`, `tools/`, `agents/`, `processes/`) меняются только через PR.
- `AGENTS.md` проекта можно отправить через PR на согласование.
- Общие правила склада важнее правил проекта.
"""

PROJECT_MD = """# Проект «{project}»

Минимальный контекст проекта.

- Название проекта: {project}
- Номер проекта в TestOps: {testops}
- Рабочий стол: `desktop`, папка проекта `{project}`

## Контекст

- Что тестируем: (заполните)
- Где получить доступы: (место получения доступа, без самих ключей и паролей)
- Как помечать задачи: (заполните)

Ключи и токены хранятся только в `.env` этой папки.
"""


class EnvError(ValueError):
    """Ошибка формата .env. Сообщение не содержит значений ключей."""


def _setup_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# --------------------------------------------------------------------------
# .env: формат и перенос ключей
# --------------------------------------------------------------------------

def parse_env_text(text: str) -> dict[str, str]:
    """Разбирает .env по REQ-SEC-017. Значения наружу не печатаются."""
    if text.startswith("\ufeff"):
        raise EnvError("Файл .env содержит BOM (нужен UTF-8 без BOM).")
    entries: dict[str, str] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if line == "" or line.startswith("#"):
            continue
        if line.strip() == "":
            raise EnvError(f"Строка {lineno}: строка из одних пробелов не допускается.")
        if line.startswith("export "):
            raise EnvError(f"Строка {lineno}: 'export' не поддерживается.")
        if "=" not in line:
            raise EnvError(f"Строка {lineno}: ожидается строка вида KEY=VALUE.")
        key, value = line.split("=", 1)
        if key != key.strip() or value != value.strip():
            raise EnvError(f"Строка {lineno}: пробелы вокруг '=' и по краям не допускаются.")
        if not KEY_RE.match(key):
            raise EnvError(
                f"Строка {lineno}: имя ключа должно соответствовать ^[A-Za-z_][A-Za-z0-9_]*$."
            )
        if "#" in value:
            raise EnvError(f"Строка {lineno}: комментарии в конце строки не поддерживаются.")
        if key in entries:
            raise EnvError(f"Строка {lineno}: ключ '{key}' указан повторно.")
        entries[key] = value
    return entries


def read_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise EnvError(f"Файл .env не найден: {path}. Создайте .env по образцу config/env.example.")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise EnvError(f"Не удалось прочитать .env: {exc}") from exc
    if raw.startswith(codecs.BOM_UTF8):
        raise EnvError("Файл .env содержит BOM (нужен UTF-8 без BOM).")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EnvError("Файл .env должен быть в кодировке UTF-8 без BOM.") from exc
    return parse_env_text(text)


# --------------------------------------------------------------------------
# Установка
# --------------------------------------------------------------------------

def _read_env_example() -> str:
    example = SKLAD_ROOT / "config" / "env.example"
    if example.is_file():
        try:
            return example.read_text(encoding="utf-8")
        except OSError:
            pass
    return "# Ключи проекта. Одна строка — одна пара KEY=VALUE.\n"


def _rel_path(target: Path, start: Path) -> str:
    """Относительный путь через '/'; при другом диске Windows — абсолютный путь."""
    try:
        rel = os.path.relpath(target, start)
    except ValueError:
        return target.resolve().as_posix()
    return rel.replace(os.sep, "/")


def _build_opencode_json(project_dir: Path) -> str:
    rel = _rel_path(SKLAD_ROOT, project_dir)
    data = {
        "runtime": {"variant": "builtin"},
        "instructions": [f"{rel}/AGENTS.md"],
        "skills": {
            "local": ".local/skills",
            "project": "skills",
            "sklad": f"{rel}/skills",
        },
        "agents": {
            "local": ".local/agents",
            "project": "agents",
            "sklad": f"{rel}/agents",
        },
        "processes": {
            "local": ".local/processes",
            "project": "processes",
            "sklad": f"{rel}/processes",
        },
        "mcp": {},
    }
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _validate_project_name(name: str) -> str | None:
    if not name or not name.strip():
        return "Имя проекта не может быть пустым."
    if name in (".", "..") or any(ch in name for ch in '/\\:*?"<>|'):
        return "Имя проекта содержит недопустимые для папки символы."
    if name.startswith("."):
        return "Имя проекта не должно начинаться с точки."
    return None


def _ask(prompt: str, default: str) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        answer = ""
    return answer or default


def _make_executable() -> None:
    if os.name == "nt":
        return
    for rel in ("bin/qa", "tools/qa.py", "install.py"):
        path = SKLAD_ROOT / rel
        try:
            if path.is_file():
                mode = path.stat().st_mode
                path.chmod(mode | 0o111)
        except OSError:
            pass


def _write_if_missing(path: Path, content: str) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return True


def _looks_like_project(path: Path) -> bool:
    return path.is_dir() and (
        (path / "opencode.json").is_file() or (path / "AGENTS.md").is_file()
    )


def install(project: str, testops: str, desk_dir: Path) -> int:
    error = _validate_project_name(project)
    if error:
        print(f"Ошибка: {error} Укажите другое имя проекта.")
        return 1

    desk_dir = desk_dir.expanduser().resolve()
    project_dir = desk_dir / project

    if project_dir.exists():
        if not project_dir.is_dir():
            print(f"Папка занята: {project_dir}. Выберите другое имя проекта.")
            return 1
        if any(project_dir.iterdir()) and not _looks_like_project(project_dir):
            print(f"Папка занята: {project_dir}. Выберите другое имя проекта.")
            return 1

    # Рабочий стол desktop: корень, папки проектов и .gitignore.
    desk_dir.mkdir(parents=True, exist_ok=True)
    _write_if_missing(desk_dir / ".gitignore", DESK_GITIGNORE)

    # Папка проекта: личные и проектные файлы.
    project_dir.mkdir(parents=True, exist_ok=True)
    for rel in (
        "skills",
        "tools",
        "agents",
        "processes",
        "docs",
        "docs/notes",
        ".cache",
        ".local",
        ".local/skills",
        ".local/tools",
        ".local/agents",
        ".local/processes",
    ):
        (project_dir / rel).mkdir(parents=True, exist_ok=True)

    _write_if_missing(project_dir / "AGENTS.md", PROJECT_AGENTS_MD.format(project=project, testops=testops))
    _write_if_missing(project_dir / "opencode.json", _build_opencode_json(project_dir))
    _write_if_missing(project_dir / "VERSIONS", "")
    _write_if_missing(project_dir / ".env", _read_env_example())
    _write_if_missing(project_dir / "docs" / "project.md", PROJECT_MD.format(project=project, testops=testops))
    _write_if_missing(project_dir / ".local" / "VERSIONS", "")

    _make_executable()

    print(f"Проект: {project}")
    print(f"Рабочий стол: {desk_dir}")
    print(f"Готово. Откройте папку {project_dir} и запустите помощника.")
    return verify(project_dir, SKLAD_ROOT)


# --------------------------------------------------------------------------
# Проверка состояния (verify)
# --------------------------------------------------------------------------

def _read_versions_file(path: Path, *, local: bool) -> tuple[dict[str, str] | None, list[str]]:
    errors: list[str] = []
    entries: dict[str, str] = {}
    if not path.is_file():
        return None, [f"Файл не найден: {path}"]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, [f"Не удалось прочитать {path}: {exc}"]
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if line == "":
            continue
        if local:
            m = re.match(r"^(skills|tools|agents|processes)/([a-z0-9][a-z0-9_-]*) (\S+)$", line)
            if not m:
                errors.append(f"{path}:{lineno}: неверный формат записи: {line}")
                continue
            kind, name, ver = m.groups()
            if not LOCAL_VERSION_RE.match(ver):
                errors.append(f"{path}:{lineno}: неверный формат версии '{ver}' (ожидается N или N-M)")
                continue
            key = f"{kind}/{name}"
        else:
            m = VERSIONS_LINE_RE.match(line)
            if not m:
                errors.append(f"{path}:{lineno}: неверный формат записи: {line}")
                continue
            kind, name, ver = m.groups()
            key = f"{kind}/{name}"
        if key in entries:
            errors.append(f"{path}:{lineno}: повтор ключа {key}")
            continue
        entries[key] = ver
    return entries, errors


def _load_jsonc(path: Path) -> object:
    text = path.read_text(encoding="utf-8")
    # Убираем однострочные комментарии // вне строк и висячие запятые.
    out_chars: list[str] = []
    in_string = False
    escape = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_string:
            out_chars.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out_chars.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "/":
            while i < len(text) and text[i] not in "\r\n":
                i += 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = len(text) if end == -1 else end + 2
            continue
        out_chars.append(ch)
        i += 1
    cleaned = "".join(out_chars)
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return json.loads(cleaned)


def verify(project_dir: Path, sklad_dir: Path | None = None) -> int:
    project_dir = Path(project_dir).resolve()
    ok = True

    def check(condition: bool, ok_message: str, fail_message: str) -> bool:
        nonlocal ok
        if condition:
            print(f"OK   {ok_message}")
        else:
            ok = False
            print(f"FAIL {fail_message}")
        return condition

    print(f"Проверка состояния: {project_dir}")

    if not project_dir.is_dir() or not _looks_like_project(project_dir):
        print(
            "FAIL Помощник открыт не из корня папки проекта `desktop/<имя проекта>`. "
            f"Откройте папку `{project_dir}` и запустите помощника снова."
        )
        return 1

    # Склад рядом со столом: storage на одном уровне с рабочим столом desktop.
    if sklad_dir is not None:
        sklad = Path(sklad_dir).resolve()
    else:
        sklad = project_dir.parent.parent / "storage"
    sklad_ok = (sklad / "AGENTS.md").is_file() and (sklad / "VERSION").is_file()
    check(
        sklad_ok,
        f"Склад storage: {sklad}",
        f"Склад не найден. Обратитесь к владельцам склада (роль `Maintainer`) "
        f"(ожидался {sklad} с AGENTS.md и VERSION).",
    )

    # Структура папки проекта.
    required_files = (
        "AGENTS.md",
        "opencode.json",
        "VERSIONS",
        ".env",
        "docs/project.md",
        ".local/VERSIONS",
    )
    required_dirs = (
        "skills",
        "tools",
        "agents",
        "processes",
        ".local",
        ".local/skills",
        ".local/tools",
        ".local/agents",
        ".local/processes",
    )
    for rel in required_files:
        check((project_dir / rel).is_file(), f"Файл {rel}", f"Нет обязательного файла {rel}")
    for rel in required_dirs:
        check((project_dir / rel).is_dir(), f"Папка {rel}", f"Нет обязательной папки {rel}")

    # Рабочий стол: .gitignore у корня desktop исключает .local и .env.
    desk_root = project_dir.parent
    desk_ignore = desk_root / ".gitignore"
    if desk_ignore.is_file():
        gi_text = desk_ignore.read_text(encoding="utf-8", errors="replace")
        has_local = any(line.strip() in (".local/", ".local", "*/.local/") for line in gi_text.splitlines())
        has_env = any(line.strip() in (".env", "*/.env") for line in gi_text.splitlines())
        check(has_local and has_env, f".gitignore стола {desk_ignore} исключает .local и .env",
              f".gitignore стола {desk_ignore} должен исключать .local и .env проектов")
    else:
        check(False, "", f"Нет .gitignore в корне рабочего стола {desk_root}")

    # VERSIONS трёх уровней.
    proj_versions, proj_errors = _read_versions_file(project_dir / "VERSIONS", local=False)
    for err in proj_errors:
        check(False, "", f"VERSIONS проекта: {err}")
    if proj_versions is not None and not proj_errors:
        check(True, "VERSIONS проекта: формат верный", "")
    local_versions, local_errors = _read_versions_file(project_dir / ".local" / "VERSIONS", local=True)
    for err in local_errors:
        check(False, "", f"VERSIONS .local: {err}")
    if local_versions is not None and not local_errors:
        check(True, "VERSIONS .local: формат верный", "")
    if sklad_ok:
        sklad_versions, sklad_errors = _read_versions_file(sklad / "VERSIONS", local=False)
        for err in sklad_errors:
            check(False, "", f"VERSIONS склада: {err}")
        if sklad_versions is not None and not sklad_errors:
            check(True, "VERSIONS склада: формат верный", "")

    # Записи VERSIONS про agents/processes и наличие папок на трёх уровнях.
    for kind in ("agents", "processes"):
        for label, base, entries in (
            ("проект", project_dir / kind, proj_versions or {}),
            (".local", project_dir / ".local" / kind, local_versions or {}),
            ("склад", sklad / kind if sklad_ok else None, None),
        ):
            if base is None:
                continue
            check(base.is_dir(), f"Папка {kind}/ на уровне {label}", f"Нет папки {label}/{kind}")
            if entries is not None:
                for child in sorted(base.iterdir()) if base.is_dir() else []:
                    if child.is_dir() and not child.name.startswith("."):
                        key = f"{kind}/{child.name}"
                        check(key in entries, f"Версия {key} найдена в VERSIONS ({label})",
                              f"Нет записи {key} в VERSIONS уровня {label}")

    # .env: только ключи «задан / не задан», значения не выводятся.
    try:
        env_entries = read_env(project_dir / ".env")
    except EnvError as exc:
        check(False, "", f".env: {exc}")
    else:
        check(True, "Файл .env: формат верный", "")
        if not env_entries:
            print("INFO Ключей в .env нет.")
        for key in sorted(env_entries):
            state = "задан" if env_entries[key] else "не задан"
            print(f"INFO Ключ {key}: {state}")

    # opencode.json: подключение активов трёх уровней; секреты не проверяем значениями.
    opencode_path = project_dir / "opencode.json"
    if opencode_path.is_file():
        try:
            data = _load_jsonc(opencode_path)
        except Exception as exc:  # noqa: BLE001
            check(False, "", f"opencode.json не разбирается как JSON: {exc}")
        else:
            sklad_rel = _rel_path(sklad, project_dir)
            expected_blocks = {
                "skills": {
                    "local": ".local/skills",
                    "project": "skills",
                    "sklad": f"{sklad_rel}/skills",
                },
                "agents": {
                    "local": ".local/agents",
                    "project": "agents",
                    "sklad": f"{sklad_rel}/agents",
                },
                "processes": {
                    "local": ".local/processes",
                    "project": "processes",
                    "sklad": f"{sklad_rel}/processes",
                },
            }
            for block, expected in expected_blocks.items():
                b = data.get(block) if isinstance(data, dict) else None
                good = isinstance(b, dict) and all(b.get(field) == value for field, value in expected.items())
                check(good, f"opencode.json: блок {block} с точными путями local/project/sklad",
                      f"opencode.json: блок {block} должен содержать точные пути {expected}")
            if isinstance(data, dict):
                expected_instruction = f"{sklad_rel}/AGENTS.md"
                instructions = data.get("instructions")
                normalized = [str(item).replace("\\", "/") for item in instructions] if isinstance(instructions, list) else []
                check(
                    expected_instruction in normalized,
                    f"opencode.json: складской AGENTS.md подключён в instructions ({expected_instruction})",
                    f"opencode.json: добавьте {expected_instruction} в instructions — иначе правила склада не загрузятся автоматически",
                )
            if isinstance(data, dict):
                mcp = data.get("mcp", {})
                if isinstance(mcp, dict):
                    for name, cfg in mcp.items():
                        only_refs = isinstance(cfg, dict) and set(cfg.keys()) <= {"url", "tokenEnv"}
                        check(only_refs, f"opencode.json: MCP '{name}' без значений секретов",
                              f"opencode.json: MCP '{name}' должен содержать только url и имя переменной токена")

    # Ссылка «инструмент -> памятка» на трёх уровнях (REQ-TOOL-012).
    def _asset_dirs(base: Path) -> list[Path]:
        if not base.is_dir():
            return []
        return [
            p for p in sorted(base.iterdir(), key=lambda item: item.name)
            if p.is_dir() and not p.name.startswith(".") and p.name != "__pycache__"
        ]

    skill_texts: list[str] = []
    for base in (project_dir / ".local" / "skills", project_dir / "skills",
                 sklad / "skills" if sklad_ok else None):
        if base is None:
            continue
        for folder in _asset_dirs(base):
            skill = folder / "SKILL.md"
            if skill.is_file():
                try:
                    skill_texts.append(skill.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    pass
    for label, base in ((".local", project_dir / ".local" / "tools"),
                        ("проект", project_dir / "tools"),
                        ("склад", sklad / "tools" if sklad_ok else None)):
        if base is None:
            continue
        for folder in _asset_dirs(base):
            action = folder.name
            pattern = re.compile(r"\bqa\s+" + re.escape(action) + r"\b")
            has_skill = any(pattern.search(text) for text in skill_texts)
            check(has_skill, f"Инструмент {label}/tools/{action} имеет ссылающуюся памятку",
                  f"У инструмента {label}/tools/{action} нет ссылающейся памятки (qa {action})")

    print("Проверка рантайма и зависимостей не выполняется.")
    if ok:
        print("Проверка пройдена.")
        return 0
    print("Проверка не пройдена.")
    return 1


# --------------------------------------------------------------------------
# Перенос ключей между локальными столами
# --------------------------------------------------------------------------

def copy_keys(src_dir: Path, keys: list[str], dst_dir: Path) -> int:
    src_env = Path(src_dir).resolve() / ".env"
    dst_env = Path(dst_dir).resolve() / ".env"
    try:
        src_entries = read_env(src_env)
    except EnvError as exc:
        print(f"Ошибка: {exc}")
        return 1
    if not dst_env.is_file():
        print(f"Ошибка: в целевом столе нет .env ({dst_env}). Сначала создайте стол установщиком.")
        return 1
    missing = [k for k in keys if k not in src_entries]
    if missing:
        print("Ошибка: в исходном .env нет ключей: " + ", ".join(missing) + ". Перенос отменён.")
        return 1
    try:
        dst_text = dst_env.read_text(encoding="utf-8")
        if dst_text.startswith("\ufeff"):
            raise EnvError("Файл .env содержит BOM (нужен UTF-8 без BOM).")
        parse_env_text(dst_text)
    except (OSError, UnicodeDecodeError, EnvError) as exc:
        print(f"Ошибка: целевой .env некорректен: {exc} Перенос отменён.")
        return 1

    lines = dst_text.splitlines()
    for key in keys:
        value = src_entries[key]
        replaced = False
        for idx, line in enumerate(lines):
            if line.startswith(key + "="):
                lines[idx] = f"{key}={value}"
                replaced = True
                break
        if not replaced:
            lines.append(f"{key}={value}")
    dst_env.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"Перенесено ключей: {len(keys)} ({', '.join(keys)}). Значения не выводились.")
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Установщик storage и проверка состояния рабочего стола (verify).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  python install.py\n"
            "  python install.py --project demo --testops 123 --path ./desktop --yes\n"
            "  python install.py --verify\n"
            "  python install.py --copy-keys FROM_ПРОЕКТ KEYS TO_ПРОЕКТ\n"
        ),
    )
    parser.add_argument("--project", help="название проекта")
    parser.add_argument("--testops", help="номер проекта в TestOps")
    parser.add_argument("--path", help="папка рабочего стола desktop")
    parser.add_argument("--yes", action="store_true", help="не задавать вопросов, использовать значения по умолчанию")
    parser.add_argument("--verify", nargs="?", const="", metavar="PROJECT_DIR",
                        help="проверка состояния (по умолчанию текущая папка)")
    parser.add_argument("--sklad", metavar="SKLAD_DIR", help="путь к складу для --verify")
    parser.add_argument("--copy-keys", nargs=3, metavar=("FROM", "KEYS", "TO"), dest="copy_keys",
                        help="перенести указанные ключи (через запятую) из .env одного стола в другой")
    return parser


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.verify is not None:
        target = Path(args.verify) if args.verify else Path.cwd()
        sklad = Path(args.sklad) if args.sklad else None
        return verify(target, sklad)

    if args.copy_keys:
        src, keys_raw, dst = args.copy_keys
        keys = [k.strip() for k in keys_raw.split(",") if k.strip()]
        if not keys:
            print("Ошибка: укажите ключи через запятую.")
            return 2
        return copy_keys(Path(src), keys, Path(dst))

    default_project = Path.cwd().name or "project"
    default_testops = "0"
    default_path = str(SKLAD_ROOT.parent / "desktop")

    if args.yes:
        project = args.project or default_project
        testops = args.testops or default_testops
        path = args.path or default_path
    else:
        project = args.project or _ask("Название проекта", default_project)
        testops = args.testops or _ask("Номер проекта в TestOps", default_testops)
        path = args.path or _ask("Папка рабочего стола desktop", default_path)

    return install(project, testops, Path(path))


if __name__ == "__main__":
    sys.exit(main())
