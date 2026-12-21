#!/usr/bin/env python3
"""Установщик склада storage и проверка состояния рабочего стола (verify).

Действия установщика (на русском языке):
  Установить            интерактивная установка первого проекта (один вопрос)
  Новый проект          создание нового проекта desktop/<имя проекта> на готовом складе
  Предложить на склад   публикация локального актива через git-ветку и PR
  Проверить             проверка состояния рабочего стола (verify)

Примеры:
  python install.py --action "Установить" --yes [...]
  python install.py --action "Новый проект" --project demo --path ./desktop --yes
  python install.py --action "Проверить" [DIR]
  python install.py --verify [DIR]  то же, что «Проверить»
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
import subprocess
import sys
from pathlib import Path

SKLAD_ROOT = Path(__file__).resolve().parent

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
VERSIONS_LINE_RE = re.compile(
    r"^(skills|tools|agents|processes|mcp)/([a-z0-9][a-z0-9_-]*) ([1-9]\d*)$"
)
LOCAL_VERSION_RE = re.compile(r"^[1-9]\d*(-[1-9]\d*)?$")
ACTIVE_KINDS = ("skills", "tools", "agents", "processes", "mcp")
ACTIVE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

DESK_GITIGNORE = """# Личные файлы проектов рабочего стола desktop: в историю не попадают.
.local/
.env
.cache/
"""

PROJECT_AGENTS_MD = """# AGENTS.md — проект «{project}»

Правила проекта дополняют общие правила склада `storage` и не отменяют общие запреты склада.

- Проект: {project}
- Помощник открывается из корня этой папки.

## Локальные правила

- Ключи, пароли и токены — только в `.env` этой папки; в чат, команды, файлы и логи не выводятся.
- Адреса, доступы и заметки — в `docs/`; пишется место получения доступа, а не сам доступ.
- Личные активы — в `.local/` (`skills`, `tools`, `agents`, `processes`, `mcp`).
- Проектные активы (`skills/`, `tools/`, `agents/`, `processes/`, `mcp/`) меняются только через PR.
- MCP-описания — `mcp/<имя>/mcp.json` (поля `name`, `url`, `tokenEnv`; значения секретов — только в `.env`); `opencode.json` — точка подключения, блок `mcp` формируется из описаний трёх уровней.
- `AGENTS.md` проекта можно отправить через PR на согласование.
- Общие правила склада важнее правил проекта.
"""

PROJECT_MD = """# Проект «{project}»

Минимальный контекст проекта.

- Название проекта: {project}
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


def _mcp_package_dirs(base: Path) -> list[Path]:
    if not base.is_dir():
        return []
    return [
        p for p in sorted(base.iterdir(), key=lambda item: item.name)
        if p.is_dir() and not p.name.startswith(".") and p.name != "__pycache__"
    ]


def _read_mcp_descriptions(base: Path) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Читает MCP-описания mcp/<имя>/mcp.json; сообщения не содержат значений."""
    result: dict[str, dict[str, str]] = {}
    errors: list[str] = []
    if not base.is_dir():
        return result, errors
    required = {"name", "url", "tokenEnv"}
    for folder in _mcp_package_dirs(base):
        manifest = folder / "mcp.json"
        if not manifest.is_file():
            errors.append(f"{folder.name}: нет файла mcp.json")
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(f"{folder.name}: не удалось прочитать mcp.json: {exc}")
            continue
        except json.JSONDecodeError as exc:
            errors.append(f"{folder.name}: mcp.json не разбирается как JSON (строка {exc.lineno})")
            continue
        if not isinstance(data, dict):
            errors.append(f"{folder.name}: mcp.json должен быть JSON-объектом")
            continue
        extra = set(data) - required
        missing = required - set(data)
        if extra:
            errors.append(f"{folder.name}: лишние поля: {', '.join(sorted(extra))}")
        if missing:
            errors.append(f"{folder.name}: нет обязательных полей: {', '.join(sorted(missing))}")
        if extra or missing:
            continue
        if data.get("name") != folder.name:
            errors.append(f"{folder.name}: поле name не совпадает с именем папки")
            continue
        url = data.get("url")
        if not isinstance(url, str) or not url.strip():
            errors.append(f"{folder.name}: поле url должно быть непустым адресом")
            continue
        if "://" in url and "@" in url.split("://", 1)[1].split("/", 1)[0]:
            errors.append(f"{folder.name}: учётные данные в адресе не допускаются")
            continue
        token_env = data.get("tokenEnv")
        if not isinstance(token_env, str) or not KEY_RE.match(token_env):
            errors.append(f"{folder.name}: поле tokenEnv должно быть именем переменной токена")
            continue
        result[folder.name] = {"url": url, "tokenEnv": token_env}
    return result, errors


def _build_mcp_block(project_dir: Path) -> dict[str, dict[str, str]]:
    """Блок mcp в opencode.json: описания трёх уровней, приоритет .local -> проект -> склад."""
    block: dict[str, dict[str, str]] = {}
    for base in (SKLAD_ROOT / "mcp", project_dir / "mcp", project_dir / ".local" / "mcp"):
        descriptions, _ = _read_mcp_descriptions(base)
        block.update(descriptions)
    return {name: block[name] for name in sorted(block)}


def _build_opencode_json(project_dir: Path) -> str:
    # Пути задаются относительно папки проекта desktop/<имя проекта>;
    # склад storage лежит рядом с рабочим столом desktop, поэтому ../../storage.
    rel = "../../storage"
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
        "mcp": _build_mcp_block(project_dir),
    }
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _refresh_opencode_mcp(project_dir: Path) -> None:
    """Создаёт opencode.json или обновляет только блок mcp из MCP-описаний трёх уровней."""
    opencode_path = project_dir / "opencode.json"
    if not opencode_path.is_file():
        opencode_path.parent.mkdir(parents=True, exist_ok=True)
        opencode_path.write_text(_build_opencode_json(project_dir), encoding="utf-8", newline="\n")
        return
    try:
        data = _load_jsonc(opencode_path)
    except Exception:  # noqa: BLE001
        return
    if not isinstance(data, dict):
        return
    data["mcp"] = _build_mcp_block(project_dir)
    opencode_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )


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
    targets = [SKLAD_ROOT / "bin/qa", SKLAD_ROOT / "tools/qa.py", SKLAD_ROOT / "install.py"]
    tools_dir = SKLAD_ROOT / "tools"
    if tools_dir.is_dir():
        targets.extend(sorted(tools_dir.glob("*/run.py")))
    for path in targets:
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


def _occupied(project_dir: Path, *, new_project: bool) -> bool:
    """Проверяет занятость папки проекта (REQ-PROJ-013).

    Для «Новый проект» занятой считается любая существующая папка проекта:
    в неё ничего не дописывается. Для «Установить» повторный запуск в папку
    уже созданного проекта безопасен и приводит систему в рабочее состояние.
    """
    if not project_dir.exists():
        return False
    if new_project:
        return True
    if not project_dir.is_dir():
        return True
    if any(project_dir.iterdir()) and not _looks_like_project(project_dir):
        return True
    return False


def _print_occupied(project_dir: Path) -> None:
    print(
        f"Папка занята: {project_dir}. В занятую папку ничего не дописывается. "
        "Укажите другое имя проекта."
    )


def _create_project_structure(project: str, desk_dir: Path, project_dir: Path) -> None:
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
        "mcp",
        "docs",
        "docs/notes",
        ".cache",
        ".local",
        ".local/skills",
        ".local/tools",
        ".local/agents",
        ".local/processes",
        ".local/mcp",
    ):
        (project_dir / rel).mkdir(parents=True, exist_ok=True)

    _write_if_missing(project_dir / "AGENTS.md", PROJECT_AGENTS_MD.format(project=project))
    _refresh_opencode_mcp(project_dir)
    _write_if_missing(project_dir / "VERSIONS", "")
    _write_if_missing(project_dir / ".env", _read_env_example())
    _write_if_missing(project_dir / "docs" / "project.md", PROJECT_MD.format(project=project))
    _write_if_missing(project_dir / ".local" / "VERSIONS", "")

    _make_executable()


def install(project: str, desk_dir: Path, *, mode: str = "install") -> int:
    """Действие «Установить» (mode='install') или «Новый проект» (mode='new')."""
    error = _validate_project_name(project)
    if error:
        print(f"Ошибка: {error} Укажите другое имя проекта.")
        return 1

    desk_dir = desk_dir.expanduser().resolve()
    project_dir = desk_dir / project
    new_project = mode == "new"

    if _occupied(project_dir, new_project=new_project):
        _print_occupied(project_dir)
        return 1

    if new_project:
        print("Готово. Создаю структуру проекта")
    _create_project_structure(project, desk_dir, project_dir)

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
        if raw == "":
            continue
        if local:
            m = re.match(r"^(skills|tools|agents|processes|mcp)/([a-z0-9][a-z0-9_-]*) (\S+)$", raw)
            if not m:
                errors.append(f"{path}:{lineno}: неверный формат записи: {raw}")
                continue
            kind, name, ver = m.groups()
            if not LOCAL_VERSION_RE.match(ver):
                errors.append(f"{path}:{lineno}: неверный формат версии '{ver}' (ожидается N или N-M)")
                continue
            if name.startswith("my-"):
                if "-" not in ver:
                    errors.append(
                        f"{path}:{lineno}: для my-* нужна пара <облако>-<локально>, получено '{ver}'"
                    )
                    continue
            elif "-" in ver:
                errors.append(
                    f"{path}:{lineno}: форма <облако>-<локально> допустима только для my-*"
                )
                continue
            key = f"{kind}/{name}"
        else:
            m = VERSIONS_LINE_RE.match(raw)
            if not m:
                errors.append(f"{path}:{lineno}: неверный формат записи: {raw}")
                continue
            kind, name, ver = m.groups()
            if name.startswith("my-"):
                errors.append(f"{path}:{lineno}: имя my-* недопустимо в облаке")
                continue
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

    def check(condition: bool, ok_message: str, fail_message: str,
              check_id: str = "REQ-VERIFY-003", path: str = ".") -> bool:
        nonlocal ok
        if condition:
            print(f"OK   {ok_message}")
        else:
            ok = False
            print(f"FAIL {check_id} {path}:1 — {fail_message}")
        return condition

    print(f"Проверка состояния: {project_dir}")

    if not project_dir.is_dir() or not _looks_like_project(project_dir):
        print(
            "FAIL REQ-VERIFY-003 .:1 — Помощник открыт не из корня папки проекта `desktop/<имя проекта>`. "
            f"Откройте папку `{project_dir}` и запустите помощника снова."
        )
        return 1

    check(True, f"Место запуска: корень папки проекта {project_dir}",
          "Место запуска не является корнем папки проекта")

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
        "mcp",
        ".local",
        ".local/skills",
        ".local/tools",
        ".local/agents",
        ".local/processes",
        ".local/mcp",
    )
    for rel in required_files:
        check((project_dir / rel).is_file(), f"Файл {rel}",
              f"Нет обязательного файла {rel}", "REQ-VERIFY-003", rel)
    for rel in required_dirs:
        check((project_dir / rel).is_dir(), f"Папка {rel}",
              f"Нет обязательной папки {rel}", "REQ-VERIFY-003", rel)

    # Доступы: чтение склада и запись в папку проекта/личные активы.
    access_ok = os.access(project_dir, os.R_OK | os.W_OK) and os.access(
        project_dir / ".local", os.R_OK | os.W_OK
    )
    if sklad_ok:
        access_ok = access_ok and os.access(sklad, os.R_OK)
    if os.name != "nt":
        for rel in ("bin/qa", "tools/qa.py", "install.py"):
            path = sklad / rel
            if path.is_file() and not os.access(path, os.X_OK):
                access_ok = False
    check(access_ok, "Доступы: запись в папку проекта и чтение склада",
          "Доступы: нет прав на запись в папку проекта, чтение склада или запуск файлов",
          "REQ-VERIFY-006", ".")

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
    sklad_versions: dict[str, str] | None = None
    if sklad_ok:
        sklad_versions, sklad_errors = _read_versions_file(sklad / "VERSIONS", local=False)
        for err in sklad_errors:
            check(False, "", f"VERSIONS склада: {err}")
        if sklad_versions is not None and not sklad_errors:
            check(True, "VERSIONS склада: формат верный", "")

    # Записи VERSIONS про agents/processes/mcp и наличие папок на трёх уровнях.
    for kind in ("agents", "processes", "mcp"):
        for label, base, entries in (
            ("проект", project_dir / kind, proj_versions or {}),
            (".local", project_dir / ".local" / kind, local_versions or {}),
            ("склад", sklad / kind if sklad_ok else None, sklad_versions or {}),
        ):
            if base is None:
                continue
            check_id = "REQ-VERIFY-010" if kind == "mcp" else "REQ-VERIFY-009"
            check(base.is_dir(), f"Папка {kind}/ на уровне {label}", f"Нет папки {label}/{kind}",
                  check_id, kind)
            if entries is not None:
                for child in sorted(base.iterdir()) if base.is_dir() else []:
                    if child.is_dir() and not child.name.startswith("."):
                        name_ok = bool(ACTIVE_NAME_RE.match(child.name)) and len(child.name) <= 40
                        if label in ("проект", "склад") and child.name.startswith("my-"):
                            name_ok = False
                        check(name_ok, f"Имя пакета {kind}/{child.name} на уровне {label} верно",
                              f"Неверное имя пакета {kind}/{child.name} на уровне {label} "
                              "(форма ^[a-z0-9][a-z0-9_-]*$, длина 1-40, без my- в облаке)",
                              check_id, f"{kind}/{child.name}")
                        key = f"{kind}/{child.name}"
                        check(key in entries, f"Версия {key} найдена в VERSIONS ({label})",
                              f"Нет записи {key} в VERSIONS уровня {label}",
                              check_id, f"{kind}/{child.name}")
                for key in sorted(entries):
                    if not key.startswith(kind + "/"):
                        continue
                    folder = base / key.split("/", 1)[1]
                    check(folder.is_dir(), f"Запись {key} соответствует папке ({label})",
                          f"Запись {key} в VERSIONS уровня {label} не соответствует папке",
                          check_id, key)

    # MCP-описания трёх уровней: формат mcp.json (REQ-WS-030, REQ-VERIFY-010).
    mcp_descriptions: dict[str, dict[str, dict[str, str]]] = {}
    for label, base in (
        ("проект", project_dir / "mcp"),
        (".local", project_dir / ".local" / "mcp"),
        ("склад", sklad / "mcp" if sklad_ok else None),
    ):
        if base is None:
            continue
        descriptions, mcp_errors = _read_mcp_descriptions(base)
        for err in mcp_errors:
            check(False, "", f"MCP-описание ({label}): {err}", "REQ-VERIFY-010", f"mcp ({label})")
        if not mcp_errors:
            check(True, f"MCP-описания уровня {label}: формат верный", "", "REQ-VERIFY-010", "mcp")
        mcp_descriptions[label] = descriptions
    expected_mcp: dict[str, dict[str, str]] = {}
    for label in ("склад", "проект", ".local"):
        expected_mcp.update(mcp_descriptions.get(label, {}))
    expected_mcp = {name: expected_mcp[name] for name in sorted(expected_mcp)}

    # .env: только ключи «задан / не задан», значения не выводятся.
    try:
        env_entries = read_env(project_dir / ".env")
    except EnvError as exc:
        check(False, "", f".env: {exc}", "REQ-VERIFY-004", ".env")
    else:
        check(True, "Файл .env: формат верный", "", "REQ-VERIFY-004", ".env")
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
            expected_blocks = {
                "skills": {
                    "local": ".local/skills",
                    "project": "skills",
                    "sklad": "../../storage/skills",
                },
                "agents": {
                    "local": ".local/agents",
                    "project": "agents",
                    "sklad": "../../storage/agents",
                },
                "processes": {
                    "local": ".local/processes",
                    "project": "processes",
                    "sklad": "../../storage/processes",
                },
            }
            for block, expected in expected_blocks.items():
                b = data.get(block) if isinstance(data, dict) else None
                good = isinstance(b, dict) and all(b.get(field) == value for field, value in expected.items())
                check(good, f"opencode.json: блок {block} с точными путями local/project/sklad",
                      f"opencode.json: блок {block} должен содержать точные пути {expected}")
            if isinstance(data, dict):
                expected_instruction = "../../storage/AGENTS.md"
                instructions = data.get("instructions")
                normalized = [str(item).replace("\\", "/") for item in instructions] if isinstance(instructions, list) else []
                check(
                    expected_instruction in normalized,
                    f"opencode.json: складской AGENTS.md подключён в instructions ({expected_instruction})",
                    f"opencode.json: добавьте {expected_instruction} в instructions — иначе правила склада не загрузятся автоматически",
                )
            if isinstance(data, dict):
                mcp = data.get("mcp")
                mcp_ok = isinstance(mcp, dict) and mcp == expected_mcp
                check(
                    mcp_ok,
                    "opencode.json: блок mcp соответствует MCP-описаниям трёх уровней "
                    "(.local -> проект -> склад)",
                    "opencode.json: блок mcp должен соответствовать MCP-описаниям трёх уровней "
                    "(.local -> проект -> склад) и содержать только имя, адрес и имя переменной токена",
                )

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
                  f"У инструмента {label}/tools/{action} нет ссылающейся памятки (qa {action})",
                  "REQ-TOOL-012", f"{label}/tools/{action}")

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

ACTIONS = ("Установить", "Новый проект", "Предложить на склад", "Проверить")
ACTION_ALIASES = {
    "install": "Установить",
    "new-project": "Новый проект",
    "new_project": "Новый проект",
    "publish": "Предложить на склад",
    "verify": "Проверить",
}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Установщик storage и проверка состояния рабочего стола (verify). "
            "Действия: " + ", ".join(ACTIONS) + "."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Действия установщика: Установить, Новый проект, Предложить на склад, Проверить.\n\n"
            "Примеры:\n"
            "  python install.py --action \"Установить\"\n"
            "  python install.py --action \"Новый проект\" --project demo --path ./desktop --yes\n"
            "  python install.py --action \"Проверить\"\n"
            "  python install.py --verify\n"
            "  python install.py --action \"Предложить на склад\" --asset skills/my-rules --why \"общее правило\"\n"
            "  python install.py --copy-keys FROM_ПРОЕКТ KEYS TO_ПРОЕКТ\n"
        ),
    )
    parser.add_argument("--action", help="действие установщика: " + ", ".join(ACTIONS))
    parser.add_argument("--project", help="название проекта")
    parser.add_argument("--path", help="папка рабочего стола desktop (по умолчанию рядом со складом)")
    parser.add_argument("--yes", action="store_true", help="не задавать вопросов, использовать значения по умолчанию")
    parser.add_argument("--verify", nargs="?", const="", metavar="PROJECT_DIR",
                        help="проверка состояния (то же, что действие «Проверить»; по умолчанию текущая папка)")
    parser.add_argument("--sklad", metavar="SKLAD_DIR", help="путь к складу для --verify")
    parser.add_argument("--asset", help="актив для «Предложить на склад»: <вид>/<имя>")
    parser.add_argument("--target", choices=["storage", "project"], help="цель публикации для «Предложить на склад»")
    parser.add_argument("--why", help="одна строка «зачем» для «Предложить на склад»")
    parser.add_argument("--no-pr", action="store_true", help="при публикации не создавать PR автоматически")
    parser.add_argument("--copy-keys", nargs=3, metavar=("FROM", "KEYS", "TO"), dest="copy_keys",
                        help="перенести указанные ключи (через запятую) из .env одного стола в другой")
    return parser


def _resolve_action(args: argparse.Namespace) -> str | None:
    if args.action:
        if args.action in ACTIONS:
            return args.action
        if args.action in ACTION_ALIASES:
            return ACTION_ALIASES[args.action]
        print("Ошибка: неизвестное действие '" + args.action + "'. Допустимы: " + ", ".join(ACTIONS) + ".")
        return None
    if args.verify is not None:
        return "Проверить"
    return "Установить"


def _prompt_install_args(args: argparse.Namespace, action: str) -> tuple[str, str] | None:
    default_project = args.project or Path.cwd().name or "project"
    default_path = args.path or str(SKLAD_ROOT.parent / "desktop")

    if action == "Установить":
        print(f"Скачиваю склад… Папка склада: {SKLAD_ROOT}")

    if args.yes:
        return default_project, default_path

    while True:
        project = args.project or _ask("Название проекта", default_project)
        error = _validate_project_name(project)
        if error:
            print(f"Ошибка: {error} Укажите другое имя проекта.")
            if args.project:
                return None
            args.project = None
            continue
        desk_dir = Path(default_path).expanduser().resolve()
        if _occupied(desk_dir / project, new_project=(action == "Новый проект")):
            _print_occupied(desk_dir / project)
            if args.project:
                return None
            args.project = None
            continue
        return project, default_path


def _publish_action(args: argparse.Namespace) -> int:
    tool = SKLAD_ROOT / "tools" / "sync-assets" / "run.py"
    if not tool.is_file():
        print(f"Ошибка: инструмент публикации не найден ({tool}). Обратитесь к владельцам склада.")
        return 2
    cmd = [sys.executable, str(tool), "offer"]
    if args.asset:
        cmd.extend(["--asset", args.asset])
    if args.why:
        cmd.extend(["--why", args.why])
    if args.target:
        cmd.extend(["--target", args.target])
    if args.no_pr:
        cmd.append("--no-pr")
    try:
        proc = subprocess.run(cmd, cwd=str(Path.cwd()))
    except OSError as exc:
        print(f"Ошибка: не удалось запустить публикацию: {exc}")
        return 2
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.copy_keys:
        src, keys_raw, dst = args.copy_keys
        keys = [k.strip() for k in keys_raw.split(",") if k.strip()]
        if not keys:
            print("Ошибка: укажите ключи через запятую.")
            return 2
        return copy_keys(Path(src), keys, Path(dst))

    action = _resolve_action(args)
    if action is None:
        return 2

    if action == "Проверить":
        if args.verify:
            target = Path(args.verify)
        elif args.action and args.verify is None and args.project:
            target = Path(args.project)
        elif args.action:
            target = Path.cwd()
        else:
            target = Path.cwd()
        sklad = Path(args.sklad) if args.sklad else None
        return verify(target, sklad)

    if action == "Предложить на склад":
        return _publish_action(args)

    prompted = _prompt_install_args(args, action)
    if prompted is None:
        return 1
    project, path = prompted
    mode = "new" if action == "Новый проект" else "install"
    return install(project, Path(path), mode=mode)


if __name__ == "__main__":
    sys.exit(main())
