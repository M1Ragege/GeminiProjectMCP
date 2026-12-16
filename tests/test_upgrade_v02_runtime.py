"""V02 through registered run_code with memory-only bridge doubles."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ImageContent, TextContent

from blender_bridge import BlenderBridgeError
from unity_bridge import UnityBridgeError
from visual_intent import VisualOptions
from visual_review import VisualReview

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_upgrade_u03 import DENIED, OK, READ, WRITE, envelope, native_reply, row
    from .test_upgrade_v01_runtime import PREP, RAW, png, reply
else:
    from test_mcp_contract import OfflineFixture
    from test_upgrade_u03 import DENIED, OK, READ, WRITE, envelope, native_reply, row
    from test_upgrade_v01_runtime import PREP, RAW, png, reply


UI = ("manage_ui", {"action": "modify"})
FALLBACK = {"target": "Lamp", "fallback": "capture_if_allowed", "max_extra_frames": 1}


class Runtime(OfflineFixture):
    def editor(self, responses, *, native=False, resize=False, blender=None):
        return SimpleNamespace(
            url="http://127.0.0.1:9999/mcp", address="127.0.0.1:9876", close=AsyncMock(),
            supports_tool=AsyncMock(side_effect=lambda name: native if name == "batch_execute" else resize),
            call_tool=AsyncMock(side_effect=responses),
            capture_viewport_screenshot=AsyncMock(side_effect=blender),
            send_command=AsyncMock(side_effect=AssertionError("unexpected Blender command")),
        )

    async def run_v2(self, editor, code, *, visual="auto", options=None, blender=False,
                     dry_run=False, read_only=False):
        app = self.server(unity=True, blender=blender, editor=editor, code_mode_only=True, read_only=read_only)
        result = await app.call_tool("run_code", dict(
            code=code, visual=visual, outcome_version=1, dry_run=dry_run,
            visual_options=options if options is not None else {},
        ))
        self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
        self.assertEqual([b.type for b in result.content].count("text"), 1)
        return result

    async def test_only_run_code_offers_options_and_v1_is_required_before_effects(self):
        editor = self.editor([])
        app = self.server(unity=True, editor=editor)
        tools = await app.list_tools()
        self.assertEqual([t.name for t in tools if "visual_options" in t.inputSchema["properties"]], ["run_code"])
        args = dict(code='create_file("invalid.txt","x")\nrun_tests()', visual="scene_view")
        with patch("server.execute_code_mode", new_callable=AsyncMock) as execute:
            for options in ({}, FALLBACK):
                with self.assertRaisesRegex(ToolError, "requires explicit outcome_version=1"):
                    await app.call_tool("run_code", dict(args, visual_options=options))
            for options in ({"max_extra_frames": True}, {"target": "\n"}, {"fallback": "repeat"},
                            {"include_assertions": 1}, {"media": True}, {"restore_failed": False}):
                with self.subTest(options=options):
                    invalid = await app.call_tool("run_code", dict(args, visual_options=options, outcome_version=1))
                    self.assertTrue(invalid.isError)
                    outcome = invalid.structuredContent["outcome"]
                    self.assertEqual((outcome["effect"], outcome["issues"][0]["code"]),
                                     ("none", "INVALID_VISUAL_OPTIONS"))
                    self.assertFalse(outcome["issues"][0]["dispatched"])
            execute.assert_not_awaited()
        editor.call_tool.assert_not_awaited()
        editor.supports_tool.assert_not_awaited()
        self.assertFalse((self.root / "invalid.txt").exists())

    async def test_raw_options_reject_strings_before_sdk_json_coercion(self):
        editor = self.editor([])
        app = self.server(unity=True, editor=editor)
        with patch("server.execute_code_mode", new_callable=AsyncMock, return_value={"result": 1}) as execute:
            for version in ({}, {"outcome_version": 1}):
                for value in ("null", "{}", '{"fallback":"suggest"}', [], 0, False):
                    with self.subTest(version=version, value=value), self.assertRaisesRegex(ToolError, "visual_options"):
                        await app.call_tool("run_code", dict(version, visual_options=value, code="run_tests()"))
            execute.assert_not_awaited()
        editor.call_tool.assert_not_awaited()
        editor.supports_tool.assert_not_awaited()

    async def test_null_and_omitted_keep_legacy_shapes_with_and_without_v1(self):
        for version in ({}, {"outcome_version": 1}):
            for mode in ({}, {"visual_options": None}):
                with self.subTest(version=version, mode=mode):
                    data = png("red")
                    editor = self.editor([reply(data), reply(data)])
                    app = self.server(unity=True, editor=editor, code_mode_only=True)
                    result = await app.call_tool("run_code", dict(
                        version, **mode, code="result=1", visual="game_view"))
                    payload = result.structuredContent
                    self.assertEqual("outcome" in payload, bool(version))
                    self.assertEqual("visual_report" in payload, bool(version))
                    self.assertNotIn("uncovered_views", payload.get("visual_report", {}))
                    self.assertNotIn("fallback", payload.get("visual_report", {}))
                    self.assertEqual([b.data for b in result.content[1:]], [data, data])

    async def test_read_only_dry_run_or_disabled_fails_before_operation_or_either_view(self):
        for profile in ({"read_only": True}, {"dry_run": True}, {}):
            with self.subTest(profile=profile):
                editor = self.editor([])
                with patch("server.execute_code_mode", new_callable=AsyncMock) as execute:
                    result = await self.run_v2(editor, "result=1", visual="both", options=FALLBACK, **profile)
                    execute.assert_not_awaited()
                self.assertTrue(result.isError)
                outcome = result.structuredContent["outcome"]
                self.assertEqual((outcome["effect"], outcome["issues"][0]["code"]), ("none", "CAPTURE_NOT_ALLOWED"))
                report = result.structuredContent["visual_report"]
                self.assertEqual(report["frames"], [])
                self.assertEqual(report["fallback"], [{"kind": "inspect", "reason": "CAPTURE_NOT_ALLOWED"}])
                editor.call_tool.assert_not_awaited()
                editor.supports_tool.assert_not_awaited()

    async def test_statistics_state_media_and_csharp_do_not_start_a_pair(self):
        calls = [("manage_graphics", {"action": "stats_get"}), ("manage_editor", {"action": "get_state"}),
                 ("manage_ui", {"action": "render_ui"}),
                 ("execute_code", {"action": "execute", "code": "new RectTransform();"})]
        code = "\n".join(f"unity.call_tool({name!r}, {args!r})" for name, args in calls)
        editor = self.editor([envelope(OK) for _ in calls])
        result = await self.run_v2(editor, code, options=FALLBACK)
        self.assertEqual(editor.call_tool.await_count, len(calls))
        self.assertEqual(result.structuredContent["visual_report"]["evidence"], "not_requested")
        self.assertEqual(len(result.content), 1)
        editor = self.editor([reply(png("green"))])
        result = await self.run_v2(editor, RAW, options=FALLBACK)
        editor.call_tool.assert_awaited_once()
        self.assertEqual([f["role"] for f in result.structuredContent["visual_report"]["frames"]], ["requested"])

    async def test_mixed_native_and_sequential_single_pair_across_chunks(self):
        data = png("red")
        for native in (True, False):
            for first, last in ((UI, WRITE), (WRITE, UI)):
                for middle in ([], [READ] * 24):
                    with self.subTest(native=native, first=first, length=len(middle) + 2):
                        calls = [first, *middle, last]
                        dispatched = []

                        async def send(name, args, **kwargs):
                            dispatched.append((name, args))
                            if name == "manage_camera":
                                return reply(data, source=args["capture_source"])
                            if name == "batch_execute":
                                return native_reply(*(row(OK) for _ in args["commands"]))
                            return envelope(OK)

                        editor = self.editor(send, native=native)
                        result = await self.run_v2(editor, f"result=unity.batch({calls!r})",
                                                   options={"include_assertions": True})
                        self.assertFalse(result.isError, result.content[0].text)
                        payload = result.structuredContent
                        self.assertEqual(len(payload["result"]), len(calls))
                        self.assertEqual([b.data for b in result.content[1:]], [data, data])
                        self.assertEqual([args["capture_source"] for n, args in dispatched if n == "manage_camera"],
                                         ["scene_view", "scene_view"])
                        self.assertEqual(dispatched[0][0], "manage_camera")
                        self.assertEqual(dispatched[-1][0], "manage_camera")
                        self.assertNotIn("batch_views", str(editor.call_tool.await_args_list))
                        physical = []
                        for name, args in dispatched[1:-1]:
                            if name == "batch_execute":
                                physical.extend((c["tool"], c["params"]) for c in args["commands"])
                            else:
                                physical.append((name, args))
                        self.assertEqual(physical, calls)
                        report = payload["visual_report"]
                        self.assertEqual(report["uncovered_views"], ["game_view"])
                        self.assertEqual(report["evidence"], "partial")
                        self.assertEqual(report["assertions"][0]["state"], "not_checked")
                        self.assertEqual(payload["outcome"]["verification"], "incomplete")
                        self.assertEqual([i["code"] for i in payload["outcome"]["issues"]], ["CAPTURE_INCOMPLETE"])

    async def test_opaque_prefix_prevents_a_late_before_on_both_sides_of_chunk_boundary(self):
        unknown = ("execute_code", {"action": "execute", "code": "new RectTransform();"})
        for native in (False, True):
            for count in (25, 26):
                with self.subTest(native=native, count=count):
                    calls = [unknown, *([READ] * (count - 2)), WRITE]
                    sent = []

                    async def send(name, args, **kwargs):
                        if name == "batch_execute":
                            sent.extend((c["tool"], c["params"]) for c in args["commands"])
                            return native_reply(*(row(OK) for _ in args["commands"]))
                        sent.append((name, args))
                        return envelope(OK)

                    editor = self.editor(send, native=native)
                    result = await self.run_v2(editor, f"result=unity.batch({calls!r})", options=FALLBACK)
                    self.assertEqual(sent, calls)
                    self.assertFalse(result.isError, result.content[0].text)
                    report = result.structuredContent["visual_report"]
                    self.assertEqual(report["frames"], [])
                    self.assertEqual(report["evidence"], "missing")
                    self.assertEqual(report["uncovered_views"], ["scene_view"])
                    self.assertEqual(result.structuredContent["outcome"]["verification"], "incomplete")

    async def test_raw_mixed_batch_is_a_barrier_for_later_calls_but_not_an_existing_explicit_pair(self):
        raw = {"commands": [{"tool": "execute_code", "params": {"action": "execute", "code": "opaque"}},
                            {"tool": READ[0], "params": READ[1]}]}
        code = f"unity.call_tool('batch_execute', {raw!r})\nunity.call_tool('manage_gameobject', {{'action':'create'}})"
        for explicit in (False, True):
            data = png("red")
            shot = reply(data, source="scene_view")
            responses = [native_reply(row(OK), row(OK)), envelope(OK)]
            editor = self.editor([shot, *responses, shot] if explicit else responses)
            result = await self.run_v2(editor, code, visual="scene_view" if explicit else "auto")
            report = result.structuredContent["visual_report"]
            self.assertEqual(editor.call_tool.await_count, 4 if explicit else 2)
            self.assertEqual(report["evidence"], "complete" if explicit else "missing")
            self.assertEqual([f["phase"] for f in report["frames"]], ["before", "after"] if explicit else [])

    async def test_no_capture_for_a_tail_that_was_never_admitted(self):
        editor = self.editor([envelope(DENIED)])
        result = await self.run_v2(editor, f"result=unity.batch({[READ, UI, WRITE]!r})")
        self.assertTrue(result.isError)
        editor.call_tool.assert_awaited_once()
        self.assertEqual(result.structuredContent["visual_report"]["frames"], [])

    async def test_explicit_view_wins_and_target_is_only_an_object_label(self):
        data = png("green")
        editor = self.editor([reply(data), envelope(OK), reply(data)])
        result = await self.run_v2(editor, "unity.call_tool('manage_gameobject', {'action':'create'})",
                                   visual="game_view", options={"target": "blender"})
        report = result.structuredContent["visual_report"]
        self.assertEqual([f["requested_source"] for f in report["frames"]], ["game_view", "game_view"])
        self.assertEqual(report["uncovered_views"], ["scene_view"])
        self.assertEqual(editor.call_tool.await_count, 3)
        self.assertNotIn("blender", str(editor.call_tool.await_args_list))

    async def test_missing_before_retains_after_and_single_confirmed_effect(self):
        for i, mode in enumerate(("none", "suggest", "capture_if_allowed")):
            with self.subTest(mode=mode):
                absent = UnityBridgeError("localized", code="NO_ACTIVE_SCENE_VIEW")
                data = png("green")
                editor = self.editor([absent, reply(data, source="scene_view")])
                name = f"once-{i}.txt"
                result = await self.run_v2(editor, f"create_file('{name}', 'ok')", visual="scene_view",
                                           options={**FALLBACK, "fallback": mode})
                self.assertFalse(result.isError)
                self.assertEqual(editor.call_tool.await_count, 2)
                payload = result.structuredContent
                self.assertEqual((payload["stats"]["write_ops"], payload["outcome"]["effect"]), (1, "applied"))
                self.assertEqual((self.root / name).read_text(encoding="utf8"), "ok")
                report = payload["visual_report"]
                self.assertEqual([f["image_index"] for f in report["frames"]], [None, 1])
                self.assertEqual(report["frames"][0]["reason"], "NO_ACTIVE_SCENE_VIEW")
                self.assertEqual([b.data for b in result.content[1:]], [data])
                if mode == "none":
                    self.assertEqual(report["fallback"], [])
                else:
                    step, = report["fallback"]
                    self.assertEqual((step["kind"], step["tool"], step["frame_id"]), ("suggest", "find_gameobjects", "f1"))
                    self.assertEqual("blocked" in step, mode == "capture_if_allowed")

    async def test_both_includes_blender_and_scene_only_and_restoration_blocks_all_probes(self):
        missing = BlenderBridgeError("no viewport")
        missing.code = "NO_ACTIVE_BLENDER_VIEWPORT"
        for fail in (False, True):
            with self.subTest(fail=fail):
                scene = reply(png("blue"), source="scene_view")
                actions = [scene, scene]
                if fail:
                    # A manual resize failure suppresses even another editor's suggestion.
                    actions = [scene, PREP, reply(png("green")), envelope({"restored": False})]
                editor = self.editor(actions, resize=True, blender=missing)
                code = RAW.replace("'screenshot'", "'screenshot','include_image': True") if fail else "result=1"
                result = await self.run_v2(editor, code, visual="both", options=FALLBACK, blender=True)
                report = result.structuredContent["visual_report"]
                self.assertEqual([f["requested_source"] for f in report["frames"][:2]], ["blender", "scene_view"])
                self.assertEqual(editor.call_tool.await_count, 4 if fail else 2)
                self.assertEqual(editor.capture_viewport_screenshot.await_count, 1 if fail else 2)
                editor.send_command.assert_not_awaited()
                if fail:
                    self.assertEqual(report["fallback"], [{"kind": "inspect", "reason": "RESTORE_FAILED"}])
                    issues = result.structuredContent["outcome"]["issues"]
                    self.assertIn(("RESTORE_FAILED", "inspect_first"), [(i["code"], i["retry"]) for i in issues])
                else:
                    step, = report["fallback"]
                    self.assertEqual((step["kind"], step["method"]), ("suggest", "blender.object_info"))

    async def test_confirmed_outer_restore_failure_stops_the_pair_without_losing_the_image(self):
        data = png("blue")
        for meta in ({}, {"reason": "NO_ACTIVE_GAME_VIEW"}):
            with self.subTest(meta=meta):
                editor = self.editor([{**reply(data), **meta, "restored": False}])
                result = await self.run_v2(editor, "result=1", visual="game_view", options=FALLBACK)
                editor.call_tool.assert_awaited_once()
                self.assertEqual([b.data for b in result.content[1:]], [data])
                payload = result.structuredContent
                report = payload["visual_report"]
                frame, = report["frames"]
                self.assertEqual(frame["image_index"], 1)
                self.assertIs(frame["restored"], False)
                self.assertEqual(frame["reason"], meta.get("reason", "RESTORE_FAILED"))
                self.assertNotEqual(report["evidence"], "complete")
                self.assertEqual(report["fallback"], [{"kind": "inspect", "reason": "RESTORE_FAILED"}])
                self.assertIn(("RESTORE_FAILED", "inspect_first"),
                              [(i["code"], i["retry"]) for i in payload["outcome"]["issues"]])
                self.assertEqual((payload["outcome"]["status"], payload["next"]), ("partial", "inspect"))

    async def test_unknown_outer_restoration_does_not_become_a_false_observation(self):
        data = png("green")
        for value in ("false", 0, None):
            editor = self.editor([{**reply(data), "restored": value}, reply(data)])
            result = await self.run_v2(editor, "result=1", visual="game_view", options=FALLBACK)
            report = result.structuredContent["visual_report"]
            self.assertEqual(editor.call_tool.await_count, 2)
            self.assertIsNone(report["frames"][0]["restored"])
            self.assertEqual(report["fallback"], [])

    async def test_same_frame_restore_failure_blocks_suggestions_despite_specific_reason(self):
        absent = UnityBridgeError("unavailable", code="NO_ACTIVE_GAME_VIEW")
        editor = self.editor([PREP, reply(png("blue")), envelope({"restored": True}),
                              PREP, absent, envelope({"restored": False})], resize=True)
        result = await self.run_v2(editor, "result=1", visual="game_view", options=FALLBACK)
        payload = result.structuredContent
        report = payload["visual_report"]
        self.assertEqual(report["frames"][1]["reason"], "NO_ACTIVE_GAME_VIEW")
        self.assertIs(report["frames"][1]["restored"], False)
        self.assertEqual(report["fallback"], [{"kind": "inspect", "reason": "RESTORE_FAILED"}])
        self.assertEqual(editor.call_tool.await_count, 6)
        self.assertEqual(payload["next"], "inspect")

    async def test_expired_after_is_inspect_only_without_new_rpc(self):
        async def operation():
            review.deadline = 0
            return {"result": "applied"}

        shot = AsyncMock(return_value=[
            TextContent(type="text", text='{"captureSource":"scene_view"}'),
            ImageContent(type="image", mimeType="image/png", data=png("green")),
        ])
        review = VisualReview(asyncio.Lock(), shot, options=VisualOptions.parse(FALLBACK))
        result = await review.run(operation, "scene_view")
        report = await review.finalize_bounded()
        self.assertFalse(result.isError)
        self.assertEqual(result.structuredContent["result"], "applied")
        self.assertEqual(report["fallback"], [{"kind": "inspect", "reason": "CAPTURE_TIMEOUT"}])
        self.assertEqual([f["image_index"] for f in report["frames"]], [1, None])
        shot.assert_awaited_once()

    async def test_cancelled_before_propagates_without_dispatch(self):
        editor = self.editor([asyncio.CancelledError()])
        with self.assertRaises(asyncio.CancelledError):
            await self.run_v2(editor, f"unity.batch({[UI, WRITE]!r})", options=FALLBACK)
        editor.call_tool.assert_awaited_once()
