"""Closed, deterministic static prop recipes. No editor, file or network access.

The compiler returns a compact summary and a bounded native mesh payload.
Payload v1 uses Blender units and a single mesh; parts remain separate shells.
"""
from __future__ import annotations

import hashlib
import json
import math
import re


PROP_VERSION = 1
MAX_PARTS, MAX_MATERIALS = 12, 8
MAX_VERTICES, MAX_TRIANGLES = 512, 768
MAX_PAYLOAD_BYTES = 32_000
_SLUG = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_SEGMENTS = (8, 12, 16, 20, 24, 28, 32)


class PropRecipeError(ValueError):
    """An invalid recipe or stale confirmation, not an editor error."""


def _check(ok, message):
    if not ok:
        raise PropRecipeError(message)


def _fields(record, required, optional=()):
    _check(type(record) is dict and set(required) <= record.keys() <= set((*required, *optional)),
           "Unexpected or missing recipe fields.")


def _slug(text, max_length):
    _check(type(text) is str and len(text) <= max_length and _SLUG.fullmatch(text),
           "Names must be bounded ASCII identifiers.")
    return text


def _clean(value):
    return round(value, 6) or 0.0


def _number(value, low, high):
    _check(type(value) in (int, float) and low <= value <= high,
           "Recipe number is out of range or not finite.")
    return _clean(float(value))


def _vec(value, low, high):
    _check(type(value) in (tuple, list) and len(value) == 3,
           "Expected a vector with exactly three numbers.")
    return [_number(n, low, high) for n in value]


def _materials(roles):
    _check(type(roles) is dict and 1 <= len(roles) <= MAX_MATERIALS,
           "Use 1..8 material roles.")
    for role in roles:
        _slug(role, 20)
    result = []
    for role, values in sorted(roles.items()):
        _fields(values, ("color",), ("roughness", "metallic"))
        result.append(dict(role=role, color=_vec(values["color"], 0, 1),
                           roughness=_number(values.get("roughness", .5), 0, 1),
                           metallic=_number(values.get("metallic", 0), 0, 1)))
    return result


def _primitive(shape, size, segments):
    x, y, z = (n / 2 for n in size)
    if shape == "box":
        vertices = [(-x, -y, -z), (x, -y, -z), (x, y, -z), (-x, y, -z),
                    (-x, -y, z), (x, -y, z), (x, y, z), (-x, y, z)]
        faces = [(3, 2, 1, 0), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5),
                 (2, 3, 7, 6), (3, 0, 4, 7)]
        return vertices, faces

    n = segments
    ring = [(x * math.cos(i * math.tau / n), y * math.sin(i * math.tau / n)) for i in range(n)]
    vertices = [(a, b, -z) for a, b in ring]
    faces = [tuple(reversed(range(n)))]
    if shape == "cone":
        vertices.append((0, 0, z))
        faces.extend((i, (i + 1) % n, n) for i in range(n))
    else:
        vertices.extend((a, b, z) for a, b in ring)
        faces.append(tuple(range(n, 2 * n)))
        faces.extend((i, (i + 1) % n, (i + 1) % n + n, i + n) for i in range(n))
    return vertices, faces


def _transform(vertices, center, rotation):
    angles = [math.radians(n) for n in rotation]
    cx, cy, cz = (math.cos(a) for a in angles)
    sx, sy, sz = (math.sin(a) for a in angles)
    for x, y, z in vertices:
        y, z = cx * y - sx * z, sx * y + cx * z
        x, z = cy * x + sy * z, -sy * x + cy * z
        x, y = cz * x - sz * y, sz * x + cz * y
        yield [_clean(p + c) for p, c in zip((x, y, z), center)]


def _bounds(vertices):
    return {"min": [min(axis) for axis in zip(*vertices)],
            "max": [max(axis) for axis in zip(*vertices)]}


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")



def compile_prop_recipe(recipe):
    """Plan one new static prop, returning separate summary and trusted mesh payload."""
    _fields(recipe, ("name", "collection", "parts", "materials"), ("pivot", "select_created"))
    select_created = recipe.get("select_created", False)
    _check(type(select_created) is bool, "select_created must be a boolean.")
    name = _slug(recipe["name"], 40)
    collection = _slug(recipe["collection"], 40)
    _check(collection.startswith("PF_") and len(collection) > 3,
           "Use a new collection named PF_<identifier>.")
    pivot = recipe.get("pivot", "bottom")
    _check(pivot in ("bottom", "center"), "Pivot must be bottom or center.")
    materials = _materials(recipe["materials"])
    palette = {m["role"]: i for i, m in enumerate(materials)}
    parts = recipe["parts"]
    _check(type(parts) in (tuple, list) and 1 <= len(parts) <= MAX_PARTS, "Use 1..12 prop parts.")

    vertices, faces, face_materials, triangles = [], [], [], 0
    for part in parts:
        _fields(part, ("shape", "size", "material"), ("center", "rotation_deg", "segments"))
        shape, role = part["shape"], part["material"]
        _check(shape in ("box", "cylinder", "cone"), "Unsupported prop primitive.")
        _check(type(role) is str and role in palette, "Each part must use a declared material role.")
        segments = part.get("segments", 16)
        _check(("segments" not in part and shape == "box") or
               (shape != "box" and type(segments) is int and segments in _SEGMENTS),
               "Use 8..32 segments in steps of 4 on cylinder or cone only.")
        size = _vec(part["size"], .001, 100)
        center = _vec(part.get("center", (0, 0, 0)), -100, 100)
        rotation = _vec(part.get("rotation_deg", (0, 0, 0)), -360, 360)
        v, f = _primitive(shape, size, segments)
        offset = len(vertices)
        triangles += sum(len(face) - 2 for face in f)
        _check(offset + len(v) <= MAX_VERTICES and triangles <= MAX_TRIANGLES,
               "The prop exceeds 512 vertices or 768 triangles.")
        vertices.extend(_transform(v, center, rotation))
        faces.extend([offset + i for i in face] for face in f)
        face_materials.extend([palette[role]] * len(f))
    _check(len(set(face_materials)) == len(materials), "Every declared material role must be used.")

    box = _bounds(vertices)
    origin = [(lo + hi) / 2 for lo, hi in zip(box["min"], box["max"])]
    if pivot == "bottom":
        origin[2] = box["min"][2]
    vertices = [[_clean(n - o) for n, o in zip(v, origin)] for v in vertices]
    box = _bounds(vertices)

    payload = dict(version=PROP_VERSION, name=name, collection=collection, pivot=pivot,
                   vertices=vertices, faces=faces, materials=materials, face_materials=face_materials,
                   select_created=select_created)
    body = _encoded(payload)
    _check(len(body) + 90 <= MAX_PAYLOAD_BYTES, "The prop mesh request exceeds the payload budget.")
    digest = hashlib.sha256(body).hexdigest()
    payload["content_id"] = digest
    counts = [face_materials.count(i) for i in range(len(materials))]
    summary = dict(version=PROP_VERSION, status="planned", effect="none", changed=False,
                   name=name, collection=collection, pivot=pivot, if_match=digest, parts=len(parts),
                   dimensions=[_clean(hi - lo) for lo, hi in zip(box["min"], box["max"])],
                   bounds=box, vertices=len(vertices), faces=len(faces), triangles=triangles,
                   materials=[m["role"] for m in materials], face_material_counts=counts,
                   units="blender_units", select_created=select_created, destination="unverified",
                   limitations=["separate_shells", "no_boolean_union"])
    return {"summary": summary, "payload": payload}


def require_prop_plan(plan, if_match):
    """Reject a stale or malformed confirmation before native I/O."""
    _check(type(if_match) is str and if_match == plan["summary"]["if_match"],
           "The prop plan hash does not match. Review a new plan before applying.")


def _near(value, expected, tolerance):
    return (type(value) in (int, float) and expected - tolerance <= value <= expected + tolerance)


def _near_vec(value, expected, tolerance):
    return (type(value) in (list, tuple) and len(value) == len(expected)
            and all(_near(n, e, tolerance) for n, e in zip(value, expected)))


def verify_prop_receipt(plan, raw):
    """Validate a native readback. False is unverified, never advice to retry."""
    s, payload = plan["summary"], plan["payload"]
    if (type(raw) is not dict or type(raw.get("version")) is not int or raw["version"] != PROP_VERSION
            or raw.get("status") != "applied" or raw.get("changed") is not True
            or raw.get("content_id") != s["if_match"]
            or raw.get("geometry_verified") is not True or raw.get("selected_created") is not s["select_created"]
            or any(raw.get(k) != s[k] for k in ("name", "collection"))
            or type(raw.get("object_count")) is not int or raw["object_count"] != 1
            or any(type(raw.get(k)) is not int or raw[k] != s[k] for k in ("vertices", "faces", "triangles"))
            or not _near_vec(raw.get("origin"), (0, 0, 0), 1e-5)):
        return False
    box = raw.get("bounds")
    if type(box) is not dict or any(not _near_vec(box.get(k), s["bounds"][k], 5e-5)
                                    for k in ("min", "max")):
        return False
    counts = raw.get("face_material_counts")
    if type(counts) is not list or any(type(n) is not int for n in counts) or counts != s["face_material_counts"]:
        return False
    roles, expected = raw.get("materials"), payload["materials"]
    return (type(roles) is list and len(roles) == len(expected)
            and all(type(a) is dict and a.get("role") == b["role"]
                    and _near_vec(a.get("color"), b["color"], 1e-5)
                    and all(_near(a.get(k), b[k], 1e-5) for k in ("metallic", "roughness"))
                    for a, b in zip(roles, expected)))
