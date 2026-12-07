"""Local loopback HTTP API for the Project Files MCP Fluent desktop launcher."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from launcher_updates import ReleaseChecker
from sound_notify import (
    normalize_kind,
    normalize_sound_style,
    play_sound,
)
from manager_service import (
    APP_DIR,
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
        run_tests_callback: Callable[[list[str]], dict[str, Any]] | None = None,
        release_checker: ReleaseChecker | None = None,
        release_check_requested: Callable[[], bool] | None = None,
        html_path: Path = UI_HTML_PATH,
    ):
        self.manager = manager
        self.browse_callback = browse_callback
        self.open_local_callback = open_local_callback or self._default_open_local
        self.run_tests_callback = run_tests_callback
        self.release_checker = release_checker
        self.release_check_requested = release_check_requested
        self.html_path = Path(html_path)
        self.token = secrets.token_urlsafe(24)
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self.theme = self.manager.load_ui_prefs().get("theme", "light")
        self.draft = Settings((), "")
        self.history: tuple[str, ...] = ()
        self.presets: tuple[Preset, ...] = ()
        self.warning = ""
        self._last_seen = time.monotonic()
        self._client_connected = False
        self._closing_since: float | None = None
        self._browse_active = False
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
        self.initialize()
        if self.release_checker is not None:
            self.release_checker.check()

    @staticmethod
    def _default_open_local(path: str) -> None:
        os.startfile(path)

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
            return self._browse_active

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
            if self._browse_active or self._active_operations > 0:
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
        if active is not None and not self.draft.url:
            self.draft = replace(self.draft, url=active.url)
        diff = diff_settings(active, self.draft)
        missing_draft = [path for path in self.draft.roots if not Path(path).is_dir()]
        return {
            "port": self.manager.port,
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
                "pairing_code": status.pairing_code or "",
            },
            "applied": _serialize_settings(active) if active is not None else None,
            "draft": _serialize_settings(self.draft),
            "missing_draft": missing_draft,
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
                "notify_changed": diff.notify_changed,
                "url_changed": diff.url_changed,
            },
            "history": _serialize_history(self.history),
            "history_limit": 30,
            "presets": _serialize_presets(self.presets),
            "default_unity_url": DEFAULT_UNITY_MCP_URL,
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
        with self._track_operation():
            with self._lock:
                self.warning = ""
                target = self._settings_from_payload(payload) if payload else self.draft
                listener = self.manager.listener()
                applied = self.manager.apply(target, listener)
                self.draft = applied
                self.history = self.manager.load_history()
                return self._build_state_locked()

    def stop_server(self) -> dict[str, Any]:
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
            self._browse_active = True
        try:
            selected = callback(initial)
        finally:
            with self._lifecycle_lock:
                self._browse_active = False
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
            known = {path_key(item) for item in (*self.draft.roots, *self.history)}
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

    def open_gemini(self) -> dict[str, Any]:
        with self._lock:
            self.touch()
            callback = self.open_local_callback
        try:
            callback("https://gemini.google.com/customize/connectors")
        except OSError as error:
            raise ManagerError(f"Не удалось открыть страницу Connectors в Gemini: {error}") from None
        return {"ok": True}

    def get_logs(self, *, after_id: int = 0, limit: int = 200) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                return self.manager.read_activity_logs(after_id=after_id, limit=limit)

    def get_telemetry_stats(
        self,
        *,
        last_n: int = 500,
        since_hours: float | None = None,
        session_id: str = "",
        project: str = "",
    ) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                return self.manager.read_telemetry_stats(
                    last_n=last_n,
                    since_hours=since_hours,
                    session_id=session_id,
                    project=project,
                )

    def clear_logs(self) -> dict[str, Any]:
        with self._track_operation():
            with self._lock:
                self.manager.clear_activity_logs()
                return {"ok": True, "entries": [], "last_id": 0, "total": 0, "reset": True}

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

    def shutdown(self) -> None:
        with self._test_lock:
            proc = self._test_proc
            self._test_proc = None
            if self._test_state["running"]:
                self._test_state["cancelled"] = True
                self._test_state["running"] = False
        self._terminate_test_process(proc)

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

        def _check_origin_and_host(self) -> bool:
            expected_host = self._expected_host()
            host_header = (self.headers.get("Host") or "").strip().lower()
            if host_header != expected_host.lower():
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden host."})
                return False
            origin = (self.headers.get("Origin") or "").strip().lower()
            if origin and origin != f"http://{expected_host.lower()}":
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden origin."})
                return False
            return True

        def _check_token(self, query: dict[str, list[str]]) -> bool:
            supplied = (self.headers.get("X-Panel-Token") or "").strip()
            if not supplied:
                supplied = (query.get("token") or [""])[0].strip()
            if not supplied or not secrets.compare_digest(supplied, app.token):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid session token."})
                return False
            return True

        def _read_json(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0").strip()
            if not length_raw:
                return {}
            try:
                length = int(length_raw)
            except ValueError:
                raise ManagerError("Некорректный размер запроса.") from None
            if length < 0 or length > MAX_BODY_BYTES:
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

        def _send_bytes(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(int(status))
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8")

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
            if path == "/api/logs":
                if not self._check_token(query):
                    return
                try:
                    after_raw = (query.get("after") or ["0"])[0]
                    limit_raw = (query.get("limit") or ["200"])[0]
                    after_id = max(0, int(after_raw))
                    limit = max(1, min(400, int(limit_raw)))
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid log query parameters."})
                    return
                try:
                    self._send_json(HTTPStatus.OK, app.get_logs(after_id=after_id, limit=limit))
                except Exception as error:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            if path == "/api/tests/status":
                if not self._check_token(query):
                    return
                try:
                    self._send_json(HTTPStatus.OK, app.get_tests_status())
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
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid telemetry stats query parameters."})
                    return
                try:
                    stats = app.get_telemetry_stats(
                        last_n=last_n,
                        since_hours=since_hours,
                        session_id=session_id,
                        project=project,
                    )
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
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return
                if path == "/api/ping":
                    app.touch()
                    self._send_json(HTTPStatus.OK, {"ok": True})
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
                elif path == "/api/open-gemini":
                    self._send_json(HTTPStatus.OK, app.open_gemini())
                elif path == "/api/updates/check":
                    self._send_json(HTTPStatus.OK, app.check_updates())
                elif path == "/api/logs/clear":
                    self._send_json(HTTPStatus.OK, app.clear_logs())
                elif path == "/api/sound/test":
                    self._send_json(
                        HTTPStatus.OK,
                        app.test_sound(payload.get("style"), payload.get("kind", "ok")),
                    )
                elif path == "/api/tests/run":
                    self._send_json(HTTPStatus.OK, app.start_tests(payload.get("filters")))
                elif path == "/api/tests/stop":
                    self._send_json(HTTPStatus.OK, app.stop_tests())
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            except ManagerError as error:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            except Exception as error:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error) or type(error).__name__})

    return Handler
