"""Synthetic V01 checks only: no server, logger, editor or on-disk images."""

import base64
import hashlib
from io import BytesIO
import json
import unittest
from unittest.mock import patch

from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image

from frame_manifest import FrameManifest
import outcomes


def image(color="red", fmt="PNG", size=(4, 5)):
    stream = BytesIO()
    Image.new("RGB", size, color).save(stream, format=fmt)
    return ImageContent(type="image", data=base64.b64encode(stream.getvalue()).decode(),
                        mimeType="image/" + fmt.lower())


def pair(manifest):
    return [manifest.register_frame(source="scene_view", role="automatic", phase=p)
            for p in ("before", "after")]


class FrameManifestTests(unittest.TestCase):
    def test_all_combinations_in_wire_order_even_for_equal_bytes(self):
        shot = image()
        for auto_count in range(5):
            for manual_count in range(7):
                with self.subTest(auto=auto_count, requested=manual_count):
                    m = FrameManifest()
                    manual = [m.register_frame(source="camera", role="pose", pose=str(i))
                              for i in range(manual_count)]
                    auto = [m.register_frame(source="blender", role="automatic") for _ in range(auto_count)]
                    result = m.finalize(automatic_blocks=[(r, shot) for r in auto],
                                        requested_blocks=[(r, shot) for r in manual])
                    sent = auto + manual
                    self.assertEqual(result["evidence"], "complete" if sent else "not_requested")
                    self.assertEqual(len(m.image_blocks), len(sent))
                    self.assertTrue(all(block is shot for block in m.image_blocks))
                    self.assertEqual([r["frame_id"] for r in result["frames"]], [r.frame_id for r in manual + auto])
                    self.assertEqual([r["image_index"] for r in sorted(result["frames"],
                                                                      key=lambda row: row["image_index"])],
                                     list(range(1, len(sent) + 1)))
                    for row in result["frames"]:
                        self.assertEqual(row["frame_id"], sent[row["image_index"] - 1].frame_id)

    def test_missing_before_and_mixed_sources(self):
        m = FrameManifest()
        left, right = pair(m)
        pose = m.register_frame(source="camera", role="pose", pose="top", requested_size=(8, 8))
        m.observe(left, reason="NO_ACTIVE_SCENE_VIEW")
        m.observe(right, actual_source="scene_view")
        m.observe(pose, actual_source="game_view", camera="Lamp", restored=False)
        a, b = image(), image(fmt="JPEG")
        report = m.finalize(automatic_blocks=[(right, a)], requested_blocks=[(pose, b)],
                            assertions=[{"name": "appearance_matches_reference", "state": "not_checked"}])
        self.assertEqual(report["evidence"], "partial")
        self.assertEqual([row["image_index"] for row in report["frames"]], [None, 1, 2])
        before, after, top = report["frames"]
        self.assertEqual(before["reason"], "NO_ACTIVE_SCENE_VIEW")
        self.assertEqual(after["actual_source"], "scene_view")
        self.assertIsNone(after["restored"])
        self.assertEqual((top["pose"], top["requested_size"], top["observed_size"]), ("top", [8, 8], [4, 5]))
        self.assertIs(top["restored"], False)
        self.assertEqual((top["requested_source"], top["actual_source"]), ("camera", "game_view"))
        self.assertEqual((top["mime_type"], top["sha256"]),
                         ("image/jpeg", hashlib.sha256(base64.b64decode(b.data)).hexdigest()))
        self.assertEqual(report["comparisons"][0]["state"], "not_comparable")
        self.assertEqual(report["assertions"][0]["state"], "not_checked")
        self.assertEqual(m.image_blocks, (a, b))
        self.assertNotIn(b.data, json.dumps(report))

    def test_comparable_only_for_known_matching_source_resolution_and_camera(self):
        for actual, camera, size, reason in [
            ("scene_view", "A", (4, 5), None),
            ("game_view", "A", (4, 5), "SOURCE_NOT_CONFIRMED"),
            ("scene_view", "B", (4, 5), "CAMERA_NOT_CONFIRMED"),
            ("scene_view", "unknown", (4, 5), "CAMERA_NOT_CONFIRMED"),
            ("scene_view", "A", (8, 8), "SIZE_MISMATCH"),
        ]:
            with self.subTest(reason=reason, camera=camera):
                m = FrameManifest()
                left, right = pair(m)
                m.observe(left, actual_source="scene_view", camera="A")
                m.observe(right, actual_source=actual, camera=camera)
                report = m.finalize(automatic_blocks=[(left, image()), (right, image("blue", size=size))])
                cmp = report["comparisons"][0]
                self.assertEqual((cmp["before_id"], cmp["after_id"]), ("f1", "f2"))
                self.assertEqual(cmp["state"], "not_comparable" if reason else "comparable")
                self.assertEqual(cmp.get("reason"), reason)
                if not reason:
                    self.assertFalse(cmp["identical_bytes"])
                self.assertEqual(report["assertions"], [])

    def test_two_editors_registration_and_wire_order_are_distinct(self):
        m = FrameManifest()
        b1, u1, b2, u2 = refs = [
            m.register_frame(source=source, phase=phase, role="automatic",
                             pose="side" if (source, phase) == ("blender", "after") else "front")
            for phase in ("before", "after") for source in ("blender", "scene_view")
        ]
        for ref in refs:
            m.observe(ref, actual_source="blender" if ref in (b1, b2) else "scene_view", camera="A")
        same = image()
        report = m.finalize(automatic_blocks=[(ref, same) for ref in (b1, b2, u1, u2)])
        self.assertEqual([r["image_index"] for r in report["frames"]], [1, 3, 2, 4])
        first, second = report["comparisons"]
        self.assertEqual(first["reason"], "VIEWPOINT_MISMATCH")
        self.assertTrue(second["identical_bytes"])
        self.assertEqual((second["before_id"], second["after_id"]), ("f2", "f4"))
        self.assertEqual(report["assertions"], [])

    def test_mismatched_and_unknown_bytes_keep_slots_but_are_not_evidence(self):
        m = FrameManifest()
        left, right = pair(m)
        png = image()
        bad = png.model_copy(update={"mimeType": "image/jpeg"})
        opaque = png.model_copy(update={"data": "QUJD"})
        result = m.finalize(automatic_blocks=[(left, bad), (right, opaque)])
        self.assertEqual(result["evidence"], "missing")
        first, second = result["frames"]
        self.assertEqual((first["image_index"], first["reason"], first["detected_mime_type"]),
                         (1, "MIME_MISMATCH", "image/png"))
        self.assertEqual((second["image_index"], second["reason"]), (2, "UNKNOWN_SIGNATURE"))
        self.assertEqual(m.image_blocks, (bad, opaque))
        self.assertNotIn(opaque.data, json.dumps(result))

    def assert_unusable_pair(self, block, reason):
        m = FrameManifest()
        refs = pair(m)
        for ref in refs:
            m.observe(ref, actual_source="scene_view", camera="A")
        report = m.finalize(automatic_blocks=[(ref, block) for ref in refs])
        self.assertEqual(report["evidence"], "missing")
        self.assertEqual(report["comparisons"][0]["state"], "not_comparable")
        self.assertEqual([r["reason"] for r in report["frames"]], [reason, reason])
        self.assertEqual([r["image_index"] for r in report["frames"]], [1, 2])
        self.assertEqual(len(m.image_blocks), 2)
        self.assertTrue(all(b is block for b in m.image_blocks))

    def test_headers_and_truncated_jpeg_are_not_decoded_evidence(self):
        for fmt, end in (("PNG", 24), ("GIF", 10), ("JPEG", 180), ("JPEG", -4)):
            with self.subTest(fmt=fmt, end=end):
                shot = image(fmt=fmt)
                raw = base64.b64decode(shot.data)[:end]
                broken = shot.model_copy(update={"data": base64.b64encode(raw).decode()})
                self.assert_unusable_pair(broken, "IMAGE_DECODE_FAILED")

    def test_pixel_cap_before_open_and_decoder_decompression_failure(self):
        shot = image()
        raw = bytearray(base64.b64decode(shot.data))
        raw[16:24] = (1920).to_bytes(4, "big") + (1921).to_bytes(4, "big")
        oversized = shot.model_copy(update={"data": base64.b64encode(raw).decode()})
        with patch.object(Image, "open") as decoder:
            self.assert_unusable_pair(oversized, "PIXEL_LIMIT_EXCEEDED")
            decoder.assert_not_called()
        with patch.object(Image, "open", side_effect=Image.DecompressionBombError()):
            self.assert_unusable_pair(shot, "PIXEL_LIMIT_EXCEEDED")

    def test_missing_decoder_keeps_the_wire_slots(self):
        shot = image()
        with patch.dict("sys.modules", {"PIL": None}):
            self.assert_unusable_pair(shot, "IMAGE_DECODER_UNAVAILABLE")

    def test_camera_can_become_unknown_after_first_observation(self):
        m = FrameManifest()
        before, after = pair(m)
        for ref in (before, after):
            m.observe(ref, actual_source="scene_view", camera="A")
        m.observe(after, actual_source="scene_view", camera="unknown")
        report = m.finalize(automatic_blocks=[(before, image()), (after, image())])
        self.assertIsNone(report["frames"][1].get("camera"))
        self.assertEqual(report["comparisons"][0]["reason"], "CAMERA_NOT_CONFIRMED")

    def test_binary_cannot_reenter_json_as_a_short_label(self):
        shot = image()
        png_header = shot.data[:32]  # Base64 of the first 24 bytes, without padding.
        for data in (png_header, "QUJD"):
            with self.subTest(data_len=len(data)):
                m = FrameManifest()
                ref = m.register_frame(source=data, role=data, pose=data, target=data)
                m.observe(ref, actual_source=data, camera=data)
                block = shot.model_copy(update={"data": data})
                report = m.finalize(requested_blocks=[(ref, block)], assertions=[{"name": data}])
                self.assertNotIn(data, json.dumps(report))
                self.assertEqual(m.image_blocks, (block,))

    def test_oversize_corrupt_or_absent_never_consume_an_index(self):
        m = FrameManifest()
        refs = [m.register_frame(source="camera", role="pose") for _ in range(5)]
        png = image()
        blocks = [TextContent(type="text", text="no image"), png.model_copy(update={"data": "!"}),
                  png.model_copy(update={"data": png.data * 2}), png.model_copy(update={"mimeType": "text/plain"}), png]
        with patch("frame_manifest._MAX_ENCODED", len(png.data)):
            result = m.finalize(requested_blocks=zip(refs, blocks))
        self.assertEqual([r.get("reason") for r in result["frames"]],
                         ["MISSING_FRAME", "INVALID_BASE64", "MEDIA_TOO_LARGE", "UNSUPPORTED_MIME", None])
        self.assertEqual([r["image_index"] for r in result["frames"]], [None] * 4 + [1])
        self.assertEqual(m.image_blocks, (png,))

    def test_limits_preserve_delivered_frames_and_omit_untrusted_details(self):
        m = FrameManifest()
        for _ in range(250):
            ref = m.register_frame(source="camera", role="pose", pose="x" * 1000)
            m.observe(ref, reason="raw exception: private detail", restored="true")
        a = [(m.register_frame(source="blender", role="automatic", phase="before"), image()) for _ in range(5)]
        b = [(m.register_frame(source="camera", role="pose"), image()) for _ in range(7)]
        report = m.finalize(automatic_blocks=a, requested_blocks=b,
                            assertions=[{"name": "visible", "state": "failed", "raw": "private detail"}] * 100)
        self.assertEqual(len(m.image_blocks), 10)
        self.assertEqual(len(report["frames"]) + report["frames_omitted"], 262)
        self.assertEqual([r["image_index"] for r in report["frames"] if r["image_index"]], list(range(1, 11)))
        self.assertIn("ATTACHMENT_LIMIT", [r.get("reason") for r in report["frames"]])
        self.assertTrue(report["assertions_truncated"])
        self.assertEqual(len(report["assertions"]), 8)
        self.assertNotIn("private detail", json.dumps(report))
        self.assertLess(len(json.dumps(report)), 10000)
        self.assertIsNone(report["frames"][0]["restored"])

    def test_ref_identity_across_requests_and_single_finalization(self):
        m, other = FrameManifest(), FrameManifest()
        first = m.register_frame(source="camera", role="pose")
        foreign = other.register_frame(source="camera", role="pose")
        self.assertEqual(first.frame_id, foreign.frame_id)
        a, b = image(), image("blue")
        report = m.finalize(requested_blocks=[(foreign, b), (first, a), (first, b)])
        self.assertIs(m.finalize(requested_blocks=[(first, b)]), report)
        self.assertEqual(m.image_blocks, (a,))
        self.assertEqual(other.image_blocks, ())
        with self.assertRaises(RuntimeError):
            m.register_frame(source="camera", role="pose")


class ReportPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_budget_preserves_slots_without_attempting_decode(self):
        m = FrameManifest()
        before, after = pair(m)
        manual = m.register_frame(source="camera", role="pose", pose="top")
        for ref in (before, after, manual):
            m.observe(ref, actual_source="scene_view", camera="Main")
        a, b, c = image(), image("blue"), image("green")

        def expired():
            raise TimeoutError

        with patch("frame_manifest.base64.b64decode") as decode, patch.object(Image, "open") as open_image:
            report = await m.finalize_bounded(automatic_blocks=[(before, a), (after, b)],
                                               requested_blocks=[(manual, c)], remaining=expired)
            decode.assert_not_called()
            open_image.assert_not_called()
        self.assertEqual(m.image_blocks, (a, b, c))
        self.assertEqual([f["image_index"] for f in report["frames"]], [1, 2, 3])
        self.assertEqual([f["reason"] for f in report["frames"]], ["CAPTURE_TIMEOUT"] * 3)
        self.assertEqual(report["evidence"], "missing")
        self.assertEqual(report["comparisons"][0]["state"], "not_comparable")
        self.assertFalse(any("sha256" in f for f in report["frames"]))
        self.assertIs(m.finalize(), report)

    async def test_budget_spent_during_verify_never_starts_a_pixel_load(self):
        m = FrameManifest()
        ref = m.register_frame(source="camera", role="pose")
        block = image()
        spent = False

        def remaining():
            if spent:
                raise TimeoutError
            return 5.0

        def verify():
            nonlocal spent
            spent = True

        with patch.object(Image, "open") as decoder:
            frame = decoder.return_value.__enter__.return_value
            frame.width, frame.height, frame.size = 4, 5, (4, 5)
            frame.verify.side_effect = verify
            report = await m.finalize_bounded(automatic_blocks=(), requested_blocks=[(ref, block)],
                                               remaining=remaining)
            self.assertEqual(decoder.call_count, 1)
            frame.load.assert_not_called()
        self.assertEqual(report["frames"][0]["reason"], "CAPTURE_TIMEOUT")
        self.assertEqual(m.image_blocks, (block,))

    async def test_optional_missing_pair_does_not_replay_or_reverse_an_edit(self):
        effects = []

        async def run():
            m = FrameManifest()
            before, after = pair(m)
            m.observe(before, reason="NO_ACTIVE_SCENE_VIEW")
            effects.append("changed")
            outcomes.record("edit", effect="applied")
            m.observe(after, reason="NO_ACTIVE_SCENE_VIEW")
            payload = {"result": 42, "visual_checks": [{"before_error": "missing", "after_error": "missing"}],
                       "visual_report": m.finalize()}
            return CallToolResult(structuredContent=payload, content=list(m.image_blocks))

        out = await outcomes.invoke(run, (), {}, version=1, limit=64000)
        self.assertEqual(effects, ["changed"])
        self.assertFalse(out.isError)
        self.assertEqual(out.structuredContent["visual_report"]["evidence"], "missing")
        self.assertEqual(out.structuredContent["outcome"]["effect"], "applied")
        self.assertEqual(out.structuredContent["outcome"]["verification"], "incomplete")
        self.assertEqual(len(out.content), 1)

    async def test_single_a02_envelope_truncation_and_legacy_local_indices(self):
        performed = []
        old_checks = [{"view": "scene_view", "before": 1, "after": 2, "changed_percent": 100.0}]
        old_pose = {"name": "top", "image": 1}
        a, b, c = image(), image("blue"), image("green")

        async def run():
            m = FrameManifest()
            before, after = pair(m)
            performed.append(1)
            outcomes.record("edit", effect="applied")
            manual = m.register_frame(source="camera", role="pose", pose="top")
            report = m.finalize(automatic_blocks=[(before, a), (after, b)], requested_blocks=[(manual, c)],
                                assertions=[{"name": "appearance_matches_reference", "state": "not_checked"}])
            payload = dict(result=old_pose, visual_checks=old_checks, visual_report=report, stdout="X" * 70000)
            return CallToolResult(structuredContent=payload, content=list(m.image_blocks))

        out = await outcomes.invoke(run, (), {}, version=1, limit=64000)
        payload = json.loads(out.content[0].text)
        self.assertEqual(performed, [1])
        self.assertEqual(payload, out.structuredContent)
        self.assertEqual(payload["outcome"]["effect"], "applied")
        self.assertFalse(out.isError)
        self.assertTrue(payload["stdout_truncated"])
        self.assertLessEqual(len(out.content[0].text), 64000)
        self.assertEqual((payload["result"]["image"], payload["visual_checks"][0]["before"]), (1, 1))
        report = payload["visual_report"]
        self.assertNotIn("outcome", report)
        self.assertEqual(report["assertions"][0]["state"], "not_checked")
        self.assertEqual(report["frames"][2]["image_index"], 3)
        self.assertEqual(out.content[1:], [a, b, c])
        self.assertNotIn(c.data, out.content[0].text)
