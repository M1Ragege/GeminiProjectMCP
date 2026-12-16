"""T02 P0/P1: actual relay framing and Gemini ASGI app, fake HTTP/channel/editors.

No listeners, launcher process, saved OAuth state or editor connections. This
is a compatibility fixture, not evidence of a live-client or editor smoke.
"""
import asyncio
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from mcp.server.auth.provider import AccessToken
from starlette.testclient import TestClient

import codex_relay
from activity_log import read_entries
from gemini_http import GeminiAuthorization, SCOPE
from relay_protocol import BUDGET_HEADER, budget_for
from unity_bridge import UnityBridgeError
from workspace import Workspace

if __package__:
    from .test_mcp_contract import GOLDEN, PROFILES, in_memory
else:
    from test_mcp_contract import GOLDEN, PROFILES, in_memory


PUBLIC = "https://project.example/mcp"
PUBLIC_ID = "fixture-public"
LOCAL_ID = "fixture-local"
PORT = 8765
CHANNEL = (8766, PORT, LOCAL_ID)


def request(n, method, **params):
    return {"jsonrpc": "2.0", "id": n, "method": method, "params": params}


def run(n, code, **options):
    return request(n, "tools/call", name="run_code", arguments={"code": code, **options})


class LegacyEditors:
    """No native batch, Scene View, custom scene index or add-on capabilities."""
    url = "http://127.0.0.1:9999/mcp"
    address = "127.0.0.1:9876"

    def __init__(self):
        self.dispatched = []

    async def supports_tool(self, name):
        return False

    async def close(self):
        pass

    async def call_tool(self, name, arguments=None, **kwargs):
        action = (arguments or {}).get("action")
        self.dispatched.append((name, action))
        if name == "execute_custom_tool" and arguments.get("tool_name") == "project_files_scene":
            return {"tool": name, "content": [], "structured_content": {
                "success": False, "message": "Scene index unavailable"}}
        if (name, action) == ("manage_camera", "screenshot") and arguments.get("capture_source") == "scene_view":
            raise UnityBridgeError("Scene View unavailable")
        if (name, action) == ("manage_editor", "pause"):
            raise UnityBridgeError("Lost response", code="UNITY_OUTCOME_UNKNOWN",
                                   dispatched=True, retry="inspect_first")
        if (name, action) not in {("manage_scene", "get_active"), ("read_console", "get")}:
            raise AssertionError(name)
        data = {"name": "Fixture"} if name == "manage_scene" else []
        return {"tool": name, "content": [], "structured_content": {"success": True, "data": data}}

    async def send_command(self, cmd, params, **kwargs):
        self.dispatched.append((cmd, None))
        if cmd != "get_addon_info":
            raise AssertionError(cmd)
        return {"version": "legacy"}


class TransportContracts(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(TemporaryDirectory(prefix="transport-test-")))
        self.root = temp / "Fixture"
        self.root.mkdir()
        self.log = temp / "activity.jsonl"
        self.editors = LegacyEditors()
        self.golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["profiles"]["launcher"]
        auth = GeminiAuthorization(PUBLIC)  # No state path.
        auth.local_secret = LOCAL_ID
        for identity, scopes in [(PUBLIC_ID, [SCOPE]), ("fixture-wrong-scope", ["other"])]:
            access = AccessToken(token=identity, client_id="fixture", resource=PUBLIC, scopes=scopes,
                                 expires_at=int(time.time()) + 600)
            auth.grants.append(SimpleNamespace(access=access))
        app = in_memory(Workspace(self.root), editor=self.editors, activity_log_path=self.log,
                        **PROFILES["launcher"], **auth.settings(PORT))
        self.http = self.enterContext(TestClient(auth.app(app), base_url=f"http://127.0.0.1:{PORT}"))
        # Let asyncio initialize its Windows wakeup pipe before the socket guard.
        self.runner = self.enterContext(asyncio.Runner())
        self.ports = []
        self.versions = []
        for target in ("socket.socket.connect", "subprocess.Popen"):
            guard = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(guard.assert_not_called)

    def public(self, message, identity=PUBLIC_ID):
        return self.http.post("/mcp", json=message, headers={
            "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {identity}"})

    def local_post(self, req):
        self.assertEqual((req.method, req.url.host, req.url.path), ("POST", "127.0.0.1", "/mcp"))
        self.assertEqual(req.headers["host"], f"localhost:{PORT}")
        self.assertEqual(req.headers["authorization"], f"Bearer {LOCAL_ID}")
        self.ports.append(req.url.port)
        self.versions.append(req.headers.get("MCP-Protocol-Version"))
        limit = budget_for(json.loads(req.content))
        self.assertTrue(0 < int(req.headers[BUDGET_HEADER]) <= limit * 1000)
        self.assertTrue(0 < req.extensions["timeout"]["read"] <= limit)
        # Simulate only the listener boundary; auth, MCP dispatch, log selection
        # and the registered tools below it all use the production implementation.
        token = codex_relay.local_request.set(True)
        try:
            response = self.http.post("/mcp", content=req.content, headers=req.headers)
            # Avoid passing the synchronous ASGI test client's stream to AsyncClient.
            return httpx.Response(response.status_code, content=response.content, headers=response.headers)
        finally:
            codex_relay.local_request.reset(token)

    def relay(self, frames, channels=None, *, prefix=b""):
        stdin = BytesIO(prefix + b"".join(json.dumps(f).encode("utf-8") + b"\n" for f in frames))
        stdout = StringIO()
        fake_http = httpx.AsyncClient(transport=httpx.MockTransport(self.local_post), trust_env=False)
        with (
            patch.object(codex_relay, "channel", return_value=object()),
            patch.object(codex_relay, "load_channel", return_value=CHANNEL, side_effect=channels),
            patch.object(codex_relay, "os", SimpleNamespace(environ={"LOCALAPPDATA": str(self.root)})),
            patch.object(codex_relay, "sys", SimpleNamespace(stdin=SimpleNamespace(buffer=stdin))),
            patch.object(codex_relay.httpx, "AsyncClient", return_value=fake_http),
            patch.object(codex_relay.asyncio, "run", self.runner.run),
            redirect_stdout(stdout),
        ):
            codex_relay.main()
        self.assertTrue(fake_http.is_closed)
        replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [f["id"] for f in frames if "id" in f])
        self.assertNotIn(LOCAL_ID, stdout.getvalue())
        return replies

    def test_gemini_wrong_scope_or_wrong_route_cannot_read(self):
        for identity, expected in (("fixture-wrong-scope", 403), (LOCAL_ID, 401), ("invalid", 401)):
            with self.subTest(identity=identity):
                response = self.public(request(1, "tools/call", name="workspace_info", arguments={}), identity)
                self.assertEqual(response.status_code, expected)
                self.assertNotIn("Fixture", response.text)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.log.with_name("activity-codex.jsonl").exists())

    def test_handshake_catalog_legacy_opt_in_and_log_isolation(self):
        for client in ("Gemini", "Codex", "Dot"):
            with self.subTest(client=client):
                code = ("apis = available_apis()\n"
                        "result = [apis['unity'], apis['blender'], apis['notify_done'], "
                        "{'outcome': {'status': 'unknown'}}]")
                frames = [
                    request(0, "initialize", protocolVersion="2025-11-25", capabilities={},
                            clientInfo={"name": client, "version": "1"}),
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    request("catalog", "tools/list"),
                    request(2, "tools/call", name="workspace_info", arguments={}),
                    run(3, code), run(4, code, outcome_version=1),
                    run(5, "create_file('denied.txt', 'no')", outcome_version=2),
                ]
                if client == "Gemini":
                    responses = [self.public(frame) for frame in frames]
                    self.assertFalse(responses[1].content)
                    replies = [r.json() for r in responses if r.content]
                else:
                    replies = self.relay(frames)
                self.assertEqual([r["id"] for r in replies], [0, "catalog", 2, 3, 4, 5])
                init, catalog, info, legacy, current, denied = [r["result"] for r in replies]
                self.assertEqual(init["protocolVersion"], "2025-11-25")
                self.assertEqual([t["name"] for t in catalog["tools"]], self.golden["tools"])
                tool = next(t for t in catalog["tools"] if t["name"] == "run_code")
                self.assertFalse(tool["annotations"]["readOnlyHint"])
                self.assertIn("outcome_version", tool["inputSchema"]["properties"])
                workspace = json.loads(info["content"][0]["text"])
                self.assertEqual([p["name"] for p in workspace["projects"]], self.golden["workspace_info"]["projects"])
                old = json.loads(legacy["content"][0]["text"])
                self.assertEqual(sorted(old), self.golden["run_code"]["keys"])
                self.assertEqual(old["result"], [True, True, True, {"outcome": {"status": "unknown"}}])
                self.assertFalse(current.get("isError"))
                new = json.loads(current["content"][0]["text"])
                self.assertEqual(new, current["structuredContent"])
                self.assertEqual(new.pop("outcome")["status"], "ok")
                self.assertEqual(new, old)
                self.assertTrue(denied["isError"])
                self.assertFalse((self.root / "denied.txt").exists())
                self.assertEqual(self.editors.dispatched, [])
                self.assertEqual(len(read_entries(self.log, tool="workspace_info")["entries"]), 1)
                local = self.log.with_name("activity-codex.jsonl")
                expected = {"Gemini": 0, "Codex": 1, "Dot": 2}[client]
                self.assertEqual(len(read_entries(local, tool="workspace_info")["entries"]), expected)

    def test_ambiguous_dispatch_is_a_tool_failure_and_never_retried(self):
        for local in (False, True):
            with self.subTest(local=local):
                self.editors.dispatched.clear()
                frame = run(9, "unity.call_tool('manage_editor', {'action': 'pause'})", outcome_version=1)
                reply = self.relay([frame])[0] if local else self.public(frame).json()
                self.assertNotIn("error", reply)
                result = reply["result"]
                self.assertTrue(result["isError"])
                value = result["structuredContent"]
                self.assertEqual(value, json.loads(result["content"][0]["text"]))
                outcome = value["outcome"]
                self.assertEqual((outcome["status"], outcome["effect"], value["next"]),
                                 ("unknown", "unknown", "inspect"))
                self.assertEqual(outcome["issues"][0]["code"], "UNITY_OUTCOME_UNKNOWN")
                self.assertEqual(self.editors.dispatched, [("manage_editor", "pause")])

    def test_legacy_bridges_do_not_require_native_batch_or_manifest(self):
        frame = run(10, "rows = unity.batch([('manage_scene', {'action':'get_active'}), "
                        "('read_console', {'action':'get'})])\n"
                        "result = [rows, blender.addon_info()]")
        reply = self.relay([frame])[0]["result"]
        self.assertFalse(reply.get("isError"))
        rows, addon = json.loads(reply["content"][0]["text"])["result"]
        self.assertEqual([(item["index"], item["ok"]) for item in rows], [(0, True), (1, True)])
        self.assertEqual(addon, {"version": "legacy"})
        self.assertEqual(self.editors.dispatched, [("manage_scene", "get_active"),
                                                   ("read_console", "get"), ("get_addon_info", None)])

    def test_missing_index_and_scene_view_never_substitute_code_or_another_view(self):
        (self.root / "Assets").mkdir()
        frames = [
            run(11, "unity.find('Lamp')"),
            request(12, "tools/call", name="unity_screenshot", arguments={"capture_source": "scene_view"}),
        ]
        for local in (False, True):
            with self.subTest(local=local):
                self.editors.dispatched.clear()
                replies = self.relay(frames) if local else [self.public(f).json() for f in frames]
                for item, reason in zip(replies, ("Scene index unavailable", "Scene View unavailable"), strict=True):
                    result = item["result"]
                    self.assertTrue(result["isError"])
                    self.assertEqual([block["type"] for block in result["content"]], ["text"])
                    self.assertIn(reason, result["content"][0]["text"])
                self.assertEqual(self.editors.dispatched, [
                    ("execute_custom_tool", None), ("manage_camera", "screenshot")])

    def test_asgi_negotiation_resets_per_client_and_recovers_from_malformed_line(self):
        for client, version in (("Codex", "2025-06-18"), ("Dot", "2025-11-25")):
            with self.subTest(client=client):
                frames = [
                    request(0, "initialize", protocolVersion=version, capabilities={},
                            clientInfo={"name": client, "version": "1"}),
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    request("list", "tools/list"),
                ]
                start = len(self.versions)
                init, catalog = self.relay(frames, prefix=b"{broken\n")
                self.assertEqual(init["result"]["protocolVersion"], version)
                self.assertEqual(self.versions[start:], [None, version, version])
                self.assertEqual([t["name"] for t in catalog["result"]["tools"]], self.golden["tools"])

    def test_lost_success_body_does_not_replay_a_confirmed_fixture_edit(self):
        post = self.local_post

        def lose_first_body(req):
            reply = post(req)
            if json.loads(req.content).get("id") == "edit":
                self.assertEqual(reply.status_code, 200)
                self.assertFalse(reply.json()["result"].get("isError"))
                return httpx.Response(200, content=b"")
            return reply

        with patch.object(self, "local_post", side_effect=lose_first_body):
            lost, read = self.relay([
                run("edit", "create_file('fixture.txt', 'only once')", outcome_version=1),
                run("inspect", "result = read_text('fixture.txt')"),
            ])
        data = lost["error"]["data"]
        self.assertEqual((data["code"], data["outcome"], data["retry"]),
                         ("relay.empty_response", "unknown", "inspect_first"))
        self.assertIs(data["dispatched"], True)
        self.assertEqual(self.ports, [CHANNEL[0], CHANNEL[0]])
        self.assertEqual(json.loads(read["result"]["content"][0]["text"])["result"], "only once")
        entries = read_entries(self.log.with_name("activity-codex.jsonl"), tool="run_code")["entries"]
        self.assertEqual(len(entries), 2)

    def test_relay_rereads_channel_after_offline_request(self):
        calls = [request(i, "tools/call", name="workspace_info", arguments={}) for i in range(3)]
        replies = self.relay(calls, [CHANNEL, FileNotFoundError("offline"), (8767, PORT, LOCAL_ID)])
        self.assertEqual(self.ports, [8766, 8767])
        self.assertIn("result", replies[0])
        self.assertIn("error", replies[1])
        self.assertIn("result", replies[2])
        self.assertEqual(len(read_entries(self.log.with_name("activity-codex.jsonl"))["entries"]), 2)


@unittest.skipUnless(os.name == "nt", "Windows launcher requires pywin32")
class LauncherContracts(unittest.TestCase):
    def test_status_and_legacy_log_namespaces_use_temporary_profile_only(self):
        import manager_service as service

        root = Path(self.enterContext(TemporaryDirectory(prefix="launcher-test-")))
        manager = service.Manager(profile=root)
        settings = service.Settings((str(root),), PUBLIC)
        listeners = [None, service.Listener(20, 19, "before", settings), None,
                     service.Listener(30, 29, "after", settings)]
        for path, name in ((manager.activity_log_path, "gemini"), (manager.codex_activity_log_path, "relay")):
            path.write_text(json.dumps({"id": 7, "tool": name, "status": "ok"}) + "\n", encoding="utf-8")
        with (
            patch.object(manager, "listener", side_effect=listeners),
            patch.object(manager, "healthy", return_value=True),
            patch.object(manager, "funnel_ready", return_value=False),
            patch.object(manager, "_codex_connections", side_effect=[0, 1]) as connections,
            patch.object(service, "WindowsOAuthState") as state,
            patch.object(service, "wmi", side_effect=AssertionError("real listener lookup")),
            patch("subprocess.Popen", side_effect=AssertionError("unexpected process")),
        ):
            state.return_value.load.return_value = []
            statuses = [manager.status(settings) for _ in listeners]
            self.assertEqual([s.ready for s in statuses], [False, True, False, True])
            self.assertEqual([s.codex_connections for s in statuses], [0, 0, 0, 1])
            self.assertEqual([c.args[0].pid for c in connections.call_args_list], [20, 30])
            logs = manager.read_activity_logs()
        self.assertEqual([e["tool"] for e in logs["entries"]], ["gemini"])
        self.assertEqual([e["tool"] for e in logs["codex"]["entries"]], ["relay"])
        self.assertEqual(set(root.iterdir()), {manager.activity_log_path, manager.codex_activity_log_path})
