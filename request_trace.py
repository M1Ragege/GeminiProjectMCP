"""Server-owned request correlation and opt-in activity metrics. No I/O or dispatch.

IDs are random local pseudonyms, never credentials, RPC IDs, headers, job IDs or
identities of people/models. Only an established boundary can supply the same
ClientInstance or JobRef again. A trace is observational, not authorization.
"""

from __future__ import annotations

from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import InitVar, dataclass, field
import math
import re
import secrets
from typing import Iterable

_ORIGINS = frozenset(("external", "job", "internal", "unknown"))
_RETRIES = frozenset(("none", "explicit", "inferred", "unknown"))
_DOMAIN = frozenset(("ok", "partial", "failed", "unknown"))
_EVIDENCE = frozenset(("not_requested", "complete", "partial", "missing", "unknown"))
_TERMINAL = frozenset(("completed", "failed", "cancelled", "error"))
_JOB_STATES = _TERMINAL | {"running"}
_OPERATIONS = frozenset("""
    initialize list_tools workspace_info run_code query_project list_files read_file
    search_text view_image create_file create_directory replace_text replace_lines
    batch_replace move_file delete_file find_folders request_folder_access
    revoke_folder_access pc_diagnostics notify_done unity_run_code unity_call_tool
    unity_list_tools unity_list_resources unity_read_resource unity_screenshot
    blender_screenshot start_job job_status run_tests compile job_terminal
""".split())
_STAGES = frozenset("""
    parse channel pool connect write send receive decode protocol transport queue
    validation dispatch execution job_wait tests unity blender verification
    serialization delivery
""".split())
_CODES = frozenset("""
    relay.channel_unavailable relay.pool_timeout relay.connect_timeout relay.connect_failed
    relay.write_timeout relay.response_timeout relay.deadline_exceeded relay.transport_error
    relay.http_error relay.empty_response relay.invalid_response relay.id_mismatch
    relay.protocol_mismatch tests_timeout job_wait_expired job_dispatch_timeout
    job_unknown_or_expired insufficient_time_budget validation_error timeout
    csharp_preflight workspace_error unity_error blender_error diag_error
    read_only_blocked sandbox_blocked output_too_large
""".split())
# Different boundaries are never summed. These are actual frame/body measurements,
# not JSON character counts, headers, workspace read budgets, or total link traffic.
_WIRE = frozenset(("stdio_request_frame", "stdio_response_frame",
                   "http_request_body", "http_response_body"))
_REF = re.compile(r"[0-9a-f]{32}")


RETRY_WINDOW_SECONDS = 90.0


class RetryIndex:
    """Resolve explicit server links to local row numbers, never by adjacency."""

    def __init__(self):
        self._errors = {}

    def observe(self, row: dict) -> None:
        # Old loggers assigned this to the very next call, even on another
        # connection. Rebuild the display field from a known prior error.
        row.pop("retry_of", None)
        if row.get("event_version") != 2 or row.get("origin") != "external":
            return
        client, request = row.get("client_instance_id"), row.get("request_id")
        op = _label(row.get("operation"), _OPERATIONS)
        session, stamp, number = row.get("session_id"), row.get("ts"), row.get("id")
        if (op in ("unknown", "job_status") or type(number) is not int
                or type(session) is not str or not 0 < len(session) <= 64
                or type(stamp) not in (int, float) or not 0 < stamp < 1e12
                or any(type(ref) is not str or not _REF.fullmatch(ref) for ref in (client, request))):
            return
        job = row.get("job_ref")
        if job is not None and (type(job) is not str or not _REF.fullmatch(job)):
            return
        tool = _label(row.get("tool"), _OPERATIONS)
        if tool == "unknown":
            return
        scope = (session, client, tool, op, job)
        link = row.get("retry_link")
        if type(link) is dict and link.get("kind") == "explicit":
            target = link.get("request_id")
            previous = self._errors.get(target) if type(target) is str and target != request else None
            if previous:
                old_scope, old_id, old_stamp = previous
                if old_scope == scope and 0 < old_id < number and 0 <= stamp - old_stamp <= RETRY_WINDOW_SECONDS:
                    row["retry_of"] = old_id
        if row.get("status") == "error" or row.get("error") or row.get("unity_errors"):
            if len(self._errors) >= 512:
                self._errors.pop(next(iter(self._errors)))
            self._errors[request] = (scope, number, stamp)


def _label(value, allowed):
    return value if type(value) is str and value in allowed else "unknown"


def _id() -> str:
    return secrets.token_hex(16)


@dataclass(frozen=True, slots=True, eq=False)
class ClientInstance:
    """Create once per known relay instance. Otherwise leave the client absent."""
    value: str = field(init=False, default_factory=_id)
    # Self-reported UI hint only. Never used as a credential or a correlation key.
    display_tag: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True, eq=False)
class JobRef:
    """Keep alongside a scheduler entry, independently of its public job ID."""
    value: str = field(init=False, default_factory=_id)


@dataclass(frozen=True, slots=True)
class ModelHint:
    """Optional client declarations for the local activity feed only."""
    model: str = ""
    effort: str = ""

    def __post_init__(self):
        if type(self.model) is not str or not re.fullmatch(
                r"(?:gpt-[0-9]|astra-[0-9]|o[1-9]|gemini-[0-9]|claude-)[a-z0-9._-]{0,40}", self.model):
            object.__setattr__(self, "model", "")
        if type(self.effort) is not str or self.effort not in (
                "none", "minimal", "low", "medium", "high", "xhigh", "max"):
            object.__setattr__(self, "effort", "")


@dataclass(frozen=True, slots=True, eq=False)
class RequestTrace:
    """New roots do not inherit ambient context. Children inherit explicitly."""

    operation: str
    client: ClientInstance | None = None
    job: JobRef | None = None
    origin: str = "external"
    retry_kind: str = "none"
    retry_of: InitVar[RequestTrace | None] = None
    parent: InitVar[RequestTrace | None] = None
    model_hint: ModelHint | None = field(default=None, kw_only=True)
    request_id: str = field(init=False, default_factory=_id)
    trace_id: str = field(init=False)
    parent_request_id: str | None = field(init=False, default=None)
    retry_request_id: str | None = field(init=False, default=None)

    def __post_init__(self, retry_of, parent):
        origin = _label(self.origin, _ORIGINS)
        operation = _label(self.operation, _OPERATIONS)
        child = origin in ("job", "internal") and type(parent) is RequestTrace
        client = parent.client if child else self.client
        hint = parent.model_hint if child else self.model_hint
        object.__setattr__(self, "model_hint", hint if type(hint) is ModelHint else None)
        job = parent.job if child and self.job is None else self.job
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "operation", operation)
        object.__setattr__(self, "client", client if type(client) is ClientInstance else None)
        object.__setattr__(self, "job", job if type(job) is JobRef else None)
        object.__setattr__(self, "trace_id", parent.trace_id if child else _id())
        if child:
            object.__setattr__(self, "parent_request_id", parent.request_id)

        kind = _label(self.retry_kind, _RETRIES)
        if operation == "job_status":
            kind = "none"  # polls are new observations, not repeated execution
        elif kind in ("inferred", "explicit"):
            # The caller must already have a server-side predecessor. A coincidence
            # in time, operation, or RPC ID is never proof of an explicit retry.
            if (type(retry_of) is RequestTrace and origin == retry_of.origin == "external"
                    and self.client is not None and self.client is retry_of.client
                    and operation != "unknown" and operation == retry_of.operation
                    and self.job is retry_of.job):
                object.__setattr__(self, "retry_request_id", retry_of.request_id)
            else:
                kind = "unknown"
        elif retry_of is not None or origin == "unknown":
            kind = "unknown"
        object.__setattr__(self, "retry_kind", kind)

    def with_observation(self, operation: str, ref: JobRef) -> RequestTrace:
        """Annotate the existing external call, without allocating another request."""
        if (self.origin != "external" or self.operation != "run_code" or self.job is not None
                or type(operation) is not str or operation not in ("start_job", "job_status")
                or type(ref) is not JobRef):
            raise ValueError("Expected an external Code Mode call and a scheduler observation.")
        # dataclasses.replace would generate a new request and break existing children.
        event = copy(self)
        object.__setattr__(event, "operation", operation)
        object.__setattr__(event, "job", ref)
        object.__setattr__(event, "retry_kind", "none")
        object.__setattr__(event, "retry_request_id", None)
        return event

    def child(self, operation: str, *, origin: str = "internal",
              job: JobRef | None = None) -> RequestTrace:
        if origin not in ("job", "internal"):
            raise ValueError("Child origin must be job or internal.")
        return RequestTrace(operation, origin=origin, parent=self, job=job)


_CURRENT: ContextVar[RequestTrace | None] = ContextVar("project_files_trace", default=None)


def current() -> RequestTrace | None:
    return _CURRENT.get()


@contextmanager
def bind(trace: RequestTrace | None):
    """Bind around a boundary, including an explicitly handed-off child task."""
    token = _CURRENT.set(trace if type(trace) is RequestTrace else None)
    try:
        yield current()
    finally:
        _CURRENT.reset(token)


def _measured(values, fields, *, integers=False):
    if type(values) is not dict:
        return None
    measured = {}
    for key in fields:
        value = values.get(key)
        if type(value) is int or (not integers and type(value) is float and math.isfinite(value)):
            if 0 <= value <= (1 << 53) - 1:
                measured[key] = value
    return measured or None


def event_fields(trace: RequestTrace | None, *, failure_stage=None, error_code=None,
                 job_state=None, domain_outcome=None, evidence=None,
                 phase_ms=None, wire_bytes=None) -> dict:
    """Build fresh event fields from typed facts only, never a response or arguments.

    Pass only the collector's outcome status, finalized evidence state, and
    measurements made at their owning boundaries. Missing measurements stay null.
    """
    t = trace if type(trace) is RequestTrace else None
    return {
        "event_version": 2,
        "origin": t.origin if t else "unknown",
        "client_instance_id": t.client.value if t and t.client else None,
        "request_id": t.request_id if t else None,
        "trace_id": t.trace_id if t else None,
        "parent_request_id": t.parent_request_id if t else None,
        "job_ref": t.job.value if t and t.job else None,
        "retry_link": {"kind": t.retry_kind if t else "unknown",
                       "request_id": t.retry_request_id if t else None},
        "operation": t.operation if t else "unknown",
        "failure_stage": _label(failure_stage, _STAGES) if failure_stage is not None else None,
        "error_code": _label(error_code, _CODES) if error_code is not None else None,
        "domain_outcome": _label(domain_outcome, _DOMAIN),
        "evidence": _label(evidence, _EVIDENCE),
        "job_state": _label(job_state, _JOB_STATES) if t and t.job else None,
        "phase_ms": _measured(phase_ms, _STAGES),
        "wire_bytes": _measured(wire_bytes, _WIRE, integers=True),
    }


def event_origin(row: dict) -> str:
    """Unknown/legacy rows never become external from a tool name or session."""
    if type(row.get("event_version")) is int and row["event_version"] == 2:
        return _label(row.get("origin"), _ORIGINS)
    return "unknown"


def summarize_events(rows: Iterable[dict], *, origin="all", last_n=1000) -> dict:
    """Pure v2 extension, after the host's build/project/session/time filters.

    Input is in ascending archive order. Only the selected window contributes.
    Do not derive hard failures from domain states, or count a poll as a terminal.
    """
    if type(origin) is not str or origin not in _ORIGINS | {"all"}:
        raise ValueError("Invalid activity origin.")
    if type(last_n) is not int or not 1 <= last_n <= 5000:
        raise ValueError("Invalid activity window.")
    selected = deque((r for r in rows if type(r) is dict
                      and (origin == "all" or event_origin(r) == origin)), maxlen=last_n)
    origins, retries, outcomes, evidence, stages = (Counter() for _ in range(5))
    refs, conflicting = set(), set()
    terminals = {}
    polls = timed = measured = 0
    unlinked = False
    for row in selected:
        source = event_origin(row)
        origins[source] += 1
        if type(row.get("event_version")) is not int or row["event_version"] != 2:
            retries["unknown"] += 1
            outcomes["unknown"] += 1
            evidence["unknown"] += 1
            continue
        op = _label(row.get("operation"), _OPERATIONS)
        link = row.get("retry_link")
        kind = _label(link.get("kind"), _RETRIES) if type(link) is dict else "unknown"
        if kind in ("inferred", "explicit"):
            previous = link.get("request_id")
            # Its predecessor may be outside this window; a self-reference
            # can never be evidence of an earlier request.
            if (type(previous) is not str or not _REF.fullmatch(previous)
                    or previous == row.get("request_id")):
                kind = "unknown"
        poll = op == "job_status"
        polls += int(poll)
        retries["none" if poll else kind] += 1
        outcomes[_label(row.get("domain_outcome"), _DOMAIN)] += 1
        evidence[_label(row.get("evidence"), _EVIDENCE)] += 1
        if row.get("failure_stage") is not None:
            stages[_label(row["failure_stage"], _STAGES)] += 1
        timed += int(_measured(row.get("phase_ms"), _STAGES) is not None)
        measured += int(_measured(row.get("wire_bytes"), _WIRE, integers=True) is not None)
        ref = row.get("job_ref")
        if type(ref) is not str or not _REF.fullmatch(ref):
            unlinked |= source == "job" or op in ("start_job", "job_status")
            continue
        refs.add(ref)
        state = _label(row.get("job_state"), _JOB_STATES)
        if source == "job" and not poll and state in _TERMINAL:
            if terminals.setdefault(ref, state) != state:
                conflicting.add(ref)

    reason = None
    if conflicting:
        reason = "conflicting_terminal"
    elif unlinked:
        reason = "missing_job_ref"
    elif not refs:
        reason = "no_job_evidence"
    elif len(terminals) < len(refs):
        reason = "terminal_not_observed"

    total = len(selected)

    def fraction(n):
        return n / total if n else None

    return {
        "metrics_version": 2, "origin": origin, "origins": dict(origins),
        "coverage": {"events": total, "origin_known": fraction(total - origins["unknown"]),
                     "domain_known": fraction(total - outcomes["unknown"]),
                     "evidence_known": fraction(total - evidence["unknown"]),
                     "phase_ms_measured": fraction(timed), "wire_bytes_measured": fraction(measured)},
        "retries": dict(retries),
        "jobs": {"observed": len(refs), "polls": polls, "terminal": len(terminals) if not reason else None,
                 "reason": reason, "outcomes": dict(Counter(terminals.values())) if not reason else None},
        "domain_outcomes": dict(outcomes), "evidence": dict(evidence), "failure_stages": dict(stages),
    }
