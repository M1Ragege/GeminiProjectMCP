"""A01: static hints must cover every capability published by a server profile."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server import create_server
from sound_notify import CompletionNotifier
from workspace import Workspace


def hints(annotations):
    return (annotations.readOnlyHint, annotations.destructiveHint,
            annotations.idempotentHint, annotations.openWorldHint)


READ = (True, False, True, False)
READ_EXTERNAL = (True, False, True, True)
CREATE = (False, False, False, False)
CREATE_EXTERNAL = (False, False, False, True)
EDIT = (False, True, False, False)
EDIT_EXTERNAL = (False, True, False, True)


class EffectProfiles(unittest.IsolatedAsyncioTestCase):
    async def catalog(self, *, notify=False, logged=False, **settings):
        with tempfile.TemporaryDirectory() as root, patch("server.UnityBridge"), patch("server.BlenderBridge"):
            notifier = CompletionNotifier(enabled=notify, play_fn=lambda *_: self.fail("unexpected sound"))
            app = create_server(Workspace(root), notifier=notifier,
                                activity_log_path=Path(root) / "mock.jsonl" if logged else None,
                                **settings)
            return {tool.name: hints(tool.annotations) for tool in await app.list_tools()}

    async def test_all_registered_tools_in_full_profile_with_and_without_logging(self):
        # Every new tool needs an explicit assessment, even if the fallback is conservative.
        expected = {
            READ: {"workspace_info", "view_image", "list_files", "search_text", "read_file"},
            READ_EXTERNAL: {"unity_list_tools", "unity_list_resources", "unity_read_resource",
                            "find_folders", "pc_diagnostics"},
            CREATE: {"notify_done", "create_file", "create_directory", "query_project"},
            CREATE_EXTERNAL: {"request_folder_access", "blender_screenshot"},
            EDIT: {"replace_text", "batch_replace", "replace_lines", "move_file", "delete_file"},
            EDIT_EXTERNAL: {"run_code", "unity_screenshot", "unity_run_code", "unity_call_tool",
                            "revoke_folder_access"},
        }
        for logged in (False, True):
            with self.subTest(logged=logged):
                actual = await self.catalog(notify=True, logged=logged, diagnostic_mode=True,
                                            unity_mcp_url="fake", blender_mcp_addr="fake")
                self.assertEqual(actual, {name: effect for effect, names in expected.items() for name in names})

    async def test_callback_in_read_only_sandboxes_and_disabled_notifier(self):
        for notify in (False, True):
            with self.subTest(notify=notify):
                actual = await self.catalog(notify=notify, read_only=True,
                                            unity_mcp_url="fake", blender_mcp_addr="fake")
                self.assertEqual("notify_done" in actual, notify)
                self.assertEqual(actual["query_project"], CREATE if notify else READ)
                self.assertEqual(actual["run_code"], CREATE_EXTERNAL if notify else READ_EXTERNAL)
                self.assertEqual(actual["unity_run_code"], CREATE_EXTERNAL if notify else READ_EXTERNAL)
                self.assertEqual(actual["blender_screenshot"], CREATE_EXTERNAL)
                self.assertNotIn("unity_screenshot", actual)

    async def test_code_mode_implicit_capabilities(self):
        for notify, diagnostics, expected in (
            (False, False, READ), (True, False, CREATE), (False, True, EDIT_EXTERNAL),
        ):
            with self.subTest(notify=notify, diagnostics=diagnostics):
                actual = await self.catalog(notify=notify, read_only=True, code_mode_only=True,
                                            diagnostic_mode=diagnostics)
                self.assertEqual(actual["run_code"], expected)
                self.assertNotIn("revoke_folder_access", actual)
        self.assertEqual((await self.catalog(code_mode_only=True))["run_code"], EDIT_EXTERNAL)

    async def test_unknown_name_never_claims_read_only(self):
        from tool_effects import annotations_for
        annotation = annotations_for("unclassified", read_only=True, unity=False,
                                     blender=False, diagnostics=False, notify=False)
        self.assertEqual(hints(annotation), EDIT_EXTERNAL)
