"""Validation and Unity C# 6 snippets for a single Blender FBX transfer."""

import json
import re
from pathlib import Path

from blender_bridge import CAPABILITY_TTL_SECONDS
from workspace import WorkspaceError


# Keep this identical across calls so Unity can reuse the compiled snippet.
SCENE_INFO = """// MCP inspection
var scene = UnityEngine.SceneManagement.SceneManager.GetActiveScene();
return new {
    assets = UnityEngine.Application.dataPath,
    scenePath = scene.path, sceneHandle = scene.handle,
    ready = scene.IsValid() && scene.isLoaded &&
        !UnityEditor.EditorApplication.isPlayingOrWillChangePlaymode &&
        !UnityEditor.EditorApplication.isCompiling &&
        UnityEditor.SceneManagement.PrefabStageUtility.GetCurrentPrefabStage() == null
};"""


def validate_transfer(object_names, asset_path, position, name, apply_modifiers):
    if (not isinstance(object_names, (list, tuple)) or not 1 <= len(object_names) <= 256
            or not all(isinstance(n, str) and n.strip() and len(n) <= 256 for n in object_names)):
        raise ValueError("Pass 1..256 explicit Blender object names. Their children are included.")
    if not isinstance(asset_path, str):
        raise TypeError("asset_path must be a project-relative FBX path.")
    path = asset_path.replace("\\", "/")
    if (not path.startswith("Assets/") or not path.lower().endswith(".fbx")
            or any(not part or part.startswith(".") or part.endswith("~") for part in path.split("/"))):
        raise ValueError("Use a new FBX file under Assets/, e.g. Assets/Models/Lamp.fbx.")
    if (not isinstance(position, (tuple, list)) or len(position) != 3
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not -1e30 <= v <= 1e30
                   for v in position)):
        raise ValueError("position must contain three finite Unity world coordinates.")
    if not isinstance(apply_modifiers, bool):
        raise TypeError("apply_modifiers must be a bool.")
    if name == "":
        name = Path(path).stem
    if (not isinstance(name, str) or not name.strip() or len(name) > 200
            or any(c in name for c in "/\\") or not name.isprintable()):
        raise ValueError("name must be a printable Unity object name without path separators.")
    return path, name


def unity_result(reply, stage):
    """Unwrap both object and JSON-string results of execute_code."""
    if isinstance(reply, dict) and reply.get("success") is not False:
        node = reply.get("data", reply)
        result = node.get("result", node) if isinstance(node, dict) else None
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                pass
        if isinstance(result, dict) and not result.get("error"):
            return result
        reply = result
    raise WorkspaceError(f"Unity {stage} failed: {str(reply)[:600]}")


def check_scene(ws, scene, asset_path):
    if scene.get("ready") is not True or type(scene.get("sceneHandle")) is not int:
        raise WorkspaceError("Open a normal scene in Unity Edit Mode and wait for compilation to finish.")
    if Path(str(scene.get("assets") or "")) != ws.root / "Assets":
        raise WorkspaceError("The active Unity Editor project does not match the selected workspace.")
    scene_path = scene.get("scenePath")
    scope = ws.active_scope()
    if (not isinstance(scene_path, str) or (not scene_path and scope.unity_scenes)
            or scope.is_file_excluded(scene_path.casefold()) or scope.is_file_excluded(asset_path.casefold())):
        raise WorkspaceError("Active scene or FBX path is outside the configured project scope.")


def _export_evidence(capabilities, probe, timed_out):
    """Only consume a trusted, current-generation B01 report. Never invoke export_scene."""
    if not probe:
        return {"status": "unknown", "reason_code": "not_checked"}
    if timed_out:
        return {"status": "unknown", "reason_code": "PROBE_TIMEOUT"}
    if not isinstance(capabilities, dict) or capabilities.get("configured") is not True:
        return {"status": "unknown", "reason_code": "metadata_unverified"}
    if capabilities.get("reachable") is not True:
        return {"status": "unknown", "reason_code": "unreachable"}
    commands = capabilities.get("commands")
    row = commands.get("export_scene") if isinstance(commands, dict) else None
    if isinstance(row, dict) and type(capabilities.get("generation")) is int:
        status, reason, age = row.get("status"), row.get("reason_code"), row.get("age_ms")
        if status != "unknown" and (type(age) is not int or not 0 <= age < CAPABILITY_TTL_SECONDS * 1000):
            return {"status": "unknown", "reason_code": "metadata_unverified"}
        if (status, reason) in (("observed_ok", "command_succeeded"), ("advertised", "manifest"),
                                ("unavailable", "unsupported_command"), ("unknown", "not_advertised")):
            return {"status": status, "reason_code": reason}
    return {"status": "unknown", "reason_code": "metadata_unverified"}


def _object_evidence(names, snapshot):
    """Use the bounded B01 projection, not a count or an assumed complete scene."""
    if not isinstance(snapshot, dict) or snapshot.get("truncated") is not False:
        return "unknown"
    rows, missing = snapshot.get("objects"), snapshot.get("missing")
    if (not isinstance(rows, list) or not isinstance(missing, list)
            or snapshot.get("unknown_names") != [] or snapshot.get("truncated_reason")
            or snapshot.get("error") or snapshot.get("success", True) is not True):
        return "unknown"
    found = {row["name"] for row in rows if isinstance(row, dict) and isinstance(row.get("name"), str)}
    if any(name in missing and name not in found for name in names):
        return "missing"
    return "present" if not missing and set(names) <= found else "unknown"


def _observation_state(node):
    """Check one known envelope only; game object fields are not status sources."""
    if (not isinstance(node, dict) or any(k in node for k in ("content", "structured_content", "structuredContent"))
            or any(node.get(k, False) is not False for k in ("truncated", "structured_truncated", "partial", "has_more"))
            or node.get("truncated_reason") not in (None, "") or node.get("complete", True) is not True):
        return None
    positives = ("success", "ok", "operation_ok", "callSucceeded", "executed", "body_dispatched")
    if (node.get("error") or node.get("status") in ("failed", "failure", "error")
            or any(node.get(key) is False for key in positives)
            or node.get("isError") is True or node.get("is_error") is True):
        return False
    if (node.get("status", "ok") not in ("ok", "success", "completed")
            or any(node.get(key, True) is not True for key in positives)
            or node.get("isError", False) is not False or node.get("is_error", False) is not False):
        return None
    return True


def _scene_observed(scene):
    return _observation_state(scene) is True and "data" not in scene and "result" not in scene


def _scene_evidence(ws, scene, path, expected):
    """Only a fresh SCENE_INFO observation may establish readiness; no fallback C#."""
    if not _scene_observed(scene):
        return "unknown"
    if scene.get("ready") is False:
        return "not_ready"
    if (scene.get("ready") is not True or type(scene.get("sceneHandle")) is not int
            or not isinstance(scene.get("assets"), str) or not isinstance(scene.get("scenePath"), str)):
        return "unknown"
    scene_path = scene["scenePath"]
    if scene_path and (not scene_path.startswith("Assets/") or not scene_path.lower().endswith(".unity")
                       or "\\" in scene_path or any(p in ("", ".", "..") for p in scene_path.split("/"))):
        return "denied"
    try:
        check_scene(ws, scene, path)
        if scene_path:
            ws._target(scene_path, missing_leaf=True, allow_missing_parents=True)
    except (OSError, WorkspaceError):
        return "denied"
    if expected is not None:
        if (not _scene_observed(expected) or expected.get("ready") is not True
                or type(expected.get("sceneHandle")) is not int):
            return "unknown"
        if any(scene[key] != expected.get(key) for key in ("assets", "scenePath", "sceneHandle")):
            return "changed"
    return "ready" if scene_path else "unknown"


def plan_transfer(ws, object_names, asset_path, position=(0, 0, 0), name="", apply_modifiers=True, *,
                  configured, writable, dry_run, profile="legacy", probe=True, check_objects=True,
                  capabilities=None, snapshot=None, scene=None, probe_timeout=False, expected_scene=None):
    """Inspect one explicitly resolved route. No dispatch, writes, receipts or permission grants.

    The adapter resolves project aliases and passes effective bridge + workspace policy.
    Supply only trusted observations, not sandbox arguments. Recheck before each effect;
    this plan is neither a reservation nor a substitute for exclusive publication.
    """
    for flag in (configured, writable, dry_run, probe, check_objects, probe_timeout):
        if type(flag) is not bool:
            raise TypeError("Transfer policy and probe flags must be bools.")
    if profile not in ("legacy", "verified"):
        raise ValueError("Use the legacy or verified FBX profile.")
    path, _ = validate_transfer(object_names, asset_path, position, name, apply_modifiers)
    result = dict(phase="preflight", decision="blocked", route="blender.to_unity", asset_path=path,
                  permission="read_only" if not writable else "dry_run" if dry_run else "allowed",
                  destination="not_checked", scene="not_checked", objects="not_checked",
                  export=_export_evidence(None, False, False), effects="none")

    def blocked(reason):
        return {**result, "reason_code": reason}

    if not configured or ws is None:
        return blocked("ROUTE_UNAVAILABLE")
    if not writable or dry_run:
        return blocked("READ_ONLY" if not writable else "DRY_RUN")
    try:
        ws._directory("Assets")
        # exists() deliberately hides some denied paths. Check both targets through
        # the workspace validator instead, without materializing missing parents.
        for target, conflict in ((path, "existing"), (path + ".meta", "orphan_meta")):
            if ws.active_scope().is_file_excluded(target.casefold()):
                return blocked("DESTINATION_DENIED")
            _, info = ws._target(target, missing_leaf=True, allow_missing_parents=True)
            if info is not None:
                result["destination"] = conflict
                return blocked("DESTINATION_EXISTS" if conflict == "existing" else "ORPHAN_META")
    except (OSError, WorkspaceError):
        return blocked("DESTINATION_DENIED")
    result["destination"] = "new"
    if profile == "verified":
        from verified_transfer import VERIFIED_TRANSFER_LIVE
        result.update(profile="verified", requires_report=True, restore_proof="not_checked")
        if not VERIFIED_TRANSFER_LIVE:
            return blocked("EXPORT_PROFILE_NOT_VALIDATED")
    result["scene"] = _scene_evidence(ws, scene, path, expected_scene)
    if result["scene"] in ("not_ready", "denied", "changed"):
        return blocked("SCENE_" + result["scene"].upper())
    if probe and not probe_timeout and isinstance(capabilities, dict) and capabilities.get("configured") is False:
        return blocked("ROUTE_UNAVAILABLE")
    result["export"] = _export_evidence(capabilities, probe, probe_timeout)
    if result["export"]["status"] == "unavailable":
        return blocked("EXPORT_UNAVAILABLE")
    if check_objects:
        result["objects"] = _object_evidence(object_names, snapshot)
        if result["objects"] == "missing":
            return blocked("OBJECTS_MISSING")
    ready = (result["scene"] == "ready" and result["objects"] == "present"
             and result["export"]["status"] == "observed_ok")
    # Neither a prior native export nor metadata proves the separate fixed workflow.
    if profile == "verified":
        result["export"] = {"status": "unknown", "reason_code": "transaction_required"}
        ready = False
    result["decision"] = "ready" if ready else "review"
    return result


def placement_evidence(reply):
    """Read the known placement_code reply, not a general user-supplied C# result."""
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Ambiguous placement evidence.")
        return fields

    unknown = dict(errors=("PLACEMENT_UNKNOWN",))
    failed = dict(operation_ok=False, errors=("PLACEMENT_FAILED",))
    node = reply
    for key in ("data", "result", None):
        if isinstance(node, str):
            try:
                node = json.loads(node, object_pairs_hook=unique_fields)
            except (ValueError, RecursionError):
                return unknown
        state = _observation_state(node)
        if state is None:
            return unknown
        if state is False or any(node.get(k) is False for k in ("exported", "published", "imported")):
            return failed
        if any(node.get(k, True) is not True for k in ("exported", "published", "imported")):
            return unknown
        # Only data -> result, either wrapper alone, or a bare receipt. A leaf
        # with another response branch is ambiguous; never mine that branch.
        if key is not None and key in node:
            if ("data" in node and "result" in node) or any(k in node for k in ("placed", "created", "imported")):
                return unknown
            node = node[key]
    if "data" in node or "result" in node:
        return unknown
    if node.get("placed") is False:
        return dict(failed, imported=node.get("imported"), placed=False)
    if node.get("placed") is not True or type(node.get("created")) is not bool:
        return unknown
    # In placement_code both the new and existing instance branches follow ImportAsset + LoadAssetAtPath.
    return dict(imported=True, placed=True, created=node["created"])


def transfer_report(asset_path, *, exported=None, published=None, imported=None, placed=None,
                    created=None, operation_ok=None, verification="not_requested", errors=(), warnings=()):
    """Opt-in report for one transfer. None means unconfirmed, never permission to retry."""
    stages = dict(exported=exported, published=published, imported=imported, placed=placed)
    if any(value is not None and type(value) is not bool for value in (*stages.values(), created, operation_ok)):
        raise TypeError("Transfer evidence must be bool or None.")
    if verification not in ("not_requested", "incomplete", "failed", "passed"):
        raise ValueError("Invalid verification status.")
    phase = "preflight"
    previous = True
    for stage, observed in stages.items():
        if observed is True:
            if previous is not True:
                raise ValueError("Confirmed transfer phases must form a contiguous sequence.")
            phase = stage
        previous = observed
    if placed is not True and (created is not None or verification in ("failed", "passed") or operation_ok is True):
        raise ValueError("Placement must be confirmed before reporting creation, success or verification.")
    if placed is True:
        if operation_ok is False:
            raise ValueError("Placement and operation evidence disagree.")
        operation_ok = True
    elif False in stages.values():
        operation_ok = False
    for diagnostics in (errors, warnings):
        if not isinstance(diagnostics, (tuple, list)) or not all(
                isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z_0-9]{0,63}", code) for code in diagnostics):
            raise ValueError("Use fixed diagnostic codes, not raw replies.")
    verified = {"passed": True, "failed": False}.get(verification)
    return dict(schema_version=1, asset_path=asset_path, phase="verified" if verified else phase, **stages,
                created=created, scene_saved=False, operation_ok=operation_ok, verification=verification,
                verified=verified, errors=list(errors), warnings=list(warnings))


def placement_code(scene, path, name, position):
    quote = json.dumps
    coords = ", ".join(f"{float(v):.9g}f" for v in position)
    # Check again after export. A user may have changed the active scene in the meantime.
    return f"""var scene = UnityEngine.SceneManagement.SceneManager.GetActiveScene();
string assetPath = {quote(path)};
string objectName = {quote(name)};
if (!scene.IsValid() || !scene.isLoaded || scene.handle != {scene["sceneHandle"]} ||
    scene.path != {quote(scene["scenePath"])} ||
    UnityEngine.Application.dataPath != {quote(scene["assets"])} ||
    UnityEditor.EditorApplication.isPlayingOrWillChangePlaymode ||
    UnityEditor.EditorApplication.isCompiling ||
    UnityEditor.SceneManagement.PrefabStageUtility.GetCurrentPrefabStage() != null)
    return new {{ error = "Unity project, scene or editor state changed" }};
UnityEditor.AssetDatabase.ImportAsset(assetPath, UnityEditor.ImportAssetOptions.ForceSynchronousImport);
var model = UnityEditor.AssetDatabase.LoadAssetAtPath<UnityEngine.GameObject>(assetPath);
if (model == null) return new {{ error = "FBX could not be loaded" }};
foreach (var root in scene.GetRootGameObjects()) {{
    if (root.name == objectName &&
        UnityEditor.PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(root) == assetPath)
        return new {{ placed = true, created = false, name = root.name, scene = scene.path }};
}}
var obj = UnityEditor.PrefabUtility.InstantiatePrefab(model, scene) as UnityEngine.GameObject;
if (obj == null) return new {{ error = "FBX could not be instantiated" }};
UnityEditor.Undo.RegisterCreatedObjectUndo(obj, "Place " + objectName);
obj.name = objectName;
obj.transform.position = new UnityEngine.Vector3({coords});
UnityEditor.PrefabUtility.RecordPrefabInstancePropertyModifications(obj);
UnityEditor.PrefabUtility.RecordPrefabInstancePropertyModifications(obj.transform);
UnityEditor.SceneManagement.EditorSceneManager.MarkSceneDirty(scene);
UnityEditor.SceneView.RepaintAll();
return new {{ placed = true, created = true, name = obj.name, scene = scene.path,
              renderers = obj.GetComponentsInChildren<UnityEngine.Renderer>(true).Length }};"""
