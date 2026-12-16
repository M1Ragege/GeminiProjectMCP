"""V01 camera receipts through the in-memory server and real block serializer."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.types import ImageContent, TextContent

from activity_log import telemetry_path_for
from visual_review import VisualReview
import unity_bridge as bridge

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_upgrade_v01_runtime import POSE, PREP, png, reply
else:
    from test_mcp_contract import OfflineFixture
    from test_upgrade_v01_runtime import POSE, PREP, png, reply


MULTI = "unity.call_tool('manage_camera', {'action':'screenshot_multiview'}, include_binary=True)"
CAMERA = {"captureSource": "scene_view", "camera": "Main"}
DENIAL = {"success": False, "code": "NO_ACTIVE_SCENE_VIEW", "data": CAMERA}


def text(value):
    block = TextContent(type="text", text=value if isinstance(value, str) else json.dumps(value))
    return bridge._serialize_content_block(block)


def image(data):
    block = ImageContent(type="image", mimeType="image/png", data=data)
    return bridge._serialize_content_block(block, include_binary=True)


def structured(value):
    node, truncated = bridge._serialize_structured(value)
    return {"structured_content": node, "structured_truncated": truncated}


class CameraReceipts(OfflineFixture):
    async def invoke(self, responses, code="result=1", *, view="auto", resize=False, log=None, **extra):
        editor = SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
                                 supports_tool=AsyncMock(return_value=resize),
                                 call_tool=AsyncMock(side_effect=responses))
        app = self.server(unity=True, editor=editor, code_mode_only=True, activity_log_path=log)
        result = await app.call_tool("run_code", dict(code=code, visual=view, outcome_version=1, **extra))
        self.assertEqual(editor.call_tool.await_count, len(responses))
        self.assertEqual([b.type for b in result.content].count("text"), 1)
        self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
        self.assertLessEqual(len(result.content[0].text), 64_000)
        return result

    async def test_late_refusal_truncation_and_overflow_keep_real_images_not_success(self):
        data = png("red")
        denial = "NO_ACTIVE_SCENE_VIEW"
        unknown = "CAPTURE_FAILED"
        cases = [
            ({"content": [text(dict(DENIAL, note="X" * 64_500))]}, denial),
            ({"content": [text("{}")] * 16 + [text(DENIAL)]}, denial),
            ({"content": [text(dict(DENIAL, note="X" * 120_001))]}, unknown),
            (structured(dict(DENIAL, note="X" * 120_001)), unknown),
            ({"content": [text("{}")] * 32 + [text(DENIAL)]}, unknown),
            ({"content": [text({"note": "a" * 85_000})] * 3}, unknown),
            ({"content": [text('{"success":fal')]}, unknown),
            ({"content": [text('{"success":false,"success":true}')]}, unknown),
            ({"content": [text('{"success":true,"width":NaN}')]}, unknown),
        ]
        for ix, (response, reason) in enumerate(cases):
            item = {**structured(CAMERA), **response, "content": [*response.get("content", []), image(data)]}
            with self.subTest(case=ix):
                result = await self.invoke([item], "result=" + POSE)
                report = result.structuredContent["visual_report"]
                self.assertEqual(report["evidence"], "missing")
                frame, = report["frames"]
                self.assertEqual((frame["image_index"], frame["reason"]), (1, reason))
                self.assertEqual(result.content[1].data, data)

    async def test_auto_late_denial_and_legitimate_maximum_carrier(self):
        data = png("green")
        allowed = text(json.dumps(CAMERA).ljust(bridge.MAX_TEXT_CHARS))
        valid = {"content": [allowed, image(data)]}
        denied = {"content": [text("{}")] * 16 + [text(dict(DENIAL, note="X" * 64_500)), image(data)]}
        result = await self.invoke([denied, valid], view="scene_view")
        report = result.structuredContent["visual_report"]
        self.assertEqual(report["evidence"], "partial")
        self.assertEqual([f.get("reason") for f in report["frames"]], ["NO_ACTIVE_SCENE_VIEW", None])
        self.assertEqual([b.data for b in result.content[1:]], [data, data])

    async def test_legacy_automatic_metadata_remains_available(self):
        data = png("blue")
        shot = {"content": [text(dict(CAMERA, path="Library/test.png")), image(data)]}
        editor = SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
                                 supports_tool=AsyncMock(return_value=False),
                                 call_tool=AsyncMock(side_effect=[shot, shot]))
        app = self.server(unity=True, editor=editor, code_mode_only=True)
        result = await app.call_tool("run_code", {"code": "result=1", "visual": "scene_view"})
        self.assertNotIn("visual_report", result.structuredContent)
        self.assertEqual([i["path"] for i in result.structuredContent["images"]], ["Library/test.png"] * 2)
        self.assertEqual([b.data for b in result.content[1:]], [data, data])

    async def test_conflicting_metadata_cannot_reenter_from_the_display_channel(self):
        red, blue = png("red"), png("blue")
        for field, other in (("camera", "Other"), ("captureSource", "game_view"),
                             ("actual_source", "game_view")):
            with self.subTest(field=field):
                one = {**reply(red, source="scene_view"), **structured({field: other})}
                result = await self.invoke([one, reply(blue, source="scene_view")], view="scene_view")
                report = result.structuredContent["visual_report"]
                self.assertEqual(report["evidence"], "partial")
                self.assertEqual(report["comparisons"][0]["state"], "not_comparable")
                frame = report["frames"][0]
                self.assertEqual(frame["reason"], "CAPTURE_FAILED")
                self.assertIsNone(frame.get("camera" if field == "camera" else "actual_source"))
                self.assertEqual([b.data for b in result.content[1:]], [red, blue])

    async def test_automatic_metadata_cannot_displace_manifest_or_echo_bytes(self):
        data = png("green")
        for i, path in enumerate(("x" * 64_500, data)):
            with self.subTest(length=len(path)):
                meta = dict(CAMERA, path=path, fullPath=data, project=data, overlay_ui=data)
                shot = {"content": [text({"data": meta}), image(data)]}
                log = self.root / f"activity-auto-{i}.jsonl"
                result = await self.invoke([shot, shot], view="scene_view", log=log)
                self.assertFalse(result.isError)
                self.assertEqual([b.data for b in result.content[1:]], [data, data])
                payload = result.structuredContent
                self.assertEqual([f["image_index"] for f in payload["visual_report"]["frames"]], [1, 2])
                self.assertNotIn(data, result.content[0].text)
                for row in payload["images"]:
                    self.assertFalse(set(row) & {"path", "fullPath", "project", "overlay_fallback_reason"})
                for file in (log, telemetry_path_for(log)):
                    archived = json.loads(file.read_text(encoding="utf8"))
                    self.assertEqual([f["image_index"] for f in archived["frames"]], [1, 2])
                    self.assertNotIn(data, json.dumps(archived))

    async def test_omitted_manual_slots_preserve_wire_order_and_bounded_missing_rows(self):
        a, b = png("red"), png("blue")
        valid, second = image(a), image(b)
        omitted = image("A" * (bridge.MAX_BINARY_CHARS + 4))
        self.assertTrue(omitted["data_omitted"])
        empty = image("")
        for i, (blocks, slots, delivered) in enumerate((
            ([omitted, valid], [None, 1], [a]),
            ([valid, omitted], [1, None], [a]),
            ([empty, valid, omitted, second], [None, 1, None, 2], [a, b]),
            ([omitted] * 12 + [second], [None] * 8 + [1], [b]),
            ([dict(empty, data_omitted=True, base64_length=True), valid], [None, 1], [a]),
        )):
            with self.subTest(case=i):
                log = self.root / f"activity-multi-{i}.jsonl"
                result = await self.invoke([{"content": blocks}], "result=" + MULTI, log=log)
                payload = result.structuredContent
                report = payload["visual_report"]
                self.assertEqual(report["evidence"], "partial")
                self.assertEqual([f["image_index"] for f in report["frames"]], slots)
                for block, frame in zip(blocks, report["frames"]):
                    if frame["image_index"] is None:
                        self.assertEqual(frame["reason"], "MEDIA_TOO_LARGE" if block is omitted else "MISSING_FRAME")
                self.assertEqual([b.data for b in result.content[1:]], delivered)
                self.assertEqual([e["code"] for e in payload["outcome"]["issues"]], ["CAPTURE_INCOMPLETE"])
                self.assertEqual(report.get("frames_omitted", 0), len(blocks) - len(slots))
                compact = json.loads(telemetry_path_for(log).read_text(encoding="utf8"))
                self.assertEqual([f["image_index"] for f in compact["frames"]], slots)

    async def test_automatic_omission_cannot_certify_a_pair(self):
        data = png("green")
        shot = reply(data, source="scene_view")
        first = {"content": [image(""), *shot["content"]]}
        result = await self.invoke([first, shot], view="scene_view")
        report = result.structuredContent["visual_report"]
        self.assertEqual(report["evidence"], "partial")
        self.assertEqual(report["comparisons"][0]["state"], "not_comparable")
        self.assertEqual([b.data for b in result.content[1:]], [data, data])

    async def test_conflicting_restore_after_confirmed_resize_requires_inspection(self):
        data = png("red")
        yes, no = {"restored": True}, {"restored": False}
        for i, ack in enumerate((
            structured({"ok": False, "data": {"result": yes}}),
            structured({"data": {"result": {**yes, "success": False}}}),
            {**structured(yes), "content": [text(no)]},
            {**structured(no), "content": [text(yes)]},
            {**structured(yes), "content": [text({"data": {"result": json.dumps(no)}})]},
            {**structured(yes), "content": [text(dict(no, extra="x" * 120_001))]},
        )):
            for manual in (True, False):
                with self.subTest(case=i, manual=manual):
                    code = "result=" + POSE if manual else f"create_file('effect-{i}.txt','once')"
                    result = await self.invoke([PREP, reply(data), ack], code, resize=True,
                                               view="auto" if manual else "game_view", visual_options={})
                    payload = result.structuredContent
                    report = payload["visual_report"]
                    self.assertNotEqual(report["evidence"], "complete")
                    frame, = report["frames"]
                    self.assertIsNone(frame["restored"])
                    self.assertEqual((frame["reason"], frame["image_index"]), ("CAPTURE_FAILED", 1))
                    self.assertEqual(result.content[1].data, data)
                    self.assertEqual(report["fallback"], [{"kind": "inspect", "reason": "CAPTURE_FAILED"}])
                    self.assertEqual(payload["next"], "inspect")
                    self.assertEqual(payload["outcome"]["verification"], "incomplete")
                    self.assertIn("inspect_first", [i["retry"] for i in payload["outcome"]["issues"]])
                    if manual:
                        self.assertIsNone(payload["result"][0]["resize"]["restored"])
                    else:
                        self.assertEqual(payload["stats"]["write_ops"], 1)
                        self.assertEqual(payload["outcome"]["effect"], "applied")

    async def test_incompatible_known_resize_channels_do_not_allow_followup_capture(self):
        data = png("blue")
        shot = {**reply(data), "game_view_resized": {"restored": True}, **structured({"restored": False})}
        result = await self.invoke([shot], view="game_view", visual_options={})
        report = result.structuredContent["visual_report"]
        frame, = report["frames"]
        self.assertIsNone(frame["restored"])
        self.assertEqual((frame["image_index"], frame["reason"]), (1, "CAPTURE_FAILED"))
        self.assertEqual(report["fallback"], [{"kind": "inspect", "reason": "CAPTURE_FAILED"}])

    async def test_overlay_resize_conflict_and_no_resize_are_distinct(self):
        data = png("green")
        path = self.root / "overlay.png"
        path.write_bytes(base64.b64decode(data))
        for resized in (True, False):
            with self.subTest(resized=resized):
                status = dict(captured=True, resized=resized, restored=False, fullPath=str(path))
                shot = structured({"ok": True, "data": {"result": status}})
                if resized:
                    shot["content"] = [text({"restored": True})]
                result = await self.invoke([shot] if resized else [shot, shot], view="game_view",
                                           resize=True, visual_options={})
                report = result.structuredContent["visual_report"]
                self.assertIsNone(report["frames"][0]["restored"])
                self.assertIs(result.structuredContent["images"][0]["overlay_ui"], True)
                self.assertEqual(report["evidence"], "missing" if resized else "complete")
                self.assertNotIn(str(path), result.content[0].text)

    def check_archive(self, path, result, state, indices):
        report = result.structuredContent["visual_report"]
        self.assertEqual(report["evidence"], state)
        for row in (report, *(json.loads(p.read_text(encoding="utf8")) for p in (path, telemetry_path_for(path)))):
            self.assertEqual(row["evidence"], state)
            self.assertEqual([f["image_index"] for f in row["frames"]], indices)
        return report

    async def test_overlay_capture_reduces_all_channels_independently_of_restore(self):
        data = png("blue")
        path = self.root / "shot.png"
        path.write_bytes(base64.b64decode(data))
        for i, (resized, other, reason) in enumerate((
            (True, {}, None),
            (True, {"captured": False}, "CAPTURE_FAILED"),
            (True, {"imageWidth": 99}, "CAPTURE_FAILED"),
            (True, {"code": "NO_ACTIVE_GAME_VIEW"}, "NO_ACTIVE_GAME_VIEW"),
            (True, {"camera": "Side"}, "CAPTURE_FAILED"),
            (True, {"captureSource": "scene_view"}, "CAPTURE_FAILED"),
            (False, {"success": False}, "CAPTURE_FAILED"),
            (False, {"imageHeight": 3}, "CAPTURE_FAILED"),
            (False, {"overlay_ui": False}, "CAPTURE_FAILED"),
            (False, {}, None),
        )):
            with self.subTest(i=i):
                base = dict(captured=True, overlay_ui=True, resized=resized, restored=resized, fullPath=str(path),
                            imageWidth=6, imageHeight=4, camera="Main", captureSource="game_view")
                shot = structured({"success": True, "data": {"result": base}})
                extra = dict(base, **other)
                first = {**shot, "content": [text({"data": {"result": json.dumps(extra) if i % 2 else extra}})]}
                log = self.root / f"overlay-{i}.jsonl"
                result = await self.invoke([first, shot], f"create_file('once-{i}.txt','x')",
                                           view="game_view", resize=True, visual_options={}, log=log)
                payload = result.structuredContent
                self.assertEqual((payload["stats"]["write_ops"], payload["outcome"]["effect"]), (1, "applied"))
                report = self.check_archive(log, result, "partial" if reason else "complete", [1, 2])
                self.assertEqual([b.data for b in result.content[1:]], [data, data])
                frame = report["frames"][0]
                self.assertEqual(frame.get("reason"), reason)
                self.assertIs(frame["restored"], True if resized else None)
                if reason:
                    self.assertEqual(report["comparisons"][0]["state"], "not_comparable")
                self.assertEqual([i["code"] for i in payload["outcome"]["issues"]],
                                 ["CAPTURE_INCOMPLETE"] if reason else [])
                self.assertNotIn(str(path), result.content[0].text)

    async def test_nested_restore_error_vetoes_true_ack_no_followup(self):
        data = png("green")
        path = self.root / "restore.png"
        path.write_bytes(base64.b64decode(data))
        for overlay in (True, False):
            with self.subTest(overlay=overlay):
                status = {"restored": True}
                if overlay:
                    status.update(captured=True, resized=True, fullPath=str(path))
                ack = structured({"success": True, "data": {"result": status}})
                ack["content"] = [text({"error": {"code": "RESTORE_FAILED"}})]
                replies = [ack] if overlay else [PREP, reply(data), ack]
                log = self.root / f"restore-{overlay}.jsonl"
                result = await self.invoke(replies, f"create_file('once-{overlay}.txt','x')", log=log,
                                           view="game_view", resize=True, visual_options={})
                payload = result.structuredContent
                self.assertEqual((payload["stats"]["write_ops"], payload["outcome"]["effect"]), (1, "applied"))
                report = self.check_archive(log, result, "missing", [1])
                frame, = report["frames"]
                self.assertEqual((frame["reason"], frame["restored"]), ("CAPTURE_FAILED", None))
                self.assertEqual(result.content[1].data, data)
                self.assertEqual(report["fallback"], [{"kind": "inspect", "reason": "CAPTURE_FAILED"}])
                self.assertEqual((payload["next"], payload["outcome"]["verification"]), ("inspect", "incomplete"))
                self.assertCountEqual([(i["code"], i["retry"]) for i in payload["outcome"]["issues"]],
                                      [("CAPTURE_FAILED", "inspect_first"), ("CAPTURE_INCOMPLETE", "safe_read")])

    async def test_camera_same_node_conflicts_keep_the_real_pixel_slot_and_clean_restore(self):
        data = png("orange")
        ack = structured({"restored": True})
        for i, fields in enumerate(({"observed_size": [6, 4], "imageWidth": 99, "imageHeight": 4},
                                    {"captured": False})):
            with self.subTest(i=i):
                log = self.root / f"ordinary-{i}.jsonl"
                first = {"content": [text({"data": dict(CAMERA, captureSource="game_view", **fields)}), image(data)]}
                result = await self.invoke([PREP, first, ack, PREP, reply(data), ack], view="game_view",
                                           resize=True, log=log, visual_options={})
                report = self.check_archive(log, result, "partial", [1, 2])
                self.assertEqual(report["comparisons"][0]["state"], "not_comparable")
                self.assertEqual(report["frames"][0]["reason"], "CAPTURE_FAILED")
                self.assertIs(report["frames"][0]["restored"], True)
                self.assertEqual([b.data for b in result.content[1:]], [data, data])

    async def test_seventh_image_never_hides_missing_tail_or_backfills(self):
        data = png("red")
        valid = image(data)
        omitted = image("A" * (bridge.MAX_BINARY_CHARS + 4))
        for i, (blocks, slots) in enumerate((
            ([valid] * 7 + [omitted] * 2 + [valid], [1, 2, 3, 4, 5, 6, None, None, None, None]),
            ([omitted] * 8 + [valid] * 7 + [omitted, valid], [None] * 8 + [1, 2, 3, 4, 5, 6]),
        )):
            with self.subTest(i=i):
                log = self.root / f"tail-{i}.jsonl"
                result = await self.invoke([{"content": blocks}], "result=" + MULTI, log=log)
                report = self.check_archive(log, result, "partial", slots)
                self.assertEqual(report.get("frames_omitted", 0) + len(report["frames"]), len(blocks))
                self.assertEqual([b.data for b in result.content[1:]], [data] * 6)
                if i == 0:
                    self.assertEqual([r["reason"] for r in report["frames"][6:]],
                                     ["ATTACHMENT_LIMIT", "MEDIA_TOO_LARGE", "MEDIA_TOO_LARGE", "ATTACHMENT_LIMIT"])
                self.assertEqual([i["code"] for i in result.structuredContent["outcome"]["issues"]],
                                 ["CAPTURE_INCOMPLETE"])

    async def test_overlay_disputed_resize_is_not_safe_to_follow_up(self):
        data = png("blue")
        path = self.root / "resize.png"
        path.write_bytes(base64.b64decode(data))
        for first in (False, True):
            with self.subTest(first=first):
                status = dict(captured=True, resized=first, restored=True, fullPath=str(path))
                shot = structured({"data": {"result": status}})
                shot["content"] = [text({"data": {"result": dict(status, resized=not first)}})]
                result = await self.invoke([shot], view="game_view", resize=True, visual_options={})
                frame, = result.structuredContent["visual_report"]["frames"]
                self.assertEqual((frame["image_index"], frame["reason"], frame["restored"]),
                                 (1, "CAPTURE_FAILED", None))
                self.assertEqual(result.structuredContent["next"], "inspect")

    async def test_malformed_image_slots_do_not_allocate_unbounded_rows(self):
        review = VisualReview(None)
        args = {"action": "screenshot_multiview"}
        valid = image(png("green"))
        blocks = [dict(valid, data=[1]), dict(valid, mime_type=2)] * 100 + [valid]
        with patch.object(review, "register_frame", wraps=review.register_frame) as reserve:
            ref = review.begin_requested(args, None)
            review.finish_requested(ref, args, None, {"content": blocks})
        self.assertEqual(reserve.call_count, 9)
        report = await review.finalize_bounded()
        self.assertEqual(len(report["frames"]) + report["frames_omitted"], len(blocks))
        self.assertEqual([f["image_index"] for f in report["frames"]], [None] * 8 + [1])
