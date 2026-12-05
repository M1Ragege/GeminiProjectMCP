"""Windows process and settings support for the Project Files panel."""

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

import pythoncom
import win32api
import win32com.client
import win32con
import win32event

from activity_log import (
    clear_log as clear_activity_log,
    read_entries as read_activity_entries,
    summarize_telemetry as summarize_activity_telemetry,
)
from oauth_state import WindowsOAuthState
from sound_notify import (
    DEFAULT_IDLE_SECONDS,
    DEFAULT_SOUND_STYLE,
    MAX_IDLE_SECONDS,
    MIN_IDLE_SECONDS,
    VALID_SOUNDS,
    normalize_idle_seconds,
    normalize_sound_style,
)
from unity_bridge import DEFAULT_UNITY_MCP_URL, UnityBridgeError, validate_unity_url


APP_DIR = Path(__file__).resolve().parent
SERVER = APP_DIR / "server.py"
PYTHON = APP_DIR / ".venv" / "Scripts" / "python.exe"
PROFILE_DIR = Path(os.environ["LOCALAPPDATA"]) / "GeminiProjectMCP"
PAIRING_PATTERN = re.compile(r"^One-time pairing code: ([A-Za-z0-9_-]+)$", re.MULTILINE)
HISTORY_LIMIT = 30
PRESETS_LIMIT = 40
VALID_THEMES = ("light", "dark")


def path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(str(path).strip()))


def normalize_paths(paths, *, limit: int | None = None) -> tuple[str, ...]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        normalized = str(Path(cleaned))
        key = path_key(normalized)
        if key in seen:
            continue
        seen.add(key)
        result.append(normalized)
        if limit is not None and len(result) >= limit:
            break
    return tuple(result)


class ManagerError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    roots: tuple[str, ...]
    url: str
    read_only: bool = False
    unity_url: str = ""
    code_mode: bool = False
    diagnostic_mode: bool = False
    notify_sound: bool = False
    notify_idle_seconds: int = DEFAULT_IDLE_SECONDS
    notify_style: str = DEFAULT_SOUND_STYLE


@dataclass(frozen=True)
class Preset:
    name: str
    roots: tuple[str, ...]


@dataclass(frozen=True)
class SettingsDiff:
    added_roots: tuple[str, ...] = ()
    removed_roots: tuple[str, ...] = ()
    reordered_roots: bool = False
    read_only_changed: bool = False
    unity_changed: bool = False
    url_changed: bool = False
    code_mode_changed: bool = False
    diagnostic_mode_changed: bool = False
    notify_changed: bool = False

    @property
    def count(self) -> int:
        total = len(self.added_roots) + len(self.removed_roots)
        if self.reordered_roots and not self.added_roots and not self.removed_roots:
            total += 1
        total += (
            int(self.read_only_changed)
            + int(self.unity_changed)
            + int(self.url_changed)
            + int(self.code_mode_changed)
            + int(self.diagnostic_mode_changed)
            + int(self.notify_changed)
        )
        return total

    @property
    def has_changes(self) -> bool:
        return self.count > 0


def diff_settings(active: Settings | None, draft: Settings) -> SettingsDiff:
    if active is None:
        return SettingsDiff()
    active_keys = [path_key(path) for path in active.roots]
    draft_keys = [path_key(path) for path in draft.roots]
    active_set = set(active_keys)
    draft_set = set(draft_keys)
    added = tuple(path for path in draft.roots if path_key(path) not in active_set)
    removed = tuple(path for path in active.roots if path_key(path) not in draft_set)
    reordered = not added and not removed and active_keys != draft_keys
    return SettingsDiff(
        added_roots=added,
        removed_roots=removed,
        reordered_roots=reordered,
        read_only_changed=active.read_only != draft.read_only,
        unity_changed=active.unity_url.strip() != draft.unity_url.strip(),
        url_changed=active.url != draft.url,
        code_mode_changed=active.code_mode != draft.code_mode,
        diagnostic_mode_changed=active.diagnostic_mode != draft.diagnostic_mode,
        notify_changed=(
            active.notify_sound != draft.notify_sound
            or (
                draft.notify_sound
                and (
                    active.notify_idle_seconds != draft.notify_idle_seconds
                    or active.notify_style != draft.notify_style
                )
            )
        ),
    )


def normalize_presets(items, *, limit: int = PRESETS_LIMIT) -> tuple[Preset, ...]:
    result: list[Preset] = []
    seen: set[str] = set()
    for raw in items:
        if isinstance(raw, Preset):
            name, roots_raw = raw.name, raw.roots
        elif isinstance(raw, dict):
            name, roots_raw = raw.get("name"), raw.get("roots")
        else:
            continue
        if not isinstance(name, str) or not isinstance(roots_raw, (list, tuple)):
            continue
        cleaned_name = " ".join(name.split())[:60]
        if not cleaned_name:
            continue
        roots = normalize_paths(roots_raw)
        if not roots:
            continue
        key = cleaned_name.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(Preset(cleaned_name, roots))
        if len(result) >= limit:
            break
    return tuple(result)


@dataclass(frozen=True)
class Listener:
    pid: int
    parent_pid: int
    created: str
    settings: Settings | None
    auth_file: Path | None = None


@dataclass(frozen=True)
class Status:
    listener: Listener | None
    ready: bool
    funnel: bool | None
    paired: bool
    pairing_code: str = ""


def run_json(command):
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace",
                            timeout=8, creationflags=subprocess.CREATE_NO_WINDOW, check=True)
    return json.loads(result.stdout.lstrip("\ufeff")) if result.stdout.strip() else None


def wmi(namespace, query, *fields):
    def read_rows():
        connection = win32com.client.GetObject(f"winmgmts:root\\{namespace}")
        return [tuple(getattr(row, name) for name in fields) for row in connection.ExecQuery(query)]

    pythoncom.CoInitialize()
    try:
        return read_rows()
    finally:
        pythoncom.CoUninitialize()


def validate_url(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.path != "/mcp" or
                parsed.username is not None or parsed.password is not None or parsed.query or
                parsed.fragment or not re.fullmatch(r"[a-zA-Z0-9.-]+", parsed.hostname) or
                (parsed.port is not None and parsed.port < 1)):
            raise ValueError
    except ValueError:
        raise ManagerError("Нужен адрес HTTPS с окончанием /mcp.") from None
    return parsed


class Manager:
    def __init__(self, profile=PROFILE_DIR, port=8765):
        self.profile = Path(profile)
        self.port = int(port)
        self.settings_path = self.profile / "manager.json"
        self.history_path = self.profile / "history.json"
        self.presets_path = self.profile / "presets.json"
        self.ui_path = self.profile / "ui.json"
        self.log_path = self.profile / f"manager-server-{self.port}.log"
        self.activity_log_path = self.profile / f"activity-{self.port}.jsonl"
        self.tailscale_path = None
        self.process = None
        self.opener = build_opener(ProxyHandler({}))

    def auth_file(self, url):
        parsed = validate_url(url)
        return self.profile / f"oauth-{parsed.hostname}-{parsed.port or 443}.dpapi"

    def _write_json(self, path: Path, payload):
        self.profile.mkdir(parents=True, exist_ok=True)
        staged = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.profile,
                                             delete=False) as output:
                staged = Path(output.name)
                json.dump(payload, output, ensure_ascii=False, indent=2)
                output.write("\n")
            os.replace(staged, path)
        finally:
            if staged:
                staged.unlink(missing_ok=True)

    def load(self):
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8-sig"))
            unity_url = data.get("unity_url", "")
            code_mode = data.get("code_mode", False)
            diagnostic_mode = data.get("diagnostic_mode", False)
            notify_sound = data.get("notify_sound", False)
            notify_idle = data.get("notify_idle_seconds", DEFAULT_IDLE_SECONDS)
            notify_style = data.get("notify_style", DEFAULT_SOUND_STYLE)
            raw_roots = data["roots"]
            if not isinstance(raw_roots, list):
                raise ValueError
            if not all(isinstance(root, str) for root in (*raw_roots, data["url"], unity_url, notify_style)):
                raise ValueError
            if (
                not isinstance(data["read_only"], bool)
                or not isinstance(code_mode, bool)
                or not isinstance(diagnostic_mode, bool)
                or not isinstance(notify_sound, bool)
                or isinstance(notify_idle, bool)
                or not isinstance(notify_idle, (int, float))
            ):
                raise ValueError
            return Settings(
                normalize_paths(raw_roots),
                data["url"],
                data["read_only"],
                unity_url,
                code_mode,
                diagnostic_mode,
                notify_sound,
                normalize_idle_seconds(notify_idle),
                normalize_sound_style(notify_style),
            )
        except FileNotFoundError:
            return Settings((), "")
        except (ValueError, KeyError, TypeError) as exc:
            raise ManagerError("Не читаются настройки панели. Выбери рабочую папку заново.") from exc

    def save(self, settings):
        self._write_json(self.settings_path, asdict(settings))

    def load_history(self) -> tuple[str, ...]:
        try:
            data = json.loads(self.history_path.read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, OSError, ValueError):
            return ()
        if isinstance(data, dict):
            items = data.get("paths", [])
        elif isinstance(data, list):
            items = data
        else:
            return ()
        if not isinstance(items, list):
            return ()
        return normalize_paths(items, limit=HISTORY_LIMIT)

    def save_history(self, paths) -> tuple[str, ...]:
        cleaned = normalize_paths(paths, limit=HISTORY_LIMIT)
        self._write_json(self.history_path, {"paths": list(cleaned)})
        return cleaned

    def record_history(self, roots, existing=None) -> tuple[str, ...]:
        current = self.load_history() if existing is None else existing
        return self.save_history((*roots, *current))

    def remove_history(self, paths_to_remove, existing=None) -> tuple[str, ...]:
        targets = (paths_to_remove,) if isinstance(paths_to_remove, str) else tuple(paths_to_remove)
        drop = {path_key(item) for item in targets if isinstance(item, str) and item.strip()}
        current = self.load_history() if existing is None else existing
        remaining = tuple(item for item in current if path_key(item) not in drop)
        return self.save_history(remaining)

    def load_presets(self) -> tuple[Preset, ...]:
        try:
            data = json.loads(self.presets_path.read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, OSError, ValueError):
            return ()
        items = data.get("presets", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if not isinstance(items, list):
            return ()
        return normalize_presets(items)

    def save_presets(self, presets) -> tuple[Preset, ...]:
        cleaned = normalize_presets(presets)
        payload = {"presets": [{"name": item.name, "roots": list(item.roots)} for item in cleaned]}
        self._write_json(self.presets_path, payload)
        return cleaned

    def upsert_preset(self, name: str, roots, existing=None) -> tuple[Preset, ...]:
        cleaned_name = " ".join(str(name).split())[:60]
        if not cleaned_name:
            raise ManagerError("Укажи название пресета.")
        cleaned_roots = normalize_paths(roots)
        if not cleaned_roots:
            raise ManagerError("Добавь хотя бы одну папку, чтобы сохранить пресет.")
        current = self.load_presets() if existing is None else existing
        target_key = cleaned_name.casefold()
        updated = [Preset(cleaned_name, cleaned_roots)]
        updated.extend(item for item in current if item.name.casefold() != target_key)
        return self.save_presets(updated)

    def delete_preset(self, name: str, existing=None) -> tuple[Preset, ...]:
        target_key = " ".join(str(name).split()).casefold()
        current = self.load_presets() if existing is None else existing
        remaining = tuple(item for item in current if item.name.casefold() != target_key)
        return self.save_presets(remaining)

    def load_ui_prefs(self) -> dict[str, str]:
        try:
            data = json.loads(self.ui_path.read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, OSError, ValueError):
            return {"theme": "light"}
        if not isinstance(data, dict):
            return {"theme": "light"}
        theme = data.get("theme", "light")
        return {"theme": theme if theme in VALID_THEMES else "light"}

    def save_ui_prefs(self, theme: str) -> dict[str, str]:
        normalized = theme if theme in VALID_THEMES else "light"
        prefs = {"theme": normalized}
        self._write_json(self.ui_path, prefs)
        return prefs

    def _listener_settings(self, command):
        if not command:
            return None, None
        args = win32api.CommandLineToArgv(command)
        if not args or Path(args[0]).name.casefold() != "python.exe":
            return None, None
        for index, argument in enumerate(args[1:], 1):
            if Path(argument) == SERVER:
                break
            if argument not in ("-B", "-u", "-X", "utf8"):
                return None, None
        else:
            return None, None
        parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
        parser.add_argument("--root", action="append", required=True)
        parser.add_argument("--public-url", required=True)
        parser.add_argument("--auth-state", type=Path)
        parser.add_argument("--port", type=int, default=8765)
        parser.add_argument("--read-only", action="store_true")
        parser.add_argument("--code-mode", action="store_true")
        parser.add_argument("--diagnostic-mode", action="store_true")
        parser.add_argument("--http-audit", action="store_true")
        parser.add_argument("--activity-log", default="")
        parser.add_argument("--unity-mcp-url", default="")
        parser.add_argument("--notify-sound", action="store_true")
        parser.add_argument("--notify-idle", type=int, default=DEFAULT_IDLE_SECONDS)
        parser.add_argument("--notify-style", default=DEFAULT_SOUND_STYLE)
        try:
            parsed, rest = parser.parse_known_args(args[index + 1:])
            if rest or parsed.port != self.port:
                return None, None
            validate_url(parsed.public_url)
            unity_url = validate_unity_url(parsed.unity_mcp_url) if parsed.unity_mcp_url else ""
        except (argparse.ArgumentError, ManagerError, UnityBridgeError, SystemExit):
            return None, None
        notify_enabled = bool(parsed.notify_sound)
        notify_idle = normalize_idle_seconds(parsed.notify_idle) if notify_enabled else DEFAULT_IDLE_SECONDS
        notify_style = normalize_sound_style(parsed.notify_style) if notify_enabled else DEFAULT_SOUND_STYLE
        return (
            Settings(
                tuple(parsed.root),
                parsed.public_url,
                parsed.read_only,
                unity_url,
                parsed.code_mode,
                parsed.diagnostic_mode,
                notify_enabled,
                notify_idle,
                notify_style,
            ),
            parsed.auth_state,
        )

    def listener(self):
        sockets = wmi("StandardCimv2", "SELECT LocalAddress, OwningProcess FROM MSFT_NetTCPConnection "
                      f"WHERE State = 2 AND LocalPort = {self.port}", "LocalAddress", "OwningProcess")
        if not sockets:
            return None
        address, pid = sockets[0]
        if len(sockets) != 1 or address != "127.0.0.1":
            return Listener(pid, 0, "", None)
        owners = wmi("cimv2", "SELECT CommandLine, ParentProcessId, CreationDate FROM Win32_Process "
                     f"WHERE ProcessId = {pid}", "CommandLine", "ParentProcessId", "CreationDate")
        if not owners:
            return Listener(pid, 0, "", None)
        command, parent, created = owners[0]
        settings, auth_file = self._listener_settings(command) if created else (None, None)
        return Listener(pid, parent, created, settings, auth_file)

    def _tailscale(self):
        if self.tailscale_path and self.tailscale_path.is_file():
            return self.tailscale_path
        found = shutil.which("tailscale.exe")
        if not found:
            services = wmi("cimv2", "SELECT PathName FROM Win32_Service WHERE Name = 'Tailscale'", "PathName")
            if services and services[0][0]:
                args = win32api.CommandLineToArgv(services[0][0])
                if args:
                    found = Path(args[0]).with_name("tailscale.exe")
        if found and Path(found).is_file():
            self.tailscale_path = Path(found)
        return self.tailscale_path

    def discover_url(self):
        executable = self._tailscale()
        if executable:
            config = run_json([str(executable), "status", "--json"])
            hostname = (config.get("Self") or {}).get("DNSName", "").rstrip(".")
            if hostname:
                return f"https://{hostname}/mcp"
        return ""

    def funnel_ready(self, url):
        if not url:
            return None
        try:
            executable = self._tailscale()
            if not executable:
                return None
            config = run_json([str(executable), "funnel", "status", "--json"]) or {}
            parsed = validate_url(url)
            key = f"{parsed.hostname}:{parsed.port or 443}"
            handler = config.get("Web", {}).get(key, {}).get("Handlers", {}).get("/", {})
            return bool(config.get("AllowFunnel", {}).get(key) and
                        handler.get("Proxy") in (f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"))
        except (ValueError, ManagerError, OSError, subprocess.SubprocessError):
            return None

    def healthy(self, url):
        try:
            route = f"http://127.0.0.1:{self.port}/.well-known/oauth-protected-resource"
            with self.opener.open(route, timeout=0.8) as response:
                return json.load(response).get("resource") == url
        except (URLError, OSError, ValueError):
            return False

    def status(self, settings):
        listener = self.listener()
        active = listener.settings if listener else None
        url = active.url if active else settings.url
        auth_file = listener.auth_file if active else (self.auth_file(url) if url else None)
        paired = False
        try:
            grants = WindowsOAuthState(auth_file, url).load() if auth_file else []
            now = time.time()
            paired = any(grant.refresh.expires_at > now for grant in grants)
        except (ValueError, OSError):
            pass
        code = ""
        if active:
            try:
                content = self.log_path.read_text(encoding="utf-8", errors="replace")
                codes = PAIRING_PATTERN.findall(content)
                if codes and f"Started server process [{listener.pid}]" in content:
                    code = codes[-1]
            except OSError:
                pass
        return Status(listener, bool(active and self.healthy(url)), self.funnel_ready(url), paired, code)

    def validated(self, settings):
        if not settings.roots:
            raise ManagerError("Сначала выбери хотя бы одну рабочую папку.")
        validate_url(settings.url)
        try:
            unity_url = validate_unity_url(settings.unity_url) if settings.unity_url.strip() else ""
        except UnityBridgeError as error:
            raise ManagerError(str(error)) from None
        resolved = []
        for root in settings.roots:
            try:
                target = Path(root).resolve(strict=True)
                if not target.is_dir():
                    raise OSError
            except OSError:
                raise ManagerError(
                    f"Папка недоступна: {root}. Убери её из списка или выбери заново."
                ) from None
            resolved.append(str(target))
        roots = normalize_paths(resolved)
        notify_enabled = bool(settings.notify_sound)
        notify_idle = normalize_idle_seconds(settings.notify_idle_seconds) if notify_enabled else DEFAULT_IDLE_SECONDS
        notify_style = normalize_sound_style(settings.notify_style) if notify_enabled else DEFAULT_SOUND_STYLE
        return Settings(
            roots,
            settings.url,
            settings.read_only,
            unity_url,
            bool(settings.code_mode),
            bool(settings.diagnostic_mode),
            notify_enabled,
            notify_idle,
            notify_style,
        )

    @staticmethod
    def _reap_process(process, *, terminate=False):
        if terminate and process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass

    def start(self, settings, *, audit=False):
        settings = self.validated(settings)
        if self.listener():
            raise ManagerError(f"Порт {self.port} уже занят.")
        if not PYTHON.is_file():
            raise ManagerError("Не найден Python из папки .venv проекта.")
        self.profile.mkdir(parents=True, exist_ok=True)
        args = [str(PYTHON), "-X", "utf8", "-B", str(SERVER), "--port", str(self.port),
                "--public-url", settings.url, "--auth-state", str(self.auth_file(settings.url)),
                "--activity-log", str(self.activity_log_path)]
        if audit:
            args.append("--http-audit")
        for root in settings.roots:
            args.extend(("--root", root))
        if settings.read_only:
            args.append("--read-only")
        if settings.code_mode:
            args.append("--code-mode")
        if settings.diagnostic_mode:
            args.append("--diagnostic-mode")
        if settings.unity_url:
            args.extend(("--unity-mcp-url", settings.unity_url))
        if settings.notify_sound:
            args.append("--notify-sound")
            args.extend(("--notify-idle", str(settings.notify_idle_seconds)))
            args.extend(("--notify-style", settings.notify_style))
        with self.log_path.open("wb") as output:
            process = subprocess.Popen(args, cwd=APP_DIR, stdout=output, stderr=subprocess.STDOUT,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
        self.process = process
        deadline = time.monotonic() + 8
        while process.poll() is None and time.monotonic() < deadline:
            if self.healthy(settings.url):
                actual = self.listener()
                if actual and process.pid in (actual.pid, actual.parent_pid) and actual.settings == settings:
                    return actual
                break
            time.sleep(0.15)
        if process.poll() is None:
            actual = self.listener()
            if actual and actual.settings == settings and process.pid in (actual.pid, actual.parent_pid):
                self.stop(actual)
            if process.poll() is None:
                self._reap_process(process, terminate=True)
        if self.process is process:
            self.process = None
        log = self.log_path.read_text(encoding="utf-8", errors="replace")
        lines = [line for line in log.splitlines() if line and "pairing code" not in line.casefold()]
        detail = lines[-1][:240] if lines else "Сервер не ответил вовремя."
        raise ManagerError(f"Не удалось запустить сервер.\n{detail}")

    def stop(self, expected):
        if not expected.settings:
            raise ManagerError("Этот процесс не принадлежит Project Files.")
        handle = win32api.OpenProcess(win32con.PROCESS_TERMINATE | win32con.SYNCHRONIZE,
                                      False, expected.pid)
        try:
            if self.listener() != expected:
                raise ManagerError("Процесс изменился. Обнови статус и повтори попытку.")
            win32api.TerminateProcess(handle, 0)
            if win32event.WaitForSingleObject(handle, 5_000) != win32event.WAIT_OBJECT_0:
                raise ManagerError("Сервер ещё завершает работу.")
        finally:
            handle.Close()
        if self.process and self.process.pid in (expected.pid, expected.parent_pid):
            try:
                self._reap_process(self.process)
            finally:
                self.process = None

    def read_activity_logs(self, *, after_id: int = 0, limit: int = 200):
        return read_activity_entries(self.activity_log_path, after_id=after_id, limit=limit)

    def read_telemetry_stats(
        self,
        *,
        last_n: int = 1000,
        since_hours: float | None = None,
        session_id: str = "",
        project: str = "",
    ):
        return summarize_activity_telemetry(
            self.activity_log_path,
            last_n=last_n,
            since_hours=since_hours,
            session_id=session_id,
            project=project,
        )

    def clear_activity_logs(self):
        clear_activity_log(self.activity_log_path)

    def apply(self, settings, previous):
        settings = self.validated(settings)
        if previous:
            self.stop(previous)
        try:
            self.start(settings)
        except (ManagerError, OSError, subprocess.SubprocessError) as error:
            if previous:
                try:
                    self.start(previous.settings)
                except (ManagerError, OSError, subprocess.SubprocessError) as restore:
                    raise ManagerError(f"{error}\nНе удалось вернуть прежние папки.\n{restore}") from error
                raise ManagerError(f"{error}\nСервер снова работает с прежними папками.") from error
            raise
        self.save(settings)
        try:
            self.record_history(settings.roots)
        except OSError:
            pass
        return settings
