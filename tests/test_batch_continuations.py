"""Per-item recovery hints for truncated run_code results."""

import hashlib
import json
from unittest.mock import patch

import outcomes
from code_mode import MAX_OUTPUT_CHARS, run_code
from workspace import WorkspaceError

if __package__:
    from .test_mcp_contract import OfflineFixture
else:
    from test_mcp_contract import OfflineFixture


class BatchContinuationTests(OfflineFixture):
    def setUp(self):
        super().setUp()
        self.first = self.root / "Assets" / "first.txt"
        self.second = self.root / "Assets" / "second.txt"
        self.raw = b"heading\r\n" + b"0123456789" * 7000
        self.first.write_bytes(self.raw)
        self.second.write_bytes(b"z" * 70000)

    async def legacy(self, code):
        return await run_code(self.ws, code, read_only=True)

    async def versioned(self, code, limit=MAX_OUTPUT_CHARS):
        return await outcomes.invoke(run_code, (self.ws, code), {"read_only": True},
                                     version=1, limit=limit)

    @staticmethod
    def script(args):
        return "result = read_file(" + ", ".join(f"{k}={v!r}" for k, v in args.items()) + ")"

    async def test_nested_windows_preserve_order_start_and_version(self):
        code = """
a = read_file("Assets/first.txt", 2, 1, 5, max_output_chars=42000)
b = read_file("Assets/second.txt", line_count=1, max_output_chars=42000)
result = {"pages": [{"first": a}, [b, a]]}
"""
        reply = await self.legacy(code)
        versioned = await self.versioned(code)
        self.assertFalse(versioned.isError)
        self.assertEqual(json.loads(versioned.content[0].text), versioned.structuredContent)
        self.assertLessEqual(len(versioned.content[0].text), MAX_OUTPUT_CHARS)
        for result in (reply, versioned.structuredContent):
            self.assertTrue(result["truncated"])
            self.assertIsNone(result["result"])
            self.assertIn("result_preview", result)
            batch = result["batch_continuations"]
            self.assertFalse(batch["limited"])
            self.assertEqual([item["at"] for item in batch["items"]], [[0, 0, 0], [0, 1, 0], [0, 1, 1]])
            self.assertEqual([item["read_file"]["path"] for item in batch["items"]],
                             ["Assets/first.txt", "Assets/second.txt", "Assets/first.txt"])
        args = reply["batch_continuations"]["items"][0]["read_file"]
        self.assertEqual(args, dict(project="Fixture", path="Assets/first.txt",
                                    start_line=2, start_column=5, line_count=1,
                                    if_match=hashlib.sha256(self.raw).hexdigest(), max_output_chars=42000))
        recovered = (await self.legacy(self.script(args)))["result"]
        self.assertTrue(recovered["text"].startswith("4567890123"))
        self.assertEqual(recovered["next_line"], 2)
        self.assertGreater(recovered["next_column"], args["start_column"])
        self.first.write_bytes(self.raw + b"changed")
        with self.assertRaisesRegex(WorkspaceError, "version_mismatch"):
            await self.legacy(self.script(args))

    async def test_metadata_only_truncation_gets_same_resume(self):
        code = 'result = [read_file("Assets/first.txt", 2, 1, max_output_chars=42000)]'
        baseline = await self.legacy(code)
        self.assertNotIn("batch_continuations", baseline)
        self.assertIsInstance(baseline["result"], list)
        limit = len(json.dumps(baseline, ensure_ascii=False)) + 32
        current = await self.versioned(code, limit)
        self.assertFalse(current.isError)
        self.assertLessEqual(len(current.content[0].text), limit)
        reply = current.structuredContent
        self.assertTrue(reply["truncated"])
        self.assertIsNone(reply["result"])
        self.assertEqual(reply["outcome"]["status"], "ok")
        (item,) = reply["batch_continuations"]["items"]
        self.assertEqual(item["at"], [0])
        self.assertEqual(item["read_file"]["start_line"], 2)
        self.assertEqual(item["read_file"]["if_match"], baseline["result"][0]["sha256"])

    async def test_caps_preserve_order_of_individual_items(self):
        data = await self.legacy("""
page = read_file("Assets/first.txt", 2, 1, max_output_chars=42000)
result = [page] * 18
""")
        batch = data["batch_continuations"]
        self.assertTrue(batch["limited"])
        self.assertEqual([i["at"] for i in batch["items"]], [[i] for i in range(12)])
        self.assertLessEqual(len(json.dumps(batch, ensure_ascii=False)), 4096)
        self.assertLessEqual(len(json.dumps(data, ensure_ascii=False)), MAX_OUTPUT_CHARS)

    async def test_freeform_and_projected_results_receive_no_cursor(self):
        codes = ['result = "x" * 68000', """
page = read_file("Assets/first.txt", 2, 1, max_output_chars=42000)
result = [dict(page), dict(page)]
"""]
        for code in codes:
            with self.subTest(code=code):
                data = await self.legacy(code)
                self.assertTrue(data["truncated"])
                self.assertNotIn("batch_continuations", data)
                self.assertIn("result_preview", data)

    async def test_unversioned_page_receives_no_cursor(self):
        read = self.ws.read

        def unversioned(*args, **kwargs):
            return {**read(*args, **kwargs), "sha256": None}

        with patch.object(self.ws, "read", side_effect=unversioned):
            data = await self.legacy("""
page = read_file("Assets/first.txt", 2, 1, max_output_chars=42000)
result = [page, page]
""")
        self.assertTrue(data["truncated"])
        self.assertNotIn("batch_continuations", data)
