"""C02: exercise both sandbox bindings against temporary, scoped workspaces."""

import hashlib
import json
from unittest.mock import patch

from code_mode import MAX_OUTPUT_CHARS, SandboxError, run_code, run_query
from project_scopes import ProjectScope
from workspace import Workspace, WorkspaceError

if __package__:
    from .test_mcp_contract import OfflineFixture
else:
    from test_mcp_contract import OfflineFixture


class ReadFileBindingTests(OfflineFixture):
    def setUp(self):
        super().setUp()
        self.path = self.root / "Assets" / "table.txt"
        self.path.write_bytes(b"one\r\ntwo\r\nthree")

    def test_legacy_shape_project_selection_and_keyword_only_options(self):
        other = self.root.parent / "Other"
        (other / "Assets").mkdir(parents=True)
        (other / "Assets" / "table.txt").write_bytes(b"not this project")
        roots = (Workspace(other), self.ws)
        expected = self.ws.read("Assets/table.txt", 1, 2, 2)
        for call in (
            'read_file("Assets/table.txt", 1, 2, 2, "Fixture"',
            'get_project("Fixture").read_file("Assets/table.txt", 1, 2, 2',
        ):
            for args in ("", ", max_output_chars=None", f', if_match="{expected["sha256"]}"'):
                self.assertEqual(run_query(None, call + args + ")", projects=roots)["result"], expected)
            with self.assertRaisesRegex(SandboxError, "TypeError"):
                run_query(None, call + ", 512)", projects=roots)
            bounded = run_query(None, call + ", max_output_chars=512)", projects=roots)["result"]
            self.assertEqual(bounded, dict(expected, next_column=1, truncated=False))

    def test_bad_options_rejected_before_read(self):
        with patch.object(self.ws, "read") as read:
            for args, code in (("max_output_chars=True", "invalid_budget"),
                               ("max_output_chars=48001", "invalid_budget"),
                               ('if_match="bad"', "invalid_value")):
                with self.assertRaisesRegex(WorkspaceError, code):
                    run_query(self.ws, f'read_file("Assets/table.txt", {args})')
            read.assert_not_called()

    async def test_reconstruct_bom_crlf_long_line_both_bindings_and_returned_bytes(self):
        text = 'header\r\n\r\n' + ('\U0001f40d"\\\t\u2028' * 15000) + '\r\nend'
        for encoding in ("utf-8-sig", "utf-16"):
            raw = text.encode(encoding)
            self.path.write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            pieces = []
            line, column = -4, 1
            while line is not None:
                self.assertLess(len(pieces), 20, "cursor did not advance")
                name = 'get_project("Fixture").read_file' if len(pieces) % 2 else "read_file"
                version = f', if_match="{digest}"' if pieces else ""
                code = f'{name}("Assets/table.txt", {line}, 800, {column}, max_output_chars=32000{version})'
                sink = {}
                reply = await run_code(self.ws, code, read_only=True, telemetry_sink=sink)
                page = reply["result"]
                self.assertLessEqual(len(json.dumps(page, ensure_ascii=False)), 32000)
                self.assertEqual(reply["stats"]["read_bytes"], len(page["text"].encode("utf-8")))
                self.assertEqual(reply["stats"]["io_calls"], 1)
                self.assertTrue(page["clamped"])
                self.assertEqual(page["line_count_clamped"], 600)
                self.assertEqual(page["sha256"], digest)
                self.assertEqual(sink.get("truncations", {}), {"read_file_budget": 1} if page["truncated"] else {})
                pieces.append(page["text"])
                line, column = page["next_line"], page["next_column"]
            self.assertIsNone(column)
            self.assertEqual("".join(pieces), text.replace("\r\n", "\n"))

    def test_stale_or_revoked_continuations_do_not_disclose_text(self):
        first = run_query(self.ws, 'read_file("Assets/table.txt", line_count=1, max_output_chars=512)')["result"]
        rest = f'("Assets/table.txt", 2, max_output_chars=512, if_match="{first["sha256"]}")'
        self.path.write_bytes(b"one\r\nnew-content")
        for name in ("read_file", 'get_project("Fixture").read_file'):
            with patch.object(self.ws, "read", wraps=self.ws.read) as read:
                sink = {}
                with self.assertRaisesRegex(WorkspaceError, "version_mismatch") as caught:
                    run_query(self.ws, name + rest, telemetry_sink=sink)
                read.assert_called_once()
                self.assertEqual(sink["stats"]["read_bytes"], 0)
                self.assertNotIn("new-content", str(caught.exception))
        self.ws.set_scope(ProjectScope(excluded_dirs=["Assets"]))
        for name in ("read_file", 'get_project("Fixture").read_file'):
            with self.assertRaises(WorkspaceError) as caught:
                run_query(self.ws, name + rest)
            self.assertNotIn("version_mismatch", str(caught.exception))
            self.assertNotIn("new-content", str(caught.exception))

    def test_stale_partial_cursor_checked_before_decoding_or_column_bounds(self):
        self.path.write_bytes(b"A" * 1400)
        first = run_query(self.ws, 'read_file("Assets/table.txt", max_output_chars=512)')["result"]
        self.assertGreater(first["next_column"], 1)
        for name in ("read_file", 'get_project("Fixture").read_file'):
            for replacement in (b"x", b"", b"\xff\xfe\xff", b"\x80\x81"):
                with self.subTest(name=name, replacement=replacement):
                    self.path.write_bytes(replacement)
                    code = (
                        f'{name}("Assets/table.txt", {first["next_line"]}, 120, {first["next_column"]}, '
                        f'if_match="{first["sha256"]}", max_output_chars=512)'
                    )
                    with patch.object(self.ws, "_read", wraps=self.ws._read) as snapshot:
                        sink = {}
                        with self.assertRaisesRegex(WorkspaceError, "^version_mismatch:"):
                            run_query(self.ws, code, telemetry_sink=sink)
                        snapshot.assert_called_once()
                        self.assertEqual(sink["stats"]["io_calls"], 1)
                        self.assertEqual(sink["stats"]["read_bytes"], 0)

    def test_version_on_large_file_rejected_before_streaming_but_after_scope(self):
        self.path.write_bytes(b"\x80" * 1500)
        with patch("workspace.FILE_LIMIT", 1024), patch.object(
            self.ws, "_read_large_window", wraps=self.ws._read_large_window,
        ) as stream:
            for name in ("read_file", 'get_project("Fixture").read_file'):
                digest = "a" * 64
                code = f'{name}("Assets/table.txt", 1, 120, 123, if_match="{digest}")'
                self.ws.set_scope(None)
                with self.assertRaisesRegex(WorkspaceError, "^version_unavailable:"):
                    run_query(self.ws, code)
                self.ws.set_scope(ProjectScope(excluded_dirs=["Assets"]))
                with self.assertRaises(WorkspaceError) as caught:
                    run_query(self.ws, code)
                self.assertNotIn("version_", str(caught.exception))
            stream.assert_not_called()

    def test_unversioned_calls_do_not_pass_new_keyword_to_legacy_readers(self):
        for options in ("", ", max_output_chars=512"):
            with patch.object(self.ws, "read", wraps=self.ws.read) as reader:
                run_query(self.ws, f'read_file("Assets/table.txt"{options})')
                reader.assert_called_once_with("Assets/table.txt", 1, 120, 1)

    def test_streamed_large_file_is_not_versioned(self):
        for encoding in ("utf-8-sig", "utf-16"):
            raw = ("row\r\n" * 700).encode(encoding)
            self.path.write_bytes(raw)
            with patch("workspace.FILE_LIMIT", 1024):
                code = 'get_project("Fixture").read_file("Assets/table.txt", -300, 600, max_output_chars=512'
                page = run_query(self.ws, code + ")")["result"]
                self.assertTrue(page["read_only_large"])
                self.assertIsNone(page["sha256"])
                self.assertEqual(page["start_line"], 401)
                self.assertEqual(page["next_line"], 401 + page["text"].count("\n"))
                self.assertLessEqual(len(json.dumps(page, ensure_ascii=False)), 512)
                with self.assertRaisesRegex(WorkspaceError, "version_unavailable"):
                    run_query(self.ws, code + f', if_match="{hashlib.sha256(raw).hexdigest()}")')

    async def test_stdout_and_outcome_keep_structured_page_legacy_and_v1(self):
        self.path.write_bytes(b"z" * 70000)
        app = self.server(code_mode_only=True, read_only=True)
        code = r'print("\n" * 20000); result = read_file("Assets/table.txt", max_output_chars=48000)'
        old = await app.call_tool("run_code", {"code": code})
        current = await app.call_tool("run_code", {"code": code, "outcome_version": 1})
        self.assertFalse(current.isError)
        legacy = json.loads(old[0].text)
        self.assertEqual(legacy["result"], current.structuredContent["result"])
        for reply in (legacy, current.structuredContent):
            self.assertTrue(reply["stdout_truncated"])
            page = reply["result"]
            self.assertEqual((page["next_line"], page["next_column"]), (1, 1 + len(page["text"])))
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False)), 48000)
        self.assertLessEqual(len(current.content[0].text), MAX_OUTPUT_CHARS)

    async def test_oversize_after_write_keeps_preview_not_a_script_cursor(self):
        self.path.write_bytes(b"q" * 70000)
        reply = await run_code(self.ws, """
create_file("once.txt", "saved")
page = read_file("Assets/table.txt", max_output_chars=47000)
result = [page, page]
""")
        self.assertTrue(reply["truncated"])
        self.assertIsNone(reply["result"])
        self.assertNotIn("next_column", reply)
        self.assertIn("result_preview", reply)
        self.assertEqual(reply["stats"]["write_ops"], 1)
        self.assertEqual((self.root / "once.txt").read_bytes(), b"saved")
