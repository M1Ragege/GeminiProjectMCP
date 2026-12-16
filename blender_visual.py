"""A selected static mesh, five *local* diagnostic views. No viewport capture.

The editor sends a small, nonce-bound geometry observation, never media or code.
Virtual cameras, studio shading, rasterization and PNG encoding stay in the worker.
The v1 publisher owns image indices, deadlines and the actual MCP attachments.
"""
from __future__ import annotations

import base64
import hashlib
from io import BytesIO
import json
import math
import re
import secrets

import outcomes


_VIEWS = ("front", "side", "back", "top", "perspective")
_SOURCE = "mesh_projection"
_REFUSALS = ("viewport_required", "select_one_mesh", "static_local_mesh_required",
             "hidden_mesh", "geometry_limit", "invalid_geometry", "deadline")


# Run only through Code Mode's native verified execute_code route. No operators,
# dependency-graph evaluation, file access, camera creation, selection or writes.
_PROGRAM = r'''
import hashlib
import json
import math
import time

class _Blocked(Exception):
    pass

def _state(c):
    window = c.window
    if window is None or len(window.screen.areas) > 32:
        raise _Blocked("viewport_required")
    def camera(o):
        if o is None:
            return None
        return [o.as_pointer(), [list(row) for row in o.matrix_world],
                o.data.as_pointer(), o.data.type, o.data.lens, o.data.ortho_scale,
                o.data.shift_x, o.data.shift_y, o.data.clip_start, o.data.clip_end]
    views = []
    for area in window.screen.areas:
        if area.type != "VIEW_3D":
            continue
        space = area.spaces.active
        regions = list(space.region_quadviews or [space.region_3d])
        if len(regions) > 4 or any(r is None for r in regions):
            raise _Blocked("viewport_required")
        views.append([area.as_pointer(), space.as_pointer(), camera(space.camera),
                      space.lens, space.clip_start, space.clip_end, space.shading.type,
                      [[r.view_perspective, list(r.view_location), list(r.view_rotation),
                        r.view_distance, r.view_camera_zoom, list(r.view_camera_offset)] for r in regions]])
    if not views:
        raise _Blocked("viewport_required")
    state = [window.as_pointer(), window.screen.as_pointer(), c.scene.as_pointer(),
             c.view_layer.as_pointer(), c.scene.frame_current, camera(c.scene.camera), views]
    return hashlib.sha256(json.dumps(state, allow_nan=False).encode()).hexdigest()

def _mesh(c, name):
    layer = c.view_layer
    if c.mode != "OBJECT" or len(layer.objects) > 256:
        raise _Blocked("select_one_mesh")
    o = layer.objects.active
    if (o is None or o.name != name or o.type != "MESH" or not o.select_get(view_layer=layer)
            or layer.objects.get(name) != o or c.scene.objects.get(name) != o
            or any(x != o and x.select_get(view_layer=layer) for x in layer.objects)):
        raise _Blocked("select_one_mesh")
    if not o.visible_get(view_layer=layer):
        raise _Blocked("hidden_mesh")
    m = o.data
    if (o.mode != "OBJECT" or o.modifiers or o.constraints or o.parent or m.shape_keys
            or m.is_editmode or o.instance_type != "NONE"
            or any(x.library or x.override_library or x.animation_data for x in (o, m))):
        raise _Blocked("static_local_mesh_required")
    if (not 3 <= len(m.vertices) <= 512 or not 1 <= len(m.polygons) <= 768
            or len(m.loops) > 2304 or len(o.material_slots) > 32):
        raise _Blocked("geometry_limit")
    if sum(p.loop_total - 2 for p in m.polygons) > 768:
        raise _Blocked("geometry_limit")
    verts = [list(o.matrix_world @ v.co) for v in m.vertices]
    if any(not math.isfinite(a) or abs(a)>1e9 for v in verts for a in v):
        raise _Blocked("invalid_geometry")
    mats = []
    for slot in o.material_slots:
        mat = slot.material
        mats.append(None if mat is None else list(mat.diffuse_color))
    faces = []
    for t in m.loop_triangles:
        i = m.polygons[t.polygon_index].material_index
        faces.append([*t.vertices, i if 0 <= i < len(mats) and mats[i] is not None else -1])
    if not faces or len(faces) != sum(p.loop_total - 2 for p in m.polygons):
        raise _Blocked("invalid_geometry")
    return [verts, faces, mats, o.hide_render]

def _main(token, name):
    end = time.monotonic()+1.0
    c = bpy.context
    try:
        before = _state(c)
        mesh = _mesh(c, name)
    except _Blocked as exc:
        body = {"blocked":exc.args[0]}
    else:
        # Loss of the viewport after sampling is NOT a preflight refusal.
        try:
            after = _state(c)
        except _Blocked:
            after = None
        body = {"before":before, "after":after, "mesh":mesh}
        if time.monotonic() > end and before == after:
            body = {"blocked":"deadline"}
    print(json.dumps([token, name, body], allow_nan=False, separators=(",",":")))
'''


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Conflicting fields.")
    return obj


def _vector(row, count):
    return (type(row) is list and len(row) == count
            and all(type(x) in (int, float) and -1e9 <= x <= 1e9 for x in row))


def _decode(wire, token, name):
    if (type(wire) is not dict or wire.keys() != {"executed", "result"}
            or wire["executed"] is not True or type(wire["result"]) is not str
            or not 1 <= len(wire["result"]) <= 90_000):
        return None
    packet = json.loads(wire["result"], object_pairs_hook=_unique)
    if (type(packet) is not list or len(packet) != 3 or packet[:2] != [token, name]
            or type(packet[2]) is not dict):
        return None
    data = packet[2]
    if data.keys() == {"blocked"} and data["blocked"] in _REFUSALS:
        return data
    if (data.keys() != {"before", "after", "mesh"} or type(data["before"]) is not str
            or not re.fullmatch("[0-9a-f]{64}", data["before"]) or data["before"] != data["after"]
            or type(data["mesh"]) is not list or len(data["mesh"]) != 4):
        return None
    verts, faces, mats, hidden = data["mesh"]
    if (type(verts) is not list or not 3 <= len(verts) <= 512 or not all(_vector(v, 3) for v in verts)
            or type(faces) is not list or not 1 <= len(faces) <= 768
            or type(mats) is not list or len(mats) > 32 or type(hidden) is not bool
            or any(m is not None and not _vector(m, 4) for m in mats)):
        return None
    for f in faces:
        if (type(f) is not list or len(f) != 4 or any(type(i) is not int for i in f)
                or len(set(f[:3])) != 3 or not all(0 <= i < len(verts) for i in f[:3])
                or not (f[3] == -1 or 0 <= f[3] < len(mats) and mats[f[3]] is not None)):
            return None
    return data


def _bounds(points):
    return [(min(axis), max(axis)) for axis in zip(*points)]


class _ProjectionLimit(ValueError):
    """Local bounded-work rejection. Never swallow a sandbox cancellation."""


def _camera(verts, view, size):
    """Blender axes: +Z up, front from -Y, right side from +X."""
    bounds = _bounds(verts)
    extent = max(hi-lo for lo, hi in bounds)
    if extent < 1e-9:
        raise _ProjectionLimit("invalid_geometry")
    center = [(lo+hi)*.5 for lo, hi in bounds]
    def project(v):
        x, y, z = [(a-c)/extent for a, c in zip(v, center)]
        if view == "perspective":
            # A virtual pinhole outside the unit bounding sphere; interpolate
            # reciprocal depth, not world distance, across projected triangles.
            inv = 1/(2.5-(x-y+z)/math.sqrt(3))
            return (x+y)*inv/math.sqrt(2), (-x+y+2*z)*inv/math.sqrt(6), inv
        return {"front": (x, z, -y), "side": (y, z, x),
                "back": (-x, z, y), "top": (x, y, z)}[view]
    projected = list(map(project, verts))
    (x0, x1), (y0, y1), _ = _bounds(projected)
    scale = .8*(size-16)/max(x1-x0, y1-y0, 1e-12)
    return [(size*.5 + (x-(x0+x1)*.5)*scale, (size-16)*.5 - (y-(y0+y1)*.5)*scale, z)
            for x, y, z in projected]


def _shade(vertices, face, mats):
    p, q, r = (vertices[i] for i in face[:3])
    a, b, c = [hi-lo for lo, hi in zip(p, q)]
    d, e, f = [hi-lo for lo, hi in zip(p, r)]
    x, y, z = b*f-c*e, c*d-a*f, a*e-b*d
    light = .35+.65*abs(x-2*y+3*z)/(math.sqrt(14)*max(1e-20, math.hypot(x, y, z)))
    base = (.48, .54, .65) if face[3] == -1 else mats[face[3]][:3]
    return tuple(round(255 * min(1, max(0, value*light))**(1/2.2)) for value in base)


def _draw(mesh, pose, size, check, budget):
    from PIL import Image, ImageDraw

    verts, faces, mats, _ = mesh
    projected = _camera(verts, pose, size)
    image = Image.new("RGB", (size, size), (24, 29, 39))
    pixels = image.load()
    depth = [-math.inf]*(size*size)
    count = 0
    for index, face in enumerate(faces):
        if index % 32 == 0:
            check()
        (ax, ay, az), (bx, by, bz), (cx, cy, cz) = (projected[i] for i in face[:3])
        det = (by-cy)*(ax-cx) + (cx-bx)*(ay-cy)
        if abs(det) < 1e-8:
            continue
        left, right = int(min(ax, bx, cx)), int(max(ax, bx, cx))
        top, bottom = int(min(ay, by, cy)), int(max(ay, by, cy))
        budget -= (right-left+1)*(bottom-top+1)
        if budget < 0:
            raise _ProjectionLimit("projection_limit")
        color = _shade(verts, face, mats)
        for y in range(top, bottom+1):
            if y % 32 == 0:
                check()
            u, v = (cx-bx)*(y+.5-cy), (ax-cx)*(y+.5-cy)
            for x in range(left, right+1):
                a = ((by-cy)*(x+.5-cx)+u)/det
                b = ((cy-ay)*(x+.5-cx)+v)/det
                if min(a, b, 1-a-b) < -1e-9:
                    continue
                z = a*az+b*bz+(1-a-b)*cz
                i = y*size+x
                if z > depth[i]:
                    if depth[i] == -math.inf:
                        count += 1
                    pixels[x, y] = color
                    depth[i] = z
    ImageDraw.Draw(image).text((5, size-16), "mesh / "+pose, fill=(225, 232, 246))
    return image, count, budget


def _images(data, poses, size, sheet, dimensions, check):
    from mcp.types import ImageContent
    from PIL import Image

    canvas = Image.new("RGB", dimensions, (16, 19, 24)) if sheet else None
    tiles, images = [], []
    budget = 2_000_000
    for i, pose in enumerate(poses):
        image, covered, budget = _draw(data["mesh"], pose, size, check, budget)
        xy = ((i % 3)*size, (i // 3)*size) if sheet else (0, 0)
        if sheet:
            canvas.paste(image, xy)
        else:
            images.append(image)
        tiles.append({"pose": pose, "xywh": [*xy, size, size], "silhouette_pixels": covered})
    if sheet:
        images.append(canvas)
    blocks = []
    for image in images:
        check()
        stream = BytesIO()
        image.save(stream, format="PNG")
        encoded = base64.b64encode(stream.getvalue()).decode("ascii")
        if len(encoded) > 2_000_000:
            raise _ProjectionLimit("projection_limit")
        blocks.append(ImageContent(type="image", mimeType="image/png", data=encoded))
    return tiles, blocks


def _available(review, needed):
    return (not review._sealed and not review.restore_failed and not review.restore_conflict
            and not review.capture_denied and len(review._requested_blocks)+needed <= 6)


def build_visual_api(*, execute_code, frame_review, check):
    """Only for the native Blender adapter. frame_review runs tiny callbacks on its owner loop."""
    def review_model(name: str, *, views: list[str] | None = None, size: int = 256,
                     mode: str = "sheet") -> dict:
        """Project ONE active selected static mesh. Use outcome_version=1, visual='auto'.

        views: front, side (+X), back, top, perspective. size: 128/192/256; mode: sheet/images.
        Returns v1 PNG frame IDs, not paths. No Blender render, camera edit or aesthetic verdict.
        Requires a writable native bridge, visible local mesh and an open 3D viewport.
        """
        if type(name) is not str or not 1 <= len(name) <= 200 or not name.isprintable() or not name.strip():
            raise ValueError("Use the exact selected mesh name.")
        poses = _VIEWS if views is None else views
        if (type(poses) not in (list, tuple) or not 1 <= len(poses) <= 5
                or any(type(p) is not str or p not in _VIEWS for p in poses)
                or len(set(poses)) != len(poses)):
            raise ValueError("Use 1..5 distinct views: front, side, back, top, perspective.")
        if type(mode) is not str or mode not in ("sheet", "images") or type(size) is not int or size not in (128,192,256):
            raise ValueError("Use sheet/images and size 128, 192 or 256.")
        if frame_review is None:
            raise ValueError("Request outcome_version=1 for manifest-backed images.")
        sheet = mode == "sheet"
        labels = ["contact_sheet"] if sheet else poses
        dimensions = (size*min(3, len(poses)), size*((len(poses)+2)//3)) if sheet else (size, size)

        def reserve(review):
            if not _available(review, len(labels)):
                raise ValueError("Unsafe capture state or not enough image slots. Inspect before retrying.")
            return [review.register_frame(source=_SOURCE, role="pose", pose=p, requested_size=dimensions)
                    for p in labels]

        check()
        refs = frame_review(reserve)

        def finish(review, *, blocks=(), error=None, unchanged=None):
            if review._sealed:
                return False
            if error is None and not _available(review, len(refs)):
                error = "CAPTURE_FAILED"
            if error is not None:
                if error == "STATE_UNCONFIRMED":
                    review.restore_conflict = True
                for ref in refs:
                    review.manifest.observe(ref, reason=error, restored=unchanged)
                return False
            for ref, block in zip(refs, blocks, strict=True):
                review.manifest.observe(ref, actual_source=_SOURCE, observed_size=dimensions,
                                        camera="virtual", restored=True)
                review._requested_blocks.append((ref, block))
            return True

        def refuse(reason, *, matched=None):
            frame_review(lambda r: finish(r, error="CAPTURE_FAILED", unchanged=matched))
            outcomes.record("blender", state="failed", issue=outcomes.Issue(
                "BLENDER_PREVIEW_BLOCKED", "verify", "error", "after_fix",
                "No preview. Check the selected mesh and limits: " + reason, dispatched=True))
            return {"status":"blocked", "reason":reason, "changed":False}

        token = secrets.token_hex(16)
        request = json.dumps([token, name])
        wire = execute_code(_PROGRAM + "\n_main(*json.loads(" + repr(request) + "))\n")
        check()
        try:
            data = _decode(wire, token, name)
        except (TypeError, ValueError, RecursionError, OverflowError):
            data = None
        if data is None:
            frame_review(lambda r: finish(r, error="STATE_UNCONFIRMED"))
            outcomes.record("blender", state="unknown", effect="unknown", issue=outcomes.Issue(
                "BLENDER_PREVIEW_UNKNOWN", "verify", "error", "inspect_first",
                "Unverified geometry or editor state. Inspect before retrying.", dispatched=True))
            return {"status":"unknown", "changed":None, "check_before_retry":True}
        if "blocked" in data:
            return refuse(data["blocked"])
        try:
            tiles, blocks = _images(data, poses, size, sheet, dimensions, check)
        except TimeoutError:
            raise
        except (_ProjectionLimit, ImportError, OSError) as exc:
            reason = str(exc) if str(exc) in ("projection_limit", "invalid_geometry") else "preview_unavailable"
            return refuse(reason, matched=True)
        check()
        if not frame_review(lambda r: finish(r, blocks=blocks)):
            raise ValueError("Frame publication unavailable. Inspect before retrying.")
        for i, tile in enumerate(tiles):
            tile["frame_id"] = refs[0 if sheet else i].frame_id
        verts, faces, mats, hidden = data["mesh"]
        payload = json.dumps(data["mesh"], allow_nan=False, separators=(",", ":")).encode()
        return {"status":"projected", "source":_SOURCE, "changed":False, "mode":mode,
                "camera_and_view_unchanged":True, "mesh_sha256":hashlib.sha256(payload).hexdigest(),
                "views":tiles, "vertices":len(verts), "triangles":len(faces),
                "material_slots":len(mats), "empty_slots":mats.count(None),
                "unassigned_triangles":sum(f[3] == -1 for f in faces),
                "viewport_visible":True, "object_hide_render":hidden,
                "shading":"opaque diffuse slot colors / virtual studio light",
                "scene_lighting":"not_checked", "material_appearance":"not_checked",
                "scene_occlusion":"not_checked", "blender_render":"not_run"}

    review_model.__qualname__ = "blender.review_model"
    return {"review_model": review_model}
