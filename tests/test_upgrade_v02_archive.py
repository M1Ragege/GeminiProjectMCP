"""V02 x L02: no frame attempts, but the server can attest missing coverage."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.types import ImageContent, TextContent

from activity_log import ActivityLogger, finalized_visual_facts, summarize_telemetry, telemetry_path_for
import outcomes
import server

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_upgrade_u03 import OK, READ, WRITE, envelope, native_reply, row
else:
    from test_mcp_contract import OfflineFixture
    from test_upgrade_u03 import OK, READ, WRITE, envelope, native_reply, row


class UncoveredArchive(OfflineFixture):
    def setup_case(self, label, *, native=False, responses=(), read_only=False):
        path = self.root / f"activity-{label}.jsonl"
        editor = SimpleNamespace(url="http://127.0.0.1:9999/mcp", close=AsyncMock(),
                                 supports_tool=AsyncMock(return_value=native),
                                 call_tool=AsyncMock(side_effect=responses))
        app = self.server(unity=True, editor=editor, code_mode_only=True,
                          read_only=read_only, activity_log_path=path)
        return app, path, editor

    async def check(self, case, expected, *, code="result=1", **options):
        app, path, _ = case
        args = dict(code=code, outcome_version=1, visual_options={})
        with patch.object(ActivityLogger, "record", autospec=True, side_effect=ActivityLogger.record) as log:
            result = await app.call_tool("run_code", {**args, **options})
        log.assert_called_once()
        fields = log.call_args.kwargs
        self.assertNotIn("_trace_unattempted", fields["telemetry"] or {})
        self.assertNotIn("uncovered_views", fields["trace_facts"])
        detail, compact = (json.loads(f.read_text(encoding="utf8")) for f in (path, telemetry_path_for(path)))
        self.assertEqual(detail["request_id"], compact["request_id"])
        if expected == "missing":
            self.assertEqual([b.type for b in result.content], ["text"])
            self.assertEqual(json.loads(result.content[0].text), result.structuredContent)
            report = result.structuredContent["visual_report"]
            self.assertEqual((report["evidence"], report["frames"]), ("missing", []))
            # Outside the trusted server boundary this shape alone is NOT proof.
            self.assertEqual(finalized_visual_facts(report, result.content)["evidence"], "unknown")
        self.assertEqual((detail["evidence"], compact["evidence"]), (expected, expected))
        self.assertEqual(summarize_telemetry(path, metrics_version=2)["evidence"], {expected: 1})
        for record in (detail, compact):
            self.assertEqual(record["frames"], [])
            self.assertNotIn("image", record)
            self.assertNotIn("images", record)
        return result

    async def test_denied_view_before_dispatch(self):
        for view, dry in (("both", False), ("scene_view", True)):
            with self.subTest(view=view), patch("server.execute_code_mode", new_callable=AsyncMock) as execute:
                case = self.setup_case(view)
                result = await self.check(case, "missing", visual=view, dry_run=dry)
                self.assertTrue(result.isError)
                expected = ["blender", "scene_view"] if view == "both" else [view]
                self.assertEqual(result.structuredContent["visual_report"]["uncovered_views"], expected)
                execute.assert_not_awaited()
                case[2].call_tool.assert_not_awaited()

    async def test_opaque_prefix_blocks_a_late_before_without_replaying(self):
        opaque = ("execute_code", {"action": "execute", "code": "opaque"})
        for native in (False, True):
            for size in (25, 26):
                with self.subTest(native=native, size=size):
                    sent = []

                    async def send(name, args, **kwargs):
                        if name == "batch_execute":
                            sent.extend((c["tool"], c["params"]) for c in args["commands"])
                            return native_reply(*(row(OK) for _ in args["commands"]))
                        sent.append((name, args))
                        return envelope(OK)

                    calls = [opaque, *([READ] * (size - 2)), WRITE]
                    case = self.setup_case(f"batch-{native}-{size}", native=native, responses=send)
                    result = await self.check(case, "missing", code=f"result=unity.batch({calls!r})")
                    self.assertEqual(sent, calls)
                    self.assertFalse(result.isError)
                    self.assertEqual(result.structuredContent["visual_report"]["uncovered_views"], ["scene_view"])

    async def test_script_report_is_not_server_attestation(self):
        forged = dict(version=1, evidence="missing", frames=[], uncovered_views=["scene_view"])
        code = f"result={{'visual_report':{forged!r}}}"
        for label, options in (("unknown", None), ("not_requested", {})):
            result = await self.check(self.setup_case(label), label, code=code, visual_options=options)
            self.assertEqual(result.structuredContent["result"]["visual_report"], forged)

    async def test_read_only_game_view_never_dispatches(self):
        case = self.setup_case("readonly", read_only=True)
        result = await self.check(case, "missing", visual="game_view")
        self.assertTrue(result.isError)
        case[2].call_tool.assert_not_awaited()

    async def test_replaced_or_inconsistent_publication_cannot_reuse_private_proof(self):
        publish = outcomes._publish
        for kind in ("clone", "labels", "version", "frame", "omitted", "image", "text", "encoding"):
            def alter(response, collector, limit):
                if kind == "encoding":
                    return publish(response, collector, 1)
                result = publish(response, collector, limit)
                report = result.structuredContent["visual_report"]
                if kind == "clone":
                    result.structuredContent["visual_report"] = dict(report)
                elif kind == "labels":
                    report["uncovered_views"][:] = ["game_view"]
                elif kind == "version":
                    report["version"] = True
                elif kind == "frame":
                    report["frames"] = [{"frame_id": "f1", "image_index": 1}]
                elif kind == "omitted":
                    report["frames_omitted"] = 1
                elif kind == "image":
                    result.content.append(ImageContent(type="image", mimeType="image/png", data="QUJD"))
                elif kind == "text":
                    result.content.append(TextContent(type="text", text="extra"))
                return result

            with self.subTest(kind=kind), patch.object(outcomes, "_publish", alter):
                result = await self.check(self.setup_case(kind), "unknown", visual="both")
                if kind == "encoding":
                    self.assertTrue(result.structuredContent["truncated"])
                    self.assertNotIn("visual_report", result.structuredContent)

    async def test_cancelled_publication_cannot_supply_proof_to_next_request(self):
        case = self.setup_case("cancel")
        with (patch.object(outcomes, "_publish", side_effect=asyncio.CancelledError),
              self.assertRaises(asyncio.CancelledError)):
            await case[0].call_tool("run_code", dict(code="result=1", outcome_version=1,
                                                     visual_options={}, visual="both"))
        self.assertIsNone(server._ACTIVE_TELEMETRY.get())
        await self.check(case, "not_requested")
        case[2].call_tool.assert_not_awaited()
