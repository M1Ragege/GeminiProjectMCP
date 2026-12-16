"""Pure validation of Unity editor/state and project/info resource snapshots."""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from project_scopes import normalize_rel_path, scope_root_key


@dataclass(frozen=True, slots=True)
class EditorIdentity:
    root: str
    instance: str | None


@dataclass(frozen=True, slots=True)
class EditorState:
    mode: Literal["edit", "play", "unknown"]
    changing: bool | None
    scene: str | None
    instance: str | None
    observed_at: float
    scene_path: str | None = None
    project_root: str | None = None

    @property
    def stable_edit(self) -> bool:
        return self.mode == "edit" and self.changing is False

    def current(self, *, now: float, max_age: float) -> bool:
        return self.mode != "unknown" and 0 <= now - self.observed_at < max_age


def _valid(node: Any) -> bool:
    if not isinstance(node, dict) or node.get("error"):
        return False
    # Older resources may omit receipt flags. A present flag must be a
    # compatible boolean at every known level, even with a plausible mode.
    positive = ("success", "ok", "complete", "is_complete", "isComplete", "connected", "is_connected", "isConnected")
    negative = ("is_error", "isError", "stale", "is_stale", "isStale", "partial", "truncated", "structured_truncated")
    if any(node.get(k, True) is not True for k in positive) or any(node.get(k, False) is not False for k in negative):
        return False
    stale = node.get("staleness", {})
    return isinstance(stale, dict) and all(
        stale.get(k, False) is False for k in ("stale", "is_stale", "isStale")
    )


def _one(nodes, *keys, default=None):
    """Do not silently prefer one spelling or envelope when both disagree."""
    values = [node[k] for node in nodes for k in keys if k in node]
    if not values:
        return default
    if any(type(v) is not type(values[0]) or v != values[0] for v in values[1:]):
        raise ValueError("Conflicting resource fields")
    return values[0]


def _label(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("Invalid editor label")
    return value.strip()


def _root(value: Any) -> str | None:
    raw = _label(value)
    if raw is None:
        return None
    # Compare with the selected canonical workspace only. Do not resolve paths
    # from the peer on disk, scan project folders, or guess from a basename.
    if not Path(raw).is_absolute() or ".." in Path(raw).parts:
        raise ValueError("Invalid project root")
    return scope_root_key(raw)


def parse_project_identity(raw: Any, ws) -> EditorIdentity | None:
    """Return identity only for an explicit match to the selected workspace."""
    if not _valid(raw) or not _valid(data := raw.get("data", raw)):
        return None
    try:
        root = _root(_one((raw, data), "projectRoot", "project_root"))
        if root != scope_root_key(ws.root):
            return None
        return EditorIdentity(root, _label(_one((raw, data), "instance_id", "instanceId")))
    except ValueError:
        return None


def _scene_path(value: Any) -> str | None:
    if value in (None, ""):
        return None
    path = _label(value)
    rel = normalize_rel_path(path)
    if (not rel or path.startswith(("/", "\\")) or not rel.casefold().endswith(".unity")
            or any(part.endswith((" ", ".")) for part in rel.split("/"))):
        raise ValueError("Invalid active scene path")
    return rel


def parse_editor_state(raw: Any, *, now: float) -> EditorState:
    """Read the known nested and legacy layouts. The timestamp is local and monotonic."""
    unknown = EditorState("unknown", None, None, None, now)
    if not math.isfinite(now) or not _valid(raw) or not _valid(data := raw.get("data", raw)):
        return unknown
    editor = data.get("editor", {})
    if not _valid(editor):
        return unknown
    play = editor.get("play_mode", {})
    active = editor.get("active_scene", {})
    if not _valid(play) or not _valid(active):
        return unknown
    try:
        # Legacy flat isPlaying is a binary state. A modern transition field
        # that is missing, malformed or contradicted is not proof of Edit mode.
        if "play_mode" in editor and type(play.get("is_playing")) is not bool:
            return unknown
        playing = _one((play, data, raw), "is_playing", "isPlaying")
        changing = _one((play, data, raw), "is_changing", "isChanging",
                        default=None if "play_mode" in editor else False)
        if type(playing) is not bool or type(changing) is not bool:
            return unknown
        if not playing and play.get("is_paused"):
            return unknown
        root = _root(_one((raw, data, editor), "projectRoot", "project_root"))
        instance = _label(_one((raw, data, editor), "instance_id", "instanceId"))
        name = _label(active.get("name"))
        scene_path = _scene_path(active.get("path"))
        legacy = _label(_one((raw, data), "scene"))
        if legacy and legacy.casefold().endswith(".unity"):
            legacy_path = _scene_path(legacy)
            if scene_path and scene_path.casefold() != legacy_path.casefold():
                return unknown
            scene_path, legacy = legacy_path, None
        if name and legacy and name != legacy:
            return unknown
        name = name or legacy
        if scene_path:
            stem = PurePosixPath(scene_path).stem
            if name and name.casefold() != stem.casefold():
                return unknown
            name = name or stem
    except ValueError:
        return unknown
    return EditorState("play" if playing else "edit", changing, name, instance, now, scene_path, root)


def matches_editor_context(ws, identity: EditorIdentity | None, state: EditorState,
                           *, previous: EditorState | None = None) -> bool:
    """Check identity and current scope. Mode and freshness are separate gates."""
    if state.mode == "unknown" or not state.scene or identity is None:
        return False
    if identity.root != scope_root_key(ws.root) or state.project_root not in (None, identity.root):
        return False
    if identity.instance and state.instance and identity.instance != state.instance:
        return False
    if previous is not None:
        if (state.instance != previous.instance or state.scene != previous.scene
                or (state.scene_path or "").casefold() != (previous.scene_path or "").casefold()):
            return False
    scope = ws.active_scope()
    if state.scene_path is None:
        return scope.is_empty
    return not scope.is_file_excluded(state.scene_path.casefold())
