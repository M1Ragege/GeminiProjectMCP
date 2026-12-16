"""Pure local relay policy. No transport, profile, credential or logger access."""
from dataclasses import dataclass
import json
import math
from time import monotonic
from typing import Collection

from mcp.types import InitializeResult
from pydantic import ValidationError


BUDGET_HEADER = "X-Project-Files-Budget-Ms"

# Provisional queue/media margin. Keep tool limits in sync with the server.
_MARGIN = 35.0
_TOOL_TIMEOUTS = {
    "run_code": (0.5, 30.0, 120.0),
    "unity_run_code": (0.5, 30.0, 120.0),
    "unity_call_tool": (1.0, 60.0, 300.0),
    "query_project": (0.1, 5.0, 10.0),
    "find_folders": (0.2, 3.0, 5.0),
}
_MAX_MS = int((max(limit for _, _, limit in _TOOL_TIMEOUTS.values()) + _MARGIN) * 1000)


def _number(raw) -> float:
    if not isinstance(raw, (float, int, str)) or isinstance(raw, bool):
        raise ValueError("Expected a finite number")
    try:
        value = float(raw)
    except OverflowError:
        raise ValueError("Number is too large") from None
    if not math.isfinite(value):
        raise ValueError("Expected a finite number")
    return value


def budget_for(message: dict) -> float:
    """Bound waiting, not execution rights. The server still validates all inputs."""
    if message.get("method") != "tools/call":
        return 20.0
    params = message.get("params")
    if not isinstance(params, dict) or not isinstance(params.get("name"), str):
        return 20.0
    name = params["name"]
    if name not in _TOOL_TIMEOUTS:
        return (60.0 if name.startswith("unity_") else 30.0) + _MARGIN
    minimum, default, maximum = _TOOL_TIMEOUTS[name]
    args = params.get("arguments")
    try:
        timeout = _number(args.get("timeout", default)) if isinstance(args, dict) else default
    except ValueError:
        timeout = default
    return min(maximum, max(minimum, timeout)) + _MARGIN


class DeadlineExpired(TimeoutError):
    def __init__(self, stage: str):
        super().__init__(stage)
        self.stage = stage


@dataclass(frozen=True, slots=True)
class Deadline:
    """Process-local monotonic expiry. Only a bounded remainder crosses processes."""
    expires_at: float

    def __post_init__(self):
        if not isinstance(self.expires_at, (float, int)):
            raise ValueError("Invalid absolute deadline")
        _number(self.expires_at)

    @classmethod
    def after(cls, seconds: float) -> "Deadline":
        return cls(monotonic() + _number(seconds))

    @classmethod
    def from_ms(cls, raw: str) -> "Deadline":
        if not (isinstance(raw, str) and 1 <= len(raw) <= 6 and raw.isascii()
                and raw.isdecimal() and 0 < int(raw) <= _MAX_MS):
            raise ValueError("Invalid remaining budget")
        return cls.after(int(raw) / 1000)

    def remaining(self) -> float:
        return max(0.0, self.expires_at - monotonic())

    def check(self, stage: str) -> float:
        left = self.remaining()
        if left <= 0:
            raise DeadlineExpired(stage)
        return left

    def remaining_ms(self) -> int:
        value = int(min(_MAX_MS / 1000, self.check("send")) * 1000)
        if not value:
            raise DeadlineExpired("send")
        return value

    def timeouts(self) -> dict[str, float]:
        """HTTPX inactivity caps; the caller must also enforce the total deadline."""
        left = self.check("send")
        return dict(connect=min(3.0, left), pool=min(3.0, left),
                    write=min(10.0, left), read=left)


def _unique_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Ambiguous JSON object")
    return obj


def _check_unicode(value):
    # JSON permits escaped UTF-16 units; a lone unit is not a UTF-8 scalar.
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _check_unicode(item)
    elif isinstance(value, list):
        for item in value:
            _check_unicode(item)


def _parse(raw: bytes | str) -> dict | None:
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        elif isinstance(raw, str):
            raw.encode("utf-8")
        obj = json.loads(raw, object_pairs_hook=_unique_object,
                         parse_float=_number, parse_constant=_number)
        if "\\ud" in raw or "\\uD" in raw:
            _check_unicode(obj)
    except (ValueError, TypeError, RecursionError):
        return None
    return obj if isinstance(obj, dict) and obj.get("jsonrpc") == "2.0" else None


def _valid_response(obj: dict) -> bool:
    if "method" in obj or ("result" in obj) == ("error" in obj):
        return False
    error = obj.get("error")
    return isinstance(obj.get("result"), dict) or (
        isinstance(error, dict) and type(error.get("code")) is int and isinstance(error.get("message"), str)
    )


def decode_frame(raw: bytes | str) -> dict | None:
    """Drop invalid frames rather than guessing an ID or breaking the next line."""
    obj = _parse(raw)
    if obj is None or ("id" in obj and type(obj["id"]) not in (int, str)):
        return None
    if isinstance(obj.get("method"), str) and "error" not in obj and "result" not in obj:
        # MCP request and notification params are an object or null, never positional.
        return obj if obj.get("params") is None or isinstance(obj["params"], dict) else None
    # A client response to a server request is not itself a new request.
    return obj if "id" in obj and _valid_response(obj) else None


def expects_reply(frame: dict) -> bool:
    return isinstance(frame.get("method"), str) and type(frame.get("id")) in (int, str)


_STAGES = {"parse", "channel", "pool", "connect", "write", "send", "receive", "decode", "protocol", "transport"}
_CODES = {
    "relay.channel_unavailable", "relay.pool_timeout", "relay.connect_timeout", "relay.connect_failed",
    "relay.write_timeout", "relay.response_timeout", "relay.deadline_exceeded", "relay.transport_error",
    "relay.http_error", "relay.empty_response", "relay.invalid_response", "relay.id_mismatch",
    "relay.protocol_mismatch",
}


def rpc_error(request_id: int | str, *, stage: str, code: str, dispatched: bool | None, retry: str) -> dict:
    """Never reflect a transport exception or infer safety from script text."""
    if type(request_id) not in (int, str):
        raise ValueError("Invalid request ID")
    if type(dispatched) is not bool:
        dispatched = None
    before = dispatched is False
    if retry != "never":
        retry = "after_fix" if before else "inspect_first"
    data = {
        "code": code if isinstance(code, str) and code in _CODES else "relay.transport_error",
        "stage": stage if isinstance(stage, str) and stage in _STAGES else "transport",
        "dispatched": dispatched,
        "outcome": "failed" if before else "unknown",
        "retry": retry,
    }
    if code == "relay.protocol_mismatch":
        message = "Reconnect to negotiate the MCP version. Check the outcome before retrying."
    elif before:
        message = "Check Project Files launcher and server status."
    else:
        message = "Outcome unconfirmed. Inspect the target before retrying."
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": message, "data": data}}


def response_for(frame: dict, body: bytes | str) -> dict | None:
    """Accept one matching reply or report uncertainty under the original ID."""
    if not expects_reply(frame):
        return None
    request_id = frame["id"]
    reply = _parse(body)
    if not body.strip():
        code = "relay.empty_response"
    elif reply is None or not _valid_response(reply):
        code = "relay.invalid_response"
    elif type(reply.get("id")) is not type(request_id) or reply["id"] != request_id:
        code = "relay.id_mismatch"
    elif frame.get("method") == "initialize" and "result" in reply and negotiated_version(reply) is None:
        code = "relay.invalid_response"
    else:
        return reply
    return rpc_error(request_id, stage="receive", code=code, dispatched=True, retry="inspect_first")


def negotiated_version(reply: dict, supported: Collection[str] | None = None) -> str | None:
    """Validate the entire SDK result before accepting its offered version."""
    try:
        version = InitializeResult.model_validate(reply.get("result")).protocolVersion
    except ValidationError:
        return None
    if not isinstance(version, str) or (supported is not None and version not in supported):
        return None
    return version
