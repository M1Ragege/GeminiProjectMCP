"""Bounded static-mesh workflows for the write-gated Blender Code Mode adapter.

Protocol 14 offers no native topology read. Use audit_asset for the limited
read-only path. These methods require the same permission as execute_code; none
executes caller-supplied Python or installs anything in Blender.
"""
from __future__ import annotations

import json
import math
import re
import secrets
from collections.abc import Callable

import outcomes


def _number(x, low, high):
    return type(x) in (int, float) and low <= x <= high and math.isfinite(x)


def _names(names):
    if (type(names) not in (tuple, list) or not 1 <= len(names) <= 4
            or any(type(n) is not str or not 1 <= len(n) <= 200 or not n.isprintable()
                   or not n.strip() for n in names)
            or len(set(names)) != len(names)):
        raise ValueError("Use 1..4 distinct exact mesh names.")
    return list(names)


def _digest(token):
    return type(token) is str and re.fullmatch("[0-9a-f]{64}", token) is not None


def _scope(collection, mode, if_match):
    if type(collection) is not str or not re.fullmatch("PF_[a-zA-Z0-9_]{1,36}", collection):
        raise ValueError("Use a new PF_ collection name + 1..36 ASCII letters/digits/underscores.")
    if type(mode) is not str or not ((mode == "plan" and if_match is None) or (mode == "apply" and _digest(if_match))):
        raise ValueError("Plan first; apply requires that plan's exact if_match SHA-256.")


def _unique(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("Duplicate field")
    return result


def _vec(data):
    return type(data) is list and len(data) == 3 and all(_number(x, -1e30, 1e30) for x in data)


def _valid_mesh(row):
    counts = {"vertices", "edges", "polygons", "triangles", "duplicate_vertices", "loose_vertices",
              "loose_edges", "boundary_edges", "multi_face_edges", "non_manifold_edges", "winding_conflicts",
              "degenerate_faces", "invalid_normals", "uv_layers", "material_slots", "empty_slots",
              "unassigned_faces"}
    vectors = {"world_min", "world_max", "world_size", "proportions", "origin_world"}
    if (type(row) is not dict or row.keys() != counts | vectors | {"uv_invalid", "uv_collapsed"}
            or any(type(row[k]) is not int or not 0 <= row[k] <= 500_000 for k in counts)
            or not all(_vec(row[k]) for k in vectors)
            or row["non_manifold_edges"] != row["boundary_edges"] + row["multi_face_edges"] + row["loose_edges"]
            or row["non_manifold_edges"] > row["edges"] or row["triangles"] < row["polygons"]
            or not 1 <= row["vertices"] <= 60_000 or row["edges"] > 140_000 or row["polygons"] > 90_000
            or row["triangles"] > 260_000 or row["material_slots"] > 128 or row["uv_layers"] > 8
            or row["winding_conflicts"] > row["edges"]-row["non_manifold_edges"]
            or row["degenerate_faces"] > row["polygons"] or row["unassigned_faces"] > row["polygons"]
            or row["invalid_normals"] > row["vertices"]+row["polygons"]
            or row["loose_vertices"] > row["vertices"] or row["duplicate_vertices"] >= row["vertices"]
            or row["empty_slots"] > row["material_slots"]):
        return False
    size = [b-a for a, b in zip(row["world_min"], row["world_max"])]
    ratios = [x/max(size) if max(size) else 0.0 for x in size]
    if min(size) < 0 or row["world_size"] != size or row["proportions"] != ratios:
        return False
    return all((type(row[k]) is int and 0 <= row[k] <= 500_000) if row["uv_layers"]
               else row[k] is None for k in ("uv_invalid", "uv_collapsed"))


def _read(raw, nonce, task, mode):
    """Accept exactly one complete, request-bound transcript, never free-form stdout."""
    if (type(raw) is not dict or raw.keys() != {"executed", "result"} or raw["executed"] is not True
            or type(raw["result"]) is not str or not 1 <= len(raw["result"]) <= 24_000):
        return None
    data = json.loads(raw["result"], object_pairs_hook=_unique)
    if (type(data) is not dict or data.keys() != {"id", "op", "phase", "data"}
            or (data["id"], data["op"], data["phase"]) != (nonce, task["op"], mode)):
        return None
    body = data["data"]
    if type(body) is not dict:
        return None
    if body.keys() == {"blocked"}:
        if body["blocked"] in _BLOCKED:
            return {"status": "blocked", "reason": body["blocked"], "changed": False}
        return None
    if task["op"] == "inspect":
        rows = body.get("objects")
        if body.keys() != {"objects"} or type(rows) is not list or len(rows) != len(task["names"]):
            return None
        for name, row in zip(task["names"], rows):
            if (type(row) is not dict or row.keys() != {"name", "mesh", "modifiers", "collections"}
                    or row["name"] != name or not _valid_mesh(row["mesh"])):
                return None
            if (type(row["modifiers"]) is not list or len(row["modifiers"]) > 32
                    or any(type(m) is not dict or m.keys() != {"type", "viewport", "render"}
                           or type(m["type"]) is not str or not re.fullmatch("[A-Z0-9_]{1,64}", m["type"])
                           or type(m["viewport"]) is not bool or type(m["render"]) is not bool
                           for m in row["modifiers"])):
                return None
            collections = row["collections"]
            if collections is not None and (
                    type(collections) is not list or len(collections) > 16
                    or any(type(c) is not str or not c.isprintable() or not 1 <= len(c) <= 255
                           for c in collections)
                    or collections != sorted(set(collections))):
                return None
        return {"status": "observed", "geometry": "evaluated_viewport" if task["evaluated"] else "source",
                "units": "blender_world", "changed": False, **body}
    names = task.get("names") or [task["collection"] + "_LOD" + str(i)
                                  for i in range(1 + len(task["lod_ratios"]))]
    if body.get("names") != names:
        return None
    report = {"collection": task["collection"], "operation": task["op"], "changed": mode == "apply"}
    if mode == "plan":
        if task["op"] == "prepare":
            if body.keys() != {"names", "if_match", "viewport_mesh"} or not _valid_mesh(body["viewport_mesh"]):
                return None
        elif body.keys() != {"names", "if_match"}:
            return None
        if _digest(body["if_match"]):
            return {"status": "planned", **report, **body, "options": dict(task)}
        return None
    if task["op"] == "prepare":
        levels = body.get("levels")
        if (body.keys() != {"names", "levels"} or type(levels) is not list
                or len(levels) != len(names) or not all(_valid_mesh(m) for m in levels)
                or any(m["triangles"] == 0 for m in levels)
                or any(a["triangles"] <= b["triangles"] for a, b in zip(levels, levels[1:]))):
            return None
    elif body.keys() != {"names", "hidden"} or body["hidden"] is not (not task["restore"]):
        return None
    return {"status": "applied", **report, **body}


_BLOCKED = ("object_mode_required", "missing_or_unsupported_mesh", "mesh_limit", "nonfinite_geometry",
            "unsupported_source", "name_conflict", "scope_conflict", "stale_plan", "deadline")


def build_asset_api(*, execute_code: Callable, allow_apply: bool = False) -> dict[str, Callable]:
    """Only register with an authenticated, receipt-enforcing write adapter."""
    def issue(task, mode, token=None):
        if mode == "apply" and allow_apply is not True:
            raise ValueError("Asset apply disabled: editor validation required. Use mode='plan'.")
        nonce = secrets.token_hex(16)
        request = json.dumps([nonce, task, mode, token], allow_nan=False, separators=(",", ":"))
        # No names, paths, or free-form snippets interpolated as Python syntax.
        code = _program(task["op"], mode) + "\n_main(*json.loads(" + repr(request) + "))\n"
        raw = execute_code(code)
        try:
            result = _read(raw, nonce, task, mode)
        except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
            result = None
        if result is None:
            outcomes.record("blender", state="unknown", effect="unknown", issue=outcomes.Issue(
                "BLENDER_ASSET_UNKNOWN", "verify", "error", "inspect_first",
                "No verified asset receipt. Inspect the scene before retrying.", dispatched=True))
            return {"status": "unknown", "changed": None, "check_before_retry": True}
        if result["status"] == "blocked":
            outcomes.record("blender", state="failed", issue=outcomes.Issue(
                "BLENDER_ASSET_BLOCKED", "preflight", "error", "after_fix",
                "Check asset scope and plan again: " + result["reason"], dispatched=True))
        elif result["changed"]:
            outcomes.record("blender", effect="applied")
        if result["status"] == "planned":
            result["apply_enabled"] = allow_apply is True
        return result

    def inspect_mesh(names: list[str], *, evaluated: bool = False) -> dict:
        """Inspect 1..4 named meshes, local exact duplicates, topology, winding, active UV and world bounds.

        Fixed execute_code, writable bridge only. No edits. evaluated=True uses viewport geometry,
        not render-only modifiers. Collections are direct memberships within the current scene only
        (null if the scene walk or name list exceeds its bound). No proof of UV overlap or outward normals.
        """
        if type(evaluated) is not bool:
            raise ValueError("evaluated must be boolean.")
        return issue(dict(op="inspect", names=_names(names), evaluated=evaluated), "inspect")

    def prepare_asset(name: str, collection: str, *, origin: str = "keep", merge_distance: float = 0,
                      recalc_normals: bool = False, triangulate: bool = False, lod_ratios: list[float] | tuple[float, ...] = (),
                      mode: str = "plan", if_match: str | None = None) -> dict:
        """Plan static viewport copies into a NEW PF_ collection. No source edit or file export.

        origin: keep/center/bottom (local Z). merge_distance in local units. LOD1..3 via DECIMATE.
        If apply_enabled, repeat identical options with mode='apply', if_match=plan['if_match'] after reviewing the plan.
        """
        _scope(collection, mode, if_match)
        _names([name])
        if (type(origin) is not str or origin not in ("keep", "center", "bottom") or not _number(merge_distance, 0, 1)
                or type(recalc_normals) is not bool or type(triangulate) is not bool):
            raise ValueError("Use origin=keep/center/bottom, 0..1 merge_distance and boolean fixes.")
        if (type(lod_ratios) not in (list, tuple) or len(lod_ratios) > 3
                or any(not _number(n, .01, .99) for n in lod_ratios)
                or any(a <= b for a, b in zip(lod_ratios, lod_ratios[1:]))):
            raise ValueError("Use up to 3 decreasing LOD ratios in 0.01..0.99.")
        return issue(dict(op="prepare", name=name, collection=collection, origin=origin,
                          merge_distance=float(merge_distance), recalc_normals=recalc_normals,
                          triangulate=triangulate, lod_ratios=list(lod_ratios)), mode, if_match)

    def clear_collection(collection: str, names: list[str], *, restore: bool = False,
                         mode: str = "plan", if_match: str | None = None) -> dict:
        """Plan reversible hide/restore of a managed PF_ collection in viewport and render.

        Explicit names must match every copy. No object deletion, scene clear, unlink or orphan purge.
        """
        _scope(collection, mode, if_match)
        if type(restore) is not bool:
            raise ValueError("restore must be boolean.")
        return issue(dict(op="clear", names=_names(names), collection=collection, restore=restore), mode, if_match)

    methods = (inspect_mesh, prepare_asset, clear_collection)
    for method in methods:
        method.__qualname__ = "blender." + method.__name__
    return {m.__name__: m for m in methods}


# Executed only by the registered Blender adapter. Keep the program in memory:
# never open an editor script or read replacement code from a project at runtime.
def _program(operation, mode):
    """Inspection and planning do not even send editor-side mutation code."""
    if operation == "inspect":
        return _BASE + _INSPECT + _DRIVER
    if operation == "clear":
        return _BASE + _IDENTITY + _CLEAR + (_HIDE if mode == "apply" else "") + _DRIVER
    return _BASE + _IDENTITY + _PREPARE + (_COPY if mode == "apply" else "") + _DRIVER


_BASE = r'''
import hashlib
import json
import math
import os
import struct
import time

class _Refuse(Exception):
    pass

def _stop(reason):
    raise _Refuse(reason)

def _time():
    if time.monotonic() > _deadline:
        _stop("deadline")

def _finite(v):
    if not all(math.isfinite(x) and abs(x) <= 1e29 for x in v):
        _stop("nonfinite_geometry")
    return tuple(v)

def _scope(obj):
    if (obj is None or obj.type != "MESH" or obj.mode != "OBJECT" or obj.data.is_editmode
            or obj.library is not None or obj.data.library is not None):
        _stop("missing_or_unsupported_mesh")
    m = obj.data
    if (not 1 <= len(m.vertices) <= 60000 or len(m.edges) > 140000 or len(m.polygons) > 90000
            or len(m.loops) > 260000 or len(m.uv_layers) > 8 or len(obj.material_slots) > 128
            or len(obj.modifiers) > 32):
        _stop("mesh_limit")
    return m

def _source(name):
    obj = bpy.context.scene.objects.get(name)
    _scope(obj)
    if obj.name != name or bpy.context.view_layer.objects.get(name) != obj:
        _stop("scope_conflict")
    return obj

def _evaluated(obj):
    dg = bpy.context.evaluated_depsgraph_get()
    item = obj.evaluated_get(dg)
    if item.original != obj or not item.is_evaluated:
        _stop("unsupported_source")
    _scope(item)
    return item, dg

def _metrics(obj):
    _time()
    m = _scope(obj)
    n = len(m.vertices)
    seen = set()
    lo, hi = [math.inf]*3, [-math.inf]*3
    invalid = 0
    world = obj.matrix_world
    for v in m.vertices:
        seen.add(_finite(v.co))
        for axis, value in enumerate(_finite(world @ v.co)):
            lo[axis] = min(lo[axis], value)
            hi[axis] = max(hi[axis], value)
        normal = v.normal
        if not math.isfinite(normal.length_squared) or normal.length_squared < 1e-12:
            invalid += 1
    size = [b-a for a,b in zip(lo,hi)]
    largest = max(size)
    uv = m.uv_layers.active
    if len(m.uv_layers) and (uv is None or len(uv.uv) != len(m.loops)):
        _stop("unsupported_source")
    used = set()
    for edge in m.edges:
        used.update(edge.vertices)
    uses, direction = [0]*len(m.edges), [0]*len(m.edges)
    tris = degenerate = empty = invalid_uv = collapsed = 0
    slots = [s.material is not None for s in obj.material_slots]
    _time()
    for poly in m.polygons:
        if poly.loop_total < 3:
            _stop("unsupported_source")
        tris += poly.loop_total - 2
        if not math.isfinite(poly.area) or poly.area <= 1e-12:
            degenerate += 1
        if not math.isfinite(poly.normal.length_squared) or poly.normal.length_squared < 1e-12:
            invalid += 1
        if not 0 <= poly.material_index < len(slots) or not slots[poly.material_index]:
            empty += 1
        uv_area = 0.
        bad = False
        for i in poly.loop_indices:
            loop = m.loops[i]
            e = loop.edge_index
            uses[e] += 1
            direction[e] += 1 if m.edges[e].vertices[0] == loop.vertex_index else -1
            if uv is not None:
                x,y = uv.uv[i].vector
                j = poly.loop_start if i+1 == poly.loop_start + poly.loop_total else i+1
                u,v = uv.uv[j].vector
                if not math.isfinite(x) or not math.isfinite(y):
                    invalid_uv += 1
                    bad = True
                uv_area += x*v - y*u
        if uv is not None and not bad and abs(uv_area) <= 1e-12:
            collapsed += 1
    _time()
    return dict(vertices=n, edges=len(m.edges), polygons=len(m.polygons), triangles=tris,
                duplicate_vertices=n-len(seen), loose_vertices=n-len(used), loose_edges=uses.count(0),
                boundary_edges=uses.count(1), multi_face_edges=sum(i>2 for i in uses),
                non_manifold_edges=len(uses)-uses.count(2),
                winding_conflicts=sum(c==2 and d!=0 for c,d in zip(uses,direction)),
                degenerate_faces=degenerate, invalid_normals=invalid, uv_layers=len(m.uv_layers),
                uv_invalid=invalid_uv if uv is not None else None,
                uv_collapsed=collapsed if uv is not None else None,
                material_slots=len(slots), empty_slots=slots.count(False), unassigned_faces=empty,
                world_min=lo, world_max=hi, world_size=size, origin_world=_finite(world.translation),
                proportions=[x/largest if largest else 0.0 for x in size])

'''


_INSPECT = r'''
def _scene_collections(root):
    # Bounded traversal of this scene's hierarchy only. obj.users_collection
    # spans unrelated scenes; do not use it to project collection names.
    pending, scope, seen = [root], [], set()
    remaining_links = 255
    while pending:
        _time()
        coll = pending.pop()
        uid = coll.as_pointer()
        if not uid:
            return None
        if uid in seen:
            continue
        seen.add(uid)
        scope.append(coll)
        links = len(coll.children)
        if links > remaining_links:
            return None
        remaining_links -= links
        pending.extend(coll.children)
    return scope

def _direct_memberships(obj, scope):
    if scope is None:
        return None
    names = set()
    for coll in scope:
        if coll.objects.get(obj.name) != obj:
            continue
        name = coll.name
        if not 1 <= len(name) <= 255 or not name.isprintable():
            return None
        names.add(name)
        if len(names) > 16:
            return None
    return sorted(names)

def _inspect(task):
    items = []
    scope = _scene_collections(bpy.context.scene.collection)
    for name in task["names"]:
        obj = _source(name)
        collections = _direct_memberships(obj, scope)
        item = _evaluated(obj)[0] if task["evaluated"] else obj
        items.append(dict(name=name, mesh=_metrics(item), collections=collections,
                          modifiers=[dict(type=m.type, viewport=m.show_viewport, render=m.show_render)
                                     for m in obj.modifiers]))
    if len(json.dumps(items)) > 23000:
        _stop("mesh_limit")
    return {"objects":items}

'''


_IDENTITY = r'''
def _hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode("ascii")).hexdigest()

def _fingerprint(obj):
    # Bind the plan to the actual mesh and matrix, not counts or display names.
    _time()
    m = _scope(obj)
    sha = hashlib.sha256()
    for v in m.vertices:
        sha.update(struct.pack("<3f", *_finite(v.co)))
    for e in m.edges:
        sha.update(struct.pack("<II", *e.vertices))
    for p in m.polygons:
        sha.update(struct.pack("<III?", p.loop_start, p.loop_total, p.material_index, p.use_smooth))
    for loop in m.loops:
        sha.update(struct.pack("<II", loop.vertex_index, loop.edge_index))
    if len(m.uv_layers)*len(m.loops) > 520000:
        _stop("mesh_limit")
    for layer in m.uv_layers:
        sha.update(layer.name.encode("utf8")+b"\0")
        for coord in layer.uv:
            sha.update(struct.pack("<2f", *_finite(coord.vector)))
    _time()
    return [sha.hexdigest(), obj.name, [list(r) for r in obj.matrix_world],
            [s.material.session_uid if s.material else None for s in obj.material_slots]]

def _bundle(coll):
    return _hash([coll.session_uid, coll.name,
                  sorted([o.session_uid, o.data.session_uid, o.name] for o in coll.objects)])

'''


_CLEAR = r'''
def _clear(task, mode, token, context):
    scene = bpy.context.scene
    names = task["names"]
    coll = scene.collection.children.get(task["collection"])
    state = task["restore"]
    if (coll is None or coll.library or coll.override_library or coll.users != 1 or len(coll.children)
            or len(coll.objects) != len(names) or coll.hide_render != state or coll.hide_viewport != state
            or set(names) != {o.name for o in coll.objects}
            or any(o.type != "MESH" or o.users != 1 or o.library or o.override_library
                   or o.data.library or o.data.override_library or o.data.users != 1
                   or o.select_get() or o == bpy.context.active_object for o in coll.objects)
            or coll.get("_pf_static_v1") != _bundle(coll)):
        _stop("scope_conflict")
    digest = _hash([task, context, _bundle(coll), [_fingerprint(coll.objects[n]) for n in names]])
    if mode == "plan":
        return dict(names=names, if_match=digest)
    if token != digest:
        _stop("stale_plan")
    _time()
    return _hide(coll, state, names)
'''


_HIDE = r'''
def _hide(coll, state, names):
    # Not a delete: both switches must match exactly before and after the operation.
    try:
        coll.hide_render = not state
        coll.hide_viewport = not state
        if coll.hide_render == state or coll.hide_viewport == state:
            raise RuntimeError("Visibility not confirmed")
        return dict(names=names, hidden=not state)
    except Exception:
        coll.hide_render = state
        coll.hide_viewport = state
        raise

'''


_COPY = r'''
def _fix(mesh, task):
    if task["merge_distance"] or task["recalc_normals"] or task["triangulate"]:
        import bmesh
        bm = bmesh.new()
        try:
            bm.from_mesh(mesh)
            if task["merge_distance"]:
                bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=task["merge_distance"])
            if task["recalc_normals"]:
                bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
            if task["triangulate"]:
                bmesh.ops.triangulate(bm, faces=list(bm.faces))
            bm.to_mesh(mesh)
        finally:
            bm.free()
        mesh.update()
    if not len(mesh.polygons):
        raise RuntimeError("Empty prepared mesh")

def _origin(mesh, world, origin):
    if origin == "keep":
        return world.copy()
    from mathutils import Matrix, Vector
    lo = [min(v.co[i] for v in mesh.vertices) for i in range(3)]
    hi = [max(v.co[i] for v in mesh.vertices) for i in range(3)]
    delta = Vector([(a+b)/2 for a,b in zip(lo, hi)])
    if origin == "bottom":
        delta.z = lo[2]
    mesh.transform(Matrix.Translation(-delta))
    return world @ Matrix.Translation(delta)

def _make(task, names, collection, src, dg, obj, root, data):
    coll = None
    created, meshes = [], []
    try:
        # No bpy.ops or source selection changes. All writes target new datablocks.
        mesh = data.meshes.new_from_object(src, preserve_all_data_layers=True, depsgraph=dg)
        meshes.append(mesh)
        _fix(mesh, task)
        world = _origin(mesh, obj.matrix_world, task["origin"])
        coll = data.collections.new(collection)
        if coll.name != collection:
            raise RuntimeError("Collection collision")
        for i,name in enumerate(names):
            copy = mesh if not i else mesh.copy()
            if i:
                meshes.append(copy)
            item = data.objects.new(name, copy)
            created.append(item)
            if item.name != name:
                raise RuntimeError("Object collision")
            item.matrix_world = world.copy()
            if i:
                item.modifiers.new("PF_LOD", "DECIMATE").ratio = task["lod_ratios"][i-1]
            coll.objects.link(item)
        coll["_pf_static_v1"] = _bundle(coll)
        root.children.link(coll)
        bpy.context.view_layer.update()
        levels = []
        for item in created:
            if any(abs(a-b)>1e-5 for r,s in zip(item.matrix_world,world) for a,b in zip(r,s)):
                raise RuntimeError("Transform mismatch")
            metrics = _metrics(_evaluated(item)[0])
            if not metrics["triangles"] or (levels and metrics["triangles"]>=levels[-1]["triangles"]):
                raise RuntimeError("LOD did not reduce triangle count")
            levels.append(metrics)
        if (coll.get("_pf_static_v1") != _bundle(coll) or len(coll.objects) != len(names)
                or root.children.get(collection) != coll):
            raise RuntimeError("Unverified scope")
        return dict(names=names, levels=levels)
    except Exception:
        # Never force-unlink, touch other IDs or purge orphans. An interrupted
        # operation/rollback must remain unknown and be inspected, not replayed.
        if coll is not None and root.children.get(collection) == coll:
            root.children.unlink(coll)
        for item in created:
            if coll is not None and coll.objects.get(item.name) == item:
                coll.objects.unlink(item)
            if not item.users:
                data.objects.remove(item, do_unlink=False)
        for mesh in meshes:
            if not mesh.users:
                data.meshes.remove(mesh, do_unlink=False)
        if coll is not None and not coll.users:
            data.collections.remove(coll, do_unlink=False)
        raise RuntimeError("Unverified preparation") from None

'''


_PREPARE = r'''
def _prepare(task, mode, token, context):
    data = bpy.data
    scene = bpy.context.scene
    root = scene.collection
    collection = task["collection"]
    names = [collection+"_LOD"+str(i) for i in range(1+len(task["lod_ratios"]))]
    obj = _source(task["name"])
    if (scene.library or scene.override_library or root.library or obj.override_library or obj.data.override_library
            or obj.users != 1 or obj.data.users != 1 or len(obj.users_collection) != 1
            or obj.animation_data or obj.data.animation_data or obj.data.shape_keys or obj.vertex_groups
            or obj.constraints or obj.parent or obj.instance_type != "NONE"
            or any(s.link != "DATA" for s in obj.material_slots)
            or any(m.type not in {"BEVEL", "DECIMATE", "MIRROR", "SOLIDIFY", "TRIANGULATE",
                                  "SUBSURF", "WELD", "WEIGHTED_NORMAL"}
                   or m.show_render != m.show_viewport for m in obj.modifiers)):
        _stop("unsupported_source")
    if data.collections.get(collection) or any(data.objects.get(n) for n in names):
        _stop("name_conflict")
    src,dg = _evaluated(obj)
    if not len(src.data.polygons) or abs(src.matrix_world.to_3x3().determinant()) < 1e-10:
        _stop("unsupported_source")
    digest = _hash([task, context, obj.session_uid, obj.data.session_uid,
                    _fingerprint(obj), _fingerprint(src), names])
    if mode == "plan":
        return dict(names=names, if_match=digest, viewport_mesh=_metrics(src))
    if token != digest:
        _stop("stale_plan")
    _time()
    return _make(task, names, collection, src, dg, obj, root, data)


'''


_DRIVER = r'''
def _main(nonce, task, mode, token):
    global _deadline
    _deadline = time.monotonic() + 10
    try:
        ctx = bpy.context
        if ctx.mode != "OBJECT":
            _stop("object_mode_required")
        if task["op"] == "inspect":
            result = _inspect(task)
        else:
            scene = ctx.scene
            if scene.library or scene.override_library or scene.collection.library:
                _stop("scope_conflict")
            context = [os.getpid(), bpy.data.filepath, scene.session_uid, scene.as_pointer(),
                       ctx.view_layer.as_pointer(), ctx.view_layer.name, scene.frame_current,
                       ctx.window.as_pointer() if ctx.window else None]
            result = (_prepare if task["op"]=="prepare" else _clear)(task, mode, token, context)
    except _Refuse as ex:
        result = {"blocked":str(ex)}
    print(json.dumps(dict(id=nonce,op=task["op"],phase=mode,data=result),
                     separators=(",",":"),allow_nan=False))
'''
