"""Unity-specific checks on C# with literals and comments already masked."""

from __future__ import annotations

from itertools import islice
import re
from typing import Any


RAW_STRING_HINT = 'Pass C# as a raw Python triple-quoted string (r"""...""") so Python preserves C# escapes.'
_PYTHON_CALL = re.compile(
    r"(?<![.@])\b(search_text|read_text|read_file|list_files|get_project|list_projects|"
    r"file_outline|read_symbol|replace_text|batch_replace|write_text|api_help|available_apis|"
    r"(?:unity|blender)\s*\.\s*(?:execute_code|check_code|call_json|call_tool|inspect_scene|to_unity))\s*\("
)
_ASSIGNMENT = re.compile(r"\b(var|(?:UnityEngine\.)?Texture(?:2D)?|RenderTexture)\s+(\w+)\s*(?:=([^;{}]+))?;")
_FORMAT = re.compile(r"(?<![.\w])(\w+)\s*\??\.\s*format\b")
_TEXTURE_READ = r"(?:GetTexture\s*\([^();]*\)|mainTexture\b)"
_DIRECT_FORMAT = re.compile(rf"\.\s*{_TEXTURE_READ}\s*\??\.\s*format\b")
_RECEIVER = r"\b\w+(?:\s*\??\.\s*\w+){0,8}\s*\??\.\s*"
_HAS_PROPERTY = re.compile(_RECEIVER + r"HasProperty\s*\([^()]*\)\s*\?")
_MATERIAL_TEXTURE = re.compile(_RECEIVER + _TEXTURE_READ)
_LOOKUP = re.compile(
    r"\bvar\s+(\w+)\s*=\s*(?:\w+\.)*(FindObjectOfType|FindFirstObjectByType|FindAnyObjectByType|"
    r"GetComponent|LoadAssetAtPath|Find)\s*(?:<[\w.]+>)?\s*\([^;()]*\)\s*;"
)
_TYPE_USE = re.compile(
    r"\b(?:Find(?:First|Any)?Objects?OfType(?:All)?|FindObjectsByType|GetComponents?(?:InChildren|InParent)?|"
    r"AddComponent|LoadAssetAtPath)\s*<\s*([\w.]+)\s*>|\btypeof\s*\(\s*([\w.]+)\s*\)"
)
_STATIC_CALL = re.compile(r"(?<![\w.])([A-Z]\w*(?:\.[A-Z]\w*)*)\.([A-Z]\w*)\s*\(")
_COMMON_TYPES = frozenset({
    "bool", "byte", "sbyte", "char", "decimal", "double", "float", "int", "uint", "long",
    "ulong", "short", "ushort", "string", "object", "void",
    "System", "UnityEngine", "UnityEditor", "Object", "AssetDatabase", "EditorApplication",
    "Undo", "Convert", "Math", "String", "Array", "Enum", "Type", "Activator",
    "EditorUtility", "PrefabUtility", "SceneView", "Selection", "EditorPrefs",
})
_MAX_LOOKUPS = 8


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def unity_body_errors(text: str) -> list[str]:
    issues = []
    for call in islice(_PYTHON_CALL.finditer(text), 32):
        name = call.group(1)
        if text[:call.start()].rstrip().endswith("."):
            continue
        # A local delegate with the same name can legally be called from C#.
        if re.search(rf"\b{re.escape(name)}\s*=(?!=)", text[:call.start()]):
            continue
        issues.append(
            f"Line {_line(text, call.start())}: `{name}` is a Python MCP helper. "
            "Call it in run_code outside the C# string passed to unity.execute_code."
        )
        break

    if "format" not in text:
        return issues
    direct = _DIRECT_FORMAT.search(text)
    if direct:
        issues.append(
            f"Line {_line(text, direct.start())}: UnityEngine.Texture has no format property. "
            "Cast the texture to UnityEngine.Texture2D and check for null before reading format."
        )
        return issues
    declarations: dict[str, int | None] = {}
    for decl in _ASSIGNMENT.finditer(text):
        kind, name, rhs = decl.groups()
        # Only infer Texture for direct Material reads or conditional reads of
        # the same kind. A cast, wrapper call or reused name makes this ambiguous.
        texture = kind in ("Texture", "UnityEngine.Texture")
        if kind == "var" and rhs and ("GetTexture" in rhs or "mainTexture" in rhs):
            values = _HAS_PROPERTY.sub("", rhs)
            values = _MATERIAL_TEXTURE.sub("", values)
            texture = not re.sub(r"\bnull\b|[\s():]", "", values)
        declarations[name] = decl.end() if texture and name not in declarations else None
    for use in _FORMAT.finditer(text):
        name = use.group(1)
        pos = declarations.get(name)
        if pos is not None and use.start() >= pos and not text[:use.start()].rstrip().endswith("."):
            target = "texture2D" if name == "image" else "image"
            issues.append(
                f"Line {_line(text, use.start())}: `{name}.format` is unavailable on UnityEngine.Texture. "
                f"Use `var {target} = {name} as UnityEngine.Texture2D;` and check {target} != null before {target}.format."
            )
            break
    return issues


def lookup_warnings(text: str) -> list[str]:
    """Warn only for a first use that dereferences an unchecked lookup."""
    warnings = []
    for lookup in islice(_LOOKUP.finditer(text), 32):
        name, method = lookup.groups()
        use = re.compile(rf"(?<![.\w]){re.escape(name)}\b\s*(\.?)").search(text, lookup.end())
        if use and use.group(1):
            warnings.append(
                f"Line {_line(text, use.start())}: {method} may return null. "
                f"Check `{name} == null` before accessing `{name}.`"
            )
            if len(warnings) == 4:
                break
    return warnings


def reflection_queries(text: str, engine_types: frozenset[str]) -> list[tuple[int, dict[str, str]]]:
    """Bounded read-only lookups. Never send the code itself to the editor."""
    result: dict[tuple[str, str], tuple[int, dict[str, str]]] = {}
    for pattern in (_TYPE_USE, _STATIC_CALL):
        for match in pattern.finditer(text):
            name = match.group(1) or match.group(2)
            member = match.group(2) if pattern is _STATIC_CALL else ""
            if (len(name) > 160 or len(member) > 120 or name.startswith(("System.", "UnityEngine.", "UnityEditor."))
                    or name in engine_types or name in _COMMON_TYPES or (name, member) in result):
                continue
            if member and re.search(r"\bnew\s+$", text[max(0, match.start() - 20):match.start()]):
                continue
            if member:
                params = {"action": "get_member", "class_name": name, "member_name": member}
            else:
                # Search exported types. get_type may also resolve internal classes.
                params = {"action": "search", "query": name, "scope": "all"}
            result[name, member] = (_line(text, match.start()), params)
            if len(result) == _MAX_LOOKUPS:
                return list(result.values())
    return list(result.values())


def reflection_error(params: dict[str, str], reply: Any) -> str | None:
    data = reply.get("data", reply) if isinstance(reply, dict) else None
    name = params.get("query") or params["class_name"]
    if isinstance(data, dict) and params["action"] == "search" and isinstance(data.get("results"), list):
        matches = [r.get("full_name") for r in data["results"] if isinstance(r, dict)
                   and name in (r.get("name"), r.get("full_name"))]
        if name in matches:
            return None
        if matches:
            return f"Check the namespace for `{name}`. Public matches: {', '.join(str(m) for m in matches[:3])}."
        return f"Public type `{name}` not found. Check the name, assembly and visibility with file_outline."
    if isinstance(data, dict) and params["action"] == "get_member" and "found" in data:
        if data.get("ambiguous"):
            return f"Use a fully qualified type name for `{name}`."
        if data["found"] is True:
            return None
        return f"No public `{name}.{params['member_name']}` found. Check its visibility with read_symbol."
    return f"Could not verify `{name}`. Check that unity_reflect is enabled."
