"""Zero-dependency Python AST sandbox for project queries, file edits, and Unity MCP Code Mode."""

from __future__ import annotations

import ast
import asyncio
import concurrent.futures
from contextlib import contextmanager, nullcontext
import copy as _copy
from dataclasses import dataclass, field
import fnmatch as _fnmatch
import hashlib as _hashlib
import json as _json
import math as _math
import os
from pathlib import Path
import re as _re
import sys
import time
from typing import Any

from activity_log import (
    read_entries as read_activity_entries,
    summarize_telemetry as summarize_activity_telemetry,
)
from code_nav import check_code_syntax
from diagnostics import compute_project_aliases
from workspace import SEARCH_MATCH_LIMIT, Workspace, WorkspaceError


CODE_LIMIT = 48_000
MAX_AST_NODES = 6_000
MAX_STEPS = 500_000
MAX_CALL_DEPTH = 32
MAX_STRING_LEN = 1_000_000
MAX_CONTAINER_LEN = 50_000
MAX_ALLOC_BYTES = 32 * 1024 * 1024
MAX_INT_BITS = 4_096
MAX_REGEX_LEN = 500
MAX_IO_CALLS = 300
MAX_READ_BYTES = 64 * 1024 * 1024
MAX_SEARCH_BYTES = 256 * 1024 * 1024
MAX_OUTPUT_CHARS = 64_000
MAX_STDOUT_CHARS = 16_000
DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 10.0
DEFAULT_CODE_TIMEOUT = 30.0
MAX_CODE_TIMEOUT = 120.0
DEFAULT_UNITY_CODE_TIMEOUT = DEFAULT_CODE_TIMEOUT
MAX_UNITY_CODE_TIMEOUT = MAX_CODE_TIMEOUT
MAX_UNITY_CALLS = 250
MAX_DIAG_CALLS = 30
MAX_WRITE_OPS = 50
MAX_WRITE_TEXT_LEN = 96_000
MAX_BATCH_EDITS = 50
MAX_UNITY_SEARCH_LEN = 200
MAX_UNITY_NAME_LEN = 200
MAX_UNITY_URI_LEN = 1024

_ALLOWED_RE_FLAGS = _re.IGNORECASE | _re.MULTILINE | _re.DOTALL
_UNSET = object()
_UNITY_ERR_PREFIX_RE = _re.compile(r"^\s*ERR\s*:", _re.IGNORECASE)
_UNITY_NULL_ERROR_STRINGS = frozenset({"none", "null", "false", "ok", "n/a"})
MAX_UNITY_ERRORS_RECORDED = 20
_PATH_TARGET_BUCKETS = frozenset({"edit", "read", "browse", "check", "search_path"})
_UNITY_BATCH_CHUNK_SIZE = 25
DEFAULT_UNITY_READ_CONCURRENCY = 8
MAX_UNITY_READ_CONCURRENCY = 16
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


def _is_unity_call_readonly(tool_name: str, arguments: Any) -> bool:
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
            if not _is_unity_call_readonly(sub_tool, cmd.get("params")):
                return False
        return True
    ro_actions = _UNITY_READONLY_ACTIONS.get(label)
    if not ro_actions:
        return False
    action_val = arguments.get("action") if isinstance(arguments, dict) else None
    action_norm = action_val.strip().casefold() if isinstance(action_val, str) else ""
    return action_norm in ro_actions


def _extract_editor_play_state(state: Any) -> tuple[bool, bool, str | None]:
    """Extract (is_playing, is_changing, active_scene_name) from Unity editor/state JSON."""
    if not isinstance(state, dict):
        return False, False, None
    node = state.get("data") if isinstance(state.get("data"), dict) else state
    editor = node.get("editor") if isinstance(node.get("editor"), dict) else {}
    play_mode = editor.get("play_mode") if isinstance(editor.get("play_mode"), dict) else {}

    is_playing = False
    is_changing = False
    if "is_playing" in play_mode:
        is_playing = bool(play_mode.get("is_playing"))
        is_changing = bool(play_mode.get("is_changing", False))
    elif "isPlaying" in node:
        is_playing = bool(node.get("isPlaying"))
        is_changing = bool(node.get("isChanging", False))
    elif "is_playing" in node:
        is_playing = bool(node.get("is_playing"))
        is_changing = bool(node.get("is_changing", False))
    elif "isPlaying" in state:
        is_playing = bool(state.get("isPlaying"))

    scene_name: str | None = None
    active_scene = editor.get("active_scene")
    if isinstance(active_scene, dict) and active_scene.get("name"):
        scene_name = str(active_scene["name"])
    elif isinstance(node.get("scene"), str) and node["scene"]:
        scene_name = node["scene"]
    elif isinstance(state.get("scene"), str) and state["scene"]:
        scene_name = state["scene"]
    return is_playing, is_changing, scene_name


def _cs_string_literal(value: str) -> str:
    return _json.dumps(value, ensure_ascii=False)


def _cs_string_array_expr(items: list[str]) -> str:
    if not items:
        return "new string[0]"
    return "new string[] { " + ", ".join(_cs_string_literal(item) for item in items) + " }"


def _build_inspect_scene_csharp(
    *,
    names: list[str],
    name_prefix: str,
    component: str,
    parent_path: str,
    include_inactive: bool,
    components: list[str],
    fields: list[str],
    max_objects: int,
) -> str:
    """Build a C# 6-compatible execute_code body for single-tick scene inspection."""
    names_arr = _cs_string_array_expr(names)
    comps_arr = _cs_string_array_expr(components)
    fields_arr = _cs_string_array_expr(fields)
    prefix_lit = _cs_string_literal(name_prefix)
    comp_lit = _cs_string_literal(component)
    parent_lit = _cs_string_literal(parent_path)
    inc_inactive_lit = "true" if include_inactive else "false"
    max_obj_lit = str(max_objects)

    return f"""
var nameArr = {names_arr};
var targetNames = new System.Collections.Generic.HashSet<string>(nameArr);
string namePrefix = {prefix_lit};
string reqComp = {comp_lit};
string parentPath = {parent_lit};
bool includeInactive = {inc_inactive_lit};
var inspectComps = {comps_arr};
var fieldFilters = {fields_arr};
int maxObjects = {max_obj_lit};

var scene = UnityEngine.SceneManagement.SceneManager.GetActiveScene();
var roots = scene.GetRootGameObjects();
var stack = new System.Collections.Generic.Stack<UnityEngine.Transform>();
bool parentFound = true;

if (!string.IsNullOrEmpty(parentPath)) {{
    var segs = parentPath.Trim('/').Split('/');
    var currentLevel = new System.Collections.Generic.List<UnityEngine.Transform>();
    for (int i = 0; i < roots.Length; i++) {{
        if (roots[i] != null && roots[i].name == segs[0]) {{
            currentLevel.Add(roots[i].transform);
        }}
    }}
    for (int s = 1; s < segs.Length && currentLevel.Count > 0; s++) {{
        var nextLevel = new System.Collections.Generic.List<UnityEngine.Transform>();
        for (int c = 0; c < currentLevel.Count; c++) {{
            var p = currentLevel[c];
            for (int k = 0; k < p.childCount; k++) {{
                var ch = p.GetChild(k);
                if (ch.name == segs[s]) nextLevel.Add(ch);
            }}
        }}
        currentLevel = nextLevel;
    }}
    if (currentLevel.Count == 0) {{
        parentFound = false;
    }} else {{
        for (int i = currentLevel.Count - 1; i >= 0; i--) {{
            stack.Push(currentLevel[i]);
        }}
    }}
}} else {{
    for (int i = roots.Length - 1; i >= 0; i--) {{
        if (roots[i] != null) stack.Push(roots[i].transform);
    }}
}}

var objects = new System.Collections.Generic.List<System.Collections.Generic.Dictionary<string, object>>();
int scanned = 0;
bool truncated = false;

for (int guard = 0; guard < 200000 && stack.Count > 0; guard++) {{
    var tr = stack.Pop();
    if (tr == null) continue;
    var go = tr.gameObject;
    if (!includeInactive && !go.activeSelf) continue;
    scanned++;

    bool ok = true;
    if (targetNames.Count > 0 && !targetNames.Contains(go.name)) ok = false;
    if (ok && !string.IsNullOrEmpty(namePrefix) && !go.name.StartsWith(namePrefix, System.StringComparison.OrdinalIgnoreCase)) ok = false;

    UnityEngine.Component[] allComps = null;
    if (ok && !string.IsNullOrEmpty(reqComp)) {{
        allComps = go.GetComponents<UnityEngine.Component>();
        bool hasComp = false;
        for (int c = 0; c < allComps.Length; c++) {{
            var comp = allComps[c];
            if (comp == null) continue;
            var ct = comp.GetType();
            if (string.Equals(ct.Name, reqComp, System.StringComparison.OrdinalIgnoreCase) ||
                string.Equals(ct.FullName, reqComp, System.StringComparison.OrdinalIgnoreCase)) {{
                hasComp = true;
                break;
            }}
        }}
        if (!hasComp) ok = false;
    }}

    if (ok) {{
        if (objects.Count >= maxObjects) {{
            truncated = true;
            break;
        }}
        if (allComps == null) allComps = go.GetComponents<UnityEngine.Component>();
        var pathParts = new System.Collections.Generic.List<string>();
        var cur = tr;
        for (int d = 0; d < 64 && cur != null; d++) {{
            pathParts.Add(cur.name);
            cur = cur.parent;
        }}
        pathParts.Reverse();

        var compNames = new System.Collections.Generic.List<string>();
        for (int c = 0; c < allComps.Length; c++) {{
            compNames.Add(allComps[c] != null ? allComps[c].GetType().Name : "Missing");
        }}

        var entry = new System.Collections.Generic.Dictionary<string, object> {{
            {{ "id", go.GetInstanceID() }},
            {{ "name", go.name }},
            {{ "path", string.Join("/", pathParts.ToArray()) }},
            {{ "active", go.activeSelf }},
            {{ "activeInHierarchy", go.activeInHierarchy }},
            {{ "childCount", tr.childCount }},
            {{ "componentTypes", compNames }}
        }};

        if (inspectComps.Length > 0) {{
            var compData = new System.Collections.Generic.Dictionary<string, object>();
            for (int ic = 0; ic < inspectComps.Length; ic++) {{
                string want = inspectComps[ic];
                UnityEngine.Component foundComp = null;
                for (int c = 0; c < allComps.Length; c++) {{
                    var comp = allComps[c];
                    if (comp == null) continue;
                    var ct = comp.GetType();
                    if (string.Equals(ct.Name, want, System.StringComparison.OrdinalIgnoreCase) ||
                        string.Equals(ct.FullName, want, System.StringComparison.OrdinalIgnoreCase)) {{
                        foundComp = comp;
                        break;
                    }}
                }}
                if (foundComp == null) continue;
                var rt = foundComp as UnityEngine.RectTransform;
                if (rt != null && string.Equals(want, "RectTransform", System.StringComparison.OrdinalIgnoreCase)) {{
                    compData["RectTransform"] = new System.Collections.Generic.Dictionary<string, object> {{
                        {{ "anchorMin", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", rt.anchorMin.x }}, {{ "y", rt.anchorMin.y }} }} }},
                        {{ "anchorMax", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", rt.anchorMax.x }}, {{ "y", rt.anchorMax.y }} }} }},
                        {{ "anchoredPosition", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", rt.anchoredPosition.x }}, {{ "y", rt.anchoredPosition.y }} }} }},
                        {{ "sizeDelta", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", rt.sizeDelta.x }}, {{ "y", rt.sizeDelta.y }} }} }},
                        {{ "pivot", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", rt.pivot.x }}, {{ "y", rt.pivot.y }} }} }},
                        {{ "localEulerAngles", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", rt.localEulerAngles.x }}, {{ "y", rt.localEulerAngles.y }}, {{ "z", rt.localEulerAngles.z }} }} }},
                        {{ "localScale", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", rt.localScale.x }}, {{ "y", rt.localScale.y }}, {{ "z", rt.localScale.z }} }} }}
                    }};
                    continue;
                }}
                var tf = foundComp as UnityEngine.Transform;
                if (tf != null && string.Equals(want, "Transform", System.StringComparison.OrdinalIgnoreCase)) {{
                    compData["Transform"] = new System.Collections.Generic.Dictionary<string, object> {{
                        {{ "localPosition", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", tf.localPosition.x }}, {{ "y", tf.localPosition.y }}, {{ "z", tf.localPosition.z }} }} }},
                        {{ "worldPosition", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", tf.position.x }}, {{ "y", tf.position.y }}, {{ "z", tf.position.z }} }} }},
                        {{ "localEulerAngles", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", tf.localEulerAngles.x }}, {{ "y", tf.localEulerAngles.y }}, {{ "z", tf.localEulerAngles.z }} }} }},
                        {{ "localScale", new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", tf.localScale.x }}, {{ "y", tf.localScale.y }}, {{ "z", tf.localScale.z }} }} }}
                    }};
                    continue;
                }}
                var props = new System.Collections.Generic.Dictionary<string, object>();
                var so = new UnityEditor.SerializedObject(foundComp);
                var prop = so.GetIterator();
                if (prop.NextVisible(true)) {{
                    int added = 0;
                    for (int p = 0; p < 500 && added < 40; p++) {{
                        string pname = prop.name;
                        bool keep = true;
                        if (fieldFilters.Length > 0) {{
                            keep = false;
                            for (int f = 0; f < fieldFilters.Length; f++) {{
                                if (pname.IndexOf(fieldFilters[f], System.StringComparison.OrdinalIgnoreCase) >= 0) {{
                                    keep = true;
                                    break;
                                }}
                            }}
                        }} else if (pname == "m_Script") {{
                            keep = false;
                        }}
                        if (keep) {{
                            object val = null;
                            var pt = prop.propertyType;
                            if (pt == UnityEditor.SerializedPropertyType.ObjectReference) {{
                                val = prop.objectReferenceValue != null
                                    ? prop.objectReferenceValue.name + " (" + prop.objectReferenceValue.GetInstanceID() + ")"
                                    : null;
                            }} else if (pt == UnityEditor.SerializedPropertyType.Integer) {{
                                val = prop.intValue;
                            }} else if (pt == UnityEditor.SerializedPropertyType.Boolean) {{
                                val = prop.boolValue;
                            }} else if (pt == UnityEditor.SerializedPropertyType.Float) {{
                                val = prop.floatValue;
                            }} else if (pt == UnityEditor.SerializedPropertyType.String) {{
                                val = prop.stringValue;
                            }} else if (pt == UnityEditor.SerializedPropertyType.Enum) {{
                                int eidx = prop.enumValueIndex;
                                val = (eidx >= 0 && eidx < prop.enumDisplayNames.Length)
                                    ? prop.enumDisplayNames[eidx]
                                    : eidx.ToString();
                            }} else if (pt == UnityEditor.SerializedPropertyType.Vector2) {{
                                var v2 = prop.vector2Value;
                                val = new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", v2.x }}, {{ "y", v2.y }} }};
                            }} else if (pt == UnityEditor.SerializedPropertyType.Vector3) {{
                                var v3 = prop.vector3Value;
                                val = new System.Collections.Generic.Dictionary<string, object> {{ {{ "x", v3.x }}, {{ "y", v3.y }}, {{ "z", v3.z }} }};
                            }} else if (pt == UnityEditor.SerializedPropertyType.Color) {{
                                var col = prop.colorValue;
                                val = new System.Collections.Generic.Dictionary<string, object> {{ {{ "r", col.r }}, {{ "g", col.g }}, {{ "b", col.b }}, {{ "a", col.a }} }};
                            }} else if (prop.isArray) {{
                                val = "Array[" + prop.arraySize + "]";
                            }} else {{
                                val = pt.ToString();
                            }}
                            props[pname] = val;
                            added++;
                        }}
                        if (!prop.NextVisible(false)) break;
                    }}
                }}
                compData[foundComp.GetType().Name] = props;
            }}
            entry["components"] = compData;
        }}
        objects.Add(entry);
    }}

    for (int i = tr.childCount - 1; i >= 0; i--) {{
        stack.Push(tr.GetChild(i));
    }}
}}

return new System.Collections.Generic.Dictionary<string, object> {{
    {{ "scene", scene.name }},
    {{ "parentFound", parentFound }},
    {{ "scanned", scanned }},
    {{ "matched", objects.Count }},
    {{ "truncated", truncated }},
    {{ "objects", objects }}
}};
"""

_STR_PURE_METHODS = frozenset({
    "find", "rfind", "index", "rindex", "count",
    "startswith", "endswith",
    "isalpha", "isalnum", "isdigit", "isdecimal", "isnumeric",
    "isspace", "islower", "isupper", "istitle", "isidentifier", "isascii",
})
_STR_ALLOC_METHODS = frozenset({
    "lower", "upper", "casefold", "title", "capitalize", "swapcase",
    "strip", "lstrip", "rstrip", "removeprefix", "removesuffix",
    "split", "rsplit", "splitlines", "partition", "rpartition",
})
_LIST_SIMPLE_METHODS = frozenset({"pop", "remove", "clear", "copy", "index", "count", "reverse"})
_DICT_SIMPLE_METHODS = frozenset({"get", "pop", "clear", "copy"})
_SET_SIMPLE_METHODS = frozenset({
    "remove", "discard", "pop", "clear", "copy",
    "intersection", "difference", "issubset", "issuperset", "isdisjoint",
})
_TUPLE_SIMPLE_METHODS = frozenset({"index", "count"})
_MATCH_METHODS = frozenset({"group", "groups", "groupdict", "span", "start", "end"})


class SandboxError(ValueError):
    """Fatal security, syntax, or resource-limit error inside the query sandbox."""


class _ReturnSignal(Exception):
    def __init__(self, value: Any):
        self.value = value


class _BreakSignal(Exception):
    pass


class _ContinueSignal(Exception):
    pass


class _SafeException:
    """Safe wrapper exposed for caught exceptions inside user try/except blocks."""

    def __init__(self, type_name: str, message: str):
        self._type_name = type_name
        self._message = message

    def __str__(self) -> str:
        return self._message

    def __repr__(self) -> str:
        return f"{self._type_name}({self._message!r})"


class _SafeMatch:
    """Whitelisted proxy around re.Match without exposing underlying object internals."""

    def __init__(self, match: _re.Match[str]):
        self._match = match

    def group(self, *args: Any) -> Any:
        return self._match.group(*args)

    def groups(self, default: Any = None) -> tuple[Any, ...]:
        return self._match.groups(default)

    def groupdict(self, default: Any = None) -> dict[str, Any]:
        return self._match.groupdict(default)

    def span(self, group: int | str = 0) -> tuple[int, int]:
        return self._match.span(group)

    def start(self, group: int | str = 0) -> int:
        return self._match.start(group)

    def end(self, group: int | str = 0) -> int:
        return self._match.end(group)

    def __bool__(self) -> bool:
        return True

    def __repr__(self) -> str:
        return f"<Match span={self._match.span()!r}>"


class _SafeNamespace:
    """Read-only namespace with an explicit dictionary of allowed members."""

    def __init__(self, name: str, members: dict[str, Any], *, kind: str = "module"):
        self._name = name
        self._members = members
        self._kind = kind


class _SafeIterator:
    """Bounded sandbox iterator wrapper hiding raw Python iterator/generator internals."""

    __slots__ = ("_iterator", "_sandbox", "_kind")

    def __init__(self, iterator: Any, sandbox: _Sandbox, *, kind: str = "iterator"):
        self._iterator = iterator
        self._sandbox = sandbox
        self._kind = kind

    def __iter__(self) -> _SafeIterator:
        return self

    def __next__(self) -> Any:
        sb = self._sandbox
        sb._tick()
        if sb.call_depth >= MAX_CALL_DEPTH:
            raise SandboxError(f"Maximum recursion depth ({MAX_CALL_DEPTH}) exceeded.")
        sb.call_depth += 1
        try:
            return next(self._iterator)
        finally:
            sb.call_depth -= 1

    def __repr__(self) -> str:
        return f"<{self._kind}>"


class _SafeTypeCallable:
    """Callable built-in type wrapper with an explicit allowlist of classmethods."""

    __slots__ = ("_name", "_ctor", "_methods")

    def __init__(self, name: str, ctor: Callable[..., Any], methods: dict[str, Callable[..., Any]]):
        self._name = name
        self._ctor = ctor
        self._methods = methods

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._ctor(*args, **kwargs)

    def __repr__(self) -> str:
        return f"<class '{self._name}'>"

    def __repr__(self) -> str:
        return f"<{self._kind} {self._name!r}>"


@dataclass
class _Frame:
    variables: dict[str, Any]
    globals_declared: set[str] = field(default_factory=set)
    nonlocals_declared: set[str] = field(default_factory=set)


@dataclass
class _UserFunction:
    name: str
    args: ast.arguments
    body: list[ast.stmt]
    closure: tuple[_Frame, ...]
    defaults: list[Any]
    kw_defaults: list[Any]
    is_lambda: bool = False


_SAFE_EXCEPTION_TYPES: dict[str, tuple[type[BaseException], ...]] = {
    "Exception": (Exception,),
    "AssertionError": (AssertionError,),
    "ValueError": (ValueError,),
    "TypeError": (TypeError,),
    "KeyError": (KeyError,),
    "IndexError": (IndexError,),
    "ZeroDivisionError": (ZeroDivisionError,),
    "AttributeError": (AttributeError,),
    "NameError": (NameError,),
    "OverflowError": (OverflowError,),
    "StopIteration": (StopIteration,),
    "NotImplementedError": (NotImplementedError,),
    "LookupError": (LookupError,),
    "ArithmeticError": (ArithmeticError,),
    "RuntimeError": (RuntimeError,),
    "FileNotFoundError": (FileNotFoundError,),
    "OSError": (OSError,),
    "WorkspaceError": (WorkspaceError,),
}


class _ExceptionToken:
    """Safe token representing an allowed exception type in try/except."""

    def __init__(self, name: str, types: tuple[type[BaseException], ...]):
        self._name = name
        self._types = types

    def __repr__(self) -> str:
        return f"<exception {self._name!r}>"


def _check_name(name: str) -> None:
    if name.startswith("__") and name.endswith("__"):
        raise SandboxError(f"Access to dunder name '{name}' is not allowed.")


def _check_int(value: Any) -> Any:
    if isinstance(value, int) and not isinstance(value, bool) and value.bit_length() > MAX_INT_BITS:
        raise SandboxError("Integer result exceeds sandbox bit limit.")
    return value


def _check_string(value: str) -> str:
    if len(value) > MAX_STRING_LEN:
        raise SandboxError(f"String exceeds maximum length of {MAX_STRING_LEN} characters.")
    return value


def _check_container(value: Any) -> Any:
    if isinstance(value, (list, tuple, dict, set, range)) and len(value) > MAX_CONTAINER_LEN:
        raise SandboxError(f"Collection exceeds maximum size of {MAX_CONTAINER_LEN} items.")
    return value


def _check_width_numbers(spec: str, limit: int = 10_000) -> None:
    for number in _re.findall(r"\d+", spec):
        if int(number) > limit:
            raise SandboxError("Format width or precision is too large.")


def _safe_format_value(value: Any, conversion: int, format_spec: str) -> str:
    if conversion == 115:
        value = str(value)
    elif conversion == 114:
        value = repr(value)
    elif conversion == 97:
        value = ascii(value)
    if format_spec:
        if not isinstance(format_spec, str) or len(format_spec) > 64:
            raise SandboxError("Format specifier is too long.")
        _check_width_numbers(format_spec)
        if not isinstance(value, (int, float, str, bool, type(None))):
            raise SandboxError("Format specifiers are only allowed for primitive values.")
        formatted = format(value, format_spec)
    else:
        formatted = str(value)
    return _check_string(formatted)


def _to_json_safe(value: Any, *, depth: int = 0, counter: list[int] | None = None) -> Any:
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > MAX_CONTAINER_LEN:
        raise SandboxError("Result contains too many elements.")
    if depth > 64:
        raise SandboxError("Result nesting depth exceeds limit.")
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return _check_int(value)
    if isinstance(value, float):
        if _math.isnan(value) or _math.isinf(value):
            raise SandboxError("Result contains NaN or Infinity, which is not valid JSON.")
        return value
    if isinstance(value, (list, tuple, set, range)):
        _check_container(value)
        return [_to_json_safe(item, depth=depth + 1, counter=counter) for item in value]
    if isinstance(value, dict):
        _check_container(value)
        out: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, (str, int, float, bool, type(None))):
                raise SandboxError(f"Unsupported dict key type in result: {type(k).__name__}.")
            out[str(k)] = _to_json_safe(v, depth=depth + 1, counter=counter)
        return out
    if isinstance(value, _SafeIterator):
        raise SandboxError(f"Result contains non-JSON-serializable value of type '{value._kind}'.")
    raise SandboxError(f"Result contains non-JSON-serializable value of type '{type(value).__name__}'.")


def _first_nonempty_line(text: str) -> str:
    for raw in text.splitlines():
        cleaned = raw.strip()
        if cleaned:
            return cleaned
    return ""


def _extract_unity_dict_message(obj: dict[str, Any], default: str) -> str:
    for key in ("error", "message", "result"):
        val = obj.get(key)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and cleaned.casefold() not in _UNITY_NULL_ERROR_STRINGS:
                return cleaned
    data_val = obj.get("data")
    if isinstance(data_val, dict):
        res = data_val.get("result")
        if isinstance(res, str) and res.strip():
            return res.strip()
    return default


def _inspect_unity_value(value: Any, *, depth: int = 0) -> tuple[str, str] | None:
    if depth > 3 or value is None:
        return None
    if isinstance(value, str):
        first = _first_nonempty_line(value)
        if first and _UNITY_ERR_PREFIX_RE.match(first):
            return "err_prefix", first
        return None
    if isinstance(value, dict):
        if value.get("isError") is True or value.get("is_error") is True:
            return "is_error", _extract_unity_dict_message(value, "isError=True")
        succ = value.get("success")
        is_succ_false = (succ is False) or (isinstance(succ, str) and succ.strip().casefold() == "false")
        is_succ_true = (succ is True) or (isinstance(succ, str) and succ.strip().casefold() == "true")
        if is_succ_false:
            return "success_false", _extract_unity_dict_message(value, "success=False")
        err = value.get("error")
        if isinstance(err, str):
            cleaned_err = err.strip()
            if cleaned_err and cleaned_err.casefold() not in _UNITY_NULL_ERROR_STRINGS and not is_succ_true:
                return "error_field", cleaned_err
        data_val = value.get("data")
        if isinstance(data_val, dict):
            hit = _inspect_unity_value(data_val.get("result"), depth=depth + 1)
            if hit is not None:
                return hit
            hit = _inspect_unity_value(data_val, depth=depth + 1)
            if hit is not None:
                return hit
        elif isinstance(data_val, str):
            hit = _inspect_unity_value(data_val, depth=depth + 1)
            if hit is not None:
                return hit
        res_val = value.get("result")
        if isinstance(res_val, (str, dict)):
            hit = _inspect_unity_value(res_val, depth=depth + 1)
            if hit is not None:
                return hit
        msg_val = value.get("message")
        if isinstance(msg_val, str):
            hit = _inspect_unity_value(msg_val, depth=depth + 1)
            if hit is not None:
                return hit
    return None


def _detect_unity_logical_error(tool_name: str, payload: Any) -> dict[str, str] | None:
    if not isinstance(payload, dict):
        hit = _inspect_unity_value(payload)
        return {"tool": tool_name, "kind": hit[0], "message": hit[1][:200]} if hit else None
    if payload.get("isError") is True or payload.get("is_error") is True:
        texts = [
            block["text"].strip()
            for block in payload.get("content", ())
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip()
        ]
        msg = texts[0] if texts else _extract_unity_dict_message(payload, "isError=True")
        return {"tool": tool_name, "kind": "is_error", "message": msg[:200]}
    structured = payload.get("structured_content")
    if structured is not None:
        hit = _inspect_unity_value(structured)
        if hit is not None:
            return {"tool": tool_name, "kind": hit[0], "message": hit[1][:200]}
    content = payload.get("content")
    if isinstance(content, (list, tuple)):
        for block in content:
            if not (isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)):
                continue
            raw_text = block["text"].strip()
            if not raw_text:
                continue
            parsed: Any = _UNSET
            if raw_text[0] in ("{", "\""):
                try:
                    parsed = _json.loads(raw_text)
                except _json.JSONDecodeError:
                    parsed = _UNSET
            if parsed is not _UNSET:
                hit = _inspect_unity_value(parsed)
                if hit is not None:
                    return {"tool": tool_name, "kind": hit[0], "message": hit[1][:200]}
            else:
                hit = _inspect_unity_value(raw_text)
                if hit is not None:
                    return {"tool": tool_name, "kind": hit[0], "message": hit[1][:200]}
    elif structured is None:
        hit = _inspect_unity_value(payload)
        if hit is not None:
            return {"tool": tool_name, "kind": hit[0], "message": hit[1][:200]}
    return None


def _describe_oversized_output(json_result: Any, stdout_len: int) -> str:
    parts: list[str] = []
    if isinstance(json_result, dict) and json_result:
        sizes = []
        for key, val in json_result.items():
            sizes.append((len(_json.dumps(val, ensure_ascii=False)), key))
        sizes.sort(reverse=True)
        top = ", ".join(f"{k}={sz}" for sz, k in sizes[:5])
        parts.append(f"Largest keys: {top}.")
    elif isinstance(json_result, list):
        parts.append(f"Result is a list of {len(json_result)} items.")
    elif isinstance(json_result, str):
        parts.append(f"Result string is {len(json_result)} chars.")
    if stdout_len > 0:
        parts.append(f"stdout={stdout_len} chars.")
    return (" " + " ".join(parts)) if parts else ""


@dataclass(frozen=True)
class UnityCodeBindings:
    """Synchronous callbacks exposed to the AST sandbox for Unity MCP Code Mode."""

    url: str
    read_only: bool
    list_tools: Any
    list_resources: Any
    read_resource: Any
    call_tool: Any | None = None
    error_type: type[Exception] = RuntimeError
    max_calls: int = MAX_UNITY_CALLS
    supports_batch_execute: Any | None = None
    read_resources: Any | None = None


class _Sandbox:
    def __init__(
        self,
        workspace: Workspace | None,
        *,
        projects: tuple[Workspace, ...] | None = None,
        registry: Any | None = None,
        timeout: float,
        unity: UnityCodeBindings | None = None,
        diagnostics: Any | None = None,
        diag_error_type: type[Exception] = RuntimeError,
        max_diag_calls: int = MAX_DIAG_CALLS,
        allow_writes: bool = False,
        dry_run: bool = False,
        write_lock: Any | None = None,
        max_write_ops: int = MAX_WRITE_OPS,
        activity_log_path: Path | str | None = None,
        notify_callback: Any | None = None,
    ):
        self.registry = registry
        if registry is not None:
            all_projects = registry.workspaces()
            if not all_projects:
                raise WorkspaceError("No projects configured.")
        elif projects is None:
            if workspace is None:
                raise WorkspaceError("No workspace configured.")
            all_projects = (workspace,)
        else:
            all_projects = tuple(projects)
            if not all_projects:
                raise WorkspaceError("No projects configured.")
            if workspace is not None and workspace not in all_projects:
                all_projects = (workspace, *all_projects)
        self.workspace = workspace if workspace is not None else (
            all_projects[0] if len(all_projects) == 1 else None
        )
        self.projects = all_projects
        self.unity = unity
        self.diagnostics = diagnostics
        self.diag_error_type = diag_error_type
        self.max_diag_calls = max_diag_calls
        self.allow_writes = bool(allow_writes)
        self.dry_run = bool(dry_run)
        self.write_lock = write_lock
        self.max_write_ops = max_write_ops
        self.activity_log_path = Path(activity_log_path) if activity_log_path else None
        self.notify_callback = notify_callback
        self.deadline = time.monotonic() + timeout
        self.steps = 0
        self.call_depth = 0
        self.io_calls = 0
        self.write_ops = 0
        self.unity_calls = 0
        self.diag_calls = 0
        self.read_bytes = 0
        self.search_bytes = 0
        self.alloc_bytes = 0
        self.stdout_parts: list[str] = []
        self.stdout_chars = 0
        self._fs_ms = 0.0
        self._unity_ms = 0.0
        self._diag_ms = 0.0
        self._ops: dict[str, list[float]] = {}
        self._projects_touched: list[str] = []
        self._truncations: dict[str, int] = {}
        self._unity_errors: list[dict[str, str]] = []
        self._targets: dict[str, list[str]] = {}
        self._code_chars = 0
        self._ast_nodes = 0
        self._output_chars = 0
        self.namespaces = self._build_namespaces()
        self.builtins, self.type_map = self._build_builtins()
        self.global_frame = _Frame(dict(self.namespaces))
        self.global_frame.variables.update(self._build_workspace_api())
        if unity is not None:
            self.builtins["UnityBridgeError"] = _ExceptionToken("UnityBridgeError", (unity.error_type,))
            unity_ns, unity_globals = self._build_unity_api(unity)
            self.namespaces["unity"] = unity_ns
            self.global_frame.variables["unity"] = unity_ns
            self.global_frame.variables.update(unity_globals)
        if diagnostics is not None:
            self.builtins["DiagnosticError"] = _ExceptionToken("DiagnosticError", (diag_error_type,))
            diag_ns, diag_globals = self._build_diagnostic_api(diagnostics)
            self.namespaces["diag"] = diag_ns
            self.global_frame.variables["diag"] = diag_ns
            self.global_frame.variables.update(diag_globals)

    def _tick(self, cost: int = 1) -> None:
        self.steps += cost
        if self.steps > MAX_STEPS:
            raise SandboxError(f"Execution exceeded maximum step limit ({MAX_STEPS}).")
        if (self.steps & 63) == 0 and time.monotonic() > self.deadline:
            raise SandboxError("Execution timed out.")

    def _check_deadline(self) -> None:
        if time.monotonic() > self.deadline:
            raise SandboxError("Execution timed out.")

    def _charge_memory(self, byte_cost: int) -> None:
        if byte_cost <= 0:
            return
        self.alloc_bytes += byte_cost
        if self.alloc_bytes > MAX_ALLOC_BYTES:
            raise SandboxError(
                f"Query exceeded maximum memory budget ({MAX_ALLOC_BYTES // (1024 * 1024)} MiB)."
            )

    def _charge_string(self, text: str) -> str:
        _check_string(text)
        self._charge_memory(sys.getsizeof(text))
        return text

    def _charge_slots(self, count: int, *, per_slot: int = 16) -> None:
        if count > 0:
            self._charge_memory(count * per_slot)

    def _record_project(self, ws: Workspace) -> None:
        name = ws.root.name
        if name not in self._projects_touched:
            self._projects_touched.append(name)

    def _record_truncation(self, kind: str) -> None:
        self._truncations[kind] = self._truncations.get(kind, 0) + 1

    def _record_target(self, bucket: str, value: str) -> None:
        text = str(value or "").strip()
        if not text:
            return
        if bucket in _PATH_TARGET_BUCKETS:
            text = text.replace("\\", "/")
            if text.startswith("./") and len(text) > 2:
                text = text[2:]
        text = text[:96]
        items = self._targets.get(bucket)
        if items is None:
            self._targets[bucket] = [text]
        elif text not in items and len(items) < 8:
            items.append(text)

    def _record_unity_error(self, tool_name: str, kind: str, message: str) -> None:
        if len(self._unity_errors) >= MAX_UNITY_ERRORS_RECORDED:
            return
        self._unity_errors.append({
            "tool": str(tool_name).strip()[:80],
            "kind": str(kind).strip()[:32],
            "message": _first_nonempty_line(str(message))[:200] or str(kind),
        })

    @contextmanager
    def _measure(self, subsystem: str, op_name: str):
        started = time.perf_counter()
        try:
            yield
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            if subsystem == "fs":
                self._fs_ms += elapsed_ms
            elif subsystem == "unity":
                self._unity_ms += elapsed_ms
            elif subsystem == "diag":
                self._diag_ms += elapsed_ms
            rec = self._ops.get(op_name)
            if rec is None:
                self._ops[op_name] = [1, elapsed_ms, elapsed_ms]
            else:
                rec[0] += 1
                rec[1] += elapsed_ms
                if elapsed_ms > rec[2]:
                    rec[2] = elapsed_ms

    def build_telemetry(self, *, total_ms: float) -> dict[str, Any]:
        stats: dict[str, Any] = {
            "io_calls": self.io_calls,
            "read_bytes": self.read_bytes,
            "search_bytes": self.search_bytes,
            "alloc_bytes": self.alloc_bytes,
            "steps": self.steps,
        }
        if self.allow_writes:
            stats["write_ops"] = self.write_ops
            if self.dry_run:
                stats["dry_run"] = True
        if self.unity is not None:
            stats["unity_calls"] = self.unity_calls
        if self.diagnostics is not None:
            stats["diag_calls"] = self.diag_calls
        sandbox_ms = max(0.0, total_ms - self._fs_ms - self._unity_ms - self._diag_ms)
        timings_ms = {
            "fs": round(self._fs_ms, 2),
            "unity": round(self._unity_ms, 2),
            "diag": round(self._diag_ms, 2),
            "sandbox": round(sandbox_ms, 2),
        }
        ops_out = {
            k: {"n": int(v[0]), "ms": round(v[1], 2), "max_ms": round(v[2], 2)}
            for k, v in sorted(self._ops.items(), key=lambda kv: -kv[1][1])[:40]
        }
        out: dict[str, Any] = {
            "stats": stats,
            "timings_ms": timings_ms,
            "payload": {
                "code_chars": self._code_chars,
                "ast_nodes": self._ast_nodes,
                "output_chars": self._output_chars,
                "stdout_chars": self.stdout_chars,
            },
        }
        if ops_out:
            out["ops"] = ops_out
        if self._projects_touched:
            out["projects"] = list(self._projects_touched)
        if self._truncations:
            out["truncations"] = dict(self._truncations)
        if self._unity_errors:
            out["unity_errors"] = list(self._unity_errors)
        if self._targets:
            out["targets"] = {k: list(v) for k, v in self._targets.items()}
        return out

    def _consume_io(self, byte_count: int = 0) -> None:
        self._check_deadline()
        self.io_calls += 1
        if self.io_calls > MAX_IO_CALLS:
            raise SandboxError(f"Query exceeded maximum workspace calls ({MAX_IO_CALLS}).")
        self.read_bytes += byte_count
        if self.read_bytes > MAX_READ_BYTES:
            raise SandboxError(f"Query exceeded maximum read budget ({MAX_READ_BYTES // (1024 * 1024)} MiB).")

    def _auto_resolve_workspace_by_path(
        self,
        candidates: tuple[Workspace, ...],
        path: str | None,
        *,
        allow_parent_match: bool = False,
    ) -> Workspace | None:
        if len(candidates) <= 1 or not isinstance(path, str):
            return None
        clean = path.strip().replace("\\", "/").strip("/")
        while clean.startswith("./"):
            clean = clean[2:].lstrip("/")
        if not clean or clean == ".":
            return None

        exact_hits: list[Workspace] = []
        for ws in candidates:
            try:
                if ws.exists(clean):
                    exact_hits.append(ws)
            except (WorkspaceError, OSError):
                continue
        if len(exact_hits) == 1:
            return exact_hits[0]
        if len(exact_hits) > 1:
            aliases = compute_project_aliases([item.root for item in exact_hits])
            conflict = ", ".join(
                f"{alias} [{item.root}]" if alias else item.root.name
                for item, alias in zip(exact_hits, aliases)
            )
            raise WorkspaceError(
                f"Path '{clean}' exists in multiple projects ({conflict}). Specify a project from list_projects()."
            )

        if allow_parent_match and "/" in clean:
            parent = clean.rsplit("/", 1)[0]
            while parent and parent != ".":
                dir_hits: list[Workspace] = []
                for ws in candidates:
                    try:
                        if ws.exists(parent, kind="dir"):
                            dir_hits.append(ws)
                    except (WorkspaceError, OSError):
                        continue
                if len(dir_hits) == 1:
                    return dir_hits[0]
                if len(dir_hits) > 1:
                    break
                if "/" not in parent:
                    break
                parent = parent.rsplit("/", 1)[0]
        return None

    def _resolve_workspace(
        self,
        project: str = "",
        *,
        path: str | None = None,
        allow_parent_match: bool = False,
    ) -> Workspace:
        if not isinstance(project, str):
            raise WorkspaceError("project must be a string.")
        key = project.strip()
        if self.registry is not None:
            if not key and self.workspace is not None:
                self._record_project(self.workspace)
                return self.workspace
            if not key:
                auto_ws = self._auto_resolve_workspace_by_path(
                    self.registry.workspaces(),
                    path,
                    allow_parent_match=allow_parent_match,
                )
                if auto_ws is not None:
                    self._record_project(auto_ws)
                    return auto_ws
            ws = self.registry.resolve(key).workspace
            self._record_project(ws)
            return ws
        aliases = compute_project_aliases([item.root for item in self.projects])
        choices = ", ".join(
            f"{alias} [{item.root}]" if alias else item.root.name
            for item, alias in zip(self.projects, aliases)
        )
        if not key:
            if self.workspace is not None:
                self._record_project(self.workspace)
                return self.workspace
            if len(self.projects) == 1:
                self._record_project(self.projects[0])
                return self.projects[0]
            auto_ws = self._auto_resolve_workspace_by_path(
                self.projects,
                path,
                allow_parent_match=allow_parent_match,
            )
            if auto_ws is not None:
                self._record_project(auto_ws)
                return auto_ws
            raise WorkspaceError(f"Specify a project name, alias, or root from list_projects(). Available: {choices}.")
        norm_key = os.path.normcase(os.path.normpath(key))
        key_folded = key.casefold()
        matches = [
            (item, alias) for item, alias in zip(self.projects, aliases)
            if item.root.name.casefold() == key_folded
            or (alias is not None and alias.casefold() == key_folded)
            or os.path.normcase(str(item.root)) == norm_key
        ]
        if len(matches) > 1:
            conflict = ", ".join(
                f"'{alias}' [{item.root}]" if alias else str(item.root)
                for item, alias in matches
            )
            raise WorkspaceError(
                f"Project name is ambiguous; pass an alias or exact root from list_projects(): {conflict}."
            )
        if not matches:
            raise WorkspaceError(
                f"Use a configured project name, alias, or exact root from list_projects(). Available: {choices}."
            )
        ws = matches[0][0]
        self._record_project(ws)
        return ws

    def _is_workspace_writable(self, ws: Workspace) -> bool:
        if not self.allow_writes:
            return False
        if self.registry is not None:
            return not self.registry.is_read_only(ws)
        return True

    def _run_list_files(self, ws: Workspace, path: str, depth: int, offset: int, page_size: int) -> dict:
        self._record_project(ws)
        self._consume_io()
        if not isinstance(depth, int) or isinstance(depth, bool) or not 1 <= depth <= 12:
            raise WorkspaceError("depth must be an integer between 1 and 12.")
        if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= 1024 * 1024:
            raise WorkspaceError("offset must be a non-negative integer.")
        if not isinstance(page_size, int) or isinstance(page_size, bool) or not 1 <= page_size <= 250:
            raise WorkspaceError("page_size must be an integer between 1 and 250.")
        self._record_target("browse", path)
        with self._measure("fs", "list_files"):
            result = ws.list_files(path, offset, depth, page_size)
        if result.get("truncated"):
            self._record_truncation("list_files")
        self._charge_slots(len(result.get("entries", ())), per_slot=128)
        return result

    def _run_exists(self, ws: Workspace, path: str, kind: str = "") -> bool:
        self._record_project(ws)
        self._consume_io()
        self._record_target("browse", path)
        with self._measure("fs", "exists"):
            return ws.exists(path, kind=kind)

    def _run_walk_files(self, ws: Workspace, path: str, glob: Any, max_files: int,
                        exclude: Any = None) -> list[str]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("browse", path)
        with self._measure("fs", "walk_files"):
            files = ws.walk_files(path, glob, max_files, deadline=self.deadline, exclude=exclude)
        if len(files) >= max_files:
            self._record_truncation("walk_files")
        self._charge_slots(len(files), per_slot=96)
        return files

    def _run_search_text(self, ws: Workspace, query: Any, path: str, glob: Any, max_matches: int,
                         regex: bool = False, exclude: Any = None) -> dict:
        self._record_project(ws)
        self._consume_io()
        if (not isinstance(max_matches, int) or isinstance(max_matches, bool) or
                not 1 <= max_matches <= SEARCH_MATCH_LIMIT):
            raise WorkspaceError(f"max_matches must be between 1 and {SEARCH_MATCH_LIMIT}.")
        if isinstance(query, (list, tuple)):
            for q_item in query[:3]:
                if isinstance(q_item, str) and q_item.strip():
                    self._record_target("search", q_item.strip())
        elif isinstance(query, str) and query.strip():
            self._record_target("search", query.strip())
        if isinstance(path, str) and path.strip() not in ("", "."):
            self._record_target("search_path", path.strip())
        remaining = max(0, MAX_SEARCH_BYTES - self.search_bytes)
        with self._measure("fs", "search_text"):
            result, used_bytes = ws.search_text_with_bytes(
                path, query, glob, max_matches,
                byte_limit=remaining, deadline=self.deadline, regex=regex, exclude=exclude,
            )
        self.search_bytes += used_bytes
        if result.get("truncated"):
            reason = str(result.get("truncated_reason") or "truncated")
            self._record_truncation(f"search_text:{reason}")
        self._charge_slots(len(result.get("matches", ())), per_slot=512)
        return result

    def _run_check_syntax(self, ws: Workspace, path: str) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("check", path)
        with self._measure("fs", "check_syntax"):
            text, raw_bytes = ws.read_text_with_bytes(path, max_chars=1_000_000)
            self._consume_io_bytes(raw_bytes)
            self._charge_string(text)
            return check_code_syntax(text, path)

    def _run_file_info(self, ws: Workspace, path: str) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("read", path)
        with self._measure("fs", "file_info"):
            data, raw_bytes = ws.file_info_with_bytes(path)
        self._consume_io_bytes(raw_bytes)
        self._charge_slots(8, per_slot=32)
        return data

    def _run_file_outline(
        self,
        ws: Workspace,
        path: str,
        include_fields: bool = True,
        include_nested: bool = False,
    ) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("read", path)
        with self._measure("fs", "file_outline"):
            data, raw_bytes = ws.file_outline_with_bytes(
                path, include_fields=include_fields, include_nested=include_nested
            )
        self._consume_io_bytes(raw_bytes)
        self._charge_slots(len(data.get("symbols", ())), per_slot=192)
        return data

    def _run_read_symbol(
        self,
        ws: Workspace,
        path: str,
        name: str,
        include_attributes: bool = True,
        max_chars: int = 200_000,
    ) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("read", path)
        with self._measure("fs", "read_symbol"):
            data, raw_bytes = ws.read_symbol_with_bytes(
                path, name, include_attributes=include_attributes, max_chars=max_chars
            )
        if data.get("truncated"):
            self._record_truncation("read_symbol")
        self._consume_io_bytes(raw_bytes)
        self._charge_string(data["text"])
        self._charge_slots(12, per_slot=32)
        return data

    def _run_activity_stats(
        self,
        last_n: int = 1000,
        since_hours: float | None = None,
        session_id: str = "",
        project: str = "",
    ) -> dict[str, Any]:
        if not isinstance(last_n, int) or isinstance(last_n, bool) or not 1 <= last_n <= 5000:
            raise ValueError("last_n must be an integer between 1 and 5000.")
        if since_hours is not None:
            if not isinstance(since_hours, (int, float)) or isinstance(since_hours, bool) or since_hours < 0:
                raise ValueError("since_hours must be a non-negative number or None.")
        if not isinstance(session_id, str) or not isinstance(project, str):
            raise TypeError("session_id and project must be strings.")
        if self.activity_log_path is None:
            return {"available": False, "analyzed": 0}
        self._consume_io()
        with self._measure("fs", "activity_stats"):
            payload = summarize_activity_telemetry(
                self.activity_log_path,
                last_n=last_n,
                since_hours=float(since_hours) if since_hours is not None else None,
                session_id=session_id,
                project=project,
                code_limit=CODE_LIMIT,
                output_limit=MAX_OUTPUT_CHARS,
            )
        encoded = _json.dumps(payload, ensure_ascii=False)
        byte_size = len(encoded.encode("utf-8"))
        self._consume_io_bytes(byte_size)
        self._charge_memory(byte_size)
        return payload

    def _run_activity_logs(
        self,
        limit: int = 100,
        after_id: int = 0,
        status: str = "",
        tool: str = "",
        category: str = "",
        include_code: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 400:
            raise ValueError("limit must be an integer between 1 and 400.")
        if not isinstance(after_id, int) or isinstance(after_id, bool) or after_id < 0:
            raise ValueError("after_id must be a non-negative integer.")
        if not isinstance(status, str) or not isinstance(tool, str) or not isinstance(category, str):
            raise TypeError("status, tool, and category must be strings.")
        if not isinstance(include_code, bool):
            raise TypeError("include_code must be a bool.")
        if self.activity_log_path is None:
            return {"available": False, "entries": [], "last_id": 0, "total": 0}
        self._consume_io()
        with self._measure("fs", "activity_logs"):
            page = read_activity_entries(
                self.activity_log_path,
                after_id=after_id,
                limit=limit,
                status=status,
                tool=tool,
                category=category,
            )
        raw_entries = page.get("entries", [])
        by_tool: dict[str, int] = {}
        by_status: dict[str, int] = {}
        cleaned_entries: list[dict[str, Any]] = []
        for item in raw_entries:
            t = str(item.get("tool", ""))
            st = str(item.get("status", ""))
            by_tool[t] = by_tool.get(t, 0) + 1
            by_status[st] = by_status.get(st, 0) + 1
            if include_code:
                cleaned_entries.append(item)
            else:
                compact: dict[str, Any] = {
                    "id": item.get("id"),
                    "time": item.get("time"),
                    "tool": t,
                    "category": item.get("category"),
                    "status": st,
                    "duration_ms": item.get("duration_ms"),
                    "summary": item.get("summary"),
                }
                if item.get("has_writes"):
                    compact["has_writes"] = True
                for extra_key in (
                    "session_id",
                    "retry_of",
                    "stats",
                    "timings_ms",
                    "ops",
                    "projects",
                    "payload",
                    "truncations",
                    "unity_errors",
                    "targets",
                    "error",
                    "error_type",
                    "error_code",
                    "error_detail",
                ):
                    if extra_key in item:
                        compact[extra_key] = item[extra_key]
                args = item.get("args")
                if isinstance(args, dict) and isinstance(args.get("code"), str):
                    compact["code_preview"] = args["code"][:300]
                cleaned_entries.append(compact)
        payload: dict[str, Any] = {
            "available": True,
            "entries": cleaned_entries,
            "last_id": page.get("last_id", 0),
            "total": page.get("total", 0),
            "summary": {
                "returned": len(cleaned_entries),
                "by_tool": by_tool,
                "by_status": by_status,
                "error_count": by_status.get("error", 0),
            },
        }
        if "matched" in page:
            payload["matched"] = page["matched"]
        encoded = _json.dumps(payload, ensure_ascii=False)
        byte_size = len(encoded.encode("utf-8"))
        self._consume_io_bytes(byte_size)
        self._charge_memory(byte_size)
        return payload

    def _run_read_file(self, ws: Workspace, path: str, start_line: int, line_count: int,
                       start_column: int) -> dict:
        self._record_project(ws)
        self._consume_io()
        if not isinstance(start_line, int) or isinstance(start_line, bool) or start_line == 0:
            raise WorkspaceError("start_line must be non-zero (positive from start, negative from end).")
        if not isinstance(line_count, int) or isinstance(line_count, bool) or not 1 <= line_count <= 600:
            raise WorkspaceError("line_count must be between 1 and 600.")
        if not isinstance(start_column, int) or isinstance(start_column, bool) or start_column < 1:
            raise WorkspaceError("start_column must be >= 1.")
        self._record_target("read", path)
        with self._measure("fs", "read_file"):
            data = ws.read(path, start_line, line_count, start_column)
        if "next_column" in data:
            self._record_truncation("read_file_line")
        self._consume_io_bytes(len(data["text"].encode("utf-8")))
        self._charge_string(data["text"])
        return data

    def _run_read_text(self, ws: Workspace, path: str, max_chars: int) -> str:
        self._record_project(ws)
        self._consume_io()
        self._record_target("read", path)
        with self._measure("fs", "read_text"):
            text, raw_bytes = ws.read_text_with_bytes(path, max_chars=max_chars)
        if len(text) >= max_chars and raw_bytes > max_chars:
            self._record_truncation("read_text")
        self._consume_io_bytes(raw_bytes)
        return self._charge_string(text)

    def _run_read_version(self, ws: Workspace, path: str, max_chars: int) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("read", path)
        with self._measure("fs", "read_version"):
            data, raw_bytes = ws.read_version_with_bytes(path, max_chars=max_chars)
        if data.get("truncated"):
            self._record_truncation("read_version")
        self._consume_io_bytes(raw_bytes)
        self._charge_string(data["text"])
        self._charge_slots(8, per_slot=32)
        return data

    def _consume_write_op(self, ws: Workspace | None = None) -> None:
        self._check_deadline()
        if not self.allow_writes:
            raise SandboxError("Write operations are disabled in read-only mode.")
        if ws is not None and not self._is_workspace_writable(ws):
            raise SandboxError(f"Project '{ws.root.name}' is read-only.")
        self.write_ops += 1
        if self.write_ops > self.max_write_ops:
            raise SandboxError(f"Script exceeded maximum write operations ({self.max_write_ops}).")

    def _write_guard(self) -> Any:
        return self.write_lock if self.write_lock is not None else nullcontext()

    @staticmethod
    def _count_diff_lines(diff: str) -> tuple[int, int]:
        added = 0
        removed = 0
        for line in diff.splitlines():
            if line.startswith("+") and not line.startswith("+++ "):
                added += 1
            elif line.startswith("-") and not line.startswith("--- "):
                removed += 1
        return added, removed

    def _finish_edit(
        self,
        ws: Workspace,
        edit: Any,
        sha256: str,
        dry_run: bool,
        *,
        include_diff: bool = False,
    ) -> dict[str, Any]:
        effective_dry_run = self.dry_run or dry_run
        lines_added, lines_removed = self._count_diff_lines(edit.diff)
        if effective_dry_run:
            reply = {
                "path": edit.path,
                "written": False,
                "diff": edit.diff,
                "sha256": sha256,
                "new_sha256": _hashlib.sha256(edit.after).hexdigest(),
                "lines_added": lines_added,
                "lines_removed": lines_removed,
            }
        else:
            reply = {
                **ws.apply(edit),
                "written": True,
                "lines_added": lines_added,
                "lines_removed": lines_removed,
            }
            if include_diff:
                reply["diff"] = edit.diff
        self._consume_io_bytes(len(edit.before.raw))
        if "diff" in reply:
            self._charge_string(reply["diff"])
        self._charge_slots(10, per_slot=32)
        return reply

    def _run_replace_text(
        self,
        ws: Workspace,
        path: str,
        sha256: str,
        old_text: str,
        new_text: str,
        dry_run: bool = False,
        include_diff: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise WorkspaceError("path must be a non-empty string.")
        if not isinstance(sha256, str):
            raise WorkspaceError("sha256 must be a string.")
        if not isinstance(old_text, str) or not 1 <= len(old_text) <= MAX_WRITE_TEXT_LEN:
            raise WorkspaceError(f"old_text must be a string between 1 and {MAX_WRITE_TEXT_LEN} chars.")
        if not isinstance(new_text, str) or len(new_text) > MAX_WRITE_TEXT_LEN:
            raise WorkspaceError(f"new_text must be a string up to {MAX_WRITE_TEXT_LEN} chars.")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool.")
        if not isinstance(include_diff, bool):
            raise TypeError("include_diff must be a bool.")
        self._record_project(ws)
        self._consume_write_op(ws)
        self._record_target("edit", path)
        with self._measure("fs", "replace_text"):
            with self._write_guard():
                edit = ws.prepare_edit(path, sha256, old_text, new_text)
                return self._finish_edit(ws, edit, sha256, dry_run, include_diff=include_diff)

    def _run_batch_replace(
        self,
        ws: Workspace,
        path: str,
        sha256: str,
        edits: Any,
        dry_run: bool = False,
        include_diff: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise WorkspaceError("path must be a non-empty string.")
        if not isinstance(sha256, str):
            raise WorkspaceError("sha256 must be a string.")
        if not isinstance(edits, (list, tuple)) or not 1 <= len(edits) <= MAX_BATCH_EDITS:
            raise WorkspaceError(f"edits must be a list of 1 to {MAX_BATCH_EDITS} replacements.")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool.")
        if not isinstance(include_diff, bool):
            raise TypeError("include_diff must be a bool.")
        pairs: list[tuple[str, str]] = []
        for idx, item in enumerate(edits, 1):
            if isinstance(item, dict):
                if set(item.keys()) != {"old_text", "new_text"}:
                    raise WorkspaceError(f"Edit #{idx}: dict must have only 'old_text' and 'new_text' keys.")
                old_text, new_text = item["old_text"], item["new_text"]
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                old_text, new_text = item[0], item[1]
            else:
                raise WorkspaceError(
                    f"Edit #{idx}: expected (old_text, new_text) or {{'old_text': ..., 'new_text': ...}}."
                )
            if not isinstance(old_text, str) or not 1 <= len(old_text) <= MAX_WRITE_TEXT_LEN:
                raise WorkspaceError(
                    f"Edit #{idx}: old_text must be a string between 1 and {MAX_WRITE_TEXT_LEN} chars."
                )
            if not isinstance(new_text, str) or len(new_text) > MAX_WRITE_TEXT_LEN:
                raise WorkspaceError(f"Edit #{idx}: new_text must be a string up to {MAX_WRITE_TEXT_LEN} chars.")
            pairs.append((old_text, new_text))
        self._record_project(ws)
        self._consume_write_op(ws)
        self._record_target("edit", path)
        with self._measure("fs", "batch_replace"):
            with self._write_guard():
                edit = ws.prepare_batch_edit(path, sha256, pairs)
                return {
                    **self._finish_edit(ws, edit, sha256, dry_run, include_diff=include_diff),
                    "edits_applied": len(pairs),
                }

    def _run_replace_lines(
        self,
        ws: Workspace,
        path: str,
        sha256: str,
        start_line: int,
        end_line: int,
        new_text: str,
        dry_run: bool = False,
        include_diff: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise WorkspaceError("path must be a non-empty string.")
        if not isinstance(sha256, str):
            raise WorkspaceError("sha256 must be a string.")
        if not isinstance(start_line, int) or isinstance(start_line, bool) or start_line < 1:
            raise WorkspaceError("start_line must be an integer >= 1.")
        if not isinstance(end_line, int) or isinstance(end_line, bool) or end_line < start_line:
            raise WorkspaceError("end_line must be an integer >= start_line.")
        if not isinstance(new_text, str) or len(new_text) > MAX_WRITE_TEXT_LEN:
            raise WorkspaceError(f"new_text must be a string up to {MAX_WRITE_TEXT_LEN} chars.")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool.")
        if not isinstance(include_diff, bool):
            raise TypeError("include_diff must be a bool.")
        self._record_project(ws)
        self._consume_write_op(ws)
        self._record_target("edit", path)
        with self._measure("fs", "replace_lines"):
            with self._write_guard():
                edit = ws.prepare_line_edit(path, sha256, start_line, end_line, new_text)
                return self._finish_edit(ws, edit, sha256, dry_run, include_diff=include_diff)

    def _run_create_file(self, ws: Workspace, path: str, text: str = "", dry_run: bool = False) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise WorkspaceError("path must be a non-empty string.")
        if not isinstance(text, str) or len(text) > MAX_WRITE_TEXT_LEN:
            raise WorkspaceError(f"text must be a string up to {MAX_WRITE_TEXT_LEN} chars.")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool.")
        self._record_project(ws)
        self._consume_write_op(ws)
        effective_dry_run = self.dry_run or dry_run
        self._record_target("edit", path)
        with self._measure("fs", "create_file"):
            with self._write_guard():
                if effective_dry_run:
                    return ws.preview_create_file(path, text)
                return {**ws.create_file(path, text), "written": True}

    def _run_create_directory(self, ws: Workspace, path: str, dry_run: bool = False) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise WorkspaceError("path must be a non-empty string.")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool.")
        self._record_project(ws)
        self._consume_write_op(ws)
        effective_dry_run = self.dry_run or dry_run
        self._record_target("edit", path)
        with self._measure("fs", "create_directory"):
            with self._write_guard():
                if effective_dry_run:
                    return ws.preview_create_directory(path)
                return {**ws.create_directory(path), "written": True}

    def _run_move_file(
        self,
        ws: Workspace,
        path: str,
        destination: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise WorkspaceError("path must be a non-empty string.")
        if not isinstance(destination, str) or not destination:
            raise WorkspaceError("destination must be a non-empty string.")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool.")
        self._record_project(ws)
        self._consume_write_op(ws)
        effective_dry_run = self.dry_run or dry_run
        self._record_target("edit", f"{path} -> {destination}")
        with self._measure("fs", "move_file"):
            with self._write_guard():
                if effective_dry_run:
                    return ws.preview_move_file(path, destination)
                return {**ws.move_file(path, destination), "written": True}

    def _build_project_handle(self, ws: Workspace) -> _SafeNamespace:
        def p_exists(path: str, kind: str = "") -> bool:
            return self._run_exists(ws, path, kind=kind)

        def p_list_files(path: str = ".", depth: int = 2, offset: int = 0, page_size: int = 100) -> dict:
            return self._run_list_files(ws, path, depth, offset, page_size)

        def p_walk_files(path: str = ".", glob: Any = "*", max_files: int = 500,
                         exclude: Any = None) -> list[str]:
            return self._run_walk_files(ws, path, glob, max_files, exclude=exclude)

        def p_search_text(query: Any, path: str = ".", glob: Any = "*", max_matches: int = 30,
                          regex: bool = False, exclude: Any = None) -> dict:
            return self._run_search_text(ws, query, path, glob, max_matches, regex=regex, exclude=exclude)

        def p_read_file(path: str, start_line: int = 1, line_count: int = 120,
                        start_column: int = 1) -> dict:
            return self._run_read_file(ws, path, start_line, line_count, start_column)

        def p_read_text(path: str, max_chars: int = 200_000) -> str:
            return self._run_read_text(ws, path, max_chars)

        def p_read_version(path: str, max_chars: int = 200_000) -> dict[str, Any]:
            return self._run_read_version(ws, path, max_chars)

        def p_file_info(path: str) -> dict[str, Any]:
            return self._run_file_info(ws, path)

        def p_file_outline(
            path: str,
            include_fields: bool = True,
            include_nested: bool = False,
        ) -> dict[str, Any]:
            return self._run_file_outline(
                ws, path, include_fields=include_fields, include_nested=include_nested
            )

        def p_read_symbol(
            path: str,
            name: str,
            include_attributes: bool = True,
            max_chars: int = 200_000,
        ) -> dict[str, Any]:
            return self._run_read_symbol(
                ws, path, name, include_attributes=include_attributes, max_chars=max_chars
            )

        def p_check_syntax(path: str) -> dict[str, Any]:
            return self._run_check_syntax(ws, path)

        writable = self._is_workspace_writable(ws)
        members: dict[str, Any] = {
            "name": ws.root.name,
            "root": str(ws.root),
            "read_only": not writable,
            "exists": p_exists,
            "list_files": p_list_files,
            "walk_files": p_walk_files,
            "search_text": p_search_text,
            "read_file": p_read_file,
            "read_text": p_read_text,
            "read_version": p_read_version,
            "file_info": p_file_info,
            "file_outline": p_file_outline,
            "read_symbol": p_read_symbol,
            "check_syntax": p_check_syntax,
        }
        if writable:
            def p_replace_text(path: str, sha256: str, old_text: str, new_text: str,
                               dry_run: bool = False, include_diff: bool = False) -> dict[str, Any]:
                return self._run_replace_text(
                    ws, path, sha256, old_text, new_text, dry_run, include_diff=include_diff
                )

            def p_batch_replace(path: str, sha256: str, edits: Any,
                                dry_run: bool = False, include_diff: bool = False) -> dict[str, Any]:
                return self._run_batch_replace(
                    ws, path, sha256, edits, dry_run, include_diff=include_diff
                )

            def p_replace_lines(path: str, sha256: str, start_line: int, end_line: int,
                                new_text: str, dry_run: bool = False, include_diff: bool = False) -> dict[str, Any]:
                return self._run_replace_lines(
                    ws, path, sha256, start_line, end_line, new_text, dry_run, include_diff=include_diff
                )

            def p_create_file(path: str, text: str = "", dry_run: bool = False) -> dict[str, Any]:
                return self._run_create_file(ws, path, text, dry_run)

            def p_create_directory(path: str, dry_run: bool = False) -> dict[str, Any]:
                return self._run_create_directory(ws, path, dry_run)

            def p_move_file(path: str, destination: str, dry_run: bool = False) -> dict[str, Any]:
                return self._run_move_file(ws, path, destination, dry_run)

            members.update({
                "replace_text": p_replace_text,
                "batch_replace": p_batch_replace,
                "replace_lines": p_replace_lines,
                "create_file": p_create_file,
                "create_directory": p_create_directory,
                "move_file": p_move_file,
            })

        return _SafeNamespace(ws.root.name, members, kind="project")

    def _build_workspace_api(self) -> dict[str, Any]:
        def list_projects() -> list[dict[str, Any]]:
            if self.registry is not None:
                items = self.registry.describe()
            else:
                aliases = compute_project_aliases([ws.root for ws in self.projects])
                items = []
                for ws, alias in zip(self.projects, aliases):
                    entry: dict[str, Any] = {"name": ws.root.name, "root": str(ws.root)}
                    if alias:
                        entry["alias"] = alias
                    items.append(entry)
            self._charge_slots(len(items), per_slot=128)
            return items

        def get_project(project: str) -> _SafeNamespace:
            if not isinstance(project, str) or not project.strip():
                raise WorkspaceError("Specify a project name, alias, or root from list_projects().")
            ws = self._resolve_workspace(project)
            return self._build_project_handle(ws)

        def exists(path: str, kind: str = "", project: str = "") -> bool:
            return self._run_exists(
                self._resolve_workspace(project, path=path, allow_parent_match=True), path, kind=kind
            )

        def list_files(path: str = ".", depth: int = 2, offset: int = 0, page_size: int = 100,
                       project: str = "") -> dict:
            return self._run_list_files(
                self._resolve_workspace(project, path=path), path, depth, offset, page_size
            )

        def walk_files(path: str = ".", glob: Any = "*", max_files: int = 500,
                       project: str = "", exclude: Any = None) -> list[str]:
            return self._run_walk_files(
                self._resolve_workspace(project, path=path), path, glob, max_files, exclude=exclude
            )

        def search_text(query: Any, path: str = ".", glob: Any = "*", max_matches: int = 30,
                        project: str = "", regex: bool = False, exclude: Any = None) -> dict:
            return self._run_search_text(
                self._resolve_workspace(project, path=path), query, path, glob, max_matches,
                regex=regex, exclude=exclude,
            )

        def read_file(path: str, start_line: int = 1, line_count: int = 120, start_column: int = 1,
                      project: str = "") -> dict:
            return self._run_read_file(
                self._resolve_workspace(project, path=path), path, start_line, line_count, start_column
            )

        def read_text(path: str, max_chars: int = 200_000, project: str = "") -> str:
            return self._run_read_text(self._resolve_workspace(project, path=path), path, max_chars)

        def read_version(path: str, max_chars: int = 200_000, project: str = "") -> dict[str, Any]:
            return self._run_read_version(self._resolve_workspace(project, path=path), path, max_chars)

        def file_info(path: str, project: str = "") -> dict[str, Any]:
            return self._run_file_info(self._resolve_workspace(project, path=path), path)

        def file_outline(
            path: str,
            include_fields: bool = True,
            include_nested: bool = False,
            project: str = "",
        ) -> dict[str, Any]:
            return self._run_file_outline(
                self._resolve_workspace(project, path=path),
                path,
                include_fields=include_fields,
                include_nested=include_nested,
            )

        def read_symbol(
            path: str,
            name: str,
            include_attributes: bool = True,
            max_chars: int = 200_000,
            project: str = "",
        ) -> dict[str, Any]:
            return self._run_read_symbol(
                self._resolve_workspace(project, path=path),
                path,
                name,
                include_attributes=include_attributes,
                max_chars=max_chars,
            )

        def check_syntax(path: str, project: str = "") -> dict[str, Any]:
            return self._run_check_syntax(self._resolve_workspace(project, path=path), path)

        def available_apis() -> dict[str, Any]:
            return {
                "writes": self.allow_writes,
                "dry_run": self.dry_run,
                "unity": self.unity is not None,
                "unity_read_only": self.unity.read_only if self.unity is not None else None,
                "diag": self.diagnostics is not None,
                "activity_logs": self.activity_log_path is not None,
                "activity_stats": self.activity_log_path is not None,
                "notify_done": self.notify_callback is not None,
                "limits": {
                    "code_limit": CODE_LIMIT,
                    "max_output_chars": MAX_OUTPUT_CHARS,
                    "max_io_calls": MAX_IO_CALLS,
                    "max_read_bytes": MAX_READ_BYTES,
                    "max_search_bytes": MAX_SEARCH_BYTES,
                    "max_unity_calls": self.unity.max_calls if self.unity is not None else MAX_UNITY_CALLS,
                    "max_steps": MAX_STEPS,
                },
            }

        def activity_logs(
            limit: int = 100,
            after_id: int = 0,
            status: str = "",
            tool: str = "",
            category: str = "",
            include_code: bool = False,
        ) -> dict[str, Any]:
            return self._run_activity_logs(
                limit=limit,
                after_id=after_id,
                status=status,
                tool=tool,
                category=category,
                include_code=include_code,
            )

        def activity_stats(
            last_n: int = 1000,
            since_hours: float | None = None,
            session_id: str = "",
            project: str = "",
        ) -> dict[str, Any]:
            return self._run_activity_stats(
                last_n=last_n,
                since_hours=since_hours,
                session_id=session_id,
                project=project,
            )

        def notify_done(kind: str = "ok", message: str = "") -> dict[str, Any]:
            if not isinstance(kind, str):
                raise TypeError("kind must be a string ('ok', 'warn', or 'error').")
            if not isinstance(message, str):
                raise TypeError("message must be a string.")
            norm = kind.strip().casefold() or "ok"
            if norm not in ("ok", "warn", "warning", "error", "err", "fail", "failed"):
                raise ValueError("kind must be 'ok', 'warn', or 'error'.")
            clean_msg = message.strip()[:200]
            self._record_target("notify", clean_msg if clean_msg else norm)
            with self._measure("sandbox", "notify_done"):
                if self.notify_callback is None:
                    out: dict[str, Any] = {"notified": False, "enabled": False, "kind": norm}
                    if clean_msg:
                        out["message"] = clean_msg
                    return out
                return _to_json_safe(self.notify_callback(norm, clean_msg))

        api: dict[str, Any] = {
            "list_projects": list_projects,
            "get_project": get_project,
            "exists": exists,
            "list_files": list_files,
            "walk_files": walk_files,
            "search_text": search_text,
            "read_file": read_file,
            "read_text": read_text,
            "read_version": read_version,
            "file_info": file_info,
            "file_outline": file_outline,
            "read_symbol": read_symbol,
            "check_syntax": check_syntax,
            "available_apis": available_apis,
            "activity_logs": activity_logs,
            "activity_stats": activity_stats,
            "notify_done": notify_done,
        }
        if self.allow_writes:
            def replace_text(path: str, sha256: str, old_text: str, new_text: str,
                             dry_run: bool = False, project: str = "", include_diff: bool = False) -> dict[str, Any]:
                return self._run_replace_text(
                    self._resolve_workspace(project, path=path),
                    path, sha256, old_text, new_text, dry_run, include_diff=include_diff,
                )

            def batch_replace(path: str, sha256: str, edits: Any,
                              dry_run: bool = False, project: str = "", include_diff: bool = False) -> dict[str, Any]:
                return self._run_batch_replace(
                    self._resolve_workspace(project, path=path),
                    path, sha256, edits, dry_run, include_diff=include_diff,
                )

            def replace_lines(path: str, sha256: str, start_line: int, end_line: int,
                              new_text: str, dry_run: bool = False, project: str = "",
                              include_diff: bool = False) -> dict[str, Any]:
                return self._run_replace_lines(
                    self._resolve_workspace(project, path=path),
                    path, sha256, start_line, end_line, new_text, dry_run, include_diff=include_diff,
                )

            def create_file(path: str, text: str = "", dry_run: bool = False,
                            project: str = "") -> dict[str, Any]:
                return self._run_create_file(
                    self._resolve_workspace(project, path=path, allow_parent_match=True), path, text, dry_run
                )

            def create_directory(path: str, dry_run: bool = False, project: str = "") -> dict[str, Any]:
                return self._run_create_directory(
                    self._resolve_workspace(project, path=path, allow_parent_match=True), path, dry_run
                )

            def move_file(path: str, destination: str, dry_run: bool = False,
                          project: str = "") -> dict[str, Any]:
                return self._run_move_file(
                    self._resolve_workspace(project, path=path), path, destination, dry_run
                )

            api.update({
                "replace_text": replace_text,
                "batch_replace": batch_replace,
                "replace_lines": replace_lines,
                "create_file": create_file,
                "create_directory": create_directory,
                "move_file": move_file,
            })
        return api

    def _consume_io_bytes(self, byte_count: int) -> None:
        self.read_bytes += byte_count
        if self.read_bytes > MAX_READ_BYTES:
            raise SandboxError(f"Query exceeded maximum read budget ({MAX_READ_BYTES // (1024 * 1024)} MiB).")

    def _consume_unity_call(self) -> float:
        self._check_deadline()
        assert self.unity is not None
        self.unity_calls += 1
        if self.unity_calls > self.unity.max_calls:
            raise SandboxError(f"Script exceeded maximum Unity MCP calls ({self.unity.max_calls}).")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise SandboxError("Execution timed out.")
        return remaining

    def _charge_unity_payload(self, payload: Any, *, count_io: bool = True) -> Any:
        encoded = _json.dumps(payload, ensure_ascii=False)
        byte_size = len(encoded.encode("utf-8"))
        if count_io:
            self._consume_io_bytes(byte_size)
        self._charge_memory(byte_size)
        return payload

    def _build_unity_api(self, unity: UnityCodeBindings) -> tuple[_SafeNamespace, dict[str, Any]]:
        list_tools_cache: dict[tuple[str, bool], dict[str, Any]] = {}
        resource_cache: dict[tuple[str, bool], dict[str, Any]] = {}
        batch_execute_supported: list[bool | None] = [None]

        def list_tools(search: str = "", include_schema: bool = False, refresh: bool = False) -> dict[str, Any]:
            if not isinstance(search, str) or len(search) > MAX_UNITY_SEARCH_LEN:
                raise ValueError(f"search must be a string up to {MAX_UNITY_SEARCH_LEN} chars.")
            if not isinstance(include_schema, bool):
                raise TypeError("include_schema must be a bool.")
            if not isinstance(refresh, bool):
                raise TypeError("refresh must be a bool.")
            cache_key = (search.strip().casefold(), include_schema)
            if not refresh and cache_key in list_tools_cache:
                cached = _copy.deepcopy(list_tools_cache[cache_key])
                return self._charge_unity_payload(cached, count_io=False)
            remaining = self._consume_unity_call()
            with self._measure("unity", "unity:list_tools"):
                raw_data = unity.list_tools(search, include_schema, remaining)
            data = self._charge_unity_payload(raw_data)
            list_tools_cache[cache_key] = _copy.deepcopy(data)
            return data

        def list_resources() -> dict[str, Any]:
            remaining = self._consume_unity_call()
            with self._measure("unity", "unity:list_resources"):
                raw_data = unity.list_resources(remaining)
            return self._charge_unity_payload(raw_data)

        def read_resource(uri: str, include_binary: bool = False, refresh: bool = False) -> dict[str, Any]:
            if not isinstance(uri, str) or not 1 <= len(uri.strip()) <= MAX_UNITY_URI_LEN:
                raise ValueError(f"uri must be a non-empty string up to {MAX_UNITY_URI_LEN} chars.")
            if not isinstance(include_binary, bool):
                raise TypeError("include_binary must be a bool.")
            if not isinstance(refresh, bool):
                raise TypeError("refresh must be a bool.")
            clean_uri = uri.strip()
            cache_key = (clean_uri, include_binary)
            if not refresh and cache_key in resource_cache:
                cached = _copy.deepcopy(resource_cache[cache_key])
                return self._charge_unity_payload(cached, count_io=False)
            remaining = self._consume_unity_call()
            self._record_target("unity", f"read_resource:{clean_uri}")
            with self._measure("unity", "unity:read_resource"):
                raw_data = unity.read_resource(uri, include_binary, remaining)
            data = self._charge_unity_payload(raw_data)
            resource_cache[cache_key] = _copy.deepcopy(data)
            return data

        def _parse_resource_json(uri: str, data: dict[str, Any]) -> Any:
            texts = [
                item["text"]
                for item in data.get("contents", ())
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
            if not texts:
                raise ValueError(f"Unity resource '{uri}' did not return text content.")
            combined = texts[0] if len(texts) == 1 else "\n".join(texts)
            try:
                parsed = _json.loads(combined)
            except _json.JSONDecodeError as exc:
                raise ValueError(f"Unity resource '{uri}' did not contain valid JSON: {exc.msg}") from exc
            self._charge_memory(len(combined.encode("utf-8")))
            return _to_json_safe(parsed)

        def read_json(uri: str, refresh: bool = False) -> Any:
            data = read_resource(uri, include_binary=False, refresh=refresh)
            return _parse_resource_json(uri, data)

        def read_resources(
            uris: Any,
            as_json: bool = False,
            include_binary: bool = False,
            refresh: bool = False,
            stop_on_error: bool = True,
            max_concurrency: int = DEFAULT_UNITY_READ_CONCURRENCY,
        ) -> list[dict[str, Any]]:
            if not isinstance(uris, (list, tuple)):
                raise TypeError("uris must be a list or tuple of URI strings.")
            if not isinstance(as_json, bool):
                raise TypeError("as_json must be a bool.")
            if not isinstance(include_binary, bool):
                raise TypeError("include_binary must be a bool.")
            if not isinstance(refresh, bool):
                raise TypeError("refresh must be a bool.")
            if not isinstance(stop_on_error, bool):
                raise TypeError("stop_on_error must be a bool.")
            if (
                not isinstance(max_concurrency, int)
                or isinstance(max_concurrency, bool)
                or not 1 <= max_concurrency <= MAX_UNITY_READ_CONCURRENCY
            ):
                raise ValueError(f"max_concurrency must be an integer between 1 and {MAX_UNITY_READ_CONCURRENCY}.")
            if len(uris) > MAX_CONTAINER_LEN:
                raise SandboxError(f"Collection exceeds maximum size of {MAX_CONTAINER_LEN} items.")
            if not uris:
                return []

            cleaned_uris: list[str] = []
            for idx, uri in enumerate(uris):
                self._tick()
                if not isinstance(uri, str) or not 1 <= len(uri.strip()) <= MAX_UNITY_URI_LEN:
                    raise ValueError(
                        f"Resource URI #{idx}: uri must be a non-empty string up to {MAX_UNITY_URI_LEN} chars."
                    )
                cleaned_uris.append(uri.strip())

            eff_binary = False if as_json else include_binary
            to_fetch: list[str] = []
            seen_fetch: set[str] = set()
            for clean_uri in cleaned_uris:
                cache_key = (clean_uri, eff_binary)
                if (refresh or cache_key not in resource_cache) and clean_uri not in seen_fetch:
                    seen_fetch.add(clean_uri)
                    to_fetch.append(clean_uri)

            fetched_by_uri: dict[str, dict[str, Any]] = {}
            if to_fetch:
                remaining = self.deadline - time.monotonic()
                for clean_uri in to_fetch:
                    remaining = self._consume_unity_call()
                    self._record_target("unity", f"read_resource:{clean_uri}")
                if unity.read_resources is not None and len(to_fetch) > 1:
                    with self._measure("unity", "unity:read_resources"):
                        raw_batch = unity.read_resources(to_fetch, eff_binary, max_concurrency, remaining)
                    for pos, clean_uri in enumerate(to_fetch):
                        self._tick()
                        entry = raw_batch[pos] if pos < len(raw_batch) and isinstance(raw_batch[pos], dict) else None
                        if entry is None:
                            err_text = f"Unity read_resources did not return a result for '{clean_uri}'."
                            self._record_unity_error("read_resource", "bridge_error", err_text)
                            fetched_by_uri[clean_uri] = {"ok": False, "error": err_text}
                        elif entry.get("ok"):
                            data = self._charge_unity_payload(entry["result"])
                            resource_cache[(clean_uri, eff_binary)] = _copy.deepcopy(data)
                            fetched_by_uri[clean_uri] = {"ok": True, "data": data, "used": False}
                        else:
                            err_text = str(entry.get("error") or f"Unity resource read failed for '{clean_uri}'.")
                            err_kind = "is_error" if "iserror" in err_text.casefold() else "bridge_error"
                            self._record_unity_error("read_resource", err_kind, err_text)
                            fetched_by_uri[clean_uri] = {"ok": False, "error": err_text}
                else:
                    op_label = "unity:read_resources" if len(to_fetch) > 1 else "unity:read_resource"
                    with self._measure("unity", op_label):
                        for clean_uri in to_fetch:
                            self._tick()
                            self._check_deadline()
                            rem = self.deadline - time.monotonic()
                            try:
                                raw_data = unity.read_resource(clean_uri, eff_binary, rem)
                            except unity.error_type as exc:
                                err_text = str(exc)
                                err_kind = "is_error" if "iserror" in err_text.casefold() else "bridge_error"
                                self._record_unity_error("read_resource", err_kind, err_text)
                                fetched_by_uri[clean_uri] = {"ok": False, "error": err_text}
                            else:
                                data = self._charge_unity_payload(raw_data)
                                resource_cache[(clean_uri, eff_binary)] = _copy.deepcopy(data)
                                fetched_by_uri[clean_uri] = {"ok": True, "data": data, "used": False}

            results: list[dict[str, Any]] = []
            for idx, clean_uri in enumerate(cleaned_uris):
                self._tick()
                fetched = fetched_by_uri.get(clean_uri)
                if fetched is not None:
                    if not fetched["ok"]:
                        if stop_on_error:
                            raise unity.error_type(fetched["error"])
                        results.append({"index": idx, "uri": clean_uri, "ok": False, "error": fetched["error"]})
                        continue
                    if not fetched["used"]:
                        fetched["used"] = True
                        data = fetched["data"]
                    else:
                        data = self._charge_unity_payload(_copy.deepcopy(fetched["data"]), count_io=False)
                else:
                    cached = _copy.deepcopy(resource_cache[(clean_uri, eff_binary)])
                    data = self._charge_unity_payload(cached, count_io=False)

                if as_json:
                    try:
                        out = _parse_resource_json(clean_uri, data)
                    except ValueError as exc:
                        if stop_on_error:
                            raise
                        results.append({"index": idx, "uri": clean_uri, "ok": False, "error": str(exc)})
                        continue
                else:
                    out = data
                results.append({"index": idx, "uri": clean_uri, "ok": True, "result": out})
            self._charge_slots(len(results), per_slot=64)
            return results

        def call_tool(
            name: str,
            arguments: dict[str, Any] | None = None,
            timeout: float | None = None,
            include_binary: bool = False,
        ) -> dict[str, Any]:
            if unity.read_only or unity.call_tool is None:
                raise SandboxError("unity.call_tool is disabled in read-only mode.")
            if self.dry_run:
                raise SandboxError("unity.call_tool is disabled when dry_run=True.")
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= MAX_UNITY_NAME_LEN:
                raise ValueError(f"name must be a non-empty string up to {MAX_UNITY_NAME_LEN} chars.")
            if arguments is None:
                clean_args: dict[str, Any] = {}
            elif isinstance(arguments, dict):
                clean_args = _to_json_safe(arguments)
            else:
                raise TypeError("arguments must be a dict or None.")
            if not isinstance(include_binary, bool):
                raise TypeError("include_binary must be a bool.")
            per_call_timeout: float | None = None
            if timeout is not None:
                if (
                    not isinstance(timeout, (int, float))
                    or isinstance(timeout, bool)
                    or not 1.0 <= float(timeout) <= MAX_UNITY_CODE_TIMEOUT
                ):
                    raise ValueError(f"timeout must be between 1.0 and {MAX_UNITY_CODE_TIMEOUT} seconds.")
                per_call_timeout = float(timeout)
            remaining = self._consume_unity_call()
            tool_label = name.strip()
            action_val = clean_args.get("action") if isinstance(clean_args, dict) else None
            if isinstance(action_val, str) and action_val.strip():
                self._record_target("unity", f"{tool_label}:{action_val.strip()}")
            else:
                self._record_target("unity", tool_label)
            is_readonly_call = _is_unity_call_readonly(tool_label, clean_args)
            with self._measure("unity", f"unity:{tool_label}"):
                try:
                    data = unity.call_tool(name, clean_args, per_call_timeout, include_binary, remaining)
                except unity.error_type as exc:
                    err_text = str(exc)
                    err_kind = "is_error" if "iserror" in err_text.casefold() else "bridge_error"
                    self._record_unity_error(tool_label, err_kind, err_text)
                    raise
                finally:
                    if not is_readonly_call:
                        resource_cache.clear()
            logical_err = _detect_unity_logical_error(tool_label, data)
            if logical_err is not None:
                self._record_unity_error(logical_err["tool"], logical_err["kind"], logical_err["message"])
            return self._charge_unity_payload(data)

        def _extract_json_payload(name: str, data: dict[str, Any]) -> Any:
            if "structured_content" in data and data["structured_content"] is not None:
                return _to_json_safe(data["structured_content"])
            texts = [
                block["text"]
                for block in data.get("content", ())
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
            ]
            if not texts:
                raise ValueError(f"Unity tool '{name}' did not return JSON content.")
            combined = texts[0] if len(texts) == 1 else "\n".join(texts)
            try:
                parsed = _json.loads(combined)
                self._charge_memory(len(combined.encode("utf-8")))
                return _to_json_safe(parsed)
            except _json.JSONDecodeError:
                for chunk in texts:
                    try:
                        parsed = _json.loads(chunk)
                        self._charge_memory(len(chunk.encode("utf-8")))
                        return _to_json_safe(parsed)
                    except _json.JSONDecodeError:
                        continue
            raise ValueError(f"Unity tool '{name}' did not return valid JSON.")

        def call_json(
            name: str,
            arguments: dict[str, Any] | None = None,
            timeout: float | None = None,
        ) -> Any:
            data = call_tool(name, arguments=arguments, timeout=timeout, include_binary=False)
            return _extract_json_payload(name, data)

        def _can_use_batch_execute() -> bool:
            if batch_execute_supported[0] is not None:
                return bool(batch_execute_supported[0])
            checker = unity.supports_batch_execute
            if checker is None:
                batch_execute_supported[0] = False
                return False
            try:
                self._check_deadline()
                remaining = self.deadline - time.monotonic()
                with self._measure("unity", "unity:supports_tool"):
                    supported = bool(checker(remaining))
            except SandboxError:
                raise
            except Exception:
                supported = False
            batch_execute_supported[0] = supported
            return supported

        def _format_batch_subresult(tool_name: str, sub_result: Any, as_json: bool) -> Any:
            if as_json:
                if isinstance(sub_result, str):
                    try:
                        parsed = _json.loads(sub_result)
                        self._charge_memory(len(sub_result.encode("utf-8")))
                        return _to_json_safe(parsed)
                    except _json.JSONDecodeError as exc:
                        raise ValueError(f"Unity tool '{tool_name}' did not return valid JSON.") from exc
                return _to_json_safe(sub_result)
            if isinstance(sub_result, dict) and "content" in sub_result and "tool" in sub_result:
                return _to_json_safe(sub_result)
            sub_safe = _to_json_safe(sub_result)
            text_repr = (
                sub_safe if isinstance(sub_safe, str)
                else _json.dumps(sub_safe, ensure_ascii=False)
            )
            wrapped: dict[str, Any] = {
                "tool": tool_name,
                "content": [{"type": "text", "text": text_repr}],
            }
            if isinstance(sub_safe, dict):
                wrapped["structured_content"] = sub_safe
            return wrapped

        def _run_batch_sequential(
            parsed_specs: list[dict[str, Any]],
            *,
            stop_on_error: bool,
        ) -> list[dict[str, Any]]:
            seq_results: list[dict[str, Any]] = []
            for item in parsed_specs:
                self._tick()
                idx = item["index"]
                tool_name = item["name"]
                try:
                    if item["as_json"]:
                        out = call_json(tool_name, arguments=item["args"], timeout=item["timeout"])
                    else:
                        out = call_tool(
                            tool_name,
                            arguments=item["args"],
                            timeout=item["timeout"],
                            include_binary=item["include_binary"],
                        )
                    seq_results.append({"index": idx, "name": tool_name, "ok": True, "result": out})
                except SandboxError:
                    raise
                except (unity.error_type, ValueError) as exc:
                    if stop_on_error:
                        raise
                    seq_results.append({"index": idx, "name": tool_name, "ok": False, "error": str(exc)})
            return seq_results

        def batch(
            calls: Any,
            stop_on_error: bool = True,
            parallel: bool | None = None,
        ) -> list[dict[str, Any]]:
            if not isinstance(calls, (list, tuple)):
                raise TypeError("calls must be a list or tuple of call specs.")
            if not isinstance(stop_on_error, bool):
                raise TypeError("stop_on_error must be a bool.")
            if parallel is not None and not isinstance(parallel, bool):
                raise TypeError("parallel must be a bool or None.")
            if len(calls) > MAX_CONTAINER_LEN:
                raise SandboxError(f"Collection exceeds maximum size of {MAX_CONTAINER_LEN} items.")
            if not calls:
                return []
            if unity.read_only or unity.call_tool is None:
                raise SandboxError("unity.call_tool is disabled in read-only mode.")
            if self.dry_run:
                raise SandboxError("unity.call_tool is disabled when dry_run=True.")

            parsed_specs: list[dict[str, Any]] = []
            for idx, spec in enumerate(calls):
                self._tick()
                if isinstance(spec, dict):
                    tool_name = spec.get("name", spec.get("tool"))
                    call_args = spec.get("arguments")
                    call_timeout = spec.get("timeout")
                    as_json = spec.get("as_json", False)
                    call_include_binary = spec.get("include_binary", False)
                elif isinstance(spec, (list, tuple)) and len(spec) == 2:
                    tool_name, call_args = spec[0], spec[1]
                    call_timeout = None
                    as_json = False
                    call_include_binary = False
                else:
                    raise TypeError(
                        f"Batch call #{idx}: expected dict with 'name'/'arguments' or (name, arguments)."
                    )
                if not isinstance(as_json, bool):
                    raise TypeError(f"Batch call #{idx}: as_json must be a bool.")
                if not isinstance(call_include_binary, bool):
                    raise TypeError(f"Batch call #{idx}: include_binary must be a bool.")
                if not isinstance(tool_name, str) or not 1 <= len(tool_name.strip()) <= MAX_UNITY_NAME_LEN:
                    raise ValueError(f"name must be a non-empty string up to {MAX_UNITY_NAME_LEN} chars.")
                if call_args is None:
                    clean_args: dict[str, Any] = {}
                elif isinstance(call_args, dict):
                    clean_args = _to_json_safe(call_args)
                else:
                    raise TypeError("arguments must be a dict or None.")
                per_call_timeout: float | None = None
                if call_timeout is not None:
                    if (
                        not isinstance(call_timeout, (int, float))
                        or isinstance(call_timeout, bool)
                        or not 1.0 <= float(call_timeout) <= MAX_UNITY_CODE_TIMEOUT
                    ):
                        raise ValueError(f"timeout must be between 1.0 and {MAX_UNITY_CODE_TIMEOUT} seconds.")
                    per_call_timeout = float(call_timeout)
                parsed_specs.append({
                    "index": idx,
                    "name": tool_name.strip(),
                    "args": clean_args,
                    "timeout": per_call_timeout,
                    "as_json": as_json,
                    "include_binary": call_include_binary,
                })

            eligible_native = (
                len(parsed_specs) >= 2
                and all(
                    not item["include_binary"] and item["name"] != "batch_execute"
                    for item in parsed_specs
                )
                and _can_use_batch_execute()
            )
            if not eligible_native:
                results = _run_batch_sequential(parsed_specs, stop_on_error=stop_on_error)
                self._charge_slots(len(results), per_slot=64)
                return results

            results: list[dict[str, Any]] = []
            for start in range(0, len(parsed_specs), _UNITY_BATCH_CHUNK_SIZE):
                chunk = parsed_specs[start:start + _UNITY_BATCH_CHUNK_SIZE]
                if len(chunk) == 1:
                    results.extend(_run_batch_sequential(chunk, stop_on_error=stop_on_error))
                    continue
                commands = [{"tool": item["name"], "params": item["args"]} for item in chunk]
                chunk_readonly = all(_is_unity_call_readonly(item["name"], item["args"]) for item in chunk)
                chunk_parallel = chunk_readonly if parallel is None else parallel
                explicit_timeouts = [item["timeout"] for item in chunk if item["timeout"] is not None]
                chunk_timeout = max(explicit_timeouts) if explicit_timeouts else None
                batch_args = {
                    "commands": commands,
                    "parallel": chunk_parallel,
                    "fail_fast": stop_on_error,
                }
                remaining = self._consume_unity_call()
                self._record_target("unity", "batch_execute")
                try:
                    with self._measure("unity", "unity:batch_execute"):
                        raw_data = unity.call_tool("batch_execute", batch_args, chunk_timeout, False, remaining)
                except unity.error_type as exc:
                    err_text = str(exc)
                    low_err = err_text.casefold()
                    if any(tok in low_err for tok in ("unknown tool", "not found", "unsupported", "disabled")):
                        batch_execute_supported[0] = False
                        results.extend(_run_batch_sequential(parsed_specs[start:], stop_on_error=stop_on_error))
                        break
                    err_kind = "is_error" if "iserror" in low_err else "bridge_error"
                    self._record_unity_error("batch_execute", err_kind, err_text)
                    raise
                finally:
                    if not chunk_readonly:
                        resource_cache.clear()

                charged_data = self._charge_unity_payload(raw_data)
                try:
                    decoded = _extract_json_payload("batch_execute", charged_data)
                except ValueError:
                    batch_execute_supported[0] = False
                    results.extend(_run_batch_sequential(parsed_specs[start:], stop_on_error=stop_on_error))
                    break

                batch_items = None
                if isinstance(decoded, dict):
                    data_node = decoded.get("data")
                    if isinstance(data_node, dict) and isinstance(data_node.get("results"), list):
                        batch_items = data_node["results"]
                    elif isinstance(decoded.get("results"), list):
                        batch_items = decoded["results"]
                if not isinstance(batch_items, list):
                    batch_execute_supported[0] = False
                    results.extend(_run_batch_sequential(parsed_specs[start:], stop_on_error=stop_on_error))
                    break

                for pos, item in enumerate(chunk):
                    self._tick()
                    idx = item["index"]
                    tool_name = item["name"]
                    if pos >= len(batch_items) or not isinstance(batch_items[pos], dict):
                        err_msg = f"Unity batch_execute did not return a result for command '{tool_name}'."
                        self._record_unity_error(tool_name, "bridge_error", err_msg)
                        if stop_on_error:
                            raise unity.error_type(err_msg)
                        results.append({"index": idx, "name": tool_name, "ok": False, "error": err_msg})
                        continue
                    entry = batch_items[pos]
                    succeeded = entry.get("callSucceeded")
                    if succeeded is None:
                        succeeded = entry.get("ok")
                    if succeeded is None:
                        succeeded = entry.get("success", True)
                    if succeeded is False:
                        err_msg = str(
                            entry.get("error")
                            or entry.get("message")
                            or f"Unity batch command '{tool_name}' failed."
                        )
                        self._record_unity_error(tool_name, "success_false", err_msg)
                        if stop_on_error:
                            raise unity.error_type(f"Unity MCP tool '{tool_name}' failed: {err_msg}")
                        results.append({"index": idx, "name": tool_name, "ok": False, "error": err_msg})
                        continue
                    sub_result = entry.get("result")
                    sub_logical = _detect_unity_logical_error(tool_name, sub_result)
                    if sub_logical is not None:
                        self._record_unity_error(sub_logical["tool"], sub_logical["kind"], sub_logical["message"])
                    try:
                        out = _format_batch_subresult(tool_name, sub_result, item["as_json"])
                        results.append({"index": idx, "name": tool_name, "ok": True, "result": out})
                    except ValueError as exc:
                        if stop_on_error:
                            raise
                        results.append({"index": idx, "name": tool_name, "ok": False, "error": str(exc)})
            self._charge_slots(len(results), per_slot=64)
            return results

        def ensure_edit_mode(wait_seconds: float = 5.0) -> dict[str, Any]:
            if (
                not isinstance(wait_seconds, (int, float))
                or isinstance(wait_seconds, bool)
                or not 0.0 <= float(wait_seconds) <= 30.0
            ):
                raise ValueError("wait_seconds must be a number between 0.0 and 30.0.")
            state = read_json("mcpforunity://editor/state", refresh=True)
            is_playing, is_changing, scene_name = _extract_editor_play_state(state)
            if not is_playing and not is_changing:
                return {
                    "in_edit_mode": True,
                    "was_playing": False,
                    "stopped": False,
                    "active_scene": scene_name,
                }
            if unity.read_only or unity.call_tool is None:
                raise SandboxError("unity.ensure_edit_mode cannot stop Play Mode in read-only mode.")
            if self.dry_run:
                raise SandboxError("unity.ensure_edit_mode cannot stop Play Mode when dry_run=True.")
            call_json("manage_editor", {"action": "stop"})
            poll_deadline = min(self.deadline, time.monotonic() + float(wait_seconds))
            polls = 0
            while True:
                self._check_deadline()
                polls += 1
                state = read_json("mcpforunity://editor/state", refresh=True)
                is_playing, is_changing, scene_name = _extract_editor_play_state(state)
                if not is_playing and not is_changing:
                    return {
                        "in_edit_mode": True,
                        "was_playing": True,
                        "stopped": True,
                        "polls": polls,
                        "active_scene": scene_name,
                    }
                if time.monotonic() >= poll_deadline:
                    return {
                        "in_edit_mode": False,
                        "was_playing": True,
                        "stopped": True,
                        "polls": polls,
                        "active_scene": scene_name,
                    }
                time.sleep(min(0.15, max(0.01, poll_deadline - time.monotonic())))

        def read_console_unique(
            types: Any = None,
            count: int = 50,
            filter_text: str | None = None,
            include_stacktrace: bool = False,
        ) -> dict[str, Any]:
            if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 200:
                raise ValueError("count must be an integer between 1 and 200.")
            if not isinstance(include_stacktrace, bool):
                raise TypeError("include_stacktrace must be a bool.")
            args: dict[str, Any] = {"action": "get", "count": str(count)}
            if types is not None:
                raw_types = [types] if isinstance(types, str) else list(types) if isinstance(types, (list, tuple)) else None
                if raw_types is None or not raw_types:
                    raise TypeError("types must be a string, list of strings, or None.")
                allowed_types = {"error", "warning", "log", "all"}
                norm_types: list[str] = []
                for t in raw_types:
                    if not isinstance(t, str) or t.strip().casefold() not in allowed_types:
                        raise ValueError("Each console type must be one of: error, warning, log, all.")
                    norm_types.append(t.strip().casefold())
                args["types"] = norm_types
            if filter_text is not None:
                if not isinstance(filter_text, str) or len(filter_text) > 200:
                    raise ValueError("filter_text must be a string up to 200 chars.")
                if filter_text:
                    args["filter_text"] = filter_text
            if include_stacktrace:
                args["include_stacktrace"] = True

            resp = call_json("read_console", args)
            if isinstance(resp, list):
                raw_entries = resp
                ok_flag = True
            elif isinstance(resp, dict):
                ok_flag = bool(resp.get("success", True))
                cand = resp.get("data")
                if not isinstance(cand, list):
                    cand = resp.get("entries")
                raw_entries = cand if isinstance(cand, list) else []
            else:
                raw_entries = []
                ok_flag = True

            grouped: dict[tuple[str, str], dict[str, Any]] = {}
            for item in raw_entries:
                self._tick()
                if isinstance(item, dict):
                    msg_raw = str(item.get("message") or item.get("text") or "").strip()
                    etype = str(item.get("type") or item.get("level") or "").strip()
                    stack = str(item.get("stackTrace") or item.get("stacktrace") or "").strip()
                else:
                    msg_raw = str(item).strip()
                    etype = ""
                    stack = ""
                norm_msg = msg_raw.replace("\r\n", "\n").replace("\r", "\n")
                key = (etype.casefold(), norm_msg)
                bucket = grouped.get(key)
                if bucket is None:
                    entry: dict[str, Any] = {"message": norm_msg, "count": 1}
                    if etype:
                        entry["type"] = etype
                    if include_stacktrace and stack:
                        entry["stacktrace"] = stack
                    grouped[key] = entry
                else:
                    bucket["count"] += 1

            entries_list = list(grouped.values())
            self._charge_slots(len(entries_list), per_slot=64)
            return {
                "success": ok_flag,
                "total_raw": len(raw_entries),
                "unique_count": len(entries_list),
                "duplicates_collapsed": max(0, len(raw_entries) - len(entries_list)),
                "entries": entries_list,
            }

        def inspect_scene(
            names: Any = None,
            name_prefix: str | None = None,
            component: str | None = None,
            parent_path: str | None = None,
            include_inactive: bool = True,
            components: Any = None,
            fields: Any = None,
            max_objects: int = 50,
        ) -> dict[str, Any]:
            def _norm_str_list(val: Any, param: str, max_items: int = 100) -> list[str]:
                if val is None:
                    return []
                if isinstance(val, str):
                    items = [val]
                elif isinstance(val, (list, tuple)):
                    items = list(val)
                else:
                    raise TypeError(f"{param} must be a string, list of strings, or None.")
                if len(items) > max_items:
                    raise ValueError(f"{param} exceeds maximum of {max_items} items.")
                out: list[str] = []
                for s in items:
                    if not isinstance(s, str) or not 1 <= len(s.strip()) <= 200:
                        raise ValueError(f"Each item in {param} must be a non-empty string up to 200 chars.")
                    out.append(s.strip())
                return out

            if not isinstance(include_inactive, bool):
                raise TypeError("include_inactive must be a bool.")
            if not isinstance(max_objects, int) or isinstance(max_objects, bool) or not 1 <= max_objects <= 200:
                raise ValueError("max_objects must be an integer between 1 and 200.")
            for opt_val, opt_name in ((name_prefix, "name_prefix"), (component, "component"), (parent_path, "parent_path")):
                if opt_val is not None and (not isinstance(opt_val, str) or len(opt_val.strip()) > 200):
                    raise ValueError(f"{opt_name} must be a string up to 200 chars or None.")

            clean_names = _norm_str_list(names, "names")
            clean_comps = _norm_str_list(components, "components", max_items=20)
            clean_fields = _norm_str_list(fields, "fields", max_items=40)
            clean_prefix = (name_prefix or "").strip()
            clean_comp = (component or "").strip()
            clean_parent = (parent_path or "").strip()
            if not clean_comps and clean_fields and clean_comp:
                clean_comps = [clean_comp]

            cs_code = _build_inspect_scene_csharp(
                names=clean_names,
                name_prefix=clean_prefix,
                component=clean_comp,
                parent_path=clean_parent,
                include_inactive=include_inactive,
                components=clean_comps,
                fields=clean_fields,
                max_objects=max_objects,
            )
            exec_res = call_json("execute_code", {"action": "execute", "code": cs_code})
            if isinstance(exec_res, dict):
                if exec_res.get("success") is False:
                    return {
                        "success": False,
                        "error": exec_res.get("error") or exec_res.get("message") or "inspect_scene failed",
                        "objects": [],
                    }
                data_node = exec_res.get("data")
                if isinstance(data_node, dict) and isinstance(data_node.get("result"), dict):
                    inner = dict(data_node["result"])
                    inner["success"] = True
                    return inner
            return _to_json_safe(exec_res)

        for _fn_name, _fn_obj in (
            ("list_tools", list_tools),
            ("list_resources", list_resources),
            ("read_resource", read_resource),
            ("read_resources", read_resources),
            ("read_json", read_json),
            ("call_tool", call_tool),
            ("call_json", call_json),
            ("batch", batch),
            ("ensure_edit_mode", ensure_edit_mode),
            ("read_console_unique", read_console_unique),
            ("inspect_scene", inspect_scene),
        ):
            _fn_obj.__qualname__ = f"unity.{_fn_name}"

        unity_ns = _SafeNamespace(
            "unity",
            {
                "url": unity.url,
                "read_only": unity.read_only,
                "list_tools": list_tools,
                "list_resources": list_resources,
                "read_resource": read_resource,
                "read_resources": read_resources,
                "read_json": read_json,
                "call_tool": call_tool,
                "call_json": call_json,
                "batch": batch,
                "ensure_edit_mode": ensure_edit_mode,
                "read_console_unique": read_console_unique,
                "inspect_scene": inspect_scene,
            },
            kind="unity",
        )
        aliases = {
            "unity_list_tools": list_tools,
            "unity_list_resources": list_resources,
            "unity_read_resource": read_resource,
            "unity_read_resources": read_resources,
            "unity_read_json": read_json,
            "unity_call_tool": call_tool,
            "unity_call_json": call_json,
            "unity_batch": batch,
            "unity_ensure_edit_mode": ensure_edit_mode,
            "unity_read_console_unique": read_console_unique,
            "unity_inspect_scene": inspect_scene,
        }
        return unity_ns, aliases

    def _consume_diag_call(self) -> float:
        self._check_deadline()
        self.diag_calls += 1
        if self.diag_calls > self.max_diag_calls:
            raise SandboxError(f"Script exceeded maximum diagnostic calls ({self.max_diag_calls}).")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise SandboxError("Execution timed out.")
        return remaining

    def _charge_diag_payload(self, payload: Any) -> Any:
        encoded = _json.dumps(payload, ensure_ascii=False)
        byte_size = len(encoded.encode("utf-8"))
        self._consume_io_bytes(byte_size)
        self._charge_memory(byte_size)
        return payload

    def _build_diagnostic_api(self, diagnostics: Any) -> tuple[_SafeNamespace, dict[str, Any]]:
        def find_folders(
            query: str,
            scope: str = "auto",
            max_results: int = 20,
            max_depth: int = 4,
            timeout: float = 3.0,
        ) -> dict[str, Any]:
            remaining = self._consume_diag_call()
            if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
                raise ValueError("timeout must be a number.")
            effective_timeout = min(float(timeout), max(0.2, remaining))
            with self._measure("diag", "diag:find_folders"):
                raw = diagnostics.find_folders(
                    query,
                    scope=scope,
                    max_results=max_results,
                    max_depth=max_depth,
                    timeout=effective_timeout,
                )
            return self._charge_diag_payload(raw)

        def request_folder_access(
            path: str,
            reason: str = "",
            ttl_minutes: int = 60,
        ) -> dict[str, Any]:
            if self.dry_run:
                raise SandboxError("diag.request_folder_access is disabled when dry_run=True.")
            self._consume_diag_call()
            with self._measure("diag", "diag:request_folder_access"):
                raw = diagnostics.request_folder_access(path, reason=reason, ttl_minutes=ttl_minutes)
            return self._charge_diag_payload(raw)

        def revoke_folder_access(project: str) -> dict[str, Any]:
            if self.dry_run:
                raise SandboxError("diag.revoke_folder_access is disabled when dry_run=True.")
            self._consume_diag_call()
            with self._measure("diag", "diag:revoke_folder_access"):
                raw = diagnostics.revoke_folder_access(project)
            return self._charge_diag_payload(raw)

        def sys_info() -> dict[str, Any]:
            self._consume_diag_call()
            with self._measure("diag", "diag:sys_info"):
                raw = diagnostics.get_sys_info()
            return self._charge_diag_payload(raw)

        def disks() -> dict[str, Any]:
            self._consume_diag_call()
            with self._measure("diag", "diag:disks"):
                raw = diagnostics.get_disks()
            return self._charge_diag_payload(raw)

        def processes(name: str = "", sort_by: str = "memory", limit: int = 30) -> dict[str, Any]:
            self._consume_diag_call()
            with self._measure("diag", "diag:processes"):
                raw = diagnostics.list_processes(name=name, sort_by=sort_by, limit=limit)
            return self._charge_diag_payload(raw)

        def ports(port: int | None = None, limit: int = 50) -> dict[str, Any]:
            self._consume_diag_call()
            with self._measure("diag", "diag:ports"):
                raw = diagnostics.list_ports(port=port, limit=limit)
            return self._charge_diag_payload(raw)

        def event_logs(
            log: str = "Application",
            level: str = "Error",
            hours: int = 24,
            limit: int = 20,
            source: str = "",
        ) -> dict[str, Any]:
            self._consume_diag_call()
            with self._measure("diag", "diag:event_logs"):
                raw = diagnostics.read_event_logs(
                    log=log, level=level, hours=hours, limit=limit, source=source
                )
            return self._charge_diag_payload(raw)

        diag_ns = _SafeNamespace(
            "diag",
            {
                "find_folders": find_folders,
                "request_folder_access": request_folder_access,
                "revoke_folder_access": revoke_folder_access,
                "sys_info": sys_info,
                "disks": disks,
                "processes": processes,
                "ports": ports,
                "event_logs": event_logs,
            },
            kind="diagnostics",
        )
        aliases = {
            "find_folders": find_folders,
            "request_folder_access": request_folder_access,
            "revoke_folder_access": revoke_folder_access,
            "sys_info": sys_info,
            "list_disks": disks,
            "list_processes": processes,
            "list_ports": ports,
            "event_logs": event_logs,
        }
        return diag_ns, aliases

    def _build_namespaces(self) -> dict[str, _SafeNamespace]:
        def check_regex(pattern: Any, string: Any, flags: Any) -> int:
            self._check_deadline()
            if not isinstance(pattern, str) or len(pattern) > MAX_REGEX_LEN:
                raise SandboxError(f"Regex pattern must be a string up to {MAX_REGEX_LEN} chars.")
            if not isinstance(string, str) or len(string) > MAX_STRING_LEN:
                raise SandboxError("Regex input string is invalid or too long.")
            if not isinstance(flags, int) or isinstance(flags, bool) or (flags & ~_ALLOWED_RE_FLAGS):
                raise SandboxError("Only re.IGNORECASE, re.MULTILINE, and re.DOTALL flags are allowed.")
            return flags

        def re_search(pattern: str, string: str, flags: int = 0) -> _SafeMatch | None:
            checked_flags = check_regex(pattern, string, flags)
            match = _re.search(pattern, string, checked_flags)
            self._check_deadline()
            return _SafeMatch(match) if match is not None else None

        def re_match(pattern: str, string: str, flags: int = 0) -> _SafeMatch | None:
            checked_flags = check_regex(pattern, string, flags)
            match = _re.match(pattern, string, checked_flags)
            self._check_deadline()
            return _SafeMatch(match) if match is not None else None

        def re_fullmatch(pattern: str, string: str, flags: int = 0) -> _SafeMatch | None:
            checked_flags = check_regex(pattern, string, flags)
            match = _re.fullmatch(pattern, string, checked_flags)
            self._check_deadline()
            return _SafeMatch(match) if match is not None else None

        def re_findall(pattern: str, string: str, flags: int = 0) -> list[Any]:
            checked_flags = check_regex(pattern, string, flags)
            results: list[Any] = []
            for match in _re.finditer(pattern, string, checked_flags):
                self._tick()
                groups = match.groups()
                if not groups:
                    item: Any = self._charge_string(match.group(0))
                elif len(groups) == 1:
                    val = groups[0]
                    item = self._charge_string(val) if isinstance(val, str) else val
                else:
                    for part in groups:
                        if isinstance(part, str):
                            self._charge_string(part)
                    self._charge_slots(len(groups))
                    item = groups
                results.append(item)
                self._charge_slots(1)
                if len(results) > MAX_CONTAINER_LEN:
                    raise SandboxError(f"re.findall exceeded {MAX_CONTAINER_LEN} matches.")
            self._check_deadline()
            return results

        def re_finditer(pattern: str, string: str, flags: int = 0) -> list[_SafeMatch]:
            checked_flags = check_regex(pattern, string, flags)
            results: list[_SafeMatch] = []
            for match in _re.finditer(pattern, string, checked_flags):
                self._tick()
                results.append(_SafeMatch(match))
                self._charge_slots(1, per_slot=64)
                if len(results) > MAX_CONTAINER_LEN:
                    raise SandboxError(f"re.finditer exceeded {MAX_CONTAINER_LEN} matches.")
            self._check_deadline()
            return results

        def re_sub(pattern: str, repl: Any, string: str, count: int = 0, flags: int = 0) -> str:
            checked_flags = check_regex(pattern, string, flags)
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise SandboxError("re.sub count must be a non-negative integer.")
            if isinstance(repl, str):
                _check_string(repl)
                result = _re.sub(pattern, repl, string, count=count, flags=checked_flags)
            elif isinstance(repl, _UserFunction) or callable(repl):
                def _callback(match: _re.Match[str]) -> str:
                    self._tick()
                    replaced = self._call(repl, [_SafeMatch(match)], {})
                    if not isinstance(replaced, str):
                        raise TypeError("re.sub replacement callback must return str.")
                    return self._charge_string(replaced)
                result = _re.sub(pattern, _callback, string, count=count, flags=checked_flags)
            else:
                raise TypeError("re.sub repl must be str or callable.")
            self._check_deadline()
            return self._charge_string(result)

        def re_split(pattern: str, string: str, maxsplit: int = 0, flags: int = 0) -> list[Any]:
            checked_flags = check_regex(pattern, string, flags)
            if not isinstance(maxsplit, int) or isinstance(maxsplit, bool) or maxsplit < 0:
                raise SandboxError("re.split maxsplit must be a non-negative integer.")
            parts = _re.split(pattern, string, maxsplit=maxsplit, flags=checked_flags)
            self._check_deadline()
            _check_container(parts)
            self._charge_slots(len(parts))
            for part in parts:
                if isinstance(part, str):
                    self._charge_string(part)
            return parts

        def re_escape(pattern: str) -> str:
            if not isinstance(pattern, str):
                raise TypeError("re.escape requires a string.")
            return self._charge_string(_re.escape(pattern))

        def json_loads(text: str) -> Any:
            if not isinstance(text, str):
                raise TypeError("json.loads requires a string.")
            _check_string(text)
            parsed = _json.loads(text)
            _to_json_safe(parsed)
            self._charge_memory(max(64, len(text) * 2))
            return parsed

        def json_dumps(
            obj: Any,
            *,
            indent: int | str | None = None,
            sort_keys: bool = False,
            ensure_ascii: bool = False,
            separators: Any = None,
        ) -> str:
            safe_obj = _to_json_safe(obj)
            if isinstance(indent, int) and not isinstance(indent, bool) and not 0 <= indent <= 8:
                raise SandboxError("json.dumps indent must be between 0 and 8.")
            if isinstance(indent, str) and len(indent) > 8:
                raise SandboxError("json.dumps indent string is too long.")
            sep_tuple: tuple[str, str] | None = None
            if separators is not None:
                if (
                    not isinstance(separators, (list, tuple))
                    or len(separators) != 2
                    or not isinstance(separators[0], str)
                    or not isinstance(separators[1], str)
                ):
                    raise TypeError("json.dumps separators must be a 2-tuple of strings.")
                if len(separators[0]) > 8 or len(separators[1]) > 8:
                    raise SandboxError("json.dumps separator string is too long.")
                sep_tuple = (separators[0], separators[1])
            text = _json.dumps(
                safe_obj,
                ensure_ascii=bool(ensure_ascii),
                indent=indent,
                sort_keys=bool(sort_keys),
                separators=sep_tuple,
            )
            return self._charge_string(text)

        def fnmatch_filter(names: Any, pat: str) -> list[str]:
            items = self._materialize(names)
            return _fnmatch.filter(items, pat)

        return {
            "re": _SafeNamespace("re", {
                "search": re_search,
                "match": re_match,
                "fullmatch": re_fullmatch,
                "findall": re_findall,
                "finditer": re_finditer,
                "sub": re_sub,
                "split": re_split,
                "escape": re_escape,
                "I": _re.IGNORECASE,
                "IGNORECASE": _re.IGNORECASE,
                "M": _re.MULTILINE,
                "MULTILINE": _re.MULTILINE,
                "S": _re.DOTALL,
                "DOTALL": _re.DOTALL,
            }),
            "json": _SafeNamespace("json", {
                "loads": json_loads,
                "dumps": json_dumps,
            }),
            "math": _SafeNamespace("math", {
                "ceil": _math.ceil,
                "floor": _math.floor,
                "trunc": _math.trunc,
                "sqrt": _math.sqrt,
                "log": _math.log,
                "log2": _math.log2,
                "log10": _math.log10,
                "fabs": _math.fabs,
                "gcd": _math.gcd,
                "isnan": _math.isnan,
                "isinf": _math.isinf,
                "pi": _math.pi,
                "e": _math.e,
                "inf": _math.inf,
            }),
            "fnmatch": _SafeNamespace("fnmatch", {
                "fnmatch": _fnmatch.fnmatch,
                "fnmatchcase": _fnmatch.fnmatchcase,
                "filter": fnmatch_filter,
            }),
        }

    def _to_iterator(self, obj: Any) -> _SafeIterator:
        if isinstance(obj, _SafeIterator):
            return obj
        if isinstance(obj, (list, tuple, dict, set, range, str)):
            _check_container(obj)
            return _SafeIterator(iter(obj), self)
        raise TypeError(f"'{type(obj).__name__}' object is not iterable")

    def _materialize(self, iterable: Any) -> list[Any]:
        it = self._to_iterator(iterable)
        items: list[Any] = []
        for item in it:
            items.append(item)
            if len(items) > MAX_CONTAINER_LEN:
                raise SandboxError(f"Collection exceeds maximum size of {MAX_CONTAINER_LEN} items.")
        self._charge_slots(len(items))
        return items

    def _build_builtins(self) -> tuple[dict[str, Any], dict[Any, type]]:
        def safe_bool(x: Any = False) -> bool:
            return bool(x)

        def safe_int(x: Any = 0, base: Any = _UNSET) -> int:
            if isinstance(x, str) and len(x) > 1000:
                raise SandboxError("String too long for int().")
            if base is _UNSET:
                return _check_int(int(x))
            return _check_int(int(x, base))

        def safe_float(x: Any = 0.0) -> float:
            if isinstance(x, str) and len(x) > 1000:
                raise SandboxError("String too long for float().")
            return float(x)

        def safe_str(x: Any = "") -> str:
            return self._charge_string(str(x))

        def safe_repr(x: Any) -> str:
            return self._charge_string(repr(x))

        def safe_list(iterable: Any = _UNSET) -> list[Any]:
            return [] if iterable is _UNSET else self._materialize(iterable)

        def safe_tuple(iterable: Any = _UNSET) -> tuple[Any, ...]:
            return () if iterable is _UNSET else tuple(self._materialize(iterable))

        def safe_set(iterable: Any = _UNSET) -> set[Any]:
            return set() if iterable is _UNSET else set(self._materialize(iterable))

        def safe_dict(*args: Any, **kwargs: Any) -> dict[Any, Any]:
            if len(args) > 1:
                raise TypeError("dict expected at most 1 argument.")
            out: dict[Any, Any] = {}
            if args:
                src = args[0]
                if isinstance(src, dict):
                    _check_container(src)
                    out.update(src)
                else:
                    for pair in self._materialize(src):
                        k, v = pair
                        out[k] = v
                        _check_container(out)
            if kwargs:
                out.update(kwargs)
                _check_container(out)
            return out

        def safe_dict_fromkeys(iterable: Any, value: Any = None) -> dict[Any, Any]:
            items = self._materialize(iterable)
            out = dict.fromkeys(items, value)
            _check_container(out)
            self._charge_slots(len(out), per_slot=64)
            return out

        safe_dict_type = _SafeTypeCallable("dict", safe_dict, {"fromkeys": safe_dict_fromkeys})

        def safe_range(*args: Any) -> range:
            r = range(*args)
            if len(r) > MAX_CONTAINER_LEN:
                raise SandboxError(f"range() exceeds maximum size of {MAX_CONTAINER_LEN}.")
            return r

        def safe_enumerate(iterable: Any, start: int = 0) -> list[tuple[int, Any]]:
            items = self._materialize(iterable)
            return list(enumerate(items, start=start))

        def safe_reversed(seq: Any) -> list[Any]:
            items = self._materialize(seq)
            items.reverse()
            return items

        def safe_zip(*iterables: Any, strict: bool = False) -> list[tuple[Any, ...]]:
            materialized = [self._materialize(it) for it in iterables]
            return _check_container(list(zip(*materialized, strict=strict)))

        def safe_sorted(iterable: Any, *, key: Any = None, reverse: bool = False) -> list[Any]:
            items = self._materialize(iterable)
            if key is None:
                return sorted(items, reverse=bool(reverse))
            return sorted(items, key=lambda x: self._call(key, [x], {}), reverse=bool(reverse))

        def safe_min(*args: Any, key: Any = None, default: Any = _UNSET) -> Any:
            if not args:
                raise TypeError("min expected at least 1 argument.")
            items = self._materialize(args[0]) if len(args) == 1 else list(args)
            if not items:
                if default is not _UNSET:
                    return default
                raise ValueError("min() arg is an empty sequence")
            if key is None:
                return min(items)
            return min(items, key=lambda x: self._call(key, [x], {}))

        def safe_max(*args: Any, key: Any = None, default: Any = _UNSET) -> Any:
            if not args:
                raise TypeError("max expected at least 1 argument.")
            items = self._materialize(args[0]) if len(args) == 1 else list(args)
            if not items:
                if default is not _UNSET:
                    return default
                raise ValueError("max() arg is an empty sequence")
            if key is None:
                return max(items)
            return max(items, key=lambda x: self._call(key, [x], {}))

        def safe_sum(iterable: Any, start: Any = 0) -> Any:
            total = start
            for item in self._materialize(iterable):
                total = self._apply_add(total, item)
            return total

        def safe_iter(*args: Any) -> _SafeIterator:
            if len(args) == 0:
                raise TypeError("iter expected at least 1 argument, got 0")
            if len(args) == 1:
                return self._to_iterator(args[0])
            if len(args) == 2:
                callable_obj, sentinel = args
                if not (isinstance(callable_obj, _UserFunction) or callable(callable_obj)):
                    raise TypeError("iter(v, w): v must be callable")

                def _sentinel_gen():
                    while True:
                        val = self._call(callable_obj, [], {})
                        if val == sentinel:
                            return
                        yield val

                return _SafeIterator(_sentinel_gen(), self, kind="callable_iterator")
            raise TypeError(f"iter expected at most 2 arguments, got {len(args)}")

        def safe_next(*args: Any) -> Any:
            if len(args) == 0:
                raise TypeError("next expected at least 1 argument, got 0")
            if len(args) > 2:
                raise TypeError(f"next expected at most 2 arguments, got {len(args)}")
            iterator = args[0]
            if not isinstance(iterator, _SafeIterator):
                raise TypeError(f"'{type(iterator).__name__}' object is not an iterator")
            if len(args) == 1:
                return next(iterator)
            return next(iterator, args[1])

        def safe_any(iterable: Any) -> bool:
            for item in self._to_iterator(iterable):
                if item:
                    return True
            return False

        def safe_all(iterable: Any) -> bool:
            for item in self._to_iterator(iterable):
                if not item:
                    return False
            return True

        def safe_map(func: Any, *iterables: Any) -> list[Any]:
            if not iterables:
                raise TypeError("map() must have at least two arguments.")
            materialized = [self._materialize(it) for it in iterables]
            out: list[Any] = []
            for group in zip(*materialized):
                self._tick()
                out.append(self._call(func, list(group), {}))
                if len(out) > MAX_CONTAINER_LEN:
                    raise SandboxError(f"map() exceeded {MAX_CONTAINER_LEN} items.")
            return out

        def safe_filter(func: Any, iterable: Any) -> list[Any]:
            items = self._materialize(iterable)
            out: list[Any] = []
            for item in items:
                self._tick()
                keep = bool(item) if func is None else bool(self._call(func, [item], {}))
                if keep:
                    out.append(item)
            return out

        def safe_pow(base: Any, exp: Any, mod: Any = None) -> Any:
            if mod is None:
                return self._apply_pow(base, exp)
            if not (isinstance(base, int) and isinstance(exp, int) and isinstance(mod, int)):
                raise TypeError("3-argument pow() requires integers.")
            if abs(exp) > 10_000:
                raise SandboxError("pow() exponent too large.")
            return _check_int(pow(base, exp, mod))

        def safe_print(*args: Any, sep: str = " ", end: str = "\n") -> None:
            if not isinstance(sep, str) or not isinstance(end, str):
                raise TypeError("sep and end must be strings.")
            chunk = sep.join(str(arg) for arg in args) + end
            if self.stdout_chars + len(chunk) > MAX_STDOUT_CHARS:
                raise SandboxError(f"print() output exceeded {MAX_STDOUT_CHARS} characters.")
            self.stdout_parts.append(chunk)
            self.stdout_chars += len(chunk)

        type_map: dict[Any, type] = {
            safe_bool: bool,
            safe_int: int,
            safe_float: float,
            safe_str: str,
            safe_list: list,
            safe_tuple: tuple,
            safe_set: set,
            safe_dict_type: dict,
        }

        def safe_isinstance(obj: Any, classinfo: Any) -> bool:
            def resolve(item: Any) -> type:
                if item in type_map:
                    return type_map[item]
                raise SandboxError("isinstance() only accepts built-in primitive/collection types.")

            if isinstance(classinfo, tuple):
                targets = tuple(resolve(item) for item in classinfo)
                return isinstance(obj, targets)
            return isinstance(obj, resolve(classinfo))

        builtins: dict[str, Any] = {
            "abs": abs,
            "all": safe_all,
            "any": safe_any,
            "bool": safe_bool,
            "chr": chr,
            "dict": safe_dict_type,
            "divmod": divmod,
            "enumerate": safe_enumerate,
            "filter": safe_filter,
            "float": safe_float,
            "int": safe_int,
            "isinstance": safe_isinstance,
            "iter": safe_iter,
            "len": len,
            "list": safe_list,
            "map": safe_map,
            "max": safe_max,
            "min": safe_min,
            "next": safe_next,
            "ord": ord,
            "pow": safe_pow,
            "print": safe_print,
            "range": safe_range,
            "repr": safe_repr,
            "reversed": safe_reversed,
            "round": round,
            "set": safe_set,
            "sorted": safe_sorted,
            "str": safe_str,
            "sum": safe_sum,
            "tuple": safe_tuple,
            "zip": safe_zip,
        }
        for exc_name, exc_types in _SAFE_EXCEPTION_TYPES.items():
            builtins[exc_name] = _ExceptionToken(exc_name, exc_types)
        return builtins, type_map

    def execute(self, code: str) -> dict[str, Any]:
        if not isinstance(code, str) or not code.strip():
            raise SandboxError("Code must be a non-empty Python snippet.")
        self._code_chars = len(code)
        if len(code) > CODE_LIMIT:
            raise SandboxError(f"Code exceeds maximum length of {CODE_LIMIT} characters.")
        try:
            tree = ast.parse(code, mode="exec")
        except SyntaxError as exc:
            raise SandboxError(f"SyntaxError at line {exc.lineno}: {exc.msg}") from exc
        self._ast_nodes = sum(1 for _ in ast.walk(tree))
        if self._ast_nodes > MAX_AST_NODES:
            raise SandboxError(f"Code AST exceeds limit of {MAX_AST_NODES} nodes.")

        scopes = (self.global_frame,)
        last_expr_value: Any = _UNSET
        for stmt in tree.body:
            if isinstance(stmt, ast.Expr):
                last_expr_value = self._eval(stmt.value, scopes)
            else:
                last_expr_value = _UNSET
                self._exec_stmt(stmt, scopes)

        if "result" in self.global_frame.variables:
            raw_result = self.global_frame.variables["result"]
        elif last_expr_value is not _UNSET:
            raw_result = last_expr_value
        else:
            raw_result = None

        json_result = _to_json_safe(raw_result)
        stats: dict[str, Any] = {
            "io_calls": self.io_calls,
            "read_bytes": self.read_bytes,
            "search_bytes": self.search_bytes,
            "alloc_bytes": self.alloc_bytes,
            "steps": self.steps,
        }
        if self.allow_writes:
            stats["write_ops"] = self.write_ops
            if self.dry_run:
                stats["dry_run"] = True
        if self.unity is not None:
            stats["unity_calls"] = self.unity_calls
        if self.diagnostics is not None:
            stats["diag_calls"] = self.diag_calls
        response: dict[str, Any] = {
            "result": json_result,
            "stats": stats,
        }
        if self.stdout_parts:
            response["stdout"] = "".join(self.stdout_parts)
        serialized = _json.dumps(response, ensure_ascii=False)
        self._output_chars = len(serialized)
        if len(serialized) > MAX_OUTPUT_CHARS:
            breakdown = _describe_oversized_output(json_result, self.stdout_chars)
            raise SandboxError(
                f"Output size ({len(serialized)} chars) exceeds {MAX_OUTPUT_CHARS} chars. "
                f"Filter or aggregate the data inside your script.{breakdown}"
            )
        return response

    def _lookup(self, name: str, scopes: tuple[_Frame, ...]) -> Any:
        _check_name(name)
        for frame in reversed(scopes):
            if name in frame.variables:
                return frame.variables[name]
        if name in self.builtins:
            return self.builtins[name]
        raise NameError(f"name '{name}' is not defined")

    def _write_name(self, name: str, value: Any, scopes: tuple[_Frame, ...]) -> None:
        _check_name(name)
        current = scopes[-1]
        if name in current.globals_declared:
            self.global_frame.variables[name] = value
            return
        if name in current.nonlocals_declared:
            for frame in reversed(scopes[:-1]):
                if frame is not self.global_frame and name in frame.variables:
                    frame.variables[name] = value
                    return
            raise SandboxError(f"No binding for nonlocal '{name}' found.")
        current.variables[name] = value

    def _assign(self, target: ast.AST, value: Any, scopes: tuple[_Frame, ...]) -> None:
        if isinstance(target, ast.Name):
            self._write_name(target.id, value, scopes)
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            items = self._materialize(value)
            starred_idx = [i for i, elt in enumerate(target.elts) if isinstance(elt, ast.Starred)]
            if not starred_idx:
                if len(items) != len(target.elts):
                    raise ValueError(f"Cannot unpack {len(items)} values into {len(target.elts)} targets.")
                for elt, item in zip(target.elts, items):
                    self._assign(elt, item, scopes)
                return
            if len(starred_idx) > 1:
                raise SandboxError("Multiple starred expressions in assignment.")
            idx = starred_idx[0]
            before = target.elts[:idx]
            after = target.elts[idx + 1:]
            if len(items) < len(before) + len(after):
                raise ValueError("Not enough values to unpack.")
            for elt, item in zip(before, items[:len(before)]):
                self._assign(elt, item, scopes)
            end = len(items) - len(after) if after else len(items)
            starred_target = target.elts[idx]
            assert isinstance(starred_target, ast.Starred)
            self._assign(starred_target.value, list(items[len(before):end]), scopes)
            for elt, item in zip(after, items[end:]):
                self._assign(elt, item, scopes)
            return
        if isinstance(target, ast.Subscript):
            container = self._eval(target.value, scopes)
            key = self._eval_slice(target.slice, scopes)
            self._set_subscript(container, key, value)
            return
        raise SandboxError(f"Assignment to '{type(target).__name__}' is not allowed.")

    def _set_subscript(self, container: Any, key: Any, value: Any) -> None:
        if isinstance(container, dict):
            if key not in container:
                if len(container) >= MAX_CONTAINER_LEN:
                    raise SandboxError(f"Dict exceeds maximum size of {MAX_CONTAINER_LEN}.")
                self._charge_slots(1, per_slot=64)
            container[key] = value
            return
        if isinstance(container, list):
            if isinstance(key, slice):
                replacement = self._materialize(value)
                start, stop, step = key.indices(len(container))
                replaced_count = len(range(start, stop, step))
                new_len = len(container) - replaced_count + len(replacement)
                if new_len > MAX_CONTAINER_LEN:
                    raise SandboxError(f"List exceeds maximum size of {MAX_CONTAINER_LEN}.")
                if new_len > len(container):
                    self._charge_slots(new_len - len(container))
                container[key] = replacement
            else:
                container[key] = value
            return
        raise SandboxError(f"Item assignment is not allowed on '{type(container).__name__}'.")

    def _exec_block(self, stmts: list[ast.stmt], scopes: tuple[_Frame, ...]) -> None:
        for stmt in stmts:
            self._exec_stmt(stmt, scopes)

    def _exec_stmt(self, stmt: ast.stmt, scopes: tuple[_Frame, ...]) -> None:
        self._tick()
        if isinstance(stmt, ast.Pass):
            return
        if isinstance(stmt, ast.Expr):
            self._eval(stmt.value, scopes)
            return
        if isinstance(stmt, ast.Assign):
            val = self._eval(stmt.value, scopes)
            for target in stmt.targets:
                self._assign(target, val, scopes)
            return
        if isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                val = self._eval(stmt.value, scopes)
                self._assign(stmt.target, val, scopes)
            return
        if isinstance(stmt, ast.AugAssign):
            rhs = self._eval(stmt.value, scopes)
            if isinstance(stmt.target, ast.Name):
                lhs = self._lookup(stmt.target.id, scopes)
                updated = self._apply_binop(stmt.op, lhs, rhs)
                self._write_name(stmt.target.id, updated, scopes)
            elif isinstance(stmt.target, ast.Subscript):
                container = self._eval(stmt.target.value, scopes)
                key = self._eval_slice(stmt.target.slice, scopes)
                lhs = self._get_subscript(container, key)
                updated = self._apply_binop(stmt.op, lhs, rhs)
                self._set_subscript(container, key, updated)
            else:
                raise SandboxError("Augmented assignment only supports variables and subscripts.")
            return
        if isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    _check_name(target.id)
                    current = scopes[-1]
                    if target.id in current.variables:
                        del current.variables[target.id]
                    else:
                        raise NameError(f"name '{target.id}' is not defined")
                elif isinstance(target, ast.Subscript):
                    container = self._eval(target.value, scopes)
                    key = self._eval_slice(target.slice, scopes)
                    if isinstance(container, (list, dict)):
                        del container[key]
                    else:
                        raise SandboxError("Item deletion is only allowed on list and dict.")
                else:
                    raise SandboxError(f"Deletion of '{type(target).__name__}' is not allowed.")
            return
        if isinstance(stmt, ast.If):
            if self._eval(stmt.test, scopes):
                self._exec_block(stmt.body, scopes)
            else:
                self._exec_block(stmt.orelse, scopes)
            return
        if isinstance(stmt, ast.For):
            iterable = self._to_iterator(self._eval(stmt.iter, scopes))
            broke = False
            for item in iterable:
                self._assign(stmt.target, item, scopes)
                try:
                    self._exec_block(stmt.body, scopes)
                except _ContinueSignal:
                    continue
                except _BreakSignal:
                    broke = True
                    break
            if not broke and stmt.orelse:
                self._exec_block(stmt.orelse, scopes)
            return
        if isinstance(stmt, ast.While):
            broke = False
            while self._eval(stmt.test, scopes):
                self._tick()
                try:
                    self._exec_block(stmt.body, scopes)
                except _ContinueSignal:
                    continue
                except _BreakSignal:
                    broke = True
                    break
            if not broke and stmt.orelse:
                self._exec_block(stmt.orelse, scopes)
            return
        if isinstance(stmt, ast.Break):
            raise _BreakSignal()
        if isinstance(stmt, ast.Continue):
            raise _ContinueSignal()
        if isinstance(stmt, ast.Return):
            if len(scopes) == 1:
                raise SandboxError("'return' outside function. Assign to 'result' instead.")
            val = self._eval(stmt.value, scopes) if stmt.value is not None else None
            raise _ReturnSignal(val)
        if isinstance(stmt, ast.FunctionDef):
            if stmt.decorator_list:
                raise SandboxError("Decorators are not supported.")
            _check_name(stmt.name)
            defaults = [self._eval(d, scopes) for d in stmt.args.defaults]
            kw_defaults = [self._eval(d, scopes) if d is not None else _UNSET for d in stmt.args.kw_defaults]
            func = _UserFunction(
                name=stmt.name,
                args=stmt.args,
                body=stmt.body,
                closure=scopes,
                defaults=defaults,
                kw_defaults=kw_defaults,
                is_lambda=False,
            )
            self._write_name(stmt.name, func, scopes)
            return
        if isinstance(stmt, ast.Global):
            for name in stmt.names:
                _check_name(name)
                scopes[-1].globals_declared.add(name)
            return
        if isinstance(stmt, ast.Nonlocal):
            if len(scopes) <= 1:
                raise SandboxError("nonlocal declaration not allowed at module level.")
            for name in stmt.names:
                _check_name(name)
                scopes[-1].nonlocals_declared.add(name)
            return
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name not in self.namespaces:
                    allowed = ", ".join(sorted(self.namespaces))
                    raise SandboxError(
                        f"Import of '{alias.name}' is not allowed. Preloaded safe modules: {allowed}."
                    )
                target_name = alias.asname or alias.name
                self._write_name(target_name, self.namespaces[alias.name], scopes)
            return
        if isinstance(stmt, ast.ImportFrom):
            if stmt.level != 0 or stmt.module not in self.namespaces:
                allowed = ", ".join(sorted(self.namespaces))
                raise SandboxError(
                    f"Import from '{stmt.module}' is not allowed. Preloaded safe modules: {allowed}."
                )
            module = self.namespaces[stmt.module]
            for alias in stmt.names:
                if alias.name == "*" or alias.name not in module._members:
                    raise SandboxError(f"Cannot import '{alias.name}' from '{stmt.module}'.")
                target_name = alias.asname or alias.name
                self._write_name(target_name, module._members[alias.name], scopes)
            return
        if isinstance(stmt, ast.Try):
            self._exec_try(stmt, scopes)
            return
        if isinstance(stmt, ast.Assert):
            if not self._eval(stmt.test, scopes):
                if stmt.msg is not None:
                    msg_str = self._charge_string(str(self._eval(stmt.msg, scopes)))
                    raise AssertionError(msg_str)
                raise AssertionError()
            return
        raise SandboxError(f"Statement '{type(stmt).__name__}' is not allowed in the sandbox.")

    def _exec_try(self, stmt: ast.Try, scopes: tuple[_Frame, ...]) -> None:
        sandbox_aborted = False
        try:
            try:
                self._exec_block(stmt.body, scopes)
            except (SandboxError, _ReturnSignal, _BreakSignal, _ContinueSignal) as exc:
                if isinstance(exc, SandboxError):
                    sandbox_aborted = True
                raise
            except Exception as exc:
                handled = False
                for handler in stmt.handlers:
                    if self._matches_handler(exc, handler, scopes):
                        handled = True
                        saved_existed = False
                        saved_val = None
                        if handler.name:
                            _check_name(handler.name)
                            saved_existed = handler.name in scopes[-1].variables
                            saved_val = scopes[-1].variables.get(handler.name)
                            scopes[-1].variables[handler.name] = _SafeException(type(exc).__name__, str(exc))
                        try:
                            self._exec_block(handler.body, scopes)
                        except SandboxError:
                            sandbox_aborted = True
                            raise
                        finally:
                            if handler.name:
                                if saved_existed:
                                    scopes[-1].variables[handler.name] = saved_val
                                else:
                                    scopes[-1].variables.pop(handler.name, None)
                        break
                if not handled:
                    raise
            else:
                if stmt.orelse:
                    self._exec_block(stmt.orelse, scopes)
        finally:
            if stmt.finalbody and not sandbox_aborted:
                self._exec_block(stmt.finalbody, scopes)

    def _matches_handler(self, exc: Exception, handler: ast.ExceptHandler, scopes: tuple[_Frame, ...]) -> bool:
        if handler.type is None:
            return True
        spec = self._eval(handler.type, scopes)
        tokens = spec if isinstance(spec, tuple) else (spec,)
        for token in tokens:
            if not isinstance(token, _ExceptionToken):
                raise SandboxError("except clause must reference a supported exception type.")
            if isinstance(exc, token._types):
                return True
        return False

    def _eval(self, node: ast.AST, scopes: tuple[_Frame, ...]) -> Any:
        self._tick()
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (type(None), bool, int, float, str)):
                return node.value
            raise SandboxError(f"Constant of type '{type(node.value).__name__}' is not allowed.")
        if isinstance(node, ast.Name):
            return self._lookup(node.id, scopes)
        if isinstance(node, ast.List):
            out: list[Any] = []
            for elt in node.elts:
                if isinstance(elt, ast.Starred):
                    out.extend(self._materialize(self._eval(elt.value, scopes)))
                else:
                    out.append(self._eval(elt, scopes))
                _check_container(out)
            self._charge_slots(len(out))
            return out
        if isinstance(node, ast.Tuple):
            out_list: list[Any] = []
            for elt in node.elts:
                if isinstance(elt, ast.Starred):
                    out_list.extend(self._materialize(self._eval(elt.value, scopes)))
                else:
                    out_list.append(self._eval(elt, scopes))
                _check_container(out_list)
            self._charge_slots(len(out_list))
            return tuple(out_list)
        if isinstance(node, ast.Set):
            out_set: set[Any] = set()
            for elt in node.elts:
                if isinstance(elt, ast.Starred):
                    out_set.update(self._materialize(self._eval(elt.value, scopes)))
                else:
                    out_set.add(self._eval(elt, scopes))
                _check_container(out_set)
            self._charge_slots(len(out_set), per_slot=48)
            return out_set
        if isinstance(node, ast.Dict):
            out_dict: dict[Any, Any] = {}
            for k_node, v_node in zip(node.keys, node.values):
                if k_node is None:
                    mapping = self._eval(v_node, scopes)
                    if not isinstance(mapping, dict):
                        raise TypeError("Dict unpacking requires a dict.")
                    out_dict.update(mapping)
                else:
                    k = self._eval(k_node, scopes)
                    v = self._eval(v_node, scopes)
                    out_dict[k] = v
                _check_container(out_dict)
            self._charge_slots(len(out_dict), per_slot=64)
            return out_dict
        if isinstance(node, ast.JoinedStr):
            parts: list[str] = []
            total_len = 0
            for value_node in node.values:
                if isinstance(value_node, ast.Constant) and isinstance(value_node.value, str):
                    part = value_node.value
                elif isinstance(value_node, ast.FormattedValue):
                    val = self._eval(value_node.value, scopes)
                    spec = self._eval(value_node.format_spec, scopes) if value_node.format_spec else ""
                    part = _safe_format_value(val, value_node.conversion, spec)
                else:
                    raise SandboxError("Unsupported f-string segment.")
                total_len += len(part)
                if total_len > MAX_STRING_LEN:
                    raise SandboxError(f"Formatted string exceeds {MAX_STRING_LEN} characters.")
                parts.append(part)
            return self._charge_string("".join(parts))
        if isinstance(node, ast.UnaryOp):
            operand = self._eval(node.operand, scopes)
            if isinstance(node.op, ast.UAdd):
                return +operand
            if isinstance(node.op, ast.USub):
                return -operand
            if isinstance(node.op, ast.Not):
                return not operand
            if isinstance(node.op, ast.Invert):
                return ~operand
            raise SandboxError(f"Unsupported unary operator '{type(node.op).__name__}'.")
        if isinstance(node, ast.BinOp):
            left = self._eval(node.left, scopes)
            right = self._eval(node.right, scopes)
            return self._apply_binop(node.op, left, right)
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                val: Any = True
                for expr in node.values:
                    val = self._eval(expr, scopes)
                    if not val:
                        return val
                return val
            if isinstance(node.op, ast.Or):
                val = False
                for expr in node.values:
                    val = self._eval(expr, scopes)
                    if val:
                        return val
                return val
            raise SandboxError(f"Unsupported boolean operator '{type(node.op).__name__}'.")
        if isinstance(node, ast.Compare):
            left = self._eval(node.left, scopes)
            for op, comparator in zip(node.ops, node.comparators):
                right = self._eval(comparator, scopes)
                if not self._apply_cmp(op, left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            branch = node.body if self._eval(node.test, scopes) else node.orelse
            return self._eval(branch, scopes)
        if isinstance(node, ast.NamedExpr):
            val = self._eval(node.value, scopes)
            self._assign(node.target, val, scopes)
            return val
        if isinstance(node, ast.Subscript):
            container = self._eval(node.value, scopes)
            key = self._eval_slice(node.slice, scopes)
            return self._get_subscript(container, key)
        if isinstance(node, ast.Attribute):
            obj = self._eval(node.value, scopes)
            return self._get_attribute(obj, node.attr)
        if isinstance(node, ast.Call):
            callee = self._eval(node.func, scopes)
            pos_args: list[Any] = []
            for arg in node.args:
                if isinstance(arg, ast.Starred):
                    pos_args.extend(self._materialize(self._eval(arg.value, scopes)))
                else:
                    pos_args.append(self._eval(arg, scopes))
            kw_args: dict[str, Any] = {}
            for kw in node.keywords:
                if kw.arg is None:
                    mapping = self._eval(kw.value, scopes)
                    if not isinstance(mapping, dict):
                        raise TypeError("Keyword argument unpacking requires a dict.")
                    for k, v in mapping.items():
                        if not isinstance(k, str):
                            raise TypeError("Keywords must be strings.")
                        kw_args[k] = v
                else:
                    kw_args[kw.arg] = self._eval(kw.value, scopes)
            return self._call(callee, pos_args, kw_args)
        if isinstance(node, ast.Lambda):
            defaults = [self._eval(d, scopes) for d in node.args.defaults]
            kw_defaults = [self._eval(d, scopes) if d is not None else _UNSET for d in node.args.kw_defaults]
            return _UserFunction(
                name="<lambda>",
                args=node.args,
                body=[ast.Return(value=node.body)],
                closure=scopes,
                defaults=defaults,
                kw_defaults=kw_defaults,
                is_lambda=True,
            )
        if isinstance(node, ast.ListComp):
            return self._eval_list_comp(node.elt, node.generators, scopes)
        if isinstance(node, ast.GeneratorExp):
            return self._eval_gen_exp(node.elt, node.generators, scopes)
        if isinstance(node, ast.SetComp):
            return self._eval_set_comp(node.elt, node.generators, scopes)
        if isinstance(node, ast.DictComp):
            return self._eval_dict_comp(node.key, node.value, node.generators, scopes)
        raise SandboxError(f"Expression '{type(node).__name__}' is not allowed in the sandbox.")

    def _eval_slice(self, node: ast.AST, scopes: tuple[_Frame, ...]) -> Any:
        if isinstance(node, ast.Slice):
            lower = self._eval(node.lower, scopes) if node.lower is not None else None
            upper = self._eval(node.upper, scopes) if node.upper is not None else None
            step = self._eval(node.step, scopes) if node.step is not None else None
            return slice(lower, upper, step)
        return self._eval(node, scopes)

    def _get_subscript(self, container: Any, key: Any) -> Any:
        if not isinstance(container, (str, list, tuple, dict, range)):
            raise SandboxError(f"Subscript access is not allowed on '{type(container).__name__}'.")
        if isinstance(container, dict) and isinstance(key, slice):
            keys_list = list(container.keys())
            keys_preview = ", ".join(repr(k) for k in keys_list[:8])
            if len(keys_list) > 8:
                keys_preview += f", ... (+{len(keys_list) - 8})"
            list_key = next((k for k, v in container.items() if isinstance(v, list)), None)
            if list_key is not None:
                suggestion = f" Use d[{list_key!r}][...] instead."
            elif keys_preview:
                suggestion = " Access a key or convert with list(d.items())[...]."
            else:
                suggestion = ""
            keys_info = f" (keys: {keys_preview})" if keys_preview else " (empty dict)"
            raise TypeError(f"Cannot slice a dict{keys_info}.{suggestion}")
        return container[key]

    def _eval_comp(self, generators: list[ast.comprehension], scopes: tuple[_Frame, ...], emit: Any) -> None:
        for gen in generators:
            if gen.is_async:
                raise SandboxError("Async comprehensions are not supported.")
        first_iter = self._to_iterator(self._eval(generators[0].iter, scopes))
        comp_scopes = (*scopes, _Frame({}))

        def recurse(idx: int, current_iter: _SafeIterator) -> None:
            gen = generators[idx]
            for item in current_iter:
                self._assign(gen.target, item, comp_scopes)
                if all(self._eval(cond, comp_scopes) for cond in gen.ifs):
                    if idx + 1 < len(generators):
                        next_iter = self._to_iterator(self._eval(generators[idx + 1].iter, comp_scopes))
                        recurse(idx + 1, next_iter)
                    else:
                        emit(comp_scopes)

        recurse(0, first_iter)

    def _eval_gen_exp(
        self,
        elt: ast.expr,
        generators: list[ast.comprehension],
        scopes: tuple[_Frame, ...],
    ) -> _SafeIterator:
        for gen in generators:
            if gen.is_async:
                raise SandboxError("Async comprehensions are not supported.")
        first_iter = self._to_iterator(self._eval(generators[0].iter, scopes))
        comp_scopes = (*scopes, _Frame({}))

        def _gen():
            def recurse(idx: int, current_iter: _SafeIterator):
                gen = generators[idx]
                for item in current_iter:
                    self._assign(gen.target, item, comp_scopes)
                    if all(self._eval(cond, comp_scopes) for cond in gen.ifs):
                        if idx + 1 < len(generators):
                            next_iter = self._to_iterator(self._eval(generators[idx + 1].iter, comp_scopes))
                            yield from recurse(idx + 1, next_iter)
                        else:
                            yield self._eval(elt, comp_scopes)

            yield from recurse(0, first_iter)

        return _SafeIterator(_gen(), self, kind="generator")

    def _eval_list_comp(self, elt: ast.expr, generators: list[ast.comprehension],
                        scopes: tuple[_Frame, ...]) -> list[Any]:
        out: list[Any] = []

        def emit(comp_scopes: tuple[_Frame, ...]) -> None:
            out.append(self._eval(elt, comp_scopes))
            _check_container(out)
            self._charge_slots(1)

        self._eval_comp(generators, scopes, emit)
        return out

    def _eval_set_comp(self, elt: ast.expr, generators: list[ast.comprehension],
                       scopes: tuple[_Frame, ...]) -> set[Any]:
        out: set[Any] = set()

        def emit(comp_scopes: tuple[_Frame, ...]) -> None:
            before = len(out)
            out.add(self._eval(elt, comp_scopes))
            _check_container(out)
            if len(out) > before:
                self._charge_slots(1, per_slot=48)

        self._eval_comp(generators, scopes, emit)
        return out

    def _eval_dict_comp(self, key_node: ast.expr, value_node: ast.expr,
                        generators: list[ast.comprehension], scopes: tuple[_Frame, ...]) -> dict[Any, Any]:
        out: dict[Any, Any] = {}

        def emit(comp_scopes: tuple[_Frame, ...]) -> None:
            k = self._eval(key_node, comp_scopes)
            v = self._eval(value_node, comp_scopes)
            is_new = k not in out
            out[k] = v
            _check_container(out)
            if is_new:
                self._charge_slots(1, per_slot=64)

        self._eval_comp(generators, scopes, emit)
        return out

    def _apply_add(self, left: Any, right: Any) -> Any:
        if isinstance(left, str) and isinstance(right, str):
            if len(left) + len(right) > MAX_STRING_LEN:
                raise SandboxError(f"String exceeds maximum length of {MAX_STRING_LEN} characters.")
            return self._charge_string(left + right)
        if isinstance(left, list) and isinstance(right, list):
            if len(left) + len(right) > MAX_CONTAINER_LEN:
                raise SandboxError(f"List exceeds maximum size of {MAX_CONTAINER_LEN}.")
            self._charge_slots(len(left) + len(right))
            return left + right
        if isinstance(left, tuple) and isinstance(right, tuple):
            if len(left) + len(right) > MAX_CONTAINER_LEN:
                raise SandboxError(f"Tuple exceeds maximum size of {MAX_CONTAINER_LEN}.")
            self._charge_slots(len(left) + len(right))
            return left + right
        return _check_int(left + right)

    def _apply_mul(self, left: Any, right: Any) -> Any:
        if isinstance(left, str) and isinstance(right, int):
            if right > 0 and len(left) * right > MAX_STRING_LEN:
                raise SandboxError(f"String exceeds maximum length of {MAX_STRING_LEN} characters.")
            return self._charge_string(left * right)
        if isinstance(left, int) and isinstance(right, str):
            if left > 0 and len(right) * left > MAX_STRING_LEN:
                raise SandboxError(f"String exceeds maximum length of {MAX_STRING_LEN} characters.")
            return self._charge_string(left * right)
        if isinstance(left, (list, tuple)) and isinstance(right, int):
            if right > 0 and len(left) * right > MAX_CONTAINER_LEN:
                raise SandboxError(f"Sequence exceeds maximum size of {MAX_CONTAINER_LEN}.")
            if right > 0:
                self._charge_slots(len(left) * right)
            return left * right
        if isinstance(left, int) and isinstance(right, (list, tuple)):
            if left > 0 and len(right) * left > MAX_CONTAINER_LEN:
                raise SandboxError(f"Sequence exceeds maximum size of {MAX_CONTAINER_LEN}.")
            if left > 0:
                self._charge_slots(len(right) * left)
            return left * right
        return _check_int(left * right)

    def _apply_pow(self, left: Any, right: Any) -> Any:
        if not isinstance(left, (int, float)) or not isinstance(right, (int, float)):
            raise TypeError("Exponentiation requires numbers.")
        if abs(right) > 1000:
            raise SandboxError("Exponent exceeds sandbox limit.")
        if isinstance(left, int) and isinstance(right, int) and right > 20 and abs(left) > 10_000:
            raise SandboxError("Power operation exceeds sandbox limit.")
        res = left ** right
        return _check_int(res)

    @staticmethod
    def _precheck_percent_format(template: str, arg: Any) -> None:
        _check_string(template)
        _check_width_numbers(template)
        placeholders = template.count("%") - 2 * template.count("%%")
        if placeholders <= 0:
            return
        if isinstance(arg, str):
            if len(template) + len(arg) * placeholders > MAX_STRING_LEN:
                raise SandboxError(f"Formatted string exceeds {MAX_STRING_LEN} characters.")
        elif isinstance(arg, tuple):
            est = len(template)
            for item in arg:
                if isinstance(item, str):
                    est += len(item)
                elif isinstance(item, (list, tuple, dict, set)):
                    raise SandboxError("Only primitive values are allowed in '%' string formatting.")
                if est > MAX_STRING_LEN:
                    raise SandboxError(f"Formatted string exceeds {MAX_STRING_LEN} characters.")
        elif isinstance(arg, dict):
            max_val = 0
            for val in arg.values():
                if isinstance(val, str):
                    max_val = max(max_val, len(val))
                elif isinstance(val, (list, tuple, dict, set)):
                    raise SandboxError("Only primitive values are allowed in '%' string formatting.")
            if len(template) + max_val * placeholders > MAX_STRING_LEN:
                raise SandboxError(f"Formatted string exceeds {MAX_STRING_LEN} characters.")
        elif isinstance(arg, (list, set)):
            raise SandboxError("Only primitive values are allowed in '%' string formatting.")

    def _apply_binop(self, op: ast.operator, left: Any, right: Any) -> Any:
        if isinstance(op, ast.Add):
            return self._apply_add(left, right)
        if isinstance(op, ast.Sub):
            return _check_int(left - right)
        if isinstance(op, ast.Mult):
            return self._apply_mul(left, right)
        if isinstance(op, ast.Div):
            return left / right
        if isinstance(op, ast.FloorDiv):
            return _check_int(left // right)
        if isinstance(op, ast.Mod):
            if isinstance(left, str):
                self._precheck_percent_format(left, right)
                return self._charge_string(left % right)
            return _check_int(left % right)
        if isinstance(op, ast.Pow):
            return self._apply_pow(left, right)
        if isinstance(op, ast.BitOr):
            if isinstance(left, dict) and isinstance(right, dict):
                if len(left) + len(right) > MAX_CONTAINER_LEN:
                    raise SandboxError(f"Dict exceeds maximum size of {MAX_CONTAINER_LEN}.")
                merged = left | right
                self._charge_slots(len(merged), per_slot=64)
                return merged
            if isinstance(left, set) and isinstance(right, set):
                if len(left) + len(right) > MAX_CONTAINER_LEN:
                    raise SandboxError(f"Set exceeds maximum size of {MAX_CONTAINER_LEN}.")
                merged_set = left | right
                self._charge_slots(len(merged_set), per_slot=48)
                return merged_set
            return _check_int(left | right)
        if isinstance(op, ast.BitAnd):
            return _check_int(left & right)
        if isinstance(op, ast.BitXor):
            if isinstance(left, set) and isinstance(right, set):
                if len(left) + len(right) > MAX_CONTAINER_LEN:
                    raise SandboxError(f"Set exceeds maximum size of {MAX_CONTAINER_LEN}.")
                merged_set = left ^ right
                self._charge_slots(len(merged_set), per_slot=48)
                return merged_set
            return _check_int(left ^ right)
        if isinstance(op, ast.LShift):
            if isinstance(left, int) and isinstance(right, int):
                if right < 0 or right > 256:
                    raise SandboxError("Bit shift out of allowed range.")
                return _check_int(left << right)
            raise TypeError("Bit shift requires integers.")
        if isinstance(op, ast.RShift):
            return left >> right
        raise SandboxError(f"Unsupported binary operator '{type(op).__name__}'.")

    @staticmethod
    def _apply_cmp(op: ast.cmpop, left: Any, right: Any) -> bool:
        if isinstance(op, ast.Eq):
            return bool(left == right)
        if isinstance(op, ast.NotEq):
            return bool(left != right)
        if isinstance(op, ast.Lt):
            return bool(left < right)
        if isinstance(op, ast.LtE):
            return bool(left <= right)
        if isinstance(op, ast.Gt):
            return bool(left > right)
        if isinstance(op, ast.GtE):
            return bool(left >= right)
        if isinstance(op, ast.In):
            return bool(left in right)
        if isinstance(op, ast.NotIn):
            return bool(left not in right)
        if isinstance(op, ast.Is):
            return left is right
        if isinstance(op, ast.IsNot):
            return left is not right
        raise SandboxError(f"Unsupported comparison operator '{type(op).__name__}'.")

    def _get_attribute(self, obj: Any, attr: str) -> Any:
        if attr.startswith("_"):
            raise SandboxError(f"Access to private attribute '{attr}' is not allowed.")
        if obj is None:
            raise AttributeError(f"'NoneType' object has no attribute '{attr}'")
        if isinstance(obj, _SafeNamespace):
            if attr in obj._members:
                return obj._members[attr]
            raise AttributeError(f"{obj._kind} '{obj._name}' has no attribute '{attr}'")
        if isinstance(obj, _SafeTypeCallable):
            if attr in obj._methods:
                return obj._methods[attr]
            raise AttributeError(f"type object '{obj._name}' has no attribute '{attr}'")
        if isinstance(obj, _SafeMatch):
            if attr in _MATCH_METHODS:
                return getattr(obj, attr)
            raise SandboxError(f"Attribute '{attr}' is not allowed on Match.")
        if isinstance(obj, str):
            return self._get_str_method(obj, attr)
        if isinstance(obj, list):
            return self._get_list_method(obj, attr)
        if isinstance(obj, dict):
            return self._get_dict_method(obj, attr)
        if isinstance(obj, set):
            return self._get_set_method(obj, attr)
        if isinstance(obj, tuple):
            if attr in _TUPLE_SIMPLE_METHODS:
                return getattr(obj, attr)
            raise SandboxError(f"Attribute '{attr}' is not allowed on tuple.")
        if isinstance(obj, float) and attr == "is_integer":
            return obj.is_integer
        raise SandboxError(f"Attribute '{attr}' is not allowed on '{type(obj).__name__}'.")

    def _get_str_method(self, obj: str, attr: str) -> Any:
        if attr in _STR_PURE_METHODS:
            return getattr(obj, attr)
        if attr in _STR_ALLOC_METHODS:
            method = getattr(obj, attr)

            def safe_str_alloc(*args: Any, **kwargs: Any) -> Any:
                res = method(*args, **kwargs)
                if isinstance(res, str):
                    return self._charge_string(res)
                if isinstance(res, (list, tuple)):
                    _check_container(res)
                    self._charge_slots(len(res))
                    for part in res:
                        if isinstance(part, str):
                            self._charge_string(part)
                    return res
                return res
            return safe_str_alloc
        if attr == "join":
            def safe_join(iterable: Any) -> str:
                items = self._materialize(iterable)
                total = max(0, len(items) - 1) * len(obj)
                for item in items:
                    if not isinstance(item, str):
                        raise TypeError("str.join() expects an iterable of strings.")
                    total += len(item)
                    if total > MAX_STRING_LEN:
                        raise SandboxError(f"Joined string exceeds {MAX_STRING_LEN} characters.")
                return self._charge_string(obj.join(items))
            return safe_join
        if attr == "replace":
            def safe_replace(old: str, new: str, count: int = -1) -> str:
                if not isinstance(old, str) or not isinstance(new, str):
                    raise TypeError("str.replace() requires string arguments.")
                if len(new) > len(old):
                    hits = obj.count(old)
                    if count >= 0:
                        hits = min(hits, count)
                    if len(obj) + hits * (len(new) - len(old)) > MAX_STRING_LEN:
                        raise SandboxError(f"Replaced string exceeds {MAX_STRING_LEN} characters.")
                return self._charge_string(obj.replace(old, new, count))
            return safe_replace
        if attr in {"zfill", "center", "ljust", "rjust"}:
            method = getattr(obj, attr)

            def safe_pad(width: int, *args: Any) -> str:
                if not isinstance(width, int) or width > MAX_STRING_LEN:
                    raise SandboxError(f"Padding width exceeds {MAX_STRING_LEN}.")
                return self._charge_string(method(width, *args))
            return safe_pad
        if attr == "expandtabs":
            def safe_expandtabs(tabsize: int = 8) -> str:
                if not isinstance(tabsize, int) or tabsize > 100:
                    raise SandboxError("tabsize is too large.")
                if len(obj) + obj.count("\t") * max(0, tabsize) > MAX_STRING_LEN:
                    raise SandboxError(f"Expanded string exceeds {MAX_STRING_LEN} characters.")
                return self._charge_string(obj.expandtabs(tabsize))
            return safe_expandtabs
        raise SandboxError(f"Attribute '{attr}' is not allowed on str.")

    def _get_list_method(self, obj: list[Any], attr: str) -> Any:
        if attr == "copy":
            def safe_copy() -> list[Any]:
                self._charge_slots(len(obj))
                return obj.copy()
            return safe_copy
        if attr in _LIST_SIMPLE_METHODS:
            return getattr(obj, attr)
        if attr == "append":
            def safe_append(item: Any) -> None:
                if len(obj) >= MAX_CONTAINER_LEN:
                    raise SandboxError(f"List exceeds maximum size of {MAX_CONTAINER_LEN}.")
                self._charge_slots(1)
                obj.append(item)
            return safe_append
        if attr == "extend":
            def safe_extend(iterable: Any) -> None:
                items = self._materialize(iterable)
                if len(obj) + len(items) > MAX_CONTAINER_LEN:
                    raise SandboxError(f"List exceeds maximum size of {MAX_CONTAINER_LEN}.")
                self._charge_slots(len(items))
                obj.extend(items)
            return safe_extend
        if attr == "insert":
            def safe_insert(index: int, item: Any) -> None:
                if len(obj) >= MAX_CONTAINER_LEN:
                    raise SandboxError(f"List exceeds maximum size of {MAX_CONTAINER_LEN}.")
                self._charge_slots(1)
                obj.insert(index, item)
            return safe_insert
        if attr == "sort":
            def safe_sort(*, key: Any = None, reverse: bool = False) -> None:
                if key is None:
                    obj.sort(reverse=bool(reverse))
                else:
                    obj.sort(key=lambda x: self._call(key, [x], {}), reverse=bool(reverse))
            return safe_sort
        raise SandboxError(f"Attribute '{attr}' is not allowed on list.")

    def _get_dict_method(self, obj: dict[Any, Any], attr: str) -> Any:
        if attr == "copy":
            def safe_copy() -> dict[Any, Any]:
                self._charge_slots(len(obj), per_slot=64)
                return obj.copy()
            return safe_copy
        if attr in _DICT_SIMPLE_METHODS:
            return getattr(obj, attr)
        if attr == "keys":
            def safe_keys() -> list[Any]:
                self._charge_slots(len(obj))
                return list(obj.keys())
            return safe_keys
        if attr == "values":
            def safe_values() -> list[Any]:
                self._charge_slots(len(obj))
                return list(obj.values())
            return safe_values
        if attr == "items":
            def safe_items() -> list[tuple[Any, Any]]:
                self._charge_slots(len(obj), per_slot=32)
                return list(obj.items())
            return safe_items
        if attr == "setdefault":
            def safe_setdefault(key: Any, default: Any = None) -> Any:
                if key not in obj:
                    if len(obj) >= MAX_CONTAINER_LEN:
                        raise SandboxError(f"Dict exceeds maximum size of {MAX_CONTAINER_LEN}.")
                    self._charge_slots(1, per_slot=64)
                return obj.setdefault(key, default)
            return safe_setdefault
        if attr == "update":
            def safe_update(*args: Any, **kwargs: Any) -> None:
                if len(args) > 1:
                    raise TypeError("dict.update expected at most 1 positional argument.")
                if args:
                    src = args[0]
                    if isinstance(src, dict):
                        if len(obj) + len(src) > MAX_CONTAINER_LEN:
                            raise SandboxError(f"Dict exceeds maximum size of {MAX_CONTAINER_LEN}.")
                        self._charge_slots(len(src), per_slot=64)
                        obj.update(src)
                    else:
                        for k, v in self._materialize(src):
                            if k not in obj:
                                if len(obj) >= MAX_CONTAINER_LEN:
                                    raise SandboxError(f"Dict exceeds maximum size of {MAX_CONTAINER_LEN}.")
                                self._charge_slots(1, per_slot=64)
                            obj[k] = v
                if kwargs:
                    if len(obj) + len(kwargs) > MAX_CONTAINER_LEN:
                        raise SandboxError(f"Dict exceeds maximum size of {MAX_CONTAINER_LEN}.")
                    self._charge_slots(len(kwargs), per_slot=64)
                    obj.update(kwargs)
            return safe_update
        raise SandboxError(f"Attribute '{attr}' is not allowed on dict.")

    def _get_set_method(self, obj: set[Any], attr: str) -> Any:
        if attr == "copy":
            def safe_copy() -> set[Any]:
                self._charge_slots(len(obj), per_slot=48)
                return obj.copy()
            return safe_copy
        if attr in {"intersection", "difference"}:
            method = getattr(obj, attr)

            def safe_set_op(*others: Any) -> set[Any]:
                materialized = [self._materialize(o) for o in others]
                res = method(*materialized)
                self._charge_slots(len(res), per_slot=48)
                return res
            return safe_set_op
        if attr in _SET_SIMPLE_METHODS:
            return getattr(obj, attr)
        if attr == "add":
            def safe_add(item: Any) -> None:
                if item not in obj:
                    if len(obj) >= MAX_CONTAINER_LEN:
                        raise SandboxError(f"Set exceeds maximum size of {MAX_CONTAINER_LEN}.")
                    self._charge_slots(1, per_slot=48)
                obj.add(item)
            return safe_add
        if attr == "update":
            def safe_update(*others: Any) -> None:
                for other in others:
                    items = self._materialize(other)
                    if len(obj) + len(items) > MAX_CONTAINER_LEN:
                        raise SandboxError(f"Set exceeds maximum size of {MAX_CONTAINER_LEN}.")
                    self._charge_slots(len(items), per_slot=48)
                    obj.update(items)
            return safe_update
        if attr in {"union", "symmetric_difference"}:
            method = getattr(obj, attr)

            def safe_combine(*others: Any) -> set[Any]:
                materialized = [self._materialize(o) for o in others]
                res = method(*materialized)
                _check_container(res)
                self._charge_slots(len(res), per_slot=48)
                return res
            return safe_combine
        raise SandboxError(f"Attribute '{attr}' is not allowed on set.")

    def _call(self, callee: Any, pos_args: list[Any], kw_args: dict[str, Any]) -> Any:
        self._tick()
        if isinstance(callee, _UserFunction):
            return self._call_user_function(callee, pos_args, kw_args)
        if callable(callee):
            return callee(*pos_args, **kw_args)
        raise TypeError(f"'{type(callee).__name__}' object is not callable")

    def _call_user_function(self, func: _UserFunction, pos_args: list[Any], kw_args: dict[str, Any]) -> Any:
        if self.call_depth >= MAX_CALL_DEPTH:
            raise SandboxError(f"Maximum recursion depth ({MAX_CALL_DEPTH}) exceeded.")
        local_vars: dict[str, Any] = {}
        args_spec = func.args
        pos_only = [a.arg for a in args_spec.posonlyargs]
        regular = [a.arg for a in args_spec.args]
        all_pos = pos_only + regular
        kw_only = [a.arg for a in args_spec.kwonlyargs]
        defaults_offset = len(all_pos) - len(func.defaults)

        remaining_kw = dict(kw_args)
        extra_pos: list[Any] = []

        for idx, val in enumerate(pos_args):
            if idx < len(all_pos):
                local_vars[all_pos[idx]] = val
            else:
                extra_pos.append(val)

        if extra_pos:
            if args_spec.vararg is None:
                raise TypeError(
                    f"{func.name}() takes {len(all_pos)} positional arguments but {len(pos_args)} were given"
                )
            local_vars[args_spec.vararg.arg] = tuple(extra_pos)
        elif args_spec.vararg is not None:
            local_vars[args_spec.vararg.arg] = ()

        for idx, name in enumerate(all_pos):
            if name in local_vars:
                if name in remaining_kw and name not in pos_only:
                    raise TypeError(f"{func.name}() got multiple values for argument '{name}'")
                continue
            if name not in pos_only and name in remaining_kw:
                local_vars[name] = remaining_kw.pop(name)
            elif idx >= defaults_offset:
                local_vars[name] = func.defaults[idx - defaults_offset]
            else:
                raise TypeError(f"{func.name}() missing required positional argument: '{name}'")

        for name, default in zip(kw_only, func.kw_defaults):
            if name in remaining_kw:
                local_vars[name] = remaining_kw.pop(name)
            elif default is not _UNSET:
                local_vars[name] = default
            else:
                raise TypeError(f"{func.name}() missing required keyword-only argument: '{name}'")

        if remaining_kw:
            if args_spec.kwarg is None:
                unexpected = next(iter(remaining_kw))
                raise TypeError(f"{func.name}() got an unexpected keyword argument '{unexpected}'")
            local_vars[args_spec.kwarg.arg] = remaining_kw
        elif args_spec.kwarg is not None:
            local_vars[args_spec.kwarg.arg] = {}

        frame = _Frame(local_vars)
        call_scopes = (*func.closure, frame)
        self.call_depth += 1
        try:
            self._exec_block(func.body, call_scopes)
            return None
        except _ReturnSignal as signal:
            return signal.value
        finally:
            self.call_depth -= 1


def run_query(
    workspace: Workspace | None,
    code: str,
    *,
    projects: tuple[Workspace, ...] | None = None,
    registry: Any | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    activity_log_path: Path | str | None = None,
    telemetry_sink: dict[str, Any] | None = None,
    notify_callback: Any | None = None,
) -> dict[str, Any]:
    """Execute a read-only Python query against configured Workspace(s) in a restricted AST sandbox."""
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0.1 <= timeout <= MAX_TIMEOUT:
        raise SandboxError(f"timeout must be between 0.1 and {MAX_TIMEOUT} seconds.")
    started = time.perf_counter()
    sandbox = _Sandbox(
        workspace,
        projects=projects,
        registry=registry,
        timeout=float(timeout),
        activity_log_path=activity_log_path,
        notify_callback=notify_callback,
    )
    try:
        return sandbox.execute(code)
    except (SandboxError, WorkspaceError):
        raise
    except Exception as exc:
        raise SandboxError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        if telemetry_sink is not None:
            telemetry_sink.update(sandbox.build_telemetry(total_ms=(time.perf_counter() - started) * 1000.0))


def _build_unity_bindings(
    loop: asyncio.AbstractEventLoop,
    bridge: Any,
    *,
    read_only: bool,
    error_type: type[Exception],
    max_unity_calls: int,
) -> UnityCodeBindings:
    def _invoke_async(coro_factory: Any, remaining: float) -> Any:
        if remaining <= 0:
            raise SandboxError("Execution timed out.")

        async def _guarded() -> Any:
            return await asyncio.wait_for(coro_factory(), timeout=remaining)

        future = asyncio.run_coroutine_threadsafe(_guarded(), loop)
        try:
            return future.result(timeout=remaining + 1.0)
        except (TimeoutError, asyncio.TimeoutError, concurrent.futures.TimeoutError) as exc:
            future.cancel()
            raise SandboxError("Execution timed out.") from exc
        except concurrent.futures.CancelledError as exc:
            raise SandboxError("Execution cancelled.") from exc

    def _list_tools(search: str, include_schema: bool, remaining: float) -> dict[str, Any]:
        return _invoke_async(
            lambda: bridge.list_tools(search=search, include_schema=include_schema),
            remaining,
        )

    def _list_resources(remaining: float) -> dict[str, Any]:
        return _invoke_async(lambda: bridge.list_resources(), remaining)

    def _read_resource(uri: str, include_binary: bool, remaining: float) -> dict[str, Any]:
        return _invoke_async(
            lambda: bridge.read_resource(uri, include_binary=include_binary),
            remaining,
        )

    bridge_read_resources_fn = getattr(bridge, "read_resources", None)

    def _read_resources(
        uris: list[str],
        include_binary: bool,
        max_concurrency: int,
        remaining: float,
    ) -> list[dict[str, Any]]:
        if callable(bridge_read_resources_fn):
            return _invoke_async(
                lambda: bridge_read_resources_fn(
                    uris,
                    include_binary=include_binary,
                    max_concurrency=max_concurrency,
                    stop_on_error=False,
                ),
                remaining,
            )

        async def _gather_reads() -> list[dict[str, Any]]:
            sem = asyncio.Semaphore(max(1, min(MAX_UNITY_READ_CONCURRENCY, int(max_concurrency))))

            async def _one(uri: str) -> dict[str, Any]:
                async with sem:
                    return await bridge.read_resource(uri, include_binary=include_binary)

            outcomes = await asyncio.gather(*(_one(u) for u in uris), return_exceptions=True)
            out_list: list[dict[str, Any]] = []
            for uri, item in zip(uris, outcomes):
                if isinstance(item, asyncio.CancelledError):
                    raise item
                if isinstance(item, BaseException):
                    out_list.append({"uri": uri, "ok": False, "error": str(item)})
                else:
                    out_list.append({"uri": uri, "ok": True, "result": item})
            return out_list

        return _invoke_async(_gather_reads, remaining)

    def _call_tool(
        name: str,
        arguments: dict[str, Any],
        per_call_timeout: float | None,
        include_binary: bool,
        remaining: float,
    ) -> dict[str, Any]:
        effective = min(per_call_timeout, remaining) if per_call_timeout is not None else remaining
        bridge_timeout = max(1.0, effective)
        return _invoke_async(
            lambda: bridge.call_tool(
                name,
                arguments,
                timeout=bridge_timeout,
                include_binary=include_binary,
            ),
            remaining,
        )

    supports_tool_fn = getattr(bridge, "supports_tool", None)
    supports_batch_cb = (
        (lambda remaining: bool(_invoke_async(lambda: supports_tool_fn("batch_execute"), remaining)))
        if callable(supports_tool_fn)
        else None
    )

    return UnityCodeBindings(
        url=str(getattr(bridge, "url", "")),
        read_only=bool(read_only),
        list_tools=_list_tools,
        list_resources=_list_resources,
        read_resource=_read_resource,
        call_tool=None if read_only else _call_tool,
        error_type=error_type,
        max_calls=max_unity_calls,
        supports_batch_execute=supports_batch_cb,
        read_resources=_read_resources,
    )


async def run_unity_code(
    workspace: Workspace | None,
    bridge: Any,
    code: str,
    *,
    projects: tuple[Workspace, ...] | None = None,
    registry: Any | None = None,
    read_only: bool = False,
    timeout: float = DEFAULT_UNITY_CODE_TIMEOUT,
    error_type: type[Exception] = RuntimeError,
    max_unity_calls: int = MAX_UNITY_CALLS,
    activity_log_path: Path | str | None = None,
    telemetry_sink: dict[str, Any] | None = None,
    notify_callback: Any | None = None,
) -> dict[str, Any]:
    """Execute a Python Code Mode script against Unity MCP and configured Workspace(s)."""
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not 0.5 <= timeout <= MAX_UNITY_CODE_TIMEOUT
    ):
        raise SandboxError(f"timeout must be between 0.5 and {MAX_UNITY_CODE_TIMEOUT} seconds.")
    if not isinstance(max_unity_calls, int) or isinstance(max_unity_calls, bool) or max_unity_calls < 1:
        raise SandboxError("max_unity_calls must be a positive integer.")

    loop = asyncio.get_running_loop()
    bindings = _build_unity_bindings(
        loop,
        bridge,
        read_only=read_only,
        error_type=error_type,
        max_unity_calls=max_unity_calls,
    )

    def _exec() -> dict[str, Any]:
        started = time.perf_counter()
        sandbox = _Sandbox(
            workspace,
            projects=projects,
            registry=registry,
            timeout=float(timeout),
            unity=bindings,
            activity_log_path=activity_log_path,
            notify_callback=notify_callback,
        )
        try:
            return sandbox.execute(code)
        except (SandboxError, WorkspaceError, error_type):
            raise
        except Exception as exc:
            raise SandboxError(f"{type(exc).__name__}: {exc}") from exc
        finally:
            if telemetry_sink is not None:
                telemetry_sink.update(sandbox.build_telemetry(total_ms=(time.perf_counter() - started) * 1000.0))

    return await asyncio.to_thread(_exec)


async def run_code(
    workspace: Workspace | None,
    code: str,
    *,
    projects: tuple[Workspace, ...] | None = None,
    registry: Any | None = None,
    bridge: Any | None = None,
    diagnostics: Any | None = None,
    read_only: bool = False,
    dry_run: bool = False,
    write_lock: Any | None = None,
    timeout: float = DEFAULT_CODE_TIMEOUT,
    error_type: type[Exception] = RuntimeError,
    diag_error_type: type[Exception] = RuntimeError,
    max_unity_calls: int = MAX_UNITY_CALLS,
    max_diag_calls: int = MAX_DIAG_CALLS,
    max_write_ops: int = MAX_WRITE_OPS,
    activity_log_path: Path | str | None = None,
    telemetry_sink: dict[str, Any] | None = None,
    notify_callback: Any | None = None,
) -> dict[str, Any]:
    """Execute a unified Python Code Mode script with project reads/writes, optional Unity MCP, and diagnostics."""
    if (
        not isinstance(timeout, (int, float))
        or isinstance(timeout, bool)
        or not 0.5 <= timeout <= MAX_CODE_TIMEOUT
    ):
        raise SandboxError(f"timeout must be between 0.5 and {MAX_CODE_TIMEOUT} seconds.")
    if not isinstance(dry_run, bool):
        raise SandboxError("dry_run must be a bool.")
    if not isinstance(max_unity_calls, int) or isinstance(max_unity_calls, bool) or max_unity_calls < 1:
        raise SandboxError("max_unity_calls must be a positive integer.")
    if not isinstance(max_diag_calls, int) or isinstance(max_diag_calls, bool) or max_diag_calls < 1:
        raise SandboxError("max_diag_calls must be a positive integer.")
    if not isinstance(max_write_ops, int) or isinstance(max_write_ops, bool) or max_write_ops < 1:
        raise SandboxError("max_write_ops must be a positive integer.")

    bindings: UnityCodeBindings | None = None
    if bridge is not None:
        loop = asyncio.get_running_loop()
        bindings = _build_unity_bindings(
            loop,
            bridge,
            read_only=read_only,
            error_type=error_type,
            max_unity_calls=max_unity_calls,
        )

    def _exec() -> dict[str, Any]:
        started = time.perf_counter()
        sandbox = _Sandbox(
            workspace,
            projects=projects,
            registry=registry,
            timeout=float(timeout),
            unity=bindings,
            diagnostics=diagnostics,
            diag_error_type=diag_error_type,
            max_diag_calls=max_diag_calls,
            allow_writes=not read_only,
            dry_run=dry_run,
            write_lock=write_lock,
            max_write_ops=max_write_ops,
            activity_log_path=activity_log_path,
            notify_callback=notify_callback,
        )
        try:
            return sandbox.execute(code)
        except (SandboxError, WorkspaceError, error_type, diag_error_type):
            raise
        except Exception as exc:
            raise SandboxError(f"{type(exc).__name__}: {exc}") from exc
        finally:
            if telemetry_sink is not None:
                telemetry_sink.update(sandbox.build_telemetry(total_ms=(time.perf_counter() - started) * 1000.0))

    return await asyncio.to_thread(_exec)
