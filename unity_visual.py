"""Read-only Unity visual checkpoints; explicit captures and edits stay separate.

One baseline and up to three subsequent observations in the same run_code.
A bracket is a continuity check, never proof of target pixels or editor state
between reads. Only V01 finalization owns attachment positions.
"""
from __future__ import annotations

import base64
from io import BytesIO
import json
import math

from frame_manifest import _inspect
from project_scopes import scope_root_key
import scene_queries
from unity_scene_api import _label, _ok, _page, _probe, _scene, _vec
from workspace import WorkspaceError


def _need(ok, reason="UNITY_VISUAL_INVALID"):
    if not ok:
        raise WorkspaceError(reason + ": inspect the current state. Do not replay an edit.")


def _advice(obj, raw):
    """The scene plugin casts three rays against renderer boxes, not actual pixels."""
    issues = []
    if not obj["activeInHierarchy"]:
        issues.append("INACTIVE")
    renderer = obj["renderer"]
    if renderer is None:
        issues.append("NO_DIRECT_RENDERER")
    elif not obj["visible"]:
        issues.append("RENDERER_DISABLED_OR_HIDDEN")
    mats = raw.get("materials")
    _need(isinstance(mats, list) and len(mats) <= 128
          and all(m is None or isinstance(m, str) for m in mats))
    gaps = [i for i, m in enumerate(mats) if m is None]
    if gaps:
        issues.append("MISSING_MATERIAL")
    if renderer and not mats:
        issues.append("NO_MATERIAL_SLOTS")

    box, views = obj["bounds"], raw.get("views", [])
    poses, blocked = [], []
    if not box or not any(box["size"]):
        issues.append("NO_FRAMING_BOUNDS")
    else:
        _need(isinstance(views, list) and len(views) <= 8)
        for v in views:
            _ok(v)
            _need(_vec(v.get("position")) and type(v.get("blocked")) is int
                  and 0 <= v["blocked"] <= 3 and v["position"] != box["center"])
        # Prefer fewer intersections first, then spread the remaining views.
        options = list(views)
        while options and len(poses) < 3:
            def score(v):
                separation = min((math.dist(v["position"], p["view_position"])
                                  for p in poses), default=0)
                return v["blocked"], -separation
            view = min(options, key=score)
            options.remove(view)
            if any(p["view_position"] == view["position"] for p in poses):
                continue
            poses.append({"name": "angle" + str(len(poses) + 1),
                          "view_position": view["position"], "view_target": box["center"]})
            blocked.append(view["blocked"])
        if not poses:
            issues.append("OBSTRUCTION_NOT_CHECKED")
            poses = scene_queries.camera_plan(box, ("front", "iso", "back"), 1.25)
            for p in poses:
                scene_queries.vector(p["view_position"])
        elif blocked[0]:
            issues.append("POSSIBLE_OCCLUSION")
    return {"issues": issues, "missing_direct_material_slots": gaps,
            "suggested_poses": poses, "blocked_rays_of_three": blocked,
            "basis": "renderer_bounds_including_inactive_children_not_pixel_visibility"}


def _snapshot(ws, scene, selector, call):
    query = {**selector, "fields": ["bounds", "renderer", "materials", "views"], "margin": 1.25}
    req = {"queries": [query], "refresh": True, "scene": scene, "assets": (ws.root / "Assets").as_posix()}
    encoded = json.dumps(req, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    _need(len(encoded.encode("utf-16-le")) <= 64000)
    result = call("execute_custom_tool", {"tool_name": "project_files_scene",
                                         "parameters": {"request": encoded}})
    _ok(result)
    _need(result.get("success") is True)
    data = result.get("data")
    _ok(data)
    _need(type(data.get("version")) is int and data["version"] == 1 and data.get("rebuilt") is True
          and type(data.get("generation")) is int and data["generation"] > 0)
    playing, instance = scene_queries._snapshot_context(data, ws.root, scene)
    _need(type(playing) is bool and data.get("isChanging", False) is False
          and data.get("isPlaying", playing) is playing, "UNITY_VISUAL_MODE_UNKNOWN")
    groups = data.get("results")
    _need(isinstance(groups, list) and len(groups) == 1)
    page = _page(groups[0], query)
    count = page["matched"]
    if count != 1:
        return None, None, {"issues": ["TARGET_NOT_FOUND" if not count else "TARGET_AMBIGUOUS"]}
    obj, raw = page["objects"][0], groups[0]["objects"][0]
    _need("renderer" in raw and "bounds" in raw and _label(obj["path"], 512))
    return (playing, instance, obj["id"], obj["path"]), data["generation"], _advice(obj, raw)


def _restore_issue(review):
    if review.restore_failed or review.restore_conflict or getattr(review, "_unity_visual_unrestored", False):
        return "RESTORE_UNCONFIRMED"
    if review.capture_denied:
        return "CAPTURE_NOT_ALLOWED"
    return None


def _manual(review):
    return [(ref, row) for ref, row in review.manifest._frames.items()
            if row["role"] in ("requested", "pose")]


def _take(review, key, limit):
    """Event-loop only. Latch an incomplete observation before leaving the loop."""
    state = getattr(review, "_unity_visual", None)
    if state is None:
        state = review._unity_visual = {"key": key, "rounds": [], "limit": limit,
                                        "cursor": 0, "generation": 0, "context": None, "stop": None}
    current = _manual(review)
    count = len(state["rounds"])
    first = state["context"] is None
    stop = state["stop"] or _restore_issue(review)
    if state["key"] != key or state["limit"] != limit:
        stop = stop or "REVIEW_CONTEXT_CHANGED"
    if count >= limit:
        stop = stop or "ITERATION_LIMIT"
    if first and current:
        stop = stop or "UNBRACKETED_FRAMES"
    if not first and len(current) <= state["cursor"]:
        stop = stop or "NO_NEW_FRAMES"
    if len(current) > 6 or review._missing_images > 0:
        stop = stop or "INCOMPLETE_SEQUENCE"
    state["stop"] = stop or "OBSERVATION_INTERRUPTED"
    if stop:
        return {"stop": stop}
    blocks = dict(review._requested_blocks)
    return {"count": count, "first": first, "context": state["context"],
            "generation": state["generation"], "cursor": len(current),
            "previous": state["rounds"][-1] if count else (),
            "frames": [(dict(row), blocks.get(ref)) for ref, row in current[state["cursor"]:]]}


def _frame(row, block, check):
    source = row.get("actual_source")
    if (row.get("reason") or row.get("restored") is False or block is None
            or source not in ("scene_view", "game_view") or row.get("requested_source") != source
            or not row.get("camera") or (row["role"] == "pose" and not row.get("pose"))):
        return None
    if not _inspect(row, block, remaining=check) or row.get("reason"):
        return None
    # Downsample for a coarse image-wide intensity signal. This is not a
    # measurement of lighting, clipping on the subject, or artistic quality.
    try:
        from PIL import Image
        check()
        with Image.open(BytesIO(base64.b64decode(block.data, validate=True)), formats=("PNG", "JPEG")) as img:
            if img.width * img.height > 1920 * 1920 or getattr(img, "is_animated", False):
                return None
            hist = img.convert("L").resize((32, 32)).histogram()
        gray = round(sum(i * n for i, n in enumerate(hist)) / 1024, 2)
    except (ImportError, OSError, ValueError):
        return None
    check()
    identity = tuple(row.get(k) for k in ("actual_source", "camera", "role", "pose", "target"))
    return {"id": row["frame_id"], "sha": row["sha256"], "size": row["observed_size"],
            "identity": identity, "gray": gray, "block": block}


def _measure(batch, check):
    measurements = []
    previous = batch["previous"]
    for i, (row, block) in enumerate(batch["frames"]):
        frame = _frame(row, block, check)
        if frame is None:
            return (), "FRAME_UNCONFIRMED"
        if previous:
            if (len(previous) != len(batch["frames"]) or frame["identity"] != previous[i]["identity"]
                    or frame["size"] != previous[i]["size"]):
                return (), "VIEW_SEQUENCE_CHANGED"
            before = previous[i]
            check()
            from visual_review import compare_frames
            delta = compare_frames(before["block"], block)
            check()
            if "changed_percent" not in delta:
                return (), "PIXEL_COMPARISON_UNAVAILABLE"
            frame["delta"] = {"before_id": before["id"], "after_id": frame["id"],
                              "gray_delta": round(frame["gray"] - before["gray"], 2), **delta}
        measurements.append(frame)
    return tuple(measurements), None


def _save(review, context, generation, batch, frames, stop):
    state = review._unity_visual
    state["stop"] = stop or _restore_issue(review)
    if not state["stop"]:
        state.update(context=context, generation=generation, cursor=batch["cursor"])
        if frames:
            state["rounds"].append(frames)
        if len(state["rounds"]) >= state["limit"]:
            state["stop"] = "ITERATION_LIMIT"
    return state["stop"]


def build_visual_api(*, resolve, readonly, check, call, frame_review):
    """A new closure per script. No user-supplied manifests, counters or capture hooks."""
    def review_visual(target, *, scene, project="", max_iterations=3):
        """Baseline then recheck after explicit captures in this run; requires outcome_version=1."""
        if type(max_iterations) is not int or not 1 <= max_iterations <= 3:
            raise ValueError("Use 1..3 observation rounds.")
        _need(callable(frame_review), "UNITY_VISUAL_REQUIRES_OUTCOME_V1")
        selector = _probe(target)
        ws = resolve(project, path="Assets")
        _scene(ws, scene)
        _need(not readonly(ws), "UNITY_PROJECT_READ_ONLY")
        root = scope_root_key(ws.root)
        check()
        batch = frame_review(lambda review: _take(review, (root, scene, target), max_iterations))
        result = {"action": "inspect_only", "appearance": "not_verified", "replay_edit": False}
        if batch.get("stop"):
            return {**result, "stop": batch["stop"]}
        frames, stop = _measure(batch, check)
        info = {}
        context = generation = None
        if not stop:
            check()
            _need(not readonly(ws) and scope_root_key(ws.root) == root, "UNITY_VISUAL_SCOPE_CHANGED")
            _scene(ws, scene)
            context, generation, info = _snapshot(ws, scene, selector, call)
            check()
            _need(not readonly(ws) and scope_root_key(ws.root) == root, "UNITY_VISUAL_SCOPE_CHANGED")
            _scene(ws, scene)
            if context is None:
                stop = info["issues"][0]
            elif not batch["first"] and (context != batch["context"] or generation <= batch["generation"]):
                stop, info = "SCENE_OR_TARGET_CHANGED", {}
        reason = frame_review(lambda review: _save(review, context, generation, batch, frames, stop))
        if reason and reason != "ITERATION_LIMIT":
            return {**result, "stop": reason}
        return {**result, **info, "target_id": context[2], "playing": context[0],
                "stage": "baseline" if batch["first"] else "recheck" if batch["count"] else "observe",
                "iterations": batch["count"] + bool(frames), "stop": reason,
                "frame_ids": [f["id"] for f in frames],
                "next": "inspect_visual_report" if frames else "inspect_target_before_explicit_capture"}

    return {"review_visual": review_visual}


def finalize_visual(review, report):
    """Event-loop only. Reconcile the bounded private sequence with final V01 wire rows."""
    result = {"appearance": "not_verified", "action": "inspect_only", "replay_edit": False,
              "continuity": "checkpoints_only", "stop": "INCOMPLETE_EVIDENCE"}
    try:
        state = review._unity_visual
        stop = _restore_issue(review) or state["stop"]
        if stop and stop != "ITERATION_LIMIT":
            return {**result, "stop": stop}
        if not state["rounds"] or len(_manual(review)) != state["cursor"]:
            return {**result, "stop": "UNBRACKETED_FRAMES"}
        if report.get("evidence") != "complete" or report.get("frames_omitted") or report.get("uncovered_views"):
            return result
        rows = report["frames"]
        if not isinstance(rows, list) or len(rows) > 10:
            return result
        by_id = {r["frame_id"]: r for r in rows}
        indices = [r["image_index"] for r in rows]
        if (len(by_id) != len(rows) or any(type(i) is not int for i in indices)
                or sorted(indices) != list(range(1, len(review.image_blocks) + 1))):
            return result
        sequence = []
        for group in state["rounds"]:
            observation = []
            for frame in group:
                row = by_id[frame["id"]]
                index = row["image_index"]
                identity = tuple(row.get(k) for k in ("actual_source", "camera", "role", "pose", "target"))
                if (identity != frame["identity"] or row.get("requested_source") != identity[0]
                        or row.get("reason") or row.get("restored") is False
                        or row["sha256"] != frame["sha"] or row["observed_size"] != frame["size"]
                        or review.image_blocks[index - 1] is not frame["block"]):
                    return result
                fact = {"frame_id": frame["id"], "image_index": index, "source": identity[0],
                        "mean_gray_0_255": frame["gray"]}
                if "delta" in frame:
                    fact["change"] = dict(frame["delta"])
                observation.append(fact)
            sequence.append(observation)
        return {**result, "stop": stop, "observations": sequence,
                "comparison_basis": "same_camera_label_source_size_and_pose_label_not_transform",
                "unchecked": ["object_pixels", "actual_occlusion", "framing", "lighting", "aesthetics"]}
    except Exception:
        # Even an invalid receipt must not hide V01 output or imply a replay.
        return result
