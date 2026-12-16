"""Remote OAuth read-only in-memory policy fixtures; never connect to a live server."""

import asyncio
import base64
import hashlib
from html import unescape
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from mcp.types import LATEST_PROTOCOL_VERSION
from starlette.testclient import TestClient

from gemini_http import GeminiAuthorization, SCOPE
from oauth_state import GRANTS, REGISTRATIONS
from server import create_server
from session_policy import READ_ONLY_TOOLS, REMOTE_READ_ONLY_SCOPE
from workspace import Workspace


PUBLIC = "https://read-only-fixture.example/mcp"
CALLBACK = "https://oauth-redirect.googleusercontent.com/r/read-only-fixture"
PORT = 8765


class MemoryState:
    """Round-trip only synthetic records through the real persistence schema."""

    def __init__(self):
        self.grant_data = b"[]"
        self.registration_data = b"{}"

    def load(self):
        return GRANTS.validate_json(self.grant_data)

    def save(self, grants):
        self.grant_data = GRANTS.dump_json(grants)

    def load_registrations(self):
        return REGISTRATIONS.validate_json(self.registration_data)

    def save_registrations(self, registrations):
        self.registration_data = REGISTRATIONS.dump_json(registrations)


class RemoteReadOnlyPolicyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(GeminiAuthorization, "print_pairing_code"))
        self.enterContext(patch("server.mcp_build_id", return_value="fixture-build"))
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="pf-remote-ro-test-")))
        self.file = self.root / "sample.txt"
        self.file.write_text("fixture content\n", encoding="utf-8")

    def app(self, authorization, calls=None):
        server = create_server(Workspace(self.root), **authorization.settings(PORT))
        if calls is not None:
            @server.tool()
            def fixture_extra():
                calls.append("called")
                return "fixture"

            @server.resource("fixture://notes")
            def fixture_resource():
                return "fixture"

            @server.prompt()
            def fixture_prompt():
                return "fixture"

        return self.enterContext(TestClient(authorization.app(server), base_url=f"http://127.0.0.1:{PORT}"))

    def register(self, http, scope=None):
        data = {"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"}
        if scope is not None:
            data["scope"] = scope
        reply = http.post("/register", json=data)
        self.assertEqual(reply.status_code, 201, reply.text)
        return reply.json()["client_id"]

    def pair(self, http, authorization, client_id, *, requested_scope=None, checkbox=False):
        verifier = "r" * 43
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        params = {
            "client_id": client_id, "redirect_uri": CALLBACK, "resource": PUBLIC,
            "response_type": "code", "state": "fixture-state", "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if requested_scope is not None:
            params["scope"] = requested_scope
        request = http.get("/authorize", params=params, follow_redirects=False)
        self.assertLess(request.status_code, 400, request.text)
        ticket = parse_qs(urlsplit(request.headers["location"]).query)["request"][0]
        form = http.get("/pair", params={"request": ticket})
        self.assertEqual(form.status_code, 200)
        if requested_scope == REMOTE_READ_ONLY_SCOPE:
            self.assertNotIn('name="read_only"', form.text)
        else:
            self.assertIn('name="read_only"', form.text)
        consent = {"request": ticket, "code": authorization.pairing_code}
        if checkbox:
            consent["read_only"] = "1"
        result = http.post("/pair", data=consent)
        self.assertEqual(result.status_code, 200, result.text)
        continuation = unescape(result.text.split('<a href="', 1)[1].split('"', 1)[0])
        callback = parse_qs(urlsplit(continuation).query)
        self.assertEqual(callback["state"], ["fixture-state"])
        token = http.post("/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "redirect_uri": CALLBACK,
            "resource": PUBLIC, "code": callback["code"][0], "code_verifier": verifier,
        })
        self.assertEqual(token.status_code, 200, token.text)
        return token.json()

    def rpc(self, http, token, method, params=None):
        message = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            message["params"] = params
        return http.post("/mcp", json=message, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": LATEST_PROTOCOL_VERSION,
        })

    def result(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("result", response.json())
        return response.json()["result"]

    def tool(self, http, token, tool, **args):
        return self.result(self.rpc(http, token, "tools/call", {"name": tool, "arguments": args}))

    def data(self, reply):
        self.assertFalse(reply.get("isError"), reply)
        return reply.get("structuredContent") or json.loads(reply["content"][0]["text"])

    def assert_read_only(self, http, token):
        info = self.data(self.tool(http, token, "workspace_info", compact=True))
        self.assertTrue(info["read_only"])
        self.assertEqual(info["session_access"], "read_only")
        self.assertTrue(all(item["read_only"] for item in info["projects"]))

    def test_checkbox_restricts_only_its_authenticated_link_for_stateless_mcp(self):
        authorization = GeminiAuthorization(PUBLIC)
        calls = []
        http = self.app(authorization, calls)
        client_id = self.register(http)
        default_pair = self.pair(http, authorization, client_id)
        self.assertEqual(default_pair["scope"], SCOPE)
        ordinary = default_pair["access_token"]
        pair = self.pair(http, authorization, client_id, requested_scope=SCOPE, checkbox=True)
        self.assertEqual(pair["scope"], REMOTE_READ_ONLY_SCOPE)
        limited = pair["access_token"]
        normal_tools = self.result(self.rpc(http, ordinary, "tools/list"))["tools"]
        restricted_tools = self.result(self.rpc(http, limited, "tools/list"))["tools"]
        normal_names = {tool["name"] for tool in normal_tools}
        self.assertIn("fixture_extra", normal_names)
        self.assertEqual({tool["name"] for tool in restricted_tools}, normal_names & READ_ONLY_TOOLS)
        self.assertTrue(self.result(self.rpc(http, ordinary, "resources/list"))["resources"])
        self.assertEqual(self.result(self.rpc(http, limited, "resources/list"))["resources"], [])
        self.assertTrue(self.result(self.rpc(http, ordinary, "prompts/list"))["prompts"])
        self.assertEqual(self.result(self.rpc(http, limited, "prompts/list"))["prompts"], [])
        self.assertTrue(self.tool(http, limited, "fixture_extra")["isError"])
        self.assertEqual(calls, [])

        default = self.data(self.tool(http, ordinary, "workspace_info", compact=True))
        self.assertFalse(default["read_only"])
        self.assertNotIn("session_access", default)
        self.assert_read_only(http, limited)
        code = ("result = [read_file('sample.txt')['text'], "
                "available_apis(effective=True, compact=True)]")
        text, discovery = self.data(self.tool(http, limited, "run_code", project=self.root.name, code=code))["result"]
        self.assertEqual(text, "fixture content\n")
        self.assertEqual(discovery["effective"]["writes"], "disabled")
        self.assertEqual(discovery["session_access"], "read_only")
        self.assertNotIn("unity", discovery["api_help"])
        self.assertTrue(self.tool(http, limited, "run_code", project=self.root.name,
                                  code="result = 1", visual="game_view")["isError"])
        self.assertEqual(self.file.read_text(encoding="utf-8"), "fixture content\n")

    def test_requested_scope_survives_refresh_and_grace_until_revocation(self):
        authorization = GeminiAuthorization(PUBLIC)
        http = self.app(authorization)
        client_id = self.register(http, REMOTE_READ_ONLY_SCOPE)
        first = self.pair(http, authorization, client_id, requested_scope=REMOTE_READ_ONLY_SCOPE)
        self.assertEqual(first["scope"], REMOTE_READ_ONLY_SCOPE)
        self.assert_read_only(http, first["access_token"])

        refresh = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": first["refresh_token"]}
        refused = http.post("/token", data={**refresh, "scope": SCOPE})
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.json()["error"], "invalid_scope")
        renewed = http.post("/token", data=refresh)
        self.assertEqual(renewed.status_code, 200, renewed.text)
        second = renewed.json()
        self.assertEqual(second["scope"], REMOTE_READ_ONLY_SCOPE)
        self.assert_read_only(http, first["access_token"])
        self.assert_read_only(http, second["access_token"])
        explicit = http.post("/token", data={**refresh, "scope": REMOTE_READ_ONLY_SCOPE})
        self.assertEqual(explicit.status_code, 200, explicit.text)
        third = explicit.json()
        self.assertEqual(third["scope"], REMOTE_READ_ONLY_SCOPE)
        self.assert_read_only(http, third["access_token"])
        revoked = http.post("/revoke", data={
            "client_id": client_id, "client_secret": "", "token": first["refresh_token"],
        })
        self.assertEqual(revoked.status_code, 200)
        for pair in (first, second, third):
            self.assertEqual(self.rpc(http, pair["access_token"], "tools/list").status_code, 401)

    def test_persisted_scope_stays_restricted_on_new_provider_without_storing_sdk_view(self):
        state = MemoryState()
        with patch("gemini_http.WindowsOAuthState", return_value=state):
            previous = GeminiAuthorization(PUBLIC, Path("synthetic-only"))
            first_client = self.app(previous)
            client_id = self.register(first_client)
            pair = self.pair(first_client, previous, client_id, requested_scope=SCOPE, checkbox=True)
            restored = GeminiAuthorization(PUBLIC, Path("synthetic-only"))
        restricted = restored.grants[0]
        self.assertEqual(restricted.access.scopes, [REMOTE_READ_ONLY_SCOPE])
        self.assertEqual(restricted.refresh.scopes, [REMOTE_READ_ONLY_SCOPE])
        self.assertNotIn(SCOPE, restricted.access.scopes)
        self.assertEqual(pair["scope"], REMOTE_READ_ONLY_SCOPE)

        http = self.app(restored)
        self.assert_read_only(http, pair["access_token"])
        self.assertEqual(state.load()[0].access.scopes, [REMOTE_READ_ONLY_SCOPE])
        self.assertEqual(restricted.access.scopes, [REMOTE_READ_ONLY_SCOPE])
        with patch("gemini_http.time.time", return_value=restricted.access.expires_at + 1):
            self.assertIsNone(asyncio.run(restored.load_access_token(pair["access_token"])))
