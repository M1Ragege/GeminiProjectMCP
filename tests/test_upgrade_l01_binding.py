"""L01 sandbox contract against isolated JSONL fixtures. No server or bridge."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import activity_paging
import code_mode
from code_mode import SandboxError, run_code, run_query
from workspace import Workspace


MARK = "PRIVATE-FIXTURE"


def row(n, **extra):
    return {"id": n, "status": "ok", "tool": "run_code", "category": "code",
            "duration_ms": 3, "summary": MARK, "args": {"code": MARK},
            "targets": {"read": [MARK]}, "result_preview": MARK, **extra}


def write(path, rows):
    path.write_bytes(b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in rows))


def ids(page):
    return [r["id"] for r in page["entries"]]


class ActivityBinding(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "project").mkdir()
        self.ws = Workspace(root / "project")
        self.log = root / "one.jsonl"
        self.other = root / "two.jsonl"
        write(self.log, [row(1), row(2, status="error"), row(3)])
        write(self.other, [row(1, args={"code": "OTHER"}), row(2), row(3)])
        for p in (self.log, self.other):
            self.addCleanup(activity_paging.invalidate_activity_source, p)

    def query(self, args="", **options):
        return run_query(self.ws, f"result = activity_logs({args})",
                         activity_log_path=self.log, **options)

    def test_legacy_shape_limits_and_six_positional_arguments(self):
        normal = self.query()["result"]
        self.assertEqual(normal, self.query("100,0,'','','',False")["result"])
        self.assertEqual(normal, self.query("order='tail',include_preview=None")["result"])
        self.assertEqual(set(normal), {"available", "entries", "last_id", "total", "summary"})
        self.assertEqual(normal["entries"][0]["code_preview"], MARK)
        self.assertEqual(self.query("1,0,'','','',True")["result"]["entries"][0]["args"]["code"], MARK)
        self.assertEqual(ids(self.query("limit=1")["result"]), [3])
        self.assertEqual(ids(self.query("limit=1,order='asc'")["result"]), [1])
        self.assertNotIn("code_preview", self.query("101")["result"]["entries"][0])

    def test_kw_only_and_no_caller_path_or_budget(self):
        with patch.object(activity_paging, "_read_source", side_effect=AssertionError("no I/O")):
            for args in ("1,0,'','','',False,'asc'", "order='other'", "path='x'", "scope='x'",
                         "output_limit=999", "include_preview=1", "order='tail',snapshot='x'"):
                with self.subTest(args=args), self.assertRaises(SandboxError):
                    self.query(args)

    def test_pre_read_policy_and_disabled_channel(self):
        with patch.object(activity_paging, "_read_source", side_effect=AssertionError("read")), \
                patch.object(code_mode, "read_activity_entries", side_effect=AssertionError("legacy")):
            for args in ("order='asc',include_code=True",
                         "order='asc',include_preview=False,include_code=True",
                         "include_preview=False,include_code=True"):
                result = self.query(args)
                self.assertEqual(result["result"]["reason"], "invalid_preview_policy")
                self.assertEqual(result["stats"]["io_calls"], 0)
            reply = run_query(self.ws, "result = activity_logs(order='asc')")
            self.assertEqual(reply["result"]["reason"], "log_disabled")
            self.assertEqual(reply["stats"]["io_calls"], 0)

    def test_default_asc_and_explicit_safe_tail_never_copy_free_text(self):
        write(self.log, [row(1), row(2, status=MARK, tool=MARK, error_detail=MARK), row(3)])
        for args in ("order='asc'", "order='asc',include_preview=False", "include_preview=False"):
            reply = self.query("limit=2," + args)
            self.assertNotIn(MARK, json.dumps(reply))
            page = reply["result"]
            self.assertEqual(ids(page), [1, 2] if "asc" in args else [2, 3])
            self.assertEqual(page["summary"]["by_tool"]["unknown"], 1)
            self.assertEqual(reply["stats"]["io_calls"], 1)
            self.assertGreater(reply["stats"]["read_bytes"], 0)
        self.assertEqual(ids(self.query("after_id=99,include_preview=False,limit=1")["result"]), [3])

    def test_preview_and_full_code_are_explicit_and_bound_to_snapshot(self):
        for order in ("tail", "asc"):
            args = f"order='{order}',limit=151,include_preview=True"
            preview = self.query(args)["result"]["entries"][0]
            self.assertEqual(preview["code_preview"], MARK)
            self.assertNotIn("args", preview)
            full = self.query(args + ",include_code=True")["result"]["entries"][0]
            self.assertEqual(full["args"]["code"], MARK)
        safe = self.query("order='asc',limit=1")["result"]
        token = repr(safe["snapshot"])
        switched = self.query(f"order='asc',after_id=1,snapshot={token},include_preview=True")["result"]
        self.assertTrue(switched["reset_required"])
        self.assertEqual(switched["entries"], [])

    def test_filtered_bounds_and_fixed_431_window(self):
        write(self.log, [row(i, status="error" if i % 2 == 0 else "ok") for i in range(401, 832)])
        page = self.query("order='asc',limit=100,after_id=400")["result"]
        self.assertEqual((page["high_water"], page["next_after_id"]), (831, 500))
        seen = ids(page)
        with self.log.open("ab") as stream:
            stream.write(json.dumps(row(832)).encode() + b"\n")
        for _ in range(4):
            self.assertTrue(page["has_more"])
            page = self.query(f"order='asc',limit=100,after_id={page['next_after_id']},"
                              f"high_water=831,snapshot={page['snapshot']!r}")["result"]
            seen.extend(ids(page))
        self.assertEqual(seen, list(range(401, 832)))
        self.assertFalse(page["has_more"])
        self.assertEqual(page["last_id"], 832)
        match = self.query("order='asc',after_id=409,before_id=415,high_water=412,"
                           "tool='RUN_CODE',status='error',category='code'")["result"]
        self.assertEqual(ids(match), [410, 412])

    def test_safe_budget_reserves_envelope_and_advances_only_returned_prefix(self):
        stats = dict.fromkeys(("steps", "io_calls", "read_bytes", "search_bytes", "alloc_bytes",
                               "write_ops", "unity_calls", "blender_calls", "diag_calls"), 100_000)
        write(self.log, [row(i, stats=stats) for i in range(1, 401)])
        reply = run_query(self.ws, "print('x'*17000)\nresult=activity_logs(order='asc',limit=400)",
                          activity_log_path=self.log)
        self.assertLessEqual(len(json.dumps(reply)), code_mode.MAX_OUTPUT_CHARS)
        self.assertTrue(reply["stdout_truncated"])
        first = reply["result"]
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_after_id"], first["returned"])
        self.assertLess(first["returned"], 400)
        page = self.query(f"order='asc',after_id={first['next_after_id']},"
                          f"snapshot={first['snapshot']!r}")["result"]
        self.assertEqual(ids(page)[0], first["returned"] + 1)

    def test_large_explicit_preview_stops_before_oversized_record(self):
        write(self.log, [row(1), row(2, args={"code": "z" * 70_000}), row(3)])
        args = "order='asc',include_preview=True,include_code=True"
        page = self.query(args)["result"]
        self.assertEqual(ids(page), [1])
        self.assertTrue(page["has_more"])
        blocked = self.query(f"{args},after_id=1,snapshot={page['snapshot']!r}")["result"]
        self.assertEqual(blocked["reason"], "entry_too_large")
        self.assertEqual((blocked["entry_id"], blocked["next_after_id"]), (2, 1))
        self.assertNotIn("zzzz", json.dumps(blocked))
        tail = self.query("include_preview=True,include_code=True")["result"]
        self.assertEqual(ids(tail), [3])
        self.assertTrue(tail["truncated"])

    def test_no_legacy_fallback_on_incomplete_source(self):
        with self.log.open("ab") as stream:
            stream.write(b'{"id":4,')
        with patch.object(code_mode, "read_activity_entries", side_effect=AssertionError("fallback")):
            for args in ("order='asc'", "include_preview=False", "order='asc',include_preview=True"):
                page = self.query(args)["result"]
                self.assertTrue(page["reset_required"])
                self.assertEqual(page["reason"], "incomplete_line")
                self.assertEqual(ids(page), [])

    def test_overlapping_run_code_contexts_use_only_their_own_source(self):
        async def exercise():
            code = "result=activity_logs(order='asc',include_preview=True,limit=1)"
            a, b = await asyncio.gather(*(run_code(self.ws, code, read_only=True, activity_log_path=p)
                                          for p in (self.log, self.other)))
            self.assertEqual(a["result"]["entries"][0]["code_preview"], MARK)
            self.assertEqual(b["result"]["entries"][0]["code_preview"], "OTHER")
            wrong = await run_code(
                self.ws, f"result=activity_logs(order='asc',include_preview=True,"
                         f"after_id=1,snapshot={a['result']['snapshot']!r})",
                read_only=True, activity_log_path=self.other)
            self.assertTrue(wrong["result"]["reset_required"])
            self.assertEqual(ids(wrong["result"]), [])
        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
