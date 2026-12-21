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
import hashlib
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
    r"^(skills|tools|agents|processes|mcp)/([a-z0-9][a-z0-9_-]*) ([1-9]\d*)$"
)
KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
KINDS = ("skills", "tools", "agents", "processes", "mcp")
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
REQUIRED_DIRS = ("skills", "tools", "agents", "processes", "mcp", "docs", "tests")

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
                report.fail("REQ-SKLAD-042" if kind == "mcp" else "REQ-SKLAD-031", relpath, None,
                            "На складе запрещены имена активов с префиксом my-",
                            "имя без my-", name)
            if len(name) < 1 or len(name) > 40 or not NAME_RE.match(name):
                report.fail("REQ-SKLAD-042" if kind == "mcp" else "REQ-SKLAD-031", relpath, None,
                            "Имя папки актива не соответствует форме ^[a-z0-9][a-z0-9_-]*$ (длина 1-40)",
                            "строчные латинские буквы, цифры, _ и -", name)
            names_by_kind[kind].add(name)

    owners: dict[str, set[str]] = {}
    for kind, names in names_by_kind.items():
        for name in names:
            owners.setdefault(name, set()).add(kind)
    for name, kinds in sorted(owners.items()):
        if len(kinds) > 1:
            report.warn("REQ-SKLAD-042" if "mcp" in kinds else "REQ-SKLAD-034", name, None,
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

    # MCP-описания: mcp/<имя>/mcp.json с полями name, url, tokenEnv (REQ-SKLAD-040, 043, REQ-SEC-023).
    for folder in asset_dirs("mcp"):
        relpath = f"mcp/{folder.name}/mcp.json"
        manifest = folder / "mcp.json"
        if not manifest.is_file():
            report.fail("REQ-SKLAD-040", f"mcp/{folder.name}", None,
                        "В папке MCP-описания нет mcp.json", "mcp.json", "файл отсутствует")
            continue
        text = read_text(manifest)
        if text is None:
            report.fail("REQ-SKLAD-040", relpath, None,
                        "mcp.json не читается как UTF-8", "UTF-8", "ошибка чтения")
            continue
        try:
            data = json.loads(text)
        except Exception as exc:  # noqa: BLE001
            report.fail("REQ-SKLAD-040", relpath, None,
                        "mcp.json не разбирается как JSON", "JSON-объект", str(exc))
            continue
        if not isinstance(data, dict):
            report.fail("REQ-SKLAD-040", relpath, None,
                        "mcp.json должен быть JSON-объектом", "объект", type(data).__name__)
            continue
        required_fields = {"name", "url", "tokenEnv"}
        extra = set(data) - required_fields
        missing = required_fields - set(data)
        if extra:
            report.fail("REQ-SKLAD-040", relpath, None,
                        "MCP-описание содержит лишние поля: " + ", ".join(sorted(extra)),
                        "только name, url, tokenEnv", ", ".join(sorted(extra)))
        if missing:
            report.fail("REQ-SKLAD-040", relpath, None,
                        "MCP-описание не содержит обязательных полей: " + ", ".join(sorted(missing)),
                        "name, url, tokenEnv", "поля отсутствуют")
        if data.get("name") != folder.name:
            report.fail("REQ-SKLAD-040", relpath, None,
                        "Поле name не совпадает с именем папки MCP-описания",
                        folder.name, str(data.get("name"))[:80])
        url = data.get("url")
        if not isinstance(url, str) or not url.strip():
            report.fail("REQ-SKLAD-040", relpath, None,
                        "Поле url должно быть непустым адресом", "непустой адрес", "пусто/не строка")
        elif "://" in url and "@" in url.split("://", 1)[1].split("/", 1)[0]:
            report.fail("REQ-SEC-023", relpath, None,
                        "MCP-описание содержит учётные данные в адресе",
                        "адрес без учётных данных", "учётные данные в адресе")
        token_env = data.get("tokenEnv")
        if not isinstance(token_env, str) or not KEY_RE.match(token_env):
            report.fail("REQ-SKLAD-040", relpath, None,
                        "Поле tokenEnv должно быть именем переменной по форме ^[A-Za-z_][A-Za-z0-9_]*$",
                        "имя переменной токена", "неверное имя переменной")
        # Литеральные секреты в mcp.json (REQ-SEC-023): значения не выводятся.
        for lineno, line in enumerate(text.splitlines(), start=1):
            if ENV_ASSIGN_RE.search(line):
                report.fail("REQ-SEC-023", relpath, lineno,
                            "Литеральное значение секрета в MCP-описании (значение не выводится)",
                            "только имя переменной токена", "найдено присваивание с непустым значением")
            for pattern, title in SECRET_PATTERNS:
                if pattern.search(line):
                    report.fail("REQ-SEC-023", relpath, lineno,
                                f"Обнаружен литеральный секрет в MCP-описании: {title} (значение не выводится)",
                                "секретов нет", title)
                    break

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
                     "--path", str(desk), "--yes"],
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
                        ".local/agents", ".local/processes", ".local/mcp",
                        "skills", "tools", "agents", "processes", "mcp",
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
                 "--path", str(desk), "--yes"],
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
# Волна 3: поставка, версии и обслуживание
# (REQ-VER, REQ-SYNC, REQ-INST, REQ-PROJ, REQ-VERIFY)
# --------------------------------------------------------------------------

WAVE3_AGENT_PHRASES = (
    ("REQ-VER-005", "Любое принятое изменение склада влечёт новый номер версии"),
    ("REQ-SYNC-013", "Синхронизация никогда не выполняется молча"),
    ("REQ-SYNC-017", "слиянием (merge)"),
    ("REQ-SYNC-018", "не выбирай сторону сам"),
    ("REQ-SYNC-020", "отдельную git-ветку и PR"),
    ("REQ-SYNC-021", "отдельную ветку не создаёт"),
    ("REQ-SYNC-022", "копия для отката"),
    ("REQ-INST-023", "«Установить», «Новый проект», «Предложить на склад», «Проверить»"),
    ("REQ-SYNC-025", "Локальный номер в `.local/VERSIONS` растёт автоматически при каждом локальном изменении"),
    ("REQ-SYNC-026", "первое число записи становится равным версии облака, по которой было предложение, второе не меняется"),
    ("REQ-SYNC-027", "Обнаружение локального изменения само по себе не повод задавать вопрос о синхронизации или предлагать публикацию"),
)

WAVE4_AGENT_PHRASES = (
    ("REQ-MIGR-047", "Переезд на склад односторонний: только с рабочего стола на склад"),
    ("REQ-MIGR-047", "переносятся личные активы пяти видов — памятки, инструменты, агенты, процессы и MCP-описания"),
    ("REQ-MIGR-002", "выбрать из списка, что предлагает → написать одну строку «зачем» → посмотреть результат проверок → получить ссылку «отправлено, статус смотреть здесь»"),
    ("REQ-MIGR-046", "помощник сам создаёт отдельную ветку, коммит и запрос на слияние (merge request)"),
    ("REQ-MIGR-046", "запрета произносить слова «ветка», «коммит», «слияние» для помощника нет"),
    ("REQ-MIGR-029", "Никогда не переносятся в облако `AGENTS.md` стола, `.env`, `.cache`, `docs`, `.local` целиком"),
    ("REQ-MIGR-010", "прямое редактирование облачной памятки запрещено"),
    ("REQ-MIGR-031", "Если PR отклонён, скопированная в цель папка удаляется, локальная копия в `.local` остаётся"),
    ("REQ-MIGR-032", "папки нет — процесс завершён; хеши всей папки совпадают — удалить локальную копию; хеши расходятся — показать справку об изменениях"),
    ("REQ-MIGR-043", "«Опубликовать оставшиеся локальные изменения в облако?»"),
    ("REQ-MIGR-044", "записывается `<N>-1`, где `N` — версия согласованного PR, `1` — базовая локальная версия"),
    ("REQ-MIGR-045", "сначала обрабатывается решение по PR (вопрос об оставшихся локальных изменениях), а проверка облачных версий с вопросом о синхронизации выполняется отдельно"),
    ("REQ-MIGR-034", "Облачное имя принадлежит облаку (складу или рабочему столу `desktop`); локальная изменённая копия в `.local` носит имя `my-<имя>`"),
    ("REQ-MIGR-036", "PR на имя, уже занятое в этом облаке, считается изменением существующего объекта с подъёмом версии; создание дубля имени не допускается"),
    ("REQ-MIGR-024", "Имя актива равно имени его папки строчными буквами"),
    ("REQ-MIGR-035", "При приёме PR машина проверяет отсутствие секретов и запрещённых файлов, формат имён и подъём номера версии в `VERSIONS`"),
    ("REQ-MIGR-035", "человек проверяет наличие описания (зачем нужен и что делает) и обновление памятки, ссылающейся на инструмент"),
    ("REQ-MIGR-016", "Правила доработки общих инструментов распространяются на памятки, агентов, процессы и MCP-описания"),
    ("REQ-MIGR-041", "Предложить PR может любой, у кого есть доступ к репозиторию; merge в склад согласует только `Maintainer`, в репозиторий рабочего стола `desktop` — тестировщики проекта"),
    ("REQ-MIGR-038", "Основная ветка защищена, прямой push запрещён; merge разрешён только при зелёных обязательных проверках CI и одобрении `Maintainer`"),
    ("REQ-MIGR-039", "Сравнение идёт с merge-base через `git diff --name-status BASE...HEAD`"),
    ("REQ-MIGR-042", "`FAIL <ID> <путь>:<строка> — причина`"),
    ("REQ-MIGR-042", "Коды возврата: 0 — успех, 1 — провал проверок, 2 — ошибка запуска/окружения"),
)


def _snapshot_tree(root: Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    result: dict[str, str] = {}
    for path in iter_files(root):
        try:
            data = path.read_bytes()
        except OSError:
            data = b"<unreadable>"
        result[path.relative_to(root).as_posix()] = hashlib.sha256(data).hexdigest()
    return result


def check_wave3_schema(report: Report) -> None:
    """REQ-VER-001, REQ-VER-005, REQ-VER-011: VERSION только в корне, правила в AGENTS."""
    for path in iter_files(SKLAD_ROOT):
        relpath = rel(path)
        if relpath in ("VERSION", "VERSIONS"):
            continue
        if path.name in ("VERSION", "VERSIONS") or path.name.upper().startswith(("VERSION.", "VERSIONS.")):
            report.fail("REQ-VER-001", relpath, None,
                        "Номер версии склада должен храниться только в файле VERSION в корне",
                        "только VERSION в корне", path.name)

    agents_text = read_text(SKLAD_ROOT / "AGENTS.md") or ""
    for check_id, phrase in WAVE3_AGENT_PHRASES:
        if phrase not in agents_text:
            report.fail(check_id, "AGENTS.md", None,
                        "Не зафиксировано правило волны 3", phrase, "правило не найдено")

    howto = read_text(SKLAD_ROOT / "docs" / "how-to-start.md") or ""
    for action in ("Установить", "Новый проект", "Предложить на склад", "Проверить"):
        if action not in howto:
            report.fail("REQ-INST-023", "docs/how-to-start.md", None,
                        "Не описано действие установщика на русском языке",
                        action, "действие не найдено")


def _run_installer(install_py: Path, args: list[str], cwd: Path,
                   stdin_devnull: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(install_py), *args],
        cwd=str(cwd), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
        stdin=subprocess.DEVNULL if stdin_devnull else None,
    )


def check_wave3_install(report: Report) -> None:
    """REQ-INST-*, REQ-PROJ-*, REQ-VERIFY-*: действия установщика и verify."""
    install_src = SKLAD_ROOT / "install.py"
    if not install_src.is_file():
        return
    with tempfile.TemporaryDirectory(prefix="qa_wave3_install_") as tmp_str:
        tmp = Path(tmp_str)
        storage = tmp / "storage"
        try:
            shutil.copytree(
                SKLAD_ROOT, storage,
                ignore=shutil.ignore_patterns(".git", "__pycache__", ".local", ".cache"),
            )
        except OSError as exc:
            report.fail("REQ-INST-016", "install.py", None,
                        f"Не удалось подготовить временный склад: {exc}", "склад скопирован", "ошибка")
            return
        install_py = storage / "install.py"
        desk = tmp / "desktop"

        # Действия установщика объявлены на русском языке (REQ-INST-023).
        help_proc = _run_installer(install_py, ["--help"], tmp)
        for action in ("Установить", "Новый проект", "Предложить на склад", "Проверить"):
            if action not in help_proc.stdout:
                report.fail("REQ-INST-023", "install.py", None,
                            "В справке установщика нет названия действия", action, "не найдено")

        # Действие «Установить»: порядок сообщений, структура и самопроверка (REQ-INST-016, 017, 019-021).
        proc = _run_installer(
            install_py,
            ["--action", "Установить", "--project", "p1",
             "--path", str(desk), "--yes"],
            storage,
        )
        out = proc.stdout + proc.stderr
        if proc.returncode != 0:
            report.fail("REQ-INST-016", "install.py", None,
                        "Действие «Установить» завершилось ошибкой",
                        "код 0", f"код {proc.returncode}: {out.strip()[:200]}")
            return
        for phrase in ("Скачиваю склад…", "Готово. Откройте папку"):
            if phrase not in out:
                report.fail("REQ-INST-010", "install.py", None,
                            "Установщик не вывел обязательное сообщение", phrase, "не найдено")
        # Вопросы о номере проекта в TestOps и папке рабочего стола не задаются (REQ-INST-026).
        src_text = read_text(install_src) or ""
        if "--testops" in help_proc.stdout or "Номер проекта в TestOps" in src_text:
            report.fail("REQ-INST-026", "install.py", None,
                        "Установщик всё ещё запрашивает номер проекта в TestOps",
                        "один вопрос: название проекта", "найден вопрос TestOps")
        if '_ask("Папка рабочего стола' in src_text:
            report.fail("REQ-INST-026", "install.py", None,
                        "Установщик всё ещё спрашивает папку рабочего стола",
                        "один вопрос: название проекта", "найден вопрос о папке рабочего стола")
        p1 = desk / "p1"
        for relpath in ("AGENTS.md", "docs/project.md"):
            if "TestOps" in (read_text(p1 / relpath) or ""):
                report.fail("REQ-INST-026", f"desktop/p1/{relpath}", None,
                            "Шаблон проекта содержит номер проекта в TestOps",
                            "номер в TestOps не запрашивается", "найдено поле TestOps")
        for relpath in ("skills", "tools", "agents", "processes", "mcp",
                        ".local/skills", ".local/tools", ".local/agents", ".local/processes", ".local/mcp",
                        ".local/VERSIONS", "docs", "VERSIONS", "AGENTS.md", ".env", "opencode.json"):
            if not (p1 / relpath).exists():
                report.fail("REQ-INST-017", f"desktop/p1/{relpath}", None,
                            "Установщик не создал обязательный элемент стола",
                            "элемент создан", "элемент отсутствует")
        if (desk / "storage").exists():
            report.fail("REQ-INST-017", "install.py", None,
                        "Выданная копия склада не должна создаваться рядом со столом",
                        "копии склада нет", "копия создана")
        try:
            opencode = load_jsonc(read_text(p1 / "opencode.json") or "")
        except Exception as exc:  # noqa: BLE001
            report.fail("REQ-INST-017", "desktop/p1/opencode.json", None,
                        f"opencode.json не разбирается: {exc}", "JSON", "ошибка")
        else:
            if not isinstance(opencode, dict):
                report.fail("REQ-INST-017", "desktop/p1/opencode.json", None,
                            "opencode.json должен быть объектом", "объект", "не объект")
            else:
                for block, paths in (
                    ("skills", {".local/skills", "skills", "../../storage/skills"}),
                    ("agents", {".local/agents", "agents", "../../storage/agents"}),
                    ("processes", {".local/processes", "processes", "../../storage/processes"}),
                ):
                    value = opencode.get(block)
                    if not isinstance(value, dict) or set(value.values()) != paths:
                        report.fail("REQ-INST-020", "desktop/p1/opencode.json", None,
                                    f"Блок {block} должен подключать активы трёх уровней",
                                    str(sorted(paths)), str(value))
                instructions = opencode.get("instructions")
                if not isinstance(instructions, list) or "../../storage/AGENTS.md" not in instructions:
                    report.fail("REQ-INST-017", "desktop/p1/opencode.json", None,
                                "instructions должен ссылаться на ../../storage/AGENTS.md",
                                "../../storage/AGENTS.md", str(instructions))
                mcp_block = opencode.get("mcp")
                if not isinstance(mcp_block, dict) or "testops" not in mcp_block:
                    report.fail("REQ-INST-024", "desktop/p1/opencode.json", None,
                                "Блок mcp должен быть сформирован из MCP-описаний трёх уровней (склад: testops)",
                                "testops из storage/mcp", str(mcp_block))
                elif mcp_block.get("testops") != {"url": "https://testops.example.com/mcp", "tokenEnv": "TESTOPS_TOKEN"}:
                    report.fail("REQ-INST-024", "desktop/p1/opencode.json", None,
                                "Блок mcp содержит неверные поля MCP-описания testops",
                                "url и tokenEnv", str(mcp_block.get("testops")))

        # MCP-описания трёх уровней и приоритет .local -> проект -> склад (REQ-WS-030, 032, REQ-INST-024).
        for relpath in ("mcp", ".local/mcp"):
            if not (p1 / relpath).is_dir():
                report.fail("REQ-INST-024", f"desktop/p1/{relpath}", None,
                            "Установщик не создал папку MCP-описаний", "папка создана", "папка отсутствует")
        _write_test_file(
            p1 / ".local" / "mcp" / "testops" / "mcp.json",
            json.dumps({"name": "testops", "url": "https://local.example.com/mcp",
                        "tokenEnv": "LOCAL_TOKEN"}, ensure_ascii=False) + "\n",
        )
        _write_test_file(
            p1 / "mcp" / "testops" / "mcp.json",
            json.dumps({"name": "testops", "url": "https://project.example.com/mcp",
                        "tokenEnv": "PROJECT_TOKEN"}, ensure_ascii=False) + "\n",
        )
        _write_test_file(
            p1 / "VERSIONS",
            "mcp/testops 1\n",
        )
        _write_test_file(
            p1 / ".local" / "VERSIONS",
            "mcp/testops 1\n",
        )
        # Повторная установка обновляет блок mcp из описаний трёх уровней (REQ-INST-024).
        proc = _run_installer(
            install_py,
            ["--action", "Установить", "--project", "p1",
             "--path", str(desk), "--yes"],
            storage,
        )
        if proc.returncode != 0:
            report.fail("REQ-INST-024", "install.py", None,
                        "Повторная установка с MCP-описаниями завершилась ошибкой",
                        "код 0", f"код {proc.returncode}")
        else:
            try:
                opencode2 = load_jsonc(read_text(p1 / "opencode.json") or "")
            except Exception:  # noqa: BLE001
                opencode2 = None
            mcp2 = opencode2.get("mcp") if isinstance(opencode2, dict) else None
            expected_local = {"url": "https://local.example.com/mcp", "tokenEnv": "LOCAL_TOKEN"}
            if not isinstance(mcp2, dict) or mcp2.get("testops") != expected_local:
                report.fail("REQ-INST-024", "desktop/p1/opencode.json", None,
                            "Блок mcp не обновлён по приоритету .local -> проект -> склад",
                            str(expected_local), str(mcp2))
        shutil.rmtree(p1 / ".local" / "mcp" / "testops", ignore_errors=True)
        shutil.rmtree(p1 / "mcp" / "testops", ignore_errors=True)
        _write_test_file(p1 / "VERSIONS", "")
        _write_test_file(p1 / ".local" / "VERSIONS", "")

        # Повторный запуск установки безопасен (REQ-INST-011).
        _write_test_file(p1 / "AGENTS.md", (read_text(p1 / "AGENTS.md") or "") + "\n<preserved>\n")
        _write_test_file(p1 / ".env", "TESTOPS_TOKEN=\n")
        proc = _run_installer(
            install_py,
            ["--action", "Установить", "--project", "p1",
             "--path", str(desk), "--yes"],
            storage,
        )
        if proc.returncode != 0:
            report.fail("REQ-INST-011", "install.py", None,
                        "Повторный запуск установки завершился ошибкой",
                        "код 0", f"код {proc.returncode}")
        elif "<preserved>" not in (read_text(p1 / "AGENTS.md") or ""):
            report.fail("REQ-INST-011", "install.py", None,
                        "Повторный запуск установки перезаписал пользовательский файл",
                        "файл сохранён", "файл изменён")

        # Действие «Новый проект» (REQ-PROJ-001, 002, 009, 014, 017).
        before_p1 = _snapshot_tree(p1)
        proc = _run_installer(
            install_py,
            ["--action", "Новый проект", "--project", "p2",
             "--path", str(desk), "--yes"],
            storage,
        )
        out = proc.stdout + proc.stderr
        if proc.returncode != 0:
            report.fail("REQ-PROJ-017", "install.py", None,
                        "Действие «Новый проект» завершилось ошибкой",
                        "код 0", f"код {proc.returncode}: {out.strip()[:200]}")
        else:
            for phrase in ("Готово",):
                if phrase not in out:
                    report.fail("REQ-PROJ-017", "install.py", None,
                                "Действие «Новый проект» не вывело обязательное сообщение",
                                phrase, "не найдено")
            if "Номер проекта в TestOps" in out:
                report.fail("REQ-PROJ-017", "install.py", None,
                            "Действие «Новый проект» запрашивает номер проекта в TestOps",
                            "один новый вопрос: проект", "найден вопрос TestOps")
            p2 = desk / "p2"
            for relpath in ("AGENTS.md", "docs/project.md"):
                if "TestOps" in (read_text(p2 / relpath) or ""):
                    report.fail("REQ-PROJ-017", f"desktop/p2/{relpath}", None,
                                "Шаблон нового проекта содержит номер проекта в TestOps",
                                "номер в TestOps не запрашивается", "найдено поле TestOps")
            for relpath in (".local", ".local/VERSIONS", ".env", "VERSIONS", "opencode.json"):
                if not (p2 / relpath).exists():
                    report.fail("REQ-PROJ-014", f"desktop/p2/{relpath}", None,
                                "Новый проект не получил собственную личную историю/файлы",
                                relpath, "отсутствует")
            if (desk / "storage").exists():
                report.fail("REQ-PROJ-009", "install.py", None,
                            "Новый проект создал копию склада", "копии нет", "копия создана")
            if _snapshot_tree(p1) != before_p1:
                report.fail("REQ-PROJ-014", "install.py", None,
                            "Создание нового проекта изменило файлы другого проекта",
                            "файлы p1 не изменены", "изменения есть")
            if "TESTOPS_TOKEN=" in (read_text(p2 / ".env") or "") and \
                    "TESTOPS_TOKEN=secret" in (read_text(p2 / ".env") or ""):
                report.fail("REQ-PROJ-012", "desktop/p2/.env", None,
                            "Ключи нового проекта не должны переноситься автоматически",
                            "пустой .env", "значение перенесено")
            env_text = read_text(p2 / ".env") or ""
            if any("=" in line and not line.startswith("#") and line.split("=", 1)[1] != ""
                   for line in env_text.splitlines()):
                report.fail("REQ-PROJ-012", "desktop/p2/.env", None,
                            "Новый проект должен получать .env по образцу с пустыми значениями",
                            "пустые значения", "есть значение")

        # Занятая папка проекта (REQ-PROJ-013).
        occupied = desk / "occupied"
        _write_test_file(occupied / "keep.txt", "keep\n")
        before_occ = _snapshot_tree(occupied)
        proc = _run_installer(
            install_py,
            ["--action", "Новый проект", "--project", "occupied",
             "--path", str(desk), "--yes"],
            storage,
        )
        out = proc.stdout + proc.stderr
        if proc.returncode == 0 or "папка занята" not in out.lower():
            report.fail("REQ-PROJ-013", "install.py", None,
                        "Занятая папка проекта не отклонена с сообщением «папка занята»",
                        "ненулевой код и сообщение «папка занята»",
                        f"код {proc.returncode}: {out.strip()[:160]}")
        if _snapshot_tree(occupied) != before_occ:
            report.fail("REQ-PROJ-013", "install.py", None,
                        "В занятую папку проекта что-то дописано",
                        "папка не изменена", "появились изменения")

        # Проверка «Проверить» (verify): ничего не изменяет, ключи без значений (REQ-VERIFY-002/004/006/009).
        marker_value = "wave3_marker_987"
        _write_test_file(p1 / ".env", f"TESTOPS_TOKEN={marker_value}\n")
        before_verify = _snapshot_tree(p1)
        vproc = _run_installer(
            install_py,
            ["--action", "Проверить", "--verify", str(p1), "--sklad", str(storage)],
            p1,
        )
        vout = vproc.stdout + vproc.stderr
        if vproc.returncode != 0:
            report.fail("REQ-VERIFY-003", "install.py", None,
                        "verify не прошёл на исправном столе",
                        "код 0", f"код {vproc.returncode}: {vout.strip()[:200]}")
        if marker_value in vout:
            report.fail("REQ-VERIFY-004", "install.py", None,
                        "verify вывел значение ключа",
                        "только «задан / не задан»", "значение в выводе")
        if "задан" not in vout:
            report.fail("REQ-VERIFY-004", "install.py", None,
                        "verify не показал состояние ключа «задан»", "задан", "не найдено")
        if "Проверка рантайма и зависимостей не выполняется" not in vout:
            report.fail("REQ-VERIFY-009", "install.py", None,
                        "verify не зафиксировал, что рантайм и зависимости не проверяются",
                        "сообщение в выводе", "не найдено")
        if "Доступы" not in vout:
            report.fail("REQ-VERIFY-006", "install.py", None,
                        "Действие «Проверить» не содержит раздел доступов", "Доступы", "не найдено")
        if _snapshot_tree(p1) != before_verify:
            report.fail("REQ-VERIFY-002", "install.py", None,
                        "verify изменил состояние рабочего стола", "состояние не изменилось", "есть изменения")

        # verify ловит отсутствие элементов и записей agents/processes на трёх уровнях.
        p_check = desk / "pverify"
        _run_installer(
            install_py,
            ["--action", "Установить", "--project", "pverify",
             "--path", str(desk), "--yes"],
            storage,
        )
        shutil.rmtree(p_check / "agents", ignore_errors=True)
        vproc = _run_installer(
            install_py,
            ["--action", "Проверить", "--verify", str(p_check), "--sklad", str(storage)],
            p_check,
        )
        if vproc.returncode == 0 or "agents" not in (vproc.stdout + vproc.stderr):
            report.fail("REQ-VERIFY-003", "install.py", None,
                        "verify не выявил отсутствие обязательной папки agents/",
                        "FAIL с упоминанием agents", (vproc.stdout + vproc.stderr).strip()[:160])

        (p_check / "agents").mkdir(parents=True, exist_ok=True)
        _write_test_file(p_check / "agents" / "agent-x" / "README.md", "agent\n")
        vproc = _run_installer(
            install_py,
            ["--action", "Проверить", "--verify", str(p_check), "--sklad", str(storage)],
            p_check,
        )
        vout = vproc.stdout + vproc.stderr
        if vproc.returncode == 0 or "agents/agent-x" not in vout:
            report.fail("REQ-VERIFY-009", "install.py", None,
                        "verify не выявил отсутствие записи agents/agent-x в VERSIONS",
                        "FAIL с упоминанием agents/agent-x", vout.strip()[:160])
        _write_test_file(p_check / "VERSIONS", "agents/agent-x 1\n")
        vproc = _run_installer(
            install_py,
            ["--action", "Проверить", "--verify", str(p_check), "--sklad", str(storage)],
            p_check,
        )
        if vproc.returncode != 0:
            report.fail("REQ-VERIFY-009", "install.py", None,
                        "verify не принял корректную запись agents/agent-x",
                        "код 0", f"код {vproc.returncode}: {(vproc.stdout + vproc.stderr)[:160]}")

        # Ключи при некорректном .env: значение не выводится (REQ-INST-014).
        _write_test_file(p_check / ".env", f"TESTOPS_TOKEN = {marker_value}\n")
        vproc = _run_installer(
            install_py,
            ["--action", "Проверить", "--verify", str(p_check), "--sklad", str(storage)],
            p_check,
        )
        if marker_value in (vproc.stdout + vproc.stderr):
            report.fail("REQ-INST-014", "install.py", None,
                        "Установщик/verify вывел значение секрета при ошибке .env",
                        "значение не выводится", "значение в выводе")


def check_wave3_launcher(report: Report) -> None:
    """REQ-INST-001/002/005/022/027, REQ-PROJ-001/002: файл-пускач вне склада."""
    base = SKLAD_ROOT.parent
    cmd = base / "start.cmd"
    sh = base / "start.sh"
    if not cmd.is_file() and not sh.is_file():
        return  # пускач не входит в склад; проверяется, когда лежит рядом
    if (SKLAD_ROOT / "start.cmd").exists() or (SKLAD_ROOT / "start.sh").exists():
        report.fail("REQ-INST-001", "start.cmd", None,
                    "Файл-пускач не должен входить в склад", "вне склада", "внутри склада")
    url_re = re.compile(r"https://[^\s\"']+\.git")
    for path, title in ((cmd, "start.cmd"), (sh, "start.sh")):
        if not path.is_file():
            report.fail("REQ-INST-002", title, None,
                        "Нет файла-пускача для платформы", title, "не найден")
            continue
        text = read_text(path) or ""
        if not url_re.search(text):
            report.fail("REQ-INST-022", title, None,
                        "В файле-пускаче не зашита ссылка на репозиторий склада",
                        "URL репозитория склада", "не найдено")
        required_phrases = ["install.py", "git clone", "pull", "--action"]
        if title == "start.sh":
            required_phrases.extend(["Установить", "Новый проект"])
        else:
            required_phrases.extend(["install", "new-project"])
        for phrase in required_phrases:
            if phrase not in text:
                report.fail("REQ-INST-027", title, None,
                            "Файл-пускач не содержит обязательный шаг/действие",
                            phrase, "не найдено")
        if "Склад уже есть" not in text:
            report.fail("REQ-PROJ-017", title, None,
                        "Пускач не выводит сообщение «Склад уже есть» для существующего склада",
                        "Склад уже есть", "не найдено")
        if len(text.encode("utf-8")) > 16 * 1024:
            report.fail("REQ-INST-015", title, None,
                        "Файл-пускач слишком большой", "небольшой файл", f"{len(text.encode('utf-8'))} байт")
    if cmd.is_file():
        raw = cmd.read_bytes()
        text = read_text(cmd) or ""
        if "%~dp0" not in text and "%CD%" not in text:
            report.fail("REQ-INST-027", "start.cmd", None,
                        "Не указана папка склада рядом с местом запуска пускача",
                        "%~dp0 или %CD%", "не найдено")
        if b"\r\n" not in raw or b"\n" in raw.replace(b"\r\n", b""):
            report.fail("REQ-XPLAT-004", "start.cmd", None,
                        "Файл start.cmd должен использовать переводы строк CRLF для cmd.exe",
                        "CRLF", "есть строки без CRLF")
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            report.fail("REQ-INST-002", "start.cmd", None,
                        "Файл start.cmd должен быть в кодировке UTF-8 без BOM",
                        "UTF-8", "ошибка декодирования")
        if raw.startswith(codecs.BOM_UTF8):
            report.fail("REQ-INST-002", "start.cmd", None,
                        "Файл start.cmd не должен содержать BOM (cmd.exe ломает первую строку)",
                        "UTF-8 без BOM", "есть BOM")
        if b"chcp 65001" not in raw:
            report.fail("REQ-INST-002", "start.cmd", None,
                        "Файл start.cmd должен переключать консоль в UTF-8 для русского текста",
                        "chcp 65001", "не найдено")
    if sh.is_file():
        text = read_text(sh) or ""
        if 'dirname "$0"' not in text and "$PWD" not in text and "$(pwd)" not in text:
            report.fail("REQ-INST-027", "start.sh", None,
                        "Не указана папка склада рядом с местом запуска пускача",
                        "dirname \"$0\" или pwd", "не найдено")


def _make_sync_fixture(tmp: Path) -> tuple[Path, Path, Path]:
    """Создаёт временные склад и проект для проверок sync-assets."""
    storage = tmp / "storage"
    desk = tmp / "desktop"
    project = desk / "proj"
    _write_test_file(storage / "AGENTS.md", "# storage\n")
    _write_test_file(storage / "VERSION", "1.0.0\n")
    _write_test_file(
        storage / "VERSIONS",
        "skills/base 5\nagents/agent-base 2\nprocesses/proc-base 1\n",
    )
    _write_test_file(storage / "skills" / "base" / "SKILL.md", "local base\n")
    _write_test_file(storage / "skills" / "base" / "new.txt", "new cloud file\n")
    _write_test_file(storage / "agents" / "agent-base" / "agent.md", "cloud agent\n")
    _write_test_file(storage / "processes" / "proc-base" / "flow.md", "same flow\n")
    _write_test_file(
        project / "AGENTS.md", "# AGENTS.md — тестовый проект\n",
    )
    _write_test_file(project / "opencode.json", "{}\n")
    _write_test_file(project / "VERSIONS", "skills/proj-base 3\n")
    _write_test_file(
        project / ".local" / "VERSIONS",
        "skills/my-base 2-1\n"
        "agents/my-agent-base 2-1\n"
        "processes/my-proc-base 1-1\n"
        "skills/personal-skill 2\n",
    )
    _write_test_file(project / ".local" / "skills" / "my-base" / "SKILL.md", "local base\n")
    _write_test_file(project / ".local" / "skills" / "my-base" / "local-only.txt", "local\n")
    _write_test_file(project / ".local" / "agents" / "my-agent-base" / "agent.md", "local agent changed\n")
    _write_test_file(project / ".local" / "processes" / "my-proc-base" / "flow.md", "same flow\n")
    _write_test_file(project / ".local" / "skills" / "personal-skill" / "SKILL.md", "personal\n")
    _write_test_file(project / ".cache" / ".gitkeep", "")
    for rel in (".local/tools", "tools", "skills", "agents", "processes", "docs"):
        (project / rel).mkdir(parents=True, exist_ok=True)
    tool = storage / "tools" / "sync-assets" / "run.py"
    _write_test_file(tool, read_text(SKLAD_ROOT / "tools" / "sync-assets" / "run.py") or "")
    return storage, desk, project


def _run_sync_tool(storage: Path, project: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    tool = storage / "tools" / "sync-assets" / "run.py"
    return subprocess.run(
        [sys.executable, str(tool), *args],
        cwd=str(project), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
        stdin=subprocess.DEVNULL,
    )


def check_wave3_sync(report: Report) -> None:
    """REQ-SYNC-*: проверка версий, хеш на лету, синхронизация, откат, публикация."""
    tool_src = SKLAD_ROOT / "tools" / "sync-assets" / "run.py"
    if not tool_src.is_file():
        return
    with tempfile.TemporaryDirectory(prefix="qa_wave3_sync_") as tmp_str:
        tmp = Path(tmp_str)
        storage, desk, project = _make_sync_fixture(tmp)

        # Проверка облачных версий: справка за все пропущенные версии и вопрос (REQ-SYNC-008/009/012).
        before = _snapshot_tree(project)
        proc = _run_sync_tool(storage, project, ["check"])
        out = proc.stdout + proc.stderr
        if proc.returncode != 0:
            report.fail("REQ-SYNC-008", "tools/sync-assets/run.py", None,
                        "Проверка облачных версий завершилась ошибкой",
                        "код 0", f"код {proc.returncode}: {out.strip()[:160]}")
        for expected in ("2-1", "в облаке 5", "Версия 3", "Версия 4", "Версия 5",
                         "Синхронизировать с облачной версией?"):
            if expected not in out:
                report.fail("REQ-SYNC-009", "tools/sync-assets/run.py", None,
                            "Проверка не показала справку/вопрос за пропущенные версии",
                            expected, out.strip()[:200])
        if "agents/my-agent-base" not in out or "по просьбе тестировщика" not in out \
                or "только после принятого PR" not in out:
            report.fail("REQ-SYNC-027", "tools/sync-assets/run.py", None,
                        "Проверка не обнаружила локальные изменения или предлагает публикацию без просьбы",
                        "agents/my-agent-base, публикация по просьбе тестировщика, вопрос только после принятого PR", out.strip()[:200])
        if "personal-skill" in out:
            report.fail("REQ-SYNC-014", "tools/sync-assets/run.py", None,
                        "Личная запись без облачной пары не должна участвовать в сверке",
                        "не участвует", "упомянута в сверке")
        if _snapshot_tree(project) != before:
            report.fail("REQ-SYNC-008", "tools/sync-assets/run.py", None,
                        "Проверка облачных версий изменила состояние проекта",
                        "ничего не изменено", "есть изменения")

        jproc = _run_sync_tool(storage, project, ["check", "--json"])
        try:
            payload = json.loads(jproc.stdout)
        except Exception:  # noqa: BLE001
            payload = None
        if not isinstance(payload, dict) or not isinstance(payload.get("updates"), list) \
                or len(payload["updates"]) != 1:
            report.fail("REQ-SYNC-009", "tools/sync-assets/run.py", None,
                        "Режим --json не содержит данные о сверке версий",
                        "JSON с одним обновлением", jproc.stdout.strip()[:160])

        # Синхронизация не выполняется молча (REQ-SYNC-013).
        before = _snapshot_tree(project)
        proc = _run_sync_tool(storage, project, ["sync", "skills/my-base"])
        out = proc.stdout + proc.stderr
        if "Синхронизировать с облачной версией?" not in out or _snapshot_tree(project) != before:
            report.fail("REQ-SYNC-013", "tools/sync-assets/run.py", None,
                        "Синхронизация без согласия человека изменила проект или не задала вопрос",
                        "вопрос и отсутствие изменений", out.strip()[:200])

        # Конфликт: сторона не выбирается, изменения не применяются (REQ-SYNC-018).
        _write_test_file(storage / "skills" / "base" / "new.txt", "new cloud file\n")
        _write_test_file(storage / "skills" / "base" / "SKILL.md", "local base\n")
        _write_test_file(project / ".local" / "skills" / "my-base" / "conflict.txt", "mine\n")
        _write_test_file(storage / "skills" / "base" / "conflict.txt", "cloud\n")
        before = _snapshot_tree(project)
        proc = _run_sync_tool(storage, project, ["sync", "skills/my-base", "--yes", "--no-backup"])
        out = proc.stdout + proc.stderr
        if proc.returncode == 0 or "Конфликт слияния" not in out or "не выбирает сторону сам" not in out \
                or _snapshot_tree(project) != before:
            report.fail("REQ-SYNC-018", "tools/sync-assets/run.py", None,
                        "Конфликт слияния не остановил синхронизацию или выбрал сторону",
                        "сообщение о конфликте и отсутствие изменений", out.strip()[:200])
        (storage / "skills" / "base" / "conflict.txt").unlink()
        (project / ".local" / "skills" / "my-base" / "conflict.txt").unlink()

        # Согласие, копия для отката и слияние (REQ-SYNC-010/017/022).
        proc = _run_sync_tool(storage, project, ["sync", "skills/my-base", "--yes", "--backup"])
        out = proc.stdout + proc.stderr
        if proc.returncode != 0:
            report.fail("REQ-SYNC-010", "tools/sync-assets/run.py", None,
                        "Синхронизация с согласием завершилась ошибкой",
                        "код 0", f"код {proc.returncode}: {out.strip()[:160]}")
        else:
            if "Копия для отката сохранена" not in out:
                report.fail("REQ-SYNC-022", "tools/sync-assets/run.py", None,
                            "Копия для отката не создана по согласию",
                            "сообщение о копии для отката", out.strip()[:160])
            rollback_dirs = list((project / ".cache" / "rollback").rglob("local-only.txt"))
            if not rollback_dirs:
                report.fail("REQ-SYNC-022", "tools/sync-assets/run.py", None,
                            "Предыдущее состояние локальной копии не сохранено",
                            "копия для отката содержит файлы копии", "файлов нет")
            local_base = project / ".local" / "skills" / "my-base"
            if not (local_base / "new.txt").is_file() or not (local_base / "local-only.txt").is_file():
                report.fail("REQ-SYNC-017", "tools/sync-assets/run.py", None,
                            "Слияние не перенесло облачный файл или перезаписало локальный",
                            "новый файл перенесён, локальный сохранён", "содержимое неверно")
            local_versions = read_text(project / ".local" / "VERSIONS") or ""
            if "skills/my-base 5-1" not in local_versions:
                report.fail("REQ-SYNC-010", "tools/sync-assets/run.py", None,
                            "После синхронизации не записан новый облачный номер при прежнем локальном",
                            "skills/my-base 5-1", local_versions.strip()[:160])
            if (project / ".git").exists():
                report.fail("REQ-SYNC-021", "tools/sync-assets/run.py", None,
                            "Синхронизация облака в .local не должна создавать отдельную git-ветку",
                            "ветка не создаётся", "появился .git")

        # Отказ: копия остаётся my-<имя>, локальный номер увеличивается (REQ-SYNC-011).
        _write_test_file(
            project / ".local" / "VERSIONS",
            "skills/my-base 2-1\nskills/personal-skill 2\n",
        )
        proc = _run_sync_tool(storage, project, ["sync", "skills/my-base", "--refuse"])
        out = proc.stdout + proc.stderr
        local_versions = read_text(project / ".local" / "VERSIONS") or ""
        if proc.returncode != 0 or "skills/my-base 5-1" not in local_versions \
                or not (project / ".local" / "skills" / "my-base").is_dir():
            report.fail("REQ-SYNC-026", "tools/sync-assets/run.py", None,
                        "Отказ от синхронизации не обновил первое число записи или изменил локальный номер",
                        "skills/my-base 5-1 и папка my-base", f"код {proc.returncode}: {out.strip()[:160]}; {local_versions.strip()[:120]}")

        # Локальный номер растёт автоматически при локальном изменении (REQ-SYNC-025).
        proc = _run_sync_tool(storage, project, ["bump", "skills/personal-skill"])
        bumped = read_text(project / ".local" / "VERSIONS") or ""
        if proc.returncode != 0 or "skills/personal-skill 3" not in bumped:
            report.fail("REQ-SYNC-025", "tools/sync-assets/run.py", None,
                        "Подъём локального номера по решению тестировщика не изменил .local/VERSIONS",
                        "skills/personal-skill 3",
                        f"код {proc.returncode}: {bumped.strip()[:160]}")

        # Хеш папки на лету и нигде не хранится (REQ-SYNC-007).
        before = _snapshot_tree(project)
        h1 = _run_sync_tool(storage, project, ["hash", "skills/my-base"])
        h2 = _run_sync_tool(storage, project, ["hash", "skills/my-base"])
        if h1.returncode != 0 or h1.stdout != h2.stdout or not re.search(r"[0-9a-f]{64}", h1.stdout):
            report.fail("REQ-SYNC-007", "tools/sync-assets/run.py", None,
                        "Хеш папки не вычисляется на лету одинаково при повторном вызове",
                        "одинаковый sha256-хеш", f"{h1.stdout.strip()[:100]} / {h2.stdout.strip()[:100]}")
        if _snapshot_tree(project) != before:
            report.fail("REQ-SYNC-007", "tools/sync-assets/run.py", None,
                        "Вычисление хеша изменило файлы проекта",
                        "хеш нигде не хранится", "есть изменения")
        digest = re.search(r"[0-9a-f]{64}", h1.stdout)
        if digest:
            for path in iter_files(project):
                if digest.group(0) in (read_text(path) or ""):
                    report.fail("REQ-SYNC-007", str(path), None,
                                "Хеш папки сохранён в файле", "хеш не хранится", "хеш найден")
                    break

        # Публикация: отдельная git-ветка, копирование в клон, PR/инструкция (REQ-SYNC-019/020).
        if shutil.which("git"):
            for repo_root in (storage, desk):
                _git(["init", "-b", "main"], repo_root)
                _git(["config", "user.name", "Тест"], repo_root)
                _git(["config", "user.email", "test@local"], repo_root)
                _git(["add", "-A"], repo_root)
                _git(["commit", "-m", "Исходное состояние"], repo_root)
            proc = _run_sync_tool(
                storage, project,
                ["publish", "skills/personal-skill", "--target", "project", "--no-pr"],
            )
            out = proc.stdout + proc.stderr
            if proc.returncode != 0 or "Создана отдельная git-ветка" not in out:
                report.fail("REQ-SYNC-020", "tools/sync-assets/run.py", None,
                            "Публикация не создала отдельную git-ветку",
                            "ветка создана", f"код {proc.returncode}: {out.strip()[:200]}")
            else:
                branch = _git(["branch", "--show-current"], desk).stdout.strip()
                if branch in ("", "main"):
                    report.fail("REQ-SYNC-020", "tools/sync-assets/run.py", None,
                                "Публикация не создала отдельную ветку в репозитории desktop",
                                "новая ветка", branch)
                if not (desk / "proj" / "skills" / "personal-skill" / "SKILL.md").is_file():
                    report.fail("REQ-SYNC-019", "tools/sync-assets/run.py", None,
                                "Публикация не скопировала папку в облако проекта",
                                "папка скопирована", "папки нет")
                subjects = _git(["log", "--oneline", "-1"], desk).stdout
                if "Публикация" not in subjects:
                    report.fail("REQ-SYNC-019", "tools/sync-assets/run.py", None,
                                "Публикация не создала коммит в репозитории",
                                "коммит публикации", subjects.strip()[:120])
            proc = _run_sync_tool(
                storage, project,
                ["publish", "skills/my-base", "--target", "storage", "--no-pr"],
            )
            out = proc.stdout + proc.stderr
            if proc.returncode != 0 or "Создана отдельная git-ветка" not in out:
                report.fail("REQ-SYNC-019", "tools/sync-assets/run.py", None,
                            "Публикация в склад не создала ветку/копию",
                            "ветка и копия", f"код {proc.returncode}: {out.strip()[:200]}")
            else:
                branch = _git(["branch", "--show-current"], storage).stdout.strip()
                if branch in ("", "main"):
                    report.fail("REQ-SYNC-019", "tools/sync-assets/run.py", None,
                                "Публикация в склад не создала отдельную ветку",
                                "новая ветка", branch)
                if not (storage / "skills" / "base" / "local-only.txt").is_file():
                    report.fail("REQ-SYNC-019", "tools/sync-assets/run.py", None,
                                "Публикация не скопировала папку my-<имя> под облачным именем",
                                "папка скопирована", "файла нет")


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

    changed_paths = {path_a for _, path_a, _ in changes} | {
        path_b for _, _, path_b in changes if path_b
    }

    # Общий AGENTS.md склада в PR не включается (REQ-MIGR-041).
    if "AGENTS.md" in changed_paths:
        report.fail("REQ-MIGR-041", "AGENTS.md", None,
                    "Общий AGENTS.md склада не включается в PR: его меняет только Maintainer лично",
                    "AGENTS.md вне PR", "AGENTS.md изменён в PR")

    # VERSION строго больше версии из merge-base.
    current_version_text = read_text(SKLAD_ROOT / "VERSION") or ""
    base_version_proc = _git(["show", f"{merge_base}:VERSION"], SKLAD_ROOT)
    base_version = base_version_proc.stdout.strip() if base_version_proc.returncode == 0 else ""
    cur_m = VERSION_RE.match(current_version_text.strip())
    base_m = VERSION_RE.match(base_version)
    other_changes = changed_paths - {"VERSION"}
    if other_changes and "VERSION" not in changed_paths:
        report.fail("REQ-MIGR-039", "VERSION", None,
                    "VERSION обязателен при любом изменении отслеживаемых файлов склада, кроме самого VERSION",
                    "VERSION поднят в PR", "VERSION не изменён")
    if not cur_m:
        report.fail("REQ-VER-008", "VERSION", 1,
                    "VERSION отсутствует или имеет неверный формат",
                    "major.minor.patch", current_version_text.strip() or "файл отсутствует")
    elif base_m:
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
            m = re.match(r"^(skills|tools|agents|processes|mcp)/([^/]+)/", path)
            if m:
                changed_folders.add(f"{m.group(1)}/{m.group(2)}")

    # Изменение только VERSIONS без папки актива запрещено (REQ-MIGR-039).
    versions_changed = "VERSIONS" in changed_paths and current_versions != base_versions
    if versions_changed and not changed_folders:
        report.fail("REQ-MIGR-039", "VERSIONS", None,
                    "Изменение только VERSIONS без папки актива запрещено",
                    "изменена папка актива", "изменён только VERSIONS")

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
        check_id = "REQ-VER-013" if key.startswith("mcp/") else "REQ-MIGR-039"
        if after_text is None:
            report.fail(check_id, "VERSIONS", None,
                        f"Пропала запись VERSIONS для {key}", str(before), "записи нет")
            continue
        after = int(after_text)
        if key in changed_folders:
            if after <= before:
                report.fail(check_id, "VERSIONS", None,
                            f"Версия изменённого актива {key} должна вырасти",
                            f"> {before}", str(after))
        elif after != before:
            report.fail(check_id, "VERSIONS", None,
                        f"Версия неизменённого актива {key} не должна меняться",
                        str(before), str(after))


# --------------------------------------------------------------------------
# Волна 4: командный контур (REQ-MIGR)
# --------------------------------------------------------------------------

def _init_git_repos(storage: Path, desk: Path) -> None:
    for repo in (storage, desk):
        _git(["init", "-b", "main"], repo)
        _git(["config", "user.name", "Тест"], repo)
        _git(["config", "user.email", "test@local"], repo)
        _git(["add", "-A"], repo)
        _git(["commit", "-m", "Начальное состояние"], repo)


def _make_wave4_fixture(tmp: Path, name: str) -> tuple[Path, Path, Path]:
    base = tmp / name
    storage, desk, project = _make_sync_fixture(base)
    _init_git_repos(storage, desk)
    _git(["remote", "add", "origin", "https://gitlab.example.com/team/storage.git"], storage)
    return storage, desk, project


def _run_gate_runner(copy_storage: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["QA_TESTS_SKIP_WAVE4"] = "1"
    return subprocess.run(
        [sys.executable, str(copy_storage / "tests" / "run.py"), *args],
        cwd=str(copy_storage), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180, env=env,
    )


def check_wave4(report: Report) -> None:
    """REQ-MIGR-*: переезд на склад, публикация через PR, последствия, гейт."""
    if os.environ.get("QA_TESTS_SKIP_WAVE4") == "1":
        return
    agents_text = read_text(SKLAD_ROOT / "AGENTS.md") or ""
    for check_id, phrase in WAVE4_AGENT_PHRASES:
        if phrase not in agents_text:
            report.fail(check_id, "AGENTS.md", None,
                        "Не зафиксировано правило волны 4", phrase, "правило не найдено")

    howto = read_text(SKLAD_ROOT / "docs" / "how-to-start.md") or ""
    for phrase in ("выбрать из списка", "зачем", "результат проверок",
                   "отправлено, статус смотреть здесь", "merge request"):
        if phrase.lower() not in howto.lower():
            report.fail("REQ-MIGR-002", "docs/how-to-start.md", None,
                        "Не описан сценарий переезда для человека", phrase, "не найдено")

    tool_src = SKLAD_ROOT / "tools" / "sync-assets" / "run.py"
    if not tool_src.is_file():
        return
    with tempfile.TemporaryDirectory(prefix="qa_wave4_") as tmp_str:
        tmp = Path(tmp_str)

        # 1. Сценарий для человека: список → «зачем» → проверки → ссылка (REQ-MIGR-002/046/047).
        storage, desk, project = _make_wave4_fixture(tmp, "offer")
        proc = _run_sync_tool(
            storage, project,
            ["offer", "--asset", "skills/personal-skill", "--why", "нужно команде", "--no-pr"],
        )
        out = proc.stdout + proc.stderr
        if proc.returncode != 0:
            report.fail("REQ-MIGR-002", "tools/sync-assets/run.py", None,
                        "Сценарий переезда завершился ошибкой", "код 0",
                        f"код {proc.returncode}: {out.strip()[:200]}")
        for phrase in ("Выберите из списка", "нужно команде", "Результат проверок",
                       "Отправлено, статус смотреть здесь:", "односторонний"):
            if phrase not in out:
                report.fail("REQ-MIGR-002", "tools/sync-assets/run.py", None,
                            "Сценарий переезда не выполнил шаг", phrase, out.strip()[:240])
        branch = _git(["branch", "--show-current"], storage).stdout.strip()
        if branch in ("", "main"):
            report.fail("REQ-MIGR-046", "tools/sync-assets/run.py", None,
                        "Помощник не создал отдельную ветку на стороне склада",
                        "отдельная ветка", branch)
        if not (storage / "skills" / "personal-skill" / "SKILL.md").is_file():
            report.fail("REQ-MIGR-047", "tools/sync-assets/run.py", None,
                        "Личный актив не скопирован в склад", "папка в складе", "папки нет")
        log = _git(["log", "--format=%s", "-n", "5"], storage).stdout
        if "Публикация" not in log or "нужно команде" not in log:
            report.fail("REQ-MIGR-046", "tools/sync-assets/run.py", None,
                        "Коммит с намерением «зачем» не создан", "коммит с «Публикация ...: зачем»", log.strip()[:160])
        if "Опубликовать оставшиеся локальные изменения в облако?" in out:
            report.fail("REQ-MIGR-043", "tools/sync-assets/run.py", None,
                        "Вопрос о публикации оставшихся изменений задан до решения по PR",
                        "вопрос только после принятого PR", "задан при публикации")
        if "https://gitlab.example.com/team/storage/-/merge_requests/new" not in out:
            report.fail("REQ-MIGR-046", "tools/sync-assets/run.py", None,
                        "Ссылка «отправлено, статус смотреть здесь» не ведёт на merge request репозитория",
                        "ссылка GitLab merge_requests", out.strip()[-240:])

        # 1a. Изменение начинается в .local; прямое изменение облачной копии не публикуется
        #     (REQ-MIGR-010/030).
        storage, desk, project = _make_wave4_fixture(tmp, "starts_local")
        cloud_only = storage / "skills" / "cloud-only"
        _write_test_file(cloud_only / "SKILL.md", "cloud only\n")
        proc = _run_sync_tool(
            storage, project,
            ["publish", "skills/cloud-only", "--target", "storage", "--no-pr"],
        )
        out = proc.stdout + proc.stderr
        if proc.returncode == 0 or "Изменение начинается в .local" not in out:
            report.fail("REQ-MIGR-030", "tools/sync-assets/run.py", None,
                        "Публикация не потребовала исходную папку в .local",
                        "отказ с указанием начать в .local", f"код {proc.returncode}: {out.strip()[:180]}")
        if not cloud_only.is_dir() or (cloud_only / "SKILL.md").read_text(encoding="utf-8") != "cloud only\n":
            report.fail("REQ-MIGR-010", "tools/sync-assets/run.py", None,
                        "Обращение к облачной копии без .local изменило облако напрямую",
                        "облако не изменено", "облако изменено")
        _write_test_file(project / ".local" / "skills" / "mod-skill" / "SKILL.md", "mod v1\n")
        proc = _run_sync_tool(
            storage, project,
            ["publish", "skills/mod-skill", "--target", "storage", "--no-pr"],
        )
        out = proc.stdout + proc.stderr
        mod_branch = _git(["branch", "--show-current"], storage).stdout.strip()
        if proc.returncode != 0 \
                or not (storage / "skills" / "mod-skill" / "SKILL.md").is_file() \
                or mod_branch in ("", "main") or "Создана отдельная git-ветка" not in out:
            report.fail("REQ-MIGR-030", "tools/sync-assets/run.py", None,
                        "Изменение из .local не скопировано в цель или не оформлено PR",
                        "копия в складе, ветка и PR", f"код {proc.returncode}; ветка {mod_branch}; {out.strip()[:160]}")

        # Запрет переноса AGENTS.md, .env, .cache, docs, .local (REQ-MIGR-029).
        for bad in ("AGENTS.md", ".env", ".cache/file", "docs/project.md", ".local/skills/x"):
            proc = _run_sync_tool(storage, project, ["publish", bad, "--no-pr"])
            if proc.returncode == 0:
                report.fail("REQ-MIGR-029", "tools/sync-assets/run.py", None,
                            "Запрещённый объект принят для переноса в облако", "ненулевой код", bad)

        # Секреты и неверное имя отклоняются до копирования (REQ-MIGR-024/035).
        secret_value = "wave4secretvalue"
        _write_test_file(
            project / ".local" / "skills" / "secret-skill" / "SKILL.md",
            "---\nname: secret-skill\ndescription: тест\n---\nПароль: " + "TO" + "KEN=" + secret_value + "\n",
        )
        proc = _run_sync_tool(
            storage, project,
            ["publish", "skills/secret-skill", "--target", "storage", "--no-pr"],
        )
        out = proc.stdout + proc.stderr
        if proc.returncode == 0 or secret_value in out or (storage / "skills" / "secret-skill").exists():
            report.fail("REQ-MIGR-035", "tools/sync-assets/run.py", None,
                        "Проверка при приёме не отклонила секрет или вывела значение",
                        "отказ без вывода значения",
                        f"код {proc.returncode}; значение выведено: {secret_value in out}")
        proc = _run_sync_tool(storage, project, ["publish", "skills/BadName", "--no-pr"])
        if proc.returncode == 0:
            report.fail("REQ-MIGR-024", "tools/sync-assets/run.py", None,
                        "Имя актива не в нижнем регистре принято", "отказ", "код 0")

        # 2. PR отклонён: копия в цели удалена, локальная осталась (REQ-MIGR-031/037/016).
        results_016: dict[str, bool] = {}
        for kind, local_name, content_name in (
            ("skills", "reject-skill", "SKILL.md"),
            ("tools", "reject-tool", "run.py"),
            ("agents", "reject-agent", "agent.md"),
            ("processes", "reject-process", "flow.md"),
            ("mcp", "reject-mcp", "mcp.json"),
        ):
            kind_ok = True
            folder = project / ".local" / kind / local_name
            if kind == "mcp":
                _write_test_file(folder / content_name, json.dumps(
                    {"name": local_name, "url": "https://example.com/mcp", "tokenEnv": "TEST_TOKEN"}
                ) + "\n")
            else:
                _write_test_file(folder / content_name, "local asset\n")
            proc = _run_sync_tool(
                storage, project,
                ["publish", f"{kind}/{local_name}", "--target", "storage", "--no-pr"],
            )
            out = proc.stdout + proc.stderr
            if proc.returncode != 0:
                report.fail("REQ-MIGR-037", "tools/sync-assets/run.py", None,
                            f"Актив вида {kind} не опубликован по общим правилам",
                            "код 0", f"код {proc.returncode}: {out.strip()[:160]}")
                kind_ok = False
            else:
                proc = _run_sync_tool(
                    storage, project,
                    ["resolve", f"{kind}/{local_name}", "--rejected"],
                )
                if proc.returncode != 0 or (storage / kind / local_name).exists() or not folder.is_dir():
                    report.fail("REQ-MIGR-031", "tools/sync-assets/run.py", None,
                                f"Отклонение PR для {kind} не удалило копию в цели или удалило локальную",
                                "копия в цели удалена, локальная осталась",
                                f"код {proc.returncode}; цель: {(storage / kind / local_name).exists()}; local: {folder.is_dir()}")
                    kind_ok = False
            if kind in ("skills", "tools"):
                results_016[kind] = kind_ok
        if set(results_016) != {"skills", "tools"} or not all(results_016.values()):
            report.fail("REQ-MIGR-016", "tools/sync-assets/run.py", None,
                        "Правила доработки памяток и инструментов различаются",
                        "одинаковые правила публикации и отклонения PR",
                        str(results_016))

        # 3. Имя уже занято в облаке — изменение существующего объекта (REQ-MIGR-036).
        proc = _run_sync_tool(
            storage, project,
            ["publish", "skills/my-base", "--target", "storage", "--no-pr"],
        )
        out = proc.stdout + proc.stderr
        if proc.returncode != 0 or "считается изменением существующего объекта с подъёмом" not in out:
            report.fail("REQ-MIGR-036", "tools/sync-assets/run.py", None,
                        "PR на занятое имя не распознан как изменение существующего объекта",
                        "сообщение об изменении существующего объекта", out.strip()[:200])
        extra_dups = [p.name for p in (storage / "skills").iterdir()
                      if p.is_dir() and p.name.startswith("base") and p.name != "base"]
        if extra_dups:
            report.fail("REQ-MIGR-036", "tools/sync-assets/run.py", None,
                        "Создан дубль имени в облаке", "только skills/base", str(extra_dups))

        # 4. PR принят, хеши совпали: локальная копия удалена, <N>-1 не пишется (REQ-MIGR-032/044).
        storage, desk, project = _make_wave4_fixture(tmp, "accepted_equal")
        _write_test_file(project / ".local" / "VERSIONS", "skills/equal-skill 1\n")
        _write_test_file(project / ".local" / "skills" / "equal-skill" / "SKILL.md", "equal\n")
        _run_sync_tool(storage, project, ["publish", "skills/equal-skill", "--no-pr"])
        proc = _run_sync_tool(
            storage, project, ["resolve", "skills/equal-skill", "--accepted", "--version", "2"],
        )
        out = proc.stdout + proc.stderr
        local_versions = read_text(project / ".local" / "VERSIONS") or ""
        if proc.returncode != 0 or (project / ".local" / "skills" / "equal-skill").exists() \
                or "equal-skill 2-1" in local_versions or "Хеши всей папки совпали" not in out:
            report.fail("REQ-MIGR-032", "tools/sync-assets/run.py", None,
                        "Принятый PR с совпадающими хешами не удалил локальную копию",
                        "копия удалена, запись <N>-1 не выставлена",
                        f"код {proc.returncode}; {out.strip()[:180]}; {local_versions.strip()}")

        # 5. PR принят, хеши расходятся, отказ: 4-1, my-<имя>, вопрос, локальный номер не растёт;
        #    затем локальное изменение — 4-2 (REQ-MIGR-032/043/044/034).
        storage, desk, project = _make_wave4_fixture(tmp, "accepted_diff_no")
        _write_test_file(project / ".local" / "VERSIONS", "skills/remain-skill 1\n")
        _write_test_file(project / ".local" / "skills" / "remain-skill" / "SKILL.md", "base\n")
        _run_sync_tool(storage, project, ["publish", "skills/remain-skill", "--no-pr"])
        _write_test_file(project / ".local" / "skills" / "remain-skill" / "SKILL.md", "base changed\n")
        _write_test_file(project / ".local" / "skills" / "remain-skill" / "extra.txt", "extra\n")
        proc = _run_sync_tool(
            storage, project,
            ["resolve", "skills/remain-skill", "--accepted", "--version", "4", "--no"],
        )
        out = proc.stdout + proc.stderr
        local_versions = read_text(project / ".local" / "VERSIONS") or ""
        if proc.returncode != 0:
            report.fail("REQ-MIGR-043", "tools/sync-assets/run.py", None,
                        "Обработка принятого PR с расхождением хешей завершилась ошибкой",
                        "код 0", f"код {proc.returncode}: {out.strip()[:200]}")
        if "Справка об изменениях" not in out or \
                "Опубликовать оставшиеся локальные изменения в облако?" not in out:
            report.fail("REQ-MIGR-043", "tools/sync-assets/run.py", None,
                        "Нет обязательной справки или вопроса о публикации оставшихся изменений",
                        "справка и вопрос", out.strip()[:240])
        if "Синхронизировать с облачной версией?" in out:
            report.fail("REQ-MIGR-045", "tools/sync-assets/run.py", None,
                        "Вопрос о синхронизации задан в сценарии решения по PR",
                        "вопрос о синхронизации отдельно", "задан в resolve")
        if "skills/my-remain-skill 4-1" not in local_versions:
            report.fail("REQ-MIGR-044", "tools/sync-assets/run.py", None,
                        "При расхождении хешей не записано <N>-1", "skills/my-remain-skill 4-1",
                        local_versions.strip())
        if (project / ".local" / "skills" / "remain-skill").exists() \
                or not (project / ".local" / "skills" / "my-remain-skill").is_dir():
            report.fail("REQ-MIGR-034", "tools/sync-assets/run.py", None,
                        "При отказе локальная копия не осталась my-<имя>", "my-remain-skill",
                        "неверное имя копии")
        _write_test_file(project / ".local" / "skills" / "my-remain-skill" / "SKILL.md", "next change\n")
        _run_sync_tool(storage, project, ["bump", "skills/my-remain-skill"])
        local_versions = read_text(project / ".local" / "VERSIONS") or ""
        if "skills/my-remain-skill 4-2" not in local_versions:
            report.fail("REQ-MIGR-044", "tools/sync-assets/run.py", None,
                        "Локальное изменение не увеличило второе число записи", "4-2",
                        local_versions.strip())

        # 6. PR принят, хеши расходятся, согласие: PR в соответствующее облако (REQ-MIGR-043).
        storage, desk, project = _make_wave4_fixture(tmp, "accepted_diff_yes")
        _write_test_file(project / ".local" / "VERSIONS", "skills/yes-skill 1\n")
        _write_test_file(project / ".local" / "skills" / "yes-skill" / "SKILL.md", "yes base\n")
        _run_sync_tool(storage, project, ["publish", "skills/yes-skill", "--no-pr"])
        branch_before = _git(["branch", "--show-current"], storage).stdout.strip()
        _write_test_file(project / ".local" / "skills" / "yes-skill" / "SKILL.md", "yes changed\n")
        proc = _run_sync_tool(
            storage, project,
            ["resolve", "skills/yes-skill", "--accepted", "--version", "3", "--yes", "--no-pr"],
        )
        out = proc.stdout + proc.stderr
        local_versions = read_text(project / ".local" / "VERSIONS") or ""
        branch_after = _git(["branch", "--show-current"], storage).stdout.strip()
        if proc.returncode != 0 or "Отправлено, статус смотреть здесь:" not in out \
                or branch_after == branch_before:
            report.fail("REQ-MIGR-043", "tools/sync-assets/run.py", None,
                        "При согласии не создан PR в соответствующее облако с оставшимися изменениями",
                        "новая ветка, PR и ссылка", f"код {proc.returncode}; {out.strip()[:200]}")
        if "skills/my-yes-skill 3-1" not in local_versions:
            report.fail("REQ-MIGR-044", "tools/sync-assets/run.py", None,
                        "Согласие по вопросу публикации изменило локальный номер", "3-1",
                        local_versions.strip())

        # 6a. Согласие на публикацию оставшихся изменений в облако проекта (REQ-MIGR-043).
        storage, desk, project = _make_wave4_fixture(tmp, "accepted_diff_yes_project")
        _write_test_file(project / ".local" / "VERSIONS", "skills/proj-yes 1\n")
        _write_test_file(project / ".local" / "skills" / "proj-yes" / "SKILL.md", "proj base\n")
        _run_sync_tool(storage, project, ["publish", "skills/proj-yes", "--target", "project", "--no-pr"])
        _write_test_file(project / ".local" / "skills" / "proj-yes" / "SKILL.md", "proj changed\n")
        proc = _run_sync_tool(
            storage, project,
            ["resolve", "skills/proj-yes", "--accepted", "--version", "2", "--yes", "--no-pr",
             "--target", "project"],
        )
        out = proc.stdout + proc.stderr
        local_versions = read_text(project / ".local" / "VERSIONS") or ""
        if proc.returncode != 0 or "Отправлено, статус смотреть здесь:" not in out \
                or "skills/my-proj-yes 2-1" not in local_versions:
            report.fail("REQ-MIGR-043", "tools/sync-assets/run.py", None,
                        "Согласие на публикацию оставшихся изменений в облако проекта не выполнено",
                        "PR в проект и запись 2-1", f"код {proc.returncode}; {out.strip()[:200]}; {local_versions.strip()}")

        # 7. Принят PR, связанной папки нет — процесс завершён (REQ-MIGR-032).
        storage, desk, project = _make_wave4_fixture(tmp, "accepted_none")
        _write_test_file(project / ".local" / "skills" / "gone-skill" / "SKILL.md", "gone\n")
        _run_sync_tool(storage, project, ["publish", "skills/gone-skill", "--no-pr"])
        shutil.rmtree(project / ".local" / "skills" / "gone-skill")
        proc = _run_sync_tool(
            storage, project, ["resolve", "skills/gone-skill", "--accepted", "--version", "1"],
        )
        out = proc.stdout + proc.stderr
        if proc.returncode != 0 or "Связанной папки в .local нет — процесс завершён" not in out:
            report.fail("REQ-MIGR-032", "tools/sync-assets/run.py", None,
                        "Принятый PR без связанной папки не завершил процесс",
                        "сообщение о завершении", out.strip()[:200])

        # 8. Приоритет: сначала решение по PR, проверка версий — отдельно (REQ-MIGR-045).
        storage, desk, project = _make_wave4_fixture(tmp, "priority")
        _write_test_file(project / ".local" / "VERSIONS",
                         "skills/priority-skill 1\nskills/my-base 2-1\n")
        _write_test_file(project / ".local" / "skills" / "priority-skill" / "SKILL.md", "p1\n")
        _run_sync_tool(storage, project, ["publish", "skills/priority-skill", "--no-pr"])
        _write_test_file(project / ".local" / "skills" / "priority-skill" / "SKILL.md", "p2\n")
        proc = _run_sync_tool(
            storage, project,
            ["resolve", "skills/priority-skill", "--accepted", "--version", "2", "--no"],
        )
        out = proc.stdout + proc.stderr
        if "Опубликовать оставшиеся локальные изменения в облако?" not in out \
                or "Синхронизировать с облачной версией?" in out:
            report.fail("REQ-MIGR-045", "tools/sync-assets/run.py", None,
                        "Приоритет сценариев нарушен: проверка версий смешана с решением по PR",
                        "сначала решение по PR", out.strip()[:220])
        chk = _run_sync_tool(storage, project, ["check"])
        chk_out = chk.stdout + chk.stderr
        if "Синхронизировать с облачной версией?" not in chk_out:
            report.fail("REQ-MIGR-045", "tools/sync-assets/run.py", None,
                        "Проверка облачных версий отдельно не задала вопрос о синхронизации",
                        "вопрос при отдельной проверке", chk_out.strip()[:220])

        # 9. Гейт поставки: отчёт, JSON, коды возврата, diff-правила (REQ-MIGR-038/039/041/042).
        gate_storage = tmp / "gate_storage"
        try:
            shutil.copytree(
                SKLAD_ROOT, gate_storage,
                ignore=shutil.ignore_patterns(".git", "__pycache__", ".local", ".cache"),
            )
        except OSError as exc:
            report.fail("REQ-MIGR-038", "tests/run.py", None,
                        f"Не удалось подготовить копию склада для проверки гейта: {exc}",
                        "копия создана", "ошибка")
        else:
            # Вспомогательные активы для сценариев удаления и переименования в гейте.
            _write_test_file(
                gate_storage / "skills" / "gate-delete" / "SKILL.md",
                "---\nname: gate-delete\ndescription: тест удаления\n---\n\n# gate-delete\n",
            )
            _write_test_file(
                gate_storage / "skills" / "gate-rename" / "SKILL.md",
                "---\nname: gate-rename\ndescription: тест переименования\n---\n\n# gate-rename\n",
            )
            _write_test_file(
                gate_storage / "VERSIONS",
                (read_text(gate_storage / "VERSIONS") or "")
                + "skills/gate-delete 1\nskills/gate-rename 1\n",
            )
            _git(["init", "-b", "main"], gate_storage)
            _git(["config", "user.name", "Тест"], gate_storage)
            _git(["config", "user.email", "test@local"], gate_storage)
            _git(["add", "-A"], gate_storage)
            _git(["commit", "-m", "База"], gate_storage)

            def commit_pr(branch_name: str) -> None:
                _git(["checkout", "-B", branch_name, "main"], gate_storage)
                _git(["add", "-A"], gate_storage)
                _git(["commit", "-m", "PR"], gate_storage)

            # Только VERSIONS и VERSION — запрещено (REQ-MIGR-039).
            _git(["checkout", "-B", "case-versions-only", "main"], gate_storage)
            _write_test_file(gate_storage / "VERSIONS",
                             (read_text(gate_storage / "VERSIONS") or "").replace(
                                 "skills/env-check 1", "skills/env-check 2", 1))
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-versions-only")
            jproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                payload = json.loads(jproc.stdout)
            except Exception:  # noqa: BLE001
                payload = None
            if jproc.returncode != 1 or not isinstance(payload, dict) or payload.get("ok") is not False:
                report.fail("REQ-MIGR-042", "tests/run.py", None,
                            "Режим --json не вернул провал с кодом 1",
                            "код 1 и ok=false", f"код {jproc.returncode}; {jproc.stdout[:160]}")
            if isinstance(payload, dict):
                failures = payload.get("failures") or []
                found_versions = any(
                    f.get("id") == "REQ-MIGR-039" and f.get("path") == "VERSIONS"
                    and "только VERSIONS" in str(f.get("reason", ""))
                    for f in failures if isinstance(f, dict)
                )
                if not found_versions:
                    report.fail("REQ-MIGR-039", "tests/run.py", None,
                                "Гейт не отклонил изменение только VERSIONS без папки актива",
                                "провал REQ-MIGR-039 для VERSIONS", str(failures)[:200])
                required_fields = {"id", "path", "line", "reason", "expected", "got"}
                if failures and not required_fields.issubset(set(failures[0].keys())):
                    report.fail("REQ-MIGR-042", "tests/run.py", None,
                                "JSON отчёта не содержит обязательные поля провала",
                                str(sorted(required_fields)), str(sorted(failures[0].keys())))
                if failures and not isinstance(failures[0].get("line"), int):
                    report.fail("REQ-MIGR-042", "tests/run.py", None,
                                "Поле line в JSON для файлового провала должно быть целым числом",
                                "целое число (1)", str(failures[0].get("line")))
            tproc = _run_gate_runner(gate_storage, ["--base", "main"])
            tout = tproc.stdout + tproc.stderr
            if tproc.returncode != 1 or "FAIL REQ-MIGR-039 VERSIONS" not in tout or " — " not in tout:
                report.fail("REQ-MIGR-042", "tests/run.py", None,
                            "Текстовый отчёт не соответствует формату FAIL <ID> <путь>:<строка> — причина",
                            "FAIL REQ-MIGR-039 VERSIONS ... — ...", tout.strip()[:200])

            # Секрет в файле: провал без вывода значения.
            _git(["checkout", "-B", "case-secret", "main"], gate_storage)
            gate_secret = "gatesecretvalue"
            _write_test_file(gate_storage / ".env", "TO" + "KEN=" + gate_secret + "\n")
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-secret")
            sproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            if sproc.returncode != 1 or gate_secret in (sproc.stdout + sproc.stderr):
                report.fail("REQ-MIGR-042", "tests/run.py", None,
                            "Гейт не отклонил запрещённый файл или вывел значение секрета",
                            "провал без значения", f"код {sproc.returncode}")
            try:
                (gate_storage / ".env").unlink()
            except OSError:
                pass

            # Общий AGENTS.md склада в PR не включается (REQ-MIGR-041).
            _git(["checkout", "-B", "case-agents", "main"], gate_storage)
            _write_test_file(gate_storage / "AGENTS.md",
                             (read_text(gate_storage / "AGENTS.md") or "") + "\n<!-- pr -->\n")
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-agents")
            aproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                apayload = json.loads(aproc.stdout)
            except Exception:  # noqa: BLE001
                apayload = None
            if aproc.returncode != 1 or not isinstance(apayload, dict) or not any(
                f.get("id") == "REQ-MIGR-041" for f in apayload.get("failures", [])
                if isinstance(f, dict)
            ):
                report.fail("REQ-MIGR-041", "tests/run.py", None,
                            "Гейт не отклонил PR с изменением общего AGENTS.md склада",
                            "провал REQ-MIGR-041", aproc.stdout.strip()[:180])

            # Нет роста VERSION при изменении файлов склада (REQ-MIGR-039).
            _git(["checkout", "-B", "case-version", "main"], gate_storage)
            skill_path = gate_storage / "skills" / "getting-started" / "SKILL.md"
            _write_test_file(skill_path, (read_text(skill_path) or "") + "\nДополнение.\n")
            _write_test_file(gate_storage / "VERSIONS",
                             (read_text(gate_storage / "VERSIONS") or "").replace(
                                 "skills/getting-started 3", "skills/getting-started 4", 1))
            commit_pr("case-version")
            vproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                vpayload = json.loads(vproc.stdout)
            except Exception:  # noqa: BLE001
                vpayload = None
            if vproc.returncode != 1 or not isinstance(vpayload, dict) or not any(
                f.get("id") == "REQ-MIGR-039" and "VERSION обязателен" in str(f.get("reason", ""))
                for f in vpayload.get("failures", []) if isinstance(f, dict)
            ):
                report.fail("REQ-MIGR-039", "tests/run.py", None,
                            "Гейт не отклонил изменение файлов склада без роста VERSION",
                            "провал REQ-MIGR-039 о VERSION", vproc.stdout.strip()[:180])

            # Пустой diff — провал (REQ-MIGR-038).
            _git(["checkout", "-B", "case-empty", "main"], gate_storage)
            eproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                epayload = json.loads(eproc.stdout)
            except Exception:  # noqa: BLE001
                epayload = None
            if eproc.returncode != 1 or not isinstance(epayload, dict) or not any(
                f.get("id") == "REQ-MIGR-038" and "Пустой diff" in str(f.get("reason", ""))
                for f in epayload.get("failures", []) if isinstance(f, dict)
            ):
                report.fail("REQ-MIGR-038", "tests/run.py", None,
                            "Гейт не отклонил пустой diff",
                            "провал REQ-MIGR-038 «Пустой diff»", eproc.stdout.strip()[:180])

            # VERSION меньше или равен базе — провал (REQ-VER-008, REQ-MIGR-039).
            _git(["checkout", "-B", "case-lower-version", "main"], gate_storage)
            _write_test_file(skill_path, (read_text(skill_path) or "") + "\nДополнение.\n")
            _write_test_file(gate_storage / "VERSIONS",
                             (read_text(gate_storage / "VERSIONS") or "").replace(
                                 "skills/getting-started 3", "skills/getting-started 4", 1))
            _write_test_file(gate_storage / "VERSION", "0.0.1\n")
            commit_pr("case-lower-version")
            lproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                lpayload = json.loads(lproc.stdout)
            except Exception:  # noqa: BLE001
                lpayload = None
            if lproc.returncode != 1 or not isinstance(lpayload, dict) or not any(
                f.get("id") == "REQ-VER-008" and "строго больше" in str(f.get("reason", ""))
                for f in lpayload.get("failures", []) if isinstance(f, dict)
            ):
                report.fail("REQ-MIGR-039", "tests/run.py", None,
                            "Гейт не отклонил VERSION не больше версии из merge-base",
                            "провал роста VERSION", lproc.stdout.strip()[:180])

            # Новый актив с 1 — зелёный PR (REQ-MIGR-039).
            _git(["checkout", "-B", "case-new", "main"], gate_storage)
            _write_test_file(
                gate_storage / "skills" / "wave4-new" / "SKILL.md",
                "---\nname: wave4-new\ndescription: новый актив\n---\n\n# wave4-new\n",
            )
            _write_test_file(gate_storage / "VERSIONS",
                             (read_text(gate_storage / "VERSIONS") or "")
                             + "skills/wave4-new 1\n")
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-new")
            nproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                npayload = json.loads(nproc.stdout)
            except Exception:  # noqa: BLE001
                npayload = None
            if nproc.returncode != 0 or not isinstance(npayload, dict) or npayload.get("ok") is not True:
                report.fail("REQ-MIGR-039", "tests/run.py", None,
                            "Новый актив с номером 1 не прошёл гейт",
                            "код 0 и ok=true", f"код {nproc.returncode}; {nproc.stdout[:180]}")

            # Новый актив с номером не 1 — провал (REQ-MIGR-039).
            _git(["checkout", "-B", "case-new-bad", "main"], gate_storage)
            _write_test_file(
                gate_storage / "skills" / "wave4-new" / "SKILL.md",
                "---\nname: wave4-new\ndescription: новый актив\n---\n\n# wave4-new\n",
            )
            _write_test_file(gate_storage / "VERSIONS",
                             (read_text(gate_storage / "VERSIONS") or "")
                             + "skills/wave4-new 2\n")
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-new-bad")
            nbproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                nbpayload = json.loads(nbproc.stdout)
            except Exception:  # noqa: BLE001
                nbpayload = None
            if nbproc.returncode != 1 or not isinstance(nbpayload, dict) or not any(
                f.get("id") == "REQ-MIGR-039" and "должен иметь версию 1" in str(f.get("reason", ""))
                for f in nbpayload.get("failures", []) if isinstance(f, dict)
            ):
                report.fail("REQ-MIGR-039", "tests/run.py", None,
                            "Гейт не отклонил новый актив с номером не 1",
                            "провал REQ-MIGR-039 о номере 1", nbproc.stdout.strip()[:180])

            # Удалённый актив — запись удалена из VERSIONS, гейт зелёный (REQ-MIGR-039).
            _git(["checkout", "-B", "case-delete", "main"], gate_storage)
            shutil.rmtree(gate_storage / "skills" / "gate-delete")
            _write_test_file(gate_storage / "VERSIONS",
                             (read_text(gate_storage / "VERSIONS") or "").replace(
                                 "skills/gate-delete 1\n", "", 1))
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-delete")
            dproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                dpayload = json.loads(dproc.stdout)
            except Exception:  # noqa: BLE001
                dpayload = None
            if dproc.returncode != 0 or not isinstance(dpayload, dict) or dpayload.get("ok") is not True:
                report.fail("REQ-MIGR-039", "tests/run.py", None,
                            "Удаление актива с удалением записи VERSIONS не прошло гейт",
                            "код 0 и ok=true", f"код {dproc.returncode}; {dproc.stdout[:180]}")

            # Удалённый актив, но запись осталась — провал (REQ-MIGR-039).
            _git(["checkout", "-B", "case-delete-bad", "main"], gate_storage)
            shutil.rmtree(gate_storage / "skills" / "gate-delete")
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-delete-bad")
            dbbproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                dbbpayload = json.loads(dbbproc.stdout)
            except Exception:  # noqa: BLE001
                dbbpayload = None
            if dbbproc.returncode != 1 or not isinstance(dbbpayload, dict) or not any(
                f.get("id") == "REQ-MIGR-039" and "должен быть удалён из VERSIONS" in str(f.get("reason", ""))
                for f in dbbpayload.get("failures", []) if isinstance(f, dict)
            ):
                report.fail("REQ-MIGR-039", "tests/run.py", None,
                            "Гейт не отклонил удалённый актив с оставшейся записью VERSIONS",
                            "провал REQ-MIGR-039 об удалении записи", dbbproc.stdout.strip()[:180])

            # Переименование актива: старая запись удалена, новая с 1 — гейт зелёный (REQ-MIGR-039).
            _git(["checkout", "-B", "case-rename", "main"], gate_storage)
            shutil.move(str(gate_storage / "skills" / "gate-rename"),
                        str(gate_storage / "skills" / "gate-renamed"))
            _write_test_file(
                gate_storage / "skills" / "gate-renamed" / "SKILL.md",
                "---\nname: gate-renamed\ndescription: тест переименования\n---\n\n# gate-renamed\n",
            )
            _write_test_file(gate_storage / "VERSIONS",
                             (read_text(gate_storage / "VERSIONS") or "").replace(
                                 "skills/gate-rename 1\n", "skills/gate-renamed 1\n", 1))
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-rename")
            rproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                rpayload = json.loads(rproc.stdout)
            except Exception:  # noqa: BLE001
                rpayload = None
            if rproc.returncode != 0 or not isinstance(rpayload, dict) or rpayload.get("ok") is not True:
                report.fail("REQ-MIGR-039", "tests/run.py", None,
                            "Переименование актива с удалением старой записи и новой с 1 не прошло гейт",
                            "код 0 и ok=true", f"код {rproc.returncode}; {rproc.stdout[:180]}")

            # Подъём номера неизменённого актива — провал (REQ-MIGR-039).
            _git(["checkout", "-B", "case-unchanged-bump", "main"], gate_storage)
            _write_test_file(skill_path, (read_text(skill_path) or "") + "\nДополнение.\n")
            _write_test_file(gate_storage / "VERSIONS",
                             (read_text(gate_storage / "VERSIONS") or "")
                             .replace("skills/getting-started 3", "skills/getting-started 4", 1)
                             .replace("skills/env-check 1", "skills/env-check 2", 1))
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-unchanged-bump")
            ubproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                ubpayload = json.loads(ubproc.stdout)
            except Exception:  # noqa: BLE001
                ubpayload = None
            if ubproc.returncode != 1 or not isinstance(ubpayload, dict) or not any(
                f.get("id") == "REQ-MIGR-039" and "неизменённого актива" in str(f.get("reason", ""))
                for f in ubpayload.get("failures", []) if isinstance(f, dict)
            ):
                report.fail("REQ-MIGR-039", "tests/run.py", None,
                            "Гейт не отклонил подъём номера неизменённого актива",
                            "провал REQ-MIGR-039 о неизменённом активе", ubproc.stdout.strip()[:180])

            # Корректный PR: изменён актив +1, VERSION вырос — гейт зелёный (REQ-MIGR-038).
            _git(["checkout", "-B", "case-valid", "main"], gate_storage)
            _write_test_file(skill_path, (read_text(skill_path) or "") + "\nДополнение.\n")
            _write_test_file(gate_storage / "VERSIONS",
                             (read_text(gate_storage / "VERSIONS") or "").replace(
                                 "skills/getting-started 3", "skills/getting-started 4", 1))
            _write_test_file(gate_storage / "VERSION", "9.9.9\n")
            commit_pr("case-valid")
            okproc = _run_gate_runner(gate_storage, ["--base", "main", "--json"])
            try:
                okpayload = json.loads(okproc.stdout)
            except Exception:  # noqa: BLE001
                okpayload = None
            if okproc.returncode != 0 or not isinstance(okpayload, dict) or okpayload.get("ok") is not True:
                report.fail("REQ-MIGR-038", "tests/run.py", None,
                            "Корректный PR не прошёл гейт",
                            "код 0 и ok=true", f"код {okproc.returncode}; {okproc.stdout[:200]}")

            # Ошибка запуска/окружения — код 2 (REQ-MIGR-042).
            badproc = _run_gate_runner(gate_storage, ["--base", "no-such-ref", "--json"])
            if badproc.returncode != 2:
                report.fail("REQ-MIGR-042", "tests/run.py", None,
                            "Ошибка базы PR не вернула код 2",
                            "код 2", f"код {badproc.returncode}")


# --------------------------------------------------------------------------
# Запуск и отчёт
# --------------------------------------------------------------------------

def render_text(report: Report, base: str | None) -> str:
    lines: list[str] = []
    for finding in report.failures + report.warnings:
        prefix = "FAIL" if finding.severity == "FAIL" else "WARN"
        line = f"{prefix} {finding.id} {finding.path}:{finding.line if finding.line is not None else 1}"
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
            "line": f.line if f.line is not None else 1,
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
        check_wave3_schema(report)
        check_wave3_install(report)
        check_wave3_launcher(report)
        check_wave3_sync(report)
        check_wave4(report)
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
