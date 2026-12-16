"""Readable Russian test runner for Project Files MCP (grouped by subsystem with clear OK/FAIL summary)."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Callable, TextIO
import unittest


APP_DIR = Path(__file__).resolve().parent
TESTS_DIR = APP_DIR / "tests"

MODULE_TITLES: dict[str, str] = {
    "test_code_mode": "Code Mode и песочница AST",
    "test_workspace_search": "Workspace, поиск и ripgrep",
    "test_code_nav": "Навигация по коду и синтаксис",
    "test_activity_log": "Логи ИИ и телеметрия",
    "test_sound_notify": "Звуковые уведомления",
    "test_unity_bridge": "Мост Unity MCP",
    "test_unity_index": "Индекс Unity GUID и ссылок",
    "test_project_scopes": "Область работы: сцены Unity и скрытые папки",
    "test_blender_bridge": "Мост Blender MCP",
    "test_visual_workflow": "Снимки и перенос FBX в Unity",
    "test_diagnostics": "Диагностика ПК и секреты",
    "test_manager_service": "Менеджер Windows и настройки",
    "test_launcher_server": "Веб-панель и API лаунчера",
    "test_launcher_updates": "Проверка обновлений лаунчера",
    "test_stdio": "MCP-сервер (stdio)",
    "test_gemini_http": "HTTPS-транспорт и OAuth",
    "test_oauth_state": "Хранилище OAuth (DPAPI)",
    "test_run_tests": "Раннер юнит-тестов",
}

MODULE_ORDER: tuple[str, ...] = tuple(MODULE_TITLES.keys())

# Estimated module runtime weights (seconds) for longest-first parallel scheduling;
# unlisted/custom modules fall back to test count.
MODULE_RUNTIME_WEIGHTS: dict[str, float] = {
    "test_unity_bridge": 25.0,
    "test_stdio": 11.0,
    "test_launcher_server": 8.6,
    "test_code_mode": 4.2,
    "test_diagnostics": 2.1,
    "test_project_scopes": 0.9,
    "test_blender_bridge": 1.0,
    "test_workspace_search": 0.9,
    "test_manager_service": 0.4,
    "test_run_tests": 0.4,
    "test_activity_log": 0.4,
    "test_gemini_http": 0.3,
    "test_code_nav": 0.2,
    "test_sound_notify": 0.1,
    "test_unity_index": 0.1,
    "test_oauth_state": 0.05,
    "test_launcher_updates": 0.02,
}


def _order_parallel_items(
    mod_items: list[tuple[str, str, int]],
    *,
    runtime_weights: dict[str, float] | None = None,
) -> list[tuple[str, str, int]]:
    """Order test modules longest-first so heavy suites start early in parallel runs."""
    weights = MODULE_RUNTIME_WEIGHTS if runtime_weights is None else runtime_weights
    order_index = {item[0]: idx for idx, item in enumerate(mod_items)}
    return sorted(
        mod_items,
        key=lambda item: (
            -float(weights.get(item[0], float(item[2]))),
            -int(item[2]),
            order_index.get(item[0], 0),
        ),
    )


def _enable_windows_ansi() -> bool:
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & 0x0004:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


class _Palette:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\033[{code}m{text}\033[0m"

    def green(self, text: str) -> str:
        return self.wrap("1;32", text)

    def red(self, text: str) -> str:
        return self.wrap("1;31", text)

    def yellow(self, text: str) -> str:
        return self.wrap("1;33", text)

    def cyan(self, text: str) -> str:
        return self.wrap("1;36", text)

    def bold(self, text: str) -> str:
        return self.wrap("1", text)

    def dim(self, text: str) -> str:
        return self.wrap("90", text)


@dataclass
class FailureRecord:
    module: str
    group_title: str
    test_name: str
    test_id: str
    kind: str  # "fail" | "error"
    reason: str
    location: str
    project_frames: list[str]
    full_traceback: str
    captured_out: str = ""
    captured_err: str = ""


@dataclass
class TestOutcome:
    test_name: str
    test_id: str
    status: str  # "ok" | "fail" | "error" | "skip"
    duration_ms: float
    skip_reason: str = ""


@dataclass
class GroupSummary:
    module: str
    title: str
    total: int = 0
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    duration_s: float = 0.0
    outcomes: list[TestOutcome] | None = None

    @property
    def ok(self) -> bool:
        return self.failed == 0 and self.errors == 0


def _module_for_test(test: unittest.TestCase) -> str:
    mod = getattr(test.__class__, "__module__", "")
    if mod and mod != "unittest.loader" and mod != "unittest.suite":
        return mod.split(".")[-1]
    tid = ""
    try:
        tid = test.id()
    except Exception:
        tid = str(test)
    m = re.search(r"\b(test_[a-zA-Z0-9_]+)\b", tid)
    return m.group(1) if m else "other"


def _title_for_module(module: str) -> str:
    return MODULE_TITLES.get(module, module)


def _short_test_name(test: unittest.TestCase) -> str:
    method = getattr(test, "_testMethodName", None)
    if isinstance(method, str) and method and method != "runTest":
        return method
    try:
        tid = test.id()
        return tid.rsplit(".", 1)[-1]
    except Exception:
        return str(test)


MAX_FAILURE_REASON_CHARS = 1200
MAX_FAILURE_TRACEBACK_CHARS = 4000


def _cap_failure_reason(text: str, limit: int = MAX_FAILURE_REASON_CHARS) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 3)] + "..."


def _cap_failure_traceback(text: str, limit: int = MAX_FAILURE_TRACEBACK_CHARS) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    head_len = min(3200, max(200, int(limit * 0.78)))
    tail_len = max(120, limit - head_len - 64)
    omitted = len(s) - head_len - tail_len
    return f"{s[:head_len]}\n... [traceback truncated: +{omitted} chars] ...\n{s[-tail_len:]}"


def _extract_failure_details(
    err: tuple[Any, Any, Any],
    *,
    app_dir: Path = APP_DIR,
) -> tuple[str, str, list[str], str]:
    exc_type, exc_val, exc_tb = err
    full_tb = _cap_failure_traceback("".join(traceback.format_exception(exc_type, exc_val, exc_tb)))
    exc_name = getattr(exc_type, "__name__", str(exc_type))
    val_lines = [ln.strip() for ln in str(exc_val).splitlines() if ln.strip()]
    if val_lines:
        first_msg = val_lines[0]
        if len(val_lines) > 1:
            first_msg = f"{first_msg} (+{len(val_lines) - 1} строк)"
        reason = f"{exc_name}: {first_msg}"
    else:
        reason = exc_name
    if len(reason) > 220:
        reason = reason[:217] + "..."

    app_norm = os.path.normcase(str(app_dir.resolve()))
    frames = traceback.extract_tb(exc_tb)
    project_frames: list[str] = []
    last_location = ""
    for frame in frames:
        fpath = frame.filename
        try:
            resolved = os.path.normcase(str(Path(fpath).resolve()))
        except OSError:
            resolved = os.path.normcase(fpath)
        if resolved.startswith(app_norm):
            try:
                rel = Path(fpath).resolve().relative_to(app_dir.resolve()).as_posix()
            except ValueError:
                rel = Path(fpath).name
            loc = f"{rel}:{frame.lineno}"
            last_location = loc
            code_line = (frame.line or "").strip()
            project_frames.append(f"{loc}  →  {code_line}" if code_line else loc)
    if not last_location and frames:
        last = frames[-1]
        last_location = f"{Path(last.filename).name}:{last.lineno}"
    return reason, last_location, project_frames[-3:], full_tb


def _iter_leaf_tests(suite: unittest.TestSuite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_leaf_tests(item)
        else:
            yield item


def _filter_suite(suite: unittest.TestSuite, patterns: list[str]) -> unittest.TestSuite:
    if not patterns:
        return suite
    low_pats = [p.casefold() for p in patterns if p.strip()]
    if not low_pats:
        return suite
    filtered = unittest.TestSuite()
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            sub = _filter_suite(item, low_pats)
            if sub.countTestCases() > 0:
                filtered.addTest(sub)
        else:
            mod = _module_for_test(item)
            title = _title_for_module(mod)
            hay = f"{mod} {title} {item.id()}".casefold()
            if any(p in hay for p in low_pats):
                filtered.addTest(item)
    return filtered


def _discover_grouped_suites(
    tests_dir: Path,
    patterns: list[str],
    *,
    app_dir: Path = APP_DIR,
    only_module: str | None = None,
) -> list[tuple[str, str, unittest.TestSuite]]:
    if str(app_dir) not in sys.path:
        sys.path.insert(0, str(app_dir))
    loader = unittest.TestLoader()
    discovered = loader.discover(start_dir=str(tests_dir), pattern="test_*.py")
    grouped: dict[str, unittest.TestSuite] = {}
    for top in discovered:
        sub = _filter_suite(top, patterns) if isinstance(top, unittest.TestSuite) else top
        if sub.countTestCases() == 0:
            continue
        leaves = list(_iter_leaf_tests(sub)) if isinstance(sub, unittest.TestSuite) else [sub]
        mod = _module_for_test(leaves[0]) if leaves else "other"
        bucket = grouped.get(mod)
        if bucket is None:
            bucket = unittest.TestSuite()
            grouped[mod] = bucket
        bucket.addTest(sub)

    if only_module:
        grouped = {m: s for m, s in grouped.items() if m == only_module}
    order_map = {name: idx for idx, name in enumerate(MODULE_ORDER)}
    sorted_mods = sorted(grouped.keys(), key=lambda m: (order_map.get(m, 999), m))
    return [(mod, _title_for_module(mod), grouped[mod]) for mod in sorted_mods]


def _run_module_subprocess(
    mod: str,
    title: str,
    planned: int,
    *,
    tests_dir: Path,
    app_dir: Path,
    patterns: list[str],
    full_tb: bool,
    buffer_output: bool,
) -> tuple[GroupSummary, list[FailureRecord], list[tuple[str, TestOutcome]]]:
    """Run a single test module in an isolated Python subprocess and deserialize its JSON report."""
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        "-B",
        str(Path(__file__).resolve()),
        "--json",
        "--tests-dir",
        str(tests_dir),
        "--app-dir",
        str(app_dir),
        "--module",
        mod,
    ]
    if full_tb:
        cmd.append("--full-tb")
    if not buffer_output:
        cmd.append("--no-buffer")
    for pat in patterns:
        cmd.extend(["-k", pat])

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
    except OSError as exc:
        elapsed = time.perf_counter() - t0
        rec = FailureRecord(
            module=mod,
            group_title=title,
            test_name=f"{mod} (subprocess)",
            test_id=mod,
            kind="error",
            reason=f"OSError: {exc}",
            location="",
            project_frames=[],
            full_traceback="",
        )
        summary = GroupSummary(
            module=mod,
            title=title,
            total=max(1, planned),
            passed=0,
            failed=0,
            errors=1,
            skipped=0,
            duration_s=elapsed,
            outcomes=[],
        )
        return summary, [rec], []

    elapsed = time.perf_counter() - t0
    raw_out = (proc.stdout or "").strip()
    try:
        payload = json.loads(raw_out)
    except (ValueError, TypeError):
        err_detail = (proc.stderr or raw_out or f"exit code {proc.returncode}").strip()[:300]
        rec = FailureRecord(
            module=mod,
            group_title=title,
            test_name=f"{mod} (subprocess)",
            test_id=mod,
            kind="error",
            reason=f"Subprocess returned invalid JSON (rc={proc.returncode}): {err_detail}",
            location="",
            project_frames=[],
            full_traceback=(proc.stderr or "")[:4000],
        )
        summary = GroupSummary(
            module=mod,
            title=title,
            total=max(1, planned),
            passed=0,
            failed=0,
            errors=1,
            skipped=0,
            duration_s=elapsed,
            outcomes=[],
        )
        return summary, [rec], []

    groups_data = payload.get("groups") or []
    g_data = groups_data[0] if groups_data else {}
    outcomes: list[TestOutcome] = []
    for oc in g_data.get("outcomes") or []:
        t_name = str(oc.get("test_name") or oc.get("name") or "")
        outcomes.append(
            TestOutcome(
                test_name=t_name,
                test_id=str(oc.get("test_id") or f"{mod}.{t_name}"),
                status=str(oc.get("status") or "ok"),
                duration_ms=float(oc.get("duration_ms") or 0.0),
                skip_reason=str(oc.get("skip_reason") or oc.get("detail") or ""),
            )
        )
    summary = GroupSummary(
        module=mod,
        title=str(g_data.get("title") or title),
        total=int(g_data.get("total") or payload.get("total") or 0),
        passed=int(g_data.get("passed") or payload.get("passed") or 0),
        failed=int(g_data.get("failed") or payload.get("failed") or 0),
        errors=int(g_data.get("errors") or payload.get("errors") or 0),
        skipped=int(g_data.get("skipped") or payload.get("skipped") or 0),
        duration_s=float(g_data.get("duration_s") or payload.get("duration_s") or elapsed),
        outcomes=outcomes,
    )
    failures: list[FailureRecord] = []
    for f_item in payload.get("failures") or []:
        failures.append(
            FailureRecord(
                module=str(f_item.get("module") or mod),
                group_title=str(f_item.get("group_title") or title),
                test_name=str(f_item.get("test_name") or ""),
                test_id=str(f_item.get("test_name") or ""),
                kind=str(f_item.get("kind") or "fail"),
                reason=str(f_item.get("reason") or ""),
                location=str(f_item.get("location") or ""),
                project_frames=list(f_item.get("project_frames") or []),
                full_traceback=str(f_item.get("full_traceback") or ""),
                captured_err=str(f_item.get("captured_err") or ""),
            )
        )
    return summary, failures, [(summary.title, oc) for oc in outcomes]


def _serialize_failure(rec: FailureRecord) -> dict[str, Any]:
    return {
        "module": rec.module,
        "group_title": rec.group_title,
        "test_name": rec.test_name,
        "kind": rec.kind,
        "reason": _cap_failure_reason(rec.reason),
        "location": rec.location,
        "project_frames": list(rec.project_frames),
        "full_traceback": _cap_failure_traceback(rec.full_traceback),
        "captured_err": rec.captured_err,
    }


def _serialize_group(g: GroupSummary) -> dict[str, Any]:
    return {
        "module": g.module,
        "title": g.title,
        "ok": g.ok,
        "total": g.total,
        "passed": g.passed,
        "failed": g.failed,
        "errors": g.errors,
        "skipped": g.skipped,
        "duration_s": round(g.duration_s, 3),
        "outcomes": [
            {
                "test_name": oc.test_name,
                "status": oc.status,
                "duration_ms": round(oc.duration_ms, 1),
                "skip_reason": oc.skip_reason,
            }
            for oc in (g.outcomes or [])
        ],
    }


class _GroupResult(unittest.TestResult):
    def __init__(
        self,
        module: str,
        title: str,
        *,
        buffer_output: bool = True,
        failfast: bool = False,
        stream: TextIO | None = None,
        verbose: bool = False,
        palette: _Palette | None = None,
        app_dir: Path = APP_DIR,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        super().__init__()
        self.module = module
        self.title = title
        self.buffer = buffer_output
        self.failfast = failfast
        self._stream = stream
        self._verbose = verbose
        self._palette = palette or _Palette(False)
        self._app_dir = app_dir
        self._on_event = on_event
        self._test_started = 0.0
        self._current_status = "ok"
        self._current_skip = ""
        self._fail_idx_at_start = 0
        self.outcomes: list[TestOutcome] = []
        self.failure_records: list[FailureRecord] = []
        self.passed_count = 0
        self.failed_count = 0
        self.error_count = 0
        self.skipped_count = 0

    def _get_buffered_io(self) -> tuple[str, str]:
        out = ""
        err = ""
        if self.buffer:
            if getattr(self, "_stdout_buffer", None) is not None:
                out = self._stdout_buffer.getvalue().strip()
            if getattr(self, "_stderr_buffer", None) is not None:
                err = self._stderr_buffer.getvalue().strip()
        return out, err

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self._test_started = time.perf_counter()
        self._current_status = "ok"
        self._current_skip = ""
        self._fail_idx_at_start = len(self.failure_records)
        if self._on_event is not None:
            self._on_event({
                "event": "test_start",
                "module": self.module,
                "title": self.title,
                "test_name": _short_test_name(test),
            })

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self._current_status = "ok"
        self.passed_count += 1

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self._current_status = "skip"
        self._current_skip = str(reason or "").strip()
        self.skipped_count += 1

    def addExpectedFailure(self, test: unittest.TestCase, err: Any) -> None:
        super().addExpectedFailure(test, err)
        self._current_status = "ok"
        self.passed_count += 1

    def _record_problem(self, test: unittest.TestCase, err: Any, kind: str, *, suffix: str = "") -> None:
        reason, loc, frames, full_tb = _extract_failure_details(err, app_dir=self._app_dir)
        out_txt, err_txt = self._get_buffered_io()
        name = _short_test_name(test)
        if suffix:
            name = f"{name} {suffix}"
        try:
            tid = test.id()
        except Exception:
            tid = str(test)
        self.failure_records.append(
            FailureRecord(
                module=self.module,
                group_title=self.title,
                test_name=name,
                test_id=tid,
                kind=kind,
                reason=reason,
                location=loc,
                project_frames=frames,
                full_traceback=full_tb,
                captured_out=out_txt[:600],
                captured_err=err_txt[:600],
            )
        )

    def addFailure(self, test: unittest.TestCase, err: Any) -> None:
        super().addFailure(test, err)
        self._current_status = "fail"
        self.failed_count += 1
        self._record_problem(test, err, "fail")

    def addError(self, test: unittest.TestCase, err: Any) -> None:
        super().addError(test, err)
        self._current_status = "error"
        self.error_count += 1
        self._record_problem(test, err, "error")

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self._current_status = "fail"
        self.failed_count += 1
        self.failure_records.append(
            FailureRecord(
                module=self.module,
                group_title=self.title,
                test_name=_short_test_name(test),
                test_id=test.id(),
                kind="fail",
                reason="UnexpectedSuccess: тест ожидаемо должен был упасть, но прошёл",
                location="",
                project_frames=[],
                full_traceback="",
            )
        )

    def addSubTest(self, test: unittest.TestCase, subtest: unittest.TestCase, err: Any) -> None:
        super().addSubTest(test, subtest, err)
        if err is not None:
            is_fail = issubclass(err[0], test.failureException)
            kind = "fail" if is_fail else "error"
            if self._current_status == "ok":
                self._current_status = kind
                if is_fail:
                    self.failed_count += 1
                else:
                    self.error_count += 1
            sub_desc = getattr(subtest, "_subDescription", lambda: "")()
            self._record_problem(test, err, kind, suffix=sub_desc)

    def stopTest(self, test: unittest.TestCase) -> None:
        dur_ms = (time.perf_counter() - self._test_started) * 1000.0
        outcome = TestOutcome(
            test_name=_short_test_name(test),
            test_id=test.id(),
            status=self._current_status,
            duration_ms=dur_ms,
            skip_reason=self._current_skip,
        )
        self.outcomes.append(outcome)
        if self._verbose and self._stream is not None:
            p = self._palette
            if outcome.status == "ok":
                mark = p.green("✓")
            elif outcome.status == "skip":
                mark = p.yellow("–")
            else:
                mark = p.red("✗")
            dur_str = p.dim(f"{dur_ms:6.0f} ms")
            extra = p.dim(f"  (пропущен: {outcome.skip_reason})") if outcome.skip_reason else ""
            self._stream.write(f"    {mark} {outcome.test_name:<62} {dur_str}{extra}\n")
            self._stream.flush()
        new_failures = self.failure_records[self._fail_idx_at_start:]
        super().stopTest(test)
        if self._on_event is not None:
            ev: dict[str, Any] = {
                "event": "test_done",
                "module": self.module,
                "title": self.title,
                "test_name": outcome.test_name,
                "status": outcome.status,
                "duration_ms": round(outcome.duration_ms, 1),
                "skip_reason": outcome.skip_reason,
            }
            if new_failures:
                ev["failures"] = [_serialize_failure(rec) for rec in new_failures]
            self._on_event(ev)


def _format_duration(seconds: float) -> str:
    if seconds < 1.0:
        return f"{seconds * 1000:.0f} мс"
    return f"{seconds:.2f} с"


def _plural_tests(n: int) -> str:
    mod10 = n % 10
    mod100 = n % 100
    if mod10 == 1 and mod100 != 11:
        return "тест"
    if 2 <= mod10 <= 4 and not (12 <= mod100 <= 14):
        return "теста"
    return "тестов"


def run_suite(
    *,
    tests_dir: Path | None = None,
    patterns: list[str] | None = None,
    verbose: bool = False,
    failfast: bool = False,
    full_tb: bool = False,
    use_color: bool = True,
    show_slow: bool = False,
    buffer_output: bool = True,
    play_sound_on_finish: bool = False,
    parallel: int = 1,
    only_module: str | None = None,
    stream: TextIO | None = None,
    app_dir: Path | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[int, dict[str, Any]]:
    resolved_tests_dir = TESTS_DIR if tests_dir is None else tests_dir
    resolved_app_dir = APP_DIR if app_dir is None else app_dir
    out = stream if stream is not None else sys.stdout
    pal = _Palette(use_color)
    patterns = list(patterns or [])
    workers = max(1, int(parallel or 1))

    groups = _discover_grouped_suites(
        resolved_tests_dir, patterns, app_dir=resolved_app_dir, only_module=only_module
    )
    total_planned = sum(s.countTestCases() for _, _, s in groups)
    if on_event is not None:
        on_event({
            "event": "plan",
            "total": total_planned,
            "groups": [
                {"module": mod, "title": title, "planned": suite.countTestCases()}
                for mod, title, suite in groups
            ],
        })

    if total_planned == 0:
        out.write(pal.yellow("Не найдено ни одного теста по заданному фильтру.\n"))
        out.flush()
        return 2, {
            "exit_code": 2,
            "ok": False,
            "total": 0,
            "passed": 0,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
            "duration_s": 0.0,
            "groups": [],
            "failures": [],
        }

    use_parallel = workers > 1 and len(groups) > 1 and not failfast and not verbose and only_module is None
    filter_note = f" · фильтр: {', '.join(patterns)}" if patterns else ""
    par_note = f" · параллельно ×{min(workers, len(groups))}" if use_parallel else ""
    out.write(
        pal.bold(
            f"Project Files MCP — проверка ({len(groups)} модулей, {total_planned} {_plural_tests(total_planned)}{filter_note}{par_note})\n"
        )
    )
    out.write(pal.dim("─" * 74) + "\n")
    out.flush()

    started_all = time.perf_counter()
    summaries: list[GroupSummary] = []
    all_failures: list[FailureRecord] = []
    all_outcomes: list[tuple[str, TestOutcome]] = []
    interrupted = False

    def _print_group_line(summary: GroupSummary) -> None:
        problems = summary.failed + summary.errors
        if problems == 0:
            badge = pal.green("[  ОК  ]")
            counts_plain = f"{summary.passed}/{summary.total}"
            if summary.skipped:
                counts_plain += f" (проп. {summary.skipped})"
            counts_col = f"{counts_plain:<22}"
            counts_verbose = counts_plain
        else:
            badge = pal.red("[ СБОЙ ]")
            counts_plain = f"{summary.passed}/{summary.total} · упало {problems}"
            counts_col = pal.red(f"{counts_plain:<22}")
            counts_verbose = pal.red(counts_plain)
        dur_txt = pal.dim(f"{_format_duration(summary.duration_s):>8}")
        if not verbose:
            out.write(f"  {badge}  {summary.title:<36} {counts_col} {dur_txt}\n")
        else:
            out.write(f"  {badge}  Итого по модулю: {counts_verbose} ({_format_duration(summary.duration_s)})\n")
        out.flush()

    if use_parallel:
        ev_lock = threading.Lock()
        results_by_mod: dict[str, tuple[GroupSummary, list[FailureRecord], list[tuple[str, TestOutcome]]]] = {}

        def _worker(mod_item: tuple[str, str, int]) -> tuple[str, GroupSummary, list[FailureRecord], list[tuple[str, TestOutcome]]]:
            m_name, m_title, m_planned = mod_item
            summary, fails, outcomes = _run_module_subprocess(
                m_name,
                m_title,
                m_planned,
                tests_dir=resolved_tests_dir,
                app_dir=resolved_app_dir,
                patterns=patterns,
                full_tb=full_tb,
                buffer_output=buffer_output,
            )
            if on_event is not None:
                ev_payload: dict[str, Any] = {"event": "group_done", "group": _serialize_group(summary)}
                if fails:
                    ev_payload["failures"] = [_serialize_failure(rec) for rec in fails]
                with ev_lock:
                    on_event(ev_payload)
            return m_name, summary, fails, outcomes

        mod_items = _order_parallel_items(
            [(mod, title, suite.countTestCases()) for mod, title, suite in groups]
        )
        try:
            with ThreadPoolExecutor(max_workers=min(workers, len(mod_items))) as pool:
                futs = []
                for item in mod_items:
                    if on_event is not None:
                        with ev_lock:
                            on_event({"event": "group_start", "module": item[0], "title": item[1], "planned": item[2]})
                    futs.append(pool.submit(_worker, item))
                for fut in as_completed(futs):
                    m_name, summary, fails, outcomes = fut.result()
                    results_by_mod[m_name] = (summary, fails, outcomes)
                    _print_group_line(summary)
        except KeyboardInterrupt:
            interrupted = True

        for mod, _title, _suite in groups:
            packed = results_by_mod.get(mod)
            if packed is not None:
                summary, fails, outcomes = packed
                summaries.append(summary)
                all_failures.extend(fails)
                all_outcomes.extend(outcomes)

    for mod, title, suite in ([] if use_parallel else groups):
        if on_event is not None:
            on_event({
                "event": "group_start",
                "module": mod,
                "title": title,
                "planned": suite.countTestCases(),
            })
        if verbose:
            out.write(f"\n  {pal.cyan('▸')} {pal.bold(title)} {pal.dim(f'({mod})')}\n")
            out.flush()
        res = _GroupResult(
            mod,
            title,
            buffer_output=buffer_output,
            failfast=failfast,
            stream=out,
            verbose=verbose,
            palette=pal,
            app_dir=resolved_app_dir,
            on_event=on_event,
        )
        t0 = time.perf_counter()
        try:
            suite.run(res)
        except KeyboardInterrupt:
            interrupted = True
            elapsed = time.perf_counter() - t0
            summaries.append(
                GroupSummary(
                    module=mod,
                    title=title,
                    total=res.testsRun,
                    passed=res.passed_count,
                    failed=res.failed_count,
                    errors=res.error_count,
                    skipped=res.skipped_count,
                    duration_s=elapsed,
                    outcomes=res.outcomes,
                )
            )
            all_failures.extend(res.failure_records)
            break
        elapsed = time.perf_counter() - t0
        effective_total = max(
            res.testsRun,
            res.passed_count + res.failed_count + res.error_count + res.skipped_count,
        )
        summary = GroupSummary(
            module=mod,
            title=title,
            total=effective_total,
            passed=res.passed_count,
            failed=res.failed_count,
            errors=res.error_count,
            skipped=res.skipped_count,
            duration_s=elapsed,
            outcomes=res.outcomes,
        )
        summaries.append(summary)
        all_failures.extend(res.failure_records)
        for oc in res.outcomes:
            all_outcomes.append((title, oc))
        if on_event is not None:
            on_event({"event": "group_done", "group": _serialize_group(summary)})

        problems = summary.failed + summary.errors
        if problems == 0:
            badge = pal.green("[  ОК  ]")
            counts_plain = f"{summary.passed}/{summary.total}"
            if summary.skipped:
                counts_plain += f" (проп. {summary.skipped})"
            counts_col = f"{counts_plain:<22}"
            counts_verbose = counts_plain
        else:
            badge = pal.red("[ СБОЙ ]")
            counts_plain = f"{summary.passed}/{summary.total} · упало {problems}"
            counts_col = pal.red(f"{counts_plain:<22}")
            counts_verbose = pal.red(counts_plain)
        dur_txt = pal.dim(f"{_format_duration(elapsed):>8}")
        if not verbose:
            out.write(f"  {badge}  {title:<36} {counts_col} {dur_txt}\n")
        else:
            out.write(f"  {badge}  Итого по модулю: {counts_verbose} ({_format_duration(elapsed)})\n")
        out.flush()
        if failfast and problems > 0:
            break

    total_elapsed = time.perf_counter() - started_all
    total_run = sum(g.total for g in summaries)
    total_passed = sum(g.passed for g in summaries)
    total_failed = sum(g.failed for g in summaries)
    total_errors = sum(g.errors for g in summaries)
    total_skipped = sum(g.skipped for g in summaries)
    total_problems = total_failed + total_errors

    if all_failures:
        out.write("\n" + pal.red(f"ЧТО СЛОМАЛОСЬ ({len(all_failures)}):") + "\n")
        out.write(pal.dim("─" * 74) + "\n")
        for idx, rec in enumerate(all_failures, 1):
            kind_lbl = "ОШИБКА" if rec.kind == "error" else "СБОЙ"
            out.write(
                f"  {pal.red(f'{idx}. [{kind_lbl}]')} {pal.bold(rec.group_title)} → {pal.cyan(rec.test_name)}\n"
            )
            if rec.location:
                out.write(f"     Файл:    {rec.location}\n")
            out.write(f"     Причина: {pal.red(rec.reason)}\n")
            if rec.project_frames and not full_tb:
                out.write("     Где в коде:\n")
                for frame in rec.project_frames:
                    out.write(f"       {pal.dim(frame)}\n")
            if full_tb and rec.full_traceback:
                out.write(pal.dim("     Полный стек:\n"))
                for ln in rec.full_traceback.rstrip().splitlines():
                    out.write(f"       {ln}\n")
            if rec.captured_err:
                out.write(pal.dim(f"     stderr:  {rec.captured_err.splitlines()[0][:140]}\n"))
            out.write("\n")

    if show_slow and all_outcomes:
        slowest = sorted(all_outcomes, key=lambda pair: -pair[1].duration_ms)[:5]
        out.write("\n" + pal.bold("Самые долгие тесты:") + "\n")
        for g_title, oc in slowest:
            out.write(f"  {pal.dim(f'{oc.duration_ms:7.0f} ms')}  {oc.test_name} {pal.dim(f'({g_title})')}\n")

    out.write("\n" + pal.dim("=" * 74) + "\n")
    if interrupted:
        out.write(
            pal.yellow(
                f"  [СТОП]  ПРЕРВАНО ПОЛЬЗОВАТЕЛЕМ — выполнено {total_run} из {total_planned} за {_format_duration(total_elapsed)}\n"
            )
        )
        exit_code = 130
    elif total_problems == 0:
        skip_note = f", пропущено {total_skipped}" if total_skipped else ""
        out.write(
            pal.green(
                f"  [  ОК  ]  ВСЁ В ПОРЯДКЕ — пройдено {total_passed} из {total_run} {_plural_tests(total_run)}{skip_note} за {_format_duration(total_elapsed)}\n"
            )
        )
        exit_code = 0
    else:
        failed_mods = list(dict.fromkeys(rec.module.removeprefix("test_") for rec in all_failures))
        out.write(
            pal.red(
                f"  [ СБОЙ ]  ЕСТЬ ПРОБЛЕМЫ — упало {total_problems} из {total_run} {_plural_tests(total_run)} (пройдено {total_passed}) за {_format_duration(total_elapsed)}\n"
            )
        )
        if failed_mods:
            out.write(
                pal.dim(f"            Повторить проблемные: .\\Run-Tests.ps1 {' '.join(failed_mods[:3])} -v\n")
            )
        exit_code = 1
    out.write(pal.dim("=" * 74) + "\n")
    out.flush()

    if play_sound_on_finish and not interrupted:
        try:
            from sound_notify import play_sound

            play_sound("ok" if exit_code == 0 else "error", "chime", async_play=False)
        except Exception:
            pass

    stats = {
        "exit_code": exit_code,
        "total": total_run,
        "passed": total_passed,
        "failed": total_failed,
        "errors": total_errors,
        "skipped": total_skipped,
        "duration_s": round(total_elapsed, 3),
        "ok": exit_code == 0,
        "groups": [_serialize_group(g) for g in summaries],
        "failures": [_serialize_failure(rec) for rec in all_failures],
    }
    return exit_code, stats


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(
        description="Понятный запуск юнит-тестов Project Files MCP с группировкой и итогом ОК/СБОЙ.",
    )
    parser.add_argument(
        "filters",
        nargs="*",
        help="Фильтр по названию модуля, раздела или теста (например: sound unity code_mode).",
    )
    parser.add_argument("-k", "--filter", dest="extra_filters", action="append", default=[],
                        help="Дополнительный фильтр по подстроке имени теста.")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Показать каждый отдельный тест внутри разделов и его время.")
    parser.add_argument("-x", "--failfast", action="store_true",
                        help="Остановиться сразу после первого упавшего теста.")
    parser.add_argument("--full-tb", action="store_true",
                        help="Печатать полный Python traceback для упавших тестов.")
    parser.add_argument("--slow", action="store_true",
                        help="Показать топ-5 самых долгих тестов в конце.")
    parser.add_argument("--no-buffer", action="store_true",
                        help="Не скрывать stdout/stderr проходящих тестов.")
    parser.add_argument("--no-color", action="store_true",
                        help="Отключить цветной вывод ANSI.")
    parser.add_argument("--sound", action="store_true",
                        help="Воспроизвести звуковой сигнал по завершении прогона.")
    parser.add_argument("-j", "--parallel", nargs="?", const=4, default=1, type=int, metavar="N",
                        help="Запускать тестовые модули параллельно в N процессах (по умолчанию 4 при --parallel).")
    parser.add_argument("--tests-dir", dest="tests_dir", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--app-dir", dest="app_dir", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--module", dest="only_module", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--json", dest="json_output", action="store_true",
                        help="Вывести структурированный JSON-отчёт в stdout (для лаунчера и автоматизации).")
    parser.add_argument("--json-stream", dest="json_stream", action="store_true",
                        help="Потоково выводить JSONL-события прогресса (plan/test_start/test_done/group_done/finish).")
    args = parser.parse_args(argv)

    all_filters = [*args.filters, *args.extra_filters]
    eff_tests_dir = Path(args.tests_dir) if args.tests_dir else None
    eff_app_dir = Path(args.app_dir) if args.app_dir else None
    eff_parallel = max(1, int(args.parallel or 1))
    if args.json_stream:
        real_stdout = sys.stdout

        def emit_jsonl(event: dict[str, Any]) -> None:
            real_stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
            real_stdout.flush()

        report_buf = io.StringIO()
        code, stats = run_suite(
            tests_dir=eff_tests_dir,
            patterns=all_filters,
            verbose=False,
            failfast=args.failfast,
            full_tb=args.full_tb,
            use_color=False,
            show_slow=args.slow,
            buffer_output=True,
            play_sound_on_finish=args.sound,
            parallel=eff_parallel,
            only_module=args.only_module,
            stream=report_buf,
            app_dir=eff_app_dir,
            on_event=emit_jsonl,
        )
        stats["report_text"] = report_buf.getvalue()
        emit_jsonl({"event": "finish", "result": stats})
        return code

    if args.json_output:
        report_buf = io.StringIO()
        code, stats = run_suite(
            tests_dir=eff_tests_dir,
            patterns=all_filters,
            verbose=False,
            failfast=args.failfast,
            full_tb=args.full_tb,
            use_color=False,
            show_slow=args.slow,
            buffer_output=True,
            play_sound_on_finish=args.sound,
            parallel=eff_parallel,
            only_module=args.only_module,
            stream=report_buf,
            app_dir=eff_app_dir,
        )
        stats["report_text"] = report_buf.getvalue()
        sys.stdout.write(json.dumps(stats, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return code

    use_color = (not args.no_color) and sys.stdout.isatty() and _enable_windows_ansi()
    code, _ = run_suite(
        tests_dir=eff_tests_dir,
        patterns=all_filters,
        verbose=args.verbose,
        failfast=args.failfast,
        full_tb=args.full_tb,
        use_color=use_color,
        show_slow=args.slow,
        buffer_output=not args.no_buffer,
        play_sound_on_finish=args.sound,
        parallel=eff_parallel,
        only_module=args.only_module,
        app_dir=eff_app_dir,
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
