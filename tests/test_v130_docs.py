"""Executable examples in the 1.3 Code Mode guide: synthetic projects, no editor or server."""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import code_mode as cm
from project_scopes import ProjectScope


class GuideExamples(unittest.TestCase):
    def setUp(self):
        deny = Mock(side_effect=AssertionError("unexpected dispatch"))
        self.addCleanup(deny.assert_not_called)
        for name in ("socket.socket.connect", "socket.getaddrinfo", "asyncio.open_connection",
                     "subprocess.Popen.__init__"):
            self.enterContext(patch(name, deny))
        self.enterContext(patch.multiple(cm, search_backend_info=dict, csharp_parser_info=dict,
                                         unity_index_backend_info=dict))
        ws = SimpleNamespace(root=Path("Fixture"), read=deny, exists=deny, active_scope=ProjectScope)
        unity = cm.UnityCodeBindings("unused", False, deny, deny, deny, call_tool=deny)
        blender = cm.BlenderCodeBindings("unused", False, deny, supports_receipts=True,
                                         supports_read_veto=True, supports_snapshot_audit=True)
        self.sb = cm._Sandbox(ws, unity=unity, blender=blender, timeout=5, allow_writes=True)

    def test_first_contact_addresses_extensions_without_dispatch(self):
        bindings = self.sb.execute("result = available_apis(effective=True)['extensions']")["result"]
        for topic, name in (("files", "unity_asset_report"), ("unity", "hierarchy"),
                            ("blender", "review_model")):
            self.assertIn(name, bindings[topic])
            page = self.sb.execute(f"result = api_help({topic!r}, name={name!r})")["result"]
            self.assertEqual(page["matched"], 1)
            expected = name if topic == "files" else topic + "." + name
            self.assertEqual(page["items"][0]["name"], expected)
        page = self.sb.execute("result = api_help('files', query='read_', detail='compact', limit=8, offset=0)")["result"]
        self.assertIn({"name": "read_file", "required": ["path"]}, page["items"])
        self.assertEqual((self.sb.io_calls, self.sb.unity_calls, self.sb.blender_calls), (0, 0, 0))

    def test_scene_and_play_plans_do_not_claim_live_changes(self):
        result = self.sb.execute("""
scene = "Assets/ProjectFiles-TestLab/Play.unity"
edits = unity.plan_scene_edits([
    {"op": "create", "key": "box", "name": "Box"},
    {"op": "add_component", "target": "box", "component": "BoxCollider"}
], scene=scene)
play = unity.playtest([{"op": "exists", "path": "Box", "equals": True}],
                      project="Fixture", scene=scene)
result = [edits, play]
""")["result"]
        edits, play = result
        self.assertEqual((edits["effect"], edits["observed"], edits["apply_enabled"]), ("none", False, False))
        self.assertEqual((play["status"], play["started"], play["passed"]), ("planned", False, None))
        self.assertEqual((self.sb.write_ops, self.sb.unity_calls, self.sb.blender_calls), (0, 0, 0))
