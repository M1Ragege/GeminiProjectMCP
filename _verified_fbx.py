"""Fixed Blender 1.8 transaction for the explicit verified transfer profile.

The source runs only through the authenticated, write-gated Blender command.
Never interpolate a user's identifier or path into executable syntax.
"""

import json


def transaction(action, token, **values):
    data = json.dumps({"action": action, "token": token, **values}, allow_nan=False)
    return "import json\nrequest = json.loads(" + repr(data) + ")\n" + _BODY


_BODY = r'''
import contextlib, hashlib, io, math, os, stat


def digest(value):
    return hashlib.sha256(repr((request["session"], value)).encode()).hexdigest()


def state():
    c = bpy.context
    layer = c.view_layer
    active = layer.objects.active
    if len(layer.objects) > 20000:
        raise ValueError("large_layer")
    selected = sorted(o.session_uid for o in layer.objects if o.select_get(view_layer=layer))
    result = {
        "context": digest((os.getpid(), c.scene.session_uid, layer.as_pointer())),
        "active": digest(active.session_uid if active else None),
        "selection": digest(selected),
        "mode": c.mode,
    }
    if request.get("asset_only") is True:
        dirty = bpy.data.is_dirty
        if type(dirty) is not bool:
            raise ValueError("dirty_unknown")
        result.update(dirty=dirty, layer_objects=digest(sorted(o.session_uid for o in layer.objects)))
    return result


def inventory(layer):
    roots = []
    members = {}
    for name in request["names"]:
        obj = layer.objects.get(name)
        if obj is None or obj.name != name:
            raise ValueError("missing")
        roots.append(obj)
        for item in [obj, *obj.children_recursive]:
            if (layer.objects.get(item.name) != item or not item.visible_get(view_layer=layer)
                    or item.hide_select or item.library or item.is_instancer
                    or item.type not in ("EMPTY", "MESH") or item.animation_data):
                raise ValueError("unsupported")
            members[item.name] = item
            if len(members) > 256:
                raise ValueError("large_model")
    points = []
    slots = textures = mesh_count = triangles = 0
    normals = True
    deps = bpy.context.evaluated_depsgraph_get()
    for item in members.values():
        if item.type != "MESH":
            continue
        if item.data.shape_keys or item.data.library or item.data.animation_data:
            raise ValueError("nonstatic")
        if any(m.type not in ("BEVEL", "SUBSURF", "SOLIDIFY", "TRIANGULATE", "WEIGHTED_NORMAL")
               or m.show_render != m.show_viewport for m in item.modifiers):
            raise ValueError("unsupported_modifier")
        mesh_count += 1
        source = item.evaluated_get(deps) if request["apply"] else item
        mesh = source.data
        matrix = source.matrix_world
        if (not mesh.polygons or matrix.to_3x3().determinant() <= 0
                or any(not math.isfinite(f) for row in matrix for f in row)):
            raise ValueError("degenerate")
        for corner in source.bound_box:
            points.append([sum(matrix[i][j] * corner[j] for j in range(3)) + matrix[i][3] for i in range(3)])
        for polygon in mesh.polygons:
            triangles += polygon.loop_total - 2
            if triangles > 500000:
                raise ValueError("large_mesh")
            length = polygon.normal.length
            normals &= math.isfinite(length) and abs(length - 1) < .001
        for slot in source.material_slots:
            slots += 1
            mat = slot.material
            if slots > 1024 or not mat or mat.library or mat.animation_data:
                raise ValueError("material")
            tree = mat.node_tree
            if not tree:
                continue
            if tree.animation_data or len(tree.nodes) > 64:
                raise ValueError("material")
            for node in tree.nodes:
                if node.type not in ("OUTPUT_MATERIAL", "BSDF_PRINCIPLED", "TEX_IMAGE",
                                     "NORMAL_MAP", "TEX_COORD", "MAPPING"):
                    raise ValueError("nonportable")
                if node.type == "TEX_IMAGE":
                    image = node.image
                    if not image or image.library or image.source != "FILE" or not image.packed_file:
                        raise ValueError("external_texture")
                    textures += 1
    if not points or not normals:
        raise ValueError("geometry")
    units = bpy.context.scene.unit_settings
    if units.system not in ("NONE", "METRIC"):
        raise ValueError("units")
    scale = 1.0 if units.system == "NONE" else units.scale_length
    lo = [min(p[i] for p in points) for i in range(3)]
    hi = [max(p[i] for p in points) for i in range(3)]
    pivot = roots[0].matrix_world.translation
    return roots[0], members, {
        "size_m": [(hi[i] - lo[i]) * scale for i in range(3)],
        "origin_m": [pivot[i] * scale for i in range(3)],
        "offset_m": [((hi[i] + lo[i]) * .5 - pivot[i]) * scale for i in range(3)],
        "unit_m": scale, "meshes": mesh_count, "triangles": triangles,
        "slots": slots, "packed_images": textures, "normals": normals,
    }


def export():
    layer = bpy.context.view_layer
    before = state()
    if before != request["before"] or before["mode"] != "OBJECT":
        return {"error": "STATE_CHANGED"}
    filepath = request["path"]
    parent = os.path.dirname(filepath)
    if (not os.path.basename(parent).startswith(".mcp-fbx-") or os.path.lexists(filepath)
            or not os.path.isdir(parent) or os.path.islink(parent)
            or (hasattr(os.path, "isjunction") and os.path.isjunction(parent))):
        return {"error": "DESTINATION_CHANGED"}
    try:
        first, members, metrics = inventory(layer)
    except Exception:
        return {"error": "UNSUPPORTED_SOURCE"}
    active = layer.objects.active
    selected = {o for o in layer.objects if o.select_get(view_layer=layer)}
    expected = set(members.values())
    asset_only = request.get("asset_only") is True
    if asset_only and (
            len(expected) != 1 or first.type != "MESH" or first.parent is not None or first.constraints
            or selected != expected or active != first or set(bpy.context.selected_objects) != expected):
        return {"error": "SINGLE_ACTIVE_MESH_REQUIRED"}
    if before != state():
        return {"error": "STATE_CHANGED"}
    finished = restored = False
    try:
        if not asset_only:
            for obj in selected - expected:
                obj.select_set(False, view_layer=layer)
            for obj in expected - selected:
                obj.select_set(True, view_layer=layer)
            layer.objects.active = first
        if (set(bpy.context.selected_objects) != expected or layer.objects.active != first
                or {o for o in layer.objects if o.select_get(view_layer=layer)} != expected
                or bpy.context.mode != "OBJECT"):
            raise ValueError("selection")
        with contextlib.redirect_stdout(io.StringIO()):
            finished = bpy.ops.export_scene.fbx(
                filepath=filepath, use_selection=True, object_types={"MESH", "EMPTY"},
                axis_forward="-Z", axis_up="Y", global_scale=1.0, apply_unit_scale=True,
                bake_space_transform=request["apply"], use_mesh_modifiers=request["apply"],
                path_mode="COPY", embed_textures=True, bake_anim=False) == {"FINISHED"}
    except Exception:
        finished = False
    finally:
        try:
            # Never restore into a different scene/layer or change the user's edit mode.
            if asset_only:
                # This branch never writes user selections or scene data, not even to restore.
                restored = state() == before
            elif state()["context"] == before["context"] and bpy.context.mode == "OBJECT":
                for obj in layer.objects:
                    if obj.select_get(view_layer=layer) != (obj in selected):
                        obj.select_set(obj in selected, view_layer=layer)
                layer.objects.active = active
                restored = state() == before
        except Exception:
            restored = False
    if not restored:
        return {"error": "RESTORE_UNVERIFIED"}
    if not finished:
        return {"error": "EXPORT_FAILED"}
    item = os.lstat(filepath)
    if (not stat.S_ISREG(item.st_mode) or item.st_nlink != 1 or not 0 < item.st_size <= request["max_bytes"]
            or len(os.listdir(parent)) != 1):
        return {"error": "STAGING_INVALID"}
    with open(filepath, "rb") as f:
        content = f.read(request["max_bytes"] + 1)
    if not content.startswith(b"Kaydara FBX Binary  \x00\x1a\x00") or len(content) != item.st_size:
        return {"error": "STAGING_INVALID"}
    return {
        "before": before, "after": state(), "metrics": metrics,
        "receipt": {"path": filepath, "selection_only": True, "exported": list(members), "bytes": item.st_size},
        "sha256": hashlib.sha256(content).hexdigest(),
    }


try:
    data = export() if request["action"] == "export" else {"state": state()}
except Exception:
    data = {"error": "UNKNOWN"}
print(json.dumps({"token": request["token"], "action": request["action"], "data": data}, allow_nan=False))
'''
