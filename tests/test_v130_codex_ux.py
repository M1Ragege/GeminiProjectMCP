"""Code Mode #10: bounded discovery and advisory corrections on inert bindings only."""

import ast
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from api_discovery import MAX_HELP_BYTES, MAX_HINT_BYTES, addressed_help, call_hint
import code_mode as cm
from diagnostics import ProjectRegistry


def fixture(path, /, count=1, *extra, summary, limit=2, **options):
    raise AssertionError("a discovery operation invoked the fixture")


class Boundaries(unittest.TestCase):
    def test_compact_required_and_offset_validation(self):
        members = {"query": fixture}
        page = addressed_help("files", members, detail="compact")
        self.assertEqual(page["items"], [{"name": "query", "required": ["path", "summary"]}])
        self.assertIsNone(page["next_offset"])
        for offset in (-1, True, False, 1.0, "1", 1_048_577):
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                addressed_help("files", members, offset=offset)

    def test_escaped_byte_cap_pages_every_visible_binding_exactly_once(self):
        def wide(value="界" * 1100):
            raise AssertionError("unexpected dispatch")

        members = {f"row_{n:02}": wide for n in reversed(range(25))}
        members.update(_row_private=wide, row_disabled=wide)
        seen = []
        offset = 0
        while offset is not None:
            page = addressed_help("files", members, query="row", limit=20, offset=offset,
                                  availability={"row_disabled": "disabled"})
            self.assertLessEqual(len(json.dumps(page).encode()), MAX_HELP_BYTES)
            self.assertTrue(0 < len(page["items"]) < 20)
            self.assertEqual(page["matched"], 25)
            seen.extend(card["name"] for card in page["items"])
            offset = page["next_offset"]
            if offset is not None:
                self.assertEqual(offset, len(seen))
            self.assertIs(page["truncated"], offset is not None)
        self.assertEqual(seen, [f"row_{n:02}" for n in range(25)])

    def test_single_oversize_item_cannot_stall_and_has_compact_fallback(self):
        def huge(value="界" * 4000):
            raise AssertionError("unexpected dispatch")

        with self.assertRaisesRegex(ValueError, "compact"):
            addressed_help("files", {"item": huge}, name="item")
        compact = addressed_help("files", {"item": huge}, name="item", detail="compact")
        self.assertEqual(compact["items"], [{"name": "item", "required": []}])

    def test_bounded_no_hints_for_unverified_or_ambiguous_candidates(self):
        missing = addressed_help("files", {"read_file": fixture}, name="read_flie",
                                 availability={"read_file": "unverified"})
        self.assertEqual(missing["suggestions"], [])
        for name in ("read_flie" + "x" * 5000, "_read_file", "other.read_file"):
            self.assertEqual(call_hint("files", name, {"read_file": fixture}), "")
        self.assertEqual(call_hint("files", "read_file", {"read_file": fixture},
                                   callee=fixture, argc=1, keywords=["summary"]), "")
        self.assertEqual(call_hint("files", "read_filetext", {"read_file": fixture, "read_text": fixture}), "")
        hint = call_hint("files", "read_flie", {"read_file": fixture})
        self.assertTrue(0 < len(hint.encode()) <= MAX_HINT_BYTES)


class DiscoverySandbox(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.deny = Mock(side_effect=AssertionError("unexpected access"))
        self.addCleanup(self.deny.assert_not_called)
        for target in ("socket.socket.connect", "socket.getaddrinfo", "asyncio.open_connection", "subprocess.Popen.__init__"):
            self.enterContext(patch(target, self.deny))
        self.enterContext(patch.multiple(cm, search_backend_info=dict, csharp_parser_info=dict,
                                         unity_index_backend_info=dict))
        self.ws = SimpleNamespace(root=Path("synthetic"), read=self.deny, exists=self.deny)

    def sandbox(self, *, dispatch=True, **options):
        no = self.deny
        unity = cm.UnityCodeBindings("unused", False, no, no, no, call_tool=no if dispatch else None)
        blender = cm.BlenderCodeBindings("unused", False, no, supports_receipts=True, supports_read_veto=True,
                                         supports_snapshot_audit=True)
        return cm._Sandbox(self.ws, unity=unity, blender=blender, timeout=5, allow_writes=True, **options)

    async def test_wf07_direct_typo_and_bad_arguments_never_dispatch(self):
        for call, prefix, expected in (
            ('read_flie("private-marker")', "NameError", "Did you mean read_file?"),
            ('read_file("private-marker", line_conut=8)', "TypeError", "Did you mean 'line_count'?"),
            ('read_file()', "TypeError", "Signature: read_file(path,"),
        ):
            with self.subTest(call=call), self.assertRaises(cm.SandboxError) as caught:
                await cm.run_code(self.ws, "result = " + call, read_only=True)
            error = str(caught.exception)
            self.assertTrue(error.startswith(prefix + ":"))
            self.assertIn(expected, error)
            self.assertIn("if_match", error)
            self.assertNotIn("private-marker", error)

    def test_no_keyword_suggestion_that_would_duplicate_a_bound_argument(self):
        with self.assertRaises(TypeError) as err:
            self.sandbox().execute('read_file("fixture", paht="second")')
        self.assertNotIn("Did you mean 'path'", str(err.exception))
        self.assertIn("Signature: read_file(", str(err.exception))

    def test_unknown_names_writes_aliases_and_shadowing_have_no_automatic_hint(self):
        for code in ("create_flle()", "run_tsets()", "read_file = 42\nread_flie()",
                     "read_file = lambda: 1\nread_file(line_conut=2)",
                     "probe = read_file\nprobe(line_conut=2)", "result = read_flie",
                     "unity = {}\nunity.hierachy()", "blender.prepare_assset()"):
            with self.subTest(code=code), self.assertRaises((NameError, TypeError, AttributeError, cm.SandboxError)) as err:
                self.sandbox().execute(code)
            self.assertNotIn("Did you mean", str(err.exception))
            self.assertNotIn("Signature:", str(err.exception))

    def test_exact_extension_methods_filtered_on_revocation_and_dry_run(self):
        registry = ProjectRegistry((self.ws,))
        sandbox = self.sandbox(registry=registry)
        expr = """result = [
    api_help('unity', name='hierarchy'), api_help('blender',name='inspect_mesh'),
    api_help('unity', name='review_ui'), available_apis(effective=True)['extensions']]"""
        with patch.object(registry, "is_read_only", return_value=False) as policy:
            unity, blender, ui, inventory = sandbox.execute(expr)["result"]
            self.assertTrue(unity["items"] and blender["items"] and ui["items"])
            self.assertIn("hierarchy", inventory["unity"])
            policy.return_value = True
            for restricted in (sandbox, self.sandbox(dry_run=True)):
                unity, blender, ui, inventory = restricted.execute(expr)["result"]
                self.assertFalse(unity["items"] or blender["items"])
                self.assertEqual(ui["items"][0]["name"], "unity.review_ui")
                self.assertNotIn("hierarchy", inventory["unity"])
                self.assertNotIn("inspect_mesh", inventory.get("blender", []))
                for call in ("unity.hierachy()", "blender.inspect_mseh([])"):
                    with self.assertRaises(AttributeError) as failure:
                        restricted.execute(call)
                    self.assertNotIn("Did you mean", str(failure.exception))

    def test_extension_typos_only_when_the_binding_is_enabled(self):
        for call, text in (("unity.hierachy()", "unity.hierarchy"),
                           ("unity.hierarchy(limti=2)", "'limit'"),
                           ("blender.inspect_mseh()", "blender.inspect_mesh")):
            with self.subTest(call=call), self.assertRaises((AttributeError, TypeError)) as err:
                self.sandbox().execute(call)
            self.assertIn(f"Did you mean {text}?", str(err.exception))
        with self.assertRaises(AttributeError) as hidden:
            self.sandbox(dispatch=False).execute("unity.hierachy()")
        self.assertNotIn("unity.hierarchy", str(hidden.exception))

    async def test_legacy_unity_read_only_policy_is_independent_of_file_permissions(self):
        bridge = SimpleNamespace(call_tool=self.deny)
        for restricted in (True, False):
            with self.subTest(read_only=restricted):
                reply = await cm.run_unity_code(self.ws, bridge, "api_help('unity', name='batch')",
                                                read_only=restricted)
                self.assertEqual(reply["result"]["matched"], int(not restricted))

    def test_examples_bind_to_real_functions_without_editor_probes(self):
        sb = self.sandbox(job_callback=self.deny)
        for topic, names in (
            ("files", ["list_files", "read_version", "search_text", "code_context", "job_status"]),
            ("unity", ["hierarchy"]), ("blender", ["inspect_mesh"]),
        ):
            for name in names:
                with self.subTest(topic=topic, name=name):
                    card, = sb.execute(f"api_help({topic!r}, name={name!r}, detail='contract')")["result"]["items"]
                    fn = (sb._help_aliases if topic == "files" else sb.namespaces[topic]._members)[name]
                    call = ast.parse(card["example"], mode="eval").body
                    self.assertEqual(ast.unparse(call.func), card["name"])
                    inspect.signature(fn).bind(*call.args, **{kw.arg: kw.value for kw in call.keywords})
        self.assertEqual((sb.io_calls, sb.unity_calls, sb.blender_calls, sb.write_ops), (0, 0, 0, 0))

    async def test_legacy_menus_and_same_task_compact_required_arguments(self):
        report = await cm.run_code(self.ws, """result = [
    api_help(), api_help(offset=0), api_help(query='read_'),
    api_help(query='read_', detail='compact')]""", read_only=True)
        legacy, first, signatures, compact = report["result"]
        self.assertIn("api_help(topic='files')", legacy.splitlines())
        self.assertIn("available_apis()", legacy.splitlines())
        self.assertEqual(first["next_offset"], len(first["items"]))
        expected = []
        for card in signatures["items"]:
            fn = ast.parse("def " + card["signature"] + ": pass").body[0]
            args = fn.args
            positional = args.posonlyargs + args.args
            required = [p.arg for p in positional[:len(positional) - len(args.defaults)]]
            required.extend(p.arg for p, v in zip(args.kwonlyargs, args.kw_defaults) if v is None)
            expected.append({"name": fn.name, "required": required})
        self.assertEqual(compact["items"], expected)
        self.assertLess(len(json.dumps(compact).encode()), len(json.dumps(signatures).encode()))
        self.assertEqual(report["stats"]["io_calls"], 0)

    def test_multiple_projects_require_selection_no_automatic_hint_or_root_disclosure(self):
        another = SimpleNamespace(root=Path("private-marker"))
        sb = cm._Sandbox(None, projects=(self.ws, another), timeout=4, allow_writes=True)
        page = sb.execute("api_help(name='read_file', detail='contract')")["result"]
        self.assertIs(page["project_required"], True)
        self.assertEqual(page["items"][0]["availability"], "unverified")
        self.assertNotIn("private-marker", json.dumps(page))
        with self.assertRaises(NameError) as err:
            sb.execute("read_flie()")
        self.assertNotIn("Did you mean", str(err.exception))

    async def test_read_cursor_reuses_only_matching_hash_and_no_automatic_retry(self):
        digest = "a" * 64
        self.ws.read = Mock(side_effect=[
            dict(text="ok", sha256=digest, start_line=1, end_line=1, total_lines=2, next_line=2),
            dict(text="changed", sha256="b" * 64, start_line=2, end_line=2, total_lines=2, next_line=None),
        ])
        with self.assertRaisesRegex(cm.WorkspaceError, "version_mismatch"):
            await cm.run_code(self.ws, """a = read_file('sample', line_count=1, max_output_chars=512)
result = read_file('sample', start_line=a['next_line'], start_column=a['next_column'],
                   max_output_chars=512, if_match=a['sha256'])""", read_only=True)
        self.assertEqual(self.ws.read.call_count, 2)
        self.ws.read.assert_called_with("sample", 2, 120, 1, if_match=digest)

    async def test_job_status_waits_on_same_id_and_body_failure_is_not_a_bind_error(self):
        calls = []

        def poll(root, kind, filters, job_id, *, wait_ms=0):
            calls.append((root, kind, filters, job_id, wait_ms))
            raise TypeError("callback failed")

        with self.assertRaises(cm.SandboxError) as err:
            await cm.run_code(self.ws, "result = job_status('job', wait_ms=2500)", job_callback=poll)
        self.assertEqual(str(err.exception), "TypeError: callback failed")
        self.assertEqual(calls, [(self.ws.root, None, None, "job", 2500)])
        with self.assertRaisesRegex(cm.SandboxError, "Did you mean 'wait_ms'"):
            await cm.run_code(self.ws, "result = job_status('job', wait_sm=2500)", job_callback=poll)
        self.assertEqual(len(calls), 1)
