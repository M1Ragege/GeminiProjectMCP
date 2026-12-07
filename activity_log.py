"""Thread-safe JSONL activity log for MCP tool calls and AI actions."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
from threading import Lock
import time
from typing import Any


MAX_ENTRIES = 400
TRIM_THRESHOLD = 480
TELEMETRY_MAX_ENTRIES = 5000
TELEMETRY_TRIM_THRESHOLD = 5500
RETRY_WINDOW_SECONDS = 90.0
DEFAULT_CODE_LIMIT = 48_000
DEFAULT_OUTPUT_LIMIT = 64_000
MAX_CODE_CHARS = 8000
MAX_ARG_STR_CHARS = 1000
MAX_RESULT_CHARS = 2500
MAX_LIST_ITEMS = 25
MAX_DICT_ITEMS = 30
SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "pairing_code",
    "cookie",
)

WRITE_TOOLS = frozenset({
    "replace_text",
    "batch_replace",
    "replace_lines",
    "create_file",
    "create_directory",
    "move_file",
})
READ_TOOLS = frozenset({"list_files", "search_text", "read_file"})
DIAG_TOOLS = frozenset({
    "find_folders",
    "request_folder_access",
    "revoke_folder_access",
    "pc_diagnostics",
})
CODE_TOOLS = frozenset({"run_code", "query_project"})


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    extra = len(text) - limit
    return f"{text[:limit]}… (+{extra} симв.)"


def _is_sensitive_key(key: str) -> bool:
    lowered = key.casefold()
    return any(part in lowered for part in SENSITIVE_KEY_PARTS)


def _sanitize_value(value: Any, *, key_name: str = "", depth: int = 0) -> Any:
    if key_name and _is_sensitive_key(key_name):
        return "***"
    if depth >= 4:
        return _truncate(str(value), 200)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        limit = MAX_CODE_CHARS if key_name == "code" else MAX_ARG_STR_CHARS
        return _truncate(value, limit)
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "model_dump") and callable(value.model_dump):
        return _sanitize_value(value.model_dump(), depth=depth + 1)
    if isinstance(value, (list, tuple)):
        items = [_sanitize_value(item, depth=depth + 1) for item in value[:MAX_LIST_ITEMS]]
        if len(value) > MAX_LIST_ITEMS:
            items.append(f"… (+{len(value) - MAX_LIST_ITEMS})")
        return items
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= MAX_DICT_ITEMS:
                out["…"] = f"+{len(value) - MAX_DICT_ITEMS} keys"
                break
            ks = str(k)
            out[ks] = _sanitize_value(v, key_name=ks, depth=depth + 1)
        return out
    return _truncate(str(value), MAX_ARG_STR_CHARS)


def _format_result_preview(result: Any) -> str:
    if result is None:
        return ""
    sanitized = _sanitize_value(result)
    try:
        rendered = json.dumps(sanitized, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        rendered = str(sanitized)
    return _truncate(rendered, MAX_RESULT_CHARS)


def categorize_tool(tool: str) -> str:
    if tool.startswith("unity_"):
        return "unity"
    if tool in DIAG_TOOLS:
        return "diag"
    if tool in CODE_TOOLS:
        return "code"
    if tool in WRITE_TOOLS:
        return "write"
    if tool in READ_TOOLS:
        return "read"
    return "system"


def _has_writes(tool: str, status: str, result: Any) -> bool:
    if status == "dry_run":
        return False
    if tool in WRITE_TOOLS:
        return status == "ok"
    if tool == "run_code" and isinstance(result, dict):
        stats = result.get("stats")
        if isinstance(stats, dict) and int(stats.get("write_ops") or 0) > 0:
            return True
    return False


def _first_code_line(code: str) -> str:
    for raw in code.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        return _truncate(line, 90)
    return ""


def _short_name(path_str: str) -> str:
    cleaned = str(path_str or "").strip().replace("\\", "/").rstrip("/")
    if not cleaned or cleaned == ".":
        return "корень"
    if " -> " in cleaned:
        left, right = cleaned.split(" -> ", 1)
        return f"{_short_name(left)} → {_short_name(right)}"
    parts = [p for p in cleaned.split("/") if p]
    return parts[-1] if parts else cleaned


def _format_target_list(items: list[str], *, limit: int = 2, quotes: bool = False) -> str:
    if not items:
        return ""
    shown = [f"«{_truncate(x, 36)}»" if quotes else _short_name(x) for x in items[:limit]]
    extra = len(items) - len(shown)
    joined = ", ".join(shown)
    return f"{joined} (+{extra})" if extra > 0 else joined


def _describe_unity_ops(ops: dict[str, Any], unity_targets: list[str]) -> str:
    labels: list[str] = []
    raw_op_names = [k[6:] for k in ops if isinstance(k, str) and k.startswith("unity:")]
    op_names = [op for op in raw_op_names if op != "supports_tool"] or raw_op_names
    mapping = {
        "execute_code": "выполняет C#-код",
        "refresh_unity": "перекомпилирует проект",
        "read_console": "читает консоль",
        "manage_scene": "работает со сценой",
        "manage_gameobject": "меняет объекты",
        "find_gameobjects": "ищет объекты",
        "manage_components": "компоненты",
        "manage_asset": "ассеты",
        "manage_editor": "управляет редактором",
        "read_resource": "читает ресурс",
        "read_resources": "читает ресурсы",
        "batch_execute": "пакет команд",
        "supports_tool": "проверка инструментов",
        "list_tools": "список инструментов",
        "list_resources": "список ресурсов",
    }
    for op in op_names:
        lbl = mapping.get(op, op.replace("_", " "))
        if lbl not in labels:
            labels.append(lbl)
    if not labels and unity_targets:
        for t in unity_targets[:2]:
            base = t.split(":", 1)[0]
            lbl = mapping.get(base, base.replace("_", " "))
            if lbl not in labels:
                labels.append(lbl)
    return " · ".join(labels[:3]) if labels else "вызов Unity"


def _summarize_code_mode_telemetry(
    args: dict[str, Any],
    telemetry: dict[str, Any],
) -> str:
    ops = telemetry.get("ops") if isinstance(telemetry.get("ops"), dict) else {}
    targets = _compact_targets(telemetry)
    if not ops and not targets:
        return ""
    parts: list[str] = []
    is_dry = bool(args.get("dry_run"))

    edit_ops = sum(
        int((ops.get(k) or {}).get("n", 0))
        for k in ("replace_text", "batch_replace", "replace_lines", "create_file", "create_directory", "move_file")
        if isinstance(ops.get(k), dict)
    )
    if edit_ops > 0 or targets.get("edit"):
        verb = "Предпросмотр правок" if is_dry else "Редактирует"
        tgt = _format_target_list(targets.get("edit", []))
        parts.append(f"{verb} {tgt}" if tgt else f"{verb} ({edit_ops})")

    unity_ops = {k: v for k, v in ops.items() if isinstance(k, str) and k.startswith("unity:")}
    if unity_ops or targets.get("unity"):
        parts.append("Unity: " + _describe_unity_ops(unity_ops, targets.get("unity", [])))

    search_n = int((ops.get("search_text") or {}).get("n", 0)) if isinstance(ops.get("search_text"), dict) else 0
    if search_n > 0 or targets.get("search"):
        q_txt = _format_target_list(targets.get("search", []), limit=2, quotes=True)
        sp = targets.get("search_path", [])
        where = f" в {sp[0]}" if sp else ""
        if q_txt:
            parts.append(f"Ищет {q_txt}{where}")
        else:
            parts.append(f"Ищет текст ({search_n}×)")

    read_n = sum(
        int((ops.get(k) or {}).get("n", 0))
        for k in ("read_file", "read_text", "read_version", "file_info", "file_outline", "read_symbol")
        if isinstance(ops.get(k), dict)
    )
    # Omit redundant 'Читает' if it's only reading the exact same file(s) already being edited
    read_targets = [r for r in targets.get("read", []) if r not in targets.get("edit", [])]
    if read_targets:
        parts.append("Читает " + _format_target_list(read_targets, limit=3))
    elif read_n > 0 and not (edit_ops > 0 or targets.get("edit")):
        parts.append(f"Читает файлы ({read_n}×)")

    browse_n = sum(
        int((ops.get(k) or {}).get("n", 0))
        for k in ("list_files", "walk_files", "exists")
        if isinstance(ops.get(k), dict)
    )
    if (browse_n > 0 or targets.get("browse")) and len(parts) < 2:
        bt = _format_target_list(targets.get("browse", []), limit=2)
        parts.append(f"Смотрит {bt}" if bt else f"Смотрит структуру ({browse_n}×)")

    chk_n = int((ops.get("check_syntax") or {}).get("n", 0)) if isinstance(ops.get("check_syntax"), dict) else 0
    if chk_n > 0:
        if parts:
            parts.append(f"синтаксис ×{chk_n}")
        else:
            ct = _format_target_list(targets.get("check", []), limit=3)
            parts.append(f"Проверяет синтаксис {ct}" if ct else f"Проверяет синтаксис ({chk_n}×)")

    diag_ops = [k[5:] for k in ops if isinstance(k, str) and k.startswith("diag:")]
    if diag_ops:
        parts.append("Диагностика: " + ", ".join(diag_ops[:3]))

    if not parts and ("activity_logs" in ops or "activity_stats" in ops):
        if "activity_logs" in ops and "activity_stats" in ops:
            parts.append("Смотрит логи и статистику MCP")
        elif "activity_stats" in ops:
            parts.append("Смотрит сводку телеметрии")
        else:
            parts.append("Смотрит журнал логов")

    if "notify_done" in ops or targets.get("notify"):
        if not parts:
            nt = targets.get("notify", [])
            msg = nt[0] if (nt and nt[0] not in ("ok", "warn", "error")) else ""
            parts.append(f"Сигнал завершения: {msg}" if msg else "Сигнал завершения")
        elif len(parts) < 3:
            parts.append("🔔 готово")

    return " · ".join(parts[:3])


def summarize_call(
    tool: str,
    args: dict[str, Any] | None = None,
    result: Any = None,
    error: str | None = None,
    telemetry: dict[str, Any] | None = None,
) -> str:
    args = args or {}
    project = str(args.get("project") or "").strip()
    prefix = f"[{project}] " if project else ""

    if tool == "workspace_info":
        if isinstance(result, dict) and isinstance(result.get("projects"), list):
            count = len(result["projects"])
            ro = " (только чтение)" if result.get("read_only") else ""
            return f"Проектов: {count}{ro}"
        return "Запрос информации о проектах"

    if tool in ("run_code", "query_project", "unity_run_code"):
        if isinstance(telemetry, dict):
            smart = _summarize_code_mode_telemetry(args, telemetry)
            if smart:
                return smart
        snippet = _first_code_line(str(args.get("code") or ""))
        parts = []
        if snippet:
            parts.append(snippet)
        if args.get("dry_run"):
            parts.append("dry_run")
        if isinstance(result, dict) and isinstance(result.get("stats"), dict):
            stats = result["stats"]
            stat_bits = []
            io_calls = stats.get("io_calls")
            if isinstance(io_calls, int) and io_calls > 0:
                stat_bits.append(f"io: {io_calls}")
            write_ops = stats.get("write_ops")
            if isinstance(write_ops, int) and write_ops > 0:
                stat_bits.append(f"запись: {write_ops}")
            unity_calls = stats.get("unity_calls")
            if isinstance(unity_calls, int) and unity_calls > 0:
                stat_bits.append(f"unity: {unity_calls}")
            diag_calls = stats.get("diag_calls")
            if isinstance(diag_calls, int) and diag_calls > 0:
                stat_bits.append(f"diag: {diag_calls}")
            if stat_bits:
                parts.append(" · ".join(stat_bits))
        return prefix + (" — ".join(parts) if parts else "Выполнение скрипта")

    if tool == "read_file":
        path = str(args.get("path") or "")
        start = int(args.get("start_line", 1))
        count = int(args.get("line_count", 120))
        if start < 0:
            return f"{prefix}{path} (с конца: {start}, до {count} строк)"
        return f"{prefix}{path} (строки {start}..{start + count - 1})"

    if tool == "list_files":
        path = str(args.get("path") or ".")
        depth = args.get("depth", 2)
        return f"{prefix}{path} (depth={depth})"

    if tool == "search_text":
        query = _truncate(str(args.get("query") or ""), 60)
        path = str(args.get("path") or ".")
        return f'{prefix}"{query}" в {path}'

    if tool == "batch_replace":
        path = str(args.get("path") or "")
        edits = args.get("edits")
        n = len(edits) if isinstance(edits, list) else 0
        return f"{prefix}{path} ({n} правок)"

    if tool in ("replace_text", "replace_lines", "create_file", "create_directory"):
        return f"{prefix}{args.get('path', '')}"

    if tool == "move_file":
        return f"{prefix}{args.get('path', '')} → {args.get('destination', '')}"

    if tool == "unity_list_tools":
        search = str(args.get("search") or "").strip()
        return f'Поиск инструментов: "{search}"' if search else "Список инструментов Unity"

    if tool == "unity_call_tool":
        return str(args.get("name") or "Вызов инструмента Unity")

    if tool == "unity_read_resource":
        return str(args.get("uri") or "")

    if tool == "unity_list_resources":
        return "Список ресурсов Unity"

    if tool == "find_folders":
        query = _truncate(str(args.get("query") or ""), 60)
        scope = str(args.get("scope") or "auto")
        return f'"{query}" (scope={scope})'

    if tool == "request_folder_access":
        return str(args.get("path") or "")

    if tool == "revoke_folder_access":
        return str(args.get("project") or "")

    if tool == "pc_diagnostics":
        check = str(args.get("check") or "sys_info")
        extra = ""
        if check == "event_logs":
            extra = f" ({args.get('log', 'Application')}, {args.get('level', 'Error')})"
        elif check == "processes" and args.get("process_name"):
            extra = f" ({args.get('process_name')})"
        elif check == "ports" and args.get("port"):
            extra = f" (port={args.get('port')})"
        return f"{check}{extra}"

    if error:
        return _truncate(error.splitlines()[0], 100)
    return tool


def _parse_jsonl_lines(path: Path) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("id"), int):
            entries.append(item)
    return entries


def read_entries(
    path: Path | str,
    *,
    after_id: int = 0,
    limit: int = 200,
    status: str = "",
    tool: str = "",
    category: str = "",
) -> dict[str, Any]:
    target = Path(path)
    clamped_limit = max(1, min(int(limit), MAX_ENTRIES))
    entries = _parse_jsonl_lines(target)
    if not entries:
        return {
            "entries": [],
            "last_id": 0,
            "total": 0,
            "reset": after_id > 0,
        }
    latest_id = entries[-1]["id"]
    reset = False
    if after_id > 0:
        if after_id > latest_id:
            reset = True
            pool = entries
        else:
            pool = [item for item in entries if item["id"] > after_id]
    else:
        pool = entries
    status_filter = status.strip().casefold() if isinstance(status, str) else ""
    tool_filter = tool.strip().casefold() if isinstance(tool, str) else ""
    category_filter = category.strip().casefold() if isinstance(category, str) else ""
    if status_filter:
        pool = [item for item in pool if str(item.get("status", "")).casefold() == status_filter]
    if tool_filter:
        pool = [item for item in pool if str(item.get("tool", "")).casefold() == tool_filter]
    if category_filter:
        pool = [item for item in pool if str(item.get("category", "")).casefold() == category_filter]
    selected = pool[-clamped_limit:]
    out: dict[str, Any] = {
        "entries": selected,
        "last_id": latest_id,
        "total": len(entries),
        "reset": reset,
    }
    if status_filter or tool_filter or category_filter:
        out["matched"] = len(pool)
    return out


def telemetry_path_for(path: Path | str) -> Path:
    """Derive the compact telemetry JSONL path corresponding to an activity log path."""
    target = Path(path)
    name = target.name
    if name.startswith("telemetry-") or ".telemetry." in name:
        return target
    if name.startswith("activity-"):
        return target.with_name("telemetry-" + name[len("activity-"):])
    suffix = target.suffix or ".jsonl"
    return target.with_name(f"{target.stem}.telemetry{suffix}")


_GENERIC_ERROR_CODES = frozenset({
    "", "workspace_error", "sandbox_error", "unknown_error", "runtime_error", "value_error",
})


def classify_error(error_type: str | None, error_message: str | None) -> tuple[str, dict[str, Any]]:
    """Map an exception type and message to a stable snake_case error_code and structured details."""
    etype = (error_type or "").strip()
    msg = str(error_message or "").strip()
    low = msg.casefold()
    detail: dict[str, Any] = {}

    m_out = re.search(r"Output size \((\d+) chars\) exceeds (\d+) chars", msg)
    if m_out:
        detail["output_chars"] = int(m_out.group(1))
        detail["limit_chars"] = int(m_out.group(2))
        return "output_too_large", detail

    if "code exceeds maximum length" in low or "string_too_long" in low:
        return "code_too_long", detail
    if "ast exceeds limit" in low:
        return "ast_too_large", detail
    if "timed out" in low or "превышено время" in low:
        return "timeout", detail
    if "maximum step limit" in low:
        return "step_limit", detail
    if "maximum memory budget" in low:
        return "memory_limit", detail
    if "maximum workspace calls" in low:
        return "io_limit", detail
    if "maximum read budget" in low:
        return "read_budget_limit", detail
    if "maximum write operations" in low:
        return "write_limit", detail
    if "maximum unity mcp calls" in low:
        return "unity_call_limit", detail
    if "maximum diagnostic calls" in low:
        return "diag_call_limit", detail

    m_name = re.search(r"NameError:\s*name '([^']+)' is not defined", msg)
    if m_name or etype == "NameError":
        if m_name:
            detail["missing_name"] = m_name.group(1)
        return "missing_name", detail

    m_attr = re.search(r"AttributeError:\s*(.+)", msg)
    if m_attr or etype == "AttributeError" or "not allowed on 'nonetype'" in low:
        m_specific = re.search(r"(?:has no attribute|Attribute) '([^']+)'", msg)
        if m_specific:
            detail["attribute"] = m_specific.group(1)
        return "missing_attribute", detail

    m_key_q = re.search(r"KeyError:\s*['\"]([^'\"]+)['\"]", msg)
    m_key_any = re.search(r"KeyError:\s*(.+)", msg)
    if m_key_q or m_key_any or etype == "KeyError":
        if m_key_q:
            detail["key"] = m_key_q.group(1)[:80]
        elif m_key_any:
            detail["key"] = m_key_any.group(1).strip()[:80]
        return "missing_key", detail

    if "syntaxerror" in low or etype == "SyntaxError":
        m_line = re.search(r"line (\d+)", low)
        if m_line:
            detail["line"] = int(m_line.group(1))
        return "syntax_error", detail

    if "project name is ambiguous" in low:
        return "ambiguous_project", detail
    if "specify a project" in low:
        return "unspecified_project", detail
    if "use a configured project name" in low:
        return "unknown_project", detail
    if "файл изменился" in low or "sha-256" in low or "sha256" in low:
        return "sha_mismatch", detail
    if "read-only" in low or "только чтение" in low:
        return "read_only_blocked", detail
    if "dunder" in low or "not allowed" in low or "unsupported" in low or "import" in low:
        return "sandbox_blocked", detail
    if ("old_text" in low or "фрагмент" in low) and "встречается несколько раз" in low:
        m_idx = re.search(r"правка #(\d+)", low)
        if m_idx:
            detail["edit_index"] = int(m_idx.group(1))
        return "ambiguous_match", detail
    if ("old_text" in low or "фрагмент" in low) and "не найден" in low:
        m_idx = re.search(r"правка #(\d+)", low)
        if m_idx:
            detail["edit_index"] = int(m_idx.group(1))
        return "match_not_found", detail
    if (
        etype == "FileNotFoundError"
        or "filenotfounderror" in low
        or "no such file" in low
        or "не найден" in low
        or "не удается найти" in low
        or "не удаётся найти" in low
        or "winerror 2" in low
        or "winerror 3" in low
    ):
        return "file_not_found", detail
    m_size = re.search(r"размер файла превы(?:шает|сит)\s+(\d+)\s*миб", low)
    if m_size:
        detail["max_mib"] = int(m_size.group(1))
        return "file_too_large", detail
    if etype == "AssertionError" or low.startswith("assertionerror"):
        return "assertion_error", detail
    if etype == "TypeError" or "typeerror:" in low:
        return "type_error", detail
    if etype == "IndexError" or "indexerror:" in low:
        return "index_error", detail
    if etype == "ZeroDivisionError" or "zerodivisionerror:" in low:
        return "zero_division", detail
    if etype == "ValueError" or "valueerror:" in low:
        return "value_error", detail
    m_edit = re.search(r"правка затрагивает более (\d+) строк", low)
    if m_edit:
        detail["max_lines"] = int(m_edit.group(1))
        return "edit_too_large", detail
    if "правка слишком большая для предпросмотра" in low:
        return "edit_too_large", detail
    m_lines = re.search(r"в файле (\d+) строк", low)
    if m_lines:
        detail["total_lines"] = int(m_lines.group(1))
        return "line_out_of_range", detail
    if "укажите папку" in low or "укажите обычный файл" in low:
        return "invalid_path_type", detail
    if "validation error" in low or "укажите max_chars" in low or "must be" in low:
        return "validation_error", detail
    if etype == "UnityBridgeError" or "unity mcp" in low:
        return "unity_error", detail
    if etype == "DiagnosticError":
        return "diag_error", detail
    if etype:
        snake = re.sub(r"(?<!^)(?=[A-Z])", "_", etype).lower()
        return snake, detail
    return "unknown_error", detail


def _compact_stats(raw_stats: Any) -> dict[str, Any]:
    if not isinstance(raw_stats, dict):
        return {}
    return {
        k: raw_stats[k]
        for k in ("io_calls", "read_bytes", "search_bytes", "alloc_bytes", "steps",
                  "write_ops", "dry_run", "unity_calls", "diag_calls")
        if k in raw_stats and isinstance(raw_stats[k], (int, float, bool))
    }


def _compact_targets(telemetry: Any) -> dict[str, list[str]]:
    if not isinstance(telemetry, dict):
        return {}
    raw = telemetry.get("targets")
    if not isinstance(raw, dict):
        return {}
    allowed = ("edit", "read", "search", "search_path", "browse", "check", "unity", "diag", "notify")
    out: dict[str, list[str]] = {}
    for k in allowed:
        vals = raw.get(k)
        if isinstance(vals, (list, tuple)):
            cleaned = [str(v).strip()[:96] for v in vals if isinstance(v, str) and v.strip()][:8]
            if cleaned:
                out[k] = cleaned
    return out


def _compact_telemetry_fields(telemetry: Any) -> dict[str, Any]:
    if not isinstance(telemetry, dict):
        return {}
    out: dict[str, Any] = {}
    timings = telemetry.get("timings_ms")
    if isinstance(timings, dict):
        clean_timings = {
            k: round(float(v), 2)
            for k, v in timings.items()
            if k in ("fs", "unity", "diag", "sandbox") and isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        if clean_timings:
            out["timings_ms"] = clean_timings
    ops = telemetry.get("ops")
    if isinstance(ops, dict) and ops:
        clean_ops: dict[str, dict[str, Any]] = {}
        for idx, (op_name, info) in enumerate(ops.items()):
            if idx >= 40:
                break
            if isinstance(info, dict):
                n_val = int(info.get("n", 0))
                ms_val = round(float(info.get("ms", 0.0)), 2)
                max_val = round(float(info.get("max_ms", ms_val)), 2)
                if n_val > 0:
                    clean_ops[str(op_name)[:80]] = {"n": n_val, "ms": ms_val, "max_ms": max_val}
        if clean_ops:
            out["ops"] = clean_ops
    projects = telemetry.get("projects")
    if isinstance(projects, (list, tuple)):
        clean_projects = [str(p)[:80] for p in projects if isinstance(p, str) and p.strip()][:12]
        if clean_projects:
            out["projects"] = clean_projects
    payload = telemetry.get("payload")
    if isinstance(payload, dict):
        clean_payload = {
            k: int(v)
            for k, v in payload.items()
            if k in ("code_chars", "ast_nodes", "output_chars", "stdout_chars")
            and isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        if clean_payload:
            out["payload"] = clean_payload
    truncations = telemetry.get("truncations")
    if isinstance(truncations, dict):
        clean_trunc = {
            str(k)[:40]: int(v)
            for k, v in truncations.items()
            if isinstance(v, int) and not isinstance(v, bool) and v > 0
        }
        if clean_trunc:
            out["truncations"] = clean_trunc
    unity_errors = telemetry.get("unity_errors")
    if isinstance(unity_errors, (list, tuple)) and unity_errors:
        clean_uerrs: list[dict[str, str]] = []
        for raw_err in unity_errors[:10]:
            if not isinstance(raw_err, dict):
                continue
            utool = str(raw_err.get("tool") or "").strip()[:80]
            ukind = str(raw_err.get("kind") or "logical_error").strip()[:32]
            umsg = str(raw_err.get("message") or "").strip()[:200]
            if utool or umsg:
                clean_uerrs.append({"tool": utool or "unity", "kind": ukind, "message": umsg})
        if clean_uerrs:
            out["unity_errors"] = clean_uerrs
    return out


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int((len(sorted_vals) - 1) * pct)))
    return round(sorted_vals[idx], 1)


def summarize_telemetry(
    path: Path | str,
    *,
    last_n: int = 1000,
    since_hours: float | None = None,
    session_id: str = "",
    project: str = "",
    code_limit: int = DEFAULT_CODE_LIMIT,
    output_limit: int = DEFAULT_OUTPUT_LIMIT,
) -> dict[str, Any]:
    """Aggregate compact telemetry (or fallback activity log) into actionable MCP/Code Mode metrics."""
    clamped_n = max(1, min(int(last_n), TELEMETRY_MAX_ENTRIES))
    act_path = Path(path)
    tel_path = telemetry_path_for(act_path)
    entries = _parse_jsonl_lines(tel_path)
    source = "telemetry"
    if not entries and tel_path != act_path:
        entries = _parse_jsonl_lines(act_path)
        source = "activity_fallback" if entries else "empty"
    elif not entries:
        source = "empty"

    total_in_file = len(entries)
    pool = entries
    if since_hours is not None:
        cutoff = time.time() - max(0.0, float(since_hours)) * 3600.0
        pool = [e for e in pool if float(e.get("ts") or 0.0) >= cutoff]
    sid_filter = session_id.strip() if isinstance(session_id, str) else ""
    if sid_filter:
        pool = [e for e in pool if str(e.get("session_id", "")) == sid_filter]
    proj_filter = project.strip().casefold() if isinstance(project, str) else ""
    if proj_filter:
        def _matches_proj(item: dict[str, Any]) -> bool:
            projs = item.get("projects")
            if isinstance(projs, list) and any(str(p).casefold() == proj_filter for p in projs):
                return True
            args = item.get("args")
            if isinstance(args, dict) and str(args.get("project", "")).casefold() == proj_filter:
                return True
            return False
        pool = [e for e in pool if _matches_proj(e)]

    pool = pool[-clamped_n:]
    if not pool:
        return {
            "available": True,
            "source": source,
            "total_in_file": total_in_file,
            "analyzed": 0,
        }

    by_tool: dict[str, int] = {}
    by_status: dict[str, int] = {}
    by_category: dict[str, int] = {}
    by_project: dict[str, int] = {}
    sessions_map: dict[str, dict[str, Any]] = {}
    err_codes: dict[str, dict[str, Any]] = {}
    missing_names: dict[str, int] = {}
    all_durs: list[float] = []
    rc_durs: list[float] = []
    timing_totals = {"fs": 0.0, "unity": 0.0, "diag": 0.0, "sandbox": 0.0}
    ops_agg: dict[str, list[float]] = {}
    trunc_totals: dict[str, int] = {}
    code_chars_list: list[float] = []
    output_chars_list: list[float] = []
    max_ast_nodes = 0
    max_stdout_chars = 0
    near_code_limit = 0
    near_output_limit = 0
    error_count = 0
    error_ms = 0.0
    unity_logical_calls = 0
    unity_logical_total = 0
    unity_logical_ms = 0.0
    unity_logical_by_kind: dict[str, int] = {}
    unity_logical_by_tool: dict[str, int] = {}
    unity_logical_samples: list[dict[str, Any]] = []
    retry_calls = 0
    retry_ms = 0.0
    slow_candidates: list[dict[str, Any]] = []

    for item in pool:
        tool_name = str(item.get("tool", "?"))
        st = str(item.get("status", "?"))
        cat = str(item.get("category", "?"))
        dur = float(item.get("duration_ms") or 0.0)
        by_tool[tool_name] = by_tool.get(tool_name, 0) + 1
        by_status[st] = by_status.get(st, 0) + 1
        by_category[cat] = by_category.get(cat, 0) + 1
        all_durs.append(dur)
        if tool_name == "run_code":
            rc_durs.append(dur)

        projs = item.get("projects")
        if isinstance(projs, list):
            for p in projs:
                ps = str(p)
                by_project[ps] = by_project.get(ps, 0) + 1

        sid = str(item.get("session_id") or "legacy")
        s_rec = sessions_map.get(sid)
        if s_rec is None:
            s_rec = {"session_id": sid, "calls": 0, "errors": 0, "total_ms": 0.0}
            sessions_map[sid] = s_rec
        s_rec["calls"] += 1
        s_rec["total_ms"] += dur

        if item.get("retry_of"):
            retry_calls += 1
            retry_ms += dur

        is_hard_error = bool(st == "error" or item.get("error") or item.get("error_code"))
        resolved_ecode = item.get("error_code")
        if is_hard_error:
            error_count += 1
            error_ms += dur
            s_rec["errors"] += 1
            ecode = str(resolved_ecode or "").strip()
            edetail = item.get("error_detail") if isinstance(item.get("error_detail"), dict) else {}
            raw_err = item.get("error")
            if not ecode or (ecode in _GENERIC_ERROR_CODES and raw_err):
                inferred_code, inferred_detail = classify_error(item.get("error_type"), raw_err)
                if not ecode or inferred_code not in _GENERIC_ERROR_CODES:
                    ecode = inferred_code
                    if not edetail and inferred_detail:
                        edetail = inferred_detail
            resolved_ecode = ecode
            bucket = err_codes.get(ecode)
            if bucket is None:
                bucket = {"code": ecode, "count": 0, "sample_error": str(item.get("error") or "")[:180]}
                err_codes[ecode] = bucket
            bucket["count"] += 1
            mname = edetail.get("missing_name")
            if isinstance(mname, str) and mname:
                missing_names[mname] = missing_names.get(mname, 0) + 1

        uerrs = item.get("unity_errors")
        if isinstance(uerrs, list) and uerrs:
            if not is_hard_error:
                unity_logical_calls += 1
                unity_logical_ms += dur
            for ue in uerrs:
                if not isinstance(ue, dict):
                    continue
                ukind = str(ue.get("kind") or "logical_error")
                utool = str(ue.get("tool") or "unity")
                umsg = str(ue.get("message") or "")[:180]
                unity_logical_total += 1
                unity_logical_by_kind[ukind] = unity_logical_by_kind.get(ukind, 0) + 1
                unity_logical_by_tool[utool] = unity_logical_by_tool.get(utool, 0) + 1
                if len(unity_logical_samples) < 10:
                    unity_logical_samples.append({
                        "id": item.get("id"),
                        "time": item.get("time"),
                        "tool": utool,
                        "kind": ukind,
                        "message": umsg,
                    })
                if not is_hard_error:
                    lcode = f"unity_logical:{ukind}"
                    lbucket = err_codes.get(lcode)
                    if lbucket is None:
                        lbucket = {"code": lcode, "count": 0, "sample_error": f"{utool}: {umsg}"[:180]}
                        err_codes[lcode] = lbucket
                    lbucket["count"] += 1

        timings = item.get("timings_ms")
        if isinstance(timings, dict):
            for k in timing_totals:
                v = timings.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    timing_totals[k] += float(v)

        ops = item.get("ops")
        if isinstance(ops, dict):
            for op_name, op_val in ops.items():
                if not isinstance(op_val, dict):
                    continue
                n_val = int(op_val.get("n") or 0)
                ms_val = float(op_val.get("ms") or 0.0)
                mx_val = float(op_val.get("max_ms") or ms_val)
                if n_val <= 0:
                    continue
                agg = ops_agg.get(op_name)
                if agg is None:
                    ops_agg[op_name] = [n_val, ms_val, mx_val]
                else:
                    agg[0] += n_val
                    agg[1] += ms_val
                    if mx_val > agg[2]:
                        agg[2] = mx_val

        truncs = item.get("truncations")
        if isinstance(truncs, dict):
            for tk, tv in truncs.items():
                if isinstance(tv, int) and tv > 0:
                    trunc_totals[tk] = trunc_totals.get(tk, 0) + tv

        payload = item.get("payload")
        if isinstance(payload, dict):
            cc = payload.get("code_chars")
            if isinstance(cc, (int, float)) and cc > 0:
                code_chars_list.append(float(cc))
                if cc >= code_limit * 0.7:
                    near_code_limit += 1
            oc = payload.get("output_chars")
            if isinstance(oc, (int, float)) and oc > 0:
                output_chars_list.append(float(oc))
                if oc >= output_limit * 0.7:
                    near_output_limit += 1
            an = int(payload.get("ast_nodes") or 0)
            if an > max_ast_nodes:
                max_ast_nodes = an
            sc = int(payload.get("stdout_chars") or 0)
            if sc > max_stdout_chars:
                max_stdout_chars = sc

        slow_candidates.append({
            "id": item.get("id"),
            "time": item.get("time"),
            "tool": tool_name,
            "status": st,
            "duration_ms": round(dur, 1),
            "projects": projs if isinstance(projs, list) else [],
            "timings_ms": timings if isinstance(timings, dict) else None,
            "error_code": resolved_ecode,
        })

    all_durs.sort()
    rc_durs.sort()
    code_chars_list.sort()
    output_chars_list.sort()
    analyzed = len(pool)
    timing_sum = sum(timing_totals.values())
    timing_share = {
        k: round((v / timing_sum) * 100.0, 1) if timing_sum > 0 else 0.0
        for k, v in timing_totals.items()
    }

    ops_list = [
        {
            "op": k,
            "n": int(v[0]),
            "total_ms": round(v[1], 1),
            "avg_ms": round(v[1] / v[0], 1),
            "max_ms": round(v[2], 1),
        }
        for k, v in ops_agg.items()
    ]
    top_ops_by_time = sorted(ops_list, key=lambda x: -x["total_ms"])[:15]
    top_ops_by_count = sorted(ops_list, key=lambda x: -x["n"])[:15]
    top_error_codes = sorted(err_codes.values(), key=lambda x: -x["count"])[:15]
    slowest_calls = sorted(slow_candidates, key=lambda x: -x["duration_ms"])[:10]
    sessions = [
        {
            "session_id": s["session_id"],
            "calls": s["calls"],
            "errors": s["errors"],
            "error_rate_pct": round((s["errors"] / s["calls"]) * 100.0, 1) if s["calls"] else 0.0,
            "avg_ms": round(s["total_ms"] / s["calls"], 1) if s["calls"] else 0.0,
        }
        for s in list(sessions_map.values())[-10:]
    ]

    def _dur_summary(vals: list[float]) -> dict[str, Any]:
        if not vals:
            return {"count": 0}
        return {
            "count": len(vals),
            "p50": _percentile(vals, 0.50),
            "p90": _percentile(vals, 0.90),
            "p99": _percentile(vals, 0.99),
            "avg": round(sum(vals) / len(vals), 1),
            "max": round(vals[-1], 1),
        }

    return {
        "available": True,
        "source": source,
        "total_in_file": total_in_file,
        "analyzed": analyzed,
        "id_range": [pool[0].get("id"), pool[-1].get("id")],
        "time_range": [pool[0].get("time"), pool[-1].get("time")],
        "sessions": sessions,
        "by_tool": by_tool,
        "by_status": by_status,
        "by_category": by_category,
        "by_project": by_project,
        "error_count": error_count,
        "error_rate_pct": round((error_count / analyzed) * 100.0, 1),
        "effective_error_count": error_count + unity_logical_calls,
        "effective_error_rate_pct": round(((error_count + unity_logical_calls) / analyzed) * 100.0, 1),
        "unity_logical_errors": {
            "calls": unity_logical_calls,
            "total": unity_logical_total,
            "ms": round(unity_logical_ms, 1),
            "by_kind": unity_logical_by_kind,
            "by_tool": unity_logical_by_tool,
            "samples": unity_logical_samples,
        },
        "top_error_codes": top_error_codes,
        "missing_names": missing_names,
        "wasted_turns": {
            "error_calls": error_count,
            "retry_calls": retry_calls,
            "retry_pct": round((retry_calls / analyzed) * 100.0, 1),
            "error_ms": round(error_ms, 1),
            "retry_ms": round(retry_ms, 1),
        },
        "duration_ms": {
            "overall": _dur_summary(all_durs),
            "run_code": _dur_summary(rc_durs),
        },
        "timings_ms_totals": {
            **{k: round(v, 1) for k, v in timing_totals.items()},
            "share_pct": timing_share,
        },
        "top_ops_by_time": top_ops_by_time,
        "top_ops_by_count": top_ops_by_count,
        "truncations": trunc_totals,
        "search_truncations": {
            "max_matches": trunc_totals.get("search_text:max_matches", 0),
            "tier_budget": trunc_totals.get("search_text:tier_budget", 0),
            "limit_cutoffs": {
                k[len("search_text:"):]: v
                for k, v in trunc_totals.items()
                if k.startswith("search_text:") and k not in ("search_text:max_matches", "search_text:tier_budget")
            },
        },
        "payload_peaks": {
            "max_code_chars": int(code_chars_list[-1]) if code_chars_list else 0,
            "p90_code_chars": int(_percentile(code_chars_list, 0.90)),
            "near_code_limit": near_code_limit,
            "max_ast_nodes": max_ast_nodes,
            "max_output_chars": int(output_chars_list[-1]) if output_chars_list else 0,
            "p90_output_chars": int(_percentile(output_chars_list, 0.90)),
            "near_output_limit": near_output_limit,
            "max_stdout_chars": max_stdout_chars,
        },
        "slowest_calls": slowest_calls,
    }


def clear_log(path: Path | str, *, clear_telemetry: bool = False) -> None:
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    except OSError:
        pass
    if clear_telemetry:
        tel_target = telemetry_path_for(target)
        if tel_target != target:
            try:
                tel_target.parent.mkdir(parents=True, exist_ok=True)
                tel_target.write_text("", encoding="utf-8")
            except OSError:
                pass


class ActivityLogger:
    """Append-only bounded JSONL logger for MCP tool invocations + compact telemetry archive."""

    def __init__(
        self,
        path: Path | str,
        *,
        max_entries: int = MAX_ENTRIES,
        telemetry_path: Path | str | None = None,
        telemetry_max_entries: int = TELEMETRY_MAX_ENTRIES,
    ):
        self.path = Path(path)
        self.telemetry_path = Path(telemetry_path) if telemetry_path is not None else telemetry_path_for(self.path)
        self.max_entries = max(20, int(max_entries))
        self.trim_threshold = self.max_entries + 80
        self.telemetry_max_entries = max(50, int(telemetry_max_entries))
        self.telemetry_trim_threshold = self.telemetry_max_entries + 500
        self.session_id = secrets.token_hex(6)
        self.server_pid = os.getpid()
        self._lock = Lock()
        self._next_id = max(self._load_last_id(self.path), self._load_last_id(self.telemetry_path))
        self._line_count = self._count_lines(self.path)
        self._telemetry_line_count = self._count_lines(self.telemetry_path)
        self._last_error_id: int | None = None
        self._last_error_ts: float = 0.0

    @staticmethod
    def _load_last_id(target: Path) -> int:
        entries = _parse_jsonl_lines(target)
        return entries[-1]["id"] if entries else 0

    @staticmethod
    def _count_lines(target: Path) -> int:
        try:
            with target.open("r", encoding="utf-8", errors="replace") as handle:
                return sum(1 for line in handle if line.strip())
        except OSError:
            return 0

    @staticmethod
    def _append_file_locked(
        target: Path,
        entry: dict[str, Any],
        line_count: int,
        max_entries: int,
        trim_threshold: int,
    ) -> int:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if target.exists() and target.stat().st_size == 0:
                line_count = 0
        except OSError:
            pass
        serialized = json.dumps(entry, ensure_ascii=False)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(serialized + "\n")
        line_count += 1
        if line_count >= trim_threshold:
            entries = _parse_jsonl_lines(target)
            if len(entries) <= max_entries:
                return len(entries)
            kept = entries[-max_entries:]
            tmp_path = target.with_suffix(target.suffix + ".tmp")
            try:
                with tmp_path.open("w", encoding="utf-8") as handle:
                    for item in kept:
                        handle.write(json.dumps(item, ensure_ascii=False) + "\n")
                os.replace(tmp_path, target)
                return len(kept)
            except OSError:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return line_count

    def record(
        self,
        *,
        tool: str,
        args: dict[str, Any] | None = None,
        status: str = "ok",
        duration_ms: float = 0.0,
        result: Any = None,
        error: str | None = None,
        error_type: str | None = None,
        telemetry: dict[str, Any] | None = None,
        category: str | None = None,
        summary: str | None = None,
    ) -> dict[str, Any]:
        clean_args = _sanitize_value(args or {})
        resolved_category = category or categorize_tool(tool)
        resolved_summary = (
            summary if summary is not None else summarize_call(tool, args or {}, result, error, telemetry=telemetry)
        )
        now_ts = time.time()
        now = datetime.now(timezone.utc).astimezone()
        dur_rounded = round(max(0.0, float(duration_ms)), 1)
        has_writes = _has_writes(tool, status, result)

        entry: dict[str, Any] = {
            "id": 0,
            "ts": round(now_ts, 3),
            "time": now.strftime("%H:%M:%S"),
            "session_id": self.session_id,
            "tool": tool,
            "category": resolved_category,
            "status": status,
            "has_writes": has_writes,
            "duration_ms": dur_rounded,
            "summary": resolved_summary,
            "args": clean_args,
        }

        raw_stats = result.get("stats") if isinstance(result, dict) else None
        if raw_stats is None and isinstance(telemetry, dict):
            raw_stats = telemetry.get("stats")
        compact_stats = _compact_stats(raw_stats)
        if compact_stats:
            entry["stats"] = compact_stats

        tel_fields = _compact_telemetry_fields(telemetry)
        for tk, tv in tel_fields.items():
            entry[tk] = tv
        compact_targets = _compact_targets(telemetry)
        if compact_targets:
            entry["targets"] = compact_targets

        error_code: str | None = None
        error_detail: dict[str, Any] = {}
        if error:
            entry["error"] = _truncate(str(error), MAX_RESULT_CHARS)
            if error_type:
                entry["error_type"] = str(error_type)[:80]
            error_code, error_detail = classify_error(error_type, error)
            entry["error_code"] = error_code
            if error_detail:
                entry["error_detail"] = error_detail
        elif result is not None:
            entry["result_preview"] = _format_result_preview(result)

        tel_entry: dict[str, Any] = {
            "id": 0,
            "ts": entry["ts"],
            "time": entry["time"],
            "session_id": self.session_id,
            "pid": self.server_pid,
            "tool": tool,
            "category": resolved_category,
            "status": status,
            "has_writes": has_writes,
            "duration_ms": dur_rounded,
        }
        if compact_stats:
            tel_entry["stats"] = compact_stats
        for tk, tv in tel_fields.items():
            tel_entry[tk] = tv
        if error:
            tel_entry["error"] = _truncate(str(error), 240)
            if error_type:
                tel_entry["error_type"] = str(error_type)[:80]
            if error_code:
                tel_entry["error_code"] = error_code
            if error_detail:
                tel_entry["error_detail"] = error_detail

        with self._lock:
            self._next_id += 1
            entry_id = self._next_id
            entry["id"] = entry_id
            tel_entry["id"] = entry_id
            if self._last_error_id is not None and (now_ts - self._last_error_ts) <= RETRY_WINDOW_SECONDS:
                entry["retry_of"] = self._last_error_id
                tel_entry["retry_of"] = self._last_error_id
            if status == "error" or error or bool(tel_fields.get("unity_errors")):
                self._last_error_id = entry_id
                self._last_error_ts = now_ts
            else:
                self._last_error_id = None
            try:
                self._line_count = self._append_file_locked(
                    self.path, entry, self._line_count, self.max_entries, self.trim_threshold
                )
            except OSError:
                pass
            if self.telemetry_path != self.path:
                try:
                    self._telemetry_line_count = self._append_file_locked(
                        self.telemetry_path,
                        tel_entry,
                        self._telemetry_line_count,
                        self.telemetry_max_entries,
                        self.telemetry_trim_threshold,
                    )
                except OSError:
                    pass
        return entry

    def record_event(
        self,
        *,
        event: str,
        summary: str,
        category: str = "system",
        status: str = "ok",
        details: Any = None,
    ) -> dict[str, Any]:
        return self.record(
            tool=event,
            args={},
            status=status,
            duration_ms=0.0,
            result=details,
            category=category,
            summary=summary,
        )
