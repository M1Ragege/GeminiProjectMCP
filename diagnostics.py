"""PC Diagnostic Mode: dynamic ProjectRegistry, safe folder discovery, Windows approval, and read-only system probes."""

from __future__ import annotations

from collections import deque
import csv
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import fnmatch
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import threading
import time
from typing import Any, Callable

from workspace import (
    Workspace,
    WorkspaceError,
    is_link,
    is_sensitive_directory,
)


DEFAULT_GRANT_TTL_MINUTES = 60
MAX_GRANT_TTL_MINUTES = 240
MAX_SESSION_GRANTS = 12
DEFAULT_FIND_MAX_RESULTS = 20
MAX_FIND_RESULTS = 50
DEFAULT_FIND_DEPTH = 4
MAX_FIND_DEPTH = 6
DEFAULT_FIND_TIMEOUT = 3.0
MAX_FIND_TIMEOUT = 5.0
MAX_FIND_VISITED = 25_000
MAX_REASON_LEN = 300
MAX_QUERY_LEN = 120
MAX_SOURCE_LEN = 120
MAX_EVENT_MESSAGE_CHARS = 600

ALLOWED_EVENT_LOGS = ("Application", "System", "Setup")
ALLOWED_EVENT_LEVELS: dict[str, tuple[int, ...]] = {
    "Critical": (1,),
    "Error": (1, 2),
    "Warning": (1, 2, 3),
    "All": (1, 2, 3, 4),
}
ALLOWED_PROCESS_SORTS = ("memory", "name", "pid", "threads")

FIND_SKIP_NAMES = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".next",
    ".cache", "cache", "code cache", "gpucache", "shader_cache",
    "winsxs", "assembly", "package cache", "installer", "softwaredistribution",
})

_DRIVE_TYPES = {
    2: "removable",
    3: "fixed",
    4: "network",
    5: "cdrom",
    6: "ramdisk",
}

_MB_YESNO = 0x00000004
_MB_ICONQUESTION = 0x00000020
_MB_DEFBUTTON2 = 0x00000100
_MB_SETFOREGROUND = 0x00010000
_MB_TOPMOST = 0x00040000
_IDYES = 6


class DiagnosticError(RuntimeError):
    """Raised when a PC diagnostic check, folder search, or access request fails."""


@dataclass(frozen=True)
class ProjectEntry:
    workspace: Workspace
    read_only: bool
    temporary: bool = False
    reason: str = ""
    expires_at: float | None = None

    @property
    def name(self) -> str:
        return self.workspace.root.name

    @property
    def root(self) -> Path:
        return self.workspace.root


def _norm_path(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def compute_project_aliases(roots: tuple[Path, ...] | list[Path]) -> list[str | None]:
    """Compute short unique aliases for roots sharing a casefolded folder name."""
    counts: dict[str, int] = {}
    for root in roots:
        key = root.name.casefold()
        counts[key] = counts.get(key, 0) + 1
    aliases: list[str | None] = [None] * len(roots)
    groups: dict[str, list[int]] = {}
    for idx, root in enumerate(roots):
        key = root.name.casefold()
        if counts[key] > 1:
            groups.setdefault(key, []).append(idx)
    for indices in groups.values():
        parent_lists = [
            [p.name for p in reversed(roots[idx].parents) if p.name]
            for idx in indices
        ]
        assigned: dict[int, str] = {}
        for depth in (1, 2):
            proposals: dict[int, str] = {}
            seen: dict[str, int] = {}
            for pos, idx in enumerate(indices):
                parts = parent_lists[pos][-depth:]
                suffix = "/".join(parts) if parts else str(roots[idx])
                alias = f"{roots[idx].name} ({suffix})"
                proposals[idx] = alias
                seen[alias.casefold()] = seen.get(alias.casefold(), 0) + 1
            if all(seen[a.casefold()] == 1 for a in proposals.values()):
                assigned = proposals
                break
        if not assigned:
            for pos, idx in enumerate(indices, 1):
                assigned[idx] = f"{roots[idx].name} (#{pos})"
        for idx, alias in assigned.items():
            aliases[idx] = alias
    return aliases


def _broad_blocked_directories() -> set[str]:
    """Broad top-level containers that should never be granted wholesale."""
    blocked: set[str] = set()
    try:
        home = Path.home().resolve()
        blocked.add(_norm_path(home))
        if home.parent != home:
            blocked.add(_norm_path(home.parent))
        for sub in ("AppData", r"AppData\Local", r"AppData\LocalLow", r"AppData\Roaming"):
            candidate = home / sub
            if candidate.exists():
                blocked.add(_norm_path(candidate.resolve()))
    except OSError:
        pass
    for env_name in (
        "LOCALAPPDATA", "APPDATA", "PROGRAMDATA",
        "ProgramFiles", "ProgramFiles(x86)", "SystemRoot", "USERPROFILE",
    ):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            try:
                blocked.add(_norm_path(Path(raw).resolve()))
            except OSError:
                blocked.add(_norm_path(raw))
    return blocked


def validate_grant_candidate(raw_path: str) -> Path:
    """Validate that raw_path is a real, non-sensitive subdirectory suitable for read-only session access."""
    if not isinstance(raw_path, str) or not raw_path.strip() or len(raw_path) > 1024 or "\x00" in raw_path:
        raise DiagnosticError("Укажите корректный абсолютный путь к папке.")
    candidate = Path(raw_path.strip().strip('"'))
    if not candidate.is_absolute():
        raise DiagnosticError("Укажите абсолютный путь к папке на диске.")
    try:
        raw_info = candidate.lstat()
    except OSError as exc:
        raise DiagnosticError(f"Папка не найдена: {candidate}") from exc
    if is_link(raw_info):
        raise DiagnosticError("Ссылки и точки подключения (junction/symlink) запрещены.")
    if not stat.S_ISDIR(raw_info.st_mode):
        raise DiagnosticError(f"Путь не является папкой: {candidate}")

    try:
        resolved = candidate.resolve(strict=True)
        resolved_info = resolved.lstat()
    except OSError as exc:
        raise DiagnosticError(f"Не удалось проверить папку: {candidate}") from exc
    if is_link(resolved_info) or not stat.S_ISDIR(resolved_info.st_mode):
        raise DiagnosticError("Ссылки и не-папки запрещены.")

    if resolved.parent == resolved:
        raise DiagnosticError("Нельзя выдавать доступ ко всему диску целиком. Выберите конкретную подпапку.")
    if _norm_path(resolved) in _broad_blocked_directories():
        raise DiagnosticError(
            "Нельзя выдавать доступ к системному корню профиля или AppData/Program Files целиком. "
            "Выберите конкретную подпапку приложения или логов."
        )
    if is_sensitive_directory(resolved):
        raise DiagnosticError(f"Доступ к чувствительной папке запрещён политикой безопасности: {resolved}")
    return resolved


class ProjectRegistry:
    """Thread-safe registry holding permanent --root projects and temporary read-only session grants."""

    def __init__(
        self,
        permanent: Workspace | tuple[Workspace, ...],
        *,
        default_read_only: bool = False,
        max_session_grants: int = MAX_SESSION_GRANTS,
        clock: Callable[[], float] = time.monotonic,
    ):
        workspaces = (permanent,) if isinstance(permanent, Workspace) else tuple(permanent)
        if not workspaces:
            raise WorkspaceError("No projects configured.")
        self._lock = threading.RLock()
        self._default_read_only = bool(default_read_only)
        self._max_session_grants = max(1, int(max_session_grants))
        self._clock = clock
        self._permanent: dict[str, ProjectEntry] = {}
        for ws in workspaces:
            key = _norm_path(ws.root)
            if key not in self._permanent:
                self._permanent[key] = ProjectEntry(
                    workspace=ws,
                    read_only=self._default_read_only,
                    temporary=False,
                )
        self._grants: dict[str, ProjectEntry] = {}

    def _prune_locked(self) -> None:
        now = self._clock()
        expired = [
            key for key, entry in self._grants.items()
            if entry.expires_at is not None and now >= entry.expires_at
        ]
        for key in expired:
            self._grants.pop(key, None)

    def entries(self) -> tuple[ProjectEntry, ...]:
        with self._lock:
            self._prune_locked()
            return tuple((*self._permanent.values(), *self._grants.values()))

    def workspaces(self) -> tuple[Workspace, ...]:
        return tuple(entry.workspace for entry in self.entries())

    def is_read_only(self, workspace: Workspace) -> bool:
        key = _norm_path(workspace.root)
        with self._lock:
            self._prune_locked()
            if key in self._permanent:
                return self._permanent[key].read_only
            if key in self._grants:
                return True
        return True

    def find_covering_entry(self, path: Path) -> ProjectEntry | None:
        resolved = path.resolve()
        with self._lock:
            self._prune_locked()
            for entry in (*self._permanent.values(), *self._grants.values()):
                try:
                    if resolved == entry.root or resolved.is_relative_to(entry.root):
                        return entry
                except ValueError:
                    continue
        return None

    @staticmethod
    def _format_choices(entries: tuple[ProjectEntry, ...], aliases: list[str | None]) -> str:
        parts = []
        for entry, alias in zip(entries, aliases):
            if alias:
                parts.append(f"{alias} [{entry.root}]")
            else:
                parts.append(entry.name)
        return ", ".join(parts)

    def resolve(self, project: str = "") -> ProjectEntry:
        all_entries = self.entries()
        aliases = compute_project_aliases([entry.root for entry in all_entries])
        if not project:
            if len(all_entries) == 1:
                return all_entries[0]
            choices = self._format_choices(all_entries, aliases)
            raise WorkspaceError(f"Specify a project returned by workspace_info. Available: {choices}.")
        if not isinstance(project, str):
            raise WorkspaceError("project must be a string.")
        key = project.strip()
        if not key:
            if len(all_entries) == 1:
                return all_entries[0]
            choices = self._format_choices(all_entries, aliases)
            raise WorkspaceError(f"Specify a project returned by workspace_info. Available: {choices}.")
        norm_key = _norm_path(key)
        key_folded = key.casefold()
        matches = [
            (entry, alias) for entry, alias in zip(all_entries, aliases)
            if entry.name.casefold() == key_folded
            or (alias is not None and alias.casefold() == key_folded)
            or _norm_path(entry.root) == norm_key
        ]
        if len(matches) > 1:
            conflict = ", ".join(
                f"'{alias}' [{entry.root}]" if alias else str(entry.root)
                for entry, alias in matches
            )
            raise WorkspaceError(
                f"Project name is ambiguous; pass an alias or exact root from workspace_info: {conflict}."
            )
        if not matches:
            choices = self._format_choices(all_entries, aliases)
            raise WorkspaceError(
                f"Use a configured project name, alias, or exact root from workspace_info. Available: {choices}."
            )
        return matches[0][0]

    def grant(
        self,
        path: str | Path,
        *,
        reason: str = "",
        ttl_minutes: int = DEFAULT_GRANT_TTL_MINUTES,
    ) -> ProjectEntry:
        if (
            not isinstance(ttl_minutes, int)
            or isinstance(ttl_minutes, bool)
            or not 1 <= ttl_minutes <= MAX_GRANT_TTL_MINUTES
        ):
            raise DiagnosticError(f"ttl_minutes должен быть от 1 до {MAX_GRANT_TTL_MINUTES}.")
        resolved = validate_grant_candidate(str(path))
        key = _norm_path(resolved)
        cleaned_reason = " ".join(str(reason or "").split())[:MAX_REASON_LEN]
        with self._lock:
            self._prune_locked()
            if key in self._permanent:
                return self._permanent[key]
            if key not in self._grants and len(self._grants) >= self._max_session_grants:
                raise DiagnosticError(
                    f"Достигнут лимит временных папок в сессии ({self._max_session_grants}). "
                    "Отзовите ненужные через revoke_folder_access."
                )
            ws = Workspace(resolved, filter_secrets=True)
            entry = ProjectEntry(
                workspace=ws,
                read_only=True,
                temporary=True,
                reason=cleaned_reason,
                expires_at=self._clock() + ttl_minutes * 60.0,
            )
            self._grants[key] = entry
            return entry

    def revoke(self, project: str) -> dict[str, Any]:
        if not isinstance(project, str) or not project.strip():
            raise DiagnosticError("Укажите имя или путь временной папки для отзыва доступа.")
        key = project.strip()
        norm_key = _norm_path(key)
        with self._lock:
            self._prune_locked()
            if norm_key in self._permanent or any(
                e.name.casefold() == key.casefold() for e in self._permanent.values()
            ):
                if norm_key not in self._grants and not any(
                    e.name.casefold() == key.casefold() for e in self._grants.values()
                ):
                    raise DiagnosticError("Постоянную папку из --root нельзя отозвать в рантайме.")
            matches = [
                (gkey, entry) for gkey, entry in self._grants.items()
                if entry.name.casefold() == key.casefold() or gkey == norm_key
            ]
            if len(matches) > 1:
                raise DiagnosticError("Имя временной папки неоднозначно; передайте её точный путь.")
            if not matches:
                return {"revoked": False, "project": key}
            gkey, removed = matches[0]
            self._grants.pop(gkey, None)
            return {"revoked": True, "name": removed.name, "root": str(removed.root)}

    def describe(self) -> list[dict[str, Any]]:
        now = self._clock()
        all_entries = self.entries()
        aliases = compute_project_aliases([entry.root for entry in all_entries])
        out: list[dict[str, Any]] = []
        for entry, alias in zip(all_entries, aliases):
            item: dict[str, Any] = {"name": entry.name, "root": str(entry.root)}
            if alias:
                item["alias"] = alias
            scope_fields = entry.workspace.active_scope().describe_fields()
            if scope_fields:
                item.update(scope_fields)
            if entry.temporary:
                item["read_only"] = True
                item["temporary"] = True
                if entry.expires_at is not None:
                    item["expires_in_seconds"] = max(0, int(entry.expires_at - now))
                if entry.reason:
                    item["reason"] = entry.reason
            out.append(item)
        return out


def windows_confirm_folder_access(path: Path, reason: str, ttl_minutes: int) -> bool:
    """Display a native topmost Windows Yes/No confirmation dialog (default button: No)."""
    if os.name != "nt":
        return False
    reason_line = f"Причина: {reason}\n\n" if reason else ""
    body = (
        f"Gemini запрашивает временный доступ ТОЛЬКО ДЛЯ ЧТЕНИЯ к папке:\n\n"
        f"{path}\n\n"
        f"{reason_line}"
        f"Ограничения: только чтение, срок {ttl_minutes} мин, секретные файлы (.env, .key, .dpapi, куки) скрыты.\n\n"
        f"Разрешить доступ в текущей сессии?"
    )
    title = "Project Files MCP — Запрос доступа к папке"
    flags = _MB_YESNO | _MB_ICONQUESTION | _MB_DEFBUTTON2 | _MB_TOPMOST | _MB_SETFOREGROUND
    clicked = ctypes.windll.user32.MessageBoxW(0, body, title, flags)
    return clicked == _IDYES


def _list_windows_drives() -> list[tuple[str, str]]:
    if os.name != "nt":
        return [("/", "fixed")]
    buf = ctypes.create_unicode_buffer(512)
    length = ctypes.windll.kernel32.GetLogicalDriveStringsW(len(buf), buf)
    if not length:
        return []
    drives_raw = [item for item in buf[:length].split("\x00") if item]
    out: list[tuple[str, str]] = []
    for drive in drives_raw:
        dtype = ctypes.windll.kernel32.GetDriveTypeW(drive)
        label = _DRIVE_TYPES.get(dtype, "unknown")
        if label in ("fixed", "removable"):
            out.append((drive, label))
    return out


def _default_search_roots(scope: str) -> list[tuple[Path, int]]:
    """Return list of (directory, max_depth_for_root) pairs for safe folder discovery."""
    cleaned = (scope or "auto").strip()
    lower = cleaned.casefold()
    roots: list[tuple[Path, int]] = []
    seen: set[str] = set()

    def add(raw: str | Path | None, depth: int) -> None:
        if not raw:
            return
        try:
            p = Path(raw).resolve(strict=True)
            info = p.lstat()
        except OSError:
            return
        if is_link(info) or not stat.S_ISDIR(info.st_mode):
            return
        key = _norm_path(p)
        if key not in seen:
            seen.add(key)
            roots.append((p, depth))

    if lower in ("auto", "appdata", "programdata", "user", "drives"):
        home = Path.home()
        if lower in ("auto", "appdata"):
            add(os.environ.get("LOCALAPPDATA"), 4)
            add(os.environ.get("APPDATA"), 4)
            add(home / "AppData" / "LocalLow", 4)
        if lower in ("auto", "programdata"):
            add(os.environ.get("PROGRAMDATA"), 3)
            if lower == "programdata":
                add(os.environ.get("ProgramFiles"), 3)
                add(os.environ.get("ProgramFiles(x86)"), 3)
        if lower in ("auto", "user"):
            for sub in ("Documents", "Desktop", "Downloads", "Saved Games"):
                add(home / sub, 3)
            if lower == "user":
                add(home, 2)
        if lower in ("auto", "drives"):
            drive_depth = 2 if lower == "auto" else 3
            for drive, dtype in _list_windows_drives():
                if dtype == "fixed":
                    add(drive, drive_depth)
        return roots

    base = Path(cleaned)
    if not base.is_absolute():
        raise DiagnosticError("scope должен быть 'auto', 'appdata', 'programdata', 'user', 'drives' или абсолютным путём.")
    try:
        info = base.lstat()
        resolved = base.resolve(strict=True)
    except OSError as exc:
        raise DiagnosticError(f"Папка для поиска не найдена: {cleaned}") from exc
    if is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise DiagnosticError("Папка для поиска должна быть обычной директорией.")
    if is_sensitive_directory(resolved) and resolved.parent != resolved:
        raise DiagnosticError("Поиск в чувствительной папке запрещён.")
    add(resolved, MAX_FIND_DEPTH)
    return roots


def _default_get_disks() -> list[dict[str, Any]]:
    disks: list[dict[str, Any]] = []
    for drive, dtype in _list_windows_drives():
        try:
            usage = shutil.disk_usage(drive)
        except OSError:
            continue
        total_gb = round(usage.total / (1024 ** 3), 2)
        used_gb = round(usage.used / (1024 ** 3), 2)
        free_gb = round(usage.free / (1024 ** 3), 2)
        used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 0.0
        disks.append({
            "drive": drive,
            "type": dtype,
            "total_gb": total_gb,
            "used_gb": used_gb,
            "free_gb": free_gb,
            "used_percent": used_pct,
            "low_space": free_gb < 10.0 or used_pct >= 90.0,
        })
    return disks


def _default_get_memory_and_uptime() -> tuple[dict[str, Any], float | None]:
    if os.name != "nt":
        return {}, None

    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    mem = _MemoryStatusEx()
    mem.dwLength = ctypes.sizeof(_MemoryStatusEx)
    memory_info: dict[str, Any] = {}
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
        memory_info = {
            "total_mb": round(mem.ullTotalPhys / (1024 * 1024), 1),
            "available_mb": round(mem.ullAvailPhys / (1024 * 1024), 1),
            "used_percent": int(mem.dwMemoryLoad),
        }
    try:
        uptime_ms = ctypes.windll.kernel32.GetTickCount64()
        uptime_hours = round(uptime_ms / 3_600_000.0, 2)
    except Exception:
        uptime_hours = None
    return memory_info, uptime_hours


def _wmi_query(namespace: str, query: str, fields: tuple[str, ...]) -> list[tuple[Any, ...]]:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        conn = win32com.client.GetObject(f"winmgmts:root\\{namespace}")
        return [tuple(getattr(row, field, None) for field in fields) for row in conn.ExecQuery(query)]
    finally:
        pythoncom.CoUninitialize()


def _default_list_processes() -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    try:
        rows = _wmi_query(
            "cimv2",
            "SELECT ProcessId, Name, WorkingSetSize, ExecutablePath, ThreadCount FROM Win32_Process",
            ("ProcessId", "Name", "WorkingSetSize", "ExecutablePath", "ThreadCount"),
        )
        out: list[dict[str, Any]] = []
        for pid, name, ws_size, exe_path, threads in rows:
            try:
                mem_mb = round(int(ws_size or 0) / (1024 * 1024), 1)
            except (ValueError, TypeError):
                mem_mb = 0.0
            entry: dict[str, Any] = {
                "pid": int(pid or 0),
                "name": str(name or ""),
                "memory_mb": mem_mb,
                "threads": int(threads or 0),
            }
            if exe_path:
                entry["executable"] = str(exe_path)
            out.append(entry)
        return out
    except Exception:
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if proc.returncode != 0:
            raise DiagnosticError("Не удалось получить список процессов Windows.")
        out = []
        for row in csv.reader(io.StringIO(proc.stdout)):
            if len(row) < 5:
                continue
            digits = re.sub(r"[^0-9]", "", row[4])
            mem_mb = round(int(digits) / 1024.0, 1) if digits else 0.0
            try:
                pid = int(row[1])
            except ValueError:
                continue
            out.append({"pid": pid, "name": row[0], "memory_mb": mem_mb, "threads": 0})
        return out


def _default_list_ports() -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    try:
        sockets = _wmi_query(
            "StandardCimv2",
            "SELECT LocalAddress, LocalPort, OwningProcess FROM MSFT_NetTCPConnection WHERE State = 2",
            ("LocalAddress", "LocalPort", "OwningProcess"),
        )
    except Exception as exc:
        raise DiagnosticError(f"Не удалось получить список слушающих портов: {exc}") from exc

    pid_names: dict[int, str] = {}
    try:
        for pid, name in _wmi_query("cimv2", "SELECT ProcessId, Name FROM Win32_Process", ("ProcessId", "Name")):
            pid_names[int(pid or 0)] = str(name or "")
    except Exception:
        pass

    out: list[dict[str, Any]] = []
    for addr, port, pid in sockets:
        pid_int = int(pid or 0)
        out.append({
            "protocol": "TCP",
            "address": str(addr or ""),
            "port": int(port or 0),
            "pid": pid_int,
            "process": pid_names.get(pid_int, ""),
        })
    return out


def _default_read_event_logs(log: str, levels: tuple[int, ...], hours: int, max_fetch: int) -> list[dict[str, Any]]:
    if os.name != "nt":
        return []
    level_csv = ",".join(str(int(lvl)) for lvl in levels)
    ps_script = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        f"$filter = @{{ LogName = '{log}'; Level = @({level_csv}); StartTime = (Get-Date).AddHours(-{int(hours)}) }}; "
        "try { "
        f"$ev = @(Get-WinEvent -FilterHashtable $filter -MaxEvents {int(max_fetch)} -ErrorAction Stop | "
        "ForEach-Object { [PSCustomObject]@{ "
        "time = $_.TimeCreated.ToUniversalTime().ToString('o'); "
        "level = $_.LevelDisplayName; "
        "id = $_.Id; "
        "source = $_.ProviderName; "
        "message = $_.Message "
        "} }); "
        "ConvertTo-Json -InputObject $ev -Depth 3 -Compress "
        "} catch { '[]' }"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DiagnosticError("Превышено время чтения Windows Event Log.") from exc
    except OSError as exc:
        raise DiagnosticError(f"Не удалось запустить чтение Event Log: {exc}") from exc

    raw = (proc.stdout or "").strip().lstrip("\ufeff")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise DiagnosticError("Не удалось разобрать ответ Windows Event Log.") from exc
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


class DiagnosticService:
    """Safe PC Diagnostic Mode service backed by a dynamic ProjectRegistry."""

    def __init__(
        self,
        registry: ProjectRegistry,
        *,
        confirm_callback: Callable[[Path, str, int], bool] | None = None,
        search_roots_provider: Callable[[str], list[tuple[Path, int]]] | None = None,
        disks_provider: Callable[[], list[dict[str, Any]]] | None = None,
        memory_provider: Callable[[], tuple[dict[str, Any], float | None]] | None = None,
        processes_provider: Callable[[], list[dict[str, Any]]] | None = None,
        ports_provider: Callable[[], list[dict[str, Any]]] | None = None,
        event_logs_provider: Callable[[str, tuple[int, ...], int, int], list[dict[str, Any]]] | None = None,
    ):
        self.registry = registry
        self._confirm = confirm_callback or windows_confirm_folder_access
        self._search_roots = search_roots_provider or _default_search_roots
        self._disks = disks_provider or _default_get_disks
        self._memory = memory_provider or _default_get_memory_and_uptime
        self._processes = processes_provider or _default_list_processes
        self._ports = ports_provider or _default_list_ports
        self._event_logs = event_logs_provider or _default_read_event_logs

    def find_folders(
        self,
        query: str,
        *,
        scope: str = "auto",
        max_results: int = DEFAULT_FIND_MAX_RESULTS,
        max_depth: int = DEFAULT_FIND_DEPTH,
        timeout: float = DEFAULT_FIND_TIMEOUT,
    ) -> dict[str, Any]:
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= MAX_QUERY_LEN:
            raise DiagnosticError(f"query должен быть непустой строкой до {MAX_QUERY_LEN} символов.")
        if not isinstance(scope, str) or len(scope) > 512:
            raise DiagnosticError("Некорректный параметр scope.")
        if not isinstance(max_results, int) or isinstance(max_results, bool) or not 1 <= max_results <= MAX_FIND_RESULTS:
            raise DiagnosticError(f"max_results должен быть от 1 до {MAX_FIND_RESULTS}.")
        if not isinstance(max_depth, int) or isinstance(max_depth, bool) or not 1 <= max_depth <= MAX_FIND_DEPTH:
            raise DiagnosticError(f"max_depth должен быть от 1 до {MAX_FIND_DEPTH}.")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0.2 <= float(timeout) <= MAX_FIND_TIMEOUT:
            raise DiagnosticError(f"timeout должен быть от 0.2 до {MAX_FIND_TIMEOUT} секунд.")

        cleaned_query = query.strip()
        is_glob = any(ch in cleaned_query for ch in ("*", "?"))
        folded_query = cleaned_query.casefold()
        tokens = [tok for tok in folded_query.split() if tok]
        deadline = time.monotonic() + float(timeout)

        roots = self._search_roots(scope)
        queue: deque[tuple[Path, int, int]] = deque()
        for root_path, root_depth in roots:
            queue.append((root_path, 0, min(max_depth, root_depth)))

        matches: list[dict[str, Any]] = []
        seen_matches: set[str] = set()
        seen_dirs: set[str] = set()
        visited = 0
        truncated = False

        while queue:
            if time.monotonic() > deadline or visited >= MAX_FIND_VISITED:
                truncated = True
                break
            current, depth, limit_depth = queue.popleft()
            cur_key = _norm_path(current)
            if cur_key in seen_dirs:
                continue
            seen_dirs.add(cur_key)

            try:
                stream = os.scandir(current)
            except OSError:
                continue

            with stream:
                for entry in stream:
                    if time.monotonic() > deadline or visited >= MAX_FIND_VISITED:
                        truncated = True
                        break
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_link(info) or not stat.S_ISDIR(info.st_mode):
                        continue
                    name_folded = entry.name.casefold()
                    if name_folded in FIND_SKIP_NAMES:
                        continue
                    entry_path = Path(entry.path)
                    if is_sensitive_directory(entry_path):
                        continue

                    visited += 1
                    path_folded = str(entry_path).casefold()
                    if is_glob:
                        matched = (
                            fnmatch.fnmatchcase(name_folded, folded_query)
                            or fnmatch.fnmatchcase(path_folded, folded_query)
                        )
                    else:
                        matched = all(tok in path_folded for tok in tokens)

                    if matched:
                        mkey = _norm_path(entry_path)
                        if mkey not in seen_matches:
                            seen_matches.add(mkey)
                            modified = datetime.fromtimestamp(info.st_mtime, tz=timezone.utc).isoformat()
                            matches.append({
                                "name": entry.name,
                                "path": str(entry_path),
                                "modified": modified,
                                "already_authorized": self.registry.find_covering_entry(entry_path) is not None,
                            })
                            if len(matches) >= max_results:
                                truncated = True
                                break

                    if depth + 1 < limit_depth:
                        queue.append((entry_path, depth + 1, limit_depth))

            if len(matches) >= max_results:
                break

        matches.sort(key=lambda item: (item["name"].casefold(), item["path"].casefold()))
        return {
            "query": cleaned_query,
            "scope": scope or "auto",
            "matches": matches,
            "visited_dirs": visited,
            "truncated": truncated,
        }

    def request_folder_access(
        self,
        path: str,
        *,
        reason: str = "",
        ttl_minutes: int = DEFAULT_GRANT_TTL_MINUTES,
    ) -> dict[str, Any]:
        if (
            not isinstance(ttl_minutes, int)
            or isinstance(ttl_minutes, bool)
            or not 1 <= ttl_minutes <= MAX_GRANT_TTL_MINUTES
        ):
            raise DiagnosticError(f"ttl_minutes должен быть от 1 до {MAX_GRANT_TTL_MINUTES}.")
        if not isinstance(reason, str):
            raise DiagnosticError("reason должен быть строкой.")
        cleaned_reason = " ".join(reason.split())[:MAX_REASON_LEN]

        # Validate BEFORE prompting the user — never prompt for sensitive/system/drive roots!
        resolved = validate_grant_candidate(path)

        existing = self.registry.find_covering_entry(resolved)
        if existing is not None:
            return {
                "approved": True,
                "already_authorized": True,
                "read_only": existing.read_only,
                "temporary": existing.temporary,
                "project": {"name": existing.name, "root": str(existing.root)},
            }

        approved = bool(self._confirm(resolved, cleaned_reason, ttl_minutes))
        if not approved:
            return {
                "approved": False,
                "path": str(resolved),
                "message": "Пользователь отклонил запрос на доступ к папке.",
            }

        entry = self.registry.grant(resolved, reason=cleaned_reason, ttl_minutes=ttl_minutes)
        return {
            "approved": True,
            "already_authorized": False,
            "read_only": True,
            "temporary": True,
            "ttl_minutes": ttl_minutes,
            "project": {"name": entry.name, "root": str(entry.root)},
        }

    def revoke_folder_access(self, project: str) -> dict[str, Any]:
        return self.registry.revoke(project)

    def get_disks(self) -> dict[str, Any]:
        disks = self._disks()
        return {"disks": disks, "count": len(disks)}

    def get_sys_info(self) -> dict[str, Any]:
        memory, uptime_hours = self._memory()
        disks = self._disks()
        return {
            "os": {
                "system": platform.system(),
                "release": platform.release(),
                "version": platform.version(),
                "machine": platform.machine(),
                "uptime_hours": uptime_hours,
            },
            "memory": memory,
            "disks": disks,
        }

    def list_processes(
        self,
        *,
        name: str = "",
        sort_by: str = "memory",
        limit: int = 30,
    ) -> dict[str, Any]:
        if not isinstance(name, str) or len(name) > MAX_QUERY_LEN:
            raise DiagnosticError(f"name должен быть строкой до {MAX_QUERY_LEN} символов.")
        if not isinstance(sort_by, str) or sort_by not in ALLOWED_PROCESS_SORTS:
            raise DiagnosticError(f"sort_by должен быть одним из: {', '.join(ALLOWED_PROCESS_SORTS)}.")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise DiagnosticError("limit должен быть от 1 до 100.")

        all_procs = self._processes()
        needle = name.strip().casefold()
        filtered = [p for p in all_procs if not needle or needle in str(p.get("name", "")).casefold()]

        if sort_by == "memory":
            filtered.sort(key=lambda p: (-float(p.get("memory_mb", 0.0)), str(p.get("name", "")).casefold()))
        elif sort_by == "threads":
            filtered.sort(key=lambda p: (-int(p.get("threads", 0)), str(p.get("name", "")).casefold()))
        elif sort_by == "pid":
            filtered.sort(key=lambda p: int(p.get("pid", 0)))
        else:
            filtered.sort(key=lambda p: (str(p.get("name", "")).casefold(), int(p.get("pid", 0))))

        return {
            "total_running": len(all_procs),
            "matched": len(filtered),
            "processes": filtered[:limit],
        }

    def list_ports(self, *, port: int | None = None, limit: int = 50) -> dict[str, Any]:
        if port is not None:
            if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
                raise DiagnosticError("port должен быть целым числом от 1 до 65535.")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise DiagnosticError("limit должен быть от 1 до 100.")

        all_ports = self._ports()
        filtered = [p for p in all_ports if port is None or int(p.get("port", 0)) == port]
        filtered.sort(key=lambda p: (int(p.get("port", 0)), str(p.get("address", ""))))
        return {
            "total_listening": len(all_ports),
            "matched": len(filtered),
            "ports": filtered[:limit],
        }

    def read_event_logs(
        self,
        *,
        log: str = "Application",
        level: str = "Error",
        hours: int = 24,
        limit: int = 20,
        source: str = "",
    ) -> dict[str, Any]:
        if not isinstance(log, str) or log not in ALLOWED_EVENT_LOGS:
            raise DiagnosticError(f"log должен быть одним из: {', '.join(ALLOWED_EVENT_LOGS)}.")
        if not isinstance(level, str) or level not in ALLOWED_EVENT_LEVELS:
            raise DiagnosticError(f"level должен быть одним из: {', '.join(ALLOWED_EVENT_LEVELS)}.")
        if not isinstance(hours, int) or isinstance(hours, bool) or not 1 <= hours <= 168:
            raise DiagnosticError("hours должен быть от 1 до 168.")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
            raise DiagnosticError("limit должен быть от 1 до 50.")
        if not isinstance(source, str) or len(source) > MAX_SOURCE_LEN:
            raise DiagnosticError(f"source должен быть строкой до {MAX_SOURCE_LEN} символов.")

        needle = source.strip().casefold()
        max_fetch = min(limit * 4, 200) if needle else limit
        raw_events = self._event_logs(log, ALLOWED_EVENT_LEVELS[level], hours, max_fetch)

        out: list[dict[str, Any]] = []
        for ev in raw_events:
            src_name = str(ev.get("source") or "")
            if needle and needle not in src_name.casefold():
                continue
            msg = str(ev.get("message") or "").strip()
            if len(msg) > MAX_EVENT_MESSAGE_CHARS:
                msg = msg[:MAX_EVENT_MESSAGE_CHARS - 1].rstrip() + "…"
            out.append({
                "time": str(ev.get("time") or ""),
                "level": str(ev.get("level") or ""),
                "id": int(ev.get("id") or 0),
                "source": src_name,
                "message": msg,
            })
            if len(out) >= limit:
                break

        return {
            "log": log,
            "level": level,
            "hours": hours,
            "count": len(out),
            "events": out,
        }
