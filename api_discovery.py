"""Local Code Mode discovery. No workspace, bridge or callable is invoked here."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from difflib import get_close_matches
import inspect
import json
from math import isfinite
from typing import Any, NamedTuple


class _Note(NamedTuple):
    summary: str
    effect: str
    shape: str
    example: str
    errors: tuple[str, ...]
    limits: Mapping[str, str] | None = None
    # Expanding the catalog must not silently expand automatic call repairs.
    allow_hint: bool = True


# Notes are not a registry. Only visible bindings supplied by the caller can
# appear, and only inspect.signature supplies their arguments and types.
_NOTES: dict[tuple[str, str], _Note] = {
    ("files", "read_file"): _Note(
        "Resume with next_line as start_line, next_column or 1 as start_column and sha256 as if_match. "
        "Follow a non-null next_line even if truncated=false. Stop at next_line=null; do not stitch "
        "pages on a null or changed hash. The outer result_preview is not a page or cursor.",
        "read", "text, sha256, start_line, end_line, total_lines, next_line; budgeted: next_column, truncated",
        'read_file("README.md", line_count=12, max_output_chars=4000)',
        ("WorkspaceError", "invalid_budget", "invalid_value", "budget_too_small",
         "version_mismatch", "version_unavailable"),
        limits={"start_line": "Nonzero; negative values count from the end.", "line_count": "At least 1; Code Mode clamps above 600.", "start_column": "At least 1.", "max_output_chars": "512..48000 characters for a budgeted window, including its JSON metadata.", "if_match": "None or a lowercase 64-hex SHA-256; unavailable for large unversioned reads."},
    ),
    ("files", "read_windows"): _Note(
        "Read 1-16 ranges of one file. Use (start_line, line_count, start_column) or named fields; "
        "line_count is 1-600. The JSON budget applies to the whole batch. Resume each window using "
        "its own cursor, not the outer result_preview; never stitch pages with unknown or different SHA-256.",
        "read", "windows (ordered read_file pages), input_bytes (bytes consumed from the source)",
        'read_windows("README.md", [{"start_line": 1, "line_count": 8}, [20, 6, 1]])',
        ("WorkspaceError", "invalid_ranges", "invalid_budget", "budget_too_small",
         "version_mismatch", "version_unavailable"),
        limits={"ranges": "1..16 ranges; start_line nonzero, line_count 1..600, start_column at least 1.", "max_output_chars": "Up to 48000 JSON characters shared by all windows; at least 512 per window plus the envelope.", "if_match": "None or a lowercase 64-hex SHA-256 from the same file and project."},
    ),
    ("files", "read_text"): _Note(
        "Read a text prefix, without a continuation cursor.", "read", "text",
        'read_text("README.md", max_chars=500)', ("WorkspaceError",),
        limits={"max_chars": "1..1000000; full text reads are limited to files up to 8 MiB."},
    ),
    ("files", "read_version"): _Note(
        "Use include_text=False for metadata only. Reuse prior text only for the same project, path "
        "and matching non-null sha256; no server-side cache.",
        "read", "path, sha256, bytes, total_lines, truncated, text",
        'read_version("README.md", include_text=False)', ("WorkspaceError", "TypeError"),
        limits={"max_chars": "1..1000000; this API is limited to files up to 8 MiB."},
    ),
    ("files", "list_files"): _Note(
        "Page a directory with next_offset. A truncated inventory is not exhaustive.",
        "read", "path, entries, next_offset, optional truncated",
        'list_files(".", depth=1, page_size=20)', ("WorkspaceError",),
        limits={"depth": "Up to 12 levels.", "offset": "Start at 0 or resume at the returned next_offset.", "page_size": "Up to 250 entries."},
    ),
    ("files", "search_text"): _Note(
        "Batch related terms in one query. Narrow the path for truncated matches.",
        "read", "matches, truncation metadata",
        'search_text(["Item", "Inventory"], glob="*.cs", max_matches=10, files_only=True)',
        ("WorkspaceError",),
        limits={"query": "One term or up to 20 terms in Code Mode.", "max_matches": "Up to 100 matches.", "max_bytes": "Subject to the remaining search budget."},
    ),
    ("files", "code_context"): _Note(
        "Select one declaration, related symbols and possible call sites. Not a full call graph.",
        "read", "symbol, related_declarations, possible_calls, partial",
        'code_context("Inventory.cs", "Add", max_chars=4000)', ("WorkspaceError", "ValueError"),
        limits={"max_chars": "1500..45000 characters; at most 10 candidate call sites."},
    ),
    ("files", "job_status"): _Note(
        "Poll the same job ID and project; do not restart on a missing reply. "
        "Where supported wait_ms is 0..3000, bounded by the request deadline.",
        "read", "job_id, kind, status; running may include waited_ms and retry_after_ms",
        'job_status(job_id)', ("ValueError", "WorkspaceError", "SandboxError"),
        limits={"wait_ms": "Integer 0..3000, bounded by the remaining request budget."},
    ),
    ("unity", "hierarchy"): _Note(
        "Read a flat scene page via the Unity adapter; continue with next_offset in the same scene.",
        "read", "scene, objects, matched, next_offset",
        'unity.hierarchy(parent="", limit=10)', ("ValueError", "WorkspaceError", "UnityBridgeError"),
    ),
    ("blender", "inspect_mesh"): _Note(
        "Inspect 1..4 meshes via a writable receipt-capable adapter. Unknown is not proof; "
        "check state before retrying.", "read", "status, changed, mesh report or check_before_retry",
        'blender.inspect_mesh(["Block"])', ("ValueError", "BlenderBridgeError", "SandboxError"),
        limits={"names": "1..4 named meshes."},
    ),
    ("files", "create_file"): _Note(
        "Create a new file, or preview the creation.", "write", "file creation report",
        'create_file("example.txt", "sample", dry_run=True)', ("WorkspaceError", "SandboxError"),
    ),
    ("files", "run_tests"): _Note(
        "Run the project's test runner. Not available in dry-run mode.", "write", "test report",
        "run_tests()", ("WorkspaceError", "SandboxError"),
        limits={"filters": "String or up to 20 filters; each at most 120 characters, no leading hyphen.", "timeout": "1..115 seconds, capped by the remaining request time."},
    ),
    ("unity", "batch"): _Note(
        "Submit (name, arguments) pairs or call dictionaries. Inspect each returned row.",
        "depends_on_calls", "list of {index, name, ok, result or error}; stop_on_error may raise",
        'unity.batch([("manage_scene", {"action": "get_active"})], stop_on_error=False)',
        ("TypeError", "ValueError", "SandboxError", "UnityBridgeError"),
    ),
    ("blender", "to_unity"): _Note(
        "Plan first with blender.plan_transfer(..., probe=False); a plan is not a verified export. "
        "Native protocol 14 legacy export can stop before publication when Blender state restoration "
        "is unconfirmed. The verified profile is disabled, including when report=True. "
        "If the outcome is unknown or partial, inspect Blender, the Unity scene and the target asset; do not replay.",
        "write", "legacy placement or exception; report=True: phases, operation_ok, verification, errors",
        'blender.to_unity(object_names, asset_path, report=True)',
        ("WorkspaceError", "SandboxError", "BlenderBridgeError", "UnityBridgeError"),
        limits={"profile": "Use the legacy profile on a supported writable route; verified is disabled."},
    ),
    ("files", "api_help"): _Note(
        "Read the local visible catalog. Name and query are mutually exclusive. No-option help is legacy "
        "text; addressed help does not call the listed methods.",
        "read",
        "Legacy string, or topic, items, matched, truncated and next_offset when paged.",
        "api_help(\"files\", name=\"read_windows\", detail=\"contract\")",
        ("ValueError",),
        limits={
            "detail": "signature, contract or compact.",
            "limit": "1..20 complete items, also subject to the 16 KiB JSON budget.",
            "offset": "Integer 0..1048576 or None; reuse next_offset with the same filters.",
        },
        allow_hint=False,
    ),
    ("files", "available_apis"): _Note(
        "Read capability, budget and build metadata. Effective modes do not prove a bridge, project path "
        "or executable is reachable. The product release and loaded SDK version are separate.",
        "read",
        "Legacy configured flags and limits; effective returns modes, reasons, connectivity, outcome_versions, "
        "extensions, product_version, sdk_version and build.running. Full includes configured and limits; "
        "compact includes api_help topics instead. Optional session_access.",
        "available_apis(effective=True)",
        ("WorkspaceError", "ValueError"),
        limits={
            "project": "Specify only with effective=True. Use a configured name, alias or root.",
            "compact": "Boolean; requires effective=True. Omits configured and detailed limits, not scope or identity.",
        },
        allow_hint=False,
    ),
    ("files", "list_projects"): _Note(
        "List the file project roots visible to this session. Use the alias rather than an ambiguous "
        "folder name.",
        "read",
        "List of records with name, root, optional alias and scope fields.",
        "list_projects()",
        (),
        allow_hint=False,
    ),
    ("files", "get_project"): _Note(
        "Get a project-bound namespace for subsequent calls in this script. Its methods do not take a "
        "project override.",
        "read",
        "Project handle, not a serialized file or editor session.",
        "get_project(\"Fixture\")",
        ("WorkspaceError",),
        limits={
            "project": "Nonempty configured name, alias or root from list_projects().",
        },
        allow_hint=False,
    ),
    ("files", "exists"): _Note(
        "Check a project-relative path in the active scope. This does not read file contents.",
        "read",
        "Boolean.",
        "exists(\"README.md\", kind=\"file\")",
        ("WorkspaceError",),
        limits={
            "kind": "Empty string, file or dir.",
        },
        allow_hint=False,
    ),
    ("files", "walk_files"): _Note(
        "Return matching relative file paths without file contents. Use include/exclude masks and a "
        "narrower root for large trees.",
        "read",
        "List of matching paths, bounded by max_files and traversal limits.",
        "walk_files(\"Assets\", glob=[\"*.cs\", \"*.asmdef\"], max_files=20)",
        ("WorkspaceError",),
        limits={
            "glob": "One or more glob masks.",
            "max_files": "At most 2000 returned paths.",
            "exclude": "One or more exclusion masks; tree suffixes /* and /** may prune subtrees.",
        },
        allow_hint=False,
    ),
    ("files", "file_info"): _Note(
        "Read metadata for one visible file. Binary files need not have a line count; large files may "
        "not have a digest.",
        "read",
        "path, bytes, language, sha256 and total_lines; optional binary or read_only_large.",
        "file_info(\"README.md\")",
        ("WorkspaceError",),
        allow_hint=False,
    ),
    ("files", "file_outline"): _Note(
        "Read the declared symbols of a supported source file. Inspect parse_fallback or syntax_error "
        "before relying on incomplete declarations.",
        "read",
        "path, sha256, bytes, language, total_lines, symbol_count, symbols; optional parse_fallback and "
        "syntax_error.",
        "file_outline(\"Assets/Lamp.cs\", include_fields=False)",
        ("WorkspaceError",),
        allow_hint=False,
    ),
    ("files", "read_symbol"): _Note(
        "Read one declaration by name. Use a qualified name when needed; check truncated before using "
        "the result as the whole body.",
        "read",
        "path, sha256, language, name, qualified, kind, signature, start_line, end_line, total_lines, "
        "truncated, text; optional parent and overloads.",
        "read_symbol(\"Assets/Lamp.cs\", \"Lamp.Toggle\", max_chars=4000)",
        ("WorkspaceError",),
        limits={
            "name": "A nonempty symbol name, up to 200 characters after trimming.",
            "max_chars": "1..1000000; this is a text prefix budget.",
        },
        allow_hint=False,
    ),
    ("files", "project_map"): _Note(
        "Read version 1 of ProjectFiles.json in the selected workspace and inspect the named sources. "
        "Choose one system when the combined selection is too large.",
        "read",
        "manifest_sha256, sources, systems, views, scenarios; each source includes sha256, lines, "
        "symbols or missing=true.",
        "project_map(\"lighting\")",
        ("WorkspaceError",),
        limits={
            "system": "A named system or empty for all. At most 32 distinct source files per call and 20 symbol names per source.",
        },
        allow_hint=False,
    ),
    ("files", "check_syntax"): _Note(
        "Run the file language's available syntax check. A clean syntax result is not a build or "
        "type-check result.",
        "read",
        "path, ok, language, and language-dependent diagnostics or line count.",
        "check_syntax(\"code_mode.py\")",
        ("WorkspaceError",),
        allow_hint=False,
    ),
    ("files", "unity_resolve_guid"): _Note(
        "Resolve one Unity asset GUID with the offline index, without opening an editor. A builtin can "
        "have a label instead of a project path.",
        "read",
        "backend, guid, found, valid_guid; asset matches can include path, meta_path, kind and builtin.",
        "unity_resolve_guid(\"0123456789abcdef0123456789abcdef\")",
        ("WorkspaceError",),
        limits={
            "guid": "Nonempty Unity GUID string; check valid_guid in the result.",
        },
        allow_hint=False,
    ),
    ("files", "unity_resolve_guids"): _Note(
        "Batch offline GUID lookups. Counters describe the keys in results, not every repeated argument.",
        "read",
        "backend, total, found, missing, results keyed by GUID input.",
        "unity_resolve_guids([\"0123456789abcdef0123456789abcdef\"])",
        ("WorkspaceError",),
        limits={
            "guids": "1..500 nonempty GUID strings.",
        },
        allow_hint=False,
    ),
    ("files", "unity_find_refs"): _Note(
        "Find serialized references to one asset or GUID within the selected scope. It is not a search "
        "of live objects or code-generated references.",
        "read",
        "backend, query, found, target, refs, total_refs, truncated; scope_applied when present.",
        "unity_find_refs(\"Assets/Models/Tree.fbx\", path=\"Assets\", max_results=20)",
        ("WorkspaceError",),
        limits={
            "path_or_guid": "Project-relative asset path or a Unity GUID.",
            "max_results": "Integer 1..5000, subject to the outer result budget.",
        },
        allow_hint=False,
    ),
    ("files", "unity_missing_refs"): _Note(
        "Report unresolved indexed references under a project-relative source path. Hidden or "
        "non-indexed data is not evidence of absence.",
        "read",
        "backend, path_prefix, total_missing, unique_missing_guids, missing, truncated; scope_applied "
        "when present.",
        "unity_missing_refs(path=\"Assets/Scenes\", max_results=20)",
        ("WorkspaceError",),
        limits={
            "max_results": "Integer 1..5000, subject to the outer result budget.",
        },
        allow_hint=False,
    ),
    ("files", "unity_asset_report"): _Note(
        "Read only explicitly named Unity assets and sidecars on disk; not live editor state or the "
        "whole project graph. Large scenes default to a bounded YAML prefix. Full streaming is opt-in "
        "for the primary .unity only.",
        "read",
        "coverage=partial, evidence=named_files_only, effect=none, assets, references, reference_counts, "
        "overrides, issues, truncated, snapshot, comparison; optional plan and per-scene large_scene_read. "
        "In full_stream mode scan_complete/full_sha256 cover input bytes; analysis_complete covers supported "
        "YAML observations. Check scanned_bytes, analyzed_lines and assets[].issues for gaps. Report "
        "truncated can mean output rows were capped even after complete analysis.",
        'unity_asset_report("Assets/Scenes/Main.unity", full_scene=True, limit=12)',
        ("WorkspaceError", "ValueError"),
        limits={
            "path": "Canonical Assets/... path with a supported asset extension.",
            "related": "Up to 7 distinct related paths, always using normal bounded reads.",
            "limit": "Integer 1..60 for returned references and overrides; their counts can be larger.",
            "baseline": "Use a prior snapshot of the same workspace scope and ordered paths.",
            "full_scene": "Boolean; True only for primary .unity. Uses the remaining shared 64 MiB and "
                          "request deadline. Caps: 100000 document IDs, 262144 events, and 4096 characters "
                          "per observed line. Check stream_byte_limit, object_limit, event_limit or long_line in issues.",
        },
        allow_hint=False,
    ),
    ("files", "activity_logs"): _Note(
        "Read the current client's retained activity. In asc mode resume only with next_after_id and the "
        "returned snapshot; do not combine incomplete or reset pages. If the whole script result was "
        "truncated, a trusted ascending page without previews or code can have a separate replay descriptor.",
        "read",
        "Retained entries and cursor metadata; paged responses can include has_more, next_after_id, "
        "snapshot, reset_required and incomplete.",
        "activity_logs(order=\"asc\", limit=25, include_preview=False)",
        ("WorkspaceError", "ValueError", "ACTIVITY_SNAPSHOT_CHANGED",
         "ACTIVITY_SNAPSHOT_INCOMPLETE", "ACTIVITY_SNAPSHOT_UNAVAILABLE"),
        limits={
            "limit": "Integer 1..400; larger pages omit some details.",
            "order": "Tail or bounded paging mode; preserve filters while paging.",
        },
        allow_hint=False,
    ),
    ("files", "activity_stats"): _Note(
        "Read scoped aggregates from the current client's retained telemetry, not the original code or "
        "full history.",
        "read",
        "Aggregated counters and selected filters; detailed fields depend on the metrics version.",
        "activity_stats(last_n=100, build=\"current\")",
        ("WorkspaceError", "ValueError"),
        limits={
            "last_n": "Integer 1..5000.",
            "build": "current, previous or all.",
        },
        allow_hint=False,
    ),
    ("files", "notify_done"): _Note(
        "Ask the configured local notification callback to report a short outcome. Availability does not "
        "prove a sound played.",
        "notification",
        "Callback result; the disabled fallback returns notified, enabled and kind.",
        "notify_done(kind=\"ok\", message=\"Read complete\")",
        ("TypeError", "ValueError"),
        limits={
            "kind": "Canonical values ok, warn or error.",
            "message": "Trimmed to 200 characters.",
        },
        allow_hint=False,
    ),
    ("files", "start_job"): _Note(
        "Submit a supported background job only when intended. Poll its returned ID; a lost response "
        "does not establish that no job started.",
        "write",
        "Job identifier, kind and status when accepted.",
        "start_job(\"tests\", filters=[\"test_read_windows_batch\"])",
        ("ValueError", "WorkspaceError", "SandboxError"),
        limits={
            "kind": "tests or compile; compile needs a configured Unity bridge, and does not take test filters.",
            "filters": "Up to 20 test filters, at most 120 characters each, no leading hyphen.",
        },
        allow_hint=False,
    ),
    ("files", "replace_text"): _Note(
        "Replace a matching text section in the verified file version. Preview the exact edit first and "
        "inspect state rather than reapplying after uncertainty.",
        "write",
        "path, written and sha256; preview can supply new_sha256 and diff, with match metadata.",
        "replace_text(\"README.md\", sha256, \"Old title\", \"New title\", dry_run=True, include_diff=True)",
        ("WorkspaceError", "SandboxError"),
        limits={
            "sha256": "Current lowercase 64-hex SHA-256 of the exact file.",
            "near_line": "Optional hint for finding the intended location among matches.",
        },
        allow_hint=False,
    ),
    ("files", "batch_replace"): _Note(
        "Apply several replacements to one verified file. Preview the batch and preserve the current SHA "
        "until the write is confirmed.",
        "write",
        "path, written, sha256 and edits_applied; preview can supply new_sha256, diff and match_mode.",
        "batch_replace(\"README.md\", sha256, [{\"old_text\":\"Old title\",\"new_text\":\"New title\"}], "
        "dry_run=True)",
        ("WorkspaceError", "SandboxError"),
        limits={
            "sha256": "Current lowercase 64-hex SHA-256 of the exact file.",
            "edits": "Each edit supplies old_text and new_text.",
        },
        allow_hint=False,
    ),
    ("files", "replace_lines"): _Note(
        "Replace an inclusive line range in the verified file version. Number lines from one and preview "
        "before writing.",
        "write",
        "path, written and sha256; preview can supply new_sha256 and diff.",
        "replace_lines(\"README.md\", sha256, 1, 1, \"# Title\", dry_run=True)",
        ("WorkspaceError", "SandboxError"),
        limits={
            "sha256": "Current lowercase 64-hex SHA-256 of the exact file.",
            "start_line": "One-based first line of the replaced range.",
            "end_line": "Inclusive last line, not before start_line.",
        },
        allow_hint=False,
    ),
    ("unity", "search_objects"): _Note(
        "Read a filtered page through the scene adapter. Select an exact intended object rather than "
        "taking the first ambiguous match.",
        "read",
        "scene, playing, objects, matched, next_offset, truncated and page metadata.",
        "unity.search_objects({\"prefix\":\"Box\", \"active\":True}, limit=5)",
        ("ValueError", "WorkspaceError", "UnityBridgeError", "SandboxError"),
        limits={
            "limit": "Integer 1..25.",
        },
        allow_hint=False,
    ),
    ("unity", "object_detail"): _Note(
        "Read one unambiguous object. Serialized properties require an explicit component type; report "
        "unavailable properties rather than assuming a value.",
        "read",
        "scene, playing, object, unavailable_properties, references_checked, visibility.",
        "unity.object_detail(\"World/Box\", component=\"BoxCollider\", properties=[\"m_Size\"])",
        ("ValueError", "WorkspaceError", "UnityBridgeError", "SandboxError"),
        allow_hint=False,
    ),
    ("unity", "scene_diagnostics"): _Note(
        "Inspect a bounded page for missing scripts, references and required components. An incomplete "
        "page is not a pass.",
        "read",
        "scene, playing, issues, complete, passed and page metadata.",
        "unity.scene_diagnostics(required_components=[\"Transform\"], limit=4)",
        ("ValueError", "WorkspaceError", "UnityBridgeError", "SandboxError"),
        limits={
            "limit": "Integer 1..12.",
        },
        allow_hint=False,
    ),
    ("files", "create_directory"): _Note(
        "Create one directory or preview the creation. The parent must already exist.",
        "write", "path, written (false for preview).",
        'create_directory("Docs/NewSection", dry_run=True)',
        ("WorkspaceError", "SandboxError"),
        limits={"path": "New project-relative directory, not recursive."},
        allow_hint=False,
    ),
    ("files", "move_file"): _Note(
        "Move one file within the selected project to a new path. Preview does not reserve the destination.",
        "write", "source, destination, written (false for preview).",
        'move_file("Docs/Draft.md", "Docs/Review.md", dry_run=True)',
        ("WorkspaceError", "SandboxError"),
        limits={"destination": "New project-relative file path with an existing parent."},
        allow_hint=False,
    ),
    ("files", "delete_file"): _Note(
        "Move one file to the project trash after approval. Preview reports current state only; "
        "its SHA-256 is not an apply precondition.",
        "write", "path, bytes, sha256, written; preview: would_trash; applied: trash_path.",
        'delete_file("Docs/Obsolete.md", dry_run=True)',
        ("WorkspaceError", "SandboxError"),
        limits={"path": "One ordinary project file outside the service trash; no directories."},
        allow_hint=False,
    ),
    ("unity", "intersections"): _Note(
        "Check renderer world-AABB candidate pairs from one snapshot. Includes descendant bounds; "
        "not a physics or mesh-intersection verdict.",
        "read",
        "scene metadata, basis, pairs (ids, depth, touching), without_bounds, complete.",
        'unity.intersections([17, 22])',
        ("ValueError", "WorkspaceError", "UnityBridgeError"),
        limits={"targets": "2..12 distinct, unambiguous object selectors."},
        allow_hint=False,
    ),
    ("unity", "plan_scene_edits"): _Note(
        "Validate typed edits. An observed preview can request an editor ticket; it is not proof that "
        "changes ran or passed a playtest. Planning never applies changes or saves the scene.",
        "read",
        "scene, operations, observed, apply_enabled, effect; observed preview may add ticket and expires_seconds.",
        'unity.plan_scene_edits([{"op":"create","key":"box","name":"Box"}], scene="Assets/Scenes/Main.unity")',
        ("ValueError", "WorkspaceError", "UnityBridgeError"),
        limits={
            "operations": "1..24 typed edits; no arbitrary scripts, deletion or saving.",
            "observe": "Boolean; default False is local validation. Observed ticket expires after 30 seconds.",
        },
        allow_hint=False,
    ),
    ("unity", "apply_scene_edits"): _Note(
        "Apply the exact observed plan with explicit confirmation. Undoable editor change, no save. "
        "If the outcome is unknown, inspect state before retrying.",
        "write",
        "On confirmed apply: scene, applied, count, undo, saved=False.",
        'unity.apply_scene_edits(observed_plan, confirm=True)',
        ("ValueError", "WorkspaceError", "UNITY_OUTCOME_UNKNOWN", "UNITY_SCENE_PREVIEW_REQUIRED"),
        limits={
            "plan": "Single-use observed ticket from the same invocation, scene, scope and unchanged plan.",
            "confirm": "Must be True; project must be writable, and the editor must support apply.",
        },
        allow_hint=False,
    ),
    ("unity", "playtest"): _Note(
        "Plan by default, observe an existing Play session, or request an owned start/check/exit. "
        "Collider flags do not prove collisions. Animator full-path hash checks require the updated companion and a settled active Animator. "
        "A planned, blocked or unverified result is not a pass.",
        "depends_on_mode",
        "mode, scene, status, run_enabled, checks, actions, frames, effect and lifecycle flags; "
        "look at per-check verification and passed.",
        'unity.playtest([{"op":"collider_state","path":"World/Box","component":"BoxCollider","field":"is_trigger","equals":False},'
        '{"op":"animator_state","path":"Player","layer":0,"state":"Base Layer.Idle","equals":True}], '
        'project="MyUnity", scene="Assets/Scenes/Main.unity", mode="plan")',
        ("ValueError", "WorkspaceError", "UnityBridgeError"),
        limits={
            "checks": "1..12 exact object paths. collider_state: one 3D collider of the named type, "
                      "field enabled or is_trigger, boolean equals. animator_state: layer 0..31, full state path "
                      "(e.g. Base Layer.Idle), boolean equals. Missing or ambiguous evidence cannot pass.",
            "mode": "plan, observe or run. The editor lifecycle run has no actions or frames.",
            "timeout": "Integer 1..90 seconds, also subject to the enclosing request deadline.",
            "interval_ms": "Integer 1..2000, shorter than timeout.",
            "actions": "At most 4; applies only when supported by an owned driver.",
            "frames": "Integer 0..4; applies only when supported by an owned driver.",
        },
        allow_hint=False,
    ),
    ("unity", "asset_inventory"): _Note(
        "Inspect imported subassets using the active Unity companion. This does not change assets; "
        "use unity_asset_report for file-only evidence without a writable editor bridge.",
        "read",
        "path, guid, sha256, meta_sha256, kind, subassets, total, skipped, truncated, coverage, "
        "override_count, editor_scene, effect.",
        'unity.asset_inventory("Assets/Prefabs/Box.prefab", limit=12)',
        ("ValueError", "WorkspaceError", "UnityBridgeError"),
        limits={"limit": "Integer 1..100; source and sidecar each must be stable, nonempty, at most 8 MiB."},
        allow_hint=False,
    ),
    ("unity", "prefab_plan"): _Note(
        "Request editor preflight for a new staged prefab, never overwrite the source. Check "
        "can_apply and blockers; merely receiving a plan does not create anything.",
        "read",
        "path, target, options, guid, sha256, meta_sha256, can_apply, blockers, effect, "
        "expires_in_seconds; optional plan_id when enabled.",
        'unity.prefab_plan("Assets/Prefabs/Box.prefab", "Assets/ProjectFilesStaging/BoxReview.prefab")',
        ("ValueError", "WorkspaceError", "UnityBridgeError"),
        limits={
            "path": "An FBX or prefab source with stable sidecar.",
            "target": "A new .prefab in Assets/ProjectFilesStaging/; target and .meta must not exist.",
        },
        allow_hint=False,
    ),
    ("unity", "prefab_create"): _Note(
        "Create a new staged prefab from an unchanged, enabled editor plan. A lost receipt "
        "does not prove that the creation did not happen.",
        "write",
        "On confirmed creation: effect, target, guid, sha256, kind, restored, box_collider_added, lod_group_added.",
        'unity.prefab_create(prefab_plan, confirm=True)',
        ("ValueError", "WorkspaceError", "UNITY_PREFAB_UNCONFIRMED"),
        limits={
            "plan": "Current single-use enabled plan from this invocation, valid for up to 60 seconds.",
            "confirm": "Must be True; unavailable in dry-run and read-only mode.",
        },
        allow_hint=False,
    ),
    ("unity", "review_ui"): _Note(
        "Estimate supplied overlay geometry or observe one active Canvas. This is not pixel or "
        "visual verification; requesting capture does not take a screenshot.",
        "read",
        "status, mode, source, sizes, issue_count, issues, truncated, limitations, observed_size, "
        "visual_evidence, frame_ids, capture_status; optional code and next_manual_tool.",
        'unity.review_ui(mode="current", scene="Assets/Scenes/Main.unity", canvas=123, max_issues=12)',
        ("ValueError", "WorkspaceError", "UNITY_UI_SCENE_SCOPE", "UNITY_UI_RESPONSE_INVALID"),
        limits={
            "mode": "estimate uses caller layout only; current uses one scoped scene/Canvas and no layout.",
            "sizes": "1..8 estimate sizes, or at most 1 expected size in current mode.",
            "max_issues": "Integer 1..128.",
            "min_text_px": "Number 1..256; a heuristic, not a font rendering measurement.",
        },
        allow_hint=False,
    ),
    ("unity", "review_visual"): _Note(
        "Bracket explicit Unity captures using baseline/recheck inside one outcome_version=1 "
        "request. Does not capture, edit, or verify appearance by itself.",
        "read",
        "action, appearance, replay_edit, stop; successful observations can add target_id, playing, stage, "
        "iterations, frame_ids, next.",
        'unity.review_visual("World/Box", scene="Assets/Scenes/Main.unity")',
        ("ValueError", "WorkspaceError", "UNITY_VISUAL_REQUIRES_OUTCOME_V1"),
        limits={"max_iterations": "Integer 1..3 observation rounds."},
        allow_hint=False,
    ),
    ("blender", "create_prop"): _Note(
        "Build a static prop from bounded primitive parts and materials. Plan is local; target only reads the "
        "active Blender scene; apply creates one new mesh in a new managed collection. No overwrite, save or export.",
        "depends_on_mode",
        "plan: dimensions, bounds, mesh counts, material roles, if_match; target: opaque target and selection status; "
        "apply: verified mesh or unknown with check_before_retry.",
        'blender.create_prop({"name":"Block","collection":"PF_Block","parts":'
        '[{"shape":"box","size":[1,0.5,0.3],"material":"rim"}],"materials":{"rim":{"color":[0.2,0.4,0.6]}}})',
        ("ValueError", "WorkspaceError", "BlenderBridgeError"),
        limits={
            "recipe": "1..12 box/cylinder/cone parts, 1..8 used material roles, 512 vertices, 768 triangles. "
                      "Blender units, center or bottom pivot, no Boolean union. select_created defaults to false.",
            "mode": "plan is local and needs a recipe. target takes no recipe; apply needs the reviewed recipe, if_match and target.",
            "if_match": "Exact reviewed plan hash; apply only.",
            "target": "Opaque token from mode=target; apply only. select_created requires previous active None and no selection.",
        },
        allow_hint=False,
    ),
    ("blender", "prepare_asset"): _Note(
        "Plan viewport mesh copies into a new managed collection. Uses a writable native adapter. "
        "Apply only after review with identical options and the plan hash; no source edit or export.",
        "depends_on_mode",
        "status, changed; planned: names, if_match, viewport_mesh, apply_enabled; applied: levels. "
        "Unverified receipts can return check_before_retry.",
        'blender.prepare_asset("Box", "PF_BoxReview", lod_ratios=[0.5])',
        ("ValueError", "WorkspaceError", "BlenderBridgeError"),
        limits={
            "collection": "PF_ plus 1..36 ASCII letters, digits or underscores.",
            "origin": "keep, center or bottom.",
            "merge_distance": "Number 0..1 in local units.",
            "lod_ratios": "At most 3 strictly decreasing numbers in 0.01..0.99.",
            "mode": "plan without if_match; apply only when enabled with the plan's exact if_match.",
        },
        allow_hint=False,
    ),
    ("blender", "clear_collection"): _Note(
        "Plan reversible viewport/render hide or restore of an exact managed collection. "
        "No deletion, unlinking, or orphan purge.",
        "depends_on_mode",
        "status, changed; planned: names, if_match, apply_enabled; applied: hidden. "
        "Unverified receipts can return check_before_retry.",
        'blender.clear_collection("PF_BoxReview", ["PF_BoxReview_LOD0"])',
        ("ValueError", "WorkspaceError", "BlenderBridgeError"),
        limits={
            "collection": "PF_ plus 1..36 ASCII letters, digits or underscores.",
            "names": "1..4 distinct exact copy names; must match the entire managed collection.",
            "mode": "plan without if_match; apply only when enabled with the plan's exact if_match.",
        },
        allow_hint=False,
    ),
    ("blender", "review_model"): _Note(
        "Project one selected static mesh using the native viewport adapter. Request outcome_version=1 "
        "for manifest-backed PNG frames; not a Blender render or aesthetic verdict.",
        "read",
        "status, changed; projected: views, vertices, triangles, material_slots, empty_slots, mesh_sha256; "
        "frame IDs and images are in the enclosing visual response.",
        'blender.review_model("Box", views=["front", "side"], size=192)',
        ("ValueError", "WorkspaceError", "BlenderBridgeError"),
        limits={
            "views": "1..5 distinct values: front, side, back, top, perspective.",
            "size": "128, 192 or 256.",
            "mode": "sheet or images.",
        },
        allow_hint=False,
    ),
}


_VERIFIED_UNITY_INDEX = {
    "unity_resolve_guid", "unity_resolve_guids", "unity_find_refs", "unity_missing_refs",
}


def _contract_note(topic: str, key: str, signature: inspect.Signature) -> _Note | None:
    note = _NOTES.get((topic, key))
    params = signature.parameters
    if (note is not None and topic == "files" and key in ("read_symbol", "code_context")
            and "at_line" in params and "if_match" in params):
        limits = dict(note.limits or {})
        limits["at_line"] = (
            "Optional 1-based declaration line from file_outline.symbols[].line. Do not use an "
            "attribute line, a body line, or the start_line of an excerpt."
        )
        limits["if_match"] = "Optional lowercase SHA-256 from file_outline for the same file and project."
        summary = (
            note.summary + " Use at_line for an exact declaration; no body or fallback on a miss "
            "or ambiguity. Use if_match to pin the file outline's source version."
        )
        if key == "code_context":
            summary += " Possible calls are separately gathered lexical hints, not resolved call sites."
        return note._replace(
            summary=summary,
            example=note.example[:-1] + ', at_line=declaration_line, if_match=outline["sha256"])',
            errors=note.errors + ("INVALID_ARGUMENT", "VERSION_MISMATCH"),
            limits=limits,
        )
    lookup = key if topic == "files" else f"unity_{key}" if topic == "unity" else ""
    if note is None and topic == "unity" and lookup in _VERIFIED_UNITY_INDEX:
        base = _NOTES.get(("files", lookup))
        if base is not None:
            # Namespace members are aliases of the same verified file bindings.
            note = base._replace(example=base.example.replace(lookup + "(", f"unity.{key}(", 1))
    if note is not None and lookup in _VERIFIED_UNITY_INDEX:
        limits = dict(note.limits or {})
        limits["verify_content"] = (
            "Opt-in Python content verification: allowed .meta prefixes and, for reference queries, "
            "selected Unity YAML. Shared 64 MiB, up to 32 MiB per YAML, subject to remaining time."
        )
        summary = note.summary + " Verification observes content in scope, not an atomic snapshot."
        shape = (note.shape + " Opt-in: freshness (mode, atomic, coverage, sha256, meta_prefix_bytes, "
                            "meta_files, yaml_files, read_bytes).")
        example = note.example[:-1] + ", verify_content=True)"
        errors = note.errors + ("LIMIT_EXCEEDED", "VERSION_UNAVAILABLE", "VERSION_MISMATCH", "ACCESS_DENIED")
        if (lookup in ("unity_resolve_guid", "unity_resolve_guids")
                and "verify_content" in params and "verify_paths" in params):
            limits["verify_paths"] = (
                "With verify_content=True only: 1..32 case-insensitively distinct approved backing assets "
                "in Assets/ or Packages/, up to 1019 chars per path, not .meta paths. Read at most 2048 bytes "
                "per sidecar and 64 KiB total, with a cooperative deadline of up to 3 seconds within the "
                "remaining request budgets."
            )
            summary += " verify_paths limits verification to those sidecars; no fallback to a project scan."
            shape += (
                " Targeted: observed, not_observed_in_listed_paths, ambiguous_in_listed_paths or invalid_guid "
                "status; valid GUIDs without a unique listed match use found=null. Freshness covers "
                "listed_asset_meta_prefixes, complete_for_inputs=true, global_complete=false and atomic=false. "
                "The checksum describes the inspected prefixes, not a project version."
            )
            if lookup == "unity_resolve_guids":
                shape += " Batch uses missing=null and adds unknown and invalid counts."
            example = example[:-1] + ', verify_paths=["Assets/Models/Tree.fbx"])'
            errors += ("INVALID_ARGUMENT",)
        return note._replace(summary=summary, shape=shape, example=example, errors=errors, limits=limits)
    return note


# Bound JSON bytes independently from the surrounding Code Mode response.
MAX_HELP_BYTES = 16_384
MAX_HINT_BYTES = 384


def _required(param: inspect.Parameter) -> bool:
    return param.default is param.empty and param.kind not in (param.VAR_POSITIONAL, param.VAR_KEYWORD)


def _annotation(value: Any) -> str | None:
    if value is inspect.Signature.empty:
        return None
    return value if isinstance(value, str) else inspect.formatannotation(value)


def _contract_parameters(signature: inspect.Signature, note: _Note | None) -> list[dict[str, Any]]:
    limits = note.limits if note is not None else None
    params: list[dict[str, Any]] = []
    for p in signature.parameters.values():
        item: dict[str, Any] = {
            "name": p.name, "kind": p.kind.name.lower(), "type": _annotation(p.annotation),
            "required": _required(p),
        }
        default = p.default
        # These are literal defaults taken from the real binding, not inferred values.
        # Do not serialize arbitrary objects, or duplicate unusually long defaults.
        if (default is None or type(default) in (bool, int)
                or (type(default) is str and len(default) <= 256)
                or (type(default) is float and isfinite(default))):
            item["default"] = default
        if limits and p.name in limits:
            item["limits"] = limits[p.name]
        params.append(item)
    return params


def _contract_card(result: dict[str, Any], signature: inspect.Signature | None,
                   note: _Note | None, mode: str) -> dict[str, Any]:
    if signature is None:
        note = None  # Do not present a static example as valid when the binding is unreadable.
    result.update(
        summary=note.summary if note else None,
        effect=note.effect if note else None,
        example=note.example if note else None,
        errors=list(note.errors) if note else None,
        availability=mode if mode in ("read", "write", "preview") else "unverified",
        parameters=_contract_parameters(signature, note) if signature is not None else None,
        returns={
            "type": _annotation(signature.return_annotation) if signature is not None else None,
            "shape": note.shape if note else None,
            "source": ("documented" if note else "introspection") if signature is not None else "unavailable",
        },
    )
    return result


def _item(topic: str, key: str, fn: Callable, detail: str, mode: str, *,
          introspect: bool = False) -> dict[str, Any]:
    name = key if topic == "files" else f"{topic}.{key}"
    try:
        signature = inspect.signature(fn, eval_str=False)
    except (TypeError, ValueError):
        result = {"name": name, "required" if detail == "compact" else "signature": None}
        if detail == "contract" and introspect:
            return _contract_card(result, None, None, mode)
        return result
    params = signature.parameters.values()
    if detail == "compact":
        return {"name": name, "required": [p.name for p in params if _required(p)]}
    bare = inspect.Signature([p.replace(annotation=p.empty) for p in params])
    result = {"name": name, "signature": f"{name}{bare}"}
    if detail != "contract":
        return result
    note = _contract_note(topic, key, signature)
    if note is None and not introspect:
        return result
    return _contract_card(result, signature, note, mode)


def addressed_help(
    topic: str,
    members: Mapping[str, Any],
    *,
    name: str = "",
    query: str = "",
    detail: str = "signature",
    limit: int = 8,
    offset: int | None = None,
    aliases: Mapping[str, Callable] | None = None,
    availability: Mapping[str, str] | None = None,
    project_required: bool = False,
) -> dict:
    """Search one already-authorized topic. Legacy unfiltered help stays with its caller.

    The caller checks topic visibility and supplies its public bindings and trusted
    alias map, not the script's mutable global frame. Disabled names never leak
    through alias matches, suggestions or counts.
    """
    if not isinstance(name, str) or not isinstance(query, str) or (name and query):
        raise ValueError("name and query must be mutually exclusive strings.")
    if detail not in ("signature", "contract", "compact"):
        raise ValueError("detail must be 'signature', 'contract' or 'compact'.")
    if offset is not None and (type(offset) is not int or not 0 <= offset <= 1_048_576):
        raise ValueError("offset must be an integer in 0..1048576.")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
        raise ValueError("limit must be an integer in 1..20.")

    modes = availability or {}
    keys = sorted(
        (k for k, fn in members.items() if k.isidentifier() and not k.startswith("_")
         and callable(fn) and modes.get(k) != "disabled"),
        key=lambda k: (k.casefold(), k),
    )
    lookup = {key: key for key in keys}
    for alias, fn in (aliases or {}).items():
        if not alias.isidentifier() or alias.startswith("_") or alias in members:
            continue
        for key in keys:
            if members[key] is fn:
                lookup[alias] = key
                break

    target = name.strip().removeprefix(topic + ".")
    if name:
        matches = [lookup[target]] if target in lookup else []
    elif query:
        needle = query.strip().casefold().removeprefix(topic.casefold() + ".")
        hits = {key for label, key in lookup.items() if needle in label.casefold()}
        matches = [key for key in keys if key in hits]
    else:
        matches = keys

    # Budget the escaped JSON, keeping complete cards and advancing by returned rows only.
    start = offset or 0
    items = []
    size = len(json.dumps(topic)) + 192  # room for the envelope, counts and cursor
    for key in matches[start:start + limit]:
        # Scoped callers explicitly supply availability, even when some modes are unknown.
        # Keep the older bare helper fallback when no binding facts were provided.
        item = _item(topic, key, members[key], detail, modes.get(key, "unverified"),
                     introspect=availability is not None)
        size += len(json.dumps(item)) + 2
        if size > MAX_HELP_BYTES:
            if not items:
                raise ValueError("Help item exceeds the byte budget. Try detail='compact'.")
            break
        items.append(item)
    end = start + len(items)
    more = end < len(matches)
    result = {"topic": topic, "items": items, "matched": len(matches), "truncated": more}
    if more or offset is not None or detail == "compact":
        result["next_offset"] = end if more else None
    if project_required and items:
        result["project_required"] = True
    if name and not matches:
        # Bound fuzzy work even for an oversized script-provided misspelling.
        eligible = [key for key in keys if modes.get(key) != "unverified"]
        near = get_close_matches(target, eligible, n=3) if len(target) <= 128 and "." not in target else []
        result["suggestions"] = [key if topic == "files" else f"{topic}.{key}" for key in near]
    if len(json.dumps(result)) > MAX_HELP_BYTES:
        raise ValueError("Help response exceeds the byte budget.")
    return result


def _unique_match(word, choices):
    if not isinstance(word, str) or not 3 <= len(word) <= 64 or not word.isidentifier() or word.startswith("_"):
        return None
    hits = get_close_matches(word, choices, n=2, cutoff=0.78)
    return hits[0] if len(hits) == 1 else None


def call_hint(topic, key, members, *, callee=None, argc=0, keywords=()) -> str:
    """Explain a direct failed lookup or bind; never invoke a callable or inspect argument values.

    The sandbox supplies current, authorized, unshadowed bindings only. Auto-corrections
    are intentionally narrower than explicit help: reviewed reads, never write actions.
    """
    candidates = {k: fn for k, fn in members.items()
                  if callable(fn) and (topic, k) in _NOTES
                  and _NOTES[topic, k].effect == "read" and _NOTES[topic, k].allow_hint}
    if callee is None:
        key = _unique_match(key, candidates)
        if not key:
            return ""
        name = key if topic == "files" else f"{topic}.{key}"
        lead = f"Did you mean {name}? "
    else:
        if candidates.get(key) is not callee or argc > 32 or len(keywords) > 32:
            return ""
        if any(type(k) is not str or len(k) > 64 for k in keywords):
            return ""
        sig = inspect.signature(callee, eval_str=False)
        try:
            sig.bind(*([None] * argc), **dict.fromkeys(keywords))
        except TypeError:
            pass
        else:
            return ""  # The body failed. Never reinterpret a callback failure as a binding error.
        params = [p.name for p in sig.parameters.values()
                  if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
        unknown = [k for k in keywords if k not in params]
        replacement = _unique_match(unknown[0], params) if len(unknown) == 1 else None
        if replacement:
            # A plausible name already filled positionally is not a repair.
            try:
                bound = sig.bind_partial(*([None] * argc))
            except TypeError:
                replacement = None
            else:
                if replacement in bound.arguments or replacement in keywords:
                    replacement = None
        lead = f"Did you mean '{replacement}'? " if replacement else ""
    signature = _item(topic, key, candidates[key], "signature", "unverified")["signature"]
    caution = ("Reuse the same job ID and project; wait_ms needs adapter support. Do not restart."
               if (topic, key) == ("files", "job_status") else "Check prior effects before any retry.")
    hint = f"{lead}Signature: {signature}. {caution}"
    return hint if signature and len(hint.encode("utf-8")) <= MAX_HINT_BYTES else ""


def effective_apis(
    configured: Mapping[str, Any],
    *,
    project_writable: bool | None,
    writes_bound: bool,
    tests_bound: bool,
    transfer_bound: bool,
    extra_limits: Mapping[str, Any],
    outcome_versions: Sequence[int],
) -> dict:
    """Describe permission modes, not authorization, path/runner existence or editor health.

    Pass the legacy JSON object and explicit binding facts. transfer_bound includes
    both dispatch callbacks. Never resolve a project or probe an editor here.
    """
    modes, reasons = {}, {}
    for name, bound in (("writes", writes_bound), ("run_tests", tests_bound),
                        ("blender_to_unity", transfer_bound)):
        if configured.get("writes") is not True:
            reason = "writes_disabled"
        elif project_writable is False:
            reason = "project_read_only"
        elif configured.get("dry_run") is True and name != "writes":
            reason = "dry_run"
        elif bound is not True:
            reason = "binding_missing"
        elif name == "blender_to_unity" and (
            configured.get(name) is not True or any(
                configured.get(editor) is not True or configured.get(editor + "_read_only") is not False
                for editor in ("unity", "blender")
            )
        ):
            reason = "bridge_unavailable_or_read_only"
        elif project_writable is not True or type(configured.get("dry_run")) is not bool:
            modes[name] = "unverified"
            reasons[name] = "project_unverified" if project_writable is not True else "mode_unverified"
            continue
        else:
            modes[name] = "preview" if configured["dry_run"] else "write"
            if configured["dry_run"]:
                reasons[name] = "dry_run"
            continue
        modes[name] = "disabled"
        reasons[name] = reason

    return {
        "configured": dict(configured), "effective": modes, "reasons": reasons,
        "connectivity": {editor: "unverified" if configured.get(editor) is True else "disabled"
                         for editor in ("unity", "blender")},
        "limits": {**configured.get("limits", {}), **extra_limits},
        "outcome_versions": list(outcome_versions),
    }
