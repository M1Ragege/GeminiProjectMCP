"""In-memory LF window indexing, collection, and response limits.

No file access or fallback version source. Callers supply an authorized
snapshot's digest and apply response bounds before charging for returned text.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import sys
from threading import Lock

MIN_WINDOW_CHARS = 512
MAX_WINDOW_CHARS = 48_000
MAX_READ_WINDOWS = 16
MAX_READ_WINDOW_LINES = 600
_LINE_STRIDE = 128
_LINE_STRIDE_RE = re.compile(rf"(?:[^\n]*\n){{{_LINE_STRIDE}}}")


class ReadWindowError(ValueError):
    def __init__(self, code: str, message: str, *, minimum_required: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.minimum_required = minimum_required


def validate_read_options(*, max_output_chars: int | None = None, if_match: str | None = None) -> None:
    """Optional preflight for callers wishing to reject invalid arguments before I/O."""
    if max_output_chars is not None and (
        not isinstance(max_output_chars, int) or isinstance(max_output_chars, bool)
        or not MIN_WINDOW_CHARS <= max_output_chars <= MAX_WINDOW_CHARS
    ):
        raise ReadWindowError(
            "invalid_budget",
            f"max_output_chars must be an integer in {MIN_WINDOW_CHARS}..{MAX_WINDOW_CHARS}.",
        )
    if if_match is not None and (
        not isinstance(if_match, str) or not re.fullmatch(r"[0-9a-f]{64}", if_match)
    ):
        raise ReadWindowError("invalid_value", "if_match must be a lowercase SHA-256 digest.")


def _size(value: dict) -> int:
    # Match _Sandbox.execute, including JSON separators, escaping and metadata.
    return len(json.dumps(value, ensure_ascii=False))


def bound_read_window(
    window: dict,
    *,
    start_column: int = 1,
    max_output_chars: int | None = None,
    if_match: str | None = None,
) -> dict:
    """Fit one window, preferring whole lines. Never emit a zero-progress page.

    Pass the original 1-based column, not the window's next_column. The window
    already has its resolved (positive) start_line, even for a negative request.
    'truncated' concerns this budget only; next_line is the continuation signal.
    """
    validate_read_options(max_output_chars=max_output_chars, if_match=if_match)
    if if_match is not None:
        actual = window.get("sha256")
        if actual is None:
            raise ReadWindowError("version_unavailable", "This read has no SHA-256 digest.")
        if actual != if_match:
            raise ReadWindowError("version_mismatch", "The file changed; restart the read.")
    if max_output_chars is None:
        return window
    if not isinstance(start_column, int) or isinstance(start_column, bool) or start_column < 1:
        raise ReadWindowError("invalid_value", "start_column must be a positive integer.")

    full = {**window, "truncated": False}
    full.setdefault("next_column", 1 if window["next_line"] is not None else None)
    minimum = _size(full)
    if minimum <= max_output_chars:
        return full

    text = window["text"]
    start = window["start_line"]
    trimmed = {**window, "truncated": True, "truncated_reason": "output_budget"}
    # Only LF is a delimiter, including when the source was UTF-16 or CRLF.
    # The entire text was checked above with its original continuation.
    ends = [m.end() for m in re.finditer("\n", text) if m.end() < len(text)]

    def whole(lines: int) -> dict:
        return {
            **trimmed, "text": text[:ends[lines - 1]], "end_line": start + lines - 1,
            "next_line": start + lines, "next_column": 1,
        }

    def partial(chars: int) -> dict:
        return {
            **trimmed, "text": text[:chars], "end_line": start,
            "next_line": start, "next_column": start_column + chars,
        }

    def largest(count: int, build: Callable[[int], dict]) -> dict | None:
        # Sizes are monotone *within* each group. Crossing LF can reset column
        # digits, and the untrimmed case has different fields. Search separately.
        nonlocal minimum
        lo, hi = 1, count
        best = None
        while lo <= hi:
            mid = (lo + hi) // 2
            page = build(mid)
            size = _size(page)
            minimum = min(minimum, size)
            if size <= max_output_chars:
                best = page
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    page = largest(len(ends), whole)
    if page is None:
        first = ends[0] if ends else len(text)
        page = largest(min(first - 1, max_output_chars), partial)
    if page is None:
        # Both failed searches probed their smallest non-empty prefix, if any.
        raise ReadWindowError(
            "budget_too_small", f"Window needs at least {minimum} serialized characters.",
            minimum_required=minimum,
        )
    return page


def normalize_read_ranges(ranges) -> list[tuple[int, int, int]]:
    """Accept an ordered batch; each item is (start, count, column) or a dict."""
    if not isinstance(ranges, (list, tuple)) or not 1 <= len(ranges) <= MAX_READ_WINDOWS:
        raise ReadWindowError("invalid_ranges", f"Specify 1..{MAX_READ_WINDOWS} read ranges.")
    out = []
    for item in ranges:
        if isinstance(item, dict) and set(item).issubset({"start_line", "line_count", "start_column"}):
            start = item.get("start_line", 1)
            count = item.get("line_count", 120)
            column = item.get("start_column", 1)
        elif isinstance(item, (list, tuple)) and len(item) == 3:
            start, count, column = item
        else:
            raise ReadWindowError("invalid_ranges", "Each range needs start_line, line_count, and start_column.")
        if (not isinstance(start, int) or isinstance(start, bool) or start == 0
                or not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= MAX_READ_WINDOW_LINES
                or not isinstance(column, int) or isinstance(column, bool) or column < 1):
            raise ReadWindowError(
                "invalid_ranges",
                f"Use nonzero integer start_line, 1..{MAX_READ_WINDOW_LINES} line_count and positive start_column.",
            )
        out.append((start, count, column))
    return out


def bound_read_windows(pages, ranges, *, input_bytes: int, max_output_chars: int = MAX_WINDOW_CHARS,
                       if_match: str | None = None) -> dict:
    """Fit all ordered page objects within one JSON budget, retaining their cursors."""
    validate_read_options(max_output_chars=max_output_chars, if_match=if_match)
    if max_output_chars is None:
        raise ReadWindowError("invalid_budget", "read_windows requires an explicit numeric output budget.")
    count = len(pages)
    if count != len(ranges) or not 1 <= count <= MAX_READ_WINDOWS:
        raise ReadWindowError("invalid_ranges", "Page/range counts differ.")
    output = {"windows": [], "input_bytes": input_bytes}
    framing = _size(output) + 2 * (count - 1)  # ", " between JSON array items.
    remaining = max_output_chars - framing
    minimum = framing + count * MIN_WINDOW_CHARS
    if max_output_chars < minimum:
        raise ReadWindowError("budget_too_small", f"These ranges need a budget of at least {minimum}.",
                              minimum_required=minimum)
    for i, (page, (_, _, column)) in enumerate(zip(pages, ranges)):
        budget = remaining // (count - i)
        bounded = bound_read_window(page, start_column=column, max_output_chars=budget, if_match=if_match)
        output["windows"].append(bounded)
        remaining -= _size(bounded)
    return output


@dataclass(frozen=True, slots=True)
class IndexedReadText:
    """Immutable normalized text with one checkpoint per 128 lines."""

    text: str
    starts: tuple[int, ...]
    total_lines: int

    @classmethod
    def build(cls, value: str) -> IndexedReadText:
        text = value.replace("\r\n", "\n").replace("\r", "\n")
        total = text.count("\n") + int(bool(text) and not text.endswith("\n"))
        marks = [0]
        offset = 0
        for _ in range(_LINE_STRIDE, total, _LINE_STRIDE):
            # A complete stride is guaranteed by the preceding line count; use
            # match, not search, so a long final line is never repeatedly scanned.
            match = _LINE_STRIDE_RE.match(text, offset)
            assert match is not None
            offset = match.end()
            marks.append(offset)
        return cls(text, tuple(marks), total)

    def lines(self, start: int, count: int):
        if start > self.total_lines or count < 1:
            return
        bucket, skip = divmod(start - 1, _LINE_STRIDE)
        offset = self.starts[bucket]
        for _ in range(skip):
            offset = self.text.index("\n", offset) + 1
        for _ in range(min(count, self.total_lines - start + 1)):
            end = self.text.find("\n", offset)
            if end < 0:
                yield self.text[offset:]
                return
            end += 1
            yield self.text[offset:end]
            offset = end

    def byte_weight(self) -> int:
        return sys.getsizeof(self) + sys.getsizeof(self.text) + sys.getsizeof(self.starts) + sum(
            sys.getsizeof(offset) for offset in self.starts
        )


class ReadLineIndexCache:
    """Bounded, process-wide LRU for immutable snapshots keyed by their actual SHA."""

    def __init__(self, max_bytes: int = 16 * 1024 * 1024, max_entries: int = 16):
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._lock = Lock()
        self._entries: OrderedDict[str, tuple[IndexedReadText, int]] = OrderedDict()
        self._weight = 0

    def for_snapshot(self, digest: str, load_text: Callable[[], str]) -> IndexedReadText:
        with self._lock:
            known = self._entries.get(digest)
            if known is not None:
                self._entries.move_to_end(digest)
                return known[0]
        index = IndexedReadText.build(load_text())
        # Account for strings, offsets, the key and small LRU bookkeeping. Reuse
        # only after the caller has re-opened, authorized, and hashed its snapshot.
        weight = index.byte_weight() + sys.getsizeof(digest) + 256
        if weight > self._max_bytes or self._max_entries < 1:
            return index
        with self._lock:
            known = self._entries.get(digest)
            if known is not None:
                self._entries.move_to_end(digest)
                return known[0]
            while self._entries and (self._weight + weight > self._max_bytes
                                     or len(self._entries) >= self._max_entries):
                _, (_, removed) = self._entries.popitem(last=False)
                self._weight -= removed
            self._entries[digest] = (index, weight)
            self._weight += weight
        return index


@dataclass(frozen=True, slots=True)
class VerifiedLineBlock:
    digest: bytes
    lines: int
    decoder_state: tuple[bytes, int] | None
    carry: str | None

    def byte_weight(self) -> int:
        return (sys.getsizeof(self) + sys.getsizeof(self.digest) + sys.getsizeof(self.decoder_state)
                + (sum(sys.getsizeof(part) for part in self.decoder_state) if self.decoder_state else 0)
                + sys.getsizeof(self.carry) + 16)


class VerifiedLineScan:
    """Use a cached state only for a contiguous prefix verified from current raw bytes."""

    _MAX_BLOCKS = 512
    _MAX_CARRY_CHARS = 256

    def __init__(self, candidate: tuple[VerifiedLineBlock, ...] = ()):
        self._candidate = candidate
        self.blocks: list[VerifiedLineBlock] = []
        self.overflow = False

    def verify(self, chunk: bytes) -> tuple[bytes | None, VerifiedLineBlock | None]:
        offset = len(self.blocks)
        if offset >= self._MAX_BLOCKS:
            self.overflow = True
            self._candidate = ()
            return None, None
        digest = sha256(chunk).digest()
        if offset < len(self._candidate):
            previous = self._candidate[offset]
            if previous.digest == digest:
                return digest, previous
            # An unchanged later chunk may inherit different UTF or newline
            # state. Never reuse any downstream state after the first mismatch.
            self._candidate = ()
        return digest, None

    def record(self, digest: bytes | None, lines: int, decoder_state: tuple[bytes, int], carry: str) -> None:
        if digest is None:
            return
        if len(carry) > self._MAX_CARRY_CHARS:
            decoder_state, carry = None, None
        self.blocks.append(VerifiedLineBlock(digest, lines, decoder_state, carry))


class VerifiedLargeLineCache:
    """Bounded LRU of untrusted hints; only VerifiedLineScan can reuse a state."""

    def __init__(self, max_bytes: int = 2 * 1024 * 1024, max_entries: int = 16, max_recent: int = 32):
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._max_recent = max_recent
        self._lock = Lock()
        self._entries: OrderedDict[tuple[str, str, int], tuple[tuple[VerifiedLineBlock, ...], int]] = OrderedDict()
        self._recent: OrderedDict[tuple[str, str, int], None] = OrderedDict()
        self._weight = 0

    def start(self, key: tuple[str, str, int]) -> VerifiedLineScan | None:
        if self._max_entries < 1 or self._max_bytes < 1 or self._max_recent < 1 or len(key[0]) > 2048:
            return None
        with self._lock:
            seen = key in self._recent
            self._recent[key] = None
            self._recent.move_to_end(key)
            if len(self._recent) > self._max_recent:
                self._recent.popitem(last=False)
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            elif not seen:
                # Location alone may admit future hashing, never reuse data.
                # One-off reads run the original decoder without any hashing.
                return None
        # The immutable tuple is private to readers even after cache eviction.
        return VerifiedLineScan(entry[0] if entry is not None else ())

    def commit(self, key: tuple[str, str, int], scan: VerifiedLineScan) -> None:
        if scan.overflow or not scan.blocks or self._max_entries < 1:
            return
        blocks = tuple(scan.blocks)
        weight = (sys.getsizeof(key) + sum(sys.getsizeof(part) for part in key)
                  + sys.getsizeof(blocks) + sum(block.byte_weight() for block in blocks) + 256)
        if weight > self._max_bytes:
            return
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._weight -= old[1]
            while self._entries and (self._weight + weight > self._max_bytes
                                     or len(self._entries) >= self._max_entries):
                _, (_, removed) = self._entries.popitem(last=False)
                self._weight -= removed
            self._entries[key] = (blocks, weight)
            self._weight += weight


class ReadWindowBuffer:
    """Collect only visible characters from available complete source lines."""

    __slots__ = ("start", "count", "column", "limit", "end", "size", "chunks", "next_column", "done")

    def __init__(self, start: int, count: int, column: int, limit: int):
        self.start = start
        self.count = count
        self.column = column
        self.limit = limit
        self.end = start - 1
        self.size = 0
        self.chunks: list[str] = []
        self.next_column = 1
        self.done = count < 1

    def add(self, line: str) -> None:
        if self.done:
            return
        first = self.end < self.start
        column = self.column if first else 1
        if first and column != 1 and column > len(line):
            raise ReadWindowError("invalid_column", "The starting column is beyond the end of the line.")
        offset = column - 1
        length = len(line) - offset
        if length > self.limit - self.size:
            if first:
                self.chunks.append(line[offset:offset + self.limit])
                self.end = self.start
                self.next_column = column + self.limit
            self.done = True
            return
        self.chunks.append(line[offset:])
        self.size += length
        self.end += 1
        self.done = self.end >= self.start + self.count - 1

    def add_block(self, parts: list[str], block_start: int, block_end: int) -> None:
        first = max(self.end + 1, self.start, block_start)
        last = min(self.start + self.count - 1, block_end)
        for number in range(first, last + 1):
            if self.done:
                break
            index = number - block_start
            self.add(parts[index] + ("\n" if index + 1 < len(parts) else ""))

    def finish(self, path: str, total_lines: int, *, sha256: str | None,
               read_only_large: bool = False, file_bytes: int | None = None) -> dict:
        if self.start > max(1, total_lines):
            result = {"path": path, "sha256": sha256, "start_line": self.start, "end_line": total_lines,
                      "total_lines": total_lines, "next_line": None, "eof": True, "text": ""}
        else:
            if self.end < self.start and self.column != 1:
                raise ReadWindowError("invalid_column", "The starting column is beyond the end of the line.")
            result = {"path": path, "sha256": sha256, "start_line": self.start, "end_line": self.end,
                      "total_lines": total_lines,
                      "next_line": (self.end if self.next_column > 1 else
                                    self.end + 1 if self.end < total_lines else None),
                      "text": "".join(self.chunks)}
            if self.next_column > 1:
                result["next_column"] = self.next_column
        if read_only_large:
            result["read_only_large"] = True
            if file_bytes is not None:
                result["bytes"] = file_bytes
        return result
