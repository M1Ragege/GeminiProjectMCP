import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

if os.name == "nt":
    from manager_service import (
        CODEX_RELAY,
        DEFAULT_UNITY_MCP_URL,
        HISTORY_LIMIT,
        Listener,
        Manager,
        ManagerError,
        PRESETS_LIMIT,
        Preset,
        SERVER,
        Settings,
        SettingsDiff,
        diff_settings,
        normalize_paths,
        normalize_presets,
        path_key,
    )


@unittest.skipUnless(os.name == "nt", "Windows process manager required")
class ManagerProcessReapTests(unittest.TestCase):
    def test_reap_process_kills_after_wait_timeout(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="server", timeout=3), 0]

        Manager._reap_process(proc, terminate=True)

        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()
        self.assertEqual(proc.wait.call_count, 2)

    def test_reap_process_does_not_kill_when_wait_succeeds(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.return_value = 0

        Manager._reap_process(proc, terminate=True)

        proc.terminate.assert_called_once_with()
        proc.kill.assert_not_called()
        proc.wait.assert_called_once_with(timeout=3)

    def test_reap_process_without_terminate_only_kills_on_timeout(self):
        proc = MagicMock()
        proc.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="server", timeout=3),
            subprocess.TimeoutExpired(cmd="server", timeout=3),
        ]

        Manager._reap_process(proc, terminate=False)

        proc.terminate.assert_not_called()
        proc.kill.assert_called_once_with()
        self.assertEqual(proc.wait.call_count, 2)


@unittest.skipUnless(os.name == "nt", "Windows process manager required")
class ManagerUnitySettingsTests(unittest.TestCase):
    def test_load_is_backwards_compatible_without_unity_url(self):
        with TemporaryDirectory(prefix="manager-settings-") as directory:
            manager = Manager(profile=directory)
            manager.settings_path.write_text(
                json.dumps({"roots": [directory], "url": "https://pc.example/mcp", "read_only": False}),
                encoding="utf-8",
            )
            loaded = manager.load()
            self.assertEqual(loaded, Settings((directory,), "https://pc.example/mcp", False, "", False, False))

            for bad_field in ({"code_mode": "yes"}, {"diagnostic_mode": 1}):
                manager.settings_path.write_text(
                    json.dumps({
                        "roots": [directory],
                        "url": "https://pc.example/mcp",
                        "read_only": False,
                        **bad_field,
                    }),
                    encoding="utf-8",
                )
                with self.assertRaises(ManagerError):
                    manager.load()

    def test_validated_normalizes_bare_unity_url_and_rejects_non_loopback_http(self):
        with TemporaryDirectory(prefix="manager-settings-") as directory:
            manager = Manager(profile=directory)
            bare = "http://" + "127.0.0.1" + ":8080"
            checked = manager.validated(Settings((directory,), "https://pc.example/mcp", False, bare))
            self.assertEqual(checked.unity_url, DEFAULT_UNITY_MCP_URL)

            remote_http = "http://" + "192.168.1.50" + ":8080/mcp"
            with self.assertRaises(ManagerError):
                manager.validated(Settings((directory,), "https://pc.example/mcp", False, remote_http))

    def test_listener_settings_parses_unity_mcp_url_argument(self):
        with TemporaryDirectory(prefix="manager-settings-") as directory:
            manager = Manager(profile=directory)
            cmd = (
                f'"C:\\Python\\python.exe" -X utf8 -B "{SERVER}" --port 8765 '
                f'--public-url "https://pc.example/mcp" --root "{directory}" '
                f'--code-mode --diagnostic-mode --unity-mcp-url "{DEFAULT_UNITY_MCP_URL}"'
            )
            parsed, auth_file = manager._listener_settings(cmd)
            self.assertIsNone(auth_file)
            self.assertEqual(
                parsed,
                Settings((directory,), "https://pc.example/mcp", False, DEFAULT_UNITY_MCP_URL, True, True),
            )


@unittest.skipUnless(os.name == "nt", "Windows process manager required")
class ManagerHistoryTests(unittest.TestCase):
    def test_normalize_paths_deduplicates_case_insensitively_and_applies_limit(self):
        raw = [
            "  C:\\Projects\\Alpha\\  ",
            "",
            "   ",
            None,
            123,
            "c:\\projects\\alpha",
            "C:\\Projects\\Beta",
            "C:\\Projects\\Gamma",
        ]
        self.assertEqual(
            normalize_paths(raw),
            ("C:\\Projects\\Alpha", "C:\\Projects\\Beta", "C:\\Projects\\Gamma"),
        )
        self.assertEqual(
            normalize_paths(raw, limit=2),
            ("C:\\Projects\\Alpha", "C:\\Projects\\Beta"),
        )
        self.assertEqual(path_key("C:\\Projects\\Alpha\\"), path_key("c:/projects/alpha"))

    def test_load_history_handles_missing_corrupt_and_legacy_list_format(self):
        with TemporaryDirectory(prefix="manager-history-") as directory:
            manager = Manager(profile=directory)
            self.assertEqual(manager.load_history(), ())

            manager.history_path.write_text("{broken json", encoding="utf-8")
            self.assertEqual(manager.load_history(), ())

            manager.history_path.write_text(json.dumps({"paths": "not-a-list"}), encoding="utf-8")
            self.assertEqual(manager.load_history(), ())

            legacy = ["C:\\Work\\One\\", "c:\\work\\one", "C:\\Work\\Two"]
            manager.history_path.write_text(json.dumps(legacy), encoding="utf-8")
            self.assertEqual(manager.load_history(), ("C:\\Work\\One", "C:\\Work\\Two"))

    def test_record_and_remove_history_preserve_mru_order_and_enforce_limit(self):
        with TemporaryDirectory(prefix="manager-history-") as directory:
            manager = Manager(profile=directory)
            first = manager.record_history(("C:\\Work\\Alpha", "C:\\Work\\Beta"))
            self.assertEqual(first, ("C:\\Work\\Alpha", "C:\\Work\\Beta"))
            saved_payload = json.loads(manager.history_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_payload, {"paths": ["C:\\Work\\Alpha", "C:\\Work\\Beta"]})

            # Re-recording an existing path with different case moves it to the front without duplicating
            updated = manager.record_history(("C:\\Work\\Gamma", "c:\\work\\beta\\"))
            self.assertEqual(updated, ("C:\\Work\\Gamma", "c:\\work\\beta", "C:\\Work\\Alpha"))
            self.assertEqual(manager.load_history(), updated)

            # Removing supports single string and iterable, matching case-insensitively
            after_single = manager.remove_history("C:\\WORK\\BETA")
            self.assertEqual(after_single, ("C:\\Work\\Gamma", "C:\\Work\\Alpha"))
            after_multi = manager.remove_history(("c:\\work\\alpha\\", "C:\\Work\\Missing"))
            self.assertEqual(after_multi, ("C:\\Work\\Gamma",))

            # HISTORY_LIMIT caps stored entries
            many = tuple(f"C:\\Work\\Proj{i}" for i in range(HISTORY_LIMIT + 10))
            capped = manager.save_history(many)
            self.assertEqual(len(capped), HISTORY_LIMIT)
            self.assertEqual(capped[0], "C:\\Work\\Proj0")
            self.assertEqual(capped[-1], f"C:\\Work\\Proj{HISTORY_LIMIT - 1}")
            self.assertEqual(manager.load_history(), capped)


@unittest.skipUnless(os.name == "nt", "Windows process manager required")
class ManagerMultiRootTests(unittest.TestCase):
    def test_save_load_and_validated_handle_multiple_roots(self):
        with TemporaryDirectory(prefix="manager-multi-") as base:
            profile = Path(base) / "profile"
            first = Path(base) / "Project One"
            second = Path(base) / "Project Two"
            file_path = Path(base) / "not-a-dir.txt"
            first.mkdir()
            second.mkdir()
            file_path.write_text("hi", encoding="utf-8")

            manager = Manager(profile=profile)
            settings = Settings(
                (str(first) + "\\", str(second), str(first).lower()),
                "https://pc.example/mcp",
                True,
                "",
            )
            checked = manager.validated(settings)
            self.assertEqual(checked.roots, (str(first.resolve()), str(second.resolve())))
            self.assertTrue(checked.read_only)

            manager.save(checked)
            self.assertEqual(manager.load(), checked)

            with self.assertRaises(ManagerError):
                manager.validated(Settings((), "https://pc.example/mcp"))
            with self.assertRaises(ManagerError):
                manager.validated(Settings((str(first), str(Path(base) / "missing")), "https://pc.example/mcp"))
            with self.assertRaises(ManagerError):
                manager.validated(Settings((str(first), str(file_path)), "https://pc.example/mcp"))

    def test_listener_settings_parses_multiple_roots_with_spaces(self):
        with TemporaryDirectory(prefix="manager-multi-") as base:
            first = Path(base) / "First Folder"
            second = Path(base) / "Second Folder"
            first.mkdir()
            second.mkdir()

            manager = Manager(profile=base)
            cmd = (
                f'"C:\\Python\\python.exe" -X utf8 -B "{SERVER}" --port 8765 '
                f'--public-url "https://pc.example/mcp" '
                f'--root "{first}" --root "{second}" --read-only '
                f'--unity-mcp-url "{DEFAULT_UNITY_MCP_URL}"'
            )
            parsed, auth_file = manager._listener_settings(cmd)
            self.assertIsNone(auth_file)
            self.assertEqual(
                parsed,
                Settings(
                    (str(first), str(second)),
                    "https://pc.example/mcp",
                    True,
                    DEFAULT_UNITY_MCP_URL,
                ),
            )

    def test_start_passes_all_roots_as_repeated_root_flags(self):
        with TemporaryDirectory(prefix="manager-multi-") as base:
            profile = Path(base) / "profile"
            first = Path(base) / "Alpha"
            second = Path(base) / "Beta"
            first.mkdir()
            second.mkdir()

            manager = Manager(profile=profile)
            target = Settings(
                (str(first.resolve()), str(second.resolve())),
                "https://pc.example/mcp",
                False,
                "",
                True,
                True,
            )
            fake_proc = MagicMock()
            fake_proc.pid = 4242
            fake_proc.poll.return_value = None
            expected_listener = Listener(4242, 1000, "20261201", target, manager.auth_file(target.url))

            with (
                patch.object(manager, "listener", side_effect=[None, expected_listener]),
                patch.object(manager, "healthy", return_value=True),
                patch("manager_service.subprocess.Popen", return_value=fake_proc) as popen,
            ):
                actual = manager.start(target)

            self.assertEqual(actual, expected_listener)
            args = popen.call_args.args[0]
            root_pairs = [
                (args[i], args[i + 1]) for i in range(len(args) - 1) if args[i] == "--root"
            ]
            self.assertEqual(root_pairs, [("--root", str(first.resolve())), ("--root", str(second.resolve()))])
            self.assertIn("--code-mode", args)
            self.assertIn("--diagnostic-mode", args)

    def test_apply_saves_multi_root_settings_records_history_and_rolls_back_on_error(self):
        with TemporaryDirectory(prefix="manager-multi-") as base:
            profile = Path(base) / "profile"
            first = Path(base) / "Alpha"
            second = Path(base) / "Beta"
            third = Path(base) / "Gamma"
            for folder in (first, second, third):
                folder.mkdir()

            manager = Manager(profile=profile)
            initial = Settings((str(first.resolve()), str(second.resolve())), "https://pc.example/mcp")

            with patch.object(manager, "start") as mock_start:
                applied = manager.apply(initial, None)

            mock_start.assert_called_once_with(initial)
            self.assertEqual(applied, initial)
            self.assertEqual(manager.load(), initial)
            self.assertEqual(manager.load_history(), initial.roots)

            previous = Listener(100, 1, "20261201", initial, manager.auth_file(initial.url))
            updated = Settings((str(second.resolve()), str(third.resolve())), "https://pc.example/mcp")

            # Failure during start rolls back to previous multi-root settings without overwriting saved state
            with (
                patch.object(manager, "stop") as mock_stop,
                patch.object(manager, "start", side_effect=[ManagerError("boom"), previous]) as mock_start,
            ):
                with self.assertRaises(ManagerError) as ctx:
                    manager.apply(updated, previous)

            self.assertIn("прежними папками", str(ctx.exception))
            mock_stop.assert_called_once_with(previous)
            self.assertEqual(mock_start.call_args_list[0].args, (updated,))
            self.assertEqual(mock_start.call_args_list[1].args, (initial,))
            self.assertEqual(manager.load(), initial)
            self.assertEqual(manager.load_history(), initial.roots)


@unittest.skipUnless(os.name == "nt", "Windows process manager required")
class ManagerPresetsTests(unittest.TestCase):
    def test_normalize_presets_filters_invalid_and_deduplicates_names(self):
        raw = [
            {"name": "  Game   Stack  ", "roots": ["C:\\Dev\\Unity\\", "c:\\dev\\unity", "S:\\Tools"]},
            {"name": "game stack", "roots": ["C:\\Dev\\Duplicate"]},
            {"name": "   ", "roots": ["C:\\Dev\\EmptyName"]},
            {"name": "EmptyRoots", "roots": ["", "   "]},
            {"name": "BadRoots", "roots": "not-a-list"},
            "junk",
            Preset("MCP Only", ("C:\\Projects\\ProjectFilesMCP",)),
        ]
        cleaned = normalize_presets(raw)
        self.assertEqual(
            cleaned,
            (
                Preset("Game Stack", ("C:\\Dev\\Unity", "S:\\Tools")),
                Preset("MCP Only", ("C:\\Projects\\ProjectFilesMCP",)),
            ),
        )

    def test_load_upsert_delete_presets_and_enforce_limit(self):
        with TemporaryDirectory(prefix="manager-presets-") as directory:
            manager = Manager(profile=directory)
            self.assertEqual(manager.load_presets(), ())

            manager.presets_path.write_text("{broken json", encoding="utf-8")
            self.assertEqual(manager.load_presets(), ())

            manager.presets_path.write_text(json.dumps({"presets": "invalid"}), encoding="utf-8")
            self.assertEqual(manager.load_presets(), ())

            # Legacy list payload is supported
            legacy = [{"name": "Legacy", "roots": ["C:\\Work\\One\\"]}]
            manager.presets_path.write_text(json.dumps(legacy), encoding="utf-8")
            self.assertEqual(manager.load_presets(), (Preset("Legacy", ("C:\\Work\\One",)),))

            # Validation errors on empty name or empty roots
            with self.assertRaises(ManagerError):
                manager.upsert_preset("   ", ("C:\\Work\\One",))
            with self.assertRaises(ManagerError):
                manager.upsert_preset("Valid", ())

            # Upsert adds to front and updates case-insensitively
            added = manager.upsert_preset("Dota + MCP", ("C:\\Work\\Dota", "C:\\Work\\MCP"))
            self.assertEqual(added[0], Preset("Dota + MCP", ("C:\\Work\\Dota", "C:\\Work\\MCP")))
            self.assertEqual(added[1], Preset("Legacy", ("C:\\Work\\One",)))

            updated = manager.upsert_preset("legacy", ("C:\\Work\\One", "C:\\Work\\Two"))
            self.assertEqual(
                updated,
                (
                    Preset("legacy", ("C:\\Work\\One", "C:\\Work\\Two")),
                    Preset("Dota + MCP", ("C:\\Work\\Dota", "C:\\Work\\MCP")),
                ),
            )
            self.assertEqual(manager.load_presets(), updated)

            # Delete matches case-insensitively
            after_delete = manager.delete_preset("DOTA + MCP")
            self.assertEqual(after_delete, (Preset("legacy", ("C:\\Work\\One", "C:\\Work\\Two")),))
            self.assertEqual(manager.load_presets(), after_delete)

            # Limit enforcement
            many = [Preset(f"Preset {i}", (f"C:\\Work\\P{i}",)) for i in range(PRESETS_LIMIT + 5)]
            capped = manager.save_presets(many)
            self.assertEqual(len(capped), PRESETS_LIMIT)
            self.assertEqual(capped[0].name, "Preset 0")
            self.assertEqual(capped[-1].name, f"Preset {PRESETS_LIMIT - 1}")


@unittest.skipUnless(os.name == "nt", "Windows process manager required")
class ManagerDiffAndUiPrefsTests(unittest.TestCase):
    def test_diff_settings_tracks_roots_flags_and_order(self):
        base = Settings(("C:\\Work\\Alpha", "C:\\Work\\Beta"), "https://pc.example/mcp", False, "")

        self.assertEqual(diff_settings(None, base), SettingsDiff())
        self.assertFalse(diff_settings(base, base).has_changes)

        # Case/slash differences on Windows paths are not treated as changes
        same_case = Settings(("c:/work/alpha/", "C:\\Work\\Beta"), "https://pc.example/mcp", False, "  ")
        self.assertFalse(diff_settings(base, same_case).has_changes)

        # Reorder only counts as 1 change
        reordered = Settings(("C:\\Work\\Beta", "C:\\Work\\Alpha"), "https://pc.example/mcp", False, "")
        reordered_diff = diff_settings(base, reordered)
        self.assertTrue(reordered_diff.reordered_roots)
        self.assertEqual(reordered_diff.count, 1)

        # Added + removed + read_only + unity + url + code_mode + diagnostic_mode
        changed = Settings(
            ("C:\\Work\\Beta", "C:\\Work\\Gamma", "C:\\Work\\Delta"),
            "https://other.example/mcp",
            True,
            DEFAULT_UNITY_MCP_URL,
            True,
            True,
        )
        diff = diff_settings(base, changed)
        self.assertEqual(diff.added_roots, ("C:\\Work\\Gamma", "C:\\Work\\Delta"))
        self.assertEqual(diff.removed_roots, ("C:\\Work\\Alpha",))
        self.assertFalse(diff.reordered_roots)
        self.assertTrue(diff.read_only_changed)
        self.assertTrue(diff.code_mode_changed)
        self.assertTrue(diff.diagnostic_mode_changed)
        self.assertTrue(diff.unity_changed)
        self.assertTrue(diff.url_changed)
        self.assertEqual(diff.count, 8)

    def test_ui_prefs_save_load_and_fallback(self):
        with TemporaryDirectory(prefix="manager-ui-") as directory:
            manager = Manager(profile=directory)
            self.assertEqual(manager.load_ui_prefs(), {"theme": "light"})

            saved = manager.save_ui_prefs("dark")
            self.assertEqual(saved, {"theme": "dark"})
            self.assertEqual(manager.load_ui_prefs(), {"theme": "dark"})

            # Invalid theme falls back to light
            self.assertEqual(manager.save_ui_prefs("neon"), {"theme": "light"})
            self.assertEqual(manager.load_ui_prefs(), {"theme": "light"})

            # Corrupt JSON falls back cleanly
            manager.ui_path.write_text("not json", encoding="utf-8")
            self.assertEqual(manager.load_ui_prefs(), {"theme": "light"})

            manager.ui_path.write_text(json.dumps({"theme": "unknown"}), encoding="utf-8")
            self.assertEqual(manager.load_ui_prefs(), {"theme": "light"})

    def test_start_passes_activity_log_and_listener_settings_parses_it(self):
        with TemporaryDirectory(prefix="manager-log-") as base:
            profile = Path(base) / "profile"
            proj = Path(base) / "Proj"
            proj.mkdir()
            manager = Manager(profile=profile, port=8765)
            target = Settings((str(proj.resolve()),), "https://pc.example/mcp", False, "", True, False)

            fake_proc = MagicMock()
            fake_proc.pid = 5150
            fake_proc.poll.return_value = None
            expected_listener = Listener(5150, 1000, "20261201", target, manager.auth_file(target.url))

            with (
                patch.object(manager, "listener", side_effect=[None, expected_listener]),
                patch.object(manager, "healthy", return_value=True),
                patch("manager_service.subprocess.Popen", return_value=fake_proc) as popen,
            ):
                manager.start(target)

            args = popen.call_args.args[0]
            self.assertIn("--activity-log", args)
            idx = args.index("--activity-log")
            self.assertEqual(args[idx + 1], str(manager.activity_log_path))

            cmd_line = " ".join(f'"{a}"' if " " in str(a) else str(a) for a in args)
            with patch("manager_service.win32api.CommandLineToArgv", return_value=[str(a) for a in args]):
                parsed_settings, _ = manager._listener_settings(cmd_line)
            self.assertEqual(parsed_settings, target)

    def test_notify_sound_settings_save_load_diff_and_start_flags(self):
        with TemporaryDirectory(prefix="manager-notify-") as base:
            profile = Path(base) / "profile"
            proj = Path(base) / "Proj"
            proj.mkdir()
            manager = Manager(profile=profile, port=8765)
            target = Settings(
                (str(proj.resolve()),),
                "https://pc.example/mcp",
                False,
                "",
                True,
                False,
                True,
                "bell",
            )
            manager.save(target)
            saved = json.loads(manager.settings_path.read_text(encoding="utf-8"))
            saved["notify_idle_seconds"] = 25
            manager.settings_path.write_text(json.dumps(saved), encoding="utf-8")
            self.assertEqual(manager.load(), target)

            off_settings = Settings((str(proj.resolve()),), "https://pc.example/mcp", False, "", True, False)
            diff = diff_settings(off_settings, target)
            self.assertTrue(diff.notify_changed)
            self.assertEqual(diff.count, 1)

            # Changing style while notifications are off keeps settings clean.
            still_off = Settings((str(proj.resolve()),), "https://pc.example/mcp", False, "", True, False, False, "system")
            self.assertFalse(diff_settings(off_settings, still_off).notify_changed)

            fake_proc = MagicMock()
            fake_proc.pid = 6160
            fake_proc.poll.return_value = None
            expected_listener = Listener(6160, 1000, "20261205", target, manager.auth_file(target.url))
            with (
                patch.object(manager, "listener", side_effect=[None, expected_listener]),
                patch.object(manager, "healthy", return_value=True),
                patch("manager_service.subprocess.Popen", return_value=fake_proc) as popen,
            ):
                manager.start(target)

            args = popen.call_args.args[0]
            self.assertIn("--notify-sound", args)
            self.assertNotIn("--notify-idle", args)
            self.assertEqual(args[args.index("--notify-style") + 1], "bell")

            cmd_line = " ".join(f'"{a}"' if " " in str(a) else str(a) for a in args)
            legacy_args = [*map(str, args), "--notify-idle", "25"]
            with patch("manager_service.win32api.CommandLineToArgv", return_value=legacy_args):
                parsed_settings, _ = manager._listener_settings(cmd_line)
            self.assertEqual(parsed_settings, target)

    def test_status_counts_only_unexpired_oauth_links(self):
        with TemporaryDirectory(prefix="manager-accounts-") as profile:
            manager = Manager(profile=profile)
            settings = Settings((), "https://pc.example/mcp")
            grants = [SimpleNamespace(refresh=SimpleNamespace(expires_at=t)) for t in (99, 100, 101, 150)]
            with (
                patch.object(manager, "listener", return_value=None),
                patch.object(manager, "funnel_ready", return_value=True),
                patch("manager_service.time.time", return_value=100),
                patch("manager_service.WindowsOAuthState") as state,
            ):
                state.return_value.load.return_value = grants
                status = manager.status(settings)
            self.assertEqual(status.linked_accounts, 2)
            self.assertTrue(status.paired)
            self.assertEqual(status.codex_connections, 0)

    def test_codex_counts_live_adapters_once_and_only_for_this_server(self):
        manager = Manager()
        listener = Listener(300, 299, "20261215", Settings((), "https://pc.example/mcp"))
        command = subprocess.list2cmdline(["python.exe", "-X", "utf8", "-B", str(CODEX_RELAY)])
        rows = [
            (100, command),
            (101, command),  # Python spawned by the venv redirector
            (100, command),  # second independent adapter in the same Codex client
            (200, subprocess.list2cmdline(["python.exe", "-B", str(CODEX_RELAY)])),
            (200, subprocess.list2cmdline(["python.exe", "-B", str(CODEX_RELAY.parent / "other" / CODEX_RELAY.name)])),
            (200, subprocess.list2cmdline(["python.exe", "-c", "print(1)", str(CODEX_RELAY)])),
            (200, None),
        ]
        with (
            patch("manager_service.load_channel", return_value=(43210, manager.port, "local-test-key")),
            patch("manager_service.wmi", side_effect=[[("127.0.0.1",)], [(100,), (200,)], rows]) as probe,
        ):
            self.assertEqual(manager._codex_connections(listener), 3)
        query = probe.call_args_list[0].args[1]
        self.assertIn("LocalPort = 43210", query)
        self.assertIn("OwningProcess = 300", query)

    def test_codex_missing_stale_and_unreadable_channel(self):
        manager = Manager()
        listener = Listener(300, 299, "20261215", Settings((), "https://pc.example/mcp"))
        with patch("manager_service.load_channel") as load, patch("manager_service.wmi") as probe:
            for endpoint in (None, (43210, manager.port + 1, "key")):
                load.return_value = endpoint
                self.assertEqual(manager._codex_connections(listener), 0)
            probe.assert_not_called()
            load.return_value = (43210, manager.port, "key")
            probe.return_value = []
            self.assertEqual(manager._codex_connections(listener), 0)
            probe.side_effect = OSError("WMI unavailable")
            self.assertIsNone(manager._codex_connections(listener))
            load.side_effect = ValueError("bad channel")
            self.assertIsNone(manager._codex_connections(listener))

    def test_listener_settings_accepts_unity_mcp_api_key_and_stop_handles_pywintypes_error(self):
        import pywintypes
        from activity_log import ActivityLogger, read_inflight
        from manager_service import Listener, ManagerError, SERVER

        with TemporaryDirectory(prefix="manager-stop-key-") as profile:
            manager = Manager(profile=profile)
            target = Settings(
                (str(Path(profile).resolve()),),
                "https://pc.example/mcp",
                unity_url="http://127.0.0.1:8080/mcp",
            )
            argv = [
                "python.exe",
                "-B",
                str(SERVER),
                "--port",
                str(manager.port),
                "--public-url",
                target.url,
                "--root",
                target.roots[0],
                "--unity-mcp-url",
                target.unity_url,
                "--unity-mcp-api-key",
                "secret-api-key",
            ]
            with patch("manager_service.win32api.CommandLineToArgv", return_value=argv):
                parsed_settings, _ = manager._listener_settings("python.exe ...")
            self.assertEqual(parsed_settings, target)

            # If OpenProcess raises pywintypes.error and process is already gone, stop() exits cleanly & clears inflight
            logger = ActivityLogger(manager.activity_log_path)
            logger.server_pid = 43210
            logger.begin_inflight(tool="run_code", args={"code": "x=1"})
            self.assertEqual(len(read_inflight(manager.activity_log_path)), 1)

            listener = Listener(43210, 1, "20261201", target, None)
            with (
                patch("manager_service.win32api.OpenProcess", side_effect=pywintypes.error(87, "OpenProcess", "invalid param")),
                patch.object(manager, "listener", return_value=None),
            ):
                manager.stop(listener)
            self.assertEqual(read_inflight(manager.activity_log_path), [])

            # If OpenProcess raises pywintypes.error while listener is still active, stop() raises ManagerError
            with (
                patch("manager_service.win32api.OpenProcess", side_effect=pywintypes.error(5, "OpenProcess", "access denied")),
                patch.object(manager, "listener", return_value=listener),
            ):
                with self.assertRaises(ManagerError):
                    manager.stop(listener)
