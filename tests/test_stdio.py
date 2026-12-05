import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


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

    async def test_real_mcp_round_trip_from_list_to_atomic_edit(self):
        async with self.server() as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                self.assertEqual({item.name for item in (await client.list_tools()).tools},
                                 {"workspace_info", "list_files", "search_text",
                                  "read_file", "query_project", "run_code", "replace_text", "batch_replace",
                                  "replace_lines", "create_file", "create_directory", "move_file"})
                tree = output(await client.call_tool("list_files", {"depth": 3}))
                self.assertIn({"name": "calculator.py", "type": "file",
                               "path": "src/calculator.py"}, tree["entries"])
                hits = output(await client.call_tool("search_text", {"query": "MULTIPLY", "glob": "*.py"}))
                self.assertEqual(hits["matches"][0]["path"], "src/calculator.py")
                read = output(await client.call_tool("read_file", {"path": "src/calculator.py"}))
                arguments = {"path": read["path"], "sha256": read["sha256"],
                             "old_text": "return a + b", "new_text": "return a * b"}
                preview = output(await client.call_tool("replace_text", {**arguments, "dry_run": True}))
                self.assertFalse(preview["written"])
                self.assertEqual(self.file.read_bytes(), self.original)
                change = output(await client.call_tool("replace_text", arguments))
                self.assertTrue(change["written"])
                self.assertEqual(change["sha256"], preview["new_sha256"])
                self.assertEqual(self.file.read_bytes(), self.original.replace(b"a + b", b"a * b"))
                self.assertTrue((await client.call_tool("replace_text", arguments)).isError)

    async def test_creating_and_moving_files_never_overwrites_a_destination(self):
        async with self.server() as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                created = await client.call_tool("create_directory", {"path": "src/notes"})
                self.assertFalse(created.isError)
                args = {"path": "src/notes/plan.txt", "text": "new note\n"}
                created = await client.call_tool("create_file", args)
                self.assertFalse(created.isError)
                self.assertTrue((await client.call_tool("create_file", {**args, "text": "overwrite"})).isError)
                for destination in ("../outside.py", "src/calculator.py", ".git/config"):
                    attempted = await client.call_tool("move_file", {
                        "path": args["path"], "destination": destination,
                    })
                    self.assertTrue(attempted.isError, destination)
                moved = await client.call_tool("move_file", {
                    "path": args["path"], "destination": "src/plan.txt",
                })
                self.assertFalse(moved.isError)
        self.assertFalse((self.root / args["path"]).exists())
        self.assertEqual((self.root / "src/plan.txt").read_bytes(), b"new note\n")
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertEqual(self.outside.read_bytes(), b"outside\n")

    async def test_larger_files_and_line_edits_preserve_utf16_and_line_breaks(self):
        long_line = "x" * (1024 * 1024 + 10)
        (self.root / "large.txt").write_text(long_line + "\n" + "match\n" * 45, encoding="utf-8")
        utf16 = self.root / "utf16.txt"
        utf16.write_bytes(("старое\r\n" * 150 + "последняя").encode("utf-16"))
        async with self.server() as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                page = output(await client.call_tool("list_files", {"page_size": 1}))
                self.assertEqual(len(page["entries"]), 1)
                self.assertEqual(page["next_offset"], 1)
                hits = output(await client.call_tool("search_text", {"query": "match", "max_matches": 50}))
                self.assertEqual(len(hits["matches"]), 45)
                read = output(await client.call_tool("read_file", {"path": "large.txt"}))
                self.assertEqual(read["text"], long_line[:64_000])
                continuation = output(await client.call_tool("read_file", {
                    "path": "large.txt", "start_line": read["next_line"], "start_column": read["next_column"],
                }))
                self.assertEqual(continuation["text"], long_line[64_000:128_000])
                read = output(await client.call_tool("read_file", {"path": utf16.name, "line_count": 300}))
                self.assertEqual(read["total_lines"], 151)
                args = {"path": utf16.name, "sha256": read["sha256"],
                        "start_line": 1, "end_line": 150, "new_text": "новое"}
                preview = output(await client.call_tool("replace_lines", {**args, "dry_run": True}))
                self.assertFalse(preview["written"])
                self.assertEqual(utf16.read_bytes().decode("utf-16"), "старое\r\n" * 150 + "последняя")
                changed = output(await client.call_tool("replace_lines", args))
                self.assertEqual(changed["sha256"], preview["new_sha256"])
                self.assertTrue((await client.call_tool("replace_lines", args)).isError)
        self.assertEqual(utf16.read_bytes().decode("utf-16"), "новое\r\nпоследняя")

    async def test_paths_and_hard_links_cannot_leave_the_selected_project(self):
        os.link(self.outside, self.root / "outside-link.py")
        async with self.server() as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                for path in ("../outside.py", str(self.outside), "src/calculator.py:alternate",
                             "outside-link.py", "\\\\host\\share\\file.txt"):
                    with self.subTest(path=path):
                        result = await client.call_tool("read_file", {"path": path})
                        self.assertTrue(result.isError)

    async def test_read_only_mode_does_not_offer_the_edit_tool(self):
        async with self.server("--read-only") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                self.assertEqual({item.name for item in (await client.list_tools()).tools},
                                 {"workspace_info", "list_files", "search_text", "read_file", "query_project"})
                info = output(await client.call_tool("workspace_info"))
                self.assertTrue(info["read_only"])
                self.assertEqual(self.file.read_bytes(), self.original)

    async def test_client_can_select_only_a_configured_project(self):
        second = self.root.parent / "website"
        second.mkdir()
        (second / "index.txt").write_text("Website contents", encoding="utf-8")
        async with self.server("--root", str(second)) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                info = output(await client.call_tool("workspace_info"))
                self.assertEqual([project["name"] for project in info["projects"]],
                                 [self.root.name, second.name])
                result = await client.call_tool("read_file", {"path": "index.txt", "project": "website"})
                self.assertEqual(output(result)["text"], "Website contents")
                listing = output(await client.call_tool("list_files", {"project": second.as_posix()}))
                self.assertEqual(listing["entries"][0]["name"], "index.txt")
                for project in ("", str(self.root.parent)):
                    denied = await client.call_tool("list_files", {"project": project})
                    self.assertTrue(denied.isError)

    async def test_batch_replace_applies_multiple_edits_atomically_and_rejects_overlaps(self):
        target = self.root / "src" / "multi.py"
        original = b"\xef\xbb\xbfALPHA = 1\r\nBETA = 2\r\nGAMMA = 3\r\n"
        target.write_bytes(original)
        async with self.server() as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                read = output(await client.call_tool("read_file", {"path": "src/multi.py"}))
                edits = [
                    {"old_text": "GAMMA = 3", "new_text": "GAMMA = 30"},
                    {"old_text": "ALPHA = 1", "new_text": "ALPHA = 10"},
                    {"old_text": "BETA = 2", "new_text": "BETA = 20"},
                ]
                preview = output(await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": read["sha256"],
                    "edits": edits, "dry_run": True,
                }))
                self.assertFalse(preview["written"])
                self.assertEqual(preview["edits_applied"], 3)
                self.assertEqual(target.read_bytes(), original)

                # Overlapping edits must fail atomically without modifying the file
                overlap = await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": read["sha256"],
                    "edits": [
                        {"old_text": "ALPHA = 1\nBETA = 2", "new_text": "A = 1\nB = 2"},
                        {"old_text": "BETA = 2\nGAMMA = 3", "new_text": "B = 20\nG = 30"},
                    ],
                })
                self.assertTrue(overlap.isError)
                self.assertEqual(target.read_bytes(), original)

                # Missing second excerpt must fail atomically without modifying the file
                partial = await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": read["sha256"],
                    "edits": [
                        {"old_text": "ALPHA = 1", "new_text": "ALPHA = 99"},
                        {"old_text": "DELTA = 4", "new_text": "DELTA = 40"},
                    ],
                })
                self.assertTrue(partial.isError)
                self.assertEqual(target.read_bytes(), original)

                # Apply all 3 edits in one atomic call
                applied = output(await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": read["sha256"], "edits": edits,
                }))
                self.assertTrue(applied["written"])
                self.assertEqual(applied["edits_applied"], 3)
                self.assertEqual(applied["sha256"], preview["new_sha256"])
                self.assertEqual(
                    target.read_bytes(),
                    b"\xef\xbb\xbfALPHA = 10\r\nBETA = 20\r\nGAMMA = 30\r\n",
                )

                # Stale sha256 must be rejected
                stale = await client.call_tool("batch_replace", {
                    "path": "src/multi.py", "sha256": read["sha256"], "edits": edits,
                })
                self.assertTrue(stale.isError)

    async def test_code_mode_flag_exposes_minimal_toolset_for_writable_and_read_only(self):
        async with self.server("--code-mode") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
                self.assertEqual(
                    {item.name for item in (await client.list_tools()).tools},
                    {"workspace_info", "run_code"},
                )
                info = output(await client.call_tool("workspace_info"))
                self.assertTrue(info["code_mode"])
                self.assertFalse(info["read_only"])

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
                await client.initialize()
                self.assertEqual(
                    {item.name for item in (await client.list_tools()).tools},
                    {"workspace_info", "run_code"},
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

    async def test_read_file_tool_supports_negative_start_line(self):
        (self.root / "src" / "tail.log").write_text(
            "".join(f"row {i}\n" for i in range(1, 21)),
            encoding="utf-8",
        )
        async with self.server("--read-only") as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as client:
                await client.initialize()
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
