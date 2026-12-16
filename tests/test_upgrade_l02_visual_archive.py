"""L02 archive joins only finalized V01 wire positions. All frames are synthetic."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.types import ImageContent, TextContent

import activity_log
from activity_log import ActivityLogger, read_media_image, summarize_telemetry, telemetry_path_for
from request_trace import RequestTrace

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_upgrade_v01_runtime import POSE, RAW, png, reply
else:
    from test_mcp_contract import OfflineFixture
    from test_upgrade_v01_runtime import POSE, RAW, png, reply


class VisualArchive(OfflineFixture):
    async def invoke(self, responses, *, code="result = " + POSE, visual="scene_view"):
        path = self.root / "activity-test.jsonl"
        editor = SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
                                 supports_tool=AsyncMock(return_value=False),
                                 call_tool=AsyncMock(side_effect=responses))
        app = self.server(unity=True, editor=editor, code_mode_only=True, activity_log_path=path)
        with patch.object(ActivityLogger, "record", autospec=True, side_effect=ActivityLogger.record) as log:
            response = await app.call_tool("run_code", dict(code=code, visual=visual, outcome_version=1))
        log.assert_called_once()
        self.assertEqual(editor.call_tool.await_count, len(responses))
        self.assertEqual(log.call_args.kwargs["image_blocks"], response.content)
        self.assertEqual(json.loads(response.content[0].text), response.structuredContent)
        detail = json.loads(path.read_text(encoding="utf8"))
        compact = json.loads(telemetry_path_for(path).read_text(encoding="utf8"))
        self.assertEqual(detail["request_id"], compact["request_id"])
        self.assertNotIn("images", compact)
        self.assertNotIn("image", compact)
        for block in response.content[1:]:
            self.assertNotIn(block.data, json.dumps(compact))
            self.assertNotIn(block.data, repr(log.call_args.kwargs["trace_facts"]))
        return path, response, detail, compact

    def verify(self, path, response, detail, compact, evidence, indices):
        report = response.structuredContent["visual_report"]
        self.assertEqual(report["evidence"], evidence)
        self.assertEqual([f["image_index"] for f in report["frames"]], indices)
        refs = [dict(frame_id=f["frame_id"], image_index=f["image_index"]) for f in report["frames"]]
        for row in (detail, compact):
            self.assertEqual(row["evidence"], evidence)
            self.assertEqual(row["frames"], refs)
        self.assertEqual(summarize_telemetry(path, metrics_version=2)["evidence"], {evidence: 1})
        images = detail.get("images", [detail["image"]] if "image" in detail else [])
        for meta in images:
            index = meta["image_index"]
            self.assertEqual(read_media_image(path, meta["id"])[0], base64.b64decode(response.content[index].data))
            self.assertIn({"frame_id": meta["frame_id"], "image_index": index}, refs)
        return images

    async def test_invalid_before_does_not_relabel_after_or_manual(self):
        args = await self.invoke([reply("%%%", source="scene_view"), reply(png("green")),
                                  reply(png("blue"), source="scene_view")])
        images = self.verify(*args, "partial", [None, 2, 1])
        self.assertEqual([(m["frame_id"], m["image_index"], m["role"], m.get("phase"), m["capture_source"])
                          for m in images], [("f3", 1, "automatic", "after", "scene_view"),
                                             ("f2", 2, "pose", None, "game_view")])

    async def check_pair(self, first, last):
        args = await self.invoke([reply(first, source="scene_view"), reply(png("green")),
                                  reply(last, source="scene_view")])
        images = self.verify(*args, "complete", [1, 3, 2])
        self.assertEqual([(m["frame_id"], m.get("phase")) for m in images],
                         [("f1", "before"), ("f3", "after"), ("f2", None)])
        self.assertEqual([m["image_index"] for m in images], [1, 2, 3])

    async def test_exact_normal_wire_order(self):
        await self.check_pair(png("red"), png("blue"))

    async def test_identical_auto_does_not_erase_or_renumber_wire_evidence(self):
        await self.check_pair(png("red"), png("red"))

    async def test_six_cached_slots_do_not_shrink_the_wire_manifest(self):
        manual = [png((40 * i, 10, 40)) for i in range(6)]
        args = await self.invoke([reply(png("red"), source="scene_view"), reply(*manual),
                                  reply(png("blue"), source="scene_view")], code="result = " + RAW)
        images = self.verify(*args, "complete", [1, 3, 4, 5, 6, 7, 8, 2])
        self.assertEqual([m["image_index"] for m in images], list(range(1, 7)))
        self.assertEqual(len(args[1].content[1:]), 8)

    async def test_missing_frame_keeps_null_without_fabricating_an_attachment(self):
        args = await self.invoke([{"content": []}], visual="auto")
        images = self.verify(*args, "missing", [None])
        self.assertFalse(images)

    async def test_script_cannot_supply_top_level_visual_facts(self):
        code = ("result = {'visual_report': {'version':1, 'evidence':'complete',"
                "'frames':[{'frame_id':'f1','image_index':1}]}}")
        _, response, detail, compact = await self.invoke([], code=code, visual="auto")
        self.assertNotIn("visual_report", response.structuredContent)
        for row in (detail, compact):
            self.assertEqual(row["evidence"], "unknown")
            self.assertFalse(row.get("frames"))
            self.assertNotIn("image", row)

    def test_allowlist_rejects_raw_labels_and_legacy_text_even_on_failed_cache_decode(self):
        mark = "NEVER_A_FRAME_LABEL"
        display = {"images": [{"phase": "before", "camera": mark},
                              {"phase": "after", "changed_percent": 0, "path": mark}]}
        blocks = [TextContent(type="text", text=json.dumps(display)),
                  ImageContent(type="image", mimeType="image/png", data="%%%"),
                  ImageContent(type="image", mimeType="image/png", data=png("green"))]
        rows = [dict(frame_id="f1", image_index=1, role="automatic", phase="before"),
                dict(frame_id="f2", image_index=2, role=mark, actual_source=mark, phase="after",
                     requested_source="scene_view", camera=mark, path=mark, pose=mark, reason=mark)]
        report = dict(version=1, evidence="missing", frames=rows, assertions=[{"name": mark}])
        facts = activity_log.finalized_visual_facts(report, blocks)
        self.assertNotIn(mark, repr(facts))
        path = self.root / "activity-allowlist.jsonl"
        item = ActivityLogger(path).record(tool="run_code", trace=RequestTrace("run_code"),
                                           trace_facts=facts, image_blocks=blocks)
        self.assertEqual(item["image"]["image_index"], 2)
        self.assertEqual(item["image"]["frame_id"], "f2")
        for key in ("role", "phase", "path", "camera", "capture_source", "pose"):
            self.assertNotIn(key, item["image"])
        self.assertNotIn(mark, json.dumps(item))
        compact = json.loads(telemetry_path_for(path).read_text(encoding="utf8"))
        self.assertNotIn(mark, json.dumps(compact))
        self.assertEqual(compact["frames"], [{"frame_id": "f1", "image_index": 1},
                                             {"frame_id": "f2", "image_index": 2}])

    def test_ambiguous_or_unbounded_manifest_fails_closed_without_positional_fallback(self):
        block = ImageContent(type="image", mimeType="image/png", data=png("red"))
        row = dict(frame_id="f1", image_index=1, role="automatic", phase="after")
        good = dict(version=1, frames=[row], evidence="complete")
        for updates in (dict(version=True), dict(evidence="invented"),
                        dict(frames=[dict(row, frame_id="private")]),
                        dict(frames=[dict(row, frame_id="f0")]),
                        dict(frames=[dict(row, frame_id="f" + "1" * 3000)]),
                        dict(frames=[dict(row, image_index=True)]),
                        dict(frames=[dict(row, image_index=0)]),
                        dict(frames=[dict(row, image_index=2)]),
                        dict(frames=[dict(row, image_index=None)]),
                        dict(evidence="partial", frames=[row, dict(row, image_index=None)]),
                        dict(frames=[row, dict(row, frame_id="f2")]),
                        dict(evidence="missing", frames=[dict(row, frame_id=f"f{i}", image_index=None)
                                                         for i in range(1, 24)])):
            facts = activity_log.finalized_visual_facts({**good, **updates}, [block])
            self.assertEqual(facts, {"evidence": "unknown", "frames": ()})
        self.assertEqual(activity_log.finalized_visual_facts(good, [block] * 11), facts)
        entry = ActivityLogger(self.root / "activity-invalid.jsonl").record(
            tool="run_code", trace=RequestTrace("run_code"), trace_facts=facts, image_blocks=[block])
        self.assertNotIn("image", entry)
        self.assertEqual(entry["evidence"], "unknown")

    def test_legacy_identical_pair_cache_behavior_is_unchanged(self):
        display = {"images": [{"phase": "before", "capture_source": "scene_view"},
                              {"phase": "after", "capture_source": "scene_view", "changed_percent": 0}]}
        block = ImageContent(type="image", mimeType="image/png", data=png("red"))
        blocks = [TextContent(type="text", text=json.dumps(display)), block, block]
        entry = ActivityLogger(self.root / "activity-legacy.jsonl").record(
            tool="run_code", image_blocks=blocks, trace=RequestTrace("run_code"))
        self.assertNotIn("image", entry)
        self.assertNotIn("frames", entry)
        self.assertEqual(entry["evidence"], "unknown")
