"""Local Codex stdio relay for the launcher's stateless MCP endpoint."""
import argparse
import asyncio
from collections.abc import Sequence
from contextvars import ContextVar
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sys
from time import monotonic

import httpx
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from pydantic import TypeAdapter

from oauth_state import WindowsOAuthState
from request_trace import ClientInstance, ModelHint
from session_policy import has_local_read_only_carrier, local_read_only_bearer, local_read_only_carrier
from relay_protocol import (
    BUDGET_HEADER, Deadline, DeadlineExpired, budget_for, decode_frame,
    expects_reply, response_for, rpc_error,
)

RELAY_INSTANCE_HEADER = "X-Project-Files-Relay-Instance"
RELAY_DISPLAY_HEADER = "X-Project-Files-Relay-Display"
RELAY_MODEL_HEADER = "X-Project-Files-Relay-Model"
relay_model_hint: ContextVar[ModelHint | None] = ContextVar("project_files_model", default=None)
_MAX_RELAY_INSTANCES = 64
relay_instance: ContextVar[ClientInstance | None] = ContextVar("project_files_relay", default=None)
local_request = ContextVar("codex_local", default=False)
request_deadline: ContextVar[Deadline | None] = ContextVar("project_files_deadline", default=None)
_CHANNEL_SCHEMA = TypeAdapter(tuple[int, int, str])


def channel(profile):
    path = profile / "codex-channel.dpapi"
    return WindowsOAuthState(path, "project-files-codex-local")


def load_channel(store):
    return store._load(store.path, _CHANNEL_SCHEMA)


def _listener_dispatch(app, local_port: int):
    """Bind a relative budget to the actual listener, never a client route claim."""
    from starlette.responses import Response

    budget_key = BUDGET_HEADER.lower().encode("ascii")
    hint_key = RELAY_INSTANCE_HEADER.lower().encode("ascii")
    display_key = RELAY_DISPLAY_HEADER.lower().encode("ascii")
    model_key = RELAY_MODEL_HEADER.lower().encode("ascii")
    salt = secrets.token_bytes(32)

    @lru_cache(maxsize=_MAX_RELAY_INSTANCES)
    def instance_for(_digest: bytes, display: str | None) -> ClientInstance:
        # Listener-scoped random alias, not a header, identity, or credential.
        # Eviction only loses correlation; never use this for access control.
        return ClientInstance(display_tag=display)

    async def dispatch(scope, receive, send):
        listener = scope.get("server")
        local = bool(listener and listener[0] == "127.0.0.1" and listener[1] == local_port)
        headers = scope.get("headers", ())
        if local and (scope["type"] != "http" or scope["path"] != "/mcp"
                      or scope["method"] != "POST" or any(k.lower() == b"origin" for k, _ in headers)):
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close"})
            return await Response(status_code=403)(scope, receive, send)

        # Private fields never reach the downstream app on either listener.
        # A malformed or duplicate telemetry hint cannot affect dispatch.
        values = [v for k, v in headers if k.lower() == budget_key]
        found = False
        hint = None
        for key, value in headers:
            if key.lower() != hint_key:
                continue
            if found:
                hint = None
                break
            found = True
            if local and type(value) is bytes and len(value) == 32 and re.fullmatch(rb"[0-9a-f]{32}", value):
                hint = value
        labels = [v for k, v in headers if k.lower() == display_key]
        display = None
        if (local and len(labels) == 1 and type(labels[0]) is bytes
                and re.fullmatch(rb"(?:dot|codex|local)(?::[1-9][0-9]?)?", labels[0])):
            display = labels[0].decode("ascii")
        models = [v for k, v in headers if k.lower() == model_key]
        model_hint = None
        if (hint is not None and len(models) == 1 and type(models[0]) is bytes
                and len(models[0]) <= 64 and models[0].isascii() and models[0].count(b":") == 1):
            candidate = ModelHint(*models[0].decode("ascii").split(":"))
            if candidate.model or candidate.effort:
                model_hint = candidate
        if values or found or labels or models:
            scope = {**scope, "headers": [(k, v) for k, v in headers
                                         if k.lower() not in (budget_key, hint_key, display_key, model_key)]}
        deadline = None
        if local and values:
            if len(values) != 1 or not isinstance(values[0], bytes) or len(values[0]) > 6:
                return await Response(status_code=400)(scope, receive, send)
            try:
                deadline = Deadline.from_ms(values[0].decode("ascii"))
            except ValueError:
                return await Response(status_code=400)(scope, receive, send)

        alias = instance_for(hashlib.blake2s(hint, key=salt).digest(), display) if hint is not None else None
        route_token = local_request.set(local)
        budget_token = request_deadline.set(deadline)
        alias_token = relay_instance.set(alias)
        model_token = relay_model_hint.set(model_hint)
        session_token = local_read_only_carrier.set(local and has_local_read_only_carrier(headers))
        try:
            return await app(scope, receive, send)
        finally:
            local_read_only_carrier.reset(session_token)
            relay_model_hint.reset(model_token)
            relay_instance.reset(alias_token)
            request_deadline.reset(budget_token)
            local_request.reset(route_token)

    return dispatch


def serve(app, auth, port):
    import uvicorn

    with socket.socket() as public, socket.socket() as local:
        public.bind(("127.0.0.1", port))
        local.bind(("127.0.0.1", 0))
        local_port = local.getsockname()[1]
        auth.local_secret = secrets.token_urlsafe(48)
        store = channel(auth.state.path.parent)
        store._save(store.path, json.dumps([local_port, port, auth.local_secret]).encode())

        dispatch = _listener_dispatch(app, local_port)
        config = uvicorn.Config(dispatch, access_log=False, proxy_headers=False)
        uvicorn.Server(config).run(sockets=[public, local])


def _current_channel():
    # Read on every frame so a launcher restart can change port and credentials.
    return load_channel(channel(Path(os.environ["LOCALAPPDATA"]) / "GeminiProjectMCP"))


class _ProtocolRejected(Exception):
    """A new initialize is required, even if a notification hit the mismatch."""


def _version_rejected(response: httpx.Response, version: str) -> bool:
    if response.headers.get("MCP-Protocol-Version", version) != version or response.status_code == 426:
        return True
    if response.status_code != 400:
        return False
    # The pinned MCP SDK uses a general -32600 server error with no version
    # header for this case. Other bad requests must not poison later frames.
    error = decode_frame(response.content)
    if not error or error.get("id") != "server-error" or "error" not in error:
        return False
    details = error["error"]
    return details["code"] == -32600 and details["message"].startswith("Bad Request: Unsupported protocol version:")


def _failure(message, stage, code, dispatched):
    if not expects_reply(message):
        return None
    return rpc_error(message["id"], stage=stage, code=code, dispatched=dispatched,
                     retry="after_fix" if dispatched is False else "inspect_first")


async def forward_one(message: dict, *, client: httpx.AsyncClient, protocol_version: str | None,
                      deadline: Deadline, read_only_nonce: str | None = None) -> dict | None:
    """One attempt. Losing an HTTP response never authorizes a repeated POST."""
    dispatched = False
    try:
        async with asyncio.timeout(deadline.check("channel")):
            # Only the read can outlive cancellation, never a deferred POST.
            port, launcher_port, secret = await asyncio.to_thread(_current_channel)
            # This mode belongs to the launched relay, never to a stdio frame.
            # A rejected read-only credential is not retried with ordinary access.
            credential = secret if read_only_nonce is None else local_read_only_bearer(secret, read_only_nonce)
            headers = {
                "Host": f"localhost:{launcher_port}",
                "Authorization": "Bearer " + credential,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                BUDGET_HEADER: str(deadline.remaining_ms()),
            }
            if protocol_version is not None:
                headers["MCP-Protocol-Version"] = protocol_version
            caps = httpx.Timeout(**deadline.timeouts())
            dispatched = None  # During transmission, dispatch is not proven either way.
            response = await client.post(f"http://127.0.0.1:{port}/mcp", json=message,
                                         headers=headers, timeout=caps)
            dispatched = True
            deadline.check("receive")
            if protocol_version is not None and _version_rejected(response, protocol_version):
                raise _ProtocolRejected
            if not response.is_success:
                return _failure(message, "receive", "relay.http_error", True)
            # 202 acknowledges a notification; it cannot confirm a request.
            if response.status_code != 200 and response.content.strip():
                return _failure(message, "receive", "relay.invalid_response", True)
            reply = response_for(message, response.content)
            deadline.check("decode")
            return reply
    except DeadlineExpired as error:
        return _failure(message, error.stage, "relay.deadline_exceeded", dispatched)
    except httpx.PoolTimeout:
        return _failure(message, "pool", "relay.pool_timeout", False)
    except httpx.ConnectTimeout:
        return _failure(message, "connect", "relay.connect_timeout", False)
    except httpx.ConnectError:
        return _failure(message, "connect", "relay.connect_failed", False)
    except httpx.WriteTimeout:
        return _failure(message, "write", "relay.write_timeout", None)
    except httpx.ReadTimeout:
        return _failure(message, "receive", "relay.response_timeout", True)
    except TimeoutError:
        if dispatched is False:
            return _failure(message, "channel", "relay.deadline_exceeded", False)
        return _failure(message, "receive", "relay.response_timeout", dispatched)
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, RecursionError):
        if dispatched is False:
            return _failure(message, "channel", "relay.channel_unavailable", False)
        return _failure(message, "transport", "relay.transport_error", dispatched)


def _client_name(value) -> str | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    name = value.strip().lower().replace("_", "-").replace(" ", "-")
    if name in ("codex", "codex-mcp-client", "codex-cli-rs", "codex-cli", "codex-desktop", "openai-codex"):
        return "codex"
    if name in ("dot", "dot-mcp-client", "dot-desktop", "openai-dot"):
        return "dot"
    return None


def _parent_client() -> str | None:
    """Best-effort Windows fallback for a generic SDK. Never inspect command lines."""
    if getattr(os, "name", None) != "nt":
        return None
    try:
        import win32com.client

        wmi = win32com.client.GetObject(r"winmgmts:root\cimv2")
        pid, child_created = os.getpid(), None
        for _ in range(8):
            query = f"SELECT Name, ParentProcessId, CreationDate FROM Win32_Process WHERE ProcessId={pid}"
            row = next(iter(wmi.ExecQuery(query)), None)
            if row is None or not row.CreationDate or (child_created and row.CreationDate > child_created):
                break  # parent exited or its PID was reused
            exe = row.Name.lower()
            if exe in ("codex.exe", "dot.exe"):
                return exe[:-4]
            if exe not in ("python.exe", "pythonw.exe", "py.exe", "node.exe", "cmd.exe",
                           "pwsh.exe", "powershell.exe", "conhost.exe"):
                break
            pid, child_created = int(row.ParentProcessId), row.CreationDate
            if not pid:
                break
    except Exception:
        # Display metadata cannot block a connection when WMI is unavailable.
        pass
    return None


def _metadata(message: dict) -> dict:
    params = message.get("params") or {}
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta if isinstance(meta, dict) else {}


def _display_client(message: dict) -> str:
    params = message.get("params") or {}
    info = params.get("clientInfo") if isinstance(params, dict) else None
    info = info if isinstance(info, dict) else {}
    return (_client_name(info.get("name")) or _client_name(info.get("title"))
            or _client_name(_metadata(message).get("client_name")) or "local")


def _agent_number(meta, default=None):
    for key in ("subagent_id", "subagentId", "agent_id", "agentId", "agent_number", "agentNumber"):
        if key in meta:
            value = meta[key]
            if type(value) is int and 1 <= value <= 99:
                return value
            if type(value) is str and re.fullmatch(r"[1-9][0-9]?", value):
                return int(value)
            return None
    return default


def _model_fields(meta: dict, default: ModelHint) -> ModelHint:
    model_keys = ("model", "model_id", "modelId", "model_name", "modelName")
    effort_keys = ("reasoning_effort", "reasoningEffort", "effort")
    reasoning = meta.get("reasoning")
    if isinstance(reasoning, dict) and "effort" in reasoning and not any(k in meta for k in effort_keys):
        meta = {**meta, "effort": reasoning["effort"]}
    if not any(k in meta for k in model_keys + effort_keys):
        return default
    # Never combine a new model with a previous request's effort.
    def label(keys):
        value = next((meta[k] for k in keys if k in meta), None)
        return value.strip().lower() if isinstance(value, str) and len(value) <= 64 else ""
    return ModelHint(label(model_keys), label(effort_keys))


def _frame_model(message: dict, default: ModelHint) -> ModelHint:
    return _model_fields(_metadata(message), default)


def _connection_hints(message, client_name, agent, model_hint):
    info = (message.get("params") or {}).get("clientInfo")
    info = info if isinstance(info, dict) else {}
    meta = _metadata(message)
    source = client_name or _display_client(message)
    if source == "local":
        source = _parent_client() or "local"
    # Only inspect named application-specific hints, never profiles or chat history.
    env = {}
    if source in ("codex", "dot"):
        for key in ("subagent_id", "agent_id", "model", "reasoning_effort"):
            value = os.environ.get(f"{source}_{key}".upper())
            if value:
                env[key] = value
    number = agent or _agent_number(meta, _agent_number(info, _agent_number(env)))
    if not (model_hint.model or model_hint.effort):
        model_hint = _model_fields(meta, _model_fields(info, _model_fields(env, model_hint)))
    return source, number, model_hint


async def _relay(*, read_only: bool = False, client_name: str | None = None, agent: int | None = None,
                 model_hint: ModelHint = ModelHint()):
    version = None
    reconnect = False
    session = {"read_only_nonce": secrets.token_hex(16)} if read_only else {}
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
        # One ephemeral hint per stdio relay process, never taken from a frame.
        client.headers[RELAY_INSTANCE_HEADER] = secrets.token_hex(16)
        source, number, defaults = client_name, agent, model_hint
        for line in sys.stdin.buffer:
            started = monotonic()
            message = decode_frame(line)
            if message is None:
                continue
            initialize = message.get("method") == "initialize" and expects_reply(message)
            if initialize:
                source, number, defaults = _connection_hints(message, client_name, agent, model_hint)
            meta = _metadata(message)
            app = client_name or _client_name(meta.get("client_name")) or source
            current = agent or _agent_number(meta, number if app == source else None)
            if app:
                client.headers[RELAY_DISPLAY_HEADER] = f"{app}:{current}" if current else app
            else:
                client.headers.pop(RELAY_DISPLAY_HEADER, None)
            same_agent = app == source and current == number
            info = _frame_model(message, defaults if same_agent else ModelHint())
            if info.model or info.effort:
                client.headers[RELAY_MODEL_HEADER] = f"{info.model}:{info.effort}"
            else:
                client.headers.pop(RELAY_MODEL_HEADER, None)
            if reconnect and not initialize:
                reply = _failure(message, "protocol", "relay.protocol_mismatch", False)
            else:
                deadline = Deadline(started + budget_for(message))
                try:
                    reply = await forward_one(message, client=client,
                                              protocol_version=None if initialize else version,
                                              deadline=deadline, **session)
                except _ProtocolRejected:
                    reconnect = True
                    reply = _failure(message, "protocol", "relay.protocol_mismatch", True)
            if reply is None:
                continue
            if initialize:
                # response_for has already validated the full InitializeResult.
                offered = reply.get("result", {}).get("protocolVersion")
                version = offered if offered in SUPPORTED_PROTOCOL_VERSIONS else None
                reconnect = version is None
                if reconnect and "result" in reply:
                    reply = _failure(message, "protocol", "relay.protocol_mismatch", True)
            # ASCII escapes also work with legacy Windows stdout encodings.
            print(json.dumps(reply, ensure_ascii=True, separators=(",", ":")), flush=True)


def main(argv: Sequence[str] = ()) -> None:
    """Run the relay with explicit arguments, independent of a caller's CLI."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-only", action="store_true",
                        help="Use a dedicated, restricted local stdio session. No writable fallback.")
    parser.add_argument("--client", choices=("codex", "dot"), help="Display label for this local connection")
    parser.add_argument("--agent", type=int, help="Agent number for this connection (1-99)")
    parser.add_argument("--model", type=str.lower, default="", help="Declared model ID for display only")
    parser.add_argument("--effort", type=str.lower, default="", help="Declared reasoning effort for display only")
    args = parser.parse_args(argv)
    model_hint = ModelHint(args.model, args.effort)
    if args.model != model_hint.model or args.effort != model_hint.effort:
        parser.error("Invalid model or effort label. Example: --model gpt-6.3-astra --effort max")
    if args.agent is not None and (not args.client or not 1 <= args.agent <= 99):
        parser.error("--agent requires --client and a number from 1 to 99")
    asyncio.run(_relay(read_only=args.read_only, client_name=args.client, agent=args.agent, model_hint=model_hint))


if __name__ == "__main__":
    main(sys.argv[1:])
