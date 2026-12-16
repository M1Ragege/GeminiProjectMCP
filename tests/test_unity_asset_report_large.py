"""Offline asset report evidence tests with explicit bounded synthetic scene reads."""
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import unity_prefab
from project_scopes import ProjectScope
from unity_prefab import asset_report
from workspace import WorkspaceError


SCENE = "Assets/Scenes/Large.unity"
PREFAB = "Assets/Parts/Sample.prefab"
SCENE_GUID = "a" * 32
PREFAB_GUID = "b" * 32
PREFIX = f"""%YAML 1.1
--- !u!1 &101
GameObject:
  m_Component:
  - component: {{fileID: 102}}
--- !u!33 &102
MeshFilter:
  m_GameObject: {{fileID: 101}}
  m_Mesh: {{fileID: 901, guid: {PREFAB_GUID}, type: 3}}
"""
RELATED = """%YAML 1.1
--- !u!1 &901
GameObject:
  m_Name: Related
"""


def digest(text):
    return sha256(text.encode()).hexdigest()


class LargeUnityAssetReportTests(unittest.TestCase):
    def setUp(self):
        self.scope = ProjectScope()
        self.workspace = SimpleNamespace(root=Path("X:/OnlyAFixture"), active_scope=lambda: self.scope)
        texts = {
            SCENE: PREFIX,
            SCENE + ".meta": f"guid: {SCENE_GUID}\n",
            PREFAB: RELATED,
            PREFAB + ".meta": f"guid: {PREFAB_GUID}\nPrefabImporter:\n",
        }
        self.records = {
            path: {"path": path, "text": text, "sha256": digest(text),
                   "bytes": len(text.encode()), "truncated": False}
            for path, text in texts.items()
        }
        self.visited = []

    def _read(self, path, max_chars):
        self.visited.append(path)
        record = self.records[path]
        self.assertLessEqual(len(record["text"]), max_chars)
        return record

    def _set_large(self, *, limited=False, fingerprint=None, truncated=True):
        self.records[SCENE].update(
            bytes=33_944_333, read_only_large=True, stream_limited=limited, truncated=truncated,
            sha256=None if limited else (fingerprint or digest(PREFIX + "synthetic unseen tail")),
        )

    def _report(self, **opts):
        return asset_report(SCENE, workspace=self.workspace, exists=self.records.__contains__,
                            read=self._read, info=lambda path: self.records[path], tick=lambda: None,
                            related=(PREFAB,), **opts)

    def test_known_full_digest_does_not_certify_complete_yaml_evidence(self):
        self._set_large(truncated=False)
        result = self._report()
        scene = result["assets"][0]
        self.assertEqual(scene["large_scene_read"], {
            "mode": "bounded_prefix", "file_bytes": 33_944_333,
            "sampled_chars": len(PREFIX), "full_sha256": True,
        })
        self.assertEqual(scene["sha256"], self.records[SCENE]["sha256"])
        self.assertEqual(scene["document_count"], 2)
        self.assertEqual(scene["features"], {"MeshFilter": 1})
        self.assertEqual(result["coverage"], "partial")
        self.assertTrue(result["truncated"])
        self.assertTrue(result["snapshot"]["limited"])
        self.assertIn("large_scene_sample", result["issues"])
        self.assertNotIn("stream_byte_limit", result["issues"])
        self.assertEqual([r["line"] for r in result["references"]], [5, 8, 9])
        self.assertEqual([r["target_asset"] for r in result["references"]], [0, 0, 1])
        self.assertEqual(result["reference_counts"], {"document_observed": 3})
        self.assertEqual(self.visited, [SCENE, SCENE + ".meta", PREFAB, PREFAB + ".meta"])

    def test_partial_read_keeps_prefix_evidence_without_inventing_a_digest(self):
        self._set_large(limited=True)
        result = self._report(change={"op": "materials"})
        scene = result["assets"][0]
        self.assertIsNone(scene["sha256"])
        self.assertFalse(scene["large_scene_read"]["full_sha256"])
        self.assertEqual(scene["document_count"], 2)
        self.assertEqual(len(result["references"]), 3)
        self.assertIn("stream_byte_limit", scene["issues"])
        self.assertIn("unversioned", scene["issues"])
        self.assertFalse(result["plan"]["can_apply"])
        self.assertIn("stream_byte_limit", result["plan"]["blockers"])
        self.assertEqual(result["coverage"], "partial")
        self.assertTrue(result["truncated"])

    def test_tail_change_invalidates_full_content_fingerprint_not_sample_references(self):
        self._set_large(fingerprint=digest(PREFIX + "old synthetic tail"))
        before = self._report()["snapshot"]
        self._set_large(fingerprint=digest(PREFIX + "new synthetic tail"))
        result = self._report(baseline=before)
        self.assertEqual(result["comparison"]["changed"], ["content"])
        self.assertTrue(result["comparison"]["limited"])
        self.assertIsNone(result["comparison"]["references_preserved"])

    def test_small_scene_payload_does_not_gain_large_read_metadata(self):
        result = self._report()
        self.assertNotIn("large_scene_read", result["assets"][0])
        self.assertNotIn("large_scene_sample", result["issues"])
        self.assertFalse(result["truncated"])
        self.assertEqual(result["reference_counts"], {"document_observed": 3})

    def test_inconsistent_stream_digest_is_rejected(self):
        self._set_large(limited=True)
        self.records[SCENE]["sha256"] = "a" * 64
        with self.assertRaisesRegex(WorkspaceError, "Invalid streamed Unity scene sample"):
            self._report()

    def test_scope_still_checked_before_opening_any_scene_or_meta(self):
        self.scope = SimpleNamespace(is_file_excluded=lambda path: path.startswith("assets/scenes/"))
        self._set_large()
        with self.assertRaisesRegex(WorkspaceError, "outside the selected project scope"):
            self._report()
        self.assertEqual(self.visited, [])


    def _full_report(self, chunks, *, clipped_bytes=0, **opts):
        chunks = list(chunks)
        collected = b"".join(chunk.encode() for chunk in chunks)
        total = len(collected) + clipped_bytes

        def scan(path, consume):
            self.assertEqual(path, SCENE)
            self.visited.append(("stream", path))
            seen = 0
            stopped = False
            for chunk in chunks:
                seen += len(chunk.encode())
                if consume(chunk) is False:
                    stopped = True
                    break
            complete = seen == total
            return {"path": path, "bytes": total, "scanned_bytes": seen,
                    "scan_complete": complete, "stream_limited": not complete and not stopped,
                    "sha256": sha256(collected).hexdigest() if complete else None}

        return self._report(full_scene=True, scan=scan, **opts)

    def test_full_stream_uses_tail_sections_and_preserves_order_and_dependencies(self):
        dangling = "  m_Late: {fileID: 404}\n"
        pad = ("  # not a YAML document, pointer or override\n" * 7000)
        late = ("--- !u!1 &404\nGameObject:\n"
                "--- !u!1001 &808\nPrefabInstance:\n"
                f"  m_SourcePrefab: {{fileID: 901, guid: {PREFAB_GUID}, type: 3}}\n"
                f"  - target: {{fileID: 901, guid: {PREFAB_GUID}, type: 3}}\n"
                "    propertyPath: m_Name")
        scene = PREFIX + dangling + pad + late
        related = RELATED + f"  m_Back: {{fileID: 404, guid: {SCENE_GUID}, type: 3}}\n"
        self.records[PREFAB].update(text=related, bytes=len(related.encode()), sha256=digest(related))
        self.assertGreater(len(pad), 262_144)
        self._set_large(fingerprint=digest(scene))
        report = self._full_report((PREFIX + dangling, pad[:100_003], pad[100_003:], late))
        asset = report["assets"][0]
        self.assertEqual(asset["large_scene_read"], {
            "mode": "full_stream", "file_bytes": len(scene.encode()), "scanned_bytes": len(scene.encode()),
            "analyzed_lines": len(scene.splitlines()), "full_sha256": True,
            "scan_complete": True, "analysis_complete": True,
        })
        self.assertEqual(asset["sha256"], digest(scene))
        self.assertEqual(asset["document_count"], 4)
        self.assertEqual(asset["features"], {"MeshFilter": 1, "PrefabInstance": 1})
        self.assertEqual(asset["source_prefabs"], 1)
        self.assertEqual(report["coverage"], "partial")
        self.assertEqual(report["effect"], "none")
        self.assertFalse(report["truncated"])
        self.assertEqual(report["reference_counts"], {"document_observed": 7})
        self.assertEqual(report["incoming_observed"], 1)
        self.assertEqual([a["path"] for a in report["assets"]], [SCENE, PREFAB])
        self.assertEqual([r["asset"] for r in report["references"]], [0, 0, 0, 0, 0, 0, 1])
        self.assertEqual([r["target_asset"] for r in report["references"]], [0, 0, 1, 0, 1, 1, 0])
        self.assertEqual(report["references"][3]["file_id"], "404")
        self.assertEqual(report["references"][4]["line"], scene.splitlines().index(
            f"  m_SourcePrefab: {{fileID: 901, guid: {PREFAB_GUID}, type: 3}}") + 1)
        self.assertEqual(report["overrides"][0]["property"], "m_Name")
        self.assertEqual(report["overrides"][0]["target_id"], "901")
        self.assertEqual(self.visited, [PREFAB, PREFAB + ".meta", SCENE + ".meta", ("stream", SCENE)])

    def test_full_observation_does_not_mean_all_rows_returned(self):
        result = self._full_report((PREFIX,), limit=1)
        self.assertTrue(result["assets"][0]["large_scene_read"]["analysis_complete"])
        self.assertEqual(result["reference_counts"], {"document_observed": 3})
        self.assertEqual(len(result["references"]), 1)
        self.assertTrue(result["truncated"])
        self.assertFalse(result["snapshot"]["limited"])

    def test_chunked_crlf_and_unterminated_tail_match_small_snapshot(self):
        text = (PREFIX + "--- !u!1001 &404\nPrefabInstance:\n"
                f"  - target: {{fileID: 901, guid: {PREFAB_GUID}, type: 3}}\n"
                "    propertyPath: m_Name").replace("\n", "\r\n")
        self.records[SCENE].update(text=text, bytes=len(text.encode()), sha256=digest(text))
        legacy = self._report()
        actual = self._full_report(text, baseline=legacy["snapshot"])
        self.assertEqual(actual["snapshot"], legacy["snapshot"])
        self.assertEqual(actual["comparison"]["changed"], [])
        self.assertEqual(actual["references"], legacy["references"])
        self.assertEqual(actual["overrides"], legacy["overrides"])
        self.assertEqual(actual["assets"][0]["large_scene_read"]["analyzed_lines"], len(text.splitlines()))

    def test_byte_clip_never_treats_unterminated_fragment_as_a_pointer(self):
        fragment = "  m_TooLate: {fileID: 101}"
        result = self._full_report((PREFIX, fragment), clipped_bytes=93)
        scene = result["assets"][0]
        self.assertIsNone(scene["sha256"])
        self.assertFalse(scene["large_scene_read"]["scan_complete"])
        self.assertFalse(scene["large_scene_read"]["analysis_complete"])
        self.assertEqual(scene["large_scene_read"]["analyzed_lines"], len(PREFIX.splitlines()))
        self.assertNotIn("m_TooLate", [r["field"] for r in result["references"]])
        self.assertIn("stream_byte_limit", scene["issues"])
        self.assertTrue(result["truncated"])

    def test_object_cap_can_coexist_with_a_complete_input_hash(self):
        with patch.object(unity_prefab, "_FULL_SCENE_MAX_DOCUMENTS", 1):
            result = self._full_report((PREFIX,))
        scene = result["assets"][0]
        self.assertEqual(scene["document_count"], 1)
        self.assertEqual(scene["sha256"], digest(PREFIX))
        self.assertTrue(scene["large_scene_read"]["scan_complete"])
        self.assertFalse(scene["large_scene_read"]["analysis_complete"])
        self.assertIn("object_limit", scene["issues"])
        self.assertTrue(result["truncated"])

    def test_event_cap_does_not_drop_a_scene_exactly_at_its_limit(self):
        with patch.object(unity_prefab, "_FULL_SCENE_MAX_EVENTS", 5):
            result = self._full_report((PREFIX, "\n# no structural event\n"))
        self.assertTrue(result["assets"][0]["large_scene_read"]["analysis_complete"])
        self.assertNotIn("event_limit", result["issues"])
        with patch.object(unity_prefab, "_FULL_SCENE_MAX_EVENTS", 4):
            result = self._full_report((PREFIX, "# unread\n"))
        scene = result["assets"][0]
        self.assertIsNone(scene["sha256"])
        self.assertFalse(scene["large_scene_read"]["analysis_complete"])
        self.assertEqual(scene["large_scene_read"]["scanned_bytes"], len(PREFIX.encode()))
        self.assertIn("event_limit", scene["issues"])
        self.assertNotIn("stream_byte_limit", scene["issues"])

    def test_cannot_certify_unsupported_lines_or_cross_a_skipped_event(self):
        long_line = "X" * 7000
        tail = ("  m_NoOwner: {fileID: 101}\n"
                "--- !u!1 &404\nGameObject:\n"
                "  m_Link: {fileID: 101}\n"
                "--- !u!invalid &999\n")
        result = self._full_report((PREFIX, long_line[:3000], long_line[3000:], "\n" + tail))
        scene = result["assets"][0]
        self.assertTrue(scene["large_scene_read"]["scan_complete"])
        self.assertFalse(scene["large_scene_read"]["analysis_complete"])
        self.assertIn("invalid_header", scene["issues"])
        self.assertIn("long_line", scene["issues"])
        self.assertNotIn("m_NoOwner", [r["field"] for r in result["references"]])
        self.assertIn("m_Link", [r["field"] for r in result["references"]])

    def test_full_analysis_never_changes_default_or_opens_a_non_scene(self):
        read = Mock(side_effect=AssertionError("default mode must not stream"))
        self._set_large()
        self._report(scan=read)
        read.assert_not_called()
        self.visited.clear()
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            self._report(full_scene=1, scan=read)
        with self.assertRaisesRegex(ValueError, "primary .unity"):
            asset_report(PREFAB, workspace=self.workspace, exists=read, read=read, info=read,
                         tick=lambda: None, full_scene=True, scan=read)
        self.assertEqual(self.visited, [])
        read.assert_not_called()

    def test_full_analysis_scope_checked_before_any_reader(self):
        self.scope = SimpleNamespace(is_file_excluded=lambda path: path.startswith("assets/scenes/"))
        with self.assertRaisesRegex(WorkspaceError, "outside the selected project scope"):
            self._full_report((PREFIX,))
        self.assertEqual(self.visited, [])


    def test_public_code_mode_full_scene_charges_only_the_remaining_read_budget(self):
        from code_mode import MAX_READ_BYTES, _Sandbox

        kinds = []
        self.workspace.exists = lambda path, *, kind: kinds.append(kind) or path in self.records
        metadata_bytes = sum(self.records[p]["bytes"] for p in self.records if p != SCENE)

        def version(path, *, max_chars, include_text):
            self.assertNotEqual(path, SCENE, "the full stream must not read a prefix first")
            self.assertTrue(include_text)
            data = dict(self._read(path, max_chars))
            return data, data["bytes"]

        raw = PREFIX.encode()

        def scan(path, *, max_scan_bytes, on_read, tick, on_chunk, **_):
            self.assertEqual(path, SCENE)
            self.assertEqual(max_scan_bytes, len(raw))
            self.assertEqual(self.visited, [PREFAB, PREFAB + ".meta", SCENE + ".meta"])
            tick()
            on_read(len(raw))
            self.assertTrue(on_chunk(PREFIX))
            return {"path": path, "bytes": len(raw), "scanned_bytes": len(raw),
                    "scan_complete": True, "stream_limited": False, "sha256": sha256(raw).hexdigest()}

        self.workspace.read_version_with_bytes = version
        self.workspace.scan_unity_scene = scan
        sandbox = _Sandbox(self.workspace, timeout=5, allow_writes=False)
        sandbox.read_bytes = MAX_READ_BYTES - metadata_bytes - len(raw)
        report = sandbox.global_frame.variables["unity_asset_report"](
            SCENE, related=[PREFAB], full_scene=True,
        )
        self.assertEqual(kinds, ["file"] * 4)
        self.assertEqual(sandbox.read_bytes, MAX_READ_BYTES)
        self.assertEqual((sandbox.unity_calls, sandbox.blender_calls), (0, 0))
        self.assertTrue(report["assets"][0]["large_scene_read"]["analysis_complete"])


    def test_standard_two_line_pointers_keep_start_line_and_prefab_override(self):
        wrapped = (f"  m_External: {{fileID: 901, guid: {PREFAB_GUID},\n"
                   "    type: 2}\n"
                   "--- !u!1001 &404\nPrefabInstance:\n"
                   f"  - target: {{fileID: 901, guid: {PREFAB_GUID},\n"
                   "      type: 3}\n"
                   "    propertyPath: m_Name\n")
        scene = (PREFIX + wrapped).replace("\n", "\r\n")
        report = self._full_report((scene[:47], scene[47:218], scene[218:]))
        self.assertTrue(report["assets"][0]["large_scene_read"]["analysis_complete"])
        self.assertNotIn("unknown_reference", report["issues"])
        head_lines = [i for i, line in enumerate(scene.splitlines(), 1)
                      if line.lstrip().startswith(("m_External:", "- target:"))]
        pointers = [r for r in report["references"] if r["field"] in ("m_External", "target")]
        self.assertEqual([r["line"] for r in pointers], head_lines)
        self.assertEqual([r["target_asset"] for r in pointers], [1, 1])
        self.assertEqual(report["overrides"][0]["property"], "m_Name")
        self.assertEqual(report["overrides"][0]["target_id"], "901")
        self.records[SCENE].update(text=scene, sha256=digest(scene), bytes=len(scene.encode()))
        legacy = self._report()
        self.assertIn("unknown_reference", legacy["issues"])
        self.assertNotIn("m_External", [r["field"] for r in legacy["references"]])

    def test_no_merge_of_wrapped_pointer_with_unrelated_or_clipped_line(self):
        dangling = f"  m_Dangling: {{fileID: 901, guid: {PREFAB_GUID},\n"
        for tail, clipped in (
            ("  type: 2}\n--- !u!1 &404\nGameObject:\n  m_Valid: {fileID: 101}\n", 0),
            ("    type: 2}", 7),
        ):
            with self.subTest(clipped_bytes=clipped):
                report = self._full_report((PREFIX, dangling, tail), clipped_bytes=clipped)
                self.assertFalse(report["assets"][0]["large_scene_read"]["analysis_complete"])
                self.assertIn("unknown_reference", report["issues"])
                fields = [r["field"] for r in report["references"]]
                self.assertNotIn("m_Dangling", fields)
                if not clipped:
                    self.assertIn("m_Valid", fields)

    def test_many_omitted_rows_never_stop_tail_analysis(self):
        many = "  m_Early: {fileID: 101}\n" * 120
        tail = ("--- !u!137 &404\nSkinnedMeshRenderer:\n"
                f"  m_SourcePrefab: {{fileID: 901, guid: {PREFAB_GUID},\n"
                "    type: 3}\n")
        result = self._full_report((PREFIX, many, tail), limit=1)
        asset = result["assets"][0]
        self.assertEqual(len(result["references"]), 1)
        self.assertTrue(result["truncated"])
        self.assertTrue(asset["large_scene_read"]["analysis_complete"])
        self.assertEqual(asset["document_count"], 3)
        self.assertEqual(asset["features"]["SkinnedMeshRenderer"], 1)
        self.assertEqual(asset["source_prefabs"], 1)
        self.assertEqual(result["reference_counts"], {"document_observed": 124})
        before = self._full_report((PREFIX, many), limit=1)["snapshot"]
        self.assertNotEqual(before["references"], result["snapshot"]["references"])



    def _bounded_prefab(self, body, *, visible=None, related=(), **opts):
        self.records[PREFAB].update(
            text=body if visible is None else visible, sha256=digest(body),
            truncated=visible is not None, bytes=len(body.encode()),
        )
        return asset_report(PREFAB, workspace=self.workspace, exists=self.records.__contains__,
                            read=self._read, info=lambda path: self.records[path], tick=lambda: None,
                            related=related, **opts)

    def test_bounded_prefab_recognizes_real_canvas_style_two_line_reference(self):
        material = "Assets/Parts/Fixture.mat"
        material_guid = "c" * 32
        material_text = "--- !u!21 &312\nMaterial:\n"
        meta_text = f"guid: {material_guid}\n"
        for name, text in ((material, material_text), (material + ".meta", meta_text)):
            self.records[name] = dict(path=name, text=text, sha256=digest(text),
                                      bytes=len(text.encode()), truncated=False)
        body = ("--- !u!114 &901\nMonoBehaviour:\n  m_First: {fileID: 901}\n"
                f"  m_sharedMaterial: {{fileID: 312, guid: {material_guid},\n"
                "    type: 2}\n  m_Last: {fileID: 901}\n")
        body = body.replace("\n", "\r\n")
        report = self._bounded_prefab(body, related=(material,))
        links = report["references"]
        self.assertEqual([r["field"] for r in links], ["m_First", "m_sharedMaterial", "m_Last"])
        self.assertEqual([r["line"] for r in links], [3, 4, 6])
        self.assertEqual([r["target_asset"] for r in links], [0, 1, 0])
        self.assertEqual(report["reference_counts"], {"document_observed": 3})
        self.assertEqual(report["assets"][0]["sha256"], digest(body))
        self.assertNotIn("unknown_reference", report["issues"])
        self.assertEqual(report["coverage"], "partial")
        self.assertIn("m_sharedMaterial", [r["field"] for r in self._report()["references"] if r["asset"] == 1])

    def test_bounded_prefab_does_not_merge_malformed_same_indent_or_cross_document(self):
        old = "--- !u!1 &901\nGameObject:\n"
        dangling = f"  m_Dangling: {{fileID: 901, guid: {PREFAB_GUID},\n"
        tails = ("  type: 2}\n", "    type: 2} extra\n", "\n    type: 2}\n",
                 "--- !u!1 &902\nGameObject:\n    type: 2}\n")
        for tail in tails:
            with self.subTest(tail=tail):
                body = old + dangling + tail + "  m_Keep: {fileID: 901}\n"
                report = self._bounded_prefab(body)
                self.assertIn("unknown_reference", report["issues"])
                self.assertEqual([r["field"] for r in report["references"]], ["m_Keep"])

    def test_bounded_prefab_never_closes_ref_from_partial_last_line(self):
        head = ("--- !u!1 &901\nGameObject:\n"
                f"  m_Reference: {{fileID: 901, guid: {PREFAB_GUID},\n")
        ref = "    type: 2}"
        body = head + ref + " not a standalone closure\n"
        report = self._bounded_prefab(body, visible=head + ref)
        self.assertEqual(report["references"], [])
        self.assertIn("unknown_reference", report["assets"][0]["issues"])
        self.assertTrue(report["truncated"])
        self.assertEqual(report["assets"][0]["sha256"], digest(body))
        body = head + ref + "\n  m_Unseen: {fileID: 901}\n"
        report = self._bounded_prefab(body, visible=head + ref + "\n")
        self.assertEqual([r["field"] for r in report["references"]], ["m_Reference"])
        self.assertTrue(report["truncated"])
        self.assertNotIn("unknown_reference", report["assets"][0]["issues"])

    def test_prefab_metadata_clip_does_not_change_asset_line_boundaries(self):
        body = ("--- !u!1 &901\nGameObject:\n"
                f"  m_Complete: {{fileID: 901, guid: {PREFAB_GUID},\n"
                "    type: 2}")
        self.records[PREFAB + ".meta"]["truncated"] = True
        report = self._bounded_prefab(body)
        self.assertEqual([r["field"] for r in report["references"]], ["m_Complete"])
        self.assertTrue(report["truncated"])
        self.assertNotIn("unknown_reference", report["assets"][0]["issues"])

    def test_bounded_prefab_wrap_counts_as_one_event_and_respects_old_limit(self):
        body = ("--- !u!1 &901\nGameObject:\n  m_Inline: {fileID: 901}\n"
                f"  m_Wrapped: {{fileID: 901, guid: {PREFAB_GUID},\n"
                "    type: 2}\n  m_Capped: {fileID: 901}\n")
        with patch.object(unity_prefab, "_MAX_EVENTS", 3):
            report = self._bounded_prefab(body)
        self.assertEqual([r["field"] for r in report["references"]], ["m_Inline", "m_Wrapped"])
        self.assertEqual(report["reference_counts"], {"document_observed": 2})
        self.assertIn("event_limit", report["assets"][0]["issues"])
        self.assertTrue(report["truncated"])


    def test_full_mesh_hex_scalars_preserve_crlf_links_and_document_order(self):
        text = ("--- !u!43 &901\nMesh:\n  m_IndexBuffer: " + "Bf03" * 1931
                + "\n  m_Link: {fileID: 901}\n  m_VertexData:\n    _typelessdata: "
                + "00AB" * 2049
                + f"\n  m_Material: {{fileID: 901, guid: {PREFAB_GUID},\n"
                "    type: 2}\n--- !u!33 &742\nMeshFilter:\n"
                "  m_Mesh: {fileID: 901}\n").replace("\n", "\r\n")
        through_cr = text.index("\r\n  m_Link") + 1
        chunks = (text[:15], text[15:4097], text[4097:through_cr],
                  text[through_cr:through_cr + 1], text[through_cr + 1:through_cr + 4810],
                  text[through_cr + 4810:])
        report = self._full_report(chunks)
        asset = report["assets"][0]
        scene = asset["large_scene_read"]
        self.assertTrue(scene["analysis_complete"])
        self.assertEqual(scene["opaque_mesh_payload_lines"], 2)
        self.assertEqual(scene["analyzed_lines"], len(text.splitlines()))
        self.assertEqual(scene["scanned_bytes"], len(text.encode()))
        self.assertEqual(asset["sha256"], digest(text))
        self.assertEqual(asset["document_count"], 2)
        self.assertNotIn("long_line", asset["issues"])
        self.assertEqual(report["coverage"], "partial")
        refs = report["references"]
        self.assertEqual([r["line"] for r in refs], [4, 7, 11])
        self.assertEqual([r["field"] for r in refs], ["m_Link", "m_Material", "m_Mesh"])
        self.assertEqual([r["owner"] for r in refs], ["901", "901", "742"])
        self.assertEqual([r["target_asset"] for r in refs], [0, 1, 0])
        self.assertEqual(report["reference_counts"], {"document_observed": 3})

    def test_unknown_wrong_class_and_late_bad_hex_still_limit_analysis(self):
        for cls, field, suffix in (
            ("114", "  m_IndexBuffer: ", ""),
            ("43", "  m_Unknown: ", ""),
            ("43", "  _typelessdata: ", ""),
            ("43", "  m_IndexBuffer: ", "G"),
            ("43", "    _typelessdata: ", "0"),  # odd number of hex digits
        ):
            with self.subTest(cls=cls, field=field, suffix=suffix):
                known = "--- !u!43 &1\nMesh:\n  m_IndexBuffer: " + "ab" * 3000 + "\n"
                start = f"--- !u!{cls} &2\nFixture:\n" + field + "cd" * 3020
                tail = (suffix + "\n  m_MustNotAttach: {fileID: 2}\n"
                        "--- !u!1 &3\nGameObject:\n  m_Keep: {fileID: 3}\n")
                report = self._full_report((known, start, tail))
                asset = report["assets"][0]
                self.assertTrue(asset["large_scene_read"]["scan_complete"])
                self.assertFalse(asset["large_scene_read"]["analysis_complete"])
                self.assertEqual(asset["large_scene_read"]["opaque_mesh_payload_lines"], 1)
                self.assertEqual(asset["sha256"], digest(known + start + tail))
                self.assertEqual(asset["document_count"], 3)
                self.assertIn("long_line", asset["issues"])
                self.assertEqual([r["field"] for r in report["references"]], ["m_Keep"])

    def test_hex_last_line_only_certified_at_true_eof_not_byte_cutoff(self):
        header = "--- !u!43 &1\nMesh:\n    _typelessdata: "
        fragments = (header, "ab0D" * 1300, "eF90" * 1000)
        complete = self._full_report(fragments)["assets"][0]
        self.assertTrue(complete["large_scene_read"]["analysis_complete"])
        self.assertEqual(complete["large_scene_read"]["opaque_mesh_payload_lines"], 1)
        self.assertEqual(complete["large_scene_read"]["analyzed_lines"], 3)
        self.assertEqual(complete["sha256"], digest("".join(fragments)))
        limited = self._full_report(fragments, clipped_bytes=12)["assets"][0]
        self.assertFalse(limited["large_scene_read"]["analysis_complete"])
        self.assertFalse(limited["large_scene_read"]["scan_complete"])
        self.assertNotIn("opaque_mesh_payload_lines", limited["large_scene_read"])
        self.assertEqual(limited["large_scene_read"]["analyzed_lines"], 2)
        self.assertIsNone(limited["sha256"])
        self.assertIn("stream_byte_limit", limited["issues"])

    def test_valid_opaque_mesh_line_does_not_hide_dangling_wrapped_pointer(self):
        prefix = ("--- !u!43 &1\nMesh:\n"
                  f"  m_Reference: {{fileID: 901, guid: {PREFAB_GUID},\n"
                  "  m_IndexBuffer: ")
        report = self._full_report((prefix, "00" * 4100, "\n  m_Keep: {fileID: 1}\n"))
        asset = report["assets"][0]
        self.assertIn("unknown_reference", asset["issues"])
        self.assertNotIn("long_line", asset["issues"])
        self.assertFalse(asset["large_scene_read"]["analysis_complete"])
        self.assertEqual(asset["large_scene_read"]["opaque_mesh_payload_lines"], 1)
        self.assertEqual([r["field"] for r in report["references"]], ["m_Keep"])

    def test_stream_retains_only_a_digit_count_after_normal_line_cap(self):
        observer = unity_prefab._YamlObserver(0, set(), lambda: None, streaming=True)
        lines = unity_prefab._SceneLines(observer)
        self.assertTrue(lines("--- !u!43 &1\nMesh:\n  m_IndexBuffer: "))
        for _ in range(16):
            self.assertTrue(lines("0abc" * 2048))
            self.assertIsNone(lines.pending)
            self.assertIsInstance(lines.hex_digits, int)
        self.assertEqual(lines.hex_digits, 16 * 8192)
        lines.finish(True)
        self.assertEqual(observer.opaque_mesh_payload_lines, 1)
        self.assertEqual(observer.lines, 3)

    def test_legacy_scene_prefix_keeps_ordinary_long_line_handling(self):
        text = "--- !u!43 &1\nMesh:\n  m_IndexBuffer: " + "0a" * 3200 + "\n"
        self.records[SCENE].update(text=text, sha256=digest(text), bytes=len(text.encode()))
        report = self._report()
        self.assertIn("long_line", report["assets"][0]["issues"])
        self.assertNotIn("large_scene_read", report["assets"][0])
        self.assertTrue(report["truncated"])

if __name__ == "__main__":
    unittest.main()
