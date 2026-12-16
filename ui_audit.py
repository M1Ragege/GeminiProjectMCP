"""V03 local Canvas geometry. No Unity imports, dispatch, files or image evidence.

Input: {"unit":"px", "transform":"identity", "rects":[{"anchor_min":[0,0],
"anchor_max":[1,1], "offset_min":[8,8], "offset_max":[-8,-8], "active":True}]}.
All rects are direct children of one unscaled canvas. Anchors are normalized,
offsets use pixels from the corresponding anchor, origin bottom left. Active
defaults to true. Findings reference zero-based rect and target size indices.
No CanvasScaler, parent transforms, UI Toolkit, visibility or TMP simulation.
"""

import math


_MAX_RECTS = 64
_MAX_EXAMPLES = 48
_RECT_KEYS = {"anchor_min", "anchor_max", "offset_min", "offset_max", "active"}


def _pair(value, low, high):
    if (type(value) not in (list, tuple) or len(value) != 2
            or any(type(x) not in (int, float) or not low <= x <= high or not math.isfinite(x) for x in value)):
        raise ValueError(f"Expected a pair of finite numbers in [{low}, {high}].")
    return value[0], value[1]


def _rect(item):
    if type(item) is not dict or not item.keys() <= _RECT_KEYS or type(item.get("active", True)) is not bool:
        raise ValueError("Use only anchor_min/max, offset_min/max and optional boolean active.")
    lower = _pair(item.get("anchor_min"), 0, 1)
    upper = _pair(item.get("anchor_max"), 0, 1)
    if lower[0] > upper[0] or lower[1] > upper[1]:
        raise ValueError("anchor_min cannot exceed anchor_max.")
    return (lower, upper, _pair(item.get("offset_min"), -32768, 32768),
            _pair(item.get("offset_max"), -32768, 32768), item.get("active", True))


def audit_snapshot(*, mode, capture, layout, root_path, sizes, include_inactive, max_issues, tick):
    """Evaluate only explicit local inputs. Never fall back to legacy execution."""
    if mode not in (None, "estimate", "current", "isolated") or type(capture) is not bool:
        raise ValueError("Use mode=None, 'estimate', 'current' or 'isolated' and a boolean capture.")
    if layout is not None and mode != "estimate":
        raise ValueError("layout requires explicit mode='estimate'.")
    if (type(sizes) not in (list, tuple) or not 1 <= len(sizes) <= 8
            or any(type(size) not in (list, tuple) or len(size) != 2
                   or any(type(d) is not int or not 100 <= d <= 7680 for d in size) for size in sizes)
            or type(max_issues) is not int or not 1 <= max_issues <= 300 or type(include_inactive) is not bool):
        raise ValueError("Invalid UI audit sizes, issue limit or activity filter.")
    result = dict(requested_size=[list(size) for size in sizes], observed_size=None,
                  restore_status="not_needed", frame_ids=[], visual_evidence=False,
                  dispatched=False, issues=[], truncated=False)
    if mode != "estimate":
        # Neither 3D renderer bounds nor execute_code is a pure Canvas reader.
        code = "PANEL_CAPTURE_UNAVAILABLE" if capture else "RESOLUTION_NOT_CONFIRMED"
        return dict(result, status="unsupported", success=False, mode=mode, source=None,
                    coverage="none", canvas_count=None, code=code)
    if root_path is not None or capture:
        raise ValueError("A local estimate cannot use root_path or capture.")
    if (type(layout) is not dict or layout.keys() != {"unit", "transform", "rects"}
            or layout["unit"] != "px" or layout["transform"] != "identity"):
        raise ValueError("Estimate requires a flat layout with unit='px', transform='identity' and rects.")
    source = layout["rects"]
    if type(source) not in (list, tuple) or not 1 <= len(source) <= _MAX_RECTS:
        raise ValueError("Supply 1 to 64 flat rects.")
    rects = [_rect(item) for item in source]
    counts = {}
    checked = 0
    for size_index, (width, height) in enumerate(sizes):
        for rect_index, (lower, upper, start, end, active) in enumerate(rects):
            tick()
            left, bottom = lower[0] * width + start[0], lower[1] * height + start[1]
            right, top = upper[0] * width + end[0], upper[1] * height + end[1]
            if right < left or top < bottom:
                raise ValueError("Offsets produce inverted bounds at a requested size.")
            if not include_inactive and not active:
                continue
            checked += 1
            if right == left or top == bottom:
                kind = "zero_size"
            elif left < 0 or bottom < 0 or right > width or top > height:
                kind = "out_of_bounds"
            else:
                continue
            counts[kind] = counts.get(kind, 0) + 1
            if len(result["issues"]) < min(max_issues, _MAX_EXAMPLES):
                result["issues"].append(dict(kind=kind, size_index=size_index, rect_index=rect_index))
            else:
                result["truncated"] = True
    return dict(result, status="estimated", success=True, mode="estimate", source="caller_snapshot",
                coverage="flat_rects_only", canvas_count=1, checked_rect_sizes=checked,
                issueCount=sum(counts.values()), byKind=counts)
