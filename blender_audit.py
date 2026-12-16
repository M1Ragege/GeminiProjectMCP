"""B03 source-only audit. No editor SDK, file access or mutation.

The Code Mode callback supplies one already-authorized, budgeted B01 snapshot
with its private current-frame observation. The 256-row limit is local, not a
wire limit. Only named source objects are examined: the report is always partial.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import math
from typing import Any

from _blender_read_observation import ReadObservation


@dataclass(frozen=True, slots=True)
class ObservedSnapshot:
    data: object
    observation: ReadObservation


MAX_ROOTS = 64
MAX_OBJECTS = 256
MAX_EXAMPLES = 10
MAX_JSON_CHARS = 8192
_MAX_COUNT = (2**53 - 1) // MAX_ROOTS  # Even the sum of all selected source counts is JSON-exact.
_CHECKS = ("geometry", "topology", "uv", "materials", "rig", "animation")
_COUNTS = ("vertices", "edges", "polygons", "material_slots")
_TYPES = frozenset(("MESH", "CURVE", "SURFACE", "META", "FONT", "CURVES", "POINTCLOUD", "VOLUME",
                    "GPENCIL", "GREASEPENCIL", "ARMATURE", "LATTICE", "EMPTY", "LIGHT", "LIGHT_PROBE",
                    "CAMERA", "SPEAKER"))
_CM_PER_UNIT = {"m": 100, "cm": 1, "mm": .1, "km": 100000, "ft": 30.48, "in": 2.54, "yd": 91.44}
_UNIT_ALIASES = {"meters": "m", "centimeters": "cm", "millimeters": "mm", "feet": "ft", "inches": "in"}
_SIZE_REL_TOL = 1e-6  # Source float rounding, scale independent; never equate zero to a positive size.


def _name(value):
    return isinstance(value, str) and 1 <= len(value) <= 200 and value.isprintable() and bool(value.strip())


def _vector(value, *, positive=False):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    for n in value:
        if type(n) not in (float, int) or (type(n) is int and n.bit_length() > 53):
            return None
        if not math.isfinite(n) or n < 0 or (positive and n == 0):
            return None
    return list(value)


def _same_size(left, right, scale=1):
    for value, target in zip(left, right, strict=True):
        scaled = value * scale
        if not math.isfinite(scaled) or (value and not scaled):
            return False
        if not math.isclose(scaled, target, rel_tol=_SIZE_REL_TOL, abs_tol=0.0):
            return False
    return True


def _size(row):
    """Reconcile explicit sources. cm is only a cross-check, never an implicit scene unit."""
    unit = None
    for key in ("unit", "units"):
        if key not in row:
            continue
        raw = row[key]
        if not isinstance(raw, str) or len(raw) > 16:
            return None, None
        name = raw.lower()
        symbol = _UNIT_ALIASES.get(name, name)
        if symbol not in _CM_PER_UNIT or (unit is not None and symbol != unit):
            return None, None
        unit = symbol
    dimensions = _vector(row.get("dimensions"))
    if "size_cm" in row:
        cm = _vector(row["size_cm"])
        if cm is None:
            return None, None
        if "dimensions" not in row:
            return (cm, "cm") if unit in (None, "cm") else (None, None)
        if dimensions is None or not unit or not _same_size(dimensions, cm, _CM_PER_UNIT[unit]):
            return None, None
    return (dimensions, unit) if dimensions is not None else (None, None)


def _validate(names, profile, max_triangles, expected_size, checks):
    if not isinstance(names, (list, tuple)) or not 1 <= len(names) <= MAX_ROOTS or not all(map(_name, names)):
        raise ValueError("invalid_names: expected 1..64 explicit object names (1..200 printable characters).")
    if profile not in ("unity_static", "unity_rigged"):
        raise ValueError("invalid_profile: expected unity_static or unity_rigged.")
    if max_triangles is not None and (type(max_triangles) is not int or max_triangles < 1):
        raise ValueError("invalid_max_triangles: expected a positive integer.")
    if expected_size is not None and _vector(expected_size, positive=True) is None:
        raise ValueError("invalid_expected_size: expected three positive finite values in the reported source unit.")
    if checks is None:
        checks = _CHECKS[:4] if profile == "unity_static" else _CHECKS
    if not isinstance(checks, (list, tuple)) or not 1 <= len(checks) <= len(_CHECKS) or any(
        key not in _CHECKS for key in checks
    ):
        raise ValueError("invalid_checks: expected geometry/topology/uv/materials/rig/animation.")
    return tuple(dict.fromkeys(names)), tuple(dict.fromkeys(checks))


def _failed(data):
    status = data.get("status")
    return (bool(data.get("error") or data.get("errors"))
            or any(data.get(k, True) is not True for k in ("success", "ok", "operation_ok", "callSucceeded"))
            or any(data.get(k, False) is not False for k in ("isError", "is_error"))
            or (isinstance(status, str) and status.lower() in ("error", "failed", "failure")))


def _incomplete(data):
    return (data.get("status") not in (None, "ok", "success", "complete", "completed")
            or data.get("complete", True) is not True or data.get("truncated_reason") not in (None, "")
            or any(data.get(k, False) is not False for k in (
                "partial", "truncated", "objects_truncated", "structured_truncated", "has_more"
            )))


def _select(snapshot, roots, *, classify_absence=True):
    """Never infer absence from a truncated, duplicate, malformed or failed selection."""
    reasons = set()
    if not isinstance(snapshot, dict) or _failed(snapshot) or not isinstance(snapshot.get("objects"), list):
        return [], len(roots), 0, {"snapshot_unavailable"}
    rows = snapshot["objects"]
    if len(rows) > MAX_OBJECTS:
        reasons.add("object_limit")
    if (_incomplete(snapshot) or snapshot.get("unknown_names", []) != []
            or any(key in snapshot and (type(snapshot[key]) is not int or snapshot[key] != len(rows))
                   for key in ("matched", "object_count", "total_objects", "total"))):
        reasons.add("source_incomplete")
    found = {}
    for row in rows[:MAX_OBJECTS]:
        if not isinstance(row, dict) or not _name(row.get("name")):
            reasons.add("malformed_object")
            continue
        name = row["name"]
        if name not in roots:
            continue
        if name in found or _failed(row) or _incomplete(row):
            found[name] = None
            reasons.add("ambiguous_or_incomplete_object")
        else:
            found[name] = row
    absent = set(roots) - found.keys()
    if classify_absence and (absent or "missing" in snapshot):
        declared = snapshot.get("missing")
        # Only a complete B01 projection over exactly the requested objects proves absence.
        if (not isinstance(declared, list) or len(declared) != len(absent)
                or not all(map(_name, declared)) or set(declared) != absent
                or (absent and (len(found) != len(rows) or snapshot.get("truncated") is not False
                                or snapshot.get("unknown_names") != [] or "matched" not in snapshot))):
            reasons.add("source_incomplete")
    selected = [found[n] for n in roots if found.get(n) is not None]
    missing = len(roots) - len(selected)
    return selected, missing if reasons else 0, min(MAX_OBJECTS, len(rows)), reasons


def _count(sources, *keys):
    values = [source[k] for source in sources for k in keys if k in source]
    if not values or any(type(v) is not int or not 0 <= v <= _MAX_COUNT or v != values[0] for v in values):
        return None
    return values[0]


def _facts(row):
    mesh = row.get("mesh")
    if not isinstance(mesh, dict) or _failed(mesh) or _incomplete(mesh):
        mesh = {}
    kind = row.get("type")
    if not isinstance(kind, str) or len(kind) > 32 or kind not in _TYPES:
        kind = None
    dimensions, unit = _size(row)
    slots = []
    for key in ("materials", "material_slots", "material_slot_count"):
        if key in row:
            value = row[key]
            slots.append({"slots": len(value) if isinstance(value, list) else value})
    return {
        "name": row["name"], "type": kind, "dimensions": dimensions, "unit": unit,
        "visible": row.get("visible") if type(row.get("visible")) is bool else None,
        "vertices": _count((row, mesh), "vertices", "vertex_count"),
        "edges": _count((row, mesh), "edges", "edge_count"),
        "polygons": _count((row, mesh), "polygons", "polygon_count"),
        "material_slots": _count(slots, "slots"),
    }


def _native_facts(row):
    # Snapshot dimensions lack a physical unit. Only the installed schema's
    # raw Mesh vertices/polygons are counts. 'materials' omits unassigned slots.
    shaped = {k: row[k] for k in ("name", "type", "visible", "dimensions") if k in row}
    mesh = row.get("mesh")
    if row.get("type") == "MESH" and type(mesh) is dict and mesh.keys() == {"vertices", "polygons"}:
        shaped["mesh"] = mesh
    facts = _facts(shaped)
    materials = row.get("materials")
    facts["material_assignments"] = (len(materials) if type(materials) is list and len(materials) <= MAX_OBJECTS
                                     and all(map(_name, materials)) else None)
    return facts


def _bound(report, facts, reasons, unknown_names=None):
    examples = facts[:MAX_EXAMPLES]
    if len(facts) > MAX_EXAMPLES:
        reasons.add("example_limit")
    names = [] if unknown_names is None else unknown_names[:MAX_EXAMPLES]
    if unknown_names is not None and len(unknown_names) > MAX_EXAMPLES:
        reasons.add("unknown_name_limit")
    while True:
        report["examples"] = examples
        report["coverage"]["examples_omitted"] = len(facts) - len(examples)
        if unknown_names is not None:
            report["unknown_names"] = names
            report["coverage"]["unknown_names_omitted"] = len(unknown_names) - len(names)
        report["truncated"] = bool(reasons - {"completeness_unverified"})
        report["reasons"] = sorted(reasons)
        if len(json.dumps(report, allow_nan=False)) <= MAX_JSON_CHARS:
            return report
        # Only these lists can contain unbounded encoded text (e.g. Unicode names).
        reasons.add("output_budget")
        if len(names) > len(examples):
            names.pop()
        else:
            examples.pop()


def audit_asset(
    names: list[str] | tuple[str, ...], profile: str = "unity_static", max_triangles: int | None = None,
    expected_size: list[float] | tuple[float, ...] | None = None, checks: list[str] | tuple[str, ...] | None = None,
    *, world_snapshot: Callable[..., dict[str, Any] | ObservedSnapshot],
) -> dict[str, Any]:
    """Read one B01 selection. Propagate permission, deadline and resource-limit failures without retry."""
    roots, selected_checks = _validate(names, profile, max_triangles, expected_size, checks)
    snapshot = world_snapshot(names=list(roots), max_items=MAX_OBJECTS)
    observed = isinstance(snapshot, ObservedSnapshot)
    if observed:
        evidence = snapshot.observation
        data = snapshot.data if evidence.rows_eligible else None
        selected, _, scanned, reasons = _select(data, roots, classify_absence=False)
        facts = [_native_facts(row) for row in selected]
        reasons.add(evidence.reason_code)
        hits = {item["name"] for item in facts}
        unknown_names = [root for root in roots if root not in hits]
        unverified = len(unknown_names)
    else:
        selected, unverified, scanned, reasons = _select(snapshot, roots)
        facts = [_facts(row) for row in selected]
        unknown_names = None
    complete = not observed and not reasons and len(facts) == len(roots)
    metrics = {"triangles_evaluated": None}
    for key in _COUNTS:
        values = [item[key] for item in facts]
        metrics[key] = sum(values) if complete and None not in values else None

    # Counts are source data only: no inferred triangulation, texture validity,
    # UV quality, rigging or animation coverage from generic scene metadata.
    unknown = {check: "addon_extension_required" for check in selected_checks if check != "geometry"}
    if "geometry" in selected_checks:
        unknown["triangles_evaluated"] = "addon_extension_required"
        if not complete or any(item[k] is None for item in facts for k in
                               ("type", "dimensions", "unit", "visible", "vertices", "edges", "polygons")):
            unknown["geometry"] = "source_metrics_incomplete"
    if not complete:
        unknown["selection"] = "source_incomplete" if reasons else "missing_root"
    has_children = any(row.get("children") for row in selected)
    if has_children:
        unknown["hierarchy"] = "named_objects_only"
    if max_triangles is not None:
        metrics["within_triangle_limit"] = None
        unknown["max_triangles"] = "addon_extension_required"
    if expected_size is not None:
        metrics["source_size_matches"] = None
        if complete and len(facts) == 1 and not has_children and facts[0]["unit"] is not None:
            metrics["source_size_matches"] = _same_size(facts[0]["dimensions"], expected_size)
        else:
            unknown["expected_size"] = "size_or_unit_unverified"

    coverage = {"scope": "named_objects_only", "requested": len(roots), "scanned": scanned,
                "matched": len(facts), "unverified": unverified}
    if observed:
        coverage.update(source_complete=False if evidence.source_complete is False else None,
                        observation=evidence.state)
    else:
        coverage["missing"] = len(roots) - len(facts) - unverified
    return _bound({
        "status": "partial", "source": "world_snapshot", "profile": profile, "metrics": metrics,
        "coverage": coverage,
        "unknown": [{"check": k, "reason_code": v} for k, v in sorted(unknown.items())],
    }, facts, reasons, unknown_names)
