"""Bounded, safe ascending activity pages for a host-selected source.

Scope and generation are host-owned. A snapshot checks consistency; it is
not authority, a file reference, or a cache of prior responses.
The host handles legacy tail separately and must opt in to rendering previews.
"""

from __future__ import annotations

from collections import Counter, OrderedDict
import hashlib
import hmac
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
from threading import Lock
from typing import BinaryIO, Callable, NamedTuple

from request_trace import RetryIndex

MAX_ROWS = 1024
_ARCHIVE_MAX_ROWS = 5500  # Compact telemetry trim threshold; never a client option.
MAX_INPUT = 16 * 1024 * 1024
MAX_LINE = 512 * 1024
MAX_ID = (1 << 63) - 1
_MARK = re.compile(r"v1\.(0|[1-9][0-9]{0,18})\.[0-9a-f]{64}")

_TOOL = frozenset("""
    workspace_info list_files search_text read_file view_image create_file
    create_directory replace_text batch_replace replace_lines move_file
    delete_file notify_done run_code query_project unity_list_tools
    unity_list_resources unity_read_resource unity_call_tool unity_run_code
    unity_screenshot blender_screenshot find_folders pc_diagnostics
    request_folder_access revoke_folder_access
""".split())
_STATUS = frozenset(("ok", "error", "dry_run"))
_CATEGORY = frozenset("code read write unity blender diag system".split())
_ERROR = frozenset("""
    csharp_preflight output_too_large code_too_long ast_too_large timeout
    step_limit memory_limit io_limit read_budget_limit write_limit
    unity_call_limit blender_call_limit diag_call_limit missing_name
    missing_attribute missing_key syntax_error ambiguous_project
    unspecified_project unknown_project ambiguous_match match_not_found
    sha_mismatch read_only_blocked sandbox_blocked file_not_found
    file_too_large assertion_error type_error index_error zero_division
    value_error edit_too_large line_out_of_range invalid_path_type
    validation_error unity_error blender_error diag_error workspace_error
    unknown_error tests_timeout
""".split())
_COUNTERS = ("io_calls", "read_bytes", "search_bytes", "alloc_bytes", "steps",
             "write_ops", "unity_calls", "blender_calls", "diag_calls")


def _uint(n: object) -> bool:
    return type(n) is int and 0 <= n <= MAX_ID


def _enum(value: object, allowed: frozenset[str]) -> str:
    return value if type(value) is str and value in allowed else "unknown"


def _project(row: dict) -> dict:
    """Rebuild from validated scalars. Never copy a free-form object, key or text."""
    safe = {
        "id": row["id"],
        "tool": _enum(row.get("tool"), _TOOL),
        "status": _enum(row.get("status"), _STATUS),
        "category": _enum(row.get("category"), _CATEGORY),
    }
    if "error_code" in row:
        safe["error_code"] = _enum(row["error_code"], _ERROR)
    if type(row.get("has_writes")) is bool:
        safe["has_writes"] = row["has_writes"]
    if _uint(row.get("retry_of")) and 0 < row["retry_of"] < row["id"]:
        safe["retry_of"] = row["retry_of"]
    ms = row.get("duration_ms")
    if _uint(ms) or (type(ms) is float and math.isfinite(ms) and 0 <= ms <= MAX_ID):
        safe["duration_ms"] = ms
    stats = row.get("stats")
    if type(stats) is dict:
        counts = {k: stats[k] for k in _COUNTERS if _uint(stats.get(k))}
        if type(stats.get("dry_run")) is bool:
            counts["dry_run"] = stats["dry_run"]
        if counts:
            safe["stats"] = counts
    return safe


def _unique(pairs: list) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite")
    return value


def _strict_rows(source: BinaryIO, capture: Callable[[dict, dict], None] | None = None,
                 *, archive: bool = False) -> list[tuple[dict, bytes]]:
    """Require complete UTF-8 JSONL, in source order. Keep only safe rows + hashes."""
    max_rows = _ARCHIVE_MAX_ROWS if archive else MAX_ROWS
    rows = []
    retries = RetryIndex()
    last = total = 0
    # Recheck per-line and cumulative caps even if a file grows after stat().
    while True:
        line = source.readline(min(MAX_LINE, MAX_INPUT - total) + 1)
        if not line:
            break
        total += len(line)
        if total > MAX_INPUT or len(line) > MAX_LINE or len(rows) >= max_rows:
            raise OverflowError
        if not line.endswith(b"\n"):
            raise EOFError
        body = line.removesuffix(b"\n").removesuffix(b"\r")
        row = json.loads(body.decode("utf-8"), object_pairs_hook=_unique,
                         parse_float=_finite, parse_constant=_finite)
        if type(row) is not dict or not _uint(row.get("id")) or row["id"] <= last:
            raise ValueError("invalid or unordered ID")
        last = row["id"]
        retries.observe(row)
        safe = _project(row)
        rows.append((safe, hashlib.sha256(body).digest()))
        if capture is not None:
            capture(safe, row)
    return rows


def _failure(reason: str, *, reset: bool = False, available: bool = True, **extra) -> dict:
    return {"available": available, "reason": reason, "entries": [], "returned": 0,
            "has_more": False, "reset_required": reset, **extra}


class _SourceChanged(Exception):
    pass


class _Epoch(NamedTuple):
    identity: tuple[int, int]
    first: tuple[int, bytes] | None
    last: tuple[int, bytes] | None
    key: bytes


# No reply cache or persistent sidecar. A restart or eviction invalidates old
# continuations conservatively. Keep only two row anchors per trusted source.
_EPOCHS: OrderedDict[bytes, _Epoch] = OrderedDict()
_EPOCH_LOCK = Lock()
_MAX_SOURCES = 32


def _scope(path: Path) -> bytes:
    # The host already chose the logger using its request context. Never open a
    # location decoded from a cursor, user code, a filter, or a row's contents.
    canonical = os.path.normcase(os.path.abspath(path))
    return hashlib.sha256(os.fsencode(canonical)).digest()


def invalidate_activity_source(path: Path) -> None:
    """A clear may preserve the inode and later reuse every ID."""
    with _EPOCH_LOCK:
        _EPOCHS.pop(_scope(path), None)


def note_activity_rotation(path: Path, old_inode: int, new_inode: int) -> None:
    """Only a successful trim by the trusted writer can transfer file identity.

    The next read must still prove continuity of the anchors AND unread rows.
    Unknown replacements, including rotations in another process, fail closed.
    """
    scope = _scope(path)
    with _EPOCH_LOCK:
        previous = _EPOCHS.get(scope)
        if previous is not None and previous.identity[1] == old_inode:
            _EPOCHS[scope] = previous._replace(identity=(previous.identity[0], new_inode))


def _observe(scope: bytes, info: os.stat_result, rows: list[tuple[dict, bytes]]) -> bytes:
    identity = (info.st_dev, info.st_ino)
    first = (rows[0][0]["id"], rows[0][1]) if rows else None
    last = (rows[-1][0]["id"], rows[-1][1]) if rows else None
    with _EPOCH_LOCK:
        previous = _EPOCHS.pop(scope, None)
        continuous = previous is not None and previous.identity == identity
        if continuous and previous.first is not None:
            # The prefix can shrink after rotation, but cannot move backwards
            # or reuse its ID with new contents. The old high row must survive.
            continuous = (
                first is not None
                and (first == previous.first or first[0] > previous.first[0])
                and any((r["id"], fp) == previous.last for r, fp in rows)
            )
        key = previous.key if continuous else secrets.token_bytes(32)
        _EPOCHS[scope] = _Epoch(identity, first, last, key)
        if len(_EPOCHS) > _MAX_SOURCES:
            _EPOCHS.popitem(last=False)
        return key


def _is_reparse(info: os.stat_result) -> bool:
    flags = getattr(info, "st_file_attributes", 0) or 0
    return bool(flags & stat.FILE_ATTRIBUTE_REPARSE_POINT or getattr(info, "st_reparse_tag", 0))


def _parent_chain(path: Path) -> bytes:
    """Check each ancestor from the volume root down, before traversing it."""
    chain = hashlib.sha256()
    for directory in reversed(path.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_reparse(info) or not info.st_ino:
            raise _SourceChanged
        # Directory times and child counts change on ordinary log rotation.
        chain.update(f"{info.st_dev}:{info.st_ino};".encode("ascii"))
    return chain.digest()


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    if not stat.S_ISREG(info.st_mode) or _is_reparse(info) or info.st_nlink != 1 or not info.st_ino:
        raise _SourceChanged
    if info.st_size > MAX_INPUT:
        raise OverflowError
    # On Windows path.stat().st_ctime_ns may denote birth time while fstat()
    # reports change time. Compare ctime only between like handles below.
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            getattr(info, "st_birthtime_ns", 0))


def _read_verified_rows(path: Path, capture: Callable[[dict, dict], None] | None = None, *,
                        archive: bool = False) -> tuple[list[tuple[dict, bytes]], bytes, os.stat_result]:
    """Read a stable, bounded generation without taking the writer's lock."""
    # Keep the lexical path: resolve() would hide a junction in its ancestry.
    if ".." in path.parts or path.drive.startswith("\\"):
        raise _SourceChanged
    path = path.absolute()
    parents = _parent_chain(path)
    info = path.lstat()
    try:
        initial = _stamp(info)
        if _parent_chain(path) != parents:
            raise _SourceChanged
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if _stamp(opened) != initial or _parent_chain(path) != parents:
                raise _SourceChanged
            if capture is None and not archive:
                rows = _strict_rows(handle)
            else:
                rows = _strict_rows(handle, capture, archive=archive)
            finished = os.fstat(handle.fileno())
            if (handle.tell() != info.st_size or _stamp(finished) != initial
                    or opened.st_ctime_ns != finished.st_ctime_ns):
                raise _SourceChanged
        if _parent_chain(path) != parents or _stamp(path.lstat()) != initial:
            raise _SourceChanged
    except FileNotFoundError:
        # Once observed, a disappearing file is not an absent archive. Never
        # let an open/recheck race switch this request to another source.
        raise _SourceChanged from None
    return rows, parents, info


def _read_source(path: Path, capture: Callable[[dict, dict], None] | None = None
                 ) -> tuple[list[tuple[dict, bytes]], bytes, bytes]:
    rows, parents, info = _read_verified_rows(path, capture)
    scope = _scope(path)
    # Also bind the snapshot to the observed directories between page requests.
    return rows, scope + parents, _observe(scope, info, rows)


def read_safe_activity_page(trusted_path: Path | None, /, **options) -> dict:
    """Host-only page hook. Pass the request logger's path, never a user path.

    None means logging is disabled. No fallback to another source or to telemetry.
    The caller reserves room for its outer response before passing output_limit.
    """
    if trusted_path is not None and not isinstance(trusted_path, Path):
        raise TypeError("expected the host logger's Path or None")
    def load(capture):
        return _read_source(trusted_path, capture)

    return _page(load if trusted_path is not None else None, **options)


def safe_asc_page(
    reader: Callable[[], bytes] | None, *, scope: bytes, generation: bytes, **options,
) -> dict:
    """Pure byte-source adapter for synthetic fixtures, not a sandbox API."""
    if not all(type(v) is bytes and 1 <= len(v) <= 128 for v in (scope, generation)):
        raise ValueError("invalid internal source markers")

    def load(capture):
        raw = reader()
        if type(raw) is not bytes or len(raw) > MAX_INPUT:
            raise OverflowError
        return _strict_rows(BytesIO(raw), capture), scope, generation

    return _page(load if reader is not None else None, **options)


def _page(
    load: Callable | None, *, order: str = "asc",
    render_preview: Callable[[dict], dict] | None = None,
    limit: int = 100, after_id: int = 0, status: str = "", tool: str = "",
    category: str = "", before_id: int | None = None, high_water: int | None = None,
    snapshot: str | None = None, include_preview: bool | None = None,
    include_code: bool = False, output_limit: int = 64_000,
    on_page_start: Callable[[dict], None] | None = None,
) -> dict:
    """Page safe rows. Pass next_after_id and updated snapshot to resume.

    The snapshot also carries high_water. A user-supplied high_water alone is
    a fresh upper bound, not a verified continuation. output_limit is the host's
    remaining UTF-8 JSON budget (default separators; reserve the outer shell first).
    The optional host hook receives a verified restart position for a returned
    safe ascending page. It is not a new output field or a source selector.
    """
    if order not in ("asc", "tail") or (order == "tail" and any(
            v is not None for v in (before_id, high_water, snapshot))):
        return _failure("invalid_order")
    tail = order == "tail"
    if (type(include_code) is not bool
            or (include_preview is not None and type(include_preview) is not bool)
            or (include_code and include_preview is not True)
            or (include_preview is True and render_preview is None)):
        return _failure("invalid_preview_policy")
    if not _uint(output_limit) or not 512 <= output_limit <= 64_000:
        raise ValueError("invalid internal output budget")
    if not _uint(limit) or not 1 <= limit <= 400 or not _uint(after_id):
        return _failure("invalid_range")
    if any(v is not None and not _uint(v) for v in (before_id, high_water)):
        return _failure("invalid_range")
    if any(type(v) is not str or len(v) > 128 for v in (status, tool, category)):
        return _failure("invalid_filter")
    filters = {"status": status.strip().casefold(), "tool": tool.strip().casefold(),
               "category": category.strip().casefold()}
    if snapshot is not None:
        match = _MARK.fullmatch(snapshot) if type(snapshot) is str and len(snapshot) <= 87 else None
        if not match:
            return _failure("invalid_snapshot", reset=True)
        frozen = int(match[1])
        if not _uint(frozen) or (high_water is not None and high_water != frozen):
            return _failure("snapshot_changed", reset=True)
        high_water = frozen

    if load is None:
        return _failure("log_disabled", available=False)
    def matches(r: dict) -> bool:
        return all(not v or r[k] == v for k, v in filters.items())

    def in_range(entry_id: int) -> bool:
        return (entry_id > after_id and (before_id is None or entry_id < before_id)
                and (high_water is None or entry_id <= high_water))

    # Explicit previews only. Hold at most one output budget of encoded rows
    # from this one verified read. Never skip a large row to include a later one.
    previews: OrderedDict[int, bytes] = OrderedDict()
    retained = 0

    def capture(safe: dict, raw: dict) -> None:
        nonlocal retained
        if not tail and (len(previews) >= limit or retained > output_limit or not in_range(safe["id"])):
            return
        if not matches(safe):
            return
        encoded = json.dumps(render_preview(raw), ensure_ascii=False, allow_nan=False).encode("utf-8")
        if tail:
            while previews and (len(previews) >= limit or retained + len(encoded) > output_limit):
                retained -= len(previews.popitem(last=False)[1])
        if retained + len(encoded) > output_limit:
            if not tail:
                retained = output_limit + 1
            return
        previews[safe["id"]] = encoded
        retained += len(encoded)

    try:
        rows, scope, generation = load(capture if include_preview else None)
    except _SourceChanged:
        return _failure("source_changed", reset=True, incomplete=True)
    except OSError:
        return _failure("log_unavailable", available=False, reset=snapshot is not None,
                        incomplete=True)
    except EOFError:
        return _failure("incomplete_line", reset=True, incomplete=True)
    except OverflowError:
        return _failure("source_too_large", reset=True, incomplete=True)
    except (ValueError, RecursionError):
        return _failure("invalid_jsonl", reset=True, incomplete=True)

    first = rows[0][0]["id"] if rows else None
    latest = rows[-1][0]["id"] if rows else 0
    high = latest if high_water is None else high_water
    if tail and after_id > latest:
        after_id = 0
    if high > latest or after_id > latest:
        return _failure("source_changed", reset=True)
    if not tail and snapshot is None and first and after_id and after_id + 1 < first:
        return _failure("range_unavailable", reset=True, available_from_id=first)

    window = [(r, fp) for r, fp in rows if in_range(r["id"])]

    def mark(cursor: int) -> str:
        # Include even hidden, non-matching rows. Appends above high and drops
        # of proven consumed prefixes must not invalidate a continuation.
        header = json.dumps([scope.hex(), filters, before_id, high, cursor, bool(include_preview), include_code],
                            sort_keys=True).encode("ascii")
        tag = hmac.new(generation, header, "sha256")
        for row, fingerprint in window:
            if row["id"] > cursor:
                tag.update(fingerprint)
        return f"v1.{high}.{tag.hexdigest()}"

    if snapshot is not None and not hmac.compare_digest(snapshot, mark(after_id)):
        return _failure("snapshot_changed", reset=True)
    candidates = [r for r, _ in window if matches(r)]

    def envelope(n: int) -> dict:
        selected = candidates[-n:] if tail and n else candidates[:n]
        page = [json.loads(previews[r["id"]]) for r in selected] if include_preview else selected
        statuses = Counter(r["status"] for r in selected)
        result = {
            "available": True, "entries": page, "returned": n, "total": len(rows),
            "matched": len(candidates), "last_id": latest, "available_from_id": first,
            "available_fields": sorted({k for r in page for k in r}),
            "summary": {"returned": n, "by_tool": dict(Counter(r["tool"] for r in selected)),
                        "by_status": dict(statuses), "error_count": statuses["error"]},
        }
        if not tail:
            cursor = selected[-1]["id"] if n else after_id
            result.update(high_water=high, next_after_id=cursor, snapshot=mark(cursor),
                          has_more=n < len(candidates), reset_required=False)
        elif n < min(limit, len(candidates)):
            result["truncated"] = True
        return result

    def fits(page: dict) -> bool:
        return len(json.dumps(page, ensure_ascii=False, allow_nan=False).encode("utf-8")) <= output_limit

    def finish(page: dict) -> dict:
        if (on_page_start is not None and not tail and not include_code
                and not include_preview and page["returned"]):
            # The output mark belongs to the *end* of this page. A dropped
            # page must be reacquired from its earlier verified position.
            args = {
                "order": "asc", "limit": page["returned"], "after_id": after_id,
                "high_water": high, "snapshot": snapshot if snapshot is not None else mark(after_id),
                "include_code": False, "include_preview": False,
            }
            if before_id is not None:
                args["before_id"] = before_id
            # Nonempty pages imply every used filter matched canonical safe rows.
            args.update({key: value for key, value in filters.items() if value})
            on_page_start(args)
        return page

    # The next cursor must come from the transmitted prefix, not limit or latest.
    upper = min(limit, len(candidates))
    if include_preview and upper:
        upper = min(upper, len(previews))
        if not upper:
            return _failure("entry_too_large", entry_id=candidates[-1 if tail else 0]["id"],
                            max_bytes=output_limit, next_after_id=after_id, incomplete=True)
    result = envelope(upper)
    if fits(result):
        return finish(result)
    if not candidates:
        return _failure("output_budget_too_small", max_bytes=output_limit)
    lo, hi = 0, upper
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if fits(envelope(mid)):
            lo = mid
        else:
            hi = mid
    if not lo:
        return _failure("entry_too_large", entry_id=candidates[-1 if tail else 0]["id"],
                        max_bytes=output_limit, next_after_id=after_id, incomplete=True)
    return finish(envelope(lo))
