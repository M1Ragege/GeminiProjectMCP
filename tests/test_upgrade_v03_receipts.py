"""V03 legacy UI audit receipts, through a fake SDK session and the real serializer."""

import hashlib
import json

from mcp.types import CallToolResult, TextContent

from code_mode import _build_audit_ui_csharp, run_unity_code
from unity_bridge import MAX_TEXT_CHARS

if __package__:
    from .test_mcp_contract import OfflineFixture
    from .test_upgrade_u01 import adapter
else:
    from test_mcp_contract import OfflineFixture
    from test_upgrade_u01 import adapter


ARGS = dict(root_path="Canvas", resolutions=[(1366, 768), (800, 450)], include_inactive=False, max_issues=1)
SCRIPT = "result=unity.audit_ui('Canvas',[(1366,768),(800,450)],False,1)"
REPORT = {"scene": "Fixture", "canvasesFound": 1, "canvases": [], "auditedElements": 5,
          "issueCount": 1, "truncated": True,
          "issues": [{"kind": "zero_size", "resolution": "800x450", "path": "Canvas/Child"}]}
OK = {"success": True, "data": {"result": REPORT}}
EXPECTED = {**REPORT, "success": True, "resolutions": ["1366x768", "800x450"], "byKind": {"zero_size": 1}}
PRIVATE = "private-audit-detail-fixture"
CSPAYLOAD_SHA256 = "eda82bb84abd302d160cff570fe64ddb701d760470c9925155d51648ba65aa94"


def packet(structured, *rendered):
    blocks = [TextContent(type="text", text=v if isinstance(v, str) else json.dumps(v)) for v in rendered]
    return CallToolResult(isError=False, content=blocks, structuredContent=structured)


class LegacyAuditReceipts(OfflineFixture):
    def check_calls(self, rpc):
        rpc.assert_awaited_once()
        tool, args = rpc.await_args.args
        self.assertEqual(tool, "execute_code")
        self.assertEqual(args, {"action": "execute", "code": _build_audit_ui_csharp(**ARGS)})
        self.assertEqual(hashlib.sha256(args["code"].encode()).hexdigest(), CSPAYLOAD_SHA256)

    async def invoke(self, raw, *, version=1):
        editor, rpc = adapter(raw)
        app = self.server(unity=True, editor=editor, code_mode_only=True)
        args = {"code": SCRIPT}
        if version is not None:
            args["outcome_version"] = version
        reply = await app.call_tool("run_code", args)
        self.check_calls(rpc)
        if isinstance(reply, list):
            self.assertIsNone(version)
            self.assertEqual([block.type for block in reply], ["text"])
            return CallToolResult(content=reply, structuredContent=json.loads(reply[0].text))
        self.assertEqual([block.type for block in reply.content], ["text"])
        self.assertEqual(json.loads(reply.content[0].text), reply.structuredContent)
        return reply

    async def test_real_issue_limit_and_legacy_success_are_not_transport_loss(self):
        for response in (packet(OK), packet(OK, "Audit complete.", OK), packet(None, OK)):
            for version in (None, 1):
                with self.subTest(version=version, channels=len(response.content)):
                    result = await self.invoke(response, version=version)
                    self.assertFalse(result.isError)
                    self.assertEqual(list(result.structuredContent["result"].items()), list(EXPECTED.items()))
                    if version is None:
                        self.assertNotIn("outcome", result.structuredContent)
                    else:
                        self.assertEqual(result.structuredContent["outcome"]["status"], "ok")

    async def test_nested_refusal_restore_failure_and_contradiction_are_not_success(self):
        for raw, code in (
            (packet({"success": True, "data": {"result": {**REPORT, "success": False}}}), "UNITY_OUTCOME_UNKNOWN"),
            (packet({"success": True, "data": {"result": {**REPORT, "ok": False}}}), "UNITY_OUTCOME_UNKNOWN"),
            (packet({"success": True, "data": {"success": False, "result": REPORT}}), "UNITY_OUTCOME_UNKNOWN"),
            (packet({"success": True, "data": {"result": {**REPORT, "error": PRIVATE}}}), "UNITY_OUTCOME_UNKNOWN"),
            (packet({"success": True, "data": {"result": {**REPORT, "restored": False}}}), "RESTORE_FAILED"),
            (packet({"success": True, "data": {"result": {**REPORT,
                                                          "error": {"code": "RESTORE_FAILED"}}}}), "RESTORE_FAILED"),
            (packet({**OK, "restored": True}, {"error": {"code": "RESTORE_FAILED"}}), "UNITY_OUTCOME_UNKNOWN"),
            (packet(OK, {"data": {"result": json.dumps({"error": {"code": "RESTORE_FAILED"}})}}), "RESTORE_FAILED"),
            (packet(OK, {"data": {"result": {**REPORT, "issues": [], "issueCount": 0}}}), "UNITY_OUTCOME_UNKNOWN"),
            (packet(OK, '{"success":false,"success":true}'), "UNITY_OUTCOME_UNKNOWN"),
        ):
            with self.subTest(code=code):
                reply = await self.invoke(raw)
                payload = reply.structuredContent
                self.assertIs(payload["result"]["success"], False)
                self.assertEqual(payload["result"]["issues"], [])
                self.assertNotIn(PRIVATE, payload["result"]["error"])
                self.assertEqual((payload["next"], payload["check_before_retry"]), ("inspect", True))
                outcome = payload["outcome"]
                self.assertEqual((outcome["status"], outcome["effect"], outcome["verification"]),
                                 ("unknown", "unknown", "incomplete"))
                self.assertEqual([(i["code"], i["retry"], i["dispatched"]) for i in outcome["issues"]],
                                 [(code, "inspect_first", True)])

    async def test_transport_partial_never_certifies_a_positive_prefix(self):
        for raw in (
            packet({**OK, "truncated": True}),
            packet(OK, {"partial": True}),
            packet(OK, {"data": {"result": {**REPORT, "partial": True}}}),
            packet(OK, " " * (MAX_TEXT_CHARS + 1)),
            packet({**OK, "long": "x" * MAX_TEXT_CHARS}),
            packet(OK, *([{}] * 32), {"success": False}),
            packet({"success": True}, OK),
        ):
            with self.subTest(channels=len(raw.content)):
                reply = await self.invoke(raw)
                payload = reply.structuredContent
                self.assertIs(payload["result"]["success"], False)
                self.assertEqual((payload["next"], payload["outcome"]["issues"][0]["code"]),
                                 ("inspect", "UNITY_OUTCOME_UNKNOWN"))

    async def test_truncated_without_an_owned_typed_audit_report_is_transport_loss(self):
        minimal = {"success": True, "issues": [], "truncated": True}
        for raw in (packet(minimal), packet({"success": True, "data": {"result": minimal}}),
                    *(packet({"success": True, "data": {"result": {**REPORT, field: wrong}}})
                      for field, wrong in (("scene", 0), ("canvasesFound", True), ("canvases", {}),
                                           ("auditedElements", True), ("issueCount", True)))):
            with self.subTest(result=raw.structuredContent):
                reply = await self.invoke(raw)
                payload = reply.structuredContent
                self.assertIs(payload["result"]["success"], False)
                self.assertEqual((payload["next"], payload["outcome"]["issues"][0]["code"]),
                                 ("inspect", "UNITY_OUTCOME_UNKNOWN"))

    async def test_split_text_only_document_preserves_legacy_success(self):
        left = '{"success":true,'
        right = '"data":{"result":' + json.dumps(REPORT) + '}}'
        for version in (None, 1):
            with self.subTest(version=version):
                reply = await self.invoke(packet(None, left, right), version=version)
                self.assertFalse(reply.isError)
                self.assertEqual(list(reply.structuredContent["result"].items()), list(EXPECTED.items()))

    async def test_split_bounds_and_independent_negative_receipt_are_fail_closed(self):
        left = '{"success":true,'
        right = '"data":{"result":' + json.dumps(REPORT) + '}}'
        over = "x" * MAX_TEXT_CHARS
        very_long_left = '{"success":true,"padding_a":' + json.dumps(over[:80_000]) + ','
        very_long_right = '"padding_b":' + json.dumps(over[:80_000]) + ',' + right
        control = await self.invoke(packet(None, very_long_left, very_long_right))
        self.assertEqual(control.structuredContent["result"], EXPECTED)
        for raw in (packet(None, left, right, {"success": False}),
                    packet(None, left, right, over + "x"),
                    packet(None, very_long_left, very_long_right, over),
                    packet(None, OK, {"data": {"result": {"error": {"code": "RESTORE_FAILED"}}}})):
            with self.subTest(channels=len(raw.content)):
                result = (await self.invoke(raw)).structuredContent
                self.assertIs(result["result"]["success"], False)
                self.assertEqual(result["next"], "inspect")

    async def test_legacy_positional_alias_preserves_success_and_fails_without_rpc_replay(self):
        alias = SCRIPT.replace("unity.audit_ui", "unity_audit_ui")
        for raw, expected in ((packet(OK), EXPECTED), (packet(OK, {"error": {"code": "RESTORE_FAILED"}}), None)):
            editor, rpc = adapter(raw)
            self.addAsyncCleanup(editor.close)
            result = (await run_unity_code(self.ws, editor, alias))["result"]
            self.check_calls(rpc)
            if expected is not None:
                self.assertEqual(result, expected)
            else:
                self.assertEqual(set(result), {"success", "error", "issues"})
                self.assertIs(result["success"], False)
                self.assertIn("Inspect the editor", result["error"])
