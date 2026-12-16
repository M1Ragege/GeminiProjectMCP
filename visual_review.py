"""Pair viewport images with the MCP call that actually changed an editor."""

import asyncio
import base64
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from io import BytesIO
import json
import re
import time

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, TextContent

import outcomes
from blender_bridge import MAX_SCREENSHOT_BINARY_CHARS, is_blender_command_readonly
from frame_manifest import FrameManifest, FrameRef
from unity_actions import is_unity_call_readonly
from unity_bridge import MAX_BINARY_CHARS, MAX_TEXT_CHARS, MAX_SCREENSHOT_BINARY_CHARS as UNITY_SCREENSHOT_LIMIT
from visual_intent import FallbackAccess, VisualOptions, classify_visual, fallback_step, plan_views
from workspace import Workspace


_MAX_PIXELS = 1920 * 1920
_VISUAL_TOOLS = {
    "manage_gameobject", "manage_components", "manage_material", "manage_prefabs",
    "manage_camera", "manage_graphics", "manage_vfx", "manage_texture",
    "manage_shader", "manage_ui", "manage_animation", "manage_probuilder",
}
_UI_TYPES = re.compile(r"\b(?:Canvas|RectTransform|UnityEngine\.UI|TMPro|UIDocument|CanvasGroup)\b")


def compare_frames(before, after):
    """Estimate the changed area. Ignore small encoding and antialiasing differences."""
    if before.data == after.data:
        return {"identical_bytes": True, "changed_percent": 0.0}
    result = {"identical_bytes": False}
    try:
        from PIL import Image, ImageChops

        def rgb(frame):
            if len(frame.data) > MAX_SCREENSHOT_BINARY_CHARS:
                raise ValueError("Oversized viewport")
            raw = base64.b64decode(frame.data)
            _, width, height = Workspace._detect_image_info(raw, "")
            if not width or not height or width * height > _MAX_PIXELS:
                raise ValueError("Invalid viewport size")
            with Image.open(BytesIO(raw), formats=("PNG", "JPEG")) as img:
                if img.width * img.height > _MAX_PIXELS:
                    raise ValueError("Oversized viewport")
                return img.convert("RGB")

        left, right = rgb(before), rgb(after)
        if left.size != right.size:
            return {**result, "size_changed": True}
        r, g, b = ImageChops.difference(left, right).split()
        peak = ImageChops.lighter(ImageChops.lighter(r, g), b)
        mask = peak.point([0] * 16 + [255] * 240)
        result["changed_percent"] = round(100 * mask.histogram()[255] / (left.width * left.height), 3)
        if bounds := mask.getbbox():
            result["bounds_xyxy"] = list(bounds)
            result["frame_size"] = list(left.size)
    except Exception:
        # Old installations without Pillow and unsupported images still deliver the originals.
        result["pixel_comparison"] = "unavailable"
    return result


# A C# query has no viewport of its own. Only infer an automatic review for
# recognizable scene edits. Custom editing helpers can request visual explicitly.
_SCENE_EDIT = re.compile(
    r"\b(?:new\s+(?:GameObject|RectTransform|Material|Mesh)|Instantiate(?:Prefab)?|"
    r"Destroy(?:Immediate)?|AddComponent|SetActive|SetParent|SetPositionAndRotation|"
    r"SetSiblingIndex|SetPropertyBlock|SetVertices|ApplyModifiedProperties|"
    r"RegisterCreatedObjectUndo|CreatePrimitive)\b"
    r"|\.\s*\w+\s*(?:[+*/-]?=(?!=|>)|\+\+|--)"
)


def unity_view(tool, args):
    """Use actual dispatched calls, including nested native batches, not Python source text."""
    if not isinstance(tool, str) or not isinstance(args, dict):
        return None
    action = str(args.get("action", "")).strip().lower()
    if tool == "batch_execute":
        for cmd in args.get("commands") or ():
            if isinstance(cmd, dict):
                view = unity_view(cmd.get("tool"), cmd.get("params") or {})
                if view:
                    return view
        return None
    if is_unity_call_readonly(tool, args) or action in {"find", "screenshot", "screenshot_multiview", "list", "read", "ping"}:
        return None
    if tool == "execute_code":
        code = str(args.get("code", "")).lstrip()
        if code.startswith("// MCP inspection") or not _SCENE_EDIT.search(code):
            return None
        return "game_view" if _UI_TYPES.search(code) else "scene_view"
    if tool == "manage_scene" and action in {"load", "open", "create", "new", "unload"}:
        return "scene_view"
    if tool in _VISUAL_TOOLS and not action.startswith("get_"):
        return "game_view" if tool == "manage_ui" else "scene_view"
    return None


def _capture_reason(meta, exc=None):
    """Use only machine codes, never infer a missing view from localized prose."""
    if isinstance(exc, TimeoutError):
        return "CAPTURE_TIMEOUT"
    cause = getattr(exc, "__cause__", None)
    for code in (getattr(exc, "code", None), getattr(cause, "code", None),
                 meta.get("reason"), meta.get("code")):
        if code in ("NO_ACTIVE_SCENE_VIEW", "NO_ACTIVE_GAME_VIEW", "NO_ACTIVE_BLENDER_VIEWPORT",
                    "PANEL_CAPTURE_UNAVAILABLE", "MEDIA_TOO_LARGE", "RESTORE_FAILED", "CAPTURE_FAILED", "MISSING_FRAME"):
            return code
    if exc is None:
        return None
    return "MISSING_FRAME" if isinstance(exc, StopIteration) else "CAPTURE_FAILED"


_CAMERA_OBSERVATION = ContextVar("camera_observation", default=None)


def camera_observation():
    """Per-attempt channel for cleanup facts, even when no reply is returned."""
    return _CAMERA_OBSERVATION.get()


def _camera_nodes(reply, *, execute=False, disk=None):
    """Only native envelopes. Budget JSON parsing, not just the first valid prefix."""
    if not isinstance(reply, dict):
        return [], True
    content = reply.get("content", ())
    if not isinstance(content, (list, tuple)):
        return [], True
    incomplete = bool(reply.get("structured_truncated")) or len(content) > 32
    remaining = 2 * MAX_TEXT_CHARS

    def reject(_):
        raise ValueError("Invalid camera receipt.")

    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            reject(None)  # Never let a second success key hide a refusal.
        return result

    def decode(text):
        nonlocal remaining, incomplete
        if type(text) is not str or len(text) > min(remaining, MAX_TEXT_CHARS):
            incomplete = True
            return None
        remaining -= len(text)
        if not text.lstrip().startswith(("{", "[", "\ufeff")):
            return None  # No status inference from prose.
        try:
            obj = json.loads(text, object_pairs_hook=unique_fields, parse_constant=reject)
        except (ValueError, RecursionError):
            obj = None
        if not isinstance(obj, dict):
            incomplete = True
            return None
        return obj

    envelopes = [reply, reply.get("structured_content")]
    for item in content[:32]:
        if disk is not None and isinstance(item, dict) and item.get("type") == "image":
            if not item.get("data"):
                disk.setdefault("omitted", _missing_image(item, UNITY_SCREENSHOT_LIMIT))
            elif item.get("data_omitted") is True:
                incomplete = True
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        if item.get("truncated"):
            incomplete = True
            continue
        parsed = decode(item.get("text"))
        if parsed is not None:
            envelopes.append(parsed)
            # Preserve only the existing text-channel disk fallback; this path
            # is NOT evidence, and must never enter display or archive metadata.
            if disk is not None:
                data = parsed["data"] if isinstance(parsed.get("data"), dict) else parsed
                if "fullPath" in data:
                    disk["fullPath"] = data["fullPath"]
    nodes = []
    for envelope in envelopes:
        if not isinstance(envelope, dict):
            continue
        nodes.append(envelope)
        data = envelope.get("data")
        if isinstance(data, dict):
            nodes.append(data)
        if execute:  # Only server-owned scripts have a known result schema.
            for wrapper in (envelope, data):
                if isinstance(wrapper, dict):
                    inner = wrapper.get("result")
                    if isinstance(inner, str):
                        inner = decode(inner)
                    if isinstance(inner, dict):
                        nodes.append(inner)
    return nodes, incomplete


def _veto(node):
    if node.get("truncated"):
        return True
    # A typed error can contradict a positive sibling. Veto only: never
    # interpret display prose or publish an arbitrary service code.
    error = node.get("error")
    if isinstance(error, dict):
        for code in (error.get("code"), error.get("reason")):
            if type(code) is str and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code):
                return True
    for key, expected in (("success", True), ("ok", True), ("is_error", False), ("isError", False)):
        if key in node and node[key] is not expected:
            return True
    return False


def camera_restore_ack(reply, facts):
    """Evaluate only after a confirmed resize. Keep legacy bare unknowns null."""
    nodes, incomplete = _camera_nodes(reply, execute=True)
    return _restore_ack(nodes, incomplete, facts)


def _restore_ack(nodes, incomplete, facts):
    values = [node["restored"] for node in nodes if "restored" in node]
    if any("RESTORE_FAILED" in (item.get("reason"), item.get("code"))
           for node in nodes for item in (node, node.get("error")) if isinstance(item, dict)):
        values.append(False)
    if values and all(v is False for v in values) and not incomplete:
        return False
    if (incomplete or any(_veto(node) for node in nodes)
            or (any(type(v) is bool for v in values) and not all(v is True for v in values))):
        facts["_restore_conflict"] = True
        return None
    return True if values and all(v is True for v in values) else None


def _missing_image(block, limit):
    if (block.get("data_omitted") is True and type(block.get("base64_length")) is int
            and block["base64_length"] > limit):
        return "MEDIA_TOO_LARGE"
    return "MISSING_FRAME"


def camera_metadata(reply, *, disk=None):
    """Reduce actual observations. A refusal or conflict cannot certify pixels."""
    nodes, incomplete = _camera_nodes(reply, disk=disk)
    return _camera_facts(nodes, incomplete)


def overlay_metadata(reply, *, selected, loaded):
    """One bounded read of the owned Game View script, two independent verdicts."""
    nodes, incomplete = _camera_nodes(reply, execute=True)
    width, height = loaded.get("width"), loaded.get("height")
    expected = {"overlay_ui": True, "bytes": loaded["bytes"], "fullPath": selected["fullPath"]}
    # Compare typed claims to the file already loaded. Never open a second path.
    conflict = any(key in node and (type(node[key]) is not type(value) or node[key] != value)
                   for node in nodes for key, value in expected.items())
    actual = {"captureSource": "game_view", "observed_size": [width, height]}
    facts = _camera_facts([actual, *nodes], incomplete or conflict, capture_only=True)
    if selected.get("resized") is True or any(node.get("resized") is True for node in nodes):
        disputed = any("resized" in node and node["resized"] is not True for node in nodes)
        restored = _restore_ack(nodes, incomplete or disputed, facts)
        facts["game_view_resized"] = {"restored": restored}
    return facts


def _camera_facts(nodes, incomplete, *, capture_only=False):
    meta = {}
    reason = None

    def fact(key, value):
        nonlocal incomplete
        if key in meta and meta[key] != value:
            if key == "restored":
                meta["_restore_conflict"] = True
            incomplete = True
            value = None
        meta[key] = value

    def dimension(key, n):
        nonlocal incomplete
        if type(n) is int and 0 < n < 2**31:
            fact(key, n)
        else:
            incomplete = True

    for node in nodes:
        incomplete |= _veto(node) or ("captured" in node and node["captured"] is not True)
        reason = reason or _capture_reason(node)
        if isinstance(node.get("error"), dict):
            reason = reason or _capture_reason(node["error"])
        for key in ("actual_source", "captureSource"):
            if key in node:
                source = node[key]
                fact("actual_source", source if source in ("game_view", "scene_view", "blender") else None)
        if "camera" in node:
            label = node["camera"]
            fact("camera", label if type(label) is str and re.fullmatch(r"[\w .()+-]{1,80}", label) else None)
        if "observed_size" in node:
            size = node["observed_size"]
            if type(size) in (list, tuple) and len(size) == 2:
                dimension("imageWidth", size[0])
                dimension("imageHeight", size[1])
            else:
                incomplete = True
        for key in ("imageWidth", "imageHeight"):
            if key in node:
                dimension(key, node[key])
        if capture_only:
            continue
        resize = node.get("game_view_resized")
        if isinstance(resize, dict) and resize.get("resized") is not False:
            meta["game_view_resized"] = {}
            if type(resize.get("restored")) is bool:
                fact("restored", resize["restored"])
        if type(node.get("restored")) is bool and node.get("resized") is not False:
            fact("restored", node["restored"])
    width, height = meta.pop("imageWidth", None), meta.pop("imageHeight", None)
    if width and height:
        meta["observed_size"] = [width, height]
    if "game_view_resized" in meta:
        meta["game_view_resized"]["restored"] = meta.get("restored")
    if reason or incomplete:
        meta["reason"] = reason or "CAPTURE_FAILED"
    return meta


@dataclass(frozen=True, slots=True)
class _BatchViews:
    views: tuple[str, ...]
    opaque_prefix: bool


class VisualReview:
    """One before/after pair per modified editor, independent of script output limits."""

    def __init__(self, lock, unity_shot=None, blender_shot=None, *, deadline: float | None = None,
                 options: VisualOptions | None = None):
        self.deadline = deadline
        self.options = options
        self.capture_denied = False
        self._uncovered = set()
        self._unobserved = set()
        self._cancelled_before = False
        self.lock = lock
        self.unity_shot = unity_shot
        self.blender_shot = blender_shot
        self.views = {}
        self.frames = {}
        self.locked = False
        self.manifest = FrameManifest()
        self._frame_refs = {}
        self._automatic_blocks = []
        self._requested_blocks = []
        self._sealed = False
        self.has_frames = False
        self.restore_failed = False
        self.restore_conflict = False
        self._missing_images = 0

    def register_frame(self, *, source, role, phase=None, target=None, pose=None, requested_size=None) -> FrameRef:
        """Reserve an identity before an automatic or explicitly requested attempt."""
        self.has_frames = True
        return self.manifest.register_frame(source=source, role=role, phase=phase, target=target,
                                            pose=pose, requested_size=requested_size)

    def finalize(self, *, automatic_blocks=None, requested_blocks=(), assertions=()) -> dict:
        """Finalize once after run and manual assembly, before A02 publication.

        Both inputs contain ordered (FrameRef, ImageContent) pairs. Call via
        asyncio.to_thread in the async publisher; the legacy path need not decode again.
        """
        return self.manifest.finalize(
            automatic_blocks=self._automatic_blocks if automatic_blocks is None else automatic_blocks,
            requested_blocks=requested_blocks, assertions=assertions,
        )

    async def finalize_bounded(self):
        self._sealed = True
        assertions = ()
        if self.options and self.options.include_assertions and self.has_frames:
            assertions = ({"name": "appearance_matches_reference", "state": "not_checked"},)
        report = await self.manifest.finalize_bounded(
            automatic_blocks=self._automatic_blocks, requested_blocks=self._requested_blocks,
            remaining=self._remaining, assertions=assertions,
        )
        if self._missing_images > 8:
            report["frames_omitted"] = report.get("frames_omitted", 0) + self._missing_images - 8
            self._missing_images = 8  # Finalizing twice must not recount overflow.
        if self.options is not None:
            report["uncovered_views"] = sorted(self._uncovered)
            if self._uncovered:
                if report["evidence"] == "complete":
                    report["evidence"] = "partial"
                elif report["evidence"] == "not_requested":
                    report["evidence"] = "missing"
            report["fallback"] = self._suggestions(report["frames"])
        if getattr(self, "_unity_visual", None):
            # Only the sealed manifest knows actual wire positions and omissions.
            from unity_visual import finalize_visual
            report["unity_visual"] = finalize_visual(self, report)
        return report

    def _suggestions(self, frames):
        """No bridge here grants a separate targeted media or editor-state ticket."""
        if self.restore_failed or self.capture_denied:
            return [{"kind": "inspect", "reason": "RESTORE_FAILED" if self.restore_failed else "CAPTURE_NOT_ALLOWED"}]
        if self.restore_conflict:
            return [{"kind": "inspect", "reason": "CAPTURE_FAILED"}]
        if self.options.fallback == "none":
            return []
        try:
            self._remaining()
        except TimeoutError:
            return [{"kind": "inspect", "reason": "CAPTURE_TIMEOUT"}]
        # No fallback RPCs on the legacy bridges. Only suggest approved reads,
        # once per missing view, without interpreting a target label as authority.
        suggestions = {}
        safe = replace(self.options, fallback="suggest")
        for frame in frames:
            view = frame["requested_source"]
            if view in suggestions or not frame.get("reason"):
                continue
            bridge = self.blender_shot if view == "blender" else self.unity_shot
            access = FallbackAccess(read=bridge is not None, restore_failed=self.restore_failed)
            step = fallback_step(frame, safe, access)
            suggestion = {**(step or {"kind": "inspect"}), "frame_id": frame["frame_id"], "reason": frame["reason"]}
            if step and self.options.fallback == "capture_if_allowed":
                suggestion["blocked"] = "CAPTURE_PERMISSION_UNCONFIRMED"
            suggestions[view] = suggestion
        return list(suggestions.values())

    @property
    def image_blocks(self):
        """The exact finalized sequence for both the opt-in response and its logger."""
        return self.manifest.image_blocks

    def _remaining(self):
        if self.deadline is None:
            return None
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Visual review budget expired.")
        return left

    def _admit(self):
        if self._cancelled_before or asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        try:
            return self._remaining()
        except TimeoutError as exc:
            raise ToolError("Request deadline expired before operation.") from exc

    @staticmethod
    @contextmanager
    def observing_camera():
        facts = {}
        token = _CAMERA_OBSERVATION.set(facts)
        try:
            yield facts
        finally:
            _CAMERA_OBSERVATION.reset(token)

    async def _capture(self, view, phase):
        ref = self.register_frame(source=view, role="automatic", phase=phase)
        self._frame_refs[view, phase] = ref
        started = time.perf_counter()
        info = {"capture_source": view, "phase": phase}
        image = reason = None
        meta = {}
        try:
            async with asyncio.timeout(min(8, self._remaining() or 8)) as budget:
                if view == "blender":
                    blocks = await self.blender_shot(max_size=640, image_format="jpeg")
                else:
                    with self.observing_camera() as meta:
                        blocks = await self.unity_shot(
                            capture_source=view, max_resolution=640, file_name=f"mcp_{view}_{phase}.png",
                        )
            # A bridge may catch cancellation during cleanup and still return
            # a frame. Do not let it turn a cancelled before into an edit.
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            self._remaining()
            if budget.expired():
                raise TimeoutError
            if outcomes.active() is not None:
                # Retain the wire slot even if the display metadata is unusable.
                # No upstream path, project, fallback prose or binary in v1 JSON.
                image = next((b for b in blocks if isinstance(b, ImageContent)), None)
                display = getattr(blocks[0], "text", None) if blocks else None
                parsed = None
                if type(display) is str and len(display) <= MAX_TEXT_CHARS:
                    try:
                        parsed = json.loads(display)
                    except (ValueError, RecursionError):
                        pass
                if isinstance(parsed, dict):
                    meta = {**camera_metadata(parsed), **meta}
                    if type(parsed.get("overlay_ui")) is bool:
                        info["overlay_ui"] = parsed["overlay_ui"]
                else:
                    meta.setdefault("reason", "CAPTURE_FAILED")
                if image is None:
                    raise StopIteration
            else:
                parsed = json.loads(blocks[0].text)
                if isinstance(parsed, dict):
                    meta = {**parsed, **meta}
                for key in ("path", "project", "overlay_ui", "overlay_fallback_reason"):
                    if key in meta:
                        info[key] = meta[key]
                image = next(b for b in blocks if isinstance(b, ImageContent))
            reason = _capture_reason(meta)
        except asyncio.CancelledError:
            if not self._sealed:
                self.manifest.observe(ref, reason="CAPTURE_CANCELLED")
            raise
        except Exception as exc:
            # A missing viewport must not turn a completed edit into a retry.
            reason = _capture_reason(meta, exc)
            info["error"] = reason if outcomes.active() is not None else (str(exc) or type(exc).__name__)[:300]
        self._observe_capture(ref, meta, view, image, reason)
        info["ms"] = round((time.perf_counter() - started) * 1000)
        self.frames[view, phase] = (info, image)

    def _observe_capture(self, ref, meta, view, image, reason):
        if self._sealed:
            return
        # Unity's capture_source is just the request echo; captureSource comes
        # from the editor. A max resolution is not an observed width and height.
        actual = meta.get("actual_source", meta.get("captureSource"))
        if view == "blender" and image is not None and actual is None:
            actual = "blender"
        resize = meta.get("game_view_resized")
        restored = resize.get("restored") if isinstance(resize, dict) else meta.get("restored")
        # V02 also accepts a strict outer restore observation. A different
        # missing-view reason must not hide that subsequent captures are unsafe.
        if outcomes.active() is not None and (
            meta.get("_restore_conflict") is True or (reason == "RESTORE_FAILED" and restored is True) or (
                isinstance(resize, dict) and type(restored) is bool and type(meta.get("restored")) is bool
                and restored != meta["restored"]
            )
        ):
            self.restore_conflict = True
            restored = None
            reason = "CAPTURE_FAILED"
        elif self.options is not None and meta.get("restored") is False:
            restored = False
        if restored is False and (isinstance(resize, dict) or self.options is not None):
            self.restore_failed = True
            if reason is None:
                reason = "RESTORE_FAILED"
        if reason == "RESTORE_FAILED":
            self.restore_failed = True
            restored = False
        size = meta.get("observed_size", (meta.get("imageWidth"), meta.get("imageHeight")))
        if isinstance(resize, dict) and restored is not True:
            # This request can no longer attest to a stable viewpoint for a visual loop.
            self._unity_visual_unrestored = True
        self.manifest.observe(ref, actual_source=actual, camera=meta.get("camera"),
                              observed_size=size, restored=restored, reason=reason)

    def begin_requested(self, args, pose):
        """Reserve before known camera dispatch, never for an unrelated binary read."""
        action = args.get("action")
        if (self._sealed or not isinstance(action, str)
                or action.strip().lower() not in ("screenshot", "screenshot_multiview")
                or args.get("include_image") is False):
            return None
        return self.register_frame(source=args.get("capture_source") or "game_view",
                                   role="pose" if pose is not None else "requested",
                                   target=args.get("view_target"), pose=pose)

    def finish_requested(self, ref, args, pose, reply, *, error=None, facts=None):
        """Consume the real bridge response exactly once, on the dispatch loop."""
        if self._sealed:
            return
        if error is not None:
            if ref is not None:
                self._observe_capture(ref, facts or {}, None, None, _capture_reason(facts or {}, error))
            return
        if not isinstance(reply, dict):
            return
        known = ref is not None
        meta = camera_metadata(reply) if known else {}
        if facts:
            meta.update(facts)
        reason = _capture_reason(meta)
        content = reply.get("content")
        for block in content if isinstance(content, (list, tuple)) else ():
            if not isinstance(block, dict) or block.get("type") != "image":
                continue
            # Inspect the original carrier, before A02 also marks JSON-stripped
            # attachments as data_omitted. Empty views never consume a wire slot.
            at_limit = len(self._requested_blocks) >= 6
            overflow = known and ref is None and self._missing_images >= 8
            if overflow and at_limit:
                # Count only typed image slots; never decode or stage a tail.
                self._missing_images += 1
                continue
            mime = block.get("mime_type") or block.get("mimeType") or "image/png"
            data = block.get("data")
            missing = not isinstance(data, str) or not data or not isinstance(mime, str)
            if missing and not known:
                continue
            if missing and overflow:
                self._missing_images += 1
                continue
            if ref is None:
                # Additional returned blocks are not additional calls. A legacy
                # non-capture tool can also return an unsolicited attachment.
                ref = (self.begin_requested(args, pose) if known else
                       self.register_frame(source=None, role="attachment"))
            if missing or at_limit:
                if self._missing_images < 8:
                    self._missing_images += 1
                limit = meta.get("_binary_limit", MAX_BINARY_CHARS)
                failure = (reason or _missing_image(block, limit)) if missing else "ATTACHMENT_LIMIT"
                self._observe_capture(ref, meta, None, None, failure)
                if not known:
                    return
                ref = None
                continue
            image = ImageContent(type="image", data=data, mimeType=mime)
            self._requested_blocks.append((ref, image))
            failure = "CAPTURE_FAILED" if block.get("data_omitted") is True else None
            self._observe_capture(ref, meta, None, image, reason or failure)
            ref = None
        if ref is not None:
            self._observe_capture(ref, meta, None, None, reason)

    async def _capture_group(self, views, phase):
        # gather propagates a cancelled child without stopping its siblings.
        # Do not release the editor lock or finalize while they are observing.
        tasks = [asyncio.create_task(self._capture(view, phase)) for view in views]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _start(self, views):
        if not self.locked:
            try:
                async with asyncio.timeout(self._admit()):
                    await self.lock.acquire()
                    self.locked = True
            except TimeoutError as exc:
                raise ToolError("Request deadline expired waiting for visual review.") from exc
        self._admit()
        new = []
        for view in views:
            editor = "blender" if view == "blender" else "unity"
            if editor not in self.views:
                self.views[editor] = view
                new.append(view)
        if new:
            await self._capture_group(new, "before")
            self._admit()

    @staticmethod
    def batch_views(specs):
        """A private preference across chunks, never a command or proof of dispatch."""
        views = set()
        opaque_prefix = False
        for item in specs:
            intent = classify_visual("unity", item["name"], item["args"])
            if not views and intent.kind == "unknown":
                opaque_prefix = True
            views.update(intent.views)
        return _BatchViews(tuple(v for v in ("scene_view", "game_view") if v in views), opaque_prefix)

    async def before_call(self, editor, tool, args, *, batch_views=(), projection_only=False, asset_probe=False):
        self._admit()
        if asset_probe:
            # Private marker for fixed inspect/plan programs. Never infer it
            # from command arguments, names, or script output.
            if editor != "blender" or tool != "execute_code" or self._sealed:
                raise ToolError("Asset observation is unavailable in this review.")
            return
        if projection_only:
            # An internally bound, non-mutating projection supplies its own
            # requested frames. Do not also photograph the entire viewport.
            if (editor != "blender" or tool != "execute_code" or self._sealed
                    or self.restore_failed or self.restore_conflict):
                raise ToolError("Model projection is unavailable in this review.")
            return
        if self.options is not None:
            intent = classify_visual(editor, tool, args)
            # A native mixed chunk can hide an opaque operation amongst
            # reads. Never create a late before, even across the 25-item split.
            # Only inspect the physical prefix if there is no predeclared plan
            # or a chunk has not yet reached its first visual operation.
            if intent.kind == "mixed" and (not batch_views or not intent.views):
                commands = args["commands"]
                batch_views = self.batch_views(
                    {"name": item.get("tool"), "args": item.get("params", {})}
                    if isinstance(item, dict) and item.get("tool") != "batch_execute"
                    else {"name": None, "args": {}} for item in commands
                )
            opaque_first = (batch_views and batch_views.opaque_prefix
                            and (intent.views or intent.kind == "mixed"))
            if editor not in self.views and (intent.kind == "unknown" or opaque_first):
                self._unobserved.add(editor)
            if not intent.views:
                return
            bridge = self.blender_shot if editor == "blender" else self.unity_shot
            if self.restore_failed or self.restore_conflict or editor in self._unobserved or bridge is None:
                self._uncovered.update(intent.views)
                return
            # Mixed sequential and native batches prefer the same view, but only
            # an admitted visual dispatch can start a pair or count as uncovered.
            choice = replace(intent, views=batch_views.views) if batch_views else intent
            plan = plan_views(choice, active=tuple(self.views.values()))
            if plan.before:
                try:
                    await self._start(plan.before)
                except asyncio.CancelledError:
                    # A cancelled capture child crosses a synchronous sandbox
                    # adapter which can translate it to a domain error. Keep
                    # cancellation distinct from the outer timeout's own cancel.
                    if not asyncio.current_task().cancelling():
                        self._cancelled_before = True
                    raise
            self._uncovered.update(v for v in intent.views if v not in self.views.values())
            return
        if editor in self.views:
            return
        if editor == "unity" and self.unity_shot:
            view = unity_view(tool, args)
            if view:
                await self._start([view])
        elif editor == "blender" and self.blender_shot:
            if not is_blender_command_readonly(tool) and tool not in {"export_scene", "get_viewport_screenshot"}:
                await self._start(["blender"])

    async def run(self, operation, visual="auto"):
        requested = {"auto": [], "both": ["blender", "scene_view"]}.get(visual, [visual])
        for view in requested:
            if not (self.blender_shot if view == "blender" else self.unity_shot):
                if self.options is not None:
                    self.capture_denied = True
                    self._uncovered.update(requested)
                raise ToolError(f"Cannot capture {view}: enable the writable bridge and disable dry_run.")
        try:
            if requested:
                await self._start(requested)
            self._admit()
            try:
                payload = await operation()
                failed = False
            except Exception as exc:
                if not self.views:
                    raise
                payload = {"error": str(exc) or type(exc).__name__, "check_before_retry": True}
                failed = True
            if self._cancelled_before:
                raise asyncio.CancelledError
            if not self.views:
                return payload
            if self.options is not None and (self.restore_failed or self.restore_conflict):
                for view in self.views.values():
                    code = "RESTORE_FAILED" if self.restore_failed else "CAPTURE_FAILED"
                    self.frames[view, "after"] = ({"error": code}, None)
            else:
                await self._capture_group(self.views.values(), "after")
        finally:
            if self.locked:
                self.lock.release()
                self.locked = False

        checks = []
        images = []
        metadata = []
        for view in self.views.values():
            pair = {"view": view}
            for phase in ("before", "after"):
                info, image = self.frames.get((view, phase), ({"error": "Capture interrupted"}, None))
                if image is None:
                    pair[phase + "_error"] = info["error"]
                else:
                    images.append(image)
                    self._automatic_blocks.append((self._frame_refs[view, phase], image))
                    metadata.append(info)
                    pair[phase] = len(images)
            if "before" in pair and "after" in pair:
                try:
                    async with asyncio.timeout(self._remaining()):
                        pair.update(await asyncio.to_thread(compare_frames, images[-2], images[-1]))
                except TimeoutError:
                    pair["comparison_error"] = "Visual review budget expired."
                if "changed_percent" in pair:
                    metadata[-1]["changed_percent"] = pair["changed_percent"]
            checks.append(pair)
        result = {
            **payload, "images": metadata, "visual_checks": checks,
            "review": "Compare each numbered before/after pair with the requested change. "
                      "If missing, identical or out of frame, inspect the target before claiming success. "
                      "Do not repeat an edit just to recapture.",
        }
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False)), *images],
            structuredContent=result, isError=failed,
        )
