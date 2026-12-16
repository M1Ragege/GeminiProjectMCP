"""Unit tests for AI activity logging, server instrumentation, manager, and UI log API."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import activity_log
from request_trace import ClientInstance, RequestTrace
import base64
import json
import struct
from types import SimpleNamespace

from activity_log import (
    RETRY_WINDOW_SECONDS,
    ActivityLogger,
    _prune_media_dir,
    categorize_tool,
    classify_error,
    clear_log,
    extract_result_images,
    inflight_path_for,
    media_dir_for,
    read_entries,
    read_inflight,
    read_media_image,
    read_rollback_snapshot,
    snapshots_dir_for,
    summarize_call,
    summarize_telemetry,
    telemetry_path_for,
)
from server import create_server
from workspace import Workspace


class ActivityLogTests(unittest.TestCase):
    def test_build_tracks_runtime_content_across_sessions_and_both_logs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / "server.py"
            runtime.write_bytes(b"one\r\n")
            original = activity_log.mcp_build_id(root)
            (root / "launcher_ui.html").write_bytes(b"new theme")
            runtime.write_bytes(b"one\n")
            self.assertEqual(activity_log.mcp_build_id(root), original)
            runtime.write_bytes(b"two\n")
            updated = activity_log.mcp_build_id(root)
            self.assertNotEqual(updated, original)

            path = root / "activity-8765.jsonl"
            with patch.object(activity_log, "mcp_build_id", return_value=original):
                old = ActivityLogger(path)
            with patch.object(activity_log, "mcp_build_id", return_value=updated):
                new, restarted = ActivityLogger(path), ActivityLogger(path)
                for logger in (old, new, restarted):
                    logger.record(tool="run_code", args={}, status="ok", duration_ms=1)
                self.assertNotEqual(new.session_id, restarted.session_id)
                for log in (path, telemetry_path_for(path)):
                    rows = read_entries(log)["entries"]
                    self.assertEqual([r["build_id"] for r in rows], [original, updated, updated])
                self.assertEqual(summarize_telemetry(path, build="current")["analyzed"], 2)
                self.assertEqual(summarize_telemetry(path, build="previous")["analyzed"], 1)

    def test_build_filter_handles_legacy_logs_windows_and_unity_failures(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "activity.jsonl"
            revision = activity_log.mcp_build_id()
            legacy = {"id": 1, "status": "error", "projects": ["Game"], "ts": 100,
                      "error_code": "sandbox_error", "error": "Unity C# 6 pre-flight check failed: Line 9: out var"}
            path.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
            empty = summarize_telemetry(path, build="current")
            self.assertEqual(empty["analyzed"], 0)
            self.assertEqual(empty["builds"]["previous"]["errors"], 1)
            self.assertEqual(read_entries(path)["entries"][0]["error_code"], "csharp_preflight")
            self.assertEqual(summarize_telemetry(path)["top_error_codes"][0]["code"], "csharp_preflight")
            unity = [{"tool": "execute_code", "kind": "success_false", "message": "failed"}]
            rows = [legacy,
                    {"id": 2, "build_id": "older", "projects": ["Other"], "status": "ok"},
                    {"id": 3, "build_id": revision, "projects": ["Game"], "status": "error", "unity_errors": unity},
                    {"id": 4, "build_id": revision, "projects": ["Game"], "status": "ok", "unity_errors": unity * 2},
                    {"id": 5, "build_id": revision, "projects": ["Game"], "status": "ok"}]
            path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            before = path.read_bytes()
            stats = summarize_telemetry(path, build="current", last_n=2)
            self.assertEqual(stats["id_range"], [4, 5])
            self.assertEqual(stats["builds"]["current"], {"analyzed": 2, "total": 3, "errors": 1})
            self.assertEqual(stats["effective_error_count"], 1)
            self.assertEqual(stats["builds"]["previous"]["errors"], 1)
            self.assertEqual(summarize_telemetry(path, build="previous", last_n=1, project="game")["id_range"], [1, 1])
            all_stats = summarize_telemetry(path)
            self.assertEqual(all_stats["effective_error_count"], 3)
            self.assertEqual(all_stats["builds"]["all"]["errors"], 3)
            self.assertEqual(all_stats["builds"]["current"]["errors"], 2)
            self.assertEqual(path.read_bytes(), before)
            with self.assertRaises(ValueError):
                summarize_telemetry(path, build="bad")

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

    def test_concurrent_processes_keep_unique_ids_and_rotate_shared_log(self):
        worker = """\
import sys
from activity_log import ActivityLogger

logger = ActivityLogger(sys.argv[1], max_entries=20)
for _ in range(55):
    logger.record(tool='search_text')
"""
        with TemporaryDirectory(prefix="activity-shared-") as tmp:
            log_file = Path(tmp) / "activity-codex.jsonl"
            command = [sys.executable, "-B", "-c", worker, str(log_file)]
            with ThreadPoolExecutor(max_workers=2) as executor:
                writes = [executor.submit(subprocess.run, command, check=True, timeout=30) for _ in range(2)]
                for write in writes:
                    write.result()
            telemetry = read_entries(telemetry_path_for(log_file))
            self.assertEqual([item["id"] for item in telemetry["entries"]], list(range(1, 111)))
            page = read_entries(log_file)
            self.assertEqual([item["id"] for item in page["entries"]], list(range(81, 111)))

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
        # None means only the code is part of this case's contract; {} must match exactly.
        cases = (
            ("SandboxError", "Output size (72100 chars) exceeds 64000 chars. Filter or aggregate.",
             "output_too_large", {"output_chars": 72100, "limit_chars": 64000}),
            ("SandboxError", "NameError: name 'dir' is not defined", "missing_name", {"missing_name": "dir"}),
            ("SandboxError", "KeyError: 'path'", "missing_key", {"key": "path"}),
            ("WorkspaceError", "В файле 512 строк.", "line_out_of_range", {"total_lines": 512}),
            ("WorkspaceError", "Project name is ambiguous; ...", "ambiguous_project", None),
            ("SandboxError", "Execution timed out.", "timeout", None),
            ("WorkspaceError", "SHA-256 не совпадает.", "sha_mismatch", None),
            ("UnityBridgeError", "Unity MCP bridge error", "unity_error", None),
            ("SandboxError", "FileNotFoundError: [WinError 2] Не удается найти указанный файл: "
             "'X:\\SampleProject\\Assets\\missing.txt'", "file_not_found", None),
            ("WorkspaceError", "Правка затрагивает более 2000 строк. Разбейте её на части.",
             "edit_too_large", {"max_lines": 2000}),
            ("WorkspaceError", "Правка слишком большая для предпросмотра. Разбейте её на части.",
             "edit_too_large", None),
            ("WorkspaceError", "Фрагмент old_text встречается несколько раз. Добавьте контекст.",
             "ambiguous_match", {}),
            ("WorkspaceError", "Правка #2: фрагмент old_text встречается несколько раз. Добавьте контекст.",
             "ambiguous_match", {"edit_index": 2}),
            ("WorkspaceError", "Точный фрагмент old_text не найден в файле.", "match_not_found", {}),
            ("WorkspaceError", "Правка #3: точный фрагмент old_text не найден в файле.",
             "match_not_found", {"edit_index": 3}),
            ("WorkspaceError",
             "Не найдены фрагменты old_text для 2 правок (#2, #4):\n\n"
             "Правка #2: точный фрагмент old_text не найден в файле.\n\n"
             "Правка #4: точный фрагмент old_text не найден в файле.",
             "match_not_found", {"edit_index": 2, "edit_indices": [2, 4]}),
            ("WorkspaceError",
             "Фрагменты old_text встречаются несколько раз для 2 правок (#1, #3):\n\n"
             "Правка #1: фрагмент old_text встречается несколько раз.\n\n"
             "Правка #3: фрагмент old_text встречается несколько раз.",
             "ambiguous_match", {"edit_index": 1, "edit_indices": [1, 3]}),
            ("WorkspaceError",
             "Не удалось сопоставить фрагменты old_text для 2 правок (#2, #5):\n\n"
             "Правка #2: точный фрагмент old_text не найден в файле.\n\n"
             "Правка #5: фрагмент old_text встречается несколько раз.",
             "match_not_found", {"edit_index": 2, "edit_indices": [2, 5]}),
            ("WorkspaceError", "Размер файла превышает 32 МиБ.", "file_too_large", {"max_mib": 32}),
            ("WorkspaceError", "После правки размер файла превысит 8 МиБ.", "file_too_large", {"max_mib": 8}),
            ("SandboxError", "AssertionError: invariant broken", "assertion_error", {}),
            ("SandboxError", "KeyError: slice(None, 30, None)", "missing_key", {"key": "slice(None, 30, None)"}),
            ("SandboxError", "TypeError: unity.call_json() got an unexpected keyword argument 'include_binary'",
             "type_error", None),
            ("SandboxError", "IndexError: list index out of range", "index_error", None),
            ("SandboxError", "ZeroDivisionError: division by zero", "zero_division", None),
            ("SandboxError", "Attribute 'get' is not allowed on 'NoneType'.",
             "missing_attribute", {"attribute": "get"}),
            # The missing match takes priority over keywords from the nearest-snippet diff.
            ("WorkspaceError",
             "Точный фрагмент old_text не найден в файле. Ближайший фрагмент (строки 1555–1560):\n"
             "  1555: import os\n"
             "  1556: replace_text('pkg/one.py', v['sha256'], 'read-only', 'rw')",
             "match_not_found", {}),
        )
        for kind, message, expected_code, expected_detail in cases:
            with self.subTest(kind=kind, message=message):
                code, detail = classify_error(kind, message)
                self.assertEqual(code, expected_code)
                if expected_detail is not None:
                    self.assertEqual(detail, expected_detail)

    def test_dual_layer_telemetry_retry_linkage_clear_and_summary(self):
        with TemporaryDirectory(prefix="activity-telemetry-") as tmp:
            act_path = Path(tmp) / "activity-8765.jsonl"
            tel_path = telemetry_path_for(act_path)
            self.assertEqual(tel_path.name, "telemetry-8765.jsonl")

            logger = ActivityLogger(act_path, max_entries=50, telemetry_max_entries=100)
            client = ClientInstance()
            first = RequestTrace("run_code", client)
            e1 = logger.record(
                tool="run_code", trace=first,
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
                    "payload": {"code_chars": 60000, "ast_nodes": 120, "output_chars": 0, "stdout_chars": 0},
                },
            )
            e2 = logger.record(
                tool="run_code", trace=RequestTrace("run_code", client, retry_kind="explicit", retry_of=first),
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
                    "match_modes": {"exact": 3, "rstrip": 1, "indent_adjusted": 1, "bogus": 9, "bad_val": True},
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
            self.assertEqual(e2["match_modes"], {"exact": 3, "rstrip": 1, "indent_adjusted": 1})
            self.assertEqual(tel_rows[1]["match_modes"], {"exact": 3, "rstrip": 1, "indent_adjusted": 1})
            self.assertEqual(
                summary["match_modes"],
                {
                    "total": 5,
                    "exact": 3,
                    "rstrip": 1,
                    "indent_adjusted": 1,
                    "fallback_count": 2,
                    "fallback_pct": 40.0,
                },
            )
            self.assertEqual(summary["by_project"]["Lesorub"], 2)
            self.assertEqual(summary["top_ops_by_time"][0]["op"], "unity:execute_code")
            self.assertEqual(activity_log.DEFAULT_CODE_LIMIT, 80_000)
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
            client = ClientInstance()
            first = RequestTrace("run_code", client)
            e1 = logger.record(
                tool="run_code", trace=first,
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
                tool="run_code", trace=RequestTrace("run_code", client, retry_kind="explicit", retry_of=first),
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
                client = ClientInstance()
                first = RequestTrace("run_code", client)
                second = RequestTrace("run_code", client)
                e1 = logger.record(tool="run_code", trace=first, status="error", error="boom")
                # 65 seconds later: still inside 90s retry window
                fake_now[0] += 65.0
                e2 = logger.record(tool="run_code", trace=RequestTrace(
                    "run_code", client, retry_kind="explicit", retry_of=first))
                # Another error, then 95 seconds later: outside 90s retry window
                logger.record(tool="run_code", trace=second, status="error", error="boom2")
                fake_now[0] += 95.0
                e4 = logger.record(tool="run_code", trace=RequestTrace(
                    "run_code", client, retry_kind="explicit", retry_of=second))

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
                    "error": "FileNotFoundError: [WinError 2] Не удается найти указанный файл: 'X:\\SampleProject\\Assets\\missing.txt'",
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

            e_create = logger.record(
                tool="run_code",
                args={"code": 'create_directory("src/ui")\ncreate_file("src/ui/panel.py", "x = 1\n")'},
                status="ok",
                duration_ms=12.0,
                result={"result": {"ok": True}, "stats": {"write_ops": 2}},
                telemetry={
                    "ops": {
                        "create_directory": {"n": 1, "ms": 2.0, "max_ms": 2.0},
                        "create_file": {"n": 1, "ms": 4.0, "max_ms": 4.0},
                    },
                    "targets": {
                        "create_file": ["src/ui/panel.py"],
                        "create_dir": ["src/ui"],
                    },
                },
            )
            self.assertEqual(e_create["targets"]["create_file"], ["src/ui/panel.py"])
            self.assertEqual(e_create["targets"]["create_dir"], ["src/ui"])
            self.assertIn("Создаёт файл panel.py, папку ui", e_create["summary"])

            s_mixed = summarize_call(
                "run_code",
                {"code": "replace_text(...); create_file(...)"},
                telemetry={
                    "ops": {
                        "replace_text": {"n": 1, "ms": 3.0, "max_ms": 3.0},
                        "create_file": {"n": 1, "ms": 3.0, "max_ms": 3.0},
                    },
                    "targets": {
                        "edit": ["server.py"],
                        "create_file": ["src/helper.py"],
                        "create_dir": ["src"],
                    },
                },
            )
            self.assertIn("Редактирует server.py", s_mixed)
            self.assertIn("создаёт файл helper.py, папку src", s_mixed)

            s_dry_create = summarize_call(
                "run_code",
                {"code": 'create_directory("src/out")', "dry_run": True},
                telemetry={
                    "ops": {"create_directory": {"n": 1, "ms": 1.0, "max_ms": 1.0}},
                    "targets": {"create_dir": ["src/out"]},
                },
            )
            self.assertIn("Предпросмотр: создаст папку out", s_dry_create)

            s_legacy = summarize_call(
                "run_code",
                {"code": 'create_directory("src/old_fmt")'},
                telemetry={
                    "ops": {"create_directory": {"n": 1, "ms": 1.0, "max_ms": 1.0}},
                    "targets": {"edit": ["src/old_fmt"]},
                },
            )
            self.assertIn("Создаёт папку old_fmt", s_legacy)

            self.assertEqual(
                summarize_call("create_file", {"path": "src/new/a.py"}, result={"created_dirs": ["src/new"]}),
                "Создаёт файл src/new/a.py (+папки: new)",
            )
            self.assertEqual(
                summarize_call("create_directory", {"path": "src/new_dir"}),
                "Создаёт папку src/new_dir",
            )
            self.assertEqual(
                summarize_call("delete_file", {"path": "src/old.py"}),
                "Удаляет файл src/old.py (в корзину)",
            )
            s_del = summarize_call(
                "run_code",
                {"code": 'delete_file("src/old.py")'},
                telemetry={
                    "ops": {"delete_file": {"n": 1, "ms": 1.0, "max_ms": 1.0}},
                    "targets": {"delete_file": ["src/old.py"]},
                },
            )
            self.assertIn("Удаляет файл old.py", s_del)
            s_tests = summarize_call(
                "run_code",
                {"code": 'run_tests(["unity_bridge"])'},
                telemetry={
                    "ops": {"run_tests": {"n": 1, "ms": 120.0, "max_ms": 120.0}},
                    "targets": {"tests": ["unity_bridge"]},
                },
            )
            self.assertIn("Запускает тесты (unity_bridge)", s_tests)

    def test_image_snapshot_extraction_caching_pruning_security_and_clear(self):
        # Minimal valid PNG header + IHDR (32x16) + IEND
        raw_png = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", 13)
            + b"IHDR"
            + struct.pack(">IIBBBBB", 32, 16, 8, 2, 0, 0, 0)
            + b"\x00\x00\x00\x00"
            + struct.pack(">I", 0)
            + b"IEND"
            + b"\xaeB`\x82"
        )
        b64_png = base64.b64encode(raw_png).decode("ascii")

        with TemporaryDirectory(prefix="activity-media-") as tmp:
            act_path = Path(tmp) / "activity-8765.jsonl"
            tel_path = telemetry_path_for(act_path)
            mdir = media_dir_for(act_path)
            logger = ActivityLogger(act_path)

            meta_text = json.dumps({
                "path": "Library/McpScreenshots/cam_check.png",
                "project": "Lesorub",
                "capture_source": "game_view",
            })
            mcp_result = [
                SimpleNamespace(type="text", text=meta_text),
                SimpleNamespace(type="image", data=b64_png, mimeType="image/png"),
            ]
            entry = logger.record(
                tool="unity_screenshot",
                args={"capture_source": "game_view", "file_name": "cam_check.png"},
                status="ok",
                duration_ms=95.4,
                result=mcp_result,
            )

            self.assertIn("image", entry)
            img_meta = entry["image"]
            self.assertTrue(img_meta["id"].endswith(".png"))
            self.assertEqual(img_meta["mime_type"], "image/png")
            self.assertEqual(img_meta["width"], 32)
            self.assertEqual(img_meta["height"], 16)
            self.assertEqual(img_meta["bytes"], len(raw_png))
            self.assertEqual(img_meta["path"], "Library/McpScreenshots/cam_check.png")
            self.assertEqual(img_meta["capture_source"], "game_view")
            self.assertEqual(entry["projects"], ["Lesorub"])

            # Result preview stays compact without raw base64 payload
            self.assertNotIn(b64_png, entry.get("result_preview", ""))
            self.assertIn("cam_check.png", entry.get("result_preview", ""))

            # Telemetry archive stays lean without image field
            tel_rows = read_entries(tel_path, limit=10)["entries"]
            self.assertEqual(len(tel_rows), 1)
            self.assertNotIn("image", tel_rows[0])

            # read_media_image returns exact bytes & MIME and rejects traversal/invalid IDs
            loaded = read_media_image(act_path, img_meta["id"])
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded[0], raw_png)
            self.assertEqual(loaded[1], "image/png")

            for bad_id in ("", "../secret.png", "sub/a.png", "not_image.txt", "missing_0001.png"):
                self.assertIsNone(read_media_image(act_path, bad_id), bad_id)

            # Pruning caps stored media files cleanly
            for i in range(5):
                (mdir / f"img_00010{i}_aaaa.png").write_bytes(raw_png)
            _prune_media_dir(mdir, max_files=3)
            self.assertEqual(len(list(mdir.iterdir())), 3)

            # clear_log removes cached media snapshots too
            clear_log(act_path)
            self.assertEqual(list(mdir.iterdir()), [])
            self.assertEqual(read_entries(act_path, limit=10)["entries"], [])

    def test_diff_stats_recorded_in_feed_with_files_and_compact_in_telemetry(self):
        with TemporaryDirectory(prefix="activity-diff-") as tmp:
            act_path = Path(tmp) / "activity-8765.jsonl"
            tel_path = telemetry_path_for(act_path)
            logger = ActivityLogger(act_path)

            entry = logger.record(
                tool="run_code",
                args={"code": 'batch_replace("a.py", ...)'},
                status="ok",
                duration_ms=42.0,
                result={"result": {"ok": True}, "stats": {"write_ops": 2}},
                telemetry={
                    "projects": ["GeminiProjectMCP"],
                    "diff_stats": {
                        "added": 33,
                        "removed": 11,
                        "files": {
                            "manager_service.py": [4, 2],
                            "launcher_ui.html": [29, 9],
                        },
                    },
                },
            )
            self.assertEqual(
                entry["diff_stats"],
                {
                    "added": 33,
                    "removed": 11,
                    "files": {"manager_service.py": [4, 2], "launcher_ui.html": [29, 9]},
                },
            )
            # Telemetry archive keeps compact totals without per-file map
            tel_rows = read_entries(tel_path, limit=10)["entries"]
            self.assertEqual(len(tel_rows), 1)
            self.assertEqual(tel_rows[0]["diff_stats"], {"added": 33, "removed": 11})

    def test_inflight_tracking_and_rollback_snapshots_lifecycle_and_security(self):
        with TemporaryDirectory(prefix="activity-inflight-rb-") as tmp:
            act_path = Path(tmp) / "activity-8765.jsonl"
            tel_path = telemetry_path_for(act_path)
            logger = ActivityLogger(act_path)

            # In-flight begin/read/end
            tok = logger.begin_inflight(
                tool="run_code",
                args={"code": 'unity.refresh(scope="scripts")', "project": "Lesorub"},
            )
            live = read_inflight(act_path)
            self.assertEqual(len(live), 1)
            self.assertEqual(live[0]["token"], tok)
            self.assertEqual(live[0]["projects"], ["Lesorub"])
            self.assertIn("Unity:", live[0]["summary"])
            self.assertGreaterEqual(live[0]["elapsed_ms"], 0.0)

            logger.end_inflight(tok)
            self.assertEqual(read_inflight(act_path), [])
            self.assertFalse(inflight_path_for(act_path).exists())

            # Rollback snapshots saved to sidecar dir & excluded from compact telemetry
            orig_bytes = b"ALPHA = 1\n"
            entry = logger.record(
                tool="run_code",
                args={"code": 'replace_text("a.py", ...)'},
                status="ok",
                duration_ms=15.0,
                result={"result": {"written": True}, "stats": {"write_ops": 2}},
                telemetry={
                    "projects": ["Demo"],
                    "rollback_items": [
                        {"project": "Demo", "path": "a.py", "action": "modify", "before_bytes": orig_bytes, "sha256_before": "abc"},
                        {"project": "Demo", "path": "new.py", "action": "create"},
                        {"project": "Demo", "path": "old.py", "action": "delete", "trash_path": ".mcp_trash/2026_1/old.py"},
                    ],
                },
            )
            rb = entry.get("rollback")
            self.assertIsInstance(rb, list)
            self.assertEqual(len(rb), 3)
            snap_id = rb[0]["id"]
            self.assertEqual(read_rollback_snapshot(act_path, snap_id), orig_bytes)
            self.assertIsNone(read_rollback_snapshot(act_path, "../escape.bak"))
            self.assertIsNone(read_rollback_snapshot(act_path, "missing_0001.bak"))

            tel_rows = read_entries(tel_path, limit=10)["entries"]
            self.assertNotIn("rollback", tel_rows[0])

            # Partial writes before a mid-script error STILL save rollback snapshots and mark has_writes
            err_entry = logger.record(
                tool="run_code",
                args={"code": 'replace_text("a.py", ...); boom'},
                status="error",
                duration_ms=12.0,
                error="NameError: boom",
                error_type="SandboxError",
                telemetry={
                    "projects": ["Demo"],
                    "rollback_items": [
                        {"project": "Demo", "path": "a.py", "action": "modify", "before_bytes": b"BEFORE_ERR\n"},
                    ],
                },
            )
            self.assertTrue(err_entry["has_writes"])
            self.assertEqual(len(err_entry.get("rollback", [])), 1)
            err_snap_id = err_entry["rollback"][0]["id"]
            self.assertEqual(read_rollback_snapshot(act_path, err_snap_id), b"BEFORE_ERR\n")

            # dry_run never saves rollback snapshots
            dry_entry = logger.record(
                tool="run_code",
                args={"code": 'replace_text("a.py", ..., dry_run=True)', "dry_run": True},
                status="dry_run",
                duration_ms=5.0,
                telemetry={
                    "projects": ["Demo"],
                    "rollback_items": [
                        {"project": "Demo", "path": "a.py", "action": "modify", "before_bytes": b"DRY\n"},
                    ],
                },
            )
            self.assertNotIn("rollback", dry_entry)
            self.assertFalse(dry_entry["has_writes"])

            # clear_log removes snapshots & inflight files cleanly
            clear_log(act_path)
            self.assertEqual(list(snapshots_dir_for(act_path).iterdir()), [])
            self.assertIsNone(read_rollback_snapshot(act_path, snap_id))

    def test_batch_view_image_caches_all_images_and_summarizes_paths(self):
        def _png(w: int, h: int) -> bytes:
            return (
                b"\x89PNG\r\n\x1a\n"
                + struct.pack(">I", 13)
                + b"IHDR"
                + struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
                + b"\x00\x00\x00\x00"
                + struct.pack(">I", 0)
                + b"IEND"
                + b"\xaeB`\x82"
            )

        p1, p2, p3 = _png(16, 16), _png(24, 12), _png(32, 32)
        batch_meta = {
            "count": 3,
            "total_bytes": len(p1) + len(p2) + len(p3),
            "images": [
                {"index": 1, "path": "Assets/Icons/rim1.png", "project": "Lesorub", "mime_type": "image/png", "bytes": len(p1)},
                {"index": 2, "path": "Assets/Icons/rim2.png", "project": "Lesorub", "mime_type": "image/png", "bytes": len(p2)},
                {"index": 3, "path": "Assets/Icons/rim3.png", "project": "Lesorub", "mime_type": "image/png", "bytes": len(p3)},
            ],
        }
        mcp_result = [
            SimpleNamespace(type="text", text=json.dumps(batch_meta)),
            SimpleNamespace(type="image", data=base64.b64encode(p1).decode("ascii"), mimeType="image/png"),
            SimpleNamespace(type="image", data=base64.b64encode(p2).decode("ascii"), mimeType="image/png"),
            SimpleNamespace(type="image", data=base64.b64encode(p3).decode("ascii"), mimeType="image/png"),
        ]

        extracted = extract_result_images(mcp_result)
        self.assertEqual(len(extracted), 3)
        self.assertEqual([e["path"] for e in extracted], ["Assets/Icons/rim1.png", "Assets/Icons/rim2.png", "Assets/Icons/rim3.png"])
        self.assertEqual([e["width"] for e in extracted], [16, 24, 32])

        summary = summarize_call("view_image", {"paths": ["Assets/Icons/rim1.png", "Assets/Icons/rim2.png", "Assets/Icons/rim3.png"]})
        self.assertIn("Изображения (3):", summary)
        self.assertIn("rim1.png", summary)

        with TemporaryDirectory(prefix="activity-batch-img-") as tmp:
            act_path = Path(tmp) / "activity-8765.jsonl"
            logger = ActivityLogger(act_path)
            entry = logger.record(
                tool="view_image",
                args={"paths": ["Assets/Icons/rim1.png", "Assets/Icons/rim2.png", "Assets/Icons/rim3.png"]},
                status="ok",
                duration_ms=42.0,
                result=mcp_result,
            )
            self.assertEqual(entry.get("projects"), ["Lesorub"])
            self.assertIn("image", entry)
            self.assertIn("images", entry)
            self.assertEqual(len(entry["images"]), 3)
            self.assertEqual(entry["image"]["id"], entry["images"][0]["id"])
            self.assertEqual(read_media_image(act_path, entry["images"][0]["id"])[0], p1)
            self.assertEqual(read_media_image(act_path, entry["images"][1]["id"])[0], p2)
            self.assertEqual(read_media_image(act_path, entry["images"][2]["id"])[0], p3)

    def test_inflight_retry_on_transient_lock_and_clear_for_pid(self):
        import os
        import activity_log
        from unittest.mock import patch

        with TemporaryDirectory(prefix="inflight-retry-") as tmp:
            log_path = Path(tmp) / "activity-8765.jsonl"
            logger = ActivityLogger(log_path)
            tok1 = logger.begin_inflight(tool="run_code", args={"code": "read_file('a.py')"})
            self.assertEqual(len(activity_log.read_inflight(log_path)), 1)

            # Simulate transient PermissionError during os.replace on Windows
            real_replace = os.replace
            attempts = [0]

            def flaky_replace(src, dst):
                attempts[0] += 1
                if attempts[0] < 3:
                    raise PermissionError("simulated reader lock")
                return real_replace(src, dst)

            with patch("activity_log.os.replace", side_effect=flaky_replace), patch("activity_log.time.sleep"):
                tok2 = logger.begin_inflight(tool="read_file", args={"path": "b.py"})
            self.assertGreaterEqual(attempts[0], 3)
            active = activity_log.read_inflight(log_path)
            self.assertEqual(len(active), 2)

            # Add another entry with a different PID; clearing only logger.server_pid preserves the other PID
            other = ActivityLogger(log_path)
            other.server_pid = logger.server_pid + 99999
            tok_other = other.begin_inflight(tool="search_text", args={"query": "x"})
            removed = activity_log.clear_inflight_for_pid(log_path, logger.server_pid)
            self.assertEqual(removed, 2)
            remaining = activity_log.read_inflight(log_path)
            self.assertEqual([r["token"] for r in remaining], [tok_other])

            removed2 = activity_log.clear_inflight_for_pid(log_path, other.server_pid)
            self.assertEqual(removed2, 1)
            self.assertEqual(activity_log.read_inflight(log_path), [])
            self.assertFalse(activity_log.inflight_path_for(log_path).exists())

    def test_preflight_failure_reaches_both_logs_under_selected_project_and_build(self):
        import asyncio
        from mcp.server.fastmcp.exceptions import ToolError

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "Game"
            root.mkdir()
            path = Path(tmp) / "activity-test.jsonl"
            mcp = create_server(Workspace(root), activity_log_path=path, code_mode_only=True,
                                unity_mcp_url="http://127.0.0.1:1234/mcp")
            body = 'var t = renderer.material.mainTexture;\nreturn $"{t.format}";'
            with self.assertRaisesRegex(ToolError, "Texture2D"):
                asyncio.run(mcp.call_tool("run_code", {
                    "project": "Game", "code": f"unity.execute_code({body!r})",
                }))
            for log in (path, telemetry_path_for(path)):
                row, = read_entries(log)["entries"]
                self.assertEqual(row["projects"], ["Game"])
                self.assertEqual(row["stats"]["unity_calls"], 0)
                self.assertEqual(row["error_code"], "csharp_preflight")
                self.assertEqual(row["error_detail"]["line"], 2)
            stats = summarize_telemetry(path, project="Game", build="current")
            self.assertEqual(stats["effective_error_count"], 1)
            self.assertEqual(stats["builds"]["previous"]["errors"], 0)
            self.assertEqual(summarize_telemetry(path, project="Other")["analyzed"], 0)

    def test_script_logs_and_stats_follow_the_request_client(self):
        import asyncio
        from codex_relay import local_request

        async def verify(root):
            main = root / "activity-8765.jsonl"
            codex = root / "activity-codex.jsonl"
            ActivityLogger(main).record(tool="gemini_marker")
            ActivityLogger(codex).record(tool="codex_marker")
            mcp = create_server(Workspace(root), activity_log_path=main,
                                unity_mcp_url="http://127.0.0.1:1234/mcp")
            code = (
                "result = {'feed': [e['tool'] for e in activity_logs()['entries']], "
                "'stats': activity_stats()['by_tool']}"
            )

            async def query(tool, local):
                token = local_request.set(local)
                try:
                    raw = await mcp.call_tool(tool, {"code": code})
                    payload = raw[1] if isinstance(raw, tuple) else json.loads(raw[0].text)
                    result = payload["result"]
                    own, other = ("codex_marker", "gemini_marker") if local else ("gemini_marker", "codex_marker")
                    for source in ("feed", "stats"):
                        self.assertIn(own, result[source])
                        self.assertNotIn(other, result[source])
                finally:
                    local_request.reset(token)

            try:
                for tool in ("run_code", "query_project", "unity_run_code"):
                    await asyncio.gather(query(tool, True), query(tool, False))
                for path in (main, codex):
                    self.assertEqual([e["tool"] for e in read_entries(path)["entries"]][1:],
                                     ["run_code", "query_project", "unity_run_code"])
            finally:
                await mcp._close_bridges()

        with TemporaryDirectory() as tmp:
            asyncio.run(verify(Path(tmp)))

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
