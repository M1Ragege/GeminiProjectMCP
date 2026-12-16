"""Private per-call evidence for the explicitly requested B03 snapshot.

Only the admitted dispatch supplies the token, sent flag and local clipping
decision. Wire JSON cannot supply these facts. No editor payload is retained or
reused. Native shapes were verified against the installed add-on source only;
this does not authenticate the running producer or prove scene completeness.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from threading import Lock
from typing import Literal


_COMMAND = "get_world_state_snapshot"
_LIMIT = 256
_NATIVE_OBJECT_LIMIT = 4000  # Verified add-on source. This is not a requested wire limit.
_SUCCESS = ("ok", "success", "operation_ok", "callSucceeded")
_PARTIAL = ("partial", "truncated", "objects_truncated", "structured_truncated", "has_more", "hasMore",
            "filtered", "is_filtered", "local_truncated", "localTruncated", "selection_only", "selected_only")
_SCOPED = ("missing", "unknown_names", "matched", "next_cursor", "nextCursor", "next", "cursor", "offset",
           "page", "scope", "limit", "max_items", "filter", "query", "names", "object_names", "root_names")
_FLAGS = (*_SUCCESS, *_PARTIAL, "unfiltered", "complete", "source_complete", "pending", "timeout", "timed_out",
          "cancelled", "isError", "is_error", "dispatched", "body_dispatched")
_DENIAL = ("unknown_command", "unsupported_command")
_PENDING = ("pending", "queued", "running")
_NEGATIVE = ("error", "failed", "rejected", "denied")


@dataclass(frozen=True, slots=True)
class ReadObservation:
    dispatched: bool | None
    state: Literal["accepted", "rejected", "pending", "unknown"]
    source_complete: bool | None
    reason_code: str

    @property
    def rows_eligible(self) -> bool:
        """Candidate hits still need scoped selection and field validation."""
        return self.dispatched is True and self.state == "accepted"

    @property
    def coverage_eligible(self) -> bool:
        """Necessary, not sufficient: the selection must also cover the requested names."""
        return self.rows_eligible and self.source_complete is True


def _partial(node: dict) -> bool:
    return (any(node.get(k) is True for k in _PARTIAL)
            or node.get("unfiltered") is False or node.get("complete") is False or node.get("source_complete") is False
            or node.get("status") == "partial" or bool(node.get("truncated_reason")))


def _state(node: dict, *, outer: bool) -> str:
    """Check only bounded structural markers, never error messages or arbitrary child data."""
    if (any(type(node.get(k, True)) is not bool for k in _FLAGS)
            or node.get("dispatched") is False or node.get("body_dispatched") is False
            or node.get("timeout") or node.get("timed_out")
            or node.get("cancelled") or any(k in node for k in (
                "data", "content", "structuredContent", "structured_content", "objects" if outer else "result"))
            or (node.get("truncated_reason") is not None and type(node["truncated_reason"]) is not str)):
        return "unknown"
    status = node.get("status", None if outer else "ok")
    code = node.get("code", "ok")
    if type(status) is not str or len(status) > 32 or type(code) is not str or len(code) > 64:
        return "unknown"
    code = code.strip().lower()
    if code not in ("ok", "success", *_DENIAL, *_PENDING):
        return "unknown"
    pending = node.get("pending") or status in _PENDING or code in _PENDING
    explicit = code in _DENIAL or status in ("rejected", "denied") or any(node.get(k) is False for k in _SUCCESS)
    error = node.get("error") or node.get("errors") or node.get("isError") or node.get("is_error")
    if explicit:
        if (pending or _partial(node) or ("status" in node and status not in _NEGATIVE)
                or any(node.get(k) is True for k in _SUCCESS) or ("code" in node and code not in _DENIAL)
                or node.get("result" if outer else "objects") is not None):
            return "unknown"
        return "rejected"
    allowed = ("success",) if outer else ("ok", "success", "complete", "completed", "partial")
    if error or status not in (*allowed, *_PENDING):
        return "unknown"
    return "pending" if pending else "accepted"


def native_snapshot_json(data: bytes | str) -> object:
    """Only for B03: do not accept duplicate keys or non-finite JSON constants."""
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Ambiguous Blender snapshot JSON keys.")
            value[key] = item
        return value

    def nonfinite(_):
        raise ValueError("Invalid Blender snapshot JSON number.")

    return json.loads(data, object_pairs_hook=unique, parse_constant=nonfinite)


def _observe(outer: object, unfiltered: bool | None, local_truncated: bool | None,
             *, native_snapshot: bool = False) -> ReadObservation:
    if type(outer) is not dict:
        return ReadObservation(True, "unknown", None, "missing_envelope")
    source = outer.get("result")
    partial = False
    for node in (outer, source):
        if type(node) is not dict:
            return ReadObservation(True, "unknown", False if partial else None, "invalid_snapshot")
        partial |= _partial(node)
        if (any(node.get(k, _COMMAND) != _COMMAND for k in ("command", "command_type", "cmd_type"))
                or (node.get("truncated") is False and node.get("truncated_reason"))):
            return ReadObservation(True, "unknown", False if partial else None, "conflicting_metadata")
        state = _state(node, outer=node is outer)
        if state != "accepted":
            return ReadObservation(True, state, False if partial else None, "snapshot_" + state)
    if any(key in node for node in (outer, source) for key in _SCOPED):
        return ReadObservation(True, "unknown", False, "ambiguous_scope")
    rows = source.get("objects")
    if type(rows) is not list:
        return ReadObservation(True, "unknown", False if partial else None, "invalid_objects")
    listed = len(rows)
    local_limit = listed > _LIMIT
    if native_snapshot:
        # This handler takes no arguments and marks exactly what was returned.
        total = source.get("object_count")
        truncated = source.get("objects_truncated")
        if (source.get("snapshot_source") != "native" or listed > _NATIVE_OBJECT_LIMIT
                or type(source.get("objects_listed")) is not int or source["objects_listed"] != listed
                or type(total) is not int or not listed <= total < 2**53
                or listed != min(total, _NATIVE_OBJECT_LIMIT)
                or type(truncated) is not bool or truncated != (total > listed)
                or any(any(type(node.get(k, expected)) is not type(expected)
                           or node.get(k, expected) != expected for node in (outer, source))
                       for k, expected in (("object_count", total), ("total", total), ("total_objects", total),
                                           ("objects_listed", listed), ("objects_truncated", truncated),
                                           ("snapshot_source", "native")))):
            return ReadObservation(True, "unknown", False, "unsupported_native_snapshot")
        partial |= truncated
    elif local_limit:
        return ReadObservation(True, "unknown", False, "row_limit")
    seen = set()
    for row in rows[:_LIMIT]:
        name = row.get("name") if type(row) is dict else None
        if (type(name) is not str or not 1 <= len(name) <= 200 or not name.isprintable() or not name.strip()
                or name in seen or _state(row, outer=False) != "accepted" or _partial(row)):
            return ReadObservation(True, "unknown", False, "ambiguous_row")
        seen.add(name)

    totals = [node[k] for node in (outer, source) for k in ("total", "total_objects") if k in node]
    counts = [node["object_count"] for node in (outer, source) if "object_count" in node]
    if (any(type(n) is not int or n < len(rows) for n in totals + counts)
            or len(set(totals)) > 1 or (totals and any(n > totals[0] for n in counts))):
        return ReadObservation(True, "unknown", False, "count_conflict")
    partial |= any(n > len(rows) for n in totals + counts)
    if partial and any(node.get(k) is True for node in (outer, source) for k in ("complete", "source_complete")):
        return ReadObservation(True, "unknown", False, "completeness_conflict")
    if partial or local_limit or local_truncated is True or unfiltered is False:
        reason = "source_partial" if partial else "object_limit" if local_limit else "limited_selection"
        return ReadObservation(True, "accepted", False, reason)
    if native_snapshot:
        # Neither absent fields nor the native count authenticate the producer.
        return ReadObservation(True, "accepted", None, "completeness_unverified")
    # An old object_count may only be the size of a filtered page, not a scene total.
    if (unfiltered is True and local_truncated is False and source.get("complete") is True
            and ("total" in source or "total_objects" in source)):
        return ReadObservation(True, "accepted", True, "source_complete")
    return ReadObservation(True, "accepted", None, "completeness_unverified")


class SnapshotRead:
    """One-shot handoff. A fresh, opaque token belongs to exactly one read."""

    __slots__ = ("_token", "_lock")

    def __init__(self) -> None:
        self._lock = Lock()
        self._token = object()

    # This handle represents a single dispatch, not a copyable snapshot of its state.
    def __copy__(self):
        return self

    def __deepcopy__(self, memo):
        return self

    @property
    def token(self) -> object | None:
        with self._lock:
            return self._token

    def finish(self, envelope: object = None, *, dispatched: bool | None = None,
               command: str | None = None, token: object = None,
               unfiltered: bool | None = None, local_truncated: bool | None = None,
               native_snapshot: bool = False) -> ReadObservation:
        # Even a mismatched callback consumes this handoff. Never try another receipt.
        with self._lock:
            expected, self._token = self._token, None
        if expected is None:
            return ReadObservation(None, "unknown", None, "already_consumed")
        if dispatched is False:
            return ReadObservation(False, "rejected", None, "not_dispatched")
        if dispatched is not True:
            return ReadObservation(None, "unknown", None, "dispatch_unverified")
        if token is not expected or type(command) is not str or command != _COMMAND:
            return ReadObservation(True, "unknown", None, "unverified_origin")
        if (type(native_snapshot) is not bool
                or any(flag is not None and type(flag) is not bool for flag in (unfiltered, local_truncated))):
            return ReadObservation(True, "unknown", None, "invalid_scope")
        return _observe(envelope, unfiltered, local_truncated, native_snapshot=native_snapshot)
