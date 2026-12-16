"""P01: a staged file is not an export receipt. Synthetic FBX and in-memory protocol only."""

from contextlib import asynccontextmanager
from itertools import product
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from blender_bridge import BlenderBridge, BlenderBridgeError, BlenderDeadlineError, blender_dispatch
import code_mode
from model_transfer import SCENE_INFO
import outcomes
from unity_bridge import UnityBridgeError
from workspace import Workspace


ASSET = "Assets/New/Beacon.fbx"
SCENE = "Assets/Fixture.unity"
TRANSFER = f"blender.to_unity(['Beacon'], {ASSET!r}"
DATA = b"fixture"


def success(**changes):
    return {"status": "success", "result": {"bytes": len(DATA), **changes}}


class TransferReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for key in ("socket.socket.connect", "socket.getaddrinfo", "asyncio.open_connection",
                    "subprocess.Popen", "os.system"):
            guard = self.enterContext(patch(key, side_effect=AssertionError(key)))
            self.addCleanup(guard.assert_not_called)
        self.enterContext(patch.multiple(code_mode, search_backend_info=dict, csharp_parser_info=dict,
                                        unity_index_backend_info=dict))

    @asynccontextmanager
    async def fixture(self, *frames):
        with TemporaryDirectory(prefix="mcp-p01-receipt-") as tmp:
            self.root = Path(tmp).resolve()
            (self.root / "Assets").mkdir()
            (self.root / SCENE).write_bytes(b"unchanged")
            previous = self.root / "Assets/Prior.fbx"
            meta = previous.with_suffix(".fbx.meta")
            previous.write_bytes(b"prior")
            meta.write_bytes(b"prior-meta")
            self.ws = Workspace(self.root)
            self.move = Mock(wraps=self.ws.move_file)
            self.parents = Mock(wraps=self.ws._ensure_missing_parents)
            self.ws.move_file = self.move
            self.ws._ensure_missing_parents = self.parents
            self.bridge = BlenderBridge()
            self.bridge._get_lock()
            self.events = []
            self.receipts = []
            self.bridge._reader = SimpleNamespace(read=AsyncMock(side_effect=[
                f if isinstance(f, Exception) else json.dumps(f).encode("utf8") for f in frames]))
            self.writer = SimpleNamespace(write=Mock(side_effect=self.write), drain=AsyncMock(),
                                          is_closing=lambda: False, close=Mock(), wait_closed=AsyncMock())
            self.bridge._writer = self.writer
            try:
                yield
            finally:
                await self.bridge.close()
                self.assertEqual(list(self.root.glob(".mcp-fbx-*")), [])
                self.assertEqual(previous.read_bytes(), b"prior")
                self.assertEqual(meta.read_bytes(), b"prior-meta")
                self.assertEqual((self.root / SCENE).read_bytes(), b"unchanged")

    def write(self, payload):
        command = json.loads(payload)
        self.assertEqual(command["type"], "export_scene")
        self.receipts.append(blender_dispatch.get().receipt)
        self.stage(command["params"])

    def stage(self, params):
        self.events.append("export")
        if params["filepath"] == "direct.glb":
            return  # Direct legacy result fixture, no file.
        target = Path(params["filepath"])
        if (target.parent.parent != self.root or not target.parent.name.startswith(".mcp-fbx-")
                or target.parent.resolve(strict=True) != target.parent or target.name != "Beacon.fbx"):
            raise AssertionError("Unexpected staging location")
        with target.open("xb") as stream:
            stream.write(DATA)

    async def call_tool(self, name, arguments, **options):
        self.assertEqual(name, "execute_code")
        if arguments["code"] == SCENE_INFO:
            self.events.append("inspect")
            result = dict(ready=True, assets=(self.root / "Assets").as_posix(), scenePath=SCENE, sceneHandle=37)
        else:
            self.events.append("place")
            self.assertIn("ImportAsset(", arguments["code"])
            result = dict(placed=True, created=True, scene=SCENE)
        return {"structured_content": {"success": True, "data": {"result": json.dumps(result)}}}

    async def invoke(self, *, report=True, version=1, before=None, adapter=None, script=None):
        if script is None:
            script = ("result = " + TRANSFER + ", report=True)" if report else
                      "try:\n    result = " + TRANSFER + ")\nexcept Exception:\n    result = 'blocked'")
        response = await outcomes.invoke(
            code_mode.run_code, (self.ws, script),
            dict(bridge=self, error_type=UnityBridgeError, before_call=before,
                 blender_bridge=adapter or self.bridge, blender_error_type=BlenderBridgeError),
            version=version, limit=64000)
        return response if version is None else response.structuredContent

    def assert_stopped(self, payload, *, report=True, code="EXPORT_UNKNOWN", calls=1):
        self.assertEqual(self.events, ["inspect"] + ["export"] * calls)
        self.assertEqual(self.writer.write.call_count, calls)
        self.move.assert_not_called()
        self.parents.assert_not_called()
        self.assertFalse((self.root / ASSET).parent.exists())
        if report:
            result = payload["result"]
            self.assertEqual(result["phase"], "preflight")
            self.assertEqual(result["errors"], [code])
            self.assertIs(result["operation_ok"], None if code == "EXPORT_UNKNOWN" else False)
            for key in ("exported", "published", "imported", "placed", "created"):
                self.assertIsNone(result[key])
        else:
            self.assertEqual(payload["result"], "blocked")
        if "outcome" in payload and code == "EXPORT_UNKNOWN":
            outcome = payload["outcome"]
            self.assertEqual((outcome["status"], outcome["effect"]), ("unknown", "unknown"))
            self.assertEqual(payload["next"], "inspect")
            self.assertIs(payload["check_before_retry"], True)
            self.assertTrue(any(issue["code"] == code and issue["retry"] == "inspect_first"
                                for issue in outcome["issues"]))

    async def test_inner_and_outer_nonfinal_receipts_veto_all_publication_paths(self):
        frames = (
            success(pending=True), success(timed_out=True), success(code="TIMEOUT"),
            dict(success(), partial=True), dict(success(), pending=True), dict(success(), error="failed"),
            success(status="pending"), success(partial=True),
        )
        for frame, report, version in product(frames, (True, False), (None, 1)):
            with self.subTest(frame=frame, report=report, version=version):
                async with self.fixture(frame):
                    payload = await self.invoke(report=report, version=version)
                    self.assert_stopped(payload, report=report)
                    self.assertEqual("outcome" in payload, version == 1)

    async def test_refusal_conflict_and_unrecognised_metadata_are_distinct(self):
        for frame, code in (
            ({"status": "error", "code": "unsupported_command"}, "EXPORT_FAILED"),
            ({"status": "error", "message": "unsupported_command"}, "EXPORT_UNKNOWN"),
            ({"status": "success", "result": {"code": "unknown_command"}}, "EXPORT_FAILED"),
            ({"status": "success", "result": {"ok": True}}, "EXPORT_UNKNOWN"),
            (success(exported=False), "EXPORT_FAILED"), (success(success=False), "EXPORT_FAILED"),
            (success(bytes=99), "EXPORT_INCOMPLETE"),
        ):
            for version in (None, 1):
                with self.subTest(frame=frame, version=version):
                    async with self.fixture(frame):
                        self.assert_stopped(await self.invoke(version=version), code=code)

    async def test_deadline_before_and_after_dispatch_are_not_interchangeable(self):
        async def reject(editor, name, args):
            if name == "export_scene":
                self.assertIsNone(blender_dispatch.get().receipt)
                raise BlenderDeadlineError(dispatched=False)

        async with self.fixture(success()):
            payload = await self.invoke(before=reject)
            self.assert_stopped(payload, code="EXPORT_FAILED", calls=0)
            self.assertEqual(payload["outcome"]["effect"], "none")
            self.assertIs(payload["outcome"]["issues"][0]["dispatched"], False)
        async with self.fixture(BlenderDeadlineError(dispatched=True)):
            self.assert_stopped(await self.invoke())

    async def test_sandbox_abort_is_never_a_report_or_an_export(self):
        async def abort(editor, name, args):
            if name == "export_scene":
                raise code_mode.SandboxError("budget exhausted")

        async with self.fixture(success()):
            with self.assertRaisesRegex(code_mode.SandboxError, "budget exhausted"):
                await self.invoke(before=abort)
            self.writer.write.assert_not_called()
            self.parents.assert_not_called()
            self.move.assert_not_called()

    async def test_matching_receipt_without_staged_file_is_not_publication(self):
        async with self.fixture(success()):
            self.stage = Mock(side_effect=lambda params: self.events.append("export"))
            payload = await self.invoke()
            self.assert_stopped(payload)

    async def test_matching_wire_and_exact_size_place_once(self):
        for report, version in product((False, True), (None, 1)):
            async with self.fixture(success()):
                payload = await self.invoke(report=report, version=version)
                self.assertIs(payload["result"]["placed"], True)
                self.assertEqual((self.root / ASSET).read_bytes(), DATA)
                self.assertEqual(self.events.count("place"), 1)
                self.writer.write.assert_called_once()
                self.move.assert_called_once()
                if version:
                    self.assertEqual(payload["outcome"]["status"], "ok")

    async def test_old_adapter_result_fallback_still_requires_its_own_proof(self):
        for pending in (False, True):
            async with self.fixture():
                async def old(cmd, params, *, timeout):
                    self.assertEqual(cmd, "export_scene")
                    self.stage(params)
                    return {"bytes": len(DATA), "pending": pending}

                result = (await self.invoke(version=None, adapter=SimpleNamespace(send_command=old)))["result"]
                self.assertEqual(result["phase"], "preflight" if pending else "placed")
                self.assertEqual(self.events.count("export"), 1)
                self.assertEqual(self.move.call_count, int(not pending))
                self.assertEqual(self.events.count("place"), int(not pending))

    async def test_export_receipt_is_per_transfer_and_legacy_direct_call_is_unmodified(self):
        second = TRANSFER.replace("Assets/New/", "Assets/Second/")
        script = ("a = " + TRANSFER + ", report=True)\n"
                  "b = " + second + ", report=True)\n"
                  "result = [a, b, blender.export_scene('direct.glb')]")
        direct = success(pending=True)
        for first_ok in (False, True):
            pending = dict(success(), pending=True)
            frames = (success(), pending) if first_ok else (pending, success())
            async with self.fixture(*frames, direct):
                a, b, raw = (await self.invoke(script=script, version=None))["result"]
                ok, blocked = (a, b) if first_ok else (b, a)
                self.assertEqual(ok["phase"], "placed")
                self.assertEqual(blocked["errors"], ["EXPORT_UNKNOWN"])
                self.assertEqual((self.root / ok["asset_path"]).read_bytes(), DATA)
                self.assertFalse((self.root / blocked["asset_path"]).parent.exists())
                self.assertEqual(raw, direct["result"])
                self.assertEqual(self.events.count("place"), 1)
                self.move.assert_called_once()
                self.assertEqual(len(self.receipts), 3)
                first, second_receipt, last = self.receipts
                self.assertIsNot(first, second_receipt)
                self.assertIsNone(first.owner)
                self.assertIsNone(second_receipt.owner)
                self.assertIsNone(last)

    async def test_exception_also_releases_gate_before_an_unrelated_legacy_export(self):
        refusal = {"status": "error", "code": "unsupported_command"}
        direct = success()
        script = ("a = " + TRANSFER + ", report=True)\n"
                  "result = [a, blender.export_scene('direct.glb')]")
        async with self.fixture(refusal, direct):
            result, raw = (await self.invoke(script=script, version=None))["result"]
            self.assertEqual(result["errors"], ["EXPORT_FAILED"])
            self.assertEqual(raw, direct["result"])
            self.assertIsNone(self.receipts[0].owner)
            self.assertIsNone(self.receipts[1])
            self.move.assert_not_called()

    async def test_structured_refusal_preserves_legacy_exception(self):
        async with self.fixture({"status": "error", "code": "unsupported_command", "message": "fixture"}):
            with self.assertRaises(BlenderBridgeError) as caught:
                await self.invoke(version=None, script="result = " + TRANSFER + ")")
            self.assertIs(type(caught.exception), BlenderBridgeError)
            self.assertEqual(str(caught.exception), "Blender MCP command 'export_scene' failed: fixture")
            self.move.assert_not_called()
            self.writer.write.assert_called_once()
