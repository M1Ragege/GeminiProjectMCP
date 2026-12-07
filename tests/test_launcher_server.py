import json
import os
from pathlib import Path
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
            'data-log-filter="search"',
            "log-act-main",
        ):
            self.assertIn(marker, html)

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
        }
        log_path.write_text(json.dumps(sample, ensure_ascii=False) + "\n", encoding="utf-8")
        code, res = self._request("/api/logs?after=0&limit=10", token=self.app.token)
        self.assertEqual(code, 200)
        entry = res["entries"][0]
        self.assertEqual(entry["error_code"], "missing_name")
        self.assertEqual(entry["retry_of"], 9)
        self.assertEqual(entry["projects"], ["Lesorub"])
        self.assertEqual(entry["timings_ms"]["unity"], 25.0)
        self.assertIn("read_file", entry["ops"])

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
            },
        )

        code, stats = self._request("/api/telemetry-stats?last_n=100&since_hours=24", token=token)
        self.assertEqual(code, 200)
        self.assertEqual(stats["source"], "telemetry")
        self.assertEqual(stats["analyzed"], 3)
        self.assertEqual(stats["error_count"], 1)
        self.assertEqual(stats["wasted_turns"]["retry_calls"], 1)
        self.assertEqual(stats["top_ops_by_time"][0]["op"], "unity:execute_code")
        self.assertEqual(stats["top_error_codes"][0]["code"], "missing_name")
        self.assertIn("p50", stats["duration_ms"]["run_code"])
        self.assertIn("p90", stats["duration_ms"]["run_code"])

        # Filter by project
        code, proj_stats = self._request("/api/telemetry-stats?project=Lesorub", token=token)
        self.assertEqual(code, 200)
        self.assertEqual(proj_stats["analyzed"], 2)
        self.assertEqual(proj_stats["error_rate_pct"], 50.0)

        # Verify UI markers
        status, html = self._request("/")
        self.assertEqual(status, 200)
        for marker in (
            "telemetrySummaryBar",
            "/api/telemetry-stats",
            "renderTelemetrySummary",
            "tel-kpi-grid",
            "data-tel-range",
            "data-tel-search",
            "notifySoundToggle",
            "notifyStyleSelect",
            "patch.notify_sound !== undefined",
            "patch.notify_style !== undefined",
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
        with patch.object(self.manager, "status", return_value=Status(None, False, True, True, linked_accounts=3)):
            code, state = self._request("/api/state", token=self.app.token)
        self.assertEqual(code, 200)
        self.assertEqual(state["server"]["linked_accounts"], 3)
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
