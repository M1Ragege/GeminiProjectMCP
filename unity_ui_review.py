"""One Overlay Canvas, parent-first RectTransforms, bottom-left pixel coordinates.

review_ui(layout, sizes=[[390,844], {"size":[1920,1080],"safe_area":[0,0,1920,1080]}])
layout = {"render_mode":"overlay", "scaler":{"mode":"constant","factor":1},
          "rects":[{"id":1,"anchor_min":[0,0],"anchor_max":[1,1],
                    "pivot":[.5,.5],"position":[0,0],"size_delta":[-16,-16]}]}
'screen' scaler: reference:[w,h], fit:'match' (+match:0..1), 'expand' or 'shrink'.
Optional rect keys: parent (0 = root), active, graphic, mask, tmp:{font,preferred?},
group:{kind,control:[x,y]}, fitter:[x,y], scroll:{viewport,content,axes:[x,y]}.
All transforms assumed unrotated, unit local scale. Never simulates reflow or glyphs.
Current reader requires the optional ProjectFilesUI Editor tool. No C# evaluation,
resize, forced rebuild, capture, disk I/O or inferred visual verification here.
"""
from collections import Counter
import json
import secrets

from project_scopes import normalize_rel_path
from workspace import WorkspaceError


_DEFAULTS = ((390, 844), (844, 390), (1024, 768), (1920, 1080))
_RECT = {"id", "anchor_min", "anchor_max", "pivot", "position", "size_delta"}
_OPTIONS = {"parent", "active", "graphic", "mask", "tmp", "group", "fitter", "scroll"}
_SHOT = "unity_screenshot(capture_source='game_view', auto_resize_game_view=False, include_overlay_ui=True)"


class _InvalidUI(ValueError):
    """Malformed caller layout or metrics. Deadline/cancellation errors must propagate."""


def _need(valid, message="Invalid UI layout or unsupported field."):
    if not valid:
        raise _InvalidUI(message)


def _shape(row, required, optional=()):
    _need(type(row) is dict and required <= row.keys() and row.keys() - required <= set(optional))


def _array(row, n=2):
    return type(row) in (tuple, list) and len(row) == n


def _number(x, low, high):
    # Bounds also reject NaN, infinities, booleans and oversized integers.
    return type(x) in (int, float) and low <= x <= high


def _vector(row, low=-100000, high=100000, n=2):
    _need(_array(row, n) and all(_number(v, low, high) for v in row))
    return list(row)


def _identifier(x):
    return type(x) is int and -(2**31) <= x < 2**31


def _size(dims):
    _need(_array(dims) and all(type(d) is int and 100 <= d <= 7680 for d in dims),
          "Use [width, height] in pixels, each integer 100..7680.")
    return list(dims)


def _target(value):
    if not isinstance(value, dict):
        return _size(value), None
    _shape(value, {"size", "safe_area"})
    w, h = _size(value["size"])
    area = _vector(value["safe_area"], 0, 7680, 4)
    _need(area[0] < area[2] <= w and area[1] < area[3] <= h,
          "safe_area is [left, bottom, right, top] inside the screen in pixels.")
    return [w, h], area


def _scale(scaler, size, observed):
    _need(type(scaler) is dict)
    if observed:
        _shape(scaler, {"driver", "factor"})
        _need(scaler["driver"] in ("none", "ConstantPixelSize", "ScaleWithScreenSize", "ConstantPhysicalSize"))
    elif scaler.get("mode") == "screen":
        match = scaler.get("fit") == "match"
        _shape(scaler, {"mode", "reference", "fit"} | ({"match"} if match else set()))
        ref = _vector(scaler["reference"], 1, 32768)
        x, y = size[0] / ref[0], size[1] / ref[1]
        if match:
            t = scaler["match"]
            _need(_number(t, 0, 1))
            # CanvasScaler interpolates in log space.
            return x ** (1 - t) * y ** t
        _need(scaler["fit"] in ("expand", "shrink"))
        return min(x, y) if scaler["fit"] == "expand" else max(x, y)
    else:
        _shape(scaler, {"mode", "factor"})
        _need(scaler["mode"] == "constant")
    _need(_number(scaler["factor"], .0001, 10000))
    return scaler["factor"]


def _validate(rect, seen, observed):
    _shape(rect, _RECT | ({"box", "parent", "graphic", "active", "mask"} if observed else set()), _OPTIONS)
    parent = rect.get("parent", 0)
    _need(_identifier(parent) and parent in seen and _identifier(rect["id"]) and rect["id"] not in seen,
          "Use unique nonzero Int32 IDs; parents must precede children (0 = Canvas).")
    for key in ("active", "graphic", "mask"):
        _need(type(rect.get(key, False)) is bool)
    for key in ("anchor_min", "anchor_max", "pivot"):
        _vector(rect[key], -16, 16)
    for key in ("position", "size_delta"):
        _vector(rect[key])
    if observed:
        _vector(rect["box"], -1e8, 1e8, 4)
    if "tmp" in rect:
        label = rect["tmp"]
        if observed:
            _shape(label, {"font", "overflow", "cut"})
            _need(type(label["overflow"]) is bool and type(label["cut"]) is bool)
        else:
            _shape(label, {"font"}, {"preferred"})
            if "preferred" in label:
                _vector(label["preferred"], 0)
        _need(_number(label["font"], 0, 10000))
    if "group" in rect:
        group = rect["group"]
        _shape(group, {"kind", "control"})
        _need(group["kind"] in ("horizontal", "vertical", "grid"))
        _need(_array(group["control"]) and all(type(b) is bool for b in group["control"]))
    if "fitter" in rect:
        _need(_array(rect["fitter"]) and all(x in ("free", "minimum", "preferred") for x in rect["fitter"]))
    if "scroll" in rect:
        scroll = rect["scroll"]
        _shape(scroll, {"viewport", "content", "axes"})
        _need(_identifier(scroll["viewport"]) and _identifier(scroll["content"])
              and _array(scroll["axes"]) and all(type(x) is bool for x in scroll["axes"]))


def _project(r, parent, scale):
    # RectTransform.anchoredPosition is relative to its pivot's anchor reference.
    lo, hi = [], []
    for axis in (0, 1):
        span = parent[axis + 2] - parent[axis]
        a, b = r["anchor_min"][axis], r["anchor_max"][axis]
        pivot, delta = r["pivot"][axis], r["size_delta"][axis]
        origin = parent[axis] + span * a + scale * (r["position"][axis] - delta * pivot)
        lo.append(origin)
        hi.append(origin + (b - a) * span + scale * delta)
    return lo + hi


def _inside(parent, child):
    return all(parent[i] <= child[i] + .01 and child[i + 2] <= parent[i + 2] + .01 for i in (0, 1))


def _intersection(a, b):
    return [max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])]


def _visible(box):
    return box[2] > box[0] + .01 and box[3] > box[1] + .01


def _analyze(layout, targets, observed, limit, min_px, check, capacity=64):
    _shape(layout, {"render_mode", "scaler", "rects"})
    rects = layout["rects"]
    _need(layout["render_mode"] == "overlay" and type(rects) in (list, tuple) and 1 <= len(rects) <= capacity,
          f"Supply one Screen Space Overlay Canvas with 1..{capacity} RectTransforms.")
    nodes, ancestors = {0: {}}, {0: ()}
    components = Counter()
    for row in rects:
        check()
        _validate(row, nodes, observed)
        parent = row.get("parent", 0)
        _need(len(ancestors[parent]) < 256, "Layout exceeds 256 levels.")
        ancestors[row["id"]] = (*ancestors[parent], parent)
        nodes[row["id"]] = row
        components.update(k for k in ("tmp", "group", "fitter", "scroll") if k in row)
        components["mask"] += int(row.get("mask", False))
    examples, summaries, counts = [], [], Counter()
    pairs = 0
    for index, (size, safe) in enumerate(targets):
        scale = _scale(layout["scaler"], size, observed)
        screen = [0, 0, *size]
        boxes, masks, graphics = {0: screen}, {0: None}, {}
        summary = dict(size=size, safe_area=safe, scale=scale, checked=0, dynamic=0, issues=0)
        summaries.append(summary)
        for row in rects:
            check()
            ident, parent = row["id"], row.get("parent", 0)
            if parent not in boxes or not row.get("active", True):
                continue

            def flag(kind, **facts):
                summary["issues"] += 1
                counts[kind] += 1
                if len(examples) < limit:
                    examples.append(dict(kind=kind, id=ident, size_index=index, **facts))

            summary["checked"] += 1
            if any(not 0 <= x <= 1 for x in row["pivot"]):
                flag("pivot_outside_rect")
            if any(not 0 <= a <= b <= 1 for a, b in zip(row["anchor_min"], row["anchor_max"])):
                flag("anchors_outside_or_reversed")
            driver = nodes[parent].get("group")
            if driver or "fitter" in row:
                summary["dynamic"] += 1
            if driver and "fitter" in row and any(
                    a and b != "free" for a, b in zip(driver["control"], row["fitter"])):
                flag("layout_fitter_conflict_risk")
            if "scroll" in row:
                scroll = row["scroll"]
                vp, content = scroll["viewport"], scroll["content"]
                if (not vp or not content or vp not in nodes or content not in nodes or
                        (vp != ident and ident not in ancestors[vp]) or vp not in ancestors[content]):
                    flag("scroll_hierarchy_invalid")
                elif not nodes[vp].get("mask", False):
                    flag("scroll_viewport_unmasked")
                if not any(scroll["axes"]):
                    flag("scroll_axes_disabled")
            box = row["box"] if observed else _project(row, boxes[parent], scale)
            if not _visible(box):
                flag("empty_or_inverted")
                # Zero-sized parents may still have visible independent children.
            boxes[ident] = box
            mask = masks[parent]
            masks[ident] = (box if mask is None else _intersection(mask, box)) if row.get("mask") else mask
            if not _inside(screen, box):
                flag("outside_screen", box=[round(x, 2) for x in box])
            if safe and not _inside(safe, box):
                flag("outside_safe_area")
            if mask is not None and not _inside(mask, box):
                flag("viewport_clipping_risk")
            if "tmp" in row:
                label = row["tmp"]
                px = label["font"] * scale
                if px < min_px:
                    flag("small_text_risk", font_px=round(px, 2))
                if observed:
                    if label["cut"]:
                        flag("tmp_reports_truncation")
                    if label["overflow"]:
                        flag("tmp_reports_overflow")
                elif "preferred" in label and any(
                        label["preferred"][i] * scale > box[i+2] - box[i] + .01 for i in (0, 1)):
                    flag("text_fit_risk")
            if row.get("graphic", False) or "tmp" in row:
                visible = _intersection(box, screen)
                if mask is not None:
                    visible = _intersection(visible, mask)
                if _visible(visible):
                    pairs += len(graphics.get(parent, ()))
                    _need(pairs <= 500000, "Split the estimate into smaller sibling groups or fewer sizes.")
                    for sibling, previous in graphics.get(parent, ()):
                        if _visible(_intersection(previous, visible)):
                            flag("sibling_overlap_risk", other=sibling)
                    graphics.setdefault(parent, []).append((ident, visible))
        summary["skipped_inactive"] = len(rects) - summary["checked"]
    return dict(render_mode="overlay", canvas_count=1, rect_count=len(rects), components=dict(components),
                sizes=summaries, scaler=dict(layout["scaler"]), min_text_px=min_px,
                issue_count=sum(counts.values()), counts=dict(counts), issues=examples,
                truncated=sum(counts.values()) > len(examples), coverage="active_axis_aligned_rects",
                limitations=["no_pixel_proof", "sibling_graphics_only", "font_size_heuristic",
                             "no_contrast_or_glyph_check", "no_reflow_simulation", "rectangular_mask_bounds"])


def _scene(ws, scene):
    if (not isinstance(scene, str) or len(scene) > 512 or not scene.isprintable()
            or not scene.startswith("Assets/") or not scene.endswith(".unity") or normalize_rel_path(scene) != scene
            or any(part.endswith((" ", ".")) for part in scene.split("/"))
            or ws.active_scope().is_file_excluded(scene.casefold())):
        raise WorkspaceError("UNITY_UI_SCENE_SCOPE: specify an allowed scene under Assets.")


def _summary(data, req, limit, min_px):
    _shape(data, {"version","assets","scene","canvas","nonce","playing","screen","safe_area","scaler","summary"})
    _need(all(type(data[k]) is type(req[k]) and data[k] == req[k]
              for k in ("version","assets","scene","canvas","nonce")))
    _need(type(data["playing"]) is bool)
    size, safe = _target({"size": data["screen"], "safe_area": data["safe_area"]})
    scale = _scale(data["scaler"], size, True)
    item = data["summary"]
    _shape(item, {"total","inspected","skipped","nested","scaled","rotated","components",
                  "counts","issues","examples","overlapLimited"})
    _need(type(item["total"]) is int)
    for k in ("total","inspected","skipped","nested","scaled","rotated"):
        _need(type(item[k]) is int and 0 <= item[k] <= (100000 if k == "skipped" else item["total"])
              and item[k] <= 100000)
    _need(type(item["overlapLimited"]) is bool and type(item["issues"]) is int)
    for table in (item["components"],item["counts"]):
        _need(type(table) is dict and len(table) <= 40 and all(
            isinstance(k,str) and k.isidentifier() and len(k) < 64 and type(v) is int
            and 0 <= v <= 200000 for k,v in table.items()))
    _need(sum(item["counts"].values()) == item["issues"] and
          _array(item["examples"], min(limit,item["issues"])))
    for issue in item["examples"]:
        _shape(issue, {"kind","id","box"})
        _need(isinstance(issue["kind"],str) and issue["kind"] in item["counts"] and _identifier(issue["id"]))
        _vector(issue["box"], -1e10, 1e10, 4)
    limits = ["world_corner_aabb", "no_pixel_proof", "rectangular_clip_bounds", "font_size_heuristic"]
    if item["overlapLimited"]:
        limits.append("sibling_pair_budget")
    return dict(scene=req["scene"], canvas=req["canvas"], observed_size=size, playing=data["playing"],
                render_mode="overlay", canvas_count=1, rect_count=item["total"], scaler=data["scaler"],
                components=item["components"], min_text_px=min_px, counts=item["counts"],
                issue_count=item["issues"], issues=item["examples"], truncated=item["issues"] > limit,
                nested_canvases=item["nested"], rotated=item["rotated"], scaled=item["scaled"],
                skipped_non_rect=item["skipped"], coverage="active_screen_bounds", limitations=limits,
                sizes=[dict(size=size, safe_area=safe, scale=scale, checked=item["inspected"],
                            skipped_inactive=item["total"]-item["inspected"], issues=item["issues"])])


def _read(resolve, readonly, call, check, project, scene, canvas, limit, min_px, extended):
    _need(_identifier(canvas) and canvas != 0, "Specify the root Canvas GameObject instance ID.")
    ws = resolve(project, path="Assets")
    _scene(ws, scene)
    if readonly(ws) or not callable(call):
        raise WorkspaceError("UNITY_UI_READ_DISABLED: editor unavailable, read-only or dry run.")
    req = dict(version=1, assets=(ws.root / "Assets").as_posix(), scene=scene, canvas=canvas,
               nonce=secrets.token_hex(16))
    check()
    if extended:
        req.update(version=2, limit=limit, minText=min_px)
    reply = call("execute_custom_tool", {"tool_name": "project_files_ui",
                                       "parameters": {"request": json.dumps(req, separators=(',', ':'))}})
    check()
    _scene(ws, scene)
    if readonly(ws):
        raise WorkspaceError("UNITY_UI_READ_DISABLED: authorization changed.")
    # call is the same full receipt validator as the Scene and Prefab helpers.
    try:
        _shape(reply, {"success", "data"})
        _need(reply["success"] is True)
        data = reply["data"]
        if extended and "summary" in data:
            return _summary(data, req, limit, min_px)
        _shape(data, req.keys() | {"playing", "screen", "safe_area", "layout", "count"})
        _need(all(type(data[k]) is type(v) and data[k] == v for k, v in req.items()))
        _need(type(data["playing"]) is bool and type(data["count"]) is int)
        target = _target(dict(size=data["screen"], safe_area=data["safe_area"]))
        report = _analyze(data["layout"], [target], True, limit, min_px, check)
        _need(report["rect_count"] == data["count"] and all(
            row["id"] != canvas for row in data["layout"]["rects"]))
        return dict(report, scene=scene, canvas=canvas, playing=data["playing"], observed_size=target[0])
    except _InvalidUI:
        raise WorkspaceError("UNITY_UI_RESPONSE_INVALID: inspect scene, scope and UI plug-in.") from None


def build_ui_api(*, resolve, readonly, call, check, extended=False):
    def review_ui(layout=None, *, mode="estimate", sizes=None, scene=None, canvas=None,
                  capture=False, max_issues=40, min_text_px=12, project=""):
        """Estimate an overlay layout or inspect one active Canvas by scene and instance ID. No automatic capture."""
        check()
        _need(mode in ("estimate", "current") and type(capture) is bool and type(max_issues) is int
              and 1 <= max_issues <= 128 and _number(min_text_px, 1, 256))
        if mode == "estimate":
            _need(not capture and scene is None and canvas is None,
                  "Estimate uses only supplied layout and sizes, not an editor or screenshot.")
            sizes = _DEFAULTS if sizes is None else sizes
            _need(type(sizes) in (list, tuple) and 1 <= len(sizes) <= 8)
            targets = [_target(t) for t in sizes]
            report = _analyze(layout, targets, False, max_issues, min_text_px, check, 8192 if extended else 64)
            report.update(status="estimated", source="caller_snapshot", observed_size=None,
                          requested_size=[t[0] for t in targets], dispatched=False)
        else:
            _need(layout is None and (sizes is None or _array(sizes, 1)),
                  "Current reads exactly one screen; supply no layout and at most one expected size.")
            expected = [] if sizes is None else [_size(sizes[0])]
            report = _read(resolve, readonly, call, check, project, scene, canvas, max_issues, min_text_px, extended)
            report.update(status="observed_geometry", source="editor_metrics", requested_size=expected,
                          dispatched=True)
            if "sibling_pair_budget" in report["limitations"]:
                report.update(status="partial", code="OVERLAP_CHECK_LIMITED")
            if expected and report["observed_size"] != expected[0]:
                report.update(status="partial", code="RESOLUTION_NOT_CONFIRMED")
            if capture:
                # The legacy camera path can alter Game View presets. No implicit
                # calls or association of a separate screenshot to this snapshot.
                report.update(status="partial", next_manual_tool=_SHOT)
                report.setdefault("code", "UI_CAPTURE_NOT_RUN")
        check()
        return dict(report, mode=mode, success=report["status"] != "partial",
                    visual_evidence=False, frame_ids=[], restore_status="not_needed",
                    capture_status="not_run" if capture else "not_requested")

    return {"review_ui": review_ui}
