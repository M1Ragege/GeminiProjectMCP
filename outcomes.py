"""Request-local Code Mode outcomes. Only trusted service adapters may emit facts."""

from contextvars import ContextVar
from dataclasses import dataclass, replace
import json
import re
from typing import Literal


def validate_version(value):
    # Literal[1] alone accepts True and 1.0 on some Pydantic versions.
    if value is not None and (type(value) is not int or value != 1):
        raise ValueError("Unsupported outcome_version; use 1 or omit the option.")
    return value


State = Literal["ok", "partial", "failed", "unknown"]
Effect = Literal["none", "simulated", "applied", "partial", "unknown"]
Verification = Literal["passed", "failed", "incomplete"]
_EFFECTS = ("none", "simulated", "applied", "partial", "unknown")
_VERIFICATIONS = ("not_requested", "passed", "incomplete", "failed")
_MAX_ISSUES = 8
MAX_BATCH_CONTINUATIONS = 12
_BATCH_CONTINUATION_CHARS = 4_096
_SENSITIVE = re.compile(
    r"(?i)(?:\bbearer\s+|(?:api[_-]?key|password|token|secret|authorization|cookie|pairing[_-]?code)['\"]?\s*[:=])"
)


def _diagnostic(message: str, limit: int = 300) -> str:
    if _SENSITIVE.search(message):
        return "Sensitive diagnostic omitted."
    # Diagnostics must remain encodable even in the publication-error fallback.
    return " ".join(message.split())[:limit].encode("utf-8", "replace").decode("utf-8")


def _diagnostic_fields(item, fields):
    return {key: _diagnostic(value) if key in fields and isinstance(value, str) else value
            for key, value in item.items()}


@dataclass(frozen=True, slots=True)
class Issue:
    """Use fixed local messages, never raw code, arguments or exception text."""

    code: str
    stage: str
    severity: Literal["warning", "error"]
    retry: Literal["safe_read", "after_fix", "inspect_first", "never"]
    message: str
    dispatched: bool | None = None
    step: int | None = None

    def public(self, step: int) -> dict:
        result = dict(code=self.code, stage=self.stage, severity=self.severity, retry=self.retry,
                      message=_diagnostic(self.message), step=step if self.step is None else self.step)
        if self.dispatched is not None:
            result["dispatched"] = self.dispatched
        return result


def _priority(issue):
    return int(issue["severity"] == "error") * 2 + int(issue["retry"] == "inspect_first")


# Message templates are closed, brief and contain no paths, source or arguments.
_MACHINE_ISSUES = {
    "FILE_NOT_FOUND": Issue("FILE_NOT_FOUND", "execute", "error", "after_fix",
                            "Confirm the project and relative path with a read-only listing."),
    "VERSION_MISMATCH": Issue("VERSION_MISMATCH", "execute", "error", "safe_read",
                              "Read the current file version and rebuild stale cursors or edit guards."),
    "VERSION_UNAVAILABLE": Issue("VERSION_UNAVAILABLE", "execute", "error", "never",
                                 "Do not drop the version check. This read cannot resume a versioned snapshot."),
    "LIMIT_EXCEEDED": Issue("LIMIT_EXCEEDED", "execute", "error", "after_fix",
                            "Use a narrower query or return fewer fields. Do not repeat writes."),
    "ACCESS_DENIED": Issue("ACCESS_DENIED", "dispatch", "error", "never",
                           "Choose a path and operation already allowed by the project and session."),
    "INVALID_ARGUMENT": Issue("INVALID_ARGUMENT", "execute", "error", "after_fix",
                               "Check the method contract and correct the rejected argument."),
    "SYNTAX_ERROR": Issue("SYNTAX_ERROR", "execute", "error", "after_fix",
                          "Correct the Python syntax before submitting a new request."),
    "ACCESS_DENIED_BEFORE_DISPATCH": Issue(
        "ACCESS_DENIED", "dispatch", "error", "never",
        "Choose an operation already allowed by the project and session.", dispatched=False),
    "DRY_RUN_UNSUPPORTED": Issue(
        "DRY_RUN_UNSUPPORTED", "dispatch", "error", "never",
        "Use an available read or a method with explicit dry-run support.", dispatched=False),
    "UNITY_UNAVAILABLE": Issue(
        "UNITY_UNAVAILABLE", "connect", "error", "after_fix",
        "Check the authorized Unity bridge connection before retrying the read."),
    "UNITY_READ_TIMEOUT": Issue(
        "UNITY_READ_TIMEOUT", "receive", "error", "safe_read",
        "Check the Unity bridge; retry only the required read."),
    "BLENDER_READ_TIMEOUT": Issue(
        "BLENDER_READ_TIMEOUT", "receive", "error", "safe_read",
        "Check the Blender bridge; retry only the required read.", dispatched=True),
}
_ACTIVITY_PAGE_WARNINGS = {
    reason: issue
    for reasons, issue in (
        (("snapshot_changed", "source_changed", "range_unavailable"), Issue(
            "ACTIVITY_SNAPSHOT_CHANGED", "read", "warning", "safe_read",
            "Do not combine previous pages. Start a fresh authorized ascending read.")),
        (("invalid_snapshot", "invalid_range", "invalid_filter", "invalid_order",
          "invalid_preview_policy"), Issue(
            "INVALID_ARGUMENT", "read", "warning", "after_fix",
            "Check the paging contract and use a valid cursor or start a fresh read.")),
        (("log_disabled", "log_unavailable"), Issue(
            "ACTIVITY_UNAVAILABLE", "read", "warning", "after_fix",
            "Check whether the authorized activity log is available.")),
        (("incomplete_line", "invalid_jsonl"), Issue(
            "ACTIVITY_INCOMPLETE", "read", "warning", "inspect_first",
            "No verified page was returned. Do not combine it with earlier pages.")),
        (("source_too_large", "entry_too_large", "output_budget_too_small"), Issue(
            "LIMIT_EXCEEDED", "read", "warning", "inspect_first",
            "No verified page fit the current limits. Do not treat it as complete.")),
    )
    for reason in reasons
}
_READ_WINDOW_CODES = {
    "invalid_value": "INVALID_ARGUMENT",
    "invalid_budget": "INVALID_ARGUMENT",
    "invalid_ranges": "INVALID_ARGUMENT",
    "invalid_column": "INVALID_ARGUMENT",
    "budget_too_small": "LIMIT_EXCEEDED",
    "version_mismatch": "VERSION_MISMATCH",
    "version_unavailable": "VERSION_UNAVAILABLE",
}


@dataclass(frozen=True, slots=True)
class BatchContinuations:
    """Request-local, adapter-supplied read descriptors, not cached results."""

    items: tuple[dict, ...]
    limited: bool = False


class OutcomeCollector:
    """Bounded aggregation; no inference from arbitrary sandbox return values."""

    def __init__(self):
        self._step = 0
        self._issues = []
        self._omitted = 0
        self._effect = "none"
        self._verification = "not_requested"
        self._failed = self._unknown = self._partial = self._error = False
        self._required_failed = False
        self._batch_continuations: BatchContinuations | None = None

    def record(self, *, step: int, operation: str, state: State, effect: Effect,
               issue: Issue | None = None):
        self._step = max(self._step, step)
        if _EFFECTS.index(effect) > _EFFECTS.index(self._effect):
            self._effect = effect
        warning = issue is not None and issue.severity == "warning"
        self._unknown |= state == "unknown" or effect == "unknown"
        self._partial |= state == "partial" or effect == "partial"
        # An explicitly recovered, definite refusal is a warning, not a script failure.
        self._failed |= state == "failed" and not warning
        self._error |= not warning and (state != "ok" or issue is not None)
        if issue is None:
            return
        item = issue.public(step)
        if len(self._issues) >= _MAX_ISSUES:
            self._omitted += 1
            lowest = min(self._issues, key=_priority)
            if _priority(item) <= _priority(lowest):
                return
            self._issues.remove(lowest)
        self._issues.append(item)

    def verify(self, *, check: str, state: Verification, required: bool = False):
        if _VERIFICATIONS.index(state) > _VERIFICATIONS.index(self._verification):
            self._verification = state
        if required and state != "passed":
            self._error = True
            self._required_failed |= state == "failed"
            self._partial |= state == "incomplete"

    @property
    def status(self) -> State:
        if self._unknown:
            return "unknown"
        if self._required_failed:
            return "failed"
        if self._partial or (self._failed and self._effect == "applied"):
            return "partial"
        if self._failed or self._error:
            return "failed"
        return "ok"

    @property
    def is_error(self) -> bool:
        return self.status in ("unknown", "failed") or self._error

    def finish(self) -> dict:
        result = dict(version=1, status=self.status, effect=self._effect,
                      verification=self._verification, issues=list(self._issues))
        if self._omitted:
            result["issues_omitted"] = self._omitted
        return result


_ACTIVE: ContextVar[OutcomeCollector | None] = ContextVar("project_files_outcomes", default=None)


def active() -> OutcomeCollector | None:
    return _ACTIVE.get()


def record(operation: str, *, state: State = "ok", effect: Effect = "none",
           issue: Issue | None = None, step: int | None = None):
    collector = active()
    if collector is not None:
        collector.record(operation=operation, state=state, effect=effect, issue=issue,
                         step=collector._step + 1 if step is None else step)


def verify(check: str, *, state: Verification, required: bool = False):
    collector = active()
    if collector is not None:
        collector.verify(check=check, state=state, required=required)


def tag_failure(error: Exception, code: str | None) -> Exception:
    """Trusted adapters only: tag a local refusal without changing its type or text."""
    if active() is not None and (issue := _MACHINE_ISSUES.get(code)) is not None:
        error._project_files_machine_issue = issue
    return error


def tag_filesystem_failure(error: Exception) -> None:
    """Only use around the actual local filesystem operation."""
    if isinstance(error, FileNotFoundError):
        tag_failure(error, "FILE_NOT_FOUND")
    elif isinstance(error, PermissionError):
        tag_failure(error, "ACCESS_DENIED")


def tag_read_window_failure(error: Exception, source: Exception) -> Exception:
    from read_window import ReadWindowError

    if type(source) is ReadWindowError:
        return tag_failure(error, _READ_WINDOW_CODES.get(source.code))
    return error


def tag_unity_read_failure(error: Exception) -> None:
    """Use only around the trusted Unity catalog/resource read adapter."""
    if active() is None:
        return
    from httpx import ConnectError, TimeoutException
    from unity_bridge import UnityBridgeError

    if type(error) is UnityBridgeError:
        cause = error.__cause__
        if isinstance(cause, (TimeoutError, TimeoutException)):
            tag_failure(error, "UNITY_READ_TIMEOUT")
        elif isinstance(cause, (ConnectionRefusedError, ConnectError)):
            tag_failure(error, "UNITY_UNAVAILABLE")


def record_activity_page_issue(reason: str | None) -> None:
    """Add guidance to an actual host paging refusal without changing its status."""
    if type(reason) is str and (issue := _ACTIVITY_PAGE_WARNINGS.get(reason)) is not None:
        record("activity_logs", issue=issue)


def record_terminal_failure(error: Exception) -> None:
    """Classify escaped exceptions only, never user results or exception prose."""
    collector = active()
    if collector is None or collector.is_error:
        return
    current: BaseException | None = error
    for _ in range(4):
        if current is None:
            return
        tagged = getattr(current, "_project_files_machine_issue", None)
        if any(tagged is issue for issue in _MACHINE_ISSUES.values()):
            break
        # Script code can itself create built-in exceptions. Require a trusted
        # adapter tag, not just a familiar exception class or error string.
        # Explicit wrapping preserves provenance. The implicit exception context
        # may be an unrelated failure that the script handled earlier.
        current = current.__cause__
    else:
        return
    if collector._effect not in ("none", "simulated"):
        tagged = replace(tagged, retry="never" if tagged.retry == "never" else "inspect_first",
                         message="Inspect prior effects without repeating the script. " + tagged.message)
    record("script", state="failed", issue=tagged)


def _json(payload):
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    text.encode("utf-8")  # Fail here, not on the downstream stdio/HTTP write.
    return text


def stage_batch_continuations(batch: BatchContinuations | None) -> None:
    collector = active()
    if collector is not None:
        collector._batch_continuations = batch


def add_batch_continuations(payload: dict, batch: BatchContinuations | None, limit: int) -> None:
    """Fit an optional ordered prefix without displacing the primary response."""
    if (batch is None or not batch.items or payload.get("truncated") is not True
            or payload.get("result") is not None or "batch_continuations" in payload):
        return
    # Include the separator and the member name in the existing wire character budget.
    used = len(json.dumps(payload, ensure_ascii=False))
    room = min(_BATCH_CONTINUATION_CHARS, limit - used - len(', "batch_continuations": '))
    details = {"items": [], "limited": False}
    for item in batch.items[:MAX_BATCH_CONTINUATIONS]:
        details["items"].append(item)
        try:
            fits = len(_json(details)) <= room
        except UnicodeError:
            fits = False
        if not fits:
            details["items"].pop()
            break
    if details["items"]:
        # "false" was used for sizing because it is one character longer than "true".
        details["limited"] = batch.limited or len(details["items"]) < len(batch.items)
        payload["batch_continuations"] = details


def _bounded(payload, limit, *, batch: BatchContinuations | None = None):
    """Add metadata within the sandbox budget; sacrifice stdout before the result."""
    text = _json(payload)
    if len(text) <= limit:
        return text
    if "stdout" in payload:
        stdout = payload["stdout"]
        total = payload.get("stdout_total_chars", len(stdout))
        payload.update(stdout="", stdout_truncated=True, stdout_total_chars=total, stdout_omitted_chars=total,
                       stdout_hint="Use a narrower read. Do not repeat writes.")
        low, high = 0, len(stdout)
        while low < high:
            mid = (low + high + 1) // 2
            payload.update(stdout=stdout[:mid], stdout_omitted_chars=total - mid)
            if len(_json(payload)) <= limit:
                low = mid
            else:
                high = mid - 1
        payload.update(stdout=stdout[:low], stdout_omitted_chars=total - low)
        text = _json(payload)
        if len(text) <= limit:
            return text
    if "batch_continuations" in payload:
        # Preserve the original preview and outcome before these optional descriptors.
        payload.pop("batch_continuations")
        text = _json(payload)
        if len(text) <= limit:
            add_batch_continuations(payload, batch, limit)
            return _json(payload)
    if "result" in payload:
        preview = _json(payload["result"])
        payload.update(result=None, truncated=True, output_chars=len(text),
                       hint="Script finished. Inspect with a narrower read. Do not repeat writes.",
                       result_preview=preview[:4000] + "\n...\n" + preview[-1500:])
        text = _json(payload)
        if len(text) <= limit:
            add_batch_continuations(payload, batch, limit)
            return _json(payload)
    raise ValueError("Publication exceeds the sandbox limit.")


def _publish(response, collector, limit):
    from mcp.types import CallToolResult, TextContent

    blocks = []
    if isinstance(response, CallToolResult):
        # VisualReview owns the first text block and top-level visual_checks.
        # Never inspect a similarly named property inside an arbitrary 'result'.
        blocks = list(response.content)
        if blocks and isinstance(blocks[0], TextContent):
            blocks.pop(0)
        payload = dict(response.structuredContent or {})
        if response.isError and not collector.is_error:
            record("script", state="failed", issue=Issue(
                "SCRIPT_FAILED", "execute", "error", "inspect_first",
                "Script failed. Inspect the current state before retrying."))
        for key, fields in (("visual_checks", ("before_error", "after_error")),
                            ("images", ("overlay_fallback_reason",))):
            if key in payload:
                payload[key] = [_diagnostic_fields(item, fields) for item in payload[key]]
        checks = payload.get("visual_checks") or ()
        if any("before_error" in pair or "after_error" in pair for pair in checks):
            verify("capture", state="incomplete")
            record("capture", issue=Issue(
                "CAPTURE_INCOMPLETE", "verify", "warning", "safe_read",
                "Optional evidence is missing. Inspect the target without repeating the edit."))
    else:
        payload = dict(response)
    if isinstance(payload.get("error"), str):
        payload["error"] = _diagnostic(payload["error"], 1000)
    payload["outcome"] = collector.finish()
    if collector.status == "unknown":
        payload["next"] = "inspect"
        payload["check_before_retry"] = True
    try:
        text = _bounded(payload, limit, batch=collector._batch_continuations)
    except (TypeError, ValueError, OverflowError, RecursionError):
        # The operation has already run. Never rerun the function to recover its output.
        record("publish", state="failed", issue=Issue(
            "OUTCOME_ENCODING_FAILED", "publish", "error", "inspect_first",
            "The response could not be encoded. Inspect state; do not repeat writes."))
        payload = dict(result=None, truncated=True, check_before_retry=True, next="inspect",
                       error="Response encoding failed.", outcome=collector.finish())
        text = _json(payload)
    return CallToolResult(content=[TextContent(type="text", text=text), *blocks],
                          structuredContent=payload, isError=collector.is_error)


async def invoke(fn, args, kwargs, *, version: Literal[1] | None, limit: int):
    """Run exactly once, isolating nested jobs as well as concurrent requests."""
    # Keep the standalone AST sandbox importable without MCP/Pydantic.
    from mcp.server.fastmcp.exceptions import ToolError

    collector = OutcomeCollector() if validate_version(version) is not None else None
    token = _ACTIVE.set(collector)
    try:
        if collector is None:
            return await fn(*args, **kwargs)
        try:
            response = await fn(*args, **kwargs)
        except ToolError as exc:
            # A domain adapter may already have recorded the primary failure.
            record_terminal_failure(exc)
            if not collector.is_error:
                record("script", state="failed", issue=Issue(
                    "SCRIPT_FAILED", "execute", "error", "inspect_first",
                    "Script failed. Inspect the current state before retrying."))
            response = {"error": str(exc) or "Script failed.", "check_before_retry": True}
        return _publish(response, collector, limit)
    finally:
        _ACTIVE.reset(token)
