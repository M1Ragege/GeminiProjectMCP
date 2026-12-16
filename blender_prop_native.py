"""Typed Blender-side static prop creation. This module does not import bpy.

Call through a trusted main-thread addon callback, never as arbitrary Python.
It creates only new data blocks, not changes to an existing object or scene settings.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading


_KEYS = frozenset(("version", "name", "collection", "pivot", "vertices", "faces",
                   "materials", "face_materials", "content_id", "select_created"))
_SLUG = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_DIGEST = re.compile(r"[0-9a-f]{64}")


class _Reject(Exception):
    pass


def _need(ok, code="BLENDER_PROP_BAD_PAYLOAD"):
    if not ok:
        raise _Reject(code)


def _vec(row, low, high, n=3):
    return (type(row) is list and len(row) == n and
            all(type(x) in (int, float) and low <= x <= high for x in row))


def _slug(text, cap):
    return type(text) is str and 1 <= len(text) <= cap and _SLUG.fullmatch(text)


def _sha(record):
    blob = json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    return hashlib.sha256(blob).hexdigest(), len(blob)


def _validate(payload, confirmation):
    _need(type(payload) is dict and payload.keys() == _KEYS)
    _need(type(payload["version"]) is int and payload["version"] == 1
          and _slug(payload["name"], 40) and _slug(payload["collection"], 40)
          and payload["collection"].startswith("PF_") and len(payload["collection"]) > 3
          and payload["pivot"] in ("bottom", "center") and type(payload["select_created"]) is bool)
    verts, faces = payload["vertices"], payload["faces"]
    _need(type(verts) is list and 4 <= len(verts) <= 512 and all(_vec(v, -400, 400) for v in verts))
    _need(type(faces) is list and 4 <= len(faces) <= 768)
    triangles = 0
    for face in faces:
        _need(type(face) is list and 3 <= len(face) <= 32
              and all(type(i) is int and 0 <= i < len(verts) for i in face) and len(set(face)) == len(face))
        triangles += len(face) - 2
    _need(triangles <= 768)

    palette, indices = payload["materials"], payload["face_materials"]
    _need(type(palette) is list and 1 <= len(palette) <= 8)
    roles = []
    for entry in palette:
        _need(type(entry) is dict and entry.keys() == {"role", "color", "roughness", "metallic"}
              and _slug(entry["role"], 20) and _vec(entry["color"], 0, 1)
              and all(type(entry[k]) in (int, float) and 0 <= entry[k] <= 1 for k in ("roughness", "metallic")))
        roles.append(entry["role"])
    _need(roles == sorted(set(roles)))
    _need(type(indices) is list and len(indices) == len(faces)
          and all(type(i) is int and 0 <= i < len(palette) for i in indices)
          and len(set(indices)) == len(palette))
    _need(type(confirmation) is str and _DIGEST.fullmatch(confirmation), "BLENDER_PROP_CONFIRMATION_REQUIRED")
    digest, size = _sha({k: v for k, v in payload.items() if k != "content_id"})
    _need(size + 90 <= 32_000)
    _need(payload["content_id"] == confirmation == digest, "BLENDER_PROP_CONFIRMATION_MISMATCH")
    return triangles


def _context(bpy):
    _need(threading.current_thread() is threading.main_thread(), "BLENDER_PROP_MAIN_THREAD_REQUIRED")
    ctx = bpy.context
    _need(ctx.mode == "OBJECT" and ctx.scene is not None and ctx.view_layer is not None,
          "BLENDER_PROP_OBJECT_MODE_REQUIRED")
    scene, layer = ctx.scene, ctx.view_layer
    _need(type(scene.session_uid) is int and scene.session_uid > 0 and bool(layer.as_pointer()),
          "BLENDER_PROP_TARGET_UNAVAILABLE")
    token, _ = _sha([os.getpid(), scene.session_uid, layer.as_pointer(), scene.name])
    active = layer.objects.active
    selected = ctx.selected_objects
    _need(len(selected) <= 4096, "BLENDER_PROP_SCENE_TOO_LARGE")
    state = (token, active.session_uid if active is not None else None,
             tuple(sorted(obj.session_uid for obj in selected)))
    return scene, state


def describe_prop_target(bpy):
    """Read an opaque active scene target; never switch scenes, modes or selections."""
    try:
        scene, stamp = _context(bpy)
        return dict(status="observed", changed=False, scene=scene.name, target=stamp[0],
                    select_created_available=stamp[1:] == (None, ()))
    except _Reject as exc:
        return dict(status="blocked", changed=False, code=exc.args[0])
    except Exception:
        return dict(status="blocked", changed=False, code="BLENDER_PROP_TARGET_UNAVAILABLE")


def _near(actual, expected, tolerance=1e-5):
    return len(actual) == len(expected) and all(abs(a - e) <= tolerance for a, e in zip(actual, expected))


def _node(material):
    candidates = [node for node in material.node_tree.nodes if node.type == "BSDF_PRINCIPLED"]
    _need(len(candidates) == 1, "BLENDER_PROP_MATERIAL_UNAVAILABLE")
    return candidates[0]


def _set_material(material, spec):
    if hasattr(material, "use_nodes") and not material.use_nodes:
        material.use_nodes = True
    node = _node(material)
    rgba = [*spec["color"], 1]
    material.diffuse_color = rgba
    node.inputs["Base Color"].default_value = rgba
    node.inputs["Metallic"].default_value = spec["metallic"]
    node.inputs["Roughness"].default_value = spec["roughness"]


def _material_values(material, spec):
    node = _node(material)
    rgba = list(node.inputs["Base Color"].default_value)
    metal = float(node.inputs["Metallic"].default_value)
    rough = float(node.inputs["Roughness"].default_value)
    _need(_near(rgba, [*spec["color"], 1]) and _near(material.diffuse_color, rgba)
          and _near((metal, rough), (spec["metallic"], spec["roughness"])),
          "BLENDER_PROP_MATERIAL_UNVERIFIED")
    return dict(role=spec["role"], color=rgba[:3], metallic=metal, roughness=rough)


def _roots(scene):
    children = scene.collection.children
    _need(len(children) <= 4096, "BLENDER_PROP_SCENE_TOO_LARGE")
    return tuple(child.session_uid for child in children)



def _observe(mesh, obj, collection, payload, expected_triangles):
    verts = [tuple(v.co) for v in mesh.vertices]
    polygons = list(mesh.polygons)
    faces = [list(p.vertices) for p in polygons]
    indices = [p.material_index for p in polygons]
    _need(len(verts) == len(payload["vertices"]) and
          all(_near(v, e, 5e-5) for v, e in zip(verts, payload["vertices"]))
          and faces == payload["faces"] and indices == payload["face_materials"],
          "BLENDER_PROP_GEOMETRY_UNVERIFIED")
    mesh.calc_loop_triangles()
    _need(len(mesh.loop_triangles) == expected_triangles and len(mesh.materials) == len(payload["materials"]),
          "BLENDER_PROP_GEOMETRY_UNVERIFIED")
    materials = [_material_values(m, spec) for m, spec in zip(mesh.materials, payload["materials"])]
    origin = list(obj.location)
    _need(_near(origin, (0, 0, 0)) and _near(obj.scale, (1, 1, 1)) and _near(obj.rotation_euler, (0, 0, 0))
          and obj.parent is None and len(obj.modifiers) == 0 and obj.data == mesh
          and list(collection.objects) == [obj], "BLENDER_PROP_OBJECT_UNVERIFIED")
    return dict(version=1, status="applied", changed=True, geometry_verified=True, object_count=1,
                content_id=payload["content_id"], name=obj.name, collection=collection.name,
                origin=origin, vertices=len(verts), faces=len(faces), triangles=len(mesh.loop_triangles),
                bounds={"min": [min(axis) for axis in zip(*verts)],
                        "max": [max(axis) for axis in zip(*verts)]},
                materials=materials, face_material_counts=[indices.count(i) for i in range(len(materials))])


def apply_prop_mesh(bpy, *, payload, target, if_match):
    """Make exactly one new mesh in the explicitly bound active scene."""
    try:
        triangles = _validate(payload, if_match)
        scene, before = _context(bpy)
        roots_before = _roots(scene)
        _need(type(target) is str and target == before[0], "BLENDER_PROP_TARGET_CHANGED")
        select_created = payload["select_created"]
        _need(not select_created or before[1:] == (None, ()), "BLENDER_PROP_SELECTION_NOT_EMPTY")
        names = (payload["name"], payload["collection"], payload["name"] + "_Mesh")
        palette = payload["materials"]
        material_names = [names[1] + "_" + m["role"] for m in palette]
        banks = (bpy.data.objects, bpy.data.collections, bpy.data.meshes)
        all_names = [*zip(banks, names), *((bpy.data.materials, n) for n in material_names)]
        _need(all(bank.get(name) is None for bank, name in all_names), "BLENDER_PROP_NAME_OCCUPIED")
    except _Reject as exc:
        return dict(status="blocked", changed=False, code=exc.args[0])
    except Exception:
        return dict(status="blocked", changed=False, code="BLENDER_PROP_PREFLIGHT_UNAVAILABLE")

    created = []
    selection = None

    def allocate(bank, name, *args):
        # If allocation raises before returning a ref, the final name checks still
        # prevent claiming that an unknown allocation was rolled back.
        item = bank.new(name, *args)
        created.append((bank, item))
        _need(item.name == name, "BLENDER_PROP_NAME_OCCUPIED")
        return item

    try:
        collection = allocate(bpy.data.collections, names[1])
        mats = []
        for name, spec in zip(material_names, palette):
            material = allocate(bpy.data.materials, name)
            _set_material(material, spec)
            mats.append(material)
        mesh = allocate(bpy.data.meshes, names[2])
        mesh.from_pydata(payload["vertices"], [], payload["faces"])
        for material in mats:
            mesh.materials.append(material)
        _need(len(mesh.polygons) == len(payload["face_materials"]), "BLENDER_PROP_GEOMETRY_UNVERIFIED")
        for polygon, index in zip(mesh.polygons, payload["face_materials"]):
            polygon.material_index = index
        mesh.update()
        obj = allocate(bpy.data.objects, names[0], mesh)
        collection.objects.link(obj)
        _observe(mesh, obj, collection, payload, triangles)
        _need(_context(bpy)[1] == before, "BLENDER_PROP_TARGET_CHANGED")
        scene.collection.children.link(collection)
        report = _observe(mesh, obj, collection, payload, triangles)
        roots = _roots(scene)
        _need(roots.count(collection.session_uid) == 1 and
              tuple(n for n in roots if n != collection.session_uid) == roots_before
              and _context(bpy)[1] == before, "BLENDER_PROP_RESTORE_UNVERIFIED")
        if select_created:
            layer = bpy.context.view_layer
            layer.update()
            _need(_context(bpy)[1] == before, "BLENDER_PROP_SELECTION_NOT_EMPTY")
            selection = (obj, layer)
            obj.select_set(True, view_layer=layer)
            layer.objects.active = obj
            _need(_context(bpy)[1] == (before[0], obj.session_uid, (obj.session_uid,)),
                  "BLENDER_PROP_SELECTION_UNVERIFIED")
        report["selected_created"] = select_created
        return report
    except Exception:
        restored = True
        if selection is not None:
            obj, layer = selection
            try:
                if _context(bpy)[1][0] == before[0]:
                    if layer.objects.active == obj:
                        layer.objects.active = None
                    obj.select_set(False, view_layer=layer)
                else:
                    restored = False
            except Exception:
                restored = False
        for bank, item in reversed(created):
            try:
                bank.remove(item, do_unlink=True)
            except Exception:
                restored = False
        try:
            restored = (restored and _context(bpy)[1] == before and _roots(scene) == roots_before
                        and all(bank.get(name) is None for bank, name in all_names))
        except Exception:
            restored = False
        if restored:
            return dict(status="failed", changed=False, code="BLENDER_PROP_ROLLED_BACK")
        return dict(status="unknown", changed=None, code="BLENDER_PROP_STATE_UNVERIFIED", check_before_retry=True)
