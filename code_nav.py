"""Structural navigation and syntax checks for Python, C#, Lua, JavaScript, TypeScript and JSON."""

from __future__ import annotations

import ast
import difflib
import json
import os
import re
import threading
from typing import Any


_PY_EXTENSIONS = frozenset({".py", ".pyw", ".pyi"})
_CS_EXTENSIONS = frozenset({".cs"})
_LUA_EXTENSIONS = frozenset({".lua"})
_JS_EXTENSIONS = frozenset({".js", ".jsx", ".mjs", ".cjs"})
_TS_EXTENSIONS = frozenset({".ts", ".tsx", ".mts", ".cts"})
_JSON_EXTENSIONS = frozenset({".json"})

_CS_TYPE_RE = re.compile(
    r"\b(class|struct|interface|enum|record(?:\s+(?:class|struct))?)\s+([A-Za-z_]\w*)"
)
_CS_NS_RE = re.compile(r"\bnamespace\s+([A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)*)")
_CS_PREPROC_RE = re.compile(r"^[ \t]*#[ \t]*([A-Za-z_]\w*)")
_CS_CONTROL_KEYWORDS = frozenset({
    "if", "else", "for", "foreach", "while", "do", "switch", "catch", "finally",
    "try", "using", "lock", "fixed", "checked", "unchecked", "unsafe", "return",
    "throw", "yield", "break", "continue", "goto", "case", "default", "where",
    "get", "set", "init", "add", "remove", "new",
})
_CS_MODIFIERS = frozenset({
    "public", "private", "protected", "internal", "static", "readonly", "const",
    "volatile", "virtual", "override", "abstract", "sealed", "extern", "unsafe",
    "async", "partial", "new", "ref", "in", "out", "required", "file", "scoped",
})
_CS_BRACKET_PAIRS = {"{": "}", "(": ")", "[": "]"}
_CS_CLOSING_TO_OPEN = {"}": "{", ")": "(", "]": "["}
_PY_FALLBACK_RE = re.compile(r"^([ \t]*)(async\s+def|def|class)\s+([A-Za-z_]\w*)")


def detect_language(path: str) -> str:
    _, ext = os.path.splitext((path or "").strip().casefold())
    if ext in _PY_EXTENSIONS:
        return "python"
    if ext in _CS_EXTENSIONS:
        return "csharp"
    if ext in _LUA_EXTENSIONS:
        return "lua"
    if ext in _JS_EXTENSIONS:
        return "javascript"
    if ext in _TS_EXTENSIONS:
        return "typescript"
    if ext in _JSON_EXTENSIONS:
        return "json"
    return "unknown"


def _count_lines(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def _compact_whitespace(text: str, limit: int = 140) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= limit:
        return compact
    return compact[:limit - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Python syntax check & outline
# ---------------------------------------------------------------------------

def check_python_syntax(text: str, path: str) -> dict[str, Any]:
    line_count = _count_lines(text)
    try:
        ast.parse(text, filename=path)
    except SyntaxError as exc:
        return {
            "path": path,
            "ok": False,
            "language": "python",
            "error": exc.msg,
            "line": exc.lineno,
            "offset": exc.offset,
            "text": (exc.text or "").rstrip("\r\n"),
            "lines": line_count,
        }
    return {"path": path, "ok": True, "language": "python", "lines": line_count}


def _py_func_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    try:
        args_txt = ast.unparse(node.args)
    except Exception:
        args_txt = "..."
    ret_txt = ""
    if node.returns is not None:
        try:
            ret_txt = f" -> {ast.unparse(node.returns)}"
        except Exception:
            ret_txt = ""
    return _compact_whitespace(f"{prefix}{node.name}({args_txt}){ret_txt}")


def _py_class_signature(node: ast.ClassDef) -> str:
    bases: list[str] = []
    for base in node.bases:
        try:
            bases.append(ast.unparse(base))
        except Exception:
            bases.append("...")
    for kw in node.keywords:
        if kw.arg:
            try:
                bases.append(f"{kw.arg}={ast.unparse(kw.value)}")
            except Exception:
                bases.append(f"{kw.arg}=...")
    base_str = f"({', '.join(bases)})" if bases else ""
    return _compact_whitespace(f"class {node.name}{base_str}")


def _extract_python_outline_regex(text: str, path: str, syntax_err: str) -> dict[str, Any]:
    lines = text.splitlines()
    symbols: list[dict[str, Any]] = []
    scope_stack: list[tuple[int, str]] = []
    for idx, line in enumerate(lines, 1):
        m = _PY_FALLBACK_RE.match(line)
        if not m:
            continue
        indent = len(m.group(1).expandtabs(4))
        kw = m.group(2)
        name = m.group(3)
        while scope_stack and indent <= scope_stack[-1][0]:
            scope_stack.pop()
        parent = scope_stack[-1][1] if scope_stack else None
        qualified = f"{parent}.{name}" if parent else name
        if kw == "class":
            kind = "class"
        elif kw.startswith("async"):
            kind = "async_method" if parent else "async_function"
        else:
            kind = "method" if parent else "function"
        sym: dict[str, Any] = {
            "name": name,
            "qualified": qualified,
            "kind": kind,
            "line": idx,
            "end_line": idx,
            "signature": _compact_whitespace(line),
        }
        if parent:
            sym["parent"] = parent
        symbols.append(sym)
        scope_stack.append((indent, qualified))
    return {
        "path": path,
        "language": "python",
        "total_lines": len(lines),
        "symbols": symbols,
        "parse_fallback": True,
        "syntax_error": syntax_err,
    }


def extract_python_outline(
    text: str,
    path: str,
    *,
    include_fields: bool = True,
    include_nested: bool = False,
) -> dict[str, Any]:
    lines = text.splitlines()
    try:
        tree = ast.parse(text, filename=path)
    except SyntaxError as exc:
        return _extract_python_outline_regex(text, path, f"line {exc.lineno}: {exc.msg}")

    symbols: list[dict[str, Any]] = []

    def visit_body(
        stmts: list[ast.stmt],
        *,
        parent_qualified: str | None,
        parent_kind: str,
        depth: int,
    ) -> None:
        if depth > 4:
            return
        for node in stmts:
            if isinstance(node, ast.ClassDef):
                qual = f"{parent_qualified}.{node.name}" if parent_qualified else node.name
                attr_line = node.decorator_list[0].lineno if node.decorator_list else node.lineno
                sym: dict[str, Any] = {
                    "name": node.name,
                    "qualified": qual,
                    "kind": "class",
                    "line": node.lineno,
                    "end_line": getattr(node, "end_lineno", None) or node.lineno,
                    "signature": _py_class_signature(node),
                }
                if attr_line < node.lineno:
                    sym["attr_line"] = attr_line
                if parent_qualified:
                    sym["parent"] = parent_qualified
                symbols.append(sym)
                visit_body(node.body, parent_qualified=qual, parent_kind="class", depth=depth + 1)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{parent_qualified}.{node.name}" if parent_qualified else node.name
                is_async = isinstance(node, ast.AsyncFunctionDef)
                if parent_kind == "class":
                    kind = "async_method" if is_async else "method"
                else:
                    kind = "async_function" if is_async else "function"
                attr_line = node.decorator_list[0].lineno if node.decorator_list else node.lineno
                sym = {
                    "name": node.name,
                    "qualified": qual,
                    "kind": kind,
                    "line": node.lineno,
                    "end_line": getattr(node, "end_lineno", None) or node.lineno,
                    "signature": _py_func_signature(node),
                }
                if attr_line < node.lineno:
                    sym["attr_line"] = attr_line
                if parent_qualified:
                    sym["parent"] = parent_qualified
                symbols.append(sym)
                if include_nested and depth < 3:
                    visit_body(node.body, parent_qualified=qual, parent_kind="function", depth=depth + 1)
            elif include_fields and parent_kind in ("module", "class"):
                targets: list[str] = []
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            targets.append(target.id)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    targets.append(node.target.id)
                for name in targets:
                    qual = f"{parent_qualified}.{name}" if parent_qualified else name
                    end_ln = getattr(node, "end_lineno", None) or node.lineno
                    raw_sig = lines[node.lineno - 1] if 1 <= node.lineno <= len(lines) else name
                    if parent_kind == "class":
                        fkind = "field"
                    else:
                        fkind = "constant" if name.isupper() else "variable"
                    sym = {
                        "name": name,
                        "qualified": qual,
                        "kind": fkind,
                        "line": node.lineno,
                        "end_line": end_ln,
                        "signature": _compact_whitespace(raw_sig),
                    }
                    if parent_qualified:
                        sym["parent"] = parent_qualified
                    symbols.append(sym)

    visit_body(tree.body, parent_qualified=None, parent_kind="module", depth=0)
    return {
        "path": path,
        "language": "python",
        "total_lines": len(lines),
        "symbols": symbols,
    }


# ---------------------------------------------------------------------------
# C# lexer & syntax checker
# ---------------------------------------------------------------------------

def scan_csharp_lex(
    text: str, *, keep_interpolations: bool = False,
) -> tuple[str, list[dict[str, Any]], list[tuple[int, str]]]:
    """Mask literals and comments. Method checks need expressions inside interpolated strings."""
    n = len(text)
    lines = text.splitlines()
    masked_chars = list(text)
    errors: list[dict[str, Any]] = []
    directives: list[tuple[int, str]] = []

    def add_error(msg: str, line_no: int, col: int) -> None:
        if len(errors) >= 20:
            return
        src_line = lines[line_no - 1] if 1 <= line_no <= len(lines) else ""
        errors.append({
            "error": msg,
            "line": line_no,
            "offset": col,
            "text": src_line.rstrip("\r\n"),
        })

    def blank_range(start: int, end: int) -> None:
        for k in range(start, end):
            if masked_chars[k] != "\n":
                masked_chars[k] = " "

    brackets: list[tuple[str, int, int]] = []
    if_stack: list[dict[str, Any]] = []
    region_stack: list[tuple[int, int]] = []
    interp_stack: list[dict[str, Any]] = []

    i = 0
    line_no = 1
    line_start = 0
    at_line_start = True

    def scan_string_segment(
        pos: int,
        cur_line: int,
        cur_line_start: int,
        *,
        is_verbatim: bool,
        is_interp: bool,
        str_line: int,
        str_col: int,
        body_start: int,
    ) -> tuple[int, int, int, bool]:
        j = pos
        while j < n:
            ch = text[j]
            if ch == "\n":
                if not is_verbatim:
                    blank_range(body_start, j)
                    add_error("Unclosed string literal.", str_line, str_col)
                    return j, cur_line, cur_line_start, False
                cur_line += 1
                cur_line_start = j + 1
                j += 1
                continue
            if is_interp and ch == "{":
                if j + 1 < n and text[j + 1] == "{":
                    j += 2
                    continue
                blank_range(body_start, j + 1)
                interp_stack.append({
                    "is_verbatim": is_verbatim,
                    "str_line": str_line,
                    "str_col": str_col,
                    "brace_depth": 0,
                    "paren_depth": 0,
                    "bracket_depth": 0,
                })
                return j + 1, cur_line, cur_line_start, True
            if is_interp and ch == "}":
                if j + 1 < n and text[j + 1] == "}":
                    j += 2
                    continue
                add_error("Unescaped '}' in interpolated string.", cur_line, j - cur_line_start + 1)
                j += 1
                continue
            if is_verbatim:
                if ch == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        j += 2
                        continue
                    blank_range(body_start, j + 1)
                    return j + 1, cur_line, cur_line_start, False
                j += 1
                continue
            if ch == "\\":
                if j + 1 < n and text[j + 1] != "\n":
                    j += 2
                    continue
                blank_range(body_start, j + 1)
                add_error("Unclosed string literal.", str_line, str_col)
                return j + 1, cur_line, cur_line_start, False
            if ch == '"':
                if keep_interpolations and j + 1 < n and text[j + 1] == '"':
                    add_error("Adjacent C# string quotes.", cur_line, j - cur_line_start + 1)
                blank_range(body_start, j + 1)
                return j + 1, cur_line, cur_line_start, False
            j += 1

        blank_range(body_start, n)
        kind_lbl = "verbatim string" if is_verbatim else "string"
        add_error(f"Unclosed {kind_lbl} literal.", str_line, str_col)
        return n, cur_line, cur_line_start, False

    while i < n:
        ch = text[i]
        if ch == "\n":
            line_no += 1
            line_start = i + 1
            at_line_start = True
            i += 1
            continue

        if ch in (" ", "\t", "\r"):
            i += 1
            continue

        if at_line_start and ch == "#":
            eol = text.find("\n", i)
            if eol < 0:
                eol = n
            line_slice = text[line_start:eol]
            col = i - line_start + 1
            m_dir = _CS_PREPROC_RE.match(line_slice)
            if m_dir:
                kw = m_dir.group(1)
                if kw == "if":
                    directives.append((line_no, "if"))
                    if_stack.append({
                        "line": line_no,
                        "col": col,
                        "has_else": False,
                        "saved_brackets": list(brackets),
                        "branch_end_brackets": None,
                    })
                elif kw == "elif":
                    directives.append((line_no, "elif"))
                    if not if_stack:
                        add_error("Unexpected #elif without matching #if.", line_no, col)
                    elif if_stack[-1]["has_else"]:
                        add_error(f"#elif after #else (for #if at line {if_stack[-1]['line']}).", line_no, col)
                    else:
                        entry = if_stack[-1]
                        if entry["branch_end_brackets"] is None:
                            entry["branch_end_brackets"] = list(brackets)
                        elif [b[0] for b in brackets] != [b[0] for b in entry["branch_end_brackets"]]:
                            add_error(
                                f"Mismatched bracket balance between #if (line {entry['line']}) and #elif branch.",
                                line_no,
                                col,
                            )
                        brackets = list(entry["saved_brackets"])
                elif kw == "else":
                    directives.append((line_no, "else"))
                    if not if_stack:
                        add_error("Unexpected #else without matching #if.", line_no, col)
                    elif if_stack[-1]["has_else"]:
                        add_error(f"Duplicate #else for #if at line {if_stack[-1]['line']}.", line_no, col)
                    else:
                        entry = if_stack[-1]
                        entry["has_else"] = True
                        if entry["branch_end_brackets"] is None:
                            entry["branch_end_brackets"] = list(brackets)
                        elif [b[0] for b in brackets] != [b[0] for b in entry["branch_end_brackets"]]:
                            add_error(
                                f"Mismatched bracket balance between #if (line {entry['line']}) and #elif branch.",
                                line_no,
                                col,
                            )
                        brackets = list(entry["saved_brackets"])
                elif kw == "endif":
                    directives.append((line_no, "endif"))
                    if not if_stack:
                        add_error("Unexpected #endif without matching #if.", line_no, col)
                    else:
                        entry = if_stack.pop()
                        if entry["branch_end_brackets"] is not None:
                            if [b[0] for b in brackets] != [b[0] for b in entry["branch_end_brackets"]]:
                                add_error(
                                    f"Mismatched bracket balance between #if (line {entry['line']}) and #else/#elif branch.",
                                    line_no,
                                    col,
                                )
                                brackets = list(entry["branch_end_brackets"])
                elif kw == "region":
                    region_stack.append((line_no, col))
                elif kw == "endregion":
                    if not region_stack:
                        add_error("Unexpected #endregion without matching #region.", line_no, col)
                    else:
                        region_stack.pop()
            blank_range(i, eol)
            i = eol
            at_line_start = False
            continue

        at_line_start = False

        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            eol = text.find("\n", i)
            if eol < 0:
                eol = n
            blank_range(i, eol)
            i = eol
            continue

        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            start_line = line_no
            start_col = i - line_start + 1
            end_pos = text.find("*/", i + 2)
            if end_pos < 0:
                blank_range(i, n)
                add_error(f"Unclosed block comment /* opened at line {start_line}.", start_line, start_col)
                i = n
                break
            seg = text[i:end_pos + 2]
            nl_count = seg.count("\n")
            if nl_count:
                line_no += nl_count
                line_start = i + seg.rfind("\n") + 1
            blank_range(i, end_pos + 2)
            i = end_pos + 2
            continue

        if ch in ('"', "$"):
            d_pos = i
            while d_pos < n and text[d_pos] == "$":
                d_pos += 1
            q_pos = d_pos
            quotes = 0
            while q_pos < n and text[q_pos] == '"':
                quotes += 1
                q_pos += 1
            if quotes < 3 and d_pos > i + 1:
                # A long invalid prefix must not cause a rescan for every '$'.
                i = d_pos - 1
                continue
            if quotes >= 3:
                start_line = line_no
                start_col = i - line_start + 1
                close_seq = '"' * quotes
                end_pos = text.find(close_seq, q_pos)
                if end_pos < 0:
                    blank_range(i, n)
                    add_error(f"Unclosed raw string literal opened at line {start_line}.", start_line, start_col)
                    i = n
                    break
                end_pos += quotes
                seg = text[i:end_pos]
                nl_count = seg.count("\n")
                if nl_count:
                    line_no += nl_count
                    line_start = i + seg.rfind("\n") + 1
                blank_range(i, end_pos)
                i = end_pos
                continue

        str_prefix_len = 0
        is_verbatim = False
        is_interp = False
        if ch == '"':
            str_prefix_len = 1
        elif ch == "@" and i + 1 < n and text[i + 1] == '"':
            str_prefix_len = 2
            is_verbatim = True
        elif ch == "$" and i + 1 < n and text[i + 1] == '"':
            str_prefix_len = 2
            is_interp = True
        elif (
            (ch == "$" and i + 2 < n and text[i + 1] == "@" and text[i + 2] == '"')
            or (ch == "@" and i + 2 < n and text[i + 1] == "$" and text[i + 2] == '"')
        ):
            str_prefix_len = 3
            is_verbatim = True
            is_interp = True

        if str_prefix_len > 0:
            str_line = line_no
            str_col = i - line_start + 1
            blank_range(i, i + str_prefix_len)
            i, line_no, line_start, _ = scan_string_segment(
                i + str_prefix_len,
                line_no,
                line_start,
                is_verbatim=is_verbatim,
                is_interp=is_interp,
                str_line=str_line,
                str_col=str_col,
                body_start=i + str_prefix_len,
            )
            continue

        if ch == "'":
            start_line = line_no
            start_col = i - line_start + 1
            j = i + 1
            closed = False
            while j < n:
                c2 = text[j]
                if c2 == "\n":
                    break
                if c2 == "\\":
                    if j + 1 < n and text[j + 1] != "\n":
                        j += 2
                        continue
                    break
                if c2 == "'":
                    closed = True
                    j += 1
                    break
                j += 1
            blank_range(i, j)
            if not closed:
                add_error("Unclosed character literal.", start_line, start_col)
            i = j
            continue

        if interp_stack:
            top = interp_stack[-1]
            if ch == ":" and top["brace_depth"] == 0 and top["paren_depth"] == 0 and top["bracket_depth"] == 0:
                j = i + 1
                while j < n and text[j] != "}":
                    if text[j] == "\n":
                        if not top["is_verbatim"]:
                            break
                        line_no += 1
                        line_start = j + 1
                    j += 1
                blank_range(i, j)
                i = j
                continue
            if ch == "{":
                top["brace_depth"] += 1
                brackets.append((ch, line_no, i - line_start + 1))
                masked_chars[i] = " "
                i += 1
                continue
            if ch == "}":
                if top["brace_depth"] == 0:
                    frame = interp_stack.pop()
                    masked_chars[i] = " "
                    i, line_no, line_start, _ = scan_string_segment(
                        i + 1,
                        line_no,
                        line_start,
                        is_verbatim=frame["is_verbatim"],
                        is_interp=True,
                        str_line=frame["str_line"],
                        str_col=frame["str_col"],
                        body_start=i + 1,
                    )
                    continue
                top["brace_depth"] -= 1
                if brackets and brackets[-1][0] == "{":
                    brackets.pop()
                else:
                    add_error("Unexpected closing '}' inside interpolation.", line_no, i - line_start + 1)
                masked_chars[i] = " "
                i += 1
                continue
            if ch == "(":
                top["paren_depth"] += 1
            elif ch == ")" and top["paren_depth"] > 0:
                top["paren_depth"] -= 1
            elif ch == "[":
                top["bracket_depth"] += 1
            elif ch == "]" and top["bracket_depth"] > 0:
                top["bracket_depth"] -= 1
            if not keep_interpolations:
                masked_chars[i] = " "

        if ch in _CS_BRACKET_PAIRS:
            brackets.append((ch, line_no, i - line_start + 1))
            i += 1
            continue
        if ch in _CS_CLOSING_TO_OPEN:
            col = i - line_start + 1
            expected_open = _CS_CLOSING_TO_OPEN[ch]
            if not brackets:
                add_error(f"Unexpected closing '{ch}'.", line_no, col)
            elif brackets[-1][0] != expected_open:
                open_ch, open_ln, _ = brackets[-1]
                expected_close = _CS_BRACKET_PAIRS[open_ch]
                add_error(
                    f"Mismatched closing '{ch}' (expected '{expected_close}' for '{open_ch}' opened at line {open_ln}).",
                    line_no,
                    col,
                )
                for back in range(len(brackets) - 1, -1, -1):
                    if brackets[back][0] == expected_open:
                        del brackets[back:]
                        break
            else:
                brackets.pop()
            i += 1
            continue

        i += 1

    for frame in reversed(interp_stack):
        add_error("Unclosed interpolated string literal.", frame["str_line"], frame["str_col"])
    for entry in reversed(if_stack):
        add_error(f"Unclosed #if directive opened at line {entry['line']}.", entry["line"], entry["col"])
    for r_ln, r_col in reversed(region_stack):
        add_error(f"Unclosed #region directive opened at line {r_ln}.", r_ln, r_col)
    for open_ch, open_ln, open_col in reversed(brackets):
        add_error(f"Unclosed '{open_ch}' opened at line {open_ln}.", open_ln, open_col)

    return "".join(masked_chars), errors, directives


# ---------------------------------------------------------------------------
# Optional tree-sitter-c-sharp backend (with automatic heuristic fallback)
# ---------------------------------------------------------------------------

_TS_CS_LOCK = threading.Lock()
_TS_CS_CACHE: tuple[str, Any] | None = None
_RUST_CS_CACHE: tuple[str, Any | None] | None = None
_TS_CS_LOCAL = threading.local()

_TS_CS_TYPE_KINDS: dict[str, str] = {
    "class_declaration": "class",
    "struct_declaration": "struct",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "record_declaration": "record",
    "record_struct_declaration": "record",
}

_TS_CS_PREPROC_CONTAINERS = frozenset({
    "preproc_if",
    "preproc_elif",
    "preproc_else",
    "preproc_region",
})


def _cs_parser_mode() -> str:
    raw = (os.environ.get("MCP_CSHARP_PARSER") or "auto").strip().casefold()
    if raw in ("heuristic", "fallback", "lexer", "off", "false", "0", "none"):
        return "heuristic"
    if raw in ("rust", "rust-tree-sitter", "fastcore", "native"):
        return "rust"
    if raw in ("tree-sitter", "treesitter", "ts", "python-tree-sitter", "on", "true", "1"):
        return "tree-sitter"
    return "auto"


def reset_csharp_parser_cache() -> None:
    """Reset cached C# parser loader state (Rust fastcore and Python tree-sitter; mainly for tests)."""
    global _TS_CS_CACHE, _RUST_CS_CACHE
    with _TS_CS_LOCK:
        _TS_CS_CACHE = None
        _RUST_CS_CACHE = None
    _TS_CS_LOCAL.parser = None
    _TS_CS_LOCAL.lang_id = None


def _get_rust_csharp_ast() -> Any | None:
    """Return native _mcp_fastcore module when C# AST functions are compiled and enabled."""
    global _RUST_CS_CACHE
    mode = _cs_parser_mode()
    if mode in ("heuristic", "tree-sitter"):
        return None
    with _TS_CS_LOCK:
        if _RUST_CS_CACHE is not None and _RUST_CS_CACHE[0] == mode:
            return _RUST_CS_CACHE[1]
    mod: Any | None = None
    try:
        import _mcp_fastcore  # type: ignore[import-not-found]

        if callable(getattr(_mcp_fastcore, "check_csharp_syntax", None)) and callable(
            getattr(_mcp_fastcore, "extract_csharp_outline", None)
        ):
            mod = _mcp_fastcore
    except Exception:
        mod = None
    with _TS_CS_LOCK:
        _RUST_CS_CACHE = (mode, mod)
    return mod


def _get_ts_csharp_language() -> Any | None:
    global _TS_CS_CACHE
    mode = _cs_parser_mode()
    if mode in ("heuristic", "rust"):
        return None
    with _TS_CS_LOCK:
        if _TS_CS_CACHE is not None and _TS_CS_CACHE[0] == mode:
            return _TS_CS_CACHE[1]
    lang: Any | None = None
    try:
        import tree_sitter  # type: ignore[import-not-found]
        import tree_sitter_c_sharp  # type: ignore[import-not-found]

        raw_lang = tree_sitter_c_sharp.language()
        lang = tree_sitter.Language(raw_lang)
    except Exception:
        lang = None
    with _TS_CS_LOCK:
        _TS_CS_CACHE = (mode, lang)
    return lang


def _get_ts_csharp_parser() -> Any | None:
    lang = _get_ts_csharp_language()
    if lang is None:
        return None
    cached_parser = getattr(_TS_CS_LOCAL, "parser", None)
    if cached_parser is not None and getattr(_TS_CS_LOCAL, "lang_id", None) == id(lang):
        return cached_parser
    try:
        import tree_sitter  # type: ignore[import-not-found]

        try:
            parser = tree_sitter.Parser(lang)
        except TypeError:
            parser = tree_sitter.Parser()
            parser.set_language(lang)
    except Exception:
        return None
    _TS_CS_LOCAL.parser = parser
    _TS_CS_LOCAL.lang_id = id(lang)
    return parser


def csharp_parser_info() -> dict[str, Any]:
    """Return active C# syntax/outline parser backend diagnostics (rust-tree-sitter -> tree-sitter -> heuristic)."""
    mode = _cs_parser_mode()
    rust_mod = _get_rust_csharp_ast()
    py_lang = None if rust_mod is not None else _get_ts_csharp_language()
    if rust_mod is not None:
        backend = "rust-tree-sitter"
    elif py_lang is not None:
        backend = "tree-sitter"
    else:
        backend = "heuristic"
    return {
        "backend": backend,
        "mode": mode,
        "rust_available": rust_mod is not None,
        "tree_sitter_available": (rust_mod is not None) or (py_lang is not None),
    }


def _cs_extract_preprocessor_branch_views(text: str, *, max_views: int = 4) -> list[str]:
    """Produce pure-C# branch views for #if/#elif/#else blocks preserving line numbers."""
    lines = text.splitlines(keepends=True)
    if not lines:
        return [text]

    # Measure maximum branch count across any #if block
    branch_counts: list[int] = []
    count_stack: list[int] = []
    for ln in lines:
        m = _CS_PREPROC_RE.match(ln)
        if not m:
            continue
        kw = m.group(1)
        if kw == "if":
            count_stack.append(1)
        elif kw in ("elif", "else") and count_stack:
            count_stack[-1] += 1
        elif kw == "endif" and count_stack:
            branch_counts.append(count_stack.pop())
    branch_counts.extend(count_stack)
    num_views = min(max_views, max(2, max(branch_counts, default=1)))

    views: list[str] = []
    seen: set[str] = set()
    for target in range(num_views):
        out_lines: list[str] = []
        # Each frame: [current_branch_idx, is_active]
        stack: list[list[Any]] = []
        for ln in lines:
            eol = "\r\n" if ln.endswith("\r\n") else ("\n" if ln.endswith("\n") else ("\r" if ln.endswith("\r") else ""))
            m = _CS_PREPROC_RE.match(ln)
            if m:
                kw = m.group(1)
                if kw == "if":
                    stack.append([0, target == 0])
                elif kw == "elif" and stack:
                    stack[-1][0] += 1
                    stack[-1][1] = stack[-1][0] == target
                elif kw == "else" and stack:
                    stack[-1][0] += 1
                    stack[-1][1] = target >= stack[-1][0]
                elif kw == "endif" and stack:
                    stack.pop()
                out_lines.append(eol)
                continue
            if all(frame[1] for frame in stack):
                out_lines.append(ln)
            else:
                out_lines.append(eol)
        joined = "".join(out_lines)
        if joined not in seen:
            seen.add(joined)
            views.append(joined)
    return views


def _byte_col_to_char_offset(orig_lines: list[str], row: int, byte_col: int) -> int:
    if not (0 <= row < len(orig_lines)):
        return max(1, byte_col + 1)
    raw = orig_lines[row].encode("utf-8")
    prefix = raw[:max(0, byte_col)].decode("utf-8", errors="replace")
    return len(prefix) + 1


def _collect_ts_syntax_errors(
    root: Any,
    source_bytes: bytes,
    orig_lines: list[str],
    *,
    max_errors: int = 10,
) -> list[dict[str, Any]]:
    """Iteratively collect ERROR and MISSING nodes from a tree-sitter CST."""
    errors: list[dict[str, Any]] = []
    seen: set[tuple[int, int, str]] = set()
    stack: list[Any] = [root]

    while stack and len(errors) < max_errors:
        node = stack.pop()
        is_missing = bool(getattr(node, "is_missing", False))
        node_type = str(getattr(node, "type", ""))
        children = list(getattr(node, "children", ()) or ())

        if is_missing:
            row, byte_col = node.start_point
            line_no = int(row) + 1
            offset = _byte_col_to_char_offset(orig_lines, int(row), int(byte_col))
            expected = node_type or "token"
            msg = (
                f"Syntax error: missing '{expected}'."
                if len(expected) <= 4 or not expected.replace("_", "").isalnum()
                else f"Syntax error: missing {expected}."
            )
            key = (line_no, offset, msg)
            if key not in seen:
                seen.add(key)
                line_txt = orig_lines[row].rstrip("\r\n") if 0 <= row < len(orig_lines) else ""
                errors.append({"line": line_no, "offset": offset, "error": msg, "text": line_txt})
            continue

        if node_type == "ERROR":
            has_nested_err = any(
                bool(getattr(ch, "is_missing", False)) or str(getattr(ch, "type", "")) == "ERROR"
                for ch in children
            )
            if has_nested_err:
                for ch in reversed(children):
                    if bool(getattr(ch, "has_error", False)) or bool(getattr(ch, "is_missing", False)) or str(getattr(ch, "type", "")) == "ERROR":
                        stack.append(ch)
                continue
            row, byte_col = node.start_point
            line_no = int(row) + 1
            offset = _byte_col_to_char_offset(orig_lines, int(row), int(byte_col))
            start_b = int(getattr(node, "start_byte", 0))
            end_b = int(getattr(node, "end_byte", start_b))
            raw_snip = source_bytes[start_b:min(end_b, start_b + 80)].decode("utf-8", errors="replace")
            snip = _compact_whitespace(raw_snip, limit=60)
            msg = f"Syntax error near '{snip}'." if snip else "Syntax error."
            key = (line_no, offset, msg)
            if key not in seen:
                seen.add(key)
                line_txt = orig_lines[row].rstrip("\r\n") if 0 <= row < len(orig_lines) else ""
                errors.append({"line": line_no, "offset": offset, "error": msg, "text": line_txt})
            continue

        if bool(getattr(node, "has_error", False)):
            for ch in reversed(children):
                if bool(getattr(ch, "has_error", False)) or bool(getattr(ch, "is_missing", False)) or str(getattr(ch, "type", "")) == "ERROR":
                    stack.append(ch)

    errors.sort(key=lambda item: (item["line"], item["offset"]))
    return errors[:max_errors]


def _check_csharp_syntax_tree_sitter(
    text: str,
    path: str,
    directives: list[tuple[int, str]],
) -> dict[str, Any] | None:
    parser = _get_ts_csharp_parser()
    if parser is None:
        return None
    line_count = _count_lines(text)
    orig_lines = text.splitlines()
    source_bytes = text.encode("utf-8")
    try:
        tree = parser.parse(source_bytes)
    except Exception:
        return None
    root = getattr(tree, "root_node", None)
    if root is None:
        return None

    if not bool(getattr(root, "has_error", False)):
        return {
            "path": path,
            "ok": True,
            "language": "csharp",
            "parser": "tree-sitter",
            "lines": line_count,
        }

    # If preprocessor #if/#elif/#else directives are present, validate each branch
    # independently to avoid false positives on preprocessor-split headers.
    has_cond_preproc = any(kw in ("if", "elif", "else") for _, kw in directives)
    ts_errors: list[dict[str, Any]] = []
    if has_cond_preproc:
        branch_views = _cs_extract_preprocessor_branch_views(text)
        all_branches_ok = True
        for view in branch_views:
            view_bytes = view.encode("utf-8")
            try:
                v_tree = parser.parse(view_bytes)
            except Exception:
                return None
            v_root = getattr(v_tree, "root_node", None)
            if v_root is not None and bool(getattr(v_root, "has_error", False)):
                all_branches_ok = False
                ts_errors = _collect_ts_syntax_errors(v_root, view_bytes, orig_lines)
                if ts_errors:
                    break
        if all_branches_ok:
            return {
                "path": path,
                "ok": True,
                "language": "csharp",
                "parser": "tree-sitter",
                "lines": line_count,
            }
    else:
        ts_errors = _collect_ts_syntax_errors(root, source_bytes, orig_lines)

    if not ts_errors:
        ts_errors = [{"line": 1, "offset": 1, "error": "C# syntax error.", "text": orig_lines[0] if orig_lines else ""}]
    first = ts_errors[0]
    return {
        "path": path,
        "ok": False,
        "language": "csharp",
        "parser": "tree-sitter",
        "error": first["error"],
        "line": first["line"],
        "offset": first["offset"],
        "text": first["text"],
        "lines": line_count,
        "errors": ts_errors[:10],
    }


def _check_csharp_syntax_rust(text: str, path: str) -> dict[str, Any] | None:
    mod = _get_rust_csharp_ast()
    if mod is None:
        return None
    try:
        res = mod.check_csharp_syntax(text, path)
    except Exception:
        return None
    return dict(res) if isinstance(res, dict) else None


def check_csharp_body_syntax(body: str) -> dict[str, Any] | None:
    """Parse an already lexed Unity method body, retaining the caller's coordinates."""
    wrapped = "static class McpSnippet { static object Execute() {\n" + body + "\n} }"
    path = "McpSnippet.cs"
    result = _check_csharp_syntax_rust(wrapped, path)
    if result is None:
        directives = [(i, m.group(1)) for i, line in enumerate(body.splitlines(), 2)
                      if (m := _CS_PREPROC_RE.match(line))] if "#" in body else []
        result = _check_csharp_syntax_tree_sitter(wrapped, path, directives)
    if result is None:
        return None
    info = {"ok": bool(result.get("ok")), "parser": result.get("parser", "tree-sitter")}
    if not info["ok"]:
        info.update(
            line=max(1, min(body.count("\n") + 1, int(result.get("line") or 1) - 1)),
            offset=int(result.get("offset") or 1),
            error=str(result.get("error") or "C# syntax error.")[:200],
        )
    return info


def check_csharp_syntax(text: str, path: str) -> dict[str, Any]:
    line_count = _count_lines(text)
    _, lex_errors, directives = scan_csharp_lex(text)
    if lex_errors:
        first = lex_errors[0]
        return {
            "path": path,
            "ok": False,
            "language": "csharp",
            "parser": "heuristic",
            "error": first["error"],
            "line": first["line"],
            "offset": first["offset"],
            "text": first["text"],
            "lines": line_count,
            "errors": lex_errors[:10],
        }
    rust_res = _check_csharp_syntax_rust(text, path)
    if rust_res is not None:
        return rust_res
    ts_res = _check_csharp_syntax_tree_sitter(text, path, directives)
    if ts_res is not None:
        return ts_res
    return {
        "path": path,
        "ok": True,
        "language": "csharp",
        "parser": "heuristic",
        "lines": line_count,
    }

# ---------------------------------------------------------------------------
# C# structural outline parser
# ---------------------------------------------------------------------------

def _cs_strip_leading_attributes(stmt: str) -> tuple[str, list[str], int]:
    pos = 0
    n = len(stmt)
    attrs: list[str] = []
    while pos < n:
        while pos < n and stmt[pos] in " \t\r\n":
            pos += 1
        if pos < n and stmt[pos] == "[":
            depth = 0
            start = pos
            while pos < n:
                if stmt[pos] == "[":
                    depth += 1
                elif stmt[pos] == "]":
                    depth -= 1
                    if depth == 0:
                        pos += 1
                        break
                pos += 1
            attrs.append(stmt[start:pos])
            continue
        break
    return stmt[pos:], attrs, stmt[:pos].count("\n")


def _cs_top_level_index(text: str, target: str) -> int:
    p_depth = b_depth = a_depth = 0
    tlen = len(target)
    n = len(text)
    i = 0
    while i <= n - tlen:
        ch = text[i]
        if p_depth == 0 and b_depth == 0 and a_depth == 0 and text[i:i + tlen] == target:
            if target == "=":
                prev_ch = text[i - 1] if i > 0 else ""
                next_ch = text[i + 1] if i + 1 < n else ""
                if prev_ch in ("=", "!", "<", ">") or next_ch in ("=", ">"):
                    i += 1
                    continue
            return i
        if ch == "(":
            p_depth += 1
        elif ch == ")" and p_depth > 0:
            p_depth -= 1
        elif ch == "[":
            b_depth += 1
        elif ch == "]" and b_depth > 0:
            b_depth -= 1
        elif ch == "<":
            a_depth += 1
        elif ch == ">" and a_depth > 0:
            a_depth -= 1
        i += 1
    return -1


def _cs_extract_method_name(head_before_paren: str) -> str | None:
    cleaned = head_before_paren.strip()
    if not cleaned:
        return None
    if cleaned.endswith(">"):
        depth = 0
        pos = len(cleaned) - 1
        while pos >= 0:
            if cleaned[pos] == ">":
                depth += 1
            elif cleaned[pos] == "<":
                depth -= 1
                if depth == 0:
                    cleaned = cleaned[:pos].rstrip()
                    break
            pos -= 1
    m_op = re.search(r"\boperator\s+([^\s(]+)$", cleaned)
    if m_op:
        return f"operator {m_op.group(1)}"
    m_dtor = re.search(r"(~[A-Za-z_]\w*)$", cleaned)
    if m_dtor:
        return m_dtor.group(1)
    m_id = re.search(r"([A-Za-z_]\w*)$", cleaned)
    if not m_id:
        return None
    name = m_id.group(1)
    if name in _CS_CONTROL_KEYWORDS or name in _CS_MODIFIERS:
        return None
    return name


def _cs_extract_last_ident(head: str) -> str | None:
    cleaned = re.sub(r"\s+", " ", head).strip()
    if not cleaned:
        return None
    if re.search(r"\bthis\s*\[", cleaned):
        return "this[]"
    m = re.search(r"([A-Za-z_]\w*)\s*$", cleaned)
    if not m:
        return None
    name = m.group(1)
    if name in _CS_CONTROL_KEYWORDS or name in _CS_MODIFIERS:
        return None
    return name


def _cs_extract_field_names(head: str) -> list[str]:
    eq_idx = _cs_top_level_index(head, "=")
    decl = head[:eq_idx] if eq_idx >= 0 else head
    names: list[str] = []
    p_depth = b_depth = a_depth = 0
    parts: list[str] = []
    start = 0
    for idx, ch in enumerate(decl):
        if ch == "(":
            p_depth += 1
        elif ch == ")" and p_depth > 0:
            p_depth -= 1
        elif ch == "[":
            b_depth += 1
        elif ch == "]" and b_depth > 0:
            b_depth -= 1
        elif ch == "<":
            a_depth += 1
        elif ch == ">" and a_depth > 0:
            a_depth -= 1
        elif ch == "," and p_depth == 0 and b_depth == 0 and a_depth == 0:
            parts.append(decl[start:idx])
            start = idx + 1
    parts.append(decl[start:])
    for part in parts:
        sub_eq = _cs_top_level_index(part, "=")
        sub = part[:sub_eq] if sub_eq >= 0 else part
        ident = _cs_extract_last_ident(sub)
        if ident:
            names.append(ident)
    return names


def _ts_node_text(node: Any, source_bytes: bytes) -> str:
    return source_bytes[int(node.start_byte):int(node.end_byte)].decode("utf-8", errors="replace")


def _ts_cs_child_name(node: Any, source_bytes: bytes) -> str | None:
    getter = getattr(node, "child_by_field_name", None)
    if callable(getter):
        named = getter("name")
        if named is not None:
            txt = _ts_node_text(named, source_bytes).strip()
            if txt:
                return txt
    for ch in getattr(node, "children", ()) or ():
        ctype = str(getattr(ch, "type", ""))
        if ctype in ("identifier", "qualified_name", "generic_name"):
            txt = _ts_node_text(ch, source_bytes).strip()
            if txt:
                return txt
    return None


def _extract_csharp_outline_tree_sitter(
    text: str,
    path: str,
    *,
    include_fields: bool = True,
) -> dict[str, Any] | None:
    parser = _get_ts_csharp_parser()
    if parser is None:
        return None
    orig_lines = text.splitlines()
    total_lines = len(orig_lines)
    source_bytes = text.encode("utf-8")
    try:
        tree = parser.parse(source_bytes)
    except Exception:
        return None
    root = getattr(tree, "root_node", None)
    if root is None:
        return None

    symbols: list[dict[str, Any]] = []

    def build_signature(attr_ln: int, decl_ln: int, raw_end_ln: int) -> str:
        has_serialize = False
        if attr_ln < decl_ln:
            for al in range(attr_ln, decl_ln):
                al_txt = orig_lines[al - 1].strip() if 1 <= al <= total_lines else ""
                if "SerializeField" in al_txt:
                    has_serialize = True
                    break
        span_end = min(raw_end_ln, decl_ln + 2, total_lines)
        decl_lines = []
        for ln in range(decl_ln, span_end + 1):
            t = orig_lines[ln - 1].strip()
            cm = t.find("//")
            if cm > 0 and '"' not in t[:cm]:
                t = t[:cm].rstrip()
            if t:
                decl_lines.append(t)
            if any(tok in t for tok in ("{", ";", "=>")):
                break
        joined = " ".join(decl_lines)
        joined = re.sub(r"\s*\{\s*$", "", joined)
        joined = re.sub(r"\s*;\s*$", "", joined)
        if has_serialize and "[SerializeField]" not in joined:
            joined = f"[SerializeField] {joined}"
        return _compact_whitespace(joined)

    def decl_lines_span(node: Any) -> tuple[int, int, int]:
        children = list(getattr(node, "children", ()) or ())
        end_ln = int(node.end_point[0]) + 1
        attr_ln = int(node.start_point[0]) + 1
        decl_ln = attr_ln
        for ch in children:
            if str(getattr(ch, "type", "")) != "attribute_list":
                decl_ln = int(ch.start_point[0]) + 1
                break
        return attr_ln, decl_ln, end_ln

    def add_sym(
        name: str,
        kind: str,
        parent_q: str | None,
        attr_ln: int,
        decl_ln: int,
        end_ln: int,
    ) -> dict[str, Any]:
        qual = f"{parent_q}.{name}" if parent_q else name
        sym: dict[str, Any] = {
            "name": name,
            "qualified": qual,
            "kind": kind,
            "line": decl_ln,
            "end_line": end_ln,
            "signature": build_signature(attr_ln, decl_ln, end_ln),
        }
        if parent_q:
            sym["parent"] = parent_q
        if attr_ln < decl_ln:
            sym["attr_line"] = attr_ln
        symbols.append(sym)
        return sym

    def extract_var_names(decl_node: Any) -> list[str]:
        names: list[str] = []
        for ch in getattr(decl_node, "children", ()) or ():
            ctype = str(getattr(ch, "type", ""))
            if ctype == "variable_declaration":
                for sub in getattr(ch, "children", ()) or ():
                    if str(getattr(sub, "type", "")) == "variable_declarator":
                        vname = _ts_cs_child_name(sub, source_bytes)
                        if vname:
                            names.append(vname)
            elif ctype == "variable_declarator":
                vname = _ts_cs_child_name(ch, source_bytes)
                if vname:
                    names.append(vname)
        return names

    def walk_container(container: Any, parent_q: str | None) -> None:
        active_parent = parent_q
        for child in getattr(container, "children", ()) or ():
            ctype = str(getattr(child, "type", ""))
            if ctype in _TS_CS_PREPROC_CONTAINERS or ctype == "declaration_list":
                walk_container(child, active_parent)
                continue

            if ctype == "namespace_declaration":
                ns_name = _ts_cs_child_name(child, source_bytes)
                if not ns_name:
                    continue
                attr_ln, decl_ln, end_ln = decl_lines_span(child)
                ns_sym = add_sym(ns_name, "namespace", active_parent, attr_ln, decl_ln, end_ln)
                body_getter = getattr(child, "child_by_field_name", None)
                body = body_getter("body") if callable(body_getter) else None
                if body is None:
                    for sub in getattr(child, "children", ()) or ():
                        if str(getattr(sub, "type", "")) == "declaration_list":
                            body = sub
                            break
                if body is not None:
                    walk_container(body, ns_sym["qualified"])
                continue

            if ctype == "file_scoped_namespace_declaration":
                ns_name = _ts_cs_child_name(child, source_bytes)
                if not ns_name:
                    continue
                attr_ln, decl_ln, end_ln = decl_lines_span(child)
                ns_sym = add_sym(ns_name, "namespace", active_parent, attr_ln, decl_ln, max(end_ln, total_lines))
                active_parent = ns_sym["qualified"]
                # Some grammar versions nest file-scoped declarations inside this node
                walk_container(child, active_parent)
                continue

            if ctype in _TS_CS_TYPE_KINDS:
                tname = _ts_cs_child_name(child, source_bytes)
                if not tname:
                    continue
                attr_ln, decl_ln, end_ln = decl_lines_span(child)
                tsym = add_sym(tname, _TS_CS_TYPE_KINDS[ctype], active_parent, attr_ln, decl_ln, end_ln)
                body_getter = getattr(child, "child_by_field_name", None)
                body = body_getter("body") if callable(body_getter) else None
                if body is None:
                    for sub in getattr(child, "children", ()) or ():
                        if str(getattr(sub, "type", "")) == "declaration_list":
                            body = sub
                            break
                if body is not None:
                    walk_container(body, tsym["qualified"])
                continue

            if ctype == "method_declaration":
                mname = _ts_cs_child_name(child, source_bytes)
                if mname:
                    attr_ln, decl_ln, end_ln = decl_lines_span(child)
                    add_sym(mname, "method", active_parent, attr_ln, decl_ln, end_ln)
                continue

            if ctype == "constructor_declaration":
                cname = _ts_cs_child_name(child, source_bytes)
                if cname:
                    attr_ln, decl_ln, end_ln = decl_lines_span(child)
                    add_sym(cname, "constructor", active_parent, attr_ln, decl_ln, end_ln)
                continue

            if ctype == "destructor_declaration":
                dname = _ts_cs_child_name(child, source_bytes)
                if dname:
                    if not dname.startswith("~"):
                        dname = f"~{dname}"
                    attr_ln, decl_ln, end_ln = decl_lines_span(child)
                    add_sym(dname, "destructor", active_parent, attr_ln, decl_ln, end_ln)
                continue

            if ctype in ("operator_declaration", "conversion_operator_declaration"):
                op_getter = getattr(child, "child_by_field_name", None)
                op_node = op_getter("operator") if callable(op_getter) else None
                op_txt = _ts_node_text(op_node, source_bytes).strip() if op_node is not None else "operator"
                attr_ln, decl_ln, end_ln = decl_lines_span(child)
                add_sym(f"operator {op_txt}", "operator", active_parent, attr_ln, decl_ln, end_ln)
                continue

            if ctype == "delegate_declaration":
                dname = _ts_cs_child_name(child, source_bytes)
                if dname:
                    attr_ln, decl_ln, end_ln = decl_lines_span(child)
                    add_sym(dname, "delegate", active_parent, attr_ln, decl_ln, end_ln)
                continue

            if ctype == "property_declaration":
                pname = _ts_cs_child_name(child, source_bytes)
                if pname:
                    attr_ln, decl_ln, end_ln = decl_lines_span(child)
                    add_sym(pname, "property", active_parent, attr_ln, decl_ln, end_ln)
                continue

            if ctype == "indexer_declaration":
                attr_ln, decl_ln, end_ln = decl_lines_span(child)
                add_sym("this[]", "indexer", active_parent, attr_ln, decl_ln, end_ln)
                continue

            if ctype == "event_declaration":
                ename = _ts_cs_child_name(child, source_bytes)
                if ename:
                    attr_ln, decl_ln, end_ln = decl_lines_span(child)
                    add_sym(ename, "event", active_parent, attr_ln, decl_ln, end_ln)
                continue

            if ctype == "event_field_declaration":
                attr_ln, decl_ln, end_ln = decl_lines_span(child)
                for ename in extract_var_names(child):
                    add_sym(ename, "event", active_parent, attr_ln, decl_ln, end_ln)
                continue

            if ctype == "field_declaration":
                if not include_fields:
                    continue
                is_const = any(
                    str(getattr(sub, "type", "")) == "modifier"
                    and _ts_node_text(sub, source_bytes).strip() == "const"
                    for sub in getattr(child, "children", ()) or ()
                )
                fkind = "constant" if is_const else "field"
                attr_ln, decl_ln, end_ln = decl_lines_span(child)
                for fname in extract_var_names(child):
                    add_sym(fname, fkind, active_parent, attr_ln, decl_ln, end_ln)
                continue

    walk_container(root, None)

    has_err = bool(getattr(root, "has_error", False))
    if has_err and not symbols and text.strip():
        return None

    out: dict[str, Any] = {
        "path": path,
        "language": "csharp",
        "parser": "tree-sitter",
        "total_lines": total_lines,
        "symbols": symbols,
    }
    if has_err:
        ts_errs = _collect_ts_syntax_errors(root, source_bytes, orig_lines, max_errors=1)
        if ts_errs:
            out["syntax_error"] = f"line {ts_errs[0]['line']}: {ts_errs[0]['error']}"
    return out


def _extract_csharp_outline_rust(
    text: str,
    path: str,
    *,
    include_fields: bool = True,
) -> dict[str, Any] | None:
    mod = _get_rust_csharp_ast()
    if mod is None:
        return None
    try:
        res = mod.extract_csharp_outline(text, path, include_fields=include_fields)
    except Exception:
        return None
    return dict(res) if isinstance(res, dict) else None


def extract_csharp_outline(text: str, path: str, *, include_fields: bool = True) -> dict[str, Any]:
    rust_out = _extract_csharp_outline_rust(text, path, include_fields=include_fields)
    if rust_out is not None:
        return rust_out
    ts_out = _extract_csharp_outline_tree_sitter(text, path, include_fields=include_fields)
    if ts_out is not None:
        return ts_out
    return _extract_csharp_outline_heuristic(text, path, include_fields=include_fields)


def _extract_csharp_outline_heuristic(text: str, path: str, *, include_fields: bool = True) -> dict[str, Any]:
    masked, lex_errors, directives = scan_csharp_lex(text)
    orig_lines = text.splitlines()
    total_lines = len(orig_lines)
    n = len(masked)

    dir_by_line = {ln: kw for ln, kw in directives}
    if_depth_stack: list[int] = []

    symbols: list[dict[str, Any]] = []
    scope_stack: list[dict[str, Any]] = []
    file_namespace: str | None = None

    i = 0
    line_no = 1
    brace_depth = 0
    paren_depth = 0
    bracket_depth = 0
    last_dir_line = 0

    stmt_start = 0
    stmt_start_line = 1
    stmt_has_content = False

    def current_scope() -> dict[str, Any] | None:
        return scope_stack[-1] if scope_stack else None

    def is_member_depth() -> bool:
        sc = current_scope()
        return brace_depth == (0 if sc is None else sc["body_depth"])

    def current_parent_qual() -> str | None:
        sc = current_scope()
        return sc["qualified"] if sc is not None else file_namespace

    def build_signature(attr_ln: int, decl_ln: int, raw_end_ln: int) -> str:
        has_serialize = False
        if attr_ln < decl_ln:
            for al in range(attr_ln, decl_ln):
                al_txt = orig_lines[al - 1].strip() if 1 <= al <= total_lines else ""
                if "SerializeField" in al_txt:
                    has_serialize = True
                    break
        span_end = min(raw_end_ln, decl_ln + 2, total_lines)
        decl_lines = []
        for ln in range(decl_ln, span_end + 1):
            t = orig_lines[ln - 1].strip()
            cm = t.find("//")
            if cm > 0 and '"' not in t[:cm]:
                t = t[:cm].rstrip()
            if t:
                decl_lines.append(t)
            if any(tok in t for tok in ("{", ";", "=>")):
                break
        joined = " ".join(decl_lines)
        joined = re.sub(r"\s*\{\s*$", "", joined)
        joined = re.sub(r"\s*;\s*$", "", joined)
        if has_serialize and "[SerializeField]" not in joined:
            joined = f"[SerializeField] {joined}"
        return _compact_whitespace(joined)

    def reset_stmt(next_pos: int, next_line: int) -> None:
        nonlocal stmt_start, stmt_start_line, stmt_has_content
        stmt_start = next_pos
        stmt_start_line = next_line
        stmt_has_content = False

    brace_owners: dict[int, dict[str, Any]] = {}
    pending_expr_sym: dict[str, Any] | None = None

    while i < n:
        if line_no != last_dir_line:
            last_dir_line = line_no
            dkw = dir_by_line.get(line_no)
            if dkw == "if":
                if_depth_stack.append(brace_depth)
            elif dkw in ("elif", "else") and if_depth_stack:
                brace_depth = if_depth_stack[-1]
                while scope_stack and scope_stack[-1]["body_depth"] > brace_depth:
                    scope_stack.pop()
            elif dkw == "endif" and if_depth_stack:
                if_depth_stack.pop()

        ch = masked[i]
        if ch == "\n":
            line_no += 1
            i += 1
            continue

        if not stmt_has_content:
            if ch in " \t\r":
                i += 1
                continue
            stmt_start = i
            stmt_start_line = line_no
            stmt_has_content = True

        if ch == "(":
            paren_depth += 1
            i += 1
            continue
        if ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
            i += 1
            continue
        if ch == "[":
            bracket_depth += 1
            i += 1
            continue
        if ch == "]":
            if bracket_depth > 0:
                bracket_depth -= 1
            i += 1
            continue

        if (
            ch == "="
            and i + 1 < n
            and masked[i + 1] == ">"
            and paren_depth == 0
            and bracket_depth == 0
            and is_member_depth()
            and pending_expr_sym is None
        ):
            sc = current_scope()
            if sc is not None and sc["kind"] in ("class", "struct", "interface", "record"):
                raw_stmt = masked[stmt_start:i]
                body_stmt, _, nl_skip = _cs_strip_leading_attributes(raw_stmt)
                decl_ln = stmt_start_line + nl_skip + body_stmt[:len(body_stmt) - len(body_stmt.lstrip())].count("\n")
                body_stripped = body_stmt.strip()
                paren_idx = _cs_top_level_index(body_stripped, "(")
                eq_idx = _cs_top_level_index(body_stripped, "=")
                if eq_idx < 0:
                    parent_q = current_parent_qual()
                    if paren_idx >= 0:
                        mname = _cs_extract_method_name(body_stripped[:paren_idx])
                        if mname:
                            qual = f"{parent_q}.{mname}" if parent_q else mname
                            sym: dict[str, Any] = {
                                "name": mname,
                                "qualified": qual,
                                "kind": "method",
                                "parent": parent_q,
                                "line": decl_ln,
                                "end_line": line_no,
                                "signature": build_signature(stmt_start_line, decl_ln, line_no),
                            }
                            if stmt_start_line < decl_ln:
                                sym["attr_line"] = stmt_start_line
                            symbols.append(sym)
                            pending_expr_sym = sym
                    else:
                        pname = _cs_extract_last_ident(body_stripped)
                        if pname:
                            qual = f"{parent_q}.{pname}" if parent_q else pname
                            sym = {
                                "name": pname,
                                "qualified": qual,
                                "kind": "property",
                                "parent": parent_q,
                                "line": decl_ln,
                                "end_line": line_no,
                                "signature": build_signature(stmt_start_line, decl_ln, line_no),
                            }
                            if stmt_start_line < decl_ln:
                                sym["attr_line"] = stmt_start_line
                            symbols.append(sym)
                            pending_expr_sym = sym
            i += 2
            continue

        if ch == "{":
            if paren_depth == 0 and bracket_depth == 0 and is_member_depth() and pending_expr_sym is None:
                raw_stmt = masked[stmt_start:i]
                body_stmt, _, nl_skip = _cs_strip_leading_attributes(raw_stmt)
                decl_ln = stmt_start_line + nl_skip + body_stmt[:len(body_stmt) - len(body_stmt.lstrip())].count("\n")
                body_stripped = body_stmt.strip()
                sc = current_scope()
                in_type = sc is not None and sc["kind"] in ("class", "struct", "interface", "record")
                in_enum = sc is not None and sc["kind"] == "enum"

                if not in_enum and body_stripped:
                    m_ns = _CS_NS_RE.search(body_stripped)
                    m_type = _CS_TYPE_RE.search(body_stripped)
                    eq_idx = _cs_top_level_index(body_stripped, "=")
                    paren_idx = _cs_top_level_index(body_stripped, "(")

                    if m_ns and not in_type:
                        ns_name = re.sub(r"\s+", "", m_ns.group(1))
                        parent_q = current_parent_qual()
                        qual = f"{parent_q}.{ns_name}" if parent_q else ns_name
                        sym = {
                            "name": ns_name,
                            "qualified": qual,
                            "kind": "namespace",
                            "line": decl_ln,
                            "end_line": line_no,
                            "signature": f"namespace {ns_name}",
                        }
                        if parent_q:
                            sym["parent"] = parent_q
                        symbols.append(sym)
                        scope_stack.append({
                            "kind": "namespace",
                            "name": ns_name,
                            "qualified": qual,
                            "body_depth": brace_depth + 1,
                            "sym_ref": sym,
                        })
                        brace_owners[brace_depth + 1] = {"sym": sym, "pop_scope": True}
                    elif m_type and (eq_idx < 0 or m_type.start() < eq_idx):
                        raw_kind = m_type.group(1).split()[0]
                        tname = m_type.group(2)
                        parent_q = current_parent_qual()
                        qual = f"{parent_q}.{tname}" if parent_q else tname
                        sym = {
                            "name": tname,
                            "qualified": qual,
                            "kind": raw_kind,
                            "line": decl_ln,
                            "end_line": line_no,
                            "signature": build_signature(stmt_start_line, decl_ln, line_no),
                        }
                        if stmt_start_line < decl_ln:
                            sym["attr_line"] = stmt_start_line
                        if parent_q:
                            sym["parent"] = parent_q
                        symbols.append(sym)
                        scope_stack.append({
                            "kind": raw_kind,
                            "name": tname,
                            "qualified": qual,
                            "body_depth": brace_depth + 1,
                            "sym_ref": sym,
                        })
                        brace_owners[brace_depth + 1] = {"sym": sym, "pop_scope": True}
                    elif in_type and eq_idx >= 0 and (paren_idx < 0 or eq_idx < paren_idx):
                        # Field with array/object initializer: wait for terminating ';'
                        brace_depth += 1
                        i += 1
                        continue
                    elif in_type:
                        parent_q = current_parent_qual()
                        if paren_idx >= 0 and (eq_idx < 0 or paren_idx < eq_idx):
                            mname = _cs_extract_method_name(body_stripped[:paren_idx])
                            if mname:
                                qual = f"{parent_q}.{mname}" if parent_q else mname
                                sym = {
                                    "name": mname,
                                    "qualified": qual,
                                    "kind": "method",
                                    "parent": parent_q,
                                    "line": decl_ln,
                                    "end_line": line_no,
                                    "signature": build_signature(stmt_start_line, decl_ln, line_no),
                                }
                                if stmt_start_line < decl_ln:
                                    sym["attr_line"] = stmt_start_line
                                symbols.append(sym)
                                brace_owners[brace_depth + 1] = {"sym": sym, "pop_scope": False}
                        else:
                            pname = _cs_extract_last_ident(body_stripped)
                            if pname:
                                qual = f"{parent_q}.{pname}" if parent_q else pname
                                kind = "event" if re.search(r"\bevent\b", body_stripped) else "property"
                                sym = {
                                    "name": pname,
                                    "qualified": qual,
                                    "kind": kind,
                                    "parent": parent_q,
                                    "line": decl_ln,
                                    "end_line": line_no,
                                    "signature": build_signature(stmt_start_line, decl_ln, line_no),
                                }
                                if stmt_start_line < decl_ln:
                                    sym["attr_line"] = stmt_start_line
                                symbols.append(sym)
                                brace_owners[brace_depth + 1] = {"sym": sym, "pop_scope": False}
                brace_depth += 1
                reset_stmt(i + 1, line_no)
                i += 1
                continue

            brace_depth += 1
            i += 1
            continue

        if ch == "}":
            owner = brace_owners.pop(brace_depth, None)
            if owner is not None:
                owner["sym"]["end_line"] = line_no
                if owner["pop_scope"] and scope_stack:
                    scope_stack.pop()
            if brace_depth > 0:
                brace_depth -= 1
            if is_member_depth() and pending_expr_sym is None and owner is not None:
                reset_stmt(i + 1, line_no)
            i += 1
            continue

        if ch == ";" and paren_depth == 0 and bracket_depth == 0 and is_member_depth():
            if pending_expr_sym is not None:
                pending_expr_sym["end_line"] = line_no
                pending_expr_sym = None
                reset_stmt(i + 1, line_no)
                i += 1
                continue

            raw_stmt = masked[stmt_start:i]
            body_stmt, _, nl_skip = _cs_strip_leading_attributes(raw_stmt)
            decl_ln = stmt_start_line + nl_skip + body_stmt[:len(body_stmt) - len(body_stmt.lstrip())].count("\n")
            body_stripped = body_stmt.strip()
            sc = current_scope()
            in_type = sc is not None and sc["kind"] in ("class", "struct", "interface", "record")
            in_enum = sc is not None and sc["kind"] == "enum"

            if not in_enum and body_stripped and not body_stripped.startswith("using "):
                m_ns = _CS_NS_RE.search(body_stripped)
                if m_ns and not in_type:
                    ns_name = re.sub(r"\s+", "", m_ns.group(1))
                    file_namespace = ns_name
                    symbols.append({
                        "name": ns_name,
                        "qualified": ns_name,
                        "kind": "namespace",
                        "line": decl_ln,
                        "end_line": total_lines,
                        "signature": f"namespace {ns_name};",
                    })
                elif in_type:
                    parent_q = current_parent_qual()
                    eq_idx = _cs_top_level_index(body_stripped, "=")
                    paren_idx = _cs_top_level_index(body_stripped, "(")
                    if re.search(r"\bdelegate\b", body_stripped) and paren_idx >= 0:
                        dname = _cs_extract_method_name(body_stripped[:paren_idx])
                        if dname:
                            qual = f"{parent_q}.{dname}" if parent_q else dname
                            sym = {
                                "name": dname,
                                "qualified": qual,
                                "kind": "delegate",
                                "parent": parent_q,
                                "line": decl_ln,
                                "end_line": line_no,
                                "signature": build_signature(stmt_start_line, decl_ln, line_no),
                            }
                            if stmt_start_line < decl_ln:
                                sym["attr_line"] = stmt_start_line
                            symbols.append(sym)
                    elif re.search(r"\bevent\b", body_stripped):
                        for ename in _cs_extract_field_names(body_stripped):
                            qual = f"{parent_q}.{ename}" if parent_q else ename
                            sym = {
                                "name": ename,
                                "qualified": qual,
                                "kind": "event",
                                "parent": parent_q,
                                "line": decl_ln,
                                "end_line": line_no,
                                "signature": build_signature(stmt_start_line, decl_ln, line_no),
                            }
                            if stmt_start_line < decl_ln:
                                sym["attr_line"] = stmt_start_line
                            symbols.append(sym)
                    elif paren_idx >= 0 and (eq_idx < 0 or paren_idx < eq_idx):
                        mname = _cs_extract_method_name(body_stripped[:paren_idx])
                        if mname:
                            qual = f"{parent_q}.{mname}" if parent_q else mname
                            sym = {
                                "name": mname,
                                "qualified": qual,
                                "kind": "method",
                                "parent": parent_q,
                                "line": decl_ln,
                                "end_line": line_no,
                                "signature": build_signature(stmt_start_line, decl_ln, line_no),
                            }
                            if stmt_start_line < decl_ln:
                                sym["attr_line"] = stmt_start_line
                            symbols.append(sym)
                    elif include_fields:
                        fkind = "constant" if re.search(r"\bconst\b", body_stripped) else "field"
                        for fname in _cs_extract_field_names(body_stripped):
                            qual = f"{parent_q}.{fname}" if parent_q else fname
                            sym = {
                                "name": fname,
                                "qualified": qual,
                                "kind": fkind,
                                "parent": parent_q,
                                "line": decl_ln,
                                "end_line": line_no,
                                "signature": build_signature(stmt_start_line, decl_ln, line_no),
                            }
                            if stmt_start_line < decl_ln:
                                sym["attr_line"] = stmt_start_line
                            symbols.append(sym)
            reset_stmt(i + 1, line_no)
            i += 1
            continue

        i += 1

    out: dict[str, Any] = {
        "path": path,
        "language": "csharp",
        "parser": "heuristic",
        "total_lines": total_lines,
        "symbols": symbols,
    }
    if lex_errors:
        out["syntax_error"] = f"line {lex_errors[0]['line']}: {lex_errors[0]['error']}"
    return out


# ---------------------------------------------------------------------------
# JSON syntax check & outline
# ---------------------------------------------------------------------------

def check_json_syntax(text: str, path: str) -> dict[str, Any]:
    line_count = _count_lines(text)
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        lines = text.splitlines()
        src_line = lines[exc.lineno - 1] if 1 <= exc.lineno <= len(lines) else ""
        return {
            "path": path,
            "ok": False,
            "language": "json",
            "error": exc.msg,
            "line": exc.lineno,
            "offset": exc.colno,
            "text": src_line.rstrip("\r\n"),
            "lines": line_count,
        }
    return {"path": path, "ok": True, "language": "json", "lines": line_count}


def extract_json_outline(text: str, path: str, *, include_fields: bool = True) -> dict[str, Any]:
    orig_lines = text.splitlines()
    total_lines = len(orig_lines)
    syntax_error: str | None = None
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        syntax_error = f"line {exc.lineno}: {exc.msg}"

    n = len(text)
    i = 0
    line_no = 1
    symbols: list[dict[str, Any]] = []
    max_symbols = 500

    # Stack of containers: {"kind": "object"|"array", "parent": str|None, "expect_key": bool, "pending_key": tuple|None, "pending_sym": dict|None}
    stack: list[dict[str, Any]] = []

    def close_pending_value(end_line: int) -> None:
        if stack and stack[-1]["pending_sym"] is not None:
            stack[-1]["pending_sym"]["end_line"] = end_line
            stack[-1]["pending_sym"] = None

    def register_key_value(val_kind: str, val_preview: str, end_line: int) -> dict[str, Any] | None:
        if not stack or stack[-1]["kind"] != "object":
            return None
        frame = stack[-1]
        pk = frame["pending_key"]
        frame["pending_key"] = None
        if pk is None or len(symbols) >= max_symbols:
            return None
        key_str, key_line = pk
        depth = len(stack)
        if depth > 2 or (depth == 2 and not include_fields):
            return None
        if depth == 1 and not include_fields and val_kind == "field":
            return None
        parent = frame["parent"]
        qual = f"{parent}.{key_str}" if parent else key_str
        sym: dict[str, Any] = {
            "name": key_str,
            "qualified": qual,
            "kind": val_kind,
            "line": key_line,
            "end_line": end_line,
            "signature": _compact_whitespace(f'"{key_str}": {val_preview}'),
        }
        if parent:
            sym["parent"] = parent
        symbols.append(sym)
        return sym

    def read_json_string(pos: int, cur_line: int) -> tuple[str, int, int]:
        j = pos + 1
        while j < n:
            c = text[j]
            if c == "\\":
                j += 2
                continue
            if c == '"':
                raw = text[pos:j + 1]
                try:
                    decoded = json.loads(raw)
                except Exception:
                    decoded = text[pos + 1:j]
                return str(decoded), j + 1, cur_line
            if c == "\n":
                cur_line += 1
            j += 1
        return text[pos + 1:n], n, cur_line

    while i < n:
        ch = text[i]
        if ch == "\n":
            line_no += 1
            i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue
        if ch == '"':
            s_line = line_no
            s_val, next_i, line_no = read_json_string(i, line_no)
            if stack and stack[-1]["kind"] == "object" and stack[-1]["expect_key"]:
                stack[-1]["pending_key"] = (s_val, s_line)
                stack[-1]["expect_key"] = False
            elif stack and stack[-1]["kind"] == "object" and stack[-1]["pending_key"] is not None:
                preview = _compact_whitespace(f'"{s_val}"', limit=60)
                register_key_value("field", preview, line_no)
            i = next_i
            continue
        if ch == ":":
            i += 1
            continue
        if ch == ",":
            close_pending_value(line_no)
            if stack and stack[-1]["kind"] == "object":
                stack[-1]["expect_key"] = True
                stack[-1]["pending_key"] = None
            i += 1
            continue
        if ch == "{":
            parent_qual: str | None = None
            sym_ref: dict[str, Any] | None = None
            if stack and stack[-1]["kind"] == "object" and stack[-1]["pending_key"] is not None:
                key_str = stack[-1]["pending_key"][0]
                p = stack[-1]["parent"]
                parent_qual = f"{p}.{key_str}" if p else key_str
                sym_ref = register_key_value("object", "{ ... }", line_no)
                stack[-1]["pending_sym"] = sym_ref
            stack.append({
                "kind": "object",
                "parent": parent_qual,
                "expect_key": True,
                "pending_key": None,
                "pending_sym": None,
            })
            i += 1
            continue
        if ch == "}":
            if stack:
                stack.pop()
            close_pending_value(line_no)
            i += 1
            continue
        if ch == "[":
            sym_ref = None
            if stack and stack[-1]["kind"] == "object" and stack[-1]["pending_key"] is not None:
                sym_ref = register_key_value("array", "[ ... ]", line_no)
                stack[-1]["pending_sym"] = sym_ref
            stack.append({
                "kind": "array",
                "parent": None,
                "expect_key": False,
                "pending_key": None,
                "pending_sym": None,
            })
            i += 1
            continue
        if ch == "]":
            if stack:
                stack.pop()
            close_pending_value(line_no)
            i += 1
            continue

        # Primitive literal (number, true, false, null)
        start_i = i
        while i < n and text[i] not in " \t\r\n,}]":
            i += 1
        prim = text[start_i:i]
        if stack and stack[-1]["kind"] == "object" and stack[-1]["pending_key"] is not None:
            register_key_value("field", prim, line_no)

    out: dict[str, Any] = {
        "path": path,
        "language": "json",
        "total_lines": total_lines,
        "symbols": symbols,
    }
    if syntax_error:
        out["syntax_error"] = syntax_error
    return out


# ---------------------------------------------------------------------------
# Lua lexer, syntax checker, and structural outline parser
# ---------------------------------------------------------------------------

def _lua_long_bracket_level(text: str, pos: int) -> int:
    """If text[pos:] starts with `[=*[`, return the count of `=`, else -1."""
    n = len(text)
    if pos >= n or text[pos] != "[":
        return -1
    j = pos + 1
    while j < n and text[j] == "=":
        j += 1
    if j < n and text[j] == "[":
        return j - pos - 1
    return -1


def _scan_lua_lex(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Single-pass Lua lexer checking strings, comments, brackets, and block keywords."""
    n = len(text)
    lines = text.splitlines()
    masked_chars = list(text)
    errors: list[dict[str, Any]] = []

    def add_error(msg: str, line_no: int, col: int) -> None:
        if len(errors) >= 20:
            return
        src_line = lines[line_no - 1] if 1 <= line_no <= len(lines) else ""
        errors.append({
            "error": msg,
            "line": line_no,
            "offset": col,
            "text": src_line.rstrip("\r\n"),
        })

    def blank_range(start: int, end: int) -> None:
        for k in range(start, end):
            if masked_chars[k] != "\n":
                masked_chars[k] = " "

    brackets: list[tuple[str, int, int]] = []
    # Blocks: ("if"|"for"|"while"|"function"|"do"|"repeat", line_no, col)
    blocks: list[tuple[str, int, int]] = []
    awaiting_do = False
    prev_non_ws = ""

    i = 0
    line_no = 1
    line_start = 0

    while i < n:
        ch = text[i]
        if ch == "\n":
            line_no += 1
            line_start = i + 1
            i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue

        # Comments: --[=[ ... ]=] or --...
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            lvl = _lua_long_bracket_level(text, i + 2)
            if lvl >= 0:
                start_line = line_no
                start_col = i - line_start + 1
                close_seq = "]" + ("=" * lvl) + "]"
                body_start = i + 4 + lvl
                end_pos = text.find(close_seq, body_start)
                if end_pos < 0:
                    blank_range(i, n)
                    add_error(f"Unclosed long comment opened at line {start_line}.", start_line, start_col)
                    i = n
                    break
                end_pos += len(close_seq)
                seg = text[i:end_pos]
                nl_cnt = seg.count("\n")
                if nl_cnt:
                    line_no += nl_cnt
                    line_start = i + seg.rfind("\n") + 1
                blank_range(i, end_pos)
                i = end_pos
                continue
            eol = text.find("\n", i)
            if eol < 0:
                eol = n
            blank_range(i, eol)
            i = eol
            continue

        # Long bracket strings: [=[ ... ]=]
        if ch == "[":
            lvl = _lua_long_bracket_level(text, i)
            if lvl >= 0:
                start_line = line_no
                start_col = i - line_start + 1
                close_seq = "]" + ("=" * lvl) + "]"
                body_start = i + 2 + lvl
                end_pos = text.find(close_seq, body_start)
                if end_pos < 0:
                    blank_range(i, n)
                    add_error(f"Unclosed long string opened at line {start_line}.", start_line, start_col)
                    i = n
                    break
                end_pos += len(close_seq)
                seg = text[i:end_pos]
                nl_cnt = seg.count("\n")
                if nl_cnt:
                    line_no += nl_cnt
                    line_start = i + seg.rfind("\n") + 1
                blank_range(i, end_pos)
                prev_non_ws = "]"
                i = end_pos
                continue

        # Quoted strings: '...' or "..."
        if ch in ('"', "'"):
            quote = ch
            start_line = line_no
            start_col = i - line_start + 1
            j = i + 1
            closed = False
            while j < n:
                c2 = text[j]
                if c2 == "\n":
                    break
                if c2 == "\\":
                    if j + 1 < n:
                        if text[j + 1] == "\n":
                            line_no += 1
                            line_start = j + 2
                            j += 2
                            continue
                        if text[j + 1] == "z":
                            j += 2
                            while j < n and text[j] in " \t\r\n":
                                if text[j] == "\n":
                                    line_no += 1
                                    line_start = j + 1
                                j += 1
                            continue
                        j += 2
                        continue
                    break
                if c2 == quote:
                    closed = True
                    j += 1
                    break
                j += 1
            blank_range(i, j)
            if not closed:
                add_error("Unclosed string literal.", start_line, start_col)
            prev_non_ws = quote
            i = j
            continue

        # Brackets
        if ch in _CS_BRACKET_PAIRS:
            brackets.append((ch, line_no, i - line_start + 1))
            prev_non_ws = ch
            i += 1
            continue
        if ch in _CS_CLOSING_TO_OPEN:
            col = i - line_start + 1
            expected_open = _CS_CLOSING_TO_OPEN[ch]
            if not brackets:
                add_error(f"Unexpected closing '{ch}'.", line_no, col)
            elif brackets[-1][0] != expected_open:
                open_ch, open_ln, _ = brackets[-1]
                expected_close = _CS_BRACKET_PAIRS[open_ch]
                add_error(
                    f"Mismatched closing '{ch}' (expected '{expected_close}' for '{open_ch}' opened at line {open_ln}).",
                    line_no,
                    col,
                )
                for back in range(len(brackets) - 1, -1, -1):
                    if brackets[back][0] == expected_open:
                        del brackets[back:]
                        break
            else:
                brackets.pop()
            prev_non_ws = ch
            i += 1
            continue

        # Identifiers & keywords
        if ch.isalpha() or ch == "_":
            start_i = i
            col = i - line_start + 1
            while i < n and (text[i].isalnum() or text[i] == "_"):
                i += 1
            word = text[start_i:i]
            is_member_access = prev_non_ws in (".", ":")
            if not is_member_access:
                if word == "function":
                    blocks.append(("function", line_no, col))
                elif word == "if":
                    blocks.append(("if", line_no, col))
                elif word in ("for", "while"):
                    blocks.append((word, line_no, col))
                    awaiting_do = True
                elif word == "do":
                    if awaiting_do:
                        awaiting_do = False
                    else:
                        blocks.append(("do", line_no, col))
                elif word == "repeat":
                    blocks.append(("repeat", line_no, col))
                elif word == "elseif":
                    if not blocks or blocks[-1][0] != "if":
                        add_error("Unexpected 'elseif' without matching 'if'.", line_no, col)
                elif word == "else":
                    if not blocks or blocks[-1][0] != "if":
                        add_error("Unexpected 'else' without matching 'if'.", line_no, col)
                elif word == "until":
                    if not blocks or blocks[-1][0] != "repeat":
                        add_error("Unexpected 'until' without matching 'repeat'.", line_no, col)
                    else:
                        blocks.pop()
                elif word == "end":
                    awaiting_do = False
                    if not blocks:
                        add_error("Unexpected 'end' without matching block.", line_no, col)
                    elif blocks[-1][0] == "repeat":
                        add_error(
                            f"Unexpected 'end' for 'repeat' opened at line {blocks[-1][1]} (expected 'until').",
                            line_no,
                            col,
                        )
                    else:
                        blocks.pop()
            prev_non_ws = word[-1]
            continue

        prev_non_ws = ch
        i += 1

    for open_ch, open_ln, open_col in reversed(brackets):
        add_error(f"Unclosed '{open_ch}' opened at line {open_ln}.", open_ln, open_col)
    for bkw, b_ln, b_col in reversed(blocks):
        closer = "until" if bkw == "repeat" else "end"
        add_error(f"Unclosed '{bkw}' block opened at line {b_ln} (missing '{closer}').", b_ln, b_col)

    return "".join(masked_chars), errors


def check_lua_syntax(text: str, path: str) -> dict[str, Any]:
    line_count = _count_lines(text)
    _, errors = _scan_lua_lex(text)
    if errors:
        first = errors[0]
        return {
            "path": path,
            "ok": False,
            "language": "lua",
            "error": first["error"],
            "line": first["line"],
            "offset": first["offset"],
            "text": first["text"],
            "lines": line_count,
            "errors": errors[:10],
        }
    return {"path": path, "ok": True, "language": "lua", "lines": line_count}


_LUA_NAMED_FUNC_RE = re.compile(
    r"^(local\s+)?function\s+([A-Za-z_]\w*(?:[.:][A-Za-z_]\w*)*)\s*\("
)
_LUA_ASSIGN_FUNC_RE = re.compile(
    r"^(local\s+)?([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*=\s*function\s*\("
)
_LUA_TOP_ASSIGN_RE = re.compile(
    r"^(local\s+)?([A-Za-z_]\w*)\s*="
)


def extract_lua_outline(
    text: str,
    path: str,
    *,
    include_fields: bool = True,
    include_nested: bool = False,
) -> dict[str, Any]:
    masked, lex_errors = _scan_lua_lex(text)
    orig_lines = text.splitlines()
    masked_lines = masked.splitlines()
    total_lines = len(orig_lines)

    symbols: list[dict[str, Any]] = []
    # Each block entry: {"kw": str, "sym": dict|None, "is_func": bool}
    block_stack: list[dict[str, Any]] = []
    brace_depth = 0
    pending_table_sym: dict[str, Any] | None = None
    pending_table_depth = 0
    awaiting_do = False

    tok_re = re.compile(r"[A-Za-z_]\w*|[{}()\[\].:]")

    for line_no in range(1, total_lines + 1):
        m_line = masked_lines[line_no - 1] if line_no <= len(masked_lines) else ""
        o_line = orig_lines[line_no - 1]
        stripped_m = m_line.strip()
        stripped_o = o_line.strip()

        func_depth = sum(1 for b in block_stack if b["is_func"])
        line_func_sym: dict[str, Any] | None = None

        if stripped_m:
            m_fn = _LUA_NAMED_FUNC_RE.match(stripped_m)
            m_afn = None if m_fn else _LUA_ASSIGN_FUNC_RE.match(stripped_m)
            if m_fn or m_afn:
                if func_depth == 0 or include_nested:
                    raw_target = m_fn.group(2) if m_fn else m_afn.group(2)
                    parent: str | None = None
                    if ":" in raw_target:
                        parent, short_name = raw_target.rsplit(":", 1)
                        kind = "method"
                        qual = raw_target
                    elif "." in raw_target:
                        parent, short_name = raw_target.rsplit(".", 1)
                        kind = "function"
                        qual = raw_target
                    else:
                        short_name = raw_target
                        kind = "function"
                        # If nested inside another function, qualify under enclosing function
                        enclosing = next((b["sym"]["qualified"] for b in reversed(block_stack) if b["is_func"] and b["sym"]), None)
                        if enclosing:
                            parent = enclosing
                            qual = f"{enclosing}.{short_name}"
                        else:
                            qual = short_name
                    sig = stripped_o
                    cm = sig.find("--")
                    if cm > 0 and '"' not in sig[:cm] and "'" not in sig[:cm]:
                        sig = sig[:cm].rstrip()
                    sym: dict[str, Any] = {
                        "name": short_name,
                        "qualified": qual,
                        "kind": kind,
                        "line": line_no,
                        "end_line": line_no,
                        "signature": _compact_whitespace(sig),
                    }
                    if parent:
                        sym["parent"] = parent
                    symbols.append(sym)
                    line_func_sym = sym
            elif include_fields and not block_stack and brace_depth == 0:
                m_var = _LUA_TOP_ASSIGN_RE.match(stripped_m)
                if m_var:
                    vname = m_var.group(2)
                    if vname not in ("if", "for", "while", "repeat", "return", "local", "function", "end"):
                        is_table = "{" in stripped_m[m_var.end():]
                        vkind = "table" if is_table else ("constant" if vname.isupper() else "variable")
                        sig = stripped_o
                        cm = sig.find("--")
                        if cm > 0 and '"' not in sig[:cm] and "'" not in sig[:cm]:
                            sig = sig[:cm].rstrip()
                        sym = {
                            "name": vname,
                            "qualified": vname,
                            "kind": vkind,
                            "line": line_no,
                            "end_line": line_no,
                            "signature": _compact_whitespace(sig),
                        }
                        symbols.append(sym)
                        if is_table:
                            pending_table_sym = sym
                            pending_table_depth = 0

        # Advance block_stack & brace_depth using tokens on this masked line
        prev_tok = ""
        used_line_func = False
        for tm in tok_re.finditer(m_line):
            tok = tm.group(0)
            if tok == "{":
                brace_depth += 1
                if pending_table_sym is not None and pending_table_depth == 0:
                    pending_table_depth = brace_depth
                prev_tok = tok
                continue
            if tok == "}":
                if pending_table_sym is not None and brace_depth == pending_table_depth:
                    pending_table_sym["end_line"] = line_no
                    pending_table_sym = None
                    pending_table_depth = 0
                if brace_depth > 0:
                    brace_depth -= 1
                prev_tok = tok
                continue
            if tok in (".", ":", "(", ")", "[", "]"):
                prev_tok = tok
                continue
            is_member = prev_tok in (".", ":")
            if not is_member:
                if tok == "function":
                    owner = line_func_sym if not used_line_func else None
                    used_line_func = True
                    block_stack.append({"kw": "function", "sym": owner, "is_func": True})
                elif tok == "if":
                    block_stack.append({"kw": "if", "sym": None, "is_func": False})
                elif tok in ("for", "while"):
                    block_stack.append({"kw": tok, "sym": None, "is_func": False})
                    awaiting_do = True
                elif tok == "do":
                    if awaiting_do:
                        awaiting_do = False
                    else:
                        block_stack.append({"kw": "do", "sym": None, "is_func": False})
                elif tok == "repeat":
                    block_stack.append({"kw": "repeat", "sym": None, "is_func": False})
                elif tok == "until":
                    if block_stack and block_stack[-1]["kw"] == "repeat":
                        block_stack.pop()
                elif tok == "end":
                    awaiting_do = False
                    if block_stack and block_stack[-1]["kw"] != "repeat":
                        popped = block_stack.pop()
                        if popped["sym"] is not None:
                            popped["sym"]["end_line"] = line_no
            prev_tok = tok

    out: dict[str, Any] = {
        "path": path,
        "language": "lua",
        "total_lines": total_lines,
        "symbols": symbols,
    }
    if lex_errors:
        out["syntax_error"] = f"line {lex_errors[0]['line']}: {lex_errors[0]['error']}"
    return out

# ---------------------------------------------------------------------------
# JavaScript / TypeScript lexer, syntax checker, and structural outline parser
# ---------------------------------------------------------------------------

_JS_REGEX_PREV_KEYWORDS = frozenset({
    "return", "case", "throw", "in", "of", "typeof", "void", "delete",
    "await", "yield", "else", "do", "new",
})
_JS_CONTROL_KEYWORDS = frozenset({
    "if", "else", "for", "while", "do", "switch", "catch", "finally",
    "try", "return", "throw", "new", "typeof", "void", "delete", "case",
    "default", "break", "continue", "with", "yield", "await",
})
_JS_CLASS_RE = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(class|interface|enum|namespace)\s+([A-Za-z_$][\w$]*)"
)
_JS_FUNC_RE = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:declare\s+)?(async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*[<(]"
)
_JS_VAR_FUNC_RE = re.compile(
    r"^(?:export\s+)?(const|let|var)\s+([A-Za-z_$][\w$]*)(?:\s*:[^=]+)?\s*=\s*(async\s+)?(?:function\s*\*?|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_$][\w$]*\s*=>)"
)
_JS_TYPE_ALIAS_RE = re.compile(
    r"^(?:export\s+)?(?:declare\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*="
)
_JS_VAR_RE = re.compile(
    r"^(?:export\s+)?(?:declare\s+)?(const|let|var)\s+([A-Za-z_$][\w$]*)\b"
)
_JS_METHOD_RE = re.compile(
    r"^(?:(?:public|private|protected|readonly|static|override|abstract|declare|async|get|set)\s+)*(\*?\s*[A-Za-z_$#][\w$]*)\s*(?:<[^>]*>)?\s*\("
)
_JS_FIELD_RE = re.compile(
    r"^(?:(?:public|private|protected|readonly|static|override|abstract|declare)\s+)*([A-Za-z_$#][\w$]*)\s*[?!]?\s*(?::|=|;|$)"
)


def _scan_js_lex(text: str) -> tuple[str, list[dict[str, Any]]]:
    """Single-pass JS/TS lexer checking comments, strings, templates, regexes, and brackets."""
    n = len(text)
    lines = text.splitlines()
    masked_chars = list(text)
    errors: list[dict[str, Any]] = []

    def add_error(msg: str, line_no: int, col: int) -> None:
        if len(errors) >= 20:
            return
        src_line = lines[line_no - 1] if 1 <= line_no <= len(lines) else ""
        errors.append({
            "error": msg,
            "line": line_no,
            "offset": col,
            "text": src_line.rstrip("\r\n"),
        })

    def blank_range(start: int, end: int) -> None:
        for k in range(start, end):
            if masked_chars[k] != "\n":
                masked_chars[k] = " "

    brackets: list[tuple[str, int, int]] = []
    # Template literal stack: {"line": int, "col": int, "brace_depth": int}
    tpl_stack: list[dict[str, Any]] = []
    prev_token = ""  # last significant char or word for regex heuristic

    i = 0
    line_no = 1
    line_start = 0

    def scan_template_body(pos: int, cur_line: int, cur_line_start: int, tpl_line: int, tpl_col: int) -> tuple[int, int, int]:
        j = pos
        while j < n:
            c = text[j]
            if c == "\n":
                cur_line += 1
                cur_line_start = j + 1
                j += 1
                continue
            if c == "\\":
                if j + 1 < n:
                    if text[j + 1] == "\n":
                        cur_line += 1
                        cur_line_start = j + 2
                    j += 2
                    continue
                break
            if c == "$" and j + 1 < n and text[j + 1] == "{":
                blank_range(pos, j + 2)
                tpl_stack.append({"line": tpl_line, "col": tpl_col, "brace_depth": 0})
                return j + 2, cur_line, cur_line_start
            if c == "`":
                blank_range(pos, j + 1)
                return j + 1, cur_line, cur_line_start
            j += 1
        blank_range(pos, n)
        add_error(f"Unclosed template literal opened at line {tpl_line}.", tpl_line, tpl_col)
        return n, cur_line, cur_line_start

    while i < n:
        ch = text[i]
        if ch == "\n":
            line_no += 1
            line_start = i + 1
            i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue

        # Line comment //
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            eol = text.find("\n", i)
            if eol < 0:
                eol = n
            blank_range(i, eol)
            i = eol
            continue

        # Block comment /* ... */
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            start_line = line_no
            start_col = i - line_start + 1
            end_pos = text.find("*/", i + 2)
            if end_pos < 0:
                blank_range(i, n)
                add_error(f"Unclosed block comment /* opened at line {start_line}.", start_line, start_col)
                i = n
                break
            end_pos += 2
            seg = text[i:end_pos]
            nl_cnt = seg.count("\n")
            if nl_cnt:
                line_no += nl_cnt
                line_start = i + seg.rfind("\n") + 1
            blank_range(i, end_pos)
            i = end_pos
            continue

        # Regex literal heuristic: /pattern/flags
        if ch == "/" and (
            prev_token in ("", "(", "[", "{", ",", ";", ":", "=", "!", "?", "&", "|", "^", "~", "+", "-", "*", "%", "<", ">", "=>")
            or prev_token in _JS_REGEX_PREV_KEYWORDS
        ):
            j = i + 1
            in_class = False
            closed = False
            while j < n:
                c2 = text[j]
                if c2 == "\n":
                    break
                if c2 == "\\":
                    j += 2
                    continue
                if c2 == "[":
                    in_class = True
                elif c2 == "]":
                    in_class = False
                elif c2 == "/" and not in_class:
                    closed = True
                    j += 1
                    while j < n and text[j].isalpha():
                        j += 1
                    break
                j += 1
            if closed:
                blank_range(i, j)
                prev_token = "/"
                i = j
                continue

        # Strings '...' and "..."
        if ch in ('"', "'"):
            quote = ch
            start_line = line_no
            start_col = i - line_start + 1
            j = i + 1
            closed = False
            while j < n:
                c2 = text[j]
                if c2 == "\n":
                    break
                if c2 == "\\":
                    if j + 1 < n:
                        if text[j + 1] == "\n":
                            line_no += 1
                            line_start = j + 2
                        j += 2
                        continue
                    break
                if c2 == quote:
                    closed = True
                    j += 1
                    break
                j += 1
            blank_range(i, j)
            if not closed:
                add_error("Unclosed string literal.", start_line, start_col)
            prev_token = quote
            i = j
            continue

        # Template literal `...`
        if ch == "`":
            tpl_line = line_no
            tpl_col = i - line_start + 1
            masked_chars[i] = " "
            i, line_no, line_start = scan_template_body(i + 1, line_no, line_start, tpl_line, tpl_col)
            prev_token = "`"
            continue

        # Inside template expression ${ ... }
        if tpl_stack:
            top = tpl_stack[-1]
            if ch == "{":
                top["brace_depth"] += 1
                brackets.append((ch, line_no, i - line_start + 1))
                masked_chars[i] = " "
                prev_token = "{"
                i += 1
                continue
            if ch == "}":
                if top["brace_depth"] == 0:
                    frame = tpl_stack.pop()
                    masked_chars[i] = " "
                    i, line_no, line_start = scan_template_body(
                        i + 1, line_no, line_start, frame["line"], frame["col"]
                    )
                    prev_token = "`"
                    continue
                top["brace_depth"] -= 1
                if brackets and brackets[-1][0] == "{":
                    brackets.pop()
                else:
                    add_error("Unexpected closing '}' inside template expression.", line_no, i - line_start + 1)
                masked_chars[i] = " "
                prev_token = "}"
                i += 1
                continue
            masked_chars[i] = " "

        # Arrow =>
        if ch == "=" and i + 1 < n and text[i + 1] == ">":
            prev_token = "=>"
            i += 2
            continue

        # Brackets
        if ch in _CS_BRACKET_PAIRS:
            brackets.append((ch, line_no, i - line_start + 1))
            prev_token = ch
            i += 1
            continue
        if ch in _CS_CLOSING_TO_OPEN:
            col = i - line_start + 1
            expected_open = _CS_CLOSING_TO_OPEN[ch]
            if not brackets:
                add_error(f"Unexpected closing '{ch}'.", line_no, col)
            elif brackets[-1][0] != expected_open:
                open_ch, open_ln, _ = brackets[-1]
                expected_close = _CS_BRACKET_PAIRS[open_ch]
                add_error(
                    f"Mismatched closing '{ch}' (expected '{expected_close}' for '{open_ch}' opened at line {open_ln}).",
                    line_no,
                    col,
                )
                for back in range(len(brackets) - 1, -1, -1):
                    if brackets[back][0] == expected_open:
                        del brackets[back:]
                        break
            else:
                brackets.pop()
            prev_token = ch
            i += 1
            continue

        # Identifiers
        if ch.isalpha() or ch in ("_", "$"):
            start_i = i
            while i < n and (text[i].isalnum() or text[i] in ("_", "$")):
                i += 1
            prev_token = text[start_i:i]
            continue

        prev_token = ch
        i += 1

    for frame in reversed(tpl_stack):
        add_error(f"Unclosed template literal opened at line {frame['line']}.", frame["line"], frame["col"])
    for open_ch, open_ln, open_col in reversed(brackets):
        add_error(f"Unclosed '{open_ch}' opened at line {open_ln}.", open_ln, open_col)

    return "".join(masked_chars), errors


def check_js_syntax(text: str, path: str) -> dict[str, Any]:
    lang = detect_language(path)
    if lang not in ("javascript", "typescript"):
        lang = "javascript"
    line_count = _count_lines(text)
    _, errors = _scan_js_lex(text)
    if errors:
        first = errors[0]
        return {
            "path": path,
            "ok": False,
            "language": lang,
            "error": first["error"],
            "line": first["line"],
            "offset": first["offset"],
            "text": first["text"],
            "lines": line_count,
            "errors": errors[:10],
        }
    return {"path": path, "ok": True, "language": lang, "lines": line_count}


def extract_js_outline(
    text: str,
    path: str,
    *,
    include_fields: bool = True,
    include_nested: bool = False,
) -> dict[str, Any]:
    lang = detect_language(path)
    if lang not in ("javascript", "typescript"):
        lang = "javascript"
    masked, lex_errors = _scan_js_lex(text)
    orig_lines = text.splitlines()
    masked_lines = masked.splitlines()
    total_lines = len(orig_lines)

    symbols: list[dict[str, Any]] = []
    # Scope stack entries: {"kind", "qualified", "body_depth", "is_func"}
    scope_stack: list[dict[str, Any]] = []
    brace_owners: dict[int, dict[str, Any]] = {}
    brace_depth = 0
    pending_open: dict[str, Any] | None = None

    def clean_sig(raw_line: str) -> str:
        s = raw_line.strip()
        cm = s.find("//")
        if cm > 0 and '"' not in s[:cm] and "'" not in s[:cm]:
            s = s[:cm].rstrip()
        s = re.sub(r"\s*\{\s*$", "", s)
        s = re.sub(r"\s*;\s*$", "", s)
        return _compact_whitespace(s)

    for line_no in range(1, total_lines + 1):
        m_line = masked_lines[line_no - 1] if line_no <= len(masked_lines) else ""
        o_line = orig_lines[line_no - 1]
        stripped_m = m_line.strip()

        cur_scope = scope_stack[-1] if scope_stack else None
        in_type = cur_scope is not None and cur_scope["kind"] in ("class", "interface")
        in_ns = cur_scope is not None and cur_scope["kind"] == "namespace"
        in_enum = cur_scope is not None and cur_scope["kind"] == "enum"
        func_depth = sum(1 for sc in scope_stack if sc["is_func"])
        at_member_depth = brace_depth == (0 if cur_scope is None else cur_scope["body_depth"])

        if stripped_m and at_member_depth and not in_enum and pending_open is None:
            parent_q = cur_scope["qualified"] if cur_scope is not None else None
            if in_type:
                m_meth = _JS_METHOD_RE.match(stripped_m)
                if m_meth:
                    mname = m_meth.group(1).lstrip("*").strip()
                    if mname not in _JS_CONTROL_KEYWORDS:
                        is_async = bool(re.match(r"^(?:(?:public|private|protected|static|override)\s+)*async\b", stripped_m))
                        kind = "async_method" if is_async else "method"
                        qual = f"{parent_q}.{mname}" if parent_q else mname
                        sym: dict[str, Any] = {
                            "name": mname,
                            "qualified": qual,
                            "kind": kind,
                            "parent": parent_q,
                            "line": line_no,
                            "end_line": line_no,
                            "signature": clean_sig(o_line),
                        }
                        symbols.append(sym)
                        if "{" in m_line or not stripped_m.endswith(";"):
                            pending_open = {"sym": sym, "push_scope": {"kind": "function", "qualified": qual, "is_func": True}}
                elif include_fields and not stripped_m.startswith(("}", "{", "//", "/*")):
                    m_fld = _JS_FIELD_RE.match(stripped_m)
                    if m_fld:
                        fname = m_fld.group(1)
                        if fname not in _JS_CONTROL_KEYWORDS and fname not in ("return", "const", "let", "var"):
                            qual = f"{parent_q}.{fname}" if parent_q else fname
                            sym = {
                                "name": fname,
                                "qualified": qual,
                                "kind": "field",
                                "parent": parent_q,
                                "line": line_no,
                                "end_line": line_no,
                                "signature": clean_sig(o_line),
                            }
                            symbols.append(sym)
            elif (brace_depth == 0 or in_ns or (include_nested and func_depth > 0)):
                m_cls = _JS_CLASS_RE.match(stripped_m)
                m_fn = None if m_cls else _JS_FUNC_RE.match(stripped_m)
                m_vfn = None if (m_cls or m_fn) else _JS_VAR_FUNC_RE.match(stripped_m)
                m_typ = None if (m_cls or m_fn or m_vfn) else _JS_TYPE_ALIAS_RE.match(stripped_m)
                m_var = None if (m_cls or m_fn or m_vfn or m_typ or not include_fields or func_depth > 0) else _JS_VAR_RE.match(stripped_m)

                if m_cls:
                    kind = m_cls.group(1)
                    name = m_cls.group(2)
                    qual = f"{parent_q}.{name}" if parent_q else name
                    sym = {
                        "name": name,
                        "qualified": qual,
                        "kind": kind,
                        "line": line_no,
                        "end_line": line_no,
                        "signature": clean_sig(o_line),
                    }
                    if parent_q:
                        sym["parent"] = parent_q
                    symbols.append(sym)
                    pending_open = {"sym": sym, "push_scope": {"kind": kind, "qualified": qual, "is_func": False}}
                elif m_fn:
                    is_async = bool(m_fn.group(1))
                    name = m_fn.group(2)
                    qual = f"{parent_q}.{name}" if parent_q else name
                    sym = {
                        "name": name,
                        "qualified": qual,
                        "kind": "async_function" if is_async else "function",
                        "line": line_no,
                        "end_line": line_no,
                        "signature": clean_sig(o_line),
                    }
                    if parent_q:
                        sym["parent"] = parent_q
                    symbols.append(sym)
                    pending_open = {"sym": sym, "push_scope": {"kind": "function", "qualified": qual, "is_func": True}}
                elif m_vfn:
                    name = m_vfn.group(2)
                    is_async = bool(m_vfn.group(3))
                    qual = f"{parent_q}.{name}" if parent_q else name
                    sym = {
                        "name": name,
                        "qualified": qual,
                        "kind": "async_function" if is_async else "function",
                        "line": line_no,
                        "end_line": line_no,
                        "signature": clean_sig(o_line),
                    }
                    if parent_q:
                        sym["parent"] = parent_q
                    symbols.append(sym)
                    if "{" in m_line:
                        pending_open = {"sym": sym, "push_scope": {"kind": "function", "qualified": qual, "is_func": True}}
                elif m_typ:
                    name = m_typ.group(1)
                    qual = f"{parent_q}.{name}" if parent_q else name
                    sym = {
                        "name": name,
                        "qualified": qual,
                        "kind": "type",
                        "line": line_no,
                        "end_line": line_no,
                        "signature": clean_sig(o_line),
                    }
                    if parent_q:
                        sym["parent"] = parent_q
                    symbols.append(sym)
                    if "{" in m_line:
                        pending_open = {"sym": sym, "push_scope": None}
                elif m_var:
                    kw = m_var.group(1)
                    name = m_var.group(2)
                    qual = f"{parent_q}.{name}" if parent_q else name
                    vkind = "constant" if (kw == "const" and name.isupper()) else "variable"
                    sym = {
                        "name": name,
                        "qualified": qual,
                        "kind": vkind,
                        "line": line_no,
                        "end_line": line_no,
                        "signature": clean_sig(o_line),
                    }
                    if parent_q:
                        sym["parent"] = parent_q
                    symbols.append(sym)
                    if "{" in m_line:
                        pending_open = {"sym": sym, "push_scope": None}

        # Advance braces on this masked line
        for ch in m_line:
            if ch == "{":
                brace_depth += 1
                if pending_open is not None:
                    sc_info = pending_open["push_scope"]
                    pop_scope = False
                    if sc_info is not None:
                        scope_stack.append({
                            "kind": sc_info["kind"],
                            "qualified": sc_info["qualified"],
                            "body_depth": brace_depth,
                            "is_func": sc_info["is_func"],
                        })
                        pop_scope = True
                    brace_owners[brace_depth] = {"sym": pending_open["sym"], "pop_scope": pop_scope}
                    pending_open = None
            elif ch == "}":
                owner = brace_owners.pop(brace_depth, None)
                if owner is not None:
                    owner["sym"]["end_line"] = line_no
                    if owner["pop_scope"] and scope_stack:
                        scope_stack.pop()
                if brace_depth > 0:
                    brace_depth -= 1
            elif ch == ";" and pending_open is not None and brace_depth == (0 if not scope_stack else scope_stack[-1]["body_depth"]):
                pending_open["sym"]["end_line"] = line_no
                pending_open = None

    out: dict[str, Any] = {
        "path": path,
        "language": lang,
        "total_lines": total_lines,
        "symbols": symbols,
    }
    if lex_errors:
        out["syntax_error"] = f"line {lex_errors[0]['line']}: {lex_errors[0]['error']}"
    return out



# ---------------------------------------------------------------------------
# Unified entry points: check_code_syntax, extract_outline, resolve_symbol
# ---------------------------------------------------------------------------

def check_code_syntax(text: str, path: str) -> dict[str, Any]:
    lang = detect_language(path)
    if lang == "csharp":
        return check_csharp_syntax(text, path)
    if lang == "lua":
        return check_lua_syntax(text, path)
    if lang in ("javascript", "typescript"):
        return check_js_syntax(text, path)
    if lang == "json":
        return check_json_syntax(text, path)
    return check_python_syntax(text, path)


def extract_outline(
    text: str,
    path: str,
    *,
    include_fields: bool = True,
    include_nested: bool = False,
) -> dict[str, Any]:
    lang = detect_language(path)
    if lang == "python":
        out = extract_python_outline(
            text, path, include_fields=include_fields, include_nested=include_nested
        )
    elif lang == "csharp":
        out = extract_csharp_outline(text, path, include_fields=include_fields)
    elif lang == "lua":
        out = extract_lua_outline(
            text, path, include_fields=include_fields, include_nested=include_nested
        )
    elif lang in ("javascript", "typescript"):
        out = extract_js_outline(
            text, path, include_fields=include_fields, include_nested=include_nested
        )
    elif lang == "json":
        out = extract_json_outline(text, path, include_fields=include_fields)
    else:
        raise ValueError(
            f"file_outline supports Python, C#, Lua, JS/TS, and JSON files; got '{path}'."
        )
    syms = out.get("symbols")
    if isinstance(syms, list):
        for sym in syms:
            if isinstance(sym, dict) and "line" in sym and "start_line" not in sym:
                sym["start_line"] = sym["line"]
    return out


def resolve_symbol(
    symbols: list[dict[str, Any]], name: str, *, at_line: int | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Resolve a symbol by qualified or short name, optionally at its exact declaration line."""
    target = (name or "").strip()
    if not target:
        raise LookupError("Specify a non-empty symbol name.")

    exact_q = [s for s in symbols if s.get("qualified") == target]
    exact_n = [s for s in symbols if s.get("name") == target]
    suffix = "." + target
    suffix_m = [s for s in symbols if str(s.get("qualified") or "").endswith(suffix)]

    target_cf = target.casefold()
    suffix_cf = "." + target_cf
    ci_q = [s for s in symbols if str(s.get("qualified") or "").casefold() == target_cf]
    ci_n = [s for s in symbols if str(s.get("name") or "").casefold() == target_cf]
    ci_suf = [s for s in symbols if str(s.get("qualified") or "").casefold().endswith(suffix_cf)]

    matches: list[dict[str, Any]] = []
    for bucket in (exact_q, exact_n, suffix_m, ci_q, ci_n, ci_suf):
        if bucket:
            matches = bucket
            break

    if not matches:
        all_names = list(dict.fromkeys(
            [str(s.get("qualified") or "") for s in symbols if s.get("qualified")]
            + [str(s.get("name") or "") for s in symbols if s.get("name")]
        ))
        close = difflib.get_close_matches(target, all_names, n=6, cutoff=0.45)
        if not close:
            close = [cand for cand in all_names if target_cf in cand.casefold()][:6]
        if close:
            hint = ", ".join(close)
            raise LookupError(f"Symbol '{target}' not found. Closest matches: {hint}.")
        raise LookupError(f"Symbol '{target}' not found ({len(symbols)} symbols in file).")

    if at_line is not None:
        at_declaration = [s for s in matches if s.get("line") == at_line]
        if not at_declaration:
            raise LookupError(f"No declaration for '{target}' starts at line {at_line}. Use file_outline.")
        if len(at_declaration) != 1:
            raise LookupError(
                f"More than one declaration for '{target}' starts at line {at_line}. "
                "Use the qualified name or read_file for declarations sharing a line."
            )
        selected = at_declaration[0]
        qualified = selected.get("qualified") or selected.get("name")
        return selected, [s for s in matches if s is not selected and
                          (s.get("qualified") or s.get("name")) == qualified]

    unique_quals = list(dict.fromkeys(str(s.get("qualified") or s.get("name") or "") for s in matches))
    if len(unique_quals) > 1:
        options = "; ".join(
            f"{s.get('qualified')} (L{s.get('line')}-L{s.get('end_line')}, {s.get('kind')})"
            for s in matches[:8]
        )
        raise LookupError(
            f"Symbol '{target}' is ambiguous ({len(matches)} matches): {options}. Pass the qualified name."
        )

    return matches[0], matches[1:]
