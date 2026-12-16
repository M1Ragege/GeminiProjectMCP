"""Shared classification for caching, visual checks and safe transport retries."""

from enum import Enum
from typing import Any

_UNITY_READONLY_TOOLS = frozenset({
    "find_gameobjects",
    "find_in_file",
    "get_sha",
    "validate_script",
    "get_test_job",
    "unity_docs",
    "unity_reflect",
    "debug_request_context",
    "manage_script_capabilities",
})
_UNITY_READONLY_ACTIONS: dict[str, frozenset[str]] = {
    "read_console": frozenset({"", "get"}),
    "manage_scene": frozenset({
        "get_active",
        "get_hierarchy",
        "get_build_settings",
        "get_loaded_scenes",
        "scene_view_frame",
    }),
    "manage_editor": frozenset({
        "get_state",
        "get_tags",
        "get_layers",
        "telemetry_status",
        "telemetry_ping",
    }),
    "manage_asset": frozenset({"search", "get_info", "get_components"}),
    "manage_prefabs": frozenset({"get_info", "get_hierarchy"}),
    "manage_material": frozenset({"ping", "get_material_info"}),
    "manage_packages": frozenset({"ping", "list_packages", "search_packages", "get_package_info"}),
    "manage_script": frozenset({"read"}),
    "manage_shader": frozenset({"read"}),
    "manage_ui": frozenset({"ping", "read", "get_visual_tree", "list"}),
    "manage_camera": frozenset({"ping"}),
    "manage_graphics": frozenset({"ping"}),
    "manage_physics": frozenset({"ping", "get_settings", "get_collision_matrix"}),
    "manage_profiler": frozenset({"profiler_status"}),
    "manage_tools": frozenset({"list_groups"}),
    "manage_build": frozenset({"status"}),
    "execute_code": frozenset({"get_history"}),
    "blender_bridge": frozenset({"status"}),
}


def is_unity_call_readonly(tool_name: str, arguments: Any) -> bool:
    label = (tool_name or "").strip()
    if not label:
        return False
    if label in _UNITY_READONLY_TOOLS:
        return True
    if label == "batch_execute":
        commands = arguments.get("commands") if isinstance(arguments, dict) else None
        if not isinstance(commands, (list, tuple)) or not commands:
            return False
        for cmd in commands:
            if not isinstance(cmd, dict):
                return False
            sub_tool = cmd.get("tool")
            if not isinstance(sub_tool, str) or not sub_tool.strip():
                return False
            if not is_unity_call_readonly(sub_tool, cmd.get("params")):
                return False
        return True
    ro_actions = _UNITY_READONLY_ACTIONS.get(label)
    if not ro_actions:
        return False
    action_val = arguments.get("action") if isinstance(arguments, dict) else None
    action_norm = action_val.strip().casefold() if isinstance(action_val, str) else ""
    return action_norm in ro_actions


class DispatchPolicy(Enum):
    READ = "read"
    MAY_MUTATE = "may_mutate"

    @property
    def replay_safe(self) -> bool:
        return self is DispatchPolicy.READ


class RetryDecision(Enum):
    RETRY = "retry"
    NOT_DISPATCHED = "UNITY_NOT_DISPATCHED"
    OUTCOME_UNKNOWN = "UNITY_OUTCOME_UNKNOWN"
    EXHAUSTED = "UNITY_RETRY_EXHAUSTED"


def classify_dispatch(name: str, arguments: Any) -> DispatchPolicy:
    """Stricter than caching: an ambiguous command must not be sent twice."""
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return DispatchPolicy.MAY_MUTATE
    if name == "batch_execute":
        if not arguments.keys() <= {"commands", "parallel", "fail_fast"}:
            return DispatchPolicy.MAY_MUTATE
        commands = arguments.get("commands")
        if not isinstance(commands, (list, tuple)) or not commands:
            return DispatchPolicy.MAY_MUTATE
        for command in commands:
            if not isinstance(command, dict) or not command.keys() <= {"tool", "params"}:
                return DispatchPolicy.MAY_MUTATE
            tool = command.get("tool")
            if tool == "batch_execute" or not classify_dispatch(tool, command.get("params", {})).replay_safe:
                return DispatchPolicy.MAY_MUTATE
        return DispatchPolicy.READ
    if name != name.strip() or not is_unity_call_readonly(name, arguments):
        return DispatchPolicy.MAY_MUTATE
    action = arguments.get("action", "")
    if not isinstance(action, str) or ("action" in arguments and not action.strip()):
        return DispatchPolicy.MAY_MUTATE
    if action.strip().casefold() in {"scene_view_frame", "telemetry_ping"}:
        return DispatchPolicy.MAY_MUTATE
    if name == "execute_code" and "code" in arguments:
        return DispatchPolicy.MAY_MUTATE
    return DispatchPolicy.READ


def retry_decision(policy: DispatchPolicy, *, dispatched: bool | None, reason: str,
                   remaining: float) -> RetryDecision:
    """remaining is zero when either the time budget or the attempt budget ran out."""
    if dispatched is not False and not policy.replay_safe:
        return RetryDecision.OUTCOME_UNKNOWN
    if reason in {"transport", "not_ready"} and remaining > 0:
        return RetryDecision.RETRY
    return RetryDecision.NOT_DISPATCHED if dispatched is False else RetryDecision.EXHAUSTED
