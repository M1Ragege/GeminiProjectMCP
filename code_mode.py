"""Zero-dependency Python AST sandbox for project queries, file edits, Unity MCP, and Blender MCP Code Mode."""

from __future__ import annotations

import ast
import asyncio
import concurrent.futures
from contextlib import contextmanager, nullcontext
import copy as _copy
from dataclasses import dataclass, field
from functools import wraps
import fnmatch as _fnmatch
import hashlib as _hashlib
import inspect
import json as _json
import math as _math
import os
from pathlib import Path
import re as _re
import subprocess

import scene_queries
import sys
import tempfile
from threading import Event
import time
from typing import Any, Callable

from activity_log import (
    read_entries as read_activity_entries,
    summarize_telemetry as summarize_activity_telemetry,
)
from activity_paging import read_safe_activity_page
from _blender_read_observation import ReadObservation
from blender_audit import ObservedSnapshot, audit_asset as audit_blender_asset
from blender_bridge import (
    BLENDER_PROP_CREATE_COMMAND, BLENDER_PROP_TARGET_COMMAND,
    BlenderCapabilities, BlenderDeadlineError, WorldSnapshotProjection, clear_scene_refusal, is_blender_clear_scene_command,
    BpyLookupProjection, is_blender_command_readonly, BlenderWriteReceipt, blender_write_verdict,
    BlenderBridge, BlenderDispatch, BlenderReadVeto, BlenderSnapshotRead,
    accepts_blender_deadline, blender_dispatch, validate_probe_commands,
    MAX_TEXT_CHARS as BLENDER_REPLY_CHARS,
)
from code_nav import check_code_syntax, check_csharp_body_syntax, csharp_parser_info, scan_csharp_lex
from unity_preflight import (
    RAW_STRING_HINT, lookup_warnings, reflection_error, reflection_queries, unity_body_errors,
)
from unity_index import capture_index_metrics, unity_index_backend_info
import outcomes
from unity_actions import classify_dispatch
from unity_compile import assess_compile, compiler_event, confirmed_clear, parse_console
from unity_editor import matches_editor_context, parse_editor_state, parse_project_identity
from diagnostics import compute_project_aliases
from model_transfer import (
    SCENE_INFO, _observation_state as _transfer_state, _scene_evidence as _transfer_scene,
    check_scene, placement_code, placement_evidence,
    plan_transfer as inspect_transfer, transfer_report, unity_result, validate_transfer,
)
from api_discovery import addressed_help, effective_apis
from product_metadata import product_identity
from project_jobs import JobBinding, validate_wait_ms
from session_policy import READ_ONLY_CODE_FUNCTIONS, READ_ONLY_PROJECT_MEMBERS, SESSION_ACCESS
from read_window import (
    MAX_READ_WINDOWS, MAX_WINDOW_CHARS, MIN_WINDOW_CHARS, ReadWindowError,
    bound_read_window, bound_read_windows, normalize_read_ranges, validate_read_options,
)
from workspace import READ_LIMIT, SEARCH_MATCH_LIMIT, DirtyCsChanged, Workspace, WorkspaceError, search_backend_info


CODE_LIMIT = 80_000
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
_WORK_PHASE_NAMES = frozenset({
    "source_read", "line_processing", "search_walk", "search_backend",
    "script_parse", "result_serialization",
})
DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 10.0
DEFAULT_CODE_TIMEOUT = 30.0
MAX_CODE_TIMEOUT = 120.0
DEFAULT_UNITY_CODE_TIMEOUT = DEFAULT_CODE_TIMEOUT
MAX_UNITY_CODE_TIMEOUT = MAX_CODE_TIMEOUT
MAX_UNITY_CALLS = 250
MAX_BLENDER_CALLS = 150
MAX_DIAG_CALLS = 30
MAX_WRITE_OPS = 50
MAX_WRITE_TEXT_LEN = 96_000
MAX_BATCH_EDITS = 50
MAX_UNITY_SEARCH_LEN = 200
MAX_UNITY_NAME_LEN = 200
MAX_UNITY_URI_LEN = 1024
MAX_BLENDER_NAME_LEN = 200
MAX_BLENDER_CODE_LEN = 96_000

_ALLOWED_RE_FLAGS = _re.IGNORECASE | _re.MULTILINE | _re.DOTALL
_UNSET = object()
_UNITY_ERR_PREFIX_RE = _re.compile(r"^\s*ERR\s*:", _re.IGNORECASE)
_UNITY_NULL_ERROR_STRINGS = frozenset({"none", "null", "false", "ok", "n/a"})
MAX_UNITY_ERRORS_RECORDED = 20
_PATH_TARGET_BUCKETS = frozenset({"edit", "create_file", "create_dir", "delete_file", "read", "browse", "check", "search_path"})
_UNITY_BATCH_CHUNK_SIZE = 25
DEFAULT_UNITY_READ_CONCURRENCY = 8
MAX_UNITY_READ_CONCURRENCY = 16


def _invalidates_edit_mode_cache(tool_name: str, arguments: dict[str, Any] | None) -> bool:
    return tool_name == "batch_execute" or not classify_dispatch(tool_name, arguments).replay_safe


def _cs_string_literal(value: str) -> str:
    return _json.dumps(value, ensure_ascii=False)


def _cs_string_array_expr(items: list[str]) -> str:
    if not items:
        return "new string[0]"
    return "new string[] { " + ", ".join(_cs_string_literal(item) for item in items) + " }"


_CS_UNITY_ENGINE_TYPES = frozenset({
    "Vector2", "Vector3", "Vector4", "Quaternion", "Color", "Color32", "Rect", "Bounds",
    "Matrix4x4", "GameObject", "Transform", "RectTransform", "Component", "MonoBehaviour",
    "ScriptableObject", "Material", "Shader", "Mesh", "Texture", "Texture2D", "RenderTexture",
    "Sprite", "SpriteRenderer", "Renderer", "MeshRenderer", "SkinnedMeshRenderer",
    "LineRenderer", "TrailRenderer", "Camera", "Light", "Collider", "BoxCollider",
    "SphereCollider", "CapsuleCollider", "MeshCollider", "WheelCollider", "Rigidbody",
    "ParticleSystem", "AudioSource", "AudioClip", "Canvas", "CanvasGroup", "CanvasScaler",
    "Resources", "Debug", "Application", "Time", "Mathf", "LayerMask", "Physics",
    "QualitySettings", "ColorUtility", "PrimitiveType", "AnimationCurve", "Gradient",
    "Terrain", "Screen", "Input", "PlayerPrefs", "JsonUtility", "Font", "GUIStyle",
    "GUILayout", "WaitForSeconds", "Coroutine", "Animator",
})
_CS_PRIMITIVE_TYPES = frozenset({"Sphere", "Capsule", "Cylinder", "Cube", "Plane", "Quad"})
_CS_PRIMITIVE_TYPE_ACCESS_RE = _re.compile(
    r"\b(?:UnityEngine\.)?PrimitiveType\.([A-Za-z_][A-Za-z0-9_]*)\b"
)
_CS_BAD_COLOR_MEMBERS = frozenset({
    "orange", "purple", "pink", "brown", "violet", "lime", "gold", "silver",
    "navy", "teal", "indigo", "coral", "beige", "maroon", "olive",
})
_CS_COLOR_MEMBER_RE = _re.compile(r"\bUnityEngine\.Color\.([A-Za-z_][A-Za-z0-9_]*)\b")
_CS_BAD_KEYCODE_MAP = {
    "Enter": "Return",
    "Esc": "Escape",
    "Ctrl": "LeftControl",
    "Alt": "LeftAlt",
    "Shift": "LeftShift",
    "Del": "Delete",
}
_CS_KEYCODE_MEMBER_RE = _re.compile(r"\b(?:UnityEngine\.)?KeyCode\.([A-Za-z_][A-Za-z0-9_]*)\b")
_CS_USING_DIRECTIVE_RE = _re.compile(
    r"(?:^|[;{}\n])\s*using\s+(?:static\s+)?[A-Za-z_][A-Za-z0-9_.]*\s*(?:=\s*[A-Za-z_][A-Za-z0-9_.<>]*\s*)?;"
)
_CS_WRONG_EDITOR_NS_RE = _re.compile(
    r"\bUnityEditor\.(" + "|".join(sorted(_CS_UNITY_ENGINE_TYPES)) + r")\b"
)
_CS_WRONG_EDITOR_SCENE_MANAGER_RE = _re.compile(
    r"\bUnityEditor\.SceneManagement\.SceneManager\b"
)
_CS_SYSTEM_TUPLE_RE = _re.compile(r"\bSystem\.Tuple\b")
_CS_VALUE_TUPLE_RE = _re.compile(r"\bSystem\.ValueTuple\b")
_CS_TYPE_REF_PAT = (
    r"[A-Za-z_][A-Za-z0-9_.]*"
    r"(?:<[A-Za-z0-9_.,\s\[\]?]+(?:<[A-Za-z0-9_.,\s\[\]?]+>[A-Za-z0-9_.,\s\[\]?]*)*>)?"
    r"(?:\[\s*,*\s*\])?"
)
_CS_OUT_VAR_RE = _re.compile(r"(?<![.@])\bout\s+var\b")
_CS_OUT_DISCARD_RE = _re.compile(r"(?<![.@])\bout\s+_\b")
_CS_OUT_TYPED_VAR_RE = _re.compile(
    r"(?<![.@])\bout\s+(?!var\b)(" + _CS_TYPE_REF_PAT + r")\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?=[,)])"
)
_CS_DELEGATE_OPEN_RE = _re.compile(r"\bdelegate\s*\([^)]*$")
_CS_NULL_COALESCE_ASSIGN_RE = _re.compile(r"\?\?=")
_CS_IS_NOT_RE = _re.compile(r"(?<![.@])\bis\s+not\b")
_CS_IS_NULL_RE = _re.compile(r"(?<![.@])\bis\s+null\b")
_CS_IS_RELATIONAL_RE = _re.compile(r"(?<![.@])\bis\s*(?:>=|<=|>|<)")
_CS_IS_DECL_PATTERN_RE = _re.compile(
    r"(?<![.@])\bis\s+(?!not\b|null\b|true\b|false\b)(" + _CS_TYPE_REF_PAT + r")\s+"
    r"(?!(?:select|where|orderby|group|join|let|into|from|in|as|is|else|ascending|descending|by|on|equals)\b)"
    r"([A-Za-z_][A-Za-z0-9_]*)\b"
)
_CS_TARGET_TYPED_NEW_RE = _re.compile(r"(?<![.@])\bnew\s*\(")
_CS_SWITCH_EXPR_RE = _re.compile(r"(?<![.@])\bswitch\s*\{")
_CS_TUPLE_DECONSTRUCT_RE = _re.compile(r"\bvar\s*\(\s*[A-Za-z_][A-Za-z0-9_]*\s*,")
_CS_TYPED_DECONSTRUCT_RE = _re.compile(
    r"(?:^|[;{}\n])[ \t]*\(\s*" + _CS_TYPE_REF_PAT + r"\s+[A-Za-z_][A-Za-z0-9_]*\s*,[^)]*\)\s*="
)
_CS_GENERIC_TUPLE_RE = _re.compile(r"<\s*\([^()]*,[^()]*\)\s*[>,]")
_CS_INDEX_FROM_END_RE = _re.compile(r"\[\s*\^\s*[A-Za-z0-9_(]")
_CS_RANGE_OP_RE = _re.compile(r"(?<!\.)\.\.(?!\.)")
_CS_DEFAULT_LITERAL_RE = _re.compile(r"(?<![.@])\bdefault\s*(?=[;,)}])")
_CS_USING_VAR_DECL_RE = _re.compile(
    r"(?:^|[;{}\n])[ \t]*using\s+(?:var|" + _CS_TYPE_REF_PAT + r")\s+[A-Za-z_][A-Za-z0-9_]*\s*="
)
_CS_DIGIT_SEP_RE = _re.compile(
    r"(?<![A-Za-z0-9_])(?:0[xXbB][0-9A-Fa-f]+_[0-9A-Fa-f_]*|[0-9]+_[0-9_]+)"
)
_CS_STATIC_LAMBDA_RE = _re.compile(
    r"(?<![.@])\bstatic\s+(?:\([^)]*\)|[A-Za-z_][A-Za-z0-9_]*)\s*=>"
)
_CS_LOCAL_FUNC_SKIP_FIRST = frozenset({
    "if", "else", "for", "foreach", "while", "do", "switch", "case", "catch", "finally",
    "using", "lock", "fixed", "return", "throw", "yield", "new", "delegate", "typeof",
    "sizeof", "nameof", "checked", "unchecked", "await", "goto", "in", "as", "is", "var",
})
_CS_LOCAL_FUNC_RE = _re.compile(
    r"(?:^|[;{}\n])[ \t]*(?:(?:static|async|unsafe)\s+)*"
    r"(" + _CS_TYPE_REF_PAT + r")\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*"
    r"(?:<[A-Za-z0-9_.,\s]+>)?\s*"
    r"\([^;{}()]*\)\s*(?:\{|=>)"
)
_CS_EDIT_MODE_ONLY_RE = _re.compile(
    r"\b(?:EditorSceneManager\.(?:SaveScene|SaveOpenScenes|OpenScene|NewScene)"
    r"|PrefabUtility\.(?:SaveAsPrefabAsset|SaveAsPrefabAssetAndConnect))\b"
)
_CS_SAFETY_BLOCKED_RE = _re.compile(
    r"\b(AssetDatabase\.DeleteAsset|File\.Delete|Directory\.Delete|Process\.Start)\b"
)
_CS_PROTECTION_LEVEL_HINT = (
    "execute_code compiles into a separate dynamic assembly and cannot access private or internal members; "
    "use UnityEditor.SerializedObject (for serialized MonoBehaviour/ScriptableObject fields) "
    "or System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Instance."
)
_CS_MISSING_MEMBER_HINT = (
    "The referenced field, property, or method does not exist on that type; inspect the script via "
    "file_outline/read_file or verify serialized fields via UnityEditor.SerializedObject / Reflection before retrying."
)
_CS_NULL_REF_HINT = (
    "NullReferenceException inside execute_code: check every GameObject.Find, GetComponent, GetField, "
    "or collection lookup for null and return the name of the first null step instead of chaining dereferences."
)
_CS_FORMAT_EXCEPTION_HINT = (
    "FormatException inside execute_code: pass System.Globalization.CultureInfo.InvariantCulture to "
    "float.Parse / double.Parse / TryParse (non-US Windows locales use ',' as decimal separator)."
)


def _hint_for_unity_execute_error(err_msg: str) -> str | None:
    low = (err_msg or "").casefold()
    if not low:
        return None
    if "inaccessible due to its protection level" in low:
        return _CS_PROTECTION_LEVEL_HINT
    if "type or namespace name" in low and "could not be found" in low:
        return ("Check the public type and namespace with unity.check_code(code, verify_types=True). "
                "Use file_outline or read_symbol to verify the declaration.")
    if "does not contain a definition for" in low:
        return _CS_MISSING_MEMBER_HINT
    if "object reference not set to an instance of an object" in low or "nullreferenceexception" in low:
        return _CS_NULL_REF_HINT
    if "input string was not in a correct format" in low or "formatexception" in low:
        return _CS_FORMAT_EXCEPTION_HINT
    return None


def _strip_csharp_with_diagnostics(code: str) -> tuple[str, list[str]]:
    stripped, diagnostics, _ = scan_csharp_lex(code, keep_interpolations=True)
    issues = []
    for diagnostic in diagnostics[:3]:
        message = diagnostic["error"]
        message = message[0].lower() + message[1:].replace("'", "`")
        if "string literal" in message or "string quotes" in message:
            message += " " + RAW_STRING_HINT
        issues.append(f"Line {diagnostic['line']}: {message}")
    return stripped, issues


def _lint_unity_csharp6(code: str, *, lexed: tuple[str, list[str]] | None = None) -> list[str]:
    """Fast pre-flight check for common Unity CodeDom (C# 6 method-body) compilation errors."""
    stripped, lex_issues = lexed if lexed is not None else _strip_csharp_with_diagnostics(code)
    if lex_issues:
        return lex_issues[:3]
    issues = unity_body_errors(stripped)

    m_using = _CS_USING_DIRECTIVE_RE.search(stripped)
    if m_using:
        line_no = stripped.count("\n", 0, m_using.start()) + 1
        issues.append(
            f"Line {line_no}: `using` directives are not allowed inside execute_code method bodies; "
            "use fully qualified type names (e.g. UnityEngine.GameObject)."
        )

    bad_ns: list[str] = []
    for m_ns in _CS_WRONG_EDITOR_NS_RE.finditer(stripped):
        tname = m_ns.group(1)
        if tname not in bad_ns:
            bad_ns.append(tname)
    if _CS_WRONG_EDITOR_SCENE_MANAGER_RE.search(stripped):
        if "SceneManagement.SceneManager" not in bad_ns:
            bad_ns.append("SceneManagement.SceneManager")
    if bad_ns:
        sample = ", ".join(f"UnityEditor.{t} -> UnityEngine.{t}" for t in bad_ns[:4])
        issues.append(f"Wrong namespace for UnityEngine type(s): {sample}.")

    m_tup = _CS_SYSTEM_TUPLE_RE.search(stripped)
    if m_tup:
        line_no = stripped.count("\n", 0, m_tup.start()) + 1
        issues.append(
            f"Line {line_no}: `System.Tuple` causes ambiguous assembly errors in Unity CodeDom; "
            "use Dictionary<string, object>, arrays, or parallel lists instead."
        )

    m_out = _CS_OUT_VAR_RE.search(stripped)
    if m_out:
        line_no = stripped.count("\n", 0, m_out.start()) + 1
        issues.append(
            f"Line {line_no}: inline `out var` is C# 7+ and fails in C# 6 CodeDom; "
            "declare the variable before the call."
        )
    else:
        for m_out_typed in _CS_OUT_TYPED_VAR_RE.finditer(stripped):
            prefix = stripped[max(0, m_out_typed.start() - 60):m_out_typed.start()]
            if _CS_DELEGATE_OPEN_RE.search(prefix):
                continue
            line_no = stripped.count("\n", 0, m_out_typed.start()) + 1
            issues.append(
                f"Line {line_no}: inline `out {m_out_typed.group(1)} {m_out_typed.group(2)}` is C# 7+ and fails in C# 6 CodeDom; "
                "declare the variable before the call."
            )
            break

    m_nc = _CS_NULL_COALESCE_ASSIGN_RE.search(stripped)
    if m_nc:
        line_no = stripped.count("\n", 0, m_nc.start()) + 1
        issues.append(
            f"Line {line_no}: null-coalescing assignment `??=` is C# 8+ and fails in C# 6 CodeDom; "
            "use `if (x == null) x = ...;`."
        )

    m_is_not = _CS_IS_NOT_RE.search(stripped)
    if m_is_not:
        line_no = stripped.count("\n", 0, m_is_not.start()) + 1
        issues.append(
            f"Line {line_no}: `is not` pattern matching is C# 9+ and fails in C# 6 CodeDom; "
            "use `!= null` or `!(x is Type)`."
        )

    m_is_null = _CS_IS_NULL_RE.search(stripped)
    if m_is_null:
        line_no = stripped.count("\n", 0, m_is_null.start()) + 1
        issues.append(
            f"Line {line_no}: `is null` pattern matching is C# 7+ and fails in C# 6 CodeDom; "
            "use `== null` instead."
        )

    m_is_decl = _CS_IS_DECL_PATTERN_RE.search(stripped)
    if m_is_decl:
        line_no = stripped.count("\n", 0, m_is_decl.start()) + 1
        issues.append(
            f"Line {line_no}: declaration pattern `is {m_is_decl.group(1)} {m_is_decl.group(2)}` is C# 7+ and fails in C# 6 CodeDom; "
            "use `var x = obj as Type; if (x != null) ...`."
        )

    m_new = _CS_TARGET_TYPED_NEW_RE.search(stripped)
    if m_new:
        line_no = stripped.count("\n", 0, m_new.start()) + 1
        issues.append(
            f"Line {line_no}: target-typed `new(...)` is C# 9+ and fails in C# 6 CodeDom; "
            "specify the full type name after `new`."
        )

    m_sw = _CS_SWITCH_EXPR_RE.search(stripped)
    if m_sw:
        line_no = stripped.count("\n", 0, m_sw.start()) + 1
        issues.append(
            f"Line {line_no}: `switch {{ ... }}` expression is C# 8+ and fails in C# 6 CodeDom; "
            "use a standard `switch (x)` statement or `if`/`else`."
        )

    m_decon = _CS_TUPLE_DECONSTRUCT_RE.search(stripped)
    if m_decon:
        line_no = stripped.count("\n", 0, m_decon.start()) + 1
        issues.append(
            f"Line {line_no}: tuple deconstruction `var (a, b) = ...` is C# 7+ and fails in C# 6 CodeDom; "
            "declare separate variables instead."
        )

    m_idx = _CS_INDEX_FROM_END_RE.search(stripped)
    if m_idx:
        line_no = stripped.count("\n", 0, m_idx.start()) + 1
        issues.append(
            f"Line {line_no}: index-from-end `[^n]` is C# 8+ and fails in C# 6 CodeDom; "
            "use `[arr.Length - n]` or `[list.Count - n]`."
        )

    m_rng = _CS_RANGE_OP_RE.search(stripped)
    if m_rng:
        line_no = stripped.count("\n", 0, m_rng.start()) + 1
        issues.append(
            f"Line {line_no}: range operator `..` is C# 8+ and fails in C# 6 CodeDom; "
            "use `Substring(...)` or `GetRange(...)` / `Skip`/`Take`."
        )

    m_def = _CS_DEFAULT_LITERAL_RE.search(stripped)
    if m_def:
        line_no = stripped.count("\n", 0, m_def.start()) + 1
        issues.append(
            f"Line {line_no}: target-typed `default` literal is C# 7.1+ and fails in C# 6 CodeDom; "
            "use `default(Type)` instead."
        )

    m_out_disc = _CS_OUT_DISCARD_RE.search(stripped)
    if m_out_disc:
        line_no = stripped.count("\n", 0, m_out_disc.start()) + 1
        issues.append(
            f"Line {line_no}: `out _` discard is C# 7+ and fails in C# 6 CodeDom; "
            "declare a dummy variable before the call."
        )

    m_vt = _CS_VALUE_TUPLE_RE.search(stripped)
    if m_vt:
        line_no = stripped.count("\n", 0, m_vt.start()) + 1
        issues.append(
            f"Line {line_no}: `System.ValueTuple` is C# 7+ and fails in C# 6 CodeDom; "
            "use Dictionary<string, object>, arrays, or parallel lists instead."
        )
    else:
        m_gt = _CS_GENERIC_TUPLE_RE.search(stripped)
        if m_gt:
            line_no = stripped.count("\n", 0, m_gt.start()) + 1
            issues.append(
                f"Line {line_no}: ValueTuple generic type argument `<(T1, T2)>` is C# 7+ and fails in C# 6 CodeDom; "
                "use Dictionary<string, object>, arrays, or parallel lists instead."
            )
        else:
            m_td = _CS_TYPED_DECONSTRUCT_RE.search(stripped)
            if m_td:
                line_no = stripped.count("\n", 0, m_td.start()) + 1
                issues.append(
                    f"Line {line_no}: typed tuple deconstruction `(T a, T b) = ...` is C# 7+ and fails in C# 6 CodeDom; "
                    "declare separate variables instead."
                )

    m_uvar = _CS_USING_VAR_DECL_RE.search(stripped)
    if m_uvar:
        line_no = stripped.count("\n", 0, m_uvar.start()) + 1
        issues.append(
            f"Line {line_no}: `using var ...;` declaration is C# 8+ and fails in C# 6 CodeDom; "
            "use a `using (var x = ...) { ... }` block instead."
        )

    m_dsep = _CS_DIGIT_SEP_RE.search(stripped)
    if m_dsep:
        line_no = stripped.count("\n", 0, m_dsep.start()) + 1
        issues.append(
            f"Line {line_no}: numeric digit separator `{m_dsep.group(0)}` is C# 7+ and fails in C# 6 CodeDom; "
            "remove `_` from numeric literals."
        )

    m_is_rel = _CS_IS_RELATIONAL_RE.search(stripped)
    if m_is_rel:
        line_no = stripped.count("\n", 0, m_is_rel.start()) + 1
        issues.append(
            f"Line {line_no}: relational pattern `{m_is_rel.group(0)}` is C# 9+ and fails in C# 6 CodeDom; "
            "use standard comparison operators (`>`, `<`, `>=`, `<=`)."
        )

    m_sl = _CS_STATIC_LAMBDA_RE.search(stripped)
    if m_sl:
        line_no = stripped.count("\n", 0, m_sl.start()) + 1
        issues.append(
            f"Line {line_no}: `static` lambda expression is C# 9+ and fails in C# 6 CodeDom; "
            "remove the `static` modifier."
        )

    for m_lf in _CS_LOCAL_FUNC_RE.finditer(stripped):
        ret_type = m_lf.group(1)
        fn_name = m_lf.group(2)
        if ret_type in _CS_LOCAL_FUNC_SKIP_FIRST or fn_name in _CS_LOCAL_FUNC_SKIP_FIRST:
            continue
        line_no = stripped.count("\n", 0, m_lf.start(1)) + 1
        issues.append(
            f"Line {line_no}: local function `{ret_type} {fn_name}(...)` is C# 7+ and fails in C# 6 CodeDom; "
            "use a `System.Action<...>` / `System.Func<...>` delegate instead."
        )
        break

    for m_pt in _CS_PRIMITIVE_TYPE_ACCESS_RE.finditer(stripped):
        member = m_pt.group(1)
        if member not in _CS_PRIMITIVE_TYPES:
            line_no = stripped.count("\n", 0, m_pt.start()) + 1
            if member == "Box":
                hint = "use `UnityEngine.PrimitiveType.Cube`"
            else:
                hint = "valid values: Sphere, Capsule, Cylinder, Cube, Plane, Quad"
            issues.append(
                f"Line {line_no}: `UnityEngine.PrimitiveType.{member}` does not exist ({hint})."
            )
            break

    for m_col in _CS_COLOR_MEMBER_RE.finditer(stripped):
        member = m_col.group(1)
        if member.casefold() in _CS_BAD_COLOR_MEMBERS:
            line_no = stripped.count("\n", 0, m_col.start()) + 1
            issues.append(
                f"Line {line_no}: `UnityEngine.Color.{member}` does not exist; "
                "use `new UnityEngine.Color(r, g, b)` or `UnityEngine.ColorUtility.TryParseHtmlString`."
            )
            break

    for m_kc in _CS_KEYCODE_MEMBER_RE.finditer(stripped):
        member = m_kc.group(1)
        replacement = _CS_BAD_KEYCODE_MAP.get(member)
        if replacement:
            line_no = stripped.count("\n", 0, m_kc.start()) + 1
            issues.append(
                f"Line {line_no}: `UnityEngine.KeyCode.{member}` does not exist; "
                f"use `UnityEngine.KeyCode.{replacement}`."
            )
            break

    if not issues:
        parsed = check_csharp_body_syntax(code)
        if parsed and not parsed["ok"]:
            issues.append(f"Line {parsed['line']}: column {parsed['offset']}. {parsed['error']}")
    return issues[:8]


def _inspect_scene_core_csharp_body() -> str:
    """Return the C# 6 body for a single inspect_scene query using pre-declared filter variables."""
    return """
var targetNames = new System.Collections.Generic.HashSet<string>(nameArr);
var scene = UnityEngine.SceneManagement.SceneManager.GetActiveScene();
var roots = scene.GetRootGameObjects();
var stack = new System.Collections.Generic.Stack<UnityEngine.Transform>();
bool parentFound = true;

if (!string.IsNullOrEmpty(parentPath)) {
    var segs = parentPath.Trim('/').Split('/');
    var currentLevel = new System.Collections.Generic.List<UnityEngine.Transform>();
    for (int i = 0; i < roots.Length; i++) {
        if (roots[i] != null && roots[i].name == segs[0]) {
            currentLevel.Add(roots[i].transform);
        }
    }
    for (int s = 1; s < segs.Length && currentLevel.Count > 0; s++) {
        var nextLevel = new System.Collections.Generic.List<UnityEngine.Transform>();
        for (int c = 0; c < currentLevel.Count; c++) {
            var p = currentLevel[c];
            for (int k = 0; k < p.childCount; k++) {
                var ch = p.GetChild(k);
                if (ch.name == segs[s]) nextLevel.Add(ch);
            }
        }
        currentLevel = nextLevel;
    }
    if (currentLevel.Count == 0) {
        parentFound = false;
    } else {
        for (int i = currentLevel.Count - 1; i >= 0; i--) {
            stack.Push(currentLevel[i]);
        }
    }
} else {
    for (int i = roots.Length - 1; i >= 0; i--) {
        if (roots[i] != null) stack.Push(roots[i].transform);
    }
}

var objects = new System.Collections.Generic.List<System.Collections.Generic.Dictionary<string, object>>();
int scanned = 0;
bool truncated = false;

for (int guard = 0; guard < 200000 && stack.Count > 0; guard++) {
    var tr = stack.Pop();
    if (tr == null) continue;
    var go = tr.gameObject;
    if (!includeInactive && !go.activeSelf) continue;
    scanned++;

    bool ok = true;
    if (targetNames.Count > 0 && !targetNames.Contains(go.name)) ok = false;
    if (ok && !string.IsNullOrEmpty(namePrefix) && !go.name.StartsWith(namePrefix, System.StringComparison.OrdinalIgnoreCase)) ok = false;

    UnityEngine.Component[] allComps = null;
    if (ok && !string.IsNullOrEmpty(reqComp)) {
        allComps = go.GetComponents<UnityEngine.Component>();
        bool hasComp = false;
        for (int c = 0; c < allComps.Length; c++) {
            var comp = allComps[c];
            if (comp == null) continue;
            var ct = comp.GetType();
            if (string.Equals(ct.Name, reqComp, System.StringComparison.OrdinalIgnoreCase) ||
                string.Equals(ct.FullName, reqComp, System.StringComparison.OrdinalIgnoreCase)) {
                hasComp = true;
                break;
            }
        }
        if (!hasComp) ok = false;
    }

    if (ok) {
        if (objects.Count >= maxObjects) {
            truncated = true;
            break;
        }
        if (allComps == null) allComps = go.GetComponents<UnityEngine.Component>();
        var pathParts = new System.Collections.Generic.List<string>();
        var cur = tr;
        for (int d = 0; d < 64 && cur != null; d++) {
            pathParts.Add(cur.name);
            cur = cur.parent;
        }
        pathParts.Reverse();

        var compNames = new System.Collections.Generic.List<string>();
        for (int c = 0; c < allComps.Length; c++) {
            compNames.Add(allComps[c] != null ? allComps[c].GetType().Name : "Missing");
        }

        var entry = new System.Collections.Generic.Dictionary<string, object> {
            { "id", go.GetInstanceID() },
            { "name", go.name },
            { "path", string.Join("/", pathParts.ToArray()) },
            { "active", go.activeSelf },
            { "activeInHierarchy", go.activeInHierarchy },
            { "childCount", tr.childCount },
            { "componentTypes", compNames }
        };

        if (inspectComps.Length > 0) {
            var compData = new System.Collections.Generic.Dictionary<string, object>();
            for (int ic = 0; ic < inspectComps.Length; ic++) {
                string want = inspectComps[ic];
                UnityEngine.Component foundComp = null;
                for (int c = 0; c < allComps.Length; c++) {
                    var comp = allComps[c];
                    if (comp == null) continue;
                    var ct = comp.GetType();
                    if (string.Equals(ct.Name, want, System.StringComparison.OrdinalIgnoreCase) ||
                        string.Equals(ct.FullName, want, System.StringComparison.OrdinalIgnoreCase)) {
                        foundComp = comp;
                        break;
                    }
                }
                if (foundComp == null) continue;
                var rt = foundComp as UnityEngine.RectTransform;
                if (rt != null && string.Equals(want, "RectTransform", System.StringComparison.OrdinalIgnoreCase)) {
                    compData["RectTransform"] = new System.Collections.Generic.Dictionary<string, object> {
                        { "anchorMin", new System.Collections.Generic.Dictionary<string, object> { { "x", rt.anchorMin.x }, { "y", rt.anchorMin.y } } },
                        { "anchorMax", new System.Collections.Generic.Dictionary<string, object> { { "x", rt.anchorMax.x }, { "y", rt.anchorMax.y } } },
                        { "anchoredPosition", new System.Collections.Generic.Dictionary<string, object> { { "x", rt.anchoredPosition.x }, { "y", rt.anchoredPosition.y } } },
                        { "sizeDelta", new System.Collections.Generic.Dictionary<string, object> { { "x", rt.sizeDelta.x }, { "y", rt.sizeDelta.y } } },
                        { "pivot", new System.Collections.Generic.Dictionary<string, object> { { "x", rt.pivot.x }, { "y", rt.pivot.y } } },
                        { "localEulerAngles", new System.Collections.Generic.Dictionary<string, object> { { "x", rt.localEulerAngles.x }, { "y", rt.localEulerAngles.y }, { "z", rt.localEulerAngles.z } } },
                        { "localScale", new System.Collections.Generic.Dictionary<string, object> { { "x", rt.localScale.x }, { "y", rt.localScale.y }, { "z", rt.localScale.z } } }
                    };
                    continue;
                }
                var tf = foundComp as UnityEngine.Transform;
                if (tf != null && string.Equals(want, "Transform", System.StringComparison.OrdinalIgnoreCase)) {
                    compData["Transform"] = new System.Collections.Generic.Dictionary<string, object> {
                        { "localPosition", new System.Collections.Generic.Dictionary<string, object> { { "x", tf.localPosition.x }, { "y", tf.localPosition.y }, { "z", tf.localPosition.z } } },
                        { "worldPosition", new System.Collections.Generic.Dictionary<string, object> { { "x", tf.position.x }, { "y", tf.position.y }, { "z", tf.position.z } } },
                        { "localEulerAngles", new System.Collections.Generic.Dictionary<string, object> { { "x", tf.localEulerAngles.x }, { "y", tf.localEulerAngles.y }, { "z", tf.localEulerAngles.z } } },
                        { "localScale", new System.Collections.Generic.Dictionary<string, object> { { "x", tf.localScale.x }, { "y", tf.localScale.y }, { "z", tf.localScale.z } } }
                    };
                    continue;
                }
                var props = new System.Collections.Generic.Dictionary<string, object>();
                var so = new UnityEditor.SerializedObject(foundComp);
                var prop = so.GetIterator();
                if (prop.NextVisible(true)) {
                    int added = 0;
                    for (int p = 0; p < 500 && added < 40; p++) {
                        string pname = prop.name;
                        bool keep = true;
                        if (fieldFilters.Length > 0) {
                            keep = false;
                            for (int f = 0; f < fieldFilters.Length; f++) {
                                if (pname.IndexOf(fieldFilters[f], System.StringComparison.OrdinalIgnoreCase) >= 0) {
                                    keep = true;
                                    break;
                                }
                            }
                        } else if (pname == "m_Script") {
                            keep = false;
                        }
                        if (keep) {
                            object val = null;
                            var pt = prop.propertyType;
                            if (pt == UnityEditor.SerializedPropertyType.ObjectReference) {
                                val = prop.objectReferenceValue != null
                                    ? prop.objectReferenceValue.name + " (" + prop.objectReferenceValue.GetInstanceID() + ")"
                                    : null;
                            } else if (pt == UnityEditor.SerializedPropertyType.Integer) {
                                val = prop.intValue;
                            } else if (pt == UnityEditor.SerializedPropertyType.Boolean) {
                                val = prop.boolValue;
                            } else if (pt == UnityEditor.SerializedPropertyType.Float) {
                                val = prop.floatValue;
                            } else if (pt == UnityEditor.SerializedPropertyType.String) {
                                val = prop.stringValue;
                            } else if (pt == UnityEditor.SerializedPropertyType.Enum) {
                                int eidx = prop.enumValueIndex;
                                val = (eidx >= 0 && eidx < prop.enumDisplayNames.Length)
                                    ? prop.enumDisplayNames[eidx]
                                    : eidx.ToString();
                            } else if (pt == UnityEditor.SerializedPropertyType.Vector2) {
                                var v2 = prop.vector2Value;
                                val = new System.Collections.Generic.Dictionary<string, object> { { "x", v2.x }, { "y", v2.y } };
                            } else if (pt == UnityEditor.SerializedPropertyType.Vector3) {
                                var v3 = prop.vector3Value;
                                val = new System.Collections.Generic.Dictionary<string, object> { { "x", v3.x }, { "y", v3.y }, { "z", v3.z } };
                            } else if (pt == UnityEditor.SerializedPropertyType.Color) {
                                var col = prop.colorValue;
                                val = new System.Collections.Generic.Dictionary<string, object> { { "r", col.r }, { "g", col.g }, { "b", col.b }, { "a", col.a } };
                            } else if (prop.isArray) {
                                val = "Array[" + prop.arraySize + "]";
                            } else {
                                val = pt.ToString();
                            }
                            props[pname] = val;
                            added++;
                        }
                        if (!prop.NextVisible(false)) break;
                    }
                }
                compData[foundComp.GetType().Name] = props;
            }
            entry["components"] = compData;
        }

        if (includeMaterials) {
            var matList = new System.Collections.Generic.List<System.Collections.Generic.Dictionary<string, object>>();
            var rends = go.GetComponents<UnityEngine.Renderer>();
            for (int r = 0; r < rends.Length; r++) {
                var rend = rends[r];
                if (rend == null) continue;
                var smats = rend.sharedMaterials;
                if (smats == null) continue;
                for (int m = 0; m < smats.Length; m++) {
                    var mat = smats[m];
                    if (mat == null) {
                        matList.Add(new System.Collections.Generic.Dictionary<string, object> {
                            { "renderer", rend.GetType().Name },
                            { "slot", m },
                            { "name", null },
                            { "shader", null },
                            { "assetPath", null }
                        });
                    } else {
                        matList.Add(new System.Collections.Generic.Dictionary<string, object> {
                            { "renderer", rend.GetType().Name },
                            { "slot", m },
                            { "name", mat.name },
                            { "shader", mat.shader != null ? mat.shader.name : null },
                            { "assetPath", UnityEditor.AssetDatabase.GetAssetPath(mat) }
                        });
                    }
                }
            }
            entry["materials"] = matList;
        }

        if (treeDepth > 0 && tr.childCount > 0) {
            int treeNodes = 0;
            bool treeTrunc = false;
            System.Func<UnityEngine.Transform, int, System.Collections.Generic.Dictionary<string, object>> dumpNode = null;
            dumpNode = (UnityEngine.Transform nodeTr, int depth) => {
                treeNodes++;
                var nodeGo = nodeTr.gameObject;
                var nComps = nodeGo.GetComponents<UnityEngine.Component>();
                var nCompNames = new System.Collections.Generic.List<string>();
                for (int nc = 0; nc < nComps.Length; nc++) {
                    nCompNames.Add(nComps[nc] != null ? nComps[nc].GetType().Name : "Missing");
                }
                var nodeDict = new System.Collections.Generic.Dictionary<string, object> {
                    { "name", nodeGo.name },
                    { "active", nodeGo.activeSelf },
                    { "childCount", nodeTr.childCount },
                    { "componentTypes", nCompNames }
                };
                var nodeRt = nodeTr as UnityEngine.RectTransform;
                if (nodeRt != null) {
                    nodeDict["anchoredPosition"] = new float[] { nodeRt.anchoredPosition.x, nodeRt.anchoredPosition.y };
                    nodeDict["sizeDelta"] = new float[] { nodeRt.sizeDelta.x, nodeRt.sizeDelta.y };
                } else {
                    nodeDict["localPosition"] = new float[] { nodeTr.localPosition.x, nodeTr.localPosition.y, nodeTr.localPosition.z };
                }
                if (depth < treeDepth && nodeTr.childCount > 0) {
                    var kids = new System.Collections.Generic.List<System.Collections.Generic.Dictionary<string, object>>();
                    for (int ci = 0; ci < nodeTr.childCount; ci++) {
                        var ch = nodeTr.GetChild(ci);
                        if (ch == null) continue;
                        if (!includeInactive && !ch.gameObject.activeSelf) continue;
                        if (treeNodes >= 200) {
                            treeTrunc = true;
                            break;
                        }
                        kids.Add(dumpNode(ch, depth + 1));
                    }
                    if (kids.Count > 0) nodeDict["children"] = kids;
                }
                return nodeDict;
            };
            var rootKids = new System.Collections.Generic.List<System.Collections.Generic.Dictionary<string, object>>();
            for (int ci = 0; ci < tr.childCount; ci++) {
                var ch = tr.GetChild(ci);
                if (ch == null) continue;
                if (!includeInactive && !ch.gameObject.activeSelf) continue;
                if (treeNodes >= 200) {
                    treeTrunc = true;
                    break;
                }
                rootKids.Add(dumpNode(ch, 1));
            }
            entry["tree"] = rootKids;
            if (treeTrunc) entry["treeTruncated"] = true;
        }

        objects.Add(entry);
    }

    for (int i = tr.childCount - 1; i >= 0; i--) {
        stack.Push(tr.GetChild(i));
    }
}
"""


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
    tree_depth: int = 0,
    include_materials: bool = False,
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
    tree_depth_lit = str(tree_depth)
    inc_mats_lit = "true" if include_materials else "false"
    core_body = _inspect_scene_core_csharp_body()
    return (
        "// MCP inspection\n"
        f"var nameArr = {names_arr};\n"
        f"string namePrefix = {prefix_lit};\n"
        f"string reqComp = {comp_lit};\n"
        f"string parentPath = {parent_lit};\n"
        f"bool includeInactive = {inc_inactive_lit};\n"
        f"var inspectComps = {comps_arr};\n"
        f"var fieldFilters = {fields_arr};\n"
        f"int maxObjects = {max_obj_lit};\n"
        f"int treeDepth = {tree_depth_lit};\n"
        f"bool includeMaterials = {inc_mats_lit};\n"
        + core_body
        + """
return new System.Collections.Generic.Dictionary<string, object> {
    { "scene", scene.name },
    { "parentFound", parentFound },
    { "scanned", scanned },
    { "matched", objects.Count },
    { "truncated", truncated },
    { "objects", objects }
};
"""
    )


def _build_inspect_scene_batch_csharp(query_specs: list[dict[str, Any]]) -> str:
    """Build a single C# 6 execute_code body that runs multiple inspect_scene queries in one compile."""
    core_body = _inspect_scene_core_csharp_body()
    lines = [
        "// MCP inspection",
        "var activeSceneName = UnityEngine.SceneManagement.SceneManager.GetActiveScene().name;",
        "System.Func<string[], string, string, string, bool, string[], string[], int, int, bool, System.Collections.Generic.Dictionary<string, object>> runOne =",
        "    (string[] nameArr, string namePrefix, string reqComp, string parentPath, bool includeInactive, string[] inspectComps, string[] fieldFilters, int maxObjects, int treeDepth, bool includeMaterials) => {",
        core_body,
        "    return new System.Collections.Generic.Dictionary<string, object> {",
        '        { "scene", scene.name },',
        '        { "parentFound", parentFound },',
        '        { "scanned", scanned },',
        '        { "matched", objects.Count },',
        '        { "truncated", truncated },',
        '        { "objects", objects }',
        "    };",
        "};",
        "var batchResults = new System.Collections.Generic.List<System.Collections.Generic.Dictionary<string, object>>();",
    ]
    for idx, spec in enumerate(query_specs):
        q_var = f"_q{idx}"
        names_arr = _cs_string_array_expr(spec["names"])
        comps_arr = _cs_string_array_expr(spec["components"])
        fields_arr = _cs_string_array_expr(spec["fields"])
        prefix_lit = _cs_string_literal(spec["name_prefix"])
        comp_lit = _cs_string_literal(spec["component"])
        parent_lit = _cs_string_literal(spec["parent_path"])
        inc_inactive_lit = "true" if spec["include_inactive"] else "false"
        max_obj_lit = str(spec["max_objects"])
        tree_depth_lit = str(spec["tree_depth"])
        inc_mats_lit = "true" if spec["include_materials"] else "false"
        lines.append(
            f"var {q_var} = runOne({names_arr}, {prefix_lit}, {comp_lit}, {parent_lit}, "
            f"{inc_inactive_lit}, {comps_arr}, {fields_arr}, {max_obj_lit}, {tree_depth_lit}, {inc_mats_lit});"
        )
        if spec.get("key"):
            lines.append(f'{q_var}["key"] = {_cs_string_literal(spec["key"])};')
        lines.append(f"batchResults.Add({q_var});")
    lines.extend([
        "return new System.Collections.Generic.Dictionary<string, object> {",
        '    { "scene", activeSceneName },',
        '    { "count", batchResults.Count },',
        '    { "results", batchResults }',
        "};",
    ])
    return "\n".join(lines) + "\n"


def _build_audit_ui_csharp(
    *,
    root_path: str,
    resolutions: list[tuple[int, int]],
    include_inactive: bool,
    max_issues: int,
) -> str:
    """Build a C# 6-compatible execute_code body for multi-resolution Canvas/RectTransform UI audit."""
    root_lit = _cs_string_literal(root_path)
    inc_inactive_lit = "true" if include_inactive else "false"
    max_iss_lit = str(max_issues)
    res_pairs = ", ".join(
        f"new int[] {{ {w}, {h} }}" for w, h in resolutions
    )
    res_arr = f"new int[][] {{ {res_pairs} }}" if resolutions else "new int[0][]"

    return f"""// MCP inspection
string rootFilter = {root_lit};
bool includeInactive = {inc_inactive_lit};
int maxIssues = {max_iss_lit};
var resList = {res_arr};

var scene = UnityEngine.SceneManagement.SceneManager.GetActiveScene();
var roots = scene.GetRootGameObjects();
var issues = new System.Collections.Generic.List<System.Collections.Generic.Dictionary<string, object>>();
var canvasesSummary = new System.Collections.Generic.List<System.Collections.Generic.Dictionary<string, object>>();
int auditedElements = 0;
bool truncated = false;

System.Func<UnityEngine.Transform, string> getPath = null;
getPath = (UnityEngine.Transform t) => {{
    var parts = new System.Collections.Generic.List<string>();
    var cur = t;
    for (int d = 0; d < 64 && cur != null; d++) {{
        parts.Add(cur.name);
        cur = cur.parent;
    }}
    parts.Reverse();
    return string.Join("/", parts.ToArray());
}};

System.Func<UnityEngine.RectTransform, string> getWorldRectKey = (UnityEngine.RectTransform rt) => {{
    var c = new UnityEngine.Vector3[4];
    rt.GetWorldCorners(c);
    float minX = c[0].x, maxX = c[0].x, minY = c[0].y, maxY = c[0].y;
    for (int k = 1; k < 4; k++) {{
        if (c[k].x < minX) minX = c[k].x;
        if (c[k].x > maxX) maxX = c[k].x;
        if (c[k].y < minY) minY = c[k].y;
        if (c[k].y > maxY) maxY = c[k].y;
    }}
    return string.Format(System.Globalization.CultureInfo.InvariantCulture, "{{0:F1}}:{{1:F1}}:{{2:F1}}:{{3:F1}}", minX, minY, maxX, maxY);
}};

System.Action<string, string, string, string, System.Collections.Generic.Dictionary<string, object>> addIssue =
    (string kind, string severity, string resLabel, string objPath, System.Collections.Generic.Dictionary<string, object> extra) => {{
        if (issues.Count >= maxIssues) {{
            truncated = true;
            return;
        }}
        var item = new System.Collections.Generic.Dictionary<string, object> {{
            {{ "kind", kind }},
            {{ "severity", severity }},
            {{ "resolution", resLabel }},
            {{ "path", objPath }}
        }};
        if (extra != null) {{
            foreach (var kv in extra) {{
                item[kv.Key] = kv.Value;
            }}
        }}
        issues.Add(item);
    }};

var canvases = new System.Collections.Generic.List<UnityEngine.Canvas>();
var stack = new System.Collections.Generic.Stack<UnityEngine.Transform>();
for (int i = roots.Length - 1; i >= 0; i--) {{
    if (roots[i] != null) stack.Push(roots[i].transform);
}}
for (int guard = 0; guard < 200000 && stack.Count > 0; guard++) {{
    var tr = stack.Pop();
    if (tr == null) continue;
    var go = tr.gameObject;
    if (!includeInactive && !go.activeSelf) continue;
    string p = getPath(tr);
    bool inScope = string.IsNullOrEmpty(rootFilter) || p == rootFilter || p.StartsWith(rootFilter + "/", System.StringComparison.OrdinalIgnoreCase);
    if (inScope) {{
        var cv = go.GetComponent<UnityEngine.Canvas>();
        if (cv != null) {{
            bool isRootCanvas = cv.isRootCanvas;
            if (!isRootCanvas && !string.IsNullOrEmpty(rootFilter)) {{
                // Allow inspecting a subtree even if Canvas is nested inside rootFilter
                isRootCanvas = true;
            }}
            if (isRootCanvas) canvases.Add(cv);
        }}
    }}
    for (int i = tr.childCount - 1; i >= 0; i--) {{
        stack.Push(tr.GetChild(i));
    }}
}}

// Backup existing CanvasScaler settings if modified during multi-resolution pass
var savedScalers = new System.Collections.Generic.List<object[]>();

for (int r = 0; r < resList.Length && !truncated; r++) {{
    int rw = resList[r][0];
    int rh = resList[r][1];
    string resLabel = rw + "x" + rh;

    for (int c = 0; c < canvases.Count && !truncated; c++) {{
        var cv = canvases[c];
        if (cv == null) continue;
        var cvGo = cv.gameObject;
        if (!includeInactive && !cvGo.activeInHierarchy) continue;

        string cvPath = getPath(cv.transform);
        var scaler = cv.GetComponentInParent<UnityEngine.UI.CanvasScaler>();
        UnityEngine.UI.CanvasScaler.ScaleMode prevMode = UnityEngine.UI.CanvasScaler.ScaleMode.ConstantPixelSize;
        float prevFactor = 1f, prevMatch = 0f;
        UnityEngine.Vector2 prevRef = new UnityEngine.Vector2(1920f, 1080f);
        bool touchedScaler = false;

        if (scaler != null && scaler.uiScaleMode == UnityEngine.UI.CanvasScaler.ScaleMode.ScaleWithScreenSize && rw > 0 && rh > 0) {{
            touchedScaler = true;
            prevMode = scaler.uiScaleMode;
            prevFactor = scaler.scaleFactor;
            prevRef = scaler.referenceResolution;
            prevMatch = scaler.matchWidthOrHeight;
            float lw = (float)System.Math.Log((double)rw / (double)System.Math.Max(1f, prevRef.x), 2.0);
            float lh = (float)System.Math.Log((double)rh / (double)System.Math.Max(1f, prevRef.y), 2.0);
            double w = prevMatch;
            double logScale = lw * (1.0 - w) + lh * w;
            scaler.scaleFactor = (float)System.Math.Max(0.01, System.Math.Pow(2.0, logScale));
        }}

        UnityEngine.Canvas.ForceUpdateCanvases();

        var cCorners = new UnityEngine.Vector3[4];
        var cvRt = cv.GetComponent<UnityEngine.RectTransform>();
        bool hasBounds = false;
        float bMinX = 0f, bMaxX = 0f, bMinY = 0f, bMaxY = 0f;
        if (cvRt != null) {{
            cvRt.GetWorldCorners(cCorners);
            bMinX = bMaxX = cCorners[0].x;
            bMinY = bMaxY = cCorners[0].y;
            for (int k = 1; k < 4; k++) {{
                if (cCorners[k].x < bMinX) bMinX = cCorners[k].x;
                if (cCorners[k].x > bMaxX) bMaxX = cCorners[k].x;
                if (cCorners[k].y < bMinY) bMinY = cCorners[k].y;
                if (cCorners[k].y > bMaxY) bMaxY = cCorners[k].y;
            }}
            hasBounds = (bMaxX > bMinX + 0.001f) && (bMaxY > bMinY + 0.001f);
        }}

        if (r == 0) {{
            canvasesSummary.Add(new System.Collections.Generic.Dictionary<string, object> {{
                {{ "name", cvGo.name }},
                {{ "path", cvPath }},
                {{ "renderMode", cv.renderMode.ToString() }},
                {{ "active", cvGo.activeSelf }}
            }});
        }}

        // Track interactive buttons / overlapping visible siblings per parent
        var parentButtonRects = new System.Collections.Generic.Dictionary<string, System.Collections.Generic.List<object[]>>();
        var subStack = new System.Collections.Generic.Stack<UnityEngine.Transform>();
        subStack.Push(cv.transform);

        for (int sguard = 0; sguard < 50000 && subStack.Count > 0 && !truncated; sguard++) {{
            var node = subStack.Pop();
            if (node == null) continue;
            var nGo = node.gameObject;
            if (!includeInactive && !nGo.activeSelf) continue;
            auditedElements++;

            string nPath = getPath(node);
            var rt = node.GetComponent<UnityEngine.RectTransform>();
            if (rt != null) {{
                // 1. Degenerate size check
                if (rt.rect.width <= 0.01f || rt.rect.height <= 0.01f) {{
                    addIssue("zero_size", "warn", resLabel, nPath, new System.Collections.Generic.Dictionary<string, object> {{
                        {{ "width", rt.rect.width }},
                        {{ "height", rt.rect.height }}
                    }});
                }}

                // 2. Out-of-bounds check on visible activeInHierarchy elements
                if (hasBounds && nGo.activeInHierarchy) {{
                    var nc = new UnityEngine.Vector3[4];
                    rt.GetWorldCorners(nc);
                    float nMinX = nc[0].x, nMaxX = nc[0].x, nMinY = nc[0].y, nMaxY = nc[0].y;
                    for (int k = 1; k < 4; k++) {{
                        if (nc[k].x < nMinX) nMinX = nc[k].x;
                        if (nc[k].x > nMaxX) nMaxX = nc[k].x;
                        if (nc[k].y < nMinY) nMinY = nc[k].y;
                        if (nc[k].y > nMaxY) nMaxY = nc[k].y;
                    }}
                    float padX = (float)System.Math.Max(2.0, (double)(bMaxX - bMinX) * 0.005);
                    float padY = (float)System.Math.Max(2.0, (double)(bMaxY - bMinY) * 0.005);
                    if (nMinX < bMinX - padX || nMaxX > bMaxX + padX || nMinY < bMinY - padY || nMaxY > bMaxY + padY) {{
                        addIssue("out_of_bounds", "error", resLabel, nPath, new System.Collections.Generic.Dictionary<string, object> {{
                            {{ "leftOverflow", (float)System.Math.Max(0.0, (double)(bMinX - nMinX)) }},
                            {{ "rightOverflow", (float)System.Math.Max(0.0, (double)(nMaxX - bMaxX)) }},
                            {{ "bottomOverflow", (float)System.Math.Max(0.0, (double)(bMinY - nMinY)) }},
                            {{ "topOverflow", (float)System.Math.Max(0.0, (double)(nMaxY - bMaxY)) }}
                        }});
                    }}
                }}

                // 3. Button / selectable overlap check among siblings under same parent
                var btn = node.GetComponent<UnityEngine.UI.Selectable>();
                if (btn != null && btn.interactable && nGo.activeInHierarchy && rt.rect.width > 1f && rt.rect.height > 1f) {{
                    var nc2 = new UnityEngine.Vector3[4];
                    rt.GetWorldCorners(nc2);
                    float aMinX = nc2[0].x, aMaxX = nc2[0].x, aMinY = nc2[0].y, aMaxY = nc2[0].y;
                    for (int k = 1; k < 4; k++) {{
                        if (nc2[k].x < aMinX) aMinX = nc2[k].x;
                        if (nc2[k].x > aMaxX) aMaxX = nc2[k].x;
                        if (nc2[k].y < aMinY) aMinY = nc2[k].y;
                        if (nc2[k].y > aMaxY) aMaxY = nc2[k].y;
                    }}
                    string pKey = node.parent != null ? node.parent.GetInstanceID().ToString() : "root";
                    System.Collections.Generic.List<object[]> prevList;
                    if (!parentButtonRects.TryGetValue(pKey, out prevList)) {{
                        prevList = new System.Collections.Generic.List<object[]>();
                        parentButtonRects[pKey] = prevList;
                    }}
                    for (int p = 0; p < prevList.Count; p++) {{
                        var prev = prevList[p];
                        float bMinX2 = (float)prev[1], bMaxX2 = (float)prev[2], bMinY2 = (float)prev[3], bMaxY2 = (float)prev[4];
                        float ovW = (float)(System.Math.Min((double)aMaxX, (double)bMaxX2) - System.Math.Max((double)aMinX, (double)bMinX2));
                        float ovH = (float)(System.Math.Min((double)aMaxY, (double)bMaxY2) - System.Math.Max((double)aMinY, (double)bMinY2));
                        if (ovW > 2f && ovH > 2f) {{
                            addIssue("button_overlap", "warn", resLabel, nPath, new System.Collections.Generic.Dictionary<string, object> {{
                                {{ "overlapsWith", (string)prev[0] }},
                                {{ "overlapArea", ovW * ovH }}
                            }});
                            break;
                        }}
                    }}
                    prevList.Add(new object[] {{ nPath, aMinX, aMaxX, aMinY, aMaxY }});
                }}
            }}

            // 4. Graphic / TMP text checks
            var img = node.GetComponent<UnityEngine.UI.Image>();
            if (img != null && img.sprite == null && img.type == UnityEngine.UI.Image.Type.Simple && nGo.activeInHierarchy) {{
                // Only flag if there is no explicit non-white color/purpose or name hints icon/sprite/banner
                string lname = nGo.name.ToLowerInvariant();
                if (lname.Contains("icon") || lname.Contains("sprite") || lname.Contains("img") || lname.Contains("avatar") || lname.Contains("banner")) {{
                    addIssue("missing_sprite", "warn", resLabel, nPath, null);
                }}
            }}

            // Check TMP_Text via reflection so we don't depend on TextMeshPro assembly compile-time symbols
            var allC = nGo.GetComponents<UnityEngine.Component>();
            for (int ac = 0; ac < allC.Length; ac++) {{
                var comp = allC[ac];
                if (comp == null) continue;
                var ct = comp.GetType();
                if (ct.Name == "TextMeshProUGUI" || ct.Name == "TMP_Text") {{
                    var pText = ct.GetProperty("text");
                    var pOv = ct.GetProperty("isTextOverflowing");
                    var pTrunc = ct.GetProperty("isTextTruncated");
                    string txtVal = pText != null ? (pText.GetValue(comp, null) as string ?? "") : "";
                    bool isOv = pOv != null && pOv.GetValue(comp, null) is bool && (bool)pOv.GetValue(comp, null);
                    bool isTr = pTrunc != null && pTrunc.GetValue(comp, null) is bool && (bool)pTrunc.GetValue(comp, null);
                    if (nGo.activeInHierarchy && (isOv || isTr)) {{
                        addIssue("text_overflow", "warn", resLabel, nPath, new System.Collections.Generic.Dictionary<string, object> {{
                            {{ "textPreview", txtVal.Length > 40 ? txtVal.Substring(0, 40) + "..." : txtVal }}
                        }});
                    }}
                }}
            }}

            for (int i = node.childCount - 1; i >= 0; i--) {{
                subStack.Push(node.GetChild(i));
            }}
        }}

        if (touchedScaler && scaler != null) {{
            scaler.uiScaleMode = prevMode;
            scaler.scaleFactor = prevFactor;
            scaler.referenceResolution = prevRef;
            scaler.matchWidthOrHeight = prevMatch;
            UnityEngine.Canvas.ForceUpdateCanvases();
        }}
    }}
}}

return new System.Collections.Generic.Dictionary<string, object> {{
    {{ "scene", scene.name }},
    {{ "canvasesFound", canvasesSummary.Count }},
    {{ "canvases", canvasesSummary }},
    {{ "auditedElements", auditedElements }},
    {{ "issueCount", issues.Count }},
    {{ "truncated", truncated }},
    {{ "issues", issues }}
}};
"""


def _legacy_audit_ui_receipt(wire, tick):
    """Project only the known execute_code wrappers for the owned UI script."""
    from unity_bridge import MAX_TEXT_CHARS

    unknown = (None, "UNITY_OUTCOME_UNKNOWN")
    if type(wire) is not dict or wire.get("tool", "execute_code") != "execute_code":
        return unknown
    content = wire.get("content", ())
    if not isinstance(content, (tuple, list)) or len(content) > 32:
        return unknown

    remaining = 2 * MAX_TEXT_CHARS

    def unique_keys(pairs):
        node = dict(pairs)
        if len(node) != len(pairs):
            raise ValueError("Duplicate audit receipt field.")
        return node

    def reject_constant(_):
        raise ValueError("Invalid audit receipt number.")

    def decode(text, limit=MAX_TEXT_CHARS):
        nonlocal remaining
        if type(text) is not str or len(text) > min(remaining, limit):
            raise ValueError("Oversized audit receipt.")
        node = _json.loads(text, object_pairs_hook=unique_keys, parse_constant=reject_constant)
        if type(node) is not dict:
            raise ValueError("Invalid audit receipt.")
        remaining -= len(text)
        return node

    primary = wire.get("structured_content")
    if primary is not None and type(primary) is not dict:
        return unknown
    envelopes = [wire] + ([primary] if primary is not None else [])
    try:
        texts = []
        text_chars = 0
        for block in content:
            tick()
            if type(block) is not dict:
                return unknown
            if block.get("type") != "text":
                continue
            text = block.get("text")
            if (any(block.get(k, False) is not False for k in ("truncated", "structured_truncated", "partial"))
                    or type(text) is not str or len(text) > MAX_TEXT_CHARS):
                return unknown
            text_chars += len(text) + bool(texts)  # Include the join separators.
            if text_chars > 2 * MAX_TEXT_CHARS:
                return unknown
            texts.append(text)
        if primary is None and len(texts) > 1:
            combined = "\n".join(texts)
            if combined.lstrip().startswith(("{", "[", "\ufeff")):
                try:
                    primary = decode(combined, 2 * MAX_TEXT_CHARS)
                except (ValueError, RecursionError):
                    pass  # Separate document carriers still have to agree below.
                else:
                    envelopes.append(primary)
                    texts = ()  # One complete document, not independent fragments.
        for text in texts:
            tick()
            if text.lstrip().startswith(("{", "[", "\ufeff")):
                node = decode(text)
                envelopes.append(node)
                if primary is None:
                    primary = node

        rejected = False
        incomplete = False
        restored = set()
        reports = []
        has_primary_report = False
        for envelope in envelopes:
            tick()
            data = envelope.get("data")
            for node in (envelope, data):
                if node is None:
                    continue
                if type(node) is not dict:
                    return unknown
                result = node.get("result")
                if isinstance(result, str):
                    result = decode(result)
                elif result is not None and type(result) is not dict:
                    return unknown
                for inner in (node, result):
                    if inner is None:
                        continue
                    report = (inner is not wire and type(inner.get("issues")) is list
                              and "result" not in inner and "data" not in inner)
                    # A limit on returned findings is not transport loss, but
                    # only the owned audit report has this interpretation.
                    truncated = inner.get("truncated", False)
                    owned = (report and type(inner.get("scene")) is str and type(inner.get("canvases")) is list
                             and all(type(inner.get(k)) is int and inner[k] >= 0
                                     for k in ("canvasesFound", "auditedElements", "issueCount")))
                    incomplete |= any(inner.get(k, False) is not False for k in ("structured_truncated", "partial"))
                    incomplete |= (type(truncated) is not bool or truncated and not owned
                                   or "preview" in inner and "original_length" in inner)
                    incomplete |= any(inner.get(k, True) is not True for k in ("complete", "isComplete", "is_complete"))
                    error = inner.get("error")
                    error_set = bool(error)
                    if type(error) is str:
                        cleaned = error.strip().casefold()
                        error_set = bool(cleaned) and cleaned not in _UNITY_NULL_ERROR_STRINGS
                    rejected |= (any(inner.get(k, True) is not True for k in ("success", "ok", "callSucceeded"))
                                 or any(inner.get(k, False) is not False for k in ("isError", "is_error"))
                                 or error_set)
                    restore = inner.get("restored")
                    status = inner.get("restore_status")
                    if restore is True or status == "verified":
                        restored.add(True)
                    if (restore is False or status == "failed" or inner.get("code") == "RESTORE_FAILED"
                            or (type(error) is dict and error.get("code") == "RESTORE_FAILED")):
                        restored.add(False)
                    if ("restored" in inner and type(restore) is not bool) or status in ("unknown", "unconfirmed"):
                        incomplete = True
                    if report:
                        reports.append(inner)
                        has_primary_report |= envelope is primary
        if not incomplete and restored == {False}:
            return None, "RESTORE_FAILED"
        if incomplete or rejected or False in restored or not has_primary_report:
            return unknown
        # Conflicting reports are not a choice between a result and its rendering.
        signatures = {_json.dumps(r, sort_keys=True, allow_nan=False) for r in reports}
        if len(signatures) != 1:
            return unknown
        return primary, None
    except SandboxError:
        raise
    except (ValueError, TypeError, RecursionError):
        return unknown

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

    def __repr__(self) -> str:
        return f"<{self._kind} {self._name!r}>"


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
        raise outcomes.tag_failure(SandboxError("Result contains too many elements."), "LIMIT_EXCEEDED")
    if depth > 64:
        raise outcomes.tag_failure(SandboxError("Result nesting depth exceeds limit."), "LIMIT_EXCEEDED")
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


def _activity_log_entry(item: dict[str, Any], limit: int, include_code: bool, *,
                        explicit: bool = False) -> dict[str, Any]:
    """Legacy display projection; only used in the default tail or with explicit preview."""
    if include_code:
        return item
    t, st = str(item.get("tool", "")), str(item.get("status", ""))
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
    if limit > 50 and isinstance(compact.get("summary"), str) and len(compact["summary"]) > 140:
        compact["summary"] = compact["summary"][:139].rstrip() + "…"
    if limit > 150:
        extra_keys = (
            "session_id",
            "retry_of",
            "projects",
            "error",
            "error_type",
            "error_code",
            "error_detail",
        )
    elif limit > 50:
        extra_keys = (
            "session_id",
            "retry_of",
            "stats",
            "timings_ms",
            "ops",
            "projects",
            "truncations",
            "match_modes",
            "unity_errors",
            "error",
            "error_type",
            "error_code",
            "error_detail",
        )
    else:
        extra_keys = (
            "session_id",
            "retry_of",
            "stats",
            "timings_ms",
            "ops",
            "projects",
            "payload",
            "truncations",
            "match_modes",
            "unity_errors",
            "targets",
            "error",
            "error_type",
            "error_code",
            "error_detail",
        )
    err_cap = 100 if limit > 150 else (160 if limit > 50 else 0)
    for extra_key in extra_keys:
        if extra_key in item:
            val = item[extra_key]
            if err_cap and extra_key in ("error", "error_detail") and isinstance(val, str) and len(val) > err_cap:
                val = val[:err_cap - 1].rstrip() + "…"
            compact[extra_key] = val
    args = item.get("args")
    if (explicit or limit <= 100) and isinstance(args, dict) and isinstance(args.get("code"), str):
        preview_cap = 100 if limit > 50 else 300
        compact["code_preview"] = args["code"][:preview_cap]
    return compact


def _first_nonempty_line(text: str) -> str:
    for raw in text.splitlines():
        cleaned = raw.strip()
        if cleaned:
            return cleaned
    return ""


def _extract_unity_dict_message(obj: dict[str, Any], default: str) -> str:
    base_msg = ""
    for key in ("error", "message", "result"):
        val = obj.get(key)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and cleaned.casefold() not in _UNITY_NULL_ERROR_STRINGS:
                base_msg = cleaned
                break
    data_val = obj.get("data")
    if isinstance(data_val, dict):
        if base_msg.casefold() == "compilation failed":
            for err_key in ("errors", "compilationErrors", "compilerErrors", "diagnostics"):
                err_list = data_val.get(err_key)
                if isinstance(err_list, list) and err_list:
                    first = err_list[0]
                    if isinstance(first, dict):
                        detail = str(first.get("message") or first.get("error") or first.get("text") or "").strip()
                    else:
                        detail = str(first or "").strip()
                    if detail:
                        return f"{base_msg}: {detail}"
        if not base_msg:
            res = data_val.get("result")
            if isinstance(res, str) and res.strip():
                return res.strip()
    return base_msg or default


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
    get_edit_mode_cache: Any | None = None
    set_edit_mode_cache: Any | None = None
    invalidate_edit_mode_cache: Any | None = None
    capture_frames: bool = False
    visual_batch: Any | None = None


@dataclass(slots=True)
class _StagedExport:
    """One transfer's revocation check and current receipt; never exposed to the script."""

    check: Callable[[], None]
    verdict: str = "unknown"


@dataclass(frozen=True)
class BlenderCodeBindings:
    """Synchronous callbacks exposed to the AST sandbox for Blender MCP Code Mode."""

    address: str
    read_only: bool
    send_command: Any
    error_type: type[Exception] = RuntimeError
    max_calls: int = MAX_BLENDER_CALLS
    capabilities_snapshot: Any | None = None
    supports_receipts: bool = False
    supports_read_veto: bool = False
    supports_snapshot_audit: bool = False


def _expires(timeout: float, deadline: float | None) -> float:
    # Convert relative limits before queuing, not once per wait or retry.
    expires = time.monotonic() + timeout
    if deadline is not None:
        if type(deadline) not in (float, int) or not _math.isfinite(deadline):
            raise SandboxError("Invalid request deadline.")
        expires = min(expires, deadline)
    return expires


async def _run_worker(fn, expires: float):
    stopped, started = Event(), Event()

    def work():
        started.set()
        return fn(stopped)

    left = expires - time.monotonic()
    if left <= 0:
        raise SandboxError("Execution timed out before starting.")
    try:
        async with asyncio.timeout(left):
            result = await asyncio.to_thread(work)
            if isinstance(result, concurrent.futures.Future):
                # The default worker returned after preparation, before any script action.
                return await asyncio.wrap_future(result)
            return result
    except TimeoutError as exc:
        # A stopped waiter does not undo effects already in flight.
        stopped.set()
        if started.is_set():
            message = "Execution timed out. Inspect effects before retrying."
            outcomes.record("execution", state="unknown", effect="unknown", issue=outcomes.Issue(
                "REQUEST_DEADLINE_EXCEEDED", "execute", "error", "inspect_first", message))
        else:
            message = "Execution timed out before starting."
            outcomes.record("execution", state="failed", issue=outcomes.Issue(
                "REQUEST_DEADLINE_EXCEEDED", "dispatch", "error", "after_fix", message, dispatched=False))
        raise SandboxError(message) from exc
    finally:
        stopped.set()


class _FileEffects:
    """Keep simulated diffs separate even when a script previews and applies the same edit."""

    def __init__(self):
        self.count = 0
        self._diff_added = 0
        self._diff_removed = 0
        self._diff_files: dict[str, list[int]] = {}
        self._diff_chunks: list[dict[str, str]] = []
        self._diff_chunk_chars = 0

    def record_diff(self, path: str, added: int, removed: int, diff_text: str = "") -> None:
        if added <= 0 and removed <= 0:
            return
        self._diff_added += int(added)
        self._diff_removed += int(removed)
        key = str(path or "").replace("\\", "/").strip("/")
        if key:
            pair = self._diff_files.get(key)
            if pair is None:
                if len(self._diff_files) < 20:
                    self._diff_files[key] = [int(added), int(removed)]
            else:
                pair[0] += int(added)
                pair[1] += int(removed)
        if isinstance(diff_text, str) and diff_text.strip() and len(self._diff_chunks) < 12 and self._diff_chunk_chars < 10000:
            trimmed = diff_text.strip()
            remain = 10000 - self._diff_chunk_chars
            if len(trimmed) > remain:
                trimmed = trimmed[:remain] + "\n... (diff сокращён)"
            self._diff_chunks.append({"path": key or "file", "diff": trimmed})
            self._diff_chunk_chars += len(trimmed)

    def add_diff_to(self, out: dict[str, Any]) -> None:
        if self._diff_added > 0 or self._diff_removed > 0:
            diff_out: dict[str, Any] = {
                "added": self._diff_added,
                "removed": self._diff_removed,
            }
            if self._diff_files:
                diff_out["files"] = {k: [v[0], v[1]] for k, v in list(self._diff_files.items())[:20]}
            out["diff_stats"] = diff_out
        if self._diff_chunks:
            out["diff_chunks"] = list(self._diff_chunks)


class _Sandbox:
    def __init__(
        self,
        workspace: Workspace | None,
        *,
        projects: tuple[Workspace, ...] | None = None,
        registry: Any | None = None,
        timeout: float,
        deadline: float | None = None,
        stopped: Event | None = None,
        unity: UnityCodeBindings | None = None,
        blender: BlenderCodeBindings | None = None,
        diagnostics: Any | None = None,
        diag_error_type: type[Exception] = RuntimeError,
        max_diag_calls: int = MAX_DIAG_CALLS,
        allow_writes: bool = False,
        dry_run: bool = False,
        write_lock: Any | None = None,
        max_write_ops: int = MAX_WRITE_OPS,
        activity_log_path: Path | str | None = None,
        notify_callback: Any | None = None,
        job_callback=None,
        outcome_versions: tuple[int, ...] = (),
        frame_action=None,
        session_read_only: bool = False,
        running_build: str | None = None,
        track_work_phases: bool = False,
    ):
        self.session_read_only = session_read_only
        if session_read_only:
            # Never install editor, write, diagnostics, job, notification or log readers
            # into this separate policy boundary, even if bound by an internal caller.
            unity = blender = diagnostics = job_callback = notify_callback = frame_action = None
            activity_log_path = None
            allow_writes = False
        self.outcome_versions = outcome_versions
        self.running_build = running_build
        self._frame_action = frame_action
        self.job_callback = job_callback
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
        self.blender = blender
        self.diagnostics = diagnostics
        self.diag_error_type = diag_error_type
        self.max_diag_calls = max_diag_calls
        self.allow_writes = bool(allow_writes)
        self.dry_run = bool(dry_run)
        self.write_lock = write_lock
        self.max_write_ops = max_write_ops
        self.activity_log_path = Path(activity_log_path) if activity_log_path else None
        self.notify_callback = notify_callback
        self.deadline = _expires(timeout, deadline)
        self.stopped = stopped
        self._check_deadline()
        self.steps = 0
        self.call_depth = 0
        self.io_calls = 0
        self.write_ops = 0
        self.unity_calls = 0
        self.blender_calls = 0
        self.diag_calls = 0
        self.read_bytes = 0
        self.search_bytes = 0
        self.alloc_bytes = 0
        self.stdout_parts: list[str] = []
        self.stdout_chars = 0
        self._fs_ms = 0.0
        self._unity_ms = 0.0
        self._blender_ms = 0.0
        self._diag_ms = 0.0
        self._ops: dict[str, list[float]] = {}
        self._test_summary: dict[str, Any] = {}
        self._index_metrics: dict[str, int] = {}
        self._projects_touched: list[str] = []
        self._trace_issue: tuple[str, str] | None = None
        self._truncations: dict[str, int] = {}
        self._match_modes: dict[str, int] = {}
        self._unity_errors: list[dict[str, str]] = []
        self._unity_images: list[dict[str, Any]] = []
        self._projection_slots = 0
        self._scene_stats: list[dict[str, Any]] = []
        self._targets: dict[str, list[str]] = {}
        self._file_attempts = 0
        self._applied = _FileEffects()
        self._previews = _FileEffects()
        self._preview_targets: dict[str, list[str]] = {}
        self._rollback_items: list[dict[str, Any]] = []
        self._rollback_keys: set[tuple[str, str]] = set()
        self._code_chars = 0
        self._ast_nodes = 0
        self._output_chars = 0
        self._output_bytes: int | None = None
        self._source_read_bytes: int | None = None
        self._work_phase_ms: dict[str, float] | None = {} if track_work_phases else None
        self._read_windows_for_output: dict[int, tuple[dict, tuple, dict]] | None = None
        self._activity_pages_for_output: dict[int, tuple[dict, int, bytes, dict]] | None = None
        self._read_window_projects: dict[Path, str] | None = None
        self._extensions: dict[str, set[str]] = {}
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
        if blender is not None:
            self.builtins["BlenderBridgeError"] = _ExceptionToken("BlenderBridgeError", (blender.error_type,))
            blender_ns, blender_globals = self._build_blender_api(blender)
            self.namespaces["blender"] = blender_ns
            self.global_frame.variables["blender"] = blender_ns
            self.global_frame.variables.update(blender_globals)
        if diagnostics is not None:
            self.builtins["DiagnosticError"] = _ExceptionToken("DiagnosticError", (diag_error_type,))
            diag_ns, diag_globals = self._build_diagnostic_api(diagnostics)
            self.namespaces["diag"] = diag_ns
            self.global_frame.variables["diag"] = diag_ns
            self.global_frame.variables.update(diag_globals)
        # Resolve help aliases from installed bindings, never script reassignments.
        self._help_aliases = self.global_frame.variables.copy()

    def _tick(self, cost: int = 1) -> None:
        self.steps += cost
        if self.steps > MAX_STEPS:
            raise outcomes.tag_failure(SandboxError(f"Execution exceeded maximum step limit ({MAX_STEPS})."), "LIMIT_EXCEEDED")
        if (self.steps & 63) == 0:
            self._check_deadline()

    def _check_deadline(self) -> None:
        if self.stopped is not None and self.stopped.is_set():
            raise SandboxError("Execution cancelled.")
        if time.monotonic() >= self.deadline:
            raise SandboxError("Execution timed out.")

    @contextmanager
    def _bounded(self, deadline):
        """A nested operation can shorten, but never extend, the request's absolute deadline."""
        outer = self.deadline
        self.deadline = min(outer, deadline)
        try:
            self._check_deadline()
            yield
        finally:
            self.deadline = outer

    def _charge_memory(self, byte_cost: int) -> None:
        if byte_cost <= 0:
            return
        self.alloc_bytes += byte_cost
        if self.alloc_bytes > MAX_ALLOC_BYTES:
            raise outcomes.tag_failure(SandboxError(
                f"Query exceeded maximum memory budget ({MAX_ALLOC_BYTES // (1024 * 1024)} MiB)."
            ), "LIMIT_EXCEEDED")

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

    def _record_match_modes(self, edit: Any) -> None:
        modes = getattr(edit, "match_modes", ())
        if modes:
            for mode in modes:
                if mode in ("exact", "rstrip", "indent_adjusted"):
                    self._match_modes[mode] = self._match_modes.get(mode, 0) + 1
            return
        mode = getattr(edit, "match_mode", None)
        if mode in ("exact", "rstrip", "indent_adjusted"):
            self._match_modes[mode] = self._match_modes.get(mode, 0) + 1

    def _record_target(self, bucket: str, value: str, *, preview: bool = False) -> None:
        text = str(value or "").strip()
        if not text:
            return
        if bucket in _PATH_TARGET_BUCKETS:
            text = text.replace("\\", "/")
            if text.startswith("./") and len(text) > 2:
                text = text[2:]
        text = text[:96]
        targets = self._preview_targets if preview else self._targets
        items = targets.get(bucket)
        if items is None:
            targets[bucket] = [text]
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
            elif subsystem == "blender":
                self._blender_ms += elapsed_ms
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

    def _add_work_phase(self, name: str, ms: float) -> None:
        if self._work_phase_ms is not None and name in _WORK_PHASE_NAMES:
            self._work_phase_ms[name] = self._work_phase_ms.get(name, 0.0) + ms

    def _work_phase_options(self) -> dict:
        return {"phase_sink": self._add_work_phase} if self._work_phase_ms is not None else {}

    @contextmanager
    def _measure_work_phase(self, name: str):
        if self._work_phase_ms is None:
            yield
            return
        started = time.perf_counter()
        try:
            yield
        finally:
            self._add_work_phase(name, (time.perf_counter() - started) * 1000.0)

    def _observe_source_bytes(self, amount: int) -> None:
        if self._work_phase_ms is not None:
            self._source_read_bytes = (self._source_read_bytes or 0) + amount

    def _charge_observed_source_read(self, amount: int) -> None:
        # Count the bytes that arrived even if the budget/deadline rejects them.
        self._observe_source_bytes(amount)
        self._consume_io_bytes(amount)

    def _observe_output_json(self, serialized: str) -> None:
        if self._work_phase_ms is not None:
            try:
                self._output_bytes = len(serialized.encode("utf-8"))
            except UnicodeEncodeError:
                pass  # Preserve legacy handling of non-UTF-8 representable results.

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
        if self.blender is not None:
            stats["blender_calls"] = self.blender_calls
        if self.diagnostics is not None:
            stats["diag_calls"] = self.diag_calls
        if self._index_metrics:
            stats["unity_index"] = dict(self._index_metrics)
        sandbox_ms = max(0.0, total_ms - self._fs_ms - self._unity_ms - self._blender_ms - self._diag_ms)
        timings_ms = {
            "fs": round(self._fs_ms, 2),
            "unity": round(self._unity_ms, 2),
            "blender": round(self._blender_ms, 2),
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
        if self._work_phase_ms:
            out["work_phase_ms"] = {name: round(ms, 3) for name, ms in self._work_phase_ms.items()}
        if self._source_read_bytes is not None:
            out["payload"]["source_read_bytes"] = self._source_read_bytes
        if self._output_bytes is not None:
            out["payload"]["output_bytes"] = self._output_bytes
        if self._trace_issue is not None:
            out["_trace_issue"] = self._trace_issue  # private server fact, never from a script
        if ops_out:
            out["ops"] = ops_out
        if self._test_summary:
            out["_test_summary"] = dict(self._test_summary)
        if self._projects_touched:
            out["projects"] = list(self._projects_touched)
        if self._truncations:
            out["truncations"] = dict(self._truncations)
        if self._match_modes:
            out["match_modes"] = dict(self._match_modes)
        if self._scene_stats:
            out["scene_queries"] = self._scene_stats[:24]
        if self._unity_images and not self.unity.capture_frames:
            # Private input for ActivityLogger, never part of the compact telemetry JSON.
            out["_unity_images"] = self._unity_images
        if self._unity_errors:
            out["unity_errors"] = list(self._unity_errors)
        # write_ops is the sandbox budget (including attempts and editor calls).
        # Only the host knows which file operations actually reached disk.
        targets = self._targets
        effects = self._applied
        if self._file_attempts:
            stats["applied_file_ops"] = self._applied.count
            stats["preview_ops"] = self._previews.count
            stats["file_attempts"] = self._file_attempts
            if self._previews.count and not self._applied.count and self.write_ops == self._file_attempts:
                stats["dry_run"] = True
                targets = {**targets, **self._preview_targets}
                effects = self._previews
        if targets:
            out["targets"] = {k: list(v) for k, v in targets.items()}
        effects.add_diff_to(out)
        if self._rollback_items:
            out["rollback_items"] = list(self._rollback_items)
        return out

    def _record_rollback(
        self,
        ws: Workspace,
        path: str,
        action: str,
        *,
        before_bytes: bytes | None = None,
        sha256_before: str | None = None,
        trash_path: str | None = None,
        destination: str | None = None,
    ) -> None:
        if len(self._rollback_items) >= 16:
            return
        norm_path = str(path or "").strip().replace("\\", "/").strip("/")
        if not norm_path:
            return
        proj_name = ws.root.name
        key = (proj_name.casefold(), norm_path.casefold())
        if key in self._rollback_keys:
            return
        item: dict[str, Any] = {
            "project": proj_name,
            "path": norm_path,
            "action": action,
        }
        if sha256_before:
            item["sha256_before"] = sha256_before
        if trash_path:
            item["trash_path"] = trash_path
        if destination:
            norm_dest = str(destination).strip().replace("\\", "/").strip("/")
            if norm_dest:
                item["destination"] = norm_dest
        if before_bytes is not None:
            if len(before_bytes) > 2 * 1024 * 1024:
                return
            item["before_bytes"] = before_bytes
        self._rollback_keys.add(key)
        self._rollback_items.append(item)

    def _consume_io(self, byte_count: int = 0) -> None:
        self._check_deadline()
        self.io_calls += 1
        if self.io_calls > MAX_IO_CALLS:
            raise outcomes.tag_failure(SandboxError(f"Query exceeded maximum workspace calls ({MAX_IO_CALLS})."), "LIMIT_EXCEEDED")
        self.read_bytes += byte_count
        if self.read_bytes > MAX_READ_BYTES:
            raise outcomes.tag_failure(SandboxError(f"Query exceeded maximum read budget ({MAX_READ_BYTES // (1024 * 1024)} MiB)."), "LIMIT_EXCEEDED")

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
                         regex: bool = False, exclude: Any = None,
                         max_per_file: int | None = None, max_bytes: int | None = None,
                         files_only: bool = False) -> dict:
        self._record_project(ws)
        self._consume_io()
        if not isinstance(max_matches, int) or isinstance(max_matches, bool) or max_matches < 1:
            raise WorkspaceError(f"max_matches must be between 1 and {SEARCH_MATCH_LIMIT}.")
        max_matches_clamped = max_matches > SEARCH_MATCH_LIMIT
        eff_max_matches = min(max_matches, SEARCH_MATCH_LIMIT)
        eff_max_per_file = max_per_file
        if (
            isinstance(eff_max_per_file, int)
            and not isinstance(eff_max_per_file, bool)
            and eff_max_per_file > SEARCH_MATCH_LIMIT
        ):
            eff_max_per_file = SEARCH_MATCH_LIMIT
        if isinstance(query, (list, tuple)):
            for q_item in query[:3]:
                if isinstance(q_item, str) and q_item.strip():
                    self._record_target("search", q_item.strip())
        elif isinstance(query, str) and query.strip():
            self._record_target("search", query.strip())
        scope = path.strip() if isinstance(path, str) and path.strip() != "." else ""
        if isinstance(glob, str) and glob.strip() not in ("", "*", "**/*"):
            scope = f"{scope.rstrip('/')}/{glob.strip()}" if scope else glob.strip()
        if scope:
            self._record_target("search_path", scope)
        remaining = max(0, MAX_SEARCH_BYTES - self.search_bytes)
        with self._measure("fs", "search_text"):
            result, used_bytes = ws.search_text_with_bytes(
                path, query, glob, eff_max_matches,
                byte_limit=remaining, deadline=self.deadline, regex=regex, exclude=exclude,
                max_per_file=eff_max_per_file, max_bytes=max_bytes, files_only=files_only,
                **(self._work_phase_options()
                   if getattr(ws.search_text_with_bytes, "__func__", None) is Workspace.search_text_with_bytes
                   else {}),
            )
        if max_matches_clamped:
            result = {**result, "clamped": True, "max_matches_clamped": SEARCH_MATCH_LIMIT}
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

    def _unity_verification_options(self, verify_content: bool, *, verify_paths=None) -> dict[str, Any]:
        if not isinstance(verify_content, bool):
            raise outcomes.tag_failure(WorkspaceError("verify_content must be a bool."), "INVALID_ARGUMENT")
        if not verify_content:
            if verify_paths is not None:
                raise outcomes.tag_failure(WorkspaceError("verify_paths requires verify_content=True."), "INVALID_ARGUMENT")
            return {}
        options = {
            "verify_content": True,
            "verification_budget": (
                max(0, MAX_READ_BYTES - self.read_bytes), self.deadline, self._consume_io_bytes,
            ),
        }
        if verify_paths is not None:
            options["verify_paths"] = verify_paths
        return options

    def _charge_unity_verify_paths(self, result: dict[str, Any]) -> None:
        paths = result.get("freshness", {}).get("paths", ())
        if paths:
            self._charge_slots(4 + len(paths), per_slot=48)
            for path in paths:
                self._charge_string(path)

    def _run_unity_resolve_guid(
        self, ws: Workspace, guid: str, *, verify_content: bool = False, verify_paths=None,
    ) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("unity_index", str(guid)[:64])
        with self._measure("fs", "unity_resolve_guid"), capture_index_metrics(self._index_metrics):
            data = ws.unity_resolve_guid(
                guid, **self._unity_verification_options(verify_content, verify_paths=verify_paths),
            )
        if verify_paths is not None:
            self._charge_unity_verify_paths(data)
        self._charge_slots(8, per_slot=32)
        return data

    def _run_unity_resolve_guids(
        self, ws: Workspace, guids: Any, *, verify_content: bool = False, verify_paths=None,
    ) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        if not isinstance(guids, (list, tuple)) or not 1 <= len(guids) <= 500:
            raise WorkspaceError("guids must be a list of 1..500 GUID strings.")
        self._record_target("unity_index", f"{len(guids)} GUIDs")
        with self._measure("fs", "unity_resolve_guids"), capture_index_metrics(self._index_metrics):
            data = ws.unity_resolve_guids(
                guids, **self._unity_verification_options(verify_content, verify_paths=verify_paths),
            )
        if verify_paths is not None:
            self._charge_unity_verify_paths(data)
        self._charge_slots(len(data.get("results", ())) + 8, per_slot=64)
        return data

    def _record_test_report(self, state: str, report: dict | None = None) -> None:
        # Count every invocation, even when a script discards or rewrites its result.
        summary = self._test_summary
        summary["runs"] = summary.get("runs", 0) + 1
        fields = ("total", "passed", "failed", "errors", "skipped")
        counts = {k: (report or {}).get(k) for k in fields}
        complete = all(type(v) is int and 0 <= v <= 10**9 for v in counts.values())
        if complete and counts["total"] == sum(counts[k] for k in fields[1:]):
            for key, n in counts.items():
                summary[key] = summary.get(key, 0) + n
            if counts["failed"] or counts["errors"]:
                state = "failed"
            elif not counts["total"] and report.get("exit_code") == 2:
                state = "empty"
            elif not counts["total"] and state == "passed":
                state = "empty"
        else:
            summary["missing_counts"] = True
            if state == "passed" and any(v is not None for v in counts.values()):
                state = "incomplete"
        priority = ("passed", "empty", "incomplete", "timeout", "failed")
        if "state" not in summary or priority.index(state) > priority.index(summary["state"]):
            summary["state"] = state

    def _run_tests(
        self,
        ws: Workspace,
        filters: Any = None,
        timeout: float = 90.0,
        parallel: bool = True,
    ) -> dict[str, Any]:
        self._record_project(ws)
        if self.dry_run:
            raise SandboxError("run_tests is disabled when dry_run=True.")
        if not self._is_workspace_writable(ws):
            raise WorkspaceError(
                f"Запуск run_tests запрещён в режиме только для чтения (проект '{ws.root.name}')."
            )
        self._consume_io()
        try:
            runner = ws._file("run_tests.py")
        except FileNotFoundError:
            raise WorkspaceError(f"В проекте '{ws.root.name}' не найден файл run_tests.py.") from None
        clean_filters: list[str] = []
        if filters is not None:
            raw_list = [filters] if isinstance(filters, str) else list(filters) if isinstance(filters, (list, tuple)) else None
            if raw_list is None or len(raw_list) > 20:
                raise WorkspaceError("filters должен быть строкой или списком до 20 фильтров.")
            for item in raw_list:
                tok = str(item or "").strip()
                if not tok:
                    continue
                if tok.startswith("-") or len(tok) > 120:
                    raise WorkspaceError(f"Недопустимый фильтр тестов: {tok!r}")
                clean_filters.append(tok)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 1.0 <= float(timeout) <= 115.0:
            raise WorkspaceError("timeout должен быть числом от 1 до 115 секунд.")
        if not isinstance(parallel, bool):
            raise WorkspaceError("parallel должен быть булевым значением.")
        self._record_target("tests", ", ".join(clean_filters[:3]) if clean_filters else "all")
        cmd = [sys.executable, "-B", "-X", "utf8", str(runner), "--json"]
        if parallel:
            cmd.append("--parallel")
        if clean_filters:
            cmd.append("--")
            cmd.extend(clean_filters)
        run_kwargs: dict[str, Any] = {
            "cwd": str(ws.root),
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            run_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        def unverified(legacy_message):
            self._record_test_report("timeout" if self._trace_issue == ("tests", "tests_timeout") else "incomplete")
            # Only after TimeoutExpired or a returned process. A failed preflight or
            # inability to start a process must not imply that tests were dispatched.
            if outcomes.active() is None:
                return WorkspaceError(legacy_message)
            message = "The test runner did not return a valid report. Inspect before retrying."
            outcomes.verify("tests", state="incomplete", required=True)
            outcomes.record("tests", state="partial", issue=outcomes.Issue(
                "TESTS_UNVERIFIED", "verify", "error", "inspect_first", message, dispatched=True))
            return WorkspaceError(message)

        with self._measure("fs", "run_tests"):
            # Preparation and queueing also consume the script budget. Reserve
            # time for decoding the report, never round up to the API minimum.
            remaining = self.deadline - time.monotonic() - 0.5
            if remaining <= 0:
                self._trace_issue = ("tests", "insufficient_time_budget")
                message = "Insufficient time to start tests. Increase run_code timeout or use start_job('tests')."
                outcomes.record("tests", state="failed", issue=outcomes.Issue(
                    "INSUFFICIENT_TIME_BUDGET", "dispatch", "error", "after_fix", message, dispatched=False))
                raise SandboxError(message)
            eff_timeout = min(float(timeout), remaining)
            try:
                self._check_deadline()
                proc = subprocess.run(cmd, timeout=eff_timeout, **run_kwargs)
            except subprocess.TimeoutExpired:
                self._trace_issue = ("tests", "tests_timeout")
                raise unverified(f"Запуск run_tests.py превысил таймаут ({eff_timeout:.1f} с).") from None
        raw_out = (proc.stdout or "").strip()
        if not raw_out:
            err_tail = (proc.stderr or "").strip()[-600:]
            raise unverified(f"run_tests.py вернул пустой ответ (код {proc.returncode}): {err_tail}")
        try:
            payload = _json.loads(raw_out)
        except ValueError:
            err_tail = (proc.stderr or raw_out)[-600:]
            raise unverified(f"Некорректный JSON от run_tests.py (код {proc.returncode}): {err_tail}") from None
        if not isinstance(payload, dict):
            raise unverified("run_tests.py вернул неожиданный формат результата.")
        failed = (proc.returncode != 0 or payload.get("ok") is False
                  or payload.get("success") is False or bool(payload.get("failures")))
        passed = not failed and (payload.get("ok") is True or payload.get("success") is True)
        verdict = "passed" if passed else "failed" if failed else "incomplete"
        self._record_test_report(verdict, payload)
        if outcomes.active() is not None:
            outcomes.verify("tests", state=verdict, required=True)
            if not passed:
                outcomes.record("tests", state="failed" if failed else "partial", issue=outcomes.Issue(
                    "TESTS_FAILED" if failed else "TESTS_UNVERIFIED", "verify", "error", "after_fix",
                    "Tests failed." if failed else "The test runner did not confirm success."))
        payload = self._compact_run_tests_payload(payload)
        self._charge_slots(len(payload.get("groups", ())) + len(payload.get("failures", ())) + 16, per_slot=128)
        return payload

    @staticmethod
    def _compact_run_tests_payload(payload: dict[str, Any]) -> dict[str, Any]:
        max_failures = 25
        max_tb_chars = 1200
        max_reason_chars = 320
        max_report_chars = 8000
        out = dict(payload)
        raw_failures = out.get("failures")
        if isinstance(raw_failures, list) and raw_failures:
            total_fail = len(raw_failures)
            compact_fails: list[Any] = []
            for item in raw_failures[:max_failures]:
                if not isinstance(item, dict):
                    compact_fails.append(item)
                    continue
                rec = dict(item)
                for tb_key in ("full_traceback", "traceback"):
                    tb_val = rec.get(tb_key)
                    if isinstance(tb_val, str) and len(tb_val) > max_tb_chars:
                        head = max_tb_chars // 2 - 40
                        tail = max_tb_chars - head - 40
                        omitted = len(tb_val) - head - tail
                        rec[tb_key] = f"{tb_val[:head]}\n... [+{omitted} chars] ...\n{tb_val[-tail:]}"
                reason = rec.get("reason")
                if isinstance(reason, str) and len(reason) > max_reason_chars:
                    rec["reason"] = reason[:max_reason_chars] + "…"
                compact_fails.append(rec)
            out["failures"] = compact_fails
            if total_fail > max_failures:
                out["failures_total"] = total_fail
                out["failures_truncated"] = total_fail - max_failures
        rep = out.get("report_text")
        if isinstance(rep, str) and len(rep) > max_report_chars:
            omitted = len(rep) - max_report_chars
            out["report_text"] = f"{rep[:max_report_chars]}\n... (+{omitted} chars)"
        return out

    def _run_unity_find_refs(
        self,
        ws: Workspace,
        path_or_guid: str,
        path: str = "",
        max_results: int = 100,
        *,
        verify_content: bool = False,
    ) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("unity_index", str(path_or_guid)[:120])
        with self._measure("fs", "unity_find_refs"), capture_index_metrics(self._index_metrics):
            data = ws.unity_find_refs(
                path_or_guid, path=path, max_results=max_results,
                **self._unity_verification_options(verify_content),
            )
        self._charge_slots(len(data.get("refs", ())) + 8, per_slot=128)
        return data

    def _run_unity_missing_refs(
        self,
        ws: Workspace,
        path: str = "",
        max_results: int = 200,
        *,
        verify_content: bool = False,
    ) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("unity_index", path or "Assets")
        with self._measure("fs", "unity_missing_refs"), capture_index_metrics(self._index_metrics):
            data = ws.unity_missing_refs(
                path=path, max_results=max_results, **self._unity_verification_options(verify_content),
            )
        self._charge_slots(len(data.get("missing", ())) + 8, per_slot=128)
        return data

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
        *,
        at_line: int | None = None,
        if_match: str | None = None,
        on_outline: Callable[[list[dict]], None] | None = None,
    ) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("read", path)
        options = {}
        if at_line is not None or if_match is not None:
            options.update(
                at_line=at_line, if_match=if_match, on_outline=on_outline,
                on_read=self._consume_io_bytes,
            )
        with self._measure("fs", "read_symbol"):
            data, raw_bytes = ws.read_symbol_with_bytes(
                path, name, include_attributes=include_attributes, max_chars=max_chars, **options
            )
        if data.get("truncated"):
            self._record_truncation("read_symbol")
        if not options:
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
        build: str = "all",
        *,
        metrics_version: int | None = None,
        origin: str = "all",
    ) -> dict[str, Any]:
        if not isinstance(last_n, int) or isinstance(last_n, bool) or not 1 <= last_n <= 5000:
            raise ValueError("last_n must be an integer between 1 and 5000.")
        if since_hours is not None:
            if not isinstance(since_hours, (int, float)) or isinstance(since_hours, bool) or since_hours < 0:
                raise ValueError("since_hours must be a non-negative number or None.")
        if not isinstance(session_id, str) or not isinstance(project, str):
            raise TypeError("session_id and project must be strings.")
        if build not in ("current", "previous", "all"):
            raise ValueError("build must be current, previous or all.")
        if metrics_version is not None and (type(metrics_version) is not int or metrics_version != 2):
            raise ValueError("metrics_version must be 2 or None.")
        if type(origin) is not str or origin not in ("all", "external", "job", "internal", "unknown"):
            raise ValueError("Invalid activity origin.")
        if metrics_version is None and origin != "all":
            raise ValueError("Selecting an origin requires metrics_version=2.")
        if metrics_version == 2 and since_hours is not None and not 0 <= since_hours <= (1 << 53) - 1:
            raise ValueError("Invalid time filter.")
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
                build=build,
                metrics_version=metrics_version,
                origin=origin,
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
        *,
        order: str = "tail",
        before_id: int | None = None,
        high_water: int | None = None,
        include_preview: bool | None = None,
        snapshot: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 400:
            raise ValueError("limit must be an integer between 1 and 400.")
        if not isinstance(after_id, int) or isinstance(after_id, bool) or after_id < 0:
            raise ValueError("after_id must be a non-negative integer.")
        if not isinstance(status, str) or not isinstance(tool, str) or not isinstance(category, str):
            raise TypeError("status, tool, and category must be strings.")
        if not isinstance(include_code, bool):
            raise TypeError("include_code must be a bool.")
        if order not in ("tail", "asc"):
            raise ValueError("order must be tail or asc.")
        if include_preview is not None and type(include_preview) is not bool:
            raise TypeError("include_preview must be a bool or None.")
        if order == "tail" and any(v is not None for v in (before_id, high_water, snapshot)):
            raise ValueError("before_id, high_water and snapshot require order='asc'.")
        if order == "asc" or include_preview is not None:
            if include_code and include_preview is not True:
                outcomes.record_activity_page_issue("invalid_preview_policy")
                return {"available": self.activity_log_path is not None, "entries": [],
                        "reason": "invalid_preview_policy", "returned": 0,
                        "reset_required": False, "has_more": False}
            if self.activity_log_path is None:
                outcomes.record_activity_page_issue("log_disabled")
                return {"available": False, "reason": "log_disabled",
                        "entries": [], "last_id": 0, "total": 0, "returned": 0}
            self._consume_io()
            seen = self._activity_pages_for_output
            start = []
            cursor_options = (
                {"on_page_start": start.append}
                if (seen is not None and order == "asc" and not include_code and not include_preview
                    and len(seen) + len(self._read_windows_for_output or ()) < MAX_IO_CALLS)
                else {}
            )
            with self._measure("fs", "activity_logs"):
                # Reserve space for the sandbox result/stats and stdout omission
                # metadata. No client, source path or output budget comes from code.
                payload = read_safe_activity_page(
                    self.activity_log_path, limit=limit, after_id=after_id,
                    status=status, tool=tool, category=category, order=order,
                    before_id=before_id, high_water=high_water, snapshot=snapshot,
                    include_code=include_code, include_preview=include_preview,
                    render_preview=(
                        lambda row: _activity_log_entry(row, limit, include_code, explicit=True)
                    ) if include_preview else None,
                    output_limit=MAX_OUTPUT_CHARS - 1024, **cursor_options,
                )
            encoded = _json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._consume_io_bytes(len(encoded))
            self._charge_memory(len(encoded))
            outcomes.record_activity_page_issue(payload.get("reason"))
            if seen is not None and start:
                # Record a digest, not a new copy of even the safe rows. The
                # registry is request-local and tied to the exact page object.
                seen[id(payload)] = (payload, len(encoded), _hashlib.sha256(encoded).digest(), start[0])
            return payload

        # Preserve the legacy tail shape, positional calls, and compaction rules.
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
            cleaned_entries.append(_activity_log_entry(item, limit, include_code))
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

    def _remember_read_window(self, ws: Workspace, page: dict, *, line_count: int,
                              start_column: int, max_output_chars: int | None) -> None:
        """Attach provenance only to a trusted reader's exact final page object."""
        seen = self._read_windows_for_output
        if seen is None or len(seen) + len(self._activity_pages_for_output or ()) >= MAX_IO_CALLS:
            return
        path, digest, start = page.get("path"), page.get("sha256"), page.get("start_line")
        if (not isinstance(path, str) or not 1 <= len(path) <= 1024
                or path.startswith(("/", "\\")) or ":" in path
                or ".." in path.replace("\\", "/").split("/")
                or any(ord(ch) < 32 for ch in path)
                or not isinstance(digest, str) or not _re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(start) is not int or start < 1 or not page.get("text")
                or type(start_column) is not int or not 1 <= start_column <= MAX_READ_BYTES + 1
                or type(line_count) is not int or not 1 <= line_count <= 600):
            return
        if self._read_window_projects is None:
            roots = [item.root for item in self.projects]
            aliases = compute_project_aliases(roots)
            self._read_window_projects = dict(
                (root, alias or root.name) for root, alias in zip(roots, aliases)
            )
        project = self._read_window_projects.get(ws.root)
        if not project or not 1 <= len(project) <= 1024 or project != project.strip():
            return
        replay = {
            "project": project, "path": path, "start_line": start,
            "start_column": start_column, "line_count": line_count, "if_match": digest,
            # A legacy unbounded page may not fit even in a single call.
            "max_output_chars": MAX_WINDOW_CHARS if max_output_chars is None else max_output_chars,
        }
        # Strong references and an immutable shallow snapshot live only in this request.
        # The page fields are scalar; no file data is copied or stored between calls.
        seen[id(page)] = (page, tuple(page.items()), replay)

    def _output_batch_continuations(self, raw: Any, encoded: Any) -> outcomes.BatchContinuations | None:
        seen = self._read_windows_for_output or {}
        activity = self._activity_pages_for_output or {}
        if not (seen or activity):
            return None
        unchanged: dict[int, bool] = {}
        items: list[dict] = []
        remaining = 4096
        limited = False

        def same_activity_page(rendered, size, expected):
            digest = _hashlib.sha256()
            try:
                for chunk in _json.JSONEncoder(ensure_ascii=False).iterencode(rendered):
                    if len(chunk) > size:
                        return False
                    part = chunk.encode("utf-8")
                    size -= len(part)
                    if size < 0:
                        return False
                    digest.update(part)
            except UnicodeError:
                return False
            return size == 0 and digest.digest() == expected

        def walk(value, rendered, at):
            nonlocal remaining, limited
            remaining -= 1
            origin = seen.get(id(value))
            if at and origin is not None and value is origin[0]:
                # Changes or a projection of a window cannot be described as that window.
                current = tuple(value.items())
                snapshot = origin[1]
                if current == snapshot and all(
                    type(v) is type(old) for (_, v), (_, old) in zip(current, snapshot)
                ):
                    items.append({"at": list(at), "read_file": origin[2]})
                return
            page = activity.get(id(value))
            if at and page is not None and value is page[0]:
                if id(value) not in unchanged:
                    unchanged[id(value)] = same_activity_page(rendered, page[1], page[2])
                if unchanged[id(value)]:
                    items.append({"at": list(at), "activity_logs": page[3]})
                return
            if isinstance(value, dict) and isinstance(rendered, dict):
                # Results with stringified-key collisions have ambiguous positions.
                if len(value) != len(rendered):
                    limited = True
                    return
                children = zip(value.values(), rendered.values())
            elif isinstance(value, (list, tuple)) and isinstance(rendered, list):
                children = zip(value, rendered)
            else:
                return
            for i, (child, rendered_child) in enumerate(children):
                if remaining <= 0 or len(at) >= 16 or len(items) > outcomes.MAX_BATCH_CONTINUATIONS:
                    limited = True
                    break
                # Zero-based ordinal of a list item or dictionary value, in wire order.
                # Never echo user-controlled dictionary keys in a descriptor.
                walk(child, rendered_child, (*at, i))

        walk(raw, encoded, ())
        if not items:
            return None
        cap = outcomes.MAX_BATCH_CONTINUATIONS
        return outcomes.BatchContinuations(tuple(items[:cap]), limited or len(items) > cap)

    def _run_read_file(self, ws: Workspace, path: str, start_line: int, line_count: int,
                       start_column: int, *, max_output_chars: int | None = None,
                       if_match: str | None = None) -> dict:
        self._record_project(ws)
        self._consume_io()
        if not isinstance(start_line, int) or isinstance(start_line, bool) or start_line == 0:
            raise outcomes.tag_failure(WorkspaceError("start_line must be non-zero (positive from start, negative from end)."), "INVALID_ARGUMENT")
        if not isinstance(line_count, int) or isinstance(line_count, bool) or line_count < 1:
            raise outcomes.tag_failure(WorkspaceError("line_count must be between 1 and 600."), "INVALID_ARGUMENT")
        if not isinstance(start_column, int) or isinstance(start_column, bool) or start_column < 1:
            raise outcomes.tag_failure(WorkspaceError("start_column must be >= 1."), "INVALID_ARGUMENT")
        line_count_clamped = line_count > 600
        eff_line_count = min(line_count, 600)
        try:
            validate_read_options(max_output_chars=max_output_chars, if_match=if_match)
            self._record_target("read", path)
            with self._measure("fs", "read_file"):
                method = ws.read
                options = {}
                if if_match is not None:
                    options["if_match"] = if_match
                if self._work_phase_ms is not None and getattr(method, "__func__", None) is Workspace.read:
                    options.update(self._work_phase_options(), on_read=self._observe_source_bytes)
                data = method(path, start_line, eff_line_count, start_column, **options)
            if line_count_clamped:
                data = {**data, "clamped": True, "line_count_clamped": 600}
            data = bound_read_window(
                data, start_column=start_column, max_output_chars=max_output_chars, if_match=if_match,
            )
        except ReadWindowError as exc:
            raise outcomes.tag_read_window_failure(WorkspaceError(str(exc)), exc) from None
        except (FileNotFoundError, PermissionError) as exc:
            outcomes.tag_filesystem_failure(exc)
            raise
        if data.get("truncated_reason") == "output_budget":
            self._record_truncation("read_file_budget")
        elif data.get("next_column") not in (None, 1):
            self._record_truncation("read_file_line")
        self._consume_io_bytes(len(data["text"].encode("utf-8")))
        self._charge_string(data["text"])
        self._remember_read_window(
            ws, data, line_count=eff_line_count, start_column=start_column, max_output_chars=max_output_chars,
        )
        return data

    def _run_read_windows(self, ws: Workspace, path: str, ranges, *,
                          max_output_chars: int = MAX_WINDOW_CHARS, if_match: str | None = None) -> dict:
        try:
            requests = normalize_read_ranges(ranges)
            validate_read_options(max_output_chars=max_output_chars, if_match=if_match)
            if max_output_chars is None:
                raise ReadWindowError("invalid_budget", "read_windows requires an explicit numeric output budget.")
            scan_budget = max(0, MAX_READ_BYTES - self.read_bytes)
            minimum = (len(_json.dumps({"windows": [], "input_bytes": scan_budget})) +
                       len(requests) * MIN_WINDOW_CHARS + 2 * (len(requests) - 1))
            if max_output_chars < minimum:
                raise ReadWindowError("budget_too_small", f"These ranges need at least {minimum} characters.",
                                      minimum_required=minimum)
            self._record_project(ws)
            self._consume_io()
            self._record_target("read", path)
            with self._measure("fs", "read_windows"):
                pages, input_bytes = ws.read_windows(
                    path, requests, if_match=if_match, deadline=self.deadline,
                    max_scan_bytes=scan_budget, on_read=self._charge_observed_source_read,
                    **(self._work_phase_options()
                       if getattr(ws.read_windows, "__func__", None) is Workspace.read_windows else {}),
                )
            output = bound_read_windows(
                pages, requests, input_bytes=input_bytes, max_output_chars=max_output_chars, if_match=if_match,
            )
        except ReadWindowError as exc:
            raise outcomes.tag_read_window_failure(WorkspaceError(str(exc)), exc) from None
        except (FileNotFoundError, PermissionError) as exc:
            outcomes.tag_filesystem_failure(exc)
            raise
        for page, (_, count, column) in zip(output["windows"], requests):
            if page.get("truncated_reason") == "output_budget":
                self._record_truncation("read_windows_budget")
            elif page.get("next_column") not in (None, 1):
                self._record_truncation("read_windows_line")
            self._charge_string(page["text"])
            if page.get("sha256") is not None:
                self._remember_read_window(
                    ws, page, line_count=count, start_column=column, max_output_chars=None,
                )
        self._charge_slots(2 + 10 * len(requests), per_slot=32)
        return output

    def _run_read_text(self, ws: Workspace, path: str, max_chars: int) -> str:
        self._record_project(ws)
        self._consume_io()
        self._record_target("read", path)
        with self._measure("fs", "read_text"):
            text, raw_bytes = ws.read_text_with_bytes(path, max_chars=max_chars)
        if len(text) >= max_chars and raw_bytes > max_chars:
            self._record_truncation("read_text")
        self._observe_source_bytes(raw_bytes)
        self._consume_io_bytes(raw_bytes)
        return self._charge_string(text)

    def _run_asset_scene_scan(self, ws: Workspace, path: str, on_chunk) -> dict[str, Any]:
        self._record_project(ws)
        self._consume_io()
        self._record_target("read", path)
        try:
            with self._measure("fs", "unity_asset_scene_scan"):
                data = ws.scan_unity_scene(
                    path, max_scan_bytes=max(0, MAX_READ_BYTES - self.read_bytes),
                    on_read=self._charge_observed_source_read, tick=self._check_deadline, on_chunk=on_chunk,
                    **(self._work_phase_options()
                       if getattr(ws.scan_unity_scene, "__func__", None) is Workspace.scan_unity_scene else {}),
                )
        except (WorkspaceError, OSError) as exc:
            outcomes.tag_filesystem_failure(exc)
            raise
        if not data["scan_complete"]:
            self._record_truncation("unity_asset_scene_scan")
        return data

    def _run_read_version(
        self, ws: Workspace, path: str, max_chars: int, *, include_text: bool = True,
        allow_large_unity_scene: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(include_text, bool):
            raise TypeError("include_text must be a bool.")
        self._record_project(ws)
        self._consume_io()
        self._record_target("read", path)
        data = None
        raw_bytes = None
        with self._measure("fs", "read_version"):
            if allow_large_unity_scene and include_text and isinstance(path, str) and path.casefold().endswith(".unity"):
                data = ws.read_large_unity_scene_sample(
                    path, max_chars, max_scan_bytes=max(0, MAX_READ_BYTES - self.read_bytes),
                    on_read=self._charge_observed_source_read, tick=self._check_deadline,
                )
            if data is None:
                data, raw_bytes = ws.read_version_with_bytes(
                    path, max_chars=max_chars, include_text=include_text
                )
        if data.get("truncated"):
            self._record_truncation("read_version")
        if raw_bytes is not None:  # Stream mode charged each read through its callback.
            self._observe_source_bytes(raw_bytes)
            self._consume_io_bytes(raw_bytes)
        if data["text"]:
            self._charge_string(data["text"])
        self._charge_slots(8, per_slot=32)
        return data

    def _consume_write_op(self, ws: Workspace | None = None) -> None:
        self._check_deadline()
        if not self.allow_writes:
            raise outcomes.tag_failure(SandboxError("Write operations are disabled in read-only mode."), "ACCESS_DENIED")
        if ws is not None and not self._is_workspace_writable(ws):
            raise outcomes.tag_failure(SandboxError(f"Project '{ws.root.name}' is read-only."), "ACCESS_DENIED")
        self.write_ops += 1
        if self.write_ops > self.max_write_ops:
            raise outcomes.tag_failure(SandboxError(f"Script exceeded maximum write operations ({self.max_write_ops})."), "LIMIT_EXCEEDED")

    @contextmanager
    def _write_guard(self):
        self._check_deadline()
        lock = self.write_lock
        if lock is None or not hasattr(lock, "acquire"):
            with lock if lock is not None else nullcontext():
                self._check_deadline()
                yield
            return
        if not lock.acquire(timeout=max(0.0, self.deadline - time.monotonic())):
            raise SandboxError("Execution timed out waiting for write lock.")
        try:
            self._check_deadline()
            yield
        finally:
            lock.release()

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

    def _begin_file_op(self, ws: Workspace, bucket: str, path: str, dry_run: bool) -> bool:
        self._consume_write_op(ws)
        self._file_attempts += 1
        preview = self.dry_run or dry_run
        self._record_target(bucket, path, preview=preview)
        return preview

    def _file_effect(self, operation: str, preview: bool) -> _FileEffects:
        effects = self._previews if preview else self._applied
        effects.count += 1
        outcomes.record(operation, effect="simulated" if preview else "applied")
        return effects

    def _finish_edit(
        self,
        ws: Workspace,
        edit: Any,
        sha256: str,
        dry_run: bool,
        *,
        include_diff: bool = False,
    ) -> dict[str, Any]:
        lines_added, lines_removed = self._count_diff_lines(edit.diff)
        if dry_run:
            effects = self._file_effect("edit", True)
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
            self._check_deadline()
            reply = {
                **ws.apply(edit),
                "written": True,
                "lines_added": lines_added,
                "lines_removed": lines_removed,
            }
            effects = self._file_effect("edit", False)
            self._record_rollback(
                ws,
                edit.path,
                "modify",
                before_bytes=edit.before.raw,
                sha256_before=sha256,
            )
            if include_diff:
                reply["diff"] = edit.diff
        match_mode = getattr(edit, "match_mode", None)
        if match_mode:
            reply["match_mode"] = match_mode
        match_modes = getattr(edit, "match_modes", ())
        if match_modes and any(m != "exact" for m in match_modes):
            reply["match_modes"] = list(match_modes)
        self._record_match_modes(edit)
        effects.record_diff(edit.path, lines_added, lines_removed, getattr(edit, "diff", ""))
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
        near_line: int | None = None,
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
        if near_line is not None and (not isinstance(near_line, int) or isinstance(near_line, bool) or near_line < 1):
            raise WorkspaceError("near_line must be an integer >= 1 or None.")
        self._record_project(ws)
        dry_run = self._begin_file_op(ws, "edit", path, dry_run)
        with self._measure("fs", "replace_text"):
            with self._write_guard():
                edit = ws.prepare_edit(path, sha256, old_text, new_text, near_line=near_line)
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
        normalized: list[tuple[str, str, int | None]] = []
        allowed_keys = {"old_text", "new_text", "near_line"}
        for idx, item in enumerate(edits, 1):
            near_line: int | None = None
            if isinstance(item, dict):
                keys = set(item.keys())
                if not {"old_text", "new_text"}.issubset(keys) or not keys.issubset(allowed_keys):
                    raise WorkspaceError(
                        f"Edit #{idx}: dict must have 'old_text', 'new_text' and optional 'near_line' keys."
                    )
                old_text, new_text = item["old_text"], item["new_text"]
                near_line = item.get("near_line")
            elif isinstance(item, (list, tuple)) and len(item) in (2, 3):
                old_text, new_text = item[0], item[1]
                if len(item) == 3:
                    near_line = item[2]
            else:
                raise WorkspaceError(
                    f"Edit #{idx}: expected (old_text, new_text[, near_line]) or "
                    "{'old_text': ..., 'new_text': ..., 'near_line': ...}."
                )
            if not isinstance(old_text, str) or not 1 <= len(old_text) <= MAX_WRITE_TEXT_LEN:
                raise WorkspaceError(
                    f"Edit #{idx}: old_text must be a string between 1 and {MAX_WRITE_TEXT_LEN} chars."
                )
            if not isinstance(new_text, str) or len(new_text) > MAX_WRITE_TEXT_LEN:
                raise WorkspaceError(f"Edit #{idx}: new_text must be a string up to {MAX_WRITE_TEXT_LEN} chars.")
            if near_line is not None and (not isinstance(near_line, int) or isinstance(near_line, bool) or near_line < 1):
                raise WorkspaceError(f"Edit #{idx}: near_line must be an integer >= 1 or None.")
            normalized.append((old_text, new_text, near_line))
        self._record_project(ws)
        dry_run = self._begin_file_op(ws, "edit", path, dry_run)
        with self._measure("fs", "batch_replace"):
            with self._write_guard():
                edit = ws.prepare_batch_edit(path, sha256, normalized)
                return {
                    **self._finish_edit(ws, edit, sha256, dry_run, include_diff=include_diff),
                    "edits_applied": len(normalized),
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
        dry_run = self._begin_file_op(ws, "edit", path, dry_run)
        with self._measure("fs", "replace_lines"):
            with self._write_guard():
                edit = ws.prepare_line_edit(path, sha256, start_line, end_line, new_text)
                return self._finish_edit(ws, edit, sha256, dry_run, include_diff=include_diff)

    def _run_create_file(
        self,
        ws: Workspace,
        path: str,
        text: str = "",
        dry_run: bool = False,
        create_parents: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise WorkspaceError("path must be a non-empty string.")
        if not isinstance(text, str) or len(text) > MAX_WRITE_TEXT_LEN:
            raise WorkspaceError(f"text must be a string up to {MAX_WRITE_TEXT_LEN} chars.")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool.")
        if not isinstance(create_parents, bool):
            raise TypeError("create_parents must be a bool.")
        self._record_project(ws)
        effective_dry_run = self._begin_file_op(ws, "create_file", path, dry_run)
        with self._measure("fs", "create_file"):
            with self._write_guard():
                if effective_dry_run:
                    reply = ws.preview_create_file(path, text, create_parents=create_parents)
                    effects = self._file_effect("create_file", True)
                else:
                    reply = {**ws.create_file(path, text, create_parents=create_parents), "written": True}
                    effects = self._file_effect("create_file", False)
                    self._record_rollback(ws, path, "create")
                for created_dir in reply.get("created_dirs") or ():
                    if isinstance(created_dir, str) and created_dir:
                        self._record_target("create_dir", created_dir, preview=effective_dry_run)
                added_lines = len(text.splitlines()) if text else 0
                if added_lines > 0:
                    src_lines = text.splitlines()[:120]
                    body_lines = [f"+{ln}" for ln in src_lines]
                    if len(text.splitlines()) > 120:
                        body_lines.append(f"... (+{len(text.splitlines()) - 120} строк)")
                    created_diff = f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(text.splitlines())} @@\n" + "\n".join(body_lines)
                    effects.record_diff(path, added_lines, 0, created_diff)
                return reply

    def _run_create_directory(self, ws: Workspace, path: str, dry_run: bool = False) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise WorkspaceError("path must be a non-empty string.")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool.")
        self._record_project(ws)
        effective_dry_run = self._begin_file_op(ws, "create_dir", path, dry_run)
        with self._measure("fs", "create_directory"):
            with self._write_guard():
                if effective_dry_run:
                    reply = ws.preview_create_directory(path)
                else:
                    reply = {**ws.create_directory(path), "written": True}
                self._file_effect("create_directory", effective_dry_run)
                return reply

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
        effective_dry_run = self._begin_file_op(ws, "edit", f"{path} -> {destination}", dry_run)
        with self._measure("fs", "move_file"):
            with self._write_guard():
                if effective_dry_run:
                    reply = ws.preview_move_file(path, destination)
                    self._file_effect("move_file", True)
                    return reply
                moved = ws.move_file(path, destination)
                self._file_effect("move_file", False)
                self._record_rollback(ws, path, "move", destination=destination)
                return {**moved, "written": True}

    def _run_delete_file(
        self,
        ws: Workspace,
        path: str,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(path, str) or not path:
            raise WorkspaceError("path must be a non-empty string.")
        if not isinstance(dry_run, bool):
            raise TypeError("dry_run must be a bool.")
        self._record_project(ws)
        effective_dry_run = self._begin_file_op(ws, "delete_file", path, dry_run)
        with self._measure("fs", "delete_file"):
            with self._write_guard():
                if effective_dry_run:
                    reply = ws.preview_delete_file(path)
                    self._file_effect("delete_file", True)
                    return reply
                deleted = ws.delete_file(path)
                self._file_effect("delete_file", False)
                self._record_rollback(
                    ws,
                    path,
                    "delete",
                    sha256_before=deleted.get("sha256"),
                    trash_path=deleted.get("trash_path"),
                )
                return {**deleted, "written": True}

    def _build_project_handle(self, ws: Workspace) -> _SafeNamespace:
        def p_exists(path: str, kind: str = "") -> bool:
            return self._run_exists(ws, path, kind=kind)

        def p_list_files(path: str = ".", depth: int = 2, offset: int = 0, page_size: int = 100) -> dict:
            return self._run_list_files(ws, path, depth, offset, page_size)

        def p_walk_files(path: str = ".", glob: Any = "*", max_files: int = 500,
                         exclude: Any = None) -> list[str]:
            return self._run_walk_files(ws, path, glob, max_files, exclude=exclude)

        def p_search_text(query: Any, path: str = ".", glob: Any = "*", max_matches: int = 50,
                          regex: bool = False, exclude: Any = None,
                          max_per_file: int | None = None, max_bytes: int | None = None,
                          files_only: bool = False) -> dict:
            return self._run_search_text(
                ws, query, path, glob, max_matches,
                regex=regex, exclude=exclude, max_per_file=max_per_file, max_bytes=max_bytes,
                files_only=files_only,
            )

        def p_read_file(path: str, start_line: int = 1, line_count: int = 120,
                        start_column: int = 1, *, max_output_chars: int | None = None,
                        if_match: str | None = None) -> dict:
            return self._run_read_file(
                ws, path, start_line, line_count, start_column,
                max_output_chars=max_output_chars, if_match=if_match,
            )

        def p_read_windows(path: str, ranges, *, max_output_chars: int = MAX_WINDOW_CHARS,
                           if_match: str | None = None) -> dict:
            return self._run_read_windows(
                ws, path, ranges, max_output_chars=max_output_chars, if_match=if_match,
            )

        def p_read_text(path: str, max_chars: int = 200_000) -> str:
            return self._run_read_text(ws, path, max_chars)

        def p_read_version(
            path: str, max_chars: int = 200_000, include_text: bool = True
        ) -> dict[str, Any]:
            return self._run_read_version(ws, path, max_chars, include_text=include_text)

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
            *,
            at_line: int | None = None,
            if_match: str | None = None,
        ) -> dict[str, Any]:
            return self._run_read_symbol(
                ws, path, name, include_attributes=include_attributes, max_chars=max_chars,
                at_line=at_line, if_match=if_match,
            )

        def p_check_syntax(path: str) -> dict[str, Any]:
            return self._run_check_syntax(ws, path)

        def p_unity_resolve_guid(guid: str) -> dict[str, Any]:
            return self._run_unity_resolve_guid(ws, guid)

        def p_unity_resolve_guids(guids: Any) -> dict[str, Any]:
            return self._run_unity_resolve_guids(ws, guids)

        def p_unity_find_refs(path_or_guid: str, path: str = "", max_results: int = 100) -> dict[str, Any]:
            return self._run_unity_find_refs(ws, path_or_guid, path=path, max_results=max_results)

        def p_unity_missing_refs(path: str = "", max_results: int = 200) -> dict[str, Any]:
            return self._run_unity_missing_refs(ws, path=path, max_results=max_results)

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
            "read_windows": p_read_windows,
            "read_text": p_read_text,
            "read_version": p_read_version,
            "file_info": p_file_info,
            "file_outline": p_file_outline,
            "read_symbol": p_read_symbol,
            "check_syntax": p_check_syntax,
            "unity_resolve_guid": p_unity_resolve_guid,
            "unity_resolve_guids": p_unity_resolve_guids,
            "unity_find_refs": p_unity_find_refs,
            "unity_missing_refs": p_unity_missing_refs,
        }
        if writable:
            def p_replace_text(path: str, sha256: str, old_text: str, new_text: str,
                               dry_run: bool = False, include_diff: bool = False,
                               near_line: int | None = None) -> dict[str, Any]:
                return self._run_replace_text(
                    ws, path, sha256, old_text, new_text, dry_run,
                    include_diff=include_diff, near_line=near_line,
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

            def p_create_file(
                path: str,
                text: str = "",
                dry_run: bool = False,
                create_parents: bool = True,
            ) -> dict[str, Any]:
                return self._run_create_file(ws, path, text, dry_run, create_parents=create_parents)

            def p_create_directory(path: str, dry_run: bool = False) -> dict[str, Any]:
                return self._run_create_directory(ws, path, dry_run)

            def p_move_file(path: str, destination: str, dry_run: bool = False) -> dict[str, Any]:
                return self._run_move_file(ws, path, destination, dry_run)

            def p_delete_file(path: str, dry_run: bool = False) -> dict[str, Any]:
                return self._run_delete_file(ws, path, dry_run)

            def p_run_tests(filters: Any = None, timeout: float = 90.0, parallel: bool = True) -> dict[str, Any]:
                return self._run_tests(ws, filters=filters, timeout=timeout, parallel=parallel)

            members.update({
                "replace_text": p_replace_text,
                "batch_replace": p_batch_replace,
                "replace_lines": p_replace_lines,
                "create_file": p_create_file,
                "create_directory": p_create_directory,
                "move_file": p_move_file,
                "delete_file": p_delete_file,
                "run_tests": p_run_tests,
            })

        if self.session_read_only:
            members = {name: value for name, value in members.items() if name in READ_ONLY_PROJECT_MEMBERS}
        return _SafeNamespace(ws.root.name, members, kind="project")

    def _install_api(self, topic, members, methods):
        """Register only explicit local factories. Never expose the bridge callbacks or shadow an old method."""
        def bind(name, fn):
            @wraps(fn)
            def invoke(*args, **kwargs):
                self._check_deadline()
                result = _to_json_safe(fn(*args, **kwargs))
                self._charge_memory(len(_json.dumps(result, ensure_ascii=False)) * 4)
                self._check_deadline()
                return result
            invoke.__qualname__ = name if topic == "files" else f"{topic}.{name}"
            return invoke

        if not methods or any(not name.isidentifier() or name.startswith("_")
                              or name in members or not callable(fn) for name, fn in methods.items()):
            raise SandboxError(f"Invalid or duplicate {topic} method.")
        members.update({name: bind(name, fn) for name, fn in methods.items()})
        self._extensions.setdefault(topic, set()).update(methods)

    def _editor_read_only(self, ws):
        return (self.dry_run or not self._is_workspace_writable(ws) or
                (self.workspace is not None and self.workspace is not ws and
                 not self._is_workspace_writable(self.workspace)))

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
                    scope_fields = ws.active_scope().describe_fields()
                    if scope_fields:
                        entry.update(scope_fields)
                    items.append(entry)
            if self.session_read_only:
                items = [{**item, "read_only": True} for item in items]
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

        def search_text(query: Any, path: str = ".", glob: Any = "*", max_matches: int = 50,
                        project: str = "", regex: bool = False, exclude: Any = None,
                        max_per_file: int | None = None, max_bytes: int | None = None,
                        files_only: bool = False) -> dict:
            return self._run_search_text(
                self._resolve_workspace(project, path=path), query, path, glob, max_matches,
                regex=regex, exclude=exclude, max_per_file=max_per_file, max_bytes=max_bytes,
                files_only=files_only,
            )

        def read_file(path: str, start_line: int = 1, line_count: int = 120, start_column: int = 1,
                      project: str = "", *, max_output_chars: int | None = None,
                      if_match: str | None = None) -> dict:
            return self._run_read_file(
                self._resolve_workspace(project, path=path), path, start_line, line_count, start_column,
                max_output_chars=max_output_chars, if_match=if_match,
            )

        def read_windows(path: str, ranges, project: str = "", *,
                         max_output_chars: int = MAX_WINDOW_CHARS, if_match: str | None = None) -> dict:
            return self._run_read_windows(
                self._resolve_workspace(project, path=path), path, ranges,
                max_output_chars=max_output_chars, if_match=if_match,
            )

        def read_text(path: str, max_chars: int = 200_000, project: str = "") -> str:
            return self._run_read_text(self._resolve_workspace(project, path=path), path, max_chars)

        def read_version(
            path: str, max_chars: int = 200_000, project: str = "", include_text: bool = True
        ) -> dict[str, Any]:
            return self._run_read_version(
                self._resolve_workspace(project, path=path), path, max_chars, include_text=include_text
            )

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
            *,
            at_line: int | None = None,
            if_match: str | None = None,
        ) -> dict[str, Any]:
            return self._run_read_symbol(
                self._resolve_workspace(project, path=path),
                path,
                name,
                include_attributes=include_attributes,
                max_chars=max_chars,
                at_line=at_line,
                if_match=if_match,
            )

        def code_context(
            path, symbol, search_root="", max_chars=12000, project="", *,
            at_line: int | None = None, if_match: str | None = None,
        ):
            """Return a declaration, related declarations and lexical call-site candidates."""
            if type(max_chars) is not int or not 1500 <= max_chars <= 45000:
                raise ValueError("Use 1500..45000 characters.")
            ws = self._resolve_workspace(project, path=path)
            if at_line is None and if_match is None:
                body = self._run_read_symbol(ws, path, symbol, max_chars=max_chars // 2)
                outline = self._run_file_outline(ws, path, include_nested=True)
                if body["sha256"] != outline["sha256"]:
                    raise WorkspaceError("Source changed during lookup. Retry code_context.")
                symbols = outline["symbols"]
            else:
                snapshots: list[list[dict]] = []
                body = self._run_read_symbol(
                    ws, path, symbol, max_chars=max_chars // 2, at_line=at_line, if_match=if_match,
                    on_outline=snapshots.append,
                )
                symbols = snapshots[0]
                self._charge_slots(len(symbols), per_slot=192)
            masked = body["text"]
            if body.get("language") == "csharp":
                masked = scan_csharp_lex(masked, keep_interpolations=True)[0]
            names = set(_re.findall(r"\b[A-Za-z_]\w*\b", masked))
            edges = [s for s in symbols if s["name"] in names
                     and s["name"] != body["name"] and not body["start_line"] <= s["start_line"] <= body["end_line"]]
            root = search_root or Path(path).parent.as_posix()
            suffix = Path(path).suffix
            found = self._run_search_text(ws, r"\b" + _re.escape(body["name"]) + r"\s*\(",
                                          root, "*" + suffix, 24, regex=True)
            out = {"symbol": body, "related_declarations": [], "possible_calls": [],
                   "partial": bool(body.get("truncated") or found.get("truncated"))}
            size = len(_json.dumps(out, ensure_ascii=False))
            if size > max_chars:
                body["text"] = body["text"][:max_chars // 4]
                body["truncated"] = out["partial"] = True
                size = len(_json.dumps(out, ensure_ascii=False))
                if size > max_chars:
                    raise WorkspaceError("Increase max_chars for this declaration.")
            declaration_line = body["start_line"] if at_line is None else at_line
            for match in found["matches"]:
                if match["path"] == body["path"] and match["line"] == declaration_line:
                    continue
                row = {**match, "text": match["text"].strip()[:180]}
                n = len(_json.dumps(row, ensure_ascii=False)) + 2
                if size + n > max_chars or len(out["possible_calls"]) >= 10:
                    out["partial"] = True
                    break
                size += n
                out["possible_calls"].append(row)
            for s in edges:
                row = {"line": s["start_line"], "name": s["qualified"], "signature": s["signature"][:260]}
                n = len(_json.dumps(row, ensure_ascii=False)) + 2
                if size + n > max_chars:
                    out["partial"] = True
                    break
                size += n
                out["related_declarations"].append(row)
            self._charge_memory(size * 2)
            return out

        def load_map(ws):
            manifest = self._run_read_version(ws, "ProjectFiles.json", 32000)
            if manifest.get("truncated"):
                raise WorkspaceError("ProjectFiles.json must fit within 32000 characters.")
            data = _json.loads(manifest["text"])
            if not isinstance(data, dict) or data.get("version") != 1:
                raise WorkspaceError("Unsupported ProjectFiles.json version.")
            return manifest["sha256"], data

        def project_map(system="", project=""):
            ws = self._resolve_workspace(project)
            sha, data = load_map(ws)
            systems = data.get("systems", {})
            if not isinstance(systems, dict) or (system and system not in systems):
                raise WorkspaceError("Unknown project system.")
            sources = {}
            for label, paths in systems.items():
                if system and label != system:
                    continue
                if not isinstance(paths, list) or len(paths) > 32:
                    raise WorkspaceError("Expected at most 32 source paths per system.")
                for path in paths:
                    if not isinstance(path, str):
                        raise WorkspaceError("Expected a project-relative source path.")
                    if path in sources:
                        continue
                    if len(sources) >= 32:
                        raise WorkspaceError("Select a system to limit the project map.")
                    if not self._run_exists(ws, path, "file"):
                        sources[path] = {"missing": True}
                        continue
                    info = self._run_file_outline(ws, path, include_fields=False)
                    sources[path] = {"sha256": info["sha256"], "lines": info["total_lines"],
                                     "symbols": [s["qualified"] for s in info["symbols"][:20]]}
            out = {"manifest_sha256": sha, "sources": sources,
                   "systems": {system: systems[system]} if system else systems,
                   "views": data.get("views", {}), "scenarios": data.get("scenarios", {})}
            self._charge_memory(len(_json.dumps(out)) * 2)
            return out

        def check_syntax(path: str, project: str = "") -> dict[str, Any]:
            return self._run_check_syntax(self._resolve_workspace(project, path=path), path)

        def unity_resolve_guid(
            guid: str, project: str = "", *, verify_content: bool = False,
            verify_paths: list[str] | tuple[str, ...] | None = None,
        ) -> dict[str, Any]:
            return self._run_unity_resolve_guid(
                self._resolve_workspace(project), guid, verify_content=verify_content, verify_paths=verify_paths,
            )

        def unity_resolve_guids(
            guids: Any, project: str = "", *, verify_content: bool = False,
            verify_paths: list[str] | tuple[str, ...] | None = None,
        ) -> dict[str, Any]:
            return self._run_unity_resolve_guids(
                self._resolve_workspace(project), guids, verify_content=verify_content, verify_paths=verify_paths,
            )

        def unity_find_refs(
            path_or_guid: str,
            path: str = "",
            max_results: int = 100,
            project: str = "",
            *,
            verify_content: bool = False,
        ) -> dict[str, Any]:
            hint = path_or_guid if ("/" in path_or_guid or "\\" in path_or_guid or "." in path_or_guid) else None
            ws = self._resolve_workspace(project, path=hint)
            return self._run_unity_find_refs(
                ws, path_or_guid, path=path, max_results=max_results, verify_content=verify_content,
            )

        def unity_missing_refs(
            path: str = "",
            max_results: int = 200,
            project: str = "",
            *,
            verify_content: bool = False,
        ) -> dict[str, Any]:
            hint = path if path else None
            ws = self._resolve_workspace(project, path=hint)
            return self._run_unity_missing_refs(
                ws, path=path, max_results=max_results, verify_content=verify_content,
            )

        def unity_asset_report(path: str, *, related=(), baseline=None, change=None, limit=40, project="",
                               full_scene: bool = False) -> dict:
            """Read a bounded Unity reference/metadata sample; never open the editor or apply a plan."""
            from unity_prefab import asset_report

            ws = self._resolve_workspace(project)
            return asset_report(
                path, related=related, baseline=baseline, change=change, limit=limit, workspace=ws,
                exists=lambda p: self._run_exists(ws, p, "file"),
                read=lambda p, n: self._run_read_version(ws, p, n, allow_large_unity_scene=True),
                info=lambda p: self._run_file_info(ws, p), tick=self._tick,
                full_scene=full_scene, scan=lambda p, consume: self._run_asset_scene_scan(ws, p, consume),
            )

        help_topics = ["files"] + [key for key, enabled in (
            ("unity", self.unity), ("blender", self.blender), ("diag", self.diagnostics)
        ) if enabled is not None]
        help_cache: dict[str, str] = {}

        if self.unity and not self.unity.read_only and not self.dry_run:
            help_topics.append("scene")
            help_cache["scene"] = scene_queries.HELP

        def _flags():
            return {
                "api_help": list(help_topics),
                "blender_to_unity": bool(self.unity and self.blender and self.allow_writes and not self.dry_run),
                "writes": self.allow_writes,
                "dry_run": self.dry_run,
                "unity": self.unity is not None,
                "unity_read_only": self.unity.read_only if self.unity is not None else None,
                "blender": self.blender is not None,
                "blender_read_only": self.blender.read_only if self.blender is not None else None,
            }

        def _report(flags, project, extra_limits):
            try:
                selected = self._resolve_workspace(project) if project.strip() else self.workspace
            except WorkspaceError:
                selected = None
            writable = self._is_workspace_writable(selected) if selected is not None else None
            transfer = (
                self.unity is not None and callable(self.unity.call_tool)
                and self.blender is not None and callable(self.blender.send_command)
                and callable(self.namespaces["blender"]._members.get("to_unity"))
            )
            return effective_apis(
                flags, project_writable=writable, writes_bound=bool(file_edits),
                tests_bound=callable(api.get("run_tests")), transfer_bound=transfer,
                extra_limits=extra_limits, outcome_versions=self.outcome_versions,
            )

        def _visible(topic, *, addressed=False, restricted=False):
            if topic == "scene":
                return {}
            if addressed and topic == "blender" and not callable(self.blender.send_command):
                return {}
            no_dispatch = addressed and topic == "unity" and not callable(self.unity.call_tool)
            entries = api if topic == "files" else self.namespaces[topic]._members
            visible = {}
            for key, func in entries.items():
                if key in self._extensions.get(topic, ()):
                    if not addressed:
                        continue  # Extended methods never change legacy menus.
                    if restricted and topic != "files" and (topic, key) != ("unity", "review_ui"):
                        continue  # review_ui still accepts a caller-provided estimate.
                if topic == "blender" and key == "audit_asset" and not addressed:
                    continue  # Keep the no-option legacy help unchanged.
                if not callable(func):
                    continue
                if topic == "unity" and (restricted or self.unity.read_only or self.dry_run or no_dispatch) and key not in {
                    "list_tools", "list_resources", "read_resource", "read_resources", "read_json",
                    "resolve_guid", "resolve_guids", "find_refs", "missing_refs", "check_code", "review_ui",
                }:
                    continue
                if topic == "blender" and (restricted or self.blender.read_only or self.dry_run) and key in {
                    "execute_code", "export_scene", "to_unity", "clear_scene", "command",
                }:
                    continue
                if topic == "files" and key == "notify_done" and not self.notify_callback:
                    continue
                visible[key] = func
            return visible

        def _help_scope(topic):
            modes = {}
            restricted = False
            if topic in ("files", "blender", "unity"):
                status = _report(_flags(), "", {})["effective"]
                # Legacy run_unity_code disables file edits, not its writable editor bridge.
                # Its read-only and dry-run restrictions remain enforced by _visible.
                restricted = self.allow_writes and status["writes"] in ("disabled", "preview")
                if topic == "files":
                    modes = dict.fromkeys(file_edits, status["writes"])
                    read_mode = "read" if self.workspace is not None else "unverified"
                    modes.update(dict.fromkeys((
                        "read_file", "read_windows", "read_text", "read_version", "list_files", "search_text",
                        "code_context", "unity_asset_report",
                    ), read_mode))
                    modes.update(run_tests=status["run_tests"], start_job=status["run_tests"],
                                 job_status=status["run_tests"])
                    if self.activity_log_path is None:
                        modes.update(activity_logs="disabled", activity_stats="disabled")
                else:
                    modes.update(dict.fromkeys(self._extensions.get(topic, ()), status["writes"]))
                    if topic == "unity":
                        modes.pop("review_ui", None)
                    else:
                        modes["to_unity"] = status["blender_to_unity"]
            elif topic == "diag" and self.dry_run:
                modes.update(request_folder_access="disabled", revoke_folder_access="disabled")
            return _visible(topic, addressed=True, restricted=restricted), modes

        hints_left = 3

        def _hint_call(exc, target, scopes, callee=None, argc=0, keywords=()):
            # Never re-evaluate an expression, user alias, argument or callback on failure.
            nonlocal hints_left
            if not hints_left or self.workspace is None or len(self.projects) != 1:
                return

            def bound(name):
                return next((f.variables[name] for f in reversed(scopes) if name in f.variables), None)

            if isinstance(target, ast.Name) and type(exc) in (NameError, TypeError):
                topic, key = "files", target.id
            elif (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                  and type(exc) in (AttributeError, TypeError)):
                topic, key = target.value.id, target.attr
                if topic not in ("unity", "blender") or topic not in self.namespaces:
                    return
                if bound(topic) is not self.namespaces[topic]:
                    return
            else:
                return
            hints_left -= 1
            try:
                from api_discovery import call_hint
                members, modes = _help_scope(topic)
                eligible = {k: fn for k, fn in members.items() if modes.get(k) in ("read", "write")
                            and (topic != "files" or bound(k) is fn)}
                hint = call_hint(topic, key, eligible, callee=callee, argc=argc, keywords=keywords)
            except Exception:
                return  # Optional diagnostics must not mask the original exception.
            if hint:
                exc.args = (f"{exc}. {hint}",)

        self._hint_call = _hint_call

        def api_help(topic: str = "files", *, name: str = "", query: str = "",
                     detail: str = "signature", limit: int = 8, offset: int | None = None) -> str | dict:
            if topic not in help_topics:
                raise ValueError("Available api_help topics: " + ", ".join(help_topics))
            if ((name, query, detail, offset) != ("", "", "signature", None)
                    or type(limit) is not int or limit != 8):
                members, modes = _help_scope(topic)
                result = addressed_help(
                    topic, members, name=name, query=query, detail=detail, offset=offset,
                    limit=limit, aliases=self._help_aliases, availability=modes,
                    project_required=self.workspace is None and topic in ("files", "unity", "blender"),
                )
                self._charge_memory(len(_json.dumps(result, ensure_ascii=False)) * 4)
                return result
            if topic not in help_cache:
                prefix = "" if topic == "files" else topic + "."
                lines = []
                for key, func in _visible(topic).items():
                    params = inspect.signature(func).parameters.values()
                    # Keep no-option discovery byte-compatible with pre-C01 help.
                    args = ", ".join(str(p.replace(annotation=inspect.Parameter.empty)) for p in params
                                     if (key not in ("api_help", "available_apis", "audit_ui")
                                         or p.kind != p.KEYWORD_ONLY)
                                     and not (p.name == "verify_content" and key in (
                                         "unity_resolve_guid", "unity_resolve_guids", "unity_find_refs", "unity_missing_refs",
                                     ))
                                     and not (p.name == "verify_paths" and key in (
                                         "unity_resolve_guid", "unity_resolve_guids", "resolve_guid", "resolve_guids",
                                     ))
                                     and not (key in ("read_symbol", "code_context")
                                              and p.name in ("at_line", "if_match")))
                    lines.append(f"{prefix}{key}({args})")
                help_cache[topic] = "\n".join(lines)
            return self._charge_string(help_cache[topic])

        def available_apis(*, effective: bool = False, project: str = "", compact: bool = False) -> dict[str, Any]:
            """Describe bindings and modes without probing editor connectivity."""
            if not isinstance(effective, bool) or not isinstance(project, str):
                raise ValueError("effective must be a bool and project must be a string.")
            if not isinstance(compact, bool):
                raise ValueError("compact must be a bool.")
            if project and not effective:
                raise ValueError("Use effective=True for a project-specific report.")
            if compact and not effective:
                raise ValueError("Use effective=True for compact discovery.")
            configured = _flags()
            if not compact:
                configured.update({
                    "diag": self.diagnostics is not None,
                    "activity_logs": self.activity_log_path is not None,
                    "activity_stats": self.activity_log_path is not None,
                    "notify_done": self.notify_callback is not None,
                    "search_backend": search_backend_info(),
                    "csharp_parser": csharp_parser_info(),
                    "unity_index": unity_index_backend_info(),
                    "limits": {
                        "code_limit": CODE_LIMIT,
                        "max_output_chars": MAX_OUTPUT_CHARS,
                        "max_stdout_chars": MAX_STDOUT_CHARS,
                        "max_io_calls": MAX_IO_CALLS,
                        "max_read_bytes": MAX_READ_BYTES,
                        "max_search_bytes": MAX_SEARCH_BYTES,
                        "max_unity_calls": self.unity.max_calls if self.unity is not None else MAX_UNITY_CALLS,
                        "max_blender_calls": self.blender.max_calls if self.blender is not None else MAX_BLENDER_CALLS,
                        "max_steps": MAX_STEPS,
                    },
                })
            if self.session_read_only:
                configured["session_access"] = SESSION_ACCESS
            if not effective:
                return configured
            report = _report(configured, project, {} if compact else {
                "max_ast_nodes": MAX_AST_NODES, "max_alloc_bytes": MAX_ALLOC_BYTES,
                "max_write_ops": self.max_write_ops, "max_diag_calls": self.max_diag_calls,
                "default_code_timeout": DEFAULT_CODE_TIMEOUT, "max_code_timeout": MAX_CODE_TIMEOUT,
                "read_text_max_chars": MAX_STRING_LEN, "read_file_max_lines": 600,
                "read_file_chars": READ_LIMIT, "read_file_min_output_chars": MIN_WINDOW_CHARS,
                "read_file_max_output_chars": MAX_WINDOW_CHARS,
                "read_windows_max_ranges": MAX_READ_WINDOWS, "read_windows_max_output_chars": MAX_WINDOW_CHARS,
            })
            if self.session_read_only:
                report["session_access"] = SESSION_ACCESS
            # Names only: bindings are not an assertion of editor support, connectivity or permission.
            report["extensions"] = {}
            for topic, keys in self._extensions.items():
                visible = _visible(topic, addressed=True, restricted=report["effective"]["writes"] != "write")
                if names := sorted(keys & visible.keys()):
                    report["extensions"][topic] = names
            if compact:
                del report["configured"]
                del report["limits"]
                report["api_help"] = configured["api_help"]
            report.update(product_identity(self.running_build))
            self._charge_memory(len(_json.dumps(report, ensure_ascii=False)) * 4)
            return report

        def activity_logs(
            limit: int = 100,
            after_id: int = 0,
            status: str = "",
            tool: str = "",
            category: str = "",
            include_code: bool = False,
            *,
            order: str = "tail",
            before_id: int | None = None,
            high_water: int | None = None,
            include_preview: bool | None = None,
            snapshot: str | None = None,
        ) -> dict[str, Any]:
            return self._run_activity_logs(
                limit=limit,
                after_id=after_id,
                status=status,
                tool=tool,
                category=category,
                include_code=include_code,
                order=order,
                before_id=before_id,
                high_water=high_water,
                include_preview=include_preview,
                snapshot=snapshot,
            )

        def activity_stats(
            last_n: int = 1000,
            since_hours: float | None = None,
            session_id: str = "",
            project: str = "",
            build: str = "all",
            *,
            metrics_version: int | None = None,
            origin: str = "all",
        ) -> dict[str, Any]:
            return self._run_activity_stats(
                last_n=last_n,
                since_hours=since_hours,
                session_id=session_id,
                project=project,
                build=build,
                metrics_version=metrics_version,
                origin=origin,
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
                self._check_deadline()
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
            "code_context": code_context,
            "project_map": project_map,
            "check_syntax": check_syntax,
            "unity_resolve_guid": unity_resolve_guid,
            "unity_resolve_guids": unity_resolve_guids,
            "unity_find_refs": unity_find_refs,
            "unity_missing_refs": unity_missing_refs,
            "available_apis": available_apis,
            "api_help": api_help,
            "activity_logs": activity_logs,
            "activity_stats": activity_stats,
            "notify_done": notify_done,
        }
        # The pages are already JSON-safe and carry cursor provenance by object
        # identity. The general extension wrapper copies returned dictionaries.
        api["read_windows"] = read_windows
        self._extensions.setdefault("files", set()).add("read_windows")
        self._install_api("files", api, {"unity_asset_report": unity_asset_report})
        if self.allow_writes and self.job_callback and not self.dry_run:
            # Preserve the legacy four-argument callback. Never retry a callback
            # after a TypeError: it may already have started a job.
            try:
                callback_params = inspect.signature(self.job_callback).parameters
            except (TypeError, ValueError):
                callback_params = {}

            def _job(project, kind, filters, job_id, *, wait_ms=0):
                ws = self._resolve_workspace(project)
                if not self._is_workspace_writable(ws):
                    raise WorkspaceError("Jobs need a writable project.")
                self._consume_io()
                self._record_target("tests" if kind == "tests" else "check", "job:" + (kind or "status"))
                self._check_deadline()
                options = {"deadline": self.deadline} if "deadline" in callback_params else {}
                if wait_ms:
                    options["wait_ms"] = wait_ms
                reply = self.job_callback(ws.root, kind, filters, job_id, **options)
                self._charge_memory(len(_json.dumps(reply)) * 2)
                return _copy.deepcopy(reply)

            def start_job(kind, filters=None, project=""):
                return _job(project, kind, filters, None)

            def job_status(job_id, project="", *, wait_ms=0):
                if not isinstance(job_id, str) or not job_id:
                    raise ValueError("Expected a job id.")
                validate_wait_ms(wait_ms)
                return _job(project, None, None, job_id, wait_ms=wait_ms)

            api.update(start_job=start_job, job_status=job_status)

        file_edits = {}
        if self.allow_writes:
            def replace_text(path: str, sha256: str, old_text: str, new_text: str,
                             dry_run: bool = False, project: str = "", include_diff: bool = False,
                             near_line: int | None = None) -> dict[str, Any]:
                return self._run_replace_text(
                    self._resolve_workspace(project, path=path),
                    path, sha256, old_text, new_text, dry_run,
                    include_diff=include_diff, near_line=near_line,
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
                            project: str = "", create_parents: bool = True) -> dict[str, Any]:
                return self._run_create_file(
                    self._resolve_workspace(project, path=path, allow_parent_match=True),
                    path,
                    text,
                    dry_run,
                    create_parents=create_parents,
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

            def delete_file(path: str, dry_run: bool = False, project: str = "") -> dict[str, Any]:
                return self._run_delete_file(
                    self._resolve_workspace(project, path=path), path, dry_run
                )

            def run_tests(
                filters: Any = None,
                project: str = "",
                timeout: float = 90.0,
                parallel: bool = True,
            ) -> dict[str, Any]:
                ws = self._resolve_workspace(project, path="run_tests.py")
                return self._run_tests(ws, filters=filters, timeout=timeout, parallel=parallel)

            file_edits = {
                "replace_text": replace_text,
                "batch_replace": batch_replace,
                "replace_lines": replace_lines,
                "create_file": create_file,
                "create_directory": create_directory,
                "move_file": move_file,
                "delete_file": delete_file,
            }
            api.update(file_edits, run_tests=run_tests)
        if self.session_read_only:
            # Apply the same allowlist to executable names and the help closure.
            api = {name: value for name, value in api.items() if name in READ_ONLY_CODE_FUNCTIONS}
        return api

    def _consume_io_bytes(self, byte_count: int) -> None:
        self.read_bytes += byte_count
        if self.read_bytes > MAX_READ_BYTES:
            raise outcomes.tag_failure(SandboxError(f"Query exceeded maximum read budget ({MAX_READ_BYTES // (1024 * 1024)} MiB)."), "LIMIT_EXCEEDED")

    def _consume_unity_call(self) -> float:
        self._check_deadline()
        assert self.unity is not None
        self.unity_calls += 1
        if self.unity_calls > self.unity.max_calls:
            raise outcomes.tag_failure(SandboxError(f"Script exceeded maximum Unity MCP calls ({self.unity.max_calls})."), "LIMIT_EXCEEDED")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise SandboxError("Execution timed out.")
        return remaining

    def _charge_unity_payload(self, payload: Any, *, count_io: bool = True,
                              attached_images: int | None = None) -> Any:
        encoded = _json.dumps(payload, ensure_ascii=False)
        byte_size = len(encoded.encode("utf-8"))
        if count_io:
            self._consume_io_bytes(byte_size)
        self._charge_memory(byte_size)
        # Charge the original bytes. Only summarize known bridge media envelopes;
        # never scan arbitrary structured_content or the user's script result.
        if outcomes.active() is None or not isinstance(payload, dict):
            return payload

        def omit(block, field, reason):
            item = dict(block)
            item["base64_length"] = len(item.pop(field))
            item[field + "_omitted"] = True
            item["omission_reason"] = reason
            return item

        def resource(item):
            if isinstance(item, dict) and isinstance(item.get("blob"), str):
                return omit(item, "blob", "binary_not_in_json")
            return item

        if isinstance(payload.get("contents"), list):
            payload = {**payload, "contents": [resource(item) for item in payload["contents"]]}
        if isinstance(payload.get("content"), list):
            summary = []
            for block in payload["content"]:
                if isinstance(block, dict):
                    kind = block.get("type")
                    if kind in ("image", "audio") and isinstance(block.get("data"), str):
                        reason = "binary_not_in_json"
                        if kind == "image" and attached_images is not None and block["data"]:
                            reason = "attachment" if attached_images else "attachment_limit"
                            attached_images = max(0, attached_images - 1)
                        block = omit(block, "data", reason)
                    elif kind == "resource" and "resource" in block:
                        block = {**block, "resource": resource(block["resource"])}
                summary.append(block)
            payload = {**payload, "content": summary}
        return payload

    def _build_unity_api(self, unity: UnityCodeBindings) -> tuple[_SafeNamespace, dict[str, Any]]:
        # Keep ordinary project queries usable without the optional Unity MCP SDK.
        from unity_bridge import unconfirmed_mutation_result
        from unity_batch_outcome import UnityItemOutcome, decode_native_batch, normalize_unity_item

        list_tools_cache: dict[tuple[str, bool], dict[str, Any]] = {}
        resource_cache: dict[tuple[str, bool], dict[str, Any]] = {}
        edit_mode_cache: list[dict[str, Any] | None] = [None]
        batch_execute_supported: list[bool | None] = [None]

        def _project_read_only(ws):
            # Legacy run_unity_code disables file writes independently of editor access.
            return self.registry is not None and self.registry.is_read_only(ws)

        def _get_edit_mode_cached(ws):
            # Shared invalidation and TTL always take priority over a local hint.
            getter = unity.get_edit_mode_cache
            cached = getter() if callable(getter) else edit_mode_cache[0]
            if not isinstance(cached, dict) or cached.get("workspace_root") != str(ws.root):
                return None
            if not callable(getter) and time.monotonic() >= cached["expires_at"]:
                return None
            return cached

        def _set_edit_mode_cached(ws, scene_name):
            edit_mode_cache[0] = {
                "active_scene": scene_name, "workspace_root": str(ws.root),
                "expires_at": time.monotonic() + 10.0,
            }
            setter = unity.set_edit_mode_cache
            if callable(setter) and "workspace_root" in inspect.signature(setter).parameters:
                setter(scene_name, workspace_root=str(ws.root))

        def _invalidate_edit_mode_cached() -> None:
            edit_mode_cache[0] = None
            invalidator = unity.invalidate_edit_mode_cache
            if callable(invalidator):
                invalidator()

        def _record_dispatch_failure(exc: Exception, *, readonly: bool, native: bool = False) -> str:
            # Accept only trusted adapter metadata, never an upstream message or C# result field.
            code = getattr(exc, "code", None)
            dispatched = getattr(exc, "dispatched", None)
            if code == "UNITY_NOT_DISPATCHED" and dispatched is False:
                message, retry = "Unity command was not sent.", "after_fix"
            elif readonly and code == "UNITY_RETRY_EXHAUSTED":
                message, retry = "Unity read did not recover in budget.", "safe_read"
            elif not readonly and (native or code != "UNITY_OPERATION_FAILED"):
                code = "UNITY_OUTCOME_UNKNOWN"
                message, retry = "The edit may have run. Inspect the scene before retrying.", "inspect_first"
                resource_cache.clear()
                list_tools_cache.clear()
                batch_execute_supported[0] = None
                _invalidate_edit_mode_cached()
                # Sequential callers must stop even if stop_on_error=False.
                exc.code, exc.retry = code, retry
                # Upstream error text can include command data; don't log or return it as unknown.
                prefix = "Execution timed out. " if isinstance(exc, SandboxError) and str(exc) == "Execution timed out." else ""
                exc.args = (prefix + message,)
            else:
                return "Unity MCP call failed."
            unknown = code == "UNITY_OUTCOME_UNKNOWN"
            outcomes.record(
                "unity", state="unknown" if unknown else "failed", effect="unknown" if unknown else "none",
                issue=outcomes.Issue(code, "dispatch", "error", retry, message, dispatched=dispatched),
            )
            return message

        def _missing_batch_result(readonly: bool, code: str = "UNITY_BATCH_RESULT_MISSING") -> None:
            message = "Unity batch returned incomplete or invalid command results."
            if not readonly:
                message += " Edits may have run. Inspect the scene before retrying."
            exc = unity.error_type(message)
            exc.dispatched = True
            if readonly:
                exc.code = code
                outcomes.record("unity", state="failed", issue=outcomes.Issue(
                    exc.code, "receive", "error", "safe_read", message, dispatched=True,
                ))
            else:
                _record_dispatch_failure(exc, readonly=False, native=True)
            self._record_unity_error("batch_execute", "bridge_error", message)
            raise exc

        def read_unity_adapter(fn, *args):
            try:
                return fn(*args)
            except unity.error_type as exc:
                outcomes.tag_unity_read_failure(exc)
                raise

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
                raw_data = read_unity_adapter(unity.list_tools, search, include_schema, remaining, refresh)
            if refresh:
                list_tools_cache.clear()
                batch_execute_supported[0] = None
            data = self._charge_unity_payload(raw_data)
            list_tools_cache[cache_key] = _copy.deepcopy(data)
            return data

        def list_resources() -> dict[str, Any]:
            remaining = self._consume_unity_call()
            with self._measure("unity", "unity:list_resources"):
                raw_data = read_unity_adapter(unity.list_resources, remaining)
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
                raw_data = read_unity_adapter(unity.read_resource, uri, include_binary, remaining)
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
            return _dispatch_tool(name, arguments, timeout, include_binary)

        def _dispatch_tool(name, arguments=None, timeout=None, include_binary=False, *,
                           guard=None, batch_item=False, pose=None, batch_views=()):
            if unity.read_only or unity.call_tool is None:
                raise outcomes.tag_failure(
                    SandboxError("unity.call_tool is disabled in read-only mode."),
                    "ACCESS_DENIED_BEFORE_DISPATCH" if unity.read_only else None,
                )
            if self.dry_run:
                raise outcomes.tag_failure(
                    SandboxError("unity.call_tool is disabled when dry_run=True."), "DRY_RUN_UNSUPPORTED",
                )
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
            is_readonly_call = classify_dispatch(tool_label, clean_args).replay_safe
            with self._measure("unity", f"unity:{tool_label}"):
                try:
                    options = {"confirm_edit": guard} if guard is not None else {}
                    if batch_views:
                        options["batch_views"] = batch_views
                    if pose is not None and unity.capture_frames:
                        options["capture_pose"] = pose  # local binding only, not sent to the editor
                    data = unity.call_tool(name, clean_args, per_call_timeout, include_binary, remaining, **options)
                except (_EditBlocked, _AlreadyEditing):
                    raise
                except (unity.error_type, SandboxError) as exc:
                    if (guard is not None and getattr(exc, "code", None) == "UNITY_CONTEXT_MISMATCH"
                            and getattr(exc, "dispatched", None) is False):
                        raise _EditBlocked("UNITY_CONTEXT_MISMATCH") from exc
                    # Capture only the category before sanitization, never the upstream text.
                    prior = getattr(exc, "code", None)
                    is_error = prior == "UNITY_OPERATION_FAILED" or (
                        prior is None and "iserror" in str(exc).casefold()
                    )
                    message = _record_dispatch_failure(exc, readonly=is_readonly_call)
                    self._record_unity_error(tool_label, "is_error" if is_error else "bridge_error", message)
                    raise
                finally:
                    if not is_readonly_call:
                        resource_cache.clear()
                    if _invalidates_edit_mode_cache(tool_label, clean_args):
                        _invalidate_edit_mode_cached()
            logical_err = None if batch_item else _detect_unity_logical_error(tool_label, data)
            if logical_err is not None:
                self._record_unity_error(logical_err["tool"], logical_err["kind"], logical_err["message"])
            attached = None
            if include_binary and tool_label in {"manage_camera", "manage_scene"}:
                before = len(self._unity_images)
                for block in data.get("content") or ():
                    if len(self._unity_images) + self._projection_slots >= 6:
                        break
                    if isinstance(block, dict) and block.get("type") == "image" and block.get("data"):
                        self._unity_images.append(dict(block))
                attached = len(self._unity_images) - before
            return self._charge_unity_payload(data, attached_images=attached)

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
                    supported = checker(remaining)
                if not isinstance(supported, bool):
                    raise ValueError("Invalid capability response.")
            except SandboxError:
                raise
            except Exception as cause:
                # A failed probe is not proof that native batching is unavailable.
                exc = unity.error_type("Unity batch capability check failed. No commands were sent.")
                exc.code, exc.dispatched = "UNITY_NOT_DISPATCHED", False
                _record_dispatch_failure(exc, readonly=True)
                raise exc from cause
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

        def _issue_count() -> int:
            # U01 can return the last read payload with an exhaustion issue already recorded.
            active = outcomes.active()
            if active is None:
                return 0
            report = active.finish()
            return sum(issue["code"] in ("UNITY_RETRY_EXHAUSTED", "UNITY_NOT_DISPATCHED")
                       for issue in report["issues"]) + report.get("issues_omitted", 0)

        def _receive_batch_items(specs, values, results, *, native, stop_on_error, reported=False,
                                 aggregate_failed=False):
            """One verdict per reply. Inspect all submitted siblings before stopping a native batch."""
            extended = outcomes.active() is not None
            first_failure = None
            confirmed_refusal = False
            unknown = False
            for pos, item in enumerate(specs):
                self._tick()
                name, idx, readonly = item["name"], item["index"], item["readonly"]
                raw = values[pos] if pos < len(values) else None
                if isinstance(raw, Exception):
                    # Sequential dispatch errors have already reached telemetry through call_tool.
                    code = getattr(raw, "code", None)
                    refusal = code == "UNITY_OPERATION_FAILED"
                    if not refusal and code not in ("UNITY_NOT_DISPATCHED", "UNITY_RETRY_EXHAUSTED"):
                        code = "UNITY_BATCH_RESULT_INVALID" if readonly else "UNITY_OUTCOME_UNKNOWN"
                    fact = UnityItemOutcome(idx, name, False if refusal else None,
                                            getattr(raw, "dispatched", None), readonly, code,
                                            transport_ok=refusal)
                elif reported:
                    fact = UnityItemOutcome(idx, name, None, True, readonly, "UNITY_RETRY_EXHAUSTED")
                else:
                    fact = normalize_unity_item(
                        idx, name, raw, native=native, as_json=item["as_json"], readonly=readonly,
                        detect=_detect_unity_logical_error, unconfirmed=unconfirmed_mutation_result,
                    )
                if fact.operation_ok is True:
                    try:
                        if native:
                            result = _format_batch_subresult(name, raw["result"], item["as_json"])
                        else:
                            result = _extract_json_payload(name, raw) if item["as_json"] else raw
                    except SandboxError:
                        raise
                    except (TypeError, ValueError, RecursionError):
                        fact = UnityItemOutcome(idx, name, None, True, readonly,
                                                "UNITY_BATCH_RESULT_INVALID" if readonly else "UNITY_OUTCOME_UNKNOWN")
                if fact.code == "UNITY_OUTCOME_UNKNOWN":
                    unknown = True
                    continue
                row = fact.fields(extended=extended)
                if row["ok"]:
                    row["result"] = result
                    if item["edit"]:
                        outcomes.record("unity.batch", effect="applied")
                else:
                    confirmed_refusal |= fact.operation_ok is False
                    message = (f"Unity batch command #{idx} failed." if fact.operation_ok is False else
                               f"Unity batch command #{idx} did not return a complete result.")
                    if not isinstance(raw, Exception):
                        self._record_unity_error(name, fact.kind or "bridge_error", message)
                    if not reported:
                        outcomes.record("unity.batch", state="failed", issue=outcomes.Issue(
                            fact.code, "receive", "error", "safe_read" if readonly else "after_fix",
                            message, dispatched=fact.dispatched,
                        ))
                    # Only the legacy API historically returned upstream refusal text.
                    row["error"] = message
                    if not extended and isinstance(raw, Exception):
                        row["error"] = str(raw)
                    elif not extended and native and fact.operation_ok is False:
                        row["error"] = str(raw.get("error") or raw.get("message") or message)
                    if first_failure is None:
                        first_failure = unity.error_type(message)
                        first_failure.code = fact.code
                        first_failure.dispatched = fact.dispatched
                results.append(row)

            if unknown:
                _missing_batch_result(False)
            if aggregate_failed and not confirmed_refusal:
                _missing_batch_result(all(item["readonly"] for item in specs), "UNITY_BATCH_RESULT_INVALID")
            if first_failure is not None and stop_on_error:
                if any(row["ok"] for row in results):
                    outcomes.record("unity.batch", state="partial")
                raise first_failure

        def _run_batch_sequential(parsed_specs, results, *, stop_on_error: bool, batch_views=()) -> None:
            for item in parsed_specs:
                self._tick()
                before = _issue_count()
                try:
                    raw = _dispatch_tool(
                        item["name"], item["args"], item["timeout"],
                        item["include_binary"] and not item["as_json"], batch_item=True, batch_views=batch_views,
                    )
                except SandboxError:
                    raise
                except (unity.error_type, ValueError) as exc:
                    if getattr(exc, "code", None) == "UNITY_OUTCOME_UNKNOWN":
                        raise
                    raw = exc
                _receive_batch_items([item], [raw], results, native=False,
                                     stop_on_error=stop_on_error, reported=_issue_count() > before)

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
                raise outcomes.tag_failure(
                    SandboxError("unity.call_tool is disabled in read-only mode."),
                    "ACCESS_DENIED_BEFORE_DISPATCH" if unity.read_only else None,
                )
            if self.dry_run:
                raise outcomes.tag_failure(
                    SandboxError("unity.call_tool is disabled when dry_run=True."), "DRY_RUN_UNSUPPORTED",
                )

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
                    "readonly": classify_dispatch(tool_name.strip(), clean_args).replay_safe,
                    # A replay guard is not proof of an edit (e.g. refresh or an editor command).
                    "edit": (tool_name.strip() in ("manage_gameobject", "manage_components", "manage_asset")
                             and clean_args.get("action") in ("create", "modify", "delete", "duplicate",
                                                            "add", "remove", "set_property", "move")),
                })

            # Private visual metadata only. Never pass this to the editor, change
            # dispatch policy, or capture before the responsible item is admitted.
            batch_views = unity.visual_batch(parsed_specs) if unity.visual_batch else ()
            eligible_native = (
                len(parsed_specs) >= 2
                and all(
                    not item["include_binary"] and item["name"] != "batch_execute"
                    for item in parsed_specs
                )
                and _can_use_batch_execute()
            )
            results: list[dict[str, Any]] = []
            for start in range(0, len(parsed_specs), _UNITY_BATCH_CHUNK_SIZE):
                chunk = parsed_specs[start:start + _UNITY_BATCH_CHUNK_SIZE]
                if not eligible_native or len(chunk) == 1:
                    _run_batch_sequential(chunk, results, stop_on_error=stop_on_error, batch_views=batch_views)
                    continue
                commands = [{"tool": item["name"], "params": item["args"]} for item in chunk]
                chunk_readonly = classify_dispatch("batch_execute", {"commands": commands}).replay_safe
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
                before = _issue_count()
                try:
                    with self._measure("unity", "unity:batch_execute"):
                        raw_data = unity.call_tool("batch_execute", batch_args, chunk_timeout, False, remaining,
                                                   **({"batch_views": batch_views} if batch_views else {}))
                except (unity.error_type, SandboxError) as exc:
                    if (getattr(exc, "code", None) == "UNITY_NOT_DISPATCHED"
                            and getattr(exc, "dispatched", None) is False
                            and getattr(exc, "retry", None) in (None, "fallback")):
                        batch_execute_supported[0] = False
                        _run_batch_sequential(parsed_specs[start:], results, stop_on_error=stop_on_error,
                                              batch_views=batch_views)
                        break
                    message = _record_dispatch_failure(exc, readonly=chunk_readonly, native=True)
                    self._record_unity_error("batch_execute", "bridge_error", message)
                    if chunk_readonly and outcomes.active() is not None and _issue_count() == before:
                        outcomes.record("unity.batch", state="failed", issue=outcomes.Issue(
                            "UNITY_OPERATION_FAILED", "dispatch", "error", "safe_read", message, dispatched=True,
                        ))
                    if outcomes.active() is not None:
                        exc.args = (message,)
                    raise
                finally:
                    if not chunk_readonly:
                        resource_cache.clear()
                    _invalidate_edit_mode_cached()

                charged_data = self._charge_unity_payload(raw_data)
                reported = _issue_count() > before
                if reported:  # The bridge already reported exhausted read retries.
                    exc = unity.error_type("Unity batch read did not recover in budget.")
                    exc.code, exc.dispatched = "UNITY_RETRY_EXHAUSTED", True
                    self._record_unity_error("batch_execute", "bridge_error", str(exc))
                    raise exc
                try:
                    batch_items, aggregate_failed, parsed_bytes = decode_native_batch(
                        charged_data, unconfirmed=unconfirmed_mutation_result,
                    )
                    if parsed_bytes:
                        self._charge_memory(parsed_bytes)
                    batch_items = _to_json_safe(batch_items)
                except SandboxError:
                    raise
                except (TypeError, ValueError, RecursionError):
                    _missing_batch_result(chunk_readonly, "UNITY_BATCH_RESULT_INVALID")
                if batch_items is None:
                    _missing_batch_result(chunk_readonly)
                if len(batch_items) > len(chunk):
                    _missing_batch_result(chunk_readonly, "UNITY_BATCH_RESULT_INVALID")
                _receive_batch_items(chunk, batch_items, results, native=True, stop_on_error=stop_on_error,
                                     aggregate_failed=aggregate_failed)
            if any(row["ok"] for row in results) and not all(row["ok"] for row in results):
                outcomes.record("unity.batch", state="partial")
            self._charge_slots(len(results), per_slot=64)
            return results

        class _EditBlocked(Exception):
            """Internal guard failure. Never exposed as an executable sandbox name."""

        class _AlreadyEditing(Exception):
            """A fresh observation made the planned stop unnecessary."""

        def _blocked_status(code, *, was_playing, stop_requested, polls):
            _invalidate_edit_mode_cached()
            resource_cache.clear()
            message = (
                f"{code}: Edit mode not confirmed. body_dispatched=false; "
                f"stop_requested={str(stop_requested).lower()}. Inspect the editor before retrying."
            )
            outcomes.record("unity.ensure_edit_mode", state="failed", issue=outcomes.Issue(
                code, "preflight", "error", "inspect_first", message, dispatched=False,
            ))
            return {
                "success": False, "code": code, "message": message, "in_edit_mode": False,
                "was_playing": was_playing, "stopped": False, "active_scene": None, "polls": polls,
                "stop_requested": stop_requested, "body_dispatched": False,
            }

        def _fresh_editor_resource(uri, deadline):
            # Use the same call/byte counters as public reads. Do not extend a poll
            # to the entire script budget if a shorter local wait was requested.
            outer = self.deadline
            self.deadline = min(outer, deadline)
            try:
                self._check_deadline()
                raw = read_resource(uri, refresh=True)
                # A truncated resource can still begin with valid JSON. Do not
                # discard the bridge envelope before checking this evidence.
                if any(not isinstance(part, dict) or part.get("truncated", False) is not False
                       or part.get("structured_truncated", False) is not False
                       for part in (raw, *raw.get("contents", ()))):
                    raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN")
                value = _parse_resource_json(uri, raw)
                self._check_deadline()
                return value
            except SandboxError:
                if time.monotonic() >= self.deadline:
                    raise _EditBlocked("UNITY_EDIT_MODE_TIMEOUT") from None
                raise
            except (unity.error_type, ValueError, TypeError, AttributeError, OSError):
                raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN") from None
            finally:
                self.deadline = outer

        def _editor_state(deadline):
            observed = time.monotonic()
            raw = _fresh_editor_resource("mcpforunity://editor/state", deadline)
            state = parse_editor_state(raw, now=observed)
            if not state.current(now=time.monotonic(), max_age=10.0):
                raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN")
            return state

        def _editor_identity(ws, deadline):
            raw = _fresh_editor_resource("mcpforunity://project/info", deadline)
            identity = parse_project_identity(raw, ws)
            if identity is None:
                raise _EditBlocked("UNITY_CONTEXT_MISMATCH")
            return identity

        def _prepare_edit_mode(wait_seconds, refresh, include_scene, *, for_body):
            ws = self._resolve_workspace()
            if not for_body and not refresh and ws.active_scope().is_empty:
                cached = _get_edit_mode_cached(ws)
                if cached is not None and (not include_scene or cached.get("active_scene")):
                    return {
                        "in_edit_mode": True, "was_playing": False, "stopped": False,
                        "cached": True, "active_scene": cached["active_scene"],
                    }, None

            was_playing, stop_requested, polls = False, False, 0
            # wait_seconds bounds the transition, not the initial observation.
            try:
                first = state = _editor_state(self.deadline)
                was_playing = first.mode == "play"
                if not first.stable_edit and (
                    unity.read_only or unity.call_tool is None or self.dry_run or _project_read_only(ws)
                ):
                    raise SandboxError("unity.ensure_edit_mode cannot stop Play Mode in read-only or dry-run mode.")
                if not first.stable_edit and not wait_seconds:
                    raise _EditBlocked("UNITY_EDIT_MODE_TIMEOUT")
                deadline = min(self.deadline, time.monotonic() + wait_seconds) if not first.stable_edit else self.deadline
                identity = None
                if for_body or not first.stable_edit or first.project_root or not ws.active_scope().is_empty:
                    identity = _editor_identity(ws, deadline)
                    if not first.current(now=time.monotonic(), max_age=10.0):
                        raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN")
                    if not matches_editor_context(ws, identity, first):
                        raise _EditBlocked("UNITY_CONTEXT_MISMATCH")

                def confirm_context(limit):
                    # Always observe again after before_call, even for a stop. A
                    # capture, permission change or editor switch can invalidate
                    # the earlier observation. Only local checks run in the queue.
                    fresh_identity = _editor_identity(ws, limit)
                    live = _editor_state(limit)

                    def permitted():
                        return not _project_read_only(ws) and matches_editor_context(
                            ws, identity, live, previous=first,
                        )

                    if fresh_identity != identity or not permitted():
                        raise _EditBlocked("UNITY_CONTEXT_MISMATCH")
                    return live, permitted

                def confirm_stop(limit):
                    nonlocal state
                    state, permitted = confirm_context(limit)
                    if state.stable_edit:
                        raise _AlreadyEditing()
                    if state.mode != "play" or state.changing:
                        raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN")
                    return state.observed_at, permitted

                while not state.stable_edit:
                    _invalidate_edit_mode_cached()
                    if time.monotonic() >= deadline:
                        raise _EditBlocked("UNITY_EDIT_MODE_TIMEOUT")
                    if state.mode == "play" and not state.changing and not stop_requested:
                        # U01 handles an uncertain stop. Never interpret "accepted"
                        # as proof, and never use a second stop as a status probe.
                        outer = self.deadline
                        self.deadline = min(outer, deadline)
                        try:
                            reply = _dispatch_tool("manage_editor", {"action": "stop"}, guard=confirm_stop)
                            stop_requested = True
                            stopped = _extract_json_payload("manage_editor", reply)
                        except _AlreadyEditing:
                            break
                        except ValueError:
                            raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN") from None
                        finally:
                            self.deadline = outer
                        if not isinstance(stopped, dict) or stopped.get("success") is not True:
                            raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN")
                    elif polls:
                        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
                    polls += 1
                    state = _editor_state(deadline)
                    if not matches_editor_context(ws, identity, state, previous=first):
                        raise _EditBlocked("UNITY_CONTEXT_MISMATCH")

                _set_edit_mode_cached(ws, state.scene)
                result = dict(in_edit_mode=True, was_playing=was_playing,
                              stopped=stop_requested, active_scene=state.scene)
                if polls:
                    result["polls"] = polls

                def confirm(deadline):
                    live, permitted = confirm_context(deadline)
                    if not live.stable_edit:
                        raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN")
                    return live.observed_at, permitted

                return result, confirm if for_body else None
            except _EditBlocked as blocked:
                return _blocked_status(str(blocked), was_playing=was_playing,
                                       stop_requested=stop_requested, polls=polls), None

        def ensure_edit_mode(
            wait_seconds: float = 5.0,
            refresh: bool = False,
            include_scene: bool = False,
        ) -> dict[str, Any]:
            if (
                not isinstance(wait_seconds, (int, float))
                or isinstance(wait_seconds, bool)
                or not 0.0 <= float(wait_seconds) <= 30.0
            ):
                raise ValueError("wait_seconds must be a number between 0.0 and 30.0.")
            if not isinstance(refresh, bool):
                raise TypeError("refresh must be a bool.")
            if not isinstance(include_scene, bool):
                raise TypeError("include_scene must be a bool.")
            return _prepare_edit_mode(float(wait_seconds), refresh, include_scene, for_body=False)[0]

        def _console_args(types, count, filter_text=None, include_stacktrace=False, format=None):
            if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 200:
                raise ValueError("count must be an integer between 1 and 200.")
            if not isinstance(include_stacktrace, bool):
                raise TypeError("include_stacktrace must be a bool.")
            args: dict[str, Any] = {"action": "get", "count": str(count)}
            if format is not None:
                if not isinstance(format, str) or format.strip().casefold() not in ("plain", "detailed", "json"):
                    raise ValueError("format must be one of: 'plain', 'detailed', 'json', or None.")
                args["format"] = format.strip().casefold()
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
            return args

        def _read_unique(args, *, guard=None):
            try:
                raw = _dispatch_tool("read_console", args, guard=guard)
                fact = normalize_unity_item(
                    0, "read_console", raw, native=False, as_json=True, readonly=True,
                    detect=_detect_unity_logical_error, unconfirmed=unconfirmed_mutation_result,
                )
                value = _extract_json_payload("read_console", raw) if fact.operation_ok is True else None
            except SandboxError:
                raise
            except (unity.error_type, ValueError, TypeError, OSError):
                if guard is None:
                    raise
                value = None
            sample = parse_console(value, limit=int(args["count"]))
            raw_entries = sample.entries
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
                    if args.get("include_stacktrace") and stack:
                        entry["stacktrace"] = stack
                    grouped[key] = entry
                else:
                    bucket["count"] += 1

            entries_list = list(grouped.values())
            self._charge_slots(len(entries_list), per_slot=64)
            return {
                "success": sample.ok,
                "total_raw": len(raw_entries),
                "unique_count": len(entries_list),
                "duplicates_collapsed": max(0, len(raw_entries) - len(entries_list)),
                "entries": entries_list,
            }, sample

        def read_console_unique(
            types: Any = None,
            count: int = 50,
            filter_text: str | None = None,
            include_stacktrace: bool = False,
            format: str | None = None,
        ) -> dict[str, Any]:
            args = _console_args(types, count, filter_text, include_stacktrace, format)
            result, sample = _read_unique(args)
            if not sample.ok:
                outcomes.record("unity.read_console", state="failed", issue=outcomes.Issue(
                    "UNITY_CONSOLE_UNAVAILABLE", "receive", "error", "safe_read",
                    "Unity did not return a valid Console sample.", dispatched=True,
                ))
            if outcomes.active() is not None:
                result.update(diagnostics_ok=sample.ok, diagnostics_complete=sample.complete)
            return result


        def _validate_cs(code: str, safety_checks: bool, compiler: str) -> str:
            if not isinstance(code, str) or not code.strip():
                raise ValueError("code must be a non-empty C# method body string.")
            if len(code) > MAX_WRITE_TEXT_LEN:
                raise ValueError(f"code must be up to {MAX_WRITE_TEXT_LEN} chars.")
            if not isinstance(safety_checks, bool):
                raise TypeError("safety_checks must be a bool.")
            if not isinstance(compiler, str) or compiler.strip().casefold() not in ("auto", "roslyn", "codedom"):
                raise ValueError("compiler must be one of: 'auto', 'roslyn', 'codedom'.")
            return compiler.strip().casefold()

        def _preflight_cs(code: str, safety_checks: bool, compiler: str) -> tuple[str, list[str], str]:
            lexed = _strip_csharp_with_diagnostics(code)
            stripped = lexed[0]
            issues = _lint_unity_csharp6(code, lexed=lexed) if compiler != "roslyn" else unity_body_errors(stripped)
            safety_error = ""
            if safety_checks and (blocked := _CS_SAFETY_BLOCKED_RE.search(stripped)):
                line_no = stripped.count("\n", 0, blocked.start()) + 1
                safety_error = (
                    f"Line {line_no}: pattern `{blocked.group(1)}` is blocked when safety_checks=True; "
                    "pass safety_checks=False if this is intentional."
                )
            return stripped, issues, safety_error

        def check_code(
            code: str, compiler: str = "auto", safety_checks: bool = True, verify_types: bool = False,
        ) -> dict[str, Any]:
            compiler = _validate_cs(code, safety_checks, compiler)
            if not isinstance(verify_types, bool):
                raise TypeError("verify_types must be a bool.")
            stripped, errors, safety_error = _preflight_cs(code, safety_checks, compiler)
            if safety_error:
                errors.append(safety_error)
            warnings = lookup_warnings(stripped) if not errors else []
            verified = 0
            queries = []
            if verify_types and not errors:
                queries = reflection_queries(stripped, _CS_UNITY_ENGINE_TYPES)
                if queries:
                    results = batch([
                        {"name": "unity_reflect", "arguments": params, "as_json": True}
                        for _, params in queries
                    ], stop_on_error=False)
                    for (line, params), result in zip(queries, results):
                        problem = reflection_error(params, result.get("result"))
                        if problem:
                            errors.append(f"Line {line}: {problem}")
                        else:
                            verified += 1
            return self._charge_unity_payload({
                "ok": not errors, "errors": errors, "warnings": warnings,
                "compiler": compiler, "verified_symbols": verified, "symbol_queries": len(queries),
            }, count_io=False)

        def execute_code(
            code: str,
            safety_checks: bool = True,
            ensure_edit_mode: bool = False,
            compiler: str = "auto",
            lint: bool = True,
            timeout: float | None = None,
        ) -> Any:
            return _execute_cs(code, safety_checks, ensure_edit_mode, compiler, lint, timeout)

        def _execute_cs(code, safety_checks, ensure_edit_mode, compiler, lint, timeout, *, transfer=False, guard=None):
            norm_compiler = _validate_cs(code, safety_checks, compiler)
            if not isinstance(ensure_edit_mode, bool):
                raise TypeError("ensure_edit_mode must be a bool.")
            if not isinstance(lint, bool):
                raise TypeError("lint must be a bool.")

            if unity.read_only or unity.call_tool is None:
                raise SandboxError("unity.execute_code is disabled in read-only mode.")
            if self.dry_run:
                raise SandboxError("unity.execute_code is disabled when dry_run=True.")

            if lint:
                stripped_code, lint_issues, safety_error = _preflight_cs(code, safety_checks, norm_compiler)
                if lint_issues:
                    raise SandboxError(
                        "Unity C# 6 pre-flight check failed: "
                        + " | ".join(lint_issues)
                        + " Fix the body and retry. unity.check_code(code) checks without executing."
                    )
                if safety_error:
                    raise SandboxError("Unity execute_code pre-flight safety check failed: " + safety_error)
            else:
                stripped_code, _ = _strip_csharp_with_diagnostics(code)

            edit_guard = None
            if timeout is not None and (
                isinstance(timeout, bool) or not isinstance(timeout, (float, int))
                or not 1.0 <= timeout <= MAX_UNITY_CODE_TIMEOUT
            ):
                raise ValueError(f"timeout must be between 1.0 and {MAX_UNITY_CODE_TIMEOUT} seconds.")
            if self.workspace is not None and _project_read_only(self.workspace):
                raise SandboxError("unity.execute_code is disabled for a read-only project.")
            if ensure_edit_mode or _CS_EDIT_MODE_ONLY_RE.search(stripped_code):
                status, edit_guard = _prepare_edit_mode(5.0, True, True, for_body=True)
                if edit_guard is None:
                    return status

            args: dict[str, Any] = {
                "action": "execute",
                "code": code,
                "safety_checks": safety_checks,
            }
            if norm_compiler != "auto":
                args["compiler"] = norm_compiler
            try:
                reply = _dispatch_tool("execute_code", args, timeout=timeout, guard=edit_guard or guard)
                if transfer:
                    return reply  # P01 checks all envelope flags before trusting the fixed C# result.
                res = _extract_json_payload("execute_code", reply)
            except _EditBlocked as blocked:
                if transfer:
                    raise WorkspaceError("Unity context changed before placement.") from None
                return _blocked_status(
                    str(blocked), was_playing=status["was_playing"],
                    stop_requested=status["stopped"], polls=status.get("polls", 0),
                )
            if isinstance(res, dict):
                is_err = (
                    res.get("success") is False
                    or res.get("isError") is True
                    or res.get("is_error") is True
                    or bool(res.get("error"))
                )
                if is_err:
                    err_msg = _extract_unity_dict_message(res, "")
                    hint = _hint_for_unity_execute_error(err_msg)
                    if hint:
                        enriched = dict(res)
                        enriched["hint"] = hint
                        if hint == _CS_NULL_REF_HINT:
                            suspects = lookup_warnings(stripped_code)
                            if suspects:
                                enriched["warnings"] = suspects
                        return enriched
            return res

        # Private P01 entry point: same compiler, linter, policy and dispatch as execute_code.
        # The sandbox namespace never accepts a guard or an option to obtain raw replies.
        def _transfer_cs(code, *, guard=None):
            return _execute_cs(code, True, False, "auto", True, None, transfer=True, guard=guard)

        self._transfer_cs = _transfer_cs

        def _preflight_dirty_cs_syntax(ws, syntax_check):
            checked, errors = [], []

            def inspect_file(path, version):
                self._consume_io(len(version.raw))
                if not syntax_check:
                    return
                text = version.text.replace("\r\n", "\n").replace("\r", "\n")
                if len(text) > 1_000_000:
                    raise WorkspaceError("C# syntax check requires complete text.")
                with self._measure("fs", "check_syntax"):
                    status = check_code_syntax(text, path)
                checked.append(path)
                if status.get("ok") is not True:
                    errors.append(dict(project=ws.root.name, path=path, **{
                        k: status.get(k) for k in ("line", "offset", "error", "parser", "text", "errors")
                    }))

            snapshot = ws.snapshot_dirty_cs(on_read=inspect_file)
            report = dict(parser=csharp_parser_info()["backend"], checked_count=len(checked),
                          checked_files=checked, error_count=len(errors), errors=errors)
            return snapshot, report if syntax_check else None

        def _refresh_options(scope, compile, mode, wait_for_ready, timeout, syntax_check):
            if not isinstance(scope, str) or scope.strip().casefold() not in ("assets", "scripts", "all"):
                raise ValueError("scope must be one of: 'assets', 'scripts', 'all'.")
            if not isinstance(mode, str) or mode.strip().casefold() not in ("if_dirty", "force"):
                raise ValueError("mode must be one of: 'if_dirty', 'force'.")
            if not isinstance(wait_for_ready, bool):
                raise TypeError("wait_for_ready must be a bool.")
            if not isinstance(syntax_check, bool):
                raise TypeError("syntax_check must be a bool.")
            norm_scope = scope.strip().casefold()
            if compile is None:
                compile_str = "none" if norm_scope == "assets" else "request"
            elif isinstance(compile, bool):
                compile_str = "request" if compile else "none"
            elif isinstance(compile, str) and compile.strip().casefold() in ("none", "request"):
                compile_str = compile.strip().casefold()
            else:
                raise ValueError("compile must be a bool, None, or 'none'/'request'.")
            if timeout is not None and (
                type(timeout) not in (int, float) or not 1.0 <= timeout <= MAX_UNITY_CODE_TIMEOUT
            ):
                raise ValueError(f"timeout must be between 1.0 and {MAX_UNITY_CODE_TIMEOUT} seconds.")
            return dict(mode=mode.strip().casefold(), scope=norm_scope,
                        compile=compile_str, wait_for_ready=wait_for_ready)

        def _refresh_mutation(name, args, guard, timeout=None, *, clear_identity=None):
            raw = _dispatch_tool(name, args, timeout=timeout, guard=guard)
            fact = normalize_unity_item(
                0, name, raw, native=False, as_json=True, readonly=False,
                detect=_detect_unity_logical_error, unconfirmed=unconfirmed_mutation_result,
            )
            if fact.operation_ok is not None:
                value = _extract_json_payload(name, raw)
                if isinstance(value, dict) and value.keys() == {"result"}:
                    value = value["result"]
                if fact.operation_ok is False:
                    return False, value
                if name == "read_console":
                    if clear_identity is not None and confirmed_clear(raw, value, clear_identity):
                        return True, value
                elif isinstance(value, dict) and value.get("success", value.get("ok")) is True:
                    if any(isinstance(value.get(k), dict) and value[k].get("success", True) is not True
                           for k in ("result", "data")):
                        return False, value
                    return True, value
            exc = unity.error_type("Missing acknowledgement of a Unity operation.")
            exc.dispatched = True
            _record_dispatch_failure(exc, readonly=False)
            raise exc

        # Never accept the same event twice within a script. The optional v1
        # producer must also generate a fresh id for the current refresh.
        seen_events = set()

        def _run_refresh(args, timeout, syntax_check, *, clear_first=False, console_args=None):
            ws = self._resolve_workspace()
            if unity.read_only or unity.call_tool is None or self.dry_run or _project_read_only(ws):
                raise SandboxError("Unity refresh is disabled for a read-only project or dry run.")
            requested = args["compile"] == "request"
            checking = console_args is not None
            reply = dict(success=False, aborted_before_reload=True, scope=args["scope"], compiled=False)
            if checking:
                reply.update(refresh=None, console=None, error_count=None, errors=[])
            accepted = False

            def finish(issue=None, fields=None):
                reply["success"] = issue is None
                if fields is None:
                    fields = dict(compile_requested=reply["compiled"], compile_verified=False,
                                  compile_state="unknown" if reply["compiled"] else "not_requested",
                                  diagnostics_ok=False, diagnostics_complete=False,
                                  diagnostic_origin="unknown", ready=None)
                if outcomes.active() is not None:
                    reply.update(fields)
                if checking and accepted and requested:
                    state = fields["compile_state"]
                    outcomes.verify("compile", state="incomplete" if state == "unknown" else state, required=True)
                if issue:
                    partial = accepted and fields["compile_state"] != "failed"
                    outcomes.record("unity.refresh", state="partial" if partial else "failed",
                                    issue=outcomes.Issue(
                        issue, "verify" if accepted else "preflight" if reply["aborted_before_reload"] else "dispatch",
                        "error", "inspect_first" if accepted else "after_fix",
                        "Unity verification incomplete. Inspect the project before another refresh."
                        if partial else "Unity refresh or compilation failed. Check project and diagnostics.",
                        dispatched=not reply["aborted_before_reload"],
                    ))
                return reply

            snapshot = None
            if requested:
                try:
                    snapshot, report = _preflight_dirty_cs_syntax(ws, syntax_check)
                except DirtyCsChanged:
                    return finish("CS_VERSION_CHANGED")
                except (WorkspaceError, OSError):
                    return finish("CS_PREFLIGHT_INCOMPLETE")
                if report is not None:
                    reply["syntax_check"] = report
                    if report["error_count"]:
                        if checking:
                            reply.update(error_count=report["error_count"], errors=[
                                dict(type="SyntaxPreCheck", path=e["path"], line=e["line"], offset=e["offset"],
                                     message=f"{e['path']}:{e['line']}: {e['error']}") for e in report["errors"]
                            ])
                        return finish("CS_SYNTAX_ERROR")

            def confirm(limit, *, check_files=False):
                current = _editor_identity(ws, limit)
                live = _editor_state(limit)

                def permitted():
                    return not _project_read_only(ws) and matches_editor_context(ws, identity, live, previous=first)

                if current != identity or not permitted():
                    raise _EditBlocked("UNITY_PROJECT_MISMATCH")
                if not live.stable_edit:
                    raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN")
                if check_files and snapshot is not None:
                    with self._write_guard():
                        now = ws.snapshot_dirty_cs(on_read=lambda p, v: self._consume_io(len(v.raw)))
                    if snapshot != now:
                        raise _EditBlocked("CS_VERSION_CHANGED")
                if not live.current(now=time.monotonic(), max_age=10.0) or time.monotonic() >= limit:
                    raise _EditBlocked("UNITY_EDITOR_STATE_UNKNOWN")
                return live.observed_at, permitted

            def before_mutation(limit):
                return confirm(limit, check_files=True)

            try:
                # Local preflight before any RPC. Reconfirm after capture hooks
                # immediately before each effect; never stop Play mode here.
                identity = _editor_identity(ws, self.deadline)
                first = _editor_state(self.deadline)
                if not first.stable_edit or not matches_editor_context(ws, identity, first):
                    raise _EditBlocked("UNITY_CONTEXT_MISMATCH")
                if clear_first:
                    ok, _ = _refresh_mutation("read_console", {"action": "clear"}, before_mutation,
                                              clear_identity=identity)
                    if not ok:
                        return finish("UNITY_CONSOLE_CLEAR_FAILED")
                    outcomes.record("unity.clear_console", effect="applied")
                ok, value = _refresh_mutation("refresh_unity", args, before_mutation, timeout)
                reply.update(aborted_before_reload=False, compiled=requested, refresh=value)
                if not ok:
                    return finish("UNITY_REFRESH_FAILED")
                # Even a non-compiling refresh can expose an old event. Track
                # it for replay detection, never as proof of a later request.
                event = compiler_event(value, identity) if first.instance == identity.instance else None
                if event is not None:
                    keys = {(event.instance, "event", event.compilation_id),
                            (event.instance, "refresh", event.refresh_id)}
                    if seen_events.intersection(keys):
                        event = None
                    seen_events.update(keys)
                if not requested:
                    event = None
                if not checking:
                    # Low-level refresh reports acceptance only; never consume marks.
                    return value
                accepted = True
                console, sample = _read_unique(console_args, guard=confirm)
                confirm(self.deadline)
            except _EditBlocked as blocked:
                code = str(blocked)
                return finish("UNITY_PROJECT_MISMATCH" if code == "UNITY_CONTEXT_MISMATCH" else code)
            except DirtyCsChanged:
                return finish("CS_VERSION_CHANGED")
            except (OSError, WorkspaceError):
                return finish("CS_DIRTY_RETAINED" if accepted else "CS_PREFLIGHT_INCOMPLETE")

            types = console_args["types"]
            only_errors = types == ["error"]
            includes_errors = "error" in types or "all" in types
            errors, warnings = [], []
            for entry in console["entries"]:
                level = entry.get("type", "").casefold()
                if only_errors or level in ("error", "exception", "assert") or not level and includes_errors:
                    errors.append(entry)
                elif level == "warning" or not level and types == ["warning"]:
                    warnings.append(entry)
            reply.update(console=console, errors=errors, error_count=len(errors) if errors or sample.complete else None)
            if not only_errors:
                reply.update(warnings=warnings, warning_count=len(warnings))

            fields, issue = assess_compile(value, sample, event, requested=requested, cleared=clear_first,
                                            includes_errors=includes_errors, error_count=len(errors))
            if fields["compile_state"] == "passed":
                try:
                    with self._write_guard():
                        cleared = ws.acknowledge_dirty_cs(snapshot, reserve_bytes=self._consume_io_bytes)
                        if len(cleared) != len(snapshot) or ws.dirty_cs_files():
                            issue = "CS_VERSION_CHANGED"
                except (WorkspaceError, OSError):
                    issue = "CS_DIRTY_RETAINED"
                if issue:
                    fields.update(compile_state="unknown", compile_verified=False)
            return finish(issue, fields)

        def refresh(
            scope: str = "scripts",
            compile: Any = None,
            mode: str = "if_dirty",
            wait_for_ready: bool = True,
            timeout: float | None = None,
            syntax_check: bool = False,
        ) -> Any:
            args = _refresh_options(scope, compile, mode, wait_for_ready, timeout, syntax_check)
            return _run_refresh(args, timeout, syntax_check)

        def clear_console() -> Any:
            return call_json("read_console", {"action": "clear"})

        def refresh_and_check(
            scope: str = "scripts",
            compile: Any = None,
            mode: str = "if_dirty",
            wait_for_ready: bool = True,
            clear_first: bool = True,
            error_count: int = 50,
            timeout: float | None = None,
            syntax_check: bool = True,
            console_types: Any = None,
        ) -> dict[str, Any]:
            args = _refresh_options(scope, compile, mode, wait_for_ready, timeout, syntax_check)
            if not isinstance(clear_first, bool):
                raise TypeError("clear_first must be a bool.")
            console = _console_args(["error"] if console_types is None else console_types, error_count)
            console["types"] = list(dict.fromkeys(console["types"]))
            if console["types"] != ["error"]:
                console["format"] = "detailed"
            return _run_refresh(args, timeout, syntax_check, clear_first=clear_first, console_args=console)

        def _observe_scene(queries, data):
            for q in queries if isinstance(queries, (list, tuple)) else [queries]:
                target = next((q[k] for k in ("path", "name", "prefix", "component", "key", "id") if k in q), "*")
                self._record_target("unity", "scene:" + str(target)[:80])
            self._scene_stats.append({k: data[k] for k in
                ("indexed", "generation", "rebuilt", "linksCached", "indexMs", "elapsedMs") if k in data})

        def scene_query(queries, refresh=False, project=""):
            ws = self._resolve_workspace(project, path="Assets")
            data = scene_queries.scene_query(call_json, ws, queries, refresh)
            _observe_scene(queries, data)
            return data

        def find(target, fields=("position", "components"), limit=30, project=""):
            q = {**scene_queries.selector(target), "fields": fields, "limit": limit}
            return scene_query(q, project=project)["results"][0]

        def references(target, direction="in", component="", limit=30, refresh=False, project=""):
            q = {**scene_queries.selector(target), "links": direction, "limit": limit}
            if component:
                q["source_component"] = component
            return scene_query(q, refresh=refresh, project=project)["results"][0]

        def check_scene(checks, project=""):
            queries = scene_queries.check_queries(checks)
            return scene_queries.check_results(checks, scene_query(queries, project=project))

        def test_scenario(name, capture=False, project="", *, require_play=False):
            if not isinstance(name, str) or type(capture) is not bool or type(require_play) is not bool:
                raise ValueError("Use a scenario name and boolean capture and require_play flags.")
            ws = self._resolve_workspace(project)
            manifest = self._run_read_version(ws, "ProjectFiles.json", 32000)
            if manifest.get("truncated"):
                raise WorkspaceError("ProjectFiles.json is too large.")
            data = _json.loads(manifest["text"])
            specs = data.get("scenarios") if isinstance(data, dict) else None
            spec = specs.get(name) if isinstance(specs, dict) else None
            if not isinstance(spec, dict) or type(data.get("version")) is not int or data["version"] != 1:
                raise WorkspaceError("No such scenario in ProjectFiles.json.")
            if capture:
                views, keys = data.get("views"), spec.get("views")
                if (not isinstance(views, dict) or not isinstance(keys, list) or not 1 <= len(keys) <= 6
                        or any(not isinstance(key, str) or key not in views for key in keys)):
                    raise WorkspaceError("Scenario requires 1..6 configured views for capture.")

            def query(tool, args):
                if _project_read_only(ws):
                    raise SandboxError("unity.test_scenario is disabled for a read-only project.")
                try:
                    return call_json(tool, args)
                except (unity.error_type, SandboxError, WorkspaceError):
                    raise
                except ValueError:
                    raise scene_queries.SceneError("UNITY_SCENE_RESPONSE_INVALID") from None

            try:
                report = scene_queries.run_scenario(
                    query, ws, name, spec, require_play=require_play, observe=_observe_scene,
                )
            except scene_queries.SceneError as exc:
                outcomes.verify("unity.test_scenario", state="incomplete", required=True)
                outcomes.record("unity.test_scenario", state="partial", issue=outcomes.Issue(
                    exc.code, "verify", "error", "inspect_first", "Scene response or context could not be verified.",
                ))
                raise

            # Keep the legacy counter verdict separate from missing Play evidence.
            failed = any(not row["passed"] for row in report["checks"])
            partial = report["coverage"] == "partial"
            outcomes.verify("unity.test_scenario", required=failed or require_play,
                            state="failed" if failed else "incomplete" if partial else "passed")
            if failed:
                outcomes.record("unity.test_scenario", state="failed", issue=outcomes.Issue(
                    "UNITY_SCENARIO_CHECK_FAILED", "verify", "error", "after_fix",
                    "One or more scene counts differ from the configured expectations.",
                ))
            if partial:
                outcomes.record("unity.test_scenario", state="partial", issue=outcomes.Issue(
                    report["code"], "verify", "error" if require_play else "warning", "inspect_first",
                    "Runtime coverage requires a confirmed Play snapshot and declared play_checks.",
                ))
            if capture:
                if _project_read_only(ws) or ws.active_scope().is_file_excluded(report["scene"].casefold()):
                    raise WorkspaceError("Scenario capture is outside the permitted project scope.")
                report["frames"] = capture_views([views[key] for key in keys])
            return report

        def camera_plan(target, views=("auto", "iso", "top"), margin=1.15, project=""):
            q = {**scene_queries.selector(target), "fields": ["views" if "auto" in views else "bounds"],
                 "limit": 2, "margin": margin}
            group = scene_query(q, project=project)["results"][0]
            if group["matched"] != 1:
                raise ValueError("Expected one camera target. Use a path or instance ID from unity.find.")
            obj = group["objects"][0]
            return scene_queries.camera_plan(obj.get("bounds"), views, margin, obj.get("views", ()))

        def capture_views(poses, resolution=1280):
            slots = 6 - len(self._unity_images) - self._projection_slots
            if not isinstance(poses, (list, tuple)) or not 1 <= len(poses) <= slots:
                raise ValueError("Use up to six camera frames per run_code.")
            if type(resolution) is not int or not 128 <= resolution <= 1920:
                raise ValueError("resolution must be 128..1920.")
            frames = []
            for pose in poses:
                if not isinstance(pose, dict) or set(pose) - {"name", "view_position", "view_target"}:
                    raise ValueError("Each pose needs view_position and view_target.")
                frames.append({"name": str(pose.get("name", "camera"))[:80],
                               "view_position": scene_queries.vector(pose.get("view_position")),
                               "view_target": scene_queries.vector(pose.get("view_target"))})
            for frame in frames:
                args = {"action": "screenshot", "include_image": True, "max_resolution": resolution,
                        "output_folder": "Library/McpScreenshots", "view_position": frame["view_position"],
                        "view_target": frame["view_target"]}
                before = len(self._unity_images)
                reply = _dispatch_tool("manage_camera", args, include_binary=True, pose=frame["name"])
                if len(self._unity_images) == before:
                    raise WorkspaceError("No camera frame. Check Unity or request a smaller resolution.")
                frame["image"] = len(self._unity_images)
                self._unity_images[-1]["camera"] = frame["name"]
                self._record_target("unity", "camera:" + frame["name"])
                if "game_view_resized" in reply:
                    frame["resize"] = reply["game_view_resized"]
            return frames

        def inspect_scene(
            names: Any = None,
            name_prefix: str | None = None,
            component: str | None = None,
            parent_path: str | None = None,
            include_inactive: bool = True,
            components: Any = None,
            fields: Any = None,
            max_objects: int = 50,
            tree_depth: int = 0,
            include_materials: bool = False,
            queries: Any = None,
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

            def _validate_single_spec(
                *,
                q_names: Any,
                q_prefix: str | None,
                q_comp: str | None,
                q_parent: str | None,
                q_inc_inactive: bool,
                q_comps: Any,
                q_fields: Any,
                q_max_objects: int,
                q_tree_depth: int,
                q_inc_mats: bool,
                q_key: str | None = None,
            ) -> dict[str, Any]:
                if not isinstance(q_inc_inactive, bool):
                    raise TypeError("include_inactive must be a bool.")
                if not isinstance(q_inc_mats, bool):
                    raise TypeError("include_materials must be a bool.")
                if not isinstance(q_max_objects, int) or isinstance(q_max_objects, bool) or not 1 <= q_max_objects <= 200:
                    raise ValueError("max_objects must be an integer between 1 and 200.")
                if not isinstance(q_tree_depth, int) or isinstance(q_tree_depth, bool) or not 0 <= q_tree_depth <= 6:
                    raise ValueError("tree_depth must be an integer between 0 and 6.")
                for opt_val, opt_name in ((q_prefix, "name_prefix"), (q_comp, "component"), (q_parent, "parent_path")):
                    if opt_val is not None and (not isinstance(opt_val, str) or len(opt_val.strip()) > 200):
                        raise ValueError(f"{opt_name} must be a string up to 200 chars or None.")
                if q_key is not None and (not isinstance(q_key, str) or not 1 <= len(q_key.strip()) <= 100):
                    raise ValueError("query key must be a non-empty string up to 100 chars.")
                clean_names = _norm_str_list(q_names, "names")
                clean_comps = _norm_str_list(q_comps, "components", max_items=20)
                clean_fields = _norm_str_list(q_fields, "fields", max_items=40)
                clean_prefix = (q_prefix or "").strip()
                clean_comp = (q_comp or "").strip()
                clean_parent = (q_parent or "").strip()
                if not clean_comps and clean_fields and clean_comp:
                    clean_comps = [clean_comp]
                return {
                    "key": q_key.strip() if q_key is not None else "",
                    "names": clean_names,
                    "name_prefix": clean_prefix,
                    "component": clean_comp,
                    "parent_path": clean_parent,
                    "include_inactive": q_inc_inactive,
                    "components": clean_comps,
                    "fields": clean_fields,
                    "max_objects": q_max_objects,
                    "tree_depth": q_tree_depth,
                    "include_materials": q_inc_mats,
                }

            if queries is not None:
                if not isinstance(queries, (list, tuple)) or not 1 <= len(queries) <= 12:
                    raise ValueError("queries must be a list of 1 to 12 query dicts.")
                allowed_q_keys = {
                    "key", "names", "name_prefix", "component", "parent_path",
                    "include_inactive", "components", "fields", "max_objects",
                    "tree_depth", "include_materials",
                }
                parsed_specs: list[dict[str, Any]] = []
                for item in queries:
                    if not isinstance(item, dict):
                        raise TypeError("Each entry in queries must be a dict.")
                    unknown = set(item.keys()) - allowed_q_keys
                    if unknown:
                        raise ValueError(f"Unknown keys in inspect_scene query: {', '.join(sorted(unknown))}.")
                    parsed_specs.append(_validate_single_spec(
                        q_names=item.get("names", names),
                        q_prefix=item.get("name_prefix", name_prefix),
                        q_comp=item.get("component", component),
                        q_parent=item.get("parent_path", parent_path),
                        q_inc_inactive=item.get("include_inactive", include_inactive),
                        q_comps=item.get("components", components),
                        q_fields=item.get("fields", fields),
                        q_max_objects=item.get("max_objects", max_objects),
                        q_tree_depth=item.get("tree_depth", tree_depth),
                        q_inc_mats=item.get("include_materials", include_materials),
                        q_key=item.get("key"),
                    ))
                cs_code = _build_inspect_scene_batch_csharp(parsed_specs)
                exec_res = call_json("execute_code", {"action": "execute", "code": cs_code})
                if isinstance(exec_res, dict):
                    if exec_res.get("success") is False:
                        return {
                            "success": False,
                            "error": exec_res.get("error") or exec_res.get("message") or "inspect_scene batch failed",
                            "results": [],
                        }
                    data_node = exec_res.get("data")
                    if isinstance(data_node, dict) and isinstance(data_node.get("result"), dict):
                        inner = dict(data_node["result"])
                        inner["success"] = True
                        res_list = inner.get("results")
                        if isinstance(res_list, list):
                            by_key = {
                                str(item["key"]): item
                                for item in res_list
                                if isinstance(item, dict) and item.get("key")
                            }
                            if by_key:
                                inner["byKey"] = by_key
                        return inner
                return _to_json_safe(exec_res)

            spec = _validate_single_spec(
                q_names=names,
                q_prefix=name_prefix,
                q_comp=component,
                q_parent=parent_path,
                q_inc_inactive=include_inactive,
                q_comps=components,
                q_fields=fields,
                q_max_objects=max_objects,
                q_tree_depth=tree_depth,
                q_inc_mats=include_materials,
            )
            cs_code = _build_inspect_scene_csharp(
                names=spec["names"],
                name_prefix=spec["name_prefix"],
                component=spec["component"],
                parent_path=spec["parent_path"],
                include_inactive=spec["include_inactive"],
                components=spec["components"],
                fields=spec["fields"],
                max_objects=spec["max_objects"],
                tree_depth=spec["tree_depth"],
                include_materials=spec["include_materials"],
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

        def audit_ui(
            root_path: str | None = None,
            resolutions: Any = None,
            include_inactive: bool = True,
            max_issues: int = 80,
            *,
            mode: str | None = None,
            capture: bool = False,
            layout: dict | None = None,
        ) -> dict[str, Any]:
            self._check_deadline()
            if unity.read_only or unity.call_tool is None or self.dry_run:
                raise SandboxError("unity.audit_ui is disabled in read-only or dry-run mode.")
            opt_in = mode is not None or capture is not False or layout is not None
            # Legacy calls address the already bound editor, not a guessed file
            # root. Keep explicit and registry-wide read-only denials in force.
            ws = self._resolve_workspace() if opt_in else self.workspace
            scope = (ws,) if ws is not None else self.projects
            if self.registry is not None and all(_project_read_only(project) for project in scope):
                raise SandboxError("unity.audit_ui is disabled for a read-only project.")
            if root_path is not None and (not isinstance(root_path, str) or len(root_path.strip()) > 300):
                raise ValueError("root_path must be a string up to 300 chars or None.")
            if not isinstance(include_inactive, bool):
                raise TypeError("include_inactive must be a bool.")
            if not isinstance(max_issues, int) or isinstance(max_issues, bool) or not 1 <= max_issues <= 300:
                raise ValueError("max_issues must be an integer between 1 and 300.")

            raw_res = resolutions if resolutions is not None else [(1366, 768), (800, 450)]
            if not isinstance(raw_res, (list, tuple)) or not 1 <= len(raw_res) <= 8:
                raise ValueError("resolutions must be a list of 1 to 8 (width, height) pairs.")
            parsed_res: list[tuple[int, int]] = []
            for item in raw_res:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    raise ValueError("Each resolution must be a (width, height) pair.")
                w_val, h_val = item[0], item[1]
                if (
                    not isinstance(w_val, int) or isinstance(w_val, bool)
                    or not isinstance(h_val, int) or isinstance(h_val, bool)
                    or not 100 <= w_val <= 7680 or not 100 <= h_val <= 7680
                ):
                    raise ValueError("Resolution dimensions must be integers between 100 and 7680.")
                parsed_res.append((w_val, h_val))

            if opt_in:
                from ui_audit import audit_snapshot

                report = audit_snapshot(
                    mode=mode, capture=capture, layout=layout, root_path=root_path,
                    sizes=parsed_res, include_inactive=include_inactive, max_issues=max_issues, tick=self._tick,
                )
                if resolutions is None and report["status"] == "unsupported":
                    report["requested_size"] = []
                self._check_deadline()
                self._charge_memory(len(_json.dumps(report)) * 4)
                if report["status"] == "unsupported":
                    outcomes.verify("unity.audit_ui", state="incomplete")
                    outcomes.record("unity.audit_ui", state="failed", issue=outcomes.Issue(
                        report["code"], "verify", "error", "after_fix",
                        "No verified UI layout reader or capture route is available. No command was sent.",
                        dispatched=False))
                return report

            # Compatibility only: the old synthetic CanvasScaler pass is not a
            # pure read, a measured screen size, or evidence for either new mode.
            clean_root = (root_path or "").strip().strip("/")
            cs_code = _build_audit_ui_csharp(
                root_path=clean_root,
                resolutions=parsed_res,
                include_inactive=include_inactive,
                max_issues=max_issues,
            )
            receipt = call_tool("execute_code", {"action": "execute", "code": cs_code})
            exec_res, failure = _legacy_audit_ui_receipt(receipt, self._tick)
            if failure is not None:
                message = ("UI audit restoration failed." if failure == "RESTORE_FAILED"
                           else "The UI audit result is unconfirmed.")
                message += " Inspect the editor before retrying; do not repeat the audit automatically."
                outcomes.verify("unity.audit_ui", state="incomplete", required=True)
                outcomes.record("unity.audit_ui", state="unknown", effect="unknown", issue=outcomes.Issue(
                    failure, "verify", "error", "inspect_first", message, dispatched=True))
                return {"success": False, "error": message, "issues": []}
            data_node = exec_res.get("data")
            if isinstance(data_node, dict) and isinstance(data_node.get("result"), dict):
                inner = dict(data_node["result"])
                inner["success"] = True
                inner["resolutions"] = [f"{w}x{h}" for w, h in parsed_res]
                by_kind: dict[str, int] = {}
                for iss in inner.get("issues") or []:
                    if isinstance(iss, dict):
                        k = str(iss.get("kind") or "issue")
                        by_kind[k] = by_kind.get(k, 0) + 1
                inner["byKind"] = by_kind
                return _to_json_safe(inner)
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
            ("check_code", check_code),
            ("execute_code", execute_code),
            ("refresh", refresh),
            ("refresh_and_check", refresh_and_check),
            ("clear_console", clear_console),
            ("ensure_edit_mode", ensure_edit_mode),
            ("read_console_unique", read_console_unique),
            ("scene_query", scene_query),
            ("find", find),
            ("references", references),
            ("check_scene", check_scene),
            ("test_scenario", test_scenario),
            ("camera_plan", camera_plan),
            ("capture_views", capture_views),
            ("inspect_scene", inspect_scene),
            ("audit_ui", audit_ui),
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
                "check_code": check_code,
                "execute_code": execute_code,
                "refresh": refresh,
                "refresh_and_check": refresh_and_check,
                "clear_console": clear_console,
                "ensure_edit_mode": ensure_edit_mode,
                "read_console_unique": read_console_unique,
                "scene_query": scene_query,
                "find": find,
                "references": references,
                "check_scene": check_scene,
                "test_scenario": test_scenario,
                "camera_plan": camera_plan,
                "capture_views": capture_views,
                "inspect_scene": inspect_scene,
                "audit_ui": audit_ui,
                "resolve_guid": self.global_frame.variables["unity_resolve_guid"],
                "resolve_guids": self.global_frame.variables["unity_resolve_guids"],
                "find_refs": self.global_frame.variables["unity_find_refs"],
                "missing_refs": self.global_frame.variables["unity_missing_refs"],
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
            "unity_check_code": check_code,
            "unity_execute_code": execute_code,
            "unity_refresh": refresh,
            "unity_refresh_and_check": refresh_and_check,
            "unity_clear_console": clear_console,
            "unity_ensure_edit_mode": ensure_edit_mode,
            "unity_read_console_unique": read_console_unique,
            "unity_inspect_scene": inspect_scene,
            "unity_audit_ui": audit_ui,
        }

        def _custom_json(name, arguments):
            # Never discard a contradictory content channel or a truncated header.
            from unity_scene_api import custom_tool_reply
            return custom_tool_reply(_dispatch_tool(name, arguments))

        from unity_ui_review import build_ui_api

        native_unity = self.allow_writes and not unity.read_only and not self.dry_run and callable(unity.call_tool)
        # Only caller-supplied estimates are possible without a writable editor.
        self._install_api("unity", unity_ns._members, build_ui_api(
            resolve=self._resolve_workspace, readonly=lambda ws: not native_unity or self._editor_read_only(ws),
            call=_custom_json if native_unity else None, check=self._check_deadline, extended=True,
        ))
        if native_unity:
            from unity_playtest import build_playtest_api
            from unity_prefab import build_prefab_api
            from unity_scene_api import build_scene_api
            from unity_visual import build_visual_api

            self._install_api("unity", unity_ns._members, build_scene_api(
                resolve=self._resolve_workspace, dispatch=_dispatch_tool,
                check=self._check_deadline, read_only=self._editor_read_only, write=self._consume_write_op,
            ))
            self._install_api("unity", unity_ns._members, build_prefab_api(
                resolve=self._resolve_workspace, exists=self._run_exists, info=self._run_file_info,
                readonly=self._editor_read_only, call=_custom_json, tick=self._check_deadline,
                dry_run=self.dry_run, write=self._consume_write_op, lock=self._write_guard,
            ))
            self._install_api("unity", unity_ns._members, build_playtest_api(
                resolve=self._resolve_workspace, readonly=self._editor_read_only, check=self._check_deadline,
                call=_custom_json, fresh=_fresh_editor_resource, console=_read_unique,
                editor_lifecycle=True, request_deadline=lambda: self.deadline,
                bounded=self._bounded, fatal=SandboxError,
            ))
            self._install_api("unity", unity_ns._members, build_visual_api(
                resolve=self._resolve_workspace, readonly=self._editor_read_only, check=self._check_deadline,
                call=_custom_json, frame_review=self._frame_action,
            ))
        return unity_ns, aliases

    def _consume_blender_call(self) -> float:
        self._check_deadline()
        assert self.blender is not None
        self.blender_calls += 1
        if self.blender_calls > self.blender.max_calls:
            raise outcomes.tag_failure(SandboxError(f"Script exceeded maximum Blender MCP calls ({self.blender.max_calls})."), "LIMIT_EXCEEDED")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise SandboxError("Execution timed out.")
        return remaining

    def _charge_blender_payload(self, payload: Any, *, count_io: bool = True) -> Any:
        encoded = _json.dumps(payload, ensure_ascii=False)
        byte_size = len(encoded.encode("utf-8"))
        if count_io:
            self._consume_io_bytes(byte_size)
        self._charge_memory(byte_size)
        return payload

    def _build_blender_api(self, blender: BlenderCodeBindings) -> tuple[_SafeNamespace, dict[str, Any]]:
        from blender_bridge import (BLENDER_SELECTED_MESH_FEATURE, BLENDER_SELECTED_MESH_FILE_LIMIT,
                                    BLENDER_SNAPSHOT_FILTER_COMMAND, _native_export_matches)

        addon_info_cache: tuple[int, dict[str, Any]] | None = None
        scene_info_cache: list[dict[str, Any] | None] = [None]
        # Older bridge adapters lack the local evidence hook. Never share their cache across requests.
        fallback = BlenderCapabilities()
        export_guard: _StagedExport | None = None
        probe_timed_out = False
        prop_attempted = False

        def capabilities() -> BlenderCapabilities:
            if blender.capabilities_snapshot is not None:
                return blender.capabilities_snapshot()
            return fallback

        def incomplete(check: str, code: str, message: str) -> None:
            outcomes.verify(check, state="incomplete")
            outcomes.record("blender", state="partial", issue=outcomes.Issue(
                code, "read", "warning", "safe_read", message))

        def reject_clear_scene(scope: Any) -> None:
            refusal = clear_scene_refusal(scope)
            outcomes.record("blender", state="failed", issue=outcomes.Issue(
                "BLENDER_CLEAR_SCENE_" + refusal.code.upper(), "preflight", "error", "after_fix",
                str(refusal), dispatched=refusal.dispatched))
            # Fatal even if a legacy script ignores the result or catches an ordinary bridge error.
            error = SandboxError(str(refusal))
            error.code, error.dispatched = refusal.code, refusal.dispatched
            raise error from refusal

        def refused() -> None:
            outcomes.record("blender", state="failed", issue=outcomes.Issue(
                "BLENDER_OPERATION_FAILED", "execute", "error", "inspect_first",
                "Blender reported an operation failure. Check the scene before retrying.", dispatched=True))

        def command(
            cmd_type: str,
            params: dict[str, Any] | None = None,
            timeout: float | None = None,
        ) -> Any:
            return _dispatch_command(cmd_type, params, timeout)

        def _dispatch_command(cmd_type, params, timeout=None, *, read_veto=None, snapshot_read=None,
                              verified=None, projection_only=False, asset_probe=False, prop_guard=None):
            nonlocal fallback, addon_info_cache
            if not isinstance(cmd_type, str) or not 1 <= len(cmd_type.strip()) <= MAX_BLENDER_NAME_LEN:
                raise ValueError(f"cmd_type must be a non-empty string up to {MAX_BLENDER_NAME_LEN} chars.")
            cmd = cmd_type.strip()
            if is_blender_clear_scene_command(cmd):
                reject_clear_scene(params.get("scope") if isinstance(params, dict) else None)
            readonly_cmd = is_blender_command_readonly(cmd)
            strict_prop = cmd == BLENDER_PROP_CREATE_COMMAND
            if (strict_prop and (prop_guard is None or not blender.supports_receipts)
                    or cmd == BLENDER_PROP_TARGET_COMMAND and read_veto is None):
                raise SandboxError("Use the typed blender.create_prop workflow.")
            if not readonly_cmd:
                if blender.read_only:
                    raise outcomes.tag_failure(
                        SandboxError(f"blender command '{cmd}' is disabled in read-only mode."),
                        "ACCESS_DENIED_BEFORE_DISPATCH",
                    )
                if self.dry_run:
                    raise outcomes.tag_failure(
                        SandboxError(f"blender command '{cmd}' is disabled when dry_run=True."),
                        "DRY_RUN_UNSUPPORTED",
                    )
            if params is None:
                clean_params: dict[str, Any] = {}
            elif isinstance(params, dict):
                clean_params = _to_json_safe(params)
            else:
                raise TypeError("params must be a dict or None.")
            per_call_timeout: float | None = None
            if timeout is not None:
                if (
                    not isinstance(timeout, (int, float))
                    or isinstance(timeout, bool)
                    or not 0.5 <= float(timeout) <= MAX_CODE_TIMEOUT
                ):
                    raise ValueError(f"timeout must be between 0.5 and {MAX_CODE_TIMEOUT} seconds.")
                per_call_timeout = float(timeout)
            remaining = self._consume_blender_call()
            self._record_target("blender", cmd)
            if cmd == "get_addon_info":
                addon_info_cache = None
            observe = outcomes.active() is not None and not readonly_cmd
            transfer = export_guard if cmd == "export_scene" else (prop_guard if strict_prop else verified)
            strict_export = cmd == "export_scene" and "expected_active_mesh" in clean_params
            if strict_export and (transfer is None or not blender.supports_receipts):
                raise SandboxError("Use the scoped Blender selected-mesh export.")
            # The publication gate is mandatory even without the optional A02 report.
            need_receipt = observe or transfer is not None
            wire = BlenderWriteReceipt(cmd) if need_receipt and blender.supports_receipts else None
            with self._measure("blender", f"blender:{cmd}"):
                try:
                    options = {} if wire is None else {"receipt": wire}
                    if read_veto is not None and blender.supports_read_veto:
                        options["read_veto"] = read_veto
                    if snapshot_read is not None:
                        options["snapshot_read"] = snapshot_read
                    if verified is not None:
                        # A before-call hook may have modified the payload or revoked the selected project.
                        original_code = clean_params["code"]

                        def confirm_verified():
                            try:
                                if clean_params != {"code": original_code}:
                                    raise SandboxError("Verified Blender request changed before dispatch.")
                                verified.check()
                            except (SandboxError, WorkspaceError) as exc:
                                exc.dispatched = False
                                raise

                        options["transfer_guard"] = confirm_verified
                        if projection_only:
                            options["projection_only"] = True
                        if asset_probe:
                            options["asset_probe"] = True
                    elif strict_export:
                        if "transfer_guard" not in inspect.signature(blender.send_command).parameters:
                            raise SandboxError("The native staged export guard is unavailable.")
                        original_params = dict(clean_params)

                        def confirm_selected_export():
                            try:
                                if clean_params != original_params:
                                    raise SandboxError("Scoped Blender export changed before dispatch.")
                                transfer.check()
                            except (SandboxError, WorkspaceError, OSError) as exc:
                                exc.dispatched = False
                                raise

                        options["transfer_guard"] = confirm_selected_export
                    elif strict_prop:
                        if "transfer_guard" not in inspect.signature(blender.send_command).parameters:
                            raise SandboxError("The native static prop guard is unavailable.")
                        original_params = _copy.deepcopy(clean_params)

                        def confirm_prop():
                            try:
                                if clean_params != original_params:
                                    raise SandboxError("Static prop request changed before dispatch.")
                                prop_guard.check()
                            except (SandboxError, WorkspaceError) as exc:
                                exc.dispatched = False
                                raise

                        options["transfer_guard"] = confirm_prop
                    elif transfer is not None:
                        if "transfer_guard" in inspect.signature(blender.send_command).parameters:
                            options["transfer_guard"] = transfer.check
                        else:
                            transfer.check()
                    raw = blender.send_command(cmd, clean_params, per_call_timeout, remaining, **options)
                except (blender.error_type, SandboxError) as exc:
                    if blender.capabilities_snapshot is None:
                        fallback = BlenderCapabilities()
                    if getattr(exc, "dispatched", None) is False:
                        outcomes.record("blender", state="failed", issue=outcomes.Issue(
                            "BLENDER_NOT_DISPATCHED", "dispatch", "error", "after_fix",
                            "Blender command was not dispatched.", dispatched=False))
                    elif wire is not None and wire.verdict == "failed" and not isinstance(exc, SandboxError):
                        if transfer is not None:
                            transfer.verdict = "failed"
                        refused()
                    elif readonly_cmd and type(exc) is BlenderDeadlineError and exc.dispatched is True:
                        outcomes.tag_failure(exc, "BLENDER_READ_TIMEOUT")
                    elif not readonly_cmd:
                        outcomes.record("blender", state="unknown", effect="unknown", issue=outcomes.Issue(
                            "BLENDER_OUTCOME_UNKNOWN", "dispatch", "error", "inspect_first",
                            "No confirmed Blender outcome. Inspect before retrying."))
                    raise
                finally:
                    if not readonly_cmd:
                        scene_info_cache[0] = None
            if need_receipt:
                # Older adapters return the result only. A conflicting wire header always vetoes success.
                receipt = blender_write_verdict(cmd, {"status": "success", "result": raw}, params=clean_params)
                if (strict_prop and (wire is None or wire.verdict != receipt)
                        or wire is not None and wire.verdict is not None and wire.verdict != receipt):
                    receipt = "unknown"
                if transfer is not None:
                    transfer.verdict = receipt
            if verified is not None:
                # A command receipt proves dispatch, not semantic success. Let the
                # owning operation validate its nonce, effects and restoration.
                if (wire is None or wire.verdict != "applied" or receipt != "applied"
                        or read_veto.blocked is not False or type(raw) is not dict
                        or raw.keys() != {"executed", "result"} or raw["executed"] is not True
                        or type(raw["result"]) is not str or not 1 <= len(raw["result"]) <= BLENDER_REPLY_CHARS):
                    message = "Unconfirmed Blender response. Inspect the scene before retrying."
                    outcomes.record("blender", state="unknown", effect="unknown", issue=outcomes.Issue(
                        "BLENDER_OUTCOME_UNKNOWN", "verify", "error", "inspect_first", message, dispatched=True))
                    raise blender.error_type(message)
            elif observe and not strict_prop:
                if receipt == "failed":
                    refused()
                elif receipt == "applied":
                    outcomes.record("blender", effect="applied")
                else:
                    outcomes.record("blender", state="unknown", effect="unknown", issue=outcomes.Issue(
                        "BLENDER_OUTCOME_UNKNOWN", "execute", "error", "inspect_first",
                        "The Blender command has no recognised effect receipt.", dispatched=True))
            data = self._charge_blender_payload(_to_json_safe(raw))
            if (blender.capabilities_snapshot is None and not (read_veto and read_veto.blocked)
                    and not (wire and wire.verdict in ("failed", "unknown"))):
                fallback = fallback.observe(cmd, {"status": "success", "result": data}, params=clean_params)
            return data

        def create_prop(recipe=None, *, mode="plan", if_match=None, target=None):
            """Plan locally, obtain an exact target, or create one new static prop."""
            from blender_prop_recipe import compile_prop_recipe, require_prop_plan, verify_prop_receipt
            from blender_bridge import valid_blender_prop_target

            nonlocal prop_attempted
            if mode not in ("plan", "target", "apply"):
                raise ValueError("Static prop mode must be plan, target or apply.")
            if mode != "apply" and (if_match is not None or target is not None):
                raise ValueError("if_match and target are only valid for apply.")
            if mode == "target" and recipe is not None:
                raise ValueError("The target observation takes no recipe.")
            plan = None if mode == "target" else compile_prop_recipe(recipe)
            if mode == "plan":
                return self._charge_blender_payload(plan["summary"], count_io=False)

            def blocked(code):
                return {"status": "blocked", "effect": "none", "changed": False, "code": code}

            def unknown():
                code = "BLENDER_PROP_STATE_UNVERIFIED"
                outcomes.record("blender_prop", state="unknown", effect="unknown", issue=outcomes.Issue(
                    code, "verify", "error", "inspect_first", "Inspect the scene before retrying static prop creation."))
                return {"status": "unknown", "effect": "unknown", "changed": None,
                        "code": code, "check_before_retry": True}

            def advertised(state):
                return (state.protocol_version == 14 and state.advertises(BLENDER_PROP_TARGET_COMMAND)
                        and state.advertises(BLENDER_PROP_CREATE_COMMAND))

            if mode == "apply":
                require_prop_plan(plan, if_match)
                if type(target) is not str or not _re.fullmatch(r"[0-9a-f]{64}", target):
                    raise ValueError("Use the confirmed active scene target.")
                ws = self._resolve_workspace("")
                if prop_attempted:
                    return blocked("BLENDER_PROP_ALREADY_ATTEMPTED")
                if self.dry_run:
                    return blocked("DRY_RUN_UNSUPPORTED")
                if blender.read_only or not self.allow_writes or not self._is_workspace_writable(ws):
                    return blocked("ACCESS_DENIED_BEFORE_DISPATCH")

            if not (blender.supports_snapshot_audit and blender.supports_read_veto
                    and blender.supports_receipts and blender.capabilities_snapshot is not None):
                return blocked("BLENDER_PROP_COMPANION_UNAVAILABLE")
            state = capabilities()
            if not advertised(state):
                metadata = BlenderReadVeto("get_addon_info")
                try:
                    _dispatch_command("get_addon_info", {}, read_veto=metadata)
                except blender.error_type:
                    return blocked("BLENDER_PROP_COMPANION_UNAVAILABLE")
                state = capabilities()
                if metadata.blocked is not False or not advertised(state):
                    return blocked("BLENDER_PROP_COMPANION_UNAVAILABLE")
            if mode == "target":
                veto = BlenderReadVeto(BLENDER_PROP_TARGET_COMMAND)
                try:
                    raw = _dispatch_command(BLENDER_PROP_TARGET_COMMAND, {}, read_veto=veto)
                except blender.error_type:
                    return blocked("BLENDER_PROP_TARGET_UNAVAILABLE")
                if veto.blocked is not False or not valid_blender_prop_target(raw):
                    return blocked("BLENDER_PROP_TARGET_UNAVAILABLE")
                return raw

            def admission():
                self._check_deadline()
                active = capabilities()
                if (blender.read_only or self.dry_run or not self.allow_writes
                        or not self._is_workspace_writable(ws) or active.generation != state.generation
                        or not advertised(active)):
                    raise SandboxError("Static prop permission or Blender session changed.")

            self._record_project(ws)
            self._consume_write_op(ws)
            attempt = _StagedExport(admission)
            prop_attempted = True
            try:
                raw = _dispatch_command(BLENDER_PROP_CREATE_COMMAND,
                                        {"payload": plan["payload"], "target": target, "if_match": if_match},
                                        prop_guard=attempt)
            except (blender.error_type, SandboxError) as exc:
                return blocked("BLENDER_NOT_DISPATCHED") if getattr(exc, "dispatched", None) is False else unknown()
            if attempt.verdict == "failed" and isinstance(raw, dict):
                return {**blocked(raw["code"]), "status": raw["status"]}
            if attempt.verdict != "applied" or not verify_prop_receipt(plan, raw):
                return unknown()
            outcomes.record("blender_prop", effect="applied")
            box = raw["bounds"]
            dimensions = [round(hi - lo, 6) for lo, hi in zip(box["min"], box["max"])]
            return self._charge_blender_payload(
                {**plan["summary"], "status": "applied", "effect": "applied", "changed": True,
                 "destination": "verified", "geometry_verified": True, "selected_created": raw["selected_created"],
                 "bounds": box, "dimensions": dimensions},
                count_io=False,
            )

        def ping() -> dict[str, Any]:
            res = command("ping", {})
            return res if isinstance(res, dict) else {"pong": bool(res)}

        def addon_info(
            refresh: bool = False, *, probe: bool = False,
            commands: list[str] | tuple[str, ...] | None = None,
        ) -> dict[str, Any]:
            nonlocal addon_info_cache, probe_timed_out
            probe_timed_out = False
            if not isinstance(refresh, bool):
                raise TypeError("refresh must be a bool.")
            if not isinstance(probe, bool):
                raise TypeError("probe must be a bool.")
            requested = validate_probe_commands(commands)
            if requested is not None and not probe:
                raise ValueError("commands requires probe=True.")
            state = capabilities()
            if not refresh and state.metadata_fresh:
                if probe:
                    return self._charge_blender_payload(state.report(requested), count_io=False)
                if addon_info_cache is not None and addon_info_cache[0] == state.generation:
                    return self._charge_blender_payload(_copy.deepcopy(addon_info_cache[1]), count_io=False)
            # Only fetch metadata. A request for command names never grants permission to run them.
            try:
                res = command("get_addon_info", {}, timeout=2.0 if probe else None)
            except SandboxError:
                raise
            except blender.error_type as exc:
                if not probe:
                    raise
                probe_timed_out = isinstance(exc, BlenderDeadlineError) or isinstance(exc.__cause__, TimeoutError)
                state = capabilities()
                if state.metadata_fresh:
                    state = BlenderCapabilities(state.generation)
            else:
                state = capabilities()
                data = res if isinstance(res, dict) else {"result": res}
                addon_info_cache = (state.generation, data if probe else _copy.deepcopy(data))
                if not probe:
                    return data
            if not state.metadata_fresh:
                incomplete("blender_probe", "BLENDER_PROBE_INCOMPLETE", "Blender metadata could not be confirmed.")
            return self._charge_blender_payload(state.report(requested), count_io=False)

        def scene_info(refresh: bool = False) -> dict[str, Any]:
            if not isinstance(refresh, bool):
                raise TypeError("refresh must be a bool.")
            if not refresh and scene_info_cache[0] is not None:
                return self._charge_blender_payload(_copy.deepcopy(scene_info_cache[0]), count_io=False)
            res = command("get_scene_info", {})
            data = res if isinstance(res, dict) else {"result": res}
            scene_info_cache[0] = _copy.deepcopy(data)
            return data

        def list_items(query: str = "", limit: int = 30) -> dict[str, Any]:
            if not isinstance(query, str) or len(query) > MAX_BLENDER_NAME_LEN:
                raise ValueError(f"query must be a string up to {MAX_BLENDER_NAME_LEN} chars.")
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
                raise ValueError("limit must be an integer between 1 and 500.")
            res = command("list_scene_items", {"query": query, "limit": limit})
            return res if isinstance(res, dict) else {"result": res}

        def world_snapshot(
            *, names: list[str] | tuple[str, ...] | None = None,
            fields: list[str] | tuple[str, ...] | None = None, max_items: int | None = None,
        ) -> dict[str, Any]:
            projection = WorldSnapshotProjection(names=names, fields=fields, max_items=max_items)
            state = capabilities()
            if (projection.enabled and blender.supports_read_veto
                    and state.advertises(BLENDER_SNAPSHOT_FILTER_COMMAND)):
                native_veto = BlenderReadVeto(BLENDER_SNAPSHOT_FILTER_COMMAND)
                try:
                    reply = _dispatch_command(BLENDER_SNAPSHOT_FILTER_COMMAND, projection.native_arguments(),
                                              read_veto=native_veto)
                except SandboxError:
                    raise
                except blender.error_type:
                    reply = None  # A discovery mismatch may use the original read-only route.
                result = (projection.from_native(reply) if native_veto.blocked is False
                          and capabilities().generation == state.generation else None)
                if result is not None:
                    if result["truncated"] and result["truncated_reason"] != "max_items":
                        incomplete("blender_snapshot", "BLENDER_SNAPSHOT_INCOMPLETE",
                                   "Blender snapshot is incomplete. Missing names cannot be verified.")
                    return self._charge_blender_payload(result, count_io=False)
            veto = BlenderReadVeto("get_world_state_snapshot") if projection.enabled else None
            try:
                # Charge the full legacy reply before local filtering, without a second I/O charge.
                res = _dispatch_command("get_world_state_snapshot", {}, read_veto=veto)
            except SandboxError:
                raise
            except blender.error_type as exc:
                if not projection.enabled or getattr(exc, "dispatched", None) is False:
                    raise
                result = projection.incomplete("bridge_error")
            else:
                data = res if isinstance(res, dict) else {"result": res}
                if not projection.enabled:
                    return data
                result = projection.project(data, upstream_incomplete=veto.blocked is True)
            if result["truncated"] and result["truncated_reason"] != "max_items":
                incomplete("blender_snapshot", "BLENDER_SNAPSHOT_INCOMPLETE",
                           "Blender snapshot is incomplete. Missing names cannot be verified.")
            return self._charge_blender_payload(result, count_io=False)

        def audit_asset(
            names: list[str] | tuple[str, ...], profile: str = "unity_static",
            max_triangles: int | None = None, expected_size: list[float] | tuple[float, ...] | None = None,
            checks: list[str] | tuple[str, ...] | None = None,
        ) -> dict[str, Any]:
            """Read one snapshot for 1..64 exact names; never verify UV, rig or evaluated geometry.

            At most 256 source rows inspected locally, 10 examples per class and 8192 JSON chars.
            A legacy Blender add-on may send more rows on the wire. Always partial; no editor writes.
            """
            def snapshot(*, names, max_items):
                # The native command has no parameters. These are local selection bounds only.
                observation = BlenderSnapshotRead()
                raw = None
                try:
                    raw = _dispatch_command("get_world_state_snapshot", {}, snapshot_read=observation)
                except SandboxError:
                    raise
                except blender.error_type as exc:
                    if not observation.admitted or getattr(exc, "dispatched", None) is False:
                        raise
                    # Never expose free-form add-on errors as audit facts or retry the RPC.
                evidence = observation.observation
                if evidence is None:
                    evidence = ReadObservation(None, "unknown", None, "snapshot_unavailable")
                return ObservedSnapshot(raw, evidence)

            result = audit_blender_asset(names, profile, max_triangles, expected_size, checks, world_snapshot=snapshot)
            self._check_deadline()
            incomplete("blender_asset_audit", "BLENDER_ASSET_AUDIT_PARTIAL",
                       "Only observed source-object facts are available. The asset is not verified.")
            return self._charge_blender_payload(result, count_io=False)

        def object_info(name: str) -> dict[str, Any]:
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= MAX_BLENDER_NAME_LEN:
                raise ValueError(f"name must be a non-empty string up to {MAX_BLENDER_NAME_LEN} chars.")
            res = command("get_object_info", {"name": name.strip()})
            return res if isinstance(res, dict) else {"result": res}

        def bpy_lookup(
            query: str, *, member: str | None = None, fields: list[str] | tuple[str, ...] | None = None,
            limit: int | None = None,
        ) -> dict[str, Any]:
            if not isinstance(query, str) or not 1 <= len(query.strip()) <= MAX_BLENDER_NAME_LEN:
                raise ValueError(f"query must be a non-empty string up to {MAX_BLENDER_NAME_LEN} chars.")
            projection = BpyLookupProjection(query.strip(), member=member, fields=fields, limit=limit)
            veto = BlenderReadVeto("bpy_api_lookup") if projection.enabled else None
            try:
                # Keep the legacy wire shape and charge the entire reply before selecting fields.
                res = _dispatch_command("bpy_api_lookup", {"query": query.strip()}, read_veto=veto)
            except SandboxError:
                raise
            except blender.error_type as exc:
                if not projection.enabled or getattr(exc, "dispatched", None) is False:
                    raise
                result = projection.project({"success": False})
            else:
                data = res if isinstance(res, dict) else {"result": res}
                if not projection.enabled:
                    return data
                result = projection.project(data, upstream_incomplete=veto.blocked is True)
            if result.get("reason_code") in ("upstream_error", "upstream_incomplete", "unsupported_shape"):
                incomplete("blender_rna", "BLENDER_RNA_INCOMPLETE",
                           "RNA metadata is incomplete. Missing members cannot be verified.")
            return self._charge_blender_payload(result, count_io=False)

        def describe_node(
            bl_idname: str,
            property_overrides: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            if not isinstance(bl_idname, str) or not 1 <= len(bl_idname.strip()) <= MAX_BLENDER_NAME_LEN:
                raise ValueError(f"bl_idname must be a non-empty string up to {MAX_BLENDER_NAME_LEN} chars.")
            params: dict[str, Any] = {"bl_idname": bl_idname.strip()}
            if property_overrides is not None:
                if not isinstance(property_overrides, dict):
                    raise TypeError("property_overrides must be a dict or None.")
                params["property_overrides"] = _to_json_safe(property_overrides)
            res = command("describe_node_type", params)
            return res if isinstance(res, dict) else {"result": res}

        def execute_code(code: str, timeout: float | None = None) -> dict[str, Any]:
            if not isinstance(code, str) or not code.strip():
                raise ValueError("code must be a non-empty Python snippet for Blender.")
            if len(code) > MAX_BLENDER_CODE_LEN:
                raise ValueError(f"code must be up to {MAX_BLENDER_CODE_LEN} chars.")
            res = command("execute_code", {"code": code}, timeout=timeout)
            return res if isinstance(res, dict) else {"executed": True, "result": res}

        native_exec = (blender.supports_snapshot_audit and blender.supports_receipts and blender.supports_read_veto
                       and callable(blender.send_command) and not blender.read_only
                       and self.allow_writes and not self.dry_run)

        def _verified_blender_exec(code, guard=None, *, projection_only=False, asset_probe=False):
            """Private fixed workflows only. Never a replacement for public execute_code."""
            if not native_exec:
                raise SandboxError("A writable native Blender bridge with receipts is required.")
            if projection_only and self._frame_action is None:
                raise SandboxError("Model review requires outcome_version=1.")
            if not isinstance(code, str) or not code.strip() or len(code) > MAX_BLENDER_CODE_LEN:
                raise ValueError("Invalid fixed Blender program.")
            # Transfer already consumed its write budget and supplies its own
            # project, staged path and revocation checks. Other calls must select a project.
            if guard is None:
                ws = self._resolve_workspace()
                self._consume_write_op(ws)

            def check():
                self._check_deadline()
                if guard is not None:
                    guard()
                elif self._editor_read_only(ws):
                    raise SandboxError("Blender project authorization was revoked.")

            check()
            return _dispatch_command("execute_code", {"code": code}, verified=_StagedExport(check),
                                     read_veto=BlenderReadVeto("execute_code"),
                                     projection_only=projection_only, asset_probe=asset_probe)

        def export_scene(
            filepath: str,
            format: str = "glb",
            object_names: list[str] | tuple[str, ...] | None = None,
            selection_only: bool = False,
            apply_modifiers: bool = True,
            timeout: float | None = None,
        ) -> dict[str, Any]:
            if not isinstance(filepath, str) or not 1 <= len(filepath.strip()) <= 1024:
                raise ValueError("filepath must be a non-empty string up to 1024 chars.")
            if not isinstance(format, str) or not format.strip():
                raise ValueError("format must be a non-empty string (e.g. 'glb', 'fbx', 'obj', 'usd').")
            if not isinstance(selection_only, bool):
                raise TypeError("selection_only must be a bool.")
            if not isinstance(apply_modifiers, bool):
                raise TypeError("apply_modifiers must be a bool.")
            params: dict[str, Any] = {
                "filepath": filepath.strip(),
                "format": format.strip().lower(),
                "selection_only": selection_only,
                "apply_modifiers": apply_modifiers,
            }
            if object_names is not None:
                if not isinstance(object_names, (list, tuple)) or not all(isinstance(n, str) for n in object_names):
                    raise TypeError("object_names must be a list/tuple of strings or None.")
                params["object_names"] = list(object_names)
            res = command("export_scene", params, timeout=timeout)
            return res if isinstance(res, dict) else {"result": res}

        def export_selected_mesh_fbx(
            name: str, filepath: str, *, project: str, apply_modifiers: bool = True,
        ) -> dict[str, Any]:
            """Export only the sole active Mesh in Object Mode to a new project-root PF_*.fbx."""
            nonlocal export_guard
            if not native_exec:
                raise SandboxError("Scoped export requires a writable, native Blender bridge.")
            if (type(name) is not str or not 1 <= len(name) <= 200 or not name.strip()
                    or not name.isprintable() or type(apply_modifiers) is not bool):
                raise ValueError("Provide one exact Blender mesh name and a boolean apply_modifiers.")
            if type(project) is not str or not project.strip():
                raise ValueError("Select an explicit writable project.")
            if (type(filepath) is not str or not filepath.startswith("PF_") or not filepath.endswith(".fbx")
                    or not 1 <= len(filepath[3:-4]) <= 61
                    or not all(c.isascii() and (c.isalnum() or c in "_-") for c in filepath[3:-4])):
                raise ValueError("Use a new PF_*.fbx directly in the project root, outside Assets.")
            ws = self._resolve_workspace(project)
            root = ws.root.resolve(strict=True)
            if any(part.casefold() == "assets" for part in root.parts):
                raise SandboxError("Scoped export requires a workspace outside Unity Assets.")
            root_id = root.stat()

            def check_target():
                self._check_deadline()
                if not _transfer_writable(ws):
                    raise SandboxError("The selected project is read-only.")
                if ws.root.resolve(strict=True) != root or not os.path.samestat(root.stat(), root_id):
                    raise SandboxError("Scoped export workspace changed.")
                ws._new_target(filepath)
                ws._new_target(filepath + ".meta")

            check_target()
            metadata = BlenderReadVeto("get_addon_info")
            _dispatch_command("get_addon_info", {}, read_veto=metadata)
            state = capabilities()
            if (metadata.blocked is not False or state.protocol_version != 14
                    or not state.advertises(BLENDER_SELECTED_MESH_FEATURE)):
                raise SandboxError("The Blender add-on has not negotiated scoped FBX export.")
            self._consume_write_op(ws)
            with tempfile.TemporaryDirectory(dir=ws.root, prefix=".mcp-fbx-", ignore_cleanup_errors=True) as tmp:
                staged = Path(tmp) / filepath
                relative = staged.relative_to(ws.root).as_posix()
                parent_id = staged.parent.stat()

                def check_generation():
                    current = capabilities()
                    if current.generation != state.generation or not current.advertises(BLENDER_SELECTED_MESH_FEATURE):
                        raise SandboxError("Blender export session changed; do not retry automatically.")

                def guard():
                    check_target()
                    check_generation()
                    if not os.path.samestat(staged.parent.stat(), parent_id):
                        raise SandboxError("Private export staging changed.")
                    ws._new_target(relative)

                attempt = _StagedExport(guard)
                params = {"filepath": str(staged), "format": "fbx", "selection_only": True,
                          "expected_active_mesh": name, "apply_modifiers": apply_modifiers}
                export_guard = attempt
                try:
                    reply = _dispatch_command("export_scene", params)
                finally:
                    export_guard = None
                if (attempt.verdict != "applied"
                        or not isinstance(reply, dict) or not _native_export_matches(reply, params)):
                    raise SandboxError("Staged FBX not confirmed. Nothing published. Inspect before retrying.")

                # Independent read after the fixed handler's before/after context check.
                veto = BlenderReadVeto("get_world_state_snapshot")
                observed = _dispatch_command("get_world_state_snapshot", {}, read_veto=veto)
                if (veto.blocked is not False or not isinstance(observed, dict)
                        or observed.get("snapshot_source") != "native" or observed.get("selected") != [name]
                        or type(observed.get("selected_count")) is not int or observed["selected_count"] != 1
                        or observed.get("selected_truncated") is not False):
                    raise SandboxError("Blender selection readback failed. Nothing published.")
                with self._write_guard(), self._measure("fs", "publish_selected_fbx"):
                    check_target()
                    check_generation()
                    if not os.path.samestat(staged.parent.stat(), parent_id):
                        raise SandboxError("Private export staging changed.")
                    item = ws._file(relative).stat()
                    if not 0 < item.st_size == reply["bytes"] <= BLENDER_SELECTED_MESH_FILE_LIMIT or item.st_nlink != 1:
                        raise SandboxError("Staged FBX does not match its receipt.")
                    self._consume_io(item.st_size)
                    version = ws._read(relative, expected_size=item.st_size)
                    if (not os.path.samestat(item, version.info) or version.sha256 != reply["sha256"]
                            or not version.raw.startswith(b"Kaydara FBX Binary  \x00\x1a\x00")):
                        raise SandboxError("Staged FBX hash or header did not match. Nothing published.")
                    check_target()
                    try:
                        ws.move_file(relative, filepath)
                    except (WorkspaceError, OSError) as exc:
                        outcomes.record("blender.export_selected_mesh_fbx", state="unknown", effect="unknown",
                                        issue=outcomes.Issue("SCOPED_FBX_PUBLICATION_UNKNOWN", "publish", "error",
                                                             "inspect_first", "Inspect the destination before retrying.",
                                                             dispatched=True))
                        raise SandboxError("FBX publication was not acknowledged. Inspect the destination before retrying.") from exc
                    outcomes.record("blender.export_selected_mesh_fbx", effect="applied")
                    self._record_target("create_file", filepath)
                return {"path": filepath, "exported": [name], "bytes": reply["bytes"], "sha256": reply["sha256"],
                        "written": True, "selection_unchanged": True, "imported": False, "scene_saved": False}

        def clear_scene(
            keep_cameras: bool = False,
            keep_lights: bool = False,
            purge_orphans: bool = False,
            timeout: float | None = None,
            *,
            scope: str | None = None,
            collection: str | None = None,
            mode: str = "plan",
            if_match: str | None = None,
            confirm_global: bool = False,
        ) -> dict[str, Any]:
            reject_clear_scene(scope)

        def _transfer_json(text):
            def unique(pairs):
                obj = dict(pairs)
                if len(obj) != len(pairs):
                    raise ValueError("Ambiguous editor observation.")
                return obj

            self._charge_memory(len(text.encode("utf-8")))
            return _to_json_safe(_json.loads(text, object_pairs_hook=unique))

        def _transfer_payload(raw, *, resource=False):
            """Only accept one complete authoritative payload. Never recover a partial first block."""
            if not isinstance(raw, dict):
                return None
            keys = ("contents",) if resource else ("structured_content", "content")
            header = {k: v for k, v in raw.items() if k not in keys}
            status = _transfer_state(header)
            if status is False or any(header.get(k) is False for k in ("exported", "published", "imported")):
                return {"success": False}
            if (status is not True or header.get("tool", "execute_code") != "execute_code"
                    or any(k in header for k in ("data", "result", "placed", "created", "imported"))):
                return None
            blocks = raw.get("contents" if resource else "content", [])
            if not isinstance(blocks, (list, tuple)) or any(_transfer_state(b) is not True for b in blocks):
                return None
            body = None if resource else raw.get("structured_content")
            text = "\n".join(b["text"] for b in blocks if isinstance(b.get("text"), str))
            if body is None or text.lstrip().startswith(("{", "[")):
                decoded = _transfer_json(text)
                if body is not None and _json.dumps(decoded, sort_keys=True) != _json.dumps(body, sort_keys=True):
                    return None
                body = decoded
            return body

        def _transfer_writable(ws):
            # Unity's execute_code also applies the active workspace's registry policy.
            return (self._is_workspace_writable(ws) and
                    (self.workspace is None or self.workspace is ws or self._is_workspace_writable(self.workspace)))

        def _transfer_resource(uri):
            read = self.namespaces["unity"]._members["read_resource"]
            reply = read(uri, refresh=True)
            if not isinstance(reply, dict) or reply.get("uri", uri) != uri:
                return None
            item = _transfer_payload(reply, resource=True)
            if _transfer_state(item) is not True:
                return None
            data = item.get("data", item)
            if (_transfer_state(data) is not True or "result" in item or "result" in data
                    or "data" in data):
                return None
            # Unity resources may repeat scene facts on the envelope. Neither
            # a conflicting copy nor a second result branch is authoritative.
            if data is not item:
                for key in ("ready", "assets", "scenePath", "sceneHandle"):
                    if key in item and (key not in data or type(item[key]) is not type(data[key])
                                        or item[key] != data[key]):
                        return None
            return item

        def _plan_scene(ws):
            # U02 resources are the only approved editor reads for planning. Never stop
            # Play, call execute_code or invent a scene handle when the resource omits it.
            try:
                info = _transfer_resource("mcpforunity://project/info")
                if info is None:
                    return None, None
                identity = parse_project_identity(info, ws)
                if identity is None:
                    known = any(k in part for part in (info, info.get("data", info))
                                for k in ("project_root", "projectRoot"))
                    return None, "SCENE_DENIED" if known else None
                if not _transfer_writable(ws):
                    return None, "READ_ONLY"
                when = time.monotonic()
                raw = _transfer_resource("mcpforunity://editor/state")
                state = parse_editor_state(raw, now=when)
                if not state.current(now=time.monotonic(), max_age=10.0):
                    return None, None
                if not state.stable_edit:
                    return None, "SCENE_NOT_READY"
                if state.scene is None:
                    return None, None
                if not matches_editor_context(ws, identity, state):
                    return None, "SCENE_DENIED"
                data = raw.get("data", raw)
                editor = data.get("editor", {})
                if (state.scene_path and data.get("scenePath") == state.scene_path and
                        all(_transfer_state(section) is True for section in (
                            editor, editor.get("active_scene", {}), editor.get("play_mode", {})))):
                    return data, None
            except SandboxError:
                raise
            except (self.unity.error_type, AttributeError, TypeError, ValueError, OSError, RecursionError):
                pass  # Missing/incomplete resources are unknown, not an invitation to execute C#.
            return None, None

        def plan_transfer(
            object_names: list[str] | tuple[str, ...], asset_path: str, position=(0, 0, 0),
            name: str = "", project: str = "", apply_modifiers: bool = True, *,
            profile: str = "legacy", probe: bool = True, check_objects: bool = True,
        ) -> dict[str, Any]:
            ws = self._resolve_workspace(project)
            configured = bool(self.unity and callable(blender.send_command)
                              and (self.unity.read_only or callable(self.unity.call_tool)))

            def inspect(**observations):
                self._consume_io()
                writable = bool(configured and not blender.read_only and not self.unity.read_only
                                and _transfer_writable(ws))
                return inspect_transfer(
                    ws, object_names, asset_path, position, name, apply_modifiers, configured=configured,
                    writable=writable, dry_run=self.dry_run, profile=profile, probe=probe,
                    check_objects=check_objects, **observations,
                )

            result = inspect()
            if probe and result["decision"] != "blocked":
                try:
                    caps = addon_info(probe=True, commands=["export_scene"])
                except SandboxError as exc:
                    self._check_deadline()
                    if not isinstance(exc.__cause__, TimeoutError):
                        raise
                    result = inspect(probe_timeout=True)
                else:
                    result = inspect(capabilities=caps, probe_timeout=probe_timed_out)
                    if not probe_timed_out and result["decision"] != "blocked" and caps["reachable"]:
                        observed = time.monotonic()
                        scene, denial = _plan_scene(ws)
                        result = inspect(capabilities=caps, scene=scene)
                        if denial:
                            result.update(decision="blocked", reason_code=denial)
                        elif (result["decision"] != "blocked" and check_objects
                              and all(len(n) <= MAX_BLENDER_NAME_LEN for n in object_names)):
                            objects = world_snapshot(names=object_names, fields=["name"], max_items=256)
                            # A reconnect during the snapshot invalidates earlier evidence.
                            current = capabilities().report(["export_scene"])
                            if time.monotonic() - observed >= 10.0:
                                scene = None
                            result = inspect(capabilities=current, snapshot=objects, scene=scene)
            return self._charge_blender_payload(result, count_io=False)

        class _TransferStop(WorkspaceError):
            def __init__(self, code, message, *, unknown=False):
                super().__init__(message)
                self.code, self.unknown = code, unknown

        def to_unity(
            object_names: list[str] | tuple[str, ...],
            asset_path: str,
            position=(0, 0, 0),
            name: str = "",
            project: str = "",
            apply_modifiers: bool = True,
            *, report: bool = False, profile: str = "legacy", asset_only: bool = False,
        ) -> dict[str, Any]:
            """Asset-only verified mode publishes one selected Mesh, never places it."""
            nonlocal export_guard
            if type(report) is not bool:
                raise TypeError("report must be a bool.")
            if type(asset_only) is not bool:
                raise TypeError("asset_only must be a bool.")
            if asset_only and (profile != "verified" or not report):
                raise ValueError("asset_only requires profile='verified' and report=True.")
            if profile not in ("legacy", "verified") or (profile == "verified" and not report):
                raise ValueError("Use profile='legacy' or profile='verified' with report=True.")
            if (self.dry_run or not self.allow_writes or blender.read_only or not self.unity or self.unity.read_only
                    or not callable(self.unity.call_tool) or not callable(blender.send_command)):
                raise SandboxError("blender.to_unity requires writable Blender and Unity bridges and dry_run=False.")
            path, label = validate_transfer(object_names, asset_path, position, name, apply_modifiers)
            ws = self._resolve_workspace(project, path=None if report else "Assets")
            if not _transfer_writable(ws):
                raise SandboxError(f"Project '{ws.root.name}' is read-only.")
            proof = None
            if profile == "verified":
                from verified_transfer import ASSET_ONLY_FILE_LIMIT, ASSET_ONLY_PATH, ASSET_ONLY_STAGE, VerifiedTransfer
                if asset_only and (not ASSET_ONLY_PATH.fullmatch(path) or name or list(position) != [0, 0, 0]):
                    raise ValueError("Use a new Assets/ProjectFilesStaging/PF_*.fbx without placement arguments.")
                proof = VerifiedTransfer(object_names, position, apply_modifiers, _TransferStop, asset_only=asset_only)
            stages = {}
            step = "preflight"

            def asset_context(expected=None):
                # Existing resource reads only. Don't touch the active scene even if it is dirty or untitled.
                identity = parse_project_identity(_transfer_resource("mcpforunity://project/info"), ws)
                if identity is None or (expected is not None and identity != expected):
                    raise _TransferStop("UNITY_PROJECT_UNCONFIRMED", "Unity project identity not confirmed.")
                when = time.monotonic()
                state = parse_editor_state(_transfer_resource("mcpforunity://editor/state"), now=when)
                if (not state.current(now=time.monotonic(), max_age=10.0) or not state.stable_edit
                        or state.project_root not in (None, identity.root)
                        or (identity.instance and state.instance and state.instance != identity.instance)):
                    raise _TransferStop("UNITY_EDIT_MODE_UNCONFIRMED", "Unity stable Edit Mode not confirmed.")
                return identity

            def observe_import():
                inventory = self.namespaces["unity"]._members.get("asset_inventory")
                if not callable(inventory):
                    return None
                try:
                    ensure_access(new=False)
                    meta_path = path + ".meta"
                    _, sidecar = ws._target(meta_path, missing_leaf=True)
                    if sidecar is None or not 0 < sidecar.st_size <= ASSET_ONLY_FILE_LIMIT:
                        return None
                    observed = inventory(path, limit=100, project=project)
                    ensure_access(new=False)
                    sidecar = ws._file(meta_path).stat()
                    if not 0 < sidecar.st_size <= ASSET_ONLY_FILE_LIMIT:
                        return None
                    self._consume_io(sidecar.st_size)
                    version = ws._read(meta_path, expected_size=sidecar.st_size)
                    if (not isinstance(observed, dict) or not os.path.samestat(sidecar, version.info)
                            or version.sha256 != observed.get("meta_sha256")):
                        return None
                    return observed
                except SandboxError:
                    raise
                except (self.unity.error_type, WorkspaceError, ValueError, OSError, RecursionError):
                    # Auto-import is asynchronous. Never execute an importer, refresh or retry a write here.
                    return None

            def same_asset(relative):
                current = ws._file(relative).stat()
                return (os.path.samestat(current, staged_info) and current.st_size == staged_info.st_size
                        and current.st_mtime_ns == staged_info.st_mtime_ns
                        and (proof is None or proof.matches(ws, relative, current, self._consume_io)))

            def ensure_access(*, new):
                self._check_deadline()
                if not _transfer_writable(ws):
                    raise _TransferStop("READ_ONLY", "Project write access was revoked.")
                if asset_only:
                    if not os.path.samestat(ws._directory(ASSET_ONLY_STAGE).stat(), stage_parent):
                        raise _TransferStop("ASSET_DESTINATION_CHANGED", "Staging directory changed.")
                else:
                    check_scene(ws, scene, path)
                if new:
                    ws._new_target(path, create_parents=not asset_only)
                    ws._new_target(path + ".meta", create_parents=not asset_only)
                elif not same_asset(path):
                    raise _TransferStop("ASSET_CHANGED", "Published asset changed before verification." if asset_only
                                        else "Published asset changed before placement.")

            def confirm(limit):
                def permitted():
                    ensure_access(new=False)
                    return time.monotonic() < limit

                if not permitted():
                    raise _TransferStop("PLACEMENT_NOT_SENT", "Placement deadline expired.")
                return time.monotonic(), permitted

            def observe_scene(previous=None):
                raw = _transfer_payload(self._transfer_cs(SCENE_INFO))
                for key in ("data", "result"):
                    if _transfer_state(raw) is not True:
                        break
                    if key in raw:
                        if "ready" in raw or ("data" in raw and "result" in raw):
                            raise _TransferStop("SCENE_UNKNOWN", "Ambiguous Unity scene check.")
                        raw = raw[key]
                        if isinstance(raw, str):
                            raw = _transfer_json(raw)
                if _transfer_state(raw) is not True or "data" in raw or "result" in raw:
                    raise _TransferStop("SCENE_UNKNOWN", "Unity scene check was incomplete.")
                check_scene(ws, raw, path)
                if (raw["scenePath"] or report) and _transfer_scene(ws, raw, path, None) != "ready":
                    raise _TransferStop("SCENE_UNKNOWN", "Unity scene is not confirmed in scope.")
                if previous is not None and any(raw[k] != previous[k] for k in ("assets", "scenePath", "sceneHandle")):
                    raise _TransferStop("SCENE_CHANGED", "Unity scene changed during transfer.")
                return raw

            def record_failure(code, unknown):
                partial = bool(stages.get("published") or stages.get("exported"))
                outcomes.record("blender.to_unity", state="unknown" if unknown else "failed",
                                effect="unknown" if unknown else "partial" if partial else "none",
                                issue=outcomes.Issue(code, step, "error",
                                                     "inspect_first" if unknown or partial else "after_fix",
                                                     "Transfer incomplete. Check the asset and scene before retrying."))

            try:
                self._consume_io()
                initial = inspect_transfer(
                    ws, object_names, path, position, label, apply_modifiers,
                    configured=True, writable=True, dry_run=False, check_objects=False,
                    profile=profile if asset_only else "legacy", probe=not asset_only,
                    capabilities=None if asset_only else capabilities().report(["export_scene"]),
                )
                if initial["decision"] == "blocked":
                    raise _TransferStop(initial["reason_code"], "FBX transfer blocked: " + initial["reason_code"])
                if asset_only:
                    stage_parent = ws._directory(ASSET_ONLY_STAGE).stat()
                    identity = asset_context()
                if proof is not None:
                    if not native_exec:
                        raise _TransferStop("EXPORT_PROOF_UNAVAILABLE", "A native Blender bridge is required.")
                    veto = BlenderReadVeto("get_addon_info")
                    info = _dispatch_command("get_addon_info", {}, read_veto=veto)
                    proof.bind(info, capabilities, veto.blocked)
                if not asset_only:
                    scene = observe_scene()
                    place = (proof.placement_code(scene, path, label) if proof is not None
                             else placement_code(scene, path, label, position))
                self._consume_write_op(ws)
                ensure_access(new=True)
                # Never hold the workspace lock across a bridge call.
                with tempfile.TemporaryDirectory(dir=ws.root, prefix=".mcp-fbx-") as tmp:
                    staged = Path(tmp) / Path(path).name
                    attempt = _StagedExport(lambda: ensure_access(new=True))
                    step = "export"
                    if proof is not None:
                        stage_rel = staged.relative_to(ws.root).as_posix()

                        def guarded():
                            ensure_access(new=True)
                            ws._new_target(stage_rel, create_parents=False)

                        reply = proof.export(staged, _verified_blender_exec, guarded, attempt.check)
                    else:
                        export_guard = attempt
                        try:
                            reply = export_scene(str(staged), format="fbx", object_names=object_names,
                                                 apply_modifiers=apply_modifiers)
                        finally:
                            export_guard = None
                    if reply.get("status") in ("succeeded", "complete", "done", "executed", "exported"):
                        reply = dict(reply, status="ok")
                    status = _transfer_state(reply)
                    if status is False or reply.get("exported") is False or reply.get("errors"):
                        if report:
                            raise _TransferStop("EXPORT_FAILED", "Blender rejected the export.")
                        raise blender.error_type(f"Blender FBX export failed: {str(reply)[:500]}")
                    # The native add-on echoes the exact supplied string. Never resolve
                    # or stat a returned path: validate only our own staged file via ws.
                    native = isinstance(reply.get("exported"), list)
                    if (status is not True or (not native and reply.get("exported", True) is not True)
                            or any(k in reply and reply[k] != str(staged) for k in ("path", "filepath"))
                            or any(k in reply for k in ("result", "data"))):
                        raise _TransferStop("EXPORT_UNKNOWN", "Blender FBX export unconfirmed.", unknown=True)
                    if attempt.verdict == "failed":
                        raise _TransferStop("EXPORT_FAILED", "Blender rejected the export.")
                    if proof is None and attempt.verdict != "applied":
                        raise _TransferStop("EXPORT_UNKNOWN", "Blender FBX export unconfirmed. Inspect before retrying.",
                                            unknown=True)
                    relative = staged.relative_to(ws.root).as_posix()
                    staged_info = ws._file(relative).stat()
                    size = staged_info.st_size
                    if not size or (reply.get("bytes") is not None and
                                    (type(reply["bytes"]) is not int or reply["bytes"] != size)):
                        if native:
                            raise _TransferStop("EXPORT_UNKNOWN", "Staged FBX size differs from receipt.", unknown=True)
                        raise _TransferStop("EXPORT_INCOMPLETE", "Blender produced an empty or incomplete FBX.")
                    stages["exported"] = True
                    if (proof is None and native) or (proof is not None and proof.restored is not True):
                        # Protocol 14 receipts confirm export, not restoration of
                        # the add-on's selection, active object or mode changes.
                        raise _TransferStop(
                            "EXPORT_RESTORE_UNVERIFIED",
                            "Blender exported to staging, but may have changed editor state. "
                            "Nothing was published to Unity. Inspect before retrying.",
                            unknown=True,
                        )
                    step = "publish"
                    ensure_access(new=True)
                    if asset_only:
                        asset_context(identity)
                    elif report:
                        observe_scene(scene)
                    with self._write_guard(), self._measure("fs", "publish_fbx"):
                        ensure_access(new=True)
                        if asset_only:
                            proof._assert_current()
                        else:
                            dest = ws._new_target(path, create_parents=True)
                            for folder in ws._ensure_missing_parents(dest):
                                self._record_target("create_dir", folder)
                                ws._cache_invalidate(folder)
                        ensure_access(new=True)
                        if not same_asset(relative):
                            raise _TransferStop("ASSET_CHANGED", "Staged asset changed before publication.")
                        try:
                            ws.move_file(relative, path)
                        except (WorkspaceError, OSError):
                            # An adapter may lose its acknowledgement after the exclusive move.
                            try:
                                if same_asset(path):
                                    stages["published"] = True
                            except (WorkspaceError, OSError):
                                pass
                            raise
                        stages["published"] = True
                        outcomes.record("publish_fbx", effect="applied")
                        self._record_target("create_file", path)
                if asset_only:
                    step = "verify_import"
                    result = proof.asset_report(path, stages, inventory=observe_import())
                    return self._charge_blender_payload({**result, "bytes": size}, count_io=False)
                step = "placement"
                ensure_access(new=False)
                if report:
                    observe_scene(scene)
                reply = self._transfer_cs(place, guard=confirm)
                raw = _transfer_payload(reply)
                evidence = placement_evidence(raw)
                if evidence.get("placed") is True:
                    placed = unity_result(raw, "placement")
                    identity = {"scene": scene["scenePath"], "scenePath": scene["scenePath"],
                                "sceneHandle": scene["sceneHandle"], "assets": scene["assets"]}
                    # Only the known wrapper chain and the trusted placement leaf,
                    # never arbitrary nested game data, can identify this placement.
                    conflict = any(type(node[key]) is not type(value) or node[key] != value
                                   for node in (reply, raw, raw.get("data"), placed) if isinstance(node, dict)
                                   for key, value in identity.items() if key in node)
                    if conflict or placed.get("name", label) != label or placed.get("asset_path", path) != path:
                        raise _TransferStop("PLACEMENT_UNKNOWN", "Unexpected placement identity.", unknown=True)
                    if proof is not None:
                        proof.inspect_placement(placed, scene, path, label, evidence)
                if report:
                    result = transfer_report(path, **stages, **evidence)
                    if proof is not None:
                        result = proof.report(result)
                    if result["errors"]:
                        record_failure(result["errors"][0], result["operation_ok"] is None)
                    return self._charge_blender_payload({**result, "bytes": size}, count_io=False)
                if evidence.get("placed") is not True:
                    raise _TransferStop("PLACEMENT_UNKNOWN", "Unity did not confirm placement.", unknown=True)
                return {**placed, "asset_path": path, "bytes": size, "scene_saved": False}
            except (blender.error_type, self.unity.error_type, ValueError, OSError, RecursionError) as exc:
                if isinstance(exc, SandboxError):
                    raise  # Never turn a budget, cancellation or policy violation into script success.
                if isinstance(exc, _TransferStop):
                    code, uncertain = exc.code, exc.unknown
                elif step == "export" and attempt.verdict == "failed":
                    # A structured wire refusal raised a bridge exception; preserve it for legacy callers.
                    code, uncertain = "EXPORT_FAILED", False
                else:
                    uncertain = (step in ("placement", "export") and not isinstance(exc, WorkspaceError)
                                 and getattr(exc, "dispatched", None) is not False
                                 and getattr(exc, "code", None) != "UNITY_OPERATION_FAILED")
                    code = step.upper() + ("_UNKNOWN" if uncertain else "_FAILED")
                record_failure(code, uncertain)
                if not report:
                    if stages.get("published"):
                        raise WorkspaceError(
                            f"FBX already written to {path}. Check the scene before retrying placement. {exc}"
                        ) from exc
                    raise
                if asset_only:
                    return self._charge_blender_payload(
                        proof.asset_report(path, stages, error=code, uncertain=uncertain), count_io=False)
                result = transfer_report(path, **stages, operation_ok=None if uncertain else False, errors=(code,))
                if proof is not None:
                    result = proof.report(result)
                return self._charge_blender_payload(result, count_io=False)

        for _fn_name, _fn_obj in (
            ("ping", ping),
            ("addon_info", addon_info),
            ("scene_info", scene_info),
            ("list_items", list_items),
            ("world_snapshot", world_snapshot),
            ("object_info", object_info),
            ("bpy_lookup", bpy_lookup),
            ("describe_node", describe_node),
            ("execute_code", execute_code),
            ("clear_scene", clear_scene),
            ("export_scene", export_scene),
            ("plan_transfer", plan_transfer),
            ("command", command),
        ):
            _fn_obj.__qualname__ = f"blender.{_fn_name}"

        blender_ns = _SafeNamespace(
            "blender",
            {
                "address": blender.address,
                "read_only": blender.read_only,
                "ping": ping,
                "addon_info": addon_info,
                "scene_info": scene_info,
                "list_items": list_items,
                "world_snapshot": world_snapshot,
                "object_info": object_info,
                "bpy_lookup": bpy_lookup,
                "describe_node": describe_node,
                "execute_code": execute_code,
                "clear_scene": clear_scene,
                "export_scene": export_scene,
                "plan_transfer": plan_transfer,
                "command": command,
            },
            kind="blender",
        )
        aliases = {
            "blender_ping": ping,
            "blender_addon_info": addon_info,
            "blender_scene_info": scene_info,
            "blender_list_items": list_items,
            "blender_world_snapshot": world_snapshot,
            "blender_object_info": object_info,
            "blender_bpy_lookup": bpy_lookup,
            "blender_describe_node": describe_node,
            "blender_execute_code": execute_code,
            "blender_clear_scene": clear_scene,
            "blender_export_scene": export_scene,
            "blender_plan_transfer": plan_transfer,
            "blender_command": command,
        }
        self._install_api("blender", blender_ns._members, {"create_prop": create_prop})
        if native_exec:
            export_selected_mesh_fbx.__qualname__ = "blender.export_selected_mesh_fbx"
            blender_ns._members["export_selected_mesh_fbx"] = export_selected_mesh_fbx
            from blender_assets import build_asset_api
            from blender_visual import build_visual_api

            def projection_action(fn):
                # Unity and Blender share six requested wire slots. Keep Unity's
                # legacy image numbering local; the sealed manifest gives wire indices.
                def update(review):
                    before = len(review._requested_blocks)
                    value = fn(review)
                    return value, len(review._requested_blocks) - before

                value, added = self._frame_action(update)
                self._projection_slots += max(0, added)
                return value

            # These three methods are bound to inspection/planning only. A future
            # apply route needs its own dispatch policy, without the probe marker.
            self._install_api("blender", blender_ns._members, build_asset_api(
                execute_code=lambda code: _verified_blender_exec(code, asset_probe=True),
                allow_apply=False,
            ))
            self._install_api("blender", blender_ns._members, build_visual_api(
                execute_code=lambda code: _verified_blender_exec(code, projection_only=True),
                frame_review=projection_action if self._frame_action is not None else None,
                check=self._check_deadline,
            ))
        if blender.supports_snapshot_audit:
            audit_asset.__qualname__ = "blender.audit_asset"
            blender_ns._members["audit_asset"] = audit_asset
        if self.unity and not self.unity.read_only and not blender.read_only and self.allow_writes:
            to_unity.__qualname__ = "blender.to_unity"
            blender_ns._members["to_unity"] = to_unity
            aliases["blender_to_unity"] = to_unity
        return blender_ns, aliases

    def _consume_diag_call(self) -> float:
        self._check_deadline()
        self.diag_calls += 1
        if self.diag_calls > self.max_diag_calls:
            raise outcomes.tag_failure(SandboxError(f"Script exceeded maximum diagnostic calls ({self.max_diag_calls})."), "LIMIT_EXCEEDED")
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
        def check_regex(pattern: Any, string: Any, flags: Any) -> tuple[str, int]:
            self._check_deadline()
            if isinstance(pattern, _SafeNamespace) and pattern._kind == "Pattern":
                if not isinstance(flags, int) or isinstance(flags, bool):
                    raise SandboxError("Only re.IGNORECASE, re.MULTILINE, and re.DOTALL flags are allowed.")
                if flags != 0:
                    raise ValueError("cannot process flags argument with a compiled pattern")
                pat_str = pattern._members.get("pattern")
                pat_flags = pattern._members.get("flags", 0)
            else:
                pat_str = pattern
                pat_flags = flags
            if not isinstance(pat_str, str) or len(pat_str) > MAX_REGEX_LEN:
                raise SandboxError(f"Regex pattern must be a string up to {MAX_REGEX_LEN} chars.")
            if not isinstance(string, str) or len(string) > MAX_STRING_LEN:
                raise SandboxError("Regex input string is invalid or too long.")
            if not isinstance(pat_flags, int) or isinstance(pat_flags, bool) or (pat_flags & ~_ALLOWED_RE_FLAGS):
                raise SandboxError("Only re.IGNORECASE, re.MULTILINE, and re.DOTALL flags are allowed.")
            return pat_str, pat_flags

        def re_search(pattern: Any, string: str, flags: int = 0) -> _SafeMatch | None:
            pat_str, checked_flags = check_regex(pattern, string, flags)
            match = _re.search(pat_str, string, checked_flags)
            self._check_deadline()
            return _SafeMatch(match) if match is not None else None

        def re_match(pattern: Any, string: str, flags: int = 0) -> _SafeMatch | None:
            pat_str, checked_flags = check_regex(pattern, string, flags)
            match = _re.match(pat_str, string, checked_flags)
            self._check_deadline()
            return _SafeMatch(match) if match is not None else None

        def re_fullmatch(pattern: Any, string: str, flags: int = 0) -> _SafeMatch | None:
            pat_str, checked_flags = check_regex(pattern, string, flags)
            match = _re.fullmatch(pat_str, string, checked_flags)
            self._check_deadline()
            return _SafeMatch(match) if match is not None else None

        def re_findall(pattern: Any, string: str, flags: int = 0) -> list[Any]:
            pat_str, checked_flags = check_regex(pattern, string, flags)
            results: list[Any] = []
            for match in _re.finditer(pat_str, string, checked_flags):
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

        def re_finditer(pattern: Any, string: str, flags: int = 0) -> list[_SafeMatch]:
            pat_str, checked_flags = check_regex(pattern, string, flags)
            results: list[_SafeMatch] = []
            for match in _re.finditer(pat_str, string, checked_flags):
                self._tick()
                results.append(_SafeMatch(match))
                self._charge_slots(1, per_slot=64)
                if len(results) > MAX_CONTAINER_LEN:
                    raise SandboxError(f"re.finditer exceeded {MAX_CONTAINER_LEN} matches.")
            self._check_deadline()
            return results

        def re_sub(pattern: Any, repl: Any, string: str, count: int = 0, flags: int = 0) -> str:
            pat_str, checked_flags = check_regex(pattern, string, flags)
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise SandboxError("re.sub count must be a non-negative integer.")
            if isinstance(repl, str):
                _check_string(repl)
                result = _re.sub(pat_str, repl, string, count=count, flags=checked_flags)
            elif isinstance(repl, _UserFunction) or callable(repl):
                def _callback(match: _re.Match[str]) -> str:
                    self._tick()
                    replaced = self._call(repl, [_SafeMatch(match)], {})
                    if not isinstance(replaced, str):
                        raise TypeError("re.sub replacement callback must return str.")
                    return self._charge_string(replaced)
                result = _re.sub(pat_str, _callback, string, count=count, flags=checked_flags)
            else:
                raise TypeError("re.sub repl must be str or callable.")
            self._check_deadline()
            return self._charge_string(result)

        def re_split(pattern: Any, string: str, maxsplit: int = 0, flags: int = 0) -> list[Any]:
            pat_str, checked_flags = check_regex(pattern, string, flags)
            if not isinstance(maxsplit, int) or isinstance(maxsplit, bool) or maxsplit < 0:
                raise SandboxError("re.split maxsplit must be a non-negative integer.")
            parts = _re.split(pat_str, string, maxsplit=maxsplit, flags=checked_flags)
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

        def re_compile(pattern: str, flags: int = 0) -> _SafeNamespace:
            self._check_deadline()
            if not isinstance(pattern, str) or len(pattern) > MAX_REGEX_LEN:
                raise SandboxError(f"Regex pattern must be a string up to {MAX_REGEX_LEN} chars.")
            if not isinstance(flags, int) or isinstance(flags, bool) or (flags & ~_ALLOWED_RE_FLAGS):
                raise SandboxError("Only re.IGNORECASE, re.MULTILINE, and re.DOTALL flags are allowed.")
            compiled = _re.compile(pattern, flags)
            pat_str = compiled.pattern
            pat_flags = flags
            return _SafeNamespace(
                "Pattern",
                {
                    "pattern": pat_str,
                    "flags": pat_flags,
                    "search": lambda string: re_search(pat_str, string, pat_flags),
                    "match": lambda string: re_match(pat_str, string, pat_flags),
                    "fullmatch": lambda string: re_fullmatch(pat_str, string, pat_flags),
                    "findall": lambda string: re_findall(pat_str, string, pat_flags),
                    "finditer": lambda string: re_finditer(pat_str, string, pat_flags),
                    "sub": lambda repl, string, count=0: re_sub(pat_str, repl, string, count=count, flags=pat_flags),
                    "split": lambda string, maxsplit=0: re_split(pat_str, string, maxsplit=maxsplit, flags=pat_flags),
                },
                kind="Pattern",
            )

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
                "compile": re_compile,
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
            # Count the complete output, but never buffer more than the prefix.
            def append(part: str) -> None:
                remaining = MAX_STDOUT_CHARS - self.stdout_chars
                if remaining > 0 and part:
                    self.stdout_parts.append(part[:remaining])
                self.stdout_chars += len(part)

            for index, arg in enumerate(args):
                if index:
                    append(sep)
                append(str(arg))
            append(end)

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

    def execute(self, code: str, *, compact_oversize: bool = False) -> dict[str, Any]:
        return self._execute_tree(self._prepare(code), compact_oversize=compact_oversize)

    def _prepare(self, code: str) -> ast.Module:
        self._check_deadline()
        if not isinstance(code, str) or not code.strip():
            raise outcomes.tag_failure(SandboxError("Code must be a non-empty Python snippet."), "INVALID_ARGUMENT")
        self._code_chars = len(code)
        if len(code) > CODE_LIMIT:
            raise outcomes.tag_failure(SandboxError(f"Code exceeds maximum length of {CODE_LIMIT} characters."), "LIMIT_EXCEEDED")
        try:
            with self._measure_work_phase("script_parse"):
                tree = ast.parse(code, mode="exec")
        except SyntaxError as exc:
            raise outcomes.tag_failure(SandboxError(f"SyntaxError at line {exc.lineno}: {exc.msg}"), "SYNTAX_ERROR") from exc
        self._ast_nodes = 0
        self._poll_hint = False
        for node in ast.walk(tree):
            self._ast_nodes += 1
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == "job_status":
                self._poll_hint = True
        if self._ast_nodes > MAX_AST_NODES:
            raise outcomes.tag_failure(SandboxError(f"Code AST exceeds limit of {MAX_AST_NODES} nodes."), "LIMIT_EXCEEDED")
        self._check_deadline()
        return tree

    def _execute_tree(self, tree: ast.Module, *, compact_oversize: bool) -> dict[str, Any]:
        self._check_deadline()
        self._read_windows_for_output = {} if compact_oversize else None
        self._activity_pages_for_output = {} if compact_oversize else None
        scopes = (self.global_frame,)
        last_expr_value: Any = _UNSET
        top_return_value: Any = _UNSET
        try:
            for stmt in tree.body:
                if isinstance(stmt, ast.Expr):
                    last_expr_value = self._eval(stmt.value, scopes)
                else:
                    last_expr_value = _UNSET
                    self._exec_stmt(stmt, scopes)
        except _ReturnSignal as ret:
            top_return_value = ret.value

        if top_return_value is not _UNSET:
            raw_result = top_return_value
        elif "result" in self.global_frame.variables:
            raw_result = self.global_frame.variables["result"]
        elif last_expr_value is not _UNSET:
            raw_result = last_expr_value
        else:
            raw_result = None

        with self._measure_work_phase("result_serialization"):
            return self._serialize_code_result(raw_result, compact_oversize=compact_oversize)

    def _serialize_code_result(self, raw_result: Any, *, compact_oversize: bool) -> dict[str, Any]:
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
        if self.blender is not None:
            stats["blender_calls"] = self.blender_calls
        if self.diagnostics is not None:
            stats["diag_calls"] = self.diag_calls
        if self._index_metrics:
            stats["unity_index"] = dict(self._index_metrics)
        response: dict[str, Any] = {
            "result": json_result,
            "stats": stats,
        }
        if self.stdout_parts:
            response["stdout"] = "".join(self.stdout_parts)
        serialized = _json.dumps(response, ensure_ascii=False)
        if self.stdout_parts and (self.stdout_chars > MAX_STDOUT_CHARS or len(serialized) > MAX_OUTPUT_CHARS):
            # Give the structured result priority. JSON escaping can cost more
            # than one character per character of printed text.
            stdout = response["stdout"]
            response["stdout_truncated"] = True
            response["stdout_total_chars"] = self.stdout_chars
            response["stdout_omitted_chars"] = self.stdout_chars - len(stdout)
            response["stdout_hint"] = "Script finished. Use result or narrower reads. Do not repeat writes."
            serialized = _json.dumps(response, ensure_ascii=False)
            if len(serialized) > MAX_OUTPUT_CHARS:
                response["stdout"] = ""
                response["stdout_omitted_chars"] = self.stdout_chars
                budget = MAX_OUTPUT_CHARS - len(_json.dumps(response, ensure_ascii=False))
                lo, hi = 0, len(stdout)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if len(_json.dumps(stdout[:mid], ensure_ascii=False)) - 2 <= budget:
                        lo = mid
                    else:
                        hi = mid - 1
                response["stdout"] = stdout[:lo]
                response["stdout_omitted_chars"] = self.stdout_chars - lo
                serialized = _json.dumps(response, ensure_ascii=False)
            self._record_truncation("stdout")
        self._output_chars = len(serialized)
        batch = None
        if len(serialized) > MAX_OUTPUT_CHARS or outcomes.active() is not None:
            batch = self._output_batch_continuations(raw_result, json_result)
            outcomes.stage_batch_continuations(batch)
        if len(serialized) > MAX_OUTPUT_CHARS:
            breakdown = _describe_oversized_output(json_result, self.stdout_chars)
            if compact_oversize:
                # Script effects cannot be rolled back by re-running the script.
                # Preserve a bounded preview and stats without posing as a complete result.
                compact = {
                    "result": None, "stats": stats, "truncated": True,
                    "output_chars": len(serialized),
                    "result_preview": serialized[:4000] + "\n…\n" + serialized[-1500:],
                    "hint": "Script finished. Inspect with a narrower read. Do not repeat writes." + breakdown[:500],
                }
                if self.stdout_parts:
                    compact["stdout_preview"] = "".join(self.stdout_parts)[:1000]
                    compact["stdout_total_chars"] = self.stdout_chars
                    compact["stdout_omitted_chars"] = self.stdout_chars - len(compact["stdout_preview"])
                    compact["stdout_truncated"] = bool(compact["stdout_omitted_chars"])
                if len(_json.dumps(compact, ensure_ascii=False)) <= MAX_OUTPUT_CHARS:
                    outcomes.add_batch_continuations(compact, batch, MAX_OUTPUT_CHARS)
                    self._record_truncation("output")
                    if self._work_phase_ms is not None:
                        self._observe_output_json(_json.dumps(compact, ensure_ascii=False))
                    return compact
            raise SandboxError(
                f"Output size ({len(serialized)} chars) exceeds {MAX_OUTPUT_CHARS} chars. "
                f"Filter or aggregate the data inside your script.{breakdown}"
            )
        self._observe_output_json(serialized)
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

    @staticmethod
    def _format_dict_slice_error(container: dict[Any, Any]) -> str:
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
        return f"Cannot slice a dict{keys_info}.{suggestion}"

    def _set_subscript(self, container: Any, key: Any, value: Any) -> None:
        if isinstance(container, dict):
            if isinstance(key, slice):
                raise TypeError(self._format_dict_slice_error(container))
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
                    if isinstance(container, dict) and isinstance(key, slice):
                        raise TypeError(self._format_dict_slice_error(container))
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
            try:
                callee = self._eval(node.func, scopes)
            except (NameError, AttributeError) as exc:
                self._hint_call(exc, node.func, scopes)
                raise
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
            try:
                return self._call(callee, pos_args, kw_args)
            except TypeError as exc:
                self._hint_call(exc, node.func, scopes, callee, len(pos_args), kw_args)
                raise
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
            raise TypeError(self._format_dict_slice_error(container))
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
        unescaped = template.replace("%%", "")
        if _re.search(r"%(?:\([^)]*\))?[#0\- +\d.]*\*", unescaped):
            raise SandboxError("Dynamic '*' width/precision is not allowed in '%' string formatting.")
        spec_widths = 0
        for match in _re.finditer(r"%(?:\([^)]*\))?[#0\- +]*(\d+)?(?:\.(\d+))?", unescaped):
            w1 = int(match.group(1)) if match.group(1) else 0
            w2 = int(match.group(2)) if match.group(2) else 0
            spec_widths += max(w1, w2)
        if len(template) + spec_widths > MAX_STRING_LEN:
            raise SandboxError(f"Formatted string exceeds {MAX_STRING_LEN} characters.")
        placeholders = unescaped.count("%")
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
            if obj._kind == "blender" and attr == "get_scene_info":
                raise AttributeError("Use blender.scene_info() instead of blender.get_scene_info().")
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
    deadline: float | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    activity_log_path: Path | str | None = None,
    telemetry_sink: dict[str, Any] | None = None,
    notify_callback: Any | None = None,
    session_read_only: bool = False,
    running_build: str | None = None,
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
        deadline=deadline,
        activity_log_path=activity_log_path,
        notify_callback=notify_callback,
        session_read_only=session_read_only,
        running_build=running_build,
        track_work_phases=telemetry_sink is not None,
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
    before_call=None,
    deadline: float | None = None,
    frame_review=None,
) -> UnityCodeBindings:
    parent_deadline = deadline
    # Cancelling the to_thread waiter does not itself stop the sandbox worker.
    owner = asyncio.current_task(loop=loop)

    def _invoke_async(coro_factory: Any, remaining: float) -> Any:
        if remaining <= 0:
            raise SandboxError("Execution timed out.")

        expires = _expires(remaining, parent_deadline)

        async def _guarded() -> Any:
            left = expires - time.monotonic()
            if left <= 0:
                raise SandboxError("Execution timed out.")
            async with asyncio.timeout(left):
                return await coro_factory()

        future = asyncio.run_coroutine_threadsafe(_guarded(), loop)
        try:
            return future.result(timeout=max(0.0, expires - time.monotonic()))
        except (TimeoutError, asyncio.TimeoutError, concurrent.futures.TimeoutError) as exc:
            future.cancel()
            raise SandboxError("Execution timed out.") from exc
        except concurrent.futures.CancelledError as exc:
            raise SandboxError("Execution cancelled.") from exc

    def _list_tools(search: str, include_schema: bool, remaining: float, refresh: bool) -> dict[str, Any]:
        options = {"refresh": True} if refresh and "refresh" in inspect.signature(bridge.list_tools).parameters else {}
        return _invoke_async(
            lambda: bridge.list_tools(search=search, include_schema=include_schema, **options),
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
        *, confirm_edit=None, capture_pose=None, batch_views=(),
    ) -> dict[str, Any]:
        effective = min(per_call_timeout, remaining) if per_call_timeout is not None else remaining
        deadline = _expires(effective, parent_deadline)
        guard_options = {}

        async def dispatch(*, prepare=False):
            pending = asyncio.current_task()

            def cancel_pending(task):
                if pending is not None and (task.cancelled() or task.cancelling()):
                    pending.cancel()

            if owner is not None:
                if owner.done() or owner.cancelling():
                    raise asyncio.CancelledError()
                owner.add_done_callback(cancel_pending)
            try:
                if before_call is not None and (prepare or confirm_edit is None):
                    # A visual hook observes but cannot rewrite fixed programs or typed custom operations.
                    observed_args = (_copy.deepcopy(arguments) if name.strip() in
                                     ("execute_code", "execute_custom_tool") else arguments)
                    if batch_views:
                        await before_call("unity", name, observed_args, batch_views=batch_views)
                    else:
                        await before_call("unity", name, observed_args)
                    if observed_args != arguments:
                        exc = SandboxError("Unity request changed before dispatch.")
                        exc.code, exc.dispatched = "UNITY_NOT_DISPATCHED", False
                        raise exc
                if owner is not None and (owner.done() or owner.cancelling()):
                    raise asyncio.CancelledError()
                left = deadline - time.monotonic()
                if left <= 0:
                    exc = error_type("Unity deadline expired before dispatch.")
                    exc.code, exc.dispatched, exc.retry = "UNITY_NOT_DISPATCHED", False, "after_fix"
                    raise exc
                if prepare:
                    return
                # Keep manifest ownership on the event loop: a timed-out sandbox
                # worker can outlive its waiter, and must not append late frames.
                media = frame_review if include_binary and name.strip() in ("manage_camera", "manage_scene") else None
                ref = media.begin_requested(arguments, capture_pose) if media else None
                with media.observing_camera() if ref is not None else nullcontext() as facts:
                    try:
                        data = await bridge.call_tool(
                            name, arguments, timeout=max(1.0, left), include_binary=include_binary, **guard_options,
                        )  # The SDK floor never extends the outer wait_for budget.
                    except Exception as exc:
                        if ref is not None:
                            media.finish_requested(ref, arguments, capture_pose, None, error=exc, facts=facts)
                        raise
                if media is not None:
                    if pending.cancelling() or (owner and (owner.done() or owner.cancelling())):
                        raise asyncio.CancelledError
                    media.finish_requested(ref, arguments, capture_pose, data, facts=facts)
                return data
            finally:
                if owner is not None:
                    owner.remove_done_callback(cancel_pending)
        if confirm_edit is not None:
            if before_call is not None:
                _invoke_async(lambda: dispatch(prepare=True), effective)
            revision = getattr(bridge, "editor_revision", None)
            expected = revision() if callable(revision) else None
            observed, permitted = confirm_edit(deadline)
            if expected is not None:
                guard_options["_edit_ticket"] = (expected, observed, permitted)
            effective = deadline - time.monotonic()
        return _invoke_async(dispatch, effective)

    supports_tool_fn = getattr(bridge, "supports_tool", None)
    supports_batch_cb = (
        (lambda remaining: _invoke_async(lambda: supports_tool_fn("batch_execute"), remaining))
        if callable(supports_tool_fn)
        else None
    )

    get_edit_mode_fn = getattr(bridge, "get_edit_mode_cache", None)
    set_edit_mode_fn = getattr(bridge, "set_edit_mode_cache", None)
    invalidate_edit_mode_fn = getattr(bridge, "invalidate_edit_mode_cache", None)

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
        get_edit_mode_cache=get_edit_mode_fn if callable(get_edit_mode_fn) else None,
        set_edit_mode_cache=set_edit_mode_fn if callable(set_edit_mode_fn) else None,
        invalidate_edit_mode_cache=invalidate_edit_mode_fn if callable(invalidate_edit_mode_fn) else None,
        capture_frames=frame_review is not None,
        visual_batch=frame_review.batch_views if getattr(frame_review, "options", None) is not None else None,
    )


async def run_unity_code(
    workspace: Workspace | None,
    bridge: Any,
    code: str,
    *,
    projects: tuple[Workspace, ...] | None = None,
    registry: Any | None = None,
    read_only: bool = False,
    deadline: float | None = None,
    timeout: float = DEFAULT_UNITY_CODE_TIMEOUT,
    error_type: type[Exception] = RuntimeError,
    max_unity_calls: int = MAX_UNITY_CALLS,
    activity_log_path: Path | str | None = None,
    telemetry_sink: dict[str, Any] | None = None,
    notify_callback: Any | None = None,
    before_call=None,
    running_build: str | None = None,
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

    deadline = _expires(timeout, deadline)
    loop = asyncio.get_running_loop()
    bindings = _build_unity_bindings(
        loop,
        bridge,
        read_only=read_only,
        error_type=error_type,
        max_unity_calls=max_unity_calls,
        before_call=before_call,
        deadline=deadline,
    )

    def _exec(stopped) -> dict[str, Any]:
        started = time.perf_counter()
        sandbox = _Sandbox(
            workspace,
            projects=projects,
            registry=registry,
            timeout=float(timeout),
            deadline=deadline,
            stopped=stopped,
            unity=bindings,
            activity_log_path=activity_log_path,
            notify_callback=notify_callback,
            running_build=running_build,
            track_work_phases=telemetry_sink is not None,
        )
        try:
            return sandbox.execute(code, compact_oversize=True)
        except (SandboxError, WorkspaceError, error_type):
            raise
        except Exception as exc:
            raise SandboxError(f"{type(exc).__name__}: {exc}") from exc
        finally:
            if telemetry_sink is not None:
                telemetry_sink.update(sandbox.build_telemetry(total_ms=(time.perf_counter() - started) * 1000.0))

    return await _run_worker(_exec, deadline)


class _BlenderWaits:
    """Only the event loop touches the pending set. A to_thread waiter can exit first."""

    def __init__(self):
        self.closed = False
        self.pending = set()

    async def close(self):
        self.closed = True
        tasks = tuple(self.pending)
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        if tasks:
            # A before-capture may be draining siblings; keep its visual lock until then.
            await asyncio.gather(*tasks, return_exceptions=True)


def _build_blender_bindings(
    loop: asyncio.AbstractEventLoop,
    bridge: Any,
    *,
    read_only: bool,
    error_type: type[Exception],
    max_blender_calls: int,
    before_call=None,
    deadline: float | None = None,
    waits: _BlenderWaits | None = None,
    frame_review=None,
) -> BlenderCodeBindings:
    owner = asyncio.current_task(loop=loop)
    waits = waits if waits is not None else _BlenderWaits()
    supports_deadline = accepts_blender_deadline(bridge, "send_command")
    # A legacy/dynamic proxy returning only result has no wire evidence hook.
    supports_snapshot_audit = (isinstance(bridge, BlenderBridge)
                               and inspect.getattr_static(bridge, "send_command", None) is BlenderBridge.send_command)

    def _send_command(
        cmd_type: str,
        params: dict[str, Any],
        per_call_timeout: float | None,
        remaining: float,
        *, transfer_guard=None, receipt: BlenderWriteReceipt | None = None, read_veto: BlenderReadVeto | None = None,
        snapshot_read: BlenderSnapshotRead | None = None, projection_only=False, asset_probe=False,
    ) -> Any:
        if remaining <= 0:
            raise SandboxError("Execution timed out.")
        effective = min(per_call_timeout, remaining) if per_call_timeout is not None else remaining
        expires = _expires(effective, deadline)

        def cancelled():
            return waits.closed or (owner is not None and (owner.done() or owner.cancelling()))

        dispatch = BlenderDispatch(cancelled)

        def admit():
            if cancelled() or asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            left = expires - time.monotonic()
            if left <= 0:
                exc = error_type("Blender deadline expired before dispatch.")
                exc.code, exc.dispatched, exc.retry = "BLENDER_NOT_DISPATCHED", False, "after_fix"
                raise exc
            return left

        async def _guarded() -> Any:
            task = asyncio.current_task()
            waits.pending.add(task)
            token = blender_dispatch.set(dispatch)
            try:
                async with asyncio.timeout(admit()):
                    if (projection_only or asset_probe) and (
                        (projection_only and frame_review is None) or not supports_snapshot_audit
                        or cmd_type != "execute_code" or receipt is None
                        or read_veto is None or transfer_guard is None
                    ):
                        label = "Model projection" if projection_only else "Asset observation"
                        raise SandboxError(f"{label} requires a native reviewed dispatch.")
                    if before_call is not None:
                        try:
                            review_kwargs = {}
                            review_owner = getattr(before_call, "__self__", None)
                            if asset_probe:
                                # The built-in review exists even in v0, where
                                # frame_review is None. Keep any other host hook
                                # on its original three-argument contract.
                                from visual_review import VisualReview
                                if (isinstance(review_owner, VisualReview)
                                        and getattr(before_call, "__func__", None) is VisualReview.before_call):
                                    review_kwargs["asset_probe"] = True
                            elif (projection_only and review_owner is frame_review
                                  and "projection_only" in inspect.signature(before_call).parameters):
                                review_kwargs["projection_only"] = True
                            await before_call("blender", cmd_type, params, **review_kwargs)
                        finally:
                            # A before-frame is not a dispatch of the requested command.
                            dispatch.dispatched = False
                    if read_veto is not None and cmd_type in ("get_addon_info", BLENDER_PROP_TARGET_COMMAND) and params:
                        exc = SandboxError("Blender metadata request changed before dispatch.")
                        exc.dispatched = False
                        raise exc
                    strict_export = cmd_type == "export_scene" and "expected_active_mesh" in params
                    strict_prop = cmd_type == BLENDER_PROP_CREATE_COMMAND
                    if strict_export and (transfer_guard is None or receipt is None):
                        raise SandboxError("Scoped Blender export requires a native admission guard.")
                    if strict_prop and (transfer_guard is None or receipt is None or not supports_snapshot_audit):
                        raise SandboxError("Static prop creation requires a native admission guard.")
                    if transfer_guard is not None:
                        transfer_guard()  # Recheck revocation/conflicts after the before-call hook.
                        if receipt is not None and (strict_export or strict_prop
                                                    or (cmd_type == "execute_code" and read_veto is not None)):
                            dispatch.verify_admission = transfer_guard
                    left = admit()
                    # Legacy adapters cannot prove whether an interrupted call was sent.
                    dispatch.dispatched = None
                    if receipt is not None:
                        receipt.owner = task
                        dispatch.receipt = receipt
                    if read_veto is not None:
                        read_veto.owner = task
                        dispatch.read_veto = read_veto
                    if snapshot_read is not None:
                        if not supports_snapshot_audit or cmd_type != "get_world_state_snapshot" or params:
                            raise SandboxError("Current Blender snapshot evidence is unavailable for this route.")
                        snapshot_read.owner = task
                        snapshot_read.admitted = True
                        dispatch.snapshot_read = snapshot_read
                    try:
                        if supports_deadline:
                            return await bridge.send_command(cmd_type, params, timeout=max(0.5, left), deadline=expires)
                        return await bridge.send_command(cmd_type, params, timeout=left)
                    except (error_type, SandboxError):
                        raise
                    except Exception as exc:
                        if outcomes.active() is None or is_blender_command_readonly(cmd_type):
                            raise
                        # In particular, TypeError may be raised *after* the adapter wrote.
                        if dispatch.dispatched is False or getattr(exc, "dispatched", None) is False:
                            error = SandboxError("Blender command failed before dispatch.")
                            error.dispatched = False
                            raise error from exc
                        raise SandboxError("No confirmed Blender response. Inspect before retrying.") from exc
            finally:
                dispatch.verify_admission = None
                if receipt is not None:
                    dispatch.receipt = None
                    receipt.owner = None
                if read_veto is not None:
                    dispatch.read_veto = None
                    read_veto.owner = None
                if snapshot_read is not None:
                    dispatch.snapshot_read = None
                    snapshot_read.owner = None
                blender_dispatch.reset(token)
                waits.pending.discard(task)

        future = asyncio.run_coroutine_threadsafe(_guarded(), loop)
        try:
            return future.result(timeout=max(0.0, expires - time.monotonic()))
        except (TimeoutError, asyncio.TimeoutError, concurrent.futures.TimeoutError) as exc:
            future.cancel()
            raise SandboxError("Execution timed out.") from exc
        except concurrent.futures.CancelledError as exc:
            message = ("Blender command cancelled before dispatch." if dispatch.dispatched is False else
                       "Blender response interrupted. Inspect before retrying.")
            error = SandboxError(message)
            error.dispatched = dispatch.dispatched
            raise error from exc

    # Dynamic legacy proxies must not translate a hook lookup into an add-on command.
    snapshot = None
    if inspect.getattr_static(bridge, "capabilities_snapshot", None) is not None:
        hook = bridge.capabilities_snapshot
        if callable(hook) and not inspect.iscoroutinefunction(hook):
            snapshot = hook
    return BlenderCodeBindings(
        address=str(getattr(bridge, "address", "")),
        supports_receipts=True,
        supports_read_veto=True,
        supports_snapshot_audit=supports_snapshot_audit,
        capabilities_snapshot=snapshot,
        read_only=bool(read_only),
        send_command=_send_command,
        error_type=error_type,
        max_calls=max_blender_calls,
    )


async def run_code(
    workspace: Workspace | None,
    code: str,
    *,
    projects: tuple[Workspace, ...] | None = None,
    registry: Any | None = None,
    bridge: Any | None = None,
    blender_bridge: Any | None = None,
    diagnostics: Any | None = None,
    read_only: bool = False,
    dry_run: bool = False,
    write_lock: Any | None = None,
    deadline: float | None = None,
    timeout: float = DEFAULT_CODE_TIMEOUT,
    error_type: type[Exception] = RuntimeError,
    blender_error_type: type[Exception] = RuntimeError,
    diag_error_type: type[Exception] = RuntimeError,
    max_unity_calls: int = MAX_UNITY_CALLS,
    max_blender_calls: int = MAX_BLENDER_CALLS,
    max_diag_calls: int = MAX_DIAG_CALLS,
    max_write_ops: int = MAX_WRITE_OPS,
    activity_log_path: Path | str | None = None,
    telemetry_sink: dict[str, Any] | None = None,
    notify_callback: Any | None = None,
    before_call=None,
    job_callback=None,
    frame_review=None,
    session_read_only: bool = False,
    running_build: str | None = None,
) -> dict[str, Any]:
    """Execute a unified Python Code Mode script with project reads/writes, optional Unity/Blender MCP, and diagnostics."""
    if session_read_only:
        # Reject bindings before constructing adapters or dispatching any jobs.
        read_only = True
        bridge = blender_bridge = diagnostics = job_callback = notify_callback = before_call = frame_review = None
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
    if not isinstance(max_blender_calls, int) or isinstance(max_blender_calls, bool) or max_blender_calls < 1:
        raise SandboxError("max_blender_calls must be a positive integer.")
    if not isinstance(max_diag_calls, int) or isinstance(max_diag_calls, bool) or max_diag_calls < 1:
        raise SandboxError("max_diag_calls must be a positive integer.")
    if not isinstance(max_write_ops, int) or isinstance(max_write_ops, bool) or max_write_ops < 1:
        raise SandboxError("max_write_ops must be a positive integer.")

    deadline = _expires(timeout, deadline)
    loop: asyncio.AbstractEventLoop | None = None
    bindings: UnityCodeBindings | None = None
    if bridge is not None:
        loop = asyncio.get_running_loop()
        bindings = _build_unity_bindings(
            loop,
            bridge,
            read_only=read_only,
            error_type=error_type,
            max_unity_calls=max_unity_calls,
            before_call=before_call,
            deadline=deadline,
            frame_review=frame_review,
        )

    blender_bindings: BlenderCodeBindings | None = None
    waits = _BlenderWaits() if blender_bridge is not None else None
    if blender_bridge is not None:
        if loop is None:
            loop = asyncio.get_running_loop()
        blender_bindings = _build_blender_bindings(
            loop,
            blender_bridge,
            read_only=read_only,
            error_type=blender_error_type,
            max_blender_calls=max_blender_calls,
            waits=waits,
            before_call=before_call,
            deadline=deadline,
            frame_review=frame_review,
        )

    owner = asyncio.current_task()

    def frame_action(fn):
        """A trusted factory may reserve or finish frames, never from the worker thread."""
        async def apply():
            if (owner is None or owner.done() or owner.cancelling() or frame_review._sealed
                    or time.monotonic() >= deadline):
                raise SandboxError("Visual request closed before frame registration.")
            frame_review._admit()
            return fn(frame_review)  # Synchronous; no yield between admission and manifest update.

        future = asyncio.run_coroutine_threadsafe(apply(), loop)
        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except (TimeoutError, concurrent.futures.CancelledError) as exc:
            future.cancel()
            raise SandboxError("Visual request expired before frame registration.") from exc

    def _exec(stopped) -> dict[str, Any] | concurrent.futures.Future:
        started = time.perf_counter()
        sandbox = _Sandbox(
            workspace,
            projects=projects,
            registry=registry,
            timeout=float(timeout),
            deadline=deadline,
            stopped=stopped,
            unity=bindings,
            blender=blender_bindings,
            diagnostics=diagnostics,
            diag_error_type=diag_error_type,
            max_diag_calls=max_diag_calls,
            allow_writes=not read_only,
            dry_run=dry_run,
            write_lock=write_lock,
            max_write_ops=max_write_ops,
            job_callback=job_callback,
            outcome_versions=(1,),
            session_read_only=session_read_only,
            running_build=running_build,
            track_work_phases=telemetry_sink is not None,
            frame_action=frame_action if frame_review is not None and loop is not None else None,
            activity_log_path=activity_log_path,
            notify_callback=notify_callback,
        )

        def checked(fn):
            try:
                return fn()
            except (SandboxError, WorkspaceError, error_type, blender_error_type, diag_error_type):
                raise
            except Exception as exc:
                raise SandboxError(f"{type(exc).__name__}: {exc}") from exc

        def report():
            if telemetry_sink is not None:
                telemetry_sink.update(sandbox.build_telemetry(total_ms=(time.perf_counter() - started) * 1000.0))

        def evaluate():
            try:
                return checked(lambda: sandbox._execute_tree(tree, compact_oversize=True))
            finally:
                report()

        try:
            tree = checked(lambda: sandbox._prepare(code))
            if sandbox._poll_hint and not read_only and not dry_run and isinstance(job_callback, JobBinding):
                submitted = job_callback.try_submit(evaluate)
                if submitted is not None:
                    return submitted
        except BaseException:
            report()
            raise
        return evaluate()

    try:
        return await _run_worker(_exec, deadline)
    finally:
        if waits is not None:
            await waits.close()
