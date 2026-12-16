"""Authorization policy for authenticated local and remote read-only sessions."""

from contextvars import ContextVar
import hmac
import re

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp.exceptions import ToolError


SESSION_ACCESS = "read_only"
REMOTE_READ_ONLY_SCOPE = "project:files:read-only"
_LOCAL_TOKEN_PREFIX = "pf-local-ro-v1."
_LOCAL_CLIENT_PREFIX = "codex-local-read-only:"
_DOMAIN = b"project-files/local-mcp/read-only/v1\0"
_NONCE = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(re.escape(_LOCAL_TOKEN_PREFIX) + r"([0-9a-f]{32})\.([0-9a-f]{64})")

# Secondary restriction for the local ASGI request, not an authentication
# mechanism. The SDK separately authenticates the credential on every request.
local_read_only_carrier: ContextVar[bool] = ContextVar("project_files_local_read_only", default=False)

READ_ONLY_TOOLS = frozenset({
    "workspace_info", "view_image", "list_files", "search_text", "read_file",
    "query_project", "run_code",
})
READ_ONLY_CODE_FUNCTIONS = frozenset({
    "available_apis", "api_help", "list_projects", "get_project", "exists",
    "list_files", "walk_files", "search_text", "read_file", "read_windows",
    "read_text", "read_version", "file_info", "file_outline", "read_symbol",
    "check_syntax",
})
READ_ONLY_PROJECT_MEMBERS = (
    READ_ONLY_CODE_FUNCTIONS - {"available_apis", "api_help", "list_projects", "get_project"}
) | {"name", "root", "read_only"}


class SessionReadOnlyError(ToolError):
    """Action is not part of the read-only session's positive allowlist."""


def _mac(secret: str, nonce: str) -> str:
    return hmac.digest(secret.encode("utf-8"), _DOMAIN + nonce.encode("ascii"), "sha256").hex()


def local_read_only_bearer(secret: str, nonce: str) -> str:
    if not secret or not _NONCE.fullmatch(nonce):
        raise ValueError("Invalid local read-only session material.")
    return _LOCAL_TOKEN_PREFIX + nonce + "." + _mac(secret, nonce)


def is_local_read_only_bearer(token: str) -> bool:
    return isinstance(token, str) and token.startswith(_LOCAL_TOKEN_PREFIX)


def has_local_read_only_carrier(headers) -> bool:
    for name, value in headers:
        if name.lower() == b"authorization":
            fields = value.split(None, 1)
            if (len(fields) == 2 and fields[0].lower() == b"bearer"
                    and fields[1].startswith(_LOCAL_TOKEN_PREFIX.encode("ascii"))):
                return True
    return False


def verify_local_read_only_bearer(secret: str, token: str) -> str | None:
    if not secret or not is_local_read_only_bearer(token):
        return None
    # Fixed-size, ASCII-only wire format before cryptographic verification.
    if len(token) != len(_LOCAL_TOKEN_PREFIX) + 97:
        return None
    match = _TOKEN.fullmatch(token)
    if match is None:
        return None
    nonce, mac = match.groups()
    if not hmac.compare_digest(_mac(secret, nonce), mac):
        return None
    return _LOCAL_CLIENT_PREFIX + nonce


def read_only_session() -> bool:
    if local_read_only_carrier.get():
        return True
    authenticated = get_access_token()
    if authenticated is None:
        return False
    # Remote scope comes only from the SDK-authenticated server grant, not request data.
    return (
        REMOTE_READ_ONLY_SCOPE in authenticated.scopes
        or (authenticated.client_id.startswith(_LOCAL_CLIENT_PREFIX)
            and is_local_read_only_bearer(authenticated.token))
    )


def admit_tool(name: str) -> None:
    if read_only_session() and name not in READ_ONLY_TOOLS:
        raise SessionReadOnlyError("ACCESS_DENIED: this tool is unavailable in the read-only session.")
