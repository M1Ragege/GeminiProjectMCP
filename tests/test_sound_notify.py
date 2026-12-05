import asyncio
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

import code_mode
from server import client_configuration, create_server
from sound_notify import (
    CompletionNotifier,
    DEFAULT_SOUND_STYLE,
    VALID_SOUNDS,
    build_wav_bytes,
    normalize_kind,
    normalize_sound_style,
)
from workspace import Workspace


class SoundNotifyUnitTests(unittest.TestCase):
    def test_normalizers_enforce_valid_ranges_and_defaults(self):
        self.assertEqual(normalize_sound_style("CHIME"), "chime")
        self.assertEqual(normalize_sound_style("Bell"), "bell")
        self.assertEqual(normalize_sound_style("system"), "system")
        self.assertEqual(normalize_sound_style("unknown"), DEFAULT_SOUND_STYLE)
        self.assertEqual(normalize_sound_style(None), DEFAULT_SOUND_STYLE)

        self.assertEqual(normalize_kind("ok"), "ok")
        self.assertEqual(normalize_kind("WARN"), "warn")
        self.assertEqual(normalize_kind("warning"), "warn")
        self.assertEqual(normalize_kind("err"), "error")
        self.assertEqual(normalize_kind("FAILED"), "error")
        self.assertEqual(normalize_kind("anything_else"), "ok")

    def test_build_wav_bytes_synthesizes_valid_pcm_wav_and_caches(self):
        for style in ("chime", "bell"):
            for kind in ("ok", "warn", "error"):
                raw = build_wav_bytes(kind, style)
                self.assertTrue(raw.startswith(b"RIFF"))
                with wave.open(io.BytesIO(raw), "rb") as wf:
                    self.assertEqual(wf.getnchannels(), 1)
                    self.assertEqual(wf.getsampwidth(), 2)
                    self.assertGreater(wf.getnframes(), 1000)
        # Cached identity check
        self.assertIs(build_wav_bytes("ok", "chime"), build_wav_bytes("ok", "chime"))

    def test_notify_now_plays_immediately(self):
        played: list[tuple[str, str]] = []

        def fake_play(kind: str, style: str) -> None:
            played.append((kind, style))

        notifier = CompletionNotifier(enabled=True, style="chime", play_fn=fake_play)
        info = notifier.notify_now("ok", "all done")

        self.assertTrue(info["notified"])
        self.assertEqual(info["message"], "all done")
        self.assertEqual(played, [("ok", "chime")])

    def test_disabled_notifier_is_silent_noop(self):
        played: list[tuple[str, str]] = []
        notifier = CompletionNotifier(
            enabled=False,
            style="chime",
            play_fn=lambda k, s: played.append((k, s)),
        )
        res = notifier.notify_now("ok", "quiet")
        self.assertFalse(res["notified"])
        self.assertFalse(res["enabled"])
        self.assertEqual(played, [])

    def test_direct_mcp_tool_plays_only_when_ai_reports_completion(self):
        played = []
        notifier = CompletionNotifier(play_fn=lambda kind, style: played.append((kind, style)))

        async def verify(workspace):
            server = create_server(workspace, code_mode_only=True, read_only=True, notifier=notifier,
                                   notify_idle_seconds=60)
            tools = {tool.name: tool for tool in await server.list_tools()}
            self.assertIn("notify_done", tools)
            self.assertIn("notify_done()", tools["run_code"].description)
            self.assertEqual(tools["notify_done"].inputSchema["required"], ["message"])
            await server.call_tool("workspace_info", {})
            self.assertEqual(played, [])
            await server.call_tool("notify_done", {"kind": "warn", "message": "Две из трёх проверок прошли"})

            disabled = create_server(workspace, code_mode_only=True)
            self.assertNotIn("notify_done", {tool.name for tool in await disabled.list_tools()})

        with TemporaryDirectory(prefix="sound-direct-") as tmp, patch("sound_notify.threading.Timer") as timer:
            asyncio.run(verify(Workspace(Path(tmp))))
            timer.assert_not_called()
        self.assertEqual(played, [("warn", DEFAULT_SOUND_STYLE)])

    def test_notify_done_inside_sandbox_and_client_configuration(self):
        with TemporaryDirectory(prefix="sound-sandbox-") as tmp:
            root = Path(tmp)
            ws = Workspace(root)
            played: list[tuple[str, str]] = []
            notifier = CompletionNotifier(
                enabled=True,
                style="chime",
                play_fn=lambda k, s: played.append((k, s)),
            )

            sink: dict = {}
            reply = code_mode.run_query(
                ws,
                'apis = available_apis()\nres = notify_done("ok", "Build green")\nresult = {"has_api": apis["notify_done"], "res": res}',
                telemetry_sink=sink,
                notify_callback=notifier.notify_now,
            )
            self.assertTrue(reply["result"]["has_api"])
            self.assertTrue(reply["result"]["res"]["notified"])
            self.assertEqual(reply["result"]["res"]["message"], "Build green")
            self.assertEqual(played, [("ok", "chime")])
            self.assertIn("notify_done", sink["ops"])
            self.assertEqual(sink["targets"]["notify"], ["Build green"])

            # Without callback, notify_done is a safe no-op
            off_reply = code_mode.run_query(ws, 'result = {"apis": available_apis()["notify_done"], "res": notify_done()}')
            self.assertFalse(off_reply["result"]["apis"])
            self.assertFalse(off_reply["result"]["res"]["notified"])

            # Invalid kind raises catchable ValueError
            bad_caught = code_mode.run_query(
                ws,
                'ok = False\ntry:\n    notify_done("boom")\nexcept ValueError:\n    ok = True\nresult = ok',
                notify_callback=notifier.notify_now,
            )["result"]
            self.assertTrue(bad_caught)

            # client_configuration includes notify CLI flags when enabled
            cfg = client_configuration(
                ws,
                "claude-code",
                notify_sound=True,
                notify_idle_seconds=25,
                notify_sound_style="bell",
            )
            cli_args = cfg["mcpServers"]["project-files"]["args"]
            self.assertIn("--notify-sound", cli_args)
            self.assertNotIn("--notify-idle", cli_args)
            self.assertIn("--notify-style", cli_args)
            self.assertIn("bell", cli_args)

            # create_server exposes notify_sound in instructions when notifier enabled
            srv = create_server(ws, code_mode_only=True, notifier=notifier)
            self.assertIn("notify_done()", srv.instructions)


if __name__ == "__main__":
    unittest.main()
