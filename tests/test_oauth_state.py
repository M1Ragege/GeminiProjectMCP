import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from mcp.server.auth.provider import AccessToken, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull

from oauth_state import ClientRegistration, Grant, WindowsOAuthState


def _sample_grant(client_id: str = "oauth-client-1") -> Grant:
    client = OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=["https://client.example/callback"],
        token_endpoint_auth_method="none",
    )
    now = int(time.time())
    return Grant(
        client=client,
        access=AccessToken(
            token=f"access-{client_id}",
            client_id=client_id,
            scopes=["mcp:tools"],
            expires_at=now + 3600,
        ),
        refresh=RefreshToken(
            token=f"refresh-{client_id}",
            client_id=client_id,
            scopes=["mcp:tools"],
            expires_at=now + 86400,
        ),
    )


class OAuthStateUnitTests(unittest.TestCase):
    def test_non_windows_platform_raises_clear_error(self):
        with TemporaryDirectory(prefix="oauth-non-nt-") as tmp:
            target = Path(tmp) / "oauth.dpapi"
            with patch.object(os, "name", "posix"):
                with self.assertRaises(ValueError) as ctx:
                    WindowsOAuthState(target, "https://example.test/mcp")
            self.assertIn("Windows DPAPI", str(ctx.exception))

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_missing_state_files_return_empty_defaults(self):
        with TemporaryDirectory(prefix="oauth-empty-") as tmp:
            state = WindowsOAuthState(Path(tmp) / "state.dpapi", "https://proj.example/mcp")
            self.assertEqual(state.load(), [])
            self.assertEqual(state.load_registrations(), {})

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_grants_and_registrations_round_trip_and_atomic_save(self):
        with TemporaryDirectory(prefix="oauth-rt-") as tmp:
            base = Path(tmp)
            state_path = base / "nested" / "oauth.dpapi"
            state = WindowsOAuthState(state_path, "https://proj.example/mcp")

            g1 = _sample_grant("client-a")
            g2 = _sample_grant("client-b")
            state.save([g1, g2])
            loaded_grants = state.load()
            self.assertEqual([g.client.client_id for g in loaded_grants], ["client-a", "client-b"])
            self.assertEqual(loaded_grants[0].access.token, "access-client-a")
            self.assertEqual(loaded_grants[1].refresh.token, "refresh-client-b")

            regs = {
                "client-a": ClientRegistration(client=g1.client, registered_at=1700000000.5),
            }
            state.save_registrations(regs)
            loaded_regs = state.load_registrations()
            self.assertEqual(set(loaded_regs.keys()), {"client-a"})
            self.assertEqual(loaded_regs["client-a"].registered_at, 1700000000.5)

            # Atomic save leaves only the two target files (no lingering temp staging files)
            names = sorted(p.name for p in state_path.parent.iterdir())
            self.assertEqual(names, ["oauth.dpapi", "oauth.dpapi.registrations"])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_legacy_single_grant_payload_loads_as_list(self):
        with TemporaryDirectory(prefix="oauth-legacy-") as tmp:
            state_path = Path(tmp) / "legacy.dpapi"
            state = WindowsOAuthState(state_path, "https://proj.example/mcp")
            legacy_grant = _sample_grant("legacy-client")
            raw_json = legacy_grant.model_dump_json().encode("utf-8")
            encrypted = state.crypto.CryptProtectData(
                raw_json, "Gemini Project Files OAuth", state.entropy, None, None, 1
            )
            state_path.write_bytes(encrypted)

            loaded = state.load()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].client.client_id, "legacy-client")

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
    def test_wrong_resource_url_or_corrupted_file_raises_clear_error(self):
        with TemporaryDirectory(prefix="oauth-bad-") as tmp:
            state_path = Path(tmp) / "oauth.dpapi"
            writer = WindowsOAuthState(state_path, "https://one.example/mcp")
            writer.save([_sample_grant("client-1")])

            wrong_url_reader = WindowsOAuthState(state_path, "https://two.example/mcp")
            with self.assertRaises(ValueError) as ctx1:
                wrong_url_reader.load()
            self.assertIn("OAuth-состояние", str(ctx1.exception))

            state_path.write_bytes(b"corrupted-not-dpapi")
            with self.assertRaises(ValueError) as ctx2:
                writer.load()
            self.assertIn("OAuth-состояние", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
