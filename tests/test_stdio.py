import base64
import json
import os
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from activity_log import read_entries, summarize_telemetry, telemetry_path_for


SERVER = Path(__file__).resolve().parent.parent / "server.py"


def output(result):
    return result.structuredContent or json.loads(result.content[0].text)


class ProjectFilesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="project-files-mcp-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "проект с пробелами"
        source = self.root / "src"
        source.mkdir(parents=True)
        self.file = source / "calculator.py"
        self.original = b"\xef\xbb\xbfdef multiply(a, b):\r\n    return a + b\r\n"
        self.file.write_bytes(self.original)
        self.outside = self.root.parent / "outside.py"
        self.outside.write_bytes(b"outside\n")

    def server(self, *flags):
        return stdio_client(StdioServerParameters(
            command=sys.executable, args=["-B", str(SERVER), "--root", str(self.root), *flags]
        ))

    async def test_standard_stdio_workflows_and_atomic_edits(self):
        long_line = "x" * (1024 * 1024 + 10)
        (self.root / "large.txt").write_text(long_line + "\n" + "match\n" * 45, encoding="utf-8")
        utf16 = self.root / "utf16.txt"
        utf16.write_bytes(("старое\r\n" * 150 + "последняя").encode("utf-16"))
        os.link(self.outside, self.root / "outside-link.py")
        multi_target = self.root / "src" / "multi.py"
        multi_original = b"\xef\xbb\xbfALPHA = 1\r\nBETA = 2\r\nGAMMA = 3\r\n"
        multi_target.write_bytes(multi_original)

        async with self.server() as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                self.assertEqual(
                    {item.name for item in (await client.list_tools()).tools},
                    {
                        "workspace_info", "view_image", "list_files", "search_text",
                        "read_file", "query_project", "run_code", "replace_text", "batch_replace",
                        "replace_lines", "create_file", "create_directory", "move_file",
                        "delete_file",
                    },
                )
                tree = output(await client.call_tool("list_files", {"depth": 3}))
                self.assertIn(
                    {"name": "calculator.py", "type": "file", "path": "src/calculator.py"},
                    tree["entries"],
                )
                hits = output(await client.call_tool("search_text", {"query": "MULTIPLY", "glob": "*.py"}))
                self.assertEqual(hits["matches"][0]["path"], "src/calculator.py")

                # 1. create_directory / create_file / move_file / delete_file without overwriting
                created_dir = await client.call_tool("create_directory", {"path": "src/notes"})
                self.assertFalse(created_dir.isError)
                c_args = {"path": "src/notes/plan.txt", "text": "new note\n"}
                created_file = await client.call_tool("create_file", c_args)
                self.assertFalse(created_file.isError)
                self.assertTrue(
                    (await client.call_tool("create_file", {**c_args, "text": "overwrite"})).isError
                )
                for destination in ("../outside.py", "src/calculator.py", ".git/config"):
                    attempted = await client.call_tool("move_file", {
                        "path": c_args["path"], "destination": destination,
                    })
                    self.assertTrue(attempted.isError, destination)
                moved = await client.call_tool("move_file", {
                    "path": c_args["path"], "destination": "src/plan.txt",
                })
                self.assertFalse(moved.isError)
                del_preview = output(await client.call_tool("delete_file", {
                    "path": "src/plan.txt", "dry_run": True,
                }))
                self.assertFalse(del_preview["written"])
                self.assertTrue(del_preview["would_trash"])
                self.assertTrue((self.root / "src/plan.txt").is_file())
                del_real = output(await client.call_tool("delete_file", {
                    "path": "src/plan.txt",
                }))
                self.assertTrue(del_real["trash_path"].startswith(".mcp_trash/"))
                self.assertFalse((self.root / c_args["path"]).exists())
                self.assertFalse((self.root / "src/plan.txt").exists())
                self.assertEqual((self.root / del_real["trash_path"]).read_bytes(), b"new note\n")
                self.assertEqual(self.outside.read_bytes(), b"outside\n")

                # 2. Large file streaming, UTF-16 line endings, and replace_lines
                page = output(await client.call_tool("list_files", {"page_size": 1}))
                self.assertEqual(len(page["entries"]), 1)
                self.assertEqual(page["next_offset"], 1)
                m_hits = output(await client.call_tool("search_text", {"query": "match", "max_matches": 50}))
                self.assertEqual(len(m_hits["matches"]), 45)
                l_read = output(await client.call_tool("read_file", {"path": "large.txt"}))
                self.assertEqual(l_read["text"], long_line[:64_000])
                continuation = output(await client.call_tool("read_file", {
                    "path": "large.txt",
                    "start_line": l_read["next_line"],
                    "start_column": l_read["next_column"],
                }))
                self.assertEqual(continuation["text"], long_line[64_000:128_000])
                u_read = output(await client.call_tool("read_file", {"path": utf16.name, "line_count": 300}))
                self.assertEqual(u_read["total_lines"], 151)
                u_args = {
                    "path": utf16.name, "sha256": u_read["sha256"],
                    "start_line": 1, "end_line": 150, "new_text": "новое",
                }
                u_preview = output(await client.call_tool("replace_lines", {**u_args, "dry_run": True}))
                self.assertFalse(u_preview["written"])
                self.assertEqual(utf16.read_bytes().decode("utf-16"), "старое\r\n" * 150 + "последняя")
                u_changed = output(await client.call_tool("replace_lines", u_args))
                self.assertEqual(u_changed["sha256"], u_preview["new_sha256"])
                self.assertTrue((await client.call_tool("replace_lines", u_args)).isError)
                self.assertEqual(utf16.read_bytes().decode("utf-16"), "новое\r\nпоследняя")

                # 3. Path traversal and hard-link escape checks
                for bad_path in (
                    "../outside.py", str(self.outside), "src/calculator.py:alternate",
                    "outside-link.py", "\\\\host\\share\\file.txt",
                ):
                    with self.subTest(bad_path=bad_path):
                        bad_res = await client.call_tool("read_file", {"path": bad_path})
                        self.assertTrue(bad_res.isError)

                # 4. Atomic batch_replace with overlap & partial-failure rejection
                m_read = output(await client.call_tool("read_file", {"path": "src/multi.py"}))
                edits = [
                    {"old_text": "GAMMA = 3", "new_text": "GAMMA = 30"},
                    {"old_text": "ALPHA = 1", "new_text": "ALPHA = 10"},
                    {"old_text": "BETA = 2", "new_text": "BETA = 20"},
                ]
                b_preview = output(await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": m_read["sha256"],
                    "edits": edits, "dry_run": True,
                }))
                self.assertFalse(b_preview["written"])
                self.assertEqual(b_preview["edits_applied"], 3)
                self.assertEqual(multi_target.read_bytes(), multi_original)

                overlap = await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": m_read["sha256"],
                    "edits": [
                        {"old_text": "ALPHA = 1\nBETA = 2", "new_text": "A = 1\nB = 2"},
                        {"old_text": "BETA = 2\nGAMMA = 3", "new_text": "B = 20\nG = 30"},
                    ],
                })
                self.assertTrue(overlap.isError)
                self.assertEqual(multi_target.read_bytes(), multi_original)

                partial = await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": m_read["sha256"],
                    "edits": [
                        {"old_text": "ALPHA = 1", "new_text": "ALPHA = 99"},
                        {"old_text": "DELTA = 4", "new_text": "DELTA = 40"},
                    ],
                })
                self.assertTrue(partial.isError)
                self.assertEqual(multi_target.read_bytes(), multi_original)

                b_applied = output(await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": m_read["sha256"], "edits": edits,
                }))
                self.assertTrue(b_applied["written"])
                self.assertEqual(b_applied["edits_applied"], 3)
                self.assertEqual(b_applied["sha256"], b_preview["new_sha256"])
                self.assertEqual(
                    multi_target.read_bytes(),
                    b"\xef\xbb\xbfALPHA = 10\r\nBETA = 20\r\nGAMMA = 30\r\n",
                )
                stale = await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": m_read["sha256"], "edits": edits,
                })
                self.assertTrue(stale.isError)

                # 5. Atomic replace_text on self.file last (after checks expecting self.original)
                c_read = output(await client.call_tool("read_file", {"path": "src/calculator.py"}))
                c_arguments = {
                    "path": c_read["path"], "sha256": c_read["sha256"],
                    "old_text": "return a + b", "new_text": "return a * b",
                }
                c_preview = output(await client.call_tool("replace_text", {**c_arguments, "dry_run": True}))
                self.assertFalse(c_preview["written"])
                self.assertEqual(self.file.read_bytes(), self.original)
                c_change = output(await client.call_tool("replace_text", c_arguments))
                self.assertTrue(c_change["written"])
                self.assertEqual(c_change["sha256"], c_preview["new_sha256"])
                self.assertEqual(self.file.read_bytes(), self.original.replace(b"a + b", b"a * b"))
                self.assertTrue((await client.call_tool("replace_text", c_arguments)).isError)

    async def test_client_can_select_only_a_configured_project(self):
        second = self.root.parent / "website"
        second.mkdir()
        (second / "index.txt").write_text("Website contents", encoding="utf-8")
        async with self.server("--root", str(second)) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                info = output(await client.call_tool("workspace_info"))
                self.assertEqual(
                    [project["name"] for project in info["projects"]],
                    [self.root.name, second.name],
                )
                result = await client.call_tool("read_file", {"path": "index.txt", "project": "website"})
                self.assertEqual(output(result)["text"], "Website contents")
                listing = output(await client.call_tool("list_files", {"project": second.as_posix()}))
                self.assertEqual(listing["entries"][0]["name"], "index.txt")
                for project in ("", str(self.root.parent)):
                    denied = await client.call_tool("list_files", {"project": project})
                    self.assertTrue(denied.isError)

    async def test_code_mode_flag_exposes_minimal_toolset_for_writable_and_read_only(self):
        async with self.server("--code-mode") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                init_res = await client.initialize()
                instr = init_res.instructions or ""
                for kw in ("run_tests", "delete_file", "unity_resolve_guids", "files_only=True", "paths=[...]"):
                    self.assertIn(kw, instr)
                self.assertEqual(
                    {item.name for item in (await client.list_tools()).tools},
                    {"workspace_info", "view_image", "run_code"},
                )
                info = output(await client.call_tool("workspace_info"))
                self.assertTrue(info["code_mode"])
                self.assertFalse(info["read_only"])
                self.assertIn("search_backend", info)
                self.assertIn(info["search_backend"]["backend"], ("rust", "ripgrep", "python"))
                self.assertIn("rg_path", info["search_backend"])
                self.assertIn("csharp_parser", info)
                self.assertIn(info["csharp_parser"]["backend"], ("rust-tree-sitter", "tree-sitter", "heuristic"))
                self.assertIn("tree_sitter_available", info["csharp_parser"])
                self.assertIn("unity_index", info)
                self.assertIn(info["unity_index"]["backend"], ("rust", "python"))
                self.assertIn("rust_available", info["unity_index"])

                script = """
ver = read_version("src/calculator.py")
changed = replace_text("src/calculator.py", ver["sha256"], "return a + b", "return a * b")
result = {"total_lines": ver["total_lines"], "written": changed["written"]}
"""
                reply = output(await client.call_tool("run_code", {"code": script}))
                self.assertEqual(reply["result"], {"total_lines": 2, "written": True})
                self.assertEqual(reply["stats"]["write_ops"], 1)
        self.assertEqual(self.file.read_bytes(), self.original.replace(b"a + b", b"a * b"))

        async with self.server("--code-mode", "--read-only") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                ro_init = await client.initialize()
                ro_instr = ro_init.instructions or ""
                self.assertIn("unity_resolve_guids", ro_instr)
                self.assertIn("files_only=True", ro_instr)
                self.assertNotIn("run_tests", ro_instr)
                self.assertEqual(
                    {item.name for item in (await client.list_tools()).tools},
                    {"workspace_info", "view_image", "run_code"},
                )
                info = output(await client.call_tool("workspace_info"))
                self.assertTrue(info["code_mode"])
                self.assertTrue(info["read_only"])

                ro_read = output(await client.call_tool(
                    "run_code",
                    {"code": 'ver = read_version("src/calculator.py")\nresult = "a * b" in ver["text"]'},
                ))
                self.assertTrue(ro_read["result"])
                self.assertNotIn("write_ops", ro_read["stats"])

                ro_write = await client.call_tool(
                    "run_code",
                    {"code": 'create_file("src/nope.txt", "blocked")'},
                )
                self.assertTrue(ro_write.isError)

    async def test_read_only_mode_tools_and_negative_start_line(self):
        (self.root / "src" / "tail.log").write_text(
            "".join(f"row {i}\n" for i in range(1, 21)),
            encoding="utf-8",
        )
        async with self.server("--read-only") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                self.assertEqual(
                    {item.name for item in (await client.list_tools()).tools},
                    {"workspace_info", "view_image", "list_files", "search_text", "read_file", "query_project"},
                )
                info = output(await client.call_tool("workspace_info"))
                self.assertTrue(info["read_only"])
                self.assertEqual(self.file.read_bytes(), self.original)

                tail = output(await client.call_tool(
                    "read_file", {"path": "src/tail.log", "start_line": -3}
                ))
                self.assertEqual(tail["start_line"], 18)
                self.assertEqual(tail["end_line"], 20)
                self.assertEqual(tail["text"], "row 18\nrow 19\nrow 20\n")
                zero = await client.call_tool(
                    "read_file", {"path": "src/tail.log", "start_line": 0}
                )
                self.assertTrue(zero.isError)

    async def test_view_image_returns_image_content_metadata_and_auto_resolves_project(self):
        def make_png_header(w: int, h: int) -> bytes:
            ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
            return (
                b"\x89PNG\r\n\x1a\n"
                + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"
                + struct.pack(">I", 0) + b"IEND" + b"\x00\x00\x00\x00"
            )

        png_a = make_png_header(128, 64)
        (self.root / "assets").mkdir()
        (self.root / "assets" / "icon.png").write_bytes(png_a)

        second = self.root.parent / "art"
        (second / "ui").mkdir(parents=True)
        png_b = make_png_header(320, 180)
        (second / "ui" / "banner.png").write_bytes(png_b)

        log_path = self.root.parent / "view-image-activity.jsonl"
        async with self.server(
            "--root", str(second), "--code-mode", "--read-only", "--activity-log", str(log_path)
        ) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()

                # 1. Auto-resolves unique path in first project without passing `project`
                res_a = await client.call_tool("view_image", {"path": "assets/icon.png"})
                self.assertFalse(res_a.isError, res_a)
                self.assertEqual(len(res_a.content), 2)
                self.assertEqual(res_a.content[0].type, "text")
                meta_a = json.loads(res_a.content[0].text)
                self.assertEqual(meta_a["path"], "assets/icon.png")
                self.assertEqual(meta_a["project"], self.root.name)
                self.assertEqual(meta_a["mime_type"], "image/png")
                self.assertEqual(meta_a["width"], 128)
                self.assertEqual(meta_a["height"], 64)
                self.assertEqual(meta_a["bytes"], len(png_a))
                self.assertEqual(len(meta_a["sha256"]), 64)

                self.assertEqual(res_a.content[1].type, "image")
                self.assertEqual(res_a.content[1].mimeType, "image/png")
                self.assertEqual(base64.b64decode(res_a.content[1].data), png_a)

                # 2. Auto-resolves unique path in second project
                res_b = await client.call_tool("view_image", {"path": "ui/banner.png"})
                self.assertFalse(res_b.isError, res_b)
                meta_b = json.loads(res_b.content[0].text)
                self.assertEqual(meta_b["project"], "art")
                self.assertEqual(meta_b["width"], 320)
                self.assertEqual(meta_b["height"], 180)
                self.assertEqual(base64.b64decode(res_b.content[1].data), png_b)

                # 2b. Batch mode: view_image(paths=[...]) returns multiple ImageContent blocks in one call
                res_batch = await client.call_tool(
                    "view_image", {"paths": ["assets/icon.png", "ui/banner.png"]}
                )
                self.assertFalse(res_batch.isError, res_batch)
                self.assertEqual(len(res_batch.content), 3)
                batch_meta = json.loads(res_batch.content[0].text)
                self.assertEqual(batch_meta["count"], 2)
                self.assertEqual([item["path"] for item in batch_meta["images"]], ["assets/icon.png", "ui/banner.png"])
                self.assertEqual(base64.b64decode(res_batch.content[1].data), png_a)
                self.assertEqual(base64.b64decode(res_batch.content[2].data), png_b)

                # 3. Rejects non-image files cleanly
                bad = await client.call_tool(
                    "view_image", {"path": "src/calculator.py", "project": self.root.name}
                )
                self.assertTrue(bad.isError)
                self.assertIn("изображением", bad.content[0].text)

        # Verify activity log sanitized base64 payload instead of dumping raw image bytes
        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("view_image", log_text)
        self.assertNotIn(base64.b64encode(png_a).decode("ascii"), log_text)

    async def test_direct_replace_and_batch_replace_record_match_modes_in_telemetry(self):
        target = self.root / "src" / "direct_modes.py"
        target.write_text(
            "ALPHA = 1\n"
            "BETA = 2   \n"
            "GAMMA = 3\n"
            "DELTA = 4\n"
            "\n"
            "def compute():\n"
            "        if True:\n"
            "            val = 10\n"
            "            return val\n",
            encoding="utf-8",
        )
        log_path = self.root.parent / "direct-match-modes-activity.jsonl"
        async with self.server("--activity-log", str(log_path)) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                ver = output(await client.call_tool("read_file", {"path": "src/direct_modes.py"}))

                # 1. Direct replace_text with exact match
                r1 = output(await client.call_tool("replace_text", {
                    "path": "src/direct_modes.py",
                    "sha256": ver["sha256"],
                    "old_text": "ALPHA = 1",
                    "new_text": "ALPHA = 10",
                }))
                self.assertTrue(r1["written"])
                self.assertEqual(r1["match_mode"], "exact")
                self.assertNotIn("match_modes", r1)

                # 2. Direct replace_text with uniform indent_adjusted fallback
                r2 = output(await client.call_tool("replace_text", {
                    "path": "src/direct_modes.py",
                    "sha256": r1["sha256"],
                    "old_text": "    if True:\n        val = 10\n        return val",
                    "new_text": "    if True:\n        val = 20\n        return val",
                }))
                self.assertTrue(r2["written"])
                self.assertEqual(r2["match_mode"], "indent_adjusted")

                # 3. Direct batch_replace with all-exact edits (counts by edits_applied)
                r3 = output(await client.call_tool("batch_replace", {
                    "path": "src/direct_modes.py",
                    "sha256": r2["sha256"],
                    "edits": [
                        {"old_text": "ALPHA = 10", "new_text": "ALPHA = 100"},
                        {"old_text": "DELTA = 4", "new_text": "DELTA = 40"},
                    ],
                }))
                self.assertTrue(r3["written"])
                self.assertEqual(r3["edits_applied"], 2)
                self.assertEqual(r3["match_mode"], "exact")
                self.assertNotIn("match_modes", r3)

                # 4. Direct batch_replace mixing exact, rstrip, and indent_adjusted
                r4 = output(await client.call_tool("batch_replace", {
                    "path": "src/direct_modes.py",
                    "sha256": r3["sha256"],
                    "edits": [
                        {"old_text": "DELTA = 40", "new_text": "DELTA = 400"},
                        {"old_text": "BETA = 2\nGAMMA = 3", "new_text": "BETA = 20\nGAMMA = 30"},
                        {
                            "old_text": "    if True:\n        val = 20\n        return val",
                            "new_text": "    if True:\n        val = 99\n        return val",
                        },
                    ],
                }))
                self.assertTrue(r4["written"])
                self.assertEqual(r4["edits_applied"], 3)
                self.assertEqual(r4["match_mode"], "mixed")
                self.assertEqual(r4["match_modes"], ["exact", "rstrip", "indent_adjusted"])

        final_text = target.read_text(encoding="utf-8")
        self.assertIn("ALPHA = 100", final_text)
        self.assertIn("BETA = 20\nGAMMA = 30", final_text)
        self.assertIn("        if True:\n            val = 99\n            return val", final_text)

        act_entries = [
            e for e in read_entries(log_path, limit=50)["entries"]
            if e.get("tool") in ("replace_text", "batch_replace")
        ]
        self.assertEqual(len(act_entries), 4)
        self.assertEqual(
            [(e["tool"], e.get("match_modes")) for e in act_entries],
            [
                ("replace_text", {"exact": 1}),
                ("replace_text", {"indent_adjusted": 1}),
                ("batch_replace", {"exact": 2}),
                ("batch_replace", {"exact": 1, "rstrip": 1, "indent_adjusted": 1}),
            ],
        )

        tel_path = telemetry_path_for(log_path)
        tel_entries = [
            e for e in read_entries(tel_path, limit=50)["entries"]
            if e.get("tool") in ("replace_text", "batch_replace")
        ]
        self.assertEqual(
            [(e["tool"], e.get("match_modes")) for e in tel_entries],
            [
                ("replace_text", {"exact": 1}),
                ("replace_text", {"indent_adjusted": 1}),
                ("batch_replace", {"exact": 2}),
                ("batch_replace", {"exact": 1, "rstrip": 1, "indent_adjusted": 1}),
            ],
        )

        summary = summarize_telemetry(log_path)
        self.assertEqual(summary["source"], "telemetry")
        self.assertEqual(
            summary["match_modes"],
            {
                "total": 7,
                "exact": 4,
                "rstrip": 1,
                "indent_adjusted": 2,
                "fallback_count": 3,
                "fallback_pct": 42.9,
            },
        )
