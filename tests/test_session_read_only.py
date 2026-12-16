"""Defensive coverage of the dedicated local read-only capability, no live network."""

import asyncio
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from mcp.server.auth.provider import AccessToken
from mcp.types import LATEST_PROTOCOL_VERSION

import codex_relay
from code_mode import SandboxError, run_code
from gemini_http import GeminiAuthorization, SCOPE
from relay_protocol import Deadline
from server import create_server
from session_policy import READ_ONLY_TOOLS, local_read_only_bearer, verify_local_read_only_bearer
from workspace import Workspace


_SECRET = "fixture-local-key-only-not-a-production-credential"
_NONCE = "a" * 32
_PORT = 18080
_LOCAL_PORT = 18081


def _check_local_capability_authentication_and_ordinary_oauth():
    async def exercise():
        auth = GeminiAuthorization("https://fixture.example/mcp")
        auth.local_secret = _SECRET
        scoped = local_read_only_bearer(_SECRET, _NONCE)
        assert scoped != _SECRET
        assert verify_local_read_only_bearer("fixture-new-key", scoped) is None
        assert await auth.load_access_token(scoped) is None
        ordinary_oauth = AccessToken(token="fixture-oauth", client_id="fixture-app", scopes=[SCOPE],
                                     resource=auth.resource_url, expires_at=int(time()) + 600)
        auth.grants = [SimpleNamespace(access=ordinary_oauth)]
        assert await auth.load_access_token(ordinary_oauth.token) is ordinary_oauth
        marker = codex_relay.local_request.set(True)
        try:
            verified = await auth.load_access_token(scoped)
            assert verified.client_id == verify_local_read_only_bearer(_SECRET, scoped)
            assert verified.resource == auth.resource_url
            assert (await auth.load_access_token(_SECRET)).client_id == "codex-local"
            assert await auth.load_access_token(local_read_only_bearer("fixture-new-key", _NONCE)) is None
            auth.local_secret = "fixture-new-key"
            assert await auth.load_access_token(scoped) is None
        finally:
            codex_relay.local_request.reset(marker)

    asyncio.run(exercise())


def _check_rejected_relay_request_never_falls_back_to_writable_bearer(stack):
    stack.enter_context(patch.object(codex_relay, "_current_channel", lambda: (_LOCAL_PORT, _PORT, _SECRET)))
    observations = []

    def capture(request):
        bearer = request.headers["Authorization"].removeprefix("Bearer ")
        observations.append(bool(verify_local_read_only_bearer(_SECRET, bearer)))
        return httpx.Response(401)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as client:
            for ident in (1, 2):
                reply = await codex_relay.forward_one(
                    {"jsonrpc": "2.0", "id": ident, "method": "tools/list"},
                    client=client, protocol_version=None,
                    deadline=Deadline(monotonic() + 2), read_only_nonce=_NONCE)
                assert "error" in reply

    asyncio.run(exercise())
    assert observations == [True, True]


def _check_sandbox_never_builds_editor_or_job_bindings_in_restricted_mode(tmp_path, stack):
    import code_mode

    def unexpected(*args, **kwargs):
        raise AssertionError("a disabled backend was called")

    stack.enter_context(patch.object(code_mode, "_build_unity_bindings", unexpected))
    stack.enter_context(patch.object(code_mode, "_build_blender_bindings", unexpected))
    (tmp_path / "sample.txt").write_text("fixture\n", encoding="utf-8")
    options = dict(bridge=object(), blender_bridge=object(), diagnostics=object(), job_callback=unexpected,
                   notify_callback=unexpected, before_call=unexpected, frame_review=object(),
                   activity_log_path=tmp_path / "unused.jsonl", session_read_only=True)

    async def exercise():
        ws = Workspace(tmp_path)
        result = await run_code(ws, '''
result = {
    "content": read_windows("sample.txt", [(1, 1, 1)])["windows"][0]["text"],
    "reports": available_apis(effective=True),
    "help": api_help("files")
}
''', **options)
        payload = result["result"]
        assert payload["content"].rstrip() == "fixture"
        assert payload["reports"]["session_access"] == "read_only"
        assert payload["reports"]["effective"]["writes"] == "disabled"
        assert "read_file(" in payload["help"]
        assert "replace_text" not in payload["help"]
        for name in ("unity", "blender", "diag", "start_job", "run_tests",
                     "notify_done", "activity_logs", "unity_asset_report"):
            with unittest.TestCase().assertRaises(SandboxError):
                await run_code(ws, "result = " + name, **options)
        with unittest.TestCase().assertRaises(SandboxError):
            await run_code(ws, f"result = get_project({tmp_path.name!r}).create_file", **options)

    asyncio.run(exercise())


def _tool_payload(response):
    reply = response.json()["result"]
    assert not reply.get("isError"), reply
    if "structuredContent" in reply:
        return reply["structuredContent"]
    return json.loads(reply["content"][0]["text"])


def _check_authenticated_sdk_dispatch_enforces_session_and_global_policy(tmp_path, stack, global_read_only):
    import server as server_module

    stack.enter_context(patch.object(server_module, "mcp_build_id", lambda: "fixture-build"))
    path = tmp_path / "sample.txt"
    path.write_text("fixture\n", encoding="utf-8")
    calls = []

    async def exercise():
        auth = GeminiAuthorization("https://fixture.example/mcp")
        auth.local_secret = _SECRET
        oauth = AccessToken(token="fixture-remote-session", client_id="fixture-remote-app", scopes=[SCOPE],
                            resource=auth.resource_url, expires_at=int(time()) + 600)
        auth.grants = [SimpleNamespace(access=oauth)]
        mcp = create_server(Workspace(tmp_path), read_only=global_read_only,
                            code_mode_only=global_read_only, **auth.settings(_PORT))

        @mcp.tool()
        def future_tool():
            """A benign fixture for an unreviewed tool."""
            calls.append("called")
            return "fixture"

        trusted_app = auth.app(mcp)
        dispatch = codex_relay._listener_dispatch(trusted_app, _LOCAL_PORT)

        def headers(bearer):
            return {
                "Host": f"localhost:{_PORT}", "Authorization": "Bearer " + bearer,
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": LATEST_PROTOCOL_VERSION,
            }

        scoped = local_read_only_bearer(_SECRET, _NONCE)

        async def rpc(client, bearer, method, params=None):
            msg = {"jsonrpc": "2.0", "id": 1, "method": method}
            if params is not None:
                msg["params"] = params
            return await client.post("/mcp", json=msg, headers=headers(bearer))

        async def tool(client, bearer, name, **args):
            return await rpc(client, bearer, "tools/call", {"name": name, "arguments": args})

        async with trusted_app.app.router.lifespan_context(trusted_app.app):
            async with (
                httpx.AsyncClient(transport=httpx.ASGITransport(app=dispatch, client=("127.0.0.1", 1)),
                                  base_url=f"http://127.0.0.1:{_LOCAL_PORT}") as local,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=dispatch, client=("127.0.0.1", 2)),
                                  base_url=f"http://127.0.0.1:{_PORT}") as public,
            ):
                init = await rpc(local, scoped, "initialize", {
                    "protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {},
                    "clientInfo": {"name": "readonly-test", "version": "1"},
                })
                assert init.status_code == 200
                assert "result" in init.json()

                normal = (await rpc(local, _SECRET, "tools/list")).json()["result"]["tools"]
                restricted = (await rpc(local, scoped, "tools/list")).json()["result"]["tools"]
                names = {item["name"] for item in normal}
                assert "future_tool" in names
                assert {item["name"] for item in restricted} == names & READ_ONLY_TOOLS

                for compact in (False, True):
                    info = _tool_payload(await tool(local, scoped, "workspace_info", compact=compact))
                    assert info["read_only"] is True and info["session_access"] == "read_only"
                    assert all(item["read_only"] for item in info["projects"])
                    assert "diagnostic_mode" not in info
                info = _tool_payload(await tool(local, _SECRET, "workspace_info", compact=True))
                assert info["read_only"] is global_read_only and "session_access" not in info
                remote = _tool_payload(await tool(public, oauth.token, "workspace_info", compact=True))
                assert remote["read_only"] is global_read_only and "session_access" not in remote
                assert (await rpc(public, scoped, "tools/list")).status_code == 401

                denied = await tool(local, scoped, "future_tool")
                assert denied.json()["result"]["isError"] is True
                assert not calls
                denied_visual = await tool(local, scoped, "run_code", code="result = 1", visual="game_view")
                assert denied_visual.json()["result"]["isError"] is True

                script = f'''
result = {{
    "text": read_file("sample.txt")["text"],
    "project_read_only": get_project({tmp_path.name!r}).read_only,
    "capabilities": available_apis(effective=True),
}}
'''
                code = _tool_payload(await tool(local, scoped, "run_code", code=script))["result"]
                assert code["text"].rstrip() == "fixture" and code["project_read_only"]
                assert code["capabilities"]["effective"]["writes"] == "disabled"
                norm = _tool_payload(await tool(local, _SECRET, "run_code",
                    code="result = available_apis(effective=True)"))["result"]
                assert norm["effective"]["writes"] == ("disabled" if global_read_only else "write")

                if not global_read_only:
                    query = _tool_payload(await tool(local, scoped, "query_project", code=script))["result"]
                    assert query["text"].rstrip() == "fixture" and query["project_read_only"]
                    request = dict(path=path.name, sha256=sha256(path.read_bytes()).hexdigest(),
                                   edits=[{"old_text": "fixture", "new_text": "preview"}], dry_run=True)
                    denied = await tool(local, scoped, "batch_replace", **request)
                    assert denied.json()["result"]["isError"] is True
                    assert _tool_payload(await tool(local, _SECRET, "batch_replace", **request))["written"] is False

    asyncio.run(exercise())
    assert path.read_text(encoding="utf-8") == "fixture\n"


class SessionReadOnlyTests(unittest.TestCase):
    def test_local_capability_authentication_and_ordinary_oauth(self):
        _check_local_capability_authentication_and_ordinary_oauth()

    def test_rejected_relay_request_never_falls_back_to_writable_bearer(self):
        with ExitStack() as stack:
            _check_rejected_relay_request_never_falls_back_to_writable_bearer(stack)

    def test_sandbox_never_builds_editor_or_job_bindings_in_restricted_mode(self):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            _check_sandbox_never_builds_editor_or_job_bindings_in_restricted_mode(Path(tmp), stack)

    def test_authenticated_sdk_dispatch_enforces_session_policy(self):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            _check_authenticated_sdk_dispatch_enforces_session_and_global_policy(Path(tmp), stack, False)

    def test_authenticated_sdk_dispatch_preserves_global_read_only(self):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            _check_authenticated_sdk_dispatch_enforces_session_and_global_policy(Path(tmp), stack, True)
