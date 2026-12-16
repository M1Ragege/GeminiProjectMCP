"""U02: explicit denial inside JSON must veto even a plausible scene and mode."""
import json

from unity_editor import parse_editor_state, parse_project_identity

if __package__:
    from . import test_upgrade_u02 as modes
else:
    import test_upgrade_u02 as modes


GOOD = {"ok": True, "complete": True, "partial": False, "truncated": False, "structured_truncated": False}


class ResourceReceipts(modes.OfflineFixture):
    execute = modes.ProtectedBody.execute

    def test_only_explicit_typed_positive_controls_are_accepted_at_known_levels(self):
        for key, expected in GOOD.items():
            for bad in (not expected, None, int(expected), str(expected)):
                with self.subTest(key=key, bad=bad):
                    for level in ("raw", "data", "editor", "play", "scene"):
                        raw = modes.snapshot()
                        data = raw["data"]
                        editor = data["editor"]
                        nodes = dict(raw=raw, data=data, editor=editor,
                                     play=editor["play_mode"], scene=editor["active_scene"])
                        nodes[level][key] = bad
                        self.assertEqual(parse_editor_state(raw, now=1).mode, "unknown", level)
                    for top in (True, False):
                        info = {"data": {"projectRoot": str(self.root)}}
                        (info if top else info["data"])[key] = bad
                        self.assertIsNone(parse_project_identity(info, self.ws))

    def test_bare_legacy_and_explicitly_complete_observations_still_work(self):
        for value in ({"isPlaying": False}, dict(modes.snapshot(), **GOOD)):
            self.assertTrue(parse_editor_state(value, now=1).stable_edit)
        info = {"projectRoot": str(self.root), **GOOD}
        self.assertIsNotNone(parse_project_identity(info, self.ws))

    async def test_denial_before_edit_or_play_prevents_both_stop_and_body(self):
        for uri in ("editor/state", "project/info"):
            for mode in ("edit", "play"):
                for script in (modes.BODY, modes.SAVE):
                    for key, expected in GOOD.items():
                        with self.subTest(uri=uri, mode=mode, script=script, key=key):
                            editor = modes.ModeEditor(self.root, mode=mode, stop="switch")
                            read = editor.read_resource

                            async def denied(target, **kwargs):
                                raw = await read(target, **kwargs)
                                if target.endswith(uri):
                                    block = raw["contents"][0]
                                    value = json.loads(block["text"])
                                    value[key] = not expected
                                    block["text"] = json.dumps(value)
                                return raw

                            editor.read_resource = denied
                            result = await self.execute(editor, script)
                            self.assertEqual(editor.calls, [])
                            self.assertFalse(result["stop_requested"])
                            self.assertFalse(result["body_dispatched"])

    async def test_last_moment_denial_after_one_stop_never_authorizes_body_or_repeat(self):
        editor = modes.ModeEditor(self.root, mode="play", stop="switch")
        read = editor.read_resource

        async def partial(target, **kwargs):
            raw = await read(target, **kwargs)
            if target.endswith("editor/state") and editor.calls:
                block = raw["contents"][0]
                block["text"] = json.dumps(dict(json.loads(block["text"]), complete=False))
            return raw

        editor.read_resource = partial
        result = await self.execute(editor)
        self.assertEqual(editor.calls, [modes.STOP])
        self.assertTrue(result["stop_requested"])
        self.assertFalse(result["body_dispatched"])
