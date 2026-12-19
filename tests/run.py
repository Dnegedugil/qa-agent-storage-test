#!/usr/bin/env python3
"""Офлайн-самопроверка склада storage (tests/run.py).

Без внешних зависимостей. Режимы:
    python tests/run.py                 полный прогон проверок склада
    python tests/run.py --base <ref>    плюс diff-проверки VERSION/VERSIONS против базы (PR)
    python tests/run.py --json          отчёт в JSON со всеми провалами за прогон

Коды возврата: 0 — успех, 1 — провал проверок, 2 — ошибка запуска/окружения.
Значения секретов в отчёт не выводятся.
"""
from __future__ import annotations

import argparse
import codecs
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

# Импорт-проверки не должны оставлять __pycache__ в складе.
sys.dont_write_bytecode = True

SKLAD_ROOT = Path(__file__).resolve().parent.parent

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
VERSIONS_LINE_RE = re.compile(
    r"^(skills|tools|agents|processes)/([a-z0-9][a-z0-9_-]*) ([1-9]\d*)$"
)
KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
KINDS = ("skills", "tools", "agents", "processes")
DATE_RE = re.compile(r"\b(?:20\d{2}-\d{2}-\d{2}|\d{2}\.\d{2}\.20\d{2})\b")

REQUIRED_FILES = (
    "AGENTS.md",
    "README.md",
    "CODEOWNERS",
    "VERSION",
    "VERSIONS",
    ".gitattributes",
    "opencode.template.jsonc",
    "install.py",
    "config/env.example",
    "tools/qa.py",
    "bin/qa.cmd",
    "bin/qa",
)
REQUIRED_DIRS = ("skills", "tools", "agents", "processes", "docs", "tests")

VERSION_IN_PACKAGE_RE = re.compile(r"^(version|versions|hash)(\.|$)", re.IGNORECASE)
VERSION_MARKER_RE = re.compile(
    r"^\s*(?:#+\s*)?(?:версия|version|versions|хеш|hash)\s*[:=]\s*\S",
    re.IGNORECASE,
)
FORBIDDEN_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".cer", ".crt", ".jks"}


class RunnerError(RuntimeError):
    """Ошибка запуска/окружения раннера (код возврата 2)."""


@dataclass
class Finding:
    id: str
    path: str
    line: int | None
    reason: str
    expected: str
    got: str
    severity: str = "FAIL"


@dataclass
class Report:
    failures: list[Finding] = field(default_factory=list)
    warnings: list[Finding] = field(default_factory=list)

    def fail(self, check_id: str, path: str, line: int | None, reason: str,
             expected: str = "", got: str = "") -> None:
        self.failures.append(Finding(check_id, path, line, reason, expected, got, "FAIL"))

    def warn(self, check_id: str, path: str, line: int | None, reason: str,
             expected: str = "", got: str = "") -> None:
        self.warnings.append(Finding(check_id, path, line, reason, expected, got, "WARN"))


def rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(SKLAD_ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def read_text(path: Path) -> str | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def iter_files(base: Path, skip_dirs: set[str] | None = None) -> list[Path]:
    skip = {".git", "__pycache__"} | (skip_dirs or set())
    result: list[Path] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in skip]
        for name in files:
            result.append(Path(root) / name)
    return sorted(result)


# --------------------------------------------------------------------------
# Структура и имена (REQ-SKLAD-029, 031, 034)
# --------------------------------------------------------------------------

def check_structure(report: Report) -> None:
    for relpath in REQUIRED_FILES:
        if not (SKLAD_ROOT / relpath).is_file():
            report.fail("REQ-SKLAD-029", relpath, None, "Нет обязательного файла склада",
                        "файл существует", "файл отсутствует")
    for relpath in REQUIRED_DIRS:
        if not (SKLAD_ROOT / relpath).is_dir():
            report.fail("REQ-SKLAD-029", relpath, None, "Нет обязательной папки склада",
                        "папка существует", "папка отсутствует")

    readme = SKLAD_ROOT / "README.md"
    if readme.is_file():
        text = read_text(readme) or ""
        if "Владельцы и куда обращаться" not in text:
            report.fail("REQ-SKLAD-029", "README.md", None,
                        "В README.md нет раздела «Владельцы и куда обращаться»",
                        "раздел есть", "раздел отсутствует")

    gitattributes = SKLAD_ROOT / ".gitattributes"
    if gitattributes.is_file():
        text = read_text(gitattributes) or ""
        if "text" not in text or "eol" not in text:
            report.fail("REQ-SKLAD-007", ".gitattributes", None,
                        "Файл не обеспечивает защиту переводов строк",
                        "правила text/eol", "правила отсутствуют")

    for name in ("bin/qa.cmd", "bin/qa"):
        path = SKLAD_ROOT / name
        if path.is_file():
            try:
                path.read_bytes().decode("ascii")
            except UnicodeDecodeError:
                report.fail("REQ-XPLAT-004", name, None,
                            "Файл запуска содержит не-ASCII символы",
                            "только ASCII", "есть не-ASCII символы")

    if not (SKLAD_ROOT / "agents").is_dir():
        pass  # уже зафиксировано выше
    if not (SKLAD_ROOT / "processes").is_dir():
        pass

    for relpath in ("bin/qa.cmd", "bin/qa", "tools/qa.py", "config/env.example", "opencode.template.jsonc"):
        if not (SKLAD_ROOT / relpath).is_file():
            report.fail("REQ-SKLAD-036", relpath, None, "Нет обязательного файла запуска/шаблона",
                        "файл существует", "файл отсутствует")


def asset_dirs(kind: str) -> list[Path]:
    base = SKLAD_ROOT / kind
    if not base.is_dir():
        return []
    return sorted(
        (
            p for p in base.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name != "__pycache__"
        ),
        key=lambda p: p.name,
    )


def check_names(report: Report) -> None:
    names_by_kind: dict[str, set[str]] = {k: set() for k in KINDS}
    for kind in KINDS:
        for folder in asset_dirs(kind):
            name = folder.name
            relpath = f"{kind}/{name}"
            if name.startswith("my-"):
                report.fail("REQ-SKLAD-031", relpath, None,
                            "На складе запрещены имена активов с префиксом my-",
                            "имя без my-", name)
            if len(name) < 1 or len(name) > 40 or not NAME_RE.match(name):
                report.fail("REQ-SKLAD-031", relpath, None,
                            "Имя папки актива не соответствует форме ^[a-z0-9][a-z0-9_-]*$ (длина 1-40)",
                            "строчные латинские буквы, цифры, _ и -", name)
            names_by_kind[kind].add(name)

    owners: dict[str, set[str]] = {}
    for kind, names in names_by_kind.items():
        for name in names:
            owners.setdefault(name, set()).add(kind)
    for name, kinds in sorted(owners.items()):
        if len(kinds) > 1:
            report.warn("REQ-SKLAD-034", name, None,
                        "Имя актива совпадает у активов разных видов: " + ", ".join(sorted(kinds)),
                        "предупреждение человеку", "совпадение имени")


# --------------------------------------------------------------------------
# Содержимое активов (REQ-SKLAD-029, 037)
# --------------------------------------------------------------------------

def _parse_frontmatter(text: str) -> dict[str, str] | None:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    meta: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return meta
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip().strip('"').strip("'")
    return None


def check_assets(report: Report) -> None:
    for folder in asset_dirs("skills"):
        skill = folder / "SKILL.md"
        if not skill.is_file():
            report.fail("REQ-SKLAD-029", f"skills/{folder.name}", None,
                        "В папке памятки нет SKILL.md", "SKILL.md", "файл отсутствует")
        else:
            text = read_text(skill) or ""
            if not text.strip():
                report.fail("REQ-SKLAD-029", f"skills/{folder.name}/SKILL.md", None,
                            "SKILL.md пустой", "непустой файл", "пустой")
            meta = _parse_frontmatter(text)
            if meta is None:
                report.fail("REQ-BOOT-009", f"skills/{folder.name}/SKILL.md", None,
                            "Нет YAML-метаданных name/description для списка памяток",
                            "frontmatter с name и description", "метаданных нет")
            else:
                if meta.get("name") != folder.name:
                    report.fail("REQ-SKILL-002", f"skills/{folder.name}/SKILL.md", None,
                                "Имя памятки в метаданных не совпадает с именем папки",
                                folder.name, meta.get("name", "нет"))
                if not meta.get("description"):
                    report.fail("REQ-BOOT-009", f"skills/{folder.name}/SKILL.md", None,
                                "В метаданных памятки нет description",
                                "непустое description", "пусто")

    for folder in asset_dirs("tools"):
        files = [p for p in folder.rglob("*") if p.is_file() and p.name not in (".gitkeep",)]
        if not files:
            report.fail("REQ-SKLAD-029", f"tools/{folder.name}", None,
                        "Папка инструмента пустая", "непустая папка", "файлов нет")

    # Каждый инструмент должен иметь ссылающуюся памятку (qa <имя>).
    skill_texts = []
    for folder in asset_dirs("skills"):
        skill = folder / "SKILL.md"
        if skill.is_file():
            skill_texts.append((f"skills/{folder.name}/SKILL.md", read_text(skill) or ""))
    for folder in asset_dirs("tools"):
        action = folder.name
        pattern = re.compile(r"\bqa\s+" + re.escape(action) + r"\b")
        if not any(pattern.search(text) for _, text in skill_texts):
            report.fail("REQ-SKLAD-037", f"tools/{action}", None,
                        "У инструмента нет ссылающейся памятки (qa " + action + ")",
                        "памятка с действием qa " + action, "ссылающаяся памятка не найдена")

    # Нет файлов версии/хеша и номеров версии внутри папок активов (REQ-POLICY-020).
    for kind in KINDS:
        for folder in asset_dirs(kind):
            for item in folder.rglob("*"):
                if not item.is_file():
                    continue
                if VERSION_IN_PACKAGE_RE.match(item.name):
                    report.fail("REQ-SKLAD-037", rel(item), None,
                                "Внутри папки актива хранится файл версии/хеша",
                                "версия только в VERSIONS уровня", item.name)
                    continue
                item_text = read_text(item)
                if item_text is None:
                    continue
                for lineno, line in enumerate(item_text.splitlines(), start=1):
                    cleaned = re.sub(r"[*_`]", "", line)
                    if VERSION_MARKER_RE.match(cleaned):
                        report.fail("REQ-POLICY-020", rel(item), lineno,
                                    "Внутри папки актива хранится номер версии/хеш",
                                    "версия только в VERSIONS уровня", line.strip()[:80])

    # Формат и единственность VERSION.
    version_path = SKLAD_ROOT / "VERSION"
    if version_path.is_file():
        raw = version_path.read_bytes()
        relpath = "VERSION"
        if raw.startswith(codecs.BOM_UTF8):
            report.fail("REQ-SKLAD-037", relpath, None, "VERSION содержит BOM",
                        "UTF-8 без BOM", "есть BOM")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            report.fail("REQ-SKLAD-037", relpath, None, "VERSION не в UTF-8", "UTF-8", "другая кодировка")
            text = None
        if text is not None:
            lines = text.splitlines()
            if len(lines) != 1:
                report.fail("REQ-SKLAD-037", relpath, None, "VERSION должен содержать одну строку",
                            "1 строку", f"{len(lines)} строк")
            elif not VERSION_RE.match(lines[0]):
                report.fail("REQ-SKLAD-037", relpath, 1,
                            "VERSION должен иметь формат major.minor.patch без пробелов",
                            "0.1.0", lines[0].strip())

    # Формат/полнота/уникальность VERSIONS.
    versions_path = SKLAD_ROOT / "VERSIONS"
    if versions_path.is_file():
        text = read_text(versions_path)
        if text is None:
            report.fail("REQ-SKLAD-037", "VERSIONS", None, "VERSIONS не читается как UTF-8",
                        "UTF-8", "ошибка чтения")
        else:
            entries: dict[str, str] = {}
            for lineno, line in enumerate(text.splitlines(), start=1):
                if line.strip() == "":
                    continue
                m = VERSIONS_LINE_RE.match(line)
                if not m:
                    report.fail("REQ-SKLAD-037", "VERSIONS", lineno,
                                "Неверный формат строки VERSIONS",
                                "<вид>/<имя> <номер>", line[:120])
                    continue
                kind, name, ver = m.groups()
                key = f"{kind}/{name}"
                if key in entries:
                    report.fail("REQ-SKLAD-037", "VERSIONS", lineno,
                                f"Повторная запись для {key}", "уникальные записи", "дубль")
                if name.startswith("my-"):
                    report.fail("REQ-SKLAD-037", "VERSIONS", lineno,
                                "Запись my-* недопустима на складе", "имя без my-", name)
                entries[key] = ver

            expected_keys: set[str] = set()
            for kind in KINDS:
                for folder in asset_dirs(kind):
                    expected_keys.add(f"{kind}/{folder.name}")
            for key in sorted(expected_keys - set(entries)):
                report.fail("REQ-SKLAD-037", "VERSIONS", None,
                            f"Нет записи VERSIONS для папки {key}", "запись есть", "записи нет")
            for key in sorted(set(entries) - expected_keys):
                report.fail("REQ-SKLAD-037", "VERSIONS", None,
                            f"Запись VERSIONS не соответствует реальной папке: {key}",
                            "папка существует", "папка отсутствует")


# --------------------------------------------------------------------------
# Памятки: пути и интерпретаторы (REQ-SKLAD-038, 039)
# --------------------------------------------------------------------------

INTERPRETER_RE = re.compile(r"(?i)\b(?:python3?|py|node|bash|sh|powershell|pwsh|cmd(?:\.exe)?)(?:\.exe)?\b")
INLINE_CODE_RE = re.compile(r"`([^`]+)`")
FENCED_RE = re.compile(r"^\s*```")
INTERPRETER_CMD_RE = re.compile(
    r"(?i)(?:^|\$\s*|>\s*)(?:python3?|py|node|bash|sh|powershell|pwsh|cmd(?:\.exe)?)(?:\.exe)?\s+(?:-[^\s]+\s+)*[^\s`]+"
)
PATH_CMD_RE = re.compile(
    r"(?i)(?:^|[\s`'\"])(?:bin[\\/]qa|storage[\\/]|(?:\.{1,2}[\\/])+[^\s`]+|(?:[a-z]:[\\/])[^\s`]+|/(?:usr|bin|opt|home|users)/[^\s`]*)"
)
MENTION_RE = re.compile(
    r"(?i)(?:\bpython3?\b|\bnode\b|\bbin[\\/]qa\b|\bstorage[\\/]|(?:[a-z]:\\[^\s]+)|/(?:usr|bin|opt|home|users)/)"
)


def _looks_like_command(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if INTERPRETER_CMD_RE.search(stripped):
        return True
    if PATH_CMD_RE.search(stripped):
        # Путь в команде: начало строки, после приглашения или в inline-code.
        return True
    return False


def check_skill_paths(report: Report) -> None:
    for folder in asset_dirs("skills"):
        skill = folder / "SKILL.md"
        if not skill.is_file():
            continue
        relpath = f"skills/{folder.name}/SKILL.md"
        text = read_text(skill) or ""
        in_fence = False
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if FENCED_RE.match(line):
                in_fence = not in_fence
                continue
            failed = False
            if in_fence:
                if _looks_like_command(stripped):
                    report.fail("REQ-SKLAD-038", relpath, lineno,
                                "Явная команда запуска с интерпретатором или путём в SKILL.md",
                                "действие через qa <действие>", "команда с интерпретатором/путём")
                    failed = True
            else:
                codes = INLINE_CODE_RE.findall(line)
                for code in codes:
                    if _looks_like_command(code):
                        report.fail("REQ-SKLAD-038", relpath, lineno,
                                    "Явная команда запуска с интерпретатором или путём в SKILL.md",
                                    "действие через qa <действие>", "команда с интерпретатором/путём")
                        failed = True
                        break
                if not failed:
                    candidate = re.sub(r"^(?:[-*+]\s+|>\s*)", "", stripped)
                    if _looks_like_command(candidate) and (
                        candidate.startswith(("python", "py ", "node", "bash", "sh ", "cmd", "bin/", "bin\\", "storage", "./", "../", "/"))
                        or re.match(r"(?i)^[a-z]:[\\/]", candidate)
                    ):
                        report.fail("REQ-SKLAD-038", relpath, lineno,
                                    "Явная команда запуска с интерпретатором или путём в SKILL.md",
                                    "действие через qa <действие>", "команда с интерпретатором/путём")
                        failed = True
            if not failed and MENTION_RE.search(line):
                report.warn("REQ-SKLAD-039", relpath, lineno,
                            "Упоминание пути или интерпретатора в памятке: проверяется человеком при ревью",
                            "только действие qa <действие>", "упоминание пути/интерпретатора")

        refs = folder / "references"
        if refs.is_dir():
            for ref_file in refs.rglob("*"):
                if not ref_file.is_file():
                    continue
                ref_text = read_text(ref_file)
                if ref_text is None:
                    continue
                for lineno, line in enumerate(ref_text.splitlines(), start=1):
                    if MENTION_RE.search(line) or PATH_CMD_RE.search(line):
                        report.warn("REQ-SKLAD-039", rel(ref_file), lineno,
                                    "Упоминание пути или интерпретатора в references: проверяется человеком при ревью",
                                    "справочный материал", "упоминание пути/интерпретатора")


# --------------------------------------------------------------------------
# Шаблоны: opencode.template.jsonc, config/env.example (REQ-SKLAD-030, 036)
# --------------------------------------------------------------------------

def load_jsonc(text: str) -> object:
    out: list[str] = []
    in_string = False
    escape = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_string:
            out.append(ch)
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
            out.append(ch)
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
        out.append(ch)
        i += 1
    cleaned = re.sub(r",(\s*[}\]])", r"\1", "".join(out))
    return json.loads(cleaned)


def check_templates(report: Report) -> None:
    tpl_path = SKLAD_ROOT / "opencode.template.jsonc"
    if tpl_path.is_file():
        text = read_text(tpl_path)
        if text is None:
            report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                        "Файл не читается как UTF-8", "UTF-8", "ошибка чтения")
        else:
            try:
                data = load_jsonc(text)
            except Exception as exc:  # noqa: BLE001
                report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                            "Шаблон не разбирается как JSONC", "валидный JSONC", str(exc))
                data = None
            if isinstance(data, dict):
                instructions = data.get("instructions")
                has_storage_agents = (
                    isinstance(instructions, list)
                    and any(isinstance(x, str) and x.replace("\\", "/") == "../../storage/AGENTS.md" for x in instructions)
                )
                if not has_storage_agents:
                    report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                                "Нет instructions со ссылкой на storage/AGENTS.md",
                                "instructions: [\"../../storage/AGENTS.md\"]", "не найдено")
                elif any(isinstance(x, str) and "\\" in x for x in instructions):
                    report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                                "Путь в instructions содержит обратные слэши",
                                "путь через / для всех ОС", "обратные слэши")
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
                    value = data.get(block)
                    if value != expected:
                        report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                                    f"Блок {block} должен содержать точные пути трёх уровней",
                                    str(expected), str(value))
                mcp = data.get("mcp")
                if not isinstance(mcp, dict) or not mcp:
                    report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                                "Нет обязательного примера-каркаса MCP-описания",
                                "блок mcp с примером", "пример отсутствует")
                else:
                    allowed = {"url", "address", "tokenEnv", "token_env"}
                    for name, cfg in mcp.items():
                        if not isinstance(cfg, dict):
                            report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                                        f"MCP-описание '{name}' должно быть объектом",
                                        "объект", type(cfg).__name__)
                            continue
                        extra = set(cfg) - allowed
                        if extra:
                            report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                                        f"MCP-описание '{name}' содержит лишние поля: {', '.join(sorted(extra))}",
                                        "только адрес и имя переменной токена", ", ".join(sorted(extra)))
                        has_addr = isinstance(cfg.get("url") or cfg.get("address"), str) and bool(cfg.get("url") or cfg.get("address"))
                        token_env = cfg.get("tokenEnv") or cfg.get("token_env")
                        has_token_env = isinstance(token_env, str) and bool(KEY_RE.match(token_env))
                        if not has_addr or not has_token_env:
                            report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                                        f"MCP-описание '{name}' должно содержать адрес и имя переменной токена",
                                        "url и tokenEnv (имя переменной)", "поля отсутствуют")
                        for key_name in ("url", "address", "tokenEnv", "token_env"):
                            v = cfg.get(key_name)
                            if isinstance(v, str) and ("://" in v and "@" in v.split("://", 1)[1]):
                                report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                                            f"MCP-описание '{name}' содержит учётные данные в адресе",
                                            "без значений секретов", "значение секрета")
            elif data is not None:
                report.fail("REQ-SKLAD-036", "opencode.template.jsonc", None,
                            "Шаблон должен быть JSON-объектом", "объект", type(data).__name__)

    env_path = SKLAD_ROOT / "config" / "env.example"
    if env_path.is_file():
        raw = env_path.read_bytes()
        if raw.startswith(codecs.BOM_UTF8):
            report.fail("REQ-SKLAD-030", "config/env.example", None, "Файл содержит BOM",
                        "UTF-8 без BOM", "есть BOM")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            report.fail("REQ-SKLAD-030", "config/env.example", None, "Файл не в UTF-8",
                        "UTF-8", "другая кодировка")
            text = None
        if text is not None:
            seen: set[str] = set()
            for lineno, line in enumerate(text.splitlines(), start=1):
                if line == "" or line.startswith("#"):
                    continue
                if "=" not in line:
                    report.fail("REQ-SKLAD-030", "config/env.example", lineno,
                                "Строка должна иметь вид KEY=", "KEY=", line[:60])
                    continue
                key, value = line.split("=", 1)
                if key != key.strip() or value != value.strip():
                    report.fail("REQ-SKLAD-030", "config/env.example", lineno,
                                "Пробелы вокруг = не допускаются", "KEY=", line[:60])
                if not KEY_RE.match(key):
                    report.fail("REQ-SKLAD-030", "config/env.example", lineno,
                                "Имя ключа должно соответствовать ^[A-Za-z_][A-Za-z0-9_]*$",
                                "KEY", key[:60])
                if value != "":
                    report.fail("REQ-SKLAD-030", "config/env.example", lineno,
                                "Значение ключа должно быть пустым", "пустое значение", "непустое значение")
                if key in seen:
                    report.fail("REQ-SKLAD-030", "config/env.example", lineno,
                                f"Ключ '{key}' указан повторно", "уникальные ключи", "дубль")
                seen.add(key)


# --------------------------------------------------------------------------
# Документация (REQ-SKLAD-026)
# --------------------------------------------------------------------------

def check_docs(report: Report) -> None:
    docs_dir = SKLAD_ROOT / "docs"
    if not docs_dir.is_dir():
        return
    md_files = sorted(p for p in docs_dir.rglob("*.md") if p.is_file())
    texts = [(p, read_text(p) or "") for p in md_files]

    has_start = False
    for path, text in texts:
        low = text.lower()
        if ("windows" in low and "macos" in low and "linux" in low
                and "как начать" in low and "терминал" in low and "ключ" in low):
            has_start = True
            break
    if not has_start:
        report.fail("REQ-SKLAD-026", "docs", None,
                    "Нет инструкции «как начать» для трёх систем (Windows, macOS, Linux)",
                    "инструкция с разделами для трёх ОС", "не найдена")

    has_dated_facts = any(DATE_RE.search(text) for _, text in texts)
    if not has_dated_facts:
        report.fail("REQ-SKLAD-026", "docs", None,
                    "Нет проверенных фактов с датой проверки",
                    "датированные факты (YYYY-MM-DD)", "дата не найдена")


# --------------------------------------------------------------------------
# Секреты и запрещённые файлы (REQ-SEC-015)
# --------------------------------------------------------------------------

ENV_ASSIGN_RE = re.compile(
    r"(?i)\b(?:" + "API" + r"_KEY|" + "TO" + r"KEN|" + "PASS" + r"WORD|" + "SEC" + r"RET)\s*=\s*\S+"
)
SECRET_PATTERNS = [
    (re.compile("gl" + r"pat-[A-Za-z0-9_-]{8,}"), "токен GitLab"),
    (re.compile("gh" + r"p_[A-Za-z0-9]{20,}"), "токен GitHub"),
    (re.compile(r"\b" + "sk" + r"-[A-Za-z0-9_-]{16,}"), "ключ sk-"),
    (re.compile("AK" + r"IA[0-9A-Z]{16}"), "ключ AKIA"),
    (re.compile(r"eyJ" + r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "JWT"),
    (re.compile("Bea" + r"rer\s+[A-Za-z0-9._-]{16,}"), "Bearer-токен"),
    (re.compile("-----BE" + r"GIN [A-Z ]*PRIVATE KEY-----"), "PEM-ключ"),
    (re.compile(r"[A-Za-z0-9._%+-]{1,64}:" + r"[^/\s:@]{1,64}@" + r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
     "учётные данные в URL"),
]
KEYWORD_RE = re.compile(r"(?i)(?:^|[^A-Za-z])(token|key|secret|password|passwd)(?:[^A-Za-z]|$)")
HIGH_ENTROPY_RE = re.compile(r"[A-Za-z0-9+/=_-]{32,}")


def _looks_high_entropy(candidate: str) -> bool:
    classes = sum(
        bool(re.search(pattern, candidate))
        for pattern in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[+/=_-]")
    )
    return len(candidate) >= 32 and classes >= 3


def check_secrets(report: Report) -> None:
    for path in iter_files(SKLAD_ROOT):
        relpath = rel(path)
        name = path.name
        ext = path.suffix.lower()
        if name == ".env" or name.startswith(".env."):
            report.fail("REQ-SEC-015", relpath, None,
                        "Запрещённый файл .env в складе", "файлов .env нет", ".env присутствует")
            continue
        parts = path.relative_to(SKLAD_ROOT).parts
        if ".local" in parts or ".cache" in parts:
            report.fail("REQ-SEC-015", relpath, None,
                        "Запрещённая папка .local/.cache в складе", "папки отсутствуют", "папка есть")
            continue
        if ext in FORBIDDEN_EXTENSIONS:
            report.fail("REQ-SEC-015", relpath, None,
                        f"Запрещённый файл ключа/сертификата ({ext})", "файлов нет", "файл есть")
            continue

        text = read_text(path)
        if text is None:
            continue  # бинарные файлы не сканируются
        for lineno, line in enumerate(text.splitlines(), start=1):
            flagged = False
            if relpath != "config/env.example" and ENV_ASSIGN_RE.search(line):
                report.fail("REQ-SEC-015", relpath, lineno,
                            "Литеральное значение секрета в присваивании (значение не выводится)",
                            "значений секретов нет", "найдено присваивание с непустым значением")
                flagged = True
            for pattern, title in SECRET_PATTERNS:
                if pattern.search(line):
                    report.fail("REQ-SEC-015", relpath, lineno,
                                f"Обнаружен литеральный секрет: {title} (значение не выводится)",
                                "секретов нет", title)
                    flagged = True
            if not flagged and KEYWORD_RE.search(line):
                for candidate in HIGH_ENTROPY_RE.findall(line):
                    if _looks_high_entropy(candidate):
                        report.fail("REQ-SEC-015", relpath, lineno,
                                    "Высокоэнтропийная строка рядом со словом token/key/secret/password "
                                    "(значение не выводится)",
                                    "секретов нет", "похоже на секрет")
                        break


# --------------------------------------------------------------------------
# Запускаемость (REQ-SKLAD-025)
# --------------------------------------------------------------------------

def check_runnability(report: Report) -> None:
    # Компиляция всех Python-файлов склада.
    for path in iter_files(SKLAD_ROOT):
        if path.suffix != ".py":
            continue
        text = read_text(path)
        if text is None:
            continue
        try:
            compile(text, str(path), "exec")
        except SyntaxError as exc:
            report.fail("REQ-SKLAD-025", rel(path), exc.lineno,
                        f"Ошибка компиляции Python: {exc.msg}", "компилируется", "ошибка")

    # Импорт tools/qa.py и install.py без побочных эффектов.
    for relpath, mod_name in (("tools/qa.py", "_qa_smoke_import"), ("install.py", "_install_smoke_import")):
        path = SKLAD_ROOT / relpath
        if path.is_file():
            try:
                spec = importlib.util.spec_from_file_location(mod_name, path)
                module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
                spec.loader.exec_module(module)  # type: ignore[union-attr]
            except Exception as exc:  # noqa: BLE001
                report.fail("REQ-SKLAD-025", relpath, None,
                            f"Ошибка импорта Python-файла: {exc}", "импортируется", "ошибка импорта")

    # Дымовой запуск qa через bin-файл своей ОС.
    if os.name == "nt":
        cmd = ["cmd", "/c", str(SKLAD_ROOT / "bin" / "qa.cmd"), "--help"]
        qa_rel = "bin/qa.cmd"
    else:
        qa_bin = SKLAD_ROOT / "bin" / "qa"
        if not os.access(qa_bin, os.X_OK):
            report.fail("REQ-XPLAT-002", "bin/qa", None,
                        "Файл bin/qa не исполняемый на macOS/Linux", "права на исполнение", "нет прав")
        cmd = [str(qa_bin), "--help"]
        qa_rel = "bin/qa"
    try:
        proc = subprocess.run(cmd, cwd=str(SKLAD_ROOT), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60)
        if proc.returncode != 0:
            report.fail("REQ-SKLAD-025", qa_rel, None,
                        "Дымовой запуск qa завершился ошибкой",
                        "код возврата 0", f"код {proc.returncode}")
    except (OSError, subprocess.SubprocessError) as exc:
        report.fail("REQ-SKLAD-025", qa_rel, None,
                    f"Дымовой запуск qa не выполнен: {exc}", "успешный запуск", "ошибка запуска")

    # Smoke установки во временный стол с прохождением verify (без сети и ключей).
    install_py = SKLAD_ROOT / "install.py"
    if install_py.is_file():
        with tempfile.TemporaryDirectory(prefix="qa_smoke_") as tmp:
            desk = Path(tmp) / "desktop"
            try:
                proc = subprocess.run(
                    [sys.executable, str(install_py), "--project", "smoke",
                     "--testops", "1", "--path", str(desk), "--yes"],
                    cwd=tmp, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=120,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                report.fail("REQ-SKLAD-025", "install.py", None,
                            f"Smoke установки не запущен: {exc}", "установка выполняется", "ошибка запуска")
            else:
                project_dir = desk / "smoke"
                if proc.returncode != 0:
                    report.fail("REQ-SKLAD-025", "install.py", None,
                                "Smoke установки во временный стол завершился ошибкой",
                                "код возврата 0", f"код {proc.returncode}")
                else:
                    for expected in (
                        "AGENTS.md", "opencode.json", "VERSIONS", ".env", "docs/project.md",
                        ".local/VERSIONS", ".local/skills", ".local/tools",
                        ".local/agents", ".local/processes", "skills", "tools",
                        "agents", "processes",
                    ):
                        if not (project_dir / expected).exists():
                            report.fail("REQ-SKLAD-025", f"install.py -> desktop/smoke/{expected}", None,
                                        "Установщик не создал обязательный элемент стола",
                                        "элемент создан", "элемент отсутствует")
                    if (desk / "storage").exists():
                        report.fail("REQ-SKLAD-025", "install.py -> desktop/storage", None,
                                    "Выданная копия склада не должна создаваться на столе",
                                    "копии склада нет", "копия создана")
                    verify_proc = subprocess.run(
                        [sys.executable, str(install_py), "--verify", str(project_dir),
                         "--sklad", str(SKLAD_ROOT)],
                        cwd=str(project_dir), capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=120,
                    )
                    if verify_proc.returncode != 0:
                        report.fail("REQ-SKLAD-025", "install.py --verify", None,
                                    "verify не проходит на свежесозданном столе",
                                    "код возврата 0", f"код {verify_proc.returncode}")


# --------------------------------------------------------------------------
# Рабочий контур задачи: волна 2 (REQ-BOOT, REQ-SKILL, REQ-TOOL, REQ-RUN, REQ-AGENT)
# --------------------------------------------------------------------------

AGENT_TEMPLATE_PHRASES = (
    "Помощник открыт не из корня папки проекта",
    "Склад не найден. Обратитесь к владельцам склада (роль `Maintainer`)",
    "Рантайм процессов недоступен:",
    "Не найдена зависимость",
    "Памятка для задачи не найдена в проекте и на складе",
    "Процесс `<имя>` не найден в `.local`, проекте или на складе",
    "Агент `<имя>` не найден в `.local`, проекте или на складе",
    "Правило проекта противоречит общему запрету склада",
    "Нужного правила нет ни в проекте, ни на складе",
)

AGENT_BEHAVIOR_PHRASES = (
    ("REQ-BOOT-001", "Свои настройки (`opencode.json` проекта): кто ты и что разрешено — всегда"),
    ("REQ-BOOT-002", "`AGENTS.md` текущего проекта — OpenCode загружает его сам из папки запуска"),
    ("REQ-BOOT-005", "только тогда, когда задача совпала"),
    ("REQ-BOOT-007", "Не удерживай весь контекст сразу"),
    ("REQ-BOOT-008", "`../../storage/AGENTS.md` относительно папки проекта"),
    ("REQ-BOOT-009", "только названия и описания"),
    ("REQ-BOOT-010", "при каждом запуске и по просьбе человека"),
    ("REQ-BOOT-011", "Рантайм процессов получает список агентов и процессов трёх уровней"),
    ("REQ-SKILL-006", "Памятка противоречит правилам — действуют правила."),
    ("REQ-SKILL-013", "Доработка облачной памятки начинается в `.local/skills/my-<имя>` и публикуется через PR"),
    ("REQ-SKILL-015", "хранить в `.local/skills` личную копию облачной памятки под облачным именем без приписки `my-` запрещено"),
    ("REQ-SKILL-016", "При поиске памятки помощник проверяет уровни в порядке: личные (`.local/skills`), затем проектные (`skills/` проекта), затем складские (`storage/skills`)"),
    ("REQ-SKILL-018", "Изменённая копия облачного актива называется `my-<имя>` и имеет приоритет при поиске."),
    ("REQ-TOOL-001", "Инструмент выполняет одно действие и не знает, зачем его вызвали."),
    ("REQ-TOOL-002", "Инструменты бывают двух видов: собственные (`tools`) и готовые действия внешней системы (MCP)."),
    ("REQ-TOOL-003", "О собственном инструменте помощник узнаёт только из памятки"),
    ("REQ-TOOL-004", "Прежде чем создавать собственный инструмент, проверь, есть ли готовое действие"),
    ("REQ-TOOL-005", "порядок действий всё равно задаёт памятка"),
    ("REQ-TOOL-010", "фиксируются в `docs` склада с датой проверки"),
    ("REQ-TOOL-011", "инварианты"),
    ("REQ-RUN-001", "через переходник `qa <действие>` или готовые действия MCP"),
    ("REQ-RUN-012", "Если памятка проекта не найдена, помощник останавливается и сообщает человеку."),
    ("REQ-RUN-019", "Запускать `git`, `pytest`, линтеры"),
    ("REQ-AGENT-001", "Тестировщик ставит задачу в чат помощника, открытого в корне папки проекта"),
    ("REQ-AGENT-002", "читает правила (проект и склад), сверяет облачные версии и выбирает памятку"),
    ("REQ-AGENT-003", "В конце верни тестировщику результат: ссылки на кейсы, прогоны или отчёты и краткую сводку."),
    ("REQ-AGENT-008", "Если не хватает данных для кейса (счёт, сумма, реквизит), помощник спрашивает человека и не придумывает данные."),
    ("REQ-AGENT-009", "Правило проекта противоречит общему запрету"),
    ("REQ-AGENT-010", "Нужного правила нет ни в проекте, ни на складе"),
    ("REQ-AGENT-011", "Выдумывать данные, ожидаемые результаты и идентификаторы"),
    ("REQ-AGENT-012", "Создавать тест-кейс без тега задачи и основания"),
    ("REQ-AGENT-017", "Сообщение об остановке передаёт человеку причину и что сделать."),
    ("REQ-AGENT-020", "Переносить в облако (склад или облако проекта) `AGENTS.md` стола, `.env`, `.cache`, `docs`, `.local`"),
    ("REQ-AGENT-022", "распространяются на всех агентов процесса"),
    ("REQ-AGENT-024", "причина + что сделать, без секретов"),
    ("REQ-AGENT-025", "совместимые с ними"),
)


def check_wave2(report: Report) -> None:
    agents_path = SKLAD_ROOT / "AGENTS.md"
    agents_text = read_text(agents_path) or ""
    for phrase in AGENT_TEMPLATE_PHRASES:
        if phrase not in agents_text:
            report.fail("REQ-AGENT-023", "AGENTS.md", None,
                        "Нет обязательного шаблона критичного сообщения",
                        phrase, "шаблон не найден")
    for check_id, phrase in AGENT_BEHAVIOR_PHRASES:
        if phrase not in agents_text:
            report.fail(check_id, "AGENTS.md", None,
                        "Не зафиксировано правило поведения помощника (волна 2)",
                        phrase, "правило не найдено")

    tpl_path = SKLAD_ROOT / "opencode.template.jsonc"
    if tpl_path.is_file():
        try:
            data = load_jsonc(read_text(tpl_path) or "")
        except Exception:  # noqa: BLE001
            data = None
        if isinstance(data, dict):
            expected_skills = {
                "local": ".local/skills",
                "project": "skills",
                "sklad": "../../storage/skills",
            }
            if data.get("skills") != expected_skills:
                report.fail("REQ-SKILL-017", "opencode.template.jsonc", None,
                            "Поля skills должны задавать три уровня памяток",
                            str(expected_skills), str(data.get("skills")))

    howto_path = SKLAD_ROOT / "docs" / "how-to-start.md"
    howto = read_text(howto_path) or ""
    for command, check_id in (
        (r"..\..\storage\bin\qa.cmd", "REQ-RUN-015"),
        ("../../storage/bin/qa", "REQ-RUN-016"),
    ):
        if command not in howto:
            report.fail(check_id, "docs/how-to-start.md", None,
                        "Не указана команда запуска переходника от корня папки проекта",
                        command, "команда не найдена")

    facts_path = SKLAD_ROOT / "docs" / "verified-facts.md"
    facts = read_text(facts_path) or ""
    if "Возможности внешних систем" not in facts or not DATE_RE.search(facts):
        report.fail("REQ-TOOL-010", "docs/verified-facts.md", None,
                    "Возможности внешних систем не зафиксированы в docs с датой проверки",
                    "раздел о внешних системах с датой проверки", "не найдено")


def _write_test_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _make_test_project(base_desktop: Path, name: str) -> Path:
    project = base_desktop / name
    for rel in (".local/tools", ".local/skills", "tools", "skills", "docs"):
        (project / rel).mkdir(parents=True, exist_ok=True)
    _write_test_file(project / "AGENTS.md", "# AGENTS.md — тестовый проект\n")
    _write_test_file(project / "opencode.json", "{}\n")
    return project


def _run_qa(qa_py: Path, cwd: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(qa_py), *args],
        cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )


def check_qa_adapter(report: Report) -> None:
    qa_src = SKLAD_ROOT / "tools" / "qa.py"
    if not qa_src.is_file():
        return
    qa_code = read_text(qa_src) or ""

    with tempfile.TemporaryDirectory(prefix="qa_wave2_") as tmp_str:
        tmp = Path(tmp_str)
        storage = tmp / "storage"
        _write_test_file(storage / "AGENTS.md", "# storage\n")
        _write_test_file(storage / "VERSION", "0.1.0\n")
        qa_py = storage / "tools" / "qa.py"
        _write_test_file(qa_py, qa_code)

        desk = tmp / "desktop"
        project = _make_test_project(desk, "proj")

        def add_tool(base: Path, action: str, level: str) -> Path:
            target = base / "tools" / action / "run.py"
            _write_test_file(target, f"print({level!r})\n")
            return target

        # Инструменты на трёх уровнях (REQ-RUN-017).
        add_tool(project / ".local", "onlylocal", "local")
        add_tool(project, "onlyproject", "project")
        add_tool(storage, "onlystorage", "storage")
        local_same = add_tool(project / ".local", "same", "local")
        project_same = add_tool(project, "same", "project")
        add_tool(storage, "same", "storage")

        for action, expected in (("onlylocal", "local"), ("onlyproject", "project"),
                                 ("onlystorage", "storage"), ("same", "local")):
            proc = _run_qa(qa_py, project, [action])
            if proc.returncode != 0 or proc.stdout.strip() != expected:
                report.fail("REQ-RUN-017", "tools/qa.py", None,
                            f"Неверный выбор уровня инструмента для '{action}'",
                            expected, proc.stdout.strip() or proc.stderr.strip())

        if local_same.is_file():
            shutil.rmtree(local_same.parent)
        proc = _run_qa(qa_py, project, ["same"])
        if proc.returncode != 0 or proc.stdout.strip() != "project":
            report.fail("REQ-RUN-017", "tools/qa.py", None,
                        "При отсутствии инструмента в .local/tools не выбран проектный уровень",
                        "project", proc.stdout.strip() or proc.stderr.strip())
        if project_same.is_file():
            shutil.rmtree(project_same.parent)
        proc = _run_qa(qa_py, project, ["same"])
        if proc.returncode != 0 or proc.stdout.strip() != "storage":
            report.fail("REQ-RUN-017", "tools/qa.py", None,
                        "При отсутствии инструмента в проекте не выбран складской уровень",
                        "storage", proc.stdout.strip() or proc.stderr.strip())

        # Запуск не из корня проекта: понятная остановка (REQ-RUN-008).
        proc = _run_qa(qa_py, project / "docs", ["onlylocal"])
        if proc.returncode == 0 or "Помощник открыт не из корня папки проекта" not in proc.stderr:
            report.fail("REQ-RUN-008", "tools/qa.py", None,
                        "Переходник не остановился при запуске не из корня проекта",
                        "понятная остановка с указанием папки", proc.stderr.strip()[:200])

        # Запуск из корня стола desktop: подсказка — реальная папка проекта, не литерал.
        proc = _run_qa(qa_py, desk, ["onlylocal"])
        expected_tail = f"{os.sep}desktop{os.sep}{project.name}"
        if proc.returncode == 0 or expected_tail not in proc.stderr:
            report.fail("REQ-RUN-008", "tools/qa.py", None,
                        "При запуске из корня desktop сообщение не указывает реальную папку проекта",
                        expected_tail, proc.stderr.strip()[:200])

        # Имя действия записывается строчными буквами (REQ-TOOL-009).
        proc = _run_qa(qa_py, project, ["BadName"])
        if proc.returncode == 0 or "строчными" not in proc.stderr:
            report.fail("REQ-TOOL-009", "tools/qa.py", None,
                        "Переходник не проверяет форму имени действия",
                        "отказ для имени не в нижнем регистре", proc.stderr.strip()[:200])

        # Отсутствие точки входа инструмента (REQ-TOOL-011).
        (project / ".local" / "tools" / "empty").mkdir(parents=True, exist_ok=True)
        proc = _run_qa(qa_py, project, ["empty"])
        if proc.returncode == 0 or "точки входа" not in proc.stderr:
            report.fail("REQ-TOOL-011", "tools/qa.py", None,
                        "Переходник не сообщает об отсутствии точки входа инструмента",
                        "понятная ошибка о точке входа", proc.stderr.strip()[:200])

        # Нет склада рядом со столом: обязательное сообщение (REQ-RUN-018).
        other_qa = tmp / "other" / "qa.py"
        _write_test_file(other_qa, qa_code)
        base2 = tmp / "base2"
        project2 = _make_test_project(base2 / "desktop", "proj2")
        proc = _run_qa(other_qa, project2, ["anything"])
        if proc.returncode == 0 or (
            "Склад не найден. Обратитесь к владельцам склада (роль `Maintainer`)" not in proc.stderr
        ):
            report.fail("REQ-RUN-018", "tools/qa.py", None,
                        "Переходник не выдал обязательное сообщение при отсутствии склада",
                        "Склад не найден. Обратитесь к владельцам склада (роль `Maintainer`)",
                        proc.stderr.strip()[:200])

        # Живой инструмент check-env: инварианты формата и отсутствие значений в выводе.
        source_tool = SKLAD_ROOT / "tools" / "check-env"
        if source_tool.is_dir():
            shutil.copytree(source_tool, storage / "tools" / "check-env")
            secret_value = "super_secret_value_123"
            _write_test_file(project / ".env", f"TESTOPS_TOKEN={secret_value}\n")
            proc = _run_qa(qa_py, project, ["check-env"])
            combined = proc.stdout + proc.stderr
            if proc.returncode != 0 or "TESTOPS_TOKEN" not in proc.stdout or secret_value in combined:
                report.fail("REQ-TOOL-011", "tools/check-env", None,
                            "check-env не проверил корректный .env или вывел значение ключа",
                            "код 0, ключ в выводе, значения нет",
                            f"код {proc.returncode}; вывод: {combined.strip()[:160]}")
            _write_test_file(project / ".env", f"TESTOPS_TOKEN = {secret_value}\n")
            proc = _run_qa(qa_py, project, ["check-env"])
            combined = proc.stdout + proc.stderr
            if proc.returncode == 0 or secret_value in combined:
                report.fail("REQ-TOOL-011", "tools/check-env", None,
                            "check-env не отклонил некорректный .env или вывел значение ключа",
                            "ненулевой код и отсутствие значения",
                            f"код {proc.returncode}; вывод: {combined.strip()[:160]}")


def check_verify_wave2(report: Report) -> None:
    install_py = SKLAD_ROOT / "install.py"
    if not install_py.is_file():
        return
    with tempfile.TemporaryDirectory(prefix="verify_wave2_") as tmp_str:
        tmp = Path(tmp_str)
        desk = tmp / "desktop"
        try:
            proc = subprocess.run(
                [sys.executable, str(install_py), "--project", "verifyproj",
                 "--testops", "1", "--path", str(desk), "--yes"],
                cwd=tmp_str, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            report.fail("REQ-SKILL-017", "install.py", None,
                        f"Не удалось создать временный проект для verify: {exc}",
                        "проект создан", "ошибка")
            return
        if proc.returncode != 0:
            report.fail("REQ-SKILL-017", "install.py", None,
                        "Создание временного проекта для verify завершилось ошибкой",
                        "код возврата 0", f"код {proc.returncode}")
            return
        project = desk / "verifyproj"
        opencode_path = project / "opencode.json"
        original = read_text(opencode_path) or ""

        # verify должен требовать точные значения путей skills (REQ-SKILL-017).
        try:
            data = load_jsonc(original)
        except Exception:  # noqa: BLE001
            data = None
        if not isinstance(data, dict):
            report.fail("REQ-SKILL-017", "install.py", None,
                        "opencode.json временного проекта не разбирается", "JSON-объект", "ошибка")
        else:
            skills = data.get("skills")
            if not isinstance(skills, dict) or skills.get("local") != ".local/skills" \
                    or skills.get("project") != "skills":
                report.fail("REQ-SKILL-017", "install.py", None,
                            "Установщик записал неверные пути skills local/project",
                            ".local/skills и skills", str(skills))
            bad = dict(data)
            bad_skills = dict(skills) if isinstance(skills, dict) else {}
            bad_skills["sklad"] = "not-a-storage-path/skills"
            bad["skills"] = bad_skills
            _write_test_file(opencode_path, json.dumps(bad, ensure_ascii=False, indent=2) + "\n")
            vproc = subprocess.run(
                [sys.executable, str(install_py), "--verify", str(project),
                 "--sklad", str(SKLAD_ROOT)],
                cwd=str(project), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=120,
            )
            if vproc.returncode == 0 or "точные пути" not in vproc.stdout:
                report.fail("REQ-SKILL-017", "install.py", None,
                            "verify не отклонил неверный путь skills.sklad в opencode.json",
                            "провал verify с сообщением о точных путях",
                            (vproc.stdout + vproc.stderr).strip()[:200])
            _write_test_file(opencode_path, original)

        # verify должен ловить инструмент без памятки в .local/tools (REQ-TOOL-012).
        tool_dir = project / ".local" / "tools" / "noskill"
        _write_test_file(tool_dir / "run.py", "print('noskill')\n")
        vproc = subprocess.run(
            [sys.executable, str(install_py), "--verify", str(project),
             "--sklad", str(SKLAD_ROOT)],
            cwd=str(project), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120,
        )
        if vproc.returncode == 0 or "нет ссылающейся памятки" not in vproc.stdout:
            report.fail("REQ-TOOL-012", "install.py", None,
                        "verify не обнаружил инструмент .local/tools без ссылающейся памятки",
                        "провал verify с сообщением об отсутствии памятки",
                        (vproc.stdout + vproc.stderr).strip()[:200])


# --------------------------------------------------------------------------
# Проверки на PR против базы (REQ-MIGR-039, REQ-VER-008, REQ-VER-009)
# --------------------------------------------------------------------------

def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RunnerError(f"Не удалось запустить git: {exc}") from exc


def _parse_versions(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        m = VERSIONS_LINE_RE.match(line)
        if m:
            result[f"{m.group(1)}/{m.group(2)}"] = m.group(3)
    return result


def check_base(report: Report, base: str) -> None:
    if not (SKLAD_ROOT / ".git").exists():
        raise RunnerError("Режим --base требует git-репозиторий склада (.git не найден).")
    inside = _git(["rev-parse", "--is-inside-work-tree"], SKLAD_ROOT)
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        raise RunnerError("Режим --base требует git-репозиторий склада.")
    mb = _git(["merge-base", base, "HEAD"], SKLAD_ROOT)
    if mb.returncode != 0:
        raise RunnerError(f"Не удалось определить merge-base для '{base}': {mb.stderr.strip()}")
    merge_base = mb.stdout.strip()

    diff = _git(["diff", "--name-status", "-M", f"{merge_base}...HEAD"], SKLAD_ROOT)
    if diff.returncode != 0:
        raise RunnerError(f"git diff завершился ошибкой: {diff.stderr.strip()}")
    changes: list[tuple[str, str, str]] = []
    for line in diff.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].startswith("R") and len(parts) >= 3:
            changes.append((parts[0], parts[1], parts[2]))
        elif len(parts) >= 2:
            changes.append((parts[0], parts[1], ""))
    if not changes:
        report.fail("REQ-MIGR-038", ".", None, "Пустой diff: изменений нет",
                    "непустой diff", "изменений нет")
        return

    # VERSION строго больше версии из merge-base.
    current_version_text = read_text(SKLAD_ROOT / "VERSION") or ""
    base_version_proc = _git(["show", f"{merge_base}:VERSION"], SKLAD_ROOT)
    if base_version_proc.returncode == 0:
        base_version = base_version_proc.stdout.strip()
        cur_m = VERSION_RE.match(current_version_text.strip())
        base_m = VERSION_RE.match(base_version)
        if cur_m and base_m:
            cur_t = tuple(int(x) for x in cur_m.groups())
            base_t = tuple(int(x) for x in base_m.groups())
            if cur_t <= base_t:
                report.fail("REQ-VER-008", "VERSION", 1,
                            "VERSION в PR должен быть строго больше версии из merge-base",
                            f"> {base_version}", current_version_text.strip())

    # VERSIONS: подъём версий изменённых активов.
    base_versions_proc = _git(["show", f"{merge_base}:VERSIONS"], SKLAD_ROOT)
    base_versions = _parse_versions(base_versions_proc.stdout) if base_versions_proc.returncode == 0 else {}
    current_versions_text = read_text(SKLAD_ROOT / "VERSIONS") or ""
    current_versions = _parse_versions(current_versions_text)

    current_folders: set[str] = set()
    for kind in KINDS:
        for folder in asset_dirs(kind):
            current_folders.add(f"{kind}/{folder.name}")

    changed_folders: set[str] = set()
    for status, path_a, path_b in changes:
        for path in (path_a, path_b):
            m = re.match(r"^(skills|tools|agents|processes)/([^/]+)/", path)
            if m:
                changed_folders.add(f"{m.group(1)}/{m.group(2)}")

    for key in sorted(current_folders - set(base_versions)):
        if current_versions.get(key) != "1":
            report.fail("REQ-MIGR-039", "VERSIONS", None,
                        f"Новый актив {key} должен иметь версию 1",
                        "1", current_versions.get(key, "нет записи"))
    for key in sorted(set(base_versions) - current_folders):
        if key in current_versions:
            report.fail("REQ-MIGR-039", "VERSIONS", None,
                        f"Удалённый актив {key} должен быть удалён из VERSIONS",
                        "записи нет", current_versions[key])
    for key in sorted(current_folders & set(base_versions)):
        before = int(base_versions[key])
        after_text = current_versions.get(key)
        if after_text is None:
            report.fail("REQ-MIGR-039", "VERSIONS", None,
                        f"Пропала запись VERSIONS для {key}", str(before), "записи нет")
            continue
        after = int(after_text)
        if key in changed_folders:
            if after <= before:
                report.fail("REQ-MIGR-039", "VERSIONS", None,
                            f"Версия изменённого актива {key} должна вырасти",
                            f"> {before}", str(after))
        elif after != before:
            report.fail("REQ-MIGR-039", "VERSIONS", None,
                        f"Версия неизменённого актива {key} не должна меняться",
                        str(before), str(after))


# --------------------------------------------------------------------------
# Запуск и отчёт
# --------------------------------------------------------------------------

def render_text(report: Report, base: str | None) -> str:
    lines: list[str] = []
    for finding in report.failures + report.warnings:
        prefix = "FAIL" if finding.severity == "FAIL" else "WARN"
        line = f"{prefix} {finding.id} {finding.path}"
        if finding.line is not None:
            line += f":{finding.line}"
        line += f" — {finding.reason}"
        if finding.expected or finding.got:
            line += f"; ожидалось: {finding.expected}; получено: {finding.got}"
        lines.append(line)
    lines.append(
        f"Итого: провалов {len(report.failures)}, предупреждений {len(report.warnings)}"
        + (f"; база: {base}" if base else "")
    )
    if not report.failures:
        lines.append("Проверка склада пройдена.")
    return "\n".join(lines)


def render_json(report: Report, base: str | None) -> str:
    def to_dict(f: Finding) -> dict:
        return {
            "id": f.id,
            "path": f.path,
            "line": f.line,
            "reason": f.reason,
            "expected": f.expected,
            "got": f.got,
            "severity": f.severity,
        }

    payload = {
        "ok": len(report.failures) == 0,
        "base": base,
        "failures": [to_dict(f) for f in report.failures],
        "warnings": [to_dict(f) for f in report.warnings],
        "summary": {
            "failures": len(report.failures),
            "warnings": len(report.warnings),
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Самопроверка склада storage (офлайн, без внешних зависимостей).")
    parser.add_argument("--base", metavar="REF", help="база для diff-проверок VERSION/VERSIONS (PR)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="вывести отчёт в JSON")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not SKLAD_ROOT.is_dir():
        print("tests/run.py: не найден корень склада", file=sys.stderr)
        return 2

    report = Report()
    try:
        check_structure(report)
        check_names(report)
        check_assets(report)
        check_skill_paths(report)
        check_templates(report)
        check_docs(report)
        check_secrets(report)
        check_runnability(report)
        check_wave2(report)
        check_qa_adapter(report)
        check_verify_wave2(report)
        if args.base:
            check_base(report, args.base)
    except RunnerError as exc:
        print(f"tests/run.py: ошибка запуска/окружения: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"tests/run.py: внутренняя ошибка запуска: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(render_json(report, args.base))
    else:
        print(render_text(report, args.base))
    return 1 if report.failures else 0


if __name__ == "__main__":
    sys.exit(main())
