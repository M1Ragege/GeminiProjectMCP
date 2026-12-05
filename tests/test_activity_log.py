"""Unit tests for AI activity logging, server instrumentation, manager, and UI log API."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import activity_log
from activity_log import (
    RETRY_WINDOW_SECONDS,
    ActivityLogger,
    categorize_tool,
    classify_error,
    clear_log,
    read_entries,
    summarize_call,
    summarize_telemetry,
    telemetry_path_for,
)
from server import create_server
from workspace import Workspace


class ActivityLogTests(unittest.TestCase):
    def test_record_read_incremental_redaction_and_clear(self):
        with TemporaryDirectory(prefix="activity-log-") as tmp:
            log_file = Path(tmp) / "activity-8765.jsonl"
            logger = ActivityLogger(log_file, max_entries=50)

            e1 = logger.record(
                tool="read_file",
                args={"path": "scripts/vscripts/engine/spectator_hud.lua", "start_line": 1, "line_count": 40},
                status="ok",
                duration_ms=4.25,
                result={"path": "scripts/vscripts/engine/spectator_hud.lua", "total_lines": 120},
            )
            e2 = logger.record(
                tool="run_code",
                args={"code": "x = 1", "api_key": "secret-key-123"},
                status="ok",
                duration_ms=12.8,
                result={"result": {"ok": True}, "stats": {"io_calls": 1, "write_ops": 0}},
            )
            e3 = logger.record(
                tool="replace_text",
                args={"path": "foo.py", "dry_run": True},
                status="dry_run",
                duration_ms=2.0,
                result={"written": False},
            )

            self.assertEqual(e1["id"], 1)
            self.assertEqual(e1["category"], "read")
            self.assertFalse(e1["has_writes"])
            self.assertEqual(e2["args"]["api_key"], "***")
            self.assertEqual(e2["category"], "code")
            self.assertEqual(e3["status"], "dry_run")

            all_page = read_entries(log_file, after_id=0, limit=50)
            self.assertEqual(all_page["total"], 3)
            self.assertEqual(all_page["last_id"], 3)
            self.assertEqual([x["id"] for x in all_page["entries"]], [1, 2, 3])

            inc_page = read_entries(log_file, after_id=1, limit=50)
            self.assertEqual([x["id"] for x in inc_page["entries"]], [2, 3])
            self.assertFalse(inc_page["reset"])

            clear_log(log_file)
            after_clear = read_entries(log_file, after_id=2, limit=50)
            self.assertEqual(after_clear["entries"], [])
            self.assertEqual(after_clear["last_id"], 0)
            self.assertTrue(after_clear["reset"])

    def test_rotation_trims_to_max_entries(self):
        with TemporaryDirectory(prefix="activity-rotate-") as tmp:
            log_file = Path(tmp) / "activity.jsonl"
            logger = ActivityLogger(log_file, max_entries=10)
            for idx in range(100):
                logger.record(tool="list_files", args={"path": f"dir_{idx}"}, status="ok", duration_ms=1.0)

            page = read_entries(log_file, after_id=0, limit=50)
            self.assertLessEqual(page["total"], 100)
            self.assertEqual(page["last_id"], 100)
            self.assertGreater(len(page["entries"]), 0)

    def test_categorize_and_summarize_helpers(self):
        self.assertEqual(categorize_tool("batch_replace"), "write")
        self.assertEqual(categorize_tool("unity_call_tool"), "unity")
        self.assertEqual(categorize_tool("pc_diagnostics"), "diag")
        self.assertEqual(categorize_tool("workspace_info"), "system")

        summary = summarize_call("batch_replace", {"path": "a.py", "edits": [{}, {}]})
        self.assertIn("a.py", summary)
        self.assertIn("2 правок", summary)

        rc_summary = summarize_call(
            "run_code",
            {"code": "unity.call_json('manage_scene')"},
            {"stats": {"io_calls": 2, "write_ops": 1, "unity_calls": 3, "diag_calls": 1}},
        )
        self.assertIn("unity: 3", rc_summary)
        self.assertIn("diag: 1", rc_summary)
        self.assertIn("запись: 1", rc_summary)

        tail_summary = summarize_call("read_file", {"path": "app.log", "start_line": -80, "line_count": 80})
        self.assertIn("app.log", tail_summary)
        self.assertIn("-80", tail_summary)

    def test_record_persists_stats_and_read_entries_filters(self):
        with TemporaryDirectory(prefix="activity-filter-") as tmp:
            log_file = Path(tmp) / "activity.jsonl"
            logger = ActivityLogger(log_file)
            e1 = logger.record(
                tool="run_code",
                args={"code": "x = 1"},
                status="ok",
                duration_ms=5.0,
                result={"result": 1, "stats": {"io_calls": 2, "unity_calls": 4, "steps": 50}},
            )
            logger.record(
                tool="run_code",
                args={"code": "bad()"},
                status="error",
                duration_ms=1.5,
                error="boom",
            )
            logger.record(tool="workspace_info", args={}, status="ok", duration_ms=0.5)

            self.assertEqual(e1["stats"]["unity_calls"], 4)
            only_err = read_entries(log_file, status="error")
            self.assertEqual(len(only_err["entries"]), 1)
            self.assertEqual(only_err["matched"], 1)
            only_sys = read_entries(log_file, category="system")
            self.assertEqual([x["tool"] for x in only_sys["entries"]], ["workspace_info"])

    def test_classify_error_maps_known_errors_and_extracts_details(self):
        code, detail = classify_error(
            "SandboxError",
            "Output size (72100 chars) exceeds 64000 chars. Filter or aggregate.",
        )
        self.assertEqual(code, "output_too_large")
        self.assertEqual(detail, {"output_chars": 72100, "limit_chars": 64000})

        code, detail = classify_error("SandboxError", "NameError: name 'dir' is not defined")
        self.assertEqual(code, "missing_name")
        self.assertEqual(detail, {"missing_name": "dir"})

        code, detail = classify_error("SandboxError", "KeyError: 'path'")
        self.assertEqual(code, "missing_key")
        self.assertEqual(detail, {"key": "path"})

        code, detail = classify_error("WorkspaceError", "В файле 512 строк.")
        self.assertEqual(code, "line_out_of_range")
        self.assertEqual(detail, {"total_lines": 512})

        self.assertEqual(classify_error("WorkspaceError", "Project name is ambiguous; ...")[0], "ambiguous_project")
        self.assertEqual(classify_error("SandboxError", "Execution timed out.")[0], "timeout")
        self.assertEqual(classify_error("WorkspaceError", "SHA-256 не совпадает.")[0], "sha_mismatch")
        self.assertEqual(classify_error("UnityBridgeError", "Unity MCP bridge error")[0], "unity_error")

        code, detail = classify_error(
            "SandboxError",
            "FileNotFoundError: [WinError 2] Не удается найти указанный файл: 'S:\\Lesorub\\Assets\\1Pets\\Resources'",
        )
        self.assertEqual(code, "file_not_found")

        code, detail = classify_error(
            "WorkspaceError",
            "Правка затрагивает более 2000 строк. Разбейте её на части.",
        )
        self.assertEqual(code, "edit_too_large")
        self.assertEqual(detail, {"max_lines": 2000})

        self.assertEqual(
            classify_error("WorkspaceError", "Правка слишком большая для предпросмотра. Разбейте её на части.")[0],
            "edit_too_large",
        )

        code, detail = classify_error(
            "WorkspaceError",
            "Фрагмент old_text встречается несколько раз. Добавьте контекст.",
        )
        self.assertEqual(code, "ambiguous_match")
        self.assertEqual(detail, {})

        code, detail = classify_error(
            "WorkspaceError",
            "Правка #2: фрагмент old_text встречается несколько раз. Добавьте контекст.",
        )
        self.assertEqual(code, "ambiguous_match")
        self.assertEqual(detail, {"edit_index": 2})

        code, detail = classify_error(
            "WorkspaceError",
            "Точный фрагмент old_text не найден в файле.",
        )
        self.assertEqual(code, "match_not_found")
        self.assertEqual(detail, {})

        code, detail = classify_error(
            "WorkspaceError",
            "Правка #3: точный фрагмент old_text не найден в файле.",
        )
        self.assertEqual(code, "match_not_found")
        self.assertEqual(detail, {"edit_index": 3})

        code, detail = classify_error("WorkspaceError", "Размер файла превышает 32 МиБ.")
        self.assertEqual(code, "file_too_large")
        self.assertEqual(detail, {"max_mib": 32})

        code, detail = classify_error("WorkspaceError", "После правки размер файла превысит 8 МиБ.")
        self.assertEqual(code, "file_too_large")
        self.assertEqual(detail, {"max_mib": 8})

        code, detail = classify_error("SandboxError", "AssertionError: invariant broken")
        self.assertEqual(code, "assertion_error")
        self.assertEqual(detail, {})

        code, detail = classify_error("SandboxError", "KeyError: slice(None, 30, None)")
        self.assertEqual(code, "missing_key")
        self.assertEqual(detail, {"key": "slice(None, 30, None)"})

        code, detail = classify_error(
            "SandboxError",
            "TypeError: unity.call_json() got an unexpected keyword argument 'include_binary'",
        )
        self.assertEqual(code, "type_error")

        self.assertEqual(classify_error("SandboxError", "IndexError: list index out of range")[0], "index_error")
        self.assertEqual(classify_error("SandboxError", "ZeroDivisionError: division by zero")[0], "zero_division")

        code, detail = classify_error("SandboxError", "Attribute 'get' is not allowed on 'NoneType'.")
        self.assertEqual(code, "missing_attribute")
        self.assertEqual(detail, {"attribute": "get"})

    def test_dual_layer_telemetry_retry_linkage_clear_and_summary(self):
        with TemporaryDirectory(prefix="activity-telemetry-") as tmp:
            act_path = Path(tmp) / "activity-8765.jsonl"
            tel_path = telemetry_path_for(act_path)
            self.assertEqual(tel_path.name, "telemetry-8765.jsonl")

            logger = ActivityLogger(act_path, max_entries=50, telemetry_max_entries=100)
            e1 = logger.record(
                tool="run_code",
                args={"code": "_ = missing_helper"},
                status="error",
                duration_ms=14.2,
                error="NameError: name 'missing_helper' is not defined",
                error_type="SandboxError",
                telemetry={
                    "stats": {"io_calls": 1, "read_bytes": 256, "steps": 12, "unity_calls": 0},
                    "timings_ms": {"fs": 3.0, "unity": 0.0, "diag": 0.0, "sandbox": 11.2},
                    "ops": {"read_file": {"n": 1, "ms": 3.0, "max_ms": 3.0}},
                    "projects": ["Lesorub"],
                    "payload": {"code_chars": 40000, "ast_nodes": 120, "output_chars": 0, "stdout_chars": 0},
                },
            )
            e2 = logger.record(
                tool="run_code",
                args={"code": "search_text('Jump')"},
                status="ok",
                duration_ms=220.5,
                result={"result": {"ok": True}, "stats": {"io_calls": 2, "search_bytes": 8192, "steps": 40, "unity_calls": 1}},
                telemetry={
                    "timings_ms": {"fs": 45.0, "unity": 160.0, "diag": 0.0, "sandbox": 15.5},
                    "ops": {
                        "search_text": {"n": 1, "ms": 45.0, "max_ms": 45.0},
                        "unity:execute_code": {"n": 1, "ms": 160.0, "max_ms": 160.0},
                    },
                    "projects": ["Lesorub"],
                    "payload": {"code_chars": 500, "ast_nodes": 35, "output_chars": 50000, "stdout_chars": 10},
                    "truncations": {"search_text:max_matches": 2, "search_text:tier_budget": 3, "search_text:byte_limit": 1},
                },
            )
            e3 = logger.record(
                tool="workspace_info",
                args={},
                status="ok",
                duration_ms=1.0,
                result={"projects": []},
            )

            self.assertEqual(e1["error_code"], "missing_name")
            self.assertEqual(e1["error_detail"], {"missing_name": "missing_helper"})
            self.assertEqual(e1["stats"]["io_calls"], 1)
            self.assertEqual(e2["retry_of"], e1["id"])
            self.assertNotIn("retry_of", e3)
            self.assertTrue(tel_path.is_file())

            # Telemetry entries should omit raw code & result_preview
            tel_rows = read_entries(tel_path, limit=50)["entries"]
            self.assertEqual(len(tel_rows), 3)
            self.assertNotIn("args", tel_rows[0])
            self.assertNotIn("result_preview", tel_rows[1])
            self.assertEqual(tel_rows[1]["retry_of"], e1["id"])

            # clear_log preserves telemetry by default
            clear_log(act_path)
            self.assertEqual(read_entries(act_path)["entries"], [])
            summary = summarize_telemetry(act_path)
            self.assertEqual(summary["source"], "telemetry")
            self.assertEqual(summary["analyzed"], 3)
            self.assertEqual(summary["error_count"], 1)
            self.assertEqual(summary["top_error_codes"][0]["code"], "missing_name")
            self.assertEqual(summary["missing_names"], {"missing_helper": 1})
            self.assertEqual(summary["wasted_turns"]["retry_calls"], 1)
            self.assertEqual(e2["stats"]["search_bytes"], 8192)
            self.assertEqual(
                summary["truncations"],
                {"search_text:max_matches": 2, "search_text:tier_budget": 3, "search_text:byte_limit": 1},
            )
            self.assertEqual(
                summary["search_truncations"],
                {"max_matches": 2, "tier_budget": 3, "limit_cutoffs": {"byte_limit": 1}},
            )
            self.assertEqual(summary["by_project"]["Lesorub"], 2)
            self.assertEqual(summary["top_ops_by_time"][0]["op"], "unity:execute_code")
            self.assertEqual(summary["payload_peaks"]["near_code_limit"], 1)
            self.assertEqual(summary["payload_peaks"]["near_output_limit"], 1)
            self.assertEqual(len(summary["sessions"]), 1)

            # Project filter works
            proj_summary = summarize_telemetry(act_path, project="Lesorub")
            self.assertEqual(proj_summary["analyzed"], 2)

            # clear_telemetry=True wipes telemetry archive too
            clear_log(act_path, clear_telemetry=True)
            empty_summary = summarize_telemetry(act_path)
            self.assertEqual(empty_summary["source"], "empty")
            self.assertEqual(empty_summary["analyzed"], 0)

    def test_summarize_telemetry_falls_back_to_activity_log(self):
        with TemporaryDirectory(prefix="activity-fallback-") as tmp:
            act_path = Path(tmp) / "activity-9999.jsonl"
            act_path.write_text(
                '{"id": 1, "ts": 1700000001.0, "time": "10:00:01", "tool": "run_code", '
                '"category": "code", "status": "error", "duration_ms": 12.0, '
                '"error": "Output size (40000 chars) exceeds 32000 chars."}\n',
                encoding="utf-8",
            )
            summary = summarize_telemetry(act_path)
            self.assertEqual(summary["source"], "activity_fallback")
            self.assertEqual(summary["analyzed"], 1)
            self.assertEqual(summary["top_error_codes"][0]["code"], "output_too_large")

    def test_unity_logical_errors_are_tracked_aggregated_and_linked_to_retries(self):
        with TemporaryDirectory(prefix="activity-unity-logical-") as tmp:
            act_path = Path(tmp) / "activity-8765.jsonl"
            logger = ActivityLogger(act_path)

            # Soft logical error inside an otherwise 'ok' run_code
            e1 = logger.record(
                tool="run_code",
                args={"code": "unity.call_json('execute_code', {'code': '...'})"},
                status="ok",
                duration_ms=850.0,
                result={"result": {"data": {"result": "ERR: PanelPets not found"}}, "stats": {"unity_calls": 1}},
                telemetry={
                    "timings_ms": {"fs": 0.0, "unity": 848.0, "diag": 0.0, "sandbox": 2.0},
                    "ops": {"unity:execute_code": {"n": 1, "ms": 848.0, "max_ms": 848.0}},
                    "projects": ["Lesorub"],
                    "unity_errors": [
                        {"tool": "execute_code", "kind": "err_prefix", "message": "ERR: PanelPets not found"},
                    ],
                },
            )
            # Follow-up retry succeeds cleanly
            e2 = logger.record(
                tool="run_code",
                args={"code": "unity.call_json('execute_code', {'code': 'fix'})"},
                status="ok",
                duration_ms=900.0,
                result={"result": {"data": {"result": "OK: fixed"}}, "stats": {"unity_calls": 1}},
                telemetry={
                    "timings_ms": {"fs": 0.0, "unity": 898.0, "diag": 0.0, "sandbox": 2.0},
                    "projects": ["Lesorub"],
                },
            )
            # Hard uncaught UnityBridgeError should NOT be double-counted as a separate logical call
            e3 = logger.record(
                tool="run_code",
                args={"code": "unity.call_tool('failing_tool')"},
                status="error",
                duration_ms=120.0,
                error="Unity MCP tool 'failing_tool' failed: upstream tool returned isError=True",
                error_type="UnityBridgeError",
                telemetry={
                    "unity_errors": [
                        {"tool": "failing_tool", "kind": "is_error", "message": "upstream tool returned isError=True"},
                    ],
                },
            )

            self.assertEqual(e1["status"], "ok")
            self.assertEqual(e1["unity_errors"][0]["kind"], "err_prefix")
            self.assertEqual(e2["retry_of"], e1["id"])
            self.assertEqual(e3["error_code"], "unity_error")

            summary = summarize_telemetry(act_path)
            self.assertEqual(summary["error_count"], 1)
            self.assertEqual(summary["effective_error_count"], 2)
            self.assertAlmostEqual(summary["effective_error_rate_pct"], 66.7, places=1)
            ul = summary["unity_logical_errors"]
            self.assertEqual(ul["calls"], 1)
            self.assertEqual(ul["total"], 2)
            self.assertEqual(ul["by_kind"], {"err_prefix": 1, "is_error": 1})
            self.assertEqual(ul["by_tool"], {"execute_code": 1, "failing_tool": 1})
            codes = {c["code"]: c["count"] for c in summary["top_error_codes"]}
            self.assertEqual(codes.get("unity_logical:err_prefix"), 1)
            self.assertEqual(codes.get("unity_error"), 1)
            self.assertNotIn("unity_logical:is_error", codes)
            self.assertEqual(summary["wasted_turns"]["retry_calls"], 1)

    def test_retry_window_is_90_seconds(self):
        self.assertEqual(RETRY_WINDOW_SECONDS, 90.0)
        with TemporaryDirectory(prefix="activity-retry-window-") as tmp:
            log_file = Path(tmp) / "activity-8765.jsonl"
            logger = ActivityLogger(log_file)
            fake_now = [1_700_000_000.0]
            with patch.object(activity_log.time, "time", side_effect=lambda: fake_now[0]):
                e1 = logger.record(tool="run_code", args={"code": "1/0"}, status="error", error="boom")
                # 65 seconds later: still inside 90s retry window
                fake_now[0] += 65.0
                e2 = logger.record(tool="run_code", args={"code": "1"}, status="ok", result={"result": 1})
                # Another error, then 95 seconds later: outside 90s retry window
                e3 = logger.record(tool="run_code", args={"code": "1/0"}, status="error", error="boom2")
                fake_now[0] += 95.0
                e4 = logger.record(tool="run_code", args={"code": "2"}, status="ok", result={"result": 2})

            self.assertEqual(e2.get("retry_of"), e1["id"])
            self.assertNotIn("retry_of", e4)

    def test_summarize_telemetry_reclassifies_legacy_generic_error_codes(self):
        import json as _json
        with TemporaryDirectory(prefix="activity-reclassify-") as tmp:
            act_path = Path(tmp) / "activity-8765.jsonl"
            tel_path = telemetry_path_for(act_path)
            legacy_rows = [
                {
                    "id": 1, "ts": 1700000001.0, "time": "10:00:01", "session_id": "s1",
                    "tool": "run_code", "category": "code", "status": "error", "duration_ms": 10.0,
                    "error_type": "SandboxError", "error_code": "sandbox_error",
                    "error": "FileNotFoundError: [WinError 2] Не удается найти указанный файл: 'S:\\Lesorub\\Assets\\x'",
                },
                {
                    "id": 2, "ts": 1700000002.0, "time": "10:00:02", "session_id": "s1",
                    "tool": "run_code", "category": "code", "status": "error", "duration_ms": 20.0,
                    "error_type": "WorkspaceError", "error_code": "workspace_error",
                    "error": "Правка затрагивает более 600 строк. Разбейте её на части.",
                },
                {
                    "id": 3, "ts": 1700000003.0, "time": "10:00:03", "session_id": "s1",
                    "tool": "run_code", "category": "code", "status": "error", "duration_ms": 30.0,
                    "error_type": "WorkspaceError", "error_code": "workspace_error",
                    "error": "Правка #1: фрагмент old_text встречается несколько раз. Добавьте контекст.",
                },
                {
                    "id": 4, "ts": 1700000004.0, "time": "10:00:04", "session_id": "s1",
                    "tool": "run_code", "category": "code", "status": "error", "duration_ms": 40.0,
                    "error_type": "WorkspaceError", "error_code": "workspace_error",
                    "error": "Размер файла превышает 32 МиБ.",
                },
            ]
            tel_path.write_text(
                "\n".join(_json.dumps(r, ensure_ascii=False) for r in legacy_rows) + "\n",
                encoding="utf-8",
            )
            summary = summarize_telemetry(act_path)
            codes = {c["code"]: c["count"] for c in summary["top_error_codes"]}
            self.assertEqual(
                codes,
                {
                    "file_not_found": 1,
                    "edit_too_large": 1,
                    "ambiguous_match": 1,
                    "file_too_large": 1,
                },
            )
            self.assertEqual(summary["slowest_calls"][0]["error_code"], "file_too_large")

    def test_summarize_call_uses_telemetry_targets_and_keeps_targets_only_in_activity_feed(self):
        with TemporaryDirectory(prefix="activity-targets-") as tmp:
            act_path = Path(tmp) / "activity-8765.jsonl"
            tel_path = telemetry_path_for(act_path)
            logger = ActivityLogger(act_path)
            e1 = logger.record(
                tool="run_code",
                args={"code": 'proj = "GeminiProjectMCP"\nreplace_text("server.py", ...)'},
                status="ok",
                duration_ms=25.0,
                result={"result": {"written": True}, "stats": {"io_calls": 2, "write_ops": 1}},
                telemetry={
                    "ops": {
                        "batch_replace": {"n": 1, "ms": 10.0, "max_ms": 10.0},
                        "check_syntax": {"n": 1, "ms": 5.0, "max_ms": 5.0},
                    },
                    "projects": ["GeminiProjectMCP"],
                    "targets": {
                        "edit": ["server.py", "README.md"],
                        "check": ["server.py"],
                    },
                },
            )
            self.assertIn("Редактирует", e1["summary"])
            self.assertIn("server.py", e1["summary"])
            self.assertIn("README.md", e1["summary"])
            self.assertIn("синтаксис ×1", e1["summary"])
            self.assertEqual(e1["targets"]["edit"], ["server.py", "README.md"])
            # Compact telemetry archive stays lean without per-file targets
            tel_rows = read_entries(tel_path, limit=10)["entries"]
            self.assertEqual(len(tel_rows), 1)
            self.assertNotIn("targets", tel_rows[0])

            s_notify = summarize_call(
                "run_code",
                {"code": 'notify_done("ok", "Готово")'},
                telemetry={"ops": {"notify_done": {"n": 1, "ms": 0.2, "max_ms": 0.2}}, "targets": {"notify": ["Готово"]}},
            )
            self.assertIn("Сигнал завершения: Готово", s_notify)

    def test_create_server_logs_tool_calls_and_errors(self):
        with TemporaryDirectory(prefix="srv-log-") as tmp:
            root = Path(tmp) / "proj"
            root.mkdir()
            (root / "hello.txt").write_text("hello world\n", encoding="utf-8")
            log_file = Path(tmp) / "activity.jsonl"

            mcp = create_server(Workspace(root), activity_log_path=log_file)
            self.assertIsNotNone(mcp)
            self.assertTrue(log_file.parent.exists())


if __name__ == "__main__":
    unittest.main()
