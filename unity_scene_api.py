"""Bounded projections over the existing ProjectFilesScene v1 bridge; no C# eval.

Each public read observes exactly one active-scene snapshot. We never infer
"clear" from an absent field, a truncated result, or an older plug-in.
"""
from __future__ import annotations

import itertools
import json
import sys

from project_scopes import normalize_rel_path, scope_root_key
import scene_queries
from workspace import WorkspaceError

_FILTERS = {"id", "name", "path", "parent", "prefix", "component", "active", "visible", "near", "radius"}
_PARENT_FIELDS = ("parent", "parent_game_object_id")
_BASIC = _PARENT_FIELDS + ("children",)
_DETAIL = _BASIC + ("components", "position", "rotation", "scale", "bounds", "renderer", "colliders")
_INVALID = "UNITY_SCENE_RESPONSE_INVALID"
_CONTEXT = "UNITY_SCENE_CONTEXT_MISMATCH"


def _require(ok, code=_INVALID):
    if not ok:
        raise WorkspaceError(code + ": check project, scene and Editor plug-in; do not retry an uncertain edit.")


def _id(value):
    return type(value) is int and -2**31 <= value < 2**31 and value != 0


def _label(value, maximum=128):
    return (isinstance(value, str) and 0 < len(value) <= maximum and value.strip() == value
            and all(ord(c) >= 32 for c in value))


def _names(values):
    if (not isinstance(values, (list, tuple)) or len(values) > 12
            or not all(_label(v) for v in values) or len(set(values)) != len(values)):
        raise ValueError("Use up to 12 distinct non-empty names.")
    return list(values)


def _filters(value, limit, offset, *, cap=40):
    if value is None:
        value = {}
    if not isinstance(value, dict) or value.keys() - _FILTERS:
        raise ValueError("Filters: " + ", ".join(sorted(_FILTERS)))
    if type(limit) is not int or not 1 <= limit <= cap:
        raise ValueError(f"Use limit from 1 to {cap}.")
    if "id" in value and not _id(value["id"]):
        raise ValueError("A target must have a nonzero Int32 instance ID.")
    if any(not _label(value[key], 512) and not (key == "parent" and value[key] == "")
           for key in scene_queries.TEXT_KEYS.intersection(value)):
        raise ValueError("Invalid scene filter.")
    query = {**value, "limit": limit, "offset": offset}
    scene_queries.validate([query])
    return query


def _probe(target):
    return _filters(scene_queries.selector(target), 2, 0)


def _scene(ws, value):
    _require(isinstance(value, str) and value.startswith("Assets/") and value.endswith(".unity")
             and normalize_rel_path(value) == value and _label(value, 512)
             and not any(p.endswith((".", " ")) for p in value.split("/"))
             and not ws.active_scope().is_file_excluded(value.casefold()), _CONTEXT)
    return value


def _ok(row, *, page=False, allow_incomplete=False):
    # Only known envelope/record fields. Do not walk arbitrary serialized values.
    _require(isinstance(row, dict) and not row.get("error") and not row.get("errors")
             and all(row.get(k, True) is True for k in
                     ("ok", "success", "is_complete", "isComplete", "connected",
                      "is_connected", "isConnected", "callSucceeded"))
             and all(row.get(k, False) is False for k in
                     ("is_error", "isError", "stale", "is_stale", "isStale", "partial", "is_partial",
                      "isPartial", "structured_truncated", "structuredTruncated", "is_truncated",
                      "isTruncated", "pending", "cancelled", "canceled", "check_before_retry",
                      "timed_out", "timeout", "unknown"))
             and (page or row.get("truncated", False) is False)
             and (allow_incomplete or row.get("complete", True) is True))
    stale = row.get("staleness", {})
    status = row.get("status", "ok")
    _require(isinstance(stale, dict) and all(
        stale.get(k, False) is False for k in ("stale", "is_stale", "isStale")))
    _require(isinstance(status, str) and status.casefold() in ("ok", "success", "complete", "completed"))


def _unique(items):
    obj = dict(items)
    _require(len(items) == len(obj))
    return obj


def _decode_reply(raw):
    """Require the complete bridge envelope before decoding the custom result."""
    _ok(raw)
    _require(raw.get("tool", "execute_custom_tool") == "execute_custom_tool"
             and not raw.keys() & {"data", "result", "structuredContent"})
    content = raw.get("content", [])
    _require(isinstance(content, list) and len(content) <= 1)
    result = raw.get("structured_content")
    if content:
        block = content[0]
        _ok(block)
        _require(block.get("type") == "text" and isinstance(block.get("text"), str))
        try:
            parsed = json.loads(block["text"], object_pairs_hook=_unique)
            if result is not None:
                _require(json.dumps(result, sort_keys=True, allow_nan=False) ==
                         json.dumps(parsed, sort_keys=True, allow_nan=False))
            result = parsed
        except (TypeError, ValueError, RecursionError):
            _require(False)
    _ok(result)
    _require(result.get("success") is True and not result.keys() & {"result", "content", "structured_content"})
    data = result.get("data")
    _ok(data)
    _require(bool(data))
    try:
        _require(len(json.dumps(data, ensure_ascii=False, allow_nan=False)) <= 48000)
    except (TypeError, ValueError, RecursionError):
        _require(False)
    return {"success": True, "data": data}


def custom_tool_reply(raw):
    """Strict execute_custom_tool result for callers with their own data contracts."""
    try:
        return _decode_reply(raw)
    except WorkspaceError:
        raise WorkspaceError("UNITY_CUSTOM_RESPONSE_INVALID: verify the complete custom tool receipt.") from None


def _reply(raw):
    return _decode_reply(raw)["data"]


def _vec(v):
    return isinstance(v, list) and len(v) == 3 and all(
        type(n) in (float, int) and abs(n) <= 1e8 for n in v)


def _box(box):
    if box is not None:
        _ok(box)
        _require(_vec(box.get("center")) and _vec(box.get("size")) and min(box["size"]) >= 0)
        return {key: box[key] for key in ("center", "size")}
    return None


_VECTOR_SIZES = {"Vector2": 2, "Vector3": 3, "Quaternion": 4, "Color": 4}
_PROPERTY_KINDS = {"Integer", "Boolean", "Float", "Enum", "ObjectReference", "not_found", "unsupported"} | _VECTOR_SIZES.keys()


def _finite_number(value):
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def _property(raw, requested):
    _ok(raw)
    path, available, kind = raw.get("path"), raw.get("available"), raw.get("kind")
    _require(isinstance(path, str) and path in requested and type(available) is bool
             and isinstance(kind, str) and kind in _PROPERTY_KINDS and "value" in raw)
    value = raw["value"]
    if not available:
        _require(value is None)
    elif kind == "Boolean":
        _require(type(value) is bool)
    elif kind == "Integer":
        _require(type(value) is int and -2**63 <= value < 2**63)
    elif kind == "Float":
        _require(_finite_number(value))
    elif kind == "Enum":
        _require(type(value) is int and -1 <= value < 2**31)
    elif kind == "ObjectReference":
        _ok(value)
        ident, resolved = value.get("id"), value.get("resolved")
        _require(type(resolved) is bool and (type(ident) is int and ident == 0 and not resolved or _id(ident)))
        value = dict(id=ident, resolved=resolved)
    elif kind in _VECTOR_SIZES:
        _require(isinstance(value, list) and len(value) == _VECTOR_SIZES[kind] and all(map(_finite_number, value)))
    else:
        _require(False)  # not_found/unsupported cannot carry a value
    return dict(path=path, available=available, kind=kind, value=value)


def _inspection(info, props):
    _ok(info, allow_incomplete=True)
    missing, properties = info.get("missing"), info.get("properties")
    _require(type(info.get("complete")) is bool
             and isinstance(missing, list) and len(missing) <= 32
             and isinstance(properties, list) and len(properties) <= 12)
    gaps = []
    for gap in missing:
        _ok(gap)
        _require(_label(gap.get("component")) and _label(gap.get("path"), 512) and _id(gap.get("id")))
        gaps.append({k: gap[k] for k in ("component", "path", "id")})
    clean = [_property(prop, props) for prop in properties]
    _require(len({p["path"] for p in clean}) == len(clean))
    return dict(complete=info["complete"], missing=gaps, properties=clean)


def _object(item, query):
    _ok(item)
    _require(_id(item.get("id")) and isinstance(item.get("name"), str)
             and isinstance(item.get("path"), str) and type(item.get("active")) is bool
             and type(item.get("activeInHierarchy")) is bool)
    for k in ("id", "name", "path"):
        _require(k not in query or item[k] == query[k])
    _require("prefix" not in query or item["name"].startswith(query["prefix"]))
    _require("active" not in query or item["activeInHierarchy"] is query["active"])
    obj = {k: item[k] for k in ("id", "name", "path", "active", "activeInHierarchy")}
    for key in query["fields"]:
        if key in ("inspection", "parent_game_object_id"):  # additive v1 extensions
            continue
        value = item.get(key)
        if key == "parent":
            _require(type(value) is int and (value == 0 or _id(value)) and value != obj["id"])
        elif key == "children":
            _require(type(value) is int and value >= 0)
        elif key == "components":
            _require(isinstance(value, list) and all(isinstance(n, str) for n in value))
        elif key in ("position", "rotation", "scale"):
            _require(_vec(value))
        elif key == "bounds":
            value = _box(value)
        elif key == "renderer":
            if value is None:
                obj["visible"] = False if key in item else None
            else:
                _ok(value)
                _require(type(value.get("enabled")) is bool and type(value.get("hidden")) is bool)
                value = {"enabled": value["enabled"], "hidden": value["hidden"], "bounds": _box(value.get("bounds"))}
                obj["visible"] = obj["activeInHierarchy"] and value["enabled"] and not value["hidden"]
        elif key == "colliders":
            _require(isinstance(value, list))
            for collider in value:
                _ok(collider)
                _require(isinstance(collider.get("type"), str)
                         and type(collider.get("enabled")) is bool and type(collider.get("trigger")) is bool)
            value = [dict(type=c["type"], enabled=c["enabled"], trigger=c["trigger"], bounds=_box(c.get("bounds")))
                     for c in value]
        elif key == "animator_state":
            # Missing means a companion without this feature, not a negative observation.
            _require(key in item)
            if value is not None:
                _ok(value)
                _require(type(value.get("layer")) is int and value["layer"] == query["animatorLayer"]
                         and value.get("state") == query["animatorState"] and type(value.get("matches")) is bool)
                value = {k: value[k] for k in ("layer", "state", "matches")}
        obj[key] = value
    if "parent_game_object_id" in query["fields"]:
        transform_parent = obj["parent"]
        if transform_parent == 0:
            _require(type(item.get("parent_game_object_id", 0)) is int and item.get("parent_game_object_id", 0) == 0)
            obj["parent_game_object_id"] = 0
        elif "parent_game_object_id" in item:
            parent = item["parent_game_object_id"]
            _require(_id(parent) and parent not in (obj["id"], transform_parent))
            obj["parent_game_object_id"] = parent
        else:
            # Legacy v1 reports a Transform ID. Paths can be duplicated and
            # the parent may be outside this page: never guess a GameObject ID.
            obj["parent_game_object_id"] = None
        _require(query.get("parent") != "" or transform_parent == 0)
    if "inspection" in query["fields"]:
        info = item.get("inspection")
        obj["inspection"] = None if info is None else _inspection(info, query.get("properties", ()))
    return obj


def _page(row, query):
    _ok(row, page=True)
    count, rows, cut = row.get("matched"), row.get("objects"), row.get("truncated")
    _require(type(count) is int and count >= 0 and type(cut) is bool and isinstance(rows, list))
    remaining = max(0, count - query["offset"])
    _require(len(rows) == min(remaining, query["limit"]) and cut is (len(rows) < remaining))
    items = [_object(item, query) for item in rows]
    ids = [item["id"] for item in items]
    _require(len(set(ids)) == len(items))
    order = row.get("order")
    if "order" in row:
        _require(order == query.get("order") == "instance_id" and ids == sorted(ids))
    result = dict(matched=count, objects=items, truncated=cut,
                  next_offset=query["offset"] + len(items) if cut else None)
    if "order" in query:
        result["order"] = order  # None when the legacy plugin cannot promise an order
    return result


def _one(page):
    if page["matched"] != 1:
        raise WorkspaceError("UNITY_TARGET_AMBIGUOUS" if page["matched"] else "UNITY_TARGET_NOT_FOUND")
    return page["objects"][0]


def _overlap(a, b):
    # Renderer world-space AABBs include descendants. Touching is distinct from penetration.
    return [min(x + sx / 2, y + sy / 2) - max(x - sx / 2, y - sy / 2)
            for x, sx, y, sy in zip(a["center"], a["size"], b["center"], b["size"])]


def build_scene_api(*, resolve, dispatch, check, read_only, write=None):
    """Code Mode binds only the returned callables; bridge/access hooks remain private."""
    def rpc(ws, tool, body):
        check()
        _require(not read_only(ws), "UNITY_PROJECT_READ_ONLY")
        args = {**body, "assets": (ws.root / "Assets").as_posix()}
        encoded = json.dumps(args, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        if len(encoded.encode("utf-16-le")) > 64000:
            raise ValueError("Split the scene request into smaller batches.")
        raw = dispatch("execute_custom_tool", {"tool_name": tool, "parameters": {"request": encoded}})
        check()
        data = _reply(raw)
        _require(not read_only(ws), "UNITY_PROJECT_READ_ONLY")
        _require(type(data.get("version")) is int and data["version"] == 1)
        actual = _scene(ws, data.get("scene"))
        _require("scene" not in args or actual == args["scene"], _CONTEXT)
        for key, expect in (("projectRoot", ws.root), ("project_root", ws.root), ("assets", ws.root / "Assets")):
            if key in data:
                _require(isinstance(data[key], str) and scope_root_key(data[key]) == scope_root_key(expect), _CONTEXT)
        _require(type(data.get("playing")) is bool
                 and all(data.get(k, data["playing"]) is data["playing"] for k in ("is_playing", "isPlaying"))
                 and all(data.get(k, False) is False for k in ("is_changing", "isChanging")), _CONTEXT)
        return data

    def snapshot(project, queries):
        ws = resolve(project, path="Assets")
        scoped = ws.active_scope().unity_scenes
        opts = {"queries": queries, "refresh": True}
        if len(scoped) == 1:
            opts["scene"] = _scene(ws, scoped[0])
        data = rpc(ws, "project_files_scene", opts)
        groups = data.get("results")
        _require(isinstance(groups, list) and len(groups) == len(queries))
        return (dict(scene=data["scene"], playing=data["playing"]),
                [_page(group, q) for group, q in zip(groups, queries)])

    def hierarchy(parent=None, *, filters=None, limit=30, offset=0, project=""):
        """Flat page. Link id to parent_game_object_id (0 root, None legacy unknown).

        order='instance_id' certifies only within-snapshot order; requery after edits.
        parent='' selects roots; parent still means the original Transform ID in rows.
        """
        q = _filters(filters, limit, offset)
        if parent is not None:
            if "parent" in q or (parent != "" and not _label(parent, 512)):
                raise ValueError("Specify a direct parent path once.")
            q["parent"] = parent
        meta, pages = snapshot(project, [{**q, "fields": _BASIC, "order": "instance_id"}])
        return {**meta, **pages[0]}

    def search_objects(filters, *, limit=20, offset=0, project=""):
        """Intersect name/path, component, active, visibility, prefix, parent and near/radius."""
        q = _filters(filters, limit, offset, cap=25)
        meta, pages = snapshot(project, [{**q, "fields": ("position", "components") + _PARENT_FIELDS,
                                           "order": "instance_id"}])
        return {**meta, **pages[0]}

    def object_detail(target, *, component="", properties=(), project=""):
        """One unambiguous object. Optional explicit serialized paths for one component."""
        props = _names(properties)
        if (component != "" or props) and not _label(component):
            raise ValueError("Specify the component type for serialized properties.")
        q = {**_probe(target), "fields": _DETAIL + ("inspection",),
             "inspectComponent": component, "properties": props}
        meta, pages = snapshot(project, [q])
        obj = _one(pages[0])
        info = obj["inspection"]
        readable = set() if info is None else {p["path"] for p in info["properties"] if p["available"]}
        return {**meta, "object": obj, "unavailable_properties": [p for p in props if p not in readable],
                "references_checked": bool(info and info["complete"]), "visibility": "renderer_flags_not_camera"}

    def scene_diagnostics(filters=None, *, required_components=(), limit=8, offset=0, project=""):
        """Bounded missing script/component/reference report; partial is never 'passed'."""
        required = _names(required_components)
        q = {**_filters(filters, limit, offset, cap=12), "fields": ("components", "renderer", "inspection")}
        meta, pages = snapshot(project, [q])
        page = pages[0]
        issues = []
        unchecked = []
        for obj in page.pop("objects"):
            info, ident = obj["inspection"], obj["id"]
            if info is None or not info["complete"]:
                unchecked.append(ident)
            gaps = [key for key in required if key not in obj["components"]]
            scripts = obj["components"].count("(missing)")
            refs = info["missing"] if info else []
            if scripts or gaps or refs:
                issues.append(dict(id=ident, path=obj["path"], missing_scripts=scripts,
                                   absent_components=gaps, missing_references=refs))
        complete = bool(page["matched"] and not offset and not page["truncated"] and not unchecked)
        return {**meta, **page, "complete": complete, "passed": complete and not issues,
                "issues": issues, "unverified_references": unchecked}

    def intersections(targets, *, project=""):
        """Single-snapshot world AABB candidate pairs, not a physics or mesh intersection test."""
        if not isinstance(targets, (list, tuple)) or not 2 <= len(targets) <= 12:
            raise ValueError("Specify 2..12 distinct objects.")
        meta, pages = snapshot(project, [{**_probe(t), "fields": ("bounds",)} for t in targets])
        rows = [_one(page) for page in pages]
        if len({r["id"] for r in rows}) != len(rows):
            raise ValueError("Selectors must point to distinct objects.")
        pairs = []
        missing = [r["id"] for r in rows if r["bounds"] is None]
        for a, b in itertools.combinations((r for r in rows if r["bounds"] is not None), 2):
            depth = _overlap(a["bounds"], b["bounds"])
            if min(depth) >= 0:
                pairs.append(dict(ids=[a["id"], b["id"]], depth=depth, touching=min(depth) == 0))
        return {**meta, "basis": "renderer_world_aabb_including_descendants", "pairs": pairs,
                "without_bounds": missing, "complete": not missing}

    tickets = {}

    def plan_scene_edits(operations, *, scene, observe=False, project=""):
        """Validate locally. observe=True requests an expiring editor preview, never a write."""
        if type(observe) is not bool:
            raise ValueError("observe must be a boolean.")
        check()
        ops = _operations(operations)
        ws = resolve(project, path="Assets")
        _scene(ws, scene)
        body = {"scene": scene, "operations": ops}
        plan = {**body, "apply_enabled": False, "observed": False, "effect": "none"}
        if observe:
            data = rpc(ws, "project_files_scene_edits", {**body, "action": "plan"})
            _require(data["playing"] is False and data.get("observed") is True
                     and data.get("applied") is False and type(data.get("count")) is int
                     and data["count"] == len(ops) and _token(data.get("ticket")))
            tickets.clear()
            enabled = data.get("supportsUndoApply") is True or _SCENE_EDITS_VERIFIED
            if enabled:
                tickets[data["ticket"]] = (ws, scene, json.dumps(ops, sort_keys=True, allow_nan=False))
            plan.update(ticket=data["ticket"], observed=True, apply_enabled=enabled,
                        expires_seconds=30)
        return plan

    def apply_scene_edits(plan, *, confirm=False, project=""):
        """Explicit single-use preview only; no automatic retry or save. Requires an editor preview in this call."""
        if confirm is not True:
            raise ValueError("An observed plan and explicit confirm=True are required.")
        _require(bool(tickets), "UNITY_SCENE_EDITS_DISABLED")
        _require(isinstance(plan, dict) and plan.get("observed") is True and _token(plan.get("ticket")),
                 "UNITY_SCENE_PREVIEW_REQUIRED")
        ws = resolve(project, path="Assets")
        body = {"action": "apply", "confirm": True, "ticket": plan["ticket"], "scene": _scene(ws, plan.get("scene")),
                "operations": _operations(plan.get("operations"))}
        check()
        _require(not read_only(ws), "UNITY_PROJECT_READ_ONLY")
        bound = tickets.pop(body["ticket"], None)
        _require(bound and bound[0] is ws and bound[1] == body["scene"]
                 and bound[2] == json.dumps(body["operations"], sort_keys=True, allow_nan=False),
                 "UNITY_SCENE_PREVIEW_REQUIRED")
        import outcomes
        if write is not None:
            write(ws)
        try:
            data = rpc(ws, "project_files_scene_edits", body)
            _require(data.get("applied") is True and data["playing"] is False and data.get("saved") is False
                     and data.get("ticket") == body["ticket"] and type(data.get("count")) is int
                     and data["count"] == len(body["operations"]) and data.get("undo") == "Project Files scene edit")
        except Exception as exc:
            if getattr(exc, "dispatched", None) is False:
                raise
            outcomes.record("unity.apply_scene_edits", state="unknown", effect="unknown")
            raise WorkspaceError("UNITY_OUTCOME_UNKNOWN: check_before_retry=true; inspect editor state.") from None
        outcomes.record("unity.apply_scene_edits", state="ok", effect="applied")
        return {"scene": data["scene"], "applied": True, "count": data["count"],
                "undo": data["undo"], "saved": False}

    return {fn.__name__: fn for fn in (hierarchy, search_objects, object_detail, scene_diagnostics,
                                        intersections, plan_scene_edits, apply_scene_edits)}


# Legacy simulated editor fallback; real previews negotiate supportsUndoApply.
_SCENE_EDITS_VERIFIED = False


def _token(value):
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def _operations(operations):
    """Validate the entire set before any RPC, including references to earlier creations."""
    if not isinstance(operations, (tuple, list)) or not 1 <= len(operations) <= 24:
        raise ValueError("Specify 1..24 scene edits.")
    keys, ops = set(), []

    def need(ok):
        if not ok:
            raise ValueError("Invalid or unsafe typed scene edit.")

    def target(t):
        need(_id(t) or (isinstance(t, str) and t in keys))
        return t

    def scalar(n, minimum=-1e5):
        need(type(n) in (int, float) and minimum <= n <= 1e5)
        return n

    def vector(v, minimum=-1e5):
        return [scalar(n, minimum) for n in scene_queries.vector(v)]

    for item in operations:
        need(isinstance(item, dict))
        op = item.get("op")
        row = {"op": op}
        if op in ("create", "duplicate"):
            key, name = item.get("key"), item.get("name")
            need(_label(key, 40) and key.isascii() and key.isidentifier() and key not in keys)
            need(_label(name, 100) and not any(c in name for c in "/\\") and name not in (".", ".."))
            row.update(key=key, name=name)
            if op == "duplicate":
                row["target"] = target(item.get("target"))
            if "parent" in item:
                row["parent"] = target(item["parent"])
            keys.add(key)
        elif op == "transform":
            row["target"] = target(item.get("target"))
            for field in ("position", "rotation", "local_scale"):
                if field in item:
                    row[field] = vector(item[field], .0001 if field == "local_scale" else -1e5)
            need(len(row) > 2)
        elif op in ("add_component", "configure"):
            component, values = item.get("component"), item.get("properties", {})
            need(component in ("BoxCollider", "SphereCollider") and isinstance(values, dict))
            need(bool(values) or op == "add_component")
            options = {}
            for key, value in values.items():
                if key in ("enabled", "isTrigger"):
                    need(type(value) is bool)
                    options[key] = value
                elif key == "center":
                    options[key] = vector(value)
                elif key == "size" and component == "BoxCollider":
                    options[key] = vector(value, .0001)
                elif key == "radius" and component == "SphereCollider":
                    options[key] = scalar(value, .0001)
                else:
                    raise ValueError("Unsupported collider property.")
            row.update(target=target(item.get("target")), component=component, properties=options)
        elif op in ("align", "distribute"):
            ids, axis = item.get("targets"), item.get("axis")
            need(isinstance(ids, (tuple, list)) and (3 if op == "distribute" else 2) <= len(ids) <= 12)
            ids = [target(t) for t in ids]
            need(len(set(ids)) == len(ids) and axis in ("x", "y", "z"))
            row.update(targets=ids, axis=axis)
        elif op == "place":
            row.update(target=target(item.get("target")), surface=target(item.get("surface")),
                       clearance=scalar(item.get("clearance", 0), 0))
            need(row["target"] != row["surface"])
        else:
            raise ValueError("Unknown scene edit. No arbitrary methods, scripts, deletion or saving.")
        need(item.keys() <= row.keys())
        ops.append(row)
    return ops
