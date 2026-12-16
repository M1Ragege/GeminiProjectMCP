"""U04: pure interpretation of optional compiler evidence, not a Unity client.

A refresh acknowledgement or ready editor does not prove a compilation. Only
the optional, explicitly correlated completion record below can do that. A
bridge without this extension remains usable but cannot verify a build.
"""
from dataclasses import dataclass, field

from project_scopes import scope_root_key
from unity_editor import EditorIdentity


def _id(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and value.strip() == value and "\0" not in value


def _v1(value):
    return type(value) is int and value == 1


def _valid(node):
    if not isinstance(node, dict) or not isinstance(stale := node.get("staleness", {}), dict):
        return False
    return (all(node.get(key, True) is True for key in ("success", "ok", "connected", "is_connected", "isConnected"))
            and all(node.get(key, False) is False for key in ("is_error", "isError"))
            and all(src.get(k, False) is False for k in ("stale", "is_stale", "isStale") for src in (node, stale))
            and node.get("error") in (None, "", "None"))


def _complete(node):
    return (all(node.get(key, True) is True for key in ("complete", "is_complete", "isComplete"))
            and all(node.get(k, False) is False for k in ("truncated", "structured_truncated", "has_more", "hasMore"))
            and not node.get("next_cursor") and not node.get("nextCursor"))


def _tags(nodes):
    """Never select the most convenient alias or ignore conflicting provenance."""
    tags = {}
    for node in nodes:
        for key, alias in (("instance_id", "instanceId"), ("refresh_id", "refreshId"),
                           ("compilation_id", "compilationId"), ("project_root", "projectRoot")):
            for name in (key, alias):
                if name not in node:
                    continue
                value = node[name]
                if key == "project_root":
                    if not isinstance(value, str) or not value.strip() or "\0" in value:
                        return None
                    value = scope_root_key(value)
                elif not _id(value):
                    return None
                if tags.setdefault(key, value) != value:
                    return None
    return tags


def confirmed_clear(wire, value, identity: EditorIdentity) -> bool:
    """Trust an explicit clear acknowledgement only in the checked editor.

    A clear has no game payload. Accept the known status envelopes and empty
    legacy data, but do not search arbitrarily nested values for proof.
    """
    if not _valid(value) or value.get("success", value.get("ok")) is not True:
        return False
    nodes = [wire, value]
    for key in ("result", "data"):
        child = value.get(key)
        if child is None or child is True or child == []:
            continue
        if not isinstance(child, dict) or "data" in child or "result" in child:
            return False
        nodes.append(child)
    if any(not _valid(n) or not _complete(n) or not _v1(n.get("version", 1))
           or n.get("cleared", True) is not True or n.get("action", "clear") != "clear" for n in nodes):
        return False
    tags = _tags(nodes)
    return (tags is not None and tags.get("instance_id", identity.instance) == identity.instance
            and tags.get("project_root", identity.root) == identity.root
            and "refresh_id" not in tags and "compilation_id" not in tags)


@dataclass(frozen=True, slots=True)
class ConsoleSample:
    entries: list = field(default_factory=list)
    ok: bool = False
    complete: bool = False
    compilation_id: str | None = None
    instance_id: str | None = None
    refresh_id: str | None = None
    project_root: str | None = None


def parse_console(value, *, limit: int) -> ConsoleSample:
    """Validate the decoded Console envelope, not the text of arbitrary user logs."""
    if isinstance(value, list):
        value = {"data": value}
    if isinstance(value, dict) and value.keys() == {"result"}:
        value = value["result"]
    if not _valid(value) or "result" in value:
        return ConsoleSample()
    entries = value.get("data", value.get("entries"))
    if not isinstance(entries, list) or ("data" in value and "entries" in value):
        return ConsoleSample()
    total = value.get("total", len(entries))
    complete = (_complete(value) and _v1(value.get("version", 1))
                and type(total) is int and total == len(entries) <= limit
                and (len(entries) < limit or value.get("complete") is True or "total" in value))
    nodes = [value]
    tagged_entries = 0
    for entry in entries[:limit]:
        message = (entry.get("message") or entry.get("text")) if isinstance(entry, dict) else entry
        if not isinstance(message, str) or not message.strip():
            return ConsoleSample()
        if isinstance(entry, dict):
            level = entry.get("type", entry.get("level", ""))
            if "type" in entry and "level" in entry and (
                not isinstance(level, str) or not isinstance(entry["level"], str)
                or level.strip().casefold() != entry["level"].strip().casefold()
            ):
                return ConsoleSample()
            if not isinstance(level, str) or level.strip().casefold() not in (
                "", "error", "exception", "assert", "warning", "log", "info", "debug",
            ):
                complete = False
            nodes.append(entry)
            if "compilation_id" in entry or "compilationId" in entry:
                tagged_entries += 1
            if not _valid(entry) or not _complete(entry):
                complete = False
    tags = _tags(nodes)
    if tags is None:
        return ConsoleSample()
    # A single row's id cannot establish the origin of untagged siblings.
    if ("compilation_id" not in value and "compilationId" not in value
            and 0 < tagged_entries < len(entries)):
        tags.pop("compilation_id", None)
        complete = False
    return ConsoleSample(entries[:limit], True, complete, **tags)


@dataclass(frozen=True, slots=True)
class CompilerEvent:
    instance: str
    refresh_id: str
    compilation_id: str
    state: str
    project_root: str


def compiler_event(refresh, identity: EditorIdentity) -> CompilerEvent | None:
    """Accept only a v1 event for this response's refresh_id and active instance."""
    if not _valid(refresh) or refresh.get("success") is not True or not _id(identity.instance):
        return None
    data = refresh.get("data")
    if not _valid(data) or not _valid(event := data.get("compilation")):
        return None
    if (not _v1(event.get("version")) or event.get("state") not in ("passed", "failed")
            or not _id(event.get("id")) or not _id(data.get("refresh_id"))
            or event.get("refresh_id") != data["refresh_id"] or event.get("instance_id") != identity.instance):
        return None
    nodes = (refresh, data, event)
    if any(not _complete(node) or "result" in node or not _v1(node.get("version", 1)) for node in nodes):
        return None
    tags = _tags(nodes)
    if (tags is None or tags.get("project_root", identity.root) != identity.root
            or tags.get("compilation_id", event["id"]) != event["id"]
            or any(n.get("ready", data.get("ready")) is not data.get("ready") for n in nodes)):
        return None
    return CompilerEvent(identity.instance, data["refresh_id"], event["id"], event["state"], identity.root)


def assess_compile(refresh, sample: ConsoleSample, event: CompilerEvent | None, *,
                   requested: bool, cleared: bool, includes_errors: bool, error_count: int) -> tuple[dict, str | None]:
    """Caller has validated refresh acceptance, context continuity and event uniqueness."""
    data = refresh.get("data")
    ready = data.get("ready") if isinstance(data, dict) else None
    linked = event is not None and sample.compilation_id == event.compilation_id
    mismatch = (event is not None and (
        sample.instance_id not in (None, event.instance) or sample.refresh_id not in (None, event.refresh_id)
        or sample.project_root not in (None, event.project_root) or (sample.compilation_id is not None and not linked)))
    fresh = sample.ok and not mismatch and (linked or cleared)
    origin = "fresh" if fresh else "mixed" if sample.ok else "unknown"
    complete = sample.complete and (includes_errors or not requested)
    state = "unknown" if requested else "not_requested"
    issue = None
    if not sample.ok:
        issue = "UNITY_CONSOLE_UNAVAILABLE"
    elif not complete:
        issue = "UNITY_DIAGNOSTICS_INCOMPLETE"
    elif requested:
        if event is None or ready is not True:
            issue = "UNITY_COMPILE_UNVERIFIED"
        elif not fresh or (event.state == "passed") != (error_count == 0):
            issue = "UNITY_DIAGNOSTICS_INCOMPLETE"
        elif event.state == "failed":
            state, issue = "failed", "UNITY_COMPILE_FAILED"
        else:
            state = "passed"
    elif error_count:
        issue = "UNITY_CONSOLE_ERRORS"
    return dict(compile_requested=requested, compile_state=state, compile_verified=state == "passed",
                ready=ready if type(ready) is bool else None, diagnostics_ok=sample.ok,
                diagnostics_complete=complete, diagnostic_origin=origin), issue
