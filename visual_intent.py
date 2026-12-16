"""V02: plan visual evidence from admitted operation labels, never source text.

Pure decisions, not authorization or dispatch. The existing editor guards, retry
policy and V01 frame identities remain authoritative. No reads or edits here.
"""

from __future__ import annotations

from dataclasses import dataclass

from blender_bridge import is_blender_command_readonly
from unity_actions import classify_dispatch


_SCENE_TOOLS = frozenset({
    "manage_gameobject", "manage_components", "manage_material", "manage_prefabs",
    "manage_camera", "manage_graphics", "manage_vfx", "manage_texture",
    "manage_shader", "manage_animation", "manage_probuilder",
})
_EDITS = frozenset({
    "create", "modify", "delete", "duplicate", "add", "remove", "set_property",
    "move", "update", "set", "assign", "write", "attach", "detach",
})
_VIEWS = ("scene_view", "game_view", "blender")
_MISSING = {
    "scene_view": "NO_ACTIVE_SCENE_VIEW",
    "game_view": "NO_ACTIVE_GAME_VIEW",
    "blender": "NO_ACTIVE_BLENDER_VIEWPORT",
}


@dataclass(frozen=True, slots=True)
class VisualOptions:
    target: str | None = None
    fallback: str = "none"
    max_extra_frames: int = 0
    include_assertions: bool = False

    def __post_init__(self):
        if self.target is not None and not (
            type(self.target) is str and 0 < len(self.target) <= 200
            and self.target.isprintable() and self.target.strip() == self.target
        ):
            raise ValueError("target must be a non-empty object label of at most 200 characters.")
        if self.fallback not in ("none", "suggest", "capture_if_allowed"):
            raise ValueError("Unknown visual fallback.")
        # One supplemental inspection at most, never a retry loop.
        if type(self.max_extra_frames) is not int or not 0 <= self.max_extra_frames <= 1:
            raise ValueError("max_extra_frames must be 0 or 1.")
        if type(self.include_assertions) is not bool:
            raise ValueError("include_assertions must be a boolean.")

    @classmethod
    def parse(cls, value):
        if value is None:
            return cls()
        if type(value) is not dict or not value.keys() <= cls.__dataclass_fields__.keys():
            raise ValueError("Expected only target, fallback, max_extra_frames and include_assertions.")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class VisualIntent:
    kind: str
    views: tuple[str, ...] = ()
    potential_mutation: bool = True
    media_capture: bool = False


_UNKNOWN = VisualIntent("unknown")
_READ = VisualIntent("read", potential_mutation=False)
_STATE = VisualIntent("state")
_MEDIA = VisualIntent("media", media_capture=True)


def _unity_item(tool, args):
    if not isinstance(tool, str) or not isinstance(args, dict) or tool == "batch_execute":
        return _UNKNOWN
    action = args.get("action", "")
    if not isinstance(action, str):
        return _UNKNOWN
    action = action.strip().casefold()
    if ((tool in ("manage_camera", "manage_scene") and action in ("screenshot", "screenshot_multiview"))
            or (tool == "manage_ui" and action == "render_ui")):
        return _MEDIA
    if tool == "manage_graphics" and action == "stats_get":
        return _READ  # No evidence pair; does not grant a transport retry.
    if classify_dispatch(tool, args).replay_safe:
        return _READ
    if ((tool == "manage_editor" and action in ("play", "stop", "pause", "telemetry_ping"))
            or (tool, action) in {("manage_scene", "scene_view_frame"), ("read_console", "clear")}):
        return _STATE
    if tool == "manage_ui" and action in _EDITS:
        return VisualIntent("edit", ("game_view",))
    if ((tool in _SCENE_TOOLS and action in _EDITS)
            or (tool == "manage_scene" and action in ("load", "open", "create", "new", "unload"))):
        return VisualIntent("edit", ("scene_view",))
    # Arbitrary C# has no trustworthy visual target. Do not inspect its body.
    return _UNKNOWN


def classify_visual(editor, tool, args) -> VisualIntent:
    """Use the real dispatch shape; arbitrary script output and hints are ignored."""
    if not isinstance(tool, str) or tool != tool.strip() or not isinstance(args, dict):
        return _UNKNOWN
    if editor == "blender":
        if tool == "get_viewport_screenshot":
            return _MEDIA
        if tool == "execute_code":
            return VisualIntent("edit", ("blender",))
        if tool == "export_scene":
            return _STATE
        return _READ if is_blender_command_readonly(tool) else _UNKNOWN
    if editor != "unity":
        return _UNKNOWN
    if tool != "batch_execute":
        return _unity_item(tool, args)
    commands = args.get("commands")
    # The native adapter emits flat chunks of at most 25. No recursive inspection.
    if not isinstance(commands, (list, tuple)) or not 1 <= len(commands) <= 25:
        return _UNKNOWN
    items = [_unity_item(c.get("tool"), c.get("params", {})) if isinstance(c, dict) else _UNKNOWN
             for c in commands]
    views = tuple(v for v in _VIEWS if any(v in item.views for item in items))
    kind = items[0].kind if all(item == items[0] for item in items) else "mixed"
    return VisualIntent(kind, views, any(i.potential_mutation for i in items),
                        any(i.media_capture for i in items))


@dataclass(frozen=True, slots=True)
class ViewPlan:
    before: tuple[str, ...]
    uncovered_views: tuple[str, ...]


def plan_views(intent: VisualIntent, *, visual="auto", active=()) -> ViewPlan:
    """Before dispatch only: one pair per editor, preserving any pair already started."""
    if visual not in ("auto", "both", *_VIEWS) or any(v not in _VIEWS for v in (*active, *intent.views)):
        raise ValueError("Unknown visual view.")
    explicit = {"auto": (), "both": ("blender", "scene_view")}.get(visual, (visual,))
    chosen = list(active)
    uncovered = []
    for view in (*explicit, *intent.views):
        if view in chosen or view in uncovered:
            continue
        if any((v == "blender") == (view == "blender") for v in chosen):
            uncovered.append(view)
        else:
            chosen.append(view)
    return ViewPlan(tuple(chosen[len(active):]), tuple(uncovered))


@dataclass(frozen=True, slots=True)
class FallbackAccess:
    """Trusted caller facts, never populated from visual_options. Deny by default."""
    read: bool = False
    media: bool = False
    editor_state: bool = False
    read_only: bool = True
    dry_run: bool = True
    budget: bool = False
    restore_failed: bool = False  # V01 aggregate, including other editors/frames


def fallback_step(frame, options: VisualOptions, access: FallbackAccess, *,
                  probe=None, extra_frames=0) -> dict | None:
    """Plan one step from V01 facts; probe=None means not yet attempted.

    After one allowed read, pass its normalized receipt ({} on failure). No
    retry, no source substitution, no late 'before'. A separate admission and
    a new V01 identity would be required before an actual supplemental capture.
    """
    if options.fallback == "none" or access.read is not True or not isinstance(frame, dict):
        return None
    # V01 already reports RESTORE_FAILED / inspect_first. A missing-view reason
    # can coexist with that failure; neither it nor a prior probe permits more work.
    if access.restore_failed is not False or frame.get("restored") is False:
        return None
    view = frame.get("requested_source")
    if (view not in _VIEWS or frame.get("reason") != _MISSING[view]
            or frame.get("image_index", False) is not None or frame.get("actual_source") not in (None, view)):
        return None
    if view == "blender":
        method = {"method": "blender.object_info" if options.target else "blender.world_snapshot"}
    elif options.target:
        method = {"method": "unity.call_tool", "tool": "find_gameobjects"}
    elif view == "game_view":
        method = {"method": "unity.call_tool", "tool": "manage_editor", "action": "get_state"}
    else:
        method = {"method": "unity.call_tool", "tool": "manage_scene", "action": "get_active"}
    if options.fallback == "suggest":
        return {"kind": "suggest", **method}
    if (access.read_only is not False or access.dry_run is not False or access.budget is not True
            or type(extra_frames) is not int or extra_frames != 0):
        return None
    if probe is None:
        return {"kind": "probe", **method}
    if (view == "blender" or frame.get("phase") != "after" or options.target is None
            or options.max_extra_frames == 0
            or access.media is not True or access.editor_state is not True
            or not isinstance(probe, dict) or probe.get("confirmed") is not True
            or probe.get("view") != view or probe.get("target") != options.target):
        return None
    return {"kind": "supplemental", "source": view, "role": "inspection"}
