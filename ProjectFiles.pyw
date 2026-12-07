"""Desktop launcher for Project Files MCP (renders the Fluent HTML UI in a native app window)."""

from __future__ import annotations

import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import threading
import time
import tkinter as tk
import traceback
from tkinter import filedialog, messagebox
import webbrowser

import win32api
import win32event
import win32gui
import winerror

from launcher_server import LauncherApp, LauncherHTTPServer
from launcher_updates import ReleaseChecker
from manager_service import Manager, PROFILE_DIR


WINDOW_TITLE = "Project Files MCP"
RELEASE_CHECK_EVENT = r"Local\GeminiProjectFilesCheckUpdates"
APP_PROFILE_DIR = PROFILE_DIR / "app-window"
LAUNCHER_LOG_PATH = PROFILE_DIR / "launcher.log"


def _log_launcher_error(context: str, error: BaseException) -> None:
    try:
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        details = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        with LAUNCHER_LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] {context}\n{details}\n")
    except OSError:
        pass


def _find_chromium_app_browser() -> str | None:
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    for name in ("msedge.exe", "chrome.exe"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _find_launcher_windows(*, chromium_only: bool = False) -> list[int]:
    found: list[int] = []

    def enum_cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd)
        if WINDOW_TITLE not in title:
            return
        if chromium_only:
            try:
                cls_name = win32gui.GetClassName(hwnd)
            except Exception:
                return
            if not cls_name.startswith("Chrome_WidgetWin_"):
                return
        found.append(hwnd)

    try:
        win32gui.EnumWindows(enum_cb, None)
    except Exception:
        pass
    return found


def _has_chromium_launcher_window() -> bool:
    return bool(_find_launcher_windows(chromium_only=True))


def _focus_existing_window() -> bool:
    try:
        found = _find_launcher_windows()
        if found:
            hwnd = found[0]
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, 9)  # SW_RESTORE
            win32gui.SetForegroundWindow(hwnd)
            recheck = win32event.CreateEvent(None, False, False, RELEASE_CHECK_EVENT)
            try:
                win32event.SetEvent(recheck)
            finally:
                recheck.Close()
            return True
    except Exception:
        pass
    return False


def _ask_directory_on_main_thread(initial_dir: str | None) -> str | None:
    root = tk.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        options: dict[str, object] = {
            "parent": root,
            "title": "Добавить рабочую папку для Gemini",
            "mustexist": True,
        }
        if initial_dir and Path(initial_dir).is_dir():
            options["initialdir"] = initial_dir
        selected = filedialog.askdirectory(**options)
        return selected or None
    finally:
        root.destroy()


def _run_with_pywebview(server: LauncherHTTPServer) -> bool:
    try:
        import webview  # type: ignore
    except ImportError:
        return False

    window = webview.create_window(
        WINDOW_TITLE,
        server.url,
        width=1080,
        height=790,
        min_size=(840, 620),
    )

    def browse_via_webview(initial_dir: str | None) -> str | None:
        result = window.create_file_dialog(
            webview.FOLDER_DIALOG,
            directory=initial_dir or "",
        )
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else str(result)

    server.app.browse_callback = browse_via_webview
    webview.start()
    return True


def _run_with_chromium_app(server: LauncherHTTPServer, app: LauncherApp) -> None:
    browse_requests: Queue[tuple[str | None, threading.Event, list[str | None]]] = Queue()

    def request_browse(initial_dir: str | None) -> str | None:
        done = threading.Event()
        box: list[str | None] = [None]
        browse_requests.put((initial_dir, done, box))
        done.wait()
        return box[0]

    app.browse_callback = request_browse

    browser = _find_chromium_app_browser()
    proc = None
    if browser:
        APP_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        args = [
            browser,
            f"--app={server.url}",
            f"--user-data-dir={APP_PROFILE_DIR}",
            "--window-size=1080,800",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-mode",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
        ]
        proc = subprocess.Popen(args, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        webbrowser.open(server.url)

    started_at = time.monotonic()
    last_window_check = 0.0
    window_visible = False
    try:
        while True:
            try:
                initial_dir, done, box = browse_requests.get(timeout=0.08)
                try:
                    box[0] = _ask_directory_on_main_thread(initial_dir)
                finally:
                    done.set()
            except Empty:
                pass

            now = time.monotonic()
            proc_alive = proc is not None and proc.poll() is None
            if proc is not None:
                if proc_alive:
                    window_visible = True
                elif (now - last_window_check) >= 0.5:
                    window_visible = _has_chromium_launcher_window()
                    last_window_check = now

                if proc_alive or window_visible:
                    # While the Chromium app process or handed-off window is alive,
                    # never terminate on idle_timeout (safe across minimize/occlusion/sleep).
                    if app.should_exit(close_grace=2.5, idle_timeout=None):
                        break
                else:
                    if app.should_exit(close_grace=1.5, idle_timeout=5.0):
                        break
                    if not app.client_connected and (now - started_at) >= 15.0:
                        break
            else:
                # Fallback default browser tab: tolerate Chromium's 60s background timer throttling.
                if app.should_exit(close_grace=2.5, idle_timeout=180.0):
                    break
                if not app.client_connected and (now - started_at) >= 45.0:
                    break
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass


def main() -> None:
    lock = win32event.CreateMutex(None, False, r"Local\GeminiProjectFilesManager")
    already_open = win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS
    # A launcher that just closed may still be releasing its mutex.
    deadline = time.monotonic() + 3.5
    while already_open:
        if _focus_existing_window():
            lock.Close()
            return
        if time.monotonic() >= deadline:
            try:
                root = tk.Tk()
                try:
                    root.withdraw()
                    messagebox.showinfo(
                        WINDOW_TITLE,
                        "Панель уже открыта. Найди её на панели задач.",
                        parent=root,
                    )
                finally:
                    root.destroy()
            finally:
                lock.Close()
            return
        lock.Close()
        time.sleep(0.2)
        lock = win32event.CreateMutex(None, False, r"Local\GeminiProjectFilesManager")
        already_open = win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS

    manager = Manager()
    recheck = win32event.CreateEvent(None, False, False, RELEASE_CHECK_EVENT)
    app = LauncherApp(
        manager,
        release_checker=ReleaseChecker(),
        release_check_requested=lambda: win32event.WaitForSingleObject(recheck, 0) == win32event.WAIT_OBJECT_0,
    )
    server = LauncherHTTPServer(app, host="127.0.0.1", port=0)
    http_thread = threading.Thread(target=server.serve_forever, daemon=True)
    http_thread.start()
    try:
        if not _run_with_pywebview(server):
            _run_with_chromium_app(server, app)
    finally:
        app.shutdown()
        server.shutdown()
        server.server_close()
        http_thread.join(timeout=2)
        recheck.Close()
        lock.Close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        _log_launcher_error("Unhandled error in ProjectFiles.pyw", exc)
        raise
