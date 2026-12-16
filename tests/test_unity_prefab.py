"""No editor, network, real project or launcher. Explicit named synthetic assets only."""
from contextlib import nullcontext
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from project_scopes import ProjectScope
import unity_prefab as pf
from workspace import WorkspaceError


MODEL = "Assets/ProjectFilesStaging/Tree.fbx"
PREFAB = "Assets/ProjectFilesStaging/Tree.prefab"
TARGET = "Assets/ProjectFilesStaging/Other.prefab"
GUID = "a" * 32
OTHER = "b" * 32
FID = "-9007199254740993"
TEXT = f"""%YAML 1.1
--- !u!1 &5001
GameObject:
  m_Name: Tree
  m_Component:
  - component: {{fileID: 5002}}
--- !u!33 &5002
MeshFilter:
  m_GameObject: {{fileID: 5001}}
  m_Mesh: {{fileID: {FID}, guid: {GUID}, type: 3}}
--- !u!1001 &5003
PrefabInstance:
  m_Modification:
    m_Modifications:
    - target: {{fileID: 400000, guid: {GUID}, type: 3}}
      propertyPath: m_LocalScale.x
      value: 5
      objectReference: {{fileID: 0}}
  m_SourcePrefab: {{fileID: 100100000, guid: {GUID}, type: 3}}
"""


def fixture():
    return {
        MODEL: "fake model bytes",
        MODEL + ".meta": f"""guid: {GUID}
ModelImporter:
  internalIDToNameTable:
  - first:
      43: {FID}
    second: Tree
  meshes:
    globalScale: 2
""",
        PREFAB: TEXT, PREFAB + ".meta": f"guid: {OTHER}\nPrefabImporter:\n",
    }


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.files = fixture()
        self.scope = ProjectScope()
        self.ws = SimpleNamespace(root=Path("X:/OnlyAFixture"), active_scope=lambda: self.scope)
        self.seen = []

    def version(self, name, n=0):
        self.seen.append(name)
        data = self.files[name]
        return {"path": name, "sha256": sha256(data.encode()).hexdigest(),
                "text": data[:n], "truncated": len(data) > n, "bytes": len(data)}

    def report(self, path=MODEL, related=(PREFAB,), **kwargs):
        return pf.asset_report(path, workspace=self.ws, exists=self.files.__contains__, read=self.version,
                               info=self.version, tick=kwargs.pop("tick", lambda: None),
                               related=related, **kwargs)

    def test_offline_scoped_guid_large_signed_id_and_override(self):
        r = self.report()
        self.assertEqual(r["effect"], "none")
        self.assertEqual(set(self.seen), set(self.files))
        self.assertEqual(r["assets"][0]["settings_observed"], {"globalScale": "2"})
        self.assertEqual(r["assets"][1]["prefab_kind"], "variant_or_nested")
        self.assertEqual(r["reference_counts"], {"document_observed": 2, "import_hint": 1, "id_unverified": 2})
        self.assertEqual(r["incoming_observed"], 3)
        self.assertEqual(r["references"][2]["file_id"], FID)
        self.assertEqual(r["overrides"][0]["property"], "m_LocalScale.x")
        self.assertNotIn("value", r["overrides"][0])

    def test_missing_meta_no_false_absence(self):
        del self.files[MODEL + ".meta"]
        r = self.report()
        self.assertEqual(r["coverage"], "partial")
        self.assertIn("invalid_guid", r["issues"])
        self.assertEqual(r["reference_counts"]["outside_sample"], 3)
        self.assertIsNone(r["assets"][0]["guid"])

    def test_ambiguous_and_duplicate_guid(self):
        self.files[PREFAB + ".meta"] = f"guid: {GUID}\n"
        self.assertEqual(self.report()["reference_counts"]["ambiguous_guid"], 3)
        self.files[PREFAB + ".meta"] += f"guid: {OTHER}\n"
        self.assertIsNone(self.report()["assets"][1]["guid"])

    def test_snapshot_detects_reference_and_import_drift(self):
        before = self.report()["snapshot"]
        self.files[PREFAB] = TEXT.replace(FID, "17")
        self.files[MODEL + ".meta"] += "  isReadable: 1\n"
        c = self.report(baseline=before)["comparison"]
        self.assertEqual(c["changed"], ["content", "metadata", "references"])
        self.assertIsNone(c["references_preserved"])

    def test_baseline_is_not_authority_or_portable_across_scope(self):
        before = self.report()["snapshot"]
        with self.assertRaises(ValueError):
            self.report(baseline={**before, "content": 7})
        self.ws.root = Path("X:/Unrelated")
        with self.assertRaises(ValueError):
            self.report(baseline=before)

    def test_snapshot_ignores_presentation_limit(self):
        one = self.report(limit=1)
        self.assertEqual(len(one["references"]), 1)
        self.assertTrue(one["truncated"])
        self.assertEqual(self.report(baseline=one["snapshot"])["comparison"]["changed"], [])

    def test_unsupported_malformed_and_partial_are_bounded(self):
        self.files[PREFAB] += "  m_Test: {fileID: oops}\n" + "x" * 300000
        r = self.report()
        self.assertTrue(r["truncated"])
        self.assertIn("unknown_reference", r["issues"])
        self.assertTrue(r["snapshot"]["limited"])

    def test_unsafe_inputs_before_io(self):
        for p in ("Assets/../X.fbx", "Assets\\X.fbx", "/Assets/a.obj", "Assets/X.fbx:ads",
                  "Assets/SOMETH~1/a.fbx", "Assets/secret.key", "Assets/.git/x.fbx"):
            with self.subTest(p=p), self.assertRaises(ValueError):
                self.report(p)
        for opts in ({"related": [MODEL]}, {"limit": True}, {"related": [PREFAB] * 8},
                     {"change": {"op": "create_prefab", "target": PREFAB}},
                     {"change": {"op": "model_update", "candidate": "Assets/Other.fbx"}},
                     {"change": {"op": "collider", "apply": True}}):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.report(**opts)
        self.assertFalse(self.seen)

    def test_scene_and_folder_exclusions_stop_before_probe(self):
        self.scope = ProjectScope(unity_scenes=("Assets/Allowed.unity",), excluded_dirs=("Assets/Private",))
        for rel in ("Assets/Private/x.prefab", "Assets/Other.unity"):
            with self.assertRaises(WorkspaceError):
                self.report(related=[rel])
        self.assertFalse(self.seen)

    def test_budget_stop_propagates(self):
        with self.assertRaises(TimeoutError):
            self.report(tick=Mock(side_effect=TimeoutError()))
        self.assertFalse(self.seen)

    def test_collision_plan_does_not_write(self):
        self.files[TARGET + ".meta"] = "reserved"
        before = self.files.copy()
        plan = self.report(change={"op": "create_variant", "target": TARGET})["plan"]
        self.assertFalse(plan["can_apply"])
        self.assertIn("target_collision", plan["blockers"])
        self.assertEqual(plan["affected"], [MODEL, PREFAB])
        self.assertEqual(before, self.files)

    def test_model_update_requires_subasset_proof(self):
        candidate = "Assets/Next.fbx"
        self.files[candidate] = "new bytes"
        self.files[candidate + ".meta"] = "guid: " + "c" * 32
        p = self.report(related=[PREFAB, candidate],
                        change={"op": "model_update", "candidate": candidate})["plan"]
        self.assertFalse(p["can_apply"])
        self.assertIn("requires_verified_subasset_map", p["blockers"])


class CompanionTests(unittest.TestCase):
    def setUp(self):
        self.files = fixture()
        self.scope = ProjectScope()
        self.ws = SimpleNamespace(root=Path("S:/MCP-TestLab/ProjectFilesTest-Synthetic"),
                                  active_scope=lambda: self.scope)
        self.calls = []
        self.enabled = True
        self.read_only = False
        self.mutate = lambda row: None
        self.ticks = Mock()
        self.writes = Mock()
        self.api = self.build()

    def build(self, dry_run=False):
        return SimpleNamespace(**pf.build_prefab_api(
            resolve=lambda project: self.ws, exists=lambda ws, p: p in self.files,
            info=self.info, readonly=lambda ws: self.read_only, call=self.call,
            tick=self.ticks, dry_run=dry_run, write=self.writes, lock=nullcontext))

    def info(self, ws, p):
        data = self.files[p].encode()
        return {"path": p, "bytes": len(data), "sha256": sha256(data).hexdigest()}

    def call(self, tool, args):
        self.assertEqual(tool, "execute_custom_tool")
        self.assertEqual(args["tool_name"], "project_files_asset")
        q = json.loads(args["parameters"]["request"])
        self.calls.append(q["operation"])
        data = {key: q[key] for key in ("operation", "assets", "path", "sha256", "meta_sha256")}
        data.update(version=1, guid=GUID, effect="none")
        if q["operation"] in ("inventory", "preflight"):
            enabled = q["operation"] == "preflight" and self.enabled
            data.update(enabled=enabled, ticket="e" * 32 if enabled else "",
                        kind="Model", total=1, skipped=0, override_count=-1,
                        rows=[{"file_id": FID, "main": True, "type": "GameObject"}])
        else:
            self.assertIs(q["confirm"], True)
            self.assertEqual(q["ticket"], "e" * 32)
            self.assertEqual(q["target"], TARGET)
            self.assertNotIn(TARGET, self.files)
            self.files[TARGET] = "synthetic new asset"
            self.files[TARGET + ".meta"] = "guid: " + OTHER
            data.update(effect="created", plan_id=q["plan_id"], target=TARGET, target_guid=OTHER,
                        target_kind="Variant" if q["variant"] else "Regular", restored=True,
                        box_collider=q["box_collider"], lod_count=2 if q["lod_group"] else 0,
                        target_sha256=self.info(self.ws, TARGET)["sha256"],
                        target_meta_sha256=self.info(self.ws, TARGET + ".meta")["sha256"])
        self.mutate(data)
        return {"success": True, "data": data}

    def test_inventory_preserves_i64_and_project_binding(self):
        r = self.api.asset_inventory(MODEL)
        self.assertEqual(r["subassets"][0]["file_id"], FID)
        self.assertEqual(r["guid"], GUID)
        self.assertNotIn("ticket", r)
        self.assertFalse(self.writes.called)

    def test_explicit_partial_inventory(self):
        self.mutate = lambda d: d.update(total=15)
        r = self.api.asset_inventory(MODEL, limit=1)
        self.assertTrue(r["truncated"])
        self.assertEqual(r["coverage"], "partial")

    def test_bad_identity_and_stale_envelopes(self):
        for payload in (dict(rows=[]), dict(rows=[dict(file_id=True, main=True, type="Mesh")]),
                        dict(sha256="0" * 64), dict(assets="other"), dict(path=PREFAB), dict(guid=""),
                        dict(success=False), dict(version=True), dict(enabled=1), dict(total=0)):
            self.mutate = lambda d: d.update(payload)
            with self.subTest(payload=payload), self.assertRaises(WorkspaceError):
                self.api.asset_inventory(MODEL)

    def test_unavailable_editor_and_timeout_no_fallback(self):
        self.call = Mock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            self.build().asset_inventory(MODEL)
        self.call.assert_called_once()
        self.ticks.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.api.prefab_plan(MODEL, TARGET)
        self.assertFalse(self.calls)
        self.assertFalse(self.writes.called)

    def test_overwrite_sidecar_invalid_args_readonly_and_dry_run(self):
        for path in (TARGET, TARGET + ".meta"):
            self.files[path] = "reserved"
            with self.assertRaises(WorkspaceError):
                self.api.prefab_plan(MODEL, TARGET)
            del self.files[path]
        with self.assertRaises(ValueError):
            self.api.prefab_plan(MODEL, "Assets/Outside.prefab")
        with self.assertRaises(ValueError):
            self.api.prefab_plan(MODEL, TARGET, variant=1)
        with self.assertRaises(WorkspaceError):
            self.build(True).asset_inventory(MODEL)
        self.read_only = True
        with self.assertRaises(WorkspaceError):
            self.api.asset_inventory(MODEL)
        self.assertFalse(self.calls)

    def test_scoped_scene_prefab_confirmation(self):
        self.ws.root = Path("S:/Fixture")
        self.scope = ProjectScope(unity_scenes=("Assets/Allowed.unity",))
        self.mutate = lambda d: d.update(editor_scene="Assets/NotAllowed.unity")
        denied = self.api.prefab_plan(MODEL, TARGET)
        self.assertIn("active_scene_out_of_scope", denied["blockers"])
        self.assertFalse(denied["can_apply"])
        self.mutate = lambda d: d.update(editor_scene="Assets/Allowed.unity")
        plan = self.api.prefab_plan(MODEL, TARGET)
        self.assertTrue(plan["can_apply"])
        self.assertEqual(self.api.prefab_create(plan, confirm=True)["effect"], "created")

    def test_external_root_cannot_apply_even_with_editor_claim(self):
        self.ws.root = Path("S:/MCP-TestLab/ProjectFilesTest-X/Another")
        p = self.api.prefab_plan(MODEL, TARGET)
        self.assertFalse(p["can_apply"])
        self.assertIn("isolated_lab_required", p["blockers"])
        with self.assertRaises(WorkspaceError):
            self.api.prefab_create(dict(p, can_apply=True), confirm=True)
        self.assertEqual(self.calls, ["preflight"])

    def test_no_confirmation_no_ticket_no_write(self):
        self.enabled = False
        plan = self.api.prefab_plan(MODEL, TARGET)
        self.assertIn("editor_write_disabled", plan["blockers"])
        with self.assertRaises(WorkspaceError):
            self.api.prefab_create(plan, confirm=True)
        self.enabled = True
        live = self.api.prefab_plan(MODEL, TARGET)
        with self.assertRaises(WorkspaceError):
            self.api.prefab_create(live, confirm=1)
        with self.assertRaises(WorkspaceError):
            self.build().prefab_create(live, confirm=True)
        self.assertFalse(self.writes.called)

    def test_stale_source_or_meta_new_collision_scope_and_permissions(self):
        for drift in ("file", "meta", "collision", "scope", "readonly"):
            self.setUp()
            p = self.api.prefab_plan(MODEL, TARGET)
            if drift == "scope":
                self.scope = ProjectScope(excluded_dirs=("Assets/Unrelated",))
            elif drift == "readonly":
                self.read_only = True
            else:
                key = {"file": MODEL, "meta": MODEL + ".meta", "collision": TARGET}[drift]
                self.files[key] = "changed"
            with self.subTest(drift=drift), self.assertRaises(WorkspaceError):
                self.api.prefab_create(p, confirm=True)
            self.assertEqual(self.calls, ["preflight"])

    def test_forged_plan_and_replay_rejected(self):
        p = self.api.prefab_plan(MODEL, TARGET)
        self.assertNotIn("ticket", p)
        with self.assertRaises(WorkspaceError):
            self.api.prefab_create(dict(p, box_collider=True), confirm=True)
        with self.assertRaises(WorkspaceError):
            self.api.prefab_create(p, confirm=True)
        self.assertFalse(self.writes.called)

    def test_confirmed_scoped_create_once_and_source_unchanged(self):
        p = self.api.prefab_plan(MODEL, TARGET, variant=True, box_collider=True)
        self.assertTrue(p["can_apply"])
        before = self.files.copy()
        out = self.api.prefab_create(p, confirm=True)
        self.assertEqual(out["kind"], "Variant")
        self.assertEqual(out["effect"], "created")
        self.assertEqual({k: self.files[k] for k in before}, before)
        with self.assertRaises(WorkspaceError):
            self.api.prefab_create(p, confirm=True)
        self.assertEqual(self.calls, ["preflight", "create"])
        self.writes.assert_called_once()

    def test_incomplete_collider_or_lod_receipt_is_not_success(self):
        for payload in (dict(box_collider=1), dict(lod_count=0), dict(lod_count=2.0)):
            self.setUp()
            p = self.api.prefab_plan(MODEL, TARGET, box_collider=True, lod_group=True)
            self.mutate = lambda d: d.update(payload)
            with self.subTest(payload=payload), self.assertRaises(WorkspaceError):
                self.api.prefab_create(p, confirm=True)
            self.assertEqual(self.calls, ["preflight", "create"])

    def test_uncertain_restore_or_hash_is_not_success_and_never_replayed(self):
        for payload in (dict(restored=False), dict(target_sha256="0" * 64), dict(target_guid=GUID),
                        dict(plan_id="wrong"), dict(target=PREFAB)):
            self.setUp()
            p = self.api.prefab_plan(MODEL, TARGET)
            self.mutate = lambda d: d.update(payload)
            with self.subTest(payload=payload), self.assertRaises(WorkspaceError):
                self.api.prefab_create(p, confirm=True)
            with self.assertRaises(WorkspaceError):
                self.api.prefab_create(p, confirm=True)
            self.assertEqual(self.calls, ["preflight", "create"])
