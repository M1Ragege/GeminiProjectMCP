"""Describe the maximum effects of registered MCP tools, not authorization policy.

Hints are fixed at registration. Neither a dry-run argument nor a particular
read-only folder narrows the capabilities of the whole published tool.
"""
from dataclasses import dataclass

from mcp.types import ToolAnnotations


@dataclass(frozen=True, slots=True)
class ToolEffects:
    modifies: bool
    destructive: bool
    idempotent: bool
    open_world: bool


_READ = ToolEffects(False, False, True, False)
_READ_EXTERNAL = ToolEffects(False, False, True, True)
_ADD = ToolEffects(True, False, False, False)
_ADD_EXTERNAL = ToolEffects(True, False, False, True)
_EDIT = ToolEffects(True, True, False, False)
_EDIT_EXTERNAL = ToolEffects(True, True, False, True)

# Local files stay within the configured workspace. Editors and diagnostics
# can reach outside it. Private bookkeeping (logs and caches) is not a user edit.
_FIXED = {
    "workspace_info": _READ,
    "view_image": _READ,
    "list_files": _READ,
    "search_text": _READ,
    "read_file": _READ,
    "create_file": _ADD,
    "create_directory": _ADD,
    "notify_done": _ADD,
    "replace_text": _EDIT,
    "batch_replace": _EDIT,
    "replace_lines": _EDIT,
    "move_file": _EDIT,
    "delete_file": _EDIT,
    "unity_list_tools": _READ_EXTERNAL,
    "unity_list_resources": _READ_EXTERNAL,
    "unity_read_resource": _READ_EXTERNAL,
    "unity_call_tool": _EDIT_EXTERNAL,
    # Unity can reuse a named output and temporarily change the Game View.
    "unity_screenshot": _EDIT_EXTERNAL,
    # Blender writes only to a fresh temporary directory; no user path.
    "blender_screenshot": _ADD_EXTERNAL,
    "find_folders": _READ_EXTERNAL,
    "pc_diagnostics": _READ_EXTERNAL,
    "request_folder_access": _ADD_EXTERNAL,
    "revoke_folder_access": _EDIT_EXTERNAL,
}


def annotations_for(name: str, *, read_only: bool, unity: bool, blender: bool,
                    diagnostics: bool, notify: bool) -> ToolAnnotations:
    """Return independent metadata for the capabilities of this server profile."""
    if name == "run_code" and (not read_only or diagnostics):
        # Diagnostics can grant/revoke access even when file writes are off.
        effects = _EDIT_EXTERNAL
    elif name == "unity_run_code" and not read_only:
        effects = _EDIT_EXTERNAL
    elif name in {"query_project", "unity_run_code", "run_code"}:
        # All three sandboxes can invoke the optional notification callback.
        external = name == "unity_run_code" or (name == "run_code" and (unity or blender))
        if notify:
            effects = _ADD_EXTERNAL if external else _ADD
        else:
            effects = _READ_EXTERNAL if external else _READ
    else:
        # A newly registered, unclassified tool must never imply safe reading.
        effects = _FIXED.get(name, _EDIT_EXTERNAL)
    return ToolAnnotations(
        readOnlyHint=not effects.modifies,
        destructiveHint=effects.destructive,
        idempotentHint=effects.idempotent,
        openWorldHint=effects.open_world,
    )
