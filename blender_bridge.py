"""Async TCP JSON client bridge for connecting to the MCP for Blender add-on."""

from __future__ import annotations

import asyncio
import base64
import inspect
import math
import json
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from difflib import get_close_matches
from pathlib import Path
import tempfile
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from _blender_read_observation import ReadObservation, SnapshotRead, native_snapshot_json


DEFAULT_BLENDER_HOST = "127.0.0.1"
DEFAULT_BLENDER_PORT = 9876
DEFAULT_BLENDER_MCP_ADDR = f"{DEFAULT_BLENDER_HOST}:{DEFAULT_BLENDER_PORT}"
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_CALL_TIMEOUT = 60.0
MAX_CALL_TIMEOUT = 300.0
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_TEXT_CHARS = 120_000
MAX_SCREENSHOT_BINARY_CHARS = 6_000_000
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

BLENDER_SNAPSHOT_FILTER_COMMAND = "get_world_state_snapshot_filtered"
BLENDER_SELECTED_MESH_FEATURE = "export_scene_selected_mesh_v1"
BLENDER_SELECTED_MESH_FILE_LIMIT = 8 * 1024 * 1024
BLENDER_PROP_TARGET_COMMAND = "project_files_prop_target_v1"
BLENDER_PROP_CREATE_COMMAND = "project_files_create_prop_v1"

BLENDER_READONLY_COMMANDS = frozenset({
    "ping",
    "get_addon_info",
    "get_scene_info",
    "list_scene_items",
    "get_world_state_snapshot",
    BLENDER_SNAPSHOT_FILTER_COMMAND,
    BLENDER_PROP_TARGET_COMMAND,
    "get_object_info",
    "pick_viewport_object",
    "describe_node_type",
    "bpy_api_lookup",
    "get_telemetry_consent",
    "get_polyhaven_status",
    "get_polyhaven_categories",
    "search_polyhaven_assets",
    "get_polyhaven_asset_preview",
    "get_hyper3d_status",
    "poll_rodin_job_status",
    "get_sketchfab_status",
    "search_sketchfab_models",
    "get_sketchfab_model_preview",
    "get_polypizza_status",
    "search_polypizza_models",
    "get_hunyuan3d_status",
    "poll_hunyuan_job_status",
    "get_tripo_status",
    "get_meshy_status",
    "poll_meshy_job_status",
})


CAPABILITY_TTL_SECONDS = 30.0
_MAX_COMMANDS = 128


def _names(value: Any, label: str, limit: int) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)):
        raise TypeError(f"{label} must be a list/tuple of strings or None.")
    if len(value) > limit or any(
        not isinstance(s, str) or not 1 <= len(s) <= 200 or not s.strip() for s in value
    ):
        raise ValueError(f"{label} must contain at most {limit} non-empty strings up to 200 chars.")
    return tuple(dict.fromkeys(value))


def validate_probe_commands(commands: list[str] | tuple[str, ...] | None) -> tuple[str, ...] | None:
    return _names(commands, "commands", _MAX_COMMANDS)


def _advertised_commands(info: dict[str, Any]) -> tuple[str, ...]:
    names = {}
    for key in ("capabilities", "commands", "available_commands", "supported_commands"):
        commands = info.get(key)
        if isinstance(commands, list):
            for name in commands[:_MAX_COMMANDS]:
                if isinstance(name, str) and 1 <= len(name) <= 200 and name.strip():
                    names[name] = None
                if len(names) == _MAX_COMMANDS:
                    return tuple(names)
    return tuple(names)


def _incomplete_result(data: dict[str, Any]) -> bool:
    """A transport success is not proof of a completed nested operation."""
    status = data.get("status")
    if status is not None and (
        not isinstance(status, str) or len(status) > 32 or status.strip().lower() not in
        ("success", "succeeded", "ok", "complete", "completed", "done", "executed", "exported")
    ):
        return True
    return bool(data.get("partial") or data.get("truncated") or data.get("truncated_reason")
                or data.get("complete") is False)


def _command_evidence(cmd: str, response: dict[str, Any]) -> str | None:
    """Never treat a timeout, bad argument, missing object or ambiguous receipt as capability evidence."""
    result = response.get("result")
    if response.get("status") == "error":
        code = _write_header(response)
        if (code is None or result is not None or _observation_veto(cmd, response)
                or any(response.get(k) is True for k in _WRITE_FLAGS)
                or any(k in response for k in ("bytes", "executed", "exported"))
                or response.get("error") or response.get("errors")):
            return None
        if code in _REFUSALS or ("code" not in response and response.get("message") in (
            f"Unknown command type: {cmd}", f"Unknown command: {cmd}", f"Unsupported command: {cmd}"
        )):
            return "unavailable"
        return None
    if response.get("status") != "success" or result is None or result is False:
        return None
    data = result if isinstance(result, dict) else {}
    if _nonfinal_reply(response) or _nonfinal_reply(data) or data.get("pong") is False:
        return None
    if cmd == "export_scene" and not (data.get("exported") is True
                                     or (type(data.get("bytes")) is int and data["bytes"] > 0)):
        return None
    if cmd == "execute_code" and data.get("executed") is not True:
        return None
    return "observed_ok"


_WRITE_FLAGS = ("ok", "success", "operation_ok", "callSucceeded", "executed", "exported")
_REFUSALS = ("unknown_command", "unsupported_command")


def _write_header(data: Any) -> str | None:
    """Return a normalized, recognized code only for a complete single response branch."""
    if (not isinstance(data, dict)
            or any(type(data.get(k, True)) is not bool for k in (*_WRITE_FLAGS, "isError", "is_error"))
            or any(data.get(k, False) is not False for k in (
                "partial", "truncated", "structured_truncated", "has_more", "pending", "timed_out", "timeout"))
            or data.get("truncated_reason") not in (None, "") or data.get("complete", True) is not True
            or any(k in data for k in ("data", "content", "structured_content", "structuredContent"))):
        return None
    code = data.get("code", "ok")
    if not isinstance(code, str) or len(code) > 64:
        return None
    code = code.strip().lower()
    return code if code in ("ok", "success", *_REFUSALS) else None


def _write_error(data: dict[str, Any]) -> bool:
    return bool(data.get("error") or data.get("errors") or data.get("isError") or data.get("is_error")
                or any(data.get(k) is False for k in _WRITE_FLAGS))


def _native_export_matches(data: dict[str, Any], params: dict[str, Any] | None) -> bool:
    """MCP for Blender 1.8 (protocol 14) echoes the path and lists objects, including children."""
    names, path = data.get("exported"), data.get("path")
    if params is not None and "expected_active_mesh" in params:
        expected = params["expected_active_mesh"]
        sha = data.get("sha256")
        size = data.get("bytes")
        return (data.keys() == {"path", "bytes", "selection_only", "exported", "selected_mesh_version", "sha256"}
                and params.get("format") == "fbx" and params.get("selection_only") is True
                and params.get("object_names") is None and type(expected) is str
                and 1 <= len(expected) <= 200 and expected.isprintable() and bool(expected.strip())
                and type(path) is str and 1 <= len(path) <= 1024 and "\x00" not in path
                and path == params.get("filepath") and names == [expected] and data["selection_only"] is True
                and type(data["selected_mesh_version"]) is int and data["selected_mesh_version"] == 1
                and type(size) is int and 0 < size <= BLENDER_SELECTED_MESH_FILE_LIMIT
                and type(sha) is str and len(sha) == 64 and all(ch in "0123456789abcdef" for ch in sha))
    # Only this exact nested shape is an alternative to legacy boolean flags.
    # A bounded proof may be refused; never truncate it or infer success from a prefix.
    if (len(data) != 4 or type(path) is not str or not 1 <= len(path) <= 1024
            or not path.strip() or "\x00" in path or type(data.get("selection_only")) is not bool
            or type(data.get("bytes")) is not int or data["bytes"] <= 0
            or not isinstance(names, list) or not 1 <= len(names) <= 4096
            or any(type(n) is not str or not 1 <= len(n) <= 256 or not n.strip() or "\x00" in n for n in names)):
        return False
    objects = set(names)
    if len(objects) != len(names):
        return False
    if params is None:
        return True  # Shape check only; actual dispatch also supplies the request.
    requested = params.get("object_names")
    if requested is None:
        requested = ()
    selected = params.get("selection_only", False)
    return (type(selected) is bool and isinstance(requested, (list, tuple)) and len(requested) <= 4096
            and data["selection_only"] is (bool(requested) or selected)
            and all(type(n) is str and n in objects for n in requested))


def valid_blender_prop_target(data: Any) -> bool:
    return (type(data) is dict and data.keys() == {"status", "changed", "scene", "target", "select_created_available"}
            and data["status"] == "observed" and data["changed"] is False
            and type(data["scene"]) is str and 1 <= len(data["scene"]) <= 200 and data["scene"].isprintable()
            and type(data["target"]) is str and len(data["target"]) == 64
            and all(c in "0123456789abcdef" for c in data["target"])
            and type(data["select_created_available"]) is bool)


def _prop_wire_verdict(data: Any, params: dict[str, Any] | None) -> str:
    if type(data) is not dict or not isinstance(params, dict):
        return "unknown"
    if data.keys() == {"status", "changed", "code"} and data["changed"] is False:
        code = data["code"]
        blocked = ("BLENDER_PROP_BAD_PAYLOAD", "BLENDER_PROP_CONFIRMATION_REQUIRED",
                   "BLENDER_PROP_CONFIRMATION_MISMATCH", "BLENDER_PROP_MAIN_THREAD_REQUIRED",
                   "BLENDER_PROP_OBJECT_MODE_REQUIRED", "BLENDER_PROP_TARGET_UNAVAILABLE",
                   "BLENDER_PROP_TARGET_CHANGED", "BLENDER_PROP_SELECTION_NOT_EMPTY",
                   "BLENDER_PROP_SCENE_TOO_LARGE", "BLENDER_PROP_NAME_OCCUPIED",
                   "BLENDER_PROP_PREFLIGHT_UNAVAILABLE")
        if (data["status"] == "blocked" and code in blocked
                or data["status"] == "failed" and code == "BLENDER_PROP_ROLLED_BACK"):
            return "failed"
    keys = {"version", "status", "changed", "geometry_verified", "object_count", "content_id", "name",
            "collection", "origin", "vertices", "faces", "triangles", "bounds", "materials",
            "face_material_counts", "selected_created"}
    payload = params.get("payload")
    if (data.keys() != keys or type(payload) is not dict or type(data["version"]) is not int
            or data["version"] != 1 or data["status"] != "applied" or data["changed"] is not True
            or data["geometry_verified"] is not True or type(data["object_count"]) is not int
            or data["object_count"] != 1 or type(data["selected_created"]) is not bool
            or data["selected_created"] is not payload.get("select_created")
            or type(data["content_id"]) is not str or len(data["content_id"]) != 64
            or not data["content_id"] == params.get("if_match") == payload.get("content_id")
            or any(data[n] != payload.get(n) for n in ("name", "collection"))
            or any(type(payload.get(n)) is not list or type(data[n]) is not int or data[n] != len(payload[n])
                   for n in ("vertices", "faces"))):
        return "unknown"
    return "applied"  # The typed owner additionally checks measured geometry and palette values.


def blender_write_verdict(cmd: str, response: dict[str, Any], *, params: dict[str, Any] | None = None) -> str:
    """Classify this reply only, before the bridge discards the transport header."""
    outer = _write_header(response)
    if outer is None or any(k in response for k in ("bytes", "executed", "exported")):
        return "unknown"
    data = response.get("result")
    if response.get("status") == "error":
        if outer in _REFUSALS and data is None and not any(response.get(k) is True for k in _WRITE_FLAGS):
            return "failed"
        return "unknown"  # No inference from a transport exception or add-on message.
    if response.get("status") != "success" or outer in _REFUSALS or _write_error(response):
        return "unknown"
    if cmd == BLENDER_PROP_CREATE_COMMAND:
        return _prop_wire_verdict(data, params) if response.keys() == {"status", "result"} else "unknown"
    if cmd == "export_scene" and isinstance(data, dict):
        if params is not None and any(k in data and data[k] != params.get("filepath") for k in ("path", "filepath")):
            return "unknown"
        if isinstance(data.get("exported"), list) or ("selection_only" in data and "exported" not in data):
            # No optional metadata in the native envelope. A conflict, partial
            # list or missing field must not fall through to bytes-only proof.
            return "applied" if len(response) == 2 and _native_export_matches(data, params) else "unknown"
    code = _write_header(data)
    if code is None or ("result" in data and (cmd != "execute_code" or isinstance(data["result"], (dict, list)))):
        return "unknown"
    size = data.get("bytes", 0) if cmd == "export_scene" else 0
    status = data.get("status", "")
    if type(size) is not int or size < 0 or not isinstance(status, str) or len(status) > 32:
        return "unknown"
    denied = status.strip().lower() in ("error", "failed", "failure", "refused", "rejected", "denied")
    if denied or code in _REFUSALS or any(data.get(k) is False for k in _WRITE_FLAGS):
        if (size or any(data.get(k) is True for k in _WRITE_FLAGS) or ("status" in data and not denied)
                or ("code" in data and code not in _REFUSALS)):
            return "unknown"
        return "failed"
    if (_write_error(data) or cmd not in ("execute_code", "export_scene")
            or (cmd == "export_scene" and "bytes" in data and not size)):
        return "unknown"
    return "applied" if _command_evidence(cmd, response) == "observed_ok" else "unknown"


def _nonfinal_reply(node: Any) -> bool:
    """Veto only: neither an absent flag nor a successful header proves the operation."""
    return (_write_header(node) not in ("ok", "success") or _write_error(node)
            or _incomplete_result(node) or ("status" in node and node["status"] is None))


def _observation_veto(cmd: str, node: dict[str, Any]) -> bool:
    if cmd == "get_addon_info":
        for key in ("capabilities", "commands", "available_commands", "supported_commands"):
            count = node.get(key + "_count")
            if node.get(key + "_truncated", False) is not False or (key + "_count" in node and (
                    type(count) is not int or not isinstance(node.get(key), list) or count != len(node[key]))):
                return True
    return (any(node.get(k, cmd) != cmd for k in ("command", "command_type", "cmd_type"))
            or any(node.get(k, False) is not False for k in ("objects_truncated", "cancelled", "hasMore"))
            or node.get("dispatched", True) is not True or node.get("body_dispatched", True) is not True)


@dataclass(frozen=True)
class BlenderCapabilities:
    """Small, immutable evidence snapshot. Never stores command arguments, errors or object data."""

    generation: int = 0
    protocol_version: int | str | None = None
    _addon_version: tuple[int, ...] | str | None = None
    _advertised: tuple[str, ...] = ()
    _metadata_at: float | None = None
    _observations: tuple[tuple[str, str, float], ...] = ()
    _reachable: bool = False

    @property
    def metadata_fresh(self) -> bool:
        return self._metadata_at is not None and time.monotonic() - self._metadata_at < CAPABILITY_TTL_SECONDS

    def advertises(self, command: str) -> bool:
        return (self.metadata_fresh and command in self._advertised
                and self.report([command])["commands"][command]["status"] != "unavailable")

    def observe(self, cmd: str, response: dict[str, Any], *,
                params: dict[str, Any] | None = None) -> BlenderCapabilities:
        now = time.monotonic()
        state = self
        data = response.get("result")
        if _observation_veto(cmd, response) or (isinstance(data, dict) and _observation_veto(cmd, data)):
            evidence = None
        elif cmd in ("export_scene", "execute_code") and response.get("status") == "success":
            verdict = blender_write_verdict(cmd, response, params=params)
            evidence = "observed_ok" if verdict == "applied" else None
        else:
            evidence = _command_evidence(cmd, response)
        if cmd == "get_addon_info" and (evidence != "observed_ok" or not isinstance(data, dict) or not data):
            if evidence != "unavailable":
                # An uncertain refresh is not a generation change or a renewed TTL.
                return self if self._reachable else replace(self, _reachable=True)
            state = BlenderCapabilities(self.generation)
        elif cmd == "get_addon_info":
            protocol = data.get("protocol_version")
            if type(protocol) is not int and not (isinstance(protocol, str) and len(protocol) <= 64):
                protocol = None
            addon = data.get("addon_version")
            if isinstance(addon, list) and len(addon) <= 8 and all(type(n) is int for n in addon):
                addon = tuple(addon)
            elif not isinstance(addon, str) or len(addon) > 64:
                addon = None
            if self._metadata_at is not None and (protocol, addon) != (self.protocol_version, self._addon_version):
                state = BlenderCapabilities(self.generation)
            state = replace(state, protocol_version=protocol, _addon_version=addon,
                            _advertised=_advertised_commands(data), _metadata_at=now)

        observations = state._observations
        if evidence and len(cmd) <= 200:
            others = tuple(row for row in observations if row[0] != cmd and now - row[2] < CAPABILITY_TTL_SECONDS)
            observations = ((cmd, evidence, now),) + others[:_MAX_COMMANDS - 1]
        return replace(state, _observations=observations, _reachable=True)

    def report(self, commands: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
        requested = validate_probe_commands(commands)
        now = time.monotonic()
        fresh = self.metadata_fresh
        advertised = self._advertised if fresh else ()
        if requested is None:
            requested = tuple(dict.fromkeys(("ping", "export_scene", *advertised)))[:_MAX_COMMANDS]
        observed = {name: (status, at) for name, status, at in self._observations
                    if now - at < CAPABILITY_TTL_SECONDS}
        result = {}
        for name in requested:
            if name in observed:
                status, at = observed[name]
                reason = "command_succeeded" if status == "observed_ok" else "unsupported_command"
            elif name in advertised:
                status, reason, at = "advertised", "manifest", self._metadata_at
            else:
                status, at = "unknown", None
                reason = "not_advertised" if fresh else "metadata_unverified"
                if not self._reachable:
                    reason = "unreachable"
            result[name] = {"status": status, "reason_code": reason,
                            "age_ms": None if at is None else max(0, int((now - at) * 1000))}
        return {"configured": True, "reachable": self._reachable, "protocol_version": self.protocol_version,
                "generation": self.generation, "commands": result}


class WorldSnapshotProjection:
    """Validate projected native replies or reduce a legacy snapshot locally."""

    def __init__(self, *, names: list[str] | tuple[str, ...] | None = None,
                 fields: list[str] | tuple[str, ...] | None = None, max_items: int | None = None) -> None:
        self.names = _names(names, "names", 500)
        self.fields = _names(fields, "fields", 64)
        if max_items is not None and (type(max_items) is not int or not 1 <= max_items <= 500):
            raise ValueError("max_items must be an integer between 1 and 500 or None.")
        self.max_items = max_items
        self.enabled = any(value is not None for value in (names, fields, max_items))

    def incomplete(self, reason: str) -> dict[str, Any]:
        return {"objects": [], "matched": 0, "missing": [], "unknown_names": list(self.names or ()),
                "truncated": True, "truncated_reason": reason}

    def native_arguments(self) -> dict[str, Any]:
        return {"names": None if self.names is None else list(self.names),
                "fields": None if self.fields is None else list(self.fields), "max_items": self.max_items}

    def from_native(self, value: Any) -> dict[str, Any] | None:
        """Versioned projection with echoed selectors and bounded coverage."""
        if (type(value) is not dict
                or value.keys() != {"projection_version", "query", "objects", "matched",
                                    "seen_names", "source_truncated"}
                or type(value["projection_version"]) is not int or value["projection_version"] != 1
                or type(value["query"]) is not dict or value["query"] != self.native_arguments()
                or (self.max_items is not None and type(value["query"]["max_items"]) is not int)):
            return None
        rows, matched, seen, partial = (value[k] for k in ("objects", "matched", "seen_names", "source_truncated"))
        if (type(rows) is not list or type(matched) is not int or not 0 <= matched <= 4000
                or len(rows) != (matched if self.max_items is None else min(matched, self.max_items))
                or type(seen) is not list or len(seen) > matched or type(partial) is not bool
                or any(type(name) is not str for name in seen)):
            return None
        seen_set = set(seen)
        if seen != [name for name in self.names or () if name in seen_set]:
            return None
        allowed = None if self.fields is None else set(self.fields) | {"name"}
        if any(type(row) is not dict or type(row.get("name")) is not str or not row["name"]
               or (allowed is not None and not row.keys() <= allowed)
               or (self.names is not None and row["name"] not in seen_set) for row in rows):
            return None
        if self.names is not None and ((matched > 0) != bool(seen) or
                (len(rows) == matched and {row["name"] for row in rows} != seen_set)):
            return None
        return self._format(rows, matched, seen_set, partial)

    def project(self, data: dict[str, Any], *, upstream_incomplete: bool = False) -> dict[str, Any]:
        if not self.enabled:
            return data
        rows = data.get("objects")
        # Preserve partial hits, but do not project a failed envelope into a
        # complete snapshot. Only read top-level flags, never object properties.
        failed = bool(data.get("error") or data.get("errors")
                      or any(data.get(k, True) is not True for k in ("success", "ok", "operation_ok", "callSucceeded"))
                      or any(data.get(k, False) is not False for k in ("isError", "is_error"))
                      or data.get("status") in ("error", "failed", "failure"))
        if failed and (not isinstance(rows, list) or not rows):
            return self.incomplete("upstream_error")
        if not isinstance(rows, list):
            # Some older add-ons return an object count, not a list.
            return self.incomplete("unsupported_shape")
        partial = bool(upstream_incomplete or _nonfinal_reply(data)
                       or _observation_veto("get_world_state_snapshot", data)
                       or any(type(data.get(k)) is int and data[k] > len(rows)
                              for k in ("object_count", "total_objects", "total")))
        selected = None if self.names is None else set(self.names)
        seen: set[str] = set()
        objects = []
        matched = 0
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"]:
                partial = True
                continue
            name = row["name"]
            if selected is not None:
                if name not in selected:
                    continue
                seen.add(name)
            matched += 1
            if self.max_items is not None and len(objects) >= self.max_items:
                continue
            if self.fields is None:
                objects.append(row)
            else:
                objects.append({"name": name, **{key: row[key] for key in self.fields if key in row}})
        return self._format(objects, matched, seen, partial)

    def _format(self, objects, matched, seen, partial):
        # Local limiting cannot hide names from this scan; upstream clipping can.
        absent = [name for name in self.names or () if name not in seen]
        limited = matched > len(objects)
        reason = "upstream" if partial else None
        if limited:
            reason = "upstream_and_max_items" if partial else "max_items"
        return {"objects": objects, "matched": matched, "missing": [] if partial else absent,
                "unknown_names": absent if partial else [], "truncated": limited or partial,
                "truncated_reason": reason}


_RNA_FIELDS = (
    "identifier", "type", "subtype", "description", "parameters", "returns", "return_type", "signature",
    "default", "default_array", "array_length", "unit", "enum_items", "min", "max", "soft_min", "soft_max",
    "hard_min", "hard_max", "required", "readonly", "is_required", "is_readonly", "is_output", "is_array",
)
_RNA_MAX_CHARS = 4096
_INVALID_RNA = object()


def _rna_rejected(data: dict[str, Any]) -> bool:
    status = data.get("status")
    return bool(data.get("error") or data.get("errors") or data.get("ok") is False
                or data.get("success") is False or (isinstance(status, str)
                and status.strip().lower() in ("error", "failed", "failure", "rejected", "denied")))


def _rna_scalar(key: str, value: Any) -> Any:
    if key in ("name", "identifier", "description", "type", "subtype", "unit", "return_type", "signature"):
        return value if isinstance(value, str) else _INVALID_RNA
    if key.startswith("is_") or key in ("required", "readonly"):
        return value if type(value) is bool else _INVALID_RNA
    if key in ("default", "default_array"):
        if value is None or isinstance(value, (str, bool)):
            return value
        if isinstance(value, list) and len(value) <= 128 and all(type(v) in (bool, int, float, str) for v in value):
            return value
    return value if type(value) in (int, float) else _INVALID_RNA


def _rna_field(key: str, value: Any) -> Any:
    """Do not echo arbitrary nested payloads inside a requested field."""
    if key not in ("parameters", "returns", "enum_items"):
        return _rna_scalar(key, value)
    if not isinstance(value, list) or len(value) > 128:
        return _INVALID_RNA
    entries = []
    for row in value:
        if isinstance(row, str):
            entries.append(row)
            continue
        if not isinstance(row, dict) or _rna_rejected(row) or _incomplete_result(row):
            return _INVALID_RNA
        clean = {}
        for field in ("name", "value", *_RNA_FIELDS):
            if field not in row or field in ("parameters", "returns", "enum_items"):
                continue
            item = _rna_scalar(field, row[field])
            if item is _INVALID_RNA:
                return _INVALID_RNA
            clean[field] = item
        if not (clean.get("identifier") or clean.get("name")):
            return _INVALID_RNA
        entries.append(clean)
    return entries


def _fits_rna_budget(report: dict[str, Any]) -> bool:
    # Stop as soon as a nested parameter list exceeds the local response budget.
    remaining = _RNA_MAX_CHARS
    try:
        for part in json.JSONEncoder(allow_nan=False).iterencode(report):
            remaining -= len(part)
            if remaining < 0:
                return False
    except (ValueError, TypeError, RecursionError):
        return False
    return True


class BpyLookupProjection:
    """RNA selectors operate on a single legacy reply. They never become add-on arguments."""

    def __init__(self, query: str, *, member: str | None = None,
                 fields: list[str] | tuple[str, ...] | None = None, limit: int | None = None) -> None:
        self.enabled = any(option is not None for option in (member, fields, limit))
        if self.enabled and (not isinstance(query, str) or not 1 <= len(query) <= 200 or not query.strip()):
            raise ValueError("query must be a non-empty string up to 200 chars.")
        if member is not None and (not isinstance(member, str) or not 1 <= len(member) <= 200 or not member.strip()):
            raise ValueError("member must be a non-empty string up to 200 chars or None.")
        if limit is not None and (type(limit) is not int or not 1 <= limit <= 32):
            raise ValueError("limit must be an integer between 1 and 32 or None.")
        self.fields = _names(fields, "fields", 32)
        for key in self.fields or ():
            if key not in ("name", "kind", *_RNA_FIELDS):
                raise ValueError(f"invalid_field: {key!r} is not a supported RNA field.")
        self.query = query
        self.member = member.strip() if member is not None else None
        self.limit = 8 if limit is None else limit

    def _sections(self, data: dict[str, Any]):
        if "matches" in data and not any(k in data for k in ("properties", "functions", "parameters")):
            return "search", (("matches", "match"),)
        if data.get("kind") == "operator" or self.query.startswith("bpy.ops.") or (
            "parameters" in data and "properties" not in data and "functions" not in data
        ):
            return "operator", (("parameters", "parameter"),)
        if "properties" in data or "functions" in data:
            return "type", (("properties", "property"), ("functions", "function"))
        return "unknown", ()

    def project(self, data: dict[str, Any], *, upstream_incomplete: bool = False) -> dict[str, Any]:
        if not self.enabled:
            return data
        kind, sections = self._sections(data)
        if _rna_rejected(data):
            return {"kind": kind, "query": self.query, "matched": 0, "items": [], "truncated": True,
                    "missing_fields": [], "reason_code": "upstream_error"}
        partial = upstream_incomplete or _nonfinal_reply(data) or _observation_veto("bpy_api_lookup", data)
        selected = []
        choices = []
        matched = 0
        recognized = False
        scanned = 0
        for section, item_kind in sections:
            count = data.get(section + "_count")
            if data.get(section + "_truncated"):
                partial = True
            if section not in data:
                if type(count) is int and count > 0:
                    partial = True
                continue
            rows = data[section]
            if not isinstance(rows, (list, dict)):
                partial = True
                continue
            recognized = True
            if type(count) is int and count > len(rows):
                partial = True
            entries = rows.items() if isinstance(rows, dict) else ((None, row) for row in rows)
            for key, value in entries:
                if scanned >= 4096:
                    partial = True
                    break
                scanned += 1
                row = value if isinstance(value, dict) else {}
                # A page wrapper such as {"items": [...], "count": N} is not a member map.
                if _rna_rejected(row) or (key is not None and not any(k in row for k in ("name", *_RNA_FIELDS))):
                    partial = True
                    continue
                if _incomplete_result(row):
                    partial = True
                name = row.get("identifier") or key or row.get("name") or value
                if not isinstance(name, str) or not 1 <= len(name) <= 200 or not name.strip():
                    partial = True
                    continue
                if self.member is not None and name != self.member:
                    if len(choices) < 256:
                        choices.append(name)
                    continue
                matched += 1
                if len(selected) < self.limit:
                    clean = {}
                    for field in _RNA_FIELDS if self.fields is None else self.fields:
                        if field not in row or field in ("name", "kind"):
                            continue
                        projected = _rna_field(field, row[field])
                        if projected is _INVALID_RNA:
                            partial = True
                        else:
                            clean[field] = projected
                    selected.append((item_kind, name, clean))

        if type(data.get("total")) is int and data["total"] > scanned:
            partial = True
        report = {"kind": kind, "query": self.query, "matched": matched, "items": [],
                  "truncated": partial or not recognized or matched > len(selected), "missing_fields": []}
        if not recognized:
            report["reason_code"] = "unsupported_shape"
            return report
        if partial:
            report["reason_code"] = "upstream_incomplete"
        elif self.member is not None and not matched:
            report.update(reason_code="unknown_member", suggestions=[])
            for name in get_close_matches(self.member, dict.fromkeys(choices), n=3):
                report["suggestions"].append(name)
                if not _fits_rna_budget(report):
                    report["suggestions"].pop()
                    report["truncated"] = True
                    break
            return report

        # Missing metadata is different from fields clipped here to meet the output budget.
        report["missing_fields"] = [key for key in self.fields or () if key not in ("kind", "name")
                                    and any(key not in row for _, _, row in selected)]
        for item_kind, name, row in selected:
            item = {"kind": item_kind, "name": name}
            report["items"].append(item)
            if not _fits_rna_budget(report):
                report["items"].pop()
                report["truncated"] = True
                break
            for key, value in row.items():
                item[key] = value
                if not _fits_rna_budget(report):
                    del item[key]
                    report["truncated"] = True
        return report


class BlenderBridgeError(RuntimeError):
    """Raised when the Blender MCP bridge cannot validate, connect, or execute a command."""


@dataclass(slots=True)
class BlenderWriteReceipt:
    """One opt-in call, never a cache. No editor payload or diagnostic crosses this boundary."""
    command: str
    verdict: str | None = None
    owner: asyncio.Task | None = None

    def observe(self, cmd: str, verdict: str) -> None:
        if self.owner is None:
            return  # The call has finished or dispatch is not yet admitted.
        current = self.owner is asyncio.current_task() and cmd == self.command and self.verdict is None
        self.verdict = verdict if current else "unknown"


@dataclass(slots=True)
class BlenderReadVeto:
    """One projected read only. The wire can veto completeness, never establish it."""
    command: str
    blocked: bool | None = None
    owner: asyncio.Task | None = None

    def observe(self, cmd: str, blocked: bool) -> None:
        if self.owner is None:
            return
        current = self.owner is asyncio.current_task() and cmd == self.command and self.blocked is None
        self.blocked = blocked if current else True


@dataclass(slots=True)
class BlenderSnapshotRead:
    """Private one-shot because the scope/evidence of legacy reads is unchanged."""
    owner: asyncio.Task | None = None
    admitted: bool = False
    observation: ReadObservation | None = None
    _handoff: SnapshotRead = field(default_factory=SnapshotRead)

    def observe(self, cmd: str, response: object, *, dispatched: bool) -> None:
        if self.owner is asyncio.current_task() and self.admitted and self.observation is None:
            self.observation = self._handoff.finish(
                response, dispatched=dispatched, command=cmd, token=self._handoff.token, native_snapshot=True)


@dataclass(slots=True)
class BlenderDispatch:
    """Private per-RPC revocation and receipt, never serialized to the add-on."""
    cancelled: Callable[[], bool]
    dispatched: bool | None = False
    receipt: BlenderWriteReceipt | None = None
    read_veto: BlenderReadVeto | None = None
    snapshot_read: BlenderSnapshotRead | None = None
    verify_admission: Callable[[], None] | None = None


blender_dispatch: ContextVar[BlenderDispatch | None] = ContextVar("blender_dispatch", default=None)


def _check_cancelled():
    guard = blender_dispatch.get()
    if asyncio.current_task().cancelling() or (guard is not None and guard.cancelled()):
        raise asyncio.CancelledError


def accepts_blender_deadline(bridge, method: str) -> bool:
    """Decide once before dispatch. Do not query a dynamic proxy or replay on TypeError."""
    target = inspect.getattr_static(bridge, method, None)
    try:
        param = inspect.signature(target).parameters.get("deadline")
    except (TypeError, ValueError):
        return False
    return param is not None and param.kind in (param.KEYWORD_ONLY, param.POSITIONAL_OR_KEYWORD)


class BlenderDeadlineError(BlenderBridgeError):
    def __init__(self, *, dispatched):
        self.dispatched = dispatched
        self.code = "BLENDER_OUTCOME_UNKNOWN" if dispatched else "BLENDER_NOT_DISPATCHED"
        self.retry = "inspect_first" if dispatched else "after_fix"
        super().__init__("Blender response timed out. Inspect before retrying." if dispatched else
                         "Blender deadline expired before dispatch.")


class _EmptyReadEOF(EOFError):
    """Internal signal that a persistent socket closed cleanly before sending any response bytes."""


def is_blender_command_readonly(command_type: str) -> bool:
    """Return True if the Blender add-on command does not mutate scene or external state."""
    return (command_type or "").strip() in BLENDER_READONLY_COMMANDS


class BlenderClearSceneError(BlenderBridgeError):
    """Local refusal, not an ambiguous result from the editor."""

    dispatched = False

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def is_blender_clear_scene_command(command_type: str) -> bool:
    return command_type.strip().casefold() in {"clear_scene", "blender_clear_scene", "blender.clear_scene"}


def clear_scene_refusal(scope: Any) -> BlenderClearSceneError:
    """A manifest entry or confirm_global is not a negotiated, scoped plan/apply contract."""
    if not isinstance(scope, str) or not scope.strip():
        return BlenderClearSceneError(
            "scope_required", "clear_scene requires an explicit scope. No Blender command was sent."
        )
    return BlenderClearSceneError(
        "unsupported", "Scoped clear_scene is not supported. No Blender command was sent."
    )


def build_clear_scene_script(
    *,
    keep_cameras: bool = False,
    keep_lights: bool = False,
    purge_orphans: bool = False,
    scope: str | None = None,
    collection: str | None = None,
    mode: str = "plan",
    if_match: str | None = None,
    confirm_global: bool = False,
) -> str:
    """Retain the legacy import but never generate a global deletion script."""
    raise clear_scene_refusal(scope)


def parse_blender_address(address: str) -> tuple[str, int]:
    """Parse and validate a loopback Blender MCP TCP address into (host, port).

    Accepts ``127.0.0.1:9876``, ``localhost:9876``, ``[::1]:9876``, bare loopback hosts
    (defaulting to port 9876), or ``tcp://`` / ``http://`` prefixed loopback addresses.
    """
    raw = (address or "").strip()
    if not raw:
        raise BlenderBridgeError(
            f"Укажите адрес сервера Blender MCP (например, {DEFAULT_BLENDER_MCP_ADDR})."
        )
    candidate = raw if "://" in raw else f"tcp://{raw}"
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError as exc:
        raise BlenderBridgeError(f"Некорректный адрес Blender MCP: {raw}") from exc

    scheme = parsed.scheme.casefold()
    hostname = (parsed.hostname or "").casefold()
    if (
        scheme not in ("tcp", "http")
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise BlenderBridgeError(
            f"Адрес Blender MCP должен быть вида {DEFAULT_BLENDER_MCP_ADDR} (без пути и параметров)."
        )
    if hostname not in LOOPBACK_HOSTS:
        raise BlenderBridgeError(
            "Для Blender MCP разрешены только локальные адреса (127.0.0.1, localhost, ::1)."
        )
    resolved_port = DEFAULT_BLENDER_PORT if port is None else port
    if not 1 <= resolved_port <= 65535:
        raise BlenderBridgeError("Порт Blender MCP должен быть от 1 до 65535.")
    return hostname, resolved_port


def validate_blender_address(address: str) -> str:
    """Validate and normalize a Blender MCP loopback TCP address to ``host:port``."""
    host, port = parse_blender_address(address)
    if ":" in host:
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _format_addon_error(command_type: str, message: Any) -> str:
    raw_msg = str(message or "неизвестная ошибка").strip()
    if raw_msg.startswith("{") and raw_msg.endswith("}"):
        try:
            parsed = json.loads(raw_msg)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            exc_type = str(parsed.get("exception_type") or "").strip()
            exc_msg = str(parsed.get("message") or "").strip()
            tb = str(parsed.get("traceback") or "").strip()
            headline = f"{exc_type}: {exc_msg}" if exc_type and exc_msg else (exc_msg or exc_type or raw_msg)
            if tb:
                if len(tb) > 4000:
                    tb = tb[-4000:]
                return f"Blender MCP command '{command_type}' failed: {headline}\n{tb}"
            return f"Blender MCP command '{command_type}' failed: {headline}"
    return f"Blender MCP command '{command_type}' failed: {raw_msg}"


def _format_transport_error(address: str, action: str, exc: BaseException) -> str:
    if isinstance(exc, BlenderBridgeError):
        return str(exc)
    if isinstance(exc, (ConnectionRefusedError,)):
        return (
            f"Не удалось подключиться к Blender MCP ({address}): соединение отклонено. "
            "Проверьте, что Blender открыт и в панели MCP for Blender запущен сервер."
        )
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return f"Таймаут при обращении к Blender MCP ({action}, {address}): превышено время ожидания."
    if isinstance(exc, (ConnectionError, EOFError, OSError)):
        detail = str(exc) or type(exc).__name__
        return (
            f"Ошибка соединения с Blender MCP ({action}, {address}): {detail}. "
            "Проверьте, что Blender открыт и сервер MCP for Blender активен."
        )
    detail = str(exc) or type(exc).__name__
    return f"Ошибка Blender MCP ({action}): {detail}"


def _truncate_large_strings(value: Any, *, limit: int = MAX_TEXT_CHARS, depth: int = 0) -> Any:
    if depth > 24:
        return value
    if isinstance(value, str):
        if len(value) <= limit:
            return value
        return value[:limit] + f"\n... [truncated {len(value) - limit} chars]"
    if isinstance(value, dict):
        return {k: _truncate_large_strings(v, limit=limit, depth=depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate_large_strings(v, limit=limit, depth=depth + 1) for v in value]
    return value


class BlenderBridge:
    """Lazy, auto-reconnecting async TCP JSON client for the MCP for Blender add-on."""

    def __init__(
        self,
        address: str = DEFAULT_BLENDER_MCP_ADDR,
        *,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        default_timeout: float = DEFAULT_CALL_TIMEOUT,
    ) -> None:
        self.address = validate_blender_address(address)
        self.host, self.port = parse_blender_address(self.address)
        self.connect_timeout = float(connect_timeout)
        self.default_timeout = float(default_timeout)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._capabilities = BlenderCapabilities()

    def capabilities_snapshot(self) -> BlenderCapabilities:
        """Local immutable evidence for the sandbox thread. This accessor never connects."""
        return self._capabilities

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._loop = loop
            self._lock = asyncio.Lock()
            self._reader = None
            self._writer = None
            self._capabilities = BlenderCapabilities(self._capabilities.generation)
        return self._lock

    async def _disconnect_locked(self) -> None:
        writer = self._writer
        self._reader = None
        self._writer = None
        self._capabilities = BlenderCapabilities(self._capabilities.generation)
        if writer is not None:
            try:
                writer.close()
                if not asyncio.current_task().cancelling():
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.5)
            except asyncio.CancelledError:
                raise
            except BaseException:
                pass

    async def _ensure_connected_locked(self, connect_timeout: float) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._reader is not None and self._writer is not None and not self._writer.is_closing():
            return self._reader, self._writer
        expires = time.monotonic() + connect_timeout
        await self._disconnect_locked()
        _check_cancelled()
        left = expires - time.monotonic()
        if left <= 0:
            raise TimeoutError
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port),
                timeout=min(self.connect_timeout, left),
            )
        except (asyncio.CancelledError, TimeoutError):
            raise
        except BaseException as exc:
            raise BlenderBridgeError(_format_transport_error(self.address, "connect", exc)) from exc
        self._reader = reader
        self._writer = writer
        self._capabilities = BlenderCapabilities(self._capabilities.generation + 1)
        return reader, writer

    async def _read_response_locked(
        self,
        reader: asyncio.StreamReader,
        *,
        deadline: float,
    ) -> dict[str, Any]:
        guard = blender_dispatch.get()
        audit = guard.snapshot_read if guard is not None else None
        veto = guard.read_veto if guard is not None else None
        # Only opt-in typed workflows reject ambiguous JSON at the wire. Preserve
        # historical decoding for ordinary commands, even if a receipt was requested.
        strict = (audit is not None and audit.owner is asyncio.current_task()) or (
            veto is not None and veto.owner is asyncio.current_task()
            and veto.command in ("execute_code", "get_addon_info", BLENDER_SNAPSHOT_FILTER_COMMAND)) or (
                guard is not None and guard.verify_admission is not None and guard.receipt is not None
                and guard.receipt.owner is asyncio.current_task() and guard.receipt.command == "export_scene")
        decode = native_snapshot_json if strict else json.loads
        buf = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Blender MCP response timed out.")
            chunk = await asyncio.wait_for(reader.read(65536), timeout=remaining)
            if not chunk:
                if not buf:
                    raise _EmptyReadEOF("Connection closed by Blender before sending a response.")
                try:
                    decoded = decode(buf.decode("utf-8"))
                    if isinstance(decoded, dict):
                        return decoded
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
                raise EOFError("Connection closed by Blender with an incomplete JSON response.")
            buf.extend(chunk)
            if len(buf) > MAX_RESPONSE_BYTES:
                raise BlenderBridgeError(
                    f"Ответ Blender MCP превысил лимит {MAX_RESPONSE_BYTES // (1024 * 1024)} МБ."
                )
            # The add-on sends one JSON object without a length prefix. Avoid decoding
            # the entire growing buffer on every fragment of a large response.
            if not chunk.rstrip().endswith(b"}"):
                continue
            try:
                decoded = decode(buf)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(decoded, dict):
                raise BlenderBridgeError("Blender MCP вернул некорректный JSON (ожидался объект).")
            return decoded

    async def send_command(
        self,
        command_type: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        deadline: float | None = None,
    ) -> Any:
        cmd = (command_type or "").strip()
        if is_blender_clear_scene_command(cmd):
            raise clear_scene_refusal(params.get("scope") if isinstance(params, dict) else None)
        if not cmd:
            raise BlenderBridgeError("Укажите тип команды Blender MCP.")
        call_timeout = self.default_timeout if timeout is None else float(timeout)
        if not 0.5 <= call_timeout <= MAX_CALL_TIMEOUT:
            raise BlenderBridgeError(f"Таймаут должен быть от 0.5 до {int(MAX_CALL_TIMEOUT)} секунд.")
        if deadline is not None and (type(deadline) not in (float, int) or not math.isfinite(deadline)):
            raise BlenderBridgeError("Invalid Blender deadline.")
        expires = time.monotonic() + call_timeout
        if deadline is not None:
            expires = min(expires, deadline)
        dispatched = False
        guard = blender_dispatch.get()
        if guard is not None:
            guard.dispatched = False

        def remaining():
            # The RPC can win the lock before the owner's cancellation cleanup
            # gets scheduled, or a connect handler can catch CancelledError.
            _check_cancelled()
            left = expires - time.monotonic()
            if left <= 0:
                raise BlenderDeadlineError(dispatched=dispatched)
            return left

        audit = guard.snapshot_read if guard is not None else None
        if audit is not None and audit.owner is not asyncio.current_task():
            audit = None
        call_params = params if params is not None else {}
        if not isinstance(call_params, dict):
            raise BlenderBridgeError("Параметры команды Blender MCP должны быть JSON-объектом.")
        strict_export = cmd == "export_scene" and "expected_active_mesh" in call_params
        strict_prop = cmd == BLENDER_PROP_CREATE_COMMAND
        if (strict_export or strict_prop) and (guard is None or guard.verify_admission is None or guard.receipt is None):
            error = BlenderBridgeError("Missing admission for fixed Blender command.")
            error.dispatched = False
            raise error
        payload = json.dumps({"type": cmd, "params": call_params}, ensure_ascii=False).encode("utf-8")

        try:
            async with asyncio.timeout(remaining()), self._get_lock():
                last_error: BaseException | None = None
                for attempt in range(2):
                    reused = self._writer is not None and not self._writer.is_closing()
                    reader, writer = await self._ensure_connected_locked(remaining())
                    remaining()  # The queue, connect and any reconnect consume the same budget.
                    if guard is not None and guard.verify_admission is not None:
                        # No await between this last check and writer.write. A delayed
                        # call may have lost access while queued or reconnecting.
                        if (guard.receipt is None or guard.receipt.owner is not asyncio.current_task()
                                or guard.receipt.command != cmd
                                or (cmd != "execute_code" and not (strict_export or strict_prop))):
                            raise BlenderBridgeError("Missing admission for fixed Blender command.")
                        if strict_prop and (self._capabilities.protocol_version != 14
                                            or not self._capabilities.advertises(BLENDER_PROP_CREATE_COMMAND)):
                            error = BlenderBridgeError("The Blender add-on has not negotiated static prop creation.")
                            error.dispatched = False
                            raise error
                        guard.verify_admission()
                        remaining()
                    try:
                        dispatched = True
                        if guard is not None:
                            guard.dispatched = True
                        writer.write(payload)
                        left = remaining()
                        await asyncio.wait_for(writer.drain(), timeout=left)
                        remaining()
                        response = await self._read_response_locked(reader, deadline=expires)
                        if audit is not None:
                            audit.observe(cmd, response, dispatched=dispatched)
                        break
                    except asyncio.CancelledError:
                        await self._disconnect_locked()
                        raise
                    except (_EmptyReadEOF, BrokenPipeError, ConnectionResetError) as exc:
                        await self._disconnect_locked()
                        last_error = exc
                        if audit is None and attempt == 0 and reused and is_blender_command_readonly(cmd):
                            continue
                        if not is_blender_command_readonly(cmd):
                            raise BlenderBridgeError(
                                f"Blender MCP ({cmd}): связь потеряна после отправки. "
                                "Команда могла выполниться. Проверьте сцену перед повтором."
                            ) from exc
                        raise BlenderBridgeError(_format_transport_error(self.address, cmd, exc)) from exc
                    except TimeoutError as exc:
                        await self._disconnect_locked()
                        raise BlenderDeadlineError(dispatched=dispatched) from exc
                    except BaseException as exc:
                        await self._disconnect_locked()
                        if isinstance(exc, BlenderBridgeError):
                            raise
                        raise BlenderBridgeError(_format_transport_error(self.address, cmd, exc)) from exc
                else:
                    assert last_error is not None
                    raise BlenderBridgeError(_format_transport_error(self.address, cmd, last_error)) from last_error

                if guard is not None and guard.receipt is not None:
                    guard.receipt.observe(cmd, blender_write_verdict(cmd, response, params=call_params))
                if guard is not None and guard.read_veto is not None:
                    data = response.get("result")
                    unexpected = (cmd in ("execute_code", "get_addon_info")
                                  and response.keys() != {"status", "result"})
                    if cmd == BLENDER_PROP_TARGET_COMMAND:
                        guard.read_veto.observe(cmd, response.keys() != {"status", "result"}
                                                or response.get("status") != "success"
                                                or not valid_blender_prop_target(data))
                    else:
                        guard.read_veto.observe(cmd, unexpected or _nonfinal_reply(response) or _nonfinal_reply(data)
                                                or _observation_veto(cmd, response) or _observation_veto(cmd, data))
                self._capabilities = self._capabilities.observe(cmd, response, params=call_params)
        except TimeoutError as exc:
            raise BlenderDeadlineError(dispatched=dispatched) from exc

        status = response.get("status")
        if status == "error":
            raise BlenderBridgeError(_format_addon_error(cmd, response.get("message")))
        if status != "success":
            raise BlenderBridgeError(f"Неожиданный статус ответа Blender MCP ({cmd}): {status!r}")
        return _truncate_large_strings(response.get("result"))

    async def ping(self, *, timeout: float = 10.0) -> dict[str, Any]:
        res = await self.send_command("ping", {}, timeout=timeout)
        return res if isinstance(res, dict) else {"pong": bool(res)}

    async def get_addon_info(self, *, timeout: float = 15.0) -> dict[str, Any]:
        res = await self.send_command("get_addon_info", {}, timeout=timeout)
        return res if isinstance(res, dict) else {"result": res}

    async def get_scene_info(self, *, timeout: float | None = None) -> dict[str, Any]:
        res = await self.send_command("get_scene_info", {}, timeout=timeout)
        return res if isinstance(res, dict) else {"result": res}

    async def list_scene_items(
        self,
        *,
        query: str = "",
        limit: int = 30,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        res = await self.send_command("list_scene_items", {"query": query, "limit": int(limit)}, timeout=timeout)
        return res if isinstance(res, dict) else {"result": res}

    async def get_world_state_snapshot(self, *, timeout: float | None = None) -> dict[str, Any]:
        res = await self.send_command("get_world_state_snapshot", {}, timeout=timeout)
        return res if isinstance(res, dict) else {"result": res}

    async def get_object_info(self, name: str, *, timeout: float | None = None) -> dict[str, Any]:
        clean = (name or "").strip()
        if not clean:
            raise BlenderBridgeError("Укажите имя объекта в Blender.")
        res = await self.send_command("get_object_info", {"name": clean}, timeout=timeout)
        return res if isinstance(res, dict) else {"result": res}

    async def execute_code(self, code: str, *, timeout: float | None = None) -> dict[str, Any]:
        if not isinstance(code, str) or not code.strip():
            raise BlenderBridgeError("Укажите непустой Python-скрипт для выполнения в Blender.")
        res = await self.send_command("execute_code", {"code": code}, timeout=timeout)
        return res if isinstance(res, dict) else {"executed": True, "result": res}

    async def clear_scene(
        self,
        *,
        keep_cameras: bool = False,
        keep_lights: bool = False,
        purge_orphans: bool = False,
        timeout: float | None = None,
        scope: str | None = None,
        collection: str | None = None,
        mode: str = "plan",
        if_match: str | None = None,
        confirm_global: bool = False,
    ) -> dict[str, Any]:
        """No implicit global scope and no unverified plan/apply fallback."""
        raise clear_scene_refusal(scope)

    async def bpy_api_lookup(
        self, query: str, *, timeout: float | None = None, member: str | None = None,
        fields: list[str] | tuple[str, ...] | None = None, limit: int | None = None,
    ) -> dict[str, Any]:
        clean = (query or "").strip()
        if not clean:
            raise BlenderBridgeError("Укажите запрос для bpy_api_lookup.")
        projection = BpyLookupProjection(clean, member=member, fields=fields, limit=limit)
        res = await self.send_command("bpy_api_lookup", {"query": clean}, timeout=timeout)
        return projection.project(res if isinstance(res, dict) else {"result": res})

    async def describe_node_type(
        self,
        bl_idname: str,
        *,
        property_overrides: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        clean = (bl_idname or "").strip()
        if not clean:
            raise BlenderBridgeError("Укажите bl_idname узла для describe_node_type.")
        params: dict[str, Any] = {"bl_idname": clean}
        if property_overrides is not None:
            params["property_overrides"] = property_overrides
        res = await self.send_command("describe_node_type", params, timeout=timeout)
        return res if isinstance(res, dict) else {"result": res}

    async def export_scene(
        self,
        filepath: str,
        *,
        file_format: str = "glb",
        object_names: list[str] | None = None,
        selection_only: bool = False,
        apply_modifiers: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        clean_path = (filepath or "").strip()
        if not clean_path:
            raise BlenderBridgeError("Укажите путь для экспорта сцены Blender.")
        params: dict[str, Any] = {
            "filepath": clean_path,
            "format": (file_format or "glb").strip().lower(),
            "selection_only": bool(selection_only),
            "apply_modifiers": bool(apply_modifiers),
        }
        if object_names is not None:
            params["object_names"] = list(object_names)
        res = await self.send_command("export_scene", params, timeout=timeout)
        return res if isinstance(res, dict) else {"result": res}

    async def capture_viewport_screenshot(
        self,
        *,
        max_size: int = 800,
        image_format: str = "png",
        timeout: float = 30.0,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        fmt = (image_format or "png").strip().lower()
        if fmt not in ("png", "jpeg", "jpg"):
            raise BlenderBridgeError("Формат скриншота Blender должен быть 'png' или 'jpeg'.")
        addon_fmt = "png" if fmt == "png" else "jpeg"
        ext = "png" if addon_fmt == "png" else "jpg"
        mime = "image/png" if addon_fmt == "png" else "image/jpeg"
        clamped_size = max(128, min(1920, int(max_size)))

        if deadline is not None and deadline <= time.monotonic():
            raise BlenderDeadlineError(dispatched=False)
        with tempfile.TemporaryDirectory(prefix="blender_mcp_shot_") as tmpdir:
            shot_path = Path(tmpdir) / f"viewport.{ext}"
            raw = await self.send_command(
                "get_viewport_screenshot",
                {
                    "max_size": clamped_size,
                    "filepath": str(shot_path),
                    "format": addon_fmt,
                },
                timeout=timeout,
                **({"deadline": deadline} if deadline is not None
                   and accepts_blender_deadline(self, "send_command") else {}),
            )
            if not isinstance(raw, dict):
                raise BlenderBridgeError("Blender MCP вернул неожиданный ответ на get_viewport_screenshot.")
            if raw.get("error"):
                raise BlenderBridgeError(f"Не удалось снять скриншот вьюпорта Blender: {raw['error']}")
            if not shot_path.is_file():
                raise BlenderBridgeError("Blender не сохранил файл скриншота вьюпорта.")
            image_bytes = shot_path.read_bytes()

        if not image_bytes:
            raise BlenderBridgeError("Blender сохранил пустой файл скриншота.")
        data_b64 = base64.b64encode(image_bytes).decode("ascii")
        if len(data_b64) > MAX_SCREENSHOT_BINARY_CHARS:
            raise BlenderBridgeError(
                "Скриншот Blender слишком большой. Уменьшите max_size или используйте format='jpeg'."
            )

        out: dict[str, Any] = {
            "mime_type": mime,
            "data_base64": data_b64,
            "bytes": len(image_bytes),
            "base64_length": len(data_b64),
        }
        for key in ("width", "height", "method", "file", "scene", "scene_count"):
            if key in raw:
                out[key] = raw[key]
        return out

    async def close(self) -> None:
        if self._lock is None or self._loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return
        if running is not self._loop:
            return
        async with self._lock:
            await self._disconnect_locked()
