"""Bounded scene queries for the ProjectFilesScene Unity Editor tool."""

import json
import math

from project_scopes import normalize_rel_path, scope_root_key
from workspace import WorkspaceError


HELP = """ProjectFilesScene.cs | active scene | no scene edits
unity.scene_query([{"name":"Lamp","fields":["position","bounds"]},{"parent":"Map","prefix":"Tree","active":False}])
Pass 1..12 filters. Combine name, path (exact hierarchy), id, prefix, component, parent (direct parent path),
active (in hierarchy), visible (enabled Renderer, active and not forced off), near=[x,y,z] with radius.
limit=30 (max 200), offset=0. Each result has matched, truncated, objects. Use refresh=True after hidden edits.
Fields: parent,position,rotation,scale,children,components,prefab,colliders,renderer,materials,bounds.
unity.find(target) accepts name, path or id. unity.references(target, 'in' or 'out', component='') for serialized
MonoBehaviour links. Use the source component name to avoid scanning all scripts on first lookup.
unity.check_scene([{"name":"Lamp","count":1}]) checks counts. unity.test_scenario(name,capture=False,
project='',require_play=False) checks ProjectFiles.json conditions without switching modes. Inspect coverage,
skipped_play_checks and snapshot_count. require_play=True requires Play and explicit play_checks.
unity.capture_views(unity.camera_plan(target, ['auto','iso'])) returns inline images. Up to 6 poses
using auto, iso, front, back, left, right, top. Or pass explicit view_position/view_target arrays.
Missing plugin: use unity.inspect_scene(queries=[...]) instead."""

FIELDS = {"parent", "position", "rotation", "scale", "children", "components",
          "prefab", "colliders", "renderer", "materials", "bounds", "views"}
TEXT_KEYS = {"name", "prefix", "component", "parent", "path", "key", "source_component"}
KEYS = TEXT_KEYS | {"active", "id", "fields", "limit", "offset", "links", "near", "radius", "visible", "margin"}
ANGLES = {"front": (0, 0, -1), "back": (0, 0, 1), "left": (-1, 0, 0), "right": (1, 0, 0),
          "top": (0, 1, -0.001), "iso": (1, .65, -1)}


def vector(values):
    if not isinstance(values, (tuple, list)) or len(values) != 3 or not all(
            type(n) in (float, int) and abs(n) <= 1e8 for n in values):
        raise ValueError("Expected three finite coordinates.")
    return list(values)


def selector(target):
    if type(target) is int:
        return {"id": target}
    if isinstance(target, str) and target:
        return {"path" if "/" in target else "name": target}
    raise ValueError("Expected an object name, hierarchy path or instance id.")


def validate(queries):
    if not isinstance(queries, (tuple, list)) or not 1 <= len(queries) <= 12:
        raise ValueError("Pass 1..12 scene queries.")
    for q in queries:
        if not isinstance(q, dict) or set(q) - KEYS:
            raise ValueError("Allowed scene keys: " + ", ".join(sorted(KEYS)))
        for key in TEXT_KEYS.intersection(q):
            if not isinstance(q[key], str) or len(q[key]) > 512:
                raise ValueError("Invalid scene filter: " + key)
        if "margin" in q and not (type(q["margin"]) in (int, float) and 1 <= q["margin"] <= 5):
            raise ValueError("Use a camera margin from 1 to 5.")
        if "visible" in q and type(q["visible"]) is not bool:
            raise ValueError("visible must be a bool.")
        if "active" in q and type(q["active"]) is not bool:
            raise ValueError("active must be a bool.")
        if "links" in q and q["links"] not in ("in", "out"):
            raise ValueError("links must be in or out.")
        fields = q.get("fields", [])
        if not isinstance(fields, (list, tuple)) or len(fields) > len(FIELDS) or set(fields) - FIELDS:
            raise ValueError("Allowed fields: " + ", ".join(sorted(FIELDS)))
        for field, low, high in (("limit", 1, 200), ("offset", 0, 1000000), ("id", -2**31, 2**31-1)):
            if field in q and not (type(q[field]) is int and low <= q[field] <= high):
                raise ValueError("Invalid " + field)
        if "near" in q or "radius" in q:
            vector(q.get("near"))
            if type(q.get("radius")) not in (int, float) or not 0 <= q["radius"] <= 1e8:
                raise ValueError("near requires a nonnegative radius.")


class SceneError(WorkspaceError):
    """Only locally determined diagnostics are exposed for scenario failures."""

    def __init__(self, code):
        self.code = code
        super().__init__(code + ": " + {
            "UNITY_SCENE_RESPONSE_INVALID": "Invalid scene response. Check the ProjectFilesScene plugin.",
            "UNITY_SCENARIO_CONTEXT_CHANGED": "Check the selected project, scene, scope and Play Mode.",
        }[code])


def _encode(queries, assets, scene, refresh):
    request = {"queries": queries, "refresh": refresh, "assets": assets}
    if scene is not None:
        request["scene"] = scene
    return json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _fits(encoded):
    # The C# plugin bounds String.Length (UTF-16 code units), not code points.
    return len(encoded.encode("utf-16-le")) <= 64000


def _read_snapshot(call, encoded, size, *, scenario=False):
    response = call("execute_custom_tool", {"tool_name": "project_files_scene",
                                            "parameters": {"request": encoded}})
    if not _valid_row(response) or response.get("success") is not True:
        if scenario:
            raise SceneError("UNITY_SCENE_RESPONSE_INVALID")
        detail = str(response.get("message", "")) if isinstance(response, dict) else ""
        raise WorkspaceError(f"ProjectFilesScene: {detail[:300]}. Check the Editor plugin or use unity.inspect_scene.")
    data = response.get("data")
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or not isinstance(data.get("results"), list) or len(data["results"]) != size
            or not isinstance(data.get("scene"), str)):
        raise SceneError("UNITY_SCENE_RESPONSE_INVALID")
    return data


def scene_query(call, ws, queries, refresh):
    if isinstance(queries, dict):
        queries = [queries]
    validate(queries)
    if not isinstance(refresh, bool):
        raise ValueError("refresh must be a bool.")
    scope = ws.active_scope()
    expected = scope.unity_scenes[0] if len(scope.unity_scenes) == 1 else None
    encoded = _encode(queries, (ws.root / "Assets").as_posix(), expected, refresh)
    if not _fits(encoded):
        raise ValueError("Split scene queries exceeding 32000 characters.")
    data = _read_snapshot(call, encoded, len(queries))
    scene = data["scene"]
    if (not scene and scope.unity_scenes) or scope.is_file_excluded(scene.casefold()):
        raise WorkspaceError("Active scene is outside this project's scope.")
    return data


def camera_plan(bounds, views, margin, candidates=()):
    if not bounds:
        raise ValueError("Target has no renderer bounds. Provide explicit camera poses.")
    if not isinstance(views, (tuple, list)) or not 1 <= len(views) <= 6:
        raise ValueError("Provide 1..6 view names.")
    if type(margin) not in (float, int) or not 1 <= margin <= 5:
        raise ValueError("Use a camera margin from 1 to 5.")
    center = vector(bounds["center"])
    # Positioned Unity MCP cameras have a 60 degree vertical field of view.
    distance = max(1.0, math.hypot(*vector(bounds["size"])) * margin)
    poses = []
    auto = iter(candidates)
    for name in views:
        if name == "auto":
            best = next(auto, None)
            if not best:
                raise ValueError("Automatic viewpoints require a current ProjectFilesScene plugin.")
            poses.append({"name": "auto" if not best["blocked"] else "auto (possible obstruction)",
                          "view_position": vector(best["position"]), "view_target": center})
            continue
        if name not in ANGLES:
            raise ValueError("Views: " + ", ".join(ANGLES))
        axis = ANGLES[name]
        position = [round(c + d * distance / math.hypot(*axis), 4) for c, d in zip(center, axis)]
        poses.append({"name": name, "view_position": position, "view_target": center})
    return poses


def check_queries(checks):
    """Validate one v1 check group before dispatch. Do not assume count_only support."""
    if not isinstance(checks, (list, tuple)) or not 1 <= len(checks) <= 12:
        raise ValueError("Use 1..12 checks, each with filters and expected count.")
    queries = []
    for check in checks:
        if not isinstance(check, dict) or type(check.get("count")) is not int or check["count"] < 0:
            raise ValueError("Every scene check needs a nonnegative count.")
        if "links" in check or "offset" in check:
            raise ValueError("check_scene counts matching objects, not pages or links.")
        q = {k: v for k, v in check.items() if k != "count"}
        queries.append({**q, "limit": 1, "fields": []})
    validate(queries)
    return queries


def _valid_row(row):
    return (isinstance(row, dict) and row.get("success", True) is True and not row.get("error")
            and all(row.get(k, False) is False for k in ("isError", "is_error", "stale", "is_stale", "isStale")))


def check_results(checks, data):
    groups = data.get("results")
    if not isinstance(groups, list) or len(groups) != len(checks):
        raise SceneError("UNITY_SCENE_RESPONSE_INVALID")
    report = []
    for check, group in zip(checks, groups):
        if not _valid_row(group) or type(group.get("matched")) is not int or group["matched"] < 0:
            raise SceneError("UNITY_SCENE_RESPONSE_INVALID")
        actual = group["matched"]
        expected = check["count"]
        report.append({"key": check.get("key"), "expected": expected, "actual": actual,
                       "passed": actual == expected})
    return {"passed": all(r["passed"] for r in report), "scene": data["scene"],
            "playing": data.get("playing"), "checks": report}


def _pack(queries, base_count, assets, scene):
    """Prefer one request. In split mode leave Play-only pages skippable."""
    if len(queries) <= 12:
        encoded = _encode(queries, assets, scene, False)
        if _fits(encoded):
            return [(queries, encoded)]
    batches = []
    for group in (queries[:base_count], queries[base_count:]):
        while group:
            for size in range(min(len(group), 12), 0, -1):
                page = group[:size]
                encoded = _encode(page, assets, scene, False)
                if _fits(encoded):
                    batches.append((page, encoded))
                    group = group[size:]
                    break
            else:
                raise ValueError("Split scene queries exceeding 32000 characters.")
    return batches


def _snapshot_context(data, root, scene):
    # Version 1 enforces assets and scene on the request. Newer metadata, if
    # supplied, must agree. Generation changes on every Play index rebuild.
    if not _valid_row(data):
        raise SceneError("UNITY_SCENE_RESPONSE_INVALID")
    if data["scene"] != scene:
        raise SceneError("UNITY_SCENARIO_CONTEXT_CHANGED")
    for key, expected in (("assets", root / "Assets"), ("projectRoot", root), ("project_root", root)):
        if key in data and (not isinstance(data[key], str) or scope_root_key(data[key]) != scope_root_key(expected)):
            raise SceneError("UNITY_SCENARIO_CONTEXT_CHANGED")
    instance = data.get("instance_id", data.get("instanceId"))
    if (instance is not None and (not isinstance(instance, str) or not instance.strip())
            or data.get("instanceId", instance) != instance):
        raise SceneError("UNITY_SCENE_RESPONSE_INVALID")
    playing = data.get("playing")
    if (type(playing) is not bool or data.get("is_playing", playing) is not playing
            or data.get("is_changing", False) is not False):
        playing = None
    return playing, instance


def run_scenario(call, ws, name, spec, *, require_play=False, observe=None):
    """Evaluate counters only. Never query another mode, switch scenes, or infer Play."""
    if not isinstance(name, str) or not isinstance(spec, dict) or type(require_play) is not bool:
        raise ValueError("Use a scenario name, checks and a boolean require_play flag.")
    scene = spec.get("scene")
    if (not isinstance(scene, str) or normalize_rel_path(scene) != scene or not scene.casefold().endswith(".unity")
            or any(p.endswith((" ", ".")) or "\0" in p for p in scene.split("/"))):
        raise ValueError("Use a project-relative .unity scenario scene.")
    base, play = spec.get("checks"), spec.get("play_checks", [])
    if (not isinstance(base, (tuple, list)) or not base or not isinstance(play, (tuple, list))
            or len(base) + len(play) > 24):
        raise ValueError("Use 1..24 scenario checks including at least one base check.")
    checks = [*base, *play]
    queries = []
    for start in range(0, len(checks), 12):
        queries.extend(check_queries(checks[start:start + 12]))
    # Display keys are optional and may repeat. Use positions as wire keys,
    # not as a user-visible replacement for the original labels.
    for index, query in enumerate(queries):
        query["key"] = str(index)
    root = ws.root
    pages = _pack(queries, len(base), (root / "Assets").as_posix(), scene)

    def check_scope():
        if ws.root != root or ws.active_scope().is_file_excluded(scene.casefold()):
            raise SceneError("UNITY_SCENARIO_CONTEXT_CHANGED")

    rows, context, snapshots = [], None, 0
    for page, encoded in pages:
        start = len(rows)
        if start >= len(base) and context[0] is not True:
            break
        check_scope()
        data = _read_snapshot(call, encoded, len(page), scenario=True)
        snapshots += 1
        check_scope()
        current = _snapshot_context(data, root, scene)
        if context is not None and current != context:
            raise SceneError("UNITY_SCENARIO_CONTEXT_CHANGED")
        context = current
        for query, group in zip(page, data["results"]):
            if not isinstance(group, dict) or group.get("key") not in (None, query["key"]):
                raise SceneError("UNITY_SCENE_RESPONSE_INVALID")
        subset = checks[start:start + len(page)]
        rows.extend(check_results(subset, data)["checks"])
        if observe is not None:
            observe(subset, data)

    playing = context[0]
    if playing is not True:
        rows = rows[:len(base)]
    skipped = len(checks) - len(rows)
    required_missing = require_play and (playing is not True or not play)
    partial = bool(skipped or required_missing or playing is None)
    report = {
        "scenario": name, "scene": scene, "playing": playing, "checks": rows,
        "passed": not required_missing and all(r["passed"] for r in rows),
        "coverage": "partial" if partial else "complete",
        "checked": len(rows), "expected_checks": len(checks), "skipped": skipped,
        "snapshot_count": snapshots, "single_snapshot": snapshots == 1,
    }
    if skipped:
        report["skipped_play_checks"] = skipped
    if partial:
        report["code"] = "UNITY_PLAY_REQUIRED" if required_missing else "UNITY_SCENARIO_PARTIAL"
    return report
