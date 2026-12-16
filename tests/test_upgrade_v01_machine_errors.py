"""V01/V02: typed camera error receipts through the real SDK serializer, no live calls."""

import json
from unittest.mock import AsyncMock

from mcp.types import CallToolResult, ImageContent, TextContent

from activity_log import finalized_visual_facts

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_upgrade_u01 import adapter
    from .test_upgrade_v01_runtime import POSE, PREP, png
else:
    from test_mcp_contract import OfflineFixture
    from test_upgrade_u01 import adapter
    from test_upgrade_v01_runtime import POSE, PREP, png


PIXELS = png("green")
OPTIONS = {"fallback": "capture_if_allowed", "max_extra_frames": 1}
CASES = (
    ("absent", {}, False),
    ("denied", {"success": False}, True),
    ("restore", {"error": {"code": "RESTORE_FAILED"}}, True),
    ("operation", {"error": {"code": "UNITY_OPERATION_FAILED"}}, True),
    ("capture", {"error": {"code": "CAPTURE_FAILED"}}, True),
    ("null", {"error": None}, False),
)


def packet(data, *blocks):
    return CallToolResult(isError=False, structuredContent=data, content=list(blocks))


class CameraMachineErrors(OfflineFixture):
    async def run_route(self, route, mask, *, restored=True, legacy=False, code=None):
        camera = dict(camera="Main", captureSource="game_view", imageWidth=6, imageHeight=4)
        if route == "capture":
            camera.update(mask)
        shot = packet({"success": True, "data": camera}, ImageContent(type="image", data=PIXELS, mimeType="image/png"))
        steps = [shot]
        if route != "capture":
            prepare = packet(PREP["structured_content"])
            text = [TextContent(type="text", text=json.dumps(mask))] if mask else []
            steps = [prepare, shot, packet({"restored": restored}, *text)]
            if route == "automatic":
                steps.extend((prepare, shot, packet({"restored": True})))
        editor, rpc = adapter(*steps)
        editor.supports_tool = AsyncMock(return_value=route != "capture")
        app = self.server(unity=True, editor=editor, code_mode_only=True)
        args = (dict(code=code or "result=1", visual="game_view") if route == "automatic"
                else dict(code="result=" + POSE, visual="auto"))
        if not legacy:
            args.update(outcome_version=1, visual_options=OPTIONS)
        result = await app.call_tool("run_code", args)
        self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
        return result, editor.supports_tool.await_count, [call.args[0] for call in rpc.await_args_list]

    async def test_camera_and_restore_matrix(self):
        for route in ("capture", "manual", "automatic"):
            for label, mask, denied in CASES:
                with self.subTest(route=route, label=label):
                    result, probes, calls = await self.run_route(route, mask)
                    cycles = 2 if route == "automatic" and not denied else 1
                    cycle = (["manage_camera"] if route == "capture" else
                             ["execute_code", "manage_camera", "execute_code"])
                    self.assertEqual((probes, calls), (cycles, cycle * cycles))
                    self.assertEqual([b.data for b in result.content[1:]], [PIXELS] * cycles)
                    payload = result.structuredContent
                    report = payload["visual_report"]
                    frames = report["frames"]
                    self.assertEqual([f["image_index"] for f in frames], list(range(1, cycles + 1)))
                    facts = finalized_visual_facts(report, list(result.content))
                    self.assertEqual(facts["evidence"], report["evidence"])
                    self.assertEqual(report["evidence"], "missing" if denied else "complete")
                    if not denied:
                        self.assertIs(frames[0]["restored"], None if route == "capture" else True)
                        self.assertFalse(report["fallback"])
                    elif route == "capture":
                        expected = "RESTORE_FAILED" if label == "restore" else "CAPTURE_FAILED"
                        self.assertEqual(frames[0]["reason"], expected)
                    else:
                        self.assertIsNone(frames[0]["restored"])
                        self.assertEqual(frames[0]["reason"], "CAPTURE_FAILED")
                        self.assertEqual(report["fallback"], [{"kind": "inspect", "reason": "CAPTURE_FAILED"}])
                        self.assertEqual((payload["next"], payload["outcome"]["verification"]),
                                         ("inspect", "incomplete"))
                        retries = [(i["code"], i["retry"]) for i in payload["outcome"]["issues"]]
                        self.assertEqual(retries.count(("CAPTURE_FAILED", "inspect_first")), 1)

    async def test_only_typed_local_machine_codes_not_prose_or_result_fields(self):
        for mask in ({"error": {}}, {"error": ""}, {"error": {"code": ""}},
                     {"error": {"message": "CAPTURE_FAILED"}}, {"error": {"code": "failed to restore"}},
                     {"message": "UNITY_OPERATION_FAILED"}):
            with self.subTest(mask=mask):
                result, _, _ = await self.run_route("manual", mask)
                self.assertEqual(result.structuredContent["visual_report"]["evidence"], "complete")
        result, _, _ = await self.run_route("capture", {"result": {"error": {"code": "CAPTURE_FAILED"}}})
        self.assertEqual(result.structuredContent["visual_report"]["evidence"], "complete")
        result, _, calls = await self.run_route("automatic", {"error": {"reason": "UNKNOWN_17"}})
        self.assertEqual(len(calls), 3)
        self.assertEqual(result.structuredContent["next"], "inspect")
        self.assertNotIn("UNKNOWN_17", result.content[0].text)

    async def test_coherent_false_and_known_effect_survive_typed_error(self):
        result, probes, calls = await self.run_route("automatic", {"error": {"code": "UNITY_OPERATION_FAILED"}},
                                                    restored=False, code="create_file('once.txt', 'ok')")
        self.assertEqual((probes, len(calls)), (1, 3))
        payload = result.structuredContent
        frame, = payload["visual_report"]["frames"]
        self.assertEqual((frame["restored"], frame["reason"], frame["image_index"]), (False, "RESTORE_FAILED", 1))
        self.assertEqual((payload["stats"]["write_ops"], payload["outcome"]["effect"]), (1, "applied"))
        self.assertEqual(payload["next"], "inspect")

    async def test_legacy_capture_remains_unchanged(self):
        result, probes, calls = await self.run_route("automatic", {"error": {"code": "CAPTURE_FAILED"}}, legacy=True)
        self.assertEqual((probes, len(calls)), (2, 6))
        self.assertEqual([b.data for b in result.content[1:]], [PIXELS, PIXELS])
        self.assertNotIn("outcome", result.structuredContent)
        self.assertNotIn("visual_report", result.structuredContent)
