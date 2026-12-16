"""V01: one request's frame identities and the exact, ordered wire attachments.

This is evidence only. No operations, recapture, assertion inference, logging or
serialization. The caller supplies trusted capture facts, never a script result.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
from io import BytesIO
import re

from workspace import Workspace, WorkspaceError


_MAX_AUTOMATIC = 4
_MAX_REQUESTED = 6
_MAX_MISSING = 8
_MAX_ASSERTIONS = 8
_MAX_ENCODED = 6_000_000  # Same per-image ceiling as the two screenshot bridges.
_MAX_PIXELS = 1920 * 1920  # Match the existing VisualReview comparison budget.
_IMAGE_PREFIX = re.compile(r"iVBORw0KGg|R0lGOD[dl]h|/9j/|UklGR[0-9A-Za-z+/]{6}XRUJQ")


@dataclass(frozen=True, slots=True, eq=False)
class FrameRef:
    """Object identity is local to one request; equal bytes are not equal attempts."""

    frame_id: str


def _label(value):
    # Only small, printable labels. Never include arbitrary bridge metadata.
    if (isinstance(value, str) and re.fullmatch(r"[\w .()/+-]{1,80}", value)
            and not _IMAGE_PREFIX.search(value)):
        return value.strip() or None
    return None


def _confirmed(value):
    label = _label(value)
    return label if label and label.casefold() not in ("unknown", "n/a", "none") else None


def _size(value):
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and all(type(x) is int and 0 < x < 2**31 for x in value)):
        return list(value)
    return None


def _decode_reason(raw, mime, size, remaining=None):
    """Check headers and decode one bounded frame, without changing Pillow globals."""
    pixels = size[0] * size[1]
    if pixels > _MAX_PIXELS:
        return "PIXEL_LIMIT_EXCEEDED"
    try:
        from PIL import Image
    except (ImportError, OSError):
        return "IMAGE_DECODER_UNAVAILABLE"
    if Image.MAX_IMAGE_PIXELS is not None and pixels > Image.MAX_IMAGE_PIXELS:
        return "PIXEL_LIMIT_EXCEEDED"
    try:
        # verify checks container integrity but need not decode any pixels.
        # Reopen after verify and force load (especially for truncated JPEG).
        formats = (mime.split("/", 1)[1].upper(),)
        for verify in (True, False):
            if remaining is not None:
                remaining()
            with Image.open(BytesIO(raw), formats=formats) as image:
                if image.width * image.height > _MAX_PIXELS:
                    return "PIXEL_LIMIT_EXCEEDED"
                if list(image.size) != size:
                    return "SIZE_MISMATCH"
                if verify:
                    image.verify()
                else:
                    image.load()
    except TimeoutError:
        if remaining is not None:
            raise
        return "IMAGE_DECODE_FAILED"
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        return "PIXEL_LIMIT_EXCEEDED"
    except ImportError:
        return "IMAGE_DECODER_UNAVAILABLE"
    except Exception:
        # Decoder-specific errors must not obscure an already completed edit.
        return "IMAGE_DECODE_FAILED"
    return None


def _inspect(row, block, *, remaining=None, metadata_only=False):
    """Return whether to retain the original block, not whether it proves anything."""
    if not block.data:
        row["reason"] = "MISSING_FRAME"
        return False
    if len(block.data) > _MAX_ENCODED:
        row["reason"] = "MEDIA_TOO_LARGE"
        return False
    declared = block.mimeType.strip().lower()
    if declared not in ("image/png", "image/jpeg", "image/webp", "image/gif"):
        row["reason"] = "UNSUPPORTED_MIME"
        return False
    if metadata_only:
        row["mime_type"] = declared
        row.setdefault("reason", "CAPTURE_TIMEOUT")
        return True
    if remaining is not None:
        remaining()
    try:
        raw = base64.b64decode(block.data, validate=True)
    except ValueError:
        row["reason"] = "INVALID_BASE64"
        return False
    row.update(mime_type=declared, bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    # Legacy bridge results can be opaque. Preserve their wire slots and bytes,
    # but never certify unknown or contradictory signatures as valid evidence.
    try:
        detected, width, height = Workspace._detect_image_info(raw, "")
    except WorkspaceError:
        row["reason"] = "UNKNOWN_SIGNATURE"
        return True
    if remaining is not None:
        remaining()
    observed = _size((width, height))
    if detected != declared:
        row.update(reason="MIME_MISMATCH", detected_mime_type=detected)
    elif not observed:
        row["reason"] = "INVALID_IMAGE_HEADER"
    elif row.get("observed_size") not in (None, observed):
        row["reason"] = "SIZE_MISMATCH"
    elif reason := _decode_reason(raw, detected, observed, remaining):
        row["reason"] = reason
    row["observed_size"] = observed
    return True


def _comparisons(rows):
    """One automatic pair per editor. A comparison is not an assertion."""
    pending = {}
    for row in rows:
        key = row["requested_source"], row["role"]
        if row.get("phase") == "before":
            pending[key] = row
        elif row.get("phase") == "after" and key in pending:
            before = pending.pop(key)
            pair = dict(before_id=before["frame_id"], after_id=row["frame_id"], state="not_comparable")
            if before.get("reason") or row.get("reason"):
                pair["reason"] = "INCOMPLETE_EVIDENCE"
            elif not row["actual_source"] or before["actual_source"] != row["actual_source"]:
                pair["reason"] = "SOURCE_NOT_CONFIRMED"
            elif before["observed_size"] != row["observed_size"]:
                pair["reason"] = "SIZE_MISMATCH"
            elif not row.get("camera") or before.get("camera") != row["camera"]:
                pair["reason"] = "CAMERA_NOT_CONFIRMED"
            elif any(before.get(k) != row.get(k) for k in ("target", "pose")):
                pair["reason"] = "VIEWPOINT_MISMATCH"
            else:
                pair.update(state="comparable", identical_bytes=before["sha256"] == row["sha256"])
            yield pair


class FrameManifest:
    """Allocate before capture. Publish image_blocks once, to both wire and log."""

    def __init__(self):
        self._frames: dict[FrameRef, dict] = {}
        self._report = None
        self.image_blocks = ()

    def register_frame(self, *, source, role, phase=None, target=None, pose=None, requested_size=None) -> FrameRef:
        if self._report is not None:
            raise RuntimeError("Frame manifest already finalized.")
        ref = FrameRef(f"f{len(self._frames) + 1}")
        row = dict(frame_id=ref.frame_id, role=_label(role) or "unknown",
                   requested_source=_label(source), actual_source=None,
                   image_index=None, observed_size=None, restored=None)
        if phase in ("before", "after"):
            row["phase"] = phase
        for key, value in (("target", _label(target)), ("pose", _label(pose)),
                           ("requested_size", _size(requested_size))):
            if value is not None:
                row[key] = value
        self._frames[ref] = row
        return ref

    def observe(self, ref: FrameRef, *, actual_source=None, camera=None, observed_size=None,
                restored=None, reason=None):
        """Record observed facts even on a failed capture. reason is a local code."""
        if self._report is not None:
            raise RuntimeError("Frame manifest already finalized.")
        row = self._frames[ref]
        row.update(actual_source=_confirmed(actual_source), observed_size=_size(observed_size),
                   restored=restored if type(restored) is bool else None)
        row.pop("camera", None)
        if name := _confirmed(camera):
            row["camera"] = name
        if reason is not None:
            row["reason"] = (reason if isinstance(reason, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", reason)
                             else "CAPTURE_FAILED")

    def finalize(self, *, automatic_blocks=(), requested_blocks=(), assertions=()) -> dict:
        """Each collection is ordered (FrameRef, ImageContent) pairs, not local indices.

        Missing attempts need no placeholder. Never de-duplicate by content hash:
        even identical before and after images occupy separate wire positions.
        """
        if self._report is None:
            self._report, self.image_blocks = self._build(automatic_blocks, requested_blocks, assertions)
        return self._report

    async def finalize_bounded(self, *, automatic_blocks, requested_blocks, remaining, assertions=()):
        """Only the caller publishes; a worker finishing after timeout cannot overwrite it."""
        if self._report is None:
            inputs = tuple(automatic_blocks), tuple(requested_blocks), tuple(assertions)
            try:
                async with asyncio.timeout(remaining()):
                    packet = await asyncio.to_thread(self._build, *inputs, remaining=remaining)
                    remaining()
            except TimeoutError:
                # Preserve the exact attachment order without starting a late decode.
                packet = self._build(*inputs, metadata_only=True)
            self._report, self.image_blocks = packet
        return self._report

    def _build(self, automatic_blocks, requested_blocks, assertions, *, remaining=None, metadata_only=False):
        from mcp.types import ImageContent

        frames = {ref: dict(data) for ref, data in self._frames.items()}

        images = []
        for blocks, limit in ((automatic_blocks, _MAX_AUTOMATIC), (requested_blocks, _MAX_REQUESTED)):
            start = len(images)
            for ref, block in blocks:
                row = frames.get(ref)
                if row is None or row["image_index"] is not None or not isinstance(block, ImageContent):
                    continue
                if len(images) - start >= limit:
                    row["reason"] = "ATTACHMENT_LIMIT"
                elif _inspect(row, block, remaining=remaining, metadata_only=metadata_only):
                    images.append(block)
                    row["image_index"] = len(images)

        # Even opaque legacy bytes can look like small, valid names ("QUJD").
        media_labels = {block.data for block in images if len(block.data) <= 80}

        # Prioritize wire identities and the two automatic pairs over arbitrarily
        # many failed manual requests. Keep registration order, not arrival order.
        rows = []
        missing = missing_auto = 0
        for row in frames.values():
            if row["image_index"] is None:
                row.setdefault("reason", "MISSING_FRAME")
                if "phase" in row:
                    missing_auto += 1
                    if missing_auto > _MAX_AUTOMATIC:
                        continue
                else:
                    missing += 1
                    if missing > _MAX_MISSING:
                        continue
            if media_labels:
                for key in ("pose", "target", "camera", "role", "requested_source", "actual_source"):
                    if row.get(key) in media_labels:
                        row[key] = None
                if row.get("reason") in media_labels:
                    row["reason"] = "CAPTURE_FAILED"
            rows.append(row)
        usable = sum("reason" not in row for row in rows)
        if not rows:
            evidence = "not_requested"
        elif not usable:
            evidence = "missing"
        else:
            evidence = "complete" if usable == len(frames) else "partial"
        checks = []
        truncated = False
        for i, check in enumerate(assertions):
            if i >= _MAX_ASSERTIONS:
                truncated = True
                break
            if isinstance(check, dict) and (name := _label(check.get("name"))) and name not in media_labels:
                state = check.get("state")
                checks.append(dict(name=name, state=state if state in ("passed", "failed", "inconclusive")
                                   else "not_checked"))
        report = dict(version=1, evidence=evidence, frames=rows,
                      comparisons=list(_comparisons(rows)), assertions=checks)
        if truncated:
            report["assertions_truncated"] = True
        if len(rows) != len(frames):
            report["frames_omitted"] = len(frames) - len(rows)
        return report, tuple(images)
