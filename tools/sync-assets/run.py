#!/usr/bin/env python3
"""Инструмент sync-assets: версии активов и синхронизация облака с .local.

Одно действие за запуск:
  check [--json]                     сверить облачные версии с .local/VERSIONS
  hash <вид>/<имя>                   посчитать хеш папки актива на лету
  sync <вид>/<имя> [--yes] [--refuse] [--backup|--no-backup]
                                     синхронизировать облачные изменения в .local
  bump <вид>/<имя>                   поднять локальный номер после локального изменения
  publish <вид>/<имя> [--target storage|project] [--no-pr]
                                     скопировать папку в клон репозитория,
                                     создать отдельную ветку и PR
  offer [--asset <вид>/<имя>] --why "<зачем>" [--target storage|project] [--no-pr]
                                     сценарий для человека: выбор из списка →
                                     «зачем» → результат проверок → ссылка
  resolve <вид>/<имя> --rejected|--accepted [--version N] [--yes|--no]
                                     последствия решения по PR (REQ-MIGR)

Правила (REQ-SYNC):
- облачные версии сверяются с первым числом записей .local/VERSIONS;
- синхронизация не выполняется молча, только по согласию человека;
- перенос облачных изменений в .local выполняется слиянием (merge);
- при конфликте инструмент спрашивает человека и не выбирает сторону сам;
- перед слиянием спрашивается, нужна ли копия для отката;
- направление .local -> облако создаёт отдельную git-ветку, обратное — нет;
- хеш папки считается на лету и нигде не хранится;
- значения секретов не читаются и не выводятся.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

KINDS = ("skills", "tools", "agents", "processes", "mcp")
CLOUD_RE = re.compile(r"^(skills|tools|agents|processes|mcp)/([a-z0-9][a-z0-9_-]*) ([1-9]\d*)$")
LOCAL_RE = re.compile(r"^(skills|tools|agents|processes|mcp)/([a-z0-9][a-z0-9_-]*) ([1-9]\d*(?:-[1-9]\d*)?)$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

QUESTION_SYNC = "Синхронизировать с облачной версией?"
QUESTION_BACKUP = "Нужна локальная копия для отката изменений?"
QUESTION_PUBLISH_REMAINING = "Опубликовать оставшиеся локальные изменения в облако?"
SENT_LINK_PREFIX = "Отправлено, статус смотреть здесь:"
FORBIDDEN_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".cer", ".crt", ".jks"}
VERSION_FILE_RE = re.compile(r"^(version|versions|hash)(\.|$)", re.IGNORECASE)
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
ENV_VALUE_RE = re.compile(r"(?i)\b(?:" + "API" + r"_KEY|" + "TO" + r"KEN|PASS" + r"WORD|SEC" + r"RET)"
                          r"\s*=\s*\S+")


class ToolError(RuntimeError):
    pass


def _setup_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _storage_root() -> Path:
    # <склад>/tools/sync-assets/run.py -> <склад>
    return Path(__file__).resolve().parent.parent.parent


def _project_root() -> Path:
    root = Path.cwd().resolve()
    if not (root / "AGENTS.md").is_file() or not (root / "opencode.json").is_file() \
            or not (root / ".local").is_dir():
        raise ToolError(
            "Помощник открыт не из корня папки проекта `desktop/<имя проекта>`. "
            "Откройте папку проекта и повторите команду."
        )
    return root


def _storage(project: Path) -> Path:
    storage = project.parent.parent / "storage"
    if not storage.is_dir() or not (storage / "AGENTS.md").is_file():
        raise ToolError("Склад не найден. Обратитесь к владельцам склада (роль `Maintainer`)")
    return storage


def _read_cloud_versions(path: Path) -> tuple[dict[str, tuple[str, str, int]], list[str]]:
    entries: dict[str, tuple[str, str, int]] = {}
    errors: list[str] = []
    if not path.is_file():
        return entries, [f"Файл не найден: {path}"]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return entries, [f"Не удалось прочитать {path}: {exc}"]
    for lineno, line in enumerate(text.splitlines(), start=1):
        if line == "":
            continue
        m = CLOUD_RE.match(line)
        if not m:
            errors.append(f"{path}:{lineno}: неверный формат записи: {line}")
            continue
        kind, name, ver = m.groups()
        if name.startswith("my-"):
            errors.append(f"{path}:{lineno}: имя my-* недопустимо в облаке")
            continue
        key = f"{kind}/{name}"
        if key in entries:
            errors.append(f"{path}:{lineno}: повтор ключа {key}")
            continue
        entries[key] = (kind, name, int(ver))
    return entries, errors


def _read_local_versions(path: Path) -> tuple[dict[str, dict[str, object]], list[str]]:
    entries: dict[str, dict[str, object]] = {}
    errors: list[str] = []
    if not path.is_file():
        return entries, [f"Файл не найден: {path}"]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return entries, [f"Не удалось прочитать {path}: {exc}"]
    for lineno, line in enumerate(text.splitlines(), start=1):
        if line == "":
            continue
        m = LOCAL_RE.match(line)
        if not m:
            errors.append(f"{path}:{lineno}: неверный формат записи: {line}")
            continue
        kind, name, ver = m.groups()
        key = f"{kind}/{name}"
        if name.startswith("my-"):
            if "-" not in ver:
                errors.append(
                    f"{path}:{lineno}: для my-* нужна пара <облако>-<локально>, получено '{ver}'"
                )
                continue
            cloud_s, local_s = ver.split("-", 1)
            cloud: int | None = int(cloud_s)
            local = int(local_s)
        else:
            if "-" in ver:
                errors.append(
                    f"{path}:{lineno}: форма <облако>-<локально> допустима только для my-*"
                )
                continue
            cloud = None
            local = int(ver)
        if key in entries:
            errors.append(f"{path}:{lineno}: повтор ключа {key}")
            continue
        entries[key] = {"kind": kind, "name": name, "cloud": cloud, "local": local, "ver": ver}
    return entries, errors


def _write_local_version(path: Path, key: str, new_value: str) -> None:
    kind, name = key.split("/", 1)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    replaced = False
    for idx, line in enumerate(lines):
        m = LOCAL_RE.match(line)
        if m and f"{m.group(1)}/{m.group(2)}" == key:
            lines[idx] = f"{kind}/{name} {new_value}"
            replaced = True
            break
    if not replaced:
        lines.append(f"{kind}/{name} {new_value}")
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8", newline="\n")


def _asset_folders(project: Path, storage: Path) -> dict[tuple[str, str], Path]:
    """Облачные папки по уровням: project (приоритет) и storage."""
    folders: dict[tuple[str, str], Path] = {}
    for kind in KINDS:
        base = storage / kind
        if base.is_dir():
            for child in sorted(base.iterdir(), key=lambda p: p.name):
                if child.is_dir() and not child.name.startswith("."):
                    folders[("storage", f"{kind}/{child.name}")] = child
        base = project / kind
        if base.is_dir():
            for child in sorted(base.iterdir(), key=lambda p: p.name):
                if child.is_dir() and not child.name.startswith("."):
                    folders[("project", f"{kind}/{child.name}")] = child
    return folders


def _resolve_cloud(
    project: Path,
    storage: Path,
    local_key: str,
    cloud_storage: dict[str, tuple[str, str, int]],
    cloud_project: dict[str, tuple[str, str, int]],
) -> tuple[str, Path, int, str] | None:
    """Возвращает (уровень, папка, версия, базовое имя) для пары к local my-*."""
    kind, name = local_key.split("/", 1)
    if not name.startswith("my-"):
        return None
    base = name[3:]
    base_key = f"{kind}/{base}"
    # Приоритет облака проекта перед складским (как при поиске активов).
    if base_key in cloud_project:
        path = project / kind / base
        if path.is_dir():
            return "project", path, cloud_project[base_key][2], base
    if base_key in cloud_storage:
        path = storage / kind / base
        if path.is_dir():
            return "storage", path, cloud_storage[base_key][2], base
    return None


def folder_hash(folder: Path) -> str:
    """Хеш содержимого всей папки, считается на лету и нигде не хранится."""
    digest = hashlib.sha256()
    if not folder.is_dir():
        raise ToolError(f"Папка актива не найдена: {folder}")
    files = sorted(
        (p for p in folder.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(folder).as_posix(),
    )
    for path in files:
        rel = path.relative_to(folder).as_posix().encode("utf-8")
        digest.update(rel)
        digest.update(b"\0")
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ToolError(f"Не удалось прочитать файл актива: {exc}") from exc
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def _folders_equal(a: Path, b: Path) -> bool:
    if not a.is_dir() or not b.is_dir():
        return False
    try:
        return folder_hash(a) == folder_hash(b)
    except ToolError:
        return False


def _files_map(folder: Path) -> dict[str, Path]:
    if not folder.is_dir():
        return {}
    return {
        p.relative_to(folder).as_posix(): p
        for p in sorted(folder.rglob("*"), key=lambda x: x.relative_to(folder).as_posix())
        if p.is_file()
    }


def _changes_summary(repo: Path, kind: str, base: str, version: int) -> str:
    """Краткая справка об изменениях: по истории git, если репозиторий доступен."""
    if (repo / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), "log", "--format=%s", "-n", "20", "--",
                 f"{kind}/{base}"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            )
            if proc.returncode == 0:
                subjects = [s.strip() for s in proc.stdout.splitlines() if s.strip()]
                if subjects:
                    return subjects[0]
        except (OSError, subprocess.SubprocessError):
            pass
    return f"изменения облачного актива в версии {version}"


def _print_missed_changes(
    project: Path, storage: Path, kind: str, base: str,
    recorded: int, current: int, level: str,
) -> None:
    repo = project if level == "project" else storage
    print(f"Справка об изменениях за пропущенные версии {recorded + 1}..{current}:")
    for ver in range(recorded + 1, current + 1):
        summary = _changes_summary(repo, kind, base, ver)
        print(f"  - Версия {ver}: {summary}")


def _parse_asset_arg(raw: str) -> tuple[str, str]:
    if "/" not in raw:
        raise ToolError("Укажите актив в виде <вид>/<имя>, например skills/my-rules.")
    kind, name = raw.split("/", 1)
    if kind not in KINDS:
        raise ToolError(f"Неизвестный вид актива '{kind}'. Допустимы: {', '.join(KINDS)}.")
    if not NAME_RE.match(name):
        raise ToolError(
            f"Недопустимое имя актива '{name}'. Имя записывается строчными латинскими "
            "буквами, цифрами, '_' и '-'."
        )
    return kind, name


def _resolve_local_key(local_entries: dict[str, dict[str, object]], kind: str, name: str) -> str | None:
    key = f"{kind}/{name}"
    if key in local_entries:
        return key
    if not name.startswith("my-"):
        alt = f"{kind}/my-{name}"
        if alt in local_entries:
            return alt
    return None


def cmd_check(project: Path, storage: Path, *, as_json: bool = False) -> int:
    cloud_storage, errors_storage = _read_cloud_versions(storage / "VERSIONS")
    cloud_project, errors_project = _read_cloud_versions(project / "VERSIONS")
    local_entries, errors_local = _read_local_versions(project / ".local" / "VERSIONS")
    errors = errors_storage + errors_project + errors_local

    updates: list[dict[str, object]] = []
    local_changes: list[dict[str, object]] = []
    unmatched: list[str] = []

    for key in sorted(local_entries):
        entry = local_entries[key]
        kind = str(entry["kind"])
        name = str(entry["name"])
        recorded = entry["cloud"]
        if recorded is None:
            continue  # личный объект без облачной пары: сверять нечего
        resolved = _resolve_cloud(project, storage, key, cloud_storage, cloud_project)
        if resolved is None:
            unmatched.append(key)
            continue
        level, cloud_folder, current_version, base = resolved
        local_folder = project / ".local" / kind / name
        rec_int = int(recorded)  # type: ignore[arg-type]
        if current_version > rec_int:
            updates.append({
                "key": key, "kind": kind, "name": name, "base": base,
                "level": level, "recorded_cloud": rec_int,
                "local": int(entry["local"]),  # type: ignore[arg-type]
                "cloud": current_version, "cloud_folder": str(cloud_folder),
            })
        elif current_version == rec_int:
            if not _folders_equal(local_folder, cloud_folder):
                local_changes.append({
                    "key": key, "kind": kind, "name": name, "base": base,
                    "level": level, "cloud": current_version,
                })
        # current_version < recorded: облако старше записанного — покажем предупреждение
        elif current_version < rec_int:
            unmatched.append(
                f"{key}: записанная облачная версия {rec_int} больше текущей облачной {current_version}"
            )

    if as_json:
        print(json.dumps({
            "errors": errors,
            "updates": updates,
            "local_changes": local_changes,
            "warnings": unmatched,
        }, ensure_ascii=False, indent=2))
        return 0

    for err in errors:
        print(f"Ошибка VERSIONS: {err}")
    for warn in unmatched:
        print(f"Внимание: {warn}")

    if not updates and not local_changes and not errors:
        print("Облачные версии совпадают с .local/VERSIONS. Синхронизация не нужна.")
        return 0

    for item in updates:
        print(
            f"Обновление: {item['key']} — записано {item['recorded_cloud']}-{item['local']}, "
            f"в облаке {item['cloud']} ({item['level']})."
        )
        _print_missed_changes(
            project, storage, str(item["kind"]), str(item["base"]),
            int(item["recorded_cloud"]), int(item["cloud"]), str(item["level"]),
        )
        print(QUESTION_SYNC)

    for item in local_changes:
        print(
            f"Локальные изменения: {item['key']} отличается от облачного актива "
            f"({item['level']}, версия {item['cloud']})."
        )
        print(
            "Справка об изменениях: локальная копия изменена относительно облака. "
            "Публикация в облако выполняется по просьбе тестировщика через PR; "
            "вопрос о публикации задаётся только после принятого PR при расхождении хешей."
        )
    return 0


def cmd_bump(project: Path, raw: str) -> int:
    """Поднимает локальный номер записи .local/VERSIONS по решению тестировщика."""
    kind, name = _parse_asset_arg(raw)
    local_entries, errors = _read_local_versions(project / ".local" / "VERSIONS")
    if errors:
        for err in errors:
            print(f"Ошибка VERSIONS: {err}")
        return 1
    key = _resolve_local_key(local_entries, kind, name)
    if key is None:
        raise ToolError(f"Запись {kind}/{name} не найдена в .local/VERSIONS.")
    entry = local_entries[key]
    display_name = str(entry["name"])
    local_num = int(entry["local"]) + 1
    cloud = entry["cloud"]
    if cloud is None:
        new_value = str(local_num)
    else:
        new_value = f"{int(cloud)}-{local_num}"
    _write_local_version(project / ".local" / "VERSIONS", key, new_value)
    print(f"Локальный номер увеличен: {kind}/{display_name} {new_value}.")
    return 0


def cmd_hash(project: Path, storage: Path, raw: str) -> int:
    kind, name = _parse_asset_arg(raw)
    candidates = [
        project / ".local" / kind / name,
        project / kind / name,
        storage / kind / name,
    ]
    for folder in candidates:
        if folder.is_dir():
            print(f"Хеш {kind}/{name}: {folder_hash(folder)}")
            return 0
    raise ToolError(f"Папка актива {kind}/{name} не найдена в .local, проекте или складе.")


def _ask_yes_no(question: str) -> bool | None:
    if not sys.stdin.isatty():
        print(f"{question} [y/N]")
        return None
    try:
        answer = input(f"{question} [y/N]: ").strip().lower()
    except EOFError:
        return None
    return answer in ("y", "yes", "д", "да")


def _update_version_for_sync(project: Path, key: str, cloud: int, local: int) -> None:
    _write_local_version(project / ".local" / "VERSIONS", key, f"{cloud}-{local}")


def cmd_sync(project: Path, storage: Path, raw: str, *,
             agree: bool, refuse: bool, backup: bool | None) -> int:
    kind, name = _parse_asset_arg(raw)
    cloud_storage, errors_storage = _read_cloud_versions(storage / "VERSIONS")
    cloud_project, errors_project = _read_cloud_versions(project / "VERSIONS")
    local_entries, errors_local = _read_local_versions(project / ".local" / "VERSIONS")
    errors = errors_storage + errors_project + errors_local
    if errors:
        for err in errors:
            print(f"Ошибка VERSIONS: {err}")
        return 1
    key = _resolve_local_key(local_entries, kind, name)
    if key is None:
        raise ToolError(f"Запись {kind}/{name} не найдена в .local/VERSIONS.")
    entry = local_entries[key]
    display_name = str(entry["name"])
    if entry["cloud"] is None:
        raise ToolError(
            f"{key} — личный объект без облачной пары; синхронизировать нечего. "
            "Опубликуйте его через действие «Предложить на склад»."
        )
    if not display_name.startswith("my-"):
        raise ToolError(
            f"{key} не является копией облачного актива my-<имя>; синхронизация облака не применяется."
        )
    resolved = _resolve_cloud(project, storage, key, cloud_storage, cloud_project)
    if resolved is None:
        raise ToolError(
            f"Облачный актив для {key} не найден в VERSIONS склада или проекта. "
            "Проверьте запись .local/VERSIONS или удалите лишнюю запись."
        )
    level, cloud_folder, current_version, base = resolved
    recorded = int(entry["cloud"])  # type: ignore[arg-type]
    local_num = int(entry["local"])  # type: ignore[arg-type]
    if current_version <= recorded:
        print("Облачных изменений для синхронизации нет.")
        return 0

    print(
        f"Обновление: {key} — записано {recorded}-{local_num}, в облаке {current_version} ({level})."
    )
    _print_missed_changes(project, storage, kind, base, recorded, current_version, level)

    if agree and refuse:
        raise ToolError("Нельзя одновременно указать согласие (--yes) и отказ (--refuse).")

    if not agree and not refuse:
        consent = _ask_yes_no(QUESTION_SYNC)
        if consent is None:
            print(
                "Ответ не получен: синхронизация молча не выполняется. "
                "Повторите с --yes (согласие) или --refuse (отказ)."
            )
            return 0
        if not consent:
            refuse = True
        else:
            agree = True

    if refuse:
        # REQ-SYNC-026: первое число становится версией облака, второе не меняется;
        # локальный номер при отказе не увеличивается, повторно та же версия не предлагается.
        _update_version_for_sync(project, key, current_version, local_num)
        print(
            f"Синхронизация отклонена: копия остаётся my-<имя> ({key}), локальный номер не изменён; "
            f"в .local/VERSIONS записано {current_version}-{local_num}."
        )
        return 0

    # Согласие получено. Перед слиянием спрашиваем про копию для отката.
    need_backup = backup
    if need_backup is None:
        need_backup = _ask_yes_no(QUESTION_BACKUP)
        if need_backup is None:
            print(
                "Ответ о копии для отката не получен; слияние не выполнено. "
                "Повторите с --backup или --no-backup."
            )
            return 0

    local_folder = project / ".local" / kind / display_name
    if not local_folder.is_dir():
        raise ToolError(
            f"Папка локальной копии не найдена: {local_folder}. "
            "Восстановите копию или уберите запись из .local/VERSIONS."
        )
    if not cloud_folder.is_dir():
        raise ToolError(f"Папка облачного актива не найдена: {cloud_folder}.")

    cloud_files = _files_map(cloud_folder)
    local_files = _files_map(local_folder)
    conflicts = sorted(
        rel for rel, src in cloud_files.items()
        if rel in local_files and src.read_bytes() != local_files[rel].read_bytes()
    )
    if conflicts:
        print("Конфликт слияния облачных изменений с локальными файлами:")
        for rel in conflicts:
            print(f"  - {rel}")
        print(
            "Помощник не выбирает сторону сам. Решите, как объединить эти файлы, "
            "и повторите синхронизацию. Изменения не применены."
        )
        return 1

    backup_path: Path | None = None
    if need_backup:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        rollback_root = project / ".cache" / "rollback" / kind / display_name
        backup_path = rollback_root / stamp
        counter = 1
        while backup_path.exists():
            backup_path = rollback_root / f"{stamp}-{counter}"
            counter += 1
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(local_folder, backup_path)
        print(f"Копия для отката сохранена: {backup_path}")

    # Слияние: переносим только новые для локальной копии файлы облака;
    # файлы, изменённые локально, уже отсечены как конфликт; локальные
    # файлы, которых нет в облаке, остаются на месте.
    copied = 0
    for rel, src in cloud_files.items():
        dst = local_folder / rel
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
    _update_version_for_sync(project, key, current_version, local_num)
    print(
        f"Синхронизация выполнена: {key} обновлён слиянием (перенесено файлов: {copied}); "
        f"в .local/VERSIONS записано {current_version}-{local_num}."
    )
    return 0


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ToolError(f"Не удалось запустить git: {exc}") from exc


def _extract_url(text: str) -> str:
    m = re.search(r"https?://\S+", text)
    return m.group(0).rstrip(".,;)") if m else ""


def _remote_link(repo: Path, branch: str) -> str:
    """Ссылка «статус смотреть здесь» по адресу удалённого репозитория."""
    proc = _run_git(["remote", "get-url", "origin"], repo)
    url = proc.stdout.strip() if proc.returncode == 0 else ""
    if url:
        if url.startswith("git@") and ":" in url:
            host, path = url.split(":", 1)
            url = f"https://{host[4:]}/{path}"
        if url.endswith(".git"):
            url = url[:-4]
        return f"{url}/-/merge_requests/new?merge_request[source_branch]={branch}"
    return f"{repo} (ветка {branch})"


def _try_create_pr(repo: Path, branch: str, title: str, body: str) -> str | None:
    """Пытается создать PR/MR локальным клиентом, если он доступен.

    Возвращает ссылку на PR/MR (или None, если клиент недоступен).
    Секреты и токены инструмент не запрашивает и не выводит.
    """
    if shutil.which("gh"):
        try:
            proc = subprocess.run(
                ["gh", "pr", "create", "--title", title, "--body", body, "--head", branch],
                cwd=str(repo), capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"PR не создан автоматически: {exc}")
        else:
            if proc.returncode == 0:
                if proc.stdout.strip():
                    print(proc.stdout.strip())
                return _extract_url(proc.stdout) or _remote_link(repo, branch)
            print(f"PR не создан автоматически: {proc.stderr.strip()[:200]}")
    if shutil.which("glab"):
        try:
            proc = subprocess.run(
                ["glab", "mr", "create", "--title", title, "--description", body,
                 "--source-branch", branch, "--yes"],
                cwd=str(repo), capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"MR не создан автоматически: {exc}")
        else:
            if proc.returncode == 0:
                if proc.stdout.strip():
                    print(proc.stdout.strip())
                return _extract_url(proc.stdout) or _remote_link(repo, branch)
            print(f"MR не создан автоматически: {proc.stderr.strip()[:200]}")
    return None


def _validate_asset_folder(folder: Path, kind: str, name: str) -> list[str]:
    """Машинные проверки перед публикацией (REQ-MIGR-024/035): без вывода значений."""
    errors: list[str] = []
    if not NAME_RE.match(name) or name != name.lower():
        errors.append(
            f"имя '{name}' не соответствует правилу: имя равно имени папки строчными буквами"
        )
    if not folder.is_dir():
        errors.append(f"папка актива не найдена: {folder}")
        return errors
    for path in sorted((p for p in folder.rglob("*") if p.is_file()),
                       key=lambda p: p.relative_to(folder).as_posix()):
        relp = path.relative_to(folder).as_posix()
        low_name = path.name.lower()
        if low_name == ".env" or low_name.startswith(".env."):
            errors.append(f"{relp}: запрещённый файл .env (секреты в склад не переносятся)")
            continue
        if path.suffix.lower() in FORBIDDEN_EXTENSIONS:
            errors.append(f"{relp}: запрещённый файл ключа/сертификата")
            continue
        if VERSION_FILE_RE.match(path.name):
            errors.append(f"{relp}: файл версии/хеша внутри папки актива недопустим")
            continue
        parts = set(path.relative_to(folder).parts)
        if ".local" in parts or ".cache" in parts:
            errors.append(f"{relp}: запрещённая папка .local/.cache")
            continue
        try:
            raw = path.read_bytes()
        except OSError as exc:
            errors.append(f"{relp}: не удалось прочитать файл: {exc}")
            continue
        if b"\x00" in raw:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for pattern, label in SECRET_PATTERNS:
            if pattern.search(text):
                errors.append(f"{relp}: похоже на секрет ({label}); значения не выводятся")
                break
        else:
            if ENV_VALUE_RE.search(text):
                errors.append(f"{relp}: похоже на значение секрета в переменной; значения не выводятся")
    return errors


def _state_path(project: Path, kind: str, base: str) -> Path:
    return project / ".cache" / "publish" / f"{kind}__{base}.json"


def _save_publish_state(project: Path, state: dict[str, object]) -> None:
    path = _state_path(project, str(state["kind"]), str(state["base"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8", newline="\n")


def _load_publish_state(project: Path, kind: str, base: str) -> dict[str, object] | None:
    path = _state_path(project, kind, base)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _clear_publish_state(project: Path, kind: str, base: str) -> None:
    path = _state_path(project, kind, base)
    if path.is_file():
        try:
            path.unlink()
        except OSError:
            pass


def _publish_asset(
    project: Path,
    storage: Path,
    kind: str,
    name: str,
    *,
    target: str | None,
    no_pr: bool,
    why: str | None = None,
) -> int:
    source = project / ".local" / kind / name
    if not source.is_dir():
        raise ToolError(f"Папка локального актива не найдена: {source}. Изменение начинается в .local.")
    base = name[3:] if name.startswith("my-") else name
    if not base or not NAME_RE.match(base):
        raise ToolError(
            f"Недопустимое облачное имя '{base}'. Имя актива равно имени его папки строчными буквами."
        )
    cloud_storage, _ = _read_cloud_versions(storage / "VERSIONS")
    cloud_project, _ = _read_cloud_versions(project / "VERSIONS")
    base_key = f"{kind}/{base}"

    if target is None:
        if base_key in cloud_project:
            target = "project"
        elif base_key in cloud_storage:
            target = "storage"
        else:
            target = "storage"
    if target not in ("storage", "project"):
        raise ToolError("Цель публикации: storage или project.")

    if target == "storage":
        repo = storage
        dest = storage / kind / base
        dest_rel = f"{kind}/{base}"
        cloud_versions = cloud_storage
    else:
        repo = project.parent  # git-репозиторий рабочего стола desktop
        dest = project / kind / base
        dest_rel = f"{project.name}/{kind}/{base}"
        cloud_versions = cloud_project

    occupied = base_key in cloud_versions or dest.exists()
    errors = _validate_asset_folder(source, kind, name)
    print("Результат проверок:")
    if errors:
        for err in errors:
            print(f"FAIL REQ-MIGR-035 {kind}/{name} — {err}")
        print("Проверка не пройдена: публикация остановлена, ничего не скопировано.")
        return 1
    print(f"  OK — имя {kind}/{base}, секреты и запрещённые файлы не найдены.")
    if occupied:
        print(
            f"Имя {kind}/{base} уже занято в облаке ({target}): PR считается изменением "
            "существующего объекта с подъёмом его версии; дубль имени не создаётся."
        )
    else:
        print(f"  OK — новый актив {kind}/{base} в облаке ({target}).")
    print("  OK — подъём номера в VERSIONS проверяет принимающий в PR (до merge).")

    if not (repo / ".git").exists():
        raise ToolError(
            f"Репозиторий не является git-клоном: {repo}. "
            "Публикация идёт через отдельную git-ветку и PR."
        )

    current_branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
    if current_branch.returncode != 0:
        raise ToolError(f"Не удалось определить текущую ветку репозитория: {current_branch.stderr.strip()}")
    branch = f"publish/{kind}-{base}-{time.strftime('%Y%m%d-%H%M%S')}"
    existing_names = {line.strip() for line in _run_git(["branch", "--format=%(refname:short)"], repo).stdout.splitlines()}
    suffix = 1
    candidate_branch = branch
    while candidate_branch in existing_names:
        suffix += 1
        candidate_branch = f"{branch}-{suffix}"
    branch = candidate_branch
    checkout = _run_git(["checkout", "-b", branch], repo)
    if checkout.returncode != 0:
        raise ToolError(f"Не удалось создать git-ветку {branch}: {checkout.stderr.strip()}")

    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, dest)

    add = _run_git(["add", "--", dest_rel], repo)
    if add.returncode != 0:
        raise ToolError(f"Не удалось добавить папку в git: {add.stderr.strip()}")
    message = f"Публикация {kind}/{base} из .local"
    if why:
        message += f": {why}"
    commit = _run_git(
        ["-c", "user.name=Агент QA", "-c", "user.email=qa@local", "commit", "-m", message],
        repo,
    )
    if commit.returncode != 0:
        raise ToolError(f"Не удалось создать коммит публикации: {commit.stderr.strip()}")

    title = f"Публикация {kind}/{base}"
    body = (
        f"Папка {kind}/{base} скопирована из .local в {target}. "
        "Облачный номер в VERSIONS поднимает принимающий PR (до merge)."
    )
    if why:
        body += f"\nЗачем: {why}"
    print(f"Папка скопирована: {source} -> {dest}")
    print(f"Создана отдельная git-ветка: {branch}")
    print(f"Создан коммит: {message}")
    link = _remote_link(repo, branch)
    if no_pr:
        print(f"PR не создавался (--no-pr). Создайте PR/MR для ветки {branch} в {repo}.")
    else:
        url = _try_create_pr(repo, branch, title, body)
        if url:
            link = url
            print("Создан запрос на слияние (merge request / PR).")
        else:
            print(
                f"Ветка и копия готовы. Автоматический клиент PR недоступен: "
                f"создайте PR/MR для ветки {branch} в репозитории {repo} вручную."
            )
    print(f"{SENT_LINK_PREFIX} {link}")
    _save_publish_state(project, {
        "kind": kind, "base": base, "source_name": name, "target": target,
        "branch": branch, "link": link, "repo": str(repo),
        "dest_rel": dest_rel, "why": why or "",
    })
    return 0


def cmd_publish(project: Path, storage: Path, raw: str, *,
                target: str | None, no_pr: bool) -> int:
    kind, name = _parse_asset_arg(raw)
    return _publish_asset(project, storage, kind, name, target=target, no_pr=no_pr)


def _remove_local_version(path: Path, key: str) -> None:
    if not path.is_file():
        return
    lines = path.read_text(encoding="utf-8").splitlines()
    kept: list[str] = []
    for line in lines:
        m = LOCAL_RE.match(line)
        if m and f"{m.group(1)}/{m.group(2)}" == key:
            continue
        kept.append(line)
    path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8", newline="\n")


def _print_local_changes_summary(local_folder: Path, cloud_folder: Path) -> None:
    local_files = _files_map(local_folder)
    cloud_files = _files_map(cloud_folder)
    print("Справка об изменениях (остались локальные доработки после подтверждения PR):")
    for relp in sorted(set(local_files) | set(cloud_files)):
        if relp not in local_files:
            print(f"  - только в облаке: {relp}")
        elif relp not in cloud_files:
            print(f"  - только локально: {relp}")
        else:
            try:
                same = local_files[relp].read_bytes() == cloud_files[relp].read_bytes()
            except OSError:
                same = False
            if not same:
                print(f"  - изменён локально: {relp}")


def _cloud_version(project: Path, storage: Path, target: str, kind: str, base: str) -> int | None:
    if target == "project":
        entries, _ = _read_cloud_versions(project / "VERSIONS")
    else:
        entries, _ = _read_cloud_versions(storage / "VERSIONS")
    item = entries.get(f"{kind}/{base}")
    return int(item[2]) if item else None


def cmd_resolve(
    project: Path,
    storage: Path,
    raw: str,
    *,
    outcome: str,
    pr_version: int | None,
    publish_remaining: bool | None,
    no_pr: bool,
    target_override: str | None = None,
) -> int:
    """Последствия решения по PR (REQ-MIGR-031/032/043/044/045)."""
    kind, name = _parse_asset_arg(raw)
    base = name[3:] if name.startswith("my-") else name
    state = _load_publish_state(project, kind, base) or {}
    cloud_storage, _ = _read_cloud_versions(storage / "VERSIONS")
    cloud_project, _ = _read_cloud_versions(project / "VERSIONS")
    base_key = f"{kind}/{base}"
    if target_override:
        target = target_override
    elif state.get("target") in ("storage", "project"):
        target = str(state["target"])
    elif base_key in cloud_project:
        target = "project"
    elif base_key in cloud_storage:
        target = "storage"
    else:
        target = "storage"
    if target not in ("storage", "project"):
        raise ToolError("Цель публикации: storage или project.")
    if target == "project":
        repo = project.parent
        dest = project / kind / base
        dest_rel = f"{project.name}/{kind}/{base}"
    else:
        repo = storage
        dest = storage / kind / base
        dest_rel = f"{kind}/{base}"

    if outcome == "rejected":
        if dest.is_dir():
            shutil.rmtree(dest)
            if (repo / ".git").exists():
                _run_git(["add", "-A", "--", dest_rel], repo)
                _run_git(
                    ["-c", "user.name=Агент QA", "-c", "user.email=qa@local", "commit", "-m",
                     f"Отклонение PR: удалена скопированная папка {kind}/{base}"],
                    repo,
                )
            print(f"PR отклонён: скопированная в цель папка {dest} удалена.")
        else:
            print(f"PR отклонён: скопированной папки в цели нет ({dest}).")
        print(f"Локальная копия в .local осталась без изменений: {project / '.local' / kind / name}.")
        _clear_publish_state(project, kind, base)
        return 0

    if outcome != "accepted":
        raise ToolError("Решение по PR: accepted или rejected.")

    if pr_version is None:
        pr_version = _cloud_version(project, storage, target, kind, base)
        if pr_version is None:
            raise ToolError(
                f"Не найдена версия облачного актива {kind}/{base} в VERSIONS ({target}). "
                "Укажите версию согласованного PR: --version <N>."
            )
    if pr_version < 1:
        raise ToolError("Версия согласованного PR должна быть положительным числом.")

    preferred = str(state.get("source_name") or name)
    candidates: list[str] = []
    for cand in (preferred, f"my-{base}", base):
        if cand not in candidates:
            candidates.append(cand)
    local_name: str | None = None
    local_dir: Path | None = None
    for cand in candidates:
        folder = project / ".local" / kind / cand
        if folder.is_dir():
            local_name = cand
            local_dir = folder
            break

    if local_dir is None or local_name is None:
        print(
            "PR принят. Связанной папки в .local нет — процесс завершён."
        )
        _clear_publish_state(project, kind, base)
        return 0

    local_versions_path = project / ".local" / "VERSIONS"
    if dest.is_dir() and local_dir.is_dir() and _folders_equal(local_dir, dest):
        shutil.rmtree(local_dir)
        _remove_local_version(local_versions_path, f"{kind}/{local_name}")
        print(
            "PR принят. Хеши всей папки совпали: локальная копия "
            f"{kind}/{local_name} удалена; запись <N>-1 не выставляется."
        )
        _clear_publish_state(project, kind, base)
        return 0

    _print_local_changes_summary(local_dir, dest)
    final_name = f"my-{base}"
    final_dir = project / ".local" / kind / final_name
    if final_name != local_name:
        if final_dir.exists():
            raise ToolError(
                f"Не удалось переименовать локальную копию в {final_name}: папка уже существует."
            )
        shutil.move(str(local_dir), str(final_dir))
        _remove_local_version(local_versions_path, f"{kind}/{local_name}")
        local_name = final_name
        local_dir = final_dir
    _write_local_version(local_versions_path, f"{kind}/{final_name}", f"{pr_version}-1")
    print(
        f"PR принят. Хеши расходятся: локальная копия остаётся {kind}/{final_name}; "
        f"в .local/VERSIONS записано {kind}/{final_name} {pr_version}-1 "
        "(N — версия согласованного PR, локальная версия — базовая 1; "
        "локальный номер дополнительно не меняется)."
    )
    print(QUESTION_PUBLISH_REMAINING)
    answer = publish_remaining
    if answer is None:
        answer = _ask_yes_no(QUESTION_PUBLISH_REMAINING)
        if answer is None:
            print(
                "Ответ не получен: локальная копия оставлена как "
                f"my-{base}; локальный номер не изменился."
            )
            _clear_publish_state(project, kind, base)
            print(
                "Проверка облачных версий выполняется отдельно — при следующем запуске "
                "или по просьбе человека."
            )
            return 0
    if answer:
        code = _publish_asset(
            project, storage, kind, final_name, target=target, no_pr=no_pr,
            why="Оставшиеся локальные изменения после принятого PR",
        )
        print(
            "Проверка облачных версий выполняется отдельно — при следующем запуске "
            "или по просьбе человека."
        )
        return code
    print(
        f"Локальная копия оставлена как {kind}/{final_name}; локальный номер не изменился."
    )
    _clear_publish_state(project, kind, base)
    print(
        "Проверка облачных версий выполняется отдельно — при следующем запуске "
        "или по просьбе человека."
    )
    return 0


def _local_asset_list(project: Path) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for kind in KINDS:
        base = project / ".local" / kind
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir(), key=lambda p: p.name):
            if child.is_dir() and not child.name.startswith(".") and NAME_RE.match(child.name):
                result.append((kind, child.name))
    return result


def cmd_offer(
    project: Path,
    storage: Path,
    *,
    asset: str | None,
    why: str | None,
    target: str,
    no_pr: bool,
) -> int:
    """Сценарий для человека (REQ-MIGR-002/046/047): выбор → «зачем» → проверки → ссылка."""
    assets = _local_asset_list(project)
    print("Выберите из списка, что предлагаете:")
    if not assets:
        print("  (личных активов в .local нет)")
        print("Нет личных активов для переезда на склад: добавьте актив в .local.")
        return 1
    for idx, (kind, name) in enumerate(assets, start=1):
        print(f"  {idx}. {kind}/{name}")
    if target == "storage":
        print("Переезд на склад односторонний: только с рабочего стола на склад (пять видов активов).")

    chosen_kind: str
    chosen_name: str
    if asset:
        chosen_kind, chosen_name = _parse_asset_arg(asset)
        if (chosen_kind, chosen_name) not in assets:
            raise ToolError(
                f"Актив {chosen_kind}/{chosen_name} не найден среди личных активов .local."
            )
        print(f"Выбран актив: {chosen_kind}/{chosen_name}")
    elif sys.stdin.isatty():
        try:
            answer = input("Номер или <вид>/<имя>: ").strip()
        except EOFError:
            answer = ""
        if answer.isdigit():
            number = int(answer)
            if number < 1 or number > len(assets):
                raise ToolError("Нет актива с таким номером.")
            chosen_kind, chosen_name = assets[number - 1]
        else:
            chosen_kind, chosen_name = _parse_asset_arg(answer)
            if (chosen_kind, chosen_name) not in assets:
                raise ToolError(f"Актив {chosen_kind}/{chosen_name} не найден в .local.")
        print(f"Выбран актив: {chosen_kind}/{chosen_name}")
    else:
        raise ToolError("Выберите актив из списка: --asset <вид>/<имя>.")

    if why is None and sys.stdin.isatty():
        try:
            why = input("Зачем предлагаете? (одна строка): ")
        except EOFError:
            why = ""
    why_line = (why or "").strip()
    if not why_line or len(why_line.splitlines()) > 1:
        raise ToolError("Напишите одну строку «зачем»: --why \"...\".")
    print(f"Зачем: {why_line}")

    print("Шаг 3: результат проверок")
    return _publish_asset(
        project, storage, chosen_kind, chosen_name,
        target=target, no_pr=no_pr, why=why_line,
    )


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    parser = argparse.ArgumentParser(
        description="Версии активов и синхронизация облака с .local (sync-assets).",
    )
    sub = parser.add_subparsers(dest="command")
    p_check = sub.add_parser("check", help="сверить облачные версии с .local/VERSIONS")
    p_check.add_argument("--json", action="store_true", dest="as_json")
    p_hash = sub.add_parser("hash", help="посчитать хеш папки актива на лету")
    p_hash.add_argument("asset")
    p_sync = sub.add_parser("sync", help="синхронизировать облачные изменения в .local")
    p_sync.add_argument("asset")
    p_sync.add_argument("--yes", action="store_true", help="согласие на синхронизацию")
    p_sync.add_argument("--refuse", action="store_true", help="отказ от синхронизации")
    p_sync.add_argument("--backup", dest="backup", action="store_true", default=None,
                        help="сохранить копию для отката")
    p_sync.add_argument("--no-backup", dest="backup", action="store_false",
                        help="не сохранять копию для отката")
    p_bump = sub.add_parser("bump", help="поднять локальный номер записи после локального изменения")
    p_bump.add_argument("asset")
    p_pub = sub.add_parser("publish", help="скопировать папку в клон репозитория и создать PR")
    p_pub.add_argument("asset")
    p_pub.add_argument("--target", choices=["storage", "project"], default=None)
    p_pub.add_argument("--no-pr", action="store_true", help="только ветка и копия, без PR")
    p_offer = sub.add_parser(
        "offer", help="предложить личный актив на склад (выбор → «зачем» → проверки → ссылка)",
    )
    p_offer.add_argument("--asset", default=None, help="актив <вид>/<имя>; без него — выбор из списка")
    p_offer.add_argument("--why", default=None, help="одна строка «зачем»")
    p_offer.add_argument("--target", choices=["storage", "project"], default="storage")
    p_offer.add_argument("--no-pr", action="store_true", help="только ветка и копия, без PR")
    p_res = sub.add_parser("resolve", help="последствия решения по PR: отклонён или принят")
    p_res.add_argument("asset")
    p_res.add_argument("--rejected", action="store_true", help="PR отклонён")
    p_res.add_argument("--accepted", action="store_true", help="PR принят")
    p_res.add_argument("--version", type=int, default=None,
                       help="версия согласованного PR (N для записи <N>-1)")
    p_res.add_argument("--yes", dest="publish_remaining", action="store_true", default=None,
                       help="согласие опубликовать оставшиеся локальные изменения")
    p_res.add_argument("--no", dest="publish_remaining", action="store_false",
                       help="отказ публиковать оставшиеся локальные изменения")
    p_res.add_argument("--target", choices=["storage", "project"], default=None)
    p_res.add_argument("--no-pr", action="store_true", help="при публикации не создавать PR автоматически")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        project = _project_root()
        storage = _storage(project)
        command = args.command or "check"
        if command == "check":
            return cmd_check(project, storage, as_json=getattr(args, "as_json", False))
        if command == "hash":
            return cmd_hash(project, storage, args.asset)
        if command == "sync":
            return cmd_sync(
                project, storage, args.asset,
                agree=args.yes, refuse=args.refuse, backup=args.backup,
            )
        if command == "bump":
            return cmd_bump(project, args.asset)
        if command == "publish":
            return cmd_publish(project, storage, args.asset,
                               target=args.target, no_pr=args.no_pr)
        if command == "offer":
            return cmd_offer(
                project, storage, asset=args.asset, why=args.why,
                target=args.target, no_pr=args.no_pr,
            )
        if command == "resolve":
            if args.rejected and args.accepted:
                raise ToolError("Нельзя одновременно указать --rejected и --accepted.")
            if not args.rejected and not args.accepted:
                raise ToolError("Укажите решение по PR: --accepted или --rejected.")
            outcome = "accepted" if args.accepted else "rejected"
            return cmd_resolve(
                project, storage, args.asset, outcome=outcome, pr_version=args.version,
                publish_remaining=args.publish_remaining, no_pr=args.no_pr,
                target_override=args.target,
            )
        return 2
    except ToolError as exc:
        print(f"sync-assets: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"sync-assets: внутренняя ошибка: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
