import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import run_tests


class RunTestsRunnerTests(unittest.TestCase):
    def test_passing_suite_renders_ok_summary_and_zero_exit_code(self):
        with TemporaryDirectory(prefix="runner-ok-") as tmp:
            tdir = Path(tmp)
            (tdir / "test_demo_pass.py").write_text(
                (
                    "import unittest\n"
                    "class DemoPass(unittest.TestCase):\n"
                    "    def test_one(self):\n"
                    "        self.assertEqual(2 + 2, 4)\n"
                    "    @unittest.skip('demo skip')\n"
                    "    def test_skipped(self):\n"
                    "        pass\n"
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            code, stats = run_tests.run_suite(
                tests_dir=tdir,
                use_color=False,
                stream=buf,
                app_dir=tdir,
            )
            text = buf.getvalue()
            self.assertEqual(code, 0)
            self.assertTrue(stats["ok"])
            self.assertEqual(stats["total"], 2)
            self.assertEqual(stats["passed"], 1)
            self.assertEqual(stats["skipped"], 1)
            self.assertIn("[  ОК  ]", text)
            self.assertIn("ВСЁ В ПОРЯДКЕ", text)
            self.assertIn("пропущено 1", text)

    def test_failing_suite_renders_readable_failure_breakdown_and_retry_hint(self):
        with TemporaryDirectory(prefix="runner-fail-") as tmp:
            tdir = Path(tmp)
            (tdir / "test_demo_fail.py").write_text(
                (
                    "import unittest\n"
                    "class DemoFail(unittest.TestCase):\n"
                    "    def test_good(self):\n"
                    "        self.assertTrue(True)\n"
                    "    def test_broken_assert(self):\n"
                    "        self.assertEqual(100, 250)\n"
                    "    def test_runtime_boom(self):\n"
                    "        raise RuntimeError('kaboom_reason')\n"
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            code, stats = run_tests.run_suite(
                tests_dir=tdir,
                verbose=True,
                use_color=False,
                stream=buf,
                app_dir=tdir,
            )
            text = buf.getvalue()
            self.assertEqual(code, 1)
            self.assertFalse(stats["ok"])
            self.assertEqual(stats["passed"], 1)
            self.assertEqual(stats["failed"], 1)
            self.assertEqual(stats["errors"], 1)
            self.assertIn("[ СБОЙ ]", text)
            self.assertIn("ЕСТЬ ПРОБЛЕМЫ", text)
            self.assertIn("ЧТО СЛОМАЛОСЬ (2):", text)
            self.assertIn("AssertionError: 100 != 250", text)
            self.assertIn("RuntimeError: kaboom_reason", text)
            self.assertIn("Run-Tests.ps1 demo_fail -v", text)

    def test_filter_matches_substring_and_returns_code_2_when_empty(self):
        with TemporaryDirectory(prefix="runner-filter-") as tmp:
            tdir = Path(tmp)
            (tdir / "test_alpha_mod.py").write_text(
                (
                    "import unittest\n"
                    "class Alpha(unittest.TestCase):\n"
                    "    def test_fast_check(self):\n"
                    "        self.assertTrue(True)\n"
                    "    def test_other_check(self):\n"
                    "        self.assertTrue(True)\n"
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            code, stats = run_tests.run_suite(
                tests_dir=tdir,
                patterns=["fast_check"],
                use_color=False,
                stream=buf,
                app_dir=tdir,
            )
            self.assertEqual(code, 0)
            self.assertEqual(stats["total"], 1)
            self.assertEqual(stats["passed"], 1)

            empty_buf = io.StringIO()
            empty_code, empty_stats = run_tests.run_suite(
                tests_dir=tdir,
                patterns=["nonexistent_xyz"],
                use_color=False,
                stream=empty_buf,
                app_dir=tdir,
            )
            self.assertEqual(empty_code, 2)
            self.assertEqual(empty_stats["total"], 0)
            self.assertIn("Не найдено ни одного теста", empty_buf.getvalue())


    def test_json_mode_returns_structured_groups_failures_and_report_text(self):
        import json as _json
        from unittest.mock import patch
        with TemporaryDirectory(prefix="runner-json-") as tmp:
            tdir = Path(tmp)
            (tdir / "test_json_demo.py").write_text(
                (
                    "import unittest\n"
                    "class JsonDemo(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertEqual(1, 1)\n"
                    "    def test_fail(self):\n"
                    "        self.assertEqual(1, 2)\n"
                ),
                encoding="utf-8",
            )
            out_buf = io.StringIO()
            with patch.object(run_tests, "TESTS_DIR", tdir), \
                    patch.object(run_tests, "APP_DIR", tdir), \
                    patch("sys.stdout", out_buf):
                code = run_tests.main(["--json"])
            self.assertEqual(code, 1)
            payload = _json.loads(out_buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["total"], 2)
            self.assertEqual(payload["passed"], 1)
            self.assertEqual(payload["failed"], 1)
            self.assertEqual(len(payload["groups"]), 1)
            self.assertEqual(len(payload["groups"][0]["outcomes"]), 2)
            self.assertEqual(len(payload["failures"]), 1)
            self.assertIn("1 != 2", payload["failures"][0]["reason"])
            self.assertIn("ЕСТЬ ПРОБЛЕМЫ", payload["report_text"])


    def test_json_stream_mode_emits_live_plan_test_group_and_finish_events(self):
        import json as _json
        from unittest.mock import patch
        with TemporaryDirectory(prefix="runner-stream-") as tmp:
            tdir = Path(tmp)
            (tdir / "test_stream_demo.py").write_text(
                (
                    "import unittest\n"
                    "class StreamDemo(unittest.TestCase):\n"
                    "    def test_first(self):\n"
                    "        print('noisy stdout inside test')\n"
                    "        self.assertEqual(2, 2)\n"
                    "    def test_second_fail(self):\n"
                    "        self.assertEqual(2, 3)\n"
                ),
                encoding="utf-8",
            )
            out_buf = io.StringIO()
            with patch.object(run_tests, "TESTS_DIR", tdir), \
                    patch.object(run_tests, "APP_DIR", tdir), \
                    patch("sys.stdout", out_buf):
                code = run_tests.main(["--json-stream"])
            self.assertEqual(code, 1)
            events = [_json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
            types = [ev["event"] for ev in events]
            self.assertEqual(
                types,
                ["plan", "group_start", "test_start", "test_done", "test_start", "test_done", "group_done", "finish"],
            )
            self.assertEqual(events[0]["total"], 2)
            self.assertEqual(events[5]["status"], "fail")
            self.assertEqual(len(events[5]["failures"]), 1)
            self.assertFalse(events[-1]["result"]["ok"])
            self.assertIn("ЕСТЬ ПРОБЛЕМЫ", events[-1]["result"]["report_text"])


if __name__ == "__main__":
    unittest.main()
