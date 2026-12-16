"""Local loopback HTTP API for the Project Files MCP Fluent desktop launcher."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from activity_log import _log_file_version, lifecycle_path_for, project_live_inflight, read_lifecycle_events
from launcher_updates import ReleaseChecker
from project_scopes import inspect_project_scope_options
from sound_notify import (
    normalize_kind,
    normalize_sound_style,
    play_sound,
)
from manager_service import (
    APP_DIR,
    DEFAULT_BLENDER_MCP_ADDR,
    DEFAULT_UNITY_MCP_URL,
    PYTHON,
    Manager,
    ManagerError,
    Preset,
    Settings,
    diff_settings,
    normalize_paths,
    path_key,
)


UI_HTML_PATH = APP_DIR / "launcher_ui.html"
TOKEN_PLACEHOLDER = "__PROJECT_FILES_PANEL_TOKEN__"
MAX_BODY_BYTES = 256 * 1024
FASTCORE_SCRIPT_PATH = APP_DIR / "Build-FastCore.ps1"
FASTCORE_MANIFEST_PATH = APP_DIR / "native" / "mcp_fastcore" / "Cargo.toml"
FASTCORE_MAX_LOG_LINES = 250
FASTCORE_BUILD_TIMEOUT_S = 300.0
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BACKENDS_PROBE_LOCK = threading.Lock()
_BACKENDS_PROBE_CACHE: dict[str, Any] | None = None


def _default_backends_fallback() -> dict[str, Any]:
    return {
        "search_backend": {"backend": "python", "mode": "auto", "rust_available": False},
        "csharp_parser": {"backend": "heuristic", "mode": "auto", "rust_available": False, "tree_sitter_available": False},
        "unity_index": {"backend": "python", "mode": "auto", "rust_available": False, "native_batch_resolve": False, "version": None},
    }


def _probe_backends_subprocess() -> dict[str, Any]:
    """Inspect search/csharp/unity_index backends in an isolated child process so the launcher never locks _mcp_fastcore.pyd."""
    python_exe = str(PYTHON) if PYTHON.is_file() else sys.executable
    probe_code = (
        "import json, workspace, code_nav, unity_index; "
        "print(json.dumps({"
        "'search_backend': workspace.search_backend_info(), "
        "'csharp_parser': code_nav.csharp_parser_info(), "
        "'unity_index': unity_index.unity_index_backend_info()"
        "}, ensure_ascii=False))"
    )
    run_kwargs: dict[str, Any] = {
        "cwd": str(APP_DIR),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 8.0,
        "check": False,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        run_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run([python_exe, "-B", "-X", "utf8", "-c", probe_code], **run_kwargs)
    except (OSError, subprocess.SubprocessError):
        return _default_backends_fallback()
    if proc.returncode != 0:
        return _default_backends_fallback()
    raw_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    for line in reversed(raw_lines):
        if line.startswith("{") and line.endswith("}"):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if (
                isinstance(data, dict)
                and isinstance(data.get("search_backend"), dict)
                and isinstance(data.get("csharp_parser"), dict)
                and isinstance(data.get("unity_index"), dict)
            ):
                return {
                    "search_backend": data["search_backend"],
                    "csharp_parser": data["csharp_parser"],
                    "unity_index": data["unity_index"],
                }
    return _default_backends_fallback()


def reset_backends_probe_cache() -> None:
    global _BACKENDS_PROBE_CACHE
    with _BACKENDS_PROBE_LOCK:
        _BACKENDS_PROBE_CACHE = None


def _get_cached_backends_info(*, force_refresh: bool = False) -> dict[str, Any]:
    global _BACKENDS_PROBE_CACHE
    if not force_refresh:
        with _BACKENDS_PROBE_LOCK:
            if _BACKENDS_PROBE_CACHE is not None:
                return {
                    "search_backend": dict(_BACKENDS_PROBE_CACHE["search_backend"]),
                    "csharp_parser": dict(_BACKENDS_PROBE_CACHE["csharp_parser"]),
                    "unity_index": dict(_BACKENDS_PROBE_CACHE["unity_index"]),
                }
    probed = _probe_backends_subprocess()
    with _BACKENDS_PROBE_LOCK:
        _BACKENDS_PROBE_CACHE = probed
        return {
            "search_backend": dict(probed["search_backend"]),
            "csharp_parser": dict(probed["csharp_parser"]),
            "unity_index": dict(probed["unity_index"]),
        }


def _serialize_settings(settings: Settings) -> dict[str, Any]:
    return {
        "roots": list(settings.roots),
        "url": settings.url,
        "read_only": settings.read_only,
        "code_mode": settings.code_mode,
        "diagnostic_mode": settings.diagnostic_mode,
        "unity_enabled": bool(settings.unity_url.strip()),
        "unity_url": settings.unity_url or DEFAULT_UNITY_MCP_URL,
        "raw_unity_url": settings.unity_url,
        "blender_enabled": bool(settings.blender_address.strip()),
        "blender_address": settings.blender_address or DEFAULT_BLENDER_MCP_ADDR,
        "raw_blender_address": settings.blender_address,
        "notify_sound": bool(settings.notify_sound),
        "notify_style": str(settings.notify_style),
    }


def _serialize_presets(presets: tuple[Preset, ...]) -> list[dict[str, Any]]:
    return [{"name": item.name, "roots": list(item.roots)} for item in presets]


def _serialize_history(history: tuple[str, ...]) -> list[dict[str, Any]]:
    return [{"path": item, "exists": Path(item).is_dir()} for item in history]


class LauncherApp:
    """Thread-safe controller bridging the HTML launcher UI with Manager."""

    def __init__(
        self,
        manager: Manager,
        *,
        browse_callback: Callable[[str | None], str | None] | None = None,
        open_local_callback: Callable[[str], None] | None = None,
        reveal_file_callback: Callable[[str], None] | None = None,
        run_tests_callback: Callable[[list[str]], dict[str, Any]] | None = None,
        probe_backends_callback: Callable[[], dict[str, Any]] | None = None,
        build_fastcore_callback: Callable[[dict[str, Any], Callable[[str], None]], dict[str, Any]] | None = None,
        release_checker: ReleaseChecker | None = None,
        release_check_requested: Callable[[], bool] | None = None,
        html_path: Path = UI_HTML_PATH,
    ):
        self.manager = manager
        self.browse_callback = browse_callback
        self.open_local_callback = open_local_callback or self._default_open_local
        self.reveal_file_callback = reveal_file_callback or self._default_reveal_file
        self.run_tests_callback = run_tests_callback
        self.probe_backends_callback = probe_backends_callback
        self.build_fastcore_callback = build_fastcore_callback
        self.release_checker = release_checker
        self.release_check_requested = release_check_requested
        self.html_path = Path(html_path)
        self.token = secrets.token_urlsafe(24)
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self._activity_stream_slots = threading.BoundedSemaphore(2)
        self.theme = self.manager.load_ui_prefs().get("theme", "light")
        self.draft = Settings((), "")
        self._applied_roots: tuple[str, ...] = ()
        self.history: tuple[str, ...] = ()
        self.presets: tuple[Preset, ...] = ()
        self.warning = ""
        self._last_seen = time.monotonic()
        self._client_connected = False
        self._closing_since: float | None = None
        self._browse_count = 0
        self._active_operations = 0
        self._test_lock = threading.Lock()
        self._test_proc: subprocess.Popen[bytes] | None = None
        self._test_state: dict[str, Any] = {
            "running": False,
            "cancelled": False,
            "run_id": 0,
            "started_mono": None,
            "stopped_elapsed_s": None,
            "started_at": None,
            "finished_at": None,
            "filters": [],
            "progress": self._empty_test_progress(),
            "result": None,
            "error": None,
        }
        self._shutting_down = False
        self._backends_cache_lock = threading.Lock()
        self._instance_backends_cache: dict[str, Any] | None = None
        self._fastcore_lock = threading.Lock()
        self._fastcore_proc: subprocess.Popen[bytes] | None = None
        self._fastcore_state: dict[str, Any] = {
            "running": False,
            "cancelled": False,
            "ok": None,
            "run_id": 0,
            "phase": "idle",
            "phase_label": "",
            "with_tests": True,
            "with_csharp_ast": False,
            "started_mono": None,
            "stopped_elapsed_s": None,
            "duration_s": None,
            "started_at": None,
            "finished_at": None,
            "server_was_running": False,
            "server_restarted": None,
            "restart_error": None,
            "exit_code": None,
            "lines": [],
            "summary": "",
            "error": None,
            "backends": None,
        }
        self.initialize()
        if self.release_checker is not None:
            self.release_checker.check()

    @staticmethod
    def _default_open_local(path: str) -> None:
        os.startfile(path)

    @staticmethod
    def _default_reveal_file(path: str) -> None:
        target = Path(path)
        if os.name == "nt":
            target_str = str(target)
            if '"' in target_str:
                raise OSError("Некорректный путь файла для Проводника.")
            # Passing raw Win32 command line avoids list2cmdline quoting `/select,` together with the path.
            subprocess.Popen(f'explorer.exe /select,"{target_str}"')
            return
        os.startfile(str(target.parent))

    def initialize(self) -> None:
        with self._lock:
            warning = ""
            try:
                saved = self.manager.load()
            except (OSError, RuntimeError) as error:
                saved = Settings((), "")
                warning = str(error)
            settings = saved
            if not settings.url:
                try:
                    discovered = self.manager.discover_url()
                except Exception:
                    discovered = ""
                if discovered:
                    settings = replace(settings, url=discovered)
            status = self.manager.status(settings)
            if status.listener and status.listener.settings:
                settings = status.listener.settings
                self._applied_roots = tuple(settings.roots)
            history = self.manager.load_history()
            seeded = normalize_paths((*history, *settings.roots, *saved.roots))
            if seeded != history:
                try:
                    history = self.manager.save_history(seeded)
                except OSError:
                    history = seeded
            self.draft = settings
            self.history = history
            self.presets = self.manager.load_presets()
            self.warning = warning

    def touch(self) -> None:
        with self._lifecycle_lock:
            self._client_connected = True
            self._last_seen = time.monotonic()
            self._closing_since = None

    def mark_closing(self) -> None:
        with self._lifecycle_lock:
            self._closing_since = time.monotonic()

    @property
    def client_connected(self) -> bool:
        with self._lifecycle_lock:
            return self._client_connected

    @property
    def browse_active(self) -> bool:
        with self._lifecycle_lock:
            return self._browse_count > 0

    @contextmanager
    def _track_operation(self):
        with self._lifecycle_lock:
            self._active_operations += 1
            self._client_connected = True
            self._last_seen = time.monotonic()
            self._closing_since = None
        try:
            yield
        finally:
            with self._lifecycle_lock:
                self._active_operations = max(0, self._active_operations - 1)
                self._last_seen = time.monotonic()

    def should_exit(self, *, close_grace: float = 2.5, idle_timeout: float | None = 18.0) -> bool:
        with self._lifecycle_lock:
            if self._browse_count > 0 or self._active_operations > 0:
                return False
            now = time.monotonic()
            if self._closing_since is not None and (now - self._closing_since) >= close_grace:
                return True
            if (
                idle_timeout is not None
                and self._client_connected
                and (now - self._last_seen) >= idle_timeout
            ):
                return True
            return False

    def render_html(self) -> bytes:
        template = self.html_path.read_text(encoding="utf-8")
        rendered = template.replace(TOKEN_PLACEHOLDER, self.token)
        return rendered.encode("utf-8")

    def _build_state_locked(self) -> dict[str, Any]:
        status = self.manager.status(self.draft)
        listener = status.listener
        active = listener.settings if listener else None
        self._applied_roots = tuple(active.roots) if active is not None else ()
        if active is not None and not self.draft.url:
            self.draft = replace(self.draft, url=active.url)
        diff = diff_settings(active, self.draft)
        missing_draft = [path for path in self.draft.roots if not Path(path).is_dir()]
        scopes_map: dict[str, dict[str, Any]] = {}
        seen_scope_roots: set[str] = set()
        for raw_root in (*self.draft.roots, *(active.roots if active is not None else ())):
            rk = path_key(raw_root)
            if rk in seen_scope_roots:
                continue
            seen_scope_roots.add(rk)
            sc = self.manager.scope_store.get(raw_root)
            root_p = Path(raw_root)
            is_unity = root_p.is_dir() and (root_p / "Assets").is_dir()
            scopes_map[rk] = {
                "root": raw_root,
                "is_unity": is_unity,
                "unity_scenes": list(sc.unity_scenes),
                "excluded_dirs": list(sc.excluded_dirs),
            }
        backends = self._get_backends_info()
        return {
            "port": self.manager.port,
            "activity_stream": _ACTIVITY_STREAM_VERSION,
            "theme": self.theme,
            "warning": self.warning,
            "server": {
                "running": active is not None,
                "ready": bool(status.ready),
                "port_occupied": listener is not None and active is None,
                "pid": listener.pid if listener else None,
                "funnel": status.funnel,
                "paired": bool(status.paired),
                "linked_accounts": status.linked_accounts,
                "codex_connections": status.codex_connections,
                "pairing_code": status.pairing_code or "",
            },
            "applied": _serialize_settings(active) if active is not None else None,
            "draft": _serialize_settings(self.draft),
            "missing_draft": missing_draft,
            "scopes": scopes_map,
            "diff": {
                "is_dirty": active is not None and diff.has_changes,
                "count": diff.count if active is not None else 0,
                "added": list(diff.added_roots),
                "removed": list(diff.removed_roots),
                "reordered": diff.reordered_roots,
                "read_only_changed": diff.read_only_changed,
                "code_mode_changed": diff.code_mode_changed,
                "diagnostic_mode_changed": diff.diagnostic_mode_changed,
                "unity_changed": diff.unity_changed,
                "blender_changed": diff.blender_changed,
                "notify_changed": diff.notify_changed,
                "url_changed": diff.url_changed,
            },
            "history": _serialize_history(self.history),
            "history_limit": 30,
            "presets": _serialize_presets(self.presets),
            "default_unity_url": DEFAULT_UNITY_MCP_URL,
            "default_blender_address": DEFAULT_BLENDER_MCP_ADDR,
            "search_backend": backends["search_backend"],
            "csharp_parser": backends["csharp_parser"],
            "unity_index": backends["unity_index"],
            "fastcore_available": self._is_fastcore_buildable(),
            "updates": self.release_checker.status() if self.release_checker is not None else None,
        }

    def get_state(self) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                if self.release_checker and self.release_check_requested and self.release_check_requested():
                    self.release_checker.check()
                return self._build_state_locked()

    def check_updates(self) -> dict | None:
        self.touch()
        if self.release_checker is None:
            return None
        self.release_checker.check()
        return self.release_checker.status()

    def _settings_from_payload(self, payload: dict[str, Any]) -> Settings:
        raw_roots = payload.get("roots", self.draft.roots)
        if not isinstance(raw_roots, (list, tuple)):
            raise ManagerError("Некорректный список папок.")
        roots = normalize_paths(raw_roots)
        read_only = bool(payload.get("read_only", self.draft.read_only))
        code_mode = bool(payload.get("code_mode", self.draft.code_mode))
        diagnostic_mode = bool(payload.get("diagnostic_mode", self.draft.diagnostic_mode))
        unity_enabled = payload.get("unity_enabled")
        if unity_enabled is None:
            unity_url = str(payload.get("raw_unity_url", self.draft.unity_url)).strip()
        elif unity_enabled:
            unity_url = str(payload.get("unity_url", "")).strip() or DEFAULT_UNITY_MCP_URL
        else:
            unity_url = ""
        blender_enabled = payload.get("blender_enabled")
        if blender_enabled is None:
            blender_address = str(payload.get("raw_blender_address", self.draft.blender_address)).strip()
        elif blender_enabled:
            blender_address = str(payload.get("blender_address", "")).strip() or DEFAULT_BLENDER_MCP_ADDR
        else:
            blender_address = ""
        url = str(payload.get("url", self.draft.url)).strip() or self.draft.url
        notify_sound = bool(payload.get("notify_sound", self.draft.notify_sound))
        notify_style = normalize_sound_style(
            payload.get("notify_style", self.draft.notify_style)
        )
        return Settings(
            roots=roots,
            url=url,
            read_only=read_only,
            unity_url=unity_url,
            code_mode=code_mode,
            diagnostic_mode=diagnostic_mode,
            notify_sound=notify_sound,
            notify_style=notify_style,
            blender_address=blender_address,
        )

    def update_draft(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                self.warning = ""
                updated = self._settings_from_payload(payload)
                self.draft = updated
                if updated.roots:
                    try:
                        existing_keys = {path_key(p) for p in self.history}
                        new_paths = tuple(p for p in updated.roots if path_key(p) not in existing_keys)
                        if new_paths:
                            self.history = self.manager.record_history(new_paths, existing=self.history)
                    except OSError:
                        pass
                listener = self.manager.listener()
                if not listener:
                    try:
                        self.manager.save(updated)
                    except OSError as error:
                        self.warning = f"Не удалось сохранить настройки: {error}"
                return self._build_state_locked()

    def reset_draft(self) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                self.warning = ""
                listener = self.manager.listener()
                if listener and listener.settings:
                    self.draft = listener.settings
                return self._build_state_locked()

    def apply_settings(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._fastcore_lock:
            if self._fastcore_state["running"]:
                raise ManagerError("Идёт сборка Rust-модуля _mcp_fastcore. Дождитесь завершения или остановите сборку.")
        with self._track_operation():
            with self._lock:
                self.warning = ""
                target = self._settings_from_payload(payload) if payload else self.draft
                listener = self.manager.listener()
                applied = self.manager.apply(target, listener)
                self.draft = applied
                self._applied_roots = tuple(applied.roots)
                self.history = self.manager.load_history()
                return self._build_state_locked()

    def stop_server(self) -> dict[str, Any]:
        with self._fastcore_lock:
            if self._fastcore_state["running"]:
                raise ManagerError("Идёт сборка Rust-модуля _mcp_fastcore. Дождитесь завершения или остановите сборку.")
        with self._track_operation():
            with self._lock:
                self.warning = ""
                listener = self.manager.listener()
                if listener:
                    self.manager.stop(listener)
                    self.manager.save(self.draft)
                self.history = self.manager.load_history()
                return self._build_state_locked()

    def _initial_browse_dir(self) -> str | None:
        for path in (*reversed(self.draft.roots), *self.history):
            if Path(path).is_dir():
                return path
        return None

    def browse_folder(self) -> dict[str, Any]:
        self.touch()
        with self._lock:
            initial = self._initial_browse_dir()
            callback = self.browse_callback
            if callback is None:
                raise ManagerError("Диалог выбора папки недоступен в этом режиме.")
        with self._lifecycle_lock:
            self._browse_count += 1
        try:
            selected = callback(initial)
        finally:
            with self._lifecycle_lock:
                self._browse_count = max(0, self._browse_count - 1)
            self.touch()
        with self._track_operation():
            with self._lock:
                if not selected:
                    return {"cancelled": True, "state": self._build_state_locked()}
                try:
                    chosen = str(Path(selected).resolve(strict=True))
                except OSError:
                    chosen = str(Path(selected))
                return self._add_folder_locked(chosen)

    def add_folder(self, raw_path: str) -> dict[str, Any]:
        with self._lock:
            self.touch()
            cleaned = str(raw_path).strip().strip('"')
            if not cleaned:
                raise ManagerError("Укажите путь к папке.")
            try:
                target = Path(cleaned).resolve(strict=True)
                if not target.is_dir():
                    raise OSError
            except OSError:
                raise ManagerError(f"Папка не найдена на диске: {cleaned}") from None
            return self._add_folder_locked(str(target))

    def _add_folder_locked(self, chosen: str) -> dict[str, Any]:
        self.warning = ""
        try:
            self.history = self.manager.record_history((chosen,), existing=self.history)
        except OSError as error:
            self.warning = f"Не удалось сохранить историю: {error}"
        existing_keys = {path_key(item) for item in self.draft.roots}
        already_active = path_key(chosen) in existing_keys
        if not already_active:
            self.draft = replace(self.draft, roots=(*self.draft.roots, chosen))
            if not self.manager.listener():
                try:
                    self.manager.save(self.draft)
                except OSError:
                    pass
        return {
            "cancelled": False,
            "path": chosen,
            "already_active": already_active,
            "state": self._build_state_locked(),
        }

    def delete_history(self, paths: list[str] | str) -> dict[str, Any]:
        with self._lock:
            self.touch()
            self.history = self.manager.remove_history(paths, existing=self.history)
            return self._build_state_locked()

    def prune_missing_history(self) -> dict[str, Any]:
        with self._lock:
            self.touch()
            missing = tuple(item for item in self.history if not Path(item).is_dir())
            if missing:
                self.history = self.manager.remove_history(missing, existing=self.history)
            return {"removed": len(missing), "state": self._build_state_locked()}

    def upsert_preset(self, name: str, roots: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            self.touch()
            target_roots = self.draft.roots if roots is None else roots
            self.presets = self.manager.upsert_preset(name, target_roots, existing=self.presets)
            return self._build_state_locked()

    def delete_preset(self, name: str) -> dict[str, Any]:
        with self._lock:
            self.touch()
            self.presets = self.manager.delete_preset(name, existing=self.presets)
            return self._build_state_locked()

    def set_theme(self, theme: str) -> dict[str, Any]:
        with self._lock:
            self.touch()
            prefs = self.manager.save_ui_prefs(theme)
            self.theme = prefs["theme"]
            return {"theme": self.theme}

    def open_folder(self, path: str) -> dict[str, Any]:
        with self._lock:
            self.touch()
            known = {path_key(item) for item in (*self.draft.roots, *self._applied_roots, *self.history)}
            if not path or path_key(path) not in known:
                raise ManagerError("Можно открывать только папки из активного списка или истории.")
            target = Path(path)
            if not target.is_dir():
                raise ManagerError(f"Папка не найдена на диске: {path}")
            callback = self.open_local_callback
        try:
            callback(str(target))
        except OSError as error:
            raise ManagerError(f"Не удалось открыть папку: {error}") from None
        return {"ok": True}

    def reveal_file(self, *, path: str = "", project: str = "", root: str = "") -> dict[str, Any]:
        clean_rel = str(path or "").strip().replace("\\", "/").strip("/")
        while clean_rel.startswith("./"):
            clean_rel = clean_rel[2:].lstrip("/")
        if not clean_rel:
            raise ManagerError("Укажите относительный путь файла в проекте.")
        rel_obj = Path(clean_rel)
        if rel_obj.is_absolute() or ".." in rel_obj.parts:
            raise ManagerError("Путь файла выходит за пределы папки проекта.")

        with self._lock:
            self.touch()
            known_roots = tuple(dict.fromkeys((*self.draft.roots, *self._applied_roots, *self.history)))
            reveal_cb = self.reveal_file_callback
            open_cb = self.open_local_callback

        raw_root = str(root or "").strip()
        proj_key = str(project or "").strip()
        target_root: Path | None = None
        if raw_root:
            rk = path_key(raw_root)
            for item in known_roots:
                if path_key(item) == rk:
                    target_root = Path(item)
                    break
            if target_root is None:
                raise ManagerError("Можно открывать файлы только из разрешённых папок проекта или истории.")
        elif proj_key:
            pk_low = proj_key.casefold()
            pk_key = path_key(proj_key)
            for item in known_roots:
                p_item = Path(item)
                if p_item.name.casefold() == pk_low or path_key(item) == pk_key:
                    target_root = p_item
                    break
        if target_root is None:
            existing_roots = [Path(item) for item in known_roots if Path(item).is_dir()]
            if len(existing_roots) == 1:
                target_root = existing_roots[0]
            else:
                hits = [r for r in existing_roots if (r / rel_obj).exists()]
                if len(hits) == 1:
                    target_root = hits[0]
        if target_root is None or not target_root.is_dir():
            raise ManagerError(f"Не удалось определить папку проекта '{proj_key or clean_rel}' среди разрешённых.")

        resolved_root = target_root.resolve(strict=True)
        candidate = resolved_root / rel_obj
        if candidate.is_symlink():
            raise ManagerError("Нельзя открывать символические ссылки.")

        if candidate.exists():
            try:
                resolved_target = candidate.resolve(strict=True)
            except OSError as error:
                raise ManagerError(f"Не удалось проверить путь файла: {error}") from None
            if not resolved_target.is_relative_to(resolved_root):
                raise ManagerError("Путь файла выходит за пределы папки проекта.")
            try:
                reveal_cb(str(resolved_target))
            except OSError as error:
                raise ManagerError(f"Не удалось показать файл в Проводнике: {error}") from None
            return {"ok": True, "revealed": True, "path": str(resolved_target)}

        # File no longer exists (e.g. deleted): open nearest existing ancestor inside the project root.
        fallback_dir = candidate.parent
        while not fallback_dir.exists() and fallback_dir != resolved_root and fallback_dir.parent != fallback_dir:
            fallback_dir = fallback_dir.parent
        try:
            resolved_fallback = fallback_dir.resolve(strict=True)
        except OSError:
            resolved_fallback = resolved_root
        if not resolved_fallback.is_relative_to(resolved_root) or not resolved_fallback.is_dir():
            resolved_fallback = resolved_root
        try:
            open_cb(str(resolved_fallback))
        except OSError as error:
            raise ManagerError(f"Не удалось открыть папку: {error}") from None
        return {"ok": True, "revealed": False, "fallback_dir": str(resolved_fallback)}

    def open_gemini(self) -> dict[str, Any]:
        with self._lock:
            self.touch()
            callback = self.open_local_callback
        try:
            callback("https://gemini.google.com/customize/connectors")
        except OSError as error:
            raise ManagerError(f"Не удалось открыть страницу Connectors в Gemini: {error}") from None
        return {"ok": True}

    def _resolve_known_root_locked(self, raw_root: str) -> str:
        if not isinstance(raw_root, str) or not raw_root.strip():
            raise ManagerError("Укажите папку проекта.")
        target_key = path_key(raw_root)
        for item in (*self.draft.roots, *self._applied_roots, *self.history):
            if path_key(item) == target_key:
                return item
        raise ManagerError("Область работы можно настраивать только для папок из списка или истории.")

    def inspect_scope(self, root: str, subpath: str = "") -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                canonical = self._resolve_known_root_locked(root)
            if subpath is not None and not isinstance(subpath, str):
                raise ManagerError("Некорректный путь подпапки.")
            target = Path(canonical)
            if not target.is_dir():
                raise ManagerError(f"Папка не найдена на диске: {canonical}")
            try:
                info = inspect_project_scope_options(target, subpath=subpath or "")
            except (OSError, ValueError) as error:
                raise ManagerError(str(error)) from None
            current = self.manager.scope_store.get(canonical).to_dict()
            info["root"] = canonical
            info["current"] = current
            return info

    def save_scope(
        self,
        root: str,
        *,
        unity_scenes: Any = (),
        excluded_dirs: Any = (),
    ) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                canonical = self._resolve_known_root_locked(root)
                if unity_scenes is None:
                    unity_scenes = ()
                if excluded_dirs is None:
                    excluded_dirs = ()
                if not isinstance(unity_scenes, (list, tuple)) or not all(
                    isinstance(x, str) for x in unity_scenes
                ):
                    raise ManagerError("Список сцен должен состоять из строк.")
                if not isinstance(excluded_dirs, (list, tuple)) or not all(
                    isinstance(x, str) for x in excluded_dirs
                ):
                    raise ManagerError("Список исключённых папок должен состоять из строк.")
                try:
                    saved = self.manager.scope_store.set_scope(
                        canonical,
                        unity_scenes=unity_scenes,
                        excluded_dirs=excluded_dirs,
                    )
                except OSError as error:
                    raise ManagerError(f"Не удалось сохранить область работы: {error}") from None
                return {
                    "scope": saved.to_dict(),
                    "state": self._build_state_locked(),
                }

    def get_logs(
        self,
        *,
        after_id: int = 0,
        codex_after_id: int = 0,
        limit: int = 200,
        inflight_only: bool = False,
    ) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                if inflight_only:
                    return self.manager.read_activity_inflight()
                return self.manager.read_activity_logs(after_id=after_id, codex_after_id=codex_after_id, limit=limit)

    def get_log_image(
        self,
        *,
        image_id: str = "",
        source: str = "gemini",
        path: str = "",
        project: str = "",
    ) -> tuple[bytes, str] | None:
        with self._track_operation():
            with self._lock:
                roots: list[str] = []
                roots.extend(self._applied_roots)
                roots.extend(self.draft.roots)
                return self.manager.read_activity_image(
                    image_id=image_id,
                    source=source,
                    path=path,
                    project=project,
                    roots=roots,
                )

    def get_telemetry_stats(
        self,
        *,
        last_n: int = 500,
        since_hours: float | None = None,
        session_id: str = "",
        project: str = "",
        build: str = "all",
        source: str = "gemini",
    ) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                return self.manager.read_telemetry_stats(
                    last_n=last_n,
                    since_hours=since_hours,
                    session_id=session_id,
                    project=project,
                    build=build,
                    source=source,
                )

    def clear_logs(self) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                self.manager.clear_activity_logs()
                return {"ok": True, "entries": [], "last_id": 0, "total": 0, "reset": True}

    def rollback_log_file(
        self,
        *,
        snapshot_id: str = "",
        project: str = "",
        path: str = "",
        action: str = "modify",
        trash_path: str = "",
        destination: str = "",
        source: str = "gemini",
    ) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                self.touch()
                known_roots = tuple(dict.fromkeys((*self.draft.roots, *self._applied_roots, *self.history)))
            return self.manager.rollback_activity_file(
                snapshot_id=snapshot_id,
                project=project,
                path=path,
                action=action,
                trash_path=trash_path,
                destination=destination,
                source=source,
                roots=known_roots,
            )

    def test_sound(self, style: str | None = None, kind: str = "ok") -> dict[str, Any]:
        with self._lock:
            self.touch()
            chosen_style = normalize_sound_style(style if style is not None else self.draft.notify_style)
            chosen_kind = normalize_kind(kind)
        played = play_sound(chosen_kind, chosen_style, async_play=True)
        return {"ok": True, "played": played, "style": chosen_style, "kind": chosen_kind}

    @staticmethod
    def _normalize_test_filters(raw_filters: Any) -> list[str]:
        if raw_filters is None:
            return []
        items = raw_filters.split() if isinstance(raw_filters, str) else (
            list(raw_filters) if isinstance(raw_filters, (list, tuple)) else []
        )
        cleaned: list[str] = []
        for item in items:
            if not isinstance(item, str):
                continue
            tok = item.strip()[:64]
            if not tok or tok.startswith("-"):
                continue
            if tok not in cleaned:
                cleaned.append(tok)
            if len(cleaned) >= 8:
                break
        return cleaned

    @staticmethod
    def _empty_test_progress() -> dict[str, Any]:
        return {
            "planned": 0,
            "done": 0,
            "passed": 0,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
            "current_module": "",
            "current_title": "",
            "current_test": "",
            "groups": [],
            "failures": [],
        }

    def _apply_test_event_locked(self, run_id: int, event: dict[str, Any]) -> None:
        if self._test_state["run_id"] != run_id:
            return
        prog = self._test_state["progress"]
        ev_type = str(event.get("event") or "")
        if ev_type == "plan":
            prog["planned"] = int(event.get("total") or 0)
            raw_groups = event.get("groups") or []
            prog["groups"] = [
                {
                    "module": str(g.get("module") or ""),
                    "title": str(g.get("title") or g.get("module") or ""),
                    "planned": int(g.get("planned") or 0),
                    "total": int(g.get("planned") or 0),
                    "state": "pending",
                    "ok": True,
                    "passed": 0,
                    "failed": 0,
                    "errors": 0,
                    "skipped": 0,
                    "duration_s": None,
                    "current_test": "",
                    "outcomes": [],
                }
                for g in raw_groups
                if isinstance(g, dict)
            ]
            return
        if ev_type == "group_start":
            mod = str(event.get("module") or "")
            title = str(event.get("title") or mod)
            prog["current_module"] = mod
            prog["current_title"] = title
            prog["current_test"] = ""
            for g in prog["groups"]:
                if g["module"] == mod:
                    g["state"] = "running"
                    g["current_test"] = ""
                    break
            return
        if ev_type == "test_start":
            mod = str(event.get("module") or "")
            title = str(event.get("title") or mod)
            tname = str(event.get("test_name") or "")
            prog["current_module"] = mod
            prog["current_title"] = title
            prog["current_test"] = tname
            for g in prog["groups"]:
                if g["module"] == mod:
                    g["state"] = "running"
                    g["current_test"] = tname
                    break
            return
        if ev_type == "test_done":
            mod = str(event.get("module") or "")
            tname = str(event.get("test_name") or "")
            status = str(event.get("status") or "ok")
            dur_ms = float(event.get("duration_ms") or 0.0)
            skip_reason = str(event.get("skip_reason") or "")
            prog["done"] += 1
            if status == "ok":
                prog["passed"] += 1
            elif status == "skip":
                prog["skipped"] += 1
            elif status == "fail":
                prog["failed"] += 1
            else:
                prog["errors"] += 1
            new_fails = event.get("failures")
            if isinstance(new_fails, list):
                for rec in new_fails:
                    if isinstance(rec, dict):
                        prog["failures"].append(rec)
            for g in prog["groups"]:
                if g["module"] == mod:
                    if status == "ok":
                        g["passed"] += 1
                    elif status == "skip":
                        g["skipped"] += 1
                    elif status == "fail":
                        g["failed"] += 1
                        g["ok"] = False
                    else:
                        g["errors"] += 1
                        g["ok"] = False
                    g["outcomes"].append({
                        "test_name": tname,
                        "status": status,
                        "duration_ms": round(dur_ms, 1),
                        "skip_reason": skip_reason,
                    })
                    g["current_test"] = ""
                    break
            return
        if ev_type == "group_done":
            grp = event.get("group")
            if not isinstance(grp, dict):
                return
            mod = str(grp.get("module") or "")
            is_ok = bool(grp.get("ok", True))
            for g in prog["groups"]:
                if g["module"] == mod:
                    g["state"] = "ok" if is_ok else "fail"
                    g["ok"] = is_ok
                    g["total"] = int(grp.get("total") or g["total"])
                    g["passed"] = int(grp.get("passed") or 0)
                    g["failed"] = int(grp.get("failed") or 0)
                    g["errors"] = int(grp.get("errors") or 0)
                    g["skipped"] = int(grp.get("skipped") or 0)
                    g["duration_s"] = grp.get("duration_s")
                    g["current_test"] = ""
                    if isinstance(grp.get("outcomes"), list):
                        g["outcomes"] = list(grp["outcomes"])
                    break
            grp_fails = event.get("failures")
            if isinstance(grp_fails, list):
                existing_keys = {
                    (str(f.get("module") or ""), str(f.get("test_name") or ""), str(f.get("reason") or ""))
                    for f in prog["failures"]
                    if isinstance(f, dict)
                }
                for rec in grp_fails:
                    if isinstance(rec, dict):
                        key = (str(rec.get("module") or ""), str(rec.get("test_name") or ""), str(rec.get("reason") or ""))
                        if key not in existing_keys:
                            existing_keys.add(key)
                            prog["failures"].append(rec)
            prog["passed"] = sum(int(g.get("passed") or 0) for g in prog["groups"])
            prog["failed"] = sum(int(g.get("failed") or 0) for g in prog["groups"])
            prog["errors"] = sum(int(g.get("errors") or 0) for g in prog["groups"])
            prog["skipped"] = sum(int(g.get("skipped") or 0) for g in prog["groups"])
            prog["done"] = prog["passed"] + prog["failed"] + prog["errors"] + prog["skipped"]
            prog["current_test"] = ""
            return

    def _execute_tests_subprocess(self, run_id: int, filters: list[str]) -> dict[str, Any]:
        python_exe = str(PYTHON) if PYTHON.is_file() else sys.executable
        runner_path = APP_DIR / "run_tests.py"
        if not runner_path.is_file():
            raise ManagerError("Не найден файл run_tests.py.")
        cmd = [python_exe, "-u", "-X", "utf8", "-B", str(runner_path), "--json-stream"]
        if filters:
            cmd.append("--")
            cmd.extend(filters)
        popen_kwargs: dict[str, Any] = {
            "cwd": APP_DIR,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.Popen(cmd, **popen_kwargs)
        with self._test_lock:
            if self._test_state["run_id"] != run_id or self._test_state["cancelled"]:
                try:
                    proc.terminate()
                except OSError:
                    pass
                return None
            self._test_proc = proc
        timed_out = threading.Event()
        stderr_lines: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for raw_err in iter(proc.stderr.readline, b""):
                    if len(stderr_lines) < 80:
                        stderr_lines.append(raw_err.decode("utf-8", errors="replace"))
            except Exception:
                pass

        def _on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, name=f"tests-stderr-{run_id}", daemon=True)
        stderr_thread.start()
        watchdog = threading.Timer(180.0, _on_timeout)
        watchdog.daemon = True
        watchdog.start()
        final_result: dict[str, Any] | None = None
        raw_tail: list[str] = []
        try:
            if proc.stdout is not None:
                for raw_bytes in iter(proc.stdout.readline, b""):
                    line = raw_bytes.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    if len(raw_tail) < 20:
                        raw_tail.append(line)
                    if not (line.startswith("{") and line.endswith("}")):
                        continue
                    try:
                        data = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(data, dict):
                        continue
                    ev_type = data.get("event")
                    if ev_type == "finish" and isinstance(data.get("result"), dict):
                        final_result = data["result"]
                    elif ev_type:
                        with self._test_lock:
                            self._apply_test_event_locked(run_id, data)
                    elif "total" in data and "groups" in data:
                        final_result = data
            proc.wait(timeout=5)
        finally:
            watchdog.cancel()
            stderr_thread.join(timeout=1.0)
            with self._test_lock:
                if self._test_proc is proc:
                    self._test_proc = None
        with self._test_lock:
            was_cancelled = bool(self._test_state["run_id"] != run_id or self._test_state["cancelled"])
        if was_cancelled:
            return None
        if timed_out.is_set():
            raise subprocess.TimeoutExpired(cmd, 180)
        if final_result is not None:
            return final_result
        err_tail = ("".join(stderr_lines) or "\n".join(raw_tail)).strip()[-500:]
        raise ManagerError(err_tail or f"Тесты завершились с кодом {proc.returncode} без JSON-отчёта.")

    @staticmethod
    def _terminate_test_process(proc: Any) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
        except OSError:
            pass

    @staticmethod
    def _terminate_process_tree(proc: Any) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is not None:
                return
            pid = getattr(proc, "pid", None)
            if os.name == "nt" and isinstance(pid, int) and pid > 0:
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(pid)],
                        capture_output=True,
                        timeout=4,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            pass

    def _is_fastcore_buildable(self) -> bool:
        if self.build_fastcore_callback is not None:
            return True
        return FASTCORE_SCRIPT_PATH.is_file() and FASTCORE_MANIFEST_PATH.is_file()

    def _get_backends_info(self, *, force_refresh: bool = False) -> dict[str, Any]:
        cb = self.probe_backends_callback
        if cb is not None:
            with self._backends_cache_lock:
                if not force_refresh and self._instance_backends_cache is not None:
                    cached = self._instance_backends_cache
                    return {
                        "search_backend": dict(cached["search_backend"]),
                        "csharp_parser": dict(cached["csharp_parser"]),
                        "unity_index": dict(cached["unity_index"]),
                    }
            try:
                raw = cb()
            except Exception:
                raw = _default_backends_fallback()
            fallback = _default_backends_fallback()
            normalized = {
                "search_backend": dict(raw.get("search_backend") or fallback["search_backend"]),
                "csharp_parser": dict(raw.get("csharp_parser") or fallback["csharp_parser"]),
                "unity_index": dict(raw.get("unity_index") or fallback["unity_index"]),
            }
            with self._backends_cache_lock:
                self._instance_backends_cache = normalized
            return {
                "search_backend": dict(normalized["search_backend"]),
                "csharp_parser": dict(normalized["csharp_parser"]),
                "unity_index": dict(normalized["unity_index"]),
            }
        return _get_cached_backends_info(force_refresh=force_refresh)

    def _append_fastcore_line_locked(self, run_id: int, raw_line: str) -> None:
        if self._fastcore_state["run_id"] != run_id:
            return
        cleaned = _ANSI_ESCAPE_RE.sub("", str(raw_line or "")).rstrip("\r\n")
        if not cleaned:
            return
        if len(cleaned) > 500:
            cleaned = cleaned[:497] + "…"
        lines = self._fastcore_state["lines"]
        lines.append(cleaned)
        if len(lines) > FASTCORE_MAX_LOG_LINES:
            del lines[: len(lines) - FASTCORE_MAX_LOG_LINES]
        low = cleaned.casefold()
        if "running rust tests" in low or "running unittests" in low:
            self._fastcore_state["phase"] = "cargo_test"
            self._fastcore_state["phase_label"] = "Запуск Rust-тестов (cargo test)…"
        elif "building _mcp_fastcore" in low or "maturin develop" in low:
            self._fastcore_state["phase"] = "building"
            self._fastcore_state["phase_label"] = "Сборка _mcp_fastcore.pyd (maturin)…"
        elif "verifying _mcp_fastcore" in low:
            self._fastcore_state["phase"] = "verifying"
            self._fastcore_state["phase_label"] = "Проверка собранного модуля…"

    def _snapshot_fastcore_locked(self) -> dict[str, Any]:
        st = self._fastcore_state
        elapsed_s = 0.0
        if st["running"] and st["started_mono"] is not None:
            elapsed_s = round(max(0.0, time.monotonic() - st["started_mono"]), 1)
        elif isinstance(st.get("duration_s"), (int, float)):
            elapsed_s = round(float(st["duration_s"]), 2)
        elif isinstance(st.get("stopped_elapsed_s"), (int, float)):
            elapsed_s = round(float(st["stopped_elapsed_s"]), 1)
        return {
            "available": self._is_fastcore_buildable(),
            "running": bool(st["running"]),
            "cancelled": bool(st.get("cancelled")),
            "ok": st.get("ok"),
            "run_id": int(st["run_id"]),
            "phase": str(st.get("phase") or "idle"),
            "phase_label": str(st.get("phase_label") or ""),
            "with_tests": bool(st.get("with_tests", True)),
            "with_csharp_ast": bool(st.get("with_csharp_ast", False)),
            "started_at": st.get("started_at"),
            "finished_at": st.get("finished_at"),
            "elapsed_s": elapsed_s,
            "duration_s": st.get("duration_s"),
            "server_was_running": bool(st.get("server_was_running")),
            "server_restarted": st.get("server_restarted"),
            "restart_error": st.get("restart_error"),
            "exit_code": st.get("exit_code"),
            "lines": list(st.get("lines") or ()),
            "summary": str(st.get("summary") or ""),
            "error": st.get("error"),
            "backends": st.get("backends"),
        }

    @staticmethod
    def _has_msvc_build_tools(env: dict[str, str]) -> bool:
        if shutil.which("link.exe", path=env.get("PATH")):
            return True
        pf86 = env.get("ProgramFiles(x86)", "")
        if pf86:
            vswhere = Path(pf86) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
            if vswhere.is_file():
                try:
                    probe = subprocess.run(
                        [
                            str(vswhere),
                            "-latest",
                            "-products",
                            "*",
                            "-requires",
                            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                            "-property",
                            "installationPath",
                        ],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
                        check=False,
                    )
                    if probe.returncode == 0 and (probe.stdout or "").strip():
                        return True
                except (OSError, subprocess.SubprocessError):
                    pass
        return False

    def _execute_fastcore_subprocess(
        self,
        run_id: int,
        *,
        with_tests: bool,
        with_csharp_ast: bool,
        on_line: Callable[[str], None],
    ) -> dict[str, Any]:
        """Run cargo test + maturin develop directly without powershell.exe (avoids WinError 740 UAC elevation issues)."""
        if not FASTCORE_MANIFEST_PATH.is_file():
            raise ManagerError("Не найден файл native/mcp_fastcore/Cargo.toml.")
        if not PYTHON.is_file():
            raise ManagerError("Не найден .venv\\Scripts\\python.exe.")

        child_env = dict(os.environ)
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env["PYTHONUTF8"] = "1"
        child_env["CARGO_TERM_COLOR"] = "never"
        child_env["PYO3_PYTHON"] = str(PYTHON)
        child_env["VIRTUAL_ENV"] = str(APP_DIR / ".venv")

        extra_paths: list[str] = []
        cargo_bin = Path.home() / ".cargo" / "bin"
        if cargo_bin.is_dir():
            extra_paths.append(str(cargo_bin))
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            bp_proc = subprocess.run(
                [str(PYTHON), "-c", "import sys; print(sys.base_prefix)"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=no_win,
                check=False,
            )
            py_base = (bp_proc.stdout or "").strip()
            if py_base and Path(py_base).is_dir():
                extra_paths.insert(0, py_base)
        except (OSError, subprocess.SubprocessError):
            pass
        if extra_paths:
            cur_path = child_env.get("PATH", "")
            child_env["PATH"] = os.pathsep.join([*extra_paths, cur_path]) if cur_path else os.pathsep.join(extra_paths)

        cargo_exe = shutil.which("cargo", path=child_env.get("PATH"))
        if not cargo_exe:
            cand_cargo = cargo_bin / ("cargo.exe" if os.name == "nt" else "cargo")
            if cand_cargo.is_file():
                cargo_exe = str(cand_cargo)
        if not cargo_exe:
            raise ManagerError("Не найден Rust toolchain (cargo). Установите rustup: https://rustup.rs/")

        if os.name == "nt" and not with_csharp_ast and not self._has_msvc_build_tools(child_env):
            rustup_exe = shutil.which("rustup", path=child_env.get("PATH"))
            if rustup_exe:
                try:
                    rt = subprocess.run(
                        [rustup_exe, "toolchain", "list"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=8,
                        env=child_env,
                        creationflags=no_win,
                        check=False,
                    )
                    if "stable-x86_64-pc-windows-gnu" in (rt.stdout or ""):
                        child_env["RUSTUP_TOOLCHAIN"] = "stable-x86_64-pc-windows-gnu"
                        on_line("==> MSVC Build Tools not found; using stable-x86_64-pc-windows-gnu for pure-Rust build.")
                except (OSError, subprocess.SubprocessError):
                    pass

        deadline = time.monotonic() + FASTCORE_BUILD_TIMEOUT_S
        captured_tail: list[str] = []

        def _run_step(cmd: list[str]) -> tuple[int, bool]:
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                raise subprocess.TimeoutExpired(cmd, FASTCORE_BUILD_TIMEOUT_S)
            popen_kwargs: dict[str, Any] = {
                "cwd": str(APP_DIR),
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "bufsize": 0,
                "env": child_env,
            }
            if no_win:
                popen_kwargs["creationflags"] = no_win
            proc = subprocess.Popen(cmd, **popen_kwargs)
            with self._fastcore_lock:
                if self._fastcore_state["run_id"] != run_id or self._fastcore_state["cancelled"]:
                    self._terminate_process_tree(proc)
                    return -15, True
                self._fastcore_proc = proc
            timed_out = threading.Event()

            def _on_timeout() -> None:
                timed_out.set()
                self._terminate_process_tree(proc)

            watchdog = threading.Timer(remaining, _on_timeout)
            watchdog.daemon = True
            watchdog.start()
            try:
                if proc.stdout is not None:
                    for raw_bytes in iter(proc.stdout.readline, b""):
                        text_line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                        if text_line:
                            on_line(text_line)
                            captured_tail.append(text_line)
                            if len(captured_tail) > 40:
                                del captured_tail[: len(captured_tail) - 40]
                proc.wait(timeout=10)
            finally:
                watchdog.cancel()
                with self._fastcore_lock:
                    if self._fastcore_proc is proc:
                        self._fastcore_proc = None
            with self._fastcore_lock:
                was_cancelled = bool(self._fastcore_state["run_id"] != run_id or self._fastcore_state["cancelled"])
            if was_cancelled:
                return int(proc.returncode if proc.returncode is not None else -15), True
            if timed_out.is_set():
                raise subprocess.TimeoutExpired(cmd, FASTCORE_BUILD_TIMEOUT_S)
            return int(proc.returncode if proc.returncode is not None else -1), False

        def _format_failure(rc: int) -> dict[str, Any]:
            joined_low = "\n".join(captured_tail).casefold()
            lock_hint = ""
            if any(tok in joined_low for tok in ("access is denied", "os error 5", "os error 32", "being used by another process", "permissionerror")):
                lock_hint = (
                    " Файл _mcp_fastcore.pyd заблокирован другим процессом "
                    "(например, сторонним MCP-клиентом или старым окном ProjectFiles.pyw — закройте их и повторите)."
                )
            err_tail = next((ln for ln in reversed(captured_tail) if ln.strip()), "")[:320]
            return {
                "ok": False,
                "exit_code": rc,
                "error": (f"Сборка завершилась с кодом {rc}: {err_tail}" if err_tail else f"Сборка завершилась с кодом {rc}.") + lock_hint,
            }

        cargo_features = ["--features", "csharp-ast"] if with_csharp_ast else []
        maturin_features = ["--features", "extension-module,csharp-ast"] if with_csharp_ast else []

        if with_tests:
            on_line("==> Running Rust tests (cargo test)...")
            rc, cancelled = _run_step([cargo_exe, "test", "--manifest-path", str(FASTCORE_MANIFEST_PATH), *cargo_features])
            if cancelled:
                return {"ok": False, "cancelled": True, "exit_code": rc}
            if rc != 0:
                return _format_failure(rc)

        has_maturin = False
        try:
            chk = subprocess.run(
                [str(PYTHON), "-c", "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('maturin') else 1)"],
                capture_output=True,
                timeout=10,
                env=child_env,
                creationflags=no_win,
                check=False,
            )
            has_maturin = chk.returncode == 0
        except (OSError, subprocess.SubprocessError):
            has_maturin = False

        if not has_maturin:
            on_line("==> Installing maturin into .venv...")
            rc, cancelled = _run_step(
                [str(PYTHON), "-m", "pip", "install", "--disable-pip-version-check", "maturin>=1.7,<2.0"]
            )
            if cancelled:
                return {"ok": False, "cancelled": True, "exit_code": rc}
            if rc != 0:
                return _format_failure(rc)

        on_line("==> Building _mcp_fastcore.pyd into .venv via maturin develop...")
        rc, cancelled = _run_step(
            [str(PYTHON), "-m", "maturin", "develop", "--release", *maturin_features, "-m", str(FASTCORE_MANIFEST_PATH)]
        )
        if cancelled:
            return {"ok": False, "cancelled": True, "exit_code": rc}
        if rc != 0:
            return _format_failure(rc)

        on_line("==> Verifying _mcp_fastcore import and active backends...")
        verify_py = (
            "import _mcp_fastcore, workspace, code_nav, unity_index; "
            "print('fastcore:', _mcp_fastcore.backend_info()); "
            "print('search:', workspace.search_backend_info()); "
            "print('csharp:', code_nav.csharp_parser_info()); "
            "print('unity_index:', unity_index.unity_index_backend_info())"
        )
        rc, cancelled = _run_step([str(PYTHON), "-B", "-X", "utf8", "-c", verify_py])
        if cancelled:
            return {"ok": False, "cancelled": True, "exit_code": rc}
        if rc != 0:
            return _format_failure(rc)
        return {"ok": True, "exit_code": 0}

    def _fastcore_build_worker(self, run_id: int, with_tests: bool, with_csharp_ast: bool) -> None:
        with self._track_operation():
            started_mono = time.monotonic()
            saved_settings: Settings | None = None
            build_ok = False
            build_cancelled = False
            exit_code: int | None = None
            err_text: str | None = None
            server_restarted: bool | None = None
            restart_error: str | None = None
            fresh_backends: dict[str, Any] | None = None

            def _emit(line: str) -> None:
                with self._fastcore_lock:
                    self._append_fastcore_line_locked(run_id, line)

            try:
                with self._lock:
                    listener = self.manager.listener()
                    if listener and listener.settings:
                        saved_settings = listener.settings
                        with self._fastcore_lock:
                            if self._fastcore_state["run_id"] == run_id:
                                self._fastcore_state["server_was_running"] = True
                                self._fastcore_state["phase"] = "stopping_server"
                                self._fastcore_state["phase_label"] = "Останавливаю MCP-сервер (освобождаю .pyd)…"
                                self._append_fastcore_line_locked(run_id, "==> Остановка MCP-сервера для освобождения _mcp_fastcore.pyd…")
                        self.manager.stop(listener)
                if saved_settings is not None:
                    time.sleep(0.15)

                with self._fastcore_lock:
                    if self._fastcore_state["run_id"] != run_id or self._fastcore_state["cancelled"]:
                        build_cancelled = True
                    else:
                        self._fastcore_state["phase"] = "cargo_test" if with_tests else "building"
                        self._fastcore_state["phase_label"] = (
                            "Запуск Rust-тестов (cargo test)…"
                            if with_tests
                            else "Сборка _mcp_fastcore.pyd (maturin)…"
                        )

                if not build_cancelled:
                    if self.build_fastcore_callback is not None:
                        outcome = self.build_fastcore_callback(
                            {"with_tests": with_tests, "with_csharp_ast": with_csharp_ast},
                            _emit,
                        )
                    else:
                        outcome = self._execute_fastcore_subprocess(
                            run_id,
                            with_tests=with_tests,
                            with_csharp_ast=with_csharp_ast,
                            on_line=_emit,
                        )
                    if isinstance(outcome, dict):
                        build_cancelled = bool(outcome.get("cancelled"))
                        build_ok = bool(outcome.get("ok")) and not build_cancelled
                        if outcome.get("exit_code") is not None:
                            exit_code = int(outcome["exit_code"])
                        if not build_ok and not build_cancelled:
                            err_text = str(outcome.get("error") or "Сборка завершилась с ошибкой.")
                    else:
                        build_ok = bool(outcome)
                        if not build_ok:
                            err_text = "Сборка завершилась с ошибкой."
            except subprocess.TimeoutExpired:
                err_text = f"Превышено время сборки Rust ({int(FASTCORE_BUILD_TIMEOUT_S)} сек)."
            except Exception as exc:
                err_text = str(exc) or type(exc).__name__
            finally:
                if not self._shutting_down:
                    try:
                        fresh_backends = self._get_backends_info(force_refresh=True)
                    except Exception:
                        fresh_backends = None
                if saved_settings is not None and not self._shutting_down:
                    with self._fastcore_lock:
                        if self._fastcore_state["run_id"] == run_id:
                            self._fastcore_state["phase"] = "restarting_server"
                            self._fastcore_state["phase_label"] = "Перезапускаю MCP-сервер…"
                            self._append_fastcore_line_locked(run_id, "==> Запуск MCP-сервера обратно…")
                    try:
                        with self._lock:
                            if not self.manager.listener():
                                self.manager.start(saved_settings)
                        server_restarted = True
                    except Exception as restart_exc:
                        server_restarted = False
                        restart_error = str(restart_exc) or type(restart_exc).__name__
                        _emit(f"Ошибка перезапуска MCP-сервера: {restart_error}")

                finished_at = time.strftime("%H:%M:%S")
                duration_s = round(max(0.0, time.monotonic() - started_mono), 2)
                with self._fastcore_lock:
                    if self._fastcore_state["run_id"] == run_id:
                        is_cancelled = build_cancelled or bool(self._fastcore_state["cancelled"])
                        self._fastcore_state["running"] = False
                        self._fastcore_state["started_mono"] = None
                        self._fastcore_state["finished_at"] = finished_at
                        self._fastcore_state["duration_s"] = duration_s
                        self._fastcore_state["exit_code"] = exit_code
                        self._fastcore_state["server_restarted"] = server_restarted
                        self._fastcore_state["restart_error"] = restart_error
                        self._fastcore_state["backends"] = fresh_backends
                        if is_cancelled:
                            self._fastcore_state["cancelled"] = True
                            self._fastcore_state["ok"] = False
                            self._fastcore_state["phase"] = "cancelled"
                            self._fastcore_state["phase_label"] = "Сборка остановлена"
                            self._fastcore_state["error"] = None
                        elif build_ok:
                            ver_tag = ""
                            if isinstance(fresh_backends, dict):
                                v = (fresh_backends.get("search_backend") or {}).get("rust_version")
                                if v:
                                    ver_tag = f" v{v}"
                            self._fastcore_state["ok"] = True
                            self._fastcore_state["phase"] = "done"
                            self._fastcore_state["phase_label"] = f"Rust-модуль собран{ver_tag}"
                            self._fastcore_state["summary"] = (
                                f"_mcp_fastcore{ver_tag} собран"
                                + (" и проверен (cargo test)" if with_tests else "")
                                + (", MCP-сервер перезапущен" if server_restarted is True else "")
                            )
                            self._fastcore_state["error"] = None
                        else:
                            self._fastcore_state["ok"] = False
                            self._fastcore_state["phase"] = "error"
                            self._fastcore_state["phase_label"] = "Ошибка сборки Rust"
                            self._fastcore_state["error"] = err_text or "Сборка завершилась с ошибкой."

    def get_fastcore_status(self) -> dict[str, Any]:
        self.touch()
        with self._fastcore_lock:
            return self._snapshot_fastcore_locked()

    def start_fastcore_build(
        self,
        *,
        with_tests: bool = True,
        with_csharp_ast: bool = False,
    ) -> dict[str, Any]:
        self.touch()
        if not self._is_fastcore_buildable():
            raise ManagerError("Скрипт Build-FastCore.ps1 или крейт native/mcp_fastcore не найдены.")
        run_with_tests = bool(with_tests)
        run_with_cs = bool(with_csharp_ast)
        with self._fastcore_lock:
            if self._fastcore_state["running"]:
                snap = self._snapshot_fastcore_locked()
                snap["already_running"] = True
                return snap
            run_id = int(self._fastcore_state["run_id"]) + 1
            self._fastcore_state["running"] = True
            self._fastcore_state["cancelled"] = False
            self._fastcore_state["ok"] = None
            self._fastcore_state["run_id"] = run_id
            self._fastcore_state["phase"] = "stopping_server"
            self._fastcore_state["phase_label"] = "Подготовка сборки Rust…"
            self._fastcore_state["with_tests"] = run_with_tests
            self._fastcore_state["with_csharp_ast"] = run_with_cs
            self._fastcore_state["started_mono"] = time.monotonic()
            self._fastcore_state["stopped_elapsed_s"] = None
            self._fastcore_state["duration_s"] = None
            self._fastcore_state["started_at"] = time.strftime("%H:%M:%S")
            self._fastcore_state["finished_at"] = None
            self._fastcore_state["server_was_running"] = False
            self._fastcore_state["server_restarted"] = None
            self._fastcore_state["restart_error"] = None
            self._fastcore_state["exit_code"] = None
            self._fastcore_state["lines"] = []
            self._fastcore_state["summary"] = ""
            self._fastcore_state["error"] = None
            self._fastcore_state["backends"] = None
            snap = self._snapshot_fastcore_locked()
            snap["already_running"] = False
        worker = threading.Thread(
            target=self._fastcore_build_worker,
            args=(run_id, run_with_tests, run_with_cs),
            name=f"launcher-fastcore-{run_id}",
            daemon=True,
        )
        worker.start()
        return snap

    def stop_fastcore_build(self) -> dict[str, Any]:
        self.touch()
        with self._fastcore_lock:
            if not self._fastcore_state["running"]:
                snap = self._snapshot_fastcore_locked()
                snap["stopped"] = False
                return snap
            started_mono = self._fastcore_state["started_mono"]
            elapsed = round(max(0.0, time.monotonic() - started_mono), 1) if started_mono is not None else 0.0
            self._fastcore_state["cancelled"] = True
            self._fastcore_state["stopped_elapsed_s"] = elapsed
            self._fastcore_state["phase"] = "cancelled"
            self._fastcore_state["phase_label"] = "Остановка сборки…"
            self._fastcore_state["error"] = None
            proc = self._fastcore_proc
            self._fastcore_proc = None
            snap = self._snapshot_fastcore_locked()
            snap["stopped"] = True
        self._terminate_process_tree(proc)
        return snap

    def shutdown(self) -> None:
        self._shutting_down = True
        with self._test_lock:
            proc = self._test_proc
            self._test_proc = None
            if self._test_state["running"]:
                self._test_state["cancelled"] = True
                self._test_state["running"] = False
        with self._fastcore_lock:
            fc_proc = self._fastcore_proc
            self._fastcore_proc = None
            if self._fastcore_state["running"]:
                self._fastcore_state["cancelled"] = True
                self._fastcore_state["running"] = False
        self._terminate_test_process(proc)
        self._terminate_process_tree(fc_proc)

    def stop_tests(self) -> dict[str, Any]:
        self.touch()
        with self._test_lock:
            if not self._test_state["running"]:
                snap = self._snapshot_tests_locked()
                snap["stopped"] = False
                return snap
            started_mono = self._test_state["started_mono"]
            elapsed = round(max(0.0, time.monotonic() - started_mono), 1) if started_mono is not None else 0.0
            self._test_state["running"] = False
            self._test_state["cancelled"] = True
            self._test_state["started_mono"] = None
            self._test_state["stopped_elapsed_s"] = elapsed
            self._test_state["finished_at"] = time.strftime("%H:%M:%S")
            self._test_state["error"] = None
            prog = self._test_state["progress"]
            prog["current_test"] = ""
            for g in prog["groups"]:
                if g.get("state") == "running":
                    g["state"] = "cancelled"
                    g["current_test"] = ""
            proc = self._test_proc
            self._test_proc = None
            snap = self._snapshot_tests_locked()
            snap["stopped"] = True
        self._terminate_test_process(proc)
        return snap

    def _run_tests_worker(self, run_id: int, filters: list[str]) -> None:
        result_data: dict[str, Any] | None = None
        err_text: str | None = None
        try:
            if self.run_tests_callback is not None:
                result_data = self.run_tests_callback(list(filters))
            else:
                result_data = self._execute_tests_subprocess(run_id, filters)
        except subprocess.TimeoutExpired:
            err_text = "Превышено время выполнения тестов (180 сек)."
        except Exception as exc:
            err_text = str(exc) or type(exc).__name__
        finished_at = time.strftime("%H:%M:%S")
        with self._test_lock:
            if self._test_state["run_id"] == run_id and not self._test_state["cancelled"]:
                self._test_state["running"] = False
                self._test_state["started_mono"] = None
                self._test_state["finished_at"] = finished_at
                self._test_state["result"] = result_data
                self._test_state["error"] = err_text
                self._test_state["progress"]["current_test"] = ""

    def _snapshot_tests_locked(self) -> dict[str, Any]:
        st = self._test_state
        elapsed_s = 0.0
        if st["running"] and st["started_mono"] is not None:
            elapsed_s = round(max(0.0, time.monotonic() - st["started_mono"]), 1)
        elif isinstance(st["result"], dict) and isinstance(st["result"].get("duration_s"), (int, float)):
            elapsed_s = round(float(st["result"]["duration_s"]), 2)
        elif isinstance(st.get("stopped_elapsed_s"), (int, float)):
            elapsed_s = round(float(st["stopped_elapsed_s"]), 1)
        prog = st["progress"]
        prog_copy = {
            "planned": int(prog["planned"]),
            "done": int(prog["done"]),
            "passed": int(prog["passed"]),
            "failed": int(prog["failed"]),
            "errors": int(prog["errors"]),
            "skipped": int(prog["skipped"]),
            "current_module": prog["current_module"],
            "current_title": prog["current_title"],
            "current_test": prog["current_test"],
            "groups": [{**g, "outcomes": list(g.get("outcomes", ()))} for g in prog["groups"]],
            "failures": list(prog["failures"]),
        }
        return {
            "running": bool(st["running"]),
            "cancelled": bool(st.get("cancelled")),
            "run_id": int(st["run_id"]),
            "started_at": st["started_at"],
            "finished_at": st["finished_at"],
            "elapsed_s": elapsed_s,
            "filters": list(st["filters"]),
            "progress": prog_copy,
            "result": st["result"],
            "error": st["error"],
        }

    def get_tests_status(self) -> dict[str, Any]:
        self.touch()
        with self._test_lock:
            return self._snapshot_tests_locked()

    def start_tests(self, filters: Any = None) -> dict[str, Any]:
        self.touch()
        clean_filters = self._normalize_test_filters(filters)
        with self._test_lock:
            if self._test_state["running"]:
                snap = self._snapshot_tests_locked()
                snap["already_running"] = True
                return snap
            run_id = int(self._test_state["run_id"]) + 1
            self._test_state["running"] = True
            self._test_state["cancelled"] = False
            self._test_state["run_id"] = run_id
            self._test_state["started_mono"] = time.monotonic()
            self._test_state["stopped_elapsed_s"] = None
            self._test_state["started_at"] = time.strftime("%H:%M:%S")
            self._test_state["finished_at"] = None
            self._test_state["filters"] = clean_filters
            self._test_state["progress"] = self._empty_test_progress()
            self._test_state["result"] = None
            self._test_state["error"] = None
            snap = self._snapshot_tests_locked()
            snap["already_running"] = False
        worker = threading.Thread(
            target=self._run_tests_worker,
            args=(run_id, clean_filters),
            name=f"launcher-tests-{run_id}",
            daemon=True,
        )
        worker.start()
        return snap



_ACTIVITY_STREAM_VERSION = 1
_ACTIVITY_STREAM_BATCH = 96
_ACTIVITY_STREAM_IDLE_S = 4.0
_ACTIVITY_STREAM_MAX_REPLY = 64 * 1024
_ACTIVITY_STREAM_SOURCES = ("gemini", "codex")


@contextmanager
def _wait_for_activity_change(directory: Path):
    """One loopback reader sleeps on Windows directory notifications."""
    if os.name == "nt":
        try:
            import pywintypes
            import win32con
            import win32event
            import win32file
            flags = (
                win32con.FILE_NOTIFY_CHANGE_FILE_NAME
                | win32con.FILE_NOTIFY_CHANGE_SIZE
                | win32con.FILE_NOTIFY_CHANGE_LAST_WRITE
            )
            handle = win32file.FindFirstChangeNotification(str(directory), False, flags)
        except (ImportError, OSError):
            handle = None
        except pywintypes.error:
            handle = None
    else:
        handle = None

    def wait(ms: int) -> None:
        if handle is not None:
            try:
                if win32event.WaitForSingleObject(handle, ms) == win32event.WAIT_OBJECT_0:
                    # Re-arm before any reads; events during the scan wake the next wait.
                    win32file.FindNextChangeNotification(handle)
                    time.sleep(0.022)
                return
            except (OSError, pywintypes.error):
                pass
        # This may be an older install whose profile directory does not exist
        # yet, or a platform without Windows notifications.
        time.sleep(min(ms, 320) / 1000)

    try:
        yield wait
    finally:
        if handle is not None:
            try:
                win32file.FindCloseChangeNotification(handle)
            except (OSError, pywintypes.error):
                pass


def _stream_activity_frames(app: LauncherApp, previous: dict[str, int] | None):
    """Read bounded replay pages, followed by a current, redacted in-flight snapshot."""
    manager = app.manager
    paths = {"gemini": manager.activity_log_path, "codex": manager.codex_activity_log_path}
    cursors = previous.copy() if previous is not None else {source: 0 for source in paths}
    stamps: dict[str, Any] = {}
    files: dict[str, Any] = {}
    rows: dict[str, list[dict[str, Any]] | None] = {}
    first = True
    heartbeat = time.monotonic() + _ACTIVITY_STREAM_IDLE_S

    with _wait_for_activity_change(manager.activity_log_path.parent) as wait:
        while not app._shutting_down:
            records = {source: [] for source in paths}
            pending = False
            reset = first and previous is None
            saved = False
            source_changed = False
            for source, path in paths.items():
                journal = _log_file_version(path)
                if source in files and files[source] != journal:
                    saved = True
                files[source] = journal
                stamp = _log_file_version(lifecycle_path_for(path))
                if source not in stamps or stamp != stamps[source]:
                    was_present = rows.get(source) is not None
                    rows[source] = read_lifecycle_events(path) if stamp is not None else None
                    source_changed |= was_present != (rows[source] is not None)
                    stamps[source] = stamp
                available = rows.get(source) or []
                head = available[-1]["id"] if available else 0
                old = cursors[source]
                if (first and previous is None) or (old > head):
                    cursors[source] = head
                    reset = True
                elif head > old:
                    incoming = [row for row in available if row["id"] > old][:_ACTIVITY_STREAM_BATCH]
                    # The retained suffix can have moved, or the writer dropped
                    # an event after an I/O error. Signal a log resync, not a
                    # made-up run of start/finish events.
                    baseline = old or (incoming[0]["id"] - 1 if incoming else 0)
                    if any(row["id"] != baseline + i for i, row in enumerate(incoming, 1)):
                        cursors[source] = head
                        reset = True
                    elif incoming:
                        records[source] = incoming
                        cursors[source] = incoming[-1]["id"]
                        pending |= cursors[source] < head
            if first or reset or saved or source_changed or any(records.values()):
                initial = first
                first = False
                raw = manager.read_activity_inflight()
                snapshot = {
                    "gemini": project_live_inflight(raw.get("inflight")),
                    "codex": project_live_inflight((raw.get("codex") or {}).get("inflight")),
                }
                # A finish record is authoritative even if Windows temporarily
                # prevented removal from the independent inflight snapshot file.
                for source, active in snapshot.items():
                    ended = {
                        (row["pid"], row["call_key"])
                        for row in (rows.get(source) or [])
                        if row["phase"] == "finish"
                    }
                    snapshot[source] = [row for row in active if (row["pid"], row["call_key"]) not in ended]
                event = {
                    "version": _ACTIVITY_STREAM_VERSION,
                    "reset": reset,
                    "journal_changed": saved or initial or reset,
                    "events": records,
                    "inflight": snapshot,
                    "live_sources": [source for source in paths if rows.get(source) is not None],
                }
                encoded = json.dumps(event, separators=(",", ":"), ensure_ascii=True).encode("ascii")
                if len(encoded) > _ACTIVITY_STREAM_MAX_REPLY:
                    event.update(reset=True, journal_changed=True, events={source: [] for source in paths})
                    encoded = json.dumps(event, separators=(",", ":"), ensure_ascii=True).encode("ascii")
                cursor = ":".join(str(cursors[source]) for source in _ACTIVITY_STREAM_SOURCES)
                yield b"id: " + cursor.encode("ascii") + b"\nevent: lifecycle\ndata: " + encoded + b"\n\n"
                heartbeat = time.monotonic() + _ACTIVITY_STREAM_IDLE_S
            if pending:
                continue
            left = heartbeat - time.monotonic()
            if left <= 0:
                yield b": keepalive\n\n"
                heartbeat = time.monotonic() + _ACTIVITY_STREAM_IDLE_S
            wait(max(15, min(1000, int(max(0.0, left) * 1000))))


class LauncherHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, app: LauncherApp, host: str = "127.0.0.1", port: int = 0):
        self.app = app
        super().__init__((host, port), _make_handler(app))

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/"


def _make_handler(app: LauncherApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _expected_host(self) -> str:
            host, port = self.server.server_address[:2]
            return f"{host}:{port}"

        def _has_unread_body(self) -> bool:
            if self.headers.get("Transfer-Encoding"):
                return True
            length_raw = (self.headers.get("Content-Length") or "").strip()
            if not length_raw:
                return False
            try:
                return int(length_raw) > 0
            except ValueError:
                return True

        def _check_origin_and_host(self) -> bool:
            expected_host = self._expected_host()
            host_header = (self.headers.get("Host") or "").strip().lower()
            if host_header != expected_host.lower():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden host."}, close_connection=True)
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and origin != f"http://{expected_host.lower()}":
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden origin."}, close_connection=True)
                return False
            return True

        def _check_token(self, query: dict[str, list[str]]) -> bool:
            supplied = (self.headers.get("X-Panel-Token") or "").strip()
            if not supplied:
                supplied = (query.get("token") or [""])[0].strip()
            if not supplied or not secrets.compare_digest(supplied, app.token):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid session token."}, close_connection=True)
                return False
            return True

        def _read_json(self) -> dict[str, Any]:
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                raise ManagerError("Transfer-Encoding не поддерживается.")
            length_raw = self.headers.get("Content-Length", "0").strip()
            if not length_raw:
                return {}
            try:
                length = int(length_raw)
            except ValueError:
                self.close_connection = True
                raise ManagerError("Некорректный размер запроса.") from None
            if length < 0 or length > MAX_BODY_BYTES:
                self.close_connection = True
                raise ManagerError("Слишком большой запрос.")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise ManagerError("Некорректный JSON в запросе.") from None
            if not isinstance(data, dict):
                raise ManagerError("Ожидается JSON-объект.")
            return data

        def _send_bytes(
            self,
            status: HTTPStatus,
            body: bytes,
            content_type: str,
            *,
            cache_control: str = "no-store",
            close_connection: bool = False,
        ) -> None:
            if close_connection:
                self.close_connection = True
            self.send_response(int(status))
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'none'")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any], *, close_connection: bool = False) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8", close_connection=close_connection)


        def _send_activity_stream(self) -> None:
            host = self.server.server_address[0]
            if host != "127.0.0.1" or self.client_address[0] != "127.0.0.1" or self._has_unread_body():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Local launcher stream only."}, close_connection=True)
                return
            # Use the usual secret header. This endpoint never accepts it in a URL.
            if not self._check_token({}):
                return
            cursor = (self.headers.get("Last-Event-ID") or "").strip()
            previous = None
            if cursor:
                if not re.fullmatch(r"[0-9]{1,16}:[0-9]{1,16}", cursor) or any(int(i) >= 2**53 for i in cursor.split(":")):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid stream cursor."}, close_connection=True)
                    return
                previous = dict(zip(_ACTIVITY_STREAM_SOURCES, map(int, cursor.split(":"))))
            if not app._activity_stream_slots.acquire(blocking=False):
                self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Too many launcher streams."}, close_connection=True)
                return
            try:
                self.close_connection = True
                self.connection.settimeout(3.0)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-transform")
                self.send_header("Connection", "close")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                # Never hold _track_operation or touch the app for heartbeats.
                # A stream must not keep the launcher open when its window closes.
                with closing(_stream_activity_frames(app, previous)) as frames:
                    for frame in frames:
                        self.wfile.write(frame)
                        self.wfile.flush()
            except OSError:
                pass
            finally:
                app._activity_stream_slots.release()


        def do_GET(self) -> None:
            if not self._check_origin_and_host():
                return
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if path in ("/", "/index.html"):
                try:
                    html = app.render_html()
                except OSError as error:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error)})
                    return
                app.touch()
                self._send_bytes(HTTPStatus.OK, html, "text/html; charset=utf-8")
                return
            if path == "/api/state":
                if not self._check_token(query):
                    return
                try:
                    self._send_json(HTTPStatus.OK, app.get_state())
                except Exception as error:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            if path == "/api/activity-stream":
                self._send_activity_stream()
                return
            if path == "/api/logs":
                if not self._check_token(query):
                    return
                inflight_raw = (query.get("inflight_only") or [""])[0].strip().lower()
                inflight_only = inflight_raw in ("1", "true", "yes")
                if inflight_only:
                    try:
                        logs = app.get_logs(inflight_only=True)
                        self._send_json(HTTPStatus.OK, logs)
                    except Exception as error:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                    return
                try:
                    after_raw = (query.get("after") or ["0"])[0]
                    codex_after_raw = (query.get("codex_after") or ["0"])[0]
                    limit_raw = (query.get("limit") or ["200"])[0]
                    after_id = max(0, int(after_raw))
                    codex_after_id = max(0, int(codex_after_raw))
                    limit = max(1, min(400, int(limit_raw)))
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid log query parameters."})
                    return
                try:
                    logs = app.get_logs(after_id=after_id, codex_after_id=codex_after_id, limit=limit)
                    self._send_json(HTTPStatus.OK, logs)
                except Exception as error:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            if path == "/api/log-image":
                if not self._check_token(query):
                    return
                image_id = (query.get("id") or [""])[0].strip()[:140]
                source = (query.get("source") or ["gemini"])[0].strip()[:32]
                rel_path = (query.get("path") or [""])[0].strip()[:1024]
                project = (query.get("project") or [""])[0].strip()[:260]
                if not image_id and not rel_path:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Specify id or path."})
                    return
                try:
                    found = app.get_log_image(
                        image_id=image_id,
                        source=source,
                        path=rel_path,
                        project=project,
                    )
                except Exception as error:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                    return
                if found is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Image not found."})
                    return
                img_bytes, mime_type = found
                cache_hdr = "private, max-age=300" if image_id else "no-store"
                self._send_bytes(HTTPStatus.OK, img_bytes, mime_type, cache_control=cache_hdr)
                return
            if path == "/api/tests/status":
                if not self._check_token(query):
                    return
                try:
                    self._send_json(HTTPStatus.OK, app.get_tests_status())
                except Exception as error:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            if path == "/api/fastcore/status":
                if not self._check_token(query):
                    return
                try:
                    self._send_json(HTTPStatus.OK, app.get_fastcore_status())
                except Exception as error:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            if path == "/api/telemetry-stats":
                if not self._check_token(query):
                    return
                try:
                    last_n_raw = (query.get("last_n") or ["500"])[0].strip()
                    last_n = max(1, min(5000, int(last_n_raw)))
                    since_raw = (query.get("since_hours") or [""])[0].strip()
                    since_hours = float(since_raw) if since_raw else None
                    if since_hours is not None and (since_hours < 0 or since_hours != since_hours or since_hours == float("inf")):
                        raise ValueError("since_hours must be non-negative")
                    session_id = (query.get("session_id") or [""])[0].strip()[:64]
                    project = (query.get("project") or [""])[0].strip()[:120]
                    build = (query.get("build") or ["all"])[0]
                    source = (query.get("source") or ["gemini"])[0]
                    if build not in ("current", "previous", "all") or source not in ("gemini", "codex"):
                        raise ValueError("Invalid telemetry filter")
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid telemetry stats query parameters."})
                    return
                try:
                    stats = app.get_telemetry_stats(
                        last_n=last_n,
                        since_hours=since_hours,
                        session_id=session_id,
                        project=project,
                        build=build,
                        source=source,
                    )
                    stats["client"] = source
                    self._send_json(HTTPStatus.OK, stats)
                except Exception as error:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

        def do_POST(self) -> None:
            if not self._check_origin_and_host():
                return
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if not self._check_token(query):
                return
            try:
                if path == "/api/closing":
                    app.mark_closing()
                    self._send_json(HTTPStatus.OK, {"ok": True}, close_connection=self._has_unread_body())
                    return
                if path == "/api/ping":
                    app.touch()
                    self._send_json(HTTPStatus.OK, {"ok": True}, close_connection=self._has_unread_body())
                    return
                payload = self._read_json()
                if path == "/api/draft":
                    self._send_json(HTTPStatus.OK, app.update_draft(payload))
                elif path == "/api/reset":
                    self._send_json(HTTPStatus.OK, app.reset_draft())
                elif path == "/api/apply":
                    self._send_json(HTTPStatus.OK, app.apply_settings(payload or None))
                elif path == "/api/stop":
                    self._send_json(HTTPStatus.OK, app.stop_server())
                elif path == "/api/browse":
                    self._send_json(HTTPStatus.OK, app.browse_folder())
                elif path == "/api/folders/add":
                    self._send_json(HTTPStatus.OK, app.add_folder(payload.get("path", "")))
                elif path == "/api/history/delete":
                    self._send_json(HTTPStatus.OK, app.delete_history(payload.get("paths", [])))
                elif path == "/api/history/prune":
                    self._send_json(HTTPStatus.OK, app.prune_missing_history())
                elif path == "/api/presets/upsert":
                    self._send_json(
                        HTTPStatus.OK,
                        app.upsert_preset(payload.get("name", ""), payload.get("roots")),
                    )
                elif path == "/api/presets/delete":
                    self._send_json(HTTPStatus.OK, app.delete_preset(payload.get("name", "")))
                elif path == "/api/theme":
                    self._send_json(HTTPStatus.OK, app.set_theme(payload.get("theme", "light")))
                elif path == "/api/open-folder":
                    self._send_json(HTTPStatus.OK, app.open_folder(payload.get("path", "")))
                elif path == "/api/reveal-file":
                    self._send_json(
                        HTTPStatus.OK,
                        app.reveal_file(
                            path=str(payload.get("path") or ""),
                            project=str(payload.get("project") or ""),
                            root=str(payload.get("root") or ""),
                        ),
                    )
                elif path == "/api/scope/inspect":
                    self._send_json(
                        HTTPStatus.OK,
                        app.inspect_scope(payload.get("root", ""), payload.get("subpath", "")),
                    )
                elif path == "/api/scope/save":
                    self._send_json(
                        HTTPStatus.OK,
                        app.save_scope(
                            payload.get("root", ""),
                            unity_scenes=payload.get("unity_scenes", []),
                            excluded_dirs=payload.get("excluded_dirs", []),
                        ),
                    )
                elif path == "/api/open-gemini":
                    self._send_json(HTTPStatus.OK, app.open_gemini())
                elif path == "/api/updates/check":
                    self._send_json(HTTPStatus.OK, app.check_updates())
                elif path == "/api/logs/clear":
                    self._send_json(HTTPStatus.OK, app.clear_logs())
                elif path == "/api/logs/rollback":
                    self._send_json(
                        HTTPStatus.OK,
                        app.rollback_log_file(
                            snapshot_id=str(payload.get("snapshot_id") or ""),
                            project=str(payload.get("project") or ""),
                            path=str(payload.get("path") or ""),
                            action=str(payload.get("action") or "modify"),
                            trash_path=str(payload.get("trash_path") or ""),
                            destination=str(payload.get("destination") or ""),
                            source=str(payload.get("source") or "gemini"),
                        ),
                    )
                elif path == "/api/sound/test":
                    self._send_json(
                        HTTPStatus.OK,
                        app.test_sound(payload.get("style"), payload.get("kind", "ok")),
                    )
                elif path == "/api/tests/run":
                    self._send_json(HTTPStatus.OK, app.start_tests(payload.get("filters")))
                elif path == "/api/tests/stop":
                    self._send_json(HTTPStatus.OK, app.stop_tests())
                elif path == "/api/fastcore/build":
                    self._send_json(
                        HTTPStatus.OK,
                        app.start_fastcore_build(
                            with_tests=bool(payload.get("with_tests", True)),
                            with_csharp_ast=bool(payload.get("with_csharp_ast", False)),
                        ),
                    )
                elif path == "/api/fastcore/stop":
                    self._send_json(HTTPStatus.OK, app.stop_fastcore_build())
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            except ManagerError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            except Exception as error:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error) or type(error).__name__})

    return Handler
