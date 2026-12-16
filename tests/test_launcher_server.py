import base64
import json
import os
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

if os.name == "nt":
    from activity_log import ActivityLogger
    from launcher_server import LauncherApp, LauncherHTTPServer, TOKEN_PLACEHOLDER
    from manager_service import DEFAULT_UNITY_MCP_URL, Listener, Manager, Preset, Settings, Status


@unittest.skipUnless(os.name == "nt", "Windows launcher server requires Manager")
class LauncherServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="launcher-server-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.profile = self.base / "profile"
        self.proj_a = self.base / "ProjectA"
        self.proj_b = self.base / "ProjectB"
        self.proj_a.mkdir()
        self.proj_b.mkdir()

        self.manager = Manager(profile=self.profile)
        self.active_listener: Listener | None = None
        self.opened: list[str] = []
        self.revealed: list[str] = []
        self.browse_result: str | None = str(self.proj_b)

        def fake_listener():
            return self.active_listener

        def fake_status(settings):
            active = self.active_listener.settings if self.active_listener else None
            return Status(
                listener=self.active_listener,
                ready=active is not None,
                funnel=True,
                paired=False,
                pairing_code="TEST-CODE-123" if active is not None else "",
            )

        def fake_apply(settings, previous):
            checked = self.manager.validated(settings)
            self.active_listener = Listener(9999, 1, "20261201", checked, self.manager.auth_file(checked.url))
            self.manager.save(checked)
            self.manager.record_history(checked.roots)
            return checked

        def fake_stop(expected):
            self.active_listener = None

        self.patchers = [
            patch.object(self.manager, "discover_url", return_value="https://pc.example/mcp"),
            patch.object(self.manager, "listener", side_effect=fake_listener),
            patch.object(self.manager, "status", side_effect=fake_status),
            patch.object(self.manager, "apply", side_effect=fake_apply),
            patch.object(self.manager, "stop", side_effect=fake_stop),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        self.app = LauncherApp(
            self.manager,
            browse_callback=lambda _initial: self.browse_result,
            open_local_callback=lambda path: self.opened.append(path),
            reveal_file_callback=lambda path: self.revealed.append(path),
        )
        self.server = LauncherHTTPServer(self.app, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_http)

    def _stop_http(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _request(self, path: str, *, method: str = "GET", body=None, token: str | None = None, headers=None):
        url = self.server.url.rstrip("/") + path
        req_headers = dict(headers or {})
        if token is not None:
            req_headers["X-Panel-Token"] = token
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=req_headers, method=method)
        try:
            with urlopen(req, timeout=3) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                parsed = json.loads(raw.decode("utf-8")) if "application/json" in ctype else raw.decode("utf-8")
                return resp.status, parsed
        except HTTPError as err:
            raw = err.read()
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
            return err.code, parsed

    def test_html_injects_token_and_api_rejects_missing_token_or_foreign_origin(self):
        status, html = self._request("/")
        self.assertEqual(status, 200)
        self.assertIn(self.app.token, html)
        self.assertNotIn(TOKEN_PLACEHOLDER, html)
        self.assertIn('id="codeModeToggle"', html)
        self.assertIn('id="diagnosticModeToggle"', html)

        status, body = self._request("/api/state")
        self.assertEqual(status, 401)
        self.assertIn("error", body)

        status, body = self._request(
            "/api/state",
            token=self.app.token,
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)
        self.assertIn("error", body)

    def test_full_workflow_draft_apply_diff_presets_browse_history_theme_and_stop(self):
        token = self.app.token

        # Initial state
        code, state = self._request("/api/state", token=token)
        self.assertEqual(code, 200)
        self.assertFalse(state["server"]["running"])
        self.assertEqual(state["draft"]["url"], "https://pc.example/mcp")
        self.assertFalse(state["draft"]["code_mode"])
        self.assertFalse(state["draft"]["diagnostic_mode"])
        self.assertEqual(state["theme"], "light")

        # Add folder manually & start server
        code, res = self._request("/api/folders/add", method="POST", body={"path": str(self.proj_a)}, token=token)
        self.assertEqual(code, 200)
        self.assertEqual(res["path"], str(self.proj_a.resolve()))
        self.assertEqual(res["state"]["draft"]["roots"], [str(self.proj_a.resolve())])

        code, state = self._request("/api/apply", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertTrue(state["server"]["running"])
        self.assertEqual(state["server"]["pairing_code"], "TEST-CODE-123")
        self.assertFalse(state["diff"]["is_dirty"])

        # Browse adds second folder -> triggers live diff against running server
        code, res = self._request("/api/browse", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertFalse(res["cancelled"])
        self.assertTrue(res["state"]["diff"]["is_dirty"])
        self.assertEqual(res["state"]["diff"]["added"], [str(self.proj_b.resolve())])

        # Toggle read_only, code_mode, diagnostic_mode & Unity MCP -> diff count grows to 5
        code, state = self._request(
            "/api/draft",
            method="POST",
            body={
                "roots": res["state"]["draft"]["roots"],
                "read_only": True,
                "code_mode": True,
                "diagnostic_mode": True,
                "unity_enabled": True,
                "unity_url": DEFAULT_UNITY_MCP_URL,
            },
            token=token,
        )
        self.assertEqual(code, 200)
        self.assertEqual(state["diff"]["count"], 5)
        self.assertTrue(state["diff"]["read_only_changed"])
        self.assertTrue(state["diff"]["code_mode_changed"])
        self.assertTrue(state["diff"]["diagnostic_mode_changed"])
        self.assertTrue(state["diff"]["unity_changed"])
        self.assertTrue(state["draft"]["code_mode"])
        self.assertTrue(state["draft"]["diagnostic_mode"])

        # Save preset & delete preset
        code, state = self._request(
            "/api/presets/upsert", method="POST", body={"name": "Two Projects"}, token=token
        )
        self.assertEqual(code, 200)
        self.assertEqual(state["presets"][0]["name"], "Two Projects")
        self.assertEqual(len(state["presets"][0]["roots"]), 2)

        # Reset draft reverts back to running applied settings
        code, state = self._request("/api/reset", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertFalse(state["diff"]["is_dirty"])
        self.assertEqual(state["draft"]["roots"], [str(self.proj_a.resolve())])
        self.assertFalse(state["draft"]["code_mode"])
        self.assertFalse(state["draft"]["diagnostic_mode"])

        # Apply with code_mode=True and diagnostic_mode=True persists and updates applied state
        code, state = self._request(
            "/api/apply",
            method="POST",
            body={
                "roots": [str(self.proj_a.resolve())],
                "read_only": False,
                "code_mode": True,
                "diagnostic_mode": True,
                "unity_enabled": False,
            },
            token=token,
        )
        self.assertEqual(code, 200)
        self.assertTrue(state["applied"]["code_mode"])
        self.assertTrue(state["draft"]["code_mode"])
        self.assertTrue(state["applied"]["diagnostic_mode"])
        self.assertTrue(state["draft"]["diagnostic_mode"])
        self.assertFalse(state["diff"]["is_dirty"])
        loaded = self.manager.load()
        self.assertTrue(loaded.code_mode)
        self.assertTrue(loaded.diagnostic_mode)

        # Open folder works for known folder and rejects unknown path
        code, _ = self._request(
            "/api/open-folder", method="POST", body={"path": str(self.proj_a.resolve())}, token=token
        )
        self.assertEqual(code, 200)
        self.assertEqual(self.opened[-1], str(self.proj_a.resolve()))

        code, _ = self._request(
            "/api/open-folder", method="POST", body={"path": str(self.base)}, token=token
        )
        self.assertEqual(code, 400)

        # Theme persists
        code, theme_res = self._request("/api/theme", method="POST", body={"theme": "dark"}, token=token)
        self.assertEqual(code, 200)
        self.assertEqual(theme_res["theme"], "dark")
        self.assertEqual(self.manager.load_ui_prefs(), {"theme": "dark"})

        # Delete preset & history entry
        code, state = self._request(
            "/api/presets/delete", method="POST", body={"name": "Two Projects"}, token=token
        )
        self.assertEqual(code, 200)
        self.assertEqual(state["presets"], [])

        code, state = self._request(
            "/api/history/delete", method="POST", body={"paths": [str(self.proj_b.resolve())]}, token=token
        )
        self.assertEqual(code, 200)
        self.assertEqual([h["path"] for h in state["history"]], [str(self.proj_a.resolve())])


        # Activity logs endpoint & clear
        log_path = self.manager.activity_log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            '{"id": 1, "time": "12:00:01", "tool": "read_file", "category": "read", "status": "ok", "duration_ms": 3.5, "summary": "README.md", "args": {"path": "README.md"}}\n'
            '{"id": 2, "time": "12:00:02", "tool": "run_code", "category": "code", "status": "error", "duration_ms": 9.1, "summary": "boom", "args": {"code": "1/0"}, "error": "ZeroDivisionError"}\n',
            encoding="utf-8",
        )
        code, logs_res = self._request("/api/logs?after=0&limit=50", token=token)
        self.assertEqual(code, 200)
        self.assertEqual(len(logs_res["entries"]), 2)
        self.assertEqual(logs_res["last_id"], 2)

        code, inc_res = self._request("/api/logs?after=1&limit=50", token=token)
        self.assertEqual(code, 200)
        self.assertEqual([e["id"] for e in inc_res["entries"]], [2])

        code, clr_res = self._request("/api/logs/clear", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertEqual(clr_res["entries"], [])
        self.assertEqual(clr_res["last_id"], 0)

        # Stop server
        code, state = self._request("/api/stop", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertFalse(state["server"]["running"])

    def test_lifecycle_should_exit_with_idle_disabled_active_ops_and_reload(self):
        self.app.touch()
        self.assertTrue(self.app.client_connected)
        # Simulate long background/sleep period without pings
        self.app._last_seen = time.monotonic() - 3600.0
        self.assertFalse(self.app.should_exit(close_grace=2.5, idle_timeout=None))
        self.assertTrue(self.app.should_exit(close_grace=2.5, idle_timeout=18.0))

        # Active operation blocks exit even if closing was signaled or idle expired
        with self.app._track_operation():
            self.app._last_seen = time.monotonic() - 3600.0
            self.app._closing_since = time.monotonic() - 10.0
            self.assertFalse(self.app.should_exit(close_grace=2.5, idle_timeout=5.0))

        # Explicit close grace -> exit, canceled by touch (e.g. page reload)
        self.app.mark_closing()
        self.assertFalse(self.app.should_exit(close_grace=2.5, idle_timeout=None))
        self.app._closing_since = time.monotonic() - 3.0
        self.assertTrue(self.app.should_exit(close_grace=2.5, idle_timeout=None))
        self.app.touch()
        self.assertFalse(self.app.should_exit(close_grace=2.5, idle_timeout=None))

    def test_ping_and_closing_do_not_block_on_main_state_lock(self):
        token = self.app.token
        locked = threading.Event()
        release = threading.Event()

        def hold_lock():
            with self.app._lock:
                locked.set()
                release.wait(timeout=3.0)

        holder = threading.Thread(target=hold_lock, daemon=True)
        holder.start()
        self.assertTrue(locked.wait(timeout=1.0))
        try:
            start = time.monotonic()
            code, body = self._request("/api/ping", method="POST", body={}, token=token)
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])
            code, body = self._request("/api/closing", method="POST", body={}, token=token)
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])
            self.assertLess(time.monotonic() - start, 1.0)
        finally:
            release.set()
            holder.join(timeout=2.0)

    def test_ui_includes_independent_heartbeat_and_visibility_sync(self):
        status, html = self._request("/")
        self.assertEqual(status, 200)
        self.assertIn("/api/ping", html)
        self.assertIn("visibilitychange", html)
        self.assertIn("stateInFlight", html)
        self.assertIn("const OBSERVER_POLL_MS = 2000;", html)
        self.assertIn("scheduleObserverLogPoll", html)
        self.assertIn("!document.hidden && ui.activeTab === 'logs'", html)
        self.assertIn("queueActivityLogRefresh", html)

    def test_ui_and_logs_api_support_telemetry_fields(self):
        status, html = self._request("/")
        self.assertEqual(status, 200)
        for marker in (
            "renderTelemetryBlock",
            "log-timing-bar",
            "badge-project",
            "badge-errcode",
            "badge-retry",
            "timings_ms",
            "error_code",
            "retry_of",
            "describeLogActivity",
            "extractTargetsFromCode",
            "formatCreatedDescription",
            "cat-create",
            "log-created-pill",
            'id="logSearchInput"',
            'data-log-filter="all"',
            'data-log-filter="error"',
            "log-act-main",
        ):
            self.assertIn(marker, html)

        render_logs_start = html.index("function renderLogs()")
        render_logs_end = html.index("async function refreshState(", render_logs_start)
        render_logs_src = html[render_logs_start:render_logs_end]
        self.assertIn("renderLogRows([...filtered].reverse())", render_logs_src)
        self.assertIn("prev.client_instance_id !== it.client_instance_id", render_logs_src)
        self.assertIn("logClientBadge(it)", render_logs_src)
        self.assertIn("groupLogEntries(filtered).reverse()", render_logs_src)
        self.assertIn("[...grp.items].reverse()", render_logs_src)
        self.assertNotIn("filtered.reverse()", render_logs_src)
        self.assertNotIn("ui.logEntries.reverse()", render_logs_src)

        log_path = self.manager.activity_log_path
        log_path.parent.mkdir(parents=True, exist_ok=True)
        sample = {
            "id": 10,
            "time": "08:15:00",
            "session_id": "abc123",
            "tool": "run_code",
            "category": "code",
            "status": "error",
            "duration_ms": 42.5,
            "summary": "bad call",
            "retry_of": 9,
            "projects": ["Lesorub"],
            "error": "NameError: name 'foo' is not defined",
            "error_type": "SandboxError",
            "error_code": "missing_name",
            "error_detail": {"missing_name": "foo"},
            "timings_ms": {"fs": 12.5, "unity": 25.0, "diag": 0.0, "sandbox": 5.0},
            "ops": {"read_file": {"n": 1, "ms": 12.5, "max_ms": 12.5}},
            "truncations": {"search_text": 1},
            "match_modes": {"exact": 2, "indent_adjusted": 1},
        }
        log_path.write_text(json.dumps(sample, ensure_ascii=False) + "\n", encoding="utf-8")
        code, res = self._request("/api/logs?after=0&limit=10", token=self.app.token)
        self.assertEqual(code, 200)
        entry = res["entries"][0]
        self.assertEqual(entry["error_code"], "missing_name")
        self.assertNotIn("retry_of", entry)  # No evidence for the old adjacency link.
        self.assertEqual(entry["projects"], ["Lesorub"])
        self.assertEqual(entry["timings_ms"]["unity"], 25.0)
        self.assertEqual(entry["match_modes"], {"exact": 2, "indent_adjusted": 1})
        self.assertIn("read_file", entry["ops"])

    def test_codex_and_gemini_logs_are_paged_independently(self):
        codex = ActivityLogger(self.manager.codex_activity_log_path)
        gemini = ActivityLogger(self.manager.activity_log_path)
        gemini.record(tool="read_file", args={"path": "from-gemini.txt"})
        codex.record(tool="search_text", args={"query": "from-codex"})

        code, page = self._request("/api/logs", token=self.app.token)
        self.assertEqual(code, 200)
        self.assertEqual([(item["id"], item["tool"]) for item in page["entries"]], [(1, "read_file")])
        self.assertEqual([(item["id"], item["tool"]) for item in page["codex"]["entries"]], [(1, "search_text")])

        codex.record(tool="read_file", args={"path": "from-codex.txt"})
        code, page = self._request("/api/logs?after=1&codex_after=1", token=self.app.token)
        self.assertEqual(code, 200)
        self.assertEqual(page["entries"], [])
        self.assertEqual([item["id"] for item in page["codex"]["entries"]], [2])

        code, _ = self._request("/api/logs/clear", method="POST", body={}, token=self.app.token)
        self.assertEqual(code, 200)
        code, page = self._request("/api/logs?after=1&codex_after=2", token=self.app.token)
        self.assertEqual(code, 200)
        self.assertTrue(page["reset"])
        self.assertTrue(page["codex"]["reset"])

    def test_telemetry_stats_endpoint_filters_validation_and_ui_markers(self):
        token = self.app.token
        # Rejects missing token
        code, _ = self._request("/api/telemetry-stats")
        self.assertEqual(code, 401)

        # Rejects invalid numeric params
        for bad_query in (
            "/api/telemetry-stats?last_n=abc",
            "/api/telemetry-stats?since_hours=-5",
            "/api/telemetry-stats?since_hours=nan",
            "/api/telemetry-stats?build=typo",
            "/api/telemetry-stats?source=unknown",
        ):
            code, _ = self._request(bad_query, token=token)
            self.assertEqual(code, 400, bad_query)

        # Seed telemetry via ActivityLogger
        logger = ActivityLogger(self.manager.activity_log_path)
        logger.record(
            tool="run_code",
            args={"code": "_ = missing_sym"},
            status="error",
            duration_ms=20.0,
            error="NameError: name 'missing_sym' is not defined",
            error_type="SandboxError",
            telemetry={
                "stats": {"io_calls": 1, "steps": 10},
                "timings_ms": {"fs": 5.0, "unity": 0.0, "diag": 0.0, "sandbox": 15.0},
                "ops": {"read_file": {"n": 1, "ms": 5.0, "max_ms": 5.0}},
                "projects": ["Lesorub"],
            },
        )
        logger.record(
            tool="run_code",
            args={"code": "unity.call_json('execute_code')"},
            status="ok",
            duration_ms=180.0,
            result={"result": {"ok": True}, "stats": {"io_calls": 0, "unity_calls": 1}},
            telemetry={
                "timings_ms": {"fs": 0.0, "unity": 165.0, "diag": 0.0, "sandbox": 15.0},
                "ops": {"unity:execute_code": {"n": 1, "ms": 165.0, "max_ms": 165.0}},
                "projects": ["Lesorub"],
                "match_modes": {"exact": 3, "rstrip": 1},
            },
        )
        logger.record(
            tool="run_code",
            args={"code": "list_files()"},
            status="ok",
            duration_ms=10.0,
            result={"result": [], "stats": {"io_calls": 1}},
            telemetry={
                "timings_ms": {"fs": 8.0, "unity": 0.0, "diag": 0.0, "sandbox": 2.0},
                "ops": {"list_files": {"n": 1, "ms": 8.0, "max_ms": 8.0}},
                "projects": ["OtherProj"],
                "match_modes": {"indent_adjusted": 1},
            },
        )

        code, stats = self._request("/api/telemetry-stats?last_n=100&since_hours=24", token=token)
        self.assertEqual(code, 200)
        self.assertEqual(stats["source"], "telemetry")
        self.assertEqual(stats["analyzed"], 3)
        self.assertEqual(stats["error_count"], 1)
        self.assertEqual(stats["wasted_turns"]["retry_calls"], 0)
        self.assertEqual(stats["top_ops_by_time"][0]["op"], "unity:execute_code")
        self.assertEqual(stats["top_error_codes"][0]["code"], "missing_name")
        self.assertEqual(
            stats["match_modes"],
            {"total": 5, "exact": 3, "rstrip": 1, "indent_adjusted": 1, "fallback_count": 2, "fallback_pct": 40.0},
        )
        self.assertIn("p50", stats["duration_ms"]["run_code"])
        self.assertIn("p90", stats["duration_ms"]["run_code"])
        self.assertEqual(stats["build_id"], logger.build_id)
        self.assertEqual(stats["builds"]["current"]["errors"], 1)
        code, history = self._request("/api/telemetry-stats?build=previous", token=token)
        self.assertEqual(code, 200)
        self.assertEqual(history["analyzed"], 0)
        self.assertEqual(history["builds"]["current"]["analyzed"], 3)
        other = ActivityLogger(self.manager.codex_activity_log_path)
        other.record(tool="workspace_info", args={}, status="ok", duration_ms=1)
        code, codex = self._request("/api/telemetry-stats?source=codex&build=current", token=token)
        self.assertEqual(code, 200)
        self.assertEqual(codex["client"], "codex")
        self.assertEqual(codex["analyzed"], 1)
        self.assertEqual(codex["builds"]["current"]["errors"], 0)

        # Filter by project
        code, proj_stats = self._request("/api/telemetry-stats?project=Lesorub", token=token)
        self.assertEqual(code, 200)
        self.assertEqual(proj_stats["analyzed"], 2)
        self.assertEqual(proj_stats["error_rate_pct"], 50.0)
        self.assertEqual(
            proj_stats["match_modes"],
            {"total": 4, "exact": 3, "rstrip": 1, "indent_adjusted": 0, "fallback_count": 1, "fallback_pct": 25.0},
        )

        # Verify UI markers
        status, html = self._request("/")
        self.assertEqual(status, 200)
        for marker in (
            "telemetrySummaryBar",
            "/api/telemetry-stats",
            "renderTelemetrySummary",
            "tel-kpi-grid",
            "data-tel-range",
            "data-tel-build",
            "data-tel-client",
            "После обновления",
            "До обновления",
            "matchesTelemetryFilter",
            "data-tel-search",
            "MATCH_MODE_LABELS",
            "badge-match-fallback",
            "Сопоставление правок:",
            "match_mode:",
            "notifySoundToggle",
            "notifyStyleSelect",
            "saveDraft({ notify_sound:",
            "saveDraft({ notify_style:",
            "/api/sound/test",
        ):
            self.assertIn(marker, html)
        self.assertNotIn("notifyIdleSelect", html)

    def test_sound_notification_draft_diff_and_test_endpoint(self):
        from unittest.mock import patch
        token = self.app.token
        # Seed running server so diff_settings tracks notify_changed
        code, _ = self._request("/api/folders/add", method="POST", body={"path": str(self.proj_a)}, token=token)
        self.assertEqual(code, 200)
        code, state = self._request("/api/apply", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertFalse(state["draft"]["notify_sound"])

        # Enable sound notification in draft -> triggers notify_changed
        code, state = self._request(
            "/api/draft",
            method="POST",
            body={"notify_sound": True, "notify_idle_seconds": 25, "notify_style": "bell"},
            token=token,
        )
        self.assertEqual(code, 200)
        self.assertTrue(state["draft"]["notify_sound"])
        self.assertNotIn("notify_idle_seconds", state["draft"])
        self.assertEqual(state["draft"]["notify_style"], "bell")
        self.assertTrue(state["diff"]["notify_changed"])

        # Test sound endpoint calls play_sound with normalized args (patched to keep test silent)
        with patch("launcher_server.play_sound", return_value=True) as mock_play:
            code, res = self._request(
                "/api/sound/test",
                method="POST",
                body={"style": "bell", "kind": "error"},
                token=token,
            )
        self.assertEqual(code, 200)
        self.assertTrue(res["played"])
        self.assertEqual(res["style"], "bell")
        self.assertEqual(res["kind"], "error")
        mock_play.assert_called_once_with("error", "bell", async_play=True)

    def test_account_count_and_update_check_are_exposed_to_the_launcher(self):
        self.app.release_checker = Mock()
        self.app.release_checker.status.return_value = {"current_version": "1.1.0", "status": "checking"}
        status = Status(None, True, True, True, linked_accounts=3, codex_connections=2)
        with patch.object(self.manager, "status", return_value=status):
            code, state = self._request("/api/state", token=self.app.token)
        self.assertEqual(code, 200)
        self.assertEqual(state["server"]["linked_accounts"], 3)
        self.assertEqual(state["server"]["codex_connections"], 2)
        html = self.app.render_html().decode("utf-8")
        self.assertIn('id="codexConnectionCount"', html)
        self.assertIn("server.codex_connections ?? '—'", html)
        self.assertEqual(state["updates"]["current_version"], "1.1.0")

        code, status = self._request("/api/updates/check", method="POST", token=self.app.token)
        self.assertEqual(code, 200)
        self.assertEqual(status["status"], "checking")
        self.app.release_checker.check.assert_called_once_with()

    def test_update_check_runs_at_start_and_on_reopening(self):
        checker = Mock()
        reopen = Mock(side_effect=[False, True, False])
        app = LauncherApp(self.manager, release_checker=checker, release_check_requested=reopen)
        self.addCleanup(app.shutdown)

        checker.check.assert_called_once_with()
        app.get_state()
        checker.check.assert_called_once_with()
        app.get_state()
        app.get_state()
        self.assertEqual(checker.check.call_count, 2)

    def test_tests_runner_endpoints_and_ui_markers(self):
        token = self.app.token
        # Auth required
        code, _ = self._request("/api/tests/status")
        self.assertEqual(code, 401)

        seen_filters = []
        def fake_runner(filters):
            seen_filters.append(filters)
            return {
                "ok": True,
                "exit_code": 0,
                "total": 5,
                "passed": 5,
                "failed": 0,
                "errors": 0,
                "skipped": 0,
                "duration_s": 0.42,
                "groups": [{"module": "test_sound_notify", "title": "Звук", "ok": True, "total": 5, "passed": 5, "failed": 0, "errors": 0, "skipped": 0, "duration_s": 0.42, "outcomes": []}],
                "failures": [],
                "report_text": "ВСЁ В ПОРЯДКЕ",
            }

        self.app.run_tests_callback = fake_runner
        code, started = self._request(
            "/api/tests/run",
            method="POST",
            body={"filters": ["sound_notify", "--bad-flag"]},
            token=token,
        )
        self.assertEqual(code, 200)
        self.assertEqual(started["filters"], ["sound_notify"])

        # Wait briefly for background thread to finish
        final_state = None
        for _ in range(40):
            code, st = self._request("/api/tests/status", token=token)
            self.assertEqual(code, 200)
            if not st["running"]:
                final_state = st
                break
            time.sleep(0.02)
        self.assertIsNotNone(final_state)
        self.assertEqual(seen_filters, [["sound_notify"]])
        self.assertTrue(final_state["result"]["ok"])
        self.assertEqual(final_state["result"]["passed"], 5)

        status, html = self._request("/")
        self.assertEqual(status, 200)
        # Live event stream updates progress snapshot accurately
        with self.app._test_lock:
            self.app._test_state["run_id"] = 77
            self.app._test_state["running"] = True
            self.app._test_state["progress"] = self.app._empty_test_progress()
            self.app._apply_test_event_locked(77, {
                "event": "plan",
                "total": 2,
                "groups": [{"module": "test_demo", "title": "Демо", "planned": 2}],
            })
            self.app._apply_test_event_locked(77, {"event": "group_start", "module": "test_demo", "title": "Демо"})
            self.app._apply_test_event_locked(77, {"event": "test_start", "module": "test_demo", "title": "Демо", "test_name": "test_a"})
            mid_snap = self.app._snapshot_tests_locked()
            self.app._apply_test_event_locked(77, {
                "event": "test_done",
                "module": "test_demo",
                "title": "Демо",
                "test_name": "test_a",
                "status": "ok",
                "duration_ms": 12.5,
            })
            after_one = self.app._snapshot_tests_locked()
            self.app._test_state["running"] = False
        self.assertEqual(mid_snap["progress"]["planned"], 2)
        self.assertEqual(mid_snap["progress"]["current_test"], "test_a")
        self.assertEqual(mid_snap["progress"]["groups"][0]["state"], "running")
        self.assertEqual(after_one["progress"]["done"], 1)
        self.assertEqual(after_one["progress"]["passed"], 1)

        for marker in (
            "headerTestsBtn", "tabTestsBtn", "testsView", "/api/tests/run", "/api/tests/status",
            "/api/tests/stop", "stopTestsBtn", "stopTestsRun",
            "renderTests", "test-progress-track", "test-progress-fill",
        ):
            self.assertIn(marker, html)

    def test_stop_tests_endpoint_cancels_running_run_and_terminates_process(self):
        token = self.app.token
        code, _ = self._request("/api/tests/stop", method="POST", body={})
        self.assertEqual(code, 401)

        # Stopping when idle returns stopped=False
        code, idle_res = self._request("/api/tests/stop", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertFalse(idle_res["stopped"])
        self.assertFalse(idle_res["running"])

        started_evt = threading.Event()
        release_evt = threading.Event()
        terminated = []

        class _FakeProc:
            def poll(self):
                return None if not terminated else -15
            def terminate(self):
                terminated.append(True)
                release_evt.set()
            def wait(self, timeout=None):
                return -15
            def kill(self):
                terminated.append("kill")

        def blocking_runner(_filters):
            with self.app._test_lock:
                rid = self.app._test_state["run_id"]
                self.app._test_proc = _FakeProc()
                self.app._apply_test_event_locked(rid, {
                    "event": "plan",
                    "total": 3,
                    "groups": [{"module": "test_slow", "title": "Долгий", "planned": 3}],
                })
                self.app._apply_test_event_locked(rid, {
                    "event": "test_start",
                    "module": "test_slow",
                    "title": "Долгий",
                    "test_name": "test_hang",
                })
            started_evt.set()
            release_evt.wait(timeout=3.0)
            raise RuntimeError("terminated_should_not_overwrite_cancelled")

        self.app.run_tests_callback = blocking_runner
        code, _ = self._request("/api/tests/run", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertTrue(started_evt.wait(timeout=2.0))

        code, stopped = self._request("/api/tests/stop", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertTrue(stopped["stopped"])
        self.assertFalse(stopped["running"])
        self.assertTrue(stopped["cancelled"])
        self.assertIsNone(stopped["error"])
        self.assertEqual(stopped["progress"]["groups"][0]["state"], "cancelled")
        self.assertTrue(terminated)

        # Give worker a moment to finish raising and confirm cancelled state stays clean without error
        time.sleep(0.05)
        code, after = self._request("/api/tests/status", token=token)
        self.assertEqual(code, 200)
        self.assertFalse(after["running"])
        self.assertTrue(after["cancelled"])
        self.assertIsNone(after["error"])

        code, state = self._request("/api/state", token=token)
        self.assertEqual(code, 200)
        self.assertIn("search_backend", state)
        self.assertIn("backend", state["search_backend"])
        self.assertIn("csharp_parser", state)
        self.assertIn(state["csharp_parser"]["backend"], ("rust-tree-sitter", "tree-sitter", "heuristic"))
        self.assertIn("tree_sitter_available", state["csharp_parser"])
        self.assertIn("unity_index", state)
        self.assertIn(state["unity_index"]["backend"], ("rust", "python"))
        self.assertIn("rust_available", state["unity_index"])

        # UI renders search_backend, csharp_parser, and unity_index status markers
        code, html = self._request("/")
        self.assertEqual(code, 200)
        for marker in (
            "searchBackendRow", "searchBackendDot", "searchBackendText",
            "csharpParserRow", "csharpParserDot", "csharpParserText",
            "unityIndexRow", "unityIndexDot", "unityIndexText",
        ):
            self.assertIn(marker, html)

        # Parallel-style group_done events (without test_done) update aggregate progress and failures cleanly
        with self.app._test_lock:
            self.app._test_state["run_id"] = 88
            self.app._test_state["running"] = True
            self.app._test_state["progress"] = self.app._empty_test_progress()
            self.app._apply_test_event_locked(88, {
                "event": "plan",
                "total": 4,
                "groups": [
                    {"module": "test_a", "title": "A", "planned": 2},
                    {"module": "test_b", "title": "B", "planned": 2},
                ],
            })
            self.app._apply_test_event_locked(88, {
                "event": "group_done",
                "group": {"module": "test_a", "title": "A", "ok": True, "total": 2, "passed": 2, "failed": 0, "errors": 0, "skipped": 0, "duration_s": 0.1},
            })
            self.app._apply_test_event_locked(88, {
                "event": "group_done",
                "group": {"module": "test_b", "title": "B", "ok": False, "total": 2, "passed": 1, "failed": 1, "errors": 0, "skipped": 0, "duration_s": 0.2},
                "failures": [{"module": "test_b", "test_name": "test_bad", "kind": "fail", "reason": "1 != 2"}],
            })
            par_snap = self.app._snapshot_tests_locked()
            self.app._test_state["running"] = False
        self.assertEqual(par_snap["progress"]["done"], 4)
        self.assertEqual(par_snap["progress"]["passed"], 3)
        self.assertEqual(par_snap["progress"]["failed"], 1)
        self.assertEqual(len(par_snap["progress"]["failures"]), 1)

    def test_log_image_endpoint_serves_cached_snapshots_disk_fallback_and_lightbox_ui(self):
        raw_png = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", 13)
            + b"IHDR"
            + struct.pack(">IIBBBBB", 16, 12, 8, 2, 0, 0, 0)
            + b"\x00\x00\x00\x00"
            + struct.pack(">I", 0)
            + b"IEND"
            + b"\xaeB`\x82"
        )
        b64_png = base64.b64encode(raw_png).decode("ascii")

        # 1. Cached snapshot recorded by ActivityLogger
        logger = ActivityLogger(self.manager.activity_log_path)
        rec = logger.record(
            tool="blender_screenshot",
            args={"max_size": 800, "image_format": "png"},
            status="ok",
            duration_ms=88.0,
            result=[
                {"type": "text", "text": json.dumps({"width": 16, "height": 12})},
                {"type": "image", "data": b64_png, "mimeType": "image/png"},
            ],
        )
        img_id = rec["image"]["id"]

        # 2. Disk image inside configured project root (fallback for historical view_image entries)
        shots_dir = self.proj_a / "Library" / "McpScreenshots"
        shots_dir.mkdir(parents=True, exist_ok=True)
        (shots_dir / "legacy.png").write_bytes(raw_png)
        (self.base / "outside.png").write_bytes(raw_png)

        token = self.app.token
        status, _ = self._request("/api/folders/add", method="POST", body={"path": str(self.proj_a)}, token=token)
        self.assertEqual(status, 200)

        def _raw_get(path_qs: str, *, use_token: bool = True):
            url = self.server.url.rstrip("/") + path_qs
            headers = {"X-Panel-Token": token} if use_token else {}
            req = Request(url, headers=headers, method="GET")
            try:
                with urlopen(req, timeout=3) as resp:
                    return resp.status, resp.read(), dict(resp.headers.items())
            except HTTPError as err:
                return err.code, err.read(), dict(err.headers.items())

        # Missing token -> 401
        code, _, _ = _raw_get(f"/api/log-image?id={img_id}", use_token=False)
        self.assertEqual(code, 401)

        # Missing both id and path -> 400
        code, _, _ = _raw_get("/api/log-image")
        self.assertEqual(code, 400)

        # Cached snapshot via query token (like <img src=...>) -> 200 PNG + private cache
        code, body, hdrs = _raw_get(f"/api/log-image?id={img_id}&source=gemini&token={token}", use_token=False)
        self.assertEqual(code, 200)
        self.assertEqual(body, raw_png)
        self.assertIn("image/png", hdrs.get("Content-Type", ""))
        self.assertIn("max-age=300", hdrs.get("Cache-Control", ""))

        # Legacy disk fallback via relative path + project -> 200 PNG + no-store
        code, body, hdrs = _raw_get(
            f"/api/log-image?path=Library/McpScreenshots/legacy.png&project=ProjectA&token={token}",
            use_token=False,
        )
        self.assertEqual(code, 200)
        self.assertEqual(body, raw_png)
        self.assertIn("image/png", hdrs.get("Content-Type", ""))
        self.assertEqual(hdrs.get("Cache-Control", ""), "no-store")

        # Traversal & missing images -> 404
        for bad_qs in (
            f"/api/log-image?id=../outside.png&token={token}",
            f"/api/log-image?path=../outside.png&project=ProjectA&token={token}",
            f"/api/log-image?id=img_999999_deadbeef.png&token={token}",
        ):
            code, _, _ = _raw_get(bad_qs, use_token=False)
            self.assertEqual(code, 404, bad_qs)

        # UI contains fullscreen lightbox and inline thumbnail helpers
        code, html = self._request("/")
        self.assertEqual(code, 200)
        for marker in (
            'id="imageLightbox"',
            "getLogImageInfo",
            "openImageLightbox",
            "/api/log-image",
            "getLogDiffStats",
            "log-diff-badge",
            "logProjectSelect",
            'id="logInflightBar"',
            "renderInflight",
            "/api/logs/rollback",
            "log-rollback-btn",
            "cat-delete",
            "cat-tests",
            'id="logFilesSummaryBar"',
            "renderModifiedFilesSummary",
            'id="lightboxCompareBtn"',
            'id="lightboxCompareWrap"',
            "updateLightboxCompareView",
            'id="lightboxCompareRange"',
        ):
            self.assertIn(marker, html)

    def test_inflight_logs_and_rollback_endpoint_modify_create_delete_and_security(self):
        token = self.app.token
        status, _ = self._request("/api/folders/add", method="POST", body={"path": str(self.proj_a)}, token=token)
        self.assertEqual(status, 200)

        # 1. In-flight entry is returned in /api/logs
        logger = ActivityLogger(self.manager.activity_log_path)
        inflight_tok = logger.begin_inflight(tool="run_code", args={"code": 'run_tests(["smoke"])', "project": "ProjectA"})
        code, logs_res = self._request("/api/logs?after=0&limit=10", token=token)
        self.assertEqual(code, 200)
        self.assertEqual(len(logs_res.get("inflight", [])), 1)
        self.assertEqual(logs_res["inflight"][0]["token"], inflight_tok)
        logger.end_inflight(inflight_tok)

        # 2. Rollback modified file from snapshot
        target_file = self.proj_a / "app.py"
        target_file.write_text("VALUE = 999\n", encoding="utf-8")
        rec = logger.record(
            tool="run_code",
            args={"code": 'replace_text("app.py", ...)'},
            status="ok",
            duration_ms=10.0,
            result={"result": {"written": True}, "stats": {"write_ops": 1}},
            telemetry={
                "projects": ["ProjectA"],
                "rollback_items": [{
                    "project": "ProjectA",
                    "path": "app.py",
                    "action": "modify",
                    "before_bytes": b"VALUE = 1\n",
                }],
            },
        )
        snap_id = rec["rollback"][0]["id"]
        code, rb_mod = self._request(
            "/api/logs/rollback",
            method="POST",
            body={"snapshot_id": snap_id, "project": "ProjectA", "path": "app.py", "action": "modify"},
            token=token,
        )
        self.assertEqual(code, 200, rb_mod)
        self.assertTrue(rb_mod["ok"])
        self.assertEqual(target_file.read_text(encoding="utf-8"), "VALUE = 1\n")

        # 3. Rollback created file moves it safely into .mcp_trash
        created_file = self.proj_a / "created.txt"
        created_file.write_text("temp\n", encoding="utf-8")
        code, rb_create = self._request(
            "/api/logs/rollback",
            method="POST",
            body={"project": "ProjectA", "path": "created.txt", "action": "create"},
            token=token,
        )
        self.assertEqual(code, 200, rb_create)
        self.assertFalse(created_file.exists())
        self.assertTrue(rb_create["trash_path"].startswith(".mcp_trash/"))
        self.assertTrue((self.proj_a / rb_create["trash_path"]).is_file())

        # 4. Rollback deleted file restores it from .mcp_trash
        code, rb_del = self._request(
            "/api/logs/rollback",
            method="POST",
            body={
                "project": "ProjectA",
                "path": "created.txt",
                "action": "delete",
                "trash_path": rb_create["trash_path"],
            },
            token=token,
        )
        self.assertEqual(code, 200, rb_del)
        self.assertEqual(created_file.read_text(encoding="utf-8"), "temp\n")

        # 4b. Rollback moved file returns it from destination back to original path and rejects conflicts
        moved_dst = self.proj_a / "sub" / "moved_plan.txt"
        moved_dst.parent.mkdir(parents=True, exist_ok=True)
        moved_dst.write_text("moved-content\n", encoding="utf-8")
        orig_src = self.proj_a / "plan.txt"
        self.assertFalse(orig_src.exists())
        code, rb_move = self._request(
            "/api/logs/rollback",
            method="POST",
            body={
                "project": "ProjectA",
                "path": "plan.txt",
                "destination": "sub/moved_plan.txt",
                "action": "move",
            },
            token=token,
        )
        self.assertEqual(code, 200, rb_move)
        self.assertTrue(rb_move["ok"])
        self.assertEqual(rb_move["action"], "move")
        self.assertFalse(moved_dst.exists())
        self.assertEqual(orig_src.read_text(encoding="utf-8"), "moved-content\n")

        # Repeating move rollback when destination is gone returns 400
        code_move_missing, _ = self._request(
            "/api/logs/rollback",
            method="POST",
            body={
                "project": "ProjectA",
                "path": "plan.txt",
                "destination": "sub/moved_plan.txt",
                "action": "move",
            },
            token=token,
        )
        self.assertEqual(code_move_missing, 400)

        # 5. Path traversal and unauthorized project rejected
        code_bad, _ = self._request(
            "/api/logs/rollback",
            method="POST",
            body={"snapshot_id": snap_id, "project": "ProjectA", "path": "../escape.py", "action": "modify"},
            token=token,
        )
        self.assertEqual(code_bad, 400)
        code_bad_dst, _ = self._request(
            "/api/logs/rollback",
            method="POST",
            body={"project": "ProjectA", "path": "plan.txt", "destination": "../escape.py", "action": "move"},
            token=token,
        )
        self.assertEqual(code_bad_dst, 400)
        # .git path, existing directory, and hard-linked file must all be rejected with HTTP 400
        code_git, _ = self._request(
            "/api/logs/rollback",
            method="POST",
            body={"snapshot_id": snap_id, "project": "ProjectA", "path": ".git/config", "action": "modify"},
            token=token,
        )
        self.assertEqual(code_git, 400)
        dir_target = self.proj_a / "existing_dir"
        dir_target.mkdir()
        code_dir_rb, _ = self._request(
            "/api/logs/rollback",
            method="POST",
            body={"snapshot_id": snap_id, "project": "ProjectA", "path": "existing_dir", "action": "modify"},
            token=token,
        )
        self.assertEqual(code_dir_rb, 400)
        outside_secret = self.proj_b / "outside_linked.txt"
        outside_secret.write_text("KEEP_ME\n", encoding="utf-8")
        linked_in_a = self.proj_a / "linked.txt"
        os.link(outside_secret, linked_in_a)
        code_hlink, _ = self._request(
            "/api/logs/rollback",
            method="POST",
            body={"snapshot_id": snap_id, "project": "ProjectA", "path": "linked.txt", "action": "modify"},
            token=token,
        )
        self.assertEqual(code_hlink, 400)
        self.assertEqual(outside_secret.read_text(encoding="utf-8"), "KEEP_ME\n")

        # 6. UI HTML includes batch image grid and partial-error rollback support
        html_code, html_body = self._request("/")
        self.assertEqual(html_code, 200)
        for marker in ("getLogImagesInfo", "log-image-grid", "log-thumb-strip", "maxInlineThumbs", "hasAppliedRollback"):
            self.assertIn(marker, html_body)
        self.assertNotIn('log-thumb-count">×', html_body)

    def test_reveal_file_inflight_only_and_ui_task_groups_and_lightbox_markers(self):
        token = self.app.token
        status, _ = self._request("/api/folders/add", method="POST", body={"path": str(self.proj_a)}, token=token)
        self.assertEqual(status, 200)

        # 1. Reveal existing nested file calls reveal_file_callback with resolved path
        nested = self.proj_a / "Assets" / "Scripts" / "Car.cs"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("class Car {}\n", encoding="utf-8")

        code, rev_ok = self._request(
            "/api/reveal-file",
            method="POST",
            body={"project": "ProjectA", "path": "Assets/Scripts/Car.cs"},
            token=token,
        )
        self.assertEqual(code, 200, rev_ok)
        self.assertTrue(rev_ok["ok"])
        self.assertTrue(rev_ok["revealed"])
        self.assertEqual(self.revealed, [str(nested.resolve())])

        # 2. Deleted/missing file falls back to opening nearest existing parent folder inside root
        self.opened.clear()
        code, rev_fb = self._request(
            "/api/reveal-file",
            method="POST",
            body={"project": "ProjectA", "path": "Assets/Scripts/DeletedDir/Gone.cs"},
            token=token,
        )
        self.assertEqual(code, 200, rev_fb)
        self.assertTrue(rev_fb["ok"])
        self.assertFalse(rev_fb["revealed"])
        self.assertEqual(self.opened, [str((self.proj_a / "Assets" / "Scripts").resolve())])

        # 3. Path traversal and unauthorized root are rejected
        code_trav, _ = self._request(
            "/api/reveal-file",
            method="POST",
            body={"project": "ProjectA", "path": "../ProjectB/secret.txt"},
            token=token,
        )
        self.assertEqual(code_trav, 400)

        code_unauth, _ = self._request(
            "/api/reveal-file",
            method="POST",
            body={"root": str(self.proj_b), "path": "anything.txt"},
            token=token,
        )
        self.assertEqual(code_unauth, 400)

        # 4. /api/logs?inflight_only=1 returns only live inflight status without entries
        logger = ActivityLogger(self.manager.activity_log_path)
        logger.record(tool="read_file", args={"path": "Assets/Scripts/Car.cs"}, status="ok", duration_ms=5.0)
        tok = logger.begin_inflight(tool="run_code", args={"code": 'unity.refresh()', "project": "ProjectA"})
        try:
            code_inf, inf_body = self._request("/api/logs?inflight_only=1", token=token)
            self.assertEqual(code_inf, 200, inf_body)
            self.assertNotIn("entries", inf_body)
            self.assertEqual(len(inf_body.get("inflight") or []), 1)
            self.assertEqual(inf_body["inflight"][0]["token"], tok)
            self.assertIn("codex", inf_body)
        finally:
            logger.end_inflight(tok)

        code_inf2, inf_body2 = self._request("/api/logs?inflight_only=1", token=token)
        self.assertEqual(code_inf2, 200)
        self.assertEqual(inf_body2.get("inflight"), [])

        # 4b. Reveal an existing created directory also succeeds via reveal_file_callback
        created_dir = self.proj_a / "Assets" / "NewFolder"
        created_dir.mkdir(parents=True, exist_ok=True)
        self.revealed.clear()
        code_dir, rev_dir = self._request(
            "/api/reveal-file",
            method="POST",
            body={"project": "ProjectA", "path": "Assets/NewFolder"},
            token=token,
        )
        self.assertEqual(code_dir, 200, rev_dir)
        self.assertTrue(rev_dir["ok"])
        self.assertTrue(rev_dir["revealed"])
        self.assertEqual(self.revealed, [str(created_dir.resolve())])

        # 5. UI HTML includes task groups, /api/reveal-file, inflight_only polling,
        # chronological lightbox helper, and reveal buttons inside log cards (Created / Diff files)
        html_code, html_body = self._request("/")
        self.assertEqual(html_code, 200)
        for marker in (
            "data-task-toggle",
            "data-log-repeat-id",
            "log-task-group",
            'aria-expanded="${exp}"',
            "renderAvailableLogDetails(it, imgList, imgIdx)",
            "observerClientActivity(item, false).text",
            "groupLogEntries",
            "/api/reveal-file",
            "data-reveal-path",
            "log-reveal-btn",
            "renderRevealFileBtn",
            "resolveLogFileProject",
            "triggerRevealFile",
            "inflight_only=1",
            "isLightboxItemOlder",
        ):
            self.assertIn(marker, html_body)

        tel_start = html_body.index("function renderTelemetryBlock(")
        tel_end = html_body.index("function hasAppliedRollback(", tel_start)
        tel_src = html_body[tel_start:tel_end]
        self.assertGreaterEqual(tel_src.count("renderRevealFileBtn("), 3)

        feed_click_start = html_body.index("document.getElementById('logFeed').addEventListener('click'")
        feed_click_end = html_body.index("// Keyboard shortcuts", feed_click_start)
        feed_click_src = html_body[feed_click_start:feed_click_end]
        self.assertIn("triggerRevealFile(", feed_click_src)

        # Regression guards: .log-task-group keeps flex-shrink: 0 and .log-feed uses adaptive viewport height
        tg_css_line = next((ln for ln in html_body.splitlines() if ".log-task-group {" in ln), "")
        self.assertIn("flex-shrink: 0", tg_css_line)
        lf_css_line = next((ln for ln in html_body.splitlines() if ".log-feed {" in ln), "")
        self.assertIn("100vh", lf_css_line)
        self.assertNotIn("540px", lf_css_line)
        self.assertIn("logGroupTasks: false,", html_body)
        # The old toolbar control was removed; group and row disclosures remain available.
        self.assertNotIn('id="toggleLogGroupsBtn"', html_body)
        self.assertNotIn('data-log-filter="search"', html_body)
        self.assertNotIn('observerFormatActivity(', html_body)
        # Regression guards for UI polling/draft/scope race fixes and findProjectRootByName
        for marker in (
            "stateSeq: 0,",
            "pendingDraftOps: 0,",
            "draftQueue: Promise.resolve(),",
            "logsLoaded: false,",
            "if (hadEntries && !page.reset && ui.activeTab !== 'logs')",
            "ui.logsLoaded = true;",
            "_syncOpenLightboxItems(",
            "renderAll({ includeLogs: false })",
            "ui.data.applied?.roots",
            "sm.requestSeq",
        ):
            self.assertIn(marker, html_body)
        self.assertNotIn("ui.data.applied_roots", html_body)

    def test_backends_probe_runs_in_isolated_subprocess_and_caches(self):
        import launcher_server

        # launcher_server must never import _mcp_fastcore or backend probes directly in-process
        import ast
        src = Path(launcher_server.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module)
        for forbidden in ("_mcp_fastcore", "workspace", "unity_index", "code_nav"):
            self.assertNotIn(forbidden, imported_modules)

        # Direct subprocess probe returns all three backend dicts
        probed = launcher_server._probe_backends_subprocess()
        self.assertIn("backend", probed["search_backend"])
        self.assertIn("backend", probed["csharp_parser"])
        self.assertIn("backend", probed["unity_index"])

        # Instance probe callback is cached across /api/state calls and refreshed on force_refresh
        probe_calls = [0]

        def fake_probe():
            probe_calls[0] += 1
            ver_str = f"0.3.{probe_calls[0]}"
            return {
                "search_backend": {"backend": "rust", "mode": "auto", "rust_available": True, "rust_version": ver_str},
                "csharp_parser": {"backend": "tree-sitter", "mode": "auto", "rust_available": False, "tree_sitter_available": True},
                "unity_index": {"backend": "rust", "mode": "auto", "rust_available": True, "version": ver_str},
            }

        self.app.probe_backends_callback = fake_probe
        self.app._instance_backends_cache = None
        token = self.app.token
        code1, st1 = self._request("/api/state", token=token)
        code2, st2 = self._request("/api/state", token=token)
        self.assertEqual(code1, 200)
        self.assertEqual(code2, 200)
        self.assertEqual(probe_calls[0], 1)
        self.assertEqual(st1["search_backend"]["rust_version"], "0.3.1")
        self.assertEqual(st2["search_backend"]["rust_version"], "0.3.1")

        refreshed = self.app._get_backends_info(force_refresh=True)
        self.assertEqual(probe_calls[0], 2)
        self.assertEqual(refreshed["search_backend"]["rust_version"], "0.3.2")

    def test_fastcore_build_endpoints_auto_stop_restart_cancel_lock_and_ui_markers(self):
        token = self.app.token
        # 1. Auth required on all fastcore endpoints
        self.assertEqual(self._request("/api/fastcore/status")[0], 401)
        self.assertEqual(self._request("/api/fastcore/build", method="POST", body={})[0], 401)
        self.assertEqual(self._request("/api/fastcore/stop", method="POST", body={})[0], 401)

        # Idle stop is a safe no-op
        code, idle_stop = self._request("/api/fastcore/stop", method="POST", body={}, token=token)
        self.assertEqual(code, 200)
        self.assertFalse(idle_stop["stopped"])
        self.assertFalse(idle_stop["running"])

        # Start MCP server first so we can verify auto-stop & auto-restart across all outcomes
        started_calls: list[Settings] = []

        def fake_start(settings, *, audit=False):
            checked = self.manager.validated(settings)
            started_calls.append(checked)
            self.active_listener = Listener(10000 + len(started_calls), 1, "20261202", checked, self.manager.auth_file(checked.url))
            return self.active_listener

        start_patch = patch.object(self.manager, "start", side_effect=fake_start)
        start_patch.start()
        self.addCleanup(start_patch.stop)

        self.assertEqual(self._request("/api/folders/add", method="POST", body={"path": str(self.proj_a)}, token=token)[0], 200)
        self.assertEqual(self._request("/api/apply", method="POST", body={}, token=token)[0], 200)
        self.assertIsNotNone(self.active_listener)
        expected_settings = self.active_listener.settings

        probe_ver = ["0.3.0"]
        self.app.probe_backends_callback = lambda: {
            "search_backend": {"backend": "rust", "mode": "auto", "rust_available": True, "rust_version": probe_ver[0]},
            "csharp_parser": {"backend": "tree-sitter", "mode": "auto", "rust_available": False, "tree_sitter_available": True},
            "unity_index": {"backend": "rust", "mode": "auto", "rust_available": True, "version": probe_ver[0]},
        }
        self.app._instance_backends_cache = None

        def _wait_fastcore_done(timeout: float = 3.0) -> dict:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                c, st = self._request("/api/fastcore/status", token=token)
                self.assertEqual(c, 200)
                if not st["running"]:
                    return st
                time.sleep(0.02)
            self.fail("FastCore build did not finish in time")

        # 2. Success flow: auto-stops server, blocks /api/apply & /api/stop during build, streams logs, refreshes probe, auto-restarts server
        in_build_evt = threading.Event()
        release_build_evt = threading.Event()
        observed_listener_during_build: list[object] = []
        observed_opts: list[dict] = []

        def ok_builder(opts, emit):
            observed_opts.append(dict(opts))
            observed_listener_during_build.append(self.active_listener)
            emit("==> Running Rust tests (cargo test)...")
            emit("==> Building _mcp_fastcore.pyd into .venv via maturin develop...")
            in_build_evt.set()
            release_build_evt.wait(timeout=3.0)
            probe_ver[0] = "0.3.1"
            emit("==> Verifying _mcp_fastcore import and active backends...")
            return {"ok": True, "exit_code": 0}

        self.app.build_fastcore_callback = ok_builder
        code, started = self._request("/api/fastcore/build", method="POST", body={"with_tests": True}, token=token)
        self.assertEqual(code, 200, started)
        self.assertTrue(started["running"])
        self.assertFalse(started["already_running"])
        self.assertTrue(in_build_evt.wait(timeout=2.0))

        # Server was stopped before build began
        self.assertEqual(observed_listener_during_build, [None])
        self.assertEqual(observed_opts, [{"with_tests": True, "with_csharp_ast": False}])

        # While building: status shows live phase/logs, duplicate build returns already_running, apply/stop are blocked
        code, live_st = self._request("/api/fastcore/status", token=token)
        self.assertEqual(code, 200)
        self.assertTrue(live_st["running"])
        self.assertTrue(live_st["server_was_running"])
        self.assertEqual(live_st["phase"], "building")
        self.assertTrue(any("maturin develop" in ln for ln in live_st["lines"]))

        code_dup, dup_res = self._request("/api/fastcore/build", method="POST", body={}, token=token)
        self.assertEqual(code_dup, 200)
        self.assertTrue(dup_res["already_running"])

        self.assertEqual(self._request("/api/apply", method="POST", body={}, token=token)[0], 400)
        self.assertEqual(self._request("/api/stop", method="POST", body={}, token=token)[0], 400)

        release_build_evt.set()
        done_st = _wait_fastcore_done()
        self.assertTrue(done_st["ok"])
        self.assertEqual(done_st["phase"], "done")
        self.assertEqual(done_st["exit_code"], 0)
        self.assertTrue(done_st["server_restarted"])
        self.assertIsNone(done_st["restart_error"])
        self.assertIn("0.3.1", done_st["summary"])
        self.assertIsNotNone(self.active_listener)
        self.assertEqual(len(started_calls), 1)
        self.assertEqual(started_calls[0], expected_settings)

        # /api/state reflects refreshed rust_version and fastcore_available
        code_state, state_after = self._request("/api/state", token=token)
        self.assertEqual(code_state, 200)
        self.assertTrue(state_after["fastcore_available"])
        self.assertEqual(state_after["search_backend"]["rust_version"], "0.3.1")

        # 3. Failure flow: error reported AND MCP server is still restarted automatically
        def fail_builder(_opts, emit):
            emit("error[E0425]: cannot find value `broken`")
            return {"ok": False, "exit_code": 101, "error": "Сборка завершилась с кодом 101: error[E0425]"}

        self.app.build_fastcore_callback = fail_builder
        code_f, _ = self._request("/api/fastcore/build", method="POST", body={"with_tests": True}, token=token)
        self.assertEqual(code_f, 200)
        fail_st = _wait_fastcore_done()
        self.assertFalse(fail_st["ok"])
        self.assertFalse(fail_st["cancelled"])
        self.assertEqual(fail_st["phase"], "error")
        self.assertEqual(fail_st["exit_code"], 101)
        self.assertIn("101", fail_st["error"])
        self.assertTrue(fail_st["server_restarted"])
        self.assertIsNotNone(self.active_listener)
        self.assertEqual(len(started_calls), 2)

        # 4. Cancel flow: /api/fastcore/stop terminates process and auto-restarts MCP server cleanly
        cancel_started = threading.Event()
        cancel_release = threading.Event()
        terminated: list[bool] = []

        class _FakeFastcoreProc:
            def poll(self):
                return None if not terminated else -15

            def terminate(self):
                terminated.append(True)
                cancel_release.set()

            def wait(self, timeout=None):
                return -15

            def kill(self):
                terminated.append(True)
                cancel_release.set()

        def cancellable_builder(_opts, emit):
            with self.app._fastcore_lock:
                self.app._fastcore_proc = _FakeFastcoreProc()
            emit("==> Building _mcp_fastcore.pyd...")
            cancel_started.set()
            cancel_release.wait(timeout=3.0)
            return {"ok": False, "cancelled": True, "exit_code": -15}

        self.app.build_fastcore_callback = cancellable_builder
        self.assertEqual(self._request("/api/fastcore/build", method="POST", body={}, token=token)[0], 200)
        self.assertTrue(cancel_started.wait(timeout=2.0))

        code_stop, stop_res = self._request("/api/fastcore/stop", method="POST", body={}, token=token)
        self.assertEqual(code_stop, 200, stop_res)
        self.assertTrue(stop_res["stopped"])
        self.assertTrue(terminated)

        canc_st = _wait_fastcore_done()
        self.assertTrue(canc_st["cancelled"])
        self.assertEqual(canc_st["phase"], "cancelled")
        self.assertIsNone(canc_st["error"])
        self.assertTrue(canc_st["server_restarted"])
        self.assertIsNotNone(self.active_listener)
        self.assertEqual(len(started_calls), 3)

        # 5. UI HTML includes FastCore controls, live log, and API routes
        html_code, html_body = self._request("/")
        self.assertEqual(html_code, 200)
        for marker in (
            "buildFastcoreBtn",
            "buildFastcoreBtnLabel",
            "fastcorePanel",
            "fastcoreBuildBtn",
            "fastcoreStopBtn",
            "fastcoreCopyLogBtn",
            "fastcoreToggleLogBtn",
            "fastcoreBanner",
            "fastcoreLogPre",
            "/api/fastcore/build",
            "/api/fastcore/status",
            "/api/fastcore/stop",
            "startFastcoreBuild",
            "stopFastcoreBuild",
            "renderFastcore",
        ):
            self.assertIn(marker, html_body)

    def test_fastcore_subprocess_runs_cargo_and_maturin_directly_without_powershell(self):
        import io
        import subprocess
        import launcher_server

        spawned_cmds: list[list[str]] = []
        spawned_envs: list[dict[str, str]] = []
        emitted: list[str] = []

        class _FakeStepProc:
            def __init__(self, out_bytes: bytes):
                self.stdout = io.BytesIO(out_bytes)
                self.returncode = 0
                self.pid = 42424

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

        def fake_popen(cmd, **kwargs):
            spawned_cmds.append(list(cmd))
            spawned_envs.append(dict(kwargs.get("env") or {}))
            if "test" in cmd:
                return _FakeStepProc(b"test result: ok. 5 passed; 0 failed\n")
            if "maturin" in cmd:
                return _FakeStepProc(b"Built wheel and installed _mcp_fastcore\n")
            return _FakeStepProc(b"fastcore: {'backend': 'rust'}\n")

        def fake_run(cmd, **kwargs):
            cp = subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if "toolchain" in cmd:
                cp.stdout = "stable-x86_64-pc-windows-gnu (default)\n"
            elif "sys.base_prefix" in " ".join(cmd):
                cp.stdout = str(self.base)
            return cp

        with self.app._fastcore_lock:
            self.app._fastcore_state["run_id"] = 77
            self.app._fastcore_state["cancelled"] = False

        with (
            patch.object(launcher_server.shutil, "which", side_effect=lambda name, path=None: f"C:/bin/{name}.exe" if name in ("cargo", "rustup") else None),
            patch.object(LauncherApp, "_has_msvc_build_tools", return_value=False),
            patch.object(launcher_server.subprocess, "run", side_effect=fake_run),
            patch.object(launcher_server.subprocess, "Popen", side_effect=fake_popen),
        ):
            outcome = self.app._execute_fastcore_subprocess(
                77,
                with_tests=True,
                with_csharp_ast=False,
                on_line=emitted.append,
            )

        self.assertTrue(outcome["ok"], outcome)
        self.assertEqual(outcome["exit_code"], 0)
        self.assertEqual(len(spawned_cmds), 3)
        # Must never spawn powershell.exe (avoids WinError 740 when PowerShell requires elevation)
        for cmd in spawned_cmds:
            self.assertFalse(any("powershell" in part.lower() for part in cmd), cmd)
        self.assertIn("test", spawned_cmds[0])
        self.assertIn("maturin", spawned_cmds[1])
        self.assertIn("--release", spawned_cmds[1])
        self.assertEqual(spawned_envs[0].get("RUSTUP_TOOLCHAIN"), "stable-x86_64-pc-windows-gnu")
        self.assertTrue(any("5 passed" in ln for ln in emitted))

    def test_security_headers_keep_alive_close_concurrent_browse_and_blob_open_tab(self):
        import http.client

        host, port = self.server.server_address[:2]
        token = self.app.token

        # 1. Security headers on HTML and JSON responses
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/")
            resp_html = conn.getresponse()
            html_body = resp_html.read().decode("utf-8")
            self.assertEqual(resp_html.status, 200)
            self.assertEqual(resp_html.getheader("X-Frame-Options"), "DENY")
            self.assertEqual(resp_html.getheader("Referrer-Policy"), "no-referrer")
            csp = resp_html.getheader("Content-Security-Policy") or ""
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertIn("base-uri 'none'", csp)

            # Same keep-alive connection serves an authenticated JSON request cleanly
            conn.request("GET", "/api/state", headers={"X-Panel-Token": token})
            resp_state = conn.getresponse()
            resp_state.read()
            self.assertEqual(resp_state.status, 200)
            self.assertEqual(resp_state.getheader("X-Frame-Options"), "DENY")
            self.assertEqual(resp_state.getheader("Referrer-Policy"), "no-referrer")
        finally:
            conn.close()

        # 2. HTTP/1.1 keep-alive closes connection when POST is rejected or has unread body
        for path, req_headers, body, expected_status in (
            ("/api/draft", {"Content-Type": "application/json"}, b'{"read_only": true}', 401),
            ("/api/ping", {"X-Panel-Token": token, "Content-Type": "text/plain"}, b"unused-body", 200),
            ("/api/draft", {"X-Panel-Token": token, "Transfer-Encoding": "chunked"}, b"0\r\n\r\n", 400),
        ):
            c = http.client.HTTPConnection(host, port, timeout=5)
            try:
                c.request("POST", path, body=body, headers=req_headers)
                r = c.getresponse()
                r.read()
                self.assertEqual(r.status, expected_status, path)
                self.assertEqual((r.getheader("Connection") or "").lower(), "close", path)
            finally:
                c.close()

        # 3. Concurrent browse_folder calls keep browse_active True until ALL dialogs close
        first_entered = threading.Event()
        second_entered = threading.Event()
        release_first = threading.Event()
        release_second = threading.Event()
        call_idx = [0]
        idx_lock = threading.Lock()

        def overlapping_browse(_initial):
            with idx_lock:
                call_idx[0] += 1
                mine = call_idx[0]
            if mine == 1:
                first_entered.set()
                release_first.wait(timeout=3.0)
                return None
            second_entered.set()
            release_second.wait(timeout=3.0)
            return None

        self.app.browse_callback = overlapping_browse
        t1 = threading.Thread(target=self.app.browse_folder)
        t2 = threading.Thread(target=self.app.browse_folder)
        t1.start()
        self.assertTrue(first_entered.wait(timeout=2.0))
        t2.start()
        self.assertTrue(second_entered.wait(timeout=2.0))
        self.assertTrue(self.app.browse_active)
        release_first.set()
        t1.join(timeout=2.0)
        # Second dialog is still open -> browse_active must remain True and prevent idle exit
        self.assertTrue(self.app.browse_active)
        self.assertFalse(self.app.should_exit(close_grace=0.0, idle_timeout=0.0))
        release_second.set()
        t2.join(timeout=2.0)
        self.assertFalse(self.app.browse_active)

        # 4. UI guards: browseInFlight disables double-click; Lightbox opens image via Blob without token in URL
        for marker in (
            "browseInFlight: false,",
            "if (ui.busy || ui.browseInFlight) return;",
            "cleanUrl.searchParams.delete('token')",
            "URL.createObjectURL(blob)",
            # 7 UX improvements: hover preview, screenshots gallery, quick compare, inline error, row hover actions, contextual Ctrl+F + localStorage prefs, deduped view_image/stats
            "thumbHoverPopover",
            "showThumbHover",
            "hideThumbHover",
            "log-gallery-grid",
            "log-gallery-card",
            "log-thumb-compare-btn",
            "openImageLightboxCompare",
            "extractShortErrorLine",
            "log-inline-err",
            "logContextMenu",
            "collectLogEntryFiles",
            "openLogContextMenu",
            "closeLogContextMenu",
            "ctxMenuCloseOnRightRelease",
            "ctxMenuRightDown",
            "ctxMenuSkipNextOpenUntil",
            "e.button === 0 && logContextMenuEl && !logContextMenuEl.hidden",
            "ctx-ext-badge",
            "UI_PREFS_STORAGE_KEY",
            "saveUiPrefs",
            "restoreUiPrefs",
            "ui.activeTab === 'logs'",
            "log-files-sep",
            "op-avg",
            "parentDirOf",
        ):
            self.assertIn(marker, html_body)
        self.assertNotIn("lightboxOpenTabBtn.href = info.url;", html_body)
