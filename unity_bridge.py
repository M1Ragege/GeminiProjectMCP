"""Streamable HTTP MCP client bridge for forwarding requests to CoplayDev/unity-mcp."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
    TextContent,
    TextResourceContents,
)
from pydantic import AnyUrl


DEFAULT_UNITY_HOST = "127.0.0.1"
DEFAULT_UNITY_PORT = 8080
DEFAULT_UNITY_PATH = "/mcp"
DEFAULT_UNITY_MCP_URL = f"http://{DEFAULT_UNITY_HOST}:{DEFAULT_UNITY_PORT}{DEFAULT_UNITY_PATH}"
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_CALL_TIMEOUT = 60.0
MAX_CALL_TIMEOUT = 300.0
MAX_TEXT_CHARS = 120_000
MAX_BINARY_CHARS = 64_000
MAX_LIST_PAGES = 20
COMPACT_DESCRIPTION_CHARS = 300
DEFAULT_READ_CONCURRENCY = 8
MAX_READ_CONCURRENCY = 16
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class UnityBridgeError(RuntimeError):
    """Raised when the Unity MCP bridge cannot validate, connect, or execute a request."""


def validate_unity_url(url: str) -> str:
    """Validate and normalize a Unity MCP Streamable HTTP endpoint URL.

    Plain HTTP is restricted to loopback addresses. A bare host/port URL without a path
    (as displayed in the MCP for Unity UI) is normalized to end with ``/mcp``.
    """
    raw = (url or "").strip()
    if not raw:
        raise UnityBridgeError(f"Укажите URL сервера Unity MCP (например, {DEFAULT_UNITY_MCP_URL}).")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise UnityBridgeError(f"Некорректный URL Unity MCP: {raw}") from exc

    scheme = parsed.scheme.casefold()
    hostname = (parsed.hostname or "").casefold()
    if (
        scheme not in ("http", "https")
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise UnityBridgeError(
            f"URL Unity MCP должен быть вида {DEFAULT_UNITY_MCP_URL} или HTTPS-адресом без логина и параметров."
        )
    if scheme == "http" and hostname not in LOOPBACK_HOSTS:
        raise UnityBridgeError(
            "Для Unity MCP по незащищённому HTTP разрешены только локальные адреса (127.0.0.1, localhost, ::1)."
        )
    path = DEFAULT_UNITY_PATH if parsed.path in ("", "/") else parsed.path
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


def _is_loopback_url(url: str) -> bool:
    hostname = (urlsplit(url).hostname or "").casefold()
    return hostname in LOOPBACK_HOSTS


def _unwrap_exception(exc: BaseException) -> BaseException:
    seen: set[int] = set()
    current: BaseException = exc
    while isinstance(current, BaseExceptionGroup) and current.exceptions and id(current) not in seen:
        seen.add(id(current))
        current = current.exceptions[0]
    return current


def _is_recoverable_transport_error(exc: BaseException) -> bool:
    leaf = _unwrap_exception(exc)
    if isinstance(leaf, (httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)):
        return False
    if isinstance(leaf, (httpx.TransportError, ConnectionError, anyio.ClosedResourceError, anyio.BrokenResourceError)):
        return True
    if isinstance(leaf, httpx.HTTPStatusError):
        return leaf.response.status_code in (404, 410, 502, 503, 504)
    if isinstance(leaf, McpError):
        text = str(leaf).casefold()
        return any(token in text for token in ("session", "closed", "disconnected", "not initialized"))
    return False


def _format_error(url: str, action: str, exc: BaseException) -> str:
    leaf = _unwrap_exception(exc)
    if isinstance(leaf, UnityBridgeError):
        return str(leaf)
    if isinstance(leaf, (httpx.ConnectError, ConnectionRefusedError)):
        return (
            f"Не удалось подключиться к Unity MCP ({url}): {leaf}. "
            "Проверьте, что Unity открыт и в окне MCP for Unity запущен локальный HTTP-сервер."
        )
    if isinstance(leaf, (httpx.TimeoutException, TimeoutError, asyncio.TimeoutError)):
        return f"Таймаут при обращении к Unity MCP ({action}, {url}): {leaf or 'превышено время ожидания'}."
    if isinstance(leaf, httpx.HTTPStatusError):
        status = leaf.response.status_code
        return f"Unity MCP ({url}) вернул HTTP {status} при операции {action}."
    detail = str(leaf) or type(leaf).__name__
    return f"Ошибка Unity MCP ({action}): {detail}"


def _truncate_text(text: str, limit: int = MAX_TEXT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _serialize_resource_contents(item: Any, *, include_binary: bool = False) -> dict[str, Any]:
    if isinstance(item, TextResourceContents):
        text, truncated = _truncate_text(item.text)
        data: dict[str, Any] = {"uri": str(item.uri), "text": text}
        if item.mimeType:
            data["mime_type"] = item.mimeType
        if truncated:
            data["truncated"] = True
            data["original_length"] = len(item.text)
        return data
    if isinstance(item, BlobResourceContents):
        data = {
            "uri": str(item.uri),
            "base64_length": len(item.blob),
        }
        if item.mimeType:
            data["mime_type"] = item.mimeType
        if include_binary and len(item.blob) <= MAX_BINARY_CHARS:
            data["blob"] = item.blob
        else:
            data["blob_omitted"] = True
        return data
    return {"value": str(item)}


def _serialize_content_block(block: Any, *, include_binary: bool = False) -> dict[str, Any]:
    if isinstance(block, TextContent):
        text, truncated = _truncate_text(block.text)
        item: dict[str, Any] = {"type": "text", "text": text}
        if truncated:
            item["truncated"] = True
            item["original_length"] = len(block.text)
        return item
    if isinstance(block, ImageContent):
        item = {
            "type": "image",
            "mime_type": block.mimeType,
            "base64_length": len(block.data),
        }
        if include_binary and len(block.data) <= MAX_BINARY_CHARS:
            item["data"] = block.data
        else:
            item["data_omitted"] = True
            item["note"] = "Binary image omitted from bridge JSON payload."
        return item
    if isinstance(block, AudioContent):
        item = {
            "type": "audio",
            "mime_type": block.mimeType,
            "base64_length": len(block.data),
        }
        if include_binary and len(block.data) <= MAX_BINARY_CHARS:
            item["data"] = block.data
        else:
            item["data_omitted"] = True
        return item
    if isinstance(block, EmbeddedResource):
        return {
            "type": "resource",
            "resource": _serialize_resource_contents(block.resource, include_binary=include_binary),
        }
    if isinstance(block, ResourceLink):
        item = {"type": "resource_link", "uri": str(block.uri), "name": block.name}
        if block.description:
            item["description"] = block.description
        if block.mimeType:
            item["mime_type"] = block.mimeType
        return item
    if hasattr(block, "model_dump"):
        return block.model_dump(mode="json", exclude_none=True)
    return {"type": type(block).__name__, "value": str(block)}


def _serialize_structured(value: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    encoded = json.dumps(value, ensure_ascii=False)
    if len(encoded) <= MAX_TEXT_CHARS:
        return value, False
    return {
        "truncated": True,
        "original_length": len(encoded),
        "preview": encoded[:MAX_TEXT_CHARS],
    }, True


class UnityBridge:
    """Lazy, auto-reconnecting Streamable HTTP MCP client owned by a dedicated asyncio task.

    Keeping ``streamable_http_client`` and ``ClientSession`` inside a single owner task
    prevents anyio cancel-scope mismatches when called across stateless HTTP requests.
    """

    def __init__(
        self,
        url: str,
        *,
        api_key: str = "",
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        default_timeout: float = DEFAULT_CALL_TIMEOUT,
        max_read_concurrency: int = DEFAULT_READ_CONCURRENCY,
    ) -> None:
        self.url = validate_unity_url(url)
        self.api_key = api_key
        self.connect_timeout = float(connect_timeout)
        self.default_timeout = float(default_timeout)
        self.max_read_concurrency = max(1, min(MAX_READ_CONCURRENCY, int(max_read_concurrency)))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._read_sem: asyncio.Semaphore | None = None
        self._owner_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._session: ClientSession | None = None
        self._get_session_id: Any = None
        self._server_info: dict[str, str] | None = None
        self._tool_names_cache: frozenset[str] | None = None

    def _ensure_sync_primitives(self) -> tuple[asyncio.Lock, asyncio.Semaphore]:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._read_sem is None or self._loop is not loop:
            self._loop = loop
            self._lock = asyncio.Lock()
            self._read_sem = asyncio.Semaphore(self.max_read_concurrency)
            self._owner_task = None
            self._stop_event = None
            self._session = None
            self._get_session_id = None
            self._server_info = None
            self._tool_names_cache = None
        return self._lock, self._read_sem

    def _get_lock(self) -> asyncio.Lock:
        return self._ensure_sync_primitives()[0]

    def _current_session_id(self) -> str | None:
        if callable(self._get_session_id):
            try:
                return self._get_session_id()
            except Exception:
                return None
        return None

    async def _session_runner(
        self,
        ready: asyncio.Future[None],
        stop_event: asyncio.Event,
    ) -> None:
        headers = {"X-API-Key": self.api_key} if self.api_key else None
        timeout = httpx.Timeout(
            self.default_timeout,
            connect=self.connect_timeout,
            read=MAX_CALL_TIMEOUT,
        )
        trust_env = not _is_loopback_url(self.url)
        try:
            async with httpx.AsyncClient(headers=headers, timeout=timeout, trust_env=trust_env) as http_client:
                async with streamable_http_client(
                    self.url,
                    http_client=http_client,
                    terminate_on_close=True,
                ) as (read_stream, write_stream, get_session_id):
                    async with ClientSession(read_stream, write_stream) as session:
                        init = await session.initialize()
                        self._session = session
                        self._get_session_id = get_session_id
                        info = getattr(init, "serverInfo", None)
                        if info is not None:
                            self._server_info = {
                                "name": str(getattr(info, "name", "")),
                                "version": str(getattr(info, "version", "")),
                            }
                        if not ready.done():
                            ready.set_result(None)
                        await stop_event.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
        finally:
            self._session = None
            self._get_session_id = None

    async def _disconnect_locked(self) -> None:
        task = self._owner_task
        stop_event = self._stop_event
        self._owner_task = None
        self._stop_event = None
        self._session = None
        self._get_session_id = None
        self._tool_names_cache = None
        if stop_event is not None:
            stop_event.set()
        if task is not None:
            if not task.done():
                try:
                    await asyncio.wait_for(task, timeout=3.0)
                except (asyncio.TimeoutError, TimeoutError):
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass
                except BaseException:
                    pass
            else:
                try:
                    task.exception()
                except BaseException:
                    pass

    async def _ensure_connected_locked(self) -> ClientSession:
        if self._session is not None and self._owner_task is not None and not self._owner_task.done():
            return self._session
        await self._disconnect_locked()
        loop = asyncio.get_running_loop()
        ready: asyncio.Future[None] = loop.create_future()
        stop_event = asyncio.Event()
        self._stop_event = stop_event
        self._owner_task = loop.create_task(self._session_runner(ready, stop_event))
        try:
            await asyncio.wait_for(ready, timeout=self.connect_timeout)
        except asyncio.CancelledError:
            await self._disconnect_locked()
            raise
        except BaseException as exc:
            await self._disconnect_locked()
            raise UnityBridgeError(_format_error(self.url, "connect", exc)) from exc
        if self._session is None:
            await self._disconnect_locked()
            raise UnityBridgeError(f"Не удалось инициализировать сессию Unity MCP ({self.url}).")
        return self._session

    async def _run_with_reconnect(self, action: str, operation) -> Any:
        async with self._get_lock():
            last_error: BaseException | None = None
            for attempt in range(2):
                session = await self._ensure_connected_locked()
                try:
                    return await operation(session)
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:
                    if isinstance(exc, UnityBridgeError):
                        raise
                    last_error = exc
                    recoverable = _is_recoverable_transport_error(exc)
                    if recoverable:
                        await self._disconnect_locked()
                        if attempt == 0:
                            continue
                    raise UnityBridgeError(_format_error(self.url, action, exc)) from exc
            assert last_error is not None
            raise UnityBridgeError(_format_error(self.url, action, last_error)) from last_error

    async def _run_read_with_reconnect(self, action: str, operation) -> Any:
        """Run a read-only MCP operation without holding the exclusive session lock during I/O."""
        lock, read_sem = self._ensure_sync_primitives()
        last_error: BaseException | None = None
        for attempt in range(2):
            async with lock:
                session = await self._ensure_connected_locked()
            try:
                async with read_sem:
                    return await operation(session)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                if isinstance(exc, UnityBridgeError):
                    raise
                last_error = exc
                recoverable = _is_recoverable_transport_error(exc)
                if recoverable:
                    async with lock:
                        if self._session is session:
                            await self._disconnect_locked()
                    if attempt == 0:
                        continue
                raise UnityBridgeError(_format_error(self.url, action, exc)) from exc
        assert last_error is not None
        raise UnityBridgeError(_format_error(self.url, action, last_error)) from last_error

    async def list_tools(self, search: str = "", include_schema: bool = False) -> dict[str, Any]:
        needle = search.strip().casefold()

        async def _fetch(session: ClientSession) -> dict[str, Any]:
            all_tools = []
            cursor: str | None = None
            for _ in range(MAX_LIST_PAGES):
                page = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
                all_tools.extend(page.tools)
                cursor = page.nextCursor
                if not cursor:
                    break
            self._tool_names_cache = frozenset(tool.name for tool in all_tools)
            filtered = [
                tool for tool in all_tools
                if not needle
                or needle in tool.name.casefold()
                or needle in (tool.description or "").casefold()
            ]
            emit_schema = include_schema or (bool(needle) and len(filtered) <= 5)
            items = []
            for tool in filtered:
                desc = (tool.description or "").strip()
                if not emit_schema and len(desc) > COMPACT_DESCRIPTION_CHARS:
                    desc = desc[:COMPACT_DESCRIPTION_CHARS - 1].rstrip() + "…"
                entry: dict[str, Any] = {"name": tool.name, "description": desc}
                if emit_schema:
                    entry["input_schema"] = tool.inputSchema
                items.append(entry)
            payload: dict[str, Any] = {
                "url": self.url,
                "total": len(all_tools),
                "matched": len(items),
                "schemas_included": emit_schema,
                "tools": items,
            }
            session_id = self._current_session_id()
            if session_id:
                payload["session_id"] = session_id
            if self._server_info:
                payload["server"] = self._server_info
            return payload

        return await self._run_with_reconnect("list_tools", _fetch)

    async def supports_tool(self, name: str) -> bool:
        target = (name or "").strip()
        if not target:
            return False
        cached = self._tool_names_cache
        if cached is not None:
            return target in cached

        async def _fetch_names(session: ClientSession) -> bool:
            if self._tool_names_cache is not None:
                return target in self._tool_names_cache
            names: set[str] = set()
            cursor: str | None = None
            for _ in range(MAX_LIST_PAGES):
                page = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
                for tool in page.tools:
                    names.add(tool.name)
                cursor = page.nextCursor
                if not cursor:
                    break
            self._tool_names_cache = frozenset(names)
            return target in self._tool_names_cache

        return await self._run_with_reconnect(f"supports_tool({target})", _fetch_names)

    async def list_resources(self) -> dict[str, Any]:
        async def _fetch(session: ClientSession) -> dict[str, Any]:
            resources_out = []
            templates_out = []

            try:
                cursor: str | None = None
                for _ in range(MAX_LIST_PAGES):
                    page = await session.list_resources(cursor=cursor) if cursor else await session.list_resources()
                    for res in page.resources:
                        entry: dict[str, Any] = {"uri": str(res.uri), "name": res.name}
                        if res.description:
                            entry["description"] = res.description
                        if res.mimeType:
                            entry["mime_type"] = res.mimeType
                        resources_out.append(entry)
                    cursor = page.nextCursor
                    if not cursor:
                        break
            except McpError as exc:
                if _is_recoverable_transport_error(exc):
                    raise

            try:
                cursor = None
                for _ in range(MAX_LIST_PAGES):
                    page = (
                        await session.list_resource_templates(cursor=cursor)
                        if cursor
                        else await session.list_resource_templates()
                    )
                    for tpl in page.resourceTemplates:
                        entry = {"uri_template": tpl.uriTemplate, "name": tpl.name}
                        if tpl.description:
                            entry["description"] = tpl.description
                        if tpl.mimeType:
                            entry["mime_type"] = tpl.mimeType
                        templates_out.append(entry)
                    cursor = page.nextCursor
                    if not cursor:
                        break
            except McpError as exc:
                if _is_recoverable_transport_error(exc):
                    raise

            payload: dict[str, Any] = {
                "url": self.url,
                "resources": resources_out,
                "templates": templates_out,
            }
            session_id = self._current_session_id()
            if session_id:
                payload["session_id"] = session_id
            return payload

        return await self._run_with_reconnect("list_resources", _fetch)

    async def read_resource(self, uri: str, *, include_binary: bool = False) -> dict[str, Any]:
        cleaned = uri.strip()
        if not cleaned:
            raise UnityBridgeError("Укажите URI ресурса Unity MCP.")
        try:
            parsed_uri = AnyUrl(cleaned)
        except Exception as exc:
            raise UnityBridgeError(f"Некорректный URI ресурса Unity MCP: {cleaned}") from exc

        async def _fetch(session: ClientSession) -> dict[str, Any]:
            result = await session.read_resource(parsed_uri)
            return {
                "url": self.url,
                "uri": cleaned,
                "contents": [
                    _serialize_resource_contents(item, include_binary=include_binary)
                    for item in result.contents
                ],
            }

        return await self._run_read_with_reconnect(f"read_resource({cleaned})", _fetch)

    async def read_resources(
        self,
        uris: list[str] | tuple[str, ...],
        *,
        include_binary: bool = False,
        max_concurrency: int = DEFAULT_READ_CONCURRENCY,
        stop_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        if not isinstance(uris, (list, tuple)):
            raise UnityBridgeError("uris должен быть списком или кортежем строк.")
        if not isinstance(max_concurrency, int) or isinstance(max_concurrency, bool) or not 1 <= max_concurrency <= MAX_READ_CONCURRENCY:
            raise UnityBridgeError(f"max_concurrency должен быть от 1 до {MAX_READ_CONCURRENCY}.")
        if not uris:
            return []

        cleaned_uris: list[str] = []
        for item in uris:
            if not isinstance(item, str) or not item.strip():
                if stop_on_error:
                    raise UnityBridgeError("Укажите URI ресурса Unity MCP.")
                cleaned_uris.append("")
            else:
                cleaned_uris.append(item.strip())

        limit = min(max_concurrency, self.max_read_concurrency)
        batch_sem = asyncio.Semaphore(limit)

        async def _read_one(cleaned: str) -> dict[str, Any]:
            if not cleaned:
                raise UnityBridgeError("Укажите URI ресурса Unity MCP.")
            async with batch_sem:
                return await self.read_resource(cleaned, include_binary=include_binary)

        raw_outcomes = await asyncio.gather(
            *(_read_one(u) for u in cleaned_uris),
            return_exceptions=True,
        )
        results: list[dict[str, Any]] = []
        for cleaned, outcome in zip(cleaned_uris, raw_outcomes):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, BaseException):
                if stop_on_error:
                    if isinstance(outcome, UnityBridgeError):
                        raise outcome
                    raise UnityBridgeError(_format_error(self.url, f"read_resource({cleaned})", outcome)) from outcome
                results.append({"uri": cleaned, "ok": False, "error": str(outcome)})
            else:
                results.append({"uri": cleaned, "ok": True, "result": outcome})
        return results

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout: float = DEFAULT_CALL_TIMEOUT,
        include_binary: bool = False,
    ) -> dict[str, Any]:
        tool_name = name.strip()
        if not tool_name:
            raise UnityBridgeError("Укажите имя инструмента Unity MCP.")
        call_timeout = float(timeout)
        if not 1.0 <= call_timeout <= MAX_CALL_TIMEOUT:
            raise UnityBridgeError(f"Таймаут должен быть от 1 до {int(MAX_CALL_TIMEOUT)} секунд.")
        call_args = arguments if arguments is not None else {}

        async def _invoke(session: ClientSession) -> dict[str, Any]:
            result = await session.call_tool(
                tool_name,
                call_args,
                read_timeout_seconds=timedelta(seconds=call_timeout),
            )
            blocks = [
                _serialize_content_block(block, include_binary=include_binary)
                for block in result.content
            ]
            structured: dict[str, Any] | None = None
            structured_truncated = False
            if result.structuredContent is not None:
                structured, structured_truncated = _serialize_structured(result.structuredContent)

            if result.isError:
                text_parts = [b["text"] for b in blocks if b.get("type") == "text" and b.get("text")]
                if text_parts:
                    detail = "\n".join(text_parts)
                elif structured is not None:
                    detail = json.dumps(structured, ensure_ascii=False)
                else:
                    detail = "upstream tool returned isError=True"
                raise UnityBridgeError(f"Unity MCP tool '{tool_name}' failed: {detail}")

            payload: dict[str, Any] = {
                "tool": tool_name,
                "content": blocks,
            }
            if structured is not None:
                payload["structured_content"] = structured
                if structured_truncated:
                    payload["structured_truncated"] = True
            session_id = self._current_session_id()
            if session_id:
                payload["session_id"] = session_id
            return payload

        return await self._run_with_reconnect(f"call_tool({tool_name})", _invoke)

    async def close(self) -> None:
        if self._lock is None or self._loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return
        if running is not self._loop:
            return
        async with self._lock:
            await self._disconnect_locked()
