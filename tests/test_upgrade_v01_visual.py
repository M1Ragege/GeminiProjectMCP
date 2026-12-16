"""V01 automatic capture adapter, with no editor, socket, server or disk media."""

import asyncio
import base64
from io import BytesIO
import json
import unittest
from unittest.mock import AsyncMock, patch

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ImageContent, TextContent
from PIL import Image

from visual_review import VisualReview


def image(color=0, *, size=(4, 5), fmt="PNG"):
    stream = BytesIO()
    Image.new("L", size, color).save(stream, format=fmt)
    return ImageContent(type="image", mimeType="image/" + fmt.lower(),
                        data=base64.b64encode(stream.getvalue()).decode())


def shot(*images, **meta):
    return [TextContent(type="text", text=json.dumps(meta)), *images]


class AutomaticReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_register_before_capture_then_finalize_with_a_manual_pose(self):
        before, top, after = image(), image(100), image(200)
        order = []
        requested = []

        async def capture(**kwargs):
            order.append("shot")
            return shot(before if not requested else after, capture_source=kwargs["capture_source"],
                        captureSource="game_view", camera="Main Camera", imageWidth=4, imageHeight=5,
                        game_view_resized={"restored": not requested})

        review = VisualReview(asyncio.Lock(), unity_shot=capture)
        register = review.register_frame

        def trace(**kwargs):
            ref = register(**kwargs)
            order.append(ref.frame_id)
            return ref

        async def edit():
            order.append("edit")
            ref = review.register_frame(source="camera", role="pose", pose="top")
            requested.append((ref, top))
            return {"result": {"name": "top", "image": 1}}

        with patch.object(review, "register_frame", side_effect=trace):
            legacy = await review.run(edit, "scene_view")
        self.assertEqual(order, ["f1", "shot", "edit", "f2", "f3", "shot"])
        self.assertEqual(review.image_blocks, ())
        self.assertEqual(legacy.content[1:], [before, after])
        self.assertEqual(legacy.structuredContent["result"]["image"], 1)
        self.assertEqual(legacy.structuredContent["visual_checks"][0]["before"], 1)
        self.assertNotIn("visual_report", legacy.structuredContent)
        report = await asyncio.to_thread(review.finalize, requested_blocks=requested,
                                         assertions=[{"name": "appearance_matches_reference"}])
        self.assertIs(review.finalize(), report)
        self.assertEqual(review.image_blocks, (before, after, top))
        self.assertEqual([r["image_index"] for r in report["frames"]], [1, 3, 2])
        first, pose, last = report["frames"]
        self.assertEqual((first["requested_source"], first["actual_source"]), ("scene_view", "game_view"))
        self.assertEqual((last["observed_size"], last["camera"]), ([4, 5], "Main Camera"))
        self.assertTrue(first["restored"])
        self.assertIs(last["restored"], False)
        self.assertEqual(pose["pose"], "top")
        self.assertEqual(last["reason"], "RESTORE_FAILED")
        self.assertEqual(report["evidence"], "partial")
        self.assertEqual(report["comparisons"][0]["state"], "not_comparable")
        self.assertEqual(report["comparisons"][0]["reason"], "INCOMPLETE_EVIDENCE")
        self.assertEqual(report["assertions"][0]["state"], "not_checked")
        self.assertEqual(json.loads(legacy.content[0].text), legacy.structuredContent)
        self.assertEqual(legacy.content[1:], [before, after])
        self.assertNotIn(top.data, json.dumps(report))
        self.assertEqual(order.count("edit"), 1)
        self.assertEqual(order.count("shot"), 2)

    async def test_both_grouped_in_wire_order_not_completion_order(self):
        b1, b2, u1, u2 = image(fmt="JPEG"), image(50, fmt="JPEG"), image(100), image(200)
        blender = iter([b1, b2])
        unity = iter([u1, u2])

        async def blender_shot(**kwargs):
            await asyncio.sleep(0)
            return shot(next(blender))

        async def unity_shot(**kwargs):
            # The local server echoes the request as capture_source even when
            # the editor did not report an actual captureSource.
            return shot(next(unity), capture_source="scene_view", camera="A")

        review = VisualReview(asyncio.Lock(), unity_shot=unity_shot, blender_shot=blender_shot)
        operation = AsyncMock(return_value={"result": 1})
        legacy = await review.run(operation, "both")
        report = review.finalize()
        self.assertEqual(legacy.content[1:], [b1, b2, u1, u2])
        self.assertEqual(review.image_blocks, (b1, b2, u1, u2))
        self.assertEqual([r["image_index"] for r in report["frames"]], [1, 3, 2, 4])
        self.assertEqual(report["frames"][0]["actual_source"], "blender")
        self.assertIsNone(report["frames"][1]["actual_source"])
        self.assertEqual([pair["reason"] for pair in report["comparisons"]],
                         ["CAMERA_NOT_CONFIRMED", "SOURCE_NOT_CONFIRMED"])
        operation.assert_awaited_once()

    async def test_missing_before_preserves_after_and_does_not_repeat_edit(self):
        after = image()
        shot_error = RuntimeError("raw fixture detail")
        shot_error.code = "NO_ACTIVE_SCENE_VIEW"
        error = ToolError("upstream detail")
        error.__cause__ = shot_error
        capture = AsyncMock(side_effect=[error, shot(after, actual_source="scene_view", restored="unknown")])
        operation = AsyncMock(return_value={"result": 1})
        review = VisualReview(asyncio.Lock(), unity_shot=capture)
        legacy = await review.run(operation, "scene_view")
        report = review.finalize()
        self.assertFalse(legacy.isError)
        self.assertEqual(legacy.structuredContent["visual_checks"][0]["after"], 1)
        self.assertEqual(report["evidence"], "partial")
        self.assertEqual([r["image_index"] for r in report["frames"]], [None, 1])
        self.assertEqual(report["frames"][0]["reason"], "NO_ACTIVE_SCENE_VIEW")
        self.assertIsNone(report["frames"][1]["restored"])
        self.assertNotIn("detail", json.dumps(report))
        self.assertEqual(review.image_blocks, (after,))
        self.assertEqual(capture.await_count, 2)
        operation.assert_awaited_once()

    async def test_failed_operation_timeout_and_unavailable_view_are_separate(self):
        capture = AsyncMock(side_effect=[TimeoutError(), shot(reason="NO_ACTIVE_GAME_VIEW")])
        operation = AsyncMock(side_effect=RuntimeError("write result unknown"))
        review = VisualReview(asyncio.Lock(), unity_shot=capture)
        legacy = await review.run(operation, "game_view")
        report = review.finalize()
        self.assertTrue(legacy.isError)
        self.assertTrue(legacy.structuredContent["check_before_retry"])
        self.assertEqual(report["evidence"], "missing")
        self.assertEqual([r["reason"] for r in report["frames"]], ["CAPTURE_TIMEOUT", "NO_ACTIVE_GAME_VIEW"])
        self.assertNotIn("write result", json.dumps(report))
        self.assertEqual(review.image_blocks, ())
        operation.assert_awaited_once()
        self.assertEqual(capture.await_count, 2)

    async def test_cancelled_before_propagates_and_unlocks_without_edit(self):
        capture = AsyncMock(side_effect=asyncio.CancelledError())
        operation = AsyncMock()
        lock = asyncio.Lock()
        review = VisualReview(lock, unity_shot=capture)
        with self.assertRaises(asyncio.CancelledError):
            await review.run(operation, "scene_view")
        self.assertFalse(lock.locked())
        self.assertEqual(review.finalize()["frames"][0]["reason"], "CAPTURE_CANCELLED")
        operation.assert_not_awaited()
        capture.assert_awaited_once()

    async def test_cancelled_child_drains_sibling_before_unlock_in_both_phases(self):
        for phase, effects in (("before", 0), ("after", 1)):
            with self.subTest(phase=phase):
                entered, cleaning, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
                lock = asyncio.Lock()
                operation = AsyncMock(return_value={"result": True})
                siblings, held = [], []
                valid = image()

                async def blender(**kwargs):
                    if operation.await_count != effects:
                        return shot(valid)
                    siblings.append(asyncio.current_task())
                    entered.set()
                    try:
                        await finish.wait()
                    except asyncio.CancelledError:
                        held.append(lock.locked())
                        cleaning.set()
                        await finish.wait()
                        held.append(lock.locked())
                    # Even if the bridge suppresses cancellation during cleanup,
                    # this is not successful evidence.
                    return shot(valid)

                async def unity(**kwargs):
                    if operation.await_count != effects:
                        return shot(valid)
                    await entered.wait()
                    raise asyncio.CancelledError

                review = VisualReview(lock, unity_shot=unity, blender_shot=blender)
                task = asyncio.create_task(review.run(operation, "both"))
                try:
                    async with asyncio.timeout(3):
                        await cleaning.wait()
                        self.assertTrue(lock.locked())
                        self.assertFalse(task.done())
                        finish.set()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    self.assertEqual(held, [True, True])
                    self.assertTrue(siblings[0].cancelled())
                    self.assertFalse(lock.locked())
                    self.assertEqual(operation.await_count, effects)
                    frames = review.finalize()["frames"]
                    self.assertEqual([f["reason"] for f in frames if f["phase"] == phase],
                                     ["CAPTURE_CANCELLED", "CAPTURE_CANCELLED"])
                    self.assertEqual(review.image_blocks, ())
                finally:
                    finish.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, *siblings, return_exceptions=True)

    async def test_suppressed_cancellation_never_starts_an_edit(self):
        async def capture(**kwargs):
            asyncio.current_task().cancel()
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                return shot(image())

        operation = AsyncMock(return_value={"result": True})
        review = VisualReview(asyncio.Lock(), unity_shot=capture)
        with self.assertRaises(asyncio.CancelledError):
            await review.run(operation, "game_view")
        operation.assert_not_awaited()
        self.assertEqual(review.finalize()["frames"][0]["reason"], "CAPTURE_CANCELLED")

    async def test_restore_failure_retains_image_and_only_the_machine_code(self):
        first, last = image(), image(200)
        capture = AsyncMock(side_effect=[
            shot(first, captureSource="game_view", camera="Main", restored=True),
            shot(last, captureSource="game_view", camera="Main", restored=False,
                 reason="RESTORE_FAILED", message="raw fixture details"),
        ])
        operation = AsyncMock(return_value={"result": True})
        review = VisualReview(asyncio.Lock(), unity_shot=capture)
        legacy = await review.run(operation, "game_view")
        report = review.finalize()
        self.assertEqual(legacy.content[1:], [first, last])
        self.assertEqual(review.image_blocks, (first, last))
        after = report["frames"][1]
        self.assertEqual((after["image_index"], after["reason"]), (2, "RESTORE_FAILED"))
        self.assertIs(after["restored"], False)
        self.assertEqual(report["evidence"], "partial")
        self.assertEqual(report["comparisons"][0]["state"], "not_comparable")
        self.assertNotIn("raw fixture", json.dumps(report))
        operation.assert_awaited_once()
        self.assertEqual(capture.await_count, 2)

    async def test_only_explicit_false_after_an_observed_resize_implies_restore_failure(self):
        for meta, expected in (({}, None), ({"restored": False}, False),
                               ({"game_view_resized": {}}, None),
                               ({"game_view_resized": {"restored": None}}, None),
                               ({"game_view_resized": {"restored": 0}}, None),
                               ({"game_view_resized": {"restored": "false"}}, None)):
            with self.subTest(meta=meta):
                capture = AsyncMock(return_value=shot(image(), camera="Main", captureSource="game_view", **meta))
                review = VisualReview(asyncio.Lock(), unity_shot=capture)
                await review.run(AsyncMock(return_value={}), "game_view")
                report = review.finalize()
                self.assertEqual(report["evidence"], "complete")
                self.assertEqual(report["comparisons"][0]["state"], "comparable")
                for f in report["frames"]:
                    self.assertIs(f["restored"], expected)
                    self.assertNotIn("reason", f)

    async def test_disabled_and_read_only_do_not_allocate_or_capture(self):
        operation = AsyncMock(return_value={"result": "ok"})
        review = VisualReview(asyncio.Lock())
        with self.assertRaises(ToolError):
            await review.run(operation, "scene_view")
        operation.assert_not_awaited()
        self.assertEqual(await review.run(operation), {"result": "ok"})
        self.assertEqual(review.finalize()["evidence"], "not_requested")
        operation.assert_awaited_once()

    async def test_auto_before_call_only_one_pair_and_manual_only_path(self):
        valid = image()
        capture = AsyncMock(return_value=shot(valid, captureSource="scene_view", camera="C"))
        review = VisualReview(asyncio.Lock(), unity_shot=capture)

        async def operations():
            for _ in range(3):
                await review.before_call("unity", "manage_gameobject", {"action": "create"})
            return {"result": True}

        await review.run(operations)
        self.assertEqual(capture.await_count, 2)
        self.assertEqual(len(review.finalize()["frames"]), 2)

        other = VisualReview(asyncio.Lock(), unity_shot=capture)
        pose = other.register_frame(source="camera", role="pose", pose="top")
        self.assertEqual(await other.run(AsyncMock(return_value={"result": 1})), {"result": 1})
        report = other.finalize(requested_blocks=[(pose, valid)])
        self.assertEqual(report["frames"][0]["image_index"], 1)
        self.assertEqual(capture.await_count, 2)

    async def test_pixel_budget_includes_boundary_and_precedes_decode(self):
        at_limit = image(size=(1920, 1920))
        capture = AsyncMock(return_value=shot(at_limit, camera="Main", captureSource="scene_view"))
        review = VisualReview(asyncio.Lock(), unity_shot=capture)
        await review.run(AsyncMock(return_value={}), "scene_view")
        report = await asyncio.to_thread(review.finalize)
        self.assertEqual(report["evidence"], "complete")
        self.assertEqual(report["frames"][0]["observed_size"], [1920, 1920])

        def oversized(width):
            raw = bytearray(base64.b64decode(at_limit.data))
            raw[16:20] = width.to_bytes(4, "big")
            return at_limit.model_copy(update={"data": base64.b64encode(raw).decode()})

        a, b = oversized(1921), oversized(1922)
        review = VisualReview(asyncio.Lock(), unity_shot=AsyncMock(side_effect=[shot(a), shot(b)]))
        with patch.object(Image, "open") as decoder:
            legacy = await review.run(AsyncMock(return_value={}), "scene_view")
            report = review.finalize()
            decoder.assert_not_called()
        self.assertEqual(legacy.content[1:], [a, b])
        self.assertEqual(review.image_blocks, (a, b))
        self.assertEqual(report["evidence"], "missing")
        self.assertEqual([r["reason"] for r in report["frames"]], ["PIXEL_LIMIT_EXCEEDED"] * 2)
