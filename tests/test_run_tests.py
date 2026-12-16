import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import run_tests


class RunTestsRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tdir = Path(self.enterContext(TemporaryDirectory(prefix="runner-")))

    def _run_suite(self, **options):
        out = io.StringIO()
        code, stats = run_tests.run_suite(
            tests_dir=self.tdir, app_dir=self.tdir, stream=out, use_color=False, **options,
        )
        return code, stats, out.getvalue()

    def _run_cli(self, flag):
        out = io.StringIO()
        with (
            patch.object(run_tests, "TESTS_DIR", self.tdir),
            patch.object(run_tests, "APP_DIR", self.tdir),
            patch("sys.stdout", out),
        ):
            code = run_tests.main([flag])
        return code, out.getvalue()

    def test_passing_suite_renders_ok_summary_and_zero_exit_code(self):
        (self.tdir / "test_demo_pass.py").write_text(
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
        code, stats, text = self._run_suite()
        self.assertEqual(code, 0)
        self.assertTrue(stats["ok"])
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["passed"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertIn("[  ОК  ]", text)
        self.assertIn("ВСЁ В ПОРЯДКЕ", text)
        self.assertIn("пропущено 1", text)

    def test_failing_suite_renders_readable_failure_breakdown_and_retry_hint(self):
        (self.tdir / "test_demo_fail.py").write_text(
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
        code, stats, text = self._run_suite(verbose=True)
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
        (self.tdir / "test_alpha_mod.py").write_text(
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
        code, stats, _ = self._run_suite(patterns=["fast_check"])
        self.assertEqual(code, 0)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["passed"], 1)

        empty_code, empty_stats, empty_text = self._run_suite(patterns=["nonexistent_xyz"])
        self.assertEqual(empty_code, 2)
        self.assertEqual(empty_stats["total"], 0)
        self.assertIn("Не найдено ни одного теста", empty_text)

    def test_json_mode_returns_structured_groups_failures_and_report_text(self):
        (self.tdir / "test_json_demo.py").write_text(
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
        code, output = self._run_cli("--json")
        self.assertEqual(code, 1)
        payload = json.loads(output)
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
        (self.tdir / "test_stream_demo.py").write_text(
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
        code, output = self._run_cli("--json-stream")
        self.assertEqual(code, 1)
        events = [json.loads(line) for line in output.splitlines() if line.strip()]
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

    def test_parallel_flag_runs_multiple_modules_and_preserves_order(self):
        for idx in range(3):
            extra = (
                "    @unittest.skip('demo skip')\n"
                "    def test_skip(self):\n"
                "        pass\n"
                if idx == 1
                else ""
            )
            (self.tdir / f"test_par_{idx}.py").write_text(
                (
                    "import unittest\n"
                    f"class ParMod{idx}(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    f"        self.assertEqual({idx}, {idx})\n"
                    + extra
                ),
                encoding="utf-8",
            )
        events = []
        code, stats, text = self._run_suite(parallel=2, show_slow=True, on_event=events.append)
        self.assertEqual(code, 0)
        self.assertTrue(stats["ok"])
        self.assertEqual(stats["total"], 4)
        self.assertEqual(stats["passed"], 3)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual([g["module"] for g in stats["groups"]], ["test_par_0", "test_par_1", "test_par_2"])
        self.assertEqual(stats["groups"][0]["outcomes"][0]["test_name"], "test_ok")
        self.assertEqual(stats["groups"][1]["outcomes"][1]["skip_reason"], "demo skip")
        self.assertIn("параллельно ×2", text)
        self.assertIn("Самые долгие тесты:", text)
        self.assertEqual(sum(1 for e in events if e["event"] == "group_done"), 3)

    def test_parallel_mode_reports_failures_and_emits_group_done_failures(self):
        (self.tdir / "test_par_ok.py").write_text(
            "import unittest\nclass Ok(unittest.TestCase):\n    def test_pass(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        (self.tdir / "test_par_bad.py").write_text(
            "import unittest\nclass Bad(unittest.TestCase):\n    def test_broken(self): self.assertEqual(1, 2)\n",
            encoding="utf-8",
        )
        events = []
        code, stats, _ = self._run_suite(parallel=2, on_event=events.append)
        self.assertEqual(code, 1)
        self.assertFalse(stats["ok"])
        self.assertEqual(stats["passed"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(len(stats["failures"]), 1)
        self.assertIn("1 != 2", stats["failures"][0]["reason"])
        bad_ev = [e for e in events if e["event"] == "group_done" and e["group"]["module"] == "test_par_bad"]
        self.assertEqual(len(bad_ev), 1)
        self.assertEqual(len(bad_ev[0].get("failures", [])), 1)

    def test_parallel_scheduling_starts_longest_modules_first_and_preserves_report_order(self):
        # Create 3 modules in order: light_first (2 tests), heavy_middle (1 test), med_last (3 tests)
        (self.tdir / "test_light_first.py").write_text(
            "import unittest\nclass L(unittest.TestCase):\n"
            "    def test_a(self): pass\n    def test_b(self): pass\n",
            encoding="utf-8",
        )
        (self.tdir / "test_heavy_middle.py").write_text(
            "import time, unittest\nclass H(unittest.TestCase):\n"
            "    def test_slow_step(self): time.sleep(0.12)\n",
            encoding="utf-8",
        )
        (self.tdir / "test_med_last.py").write_text(
            "import unittest\nclass M(unittest.TestCase):\n"
            "    def test_1(self): pass\n    def test_2(self): pass\n    def test_3(self): pass\n",
            encoding="utf-8",
        )
        events = []
        weights = {
            "test_heavy_middle": 10.0,
            "test_med_last": 2.0,
            "test_light_first": 0.1,
        }
        ordered_names = [
            x[0]
            for x in run_tests._order_parallel_items(
                [("test_light_first", "L", 2), ("test_heavy_middle", "H", 1), ("test_med_last", "M", 3)],
                runtime_weights=weights,
            )
        ]
        self.assertEqual(ordered_names, ["test_heavy_middle", "test_med_last", "test_light_first"])
        with patch.object(run_tests, "MODULE_RUNTIME_WEIGHTS", weights):
            code, stats, _ = self._run_suite(parallel=2, on_event=events.append)
        self.assertEqual(code, 0)
        self.assertTrue(stats["ok"])
        started_mods = [e["module"] for e in events if e["event"] == "group_start"]
        self.assertEqual(started_mods[:2], ["test_heavy_middle", "test_med_last"])
        self.assertEqual(
            [g["module"] for g in stats["groups"]],
            ["test_heavy_middle", "test_light_first", "test_med_last"],
        )

    def test_huge_assertion_failure_truncates_reason_and_full_traceback(self):
        (self.tdir / "test_huge_fail.py").write_text(
            "import unittest\n"
            "class HugeFail(unittest.TestCase):\n"
            "    def test_big_html(self):\n"
            "        big = '<html>' + ('A' * 120000) + '</html>'\n"
            "        self.assertIn('MISSING_MARKER', big)\n",
            encoding="utf-8",
        )
        code, stats, _ = self._run_suite()
        self.assertEqual(code, 1)
        self.assertEqual(len(stats["failures"]), 1)
        fail = stats["failures"][0]
        self.assertLessEqual(len(fail["reason"]), run_tests.MAX_FAILURE_REASON_CHARS)
        self.assertLessEqual(len(fail["full_traceback"]), run_tests.MAX_FAILURE_TRACEBACK_CHARS + 120)
        self.assertIn("[traceback truncated:", fail["full_traceback"])
        self.assertIn("MISSING_MARKER", fail["full_traceback"])
        self.assertLess(len(json.dumps(stats, ensure_ascii=False)), 12000)


if __name__ == "__main__":
    unittest.main()
