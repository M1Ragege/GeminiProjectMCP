"""Unity GUID and YAML reference index with optional Rust/PyO3 (_mcp_fastcore) backend."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import hashlib
from itertools import islice
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any, Callable

from project_scopes import EMPTY_SCOPE, ProjectScope


_META_PROBE_BYTES = 2048
_BINARY_PROBE_BYTES = 4096
_MAX_YAML_FILE_BYTES = 512 * 1024 * 1024
_VERIFY_MAX_BYTES = 64 * 1024 * 1024
_VERIFY_MAX_YAML_BYTES = 32 * 1024 * 1024
_VERIFY_MAX_ENTRIES = 100_000
_VERIFY_MAX_REFS = 100_000
_VERIFY_MAX_SECONDS = 12.0
_VERIFY_CHUNK_BYTES = 256 * 1024
_TARGETED_MAX_PATHS = 32
_TARGETED_MAX_SECONDS = 3.0
_TARGETED_MAX_BYTES = _TARGETED_MAX_PATHS * _META_PROBE_BYTES


class UnityVerificationError(RuntimeError):
    """No verified result exists; reason is stable and does not disclose paths."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"Unity index content verification unavailable ({reason}).")


_SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".vs",
    ".idea",
    ".venv",
    ".mcp_trash",
    "venv",
    "__pycache__",
    "node_modules",
    "library",
    "temp",
    "obj",
    "logs",
    "usersettings",
    "builds",
    "build",
    "dist",
    "target",
    ".live-test",
})

_YAML_EXTENSIONS = frozenset({
    ".prefab",
    ".unity",
    ".asset",
    ".mat",
    ".controller",
    ".overridecontroller",
    ".anim",
    ".playable",
    ".lighting",
    ".mask",
    ".terrainlayer",
    ".guiskin",
    ".fontsettings",
    ".mixer",
    ".rendertexture",
    ".preset",
    ".spriteatlas",
    ".spriteatlasv2",
    ".physicmaterial",
    ".physicsmaterial2d",
    ".flare",
    ".cubemap",
    ".signal",
})

_GUID_HEX_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_META_GUID_RE = re.compile(rb"(?:^|[\r\n])guid:[ \t]*([0-9a-fA-F]{32})(?=[ \t\r\n]|$)")
_DOC_HEADER_RE = re.compile(rb"^--- !u!(\d+)\s+&(-?\d+)")
_INLINE_FILE_ID_RE = re.compile(rb"fileID:[ \t]*(-?\d+)")
_INLINE_GUID_RE = re.compile(rb"guid:[ \t]*([0-9a-fA-F]{32})(?=[,}\s]|$)")

_BACKEND_LOCK = threading.Lock()
_BACKEND_CACHE: tuple[str, Any | None, str | None] | None = None


def _backend_mode() -> str:
    raw = (os.environ.get("MCP_UNITY_INDEX_BACKEND") or "auto").strip().casefold()
    if raw in ("python", "py", "fallback", "off", "false", "0"):
        return "python"
    if raw in ("rust", "native", "fastcore", "on", "true", "1"):
        return "rust"
    return "auto"


def reset_unity_index_backend_cache() -> None:
    """Reset cached native _mcp_fastcore module probe (mainly for tests)."""
    global _BACKEND_CACHE
    with _BACKEND_LOCK:
        _BACKEND_CACHE = None


def _get_native_fastcore() -> tuple[Any | None, str | None]:
    global _BACKEND_CACHE
    mode = _backend_mode()
    if mode == "python":
        return None, None
    with _BACKEND_LOCK:
        if _BACKEND_CACHE is not None and _BACKEND_CACHE[0] == mode:
            return _BACKEND_CACHE[1], _BACKEND_CACHE[2]
    mod: Any | None = None
    ver: str | None = None
    try:
        import _mcp_fastcore  # type: ignore[import-not-found]

        if hasattr(_mcp_fastcore, "UnityIndex"):
            mod = _mcp_fastcore
            ver = str(getattr(_mcp_fastcore, "__version__", "") or "") or None
    except Exception:
        mod = None
        ver = None
    with _BACKEND_LOCK:
        _BACKEND_CACHE = (mode, mod, ver)
    return mod, ver


def unity_index_backend_info() -> dict[str, Any]:
    """Return active Unity GUID/reference index backend diagnostics."""
    mode = _backend_mode()
    mod, ver = _get_native_fastcore()
    rust_cls = getattr(mod, "UnityIndex", None) if mod is not None else None
    return {
        "backend": "rust" if mod is not None else "python",
        "mode": mode,
        "rust_available": mod is not None,
        "native_batch_resolve": bool(rust_cls is not None and hasattr(rust_cls, "resolve_guids")),
        "version": ver,
    }


def normalize_guid(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    clean = raw.strip()
    if not _GUID_HEX_RE.match(clean):
        return None
    return clean.lower()


def is_builtin_unity_guid(guid: str) -> bool:
    return len(guid) == 32 and guid.startswith("0000000000000000")


def builtin_guid_label(guid: str) -> str | None:
    if not is_builtin_unity_guid(guid):
        return None
    tag = guid[16:18]
    if tag == "00":
        return "unity_null_guid"
    if tag == "d0":
        return "Library/unity editor resources"
    if tag == "e0":
        return "Resources/unity_builtin_extra"
    if tag == "f0":
        return "Library/unity default resources"
    return "unity_builtin_resource"


def _classify_asset_kind(asset_path: str, is_folder: bool) -> str:
    if is_folder:
        return "folder"
    _, ext = os.path.splitext(asset_path)
    ext = ext.casefold()
    if ext in (".cs", ".asmdef", ".asmref"):
        return "script"
    if ext == ".prefab":
        return "prefab"
    if ext == ".unity":
        return "scene"
    if ext == ".mat":
        return "material"
    if ext in (".shader", ".shadergraph", ".shadersubgraph", ".hlsl", ".cginc", ".compute"):
        return "shader"
    if ext in (".png", ".jpg", ".jpeg", ".tga", ".psd", ".webp", ".exr", ".hdr", ".bmp", ".gif", ".tif", ".tiff"):
        return "texture"
    if ext in (".fbx", ".obj", ".glb", ".gltf", ".blend", ".dae"):
        return "model"
    if ext in (".anim", ".controller", ".overridecontroller", ".mask", ".playable"):
        return "animation"
    if ext in (".wav", ".mp3", ".ogg", ".aiff", ".flac", ".mixer"):
        return "audio"
    if ext in (".ttf", ".otf", ".fontsettings"):
        return "font"
    if ext in (".asset", ".lighting", ".rendertexture", ".preset", ".spriteatlas", ".spriteatlasv2", ".terrainlayer"):
        return "asset"
    return "other"


def _normalize_query_path(raw: str) -> str:
    s = (raw or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = s.strip("/")
    if s.casefold().endswith(".meta"):
        s = s[:-5]
    return s


def _extract_m_name(trimmed: bytes) -> str | None:
    rest = trimmed[7:].decode("utf-8", errors="replace").strip()
    if not rest:
        return None
    if len(rest) >= 2 and ((rest[0] == '"' and rest[-1] == '"') or (rest[0] == "'" and rest[-1] == "'")):
        rest = rest[1:-1]
    return rest or None


@dataclass(frozen=True)
class _AssetEntry:
    guid: str
    path: str
    meta_path: str
    kind: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "guid": self.guid,
            "path": self.path,
            "meta_path": self.meta_path,
            "kind": self.kind,
            "builtin": False,
        }


@dataclass(frozen=True)
class _RawFileRef:
    target_guid: str
    line: int
    class_id: int
    doc_file_id: int
    ref_file_id: int
    owner_name: str


_PROOF_YAML_LINES = re.compile(rb"([^\r\n]*)(?:\r\n|\n|\r|$)")


def _verified_lines(data: bytes, checkpoint):
    # bytes.splitlines semantics without allocating a list of every line.
    for number, match in enumerate(_PROOF_YAML_LINES.finditer(data), 1):
        if match.start() == len(data):
            break
        if (number & 1023) == 0:
            checkpoint()
        yield number, match.group(1)


def scan_unity_yaml_bytes(
    data: bytes, *, checkpoint: Callable[[], None] | None = None, max_refs: int | None = None,
) -> list[_RawFileRef]:
    """Single-pass byte scanner for Unity YAML files with GameObject owner_name resolution."""
    if not data:
        return []
    if b"\x00" in data[:_BINARY_PROBE_BYTES]:
        return []

    go_names: dict[int, str] = {}
    pending: list[tuple[str, int, int, int, int, str, int]] = []

    cur_class_id = 0
    cur_doc_file_id = 0
    cur_doc_name = ""
    cur_owner_go_id = 0

    lines = (
        enumerate(data.splitlines(), 1) if checkpoint is None
        else _verified_lines(data, checkpoint)
    )
    for line_no, raw_line in lines:
        if raw_line.startswith(b"--- !u!"):
            m_hdr = _DOC_HEADER_RE.match(raw_line)
            if m_hdr:
                cur_class_id = int(m_hdr.group(1))
                cur_doc_file_id = int(m_hdr.group(2))
                cur_doc_name = ""
                cur_owner_go_id = 0
            continue

        trimmed = raw_line.lstrip(b" \t")
        if not trimmed:
            continue

        if trimmed.startswith(b"m_Name:"):
            name = _extract_m_name(trimmed)
            if name:
                if cur_class_id == 1 and cur_doc_file_id != 0:
                    go_names[cur_doc_file_id] = name
                if not cur_doc_name:
                    cur_doc_name = name
            continue

        if trimmed.startswith(b"m_GameObject:"):
            m_go = _INLINE_FILE_ID_RE.search(trimmed)
            if m_go:
                gid = int(m_go.group(1))
                if gid != 0:
                    cur_owner_go_id = gid
            continue

        if b"guid:" in trimmed:
            m_fid = _INLINE_FILE_ID_RE.search(trimmed)
            ref_file_id = int(m_fid.group(1)) if m_fid else 0
            for m_g in _INLINE_GUID_RE.finditer(trimmed):
                if max_refs is not None and len(pending) >= max_refs:
                    raise UnityVerificationError("reference_limit")
                g_hex = m_g.group(1).decode("ascii").lower()
                pending.append((
                    g_hex,
                    line_no,
                    cur_class_id,
                    cur_doc_file_id,
                    ref_file_id,
                    cur_doc_name,
                    cur_owner_go_id,
                ))

    out: list[_RawFileRef] = []
    for target_guid, line_no, class_id, doc_file_id, ref_file_id, doc_name, owner_go_id in pending:
        owner_name = go_names.get(owner_go_id, doc_name) if owner_go_id != 0 else doc_name
        out.append(_RawFileRef(
            target_guid=target_guid,
            line=line_no,
            class_id=class_id,
            doc_file_id=doc_file_id,
            ref_file_id=ref_file_id,
            owner_name=owner_name,
        ))
    return out


# Include the change/creation stamp and file identity when available. In
# particular, an atomic replacement may preserve both mtime and byte length.
_FileStamp = tuple[int, int, int, int]


def _file_stamp(st: os.stat_result) -> _FileStamp:
    change = getattr(st, "st_birthtime_ns", None) if os.name == "nt" else None
    return st.st_mtime_ns, st.st_size, st.st_ctime_ns if change is None else change, st.st_ino


def _parse_meta_prefix(buf: bytes) -> tuple[str, bool] | None:
    match = _META_GUID_RE.search(buf)
    if match is None:
        return None
    return match.group(1).decode("ascii").lower(), b"folderAsset: yes" in buf


class _PythonUnityIndex:
    """Pure-Python incremental Unity GUID & YAML reference index (schema-identical to Rust backend)."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve(strict=True)
        self._lock = threading.Lock()
        self._guid_to_asset: dict[str, _AssetEntry] = {}
        self._path_to_guid: dict[str, str] = {}
        self._path_lower_to_guid: dict[str, str] = {}
        self._meta_stamps: dict[str, tuple[_FileStamp, str | None]] = {}
        self._yaml_stamps: dict[str, _FileStamp] = {}
        self._file_refs: dict[str, list[_RawFileRef]] = {}
        self._reverse_refs: dict[str, list[dict[str, Any]]] = {}
        self._total_refs = 0

    def _scan_roots(self) -> list[Path]:
        assets = self.root / "Assets"
        if assets.is_dir():
            roots = [assets]
            packages = self.root / "Packages"
            if packages.is_dir():
                roots.append(packages)
            return roots
        return [self.root]

    @staticmethod
    def _parse_meta(abs_path: Path) -> tuple[str, bool] | None:
        try:
            with open(abs_path, "rb") as fh:
                buf = fh.read(_META_PROBE_BYTES)
        except OSError:
            return None
        return _parse_meta_prefix(buf)

    def _refresh_locked(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        seen_meta: set[str] = set()
        seen_yaml: set[str] = set()
        changed_meta: list[tuple[str, Path, _FileStamp]] = []
        changed_yaml: list[tuple[str, Path, _FileStamp]] = []

        # Keep checking every candidate on every pass: a directory timestamp
        # alone cannot tell us that an existing asset changed in place.
        for sroot in self._scan_roots():
            root_prefix = "" if sroot == self.root else sroot.relative_to(self.root).as_posix() + "/"
            stack = [(str(sroot), root_prefix)]
            while stack:
                cur, prefix = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            name = entry.name
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    if name.casefold() not in _SKIP_DIRS:
                                        stack.append((entry.path, prefix + name.replace("\\", "/") + "/"))
                                    continue
                                if not entry.is_file(follow_symlinks=False):
                                    continue
                                low = name.casefold()
                                is_meta = low.endswith(".meta")
                                if not is_meta:
                                    _, ext = os.path.splitext(low)
                                    if ext not in _YAML_EXTENSIONS:
                                        continue
                                st = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            rel = prefix + name.replace("\\", "/")
                            stamp = _file_stamp(st)
                            if is_meta:
                                seen_meta.add(rel)
                                prev = self._meta_stamps.get(rel)
                                if prev is None or prev[0] != stamp:
                                    changed_meta.append((rel, Path(entry.path), stamp))
                            else:
                                seen_yaml.add(rel)
                                prev_y = self._yaml_stamps.get(rel)
                                if prev_y != stamp:
                                    changed_yaml.append((rel, Path(entry.path), stamp))
                except OSError:
                    continue

        walked = time.perf_counter()

        def _release_meta_guid(meta_rel_path: str, old_guid: str) -> None:
            asset_path = meta_rel_path[:-5] if meta_rel_path.casefold().endswith(".meta") else meta_rel_path
            if self._path_to_guid.get(asset_path) == old_guid:
                self._path_to_guid.pop(asset_path, None)
            if self._path_lower_to_guid.get(asset_path.casefold()) == old_guid:
                self._path_lower_to_guid.pop(asset_path.casefold(), None)
            cur_entry = self._guid_to_asset.get(old_guid)
            if cur_entry is None or cur_entry.meta_path != meta_rel_path:
                return
            self._guid_to_asset.pop(old_guid, None)
            # If another surviving .meta shares old_guid, promote it so references stay resolved.
            for cand_meta, (_, cand_guid) in self._meta_stamps.items():
                if cand_guid == old_guid and cand_meta != meta_rel_path:
                    cand_abs = self.root / Path(cand_meta)
                    parsed_dup = self._parse_meta(cand_abs)
                    is_dup_folder = parsed_dup[1] if parsed_dup is not None else False
                    cand_asset = cand_meta[:-5] if cand_meta.casefold().endswith(".meta") else cand_meta
                    self._guid_to_asset[old_guid] = _AssetEntry(
                        guid=old_guid,
                        path=cand_asset,
                        meta_path=cand_meta,
                        kind=_classify_asset_kind(cand_asset, is_dup_folder),
                    )
                    self._path_to_guid[cand_asset] = old_guid
                    self._path_lower_to_guid[cand_asset.casefold()] = old_guid
                    break

        removed_files = 0
        for rel in [k for k in self._meta_stamps if k not in seen_meta]:
            removed_files += 1
            _, old_guid = self._meta_stamps.pop(rel)
            if old_guid:
                _release_meta_guid(rel, old_guid)

        updates: dict[str, tuple[_FileStamp | None, list[_RawFileRef]]] = {
            rel: (None, []) for rel in self._yaml_stamps if rel not in seen_yaml
        }
        removed_files += len(updates)

        for meta_rel, abs_path, stamp in changed_meta:
            prev = self._meta_stamps.get(meta_rel)
            parsed = self._parse_meta(abs_path)
            # Rewriting import settings often leaves the GUID unchanged. Do
            # not search the entire metadata table for a duplicate in that case.
            if prev and prev[1] and (parsed is None or parsed[0] != prev[1]):
                self._meta_stamps[meta_rel] = (prev[0], None)
                _release_meta_guid(meta_rel, prev[1])
            if parsed is not None:
                guid, is_folder = parsed
                asset_path = meta_rel[:-5] if meta_rel.casefold().endswith(".meta") else meta_rel
                entry = _AssetEntry(
                    guid=guid,
                    path=asset_path,
                    meta_path=meta_rel,
                    kind=_classify_asset_kind(asset_path, is_folder),
                )
                self._guid_to_asset[guid] = entry
                self._path_to_guid[asset_path] = guid
                self._path_lower_to_guid[asset_path.casefold()] = guid
                self._meta_stamps[meta_rel] = (stamp, guid)
            else:
                self._meta_stamps[meta_rel] = (stamp, None)

        for yaml_rel, abs_path, stamp in changed_yaml:
            refs: list[_RawFileRef] = []
            if 0 < stamp[1] <= _MAX_YAML_FILE_BYTES:
                try:
                    raw = abs_path.read_bytes()
                    refs = scan_unity_yaml_bytes(raw)
                except OSError:
                    refs = []
            updates[yaml_rel] = (stamp, refs)

        parsed_at = time.perf_counter()
        updated_guids = self._apply_yaml_updates_locked(updates)
        done = time.perf_counter()
        return {
            "backend": "python",
            "indexed_assets": len(self._guid_to_asset),
            "indexed_yaml_files": len(self._yaml_stamps),
            "total_refs": self._total_refs,
            "scanned_meta": len(changed_meta),
            "scanned_yaml": len(changed_yaml),
            "removed_files": removed_files,
            "duration_ms": round((done - t0) * 1000.0, 2),
            "walk_ms": round((walked - t0) * 1000.0, 2),
            "parse_ms": round((parsed_at - walked) * 1000.0, 2),
            "reverse_ms": round((done - parsed_at) * 1000.0, 2),
            "updated_reverse_guids": updated_guids,
        }

    def _apply_yaml_updates_locked(
        self, updates: dict[str, tuple[_FileStamp | None, list[_RawFileRef]]],
    ) -> int:
        """Replace postings for affected GUIDs only; retain source/line order."""
        dirty: set[str] = set()
        additions: dict[str, list[dict[str, Any]]] = {}
        for source_path in sorted(updates):
            stamp, refs = updates[source_path]
            old = self._file_refs.get(source_path, [])
            if stamp is None:
                self._yaml_stamps.pop(source_path, None)
                self._file_refs.pop(source_path, None)
            else:
                self._yaml_stamps[source_path] = stamp
                self._file_refs[source_path] = refs
            if old == refs:
                continue
            dirty.add(source_path)
            self._total_refs += len(refs) - len(old)
            for previous in old:
                additions.setdefault(previous.target_guid, [])
            for r in refs:
                additions.setdefault(r.target_guid, []).append({
                    "source_path": source_path,
                    "line": r.line,
                    "class_id": r.class_id,
                    "doc_file_id": r.doc_file_id,
                    "ref_file_id": r.ref_file_id,
                    "owner_name": r.owner_name,
                })
        for guid, rows in additions.items():
            previous_rows = self._reverse_refs.get(guid)
            if previous_rows:
                kept = [row for row in previous_rows if row["source_path"] not in dirty]
                if kept and rows:
                    rows.extend(kept)
                    rows.sort(key=lambda row: row["source_path"])
                elif kept:
                    rows = kept
            if rows:
                self._reverse_refs[guid] = rows
            else:
                self._reverse_refs.pop(guid, None)
        return len(additions)

    def refresh(self) -> dict[str, Any]:
        with self._lock:
            return self._refresh_locked()

    def _resolve_guid_unlocked(self, guid: str) -> dict[str, Any]:
        norm = normalize_guid(guid)
        if norm is None:
            return {"backend": "python", "found": False, "valid_guid": False, "guid": (guid or "").strip()}
        entry = self._guid_to_asset.get(norm)
        if entry is not None:
            return {"backend": "python", "found": True, "valid_guid": True, **entry.to_dict()}
        label = builtin_guid_label(norm)
        if label is not None:
            return {
                "backend": "python",
                "found": True,
                "valid_guid": True,
                "guid": norm,
                "path": label,
                "meta_path": None,
                "kind": "builtin",
                "builtin": True,
            }
        return {
            "backend": "python",
            "found": False,
            "valid_guid": True,
            "guid": norm,
            "path": None,
            "meta_path": None,
            "kind": None,
            "builtin": False,
        }

    def resolve_guid(self, guid: str, auto_refresh: bool = True) -> dict[str, Any]:
        with self._lock:
            if auto_refresh:
                self._refresh_locked()
            return self._resolve_guid_unlocked(guid)

    def resolve_guids(self, guids: list[str] | tuple[str, ...], auto_refresh: bool = True) -> dict[str, Any]:
        with self._lock:
            if auto_refresh:
                self._refresh_locked()
            results: dict[str, dict[str, Any]] = {}
            found_count = 0
            missing_count = 0
            for raw_guid in guids:
                key = str(raw_guid or "").strip()
                if not key or key in results:
                    continue
                res = self._resolve_guid_unlocked(key)
                results[key] = res
                if res.get("found"):
                    found_count += 1
                else:
                    missing_count += 1
            return {
                "backend": "python",
                "total": len(results),
                "found": found_count,
                "missing": missing_count,
                "results": results,
            }

    def _lookup_target_locked(self, path_or_guid: str) -> tuple[str, _AssetEntry | None] | None:
        norm_g = normalize_guid(path_or_guid)
        if norm_g is not None:
            return norm_g, self._guid_to_asset.get(norm_g)
        norm_p = _normalize_query_path(path_or_guid)
        if norm_p in self._path_to_guid:
            g = self._path_to_guid[norm_p]
            return g, self._guid_to_asset.get(g)
        low_p = norm_p.casefold()
        if low_p in self._path_lower_to_guid:
            g = self._path_lower_to_guid[low_p]
            return g, self._guid_to_asset.get(g)
        suffix = "/" + low_p
        matched: str | None = None
        for p_low, g in self._path_lower_to_guid.items():
            if p_low.endswith(suffix):
                if matched is not None:
                    return None
                matched = g
        if matched is not None:
            return matched, self._guid_to_asset.get(matched)
        return None

    def find_refs(
        self,
        path_or_guid: str,
        path_prefix: str = "",
        max_results: int = 100,
        auto_refresh: bool = True,
        scope: ProjectScope | None = None,
    ) -> dict[str, Any]:
        cap = max(1, min(int(max_results), 5000))
        norm_prefix_raw = _normalize_query_path(path_prefix)
        norm_prefix = norm_prefix_raw.casefold()
        active_scope = scope if (scope is not None and not scope.is_empty) else None
        explicit_file = bool(norm_prefix_raw and (self.root / Path(norm_prefix_raw)).is_file())
        with self._lock:
            if auto_refresh:
                self._refresh_locked()
            found = self._lookup_target_locked(path_or_guid)
            if found is None:
                res: dict[str, Any] = {
                    "backend": "python",
                    "query": path_or_guid,
                    "found": False,
                    "target": None,
                    "total_refs": 0,
                    "truncated": False,
                    "refs": [],
                }
                if active_scope is not None and not explicit_file:
                    res["scope_applied"] = True
                return res
            guid, entry = found
            all_hits = self._reverse_refs.get(guid, ())
            # The reverse list is ordered and stable under this lock. Only an
            # unfiltered query can use its length without examining every hit.
            if not norm_prefix and active_scope is None:
                total = len(all_hits)
                refs = [dict(hit) for hit in islice(all_hits, cap)]
            else:
                total = 0
                refs: list[dict[str, Any]] = []
                prefix_slash = norm_prefix + "/" if norm_prefix else ""
                for hit in all_hits:
                    src_low = hit["source_path"].casefold()
                    if norm_prefix:
                        if src_low != norm_prefix and not src_low.startswith(prefix_slash):
                            continue
                    if active_scope is not None and not explicit_file and active_scope.is_file_excluded(src_low):
                        continue
                    total += 1
                    if len(refs) < cap:
                        refs.append(dict(hit))
            target_dict = entry.to_dict() if entry is not None else {
                "guid": guid,
                "path": None,
                "meta_path": None,
                "kind": None,
                "builtin": is_builtin_unity_guid(guid),
            }
            out = {
                "backend": "python",
                "query": path_or_guid,
                "found": True,
                "target": target_dict,
                "total_refs": total,
                "truncated": total > len(refs),
                "refs": refs,
            }
            if active_scope is not None and not explicit_file:
                out["scope_applied"] = True
            return out

    def missing_refs(
        self,
        path_prefix: str = "",
        max_results: int = 200,
        auto_refresh: bool = True,
        scope: ProjectScope | None = None,
    ) -> dict[str, Any]:
        cap = max(1, min(int(max_results), 5000))
        norm_prefix_raw = _normalize_query_path(path_prefix)
        norm_prefix = norm_prefix_raw.casefold()
        prefix_slash = norm_prefix + "/" if norm_prefix else ""
        active_scope = scope if (scope is not None and not scope.is_empty) else None
        explicit_file = bool(norm_prefix_raw and (self.root / Path(norm_prefix_raw)).is_file())
        with self._lock:
            if auto_refresh:
                self._refresh_locked()
            total = 0
            unique_guids: set[str] = set()
            missing: list[dict[str, Any]] = []
            for source_path in sorted(self._file_refs.keys()):
                src_low = source_path.casefold()
                if norm_prefix:
                    if src_low != norm_prefix and not src_low.startswith(prefix_slash):
                        continue
                if active_scope is not None and not explicit_file and active_scope.is_file_excluded(src_low):
                    continue
                for r in self._file_refs[source_path]:
                    if is_builtin_unity_guid(r.target_guid):
                        continue
                    if r.target_guid in self._guid_to_asset:
                        continue
                    total += 1
                    unique_guids.add(r.target_guid)
                    if len(missing) < cap:
                        missing.append({
                            "guid": r.target_guid,
                            "source_path": source_path,
                            "line": r.line,
                            "class_id": r.class_id,
                            "doc_file_id": r.doc_file_id,
                            "ref_file_id": r.ref_file_id,
                            "owner_name": r.owner_name,
                        })
            out = {
                "backend": "python",
                "path_prefix": path_prefix,
                "total_missing": total,
                "unique_missing_guids": len(unique_guids),
                "truncated": total > len(missing),
                "missing": missing,
            }
            if active_scope is not None and not explicit_file:
                out["scope_applied"] = True
            return out

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "backend": "python",
                "root": str(self.root),
                "indexed_assets": len(self._guid_to_asset),
                "indexed_yaml_files": len(self._yaml_stamps),
                "total_refs": self._total_refs,
            }


class _VerifiedInputs:
    """Bounded per-call observation. Never supplies data to the legacy cache."""

    def __init__(
        self,
        approve: Callable[[str], tuple[Path, os.stat_result]],
        deadline: float | None,
        byte_budget: int,
        on_read: Callable[[int], None] | None,
    ):
        self.approve = approve
        self.deadline = time.monotonic() + _VERIFY_MAX_SECONDS
        if deadline is not None:
            self.deadline = min(self.deadline, deadline)
        self.remaining = min(_VERIFY_MAX_BYTES, max(0, byte_budget))
        self.on_read = on_read
        self.read_bytes = 0
        self.entries = 0
        self.proofs: list[tuple[str, bool, int, bytes]] = []

    def checkpoint(self) -> None:
        if time.monotonic() >= self.deadline:
            raise UnityVerificationError("deadline")

    def count(self) -> None:
        self.entries += 1
        if self.entries > _VERIFY_MAX_ENTRIES:
            raise UnityVerificationError("entry_limit")
        self.checkpoint()

    def read(
        self, rel: str, is_meta: bool, *, expected: tuple[int, _FileStamp] | None = None,
    ) -> tuple[bytes, _FileStamp]:
        self.checkpoint()
        path, before = self.approve(rel)
        if expected is not None and (before.st_dev, _file_stamp(before)) != expected:
            raise UnityVerificationError("changed_during_read")
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise UnityVerificationError("unsupported_file")
        if not before.st_ino:
            raise UnityVerificationError("file_identity_unavailable")
        if not is_meta and before.st_size > _VERIFY_MAX_YAML_BYTES:
            raise UnityVerificationError("file_limit")
        count = min(_META_PROBE_BYTES, before.st_size) if is_meta else before.st_size
        if count > self.remaining:
            raise UnityVerificationError("byte_limit")
        chunks = bytearray()
        digest = hashlib.sha256()
        with path.open("rb") as file:
            opened = os.fstat(file.fileno())
            if (opened.st_dev != before.st_dev or _file_stamp(opened) != _file_stamp(before)
                    or opened.st_nlink != 1 or not stat.S_ISREG(opened.st_mode)):
                raise UnityVerificationError("changed_during_read")
            while len(chunks) < count:
                self.checkpoint()
                chunk = file.read(min(_VERIFY_CHUNK_BYTES, count - len(chunks)))
                if not chunk:
                    raise UnityVerificationError("changed_during_read")
                self.remaining -= len(chunk)
                self.read_bytes += len(chunk)
                if self.on_read is not None:
                    self.on_read(len(chunk))
                chunks.extend(chunk)
                digest.update(chunk)
            after = os.fstat(file.fileno())
        # Check the authorized name as well as the handle, catching a rename
        # while the previous inode was still open. This is not a tree lock.
        _, current = self.approve(rel)
        stamp = _file_stamp(before)
        if (after.st_dev != before.st_dev or current.st_dev != before.st_dev
                or _file_stamp(after) != stamp or _file_stamp(current) != stamp
                or after.st_nlink != 1 or current.st_nlink != 1
                or not stat.S_ISREG(after.st_mode) or not stat.S_ISREG(current.st_mode)):
            raise UnityVerificationError("changed_during_read")
        self.proofs.append((rel, is_meta, len(chunks), digest.digest()))
        return bytes(chunks), stamp

    def report(self, meta_files: int, yaml_files: int, include_yaml: bool) -> dict[str, Any]:
        digest = hashlib.sha256(b"mcp-unity-observed-content-v1\0")
        for rel, is_meta, length, file_sha in sorted(self.proofs):
            label = rel.encode("utf-8", "surrogatepass")
            digest.update(b"M" if is_meta else b"Y")
            digest.update(len(label).to_bytes(4, "big"))
            digest.update(label)
            digest.update(length.to_bytes(8, "big"))
            digest.update(file_sha)
        return {
            "mode": "observed_content",
            "atomic": False,
            "coverage": "allowed_meta_prefixes_and_selected_yaml" if include_yaml else "allowed_meta_prefixes",
            "sha256": digest.hexdigest(),
            "meta_prefix_bytes": _META_PROBE_BYTES,
            "meta_files": meta_files,
            "yaml_files": yaml_files,
            "read_bytes": self.read_bytes,
        }


def _targeted_asset_paths(paths, scope: ProjectScope) -> tuple[str, ...]:
    if not isinstance(paths, (list, tuple)) or not 1 <= len(paths) <= _TARGETED_MAX_PATHS:
        raise UnityVerificationError("invalid_verify_paths")
    result = []
    seen = set()
    # Validate the entire list lexically and against the current logical
    # scope before even asking Workspace for file information.
    for supplied in paths:
        if not isinstance(supplied, str) or not 1 <= len(supplied) <= 1019 or not supplied.isprintable():
            raise UnityVerificationError("invalid_verify_paths")
        rel = supplied.replace("\\", "/")
        parts = rel.split("/")
        key = rel.casefold()
        if (len(parts) < 2 or parts[0].casefold() not in {"assets", "packages"}
                or key.endswith(".meta") or key in seen
                or any(not part or part.endswith((" ", ".")) or re.search(r'[<>:"|?*]', part)
                       for part in parts)):
            raise UnityVerificationError("invalid_verify_paths")
        if (scope.is_file_excluded(key) or scope.is_file_excluded(key + ".meta")
                or any(part.casefold() in _SKIP_DIRS for part in parts)):
            raise UnityVerificationError("targeted_scope_denied")
        seen.add(key)
        result.append(rel)
    return tuple(result)


def _canonical_target(root: Path, path: Path, expected: str) -> str:
    try:
        actual = path.resolve(strict=True).relative_to(root).as_posix()
    except ValueError:
        raise UnityVerificationError("targeted_scope_denied") from None
    # Refuse aliases rather than infer authorization from a different spelling.
    if actual.casefold() != expected.casefold():
        raise UnityVerificationError("targeted_scope_denied")
    return actual


def _asset_identity(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _observed_guid(raw: bytes, file_size: int) -> str | None:
    # A match ending at a cut prefix does not prove the token was delimited.
    # Do not turn a duplicate/malformed header into a positive observation.
    matches = [
        match.group(1).decode("ascii").lower()
        for match in _META_GUID_RE.finditer(raw)
        if len(raw) == file_size or match.end() < len(raw)
    ]
    return matches[0] if len(matches) == 1 else None


def _verified_resolve_paths(
    root: Path, inputs: _VerifiedInputs, scope: ProjectScope, paths, operation: str, value: Any,
) -> dict[str, Any]:
    requested = _targeted_asset_paths(paths, scope)
    approved = []
    input_bytes = 0
    for rel in requested:
        inputs.checkpoint()
        asset_path, asset_info = inputs.approve(rel)
        meta_path, meta_info = inputs.approve(rel + ".meta")
        asset = _canonical_target(root, asset_path, rel)
        meta = _canonical_target(root, meta_path, asset + ".meta")
        if scope.is_file_excluded(asset.casefold()) or scope.is_file_excluded(meta.casefold()):
            raise UnityVerificationError("targeted_scope_denied")
        folder = stat.S_ISDIR(asset_info.st_mode)
        if (not (folder or (stat.S_ISREG(asset_info.st_mode) and asset_info.st_nlink == 1))
                or not stat.S_ISREG(meta_info.st_mode) or meta_info.st_nlink != 1):
            raise UnityVerificationError("unsupported_file")
        if not asset_info.st_ino or not meta_info.st_ino:
            raise UnityVerificationError("file_identity_unavailable")
        input_bytes += min(_META_PROBE_BYTES, meta_info.st_size)
        approved.append((asset, meta, folder, _asset_identity(asset_info),
                         (meta_info.st_dev, _file_stamp(meta_info))))
    if input_bytes > inputs.remaining:
        raise UnityVerificationError("byte_limit")

    observed: dict[str, list[_AssetEntry]] = {}
    for asset, meta, folder, identity, expected in approved:
        raw, stamp = inputs.read(meta, True, expected=expected)
        current_path, current = inputs.approve(asset)
        _canonical_target(root, current_path, asset)
        if (_asset_identity(current) != identity
                or (not folder and current.st_nlink != 1)):
            raise UnityVerificationError("changed_during_read")
        guid = _observed_guid(raw, stamp[1])
        if guid is not None:
            observed.setdefault(guid, []).append(
                _AssetEntry(guid, asset, meta, _classify_asset_kind(asset, folder)),
            )

    def resolve(raw):
        guid = normalize_guid(raw)
        choices = observed.get(guid, ()) if guid is not None else ()
        if len(choices) == 1:
            return dict(choices[0].to_dict(), backend="python", found=True, valid_guid=True, status="observed")
        status = ("invalid_guid" if guid is None else
                  "ambiguous_in_listed_paths" if choices else "not_observed_in_listed_paths")
        return dict(backend="python", found=False if guid is None else None,
                    valid_guid=guid is not None, guid=guid, path=None, meta_path=None,
                    kind=None, builtin=False, status=status)

    if operation == "resolve_guid":
        result = resolve(value)
    else:
        results = {}
        for raw in value:
            key = str(raw or "").strip()
            if key and key not in results:
                results[key] = resolve(key)
        result = dict(backend="python", total=len(results),
                      found=sum(row["found"] is True for row in results.values()), missing=None,
                      unknown=sum(row["found"] is None for row in results.values()),
                      invalid=sum(not row["valid_guid"] for row in results.values()), results=results)
    proof = inputs.report(len(approved), 0, False)
    proof.update(coverage="listed_asset_meta_prefixes", complete_for_inputs=True,
                 global_complete=False, paths=sorted(asset for asset, *_ in approved))
    inputs.checkpoint()
    result["freshness"] = proof
    return result


def _build_verified_index(
    root: Path,
    inputs: _VerifiedInputs,
    scope: ProjectScope,
    path_prefix: str,
    include_yaml: bool,
) -> tuple[_PythonUnityIndex, dict[str, Any]]:
    idx = _PythonUnityIndex(root)
    prefix = _normalize_query_path(path_prefix).casefold()
    prefix_slash = prefix + "/" if prefix else ""
    raw_meta: dict[str, tuple[_FileStamp, tuple[str, bool] | None]] = {}
    yaml_updates: dict[str, tuple[_FileStamp | None, list[_RawFileRef]]] = {}
    remaining_refs = _VERIFY_MAX_REFS
    _, root_before = inputs.approve(".")
    for sroot in idx._scan_roots():
        stack = ["" if sroot == idx.root else sroot.relative_to(idx.root).as_posix()]
        while stack:
            inputs.checkpoint()
            cur = stack.pop()
            if scope.is_dir_excluded(cur.casefold()):
                continue
            folder, dinfo = inputs.approve(cur or ".")
            if not stat.S_ISDIR(dinfo.st_mode):
                raise UnityVerificationError("changed_during_scan")
            with os.scandir(folder) as stream:
                for entry in stream:
                    inputs.count()
                    name = entry.name
                    low = name.casefold()
                    rel = f"{cur}/{name}" if cur else name
                    low_rel = rel.casefold()
                    if scope.is_dir_excluded(low_rel) or entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        is_junction = getattr(entry, "is_junction", None)
                        if low not in _SKIP_DIRS and not (is_junction and is_junction()):
                            stack.append(rel)
                        continue
                    is_meta = low.endswith(".meta")
                    # Folder metadata is a sibling of its backing folder.
                    # Apply scope to both the logical asset and the input file.
                    if is_meta and scope.is_file_excluded(low_rel[:-5]):
                        continue
                    if not is_meta:
                        if not include_yaml or os.path.splitext(low)[1] not in _YAML_EXTENSIONS:
                            continue
                        if prefix and low_rel != prefix and not low_rel.startswith(prefix_slash):
                            continue
                    if scope.is_file_excluded(low_rel):
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    raw, stamp = inputs.read(rel, is_meta)
                    if is_meta:
                        raw_meta[rel] = (stamp, _parse_meta_prefix(raw))
                    else:
                        refs = scan_unity_yaml_bytes(raw, checkpoint=inputs.checkpoint, max_refs=remaining_refs)
                        remaining_refs -= len(refs)
                        yaml_updates[rel] = (stamp, refs)
            _, dafter = inputs.approve(cur or ".")
            if (dinfo.st_dev != dafter.st_dev or _file_stamp(dinfo) != _file_stamp(dafter)
                    or not stat.S_ISDIR(dafter.st_mode)):
                raise UnityVerificationError("changed_during_scan")

    _, root_after = inputs.approve(".")
    if (root_before.st_dev != root_after.st_dev or _file_stamp(root_before) != _file_stamp(root_after)
            or not stat.S_ISDIR(root_after.st_mode)):
        raise UnityVerificationError("changed_during_scan")

    # Keep duplicate handling deterministic and do not consult a hidden or
    # previously cached asset when constructing a verified response.
    for rel in sorted(raw_meta):
        stamp, parsed = raw_meta[rel]
        guid = None
        if parsed is not None:
            guid, is_folder = parsed
            asset_path = rel[:-5]
            idx._guid_to_asset[guid] = _AssetEntry(
                guid, asset_path, rel, _classify_asset_kind(asset_path, is_folder),
            )
            idx._path_to_guid[asset_path] = guid
            idx._path_lower_to_guid[asset_path.casefold()] = guid
        idx._meta_stamps[rel] = (stamp, guid)
    idx._apply_yaml_updates_locked(yaml_updates)
    inputs.checkpoint()
    report = inputs.report(len(raw_meta), len(yaml_updates), include_yaml)
    inputs.checkpoint()
    return idx, report


_INDEX_METRICS: ContextVar[dict[str, int] | None] = ContextVar("unity_index_metrics", default=None)


@contextmanager
def capture_index_metrics(counters: dict[str, int]):
    """Accumulate only this caller's index work; do not expose paths or GUIDs."""
    token = _INDEX_METRICS.set(counters)
    try:
        yield
    finally:
        _INDEX_METRICS.reset(token)


def _coalesce_refresh(method: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    @wraps(method)
    def query(self, *args, auto_refresh: bool = True, **kwargs):
        if not auto_refresh:
            return method(self, *args, auto_refresh=False, **kwargs)

        # Only share a scan that STARTED after this request arrived. In
        # particular, a caller arriving halfway through a scan must not reuse
        # it: an earlier directory could already have changed. No TTL.
        arrival = time.perf_counter_ns()
        filters = (kwargs.get("scope"), kwargs.get("path_prefix", ""))
        with self._refresh_gate:
            started = time.perf_counter_ns()
            shared = arrival < self._scan_start_ns and self._scan_filters == filters
            if not shared:
                self._scan_start_ns = 0  # no reuse after an exception
            try:
                # Only metadata traversal is shared; each caller does its own
                # lookup with its own target, scope, cap and result allocation.
                result = method(self, *args, auto_refresh=not shared, **kwargs)
                if not shared:
                    self._scan_filters = filters
                    self._scan_start_ns = started
                return result
            finally:
                counters = _INDEX_METRICS.get()
                if counters is not None:
                    finished = time.perf_counter_ns()
                    key = "coalesced" if shared else "refreshes"
                    counters[key] = counters.get(key, 0) + 1
                    counters["wait_us"] = counters.get("wait_us", 0) + (started - arrival) // 1000
                    counters["work_us"] = counters.get("work_us", 0) + (finished - started) // 1000

    return query


class UnityProjectIndex:
    """Facade selecting native Rust (_mcp_fastcore.UnityIndex) when compiled, else Python fallback."""

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve(strict=True)
        self._refresh_gate = threading.Lock()
        self._verification_gate = threading.Lock()
        self._targeted_verification_gate = threading.Lock()
        self._scan_start_ns = 0
        self._scan_filters: tuple[Any, Any] | None = None
        mod, _ = _get_native_fastcore()
        if mod is not None:
            self._impl: Any = mod.UnityIndex(str(self.root))
            self.backend = "rust"
        else:
            self._impl = _PythonUnityIndex(self.root)
            self.backend = "python"

    def verified_query(
        self,
        operation: str,
        value: Any = None,
        *,
        scope: ProjectScope,
        approve: Callable[[str], tuple[Path, os.stat_result]],
        path_prefix: str = "",
        max_results: int = 100,
        deadline: float | None = None,
        byte_budget: int = _VERIFY_MAX_BYTES,
        on_read: Callable[[int], None] | None = None,
        asset_paths: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Verify actual allowed parser inputs; independent of native ABI/cache."""
        if operation not in {"resolve_guid", "resolve_guids", "find_refs", "missing_refs"}:
            raise ValueError("Unknown verified Unity index operation.")
        if asset_paths is not None:
            if operation not in {"resolve_guid", "resolve_guids"}:
                raise UnityVerificationError("invalid_verify_paths")
            cap = time.monotonic() + _TARGETED_MAX_SECONDS
            deadline = cap if deadline is None else min(deadline, cap)
            byte_budget = min(byte_budget, _TARGETED_MAX_BYTES)
        arrival = time.perf_counter_ns()
        inputs = _VerifiedInputs(approve, deadline, byte_budget, on_read)
        # Bound memory across simultaneous verified scans on this index. No
        # caller can reuse an observation collected before it held the gate.
        gate = self._targeted_verification_gate if asset_paths is not None else self._verification_gate
        if not gate.acquire(timeout=max(0.0, inputs.deadline - time.monotonic())):
            raise UnityVerificationError("deadline")
        started = time.perf_counter_ns()
        try:
            try:
                if asset_paths is not None:
                    return _verified_resolve_paths(self.root, inputs, scope, asset_paths, operation, value)
                idx, proof = _build_verified_index(
                    self.root, inputs, scope, path_prefix, operation in {"find_refs", "missing_refs"},
                )
            except OSError as exc:
                raise UnityVerificationError("unreadable_or_changed") from exc
            if operation == "resolve_guid":
                result = idx.resolve_guid(value, auto_refresh=False)
            elif operation == "resolve_guids":
                result = idx.resolve_guids(value, auto_refresh=False)
            elif operation == "find_refs":
                result = idx.find_refs(value, max_results=max_results, auto_refresh=False)
                target = result.get("target")
                if target and not target.get("path") and not target.get("builtin"):
                    # The scoped observation cannot distinguish an unknown
                    # GUID from a disallowed asset. Expose neither one's hits.
                    result.update(found=False, target=None, refs=[], total_refs=0, truncated=False)
            else:
                result = idx.missing_refs(max_results=max_results, auto_refresh=False)
                result["path_prefix"] = path_prefix
            if not scope.is_empty and operation in {"find_refs", "missing_refs"}:
                result["scope_applied"] = True
            inputs.checkpoint()
            result["freshness"] = proof
            return result
        finally:
            gate.release()
            counters = _INDEX_METRICS.get()
            if counters is not None:
                finished = time.perf_counter_ns()
                counters["refreshes"] = counters.get("refreshes", 0) + 1
                counters["wait_us"] = counters.get("wait_us", 0) + (started - arrival) // 1000
                counters["work_us"] = counters.get("work_us", 0) + (finished - started) // 1000

    def refresh(self) -> dict[str, Any]:
        # Explicit refresh always performs the scan and reports its own work.
        with self._refresh_gate:
            self._scan_start_ns = 0
            return dict(self._impl.refresh())

    @_coalesce_refresh
    def resolve_guid(self, guid: str, *, auto_refresh: bool = True) -> dict[str, Any]:
        return dict(self._impl.resolve_guid(guid, auto_refresh=auto_refresh))

    @_coalesce_refresh
    def resolve_guids(self, guids: list[str] | tuple[str, ...], *, auto_refresh: bool = True) -> dict[str, Any]:
        if self.backend == "python":
            return dict(self._impl.resolve_guids(guids, auto_refresh=auto_refresh))
        native_batch = getattr(self._impl, "resolve_guids", None)
        if callable(native_batch):
            clean_list = [str(raw_guid or "").strip() for raw_guid in guids]
            return dict(native_batch(clean_list, auto_refresh=auto_refresh))
        # Backward-compatible fallback for older _mcp_fastcore.pyd builds without resolve_guids()
        if auto_refresh:
            self._impl.refresh()
        results: dict[str, dict[str, Any]] = {}
        found_count = 0
        missing_count = 0
        for raw_guid in guids:
            key = str(raw_guid or "").strip()
            if not key or key in results:
                continue
            res = dict(self._impl.resolve_guid(key, auto_refresh=False))
            results[key] = res
            if res.get("found"):
                found_count += 1
            else:
                missing_count += 1
        return {
            "backend": self.backend,
            "total": len(results),
            "found": found_count,
            "missing": missing_count,
            "results": results,
        }

    def _split_dir_children_for_scope(self, cur_rel: str, scope: ProjectScope) -> list[str]:
        cur_abs = self.root / Path(cur_rel) if cur_rel else self.root
        if not cur_abs.is_dir():
            return []
        if not cur_rel:
            # For Unity root, only Assets and Packages hold indexed YAML assets.
            roots: list[str] = []
            for sub in ("Assets", "Packages"):
                cand = self.root / sub
                if cand.is_dir() and not cand.is_symlink() and not scope.is_dir_excluded(sub.casefold()):
                    roots.append(sub)
            if roots:
                return roots
        children: list[str] = []
        try:
            with os.scandir(cur_abs) as stream:
                entries = sorted(stream, key=lambda e: e.name.casefold())
        except OSError:
            return []
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                name = entry.name
                low = name.casefold()
                rel = f"{cur_rel}/{name}" if cur_rel else name
                rel_low = rel.casefold()
                if entry.is_dir(follow_symlinks=False):
                    if low in _SKIP_DIRS or scope.is_dir_excluded(rel_low):
                        continue
                    children.append(rel)
                elif entry.is_file(follow_symlinks=False):
                    ext = os.path.splitext(low)[1]
                    if ext in _YAML_EXTENSIONS and not scope.is_file_excluded(rel_low):
                        children.append(rel)
            except OSError:
                continue
        return children

    def _find_refs_rust_scoped(
        self,
        path_or_guid: str,
        path_prefix: str,
        max_results: int,
        auto_refresh: bool,
        scope: ProjectScope,
    ) -> dict[str, Any]:
        cap = max(1, min(int(max_results), 5000))
        norm_raw = _normalize_query_path(path_prefix)
        norm_low = norm_raw.casefold()
        if norm_raw and (self.root / Path(norm_raw)).is_file():
            return dict(
                self._impl.find_refs(
                    path_or_guid,
                    path_prefix=path_prefix,
                    max_results=cap,
                    auto_refresh=auto_refresh,
                )
            )
        if auto_refresh:
            self._impl.refresh()
        if norm_low and scope.is_dir_excluded(norm_low):
            probe = dict(self._impl.find_refs(path_or_guid, path_prefix="__nonexistent__", max_results=1, auto_refresh=False))
            probe["total_refs"] = 0
            probe["truncated"] = False
            probe["refs"] = []
            probe["scope_applied"] = True
            return probe

        # Fast path: query up to 5000; if not truncated, filtering in Python is 100% exact.
        first = dict(
            self._impl.find_refs(
                path_or_guid,
                path_prefix=norm_raw,
                max_results=5000,
                auto_refresh=False,
            )
        )
        if not first.get("found"):
            first["scope_applied"] = True
            return first
        if not first.get("truncated"):
            kept = [
                h for h in (first.get("refs") or ())
                if not scope.is_file_excluded(str(h.get("source_path", "")).casefold())
            ]
            first["total_refs"] = len(kept)
            first["truncated"] = len(kept) > cap
            first["refs"] = kept[:cap]
            first["scope_applied"] = True
            return first

        # Truncated with scope: partition across non-excluded sub-prefixes so excluded scenes/dirs cannot crowd out kept hits.
        queue = self._split_dir_children_for_scope(norm_raw, scope)
        kept_refs: list[dict[str, Any]] = []
        total_refs = 0
        any_truncated = False
        seen_keys: set[tuple[Any, ...]] = set()
        idx = 0
        while idx < len(queue):
            sub = queue[idx]
            idx += 1
            sub_low = sub.casefold()
            if scope.is_dir_excluded(sub_low):
                continue
            sub_abs = self.root / Path(sub)
            if sub_abs.is_dir() and scope.has_excluded_descendant(sub_low):
                queue[idx:idx] = self._split_dir_children_for_scope(sub, scope)
                continue
            part = dict(self._impl.find_refs(path_or_guid, path_prefix=sub, max_results=5000, auto_refresh=False))
            raw_hits = part.get("refs") or []
            filtered = [
                h for h in raw_hits
                if not scope.is_file_excluded(str(h.get("source_path", "")).casefold())
            ]
            if part.get("truncated") and len(filtered) < len(raw_hits) and sub_abs.is_dir():
                children = self._split_dir_children_for_scope(sub, scope)
                if children:
                    queue[idx:idx] = children
                    continue
            if part.get("truncated") and len(filtered) == len(raw_hits):
                any_truncated = True
                total_refs += int(part.get("total_refs") or len(filtered))
            else:
                total_refs += len(filtered)
            for h in filtered:
                k = (h.get("source_path"), h.get("line"), h.get("doc_file_id"), h.get("ref_file_id"))
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                if len(kept_refs) < cap:
                    kept_refs.append(h)

        first["total_refs"] = max(total_refs, len(kept_refs))
        first["truncated"] = any_truncated or first["total_refs"] > len(kept_refs)
        first["refs"] = kept_refs
        first["scope_applied"] = True
        return first

    def _missing_refs_rust_scoped(
        self,
        path_prefix: str,
        max_results: int,
        auto_refresh: bool,
        scope: ProjectScope,
    ) -> dict[str, Any]:
        cap = max(1, min(int(max_results), 5000))
        norm_raw = _normalize_query_path(path_prefix)
        norm_low = norm_raw.casefold()
        if norm_raw and (self.root / Path(norm_raw)).is_file():
            return dict(
                self._impl.missing_refs(
                    path_prefix=path_prefix,
                    max_results=cap,
                    auto_refresh=auto_refresh,
                )
            )
        if auto_refresh:
            self._impl.refresh()
        if norm_low and scope.is_dir_excluded(norm_low):
            return {
                "backend": "rust",
                "path_prefix": path_prefix,
                "total_missing": 0,
                "unique_missing_guids": 0,
                "truncated": False,
                "missing": [],
                "scope_applied": True,
            }

        queue = self._split_dir_children_for_scope(norm_raw, scope)
        kept: list[dict[str, Any]] = []
        total_missing = 0
        unique_guids: set[str] = set()
        any_truncated = False
        seen_keys: set[tuple[Any, ...]] = set()
        idx = 0
        while idx < len(queue):
            sub = queue[idx]
            idx += 1
            sub_low = sub.casefold()
            if scope.is_dir_excluded(sub_low):
                continue
            sub_abs = self.root / Path(sub)
            if sub_abs.is_dir() and scope.has_excluded_descendant(sub_low):
                queue[idx:idx] = self._split_dir_children_for_scope(sub, scope)
                continue
            part = dict(self._impl.missing_refs(path_prefix=sub, max_results=5000, auto_refresh=False))
            raw_hits = part.get("missing") or []
            filtered = [
                h for h in raw_hits
                if not scope.is_file_excluded(str(h.get("source_path", "")).casefold())
            ]
            if part.get("truncated") and len(filtered) < len(raw_hits) and sub_abs.is_dir():
                children = self._split_dir_children_for_scope(sub, scope)
                if children:
                    queue[idx:idx] = children
                    continue
            if part.get("truncated") and len(filtered) == len(raw_hits):
                any_truncated = True
                total_missing += int(part.get("total_missing") or len(filtered))
            else:
                total_missing += len(filtered)
            for h in filtered:
                guid_val = h.get("guid")
                if isinstance(guid_val, str) and guid_val:
                    unique_guids.add(guid_val)
                k = (h.get("source_path"), h.get("line"), guid_val, h.get("doc_file_id"), h.get("ref_file_id"))
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                if len(kept) < cap:
                    kept.append(h)

        return {
            "backend": "rust",
            "path_prefix": path_prefix,
            "total_missing": max(total_missing, len(kept)),
            "unique_missing_guids": len(unique_guids),
            "truncated": any_truncated or total_missing > len(kept),
            "missing": kept,
            "scope_applied": True,
        }

    @_coalesce_refresh
    def find_refs(
        self,
        path_or_guid: str,
        *,
        path_prefix: str = "",
        max_results: int = 100,
        auto_refresh: bool = True,
        scope: ProjectScope | None = None,
    ) -> dict[str, Any]:
        if scope is not None and not scope.is_empty:
            if self.backend == "rust":
                return self._find_refs_rust_scoped(
                    path_or_guid, path_prefix, max_results, auto_refresh, scope
                )
            return dict(
                self._impl.find_refs(
                    path_or_guid,
                    path_prefix=path_prefix,
                    max_results=max_results,
                    auto_refresh=auto_refresh,
                    scope=scope,
                )
            )
        return dict(
            self._impl.find_refs(
                path_or_guid,
                path_prefix=path_prefix,
                max_results=max_results,
                auto_refresh=auto_refresh,
            )
        )

    @_coalesce_refresh
    def missing_refs(
        self,
        *,
        path_prefix: str = "",
        max_results: int = 200,
        auto_refresh: bool = True,
        scope: ProjectScope | None = None,
    ) -> dict[str, Any]:
        if scope is not None and not scope.is_empty:
            if self.backend == "rust":
                return self._missing_refs_rust_scoped(
                    path_prefix, max_results, auto_refresh, scope
                )
            return dict(
                self._impl.missing_refs(
                    path_prefix=path_prefix,
                    max_results=max_results,
                    auto_refresh=auto_refresh,
                    scope=scope,
                )
            )
        return dict(
            self._impl.missing_refs(
                path_prefix=path_prefix,
                max_results=max_results,
                auto_refresh=auto_refresh,
            )
        )

    def stats(self) -> dict[str, Any]:
        return dict(self._impl.stats())
