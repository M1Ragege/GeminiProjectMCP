"""JSONL activity log for MCP tool calls and AI actions."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import struct
from threading import Lock
import time
from typing import Any, NamedTuple

import activity_paging as _paging
import request_trace as _trace
from activity_paging import invalidate_activity_source, note_activity_rotation

if os.name == "nt":
    import msvcrt

    import pywintypes
    import win32file
    from win32con import LOCKFILE_EXCLUSIVE_LOCK
else:
    import fcntl


MAX_ENTRIES = 400
TRIM_THRESHOLD = 480
TELEMETRY_MAX_ENTRIES = 5000
TELEMETRY_TRIM_THRESHOLD = 5500

# Fingerprint only the shipped MCP runtime. The launcher, logs, local settings,
# git state and file timestamps must not create a new group on their own.
_MCP_BUILD_FILES = (
    "server.py", "activity_log.py", "activity_paging.py", "code_mode.py", "code_nav.py", "workspace.py",
    "tool_effects.py", "outcomes.py", "read_window.py", "relay_protocol.py", "frame_manifest.py",
    "api_discovery.py", "product_metadata.py", "session_policy.py", "request_trace.py",
    "unity_bridge.py", "unity_actions.py", "unity_index.py", "unity_preflight.py", "blender_bridge.py",
    "_blender_read_observation.py", "blender_audit.py", "blender_assets.py", "blender_visual.py",
    "blender_prop_recipe.py",
    "unity_editor.py", "unity_batch_outcome.py", "unity_compile.py", "unity_scene_api.py", "unity_prefab.py",
    "unity_ui_review.py", "unity_playtest.py", "unity_visual.py",
    "model_transfer.py", "verified_transfer.py", "_verified_fbx.py",
    "visual_review.py", "visual_intent.py", "ui_audit.py",
    "scene_queries.py", "project_jobs.py", "diagnostics.py", "project_scopes.py",
    "gemini_http.py", "oauth_state.py", "sound_notify.py", "requirements.txt",
)


# Read every file every time: mtime/size (even ctime on Windows) cannot
# distinguish an in-place edit followed by a timestamp restore. Reuse only
# a normalized digest whose *complete* source bytes still match. Published
# snapshots are immutable and bounded, and no lock is held across I/O.
_BUILD_CACHE_BYTES = 8 * 1024 * 1024
_BUILD_CACHE_LOCK = Lock()
_BUILD_CACHE: dict[str, tuple[bytes, bytes]] = {}


def _build_content_digest(content: bytes) -> bytes:
    return hashlib.sha256(content.replace(b"\r\n", b"\n")).digest()


def mcp_build_id(root: Path = Path(__file__).resolve().parent) -> str:
    global _BUILD_CACHE
    with _BUILD_CACHE_LOCK:
        previous = _BUILD_CACHE
    current: dict[str, tuple[bytes, bytes]] = {}
    remaining = _BUILD_CACHE_BYTES
    digest = hashlib.sha256()
    for name in _MCP_BUILD_FILES:
        digest.update(name.encode("ascii") + b"\0")
        try:
            content = (root / name).read_bytes()
        except OSError:
            # A missing optional module should not disable logging. Retry next time.
            digest.update(hashlib.sha256(b"\0missing").digest())
            continue
        entry = previous.get(name)
        if entry is None or entry[0] != content:
            entry = (content, _build_content_digest(content))
        digest.update(entry[1])
        if len(content) <= remaining:
            current[name] = entry
            remaining -= len(content)
    with _BUILD_CACHE_LOCK:
        _BUILD_CACHE = current
    return digest.hexdigest()[:12]


MEDIA_MAX_FILES = 160
MEDIA_MAX_BYTES = 12 * 1024 * 1024
INFLIGHT_TTL_SECONDS = 180.0
SNAPSHOT_MAX_FILES = 200
SNAPSHOT_MAX_BYTES = 2 * 1024 * 1024
_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}\.bak$")
_IMAGE_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_MEDIA_EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_MEDIA_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}\.(?:png|jpg|jpeg|webp|gif)$")
RETRY_WINDOW_SECONDS = _trace.RETRY_WINDOW_SECONDS
DEFAULT_CODE_LIMIT = 80_000
DEFAULT_OUTPUT_LIMIT = 64_000
MAX_CODE_CHARS = 8000
MAX_ARG_STR_CHARS = 1000
MAX_RESULT_CHARS = 2500
MAX_LIST_ITEMS = 25
MAX_DICT_ITEMS = 30
SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "pairing_code",
    "cookie",
)

WRITE_TOOLS = frozenset({
    "replace_text",
    "batch_replace",
    "replace_lines",
    "create_file",
    "create_directory",
    "move_file",
    "delete_file",
})
READ_TOOLS = frozenset({"list_files", "search_text", "read_file", "view_image"})
DIAG_TOOLS = frozenset({
    "find_folders",
    "request_folder_access",
    "revoke_folder_access",
    "pc_diagnostics",
})
CODE_TOOLS = frozenset({"run_code", "query_project"})


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    extra = len(text) - limit
    return f"{text[:limit]}… (+{extra} симв.)"


def _is_sensitive_key(key: str) -> bool:
    lowered = key.casefold()
    return any(part in lowered for part in SENSITIVE_KEY_PARTS)


def _sanitize_value(value: Any, *, key_name: str = "", depth: int = 0) -> Any:
    if key_name and _is_sensitive_key(key_name):
        return "***"
    if depth >= 4:
        return _truncate(str(value), 200)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        limit = MAX_CODE_CHARS if key_name == "code" else MAX_ARG_STR_CHARS
        return _truncate(value, limit)
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "model_dump") and callable(value.model_dump):
        dumped = value.model_dump()
        if isinstance(dumped, dict) and dumped.get("type") == "image" and isinstance(dumped.get("data"), str):
            return {
                "type": "image",
                "mimeType": dumped.get("mimeType"),
                "base64_length": len(dumped["data"]),
            }
        return _sanitize_value(dumped, depth=depth + 1)
    if isinstance(value, (list, tuple)):
        items = [_sanitize_value(item, depth=depth + 1) for item in value[:MAX_LIST_ITEMS]]
        if len(value) > MAX_LIST_ITEMS:
            items.append(f"… (+{len(value) - MAX_LIST_ITEMS})")
        return items
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= MAX_DICT_ITEMS:
                out["…"] = f"+{len(value) - MAX_DICT_ITEMS} keys"
                break
            ks = str(k)
            if ks in ("data_base64", "data") and isinstance(v, str) and len(v) > 256 and (
                value.get("type") == "image" or "mime_type" in value or "mimeType" in value
            ):
                out[ks] = f"<image base64, {len(v)} chars>"
                continue
            out[ks] = _sanitize_value(v, key_name=ks, depth=depth + 1)
        return out
    return _truncate(str(value), MAX_ARG_STR_CHARS)


def _sniff_image_mime_and_size(raw: bytes) -> tuple[str | None, int | None, int | None]:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        w = h = None
        if len(raw) >= 24 and raw[12:16] == b"IHDR":
            w, h = struct.unpack(">II", raw[16:24])
        return "image/png", w, h
    if raw.startswith(b"\xff\xd8\xff"):
        w = h = None
        pos = 2
        n = len(raw)
        while pos + 4 <= n:
            if raw[pos] != 0xFF:
                break
            while pos < n and raw[pos] == 0xFF:
                pos += 1
            if pos >= n:
                break
            marker = raw[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if pos + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[pos:pos + 2])[0]
            if seg_len < 2 or pos + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if pos + 7 <= n:
                    h, w = struct.unpack(">HH", raw[pos + 3:pos + 7])
                break
            pos += seg_len
        return "image/jpeg", w, h
    if raw.startswith((b"GIF87a", b"GIF89a")):
        w = h = None
        if len(raw) >= 10:
            w, h = struct.unpack("<HH", raw[6:10])
        return "image/gif", w, h
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        w = h = None
        if len(raw) >= 30 and raw[12:16] == b"VP8X":
            w = 1 + int.from_bytes(raw[24:27], "little")
            h = 1 + int.from_bytes(raw[27:30], "little")
        elif len(raw) >= 30 and raw[12:16] == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
            w = struct.unpack("<H", raw[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", raw[28:30])[0] & 0x3FFF
        elif len(raw) >= 25 and raw[12:16] == b"VP8L" and raw[20] == 0x2F:
            bits = struct.unpack("<I", raw[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
        return "image/webp", w, h
    return None, None, None


def _get_block_attr(block: Any, *names: str) -> Any:
    if isinstance(block, dict):
        for name in names:
            if name in block:
                return block[name]
        return None
    for name in names:
        if hasattr(block, name):
            return getattr(block, name)
    return None


def extract_result_images(result: Any, *, max_images: int = 6) -> list[dict[str, Any]]:
    """Extract visual ImageContent blocks (up to max_images) and companion JSON metadata from a tool result."""
    # UnityBridge serializes MCP blocks inside its result envelope.
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        result = result["content"]
    blocks = result if isinstance(result, (list, tuple)) else [result]
    raw_images: list[tuple[str, str]] = []
    meta: dict[str, Any] = {}
    for block in blocks:
        btype = _get_block_attr(block, "type")
        if btype == "image" and len(raw_images) < max_images:
            data_val = _get_block_attr(block, "data")
            if isinstance(data_val, str) and data_val.strip():
                declared_mime = str(_get_block_attr(block, "mimeType", "mime_type") or "").strip().casefold()
                raw_images.append((data_val.strip(), declared_mime))
        elif btype == "text":
            txt = _get_block_attr(block, "text")
            if isinstance(txt, str) and txt.strip().startswith("{"):
                try:
                    parsed = json.loads(txt)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    meta.update(parsed)
    if not raw_images:
        return []
    batch_metas = meta.get("images") if isinstance(meta.get("images"), list) else None
    extracted: list[dict[str, Any]] = []
    for idx, (img_b64, declared_mime) in enumerate(raw_images):
        # Quick upper-bound check before base64 decoding (~4/3 expansion + padding)
        if len(img_b64) > (MEDIA_MAX_BYTES * 4 // 3) + 64:
            continue
        try:
            raw = base64.b64decode(img_b64, validate=False)
        except Exception:
            continue
        if not raw or len(raw) > MEDIA_MAX_BYTES:
            continue
        sniffed_mime, sniff_w, sniff_h = _sniff_image_mime_and_size(raw)
        mime_type = sniffed_mime or (declared_mime if declared_mime in _IMAGE_MIME_TO_EXT else None)
        if not mime_type or mime_type not in _IMAGE_MIME_TO_EXT:
            continue
        ext = _IMAGE_MIME_TO_EXT[mime_type]
        item_meta: dict[str, Any] = {}
        if batch_metas is not None and idx < len(batch_metas) and isinstance(batch_metas[idx], dict):
            item_meta = batch_metas[idx]
        width = sniff_w
        height = sniff_h
        if width is None:
            raw_w = item_meta.get("width") if item_meta.get("width") is not None else (
                meta.get("width") if meta.get("width") is not None else meta.get("imageWidth")
            )
            if isinstance(raw_w, int) and not isinstance(raw_w, bool) and raw_w > 0:
                width = raw_w
        if height is None:
            raw_h = item_meta.get("height") if item_meta.get("height") is not None else (
                meta.get("height") if meta.get("height") is not None else meta.get("imageHeight")
            )
            if isinstance(raw_h, int) and not isinstance(raw_h, bool) and raw_h > 0:
                height = raw_h
        out: dict[str, Any] = {
            "raw": raw,
            "mime_type": mime_type,
            "ext": ext,
            "bytes": len(raw),
        }
        if width is not None and height is not None:
            out["width"] = int(width)
            out["height"] = int(height)
        if item_meta.get("phase") in ("before", "after"):
            out["phase"] = item_meta["phase"]
            if isinstance(item_meta.get("changed_percent"), (int, float)):
                out["changed_percent"] = item_meta["changed_percent"]
        for key in ("path", "project", "capture_source", "captureSource", "camera"):
            val = item_meta.get(key) if isinstance(item_meta.get(key), str) and item_meta.get(key).strip() else meta.get(key)
            if isinstance(val, str) and val.strip():
                norm_key = "capture_source" if key == "captureSource" else key
                out.setdefault(norm_key, val.strip()[:260])
        extracted.append(out)
    return extracted


def extract_result_image(result: Any) -> dict[str, Any] | None:
    """Extract first visual ImageContent block and optional companion JSON metadata from a tool result."""
    images = extract_result_images(result, max_images=1)
    return images[0] if images else None


# V01 can publish four automatic and six requested images, plus up to four
# missing automatic and eight missing manual attempts in registration order.
_WIRE_IMAGES = 10
_WIRE_FRAMES = 22


class _WireFrame(NamedTuple):
    frame_id: str
    image_index: int | None
    role: str | None
    phase: str | None
    source: str | None


def finalized_visual_facts(report, blocks) -> dict:
    """Only for the server's published V01 envelope. No labels or bytes from a script."""
    from mcp.types import ImageContent

    unknown = {"evidence": "unknown", "frames": ()}
    if (type(report) is not dict or type(report.get("version")) is not int or report["version"] != 1
            or type(blocks) is not list or len(blocks) > _WIRE_IMAGES + 1):
        return unknown
    count = sum(isinstance(block, ImageContent) for block in blocks)
    evidence, rows = report.get("evidence"), report.get("frames")
    if (count > _WIRE_IMAGES or type(rows) is not list or len(rows) > _WIRE_FRAMES
            or type(evidence) is not str or evidence not in ("complete", "missing", "partial", "not_requested")
            or (evidence == "not_requested") != (not rows)):
        return unknown

    frames = []
    ids, positions = set(), set()
    for row in rows:
        if type(row) is not dict or "image_index" not in row:
            return unknown
        name, index = row.get("frame_id"), row["image_index"]
        if type(name) is not str or not re.fullmatch(r"f[1-9][0-9]{0,8}", name) or name in ids:
            return unknown
        ids.add(name)
        if index is not None:
            if type(index) is not int or not 1 <= index <= count or index in positions:
                return unknown
            positions.add(index)
        elif evidence == "complete":
            return unknown
        role = row.get("role")
        phase = row.get("phase") if role == "automatic" else None
        source = row.get("actual_source")  # Never substitute requested_source for an observation.
        frames.append(_WireFrame(
            name, index,
            role if role in ("automatic", "pose", "requested", "attachment") else None,
            phase if phase in ("before", "after") else None,
            source if source in ("scene_view", "game_view", "blender") else None,
        ))
    if len(positions) != count:
        return unknown
    return {"evidence": evidence, "frames": tuple(frames)}


def _indexed_images(frames, blocks):
    """Cache only wire slots 1..6. Identical frames are distinct in V01.

    A cache miss never shifts another slot, changes evidence, or shrinks the
    archive's wire manifest. Do not parse legacy positional metadata from text.
    """
    from mcp.types import ImageContent

    if not frames:
        return []
    by_index = {frame.image_index: frame for frame in frames if frame.image_index is not None}
    images = []
    wire = (block for block in blocks if isinstance(block, ImageContent))
    for index, block in enumerate(wire, 1):
        if index > 6:
            break
        frame = by_index.get(index)
        if frame is None or not (payload := extract_result_image(block)):
            continue
        payload.update(frame_id=frame.frame_id, image_index=index)
        for key, value in (("role", frame.role), ("phase", frame.phase), ("capture_source", frame.source)):
            if value is not None:
                payload[key] = value
        images.append(payload)
    return images


def media_dir_for(path: Path | str) -> Path:
    target = Path(path)
    return target.with_name(f"{target.stem}.media")


def inflight_path_for(path: Path | str) -> Path:
    target = Path(path)
    return target.with_name(f"{target.stem}.inflight.json")


def snapshots_dir_for(path: Path | str) -> Path:
    target = Path(path)
    return target.with_name(f"{target.stem}.snapshots")


def _prune_snapshots_dir(snapshots_dir: Path, max_files: int = SNAPSHOT_MAX_FILES) -> None:
    try:
        files = [item for item in snapshots_dir.iterdir() if item.is_file() and not item.is_symlink()]
    except OSError:
        return
    if len(files) <= max_files:
        return
    try:
        files.sort(key=lambda item: item.stat().st_mtime_ns)
    except OSError:
        return
    for old_file in files[: len(files) - max_files]:
        try:
            old_file.unlink(missing_ok=True)
        except OSError:
            pass


def _save_rollback_snapshots(
    snapshots_dir: Path,
    entry_id: int,
    raw_items: Any,
    *,
    max_files: int = SNAPSHOT_MAX_FILES,
) -> list[dict[str, Any]]:
    if not isinstance(raw_items, (list, tuple)) or not raw_items:
        return []
    saved: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    wrote_any = False
    for idx, item in enumerate(raw_items[:16]):
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "").strip().casefold()
        if action not in ("modify", "create", "delete", "move"):
            continue
        path = str(item.get("path") or "").strip().replace("\\", "/").strip("/")
        if not path or len(path) > 512:
            continue
        project = str(item.get("project") or "").strip()[:120]
        dedup_key = (project.casefold(), path.casefold())
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        meta: dict[str, Any] = {
            "project": project,
            "path": path,
            "action": action,
        }
        sha_before = item.get("sha256_before")
        if isinstance(sha_before, str) and sha_before.strip():
            meta["sha256_before"] = sha_before.strip()[:64]
        trash_path = item.get("trash_path")
        if isinstance(trash_path, str) and trash_path.strip():
            meta["trash_path"] = trash_path.strip().replace("\\", "/").strip("/")[:512]
        dest_path = item.get("destination")
        if isinstance(dest_path, str) and dest_path.strip():
            meta["destination"] = dest_path.strip().replace("\\", "/").strip("/")[:512]
        if action == "move" and not meta.get("destination"):
            continue
        raw_bytes = item.get("before_bytes")
        if action == "modify":
            if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) > SNAPSHOT_MAX_BYTES:
                continue
            snap_id = f"snap_{entry_id:06d}_{idx:02d}_{secrets.token_hex(4)}.bak"
            try:
                snapshots_dir.mkdir(parents=True, exist_ok=True)
                (snapshots_dir / snap_id).write_bytes(raw_bytes)
                wrote_any = True
            except OSError:
                continue
            meta["id"] = snap_id
            meta["bytes"] = len(raw_bytes)
        elif action == "delete":
            if isinstance(raw_bytes, (bytes, bytearray)) and len(raw_bytes) <= SNAPSHOT_MAX_BYTES:
                snap_id = f"snap_{entry_id:06d}_{idx:02d}_{secrets.token_hex(4)}.bak"
                try:
                    snapshots_dir.mkdir(parents=True, exist_ok=True)
                    (snapshots_dir / snap_id).write_bytes(raw_bytes)
                    wrote_any = True
                    meta["id"] = snap_id
                    meta["bytes"] = len(raw_bytes)
                except OSError:
                    pass
            if not meta.get("trash_path") and not meta.get("id"):
                continue
        saved.append(meta)
    if wrote_any:
        _prune_snapshots_dir(snapshots_dir, max_files=max_files)
    return saved


def read_rollback_snapshot(log_path: Path | str, snapshot_id: str) -> bytes | None:
    """Safely read a pre-edit rollback snapshot associated with an activity log."""
    cleaned = (snapshot_id or "").strip()
    if not cleaned or not _SNAPSHOT_ID_RE.fullmatch(cleaned):
        return None
    snap_dir = snapshots_dir_for(log_path)
    try:
        resolved_dir = snap_dir.resolve(strict=True)
        target = resolved_dir / cleaned
        if target.is_symlink() or not target.is_file():
            return None
        resolved_target = target.resolve(strict=True)
        if not resolved_target.is_relative_to(resolved_dir):
            return None
        size = resolved_target.stat().st_size
        if size < 0 or size > SNAPSHOT_MAX_BYTES:
            return None
        return resolved_target.read_bytes()
    except OSError:
        return None


def _read_inflight_raw(inflight_file: Path) -> list[dict[str, Any]]:
    try:
        raw = inflight_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return []
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict) and isinstance(item.get("token"), str)]


def _is_transient_win_lock_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "winerror", None) in (5, 32)


def _replace_with_retry(src: Path, dst: Path, *, retries: int = 6, base_delay: float = 0.015) -> None:
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if attempt + 1 >= retries or not _is_transient_win_lock_error(exc):
                raise
            time.sleep(base_delay * (attempt + 1))


def _unlink_with_retry(path: Path, *, retries: int = 6, base_delay: float = 0.015) -> None:
    for attempt in range(retries):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError as exc:
            if attempt + 1 >= retries or not _is_transient_win_lock_error(exc):
                raise
            time.sleep(base_delay * (attempt + 1))


def _write_inflight_raw(inflight_file: Path, items: list[dict[str, Any]]) -> None:
    tmp = inflight_file.with_suffix(".tmp")
    try:
        if not items:
            _unlink_with_retry(inflight_file)
            return
        inflight_file.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        _replace_with_retry(tmp, inflight_file)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def clear_inflight_for_pid(log_path: Path | str, pid: int) -> int:
    """Remove any in-flight tool entries owned by a stopped server PID."""
    target = Path(log_path)
    inflight_file = inflight_path_for(target)
    if not inflight_file.exists():
        return 0
    target_pid = int(pid)
    removed = 0
    try:
        with _activity_file_lock(target):
            items = _read_inflight_raw(inflight_file)
            if not items:
                return 0
            kept = [it for it in items if it.get("pid") != target_pid]
            removed = len(items) - len(kept)
            if removed > 0:
                _write_inflight_raw(inflight_file, kept)
    except OSError:
        return 0
    return removed


def read_inflight(log_path: Path | str) -> list[dict[str, Any]]:
    """Read currently running (in-flight) MCP tool calls for an activity log."""
    inflight_file = inflight_path_for(log_path)
    raw_items = _read_inflight_raw(inflight_file)
    if not raw_items:
        return []
    now_ts = time.time()
    active: list[dict[str, Any]] = []
    for item in raw_items:
        started = item.get("started_ts")
        if not isinstance(started, (int, float)) or isinstance(started, bool):
            continue
        elapsed = now_ts - float(started)
        if elapsed < -5.0 or elapsed > INFLIGHT_TTL_SECONDS:
            continue
        entry = dict(item)
        entry["elapsed_ms"] = round(max(0.0, elapsed * 1000.0), 1)
        active.append(entry)
    active.sort(key=lambda x: float(x.get("started_ts") or 0.0), reverse=True)
    return active[:12]


def _summarize_inflight_call(tool: str, args: dict[str, Any]) -> str:
    if tool in ("run_code", "query_project", "unity_run_code"):
        code = str(args.get("code") or "")
        if "unity.refresh" in code or "refresh_and_check" in code:
            return "Unity: перекомпилирует / обновляет проект…"
        if "unity.execute_code" in code or "unity_execute_code" in code:
            return "Unity: выполняет C#-код…"
        if "unity.inspect_scene" in code or "unity.audit_ui" in code:
            return "Unity: анализирует сцену / UI…"
        if "blender." in code:
            return "Blender: выполняет скрипт…"
        if "run_tests(" in code:
            return "Запускает юнит-тесты…"
        if any(fn in code for fn in ("replace_text(", "batch_replace(", "replace_lines(")):
            return "Редактирует файлы…"
        if any(fn in code for fn in ("create_file(", "create_directory(")):
            return "Создаёт файлы / папки…"
        if "delete_file(" in code:
            return "Удаляет файлы (в корзину)…"
        if "search_text(" in code:
            return "Ищет по проекту…"
        if any(fn in code for fn in ("read_file(", "read_text(", "read_version(", "file_outline(", "read_symbol(")):
            return "Читает файлы…"
        return "Выполняет скрипт…"
    return summarize_call(tool, args)


def _prune_media_dir(media_dir: Path, max_files: int = MEDIA_MAX_FILES) -> None:
    try:
        files = [item for item in media_dir.iterdir() if item.is_file() and not item.is_symlink()]
    except OSError:
        return
    if len(files) <= max_files:
        return
    try:
        files.sort(key=lambda item: item.stat().st_mtime_ns)
    except OSError:
        return
    for old_file in files[: len(files) - max_files]:
        try:
            old_file.unlink(missing_ok=True)
        except OSError:
            pass


def _save_media_image(
    media_dir: Path,
    entry_id: int,
    img_payload: dict[str, Any],
    *,
    max_files: int = MEDIA_MAX_FILES,
    index: int | None = None,
) -> dict[str, Any] | None:
    raw = img_payload.get("raw")
    ext = img_payload.get("ext")
    if not isinstance(raw, (bytes, bytearray)) or not raw or not isinstance(ext, str):
        return None
    idx_part = f"_{index:02d}" if isinstance(index, int) and index >= 0 else ""
    filename = f"img_{entry_id:06d}{idx_part}_{secrets.token_hex(4)}{ext}"
    try:
        media_dir.mkdir(parents=True, exist_ok=True)
        dest = media_dir / filename
        dest.write_bytes(raw)
        _prune_media_dir(media_dir, max_files=max_files)
    except OSError:
        return None
    meta: dict[str, Any] = {
        "id": filename,
        "mime_type": img_payload["mime_type"],
        "bytes": int(img_payload["bytes"]),
    }
    if "width" in img_payload and "height" in img_payload:
        meta["width"] = int(img_payload["width"])
        meta["height"] = int(img_payload["height"])
    for key in ("path", "project", "capture_source", "camera", "phase", "changed_percent",
                "frame_id", "image_index", "role"):
        if key in img_payload:
            meta[key] = img_payload[key]
    return meta


def read_media_image(log_path: Path | str, image_id: str) -> tuple[bytes, str] | None:
    """Safely load a cached screenshot/image snapshot associated with an activity log."""
    cleaned = (image_id or "").strip()
    if not cleaned or not _MEDIA_ID_RE.fullmatch(cleaned):
        return None
    media_dir = media_dir_for(log_path)
    try:
        resolved_dir = media_dir.resolve(strict=True)
        target = (resolved_dir / cleaned)
        if target.is_symlink() or not target.is_file():
            return None
        resolved_target = target.resolve(strict=True)
        if not resolved_target.is_relative_to(resolved_dir):
            return None
        size = resolved_target.stat().st_size
        if size <= 0 or size > MEDIA_MAX_BYTES:
            return None
        raw = resolved_target.read_bytes()
    except OSError:
        return None
    mime_type, _, _ = _sniff_image_mime_and_size(raw)
    if not mime_type:
        mime_type = _MEDIA_EXT_TO_MIME.get(resolved_target.suffix.casefold(), "application/octet-stream")
    return raw, mime_type


def _format_result_preview(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        result = {**result, "content": [
            {k: v for k, v in b.items() if k != "data"} if isinstance(b, dict) and b.get("type") == "image" else b
            for b in result["content"]
        ]}
    if isinstance(result, (list, tuple)) and any(_get_block_attr(b, "type") == "image" for b in result):
        parts: list[Any] = []
        for block in result:
            btype = _get_block_attr(block, "type")
            if btype == "text":
                txt = _get_block_attr(block, "text")
                if isinstance(txt, str) and txt.strip():
                    try:
                        parts.append(json.loads(txt))
                    except ValueError:
                        parts.append(txt)
            elif btype == "image":
                mime = str(_get_block_attr(block, "mimeType", "mime_type") or "image/png")
                data_val = _get_block_attr(block, "data")
                b64_len = len(data_val) if isinstance(data_val, str) else 0
                parts.append({"type": "image", "mime_type": mime, "approx_bytes": (b64_len * 3) // 4})
        preview_obj: Any = parts[0] if len(parts) == 2 and isinstance(parts[0], dict) else parts
        sanitized = _sanitize_value(preview_obj)
    else:
        sanitized = _sanitize_value(result)
    try:
        rendered = json.dumps(sanitized, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        rendered = str(sanitized)
    return _truncate(rendered, MAX_RESULT_CHARS)


def categorize_tool(tool: str) -> str:
    if tool.startswith("unity_"):
        return "unity"
    if tool.startswith("blender_"):
        return "blender"
    if tool in DIAG_TOOLS:
        return "diag"
    if tool in CODE_TOOLS:
        return "code"
    if tool in WRITE_TOOLS:
        return "write"
    if tool in READ_TOOLS:
        return "read"
    return "system"


def _has_writes(tool: str, status: str, result: Any, telemetry: dict[str, Any] | None = None) -> bool:
    if status == "dry_run":
        return False
    if tool in WRITE_TOOLS:
        return status == "ok"
    if tool == "run_code":
        stats = telemetry.get("stats") if isinstance(telemetry, dict) else None
        if isinstance(stats, dict) and stats.get("file_attempts"):
            if stats.get("applied_file_ops") or telemetry.get("rollback_items"):
                return True
            if stats["file_attempts"] == stats.get("write_ops"):
                return False
        if isinstance(result, dict):
            stats = result.get("stats")
            if isinstance(stats, dict) and int(stats.get("write_ops") or 0) > 0:
                return True
        if isinstance(telemetry, dict) and telemetry.get("rollback_items"):
            return True
    return False


def _first_code_line(code: str) -> str:
    for raw in code.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        return _truncate(line, 90)
    return ""


def _short_name(path_str: str) -> str:
    cleaned = str(path_str or "").strip().replace("\\", "/").rstrip("/")
    if not cleaned or cleaned == ".":
        return "корень"
    if " -> " in cleaned:
        left, right = cleaned.split(" -> ", 1)
        return f"{_short_name(left)} → {_short_name(right)}"
    parts = [p for p in cleaned.split("/") if p]
    return parts[-1] if parts else cleaned


def _format_target_list(items: list[str], *, limit: int = 2, quotes: bool = False) -> str:
    if not items:
        return ""
    shown = [f"«{_truncate(x, 36)}»" if quotes else _short_name(x) for x in items[:limit]]
    extra = len(items) - len(shown)
    joined = ", ".join(shown)
    return f"{joined} (+{extra})" if extra > 0 else joined


def _describe_unity_ops(ops: dict[str, Any], unity_targets: list[str]) -> str:
    labels: list[str] = []
    raw_op_names = [k[6:] for k in ops if isinstance(k, str) and k.startswith("unity:")]
    op_names = [op for op in raw_op_names if op != "supports_tool"] or raw_op_names
    mapping = {
        "execute_code": "выполняет C#-код",
        "manage_camera": "работает с камерой",
        "execute_custom_tool": "вызывает инструмент проекта",
        "refresh_unity": "перекомпилирует проект",
        "read_console": "читает консоль",
        "manage_scene": "работает со сценой",
        "manage_gameobject": "меняет объекты",
        "find_gameobjects": "ищет объекты",
        "manage_components": "компоненты",
        "manage_asset": "ассеты",
        "manage_editor": "управляет редактором",
        "read_resource": "читает ресурс",
        "read_resources": "читает ресурсы",
        "batch_execute": "пакет команд",
        "supports_tool": "проверка инструментов",
        "list_tools": "список инструментов",
        "list_resources": "список ресурсов",
    }
    for op in op_names:
        lbl = mapping.get(op, op.replace("_", " "))
        if lbl not in labels:
            labels.append(lbl)
    if not labels and unity_targets:
        for t in unity_targets[:2]:
            base = t.split(":", 1)[0]
            lbl = mapping.get(base, base.replace("_", " "))
            if lbl not in labels:
                labels.append(lbl)
    return " · ".join(labels[:3]) if labels else "вызов Unity"


def _describe_blender_ops(ops: dict[str, Any], blender_targets: list[str]) -> str:
    labels: list[str] = []
    op_names = [k[8:] for k in ops if isinstance(k, str) and k.startswith("blender:")]
    mapping = {
        "ping": "проверка связи",
        "get_addon_info": "информация об аддоне",
        "get_scene_info": "обзор сцены",
        "list_scene_items": "список объектов",
        "get_world_state_snapshot": "снимок сцены",
        "get_object_info": "инспекция объекта",
        "execute_code": "выполняет bpy-код",
        "bpy_api_lookup": "справка bpy API",
        "describe_node_type": "инспекция ноды",
        "export_scene": "экспорт сцены",
        "get_viewport_screenshot": "скриншот вьюпорта",
        "search_polyhaven_assets": "поиск PolyHaven",
        "download_polyhaven_asset": "загрузка PolyHaven",
        "search_sketchfab_models": "поиск Sketchfab",
        "download_sketchfab_model": "загрузка Sketchfab",
        "search_polypizza_models": "поиск PolyPizza",
        "download_polypizza_model": "загрузка PolyPizza",
    }
    for op in op_names:
        lbl = mapping.get(op, op.replace("_", " "))
        if lbl not in labels:
            labels.append(lbl)
    if not labels and blender_targets:
        for t in blender_targets[:2]:
            base = t.split(":", 1)[0]
            lbl = mapping.get(base, base.replace("_", " "))
            if lbl not in labels:
                labels.append(lbl)
    return " · ".join(labels[:3]) if labels else "вызов Blender"


def _format_created_targets(
    created_files: list[str],
    created_dirs: list[str],
    *,
    file_ops: int = 0,
    dir_ops: int = 0,
    limit: int = 2,
) -> str:
    bits: list[str] = []
    if created_files:
        prefix = "файл" if len(created_files) == 1 else "файлы"
        bits.append(f"{prefix} {_format_target_list(created_files, limit=limit)}")
    elif file_ops > 0:
        bits.append("файл" if file_ops == 1 else f"файлы ({file_ops}×)")
    if created_dirs:
        prefix = "папку" if len(created_dirs) == 1 else "папки"
        bits.append(f"{prefix} {_format_target_list(created_dirs, limit=limit)}")
    elif dir_ops > 0:
        bits.append("папку" if dir_ops == 1 else f"папки ({dir_ops}×)")
    return ", ".join(bits)


def _summarize_code_mode_telemetry(
    args: dict[str, Any],
    telemetry: dict[str, Any],
) -> str:
    ops = telemetry.get("ops") if isinstance(telemetry.get("ops"), dict) else {}
    targets = _compact_targets(telemetry)
    if not ops and not targets:
        return ""
    parts: list[str] = []
    stats = telemetry.get("stats") or {}
    is_dry = bool(args.get("dry_run") or stats.get("dry_run"))

    modify_ops = sum(
        int((ops.get(k) or {}).get("n", 0))
        for k in ("replace_text", "batch_replace", "replace_lines", "move_file")
        if isinstance(ops.get(k), dict)
    )
    create_file_ops = int((ops.get("create_file") or {}).get("n", 0)) if isinstance(ops.get("create_file"), dict) else 0
    create_dir_ops = int((ops.get("create_directory") or {}).get("n", 0)) if isinstance(ops.get("create_directory"), dict) else 0
    delete_ops = int((ops.get("delete_file") or {}).get("n", 0)) if isinstance(ops.get("delete_file"), dict) else 0
    # In mixed calls the operation timings include previews, but the targets
    # and diff describe only applied changes.
    if stats.get("preview_ops") and not is_dry:
        modify_ops = create_file_ops = create_dir_ops = delete_ops = 0
    create_ops = create_file_ops + create_dir_ops
    edit_ops = modify_ops + create_ops + delete_ops

    edited_files = list(targets.get("edit", []))
    created_files = list(targets.get("create_file", []))
    created_dirs = list(targets.get("create_dir", []))
    deleted_files = list(targets.get("delete_file", []))
    if modify_ops == 0 and create_ops > 0 and not created_files and not created_dirs and edited_files:
        if create_dir_ops > 0 and create_file_ops == 0:
            created_dirs = edited_files
        else:
            created_files = edited_files
        edited_files = []

    has_modify = modify_ops > 0 or bool(edited_files)
    has_create = create_ops > 0 or bool(created_files) or bool(created_dirs)
    has_delete = delete_ops > 0 or bool(deleted_files)

    if has_modify:
        verb = "Предпросмотр правок" if is_dry else "Редактирует"
        tgt = _format_target_list(edited_files)
        parts.append(f"{verb} {tgt}" if tgt else f"{verb} ({modify_ops})")
    if has_create:
        created_desc = _format_created_targets(
            created_files,
            created_dirs,
            file_ops=create_file_ops,
            dir_ops=create_dir_ops,
        )
        if has_modify:
            c_verb = "создаст" if is_dry else "создаёт"
            parts.append(f"{c_verb} {created_desc}" if created_desc else f"{c_verb} ({create_ops})")
        else:
            c_verb = "Предпросмотр: создаст" if is_dry else "Создаёт"
            parts.append(f"{c_verb} {created_desc}" if created_desc else f"{c_verb} ({create_ops})")
    if has_delete:
        d_prefix = "файл" if len(deleted_files) == 1 else "файлы"
        d_tgt = f"{d_prefix} {_format_target_list(deleted_files, limit=2)}" if deleted_files else (f"файлы ({delete_ops}×)" if delete_ops > 1 else "файл")
        if has_modify or has_create:
            d_verb = "удалит" if is_dry else "удаляет"
        else:
            d_verb = "Предпросмотр: удалит" if is_dry else "Удаляет"
        parts.append(f"{d_verb} {d_tgt}")

    unity_ops = {k: v for k, v in ops.items() if isinstance(k, str) and k.startswith("unity:")}
    if unity_ops or targets.get("unity"):
        parts.append("Unity: " + _describe_unity_ops(unity_ops, targets.get("unity", [])))

    blender_ops = {k: v for k, v in ops.items() if isinstance(k, str) and k.startswith("blender:")}
    if blender_ops or targets.get("blender"):
        parts.append("Blender: " + _describe_blender_ops(blender_ops, targets.get("blender", [])))

    search_n = int((ops.get("search_text") or {}).get("n", 0)) if isinstance(ops.get("search_text"), dict) else 0
    if search_n > 0 or targets.get("search"):
        q_txt = _format_target_list(targets.get("search", []), limit=2, quotes=True)
        sp = targets.get("search_path", [])
        where = f" в {sp[0]}" if sp else ""
        if q_txt:
            parts.append(f"Ищет {q_txt}{where}")
        else:
            parts.append(f"Ищет текст ({search_n}×)")

    read_n = sum(
        int((ops.get(k) or {}).get("n", 0))
        for k in ("read_file", "read_text", "read_version", "file_info", "file_outline", "read_symbol")
        if isinstance(ops.get(k), dict)
    )
    # Omit redundant 'Читает' if it's only reading the exact same file(s) already being edited or created
    touched_files = set(edited_files) | set(created_files)
    read_targets = [r for r in targets.get("read", []) if r not in touched_files]
    if read_targets:
        parts.append("Читает " + _format_target_list(read_targets, limit=3))
    elif read_n > 0 and not (has_modify or has_create):
        parts.append(f"Читает файлы ({read_n}×)")

    browse_n = sum(
        int((ops.get(k) or {}).get("n", 0))
        for k in ("list_files", "walk_files", "exists")
        if isinstance(ops.get(k), dict)
    )
    if (browse_n > 0 or targets.get("browse")) and len(parts) < 2:
        bt = _format_target_list(targets.get("browse", []), limit=2)
        parts.append(f"Смотрит {bt}" if bt else f"Смотрит структуру ({browse_n}×)")

    chk_n = int((ops.get("check_syntax") or {}).get("n", 0)) if isinstance(ops.get("check_syntax"), dict) else 0
    if chk_n > 0:
        if parts:
            parts.append(f"синтаксис ×{chk_n}")
        else:
            ct = _format_target_list(targets.get("check", []), limit=3)
            parts.append(f"Проверяет синтаксис {ct}" if ct else f"Проверяет синтаксис ({chk_n}×)")

    test_n = int((ops.get("run_tests") or {}).get("n", 0)) if isinstance(ops.get("run_tests"), dict) else 0
    if test_n > 0 or targets.get("tests"):
        tt = targets.get("tests", [])
        tf = f" ({tt[0]})" if (tt and tt[0] != "all") else ""
        parts.append(f"тесты{tf}" if parts else f"Запускает тесты{tf}")

    diag_ops = [k[5:] for k in ops if isinstance(k, str) and k.startswith("diag:")]
    if diag_ops:
        parts.append("Диагностика: " + ", ".join(diag_ops[:3]))

    if not parts and ("activity_logs" in ops or "activity_stats" in ops):
        if "activity_logs" in ops and "activity_stats" in ops:
            parts.append("Смотрит логи и статистику MCP")
        elif "activity_stats" in ops:
            parts.append("Смотрит сводку телеметрии")
        else:
            parts.append("Смотрит журнал логов")

    if "notify_done" in ops or targets.get("notify"):
        if not parts:
            nt = targets.get("notify", [])
            msg = nt[0] if (nt and nt[0] not in ("ok", "warn", "error")) else ""
            parts.append(f"Сигнал завершения: {msg}" if msg else "Сигнал завершения")
        elif len(parts) < 3:
            parts.append("🔔 готово")

    return " · ".join(parts[:3])


def summarize_call(
    tool: str,
    args: dict[str, Any] | None = None,
    result: Any = None,
    error: str | None = None,
    telemetry: dict[str, Any] | None = None,
) -> str:
    args = args or {}
    project = str(args.get("project") or "").strip()
    prefix = f"[{project}] " if project else ""

    if tool == "workspace_info":
        if isinstance(result, dict) and isinstance(result.get("projects"), list):
            count = len(result["projects"])
            ro = " (только чтение)" if result.get("read_only") else ""
            return f"Проектов: {count}{ro}"
        return "Запрос информации о проектах"

    if tool in ("run_code", "query_project", "unity_run_code"):
        if isinstance(telemetry, dict):
            smart = _summarize_code_mode_telemetry(args, telemetry)
            if smart:
                return smart
        snippet = _first_code_line(str(args.get("code") or ""))
        parts = []
        if snippet:
            parts.append(snippet)
        if args.get("dry_run"):
            parts.append("dry_run")
        if isinstance(result, dict) and isinstance(result.get("stats"), dict):
            stats = result["stats"]
            stat_bits = []
            io_calls = stats.get("io_calls")
            if isinstance(io_calls, int) and io_calls > 0:
                stat_bits.append(f"io: {io_calls}")
            write_ops = stats.get("write_ops")
            if isinstance(write_ops, int) and write_ops > 0:
                stat_bits.append(f"запись: {write_ops}")
            unity_calls = stats.get("unity_calls")
            if isinstance(unity_calls, int) and unity_calls > 0:
                stat_bits.append(f"unity: {unity_calls}")
            blender_calls = stats.get("blender_calls")
            if isinstance(blender_calls, int) and blender_calls > 0:
                stat_bits.append(f"blender: {blender_calls}")
            diag_calls = stats.get("diag_calls")
            if isinstance(diag_calls, int) and diag_calls > 0:
                stat_bits.append(f"diag: {diag_calls}")
            if stat_bits:
                parts.append(" · ".join(stat_bits))
        return prefix + (" — ".join(parts) if parts else "Выполнение скрипта")

    if tool == "read_file":
        path = str(args.get("path") or "")
        start = int(args.get("start_line", 1))
        count = int(args.get("line_count", 120))
        if start < 0:
            return f"{prefix}{path} (с конца: {start}, до {count} строк)"
        return f"{prefix}{path} (строки {start}..{start + count - 1})"

    if tool == "list_files":
        path = str(args.get("path") or ".")
        depth = args.get("depth", 2)
        return f"{prefix}{path} (depth={depth})"

    if tool == "search_text":
        query = _truncate(str(args.get("query") or ""), 60)
        path = str(args.get("path") or ".")
        return f'{prefix}"{query}" в {path}'

    if tool == "batch_replace":
        path = str(args.get("path") or "")
        edits = args.get("edits")
        n = len(edits) if isinstance(edits, list) else 0
        return f"{prefix}{path} ({n} правок)"

    if tool in ("replace_text", "replace_lines"):
        return f"{prefix}{args.get('path', '')}"

    if tool == "create_file":
        path = str(args.get("path") or "")
        created_dirs = result.get("created_dirs") if isinstance(result, dict) and isinstance(result.get("created_dirs"), list) else []
        extra_dirs = f" (+папки: {_format_target_list(created_dirs, limit=2)})" if created_dirs else ""
        return f"{prefix}Создаёт файл {path}{extra_dirs}"

    if tool == "create_directory":
        return f"{prefix}Создаёт папку {args.get('path', '')}"

    if tool == "move_file":
        return f"{prefix}{args.get('path', '')} → {args.get('destination', '')}"

    if tool == "delete_file":
        return f"{prefix}Удаляет файл {args.get('path', '')} (в корзину)"

    if tool == "view_image":
        raw_paths = args.get("paths")
        if isinstance(raw_paths, (list, tuple)):
            clean_paths = [str(item).strip() for item in raw_paths if str(item).strip()]
            if len(clean_paths) == 1:
                return f"{prefix}Изображение: {clean_paths[0]}"
            if len(clean_paths) > 1:
                shown = _format_target_list(clean_paths, limit=2)
                return f"{prefix}Изображения ({len(clean_paths)}): {shown}"
        return f"{prefix}Изображение: {args.get('path', '')}"

    if tool == "unity_screenshot":
        src = str(args.get("capture_source") or "game_view")
        src_lbl = "Scene View" if src == "scene_view" else "Game View"
        target = str(args.get("view_target") or "").strip()
        extra = f" · {target}" if target else ""
        return f"Скриншот Unity ({src_lbl}{extra})"

    if tool == "unity_list_tools":
        search = str(args.get("search") or "").strip()
        return f'Поиск инструментов: "{search}"' if search else "Список инструментов Unity"

    if tool == "unity_call_tool":
        params = args.get("arguments") or {}
        if (args.get("name") in ("manage_camera", "manage_scene") and isinstance(params, dict)
                and params.get("action") in ("screenshot", "screenshot_multiview")):
            return summarize_call("unity_screenshot", params, result, error)
        return str(args.get("name") or "Вызов инструмента Unity")

    if tool == "unity_read_resource":
        return str(args.get("uri") or "")

    if tool == "unity_list_resources":
        return "Список ресурсов Unity"

    if tool == "blender_screenshot":
        size = args.get("max_size")
        fmt = str(args.get("image_format") or "png").upper()
        return f"Скриншот Blender ({fmt}, до {size}px)" if size else f"Скриншот Blender ({fmt})"

    if tool == "find_folders":
        query = _truncate(str(args.get("query") or ""), 60)
        scope = str(args.get("scope") or "auto")
        return f'"{query}" (scope={scope})'

    if tool == "request_folder_access":
        return str(args.get("path") or "")

    if tool == "revoke_folder_access":
        return str(args.get("project") or "")

    if tool == "pc_diagnostics":
        check = str(args.get("check") or "sys_info")
        extra = ""
        if check == "event_logs":
            extra = f" ({args.get('log', 'Application')}, {args.get('level', 'Error')})"
        elif check == "processes" and args.get("process_name"):
            extra = f" ({args.get('process_name')})"
        elif check == "ports" and args.get("port"):
            extra = f" (port={args.get('port')})"
        return f"{check}{extra}"

    if error:
        return _truncate(error.splitlines()[0], 100)
    return tool


def _parse_jsonl_lines(path: Path, *, resolve_retries: bool = False) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    # Keep rotation and file maintenance byte-independent of display logic.
    retries = _trace.RetryIndex() if resolve_retries else None
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("id"), int):
            if retries is not None:
                retries.observe(item)
            entries.append(item)
    return entries


def read_entries(
    path: Path | str,
    *,
    after_id: int = 0,
    limit: int = 200,
    status: str = "",
    tool: str = "",
    category: str = "",
) -> dict[str, Any]:
    target = Path(path)
    clamped_limit = max(1, min(int(limit), MAX_ENTRIES))
    entries = _parse_jsonl_lines(target, resolve_retries=True)
    if not entries:
        return {
            "entries": [],
            "last_id": 0,
            "total": 0,
            "reset": after_id > 0,
        }
    latest_id = entries[-1]["id"]
    reset = False
    if after_id > 0:
        if after_id > latest_id:
            reset = True
            pool = entries
        else:
            pool = [item for item in entries if item["id"] > after_id]
    else:
        pool = entries
    status_filter = status.strip().casefold() if isinstance(status, str) else ""
    tool_filter = tool.strip().casefold() if isinstance(tool, str) else ""
    category_filter = category.strip().casefold() if isinstance(category, str) else ""
    if status_filter:
        pool = [item for item in pool if str(item.get("status", "")).casefold() == status_filter]
    if tool_filter:
        pool = [item for item in pool if str(item.get("tool", "")).casefold() == tool_filter]
    if category_filter:
        pool = [item for item in pool if str(item.get("category", "")).casefold() == category_filter]
    selected = pool[-clamped_limit:]
    # Keep legacy error chips searchable under the same code as the summary.
    # Only the parsed entries change, never the stored history.
    for item in selected:
        if _hard_error(item):
            code, detail = _resolve_error(item)
            item["error_code"] = code
            if detail:
                item["error_detail"] = detail
    out: dict[str, Any] = {
        "entries": selected,
        "last_id": latest_id,
        "total": len(entries),
        "reset": reset,
    }
    if status_filter or tool_filter or category_filter:
        out["matched"] = len(pool)
    return out


def telemetry_path_for(path: Path | str) -> Path:
    """Derive the compact telemetry JSONL path corresponding to an activity log path."""
    target = Path(path)
    name = target.name
    if name.startswith("telemetry-") or ".telemetry." in name:
        return target
    if name.startswith("activity-"):
        return target.with_name("telemetry-" + name[len("activity-"):])
    suffix = target.suffix or ".jsonl"
    return target.with_name(f"{target.stem}.telemetry{suffix}")


_GENERIC_ERROR_CODES = frozenset({
    "", "workspace_error", "sandbox_error", "unknown_error", "runtime_error", "value_error",
})


def classify_error(error_type: str | None, error_message: str | None) -> tuple[str, dict[str, Any]]:
    """Map an exception type and message to a stable snake_case error_code and structured details."""
    etype = (error_type or "").strip()
    msg = str(error_message or "").strip()
    low = msg.casefold()
    detail: dict[str, Any] = {}

    if "unity c# 6 pre-flight check failed" in low or "unity execute_code pre-flight safety check failed" in low:
        line = re.search(r"\bLine (\d+):", msg)
        if line:
            detail["line"] = int(line.group(1))
        return "csharp_preflight", detail

    m_out = re.search(r"Output size \((\d+) chars\) exceeds (\d+) chars", msg)
    if m_out:
        detail["output_chars"] = int(m_out.group(1))
        detail["limit_chars"] = int(m_out.group(2))
        return "output_too_large", detail

    if "code exceeds maximum length" in low or "string_too_long" in low:
        return "code_too_long", detail
    if "ast exceeds limit" in low:
        return "ast_too_large", detail
    if "timed out" in low or "превышено время" in low:
        return "timeout", detail
    if "maximum step limit" in low:
        return "step_limit", detail
    if "maximum memory budget" in low:
        return "memory_limit", detail
    if "maximum workspace calls" in low:
        return "io_limit", detail
    if "maximum read budget" in low:
        return "read_budget_limit", detail
    if "maximum write operations" in low:
        return "write_limit", detail
    if "maximum unity mcp calls" in low:
        return "unity_call_limit", detail
    if "maximum blender mcp calls" in low:
        return "blender_call_limit", detail
    if "maximum diagnostic calls" in low:
        return "diag_call_limit", detail

    m_name = re.search(r"NameError:\s*name '([^']+)' is not defined", msg)
    if m_name or etype == "NameError":
        if m_name:
            detail["missing_name"] = m_name.group(1)
        return "missing_name", detail

    m_attr = re.search(r"AttributeError:\s*(.+)", msg)
    if m_attr or etype == "AttributeError" or "not allowed on 'nonetype'" in low:
        m_specific = re.search(r"(?:has no attribute|Attribute) '([^']+)'", msg)
        if m_specific:
            detail["attribute"] = m_specific.group(1)
        return "missing_attribute", detail

    m_key_q = re.search(r"KeyError:\s*['\"]([^'\"]+)['\"]", msg)
    m_key_any = re.search(r"KeyError:\s*(.+)", msg)
    if m_key_q or m_key_any or etype == "KeyError":
        if m_key_q:
            detail["key"] = m_key_q.group(1)[:80]
        elif m_key_any:
            detail["key"] = m_key_any.group(1).strip()[:80]
        return "missing_key", detail

    if "syntaxerror" in low or etype == "SyntaxError":
        m_line = re.search(r"line (\d+)", low)
        if m_line:
            detail["line"] = int(m_line.group(1))
        return "syntax_error", detail

    if "project name is ambiguous" in low:
        return "ambiguous_project", detail
    if "specify a project" in low:
        return "unspecified_project", detail
    if "use a configured project name" in low:
        return "unknown_project", detail
    if "old_text" in low or "фрагмент" in low:
        amb_pos = low.find("встречается несколько раз")
        nf_pos = low.find("не найден")
        if amb_pos != -1 or nf_pos != -1:
            indices = [int(m) for m in re.findall(r"правка #(\d+)", low)]
            if indices:
                detail["edit_index"] = indices[0]
                if len(indices) > 1:
                    detail["edit_indices"] = indices
            if amb_pos != -1 and (nf_pos == -1 or amb_pos < nf_pos):
                return "ambiguous_match", detail
            return "match_not_found", detail
    if "файл изменился" in low or "sha-256" in low or "sha256" in low:
        return "sha_mismatch", detail
    if "read-only" in low or "только чтение" in low:
        return "read_only_blocked", detail
    if "dunder" in low or "not allowed" in low or "unsupported" in low or "import" in low:
        return "sandbox_blocked", detail
    if (
        etype == "FileNotFoundError"
        or "filenotfounderror" in low
        or "no such file" in low
        or "не найден" in low
        or "не удается найти" in low
        or "не удаётся найти" in low
        or "winerror 2" in low
        or "winerror 3" in low
    ):
        return "file_not_found", detail
    m_size = re.search(r"размер файла превы(?:шает|сит)\s+(\d+)\s*миб", low)
    if m_size:
        detail["max_mib"] = int(m_size.group(1))
        return "file_too_large", detail
    if etype == "AssertionError" or low.startswith("assertionerror"):
        return "assertion_error", detail
    if etype == "TypeError" or "typeerror:" in low:
        return "type_error", detail
    if etype == "IndexError" or "indexerror:" in low:
        return "index_error", detail
    if etype == "ZeroDivisionError" or "zerodivisionerror:" in low:
        return "zero_division", detail
    if etype == "ValueError" or "valueerror:" in low:
        return "value_error", detail
    m_edit = re.search(r"правка затрагивает более (\d+) строк", low)
    if m_edit:
        detail["max_lines"] = int(m_edit.group(1))
        return "edit_too_large", detail
    if "правка слишком большая для предпросмотра" in low:
        return "edit_too_large", detail
    m_lines = re.search(r"в файле (\d+) строк", low)
    if m_lines:
        detail["total_lines"] = int(m_lines.group(1))
        return "line_out_of_range", detail
    if "укажите папку" in low or "укажите обычный файл" in low:
        return "invalid_path_type", detail
    if "validation error" in low or "укажите max_chars" in low or "must be" in low:
        return "validation_error", detail
    if etype == "UnityBridgeError" or "unity mcp" in low:
        return "unity_error", detail
    if etype == "BlenderBridgeError" or "blender mcp" in low:
        return "blender_error", detail
    if etype == "DiagnosticError":
        return "diag_error", detail
    if etype:
        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", etype).lower()
        return snake, detail
    return "unknown_error", detail


def _compact_stats(raw_stats: Any) -> dict[str, Any]:
    if not isinstance(raw_stats, dict):
        return {}
    stats: dict[str, Any] = {
        k: raw_stats[k]
        for k in ("io_calls", "read_bytes", "search_bytes", "alloc_bytes", "steps",
                  "write_ops", "applied_file_ops", "preview_ops", "dry_run",
                  "unity_calls", "blender_calls", "diag_calls")
        if k in raw_stats and isinstance(raw_stats[k], (int, float, bool))
    }
    index = raw_stats.get("unity_index")
    if type(index) is dict:
        counters = {
            key: value
            for key in ("refreshes", "coalesced", "wait_us", "work_us")
            if type(value := index.get(key)) is int and value >= 0
        }
        if counters:
            stats["unity_index"] = counters
    return stats


def _compact_targets(telemetry: Any) -> dict[str, list[str]]:
    if not isinstance(telemetry, dict):
        return {}
    raw = telemetry.get("targets")
    if not isinstance(raw, dict):
        return {}
    allowed = ("edit", "create_file", "create_dir", "delete_file", "tests", "read", "search", "search_path", "browse", "check", "unity", "blender", "diag", "notify")
    out: dict[str, list[str]] = {}
    for k in allowed:
        vals = raw.get(k)
        if isinstance(vals, (list, tuple)):
            cleaned = [str(v).strip()[:96] for v in vals if isinstance(v, str) and v.strip()][:8]
            if cleaned:
                out[k] = cleaned
    return out


def _compact_telemetry_fields(telemetry: Any) -> dict[str, Any]:
    if not isinstance(telemetry, dict):
        return {}
    out: dict[str, Any] = {}
    queries = telemetry.get("scene_queries")
    if isinstance(queries, list) and queries:
        out["scene_queries"] = [
            {k: q[k] for k in ("indexed", "generation", "rebuilt", "linksCached", "indexMs", "elapsedMs")
             if isinstance(q.get(k), (float, int))}
            for q in queries[:24] if isinstance(q, dict)
        ]
    timings = telemetry.get("timings_ms")
    if isinstance(timings, dict):
        clean_timings = {
            k: round(float(v), 2)
            for k, v in timings.items()
            if k in ("fs", "unity", "blender", "diag", "sandbox") and isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        if clean_timings:
            out["timings_ms"] = clean_timings
    phases = telemetry.get("work_phase_ms")
    if isinstance(phases, dict):
        measured = {
            key: round(value, 3)
            for key in ("source_read", "line_processing", "search_walk", "search_backend",
                        "script_parse", "result_serialization")
            if type(value := phases.get(key)) in (int, float) and 0 <= value <= 600_000
        }
        if measured:
            out["work_phase_ms"] = measured
    ops = telemetry.get("ops")
    if isinstance(ops, dict) and ops:
        clean_ops: dict[str, dict[str, Any]] = {}
        for idx, (op_name, info) in enumerate(ops.items()):
            if idx >= 40:
                break
            if isinstance(info, dict):
                n_val = int(info.get("n", 0))
                ms_val = round(float(info.get("ms", 0.0)), 2)
                max_val = round(float(info.get("max_ms", ms_val)), 2)
                if n_val > 0:
                    clean_ops[str(op_name)[:80]] = {"n": n_val, "ms": ms_val, "max_ms": max_val}
        if clean_ops:
            out["ops"] = clean_ops
    projects = telemetry.get("projects")
    if isinstance(projects, (list, tuple)):
        clean_projects = [str(p)[:80] for p in projects if isinstance(p, str) and p.strip()][:12]
        if clean_projects:
            out["projects"] = clean_projects
    payload = telemetry.get("payload")
    if isinstance(payload, dict):
        clean_payload = {
            k: int(v)
            for k, v in payload.items()
            if k in ("code_chars", "ast_nodes", "output_chars", "stdout_chars")
            and isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        clean_payload.update({
            key: value for key in ("source_read_bytes", "output_bytes")
            if type(value := payload.get(key)) is int and 0 <= value <= 1024 ** 4
        })
        if clean_payload:
            out["payload"] = clean_payload
    truncations = telemetry.get("truncations")
    if isinstance(truncations, dict):
        clean_trunc = {
            str(k)[:40]: int(v)
            for k, v in truncations.items()
            if isinstance(v, int) and not isinstance(v, bool) and v > 0
        }
        if clean_trunc:
            out["truncations"] = clean_trunc
    match_modes = telemetry.get("match_modes")
    if isinstance(match_modes, dict):
        clean_mm = {
            k: int(v)
            for k, v in match_modes.items()
            if k in ("exact", "rstrip", "indent_adjusted")
            and isinstance(v, int)
            and not isinstance(v, bool)
            and v > 0
        }
        if clean_mm:
            out["match_modes"] = clean_mm
    unity_errors = telemetry.get("unity_errors")
    if isinstance(unity_errors, (list, tuple)) and unity_errors:
        clean_uerrs: list[dict[str, str]] = []
        for raw_err in unity_errors[:10]:
            if not isinstance(raw_err, dict):
                continue
            utool = str(raw_err.get("tool") or "").strip()[:80]
            ukind = str(raw_err.get("kind") or "logical_error").strip()[:32]
            umsg = str(raw_err.get("message") or "").strip()[:200]
            if utool or umsg:
                clean_uerrs.append({"tool": utool or "unity", "kind": ukind, "message": umsg})
        if clean_uerrs:
            out["unity_errors"] = clean_uerrs
    diff_stats = telemetry.get("diff_stats")
    if isinstance(diff_stats, dict):
        raw_add = diff_stats.get("added", 0)
        raw_rem = diff_stats.get("removed", 0)
        if (
            isinstance(raw_add, (int, float)) and not isinstance(raw_add, bool)
            and isinstance(raw_rem, (int, float)) and not isinstance(raw_rem, bool)
        ):
            added = max(0, int(raw_add))
            removed = max(0, int(raw_rem))
            if added > 0 or removed > 0:
                clean_ds: dict[str, Any] = {"added": added, "removed": removed}
                raw_files = diff_stats.get("files")
                if isinstance(raw_files, dict) and raw_files:
                    clean_files: dict[str, list[int]] = {}
                    for idx, (fp, pair) in enumerate(raw_files.items()):
                        if idx >= 15:
                            break
                        if not isinstance(fp, str) or not fp.strip():
                            continue
                        if isinstance(pair, (list, tuple)) and len(pair) == 2:
                            fa, fr = pair[0], pair[1]
                            if (
                                isinstance(fa, (int, float)) and not isinstance(fa, bool)
                                and isinstance(fr, (int, float)) and not isinstance(fr, bool)
                            ):
                                fa_i = max(0, int(fa))
                                fr_i = max(0, int(fr))
                                if fa_i > 0 or fr_i > 0:
                                    clean_files[fp.strip()[:160]] = [fa_i, fr_i]
                    if clean_files:
                        clean_ds["files"] = clean_files
                out["diff_stats"] = clean_ds
    raw_chunks = telemetry.get("diff_chunks")
    if isinstance(raw_chunks, (list, tuple)) and raw_chunks:
        clean_chunks: list[dict[str, str]] = []
        total_c = 0
        for ch in raw_chunks[:10]:
            if not isinstance(ch, dict):
                continue
            cpath = str(ch.get("path") or "").strip()[:160]
            cdiff = ch.get("diff")
            if isinstance(cdiff, str) and cdiff.strip() and total_c < 10000:
                piece = cdiff.strip()
                if len(piece) > 10000 - total_c:
                    piece = piece[: 10000 - total_c] + "\n... (diff сокращён)"
                clean_chunks.append({"path": cpath or "file", "diff": piece})
                total_c += len(piece)
        if clean_chunks:
            out["diff_chunks"] = clean_chunks
    return out


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int((len(sorted_vals) - 1) * pct)))
    return round(sorted_vals[idx], 1)


def _hard_error(item: dict[str, Any]) -> bool:
    # In v2 a stage code (e.g. a bounded wait expiring) can describe a
    # sub-operation without turning a successful outer request into a failure.
    if type(item.get("event_version")) is int and item["event_version"] == 2:
        return bool(item.get("status") == "error" or item.get("error")
                    or item.get("_error_present") is True)
    return bool(item.get("status") == "error" or item.get("error") or item.get("error_code"))


def _resolve_error(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    code = str(item.get("error_code") or "").strip()
    detail = item.get("error_detail") if isinstance(item.get("error_detail"), dict) else {}
    raw = item.get("error")
    if not code or (code in _GENERIC_ERROR_CODES and raw):
        inferred, inferred_detail = classify_error(item.get("error_type"), raw)
        if not code or inferred not in _GENERIC_ERROR_CODES:
            return inferred, detail or inferred_detail
    return code, detail


def _metric_projection(safe: dict, raw: dict, current_id: str) -> dict:
    """Retain only bounded typed facts. Session/project filters ran on input."""
    safe["build_id"] = current_id if raw.get("build_id") == current_id else None
    versioned = type(raw.get("event_version")) is int and raw["event_version"] == 2
    if versioned:
        # Preserve the fact, never the error text, in this in-memory projection.
        safe["_error_present"] = bool(raw.get("error"))
        safe["event_version"] = 2
        safe["origin"] = _trace.event_origin(raw)
        for key, allowed in (("operation", _trace._OPERATIONS), ("domain_outcome", _trace._DOMAIN),
                             ("job_state", _trace._JOB_STATES), ("evidence", _trace._EVIDENCE)):
            safe[key] = _trace._label(raw.get(key), allowed)
        if raw.get("failure_stage") is not None:
            safe["failure_stage"] = _trace._label(raw["failure_stage"], _trace._STAGES)
        for key in ("request_id", "job_ref"):
            value = raw.get(key)
            if type(value) is str and _trace._REF.fullmatch(value):
                safe[key] = value
        link = raw.get("retry_link")
        if type(link) is dict:
            previous = link.get("request_id")
            safe["retry_link"] = {"kind": _trace._label(link.get("kind"), _trace._RETRIES),
                                  "request_id": previous if type(previous) is str
                                  and _trace._REF.fullmatch(previous) else None}
        safe["phase_ms"] = _trace._measured(raw.get("phase_ms"), _trace._STAGES)
        safe["wire_bytes"] = _trace._measured(raw.get("wire_bytes"), _trace._WIRE, integers=True)
        if safe["operation"] == "job_status":
            safe.pop("retry_of", None)

    # A typed sub-result or a poll's job_wait_expired does not make an otherwise
    # successful MCP call a hard failure. Keep old archives' error-code rule.
    if safe["status"] == "error" or raw.get("error") or (not versioned and raw.get("error_code")):
        code = raw.get("error_code")
        if type(code) is str and code in _trace._CODES:
            safe["error_code"] = code
        else:
            safe.setdefault("error_code", "unknown_error")
    else:
        safe.pop("error_code", None)
    errors = raw.get("unity_errors")
    if type(errors) is list and errors:
        safe["unity_errors"] = [
            {"kind": _trace._label(e.get("kind"), ("err_prefix", "is_error", "logical_error",
                                                  "success_false", "status_error"))}
            for e in errors[:10] if type(e) is dict
        ]
    for key, names in (
        ("timings_ms", ("fs", "unity", "blender", "diag", "sandbox")),
        ("payload", ("code_chars", "ast_nodes", "output_chars", "stdout_chars")),
        ("match_modes", ("exact", "rstrip", "indent_adjusted")),
        ("truncations", ("stdout", "output", "search_text:max_matches", "search_text:tier_budget")),
    ):
        values = _trace._measured(raw.get(key), names, integers=key != "timings_ms")
        if values:
            safe[key] = values
    ops = raw.get("ops")
    if type(ops) is dict:
        safe["ops"] = {name: value for name, info in ops.items() if name in _trace._OPERATIONS
                       and (value := _trace._measured(info, ("n", "ms", "max_ms")))}
    # Legacy #228 only, in this v2 projection. Require the exact old adapter
    # diagnostic and a measured run_tests operation. Never retain message text
    # or override an explicit typed event, even if its wording happens to match.
    count = safe.get("ops", {}).get("run_tests", {}).get("n")
    message = raw.get("error")
    if ("event_version" not in raw and raw.get("tool") == "run_code" and safe["status"] == "error"
            and raw.get("error_type") == "WorkspaceError" and raw.get("error_code") == "workspace_error"
            and type(count) is int and count > 0 and type(message) is str and len(message) <= 80
            and re.fullmatch(r"Запуск run_tests\.py превысил таймаут \("
                             r"(?:(?:[0-9]|[1-9][0-9]|10[0-9]|11[0-4])\.[0-9]|115\.0) с\)\.", message)):
        safe["error_code"] = "tests_timeout"
    return safe


def _metric_rows(activity: Path, archive: Path, *, origin: str, current_id: str,
                 since_hours: float | None, session_id: str, project: str) -> tuple[list, str, int]:
    """Use only this channel. Never fall back from a malformed/redirected archive."""
    selected = []
    cutoff = time.time() - since_hours * 3600.0 if since_hours is not None else None
    sid = session_id.strip()
    proj = project.strip().casefold()
    seen = 0

    def collect(safe, raw):
        nonlocal seen
        seen += 1
        if origin != "all" and _trace.event_origin(raw) != origin:
            return
        if cutoff is not None and (type(raw.get("ts")) not in (float, int) or raw["ts"] < cutoff):
            return
        if sid and raw.get("session_id") != sid:
            return
        if proj:
            names, args = raw.get("projects"), raw.get("args")
            name = args.get("project") if type(args) is dict else None
            if not (type(name) is str and name.casefold() == proj) and not (
                    type(names) is list and any(type(p) is str and p.casefold() == proj for p in names)):
                return
        selected.append(_metric_projection(safe, raw, current_id))

    for path in dict.fromkeys((archive, activity)):
        try:
            _paging._read_verified_rows(path, collect, archive=path == archive)
        except FileNotFoundError:
            if seen:
                raise _paging._SourceChanged from None
            continue
        if seen:
            return selected, "telemetry" if path == archive else "activity_fallback", seen
    return [], "empty", 0


def _measured_totals(rows: list[dict], field: str) -> dict | None:
    # Do not sum different transport boundaries or impute missing observations.
    totals = {}
    for row in rows:
        for key, value in (row.get(field) or {}).items():
            bucket = totals.setdefault(key, {"observed": 0, "total": 0})
            bucket["observed"] += 1
            bucket["total"] += value
    return totals or None


def summarize_telemetry(
    path: Path | str,
    *,
    last_n: int = 1000,
    since_hours: float | None = None,
    session_id: str = "",
    project: str = "",
    build: str = "all",
    code_limit: int = DEFAULT_CODE_LIMIT,
    output_limit: int = DEFAULT_OUTPUT_LIMIT,
    metrics_version: int | None = None,
    origin: str = "all",
) -> dict[str, Any]:
    """Aggregate compact telemetry (or fallback activity log) into actionable MCP/Code Mode metrics."""
    if build not in ("current", "previous", "all"):
        raise ValueError("build must be current, previous or all")
    if metrics_version is not None and (type(metrics_version) is not int or metrics_version != 2):
        raise ValueError("metrics_version must be 2 or None.")
    if type(origin) is not str or origin not in _trace._ORIGINS | {"all"}:
        raise ValueError("Invalid activity origin.")
    if metrics_version is None and origin != "all":
        raise ValueError("Selecting an origin requires metrics_version=2.")
    if metrics_version == 2:
        if type(last_n) is not int or not 1 <= last_n <= TELEMETRY_MAX_ENTRIES:
            raise ValueError("Invalid activity window.")
        if since_hours is not None and (type(since_hours) not in (float, int)
                                        or not 0 <= since_hours <= (1 << 53) - 1):
            raise ValueError("Invalid time filter.")
        if type(project) is not str or type(session_id) is not str:
            raise ValueError("Invalid activity filters.")
    clamped_n = max(1, min(int(last_n), TELEMETRY_MAX_ENTRIES))
    act_path = Path(path)
    tel_path = telemetry_path_for(act_path)
    current_id = mcp_build_id()
    if metrics_version == 2:
        try:
            pool, source, total_in_file = _metric_rows(
                act_path, tel_path, origin=origin, current_id=current_id,
                since_hours=since_hours, session_id=session_id, project=project,
            )
        except (_paging._SourceChanged, OSError, OverflowError, EOFError, ValueError, RecursionError) as exc:
            reason = ("source_changed" if isinstance(exc, _paging._SourceChanged)
                      else "source_too_large" if isinstance(exc, OverflowError)
                      else "log_unavailable" if isinstance(exc, OSError)
                      else "incomplete_line" if isinstance(exc, EOFError) else "invalid_jsonl")
            return {"available": False, "reason": reason, "reset_required": True, "incomplete": True,
                    "analyzed": 0, "phase_ms": None, "wire_bytes": None,
                    **_trace.summarize_events([], origin=origin, last_n=clamped_n)}
    else:
        entries = _parse_jsonl_lines(tel_path, resolve_retries=True)
        source = "telemetry"
        if not entries and tel_path != act_path:
            entries = _parse_jsonl_lines(act_path, resolve_retries=True)
            source = "activity_fallback" if entries else "empty"
        elif not entries:
            source = "empty"

        total_in_file = len(entries)
        pool = entries
        if since_hours is not None:
            cutoff = time.time() - max(0.0, float(since_hours)) * 3600.0
            pool = [e for e in pool if float(e.get("ts") or 0.0) >= cutoff]
        sid_filter = session_id.strip() if isinstance(session_id, str) else ""
        if sid_filter:
            pool = [e for e in pool if str(e.get("session_id", "")) == sid_filter]
        proj_filter = project.strip().casefold() if isinstance(project, str) else ""
        if proj_filter:
            def _matches_proj(item: dict[str, Any]) -> bool:
                projs = item.get("projects")
                if isinstance(projs, list) and any(str(p).casefold() == proj_filter for p in projs):
                    return True
                args = item.get("args")
                if isinstance(args, dict) and str(args.get("project", "")).casefold() == proj_filter:
                    return True
                return False
            pool = [e for e in pool if _matches_proj(e)]

    # Select the build before limiting. A busy new build must not push every
    # old entry out of the comparison window. Unstamped legacy logs stay old.
    groups = {
        "current": [e for e in pool if e.get("build_id") == current_id],
        "previous": [e for e in pool if e.get("build_id") != current_id],
        "all": pool,
    }
    comparison = {}
    for group, rows in groups.items():
        window = rows[-clamped_n:]
        comparison[group] = {
            "total": len(rows),
            "analyzed": len(window),
            "errors": sum(
                _hard_error(e) or bool(isinstance(e.get("unity_errors"), list) and e["unity_errors"])
                for e in window
            ),
        }
    meta = {
        "available": True, "source": source, "total_in_file": total_in_file,
        "build_id": current_id, "build": build, "builds": comparison,
    }
    pool = groups[build][-clamped_n:]
    if metrics_version == 2:
        meta.update(_trace.summarize_events(pool, origin=origin, last_n=clamped_n))
        meta["phase_ms"] = _measured_totals(pool, "phase_ms")
        meta["wire_bytes"] = _measured_totals(pool, "wire_bytes")
    if not pool:
        return {**meta, "analyzed": 0, "effective_error_count": 0, "top_error_codes": []}

    by_tool: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_category: dict[str, int] = {}
    by_project: dict[str, int] = {}
    sessions_map: dict[str, dict[str, Any]] = {}
    err_codes: dict[str, dict[str, Any]] = {}
    missing_names: dict[str, int] = {}
    all_durs: list[float] = []
    rc_durs: list[float] = []
    timing_totals = {"fs": 0.0, "unity": 0.0, "blender": 0.0, "diag": 0.0, "sandbox": 0.0}
    ops_agg: dict[str, list[float]] = {}
    trunc_totals: dict[str, int] = {}
    match_mode_totals = {"exact": 0, "rstrip": 0, "indent_adjusted": 0}
    code_chars_list: list[float] = []
    output_chars_list: list[float] = []
    max_ast_nodes = 0
    max_stdout_chars = 0
    near_code_limit = 0
    near_output_limit = 0
    error_count = 0
    error_ms = 0.0
    unity_logical_calls = 0
    unity_logical_total = 0
    unity_logical_ms = 0.0
    unity_logical_by_kind: dict[str, int] = {}
    unity_logical_by_tool: dict[str, int] = {}
    unity_logical_samples: list[dict[str, Any]] = []
    retry_calls = 0
    retry_ms = 0.0
    slow_candidates: list[dict[str, Any]] = []

    for item in pool:
        tool_name = str(item.get("tool", "?"))
        st = str(item.get("status", "?"))
        cat = str(item.get("category", "?"))
        dur = float(item.get("duration_ms") or 0.0)
        by_tool[tool_name] = by_tool.get(tool_name, 0) + 1
        by_status[st] = by_status.get(st, 0) + 1
        by_category[cat] = by_category.get(cat, 0) + 1
        all_durs.append(dur)
        if tool_name == "run_code":
            rc_durs.append(dur)

        projs = item.get("projects")
        if isinstance(projs, list):
            for p in projs:
                ps = str(p)
                by_project[ps] = by_project.get(ps, 0) + 1

        sid = str(item.get("session_id") or "legacy")
        s_rec = sessions_map.get(sid)
        if s_rec is None:
            s_rec = {"session_id": sid, "calls": 0, "errors": 0, "total_ms": 0.0}
            sessions_map[sid] = s_rec
        s_rec["calls"] += 1
        s_rec["total_ms"] += dur

        if item.get("retry_of"):
            retry_calls += 1
            retry_ms += dur

        is_hard_error = _hard_error(item)
        resolved_ecode = item.get("error_code")
        if is_hard_error:
            error_count += 1
            error_ms += dur
            s_rec["errors"] += 1
            ecode, edetail = _resolve_error(item)
            resolved_ecode = ecode
            bucket = err_codes.get(ecode)
            if bucket is None:
                bucket = {"code": ecode, "count": 0, "sample_error": str(item.get("error") or "")[:180]}
                err_codes[ecode] = bucket
            bucket["count"] += 1
            mname = edetail.get("missing_name")
            if isinstance(mname, str) and mname:
                missing_names[mname] = missing_names.get(mname, 0) + 1

        uerrs = item.get("unity_errors")
        if isinstance(uerrs, list) and uerrs:
            if not is_hard_error:
                unity_logical_calls += 1
                unity_logical_ms += dur
            for ue in uerrs:
                if not isinstance(ue, dict):
                    continue
                ukind = str(ue.get("kind") or "logical_error")
                utool = str(ue.get("tool") or "unity")
                umsg = str(ue.get("message") or "")[:180]
                unity_logical_total += 1
                unity_logical_by_kind[ukind] = unity_logical_by_kind.get(ukind, 0) + 1
                unity_logical_by_tool[utool] = unity_logical_by_tool.get(utool, 0) + 1
                if len(unity_logical_samples) < 10:
                    unity_logical_samples.append({
                        "id": item.get("id"),
                        "time": item.get("time"),
                        "tool": utool,
                        "kind": ukind,
                        "message": umsg,
                    })
                if not is_hard_error:
                    lcode = f"unity_logical:{ukind}"
                    lbucket = err_codes.get(lcode)
                    if lbucket is None:
                        lbucket = {"code": lcode, "count": 0, "sample_error": f"{utool}: {umsg}"[:180]}
                        err_codes[lcode] = lbucket
                    lbucket["count"] += 1

        timings = item.get("timings_ms")
        if isinstance(timings, dict):
            for k in timing_totals:
                v = timings.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    timing_totals[k] += float(v)

        ops = item.get("ops")
        if isinstance(ops, dict):
            for op_name, op_val in ops.items():
                if not isinstance(op_val, dict):
                    continue
                n_val = int(op_val.get("n") or 0)
                ms_val = float(op_val.get("ms") or 0.0)
                mx_val = float(op_val.get("max_ms") or ms_val)
                if n_val <= 0:
                    continue
                agg = ops_agg.get(op_name)
                if agg is None:
                    ops_agg[op_name] = [n_val, ms_val, mx_val]
                else:
                    agg[0] += n_val
                    agg[1] += ms_val
                    if mx_val > agg[2]:
                        agg[2] = mx_val

        truncs = item.get("truncations")
        if isinstance(truncs, dict):
            for tk, tv in truncs.items():
                if isinstance(tv, int) and tv > 0:
                    trunc_totals[tk] = trunc_totals.get(tk, 0) + tv

        mmodes = item.get("match_modes")
        if isinstance(mmodes, dict):
            for mk in ("exact", "rstrip", "indent_adjusted"):
                mv = mmodes.get(mk)
                if isinstance(mv, int) and not isinstance(mv, bool) and mv > 0:
                    match_mode_totals[mk] += mv

        payload = item.get("payload")
        if isinstance(payload, dict):
            cc = payload.get("code_chars")
            if isinstance(cc, (int, float)) and cc > 0:
                code_chars_list.append(float(cc))
                if cc >= code_limit * 0.7:
                    near_code_limit += 1
            oc = payload.get("output_chars")
            if isinstance(oc, (int, float)) and oc > 0:
                output_chars_list.append(float(oc))
                if oc >= output_limit * 0.7:
                    near_output_limit += 1
            an = int(payload.get("ast_nodes") or 0)
            if an > max_ast_nodes:
                max_ast_nodes = an
            sc = int(payload.get("stdout_chars") or 0)
            if sc > max_stdout_chars:
                max_stdout_chars = sc

        slow_candidates.append({
            "id": item.get("id"),
            "time": item.get("time"),
            "tool": tool_name,
            "status": st,
            "duration_ms": round(dur, 1),
            "projects": projs if isinstance(projs, list) else [],
            "timings_ms": timings if isinstance(timings, dict) else None,
            "error_code": resolved_ecode,
        })

    all_durs.sort()
    rc_durs.sort()
    code_chars_list.sort()
    output_chars_list.sort()
    analyzed = len(pool)
    timing_sum = sum(timing_totals.values())
    timing_share = {
        k: round((v / timing_sum) * 100.0, 1) if timing_sum > 0 else 0.0
        for k, v in timing_totals.items()
    }

    ops_list = [
        {
            "op": k,
            "n": int(v[0]),
            "total_ms": round(v[1], 1),
            "avg_ms": round(v[1] / v[0], 1),
            "max_ms": round(v[2], 1),
        }
        for k, v in ops_agg.items()
    ]
    top_ops_by_time = sorted(ops_list, key=lambda x: -x["total_ms"])[:15]
    top_ops_by_count = sorted(ops_list, key=lambda x: -x["n"])[:15]
    top_error_codes = sorted(err_codes.values(), key=lambda x: -x["count"])[:15]
    slowest_calls = sorted(slow_candidates, key=lambda x: -x["duration_ms"])[:10]
    sessions = [
        {
            "session_id": s["session_id"],
            "calls": s["calls"],
            "errors": s["errors"],
            "error_rate_pct": round((s["errors"] / s["calls"]) * 100.0, 1) if s["calls"] else 0.0,
            "avg_ms": round(s["total_ms"] / s["calls"], 1) if s["calls"] else 0.0,
        }
        for s in list(sessions_map.values())[-10:]
    ]

    def _dur_summary(vals: list[float]) -> dict[str, Any]:
        if not vals:
            return {"count": 0}
        return {
            "count": len(vals),
            "p50": _percentile(vals, 0.50),
            "p90": _percentile(vals, 0.90),
            "p99": _percentile(vals, 0.99),
            "avg": round(sum(vals) / len(vals), 1),
            "max": round(vals[-1], 1),
        }

    return {
        **meta,
        "analyzed": analyzed,
        "id_range": [pool[0].get("id"), pool[-1].get("id")],
        "time_range": [pool[0].get("time"), pool[-1].get("time")],
        "sessions": sessions if metrics_version is None else [],
        "by_tool": by_tool,
        "by_status": by_status,
        "by_category": by_category,
        "by_project": by_project,
        "error_count": error_count,
        "error_rate_pct": round((error_count / analyzed) * 100.0, 1),
        "effective_error_count": error_count + unity_logical_calls,
        "effective_error_rate_pct": round(((error_count + unity_logical_calls) / analyzed) * 100.0, 1),
        "unity_logical_errors": {
            "calls": unity_logical_calls,
            "total": unity_logical_total,
            "ms": round(unity_logical_ms, 1),
            "by_kind": unity_logical_by_kind,
            "by_tool": unity_logical_by_tool,
            "samples": unity_logical_samples,
        },
        "top_error_codes": top_error_codes,
        "missing_names": missing_names,
        "wasted_turns": {
            "error_calls": error_count,
            "retry_calls": retry_calls,
            "retry_pct": round((retry_calls / analyzed) * 100.0, 1),
            "error_ms": round(error_ms, 1),
            "retry_ms": round(retry_ms, 1),
        },
        "duration_ms": {
            "overall": _dur_summary(all_durs),
            "run_code": _dur_summary(rc_durs),
        },
        "timings_ms_totals": {
            **{k: round(v, 1) for k, v in timing_totals.items()},
            "share_pct": timing_share,
        },
        "top_ops_by_time": top_ops_by_time,
        "top_ops_by_count": top_ops_by_count,
        "truncations": trunc_totals,
        "match_modes": {
            "total": sum(match_mode_totals.values()),
            "exact": match_mode_totals["exact"],
            "rstrip": match_mode_totals["rstrip"],
            "indent_adjusted": match_mode_totals["indent_adjusted"],
            "fallback_count": match_mode_totals["rstrip"] + match_mode_totals["indent_adjusted"],
            "fallback_pct": round(
                ((match_mode_totals["rstrip"] + match_mode_totals["indent_adjusted"]) / sum(match_mode_totals.values())) * 100.0,
                1,
            ) if sum(match_mode_totals.values()) > 0 else 0.0,
        },
        "search_truncations": {
            "max_matches": trunc_totals.get("search_text:max_matches", 0),
            "tier_budget": trunc_totals.get("search_text:tier_budget", 0),
            "limit_cutoffs": {
                k[len("search_text:"):]: v
                for k, v in trunc_totals.items()
                if k.startswith("search_text:") and k not in ("search_text:max_matches", "search_text:tier_budget")
            },
        },
        "payload_peaks": {
            "max_code_chars": int(code_chars_list[-1]) if code_chars_list else 0,
            "p90_code_chars": int(_percentile(code_chars_list, 0.90)),
            "near_code_limit": near_code_limit,
            "max_ast_nodes": max_ast_nodes,
            "max_output_chars": int(output_chars_list[-1]) if output_chars_list else 0,
            "p90_output_chars": int(_percentile(output_chars_list, 0.90)),
            "near_output_limit": near_output_limit,
            "max_stdout_chars": max_stdout_chars,
        },
        "slowest_calls": slowest_calls,
    }


@contextmanager
def _activity_file_lock(path: Path):
    # Lock a separate file because log rotation replaces the JSONL file.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a+b") as lock_file:
        if os.name == "nt":
            try:
                win32file.LockFileEx(
                    msvcrt.get_osfhandle(lock_file.fileno()), LOCKFILE_EXCLUSIVE_LOCK,
                    0, 1, pywintypes.OVERLAPPED(),
                )
            except pywintypes.error as error:
                raise OSError(str(error)) from error
        else:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield



# The live journal contains only allow-listed lifecycle metadata, not activity
# arguments or results. Normal completed records still live in the existing log.
LIFECYCLE_MAX_ROWS = 1024
LIFECYCLE_TRIM_ROWS = 1280
LIFECYCLE_MAX_BYTES = 512 * 1024
_LIVE_CALL_KEY = re.compile(r"[0-9a-f]{20}")
_LIVE_CLIENT_KEY = re.compile(r"[0-9a-f]{32}")
_LIVE_CLIENT_TAG = re.compile(r"(?:dot|codex|local)(?::[1-9][0-9]?)?")
_LIVE_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,79}")


def lifecycle_path_for(path: Path | str) -> Path:
    target = Path(path)
    return target.with_name(target.stem + ".lifecycle.jsonl")


def _lifecycle_call_key(token: str) -> str:
    # This is an opaque UI correlation id, never the raw in-flight token.
    return hashlib.blake2s(token.encode("utf-8"), digest_size=10).hexdigest()


def _live_tool_name(value: Any) -> str:
    return value if type(value) is str and _LIVE_TOOL_NAME.fullmatch(value) else ""


def _project_live_event(raw: Any) -> dict[str, Any] | None:
    if type(raw) is not dict:
        return None
    seq, when, pid = raw.get("id"), raw.get("at_ms"), raw.get("pid")
    phase, key = raw.get("phase"), raw.get("call_key")
    if (type(seq) is not int or not 0 < seq < 2**53 or
        type(when) is not int or not 0 < when < 2**53 or
        type(pid) is not int or not 0 < pid < 2**32 or
        phase not in ("start", "finish") or type(key) is not str or
        not _LIVE_CALL_KEY.fullmatch(key)):
        return None
    event = {"id": seq, "at_ms": when, "pid": pid, "phase": phase, "call_key": key}
    if phase == "start" and (tool := _live_tool_name(raw.get("tool"))):
        event["tool"] = tool
    return event


def read_lifecycle_events(path: Path | str) -> list[dict[str, Any]] | None:
    """Read the retained stream atomically enough for a checked replay cursor."""
    target = lifecycle_path_for(path)
    try:
        if target.is_symlink():
            return None
        with target.open("rb") as file:
            raw = file.read(LIFECYCLE_MAX_BYTES + 1)
    except OSError:
        return None
    if len(raw) > LIFECYCLE_MAX_BYTES:
        return None
    # A concurrent writer can leave a line in progress; never publish it early.
    end = raw.rfind(b"\n")
    if end < 0:
        return []
    events: list[dict[str, Any]] = []
    previous = 0
    for line in raw[:end].splitlines()[-LIFECYCLE_TRIM_ROWS:]:
        try:
            event = _project_live_event(json.loads(line))
        except (ValueError, UnicodeError, RecursionError):
            continue
        if event is None or event["id"] <= previous:
            continue
        events.append(event)
        previous = event["id"]
    return events


def project_live_inflight(items: Any) -> list[dict[str, Any]]:
    """Same snapshot as the launcher poll, but with no raw input or tokens."""
    result: list[dict[str, Any]] = []
    for item in (items[:12] if type(items) is list else ()):
        if type(item) is not dict:
            continue
        pid, started = item.get("pid"), item.get("started_ts")
        key = item.get("call_key")
        if type(key) is not str or not _LIVE_CALL_KEY.fullmatch(key):
            token = item.get("token")
            if type(token) is not str or not 0 < len(token) <= 100:
                continue
            key = _lifecycle_call_key(token)
        if type(pid) is not int or not 0 < pid < 2**32:
            continue
        if type(started) not in (int, float) or not 0 < started < 1e10:
            continue
        safe: dict[str, Any] = {"call_key": key, "pid": pid, "started_ts": started}
        if tool := _live_tool_name(item.get("tool")):
            safe["tool"] = tool
        instance = item.get("client_instance_id")
        if type(instance) is str and _LIVE_CLIENT_KEY.fullmatch(instance):
            safe["client_instance_id"] = instance
        tag = item.get("client_tag")
        if type(tag) is str and _LIVE_CLIENT_TAG.fullmatch(tag):
            safe["client_tag"] = tag
        result.append(safe)
    return result


def _log_file_version(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def clear_log(path: Path | str, *, clear_telemetry: bool = False) -> None:
    target = Path(path)
    targets = (target, lifecycle_path_for(target))
    if clear_telemetry:
        targets += (telemetry_path_for(target),)
    media_dir = media_dir_for(target)
    snaps_dir = snapshots_dir_for(target)
    inflight_file = inflight_path_for(target)
    try:
        with _activity_file_lock(target):
            for log_path in dict.fromkeys(targets):
                try:
                    log_path.write_text("", encoding="utf-8")
                    invalidate_activity_source(log_path)
                except OSError:
                    pass
            try:
                inflight_file.unlink(missing_ok=True)
            except OSError:
                pass
            for side_dir in (media_dir, snaps_dir):
                if side_dir.is_dir():
                    try:
                        for item in side_dir.iterdir():
                            if item.is_file() and not item.is_symlink():
                                try:
                                    item.unlink(missing_ok=True)
                                except OSError:
                                    pass
                    except OSError:
                        pass
    except OSError:
        pass


def _log_client_fields(trace: _trace.RequestTrace | None) -> dict:
    if type(trace) is not _trace.RequestTrace or trace.client is None:
        return {}
    fields = {"client_instance_id": trace.client.value}
    tag = trace.client.display_tag
    if type(tag) is str and re.fullmatch(r"(?:dot|codex|local)(?::[1-9][0-9]?)?", tag):
        fields["client_tag"] = tag
    if trace.model_hint:
        if trace.model_hint.model:
            fields["client_model"] = trace.model_hint.model
        if trace.model_hint.effort:
            fields["client_effort"] = trace.model_hint.effort
    return fields


def _trusted_trace_fields(trace: _trace.RequestTrace | None, facts: dict | None) -> dict:
    """Optional server facts only. A telemetry/result dictionary is never a trace."""
    if type(trace) is not _trace.RequestTrace:
        return {}
    facts = facts if type(facts) is dict else {}
    try:
        return _trace.event_fields(
            trace, failure_stage=facts.get("failure_stage"), error_code=facts.get("error_code"),
            job_state=facts.get("job_state"), domain_outcome=facts.get("domain_outcome"),
            evidence=facts.get("evidence"), phase_ms=facts.get("phase_ms"),
            wire_bytes=facts.get("wire_bytes"),
        )
    except Exception:
        # A broken optional observer must not change either the recorded outcome
        # or the caller's result. Do not print a potentially sensitive exception.
        return {}


class ActivityLogger:
    """Append-only bounded JSONL logger for MCP tool invocations + compact telemetry archive."""

    def __init__(
        self,
        path: Path | str,
        *,
        max_entries: int = MAX_ENTRIES,
        telemetry_path: Path | str | None = None,
        telemetry_max_entries: int = TELEMETRY_MAX_ENTRIES,
    ):
        self.path = Path(path)
        self.telemetry_path = Path(telemetry_path) if telemetry_path is not None else telemetry_path_for(self.path)
        self.media_dir = media_dir_for(self.path)
        self.snapshots_dir = snapshots_dir_for(self.path)
        self.inflight_path = inflight_path_for(self.path)
        self.lifecycle_path = lifecycle_path_for(self.path)
        self._lifecycle_seq = 0
        self._lifecycle_count = 0
        self._lifecycle_version: tuple[int, int, int] | None = None
        self.max_entries = max(20, int(max_entries))
        self.trim_threshold = self.max_entries + 80
        self.telemetry_max_entries = max(50, int(telemetry_max_entries))
        self.telemetry_trim_threshold = self.telemetry_max_entries + 500
        self.session_id = secrets.token_hex(6)
        # Pin the running server's revision even if an update replaces files.
        self.build_id = mcp_build_id()
        self.server_pid = os.getpid()
        self._lock = Lock()
        self._next_id = 0
        self._line_count = 0
        self._telemetry_line_count = 0
        self._log_versions: dict[Path, tuple[int, int, int] | None] = {}
        self._retries = _trace.RetryIndex()

    def _sync_log_state(self, target: Path, line_count: int) -> int:
        version = _log_file_version(target)
        if target in self._log_versions and self._log_versions[target] == version:
            return line_count
        entries = _parse_jsonl_lines(target)
        if entries:
            self._next_id = max(self._next_id, entries[-1]["id"])
        self._log_versions[target] = version
        return len(entries)

    @staticmethod
    def _append_file_locked(
        target: Path,
        entry: dict[str, Any],
        line_count: int,
        max_entries: int,
        trim_threshold: int,
    ) -> int:
        target.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(entry, ensure_ascii=False)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(serialized + "\n")
        line_count += 1
        if line_count >= trim_threshold:
            entries = _parse_jsonl_lines(target)
            if len(entries) <= max_entries:
                return len(entries)
            kept = entries[-max_entries:]
            tmp_path = target.with_suffix(target.suffix + ".tmp")
            try:
                with tmp_path.open("w", encoding="utf-8") as handle:
                    for item in kept:
                        handle.write(json.dumps(item, ensure_ascii=False) + "\n")
                prior = _log_file_version(target)
                replacement = _log_file_version(tmp_path)
                _replace_with_retry(tmp_path, target)
                if prior and replacement:
                    note_activity_rotation(target, prior[0], replacement[0])
                return len(kept)
            except OSError:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return line_count


    def _append_lifecycle_locked(self, phase: str, token: str, tool: str = "") -> None:
        """Best-effort telemetry; never fail a user request on write errors."""
        target = self.lifecycle_path
        try:
            version = _log_file_version(target)
            if version != self._lifecycle_version:
                retained = read_lifecycle_events(self.path) or []
                if retained:
                    self._lifecycle_seq = max(self._lifecycle_seq, retained[-1]["id"])
                self._lifecycle_count = len(retained)
                self._lifecycle_version = version
            self._lifecycle_seq += 1
            event: dict[str, Any] = {
                "id": self._lifecycle_seq,
                "phase": phase,
                "at_ms": time.time_ns() // 1_000_000,
                "call_key": _lifecycle_call_key(token),
                "pid": self.server_pid,
            }
            if phase == "start" and (name := _live_tool_name(tool)):
                event["tool"] = name
            self._lifecycle_count = self._append_file_locked(
                target, event, self._lifecycle_count, LIFECYCLE_MAX_ROWS, LIFECYCLE_TRIM_ROWS
            )
            self._lifecycle_version = _log_file_version(target)
        except OSError:
            pass


    def begin_inflight(
        self,
        *,
        tool: str,
        args: dict[str, Any] | None = None,
        category: str | None = None,
        trace: _trace.RequestTrace | None = None,
    ) -> str:
        token = f"{self.session_id}_{secrets.token_hex(4)}"
        now_ts = time.time()
        now = datetime.now(timezone.utc).astimezone()
        raw_args = args or {}
        proj = str(raw_args.get("project") or "").strip()
        projects = [Path(proj).name if ("\\" in proj or "/" in proj) else proj] if proj else []
        rec: dict[str, Any] = {
            "token": token,
            "call_key": _lifecycle_call_key(token),
            "started_ts": round(now_ts, 3),
            "started_time": now.strftime("%H:%M:%S"),
            "session_id": self.session_id,
            "build_id": self.build_id,
            "pid": self.server_pid,
            "tool": tool,
            "category": category or categorize_tool(tool),
            "summary": _truncate(_summarize_inflight_call(tool, raw_args), 140),
            **_log_client_fields(trace),
        }
        if projects:
            rec["projects"] = projects
        try:
            with self._lock, _activity_file_lock(self.path):
                items = [
                    it for it in _read_inflight_raw(self.inflight_path)
                    if isinstance(it.get("started_ts"), (int, float))
                    and (now_ts - float(it["started_ts"])) <= INFLIGHT_TTL_SECONDS
                    and it.get("token") != token
                ]
                items.append(rec)
                try:
                    _write_inflight_raw(self.inflight_path, items[-16:])
                finally:
                    self._append_lifecycle_locked('start', token, tool)
        except OSError:
            pass
        return token

    def end_inflight(self, token: str | None) -> None:
        if not token:
            return
        now_ts = time.time()
        try:
            with self._lock, _activity_file_lock(self.path):
                items = [
                    it for it in _read_inflight_raw(self.inflight_path)
                    if it.get("token") != token
                    and isinstance(it.get("started_ts"), (int, float))
                    and (now_ts - float(it["started_ts"])) <= INFLIGHT_TTL_SECONDS
                ]
                try:
                    _write_inflight_raw(self.inflight_path, items)
                finally:
                    self._append_lifecycle_locked('finish', token)
        except OSError:
            pass

    def record(
        self,
        *,
        tool: str,
        args: dict[str, Any] | None = None,
        status: str = "ok",
        duration_ms: float = 0.0,
        result: Any = None,
        image_blocks: list | None = None,
        error: str | None = None,
        error_type: str | None = None,
        telemetry: dict[str, Any] | None = None,
        category: str | None = None,
        summary: str | None = None,
        trace: _trace.RequestTrace | None = None,
        trace_facts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record once. The host explicitly passes the trace from its selected channel."""
        # A nested file helper may preview a write even when the outer
        # run_code call is live. Never infer this from user-controlled output.
        host_stats = telemetry.get("stats") if isinstance(telemetry, dict) else None
        if tool == "run_code" and status == "ok" and isinstance(host_stats, dict) and host_stats.get("dry_run"):
            status = "dry_run"
        clean_args = _sanitize_value(args or {})
        resolved_category = category or categorize_tool(tool)
        resolved_summary = (
            summary if summary is not None else summarize_call(tool, args or {}, result, error, telemetry=telemetry)
        )
        now_ts = time.time()
        now = datetime.now(timezone.utc).astimezone()
        dur_rounded = round(max(0.0, float(duration_ms)), 1)
        has_writes = _has_writes(tool, status, result, telemetry=telemetry)

        entry: dict[str, Any] = {
            "id": 0,
            "ts": round(now_ts, 3),
            "time": now.strftime("%H:%M:%S"),
            "session_id": self.session_id,
            "build_id": self.build_id,
            "tool": tool,
            "category": resolved_category,
            "status": status,
            "has_writes": has_writes,
            "duration_ms": dur_rounded,
            "summary": resolved_summary,
            "args": clean_args,
        }

        raw_stats = result.get("stats") if isinstance(result, dict) else None
        if isinstance(host_stats, dict) and (raw_stats is None or host_stats.get("file_attempts")):
            raw_stats = host_stats
        compact_stats = _compact_stats(raw_stats)
        if compact_stats:
            entry["stats"] = compact_stats

        tel_fields = _compact_telemetry_fields(telemetry)
        for tk, tv in tel_fields.items():
            entry[tk] = tv
        entry.update(_log_client_fields(trace))
        # Only the runner's counters are trusted, never a script's result or stdout.
        tests = telemetry.get("_test_summary") if isinstance(telemetry, dict) else None
        if isinstance(tests, dict) and tests.get("state") in ("passed", "failed", "empty", "incomplete", "timeout"):
            entry["test_summary"] = dict(tests)
        compact_targets = _compact_targets(telemetry)
        if compact_targets:
            entry["targets"] = compact_targets

        error_code: str | None = None
        error_detail: dict[str, Any] = {}
        if error:
            entry["error"] = _truncate(str(error), MAX_RESULT_CHARS)
            if error_type:
                entry["error_type"] = str(error_type)[:80]
            error_code, error_detail = classify_error(error_type, error)
            entry["error_code"] = error_code
            if error_detail:
                entry["error_detail"] = error_detail
        elif result is not None:
            entry["result_preview"] = _format_result_preview(result)

        frames = (trace_facts.get("frames") if tool == "run_code" and type(trace) is _trace.RequestTrace
                  and type(trace_facts) is dict else None)
        indexed = (type(frames) is tuple and len(frames) <= _WIRE_FRAMES
                   and all(type(frame) is _WireFrame for frame in frames))
        if indexed:
            img_payloads = _indexed_images(frames, image_blocks)
        else:
            # Preserve requested camera frames even when Code Mode only printed metadata.
            requested = []
            for block in (telemetry or {}).get("_unity_images", [])[:6]:
                if frame := extract_result_image(block):
                    if isinstance(block, dict) and isinstance(block.get("camera"), str):
                        frame["camera"] = block["camera"][:80]
                        frame["capture_source"] = "game_view"
                    requested.append(frame)
            img_payloads = extract_result_images(image_blocks if image_blocks is not None else result)
            if image_blocks is not None:
                # Only auto-review pairs have phases. Never drop explicit screenshots.
                visible = []
                for img in img_payloads:
                    if (img.get("phase") == "after" and img.get("changed_percent") == 0
                            and visible and visible[-1].get("phase") == "before"
                            and visible[-1].get("capture_source") == img.get("capture_source")):
                        visible.pop()
                    else:
                        visible.append(img)
                img_payloads = visible
            img_payloads = (requested + img_payloads)[:6]
        if img_payloads and not entry.get("projects"):
            img_projects: list[str] = []
            for p_img in img_payloads:
                p_name = p_img.get("project")
                if isinstance(p_name, str) and p_name.strip() and p_name.strip() not in img_projects:
                    img_projects.append(p_name.strip())
            if img_projects:
                entry["projects"] = img_projects

        tel_entry: dict[str, Any] = {
            "id": 0,
            "ts": entry["ts"],
            "time": entry["time"],
            "session_id": self.session_id,
            "build_id": self.build_id,
            "pid": self.server_pid,
            "tool": tool,
            "category": resolved_category,
            "status": status,
            "has_writes": has_writes,
            "duration_ms": dur_rounded,
        }
        if compact_stats:
            tel_entry["stats"] = compact_stats
        for tk, tv in tel_fields.items():
            if tk == "diff_chunks":
                continue
            if tk == "diff_stats" and isinstance(tv, dict):
                tel_entry[tk] = {"added": tv["added"], "removed": tv["removed"]}
            else:
                tel_entry[tk] = tv
        if error:
            tel_entry["error"] = _truncate(str(error), 240)
            if error_type:
                tel_entry["error_type"] = str(error_type)[:80]
            if error_code:
                tel_entry["error_code"] = error_code
            if error_detail:
                tel_entry["error_detail"] = error_detail

        # Bind both existing records to the same event. Do not read the ambient
        # context here or infer any link from session_id, retry_of or timing.
        fields = _trusted_trace_fields(trace, trace_facts)
        if fields:
            if indexed:
                fields["frames"] = [{"frame_id": f.frame_id, "image_index": f.image_index} for f in frames]
            code = fields.pop("error_code", None)
            if code in _trace._CODES and (not error_code or error_code in _GENERIC_ERROR_CODES
                                          or error_code == "timeout"):
                fields["error_code"] = code
            entry.update(fields)
            tel_entry.update(fields)

        try:
            with self._lock, _activity_file_lock(self.path):
                self._line_count = self._sync_log_state(self.path, self._line_count)
                if self.telemetry_path != self.path:
                    self._telemetry_line_count = self._sync_log_state(self.telemetry_path, self._telemetry_line_count)
                self._next_id += 1
                entry_id = self._next_id
                entry["id"] = entry_id
                tel_entry["id"] = entry_id
                if img_payloads:
                    saved_images: list[dict[str, Any]] = []
                    for img_idx, payload_item in enumerate(img_payloads):
                        img_meta = _save_media_image(
                            self.media_dir,
                            entry_id,
                            payload_item,
                            index=payload_item.get("image_index", img_idx if len(img_payloads) > 1 else None),
                        )
                        if img_meta is not None:
                            saved_images.append(img_meta)
                    if saved_images:
                        entry["image"] = saved_images[0]
                        if len(saved_images) > 1:
                            entry["images"] = saved_images
                raw_rollback = (
                    telemetry.get("rollback_items")
                    if (isinstance(telemetry, dict) and status != "dry_run")
                    else None
                )
                if raw_rollback:
                    saved_rb = _save_rollback_snapshots(self.snapshots_dir, entry_id, raw_rollback)
                    if saved_rb:
                        entry["rollback"] = saved_rb
                self._retries.observe(entry)
                if "retry_of" in entry:
                    tel_entry["retry_of"] = entry["retry_of"]
                try:
                    self._line_count = self._append_file_locked(
                        self.path, entry, self._line_count, self.max_entries, self.trim_threshold
                    )
                    self._log_versions[self.path] = _log_file_version(self.path)
                except OSError:
                    pass
                if self.telemetry_path != self.path:
                    try:
                        self._telemetry_line_count = self._append_file_locked(
                            self.telemetry_path,
                            tel_entry,
                            self._telemetry_line_count,
                            self.telemetry_max_entries,
                            self.telemetry_trim_threshold,
                        )
                        self._log_versions[self.telemetry_path] = _log_file_version(self.telemetry_path)
                    except OSError:
                        pass
        except OSError:
            pass
        return entry

    def record_event(
        self,
        *,
        event: str,
        summary: str,
        category: str = "system",
        status: str = "ok",
        details: Any = None,
    ) -> dict[str, Any]:
        return self.record(
            tool=event,
            args={},
            status=status,
            duration_ms=0.0,
            result=details,
            category=category,
            summary=summary,
        )
