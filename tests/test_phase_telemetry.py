"""Additive Code Mode work phase and byte accounting, not wire or disk metrics."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from activity_log import _compact_telemetry_fields
from code_mode import SandboxError, run_code
from workspace import Workspace


class PhaseTelemetryTests(unittest.TestCase):
    def test_known_file_phases_and_source_bytes_separate_from_output(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            raw = "Caf\u00e9 \U0001f642\r\n".encode("utf-8") + b"x" * 4096
            (root / "sample.txt").write_bytes(raw)
            sink = {}
            response = asyncio.run(run_code(Workspace(root), '''
first = read_file("sample.txt", line_count=1)
second = read_windows("sample.txt", [(1, 1, 1)])
result = [first["text"], second["windows"][0]["text"]]
''', telemetry_sink=sink))
            phases = sink["work_phase_ms"]
            self.assertEqual(set(phases), {"source_read", "line_processing", "script_parse", "result_serialization"})
            self.assertTrue(all(type(value) in (int, float) and value >= 0 for value in phases.values()))
            self.assertEqual(sink["payload"]["source_read_bytes"], 2 * len(raw))
            self.assertEqual(sink["payload"]["output_bytes"], len(json.dumps(response, ensure_ascii=False).encode("utf-8")))
            self.assertNotEqual(sink["payload"]["source_read_bytes"], sink["payload"]["output_bytes"])
            self.assertNotIn("work_phase_ms", response["stats"])
            self.assertEqual(_compact_telemetry_fields(sink)["work_phase_ms"], phases)

    def test_compacted_response_bytes_measure_the_returned_json_not_original(self):
        with TemporaryDirectory() as directory:
            sink = {}
            response = asyncio.run(run_code(Workspace(Path(directory)),
                'result = ["\\u00f8" * 9000 for n in range(10)]', telemetry_sink=sink))
            self.assertTrue(response["truncated"])
            encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
            self.assertEqual(sink["payload"]["output_bytes"], len(encoded))
            self.assertLess(sink["payload"]["output_bytes"], sink["payload"]["output_chars"])
            self.assertNotIn("source_read_bytes", sink["payload"])

    def test_search_walk_and_backend_are_separate_observed_phases(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "nested"
            folder.mkdir()
            (folder / "sample.txt").write_bytes(b"first\nneedle\n")
            sink = {}
            response = asyncio.run(run_code(Workspace(root),
                'result = search_text("needle", glob="*.txt")', telemetry_sink=sink))
            self.assertEqual(len(response["result"]["matches"]), 1)
            phases = sink["work_phase_ms"]
            self.assertEqual(set(phases), {"search_walk", "search_backend", "script_parse", "result_serialization"})
            self.assertTrue(all(type(value) in (int, float) and value >= 0 for value in phases.values()))
            self.assertNotIn("source_read_bytes", sink["payload"])
            self.assertEqual(_compact_telemetry_fields(sink)["work_phase_ms"], phases)

    def test_failed_parse_has_observed_parse_but_no_serialized_response(self):
        with TemporaryDirectory() as directory:
            sink = {}
            with self.assertRaises(SandboxError):
                asyncio.run(run_code(Workspace(Path(directory)), "result =", telemetry_sink=sink))
            self.assertEqual(set(sink["work_phase_ms"]), {"script_parse"})
            self.assertNotIn("output_bytes", sink["payload"])

    def test_compact_storage_accepts_only_bounded_known_numeric_fields(self):
        stored = _compact_telemetry_fields({
            "work_phase_ms": {
                "search_walk": 1.234567, "search_backend": 3.456789, "line_processing": -1,
                "source_read": float("inf"), "script_parse": float("nan"), "result_serialization": True,
                "unknown_phase": "fixture",
            },
            "payload": {
                "output_chars": 6, "output_bytes": 12, "source_read_bytes": "fixture",
                "unknown_bytes": 42,
            },
        })
        self.assertEqual(stored["work_phase_ms"], {"search_walk": 1.235, "search_backend": 3.457})
        self.assertEqual(stored["payload"], {"output_chars": 6, "output_bytes": 12})
