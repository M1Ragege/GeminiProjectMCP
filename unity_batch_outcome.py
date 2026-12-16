"""Pure verdicts for one completed Unity RPC or a native batch row.

The caller owns dispatch, memory-charged result formatting and issue recording.
No raw payload, exception text or editor message is retained in a verdict.
"""

from collections.abc import Callable
from dataclasses import dataclass
import json
from typing import Any


@dataclass(frozen=True, slots=True)
class UnityItemOutcome:
    index: int
    name: str
    operation_ok: bool | None
    dispatched: bool | None
    retry_safe: bool
    code: str | None = None
    kind: str | None = None
    transport_ok: bool = True

    def fields(self, *, extended: bool) -> dict[str, Any]:
        """The caller adds either the original formatted result or a safe error."""
        row = dict(index=self.index, name=self.name, ok=self.operation_ok is True)
        if extended:
            row.update(transport_ok=self.transport_ok, operation_ok=self.operation_ok,
                       dispatched=self.dispatched, retry_safe=self.retry_safe, code=self.code)
        return row


def _strict_object(pairs):
    # Duplicate JSON keys would silently let the last status win.
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _decode(value: Any, as_json: bool) -> Any:
    if isinstance(value, str):
        if not value.strip():
            return None
        if as_json or value.lstrip().startswith(("{", "[")):
            return json.loads(value, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
    return value


def _truncated(value: dict) -> bool:
    return (any(value.get(k, False) is not False for k in ("structured_truncated", "truncated", "partial"))
            or any(value.get(k, True) is not True for k in ("complete", "is_complete", "isComplete")))


def _reject_constant(_value):
    raise ValueError


def decode_native_batch(payload: dict, *, unconfirmed: Callable[..., bool]) -> tuple[list | None, bool, int]:
    """Validate only the native envelope. Never select the first parseable block."""
    if not isinstance(payload, dict) or "results" in payload or "data" in payload:
        raise ValueError
    decoded = payload.get("structured_content")
    blocks = payload.get("content", ())
    if not isinstance(blocks, (list, tuple)):
        raise ValueError
    texts = []
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError
        if block.get("type") != "text":
            continue
        text = block.get("text")
        if not isinstance(text, str) or _truncated(block):
            raise ValueError
        # A secondary human-readable summary is not another JSON status source.
        if decoded is None or text.lstrip().startswith(("{", "[")):
            texts.append(text)
    parsed_bytes = 0
    if texts:
        text = "\n".join(texts)
        parsed_bytes = len(text.encode("utf-8"))
        parsed = json.loads(text, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
        if decoded is not None:
            # Python equality would consider true and 1 identical.
            if json.dumps(decoded, sort_keys=True, allow_nan=False) != json.dumps(parsed, sort_keys=True, allow_nan=False):
                raise ValueError
        else:
            decoded = parsed
    if not isinstance(decoded, dict):
        raise ValueError
    data = decoded.get("data", {})
    if not isinstance(data, dict) or ("results" in decoded and "results" in data):
        raise ValueError
    flags = []
    for node in (payload, decoded, data):
        if node.get("tool", "batch_execute") != "batch_execute" or _truncated(node):
            raise ValueError
        if any(node.get(k, False) is not False for k in ("isError", "is_error")):
            raise ValueError
        flags.extend(node[k] for k in ("success", "ok", "callSucceeded") if k in node)
        if node.get("error"):
            flags.append(False)
        if flags and not all(type(flag) is bool and flag is flags[0] for flag in flags):
            raise ValueError
        if flags and not flags[0]:
            evidence = {k: node[k] for k in ("error", "message", "detail") if k in node}
            if unconfirmed(dict(evidence, success=False)):
                raise ValueError
    rows = decoded.get("results", data.get("results"))
    if rows is not None and not isinstance(rows, list):
        raise ValueError
    return rows, False in flags, parsed_bytes


def _response(value: Any, as_json: bool) -> Any:
    value = _decode(value, as_json)
    # FastMCP can wrap the Unity response as a single 'result'. Never descend
    # through data, message, or a result alongside an explicit operation status.
    if isinstance(value, dict) and value.keys() == {"result"}:
        value = _decode(value["result"], as_json)
    if isinstance(value, dict):
        if not value or _truncated(value):
            return None
        if any(type(value[k]) is not bool for k in ("isError", "is_error", "ok") if k in value):
            raise ValueError
        if "ok" in value:
            if value.get("success", value["ok"]) is not value["ok"]:
                raise ValueError
            # Present legacy failures to U01 with their original diagnostic context.
            value = dict(value, success=value["ok"])
    return value


def _status(value: Any) -> bool | None:
    """Compare operation flags only. Neither payload data nor prose is a verdict."""
    if not isinstance(value, dict):
        return None
    status = value.get("success")
    if isinstance(status, str):
        status = {"true": True, "false": False}.get(status.strip().casefold())
    if "success" in value and type(status) is not bool:
        raise ValueError
    error = value.get("error")
    if isinstance(error, str):
        # Keep the legacy null-like strings accepted by Code Mode.
        error = error.strip().casefold() not in ("", "none", "null", "false", "ok", "n/a")
    if error or value.get("isError") or value.get("is_error"):
        if status is True:
            raise ValueError
        return False
    return status


def _projection(name: str, value: Any, as_json: bool, *, unconfirmed=None) -> Any:
    """Do not accept a receipt invalidated by a second JSON status source."""
    if not isinstance(value, dict) or not ("content" in value or "structured_content" in value):
        return _response(value, as_json)
    if value.get("tool", name) != name:
        raise ValueError
    if _truncated(value):
        return None
    if any(type(value[k]) is not bool for k in ("isError", "is_error") if k in value):
        raise ValueError
    if value.get("isError") is True or value.get("is_error") is True:
        return {"isError": True}
    if any(value.get(k, True) is not True for k in ("success", "ok", "callSucceeded")) or value.get("error"):
        raise ValueError
    blocks = value.get("content", [])
    if not isinstance(blocks, (list, tuple)) or not all(isinstance(b, dict) for b in blocks):
        raise ValueError
    texts = [b for b in blocks if b.get("type") == "text"]
    if any(_truncated(b) for b in texts):
        return None
    if not all(isinstance(b.get("text"), str) for b in texts):
        raise ValueError
    if value.get("structured_content") is None:
        if texts:
            return _response("\n".join(b["text"] for b in texts), as_json)
        if not as_json and any(b.get("type") in ("image", "audio", "resource", "resource_link")
                               for b in blocks):
            return blocks
        return None

    primary = _response(value["structured_content"], as_json)
    status = _status(primary)
    for block in texts:
        text = block["text"].lstrip()
        if not text.startswith(("{", "[")):
            continue  # Human-readable rendering is not an operation acknowledgement.
        other = _response(text, False)
        if other is None:
            raise ValueError
        alternate = _status(other)
        # Text may veto an acknowledgement, never promote missing evidence.
        if alternate is not None and status is not alternate:
            raise ValueError
        if alternate is False and unconfirmed is not None and unconfirmed(other):
            raise ValueError
    return primary


def normalize_unity_item(
    index: int, name: str, raw: Any, *, native: bool, as_json: bool, readonly: bool,
    detect: Callable[[str, Any], dict[str, str] | None],
    unconfirmed: Callable[..., bool],
) -> UnityItemOutcome:
    """Normalize a received reply using Code Mode's detector and U01's mutation guard.

    A missing native row proves neither dispatch nor cancellation of that command.
    No caller may treat an unconfirmed write as a recoverable formatting failure.
    """
    def unclear(reason: str = "INVALID", dispatched: bool | None = True) -> UnityItemOutcome:
        code = "UNITY_BATCH_RESULT_" + reason if readonly else "UNITY_OUTCOME_UNKNOWN"
        return UnityItemOutcome(index, name, None, dispatched, readonly, code, "bridge_error")

    if raw is None:
        return unclear("MISSING", None if native else True)
    value = raw
    refused = False
    if native:
        if not isinstance(raw, dict) or raw.get("tool", name) != name:
            return unclear(dispatched=None)
        if _truncated(raw):
            return unclear("MISSING")
        flags = [raw[k] for k in ("callSucceeded", "ok", "success") if k in raw]
        if not flags or not all(type(flag) is bool and flag is flags[0] for flag in flags):
            return unclear(dispatched=None)
        refused = not flags[0]
        if not refused and (raw.get("isError", False) is not False or
                            raw.get("is_error", False) is not False or raw.get("error")):
            return unclear()
        value = raw.get("result")

    try:
        if not readonly and unconfirmed(raw, native=native):
            return unclear()
        # A refused native call needs no result. If it did supply one, preserve
        # reload/ambiguity evidence before reducing the refusal to a single fact.
        if refused and value is None:
            value = {"success": False}
        if refused and not readonly and unconfirmed(value):
            return unclear()
        projected = _projection(name, value, as_json and not refused,
                                unconfirmed=None if readonly else unconfirmed)
        if projected is None:
            return unclear("MISSING")
        if not readonly and projected is not value and unconfirmed(projected):
            return unclear()
    except (TypeError, ValueError, RecursionError):
        return unclear()

    # The existing detector also traverses arbitrary user data for telemetry.
    # Give it only the documented status fields from this one operation boundary.
    evidence = projected
    if refused:
        if isinstance(projected, dict) and projected.get("success", False) is not False:
            return unclear()
        evidence = {"success": False}
    elif isinstance(projected, dict):
        evidence = {k: projected[k] for k in ("success", "isError", "is_error", "error") if k in projected}
    failure = detect(name, evidence)
    if failure is not None:
        return UnityItemOutcome(index, name, False, True, readonly, "UNITY_OPERATION_FAILED", failure["kind"])

    # A read can legitimately return just data. A successful transport or an
    # arbitrary value alone cannot confirm a write, including in a native row.
    if isinstance(evidence, dict) and "success" in evidence:
        status = evidence["success"]
        if status is True or (isinstance(status, str) and status.strip().casefold() == "true"):
            return UnityItemOutcome(index, name, True, True, readonly)
        return unclear()
    if readonly:
        return UnityItemOutcome(index, name, True, True, True)
    return unclear()
