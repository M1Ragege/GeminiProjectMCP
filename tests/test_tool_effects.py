"""T01/A01. Hints describe possible effects, never grant authorization."""
from mcp.server.fastmcp.exceptions import ToolError

from project_scopes import ProjectScope

if __package__:
    from .test_mcp_contract import OfflineFixture, PROFILES, payload
    from .test_visual_workflow import Editors
else:
    from test_mcp_contract import OfflineFixture, PROFILES, payload
    from test_visual_workflow import Editors


READS = {"workspace_info", "view_image", "read_file", "list_files", "search_text", "unity_list_tools",
         "unity_list_resources", "unity_read_resource", "find_folders", "pc_diagnostics"}
CREATES = {"create_file", "create_directory", "blender_screenshot", "notify_done"}
EDITS = {"replace_text", "batch_replace", "replace_lines", "delete_file", "move_file",
         "unity_screenshot", "unity_call_tool"}
CODE = {"run_code", "query_project", "unity_run_code"}
ACCESS = {"request_folder_access", "revoke_folder_access"}


class ToolEffects(OfflineFixture):
    async def test_hints_follow_the_operation_not_the_transport(self):
        for profile, settings in PROFILES.items():
            app = self.server(**settings)
            with self.subTest(profile=profile):
                for tool in await app.list_tools():
                    name, hints = tool.name, tool.annotations
                    self.assertIsNotNone(hints, name)
                    self.assertIn(name, READS | CREATES | EDITS | CODE | ACCESS)
                    if name in READS:
                        self.assertIs(hints.readOnlyHint, True, name)
                    elif name in ACCESS:
                        self.assertIs(hints.readOnlyHint, False, name)
                    elif name in CODE:
                        writes = name != "query_project" and not settings.get("read_only")
                        access = name == "run_code" and settings.get("diagnostics")
                        has_effect = bool(writes or access or settings.get("notify"))
                        self.assertIs(hints.readOnlyHint, not has_effect, name)
                        if has_effect:
                            self.assertIs(hints.idempotentHint, False, name)
                        if writes and name == "run_code":
                            self.assertIs(hints.destructiveHint, True, name)
                            self.assertIs(hints.openWorldHint, True, name)
                    else:
                        self.assertEqual(
                            (hints.readOnlyHint, hints.destructiveHint, hints.idempotentHint),
                            (False, name in EDITS, False), name,
                        )

    async def test_deny_is_enforced_before_editor_dispatch(self):
        editor = Editors(self.root)
        for readonly, dry_run in ((True, False), (False, True)):
            app = self.server(unity=True, blender=True, editor=editor, code_mode_only=True, read_only=readonly)
            for script in ("unity.execute_code('return 1;')", "blender.execute_code('pass')"):
                with self.subTest(readonly=readonly, dry_run=dry_run, script=script):
                    with self.assertRaises(ToolError):
                        await app.call_tool("run_code", {"code": script, "dry_run": dry_run})
                    self.assertEqual(editor.events, [])
                    self.assertEqual(editor.scripts, [])
            result = await payload(app, "run_code", code="result = exists('Assets')", dry_run=dry_run)
            self.assertIs(result["result"], True)

    async def test_scope_and_filesystem_remain_enforced(self):
        hidden = self.root / "Hidden"
        hidden.mkdir()
        (hidden / "note.txt").write_text("fixture", encoding="utf-8")
        for name in ("Allowed.unity", "Other.unity", "Other.unity.meta"):
            (self.root / "Assets" / name).write_text("fixture", encoding="utf-8")
        self.ws.set_scope(ProjectScope(excluded_dirs=("Hidden",), unity_scenes=("Assets/Allowed.unity",)))
        app = self.server(read_only=True, code_mode_only=True)
        # Scene selection filters discovery, unlike the explicit hidden-folder denial.
        result = await payload(app, "run_code", code="result = walk_files('Assets')")
        self.assertEqual(result["result"], ["Assets/Allowed.unity"])
        for code in ("read_file('Hidden/note.txt')",
                     "read_file('../outside.txt')", "create_file('forbidden.txt', 'no')"):
            with self.subTest(code=code), self.assertRaises(ToolError):
                await app.call_tool("run_code", {"code": code})
        self.assertFalse((self.root / "forbidden.txt").exists())
        self.assertEqual((hidden / "note.txt").read_text(encoding="utf-8"), "fixture")
        app = self.server()
        await app.call_tool("run_code", {"code": "create_file('preview.txt', 'no')", "dry_run": True})
        self.assertFalse((self.root / "preview.txt").exists())
