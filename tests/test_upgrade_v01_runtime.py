"""V01 through the registered run_code wrapper with synthetic, in-process bridges."""

import base64
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from activity_log import ActivityLogger, read_media_image
from visual_review import VisualReview
from unity_bridge import UnityBridgeError

if __package__:
    from .test_mcp_contract import OfflineFixture
else:
    from test_mcp_contract import OfflineFixture


POSE = "unity.capture_views([{'name':'top','view_position':[1,2,3],'view_target':[0,0,0]}])"
RAW = "unity.call_tool('manage_camera', {'action':'screenshot'}, include_binary=True)"
PREP = {"structured_content": {"changed": True, "orig_index": 3, "chosen_index": 7}}


def png(color):
    out = BytesIO()
    Image.new("RGB", (6, 4), color).save(out, format="PNG")
    return base64.b64encode(out.getvalue()).decode()


def reply(*images, source="game_view"):
    meta = dict(camera="Main", captureSource=source, imageWidth=6, imageHeight=4)
    return {"content": [
        {"type": "text", "text": json.dumps({"success": True, "data": meta})},
        *({"type": "image", "mime_type": "image/png", "data": data} for data in images)
    ]}


class VisualRuntime(OfflineFixture):
    def editor(self, responses, *, resize=False):
        return SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
                               supports_tool=AsyncMock(return_value=resize),
                               call_tool=AsyncMock(side_effect=responses))

    async def invoke(self, editor, code, *, visual="auto", log=None, **kwargs):
        app = self.server(unity=True, editor=editor, code_mode_only=True, activity_log_path=log)
        response = await app.call_tool("run_code", dict(
            code=code, visual=visual, outcome_version=1, **kwargs))
        self.assertEqual(json.loads(response.content[0].text), response.structuredContent)
        return response

    async def test_mixed_wire_order_registration_and_log_are_one_pass(self):
        a, b, c = png("red"), png("blue"), png("green")
        expected = [a, b, c]
        for logging in (False, True):
            with self.subTest(logging=logging):
                path = self.root / "activity.jsonl" if logging else None
                responses = iter([reply(a, source="scene_view"), reply(c), reply(b, source="scene_view")])
                events = []
                original = VisualReview.register_frame

                def reserve(review, **options):
                    ref = original(review, **options)
                    events.append(ref.frame_id)
                    return ref

                async def send(name, args, **options):
                    self.assertEqual(name, "manage_camera")
                    self.assertNotIn("capture_pose", options)
                    events.append("send")
                    return next(responses)

                editor = self.editor(send)
                with (patch.object(VisualReview, "register_frame", reserve),
                      patch.object(ActivityLogger, "record", autospec=True, side_effect=ActivityLogger.record) as log):
                    result = await self.invoke(editor, "result = " + POSE, visual="scene_view", log=path)
                self.assertFalse(result.isError, result.content[0].text)
                self.assertEqual(events, ["f1", "send", "f2", "send", "f3", "send"])
                self.assertEqual([b.data for b in result.content[1:]], expected)
                payload = result.structuredContent
                self.assertEqual(payload["visual_checks"][0]["before"], 1)
                self.assertEqual(payload["result"][0]["image"], 1)
                report = payload["visual_report"]
                self.assertEqual(report["evidence"], "complete")
                self.assertEqual([r["image_index"] for r in report["frames"]], [1, 3, 2])
                self.assertEqual(report["frames"][1]["pose"], "top")
                self.assertEqual(report["frames"][1]["actual_source"], "game_view")
                self.assertEqual(report["comparisons"][0]["state"], "comparable")
                self.assertEqual(log.call_count, int(logging))
                for data in expected:
                    self.assertNotIn(data, result.content[0].text)
                if logging:
                    recorded = log.call_args.kwargs
                    self.assertEqual(recorded["result"], payload)
                    self.assertEqual(recorded["image_blocks"], result.content)
                    self.assertNotIn("_unity_images", recorded["telemetry"] or {})
                    entry = json.loads(path.read_text(encoding="utf8").splitlines()[-1])
                    saved = [read_media_image(path, item["id"])[0] for item in entry["images"]]
                    self.assertEqual(saved, [base64.b64decode(data) for data in expected])

    async def test_non_capture_or_denied_request_does_not_reserve(self):
        editor = self.editor([{"content": []}])
        code = "unity.call_tool('manage_camera', {'action':'get_status'}, include_binary=True)"
        for snippet, dry in ((code, False), (POSE, True)):
            with self.subTest(dry=dry):
                result = await self.invoke(editor, snippet, dry_run=dry)
                self.assertEqual(result.isError, dry)
                self.assertNotIn("visual_report", result.structuredContent)
        editor.call_tool.assert_awaited_once()

    async def test_missing_manual_frame_and_later_script_failure_never_replay(self):
        editor = self.editor([{"structured_content": {"reason": "NO_ACTIVE_SCENE_VIEW"}, "content": []}])
        missing = await self.invoke(editor, POSE)
        self.assertTrue(missing.isError)
        row = missing.structuredContent["visual_report"]["frames"][0]
        self.assertEqual((row["image_index"], row["reason"]), (None, "NO_ACTIVE_SCENE_VIEW"))
        editor.call_tool.assert_awaited_once()
        data = png("red")
        editor = self.editor([reply(data)])
        failed = await self.invoke(editor, POSE + "\nresult = missing_name")
        self.assertTrue(failed.isError)
        self.assertEqual([b.data for b in failed.content[1:]], [data])
        self.assertEqual(failed.structuredContent["visual_report"]["frames"][0]["image_index"], 1)
        editor.call_tool.assert_awaited_once()

    async def test_only_six_manual_slots_even_when_the_bridge_returns_seven(self):
        data = [png((i * 30, 0, 0)) for i in range(7)]
        editor = self.editor([reply(*data)])
        result = await self.invoke(editor, "print('x' * 70000)\nresult = " + RAW)
        payload = result.structuredContent
        self.assertFalse(result.isError, payload.get("error"))
        self.assertTrue(payload["stdout_truncated"])
        self.assertLessEqual(len(result.content[0].text), 64000)
        self.assertEqual([b.data for b in result.content[1:]], data[:6])
        report = payload["visual_report"]
        self.assertEqual([f["image_index"] for f in report["frames"]], [1, 2, 3, 4, 5, 6, None])
        self.assertEqual(report["frames"][-1]["reason"], "ATTACHMENT_LIMIT")
        self.assertEqual(payload["result"]["content"][-1]["omission_reason"], "attachment_limit")
        for encoded in data:
            self.assertNotIn(encoded, result.content[0].text)
        editor.call_tool.assert_awaited_once()

    async def test_restore_failure_after_a_confirmed_effect_does_not_undo_or_replay_it(self):
        first, last = png("red"), png("green")
        editor = self.editor([
            PREP, reply(first), {"structured_content": {"restored": True}},
            PREP, reply(last), {"structured_content": {"restored": False}},
        ], resize=True)
        result = await self.invoke(editor, "create_file('once.txt','ok')", visual="game_view")
        self.assertEqual((self.root / "once.txt").read_text(encoding="utf8"), "ok")
        self.assertEqual(editor.call_tool.await_count, 6)
        self.assertEqual([b.data for b in result.content[1:]], [first, last])
        payload = result.structuredContent
        self.assertEqual(payload["stats"]["write_ops"], 1)
        self.assertEqual(payload["next"], "inspect")
        outcome = payload["outcome"]
        self.assertEqual((outcome["status"], outcome["effect"], outcome["verification"]),
                         ("partial", "applied", "incomplete"))
        self.assertEqual([(i["code"], i["retry"]) for i in outcome["issues"]],
                         [("RESTORE_FAILED", "inspect_first")])
        report = payload["visual_report"]
        self.assertEqual(report["evidence"], "partial")
        self.assertEqual(report["frames"][1]["reason"], "RESTORE_FAILED")
        self.assertEqual(report["comparisons"][0]["reason"], "INCOMPLETE_EVIDENCE")

    async def test_manual_restore_observations_are_strict_and_never_verdicts_from_text(self):
        for ack, expected in (({"restored": True}, True), ({"restored": False}, False),
                              ({"restored": "false"}, None), ({"restored": 0}, None), ({}, None)):
            with self.subTest(ack=ack):
                editor = self.editor([PREP, reply(png("white")), {"structured_content": ack}], resize=True)
                result = await self.invoke(editor, "result = " + POSE)
                payload = result.structuredContent
                self.assertIs(payload["result"][0]["resize"]["restored"], expected)
                frame = payload["visual_report"]["frames"][0]
                self.assertIs(frame["restored"], expected)
                self.assertEqual(frame.get("reason"), "RESTORE_FAILED" if expected is False else None)
                self.assertEqual(frame["image_index"], 1)
                self.assertEqual(editor.call_tool.await_count, 3)

    async def test_failed_restore_after_failed_capture_keeps_the_applied_edit(self):
        data = png("red")
        for i, failure in enumerate(({"content": []}, UnityBridgeError("no viewport"))):
            with self.subTest(failure=type(failure).__name__):
                editor = self.editor([
                    PREP, reply(data), {"structured_content": {"restored": True}},
                    PREP, failure, {"structured_content": {"restored": False}},
                ], resize=True)
                name = f"once-{i}.txt"
                result = await self.invoke(editor, f"create_file('{name}','ok')", visual="game_view")
                payload = result.structuredContent
                outcome = payload["outcome"]
                self.assertEqual((outcome["status"], outcome["effect"], outcome["verification"]),
                                 ("partial", "applied", "incomplete"))
                self.assertIn(("RESTORE_FAILED", "inspect_first"),
                              [(issue["code"], issue["retry"]) for issue in outcome["issues"]])
                self.assertEqual(payload["next"], "inspect")
                self.assertEqual((self.root / name).read_text(encoding="utf8"), "ok")
                self.assertEqual((payload["stats"]["write_ops"], editor.call_tool.await_count), (1, 6))
                self.assertEqual([b.data for b in result.content[1:]], [data])
                report = payload["visual_report"]
                self.assertEqual(report["evidence"], "partial")
                self.assertEqual(report["comparisons"][0]["reason"], "INCOMPLETE_EVIDENCE")
                after = report["frames"][1]
                self.assertIsNone(after["image_index"])
                self.assertIs(after["restored"], False)

    async def test_failed_manual_capture_can_still_fail_restoration(self):
        for failure in ({"content": []}, UnityBridgeError("no viewport")):
            with self.subTest(failure=type(failure).__name__):
                editor = self.editor([PREP, failure, {"structured_content": {"restored": False}}], resize=True)
                result = await self.invoke(editor, POSE)
                payload = result.structuredContent
                self.assertEqual(editor.call_tool.await_count, 3)
                frame = payload["visual_report"]["frames"][0]
                self.assertIs(frame["restored"], False)
                self.assertIsNone(frame["image_index"])
                self.assertIn(("RESTORE_FAILED", "inspect_first"),
                              [(i["code"], i["retry"]) for i in payload["outcome"]["issues"]])

    async def test_negative_camera_envelope_trumps_an_attached_png(self):
        red, green = png("red"), png("green")
        observed = {"captureSource": "scene_view", "camera": "Main"}
        refusal = {"success": False, "code": "NO_ACTIVE_SCENE_VIEW", "data": observed}
        ok = {"success": True, "data": observed}
        for automatic in (False, True):
            for negative_text in (False, True):
                with self.subTest(automatic=automatic, negative_text=negative_text):
                    bad = reply(red, source="scene_view")
                    bad["structured_content"] = ok if negative_text else refusal
                    bad["content"][0]["text"] = json.dumps(refusal if negative_text else ok)
                    editor = self.editor([bad, reply(green, source="scene_view")] if automatic else [bad])
                    result = await (self.invoke(editor, "result = 1", visual="scene_view") if automatic
                                    else self.invoke(editor, "result = " + POSE))
                    report = result.structuredContent["visual_report"]
                    self.assertEqual(report["evidence"], "partial" if automatic else "missing")
                    self.assertEqual(report["frames"][0]["reason"], "NO_ACTIVE_SCENE_VIEW")
                    self.assertEqual(report["frames"][0]["image_index"], 1)
                    self.assertEqual([b.data for b in result.content[1:]], [red, green] if automatic else [red])
                    if automatic:
                        self.assertEqual(report["comparisons"][0]["reason"], "INCOMPLETE_EVIDENCE")
                    self.assertEqual(editor.call_tool.await_count, 2 if automatic else 1)

    async def test_structured_camera_without_display_text_is_observed(self):
        shot = reply(png("red"), source="scene_view")
        shot["structured_content"] = json.loads(shot["content"].pop(0)["text"])
        result = await self.invoke(self.editor([shot, shot]), "result = 1", visual="scene_view")
        report = result.structuredContent["visual_report"]
        self.assertEqual([(f["actual_source"], f["camera"]) for f in report["frames"]],
                         [("scene_view", "Main")] * 2)
        self.assertEqual(report["comparisons"][0]["state"], "comparable")
