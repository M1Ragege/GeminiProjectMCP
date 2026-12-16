"""Strict opt-in static FBX transfer. No callers' code, no retries, no saved scenes."""

import json
import math
import os
import re
import secrets

from _verified_fbx import transaction
from blender_bridge import _native_export_matches
import outcomes
from workspace import FILE_LIMIT


# Change only after isolated end-to-end editor qualification, never via a script argument.
VERIFIED_TRANSFER_LIVE = False

_DIGEST = re.compile(r"[a-f0-9]{64}")
ASSET_ONLY_STAGE = "Assets/ProjectFilesStaging"
ASSET_ONLY_FILE_LIMIT = 8 * 1024 * 1024
ASSET_ONLY_PATH = re.compile(r"Assets/ProjectFilesStaging/PF_[A-Za-z0-9_-]{1,61}\.fbx")


def _unique(items):
    value = dict(items)
    if len(items) != len(value):
        raise ValueError("Duplicate transfer fields.")
    return value


def _hash(value):
    return type(value) is str and bool(_DIGEST.fullmatch(value))


def _vector(value):
    return (type(value) is list and len(value) == 3 and
            all(type(v) in (int, float) and -1e15 < v < 1e15 for v in value))


def _count(value, minimum=0, maximum=1_000_000):
    return type(value) is int and minimum <= value <= maximum


def _positive(value):
    return type(value) in (float, int) and 0 < value < 1e12


def _snapshot(value, *, asset_only=False):
    digests = {"context", "selection", "active"}
    if asset_only:
        digests.add("layer_objects")
    fields = digests | {"mode", "dirty"} if asset_only else digests | {"mode"}
    return (type(value) is dict and set(value) == fields and all(_hash(value[k]) for k in digests)
            and type(value["mode"]) is str and 1 <= len(value["mode"]) <= 40
            and (not asset_only or type(value["dirty"]) is bool))


def _metrics(value):
    return (type(value) is dict and set(value) == {
        "size_m", "origin_m", "offset_m", "unit_m", "meshes", "triangles", "slots", "packed_images", "normals"}
        and all(_vector(value[k]) for k in ("size_m", "origin_m", "offset_m"))
        and min(value["size_m"]) >= 0 and max(value["size_m"]) > 0 and _positive(value["unit_m"])
        # Fixed inventory requires nonempty meshes (>= 1 triangle apiece)
        # and walks at most 64 material nodes for each counted slot.
        and _count(value["meshes"], 1, 256) and _count(value["triangles"], value["meshes"], 500000)
        and _count(value["slots"], 0, 1024) and _count(value["packed_images"], 0, 64 * value["slots"])
        and value["normals"] is True)


class VerifiedTransfer:
    """Single-call evidence. Never hand the script a reusable receipt or authority."""

    def __init__(self, names, position, apply_modifiers, stop, *, asset_only=False):
        if len(set(names)) != len(names) or any(not n.isprintable() or len(n) > 200 for n in names):
            raise ValueError("Use unique printable Blender object names (max 200 chars each).")
        self.stop = stop
        self.asset_only = asset_only
        self.names = list(names)
        if asset_only and len(self.names) != 1:
            raise ValueError("Asset-only transfer requires exactly one named Mesh.")
        self.position = list(position)
        if not _vector(self.position):
            raise ValueError("verified position requires finite coordinates with absolute value below 1e15.")
        self.apply = apply_modifiers
        self.session = secrets.token_hex(16)
        self.restored = None
        self.source = self.destination = self.sha256 = None
        self.checks = []

    def bind(self, info, capabilities, blocked):
        state = capabilities()
        if (blocked is not False or not isinstance(info, dict)
                or type(info.get("protocol_version")) is not int or info["protocol_version"] != 14
                or info.get("addon_version") != [1, 8] or any(type(v) is not int for v in info["addon_version"])
                or not isinstance(info.get("capabilities"), list) or "execute_code" not in info["capabilities"]
                or not state.metadata_fresh or state.protocol_version != 14
                or state.report(["execute_code"])["commands"]["execute_code"]["status"]
                not in ("observed_ok", "advertised")):
            raise self.stop("EXPORT_PROOF_UNAVAILABLE", "Blender add-on 1.8 protocol 14 proof unavailable.")
        if not VERIFIED_TRANSFER_LIVE:
            raise self.stop("EXPORT_PROFILE_NOT_VALIDATED", "Verified export awaits isolated editor qualification.")
        self.capabilities, self.generation = capabilities, state.generation

    def _assert_current(self):
        state = self.capabilities()
        if (not state.metadata_fresh or state.protocol_version != 14
                or state.generation != self.generation):
            raise self.stop("EXPORT_CONTEXT_UNKNOWN", "Blender connection changed or expired.", unknown=True)

    def _run(self, action, execute, guard, **options):
        token = secrets.token_hex(16)
        if self.asset_only:
            options["asset_only"] = True
        code = transaction(action, token, session=self.session, **options)

        def check():
            guard()
            self._assert_current()

        check()
        raw = execute(code, guard=check)
        self._assert_current()
        unknown = self.stop("EXPORT_UNKNOWN", "Unconfirmed Blender transaction.", unknown=True)
        if (type(raw) is not dict or set(raw) != {"executed", "result"} or raw["executed"] is not True
                or type(raw["result"]) is not str or len(raw["result"]) > 80000):
            raise unknown
        try:
            body = json.loads(raw["result"], object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            raise unknown from None
        if (type(body) is not dict or set(body) != {"action", "token", "data"}
                or body["action"] != action or body["token"] != token or type(body["data"]) is not dict):
            raise unknown
        return body["data"]

    def export(self, staged, execute, guarded, check):
        pre = self._run("before", execute, guarded)
        if set(pre) != {"state"} or not _snapshot(pre["state"], asset_only=self.asset_only):
            raise self.stop("EXPORT_STATE_UNAVAILABLE", "Complete selection, mode and active object required.")
        before = pre["state"]
        if before["mode"] != "OBJECT":
            raise self.stop("EXPORT_OBJECT_MODE_REQUIRED", "Switch to Object Mode explicitly before export.")
        limit = ASSET_ONLY_FILE_LIMIT if self.asset_only else FILE_LIMIT
        body = self._run("export", execute, guarded, path=str(staged), names=self.names,
                         before=before, apply=self.apply, max_bytes=limit)
        if set(body) == {"error"}:
            if body["error"] in ("STATE_CHANGED", "DESTINATION_CHANGED", "UNSUPPORTED_SOURCE",
                                  "SINGLE_ACTIVE_MESH_REQUIRED"):
                raise self.stop("EXPORT_" + body["error"], "Static FBX preconditions failed.")
            if body["error"] == "RESTORE_UNVERIFIED":
                self.restored = False
                raise self.stop("EXPORT_RESTORE_UNVERIFIED", "Inspect Blender; restoration unconfirmed.", unknown=True)
            raise self.stop("EXPORT_UNKNOWN", "Inspect Blender and staging before retrying.", unknown=True)
        params = {"filepath": str(staged), "object_names": self.names}
        if (set(body) != {"receipt", "sha256", "before", "after", "metrics"}
                or not isinstance(body["receipt"], dict) or not _native_export_matches(body["receipt"], params)
                or body["receipt"]["path"] != str(staged) or len(body["receipt"]["exported"]) > 256
                or not _hash(body["sha256"]) or not _metrics(body["metrics"])
                or body["metrics"]["meshes"] > len(body["receipt"]["exported"])
                or body["receipt"]["bytes"] > limit):
            raise self.stop("EXPORT_UNKNOWN", "Invalid staged export proof.", unknown=True)
        self.source = body["metrics"]
        self.sha256 = body["sha256"]
        # A matching transaction-local finally block alone is insufficient.
        # Require a second fresh native response, same generation, process, scene and view layer.
        if (all(_snapshot(body[k], asset_only=self.asset_only) for k in ("before", "after"))
                and body["before"] == before and body["after"] == before):
            post = self._run("after", execute, check)
            self.restored = (set(post) == {"state"} and _snapshot(post["state"], asset_only=self.asset_only)
                             and post["state"] == before)
        else:
            self.restored = False
        return body["receipt"]

    def matches(self, ws, relative, current, consume):
        if self.restored is not True or not 0 < current.st_size <= FILE_LIMIT:
            return False
        consume(current.st_size)
        version = ws._read(relative, expected_size=current.st_size)
        return (os.path.samestat(current, version.info) and version.sha256 == self.sha256
                and version.raw.startswith(b"Kaydara FBX Binary  \x00\x1a\x00"))

    def asset_report(self, path, stages, *, inventory=None, error=None, uncertain=False):
        """Verify the exact imported model identity, never infer or perform placement."""
        unity = None
        if (self.restored is True and stages.get("published") is True and not error
                and isinstance(inventory, dict) and inventory.get("effect") == "none"
                and inventory.get("path") == path and inventory.get("sha256") == self.sha256
                and inventory.get("kind") == "Model" and _hash(inventory.get("meta_sha256"))
                and isinstance(inventory.get("guid"), str) and re.fullmatch("[a-f0-9]{32}", inventory["guid"])
                and inventory.get("coverage") == "imported_objects_only"
                and inventory.get("truncated") is False and inventory.get("skipped") == 0):
            rows = inventory.get("subassets")
            if (isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
                    and any(row.get("main") is True and row.get("type") == "GameObject" for row in rows)
                    and any(row.get("type") == "Mesh" for row in rows)):
                unity = {key: inventory[key] for key in ("path", "sha256", "meta_sha256", "guid", "kind")}
        imported = unity is not None
        state = "passed" if imported else "incomplete"
        outcomes.verify("blender.to_unity", state=state, required=True)
        phase = ("verified" if imported else "published" if stages.get("published") is True
                 else "exported" if stages.get("exported") is True else "preflight")
        warnings = ["UNITY_IMPORT_NOT_OBSERVED"] if phase == "published" and not error else []
        return {"schema_version": 1, "asset_path": path, "profile": "verified", "route": "asset_only",
                "phase": phase, "exported": stages.get("exported"), "published": stages.get("published"),
                "imported": True if imported else None, "placement": "not_requested", "placed": None,
                "created": None, "scene_saved": False, "prefab_saved": False,
                "operation_ok": True if imported else False if error and not uncertain else None,
                "verification": state, "verified": True if imported else None, "errors": [error] if error else [],
                "warnings": warnings, "restored": self.restored, "sha256": self.sha256,
                "blender": self.source, "unity": unity,
                "verification_scope": "staged_fbx_and_imported_model_identity",
                "visual": "not_run",
                "retry": ("none" if imported else "inspect_first" if uncertain or phase != "preflight"
                          else "after_fix")}

    def placement_code(self, scene, path, name):
        self.witness = secrets.token_hex(16)
        coords = ", ".join(f"{float(v):.9g}f" for v in self.position)
        return _placement(scene, path, name, coords, self.witness)

    def inspect_placement(self, placed, scene, path, label, evidence):
        expected = dict(placed=True, created=True, imported=True, scene=scene["scenePath"],
                        sceneHandle=scene["sceneHandle"], assets=scene["assets"], asset_path=path,
                        name=label, witness=self.witness)
        if (set(placed) != set(expected) | {"details"}
                or any(type(placed.get(k)) is not type(v) or placed.get(k) != v for k, v in expected.items())):
            raise self.stop("PLACEMENT_UNKNOWN", "Unconfirmed Unity receipt identity.", unknown=True)
        facts = placed["details"]
        if not _unity_facts(facts):
            raise self.stop("PLACEMENT_UNKNOWN", "Invalid Unity evidence.", unknown=True)
        self.destination = facts
        source = self.source

        def add(name, ok):
            self.checks.append({"name": name, "status": "unknown" if ok is None else "pass" if ok else "fail"})

        def near(x, y):
            return all(math.isclose(a, b, abs_tol=.002, rel_tol=.005) for a, b in zip(x, y))

        def axes(triple):
            return [triple[0], triple[2], triple[1]]

        add("position", near(facts["position"], self.position))
        add("model_prefab", facts["linked"])
        add("renderers", facts["visible"] > 0 and facts["meshes"] >= source["meshes"])
        add("size_xyz_m", near(facts["size_m"], axes(source["size_m"])))
        # FBX handedness can invert signs; do not claim a visual orientation check here.
        add("pivot_offset_magnitude", near(list(map(abs, facts["offset_m"])),
                                           list(map(abs, axes(source["offset_m"])))))
        add("normals_present", facts["with_normals"] == facts["meshes"] > 0)
        add("material_slots", facts["missing_materials"] == 0 and facts["slots"] >= source["slots"])
        add("packed_textures", None if source["packed_images"] and facts["textures"] > 0
            else source["packed_images"] == 0)
        passed = all(c["status"] == "pass" for c in self.checks)
        failed = any(c["status"] == "fail" for c in self.checks)
        evidence["verification"] = "passed" if passed else "failed" if failed else "incomplete"
        if not passed:
            evidence["warnings"] = ("TRANSFER_CHECK_FAILED" if failed else "TRANSFER_CHECK_INCOMPLETE",)

    def report(self, result):
        state = result["verification"]
        if state == "not_requested":
            result["verification"] = state = "incomplete"
        outcomes.verify("blender.to_unity", state=state, required=True)
        return {**result, "profile": "verified", "restored": self.restored, "sha256": self.sha256,
                "checks": self.checks, "blender": self.source, "unity": self.destination,
                "verification_scope": "static_geometry_and_bindings",
                "visual": "not_run", "prefab_saved": False, "retry": "none" if state == "passed" else "inspect_first"}


def _unity_facts(node):
    keys = {"position", "size_m", "offset_m", "guid", "instance_id", "linked", "import_scale", "renderers",
            "visible", "meshes", "with_normals", "slots", "missing_materials", "textures"}
    return (type(node) is dict and set(node) == keys and type(node["guid"]) is str
            and bool(re.fullmatch(r"[0-9a-fA-F]{32}", node["guid"])) and node["guid"] != "0" * 32
            and type(node["instance_id"]) is int and -(2**31) <= node["instance_id"] < 2**31
            and node["instance_id"] != 0
            and type(node["linked"]) is bool and _positive(node["import_scale"])
            and all(_vector(node[k]) for k in ("position", "size_m", "offset_m"))
            and min(node["size_m"]) >= 0 and all(_count(node[k]) for k in
                ("renderers", "visible", "meshes", "with_normals", "slots", "missing_materials", "textures"))
            # The fixed C# loop processes at most one mesh per renderer;
            # textures and missing materials are mutually exclusive per slot.
            and node["visible"] <= node["renderers"]
            and node["with_normals"] <= node["meshes"] <= node["renderers"]
            and node["missing_materials"] + node["textures"] <= node["slots"]
            and (node["renderers"] > 0 or node["slots"] == 0))


def _placement(scene, path, name, coords, witness):
    # Fixed C# 6 body. No selection, camera, material, importer or existing instance edits.
    quote = json.dumps
    return f"""var scene = UnityEngine.SceneManagement.SceneManager.GetActiveScene();
string assetPath = {quote(path)};
string objectName = {quote(name)};
string expectedRoot = {quote(scene['assets'])};
string expectedScene = {quote(scene['scenePath'])};
string witness = {quote(witness)};
int expectedHandle = {scene['sceneHandle']};
var requested = new UnityEngine.Vector3({coords});
""" + r"""
System.Func<bool> ready = () => scene.IsValid() && scene.isLoaded &&
    scene.handle == expectedHandle && scene.path == expectedScene &&
    UnityEngine.SceneManagement.SceneManager.GetActiveScene().handle == expectedHandle &&
    UnityEngine.Application.dataPath == expectedRoot &&
    !UnityEditor.EditorApplication.isPlayingOrWillChangePlaymode &&
    !UnityEditor.EditorApplication.isCompiling && !UnityEditor.EditorApplication.isUpdating &&
    UnityEditor.SceneManagement.PrefabStageUtility.GetCurrentPrefabStage() == null;
if (!ready()) return new { error = "Unity context changed" };
UnityEditor.AssetDatabase.ImportAsset(assetPath, UnityEditor.ImportAssetOptions.ForceSynchronousImport);
var model = UnityEditor.AssetDatabase.LoadAssetAtPath<UnityEngine.GameObject>(assetPath);
var importer = UnityEditor.AssetImporter.GetAtPath(assetPath) as UnityEditor.ModelImporter;
var guid = UnityEditor.AssetDatabase.AssetPathToGUID(assetPath);
if (!ready() || model == null || importer == null || string.IsNullOrEmpty(guid) ||
    UnityEditor.AssetDatabase.GUIDToAssetPath(guid) != assetPath ||
    UnityEditor.AssetDatabase.GetAssetPath(model) != assetPath)
    return new { error = "Model import unconfirmed" };
foreach (var root in scene.GetRootGameObjects())
    if (root.name == objectName) return new { imported = true, placed = false };
if (!ready()) return new { imported = true, placed = false };
var obj = UnityEditor.PrefabUtility.InstantiatePrefab(model, scene) as UnityEngine.GameObject;
if (obj == null) return new { imported = true, placed = false };
UnityEditor.Undo.RegisterCreatedObjectUndo(obj, "Place " + objectName);
obj.name = objectName;
obj.transform.position = requested;
UnityEditor.PrefabUtility.RecordPrefabInstancePropertyModifications(obj);
UnityEditor.PrefabUtility.RecordPrefabInstancePropertyModifications(obj.transform);
UnityEditor.SceneManagement.EditorSceneManager.MarkSceneDirty(scene);
var renderers = obj.GetComponentsInChildren<UnityEngine.Renderer>(true);
int visible = 0, slots = 0, textures = 0, missing = 0, normals = 0, meshes = 0;
var bounds = new UnityEngine.Bounds();
foreach (var renderer in renderers) {
    if (renderer.enabled && renderer.gameObject.activeInHierarchy) {
        if (visible == 0) bounds = renderer.bounds;
        else bounds.Encapsulate(renderer.bounds);
        visible++;
    }
    foreach (var mat in renderer.sharedMaterials) {
        slots++;
        if (mat == null || mat.shader == null || mat.shader.name == "Hidden/InternalErrorShader") missing++;
        else if (mat.mainTexture != null) textures++;
    }
    var filter = renderer.GetComponent<UnityEngine.MeshFilter>();
    if (filter != null && filter.sharedMesh != null && filter.sharedMesh.vertexCount > 0) {
        meshes++;
        if (filter.sharedMesh.HasVertexAttribute(UnityEngine.Rendering.VertexAttribute.Normal)) normals++;
    }
}
if (!ready() || obj.scene.handle != scene.handle || obj.name != objectName) return new { uncertain = true };
var pivot = obj.transform.position;
var delta = bounds.center - pivot;
var size = bounds.size;
return new { imported = true, placed = true, created = true, scene = scene.path, sceneHandle = scene.handle,
    assets = UnityEngine.Application.dataPath, asset_path = assetPath, name = obj.name, witness = witness,
    details = new { guid = guid, instance_id = obj.GetInstanceID(),
        linked = UnityEditor.PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(obj) == assetPath,
        import_scale = importer.globalScale, renderers = renderers.Length, visible = visible, meshes = meshes,
        with_normals = normals, slots = slots, missing_materials = missing, textures = textures,
        size_m = new float[] { size.x, size.y, size.z }, position = new float[] { pivot.x, pivot.y, pivot.z },
        offset_m = new float[] { delta.x, delta.y, delta.z } } };
"""
