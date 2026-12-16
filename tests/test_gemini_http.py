import asyncio
import base64
import hashlib
from html import unescape
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient
from mcp.server.auth.provider import RefreshToken
from mcp.shared.auth import OAuthClientInformationFull

from gemini_http import ACCESS_GRACE_SECONDS, GeminiAuthorization, SCOPE
from session_policy import REMOTE_READ_ONLY_SCOPE
from server import create_server
from workspace import Workspace


PUBLIC = "https://project.example/mcp"
CALLBACK = "https://oauth-redirect.googleusercontent.com/r/test-project"
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


class GeminiHttpTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(GeminiAuthorization, "print_pairing_code"))
        directory = self.enterContext(TemporaryDirectory(prefix="project-files-http-test-"))
        root = Path(directory)
        (root / "test.py").write_text("answer = 42\n", encoding="utf-8")
        self.auth = GeminiAuthorization(PUBLIC)
        server = create_server(Workspace(root), **self.auth.settings(8765))
        self.client = self.enterContext(TestClient(self.auth.app(server), base_url="http://127.0.0.1:8765"))
        self.headers = {"Accept": "application/json, text/event-stream"}

    def continuation(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertIn("Продолжить в Gemini", response.text)
        return urlsplit(unescape(response.text.split('<a href="', 1)[1].split('"', 1)[0]))

    def test_no_token_cannot_list_or_read_and_metadata_describes_the_public_url(self):
        response = self.client.post("/mcp", json=INITIALIZE, headers=self.headers)
        self.assertEqual(response.status_code, 401)
        self.assertIn("resource_metadata", response.headers["www-authenticate"])
        metadata = self.client.get("/.well-known/oauth-protected-resource").json()
        self.assertEqual(metadata["resource"], PUBLIC)
        self.assertEqual(metadata["scopes_supported"], [SCOPE, REMOTE_READ_ONLY_SCOPE])

    def test_only_google_callbacks_can_register(self):
        reply = self.client.post("/register", json={"redirect_uris": ["https://elsewhere.example/r/test"]})
        self.assertEqual(reply.status_code, 400)
        self.assertEqual(reply.json()["error"], "invalid_redirect_uri")

    def test_registration_pairing_pkce_and_http_mcp_write(self):
        dcr = self.client.post("/register", json={"redirect_uris": [CALLBACK],
                                                 "token_endpoint_auth_method": "none"})
        self.assertEqual(dcr.status_code, 201, dcr.text)
        client_id = dcr.json()["client_id"]
        verifier = "a" * 43
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        redirect = self.client.get("/authorize", params={
            "client_id": client_id, "redirect_uri": CALLBACK, "scope": SCOPE,
            "response_type": "code", "state": "unchanged", "code_challenge": challenge,
            "code_challenge_method": "S256", "resource": PUBLIC,
        }, follow_redirects=False)
        self.assertLess(redirect.status_code, 400, redirect.text)
        pair = urlsplit(redirect.headers["location"])
        ticket = parse_qs(pair.query)["request"][0]
        form = self.client.get("/pair", params={"request": ticket})
        self.assertEqual(form.status_code, 200)
        form_action = next(directive.strip() for directive in form.headers["content-security-policy"].split(";")
                           if directive.strip().startswith("form-action "))
        self.assertEqual(form_action, "form-action 'self'")
        wrong = self.client.post("/pair", data={"request": ticket, "code": "wrong"})
        self.assertEqual(wrong.status_code, 403)
        consent = self.client.post("/pair", data={"request": ticket, "code": self.auth.pairing_code},
                                   follow_redirects=False)
        callback = self.continuation(consent)
        query = parse_qs(callback.query)
        self.assertEqual(callback.netloc, urlsplit(CALLBACK).netloc)
        self.assertEqual(query["state"], ["unchanged"])
        exchange = {
            "grant_type": "authorization_code", "client_id": client_id, "redirect_uri": CALLBACK,
            "code": query["code"][0], "resource": PUBLIC,
        }
        self.assertEqual(self.client.post("/token", data={**exchange, "code_verifier": "b" * 43}).status_code, 400)
        token = self.client.post("/token", data={**exchange, "code_verifier": verifier})
        self.assertEqual(token.status_code, 200, token.text)
        self.assertEqual(self.client.post("/token", data={**exchange, "code_verifier": verifier}).status_code, 400)
        access = token.json()
        headers = {**self.headers, "Authorization": f"Bearer {access['access_token']}"}
        init = self.client.post("/mcp", headers=headers, json=INITIALIZE)
        self.assertEqual(init.status_code, 200, init.text)
        headers["MCP-Protocol-Version"] = init.json()["result"]["protocolVersion"]

        def call(name, arguments):
            reply = self.client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            self.assertEqual(reply.status_code, 200, reply.text)
            decoded = reply.json()["result"]
            self.assertFalse(decoded.get("isError", False), reply.text)
            return decoded.get("structuredContent") or json.loads(decoded["content"][0]["text"])

        file = call("read_file", {"path": "test.py"})
        edit = call("replace_text", {"path": "test.py", "sha256": file["sha256"],
                                     "old_text": "42", "new_text": "43"})
        self.assertTrue(edit["written"])
        self.assertEqual(call("read_file", {"path": "test.py"})["text"], "answer = 43\n")
        clock = [5000.0]
        with patch("gemini_http.time.monotonic", side_effect=lambda: clock[0]):
            refresh = self.client.post("/token", data={"client_id": client_id,
                                                       "grant_type": "refresh_token",
                                                       "refresh_token": access["refresh_token"]})
            self.assertEqual(refresh.status_code, 200, refresh.text)
            self.assertNotEqual(refresh.json()["access_token"], access["access_token"])
            # In-flight parallel calls with the previous access token succeed during the grace window.
            self.assertEqual(self.client.post("/mcp", headers=headers, json=INITIALIZE).status_code, 200)
            # Once the grace window expires, the rotated token is rejected.
            clock[0] += ACCESS_GRACE_SECONDS + 1.0
            self.assertEqual(self.client.post("/mcp", headers=headers, json=INITIALIZE).status_code, 401)
            new_headers = {**headers, "Authorization": f"Bearer {refresh.json()['access_token']}"}
            self.assertEqual(self.client.post("/mcp", headers=new_headers, json=INITIALIZE).status_code, 200)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_legacy_and_new_oauth_grants_survive_restart_and_revoke_independently(self):
        with TemporaryDirectory(prefix="project-files-state-") as location:
            root = Path(location)
            state = root / "state.dpapi"
            created = GeminiAuthorization(PUBLIC, state)
            client = OAuthClientInformationFull(
                client_id="example-client", redirect_uris=[CALLBACK], token_endpoint_auth_method="none",
                scope=SCOPE,
            )
            refresh = RefreshToken(
                token=secrets.token_urlsafe(32), client_id=client.client_id, scopes=[SCOPE],
                expires_at=int(time.time()) + 3600,
            )
            issued = created.issue_access(client, refresh, [SCOPE])
            # The previous server encrypted a single grant object.
            legacy = created.grants[0].model_dump_json().encode("utf-8")
            state.write_bytes(created.state.crypto.CryptProtectData(
                legacy, "Gemini Project Files OAuth", created.state.entropy, None, None, 1,
            ))
            self.assertNotIn(refresh.token.encode(), state.read_bytes())
            self.assertNotIn(issued.access_token.encode(), state.read_bytes())
            with self.assertRaises(ValueError):
                GeminiAuthorization("https://another.example/mcp", state)

            restored = GeminiAuthorization(PUBLIC, state)
            server = create_server(Workspace(root), **restored.settings(8765))
            with TestClient(restored.app(server), base_url="http://127.0.0.1:8765") as http:
                headers = {**self.headers, "Authorization": f"Bearer {issued.access_token}"}
                self.assertEqual(http.post("/mcp", headers=headers, json=INITIALIZE).status_code, 200)
                verifier = "d" * 43
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
                params = {
                    "client_id": client.client_id, "redirect_uri": CALLBACK, "scope": SCOPE,
                    "response_type": "code", "code_challenge": challenge,
                    "code_challenge_method": "S256", "resource": PUBLIC,
                }
                redirect = http.get("/authorize", params=params, follow_redirects=False)
                ticket = parse_qs(urlsplit(redirect.headers["location"]).query)["request"][0]
                retry = http.get("/authorize", params=params, follow_redirects=False)
                retry_ticket = parse_qs(urlsplit(retry.headers["location"]).query)["request"][0]
                pairing_code = restored.pairing_code
                consent = http.post("/pair", data={"request": ticket, "code": pairing_code},
                                    follow_redirects=False)
                callback = self.continuation(consent)
                self.assertNotEqual(restored.pairing_code, pairing_code)
                reused = http.post("/pair", data={"request": retry_ticket, "code": pairing_code},
                                   follow_redirects=False)
                self.assertEqual(reused.status_code, 403)
                code = parse_qs(callback.query)["code"][0]
                linked = http.post("/token", data={
                    "grant_type": "authorization_code", "client_id": client.client_id,
                    "redirect_uri": CALLBACK, "code": code, "code_verifier": verifier, "resource": PUBLIC,
                })
                self.assertEqual(linked.status_code, 200)
                new_tokens = linked.json()

            restarted = GeminiAuthorization(PUBLIC, state)
            self.assertEqual(len(restarted.grants), 2)
            server = create_server(Workspace(root), **restarted.settings(8765))
            with TestClient(restarted.app(server), base_url="http://127.0.0.1:8765") as http:
                old_refresh = http.post("/token", data={
                    "client_id": client.client_id, "grant_type": "refresh_token",
                    "refresh_token": refresh.token,
                })
                self.assertEqual(old_refresh.status_code, 200)
                self.assertEqual(old_refresh.json()["refresh_token"], refresh.token)
                new_headers = {**self.headers, "Authorization": f"Bearer {new_tokens['access_token']}"}
                self.assertEqual(http.post("/mcp", headers=new_headers, json=INITIALIZE).status_code, 200)
                revoked = http.post("/revoke", data={
                    "client_id": client.client_id, "client_secret": "", "token": new_tokens["refresh_token"],
                })
                self.assertEqual(revoked.status_code, 200)
                self.assertEqual(http.post("/mcp", headers=new_headers, json=INITIALIZE).status_code, 401)
                headers["Authorization"] = f"Bearer {old_refresh.json()['access_token']}"
                self.assertEqual(http.post("/mcp", headers=headers, json=INITIALIZE).status_code, 200)
            self.assertEqual([grant.refresh.token for grant in GeminiAuthorization(PUBLIC, state).grants],
                             [refresh.token])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_unpaired_registration_survives_restart(self):
        with TemporaryDirectory(prefix="project-files-registration-") as location:
            state = Path(location) / "state.dpapi"
            created = GeminiAuthorization(PUBLIC, state)
            client = OAuthClientInformationFull(
                client_id="unpaired-client", client_secret=secrets.token_urlsafe(32), redirect_uris=[CALLBACK],
            )
            asyncio.run(created.register_client(client))
            restarted = GeminiAuthorization(PUBLIC, state)
            self.assertFalse(restarted.grants)
            self.assertEqual(asyncio.run(restarted.get_client(client.client_id)), client)

    def test_short_ttls_use_monotonic_clock_and_reject_mismatched_tokens(self):
        clock = [1000.0]

        def fake_monotonic():
            return clock[0]

        with patch("gemini_http.time.monotonic", side_effect=fake_monotonic):
            dcr = self.client.post("/register", json={"redirect_uris": [CALLBACK],
                                                     "token_endpoint_auth_method": "none"})
            self.assertEqual(dcr.status_code, 201, dcr.text)
            client_id = dcr.json()["client_id"]
            verifier = "c" * 43
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            redirect = self.client.get("/authorize", params={
                "client_id": client_id, "redirect_uri": CALLBACK, "scope": SCOPE,
                "response_type": "code", "state": "s1", "code_challenge": challenge,
                "code_challenge_method": "S256", "resource": PUBLIC,
            }, follow_redirects=False)
            ticket = parse_qs(urlsplit(redirect.headers["location"]).query)["request"][0]

            # Advancing monotonic clock past PAIR_SECONDS expires the pending ticket
            clock[0] += 601.0
            self.assertEqual(self.client.get("/pair", params={"request": ticket}).status_code, 400)

            # Re-register and pair cleanly, then expire authorization code via monotonic clock
            dcr2 = self.client.post("/register", json={"redirect_uris": [CALLBACK],
                                                      "token_endpoint_auth_method": "none"})
            self.assertEqual(dcr2.status_code, 201, dcr2.text)
            client_id2 = dcr2.json()["client_id"]
            redirect2 = self.client.get("/authorize", params={
                "client_id": client_id2, "redirect_uri": CALLBACK, "scope": SCOPE,
                "response_type": "code", "state": "s2", "code_challenge": challenge,
                "code_challenge_method": "S256", "resource": PUBLIC,
            }, follow_redirects=False)
            ticket2 = parse_qs(urlsplit(redirect2.headers["location"]).query)["request"][0]
            consent = self.client.post("/pair", data={"request": ticket2, "code": self.auth.pairing_code},
                                       follow_redirects=False)
            code = parse_qs(self.continuation(consent).query)["code"][0]

            clock[0] += 91.0
            expired = self.client.post("/token", data={
                "grant_type": "authorization_code", "client_id": client_id2,
                "redirect_uri": CALLBACK, "code": code, "code_verifier": verifier,
                "resource": PUBLIC,
            })
            self.assertEqual(expired.status_code, 400)

    def test_refresh_grace_period_concurrent_refresh_and_revoke_clears_grace(self):
        client = OAuthClientInformationFull(
            client_id="parallel-client",
            redirect_uris=[CALLBACK],
            token_endpoint_auth_method="none",
            scope=SCOPE,
        )
        refresh = RefreshToken(
            token=secrets.token_urlsafe(32),
            client_id=client.client_id,
            scopes=[SCOPE],
            expires_at=int(time.time()) + 3600,
        )
        first = self.auth.issue_access(client, refresh, [SCOPE])

        async def _run_concurrent_refreshes():
            t1, t2 = await asyncio.gather(
                self.auth.exchange_refresh_token(client, refresh, [SCOPE]),
                self.auth.exchange_refresh_token(client, refresh, [SCOPE]),
            )
            self.assertNotEqual(t1.access_token, t2.access_token)
            # Original token, first concurrent refresh token, and latest token are all valid in grace window.
            self.assertIsNotNone(await self.auth.load_access_token(first.access_token))
            self.assertIsNotNone(await self.auth.load_access_token(t1.access_token))
            self.assertIsNotNone(await self.auth.load_access_token(t2.access_token))
            # Revoking the grant immediately invalidates active AND grace-period access tokens.
            await self.auth.revoke_token(refresh)
            self.assertIsNone(await self.auth.load_access_token(first.access_token))
            self.assertIsNone(await self.auth.load_access_token(t1.access_token))
            self.assertIsNone(await self.auth.load_access_token(t2.access_token))

        asyncio.run(_run_concurrent_refreshes())
