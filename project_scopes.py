"""Per-project workspace scope filtering (working Unity scenes & excluded folders) with hot reload."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any


MAX_SCENES_PER_PROJECT = 64
MAX_EXCLUDED_DIRS_PER_PROJECT = 200
SCOPE_SCAN_MAX_ENTRIES = 120_000
SCOPE_SCAN_TIMEOUT_SEC = 2.5

DEMO_TOKENS = frozenset({
    "demo",
    "demos",
    "example",
    "examples",
    "sample",
    "samples",
    "test",
    "tests",
    "tutorial",
    "tutorials",
    "showcase",
    "quickstart",
})

SKIP_DISCOVERY_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    "library",
    "temp",
    "obj",
    "logs",
    "usersettings",
    "memorycaptures",
    "recordings",
})

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def scope_root_key(root: Path | str) -> str:
    """Case-insensitive normalized lookup key for a project root path."""
    return os.path.normcase(os.path.normpath(str(root).strip()))


def normalize_rel_path(raw: str) -> str | None:
    """Normalize a project-relative POSIX path; return None if invalid or unsafe."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned or ":" in cleaned:
        return None
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    return "/".join(parts)


def normalize_unity_scenes(items: Any) -> tuple[str, ...]:
    """Validate and deduplicate relative .unity scene paths."""
    if not items or not isinstance(items, (list, tuple, set, frozenset)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        norm = normalize_rel_path(raw)
        if not norm or not norm.casefold().endswith(".unity"):
            continue
        key = norm.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
        if len(out) >= MAX_SCENES_PER_PROJECT:
            break
    return tuple(out)


def normalize_excluded_dirs(items: Any) -> tuple[str, ...]:
    """Validate and deduplicate relative excluded folder paths."""
    if not items or not isinstance(items, (list, tuple, set, frozenset)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        norm = normalize_rel_path(raw)
        if not norm:
            continue
        key = norm.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
        if len(out) >= MAX_EXCLUDED_DIRS_PER_PROJECT:
            break
    return tuple(out)


@dataclass(frozen=True)
class ProjectScope:
    """Immutable workspace scope filter for one configured project root."""

    unity_scenes: tuple[str, ...] = ()
    excluded_dirs: tuple[str, ...] = ()
    _scenes_folded: frozenset[str] = field(init=False, repr=False, compare=False)
    _excluded_folded: tuple[str, ...] = field(init=False, repr=False, compare=False)
    _excluded_prefixes: tuple[str, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        scenes = normalize_unity_scenes(self.unity_scenes)
        excluded = normalize_excluded_dirs(self.excluded_dirs)
        object.__setattr__(self, "unity_scenes", scenes)
        object.__setattr__(self, "excluded_dirs", excluded)
        object.__setattr__(self, "_scenes_folded", frozenset(p.casefold() for p in scenes))
        ex_folded = tuple(p.casefold() for p in excluded)
        object.__setattr__(self, "_excluded_folded", ex_folded)
        object.__setattr__(self, "_excluded_prefixes", tuple(p + "/" for p in ex_folded))

    @property
    def is_empty(self) -> bool:
        return not self.unity_scenes and not self.excluded_dirs

    def is_dir_excluded(self, rel_dir_folded: str) -> bool:
        """Return True if a casefolded POSIX relative directory is inside excluded_dirs."""
        if not self._excluded_folded or not rel_dir_folded:
            return False
        for exact, prefix in zip(self._excluded_folded, self._excluded_prefixes):
            if rel_dir_folded == exact or rel_dir_folded.startswith(prefix):
                return True
        return False

    def is_file_excluded(self, rel_file_folded: str) -> bool:
        """Return True if a casefolded POSIX relative file is filtered out by scope."""
        if not rel_file_folded:
            return False
        if self._excluded_folded:
            for exact, prefix in zip(self._excluded_folded, self._excluded_prefixes):
                if rel_file_folded == exact or rel_file_folded.startswith(prefix):
                    return True
        if self._scenes_folded:
            if rel_file_folded.endswith(".unity"):
                return rel_file_folded not in self._scenes_folded
            if rel_file_folded.endswith(".unity.meta"):
                return rel_file_folded[:-5] not in self._scenes_folded
        return False

    def has_excluded_descendant(self, rel_dir_folded: str) -> bool:
        """Return True if any excluded dir lies strictly inside rel_dir_folded."""
        if not self._excluded_folded:
            return False
        if not rel_dir_folded:
            return True
        prefix = rel_dir_folded + "/"
        return any(ex.startswith(prefix) for ex in self._excluded_folded)

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "unity_scenes": list(self.unity_scenes),
            "excluded_dirs": list(self.excluded_dirs),
        }

    def describe_fields(self) -> dict[str, list[str]]:
        """Compact metadata for workspace_info / list_projects (omits empty fields)."""
        out: dict[str, list[str]] = {}
        if self.unity_scenes:
            out["unity_scenes"] = list(self.unity_scenes)
        if self.excluded_dirs:
            out["excluded_dirs"] = list(self.excluded_dirs)
        return out


EMPTY_SCOPE = ProjectScope()


class ProjectScopeStore:
    """Thread-safe JSON persistence for per-project scopes with mtime-cached hot reload."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._stamp: tuple[int, int] | None = None
        self._scopes: dict[str, ProjectScope] = {}
        self._roots: dict[str, str] = {}

    def _reload_locked(self) -> None:
        try:
            st = self.path.stat()
        except FileNotFoundError:
            self._stamp = None
            self._scopes = {}
            self._roots = {}
            return
        except OSError:
            return
        stamp = (st.st_mtime_ns, st.st_size)
        if self._stamp == stamp:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        projects_raw = raw.get("projects")
        if not isinstance(projects_raw, dict):
            return
        next_scopes: dict[str, ProjectScope] = {}
        next_roots: dict[str, str] = {}
        for raw_key, item in projects_raw.items():
            if not isinstance(item, dict):
                continue
            display_root = str(item.get("root") or raw_key).strip()
            if not display_root:
                continue
            key = scope_root_key(display_root)
            scope = ProjectScope(
                unity_scenes=item.get("unity_scenes", ()),
                excluded_dirs=item.get("excluded_dirs", ()),
            )
            if not scope.is_empty:
                next_scopes[key] = scope
                next_roots[key] = display_root
        self._scopes = next_scopes
        self._roots = next_roots
        self._stamp = stamp

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "version": 1,
            "projects": {
                key: {
                    "root": self._roots.get(key, key),
                    "unity_scenes": list(scope.unity_scenes),
                    "excluded_dirs": list(scope.excluded_dirs),
                }
                for key, scope in sorted(self._scopes.items())
                if not scope.is_empty
            },
        }
        staged: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                delete=False,
            ) as out:
                staged = Path(out.name)
                json.dump(payload, out, ensure_ascii=False, indent=2)
                out.write("\n")
            os.replace(staged, self.path)
            staged = None
            st = self.path.stat()
            self._stamp = (st.st_mtime_ns, st.st_size)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    def get(self, root: Path | str) -> ProjectScope:
        key = scope_root_key(root)
        with self._lock:
            self._reload_locked()
            return self._scopes.get(key, EMPTY_SCOPE)

    def all_scopes(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            self._reload_locked()
            return {
                key: {
                    "root": self._roots.get(key, key),
                    "unity_scenes": list(scope.unity_scenes),
                    "excluded_dirs": list(scope.excluded_dirs),
                }
                for key, scope in self._scopes.items()
                if not scope.is_empty
            }

    def set_scope(
        self,
        root: Path | str,
        *,
        unity_scenes: Any = (),
        excluded_dirs: Any = (),
    ) -> ProjectScope:
        display_root = str(Path(str(root).strip()))
        key = scope_root_key(display_root)
        scope = ProjectScope(unity_scenes=unity_scenes, excluded_dirs=excluded_dirs)
        with self._lock:
            self._reload_locked()
            if scope.is_empty:
                self._scopes.pop(key, None)
                self._roots.pop(key, None)
            else:
                self._scopes[key] = scope
                self._roots[key] = display_root
            self._save_locked()
            return scope

    def clear_scope(self, root: Path | str) -> ProjectScope:
        return self.set_scope(root, unity_scenes=(), excluded_dirs=())


def _is_demo_scene_path(rel_posix: str, in_scenes_dir: bool) -> bool:
    if in_scenes_dir:
        return False
    parts = rel_posix.split("/")
    # Inspect folders after "Assets" and filename stem
    for seg in parts[1:]:
        stem = seg[:-6] if seg.casefold().endswith(".unity") else seg
        tokens = [t for t in _TOKEN_SPLIT_RE.split(stem.casefold()) if t]
        if any(t in DEMO_TOKENS for t in tokens):
            return True
    return False


def _is_demo_folder_name(name: str) -> bool:
    tokens = [t for t in _TOKEN_SPLIT_RE.split(name.casefold()) if t]
    return any(t in DEMO_TOKENS for t in tokens)


def inspect_project_scope_options(
    root: Path | str,
    *,
    subpath: str = "",
    max_entries: int = SCOPE_SCAN_MAX_ENTRIES,
    timeout_sec: float = SCOPE_SCAN_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Scan a project folder for Unity scenes and browsable subdirectories for exclusion."""
    root_path = Path(root).resolve(strict=True)
    if not root_path.is_dir():
        raise OSError(f"Папка недоступна: {root}")

    assets_dir = root_path / "Assets"
    has_assets = assets_dir.is_dir() and not assets_dir.is_symlink()
    has_project_settings = (root_path / "ProjectSettings").is_dir()

    norm_sub = ""
    if subpath and subpath.strip():
        cleaned = normalize_rel_path(subpath)
        if cleaned is None:
            raise ValueError("Некорректный относительный путь подпапки.")
        norm_sub = cleaned

    deadline = time.monotonic() + max(0.2, float(timeout_sec))
    scanned = 0
    truncated = False

    scenes: list[dict[str, Any]] = []
    # Map top-level child directory (under browse_dir) -> stats dict
    folder_stats: dict[str, dict[str, Any]] = {}

    if norm_sub:
        browse_dir = (root_path / Path(norm_sub)).resolve(strict=True)
        if not browse_dir.is_dir() or not browse_dir.is_relative_to(root_path):
            raise ValueError("Указанная подпапка недоступна или выходит за пределы проекта.")
        browse_base = norm_sub
    elif has_assets:
        browse_dir = assets_dir
        browse_base = "Assets"
    else:
        browse_dir = root_path
        browse_base = ""

    # 1. Discover immediate child directories of browse_dir first
    try:
        with os.scandir(browse_dir) as stream:
            for entry in stream:
                scanned += 1
                try:
                    name = entry.name
                    folded = name.casefold()
                    if folded in SKIP_DISCOVERY_DIRS or entry.is_symlink():
                        continue
                    is_junc = getattr(entry, "is_junction", None)
                    if is_junc is not None and is_junc():
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    rel_dir = f"{browse_base}/{name}" if browse_base else name
                    folder_stats[rel_dir.casefold()] = {
                        "path": rel_dir,
                        "name": name,
                        "scene_count": 0,
                        "cs_count": 0,
                        "prefab_count": 0,
                        "file_count": 0,
                        "has_subdirs": False,
                        "is_demo_like": _is_demo_folder_name(name),
                    }
                except OSError:
                    continue
    except OSError:
        pass

    # 2. Single BFS pass over scan_root to collect all Unity scenes (in Assets) and bucket counts
    scan_root = assets_dir if (has_assets and not norm_sub) else browse_dir
    scan_rel = "Assets" if (has_assets and not norm_sub) else browse_base
    browse_prefix_folded = (browse_base.casefold() + "/") if browse_base else ""

    pending: deque[tuple[Path, str, str | None]] = deque()
    # Seed BFS from scan_root
    pending.append((scan_root, scan_rel, None))

    while pending:
        if scanned >= max_entries or time.monotonic() > deadline:
            truncated = True
            break
        cur_path, cur_rel, bucket_key = pending.popleft()
        try:
            with os.scandir(cur_path) as stream:
                for entry in stream:
                    scanned += 1
                    if scanned >= max_entries or ((scanned & 511) == 0 and time.monotonic() > deadline):
                        truncated = True
                        break
                    try:
                        name = entry.name
                        folded = name.casefold()
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if folded in SKIP_DISCOVERY_DIRS:
                                continue
                            is_junc = getattr(entry, "is_junction", None)
                            if is_junc is not None and is_junc():
                                continue
                            rel_dir = f"{cur_rel}/{name}" if cur_rel else name
                            rel_dir_folded = rel_dir.casefold()
                            if bucket_key is None:
                                next_bucket = rel_dir_folded if rel_dir_folded in folder_stats else None
                            else:
                                next_bucket = bucket_key
                                folder_stats[bucket_key]["has_subdirs"] = True
                            pending.append((Path(entry.path), rel_dir, next_bucket))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        rel_file = f"{cur_rel}/{name}" if cur_rel else name
                        if bucket_key is not None:
                            st_bucket = folder_stats[bucket_key]
                            st_bucket["file_count"] += 1
                            if folded.endswith(".cs"):
                                st_bucket["cs_count"] += 1
                            elif folded.endswith(".prefab"):
                                st_bucket["prefab_count"] += 1
                            elif folded.endswith(".unity"):
                                st_bucket["scene_count"] += 1
                        if has_assets and folded.endswith(".unity"):
                            try:
                                size_bytes = entry.stat(follow_symlinks=False).st_size
                            except OSError:
                                size_bytes = 0
                            rel_low = rel_file.casefold()
                            in_scenes_dir = rel_low.startswith("assets/scenes/")
                            is_demo = _is_demo_scene_path(rel_file, in_scenes_dir)
                            parent_dir = rel_file.rsplit("/", 1)[0] if "/" in rel_file else ""
                            scenes.append({
                                "path": rel_file,
                                "name": name[:-6],
                                "dir": parent_dir,
                                "size_bytes": size_bytes,
                                "in_scenes_dir": in_scenes_dir,
                                "is_demo": is_demo,
                            })
                    except OSError:
                        continue
        except OSError:
            continue

    # If browsing a subfolder of a Unity project, still scan Assets for scenes? No, subpath browse only needs folders.
    scenes.sort(key=lambda s: (not s["in_scenes_dir"], s["is_demo"], s["path"].casefold()))

    folders = sorted(folder_stats.values(), key=lambda f: f["name"].casefold())
    for item in folders:
        if item["scene_count"] > 0 and item["name"].casefold() != "scenes":
            # Mark folders with demo scenes as demo-like if all their scenes are demos or name matches
            folder_prefix = item["path"].casefold() + "/"
            folder_scenes = [s for s in scenes if s["path"].casefold().startswith(folder_prefix)]
            if folder_scenes and all(s["is_demo"] for s in folder_scenes):
                item["is_demo_like"] = True

    is_unity = bool(has_assets and (has_project_settings or len(scenes) > 0))
    return {
        "root": str(root_path),
        "name": root_path.name,
        "is_unity": is_unity,
        "browse_base": browse_base,
        "scenes": scenes,
        "folders": folders,
        "truncated": truncated,
        "scanned_entries": scanned,
    }
