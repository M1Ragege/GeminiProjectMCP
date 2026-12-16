"""Synthetic server-build fingerprints only; no client or live-server checks."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from activity_log import mcp_build_id


class ServerBuildManifest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.sources = {
            "visual_intent.py": b"intent = 1\n",
            "ui_audit.py": b"audit = 2\n",
            "_blender_read_observation.py": b"observation = 3\n",
            "blender_audit.py": b"blender_audit = 4\n",
        }
        for name, data in self.sources.items():
            (self.root / name).write_bytes(data)
        self.original = mcp_build_id(self.root)
        self.assertRegex(self.original, r"^[0-9a-f]{12}$")

    def test_each_visual_source_tracks_content_but_not_line_endings(self):
        for name, data in self.sources.items():
            with self.subTest(source=name):
                source = self.root / name
                source.write_bytes(data.replace(b"\n", b"\r\n"))
                self.assertEqual(mcp_build_id(self.root), self.original)
                source.write_bytes(data + b"# edit\n")
                changed = mcp_build_id(self.root)
                source.write_bytes(data)
                self.assertNotEqual(changed, self.original)
                self.assertEqual(mcp_build_id(self.root), self.original)

    def test_missing_is_stable_and_differs_from_present_or_empty(self):
        for name, data in self.sources.items():
            with self.subTest(source=name):
                source = self.root / name
                source.unlink()
                missing = mcp_build_id(self.root)
                self.assertEqual(mcp_build_id(self.root), missing)
                source.write_bytes(b"")
                empty = mcp_build_id(self.root)
                source.write_bytes(data)
                self.assertNotIn(missing, (self.original, empty))
                self.assertEqual(mcp_build_id(self.root), self.original)

    def test_nonserver_edits_do_not_change_the_fingerprint(self):
        for name in ("codex_relay.py", "launcher_server.py", "launcher_ui.html",
                     "native/mcp_fastcore/src/lib.rs", "tests/test_upgrade_build_manifest.py",
                     "private_prototype.py"):
            with self.subTest(excluded=name):
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                for data in (b"first", b"second"):
                    path.write_bytes(data)
                    self.assertEqual(mcp_build_id(self.root), self.original)
