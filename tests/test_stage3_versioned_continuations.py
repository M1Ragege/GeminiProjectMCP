"""Batch recovery only for real, verified synthetic activity pages."""
import json

import outcomes
from activity_paging import invalidate_activity_source, read_safe_activity_page
from code_mode import MAX_OUTPUT_CHARS, run_code

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_activity_paging import encode, ids, row
else:
    from test_mcp_contract import OfflineFixture
    from test_activity_paging import encode, ids, row


class VersionedActivityContinuations(OfflineFixture):
    def setUp(self):
        super().setUp()
        self.log = self.root / "synthetic-activity.jsonl"
        self.rows = [row(i, status="ok" if i % 2 == 0 else "dry_run",
                         args={"code": "UNPUBLISHED_FIXTURE_DATA"}) for i in range(1, 7)]
        self.log.write_bytes(encode(self.rows))
        self.addCleanup(invalidate_activity_source, self.log)
        (self.root / "sample.txt").write_text("fixture sources", encoding="utf8")

    async def read(self, code, *, version=None, limit=MAX_OUTPUT_CHARS):
        return await outcomes.invoke(run_code, (self.ws, code), {
            "read_only": True, "activity_log_path": self.log,
        }, version=version, limit=limit)

    @staticmethod
    def invoke(args):
        return "result = activity_logs(" + ", ".join(f"{k}={v!r}" for k, v in args.items()) + ")"

    async def test_mixed_batch_resumes_start_and_preserves_frozen_filters(self):
        code = """
log = activity_logs(order="asc", limit=5, after_id=1, before_id=5, status=" OK ", category="code")
file = read_file("sample.txt")
result = {"pages": [log, file], "padding": "x" * 66000}
"""
        old = await self.read(code)
        new = await self.read(code, version=1)
        self.assertFalse(new.isError)
        self.assertLessEqual(len(new.content[0].text), MAX_OUTPUT_CHARS)
        for data in (old, new.structuredContent):
            self.assertIsNone(data["result"])
            self.assertTrue(data["truncated"])
            first, second = data["batch_continuations"]["items"]
            self.assertEqual(first["at"], [0, 0])
            self.assertEqual(second["at"], [0, 1])
            self.assertIn("read_file", second)
            self.assertNotIn("UNPUBLISHED_FIXTURE_DATA", json.dumps(first))
            self.assertNotIn(str(self.log), json.dumps(first))
        args = old["batch_continuations"]["items"][0]["activity_logs"]
        self.assertEqual((args["after_id"], args["before_id"], args["limit"], args["high_water"]),
                         (1, 5, 2, 6))
        self.assertEqual((args["status"], args["category"]), ("ok", "code"))
        self.assertFalse(args["include_code"])
        self.assertFalse(args["include_preview"])
        with self.log.open("ab") as out:
            out.write(encode([row(7), row(8)]))
        recovered = (await self.read(self.invoke(args)))["result"]
        self.assertEqual(ids(recovered), [2, 4])
        self.assertEqual((recovered["last_id"], recovered["high_water"]), (8, 6))

    async def test_snapshot_does_not_skip_undelivered_or_lost_rows(self):
        hints = []
        first = read_safe_activity_page(self.log, limit=2, on_page_start=hints.append)
        args, = hints
        self.assertNotIn("on_page_start", first)
        self.assertEqual(args["after_id"], 0)
        self.assertEqual(first["next_after_id"], 2)
        self.assertEqual(ids(read_safe_activity_page(self.log, **args)), [1, 2])
        self.log.write_bytes(encode(self.rows[1:]))
        reply = await self.read(self.invoke(args), version=1)
        body = reply.structuredContent
        self.assertFalse(reply.isError)  # existing result-level paging refusal
        self.assertEqual(body["result"]["entries"], [])
        self.assertTrue(body["result"]["reset_required"])
        self.assertEqual(body["outcome"]["issues"][0]["code"], "ACTIVITY_SNAPSHOT_CHANGED")
        self.assertNotIn("batch_continuations", body)

    async def test_given_snapshot_and_secondary_publication_overflow(self):
        page = read_safe_activity_page(self.log, limit=1)
        code = "result = [activity_logs(order='asc', limit=1, after_id=1, snapshot=" + repr(page["snapshot"]) + ")]"
        baseline = await self.read(code)
        self.assertNotIn("batch_continuations", baseline)
        # The legacy preview is larger than a tiny artificial limit, so add
        # unstructured padding while leaving exactly the same v1 headroom.
        padded = code.rstrip("]") + ', "v" * 8000]'
        baseline = await self.read(padded)
        limit = len(json.dumps(baseline, ensure_ascii=False)) + 32
        current = await self.read(padded, version=1, limit=limit)
        self.assertFalse(current.isError)
        self.assertLessEqual(len(current.content[0].text), limit)
        data = current.structuredContent
        self.assertIsNone(data["result"])
        (hint,) = data["batch_continuations"]["items"]
        self.assertEqual(hint["activity_logs"]["snapshot"], page["snapshot"])
        self.assertEqual(hint["activity_logs"]["after_id"], 1)

    async def test_processed_or_unversioned_items_offer_no_recovery(self):
        for code in (
            'a=activity_logs(order="asc"); a["entries"].pop(); result=[a,"x"*66000]',
            'a=activity_logs(order="asc"); result=[dict(a),"x"*66000]',
            'result=[activity_logs(order="tail"), "x"*66000]',
            'result=[activity_logs(order="asc",include_preview=True), "x"*66000]',
        ):
            with self.subTest(code=code):
                result = await self.read(code)
                self.assertTrue(result["truncated"])
                self.assertNotIn("batch_continuations", result)
