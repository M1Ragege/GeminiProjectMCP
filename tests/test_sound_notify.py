import io
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
import wave

import code_mode
from server import client_configuration, create_server
from sound_notify import (
    CompletionNotifier,
    DEFAULT_IDLE_SECONDS,
    DEFAULT_SOUND_STYLE,
    MAX_IDLE_SECONDS,
    MIN_IDLE_SECONDS,
    VALID_SOUNDS,
    build_wav_bytes,
    normalize_idle_seconds,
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

        self.assertEqual(normalize_idle_seconds(15), 15)
        self.assertEqual(normalize_idle_seconds(1), MIN_IDLE_SECONDS)
        self.assertEqual(normalize_idle_seconds(999), MAX_IDLE_SECONDS)
        self.assertEqual(normalize_idle_seconds("25"), 25)
        self.assertEqual(normalize_idle_seconds(True), DEFAULT_IDLE_SECONDS)
        self.assertEqual(normalize_idle_seconds("bad"), DEFAULT_IDLE_SECONDS)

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

    def test_idle_timer_fires_once_after_burst_and_resets_on_new_call(self):
        played: list[tuple[str, str]] = []
        evt = threading.Event()

        def fake_play(kind: str, style: str) -> None:
            played.append((kind, style))
            evt.set()

        notifier = CompletionNotifier(enabled=True, idle_seconds=0.12, style="bell", play_fn=fake_play)
        self.addCleanup(notifier.close)

        # Call 1 ends, then Call 2 arrives before idle_seconds expires -> must NOT fire between calls
        notifier.begin_call()
        notifier.end_call(had_error=False)
        time.sleep(0.05)
        self.assertEqual(played, [])

        notifier.begin_call()
        time.sleep(0.10)
        # Still in-flight -> must NOT fire while a call is running
        self.assertEqual(played, [])
        notifier.end_call(had_error=False)

        self.assertTrue(evt.wait(timeout=0.5))
        self.assertEqual(played, [("ok", "bell")])

    def test_idle_timer_uses_error_kind_if_burst_had_error(self):
        played: list[tuple[str, str]] = []
        evt = threading.Event()

        def fake_play(kind: str, style: str) -> None:
            played.append((kind, style))
            evt.set()

        notifier = CompletionNotifier(enabled=True, idle_seconds=0.08, style="chime", play_fn=fake_play)
        self.addCleanup(notifier.close)

        notifier.begin_call()
        notifier.end_call(had_error=True)
        self.assertTrue(evt.wait(timeout=0.5))
        self.assertEqual(played, [("error", "chime")])

    def test_notify_now_plays_immediately_and_suppresses_idle_duplicate(self):
        played: list[tuple[str, str]] = []

        def fake_play(kind: str, style: str) -> None:
            played.append((kind, style))

        notifier = CompletionNotifier(enabled=True, idle_seconds=0.08, style="chime", play_fn=fake_play)
        self.addCleanup(notifier.close)

        notifier.begin_call()
        info = notifier.notify_now("ok", "all done")
        notifier.end_call(had_error=False)

        self.assertTrue(info["notified"])
        self.assertEqual(info["message"], "all done")
        self.assertEqual(played, [("ok", "chime")])

        # Wait past idle_seconds -> no duplicate sound for the same burst
        time.sleep(0.18)
        self.assertEqual(played, [("ok", "chime")])

        # New burst later re-arms the idle timer cleanly
        evt2 = threading.Event()

        def fake_play_2(kind: str, style: str) -> None:
            played.append((kind, style))
            evt2.set()

        notifier._play_fn = fake_play_2
        notifier.begin_call()
        notifier.end_call(had_error=False)
        self.assertTrue(evt2.wait(timeout=0.5))
        self.assertEqual(len(played), 2)

    def test_disabled_notifier_is_silent_noop(self):
        played: list[tuple[str, str]] = []
        notifier = CompletionNotifier(
            enabled=False,
            idle_seconds=0.05,
            style="chime",
            play_fn=lambda k, s: played.append((k, s)),
        )
        self.addCleanup(notifier.close)
        notifier.begin_call()
        res = notifier.notify_now("ok", "quiet")
        notifier.end_call(had_error=False)
        time.sleep(0.12)
        self.assertFalse(res["notified"])
        self.assertFalse(res["enabled"])
        self.assertEqual(played, [])

    def test_notify_done_inside_sandbox_and_client_configuration(self):
        with TemporaryDirectory(prefix="sound-sandbox-") as tmp:
            root = Path(tmp)
            ws = Workspace(root)
            played: list[tuple[str, str]] = []
            notifier = CompletionNotifier(
                enabled=True,
                idle_seconds=0.1,
                style="chime",
                play_fn=lambda k, s: played.append((k, s)),
            )
            self.addCleanup(notifier.close)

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
            self.assertIn("--notify-idle", cli_args)
            self.assertIn("25", cli_args)
            self.assertIn("--notify-style", cli_args)
            self.assertIn("bell", cli_args)

            # create_server exposes notify_sound in instructions when notifier enabled
            srv = create_server(ws, code_mode_only=True, notifier=notifier)
            self.assertIn("notify_done()", srv.instructions)


if __name__ == "__main__":
    unittest.main()
