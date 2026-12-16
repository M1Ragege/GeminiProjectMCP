"""OAuth for the Gemini Developer Mode HTTP transport."""

import asyncio
from dataclasses import dataclass
from html import escape
import json
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.parse import urlencode, urlsplit, urlunsplit

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
    RefreshToken, RegistrationError, TokenError,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
import uvicorn

from oauth_state import ClientRegistration, Grant, WindowsOAuthState
from session_policy import REMOTE_READ_ONLY_SCOPE


SCOPE = "project:files"
SUPPORTED_SCOPES = (SCOPE, REMOTE_READ_ONLY_SCOPE)
ACCESS_SECONDS = 15 * 60
ACCESS_GRACE_SECONDS = 30
SESSION_SECONDS = 8 * 60 * 60
PERSISTENT_SESSION_SECONDS = 30 * 24 * 60 * 60
PAIR_SECONDS = 10 * 60
GOOGLE_CALLBACKS = {
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
}
FORM_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


def gemini_redirect(redirect):
    url = urlsplit(str(redirect))
    return (
        url.scheme == "https" and url.netloc in GOOGLE_CALLBACKS and not url.fragment
        and re.fullmatch(r"/[ar]/[A-Za-z0-9_.%-]+", url.path) is not None
    )


def _same_secret(expected: str, supplied: str) -> bool:
    return isinstance(supplied, str) and secrets.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    )


def _remote_scopes_match(access_scopes, refresh_scopes) -> bool:
    if REMOTE_READ_ONLY_SCOPE not in access_scopes and REMOTE_READ_ONLY_SCOPE not in refresh_scopes:
        return True
    return access_scopes == refresh_scopes == [REMOTE_READ_ONLY_SCOPE]


def _sdk_access_token(access: AccessToken) -> AccessToken | None:
    if REMOTE_READ_ONLY_SCOPE not in access.scopes:
        return access
    if access.scopes != [REMOTE_READ_ONLY_SCOPE]:
        return None
    # The SDK still requires the base resource scope for /mcp. Supply it only
    # in the per-request auth result; never issue or persist it for this grant.
    return access.model_copy(update={"scopes": [SCOPE, REMOTE_READ_ONLY_SCOPE]})


@dataclass(frozen=True)
class PairRequest:
    client: OAuthClientInformationFull
    params: AuthorizationParams
    expires: float


@dataclass(frozen=True)
class PendingAuthorization:
    code: AuthorizationCode
    deadline: float


@dataclass(frozen=True)
class GraceAccessToken:
    access: AccessToken
    refresh_token: str
    deadline: float


class HttpAudit:
    """Log status and request type without OAuth credentials or tool payloads."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        seen_status = None
        error_code = ""
        path_display = path if path in {"/authorize", "/pair", "/token", "/register", "/mcp", "/revoke"} else (
            "metadata" if path.startswith("/.well-known/") else "other"
        )
        auth = any(key == b"authorization" for key, _ in scope.get("headers", ()))

        async def log_response(message):
            nonlocal seen_status, error_code
            if message["type"] == "http.response.start":
                seen_status = message["status"]
            elif (message["type"] == "http.response.body" and seen_status and seen_status >= 400
                  and not message.get("more_body") and path_display != "other"):
                try:
                    error = json.loads(message.get("body", b"")).get("error", "")
                    if isinstance(error, str) and re.fullmatch(r"[a-z_]{1,40}", error):
                        error_code = f" {error}"
                except (ValueError, AttributeError, UnicodeError):
                    pass
            await send(message)

        await self.app(scope, receive, log_response)
        print(f"HTTP {scope['method']} {path_display} {seen_status} auth={auth}{error_code}",
              file=sys.stderr, flush=True)


class GeminiAuthorization:
    def __init__(self, resource_url: str, state_path: Path | None = None):
        url = urlsplit(resource_url)
        if (url.scheme != "https" or not url.hostname or url.username or url.password or
                url.path != "/mcp" or url.query or url.fragment):
            raise ValueError("Укажите публичный HTTPS-адрес, оканчивающийся на /mcp.")
        self.origin = f"https://{url.netloc}"
        self.host = url.hostname
        self.resource_url = resource_url
        self.pairing_code = secrets.token_urlsafe(18)
        self.pending: dict[str, PairRequest] = {}
        self.authorizations: dict[str, PendingAuthorization] = {}
        self.grants: list[Grant] = []
        self._grace_tokens: list[GraceAccessToken] = []
        self._refresh_lock_loop: asyncio.AbstractEventLoop | None = None
        self._refresh_lock: asyncio.Lock | None = None
        self.state = WindowsOAuthState(state_path, resource_url) if state_path is not None else None
        grants = self.state.load() if self.state is not None else []
        registrations = self.state.load_registrations() if self.state is not None else {}
        now = time.time()
        self.registrations = {
            key: entry for key, entry in registrations.items() if entry.registered_at >= now - PAIR_SECONDS
        }
        for grant in grants:
            client_id = grant.client.client_id
            if (not client_id or grant.access.client_id != client_id or
                    grant.refresh.client_id != client_id or grant.access.resource != self.resource_url):
                raise ValueError("Сохранённая OAuth-привязка относится к другому серверу.")
            if (grant.refresh.expires_at >= now
                    and _remote_scopes_match(grant.access.scopes, grant.refresh.scopes)):
                self.grants.append(grant)

    def print_pairing_code(self):
        print(f"One-time pairing code: {self.pairing_code}", file=sys.stderr, flush=True)

    def settings(self, port):
        return {
            "auth_server_provider": self,
            "auth": AuthSettings(
                issuer_url=self.origin,
                resource_server_url=self.resource_url,
                validate_token_resource=True,
                client_registration_options=ClientRegistrationOptions(
                    enabled=True, valid_scopes=list(SUPPORTED_SCOPES), default_scopes=[SCOPE],
                ),
                revocation_options=RevocationOptions(enabled=True),
                required_scopes=[SCOPE],
            ),
            "host": "127.0.0.1",
            "port": port,
            "json_response": True,
            "stateless_http": True,
            "max_request_body_size": 3 * 1024 * 1024,
            "transport_security": TransportSecuritySettings(
                allowed_hosts=[self.host, urlsplit(self.origin).netloc,
                               f"127.0.0.1:{port}", f"localhost:{port}"],
                allowed_origins=[self.origin, "https://gemini.google.com"],
            ),
        }

    async def register_client(self, client_info):
        if (not client_info.client_id or not client_info.redirect_uris or
                not all(map(gemini_redirect, client_info.redirect_uris))):
            raise RegistrationError("invalid_redirect_uri", "Use a Gemini OAuth callback.")
        now = time.monotonic()
        wall_time = time.time()
        active_clients = {
            grant.client.client_id for grant in self.grants
            if max(grant.access.expires_at, grant.refresh.expires_at) >= wall_time
        }
        active_clients.update(pair.client.client_id for pair in self.pending.values() if pair.expires >= now)
        active_clients.update(auth.code.client_id for auth in self.authorizations.values() if auth.deadline >= now)
        registrations = {
            key: entry for key, entry in self.registrations.items()
            if key in active_clients or entry.registered_at >= wall_time - PAIR_SECONDS
        }
        if len(registrations.keys() - active_clients) >= 64:
            raise RegistrationError("invalid_client_metadata", "Too many pending registrations.")
        registrations[client_info.client_id] = ClientRegistration(client=client_info, registered_at=wall_time)
        if self.state is not None:
            self.state.save_registrations(registrations)
        self.registrations = registrations

    async def get_client(self, client_id):
        registration = self.registrations.get(client_id)
        if registration is not None:
            return registration.client
        return next((grant.client for grant in self.grants if grant.client.client_id == client_id), None)

    async def authorize(self, client, params):
        if not gemini_redirect(params.redirect_uri):
            raise AuthorizeError("invalid_request", "Use a Gemini OAuth callback.")
        if params.resource not in (None, self.resource_url):
            raise AuthorizeError("invalid_request", "Incorrect MCP resource.")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request", "OAuth PKCE S256 is required.")
        if any(scope not in SUPPORTED_SCOPES for scope in (params.scopes or ())):
            raise AuthorizeError("invalid_scope", "Unsupported Project Files scope.")
        now = time.monotonic()
        self.pending = {key: value for key, value in self.pending.items() if value.expires >= now}
        if len(self.pending) >= 64:
            raise AuthorizeError("temporarily_unavailable", "Too many pending requests.")
        ticket = secrets.token_urlsafe(24)
        self.pending[ticket] = PairRequest(client, params, now + PAIR_SECONDS)
        return f"{self.origin}/pair?{urlencode({'request': ticket})}"

    async def pair(self, request: Request):
        ticket = request.query_params.get("request", "") if request.method == "GET" else ""
        if request.method == "POST":
            size = request.headers.get("content-length", "")
            if not size.isdecimal() or not 0 < int(size) <= 2048:
                return HTMLResponse("Invalid request size.", 400, headers=FORM_HEADERS)
            form = await request.form()
            ticket = str(form.get("request", ""))
        pending = self.pending.get(ticket)
        now = time.monotonic()
        if pending is None or pending.expires < now:
            return HTMLResponse("Pairing request expired.", 400, headers=FORM_HEADERS)
        params = pending.params
        callback = urlsplit(str(params.redirect_uri))
        requested_read_only = REMOTE_READ_ONLY_SCOPE in (params.scopes or ())
        if request.method == "GET":
            policy_control = (
                '<p>Запрошен доступ только для чтения.</p>'
                if requested_read_only else
                '<label><input name="read_only" type="checkbox" value="1"> Только чтение файлов, '
                'без правок и действий редакторов</label>'
            )
            return HTMLResponse(
                '<!doctype html><html lang="ru"><meta charset="utf-8"><title>Project Files MCP</title>'
                '<h1>Подключение Gemini</h1><p>Введите одноразовый код из окна запуска MCP.</p>'
                '<form method="post" action="/pair">'
                f'<input name="request" type="hidden" value="{escape(ticket)}">'
                '<label>Код <input name="code" type="password" required autocomplete="off"></label>'
                f'{policy_control}'
                '<button type="submit">Подключить</button></form></html>', headers=FORM_HEADERS,
            )
        supplied = str(form.get("code", "")).strip()
        if not _same_secret(self.pairing_code, supplied):
            return HTMLResponse("Неверный одноразовый код. Вернитесь назад.", 403, headers=FORM_HEADERS)

        del self.pending[ticket]
        code = secrets.token_urlsafe(32)
        restricted = requested_read_only or form.get("read_only") == "1"
        scopes = [REMOTE_READ_ONLY_SCOPE] if restricted else [SCOPE]
        authorization = AuthorizationCode(
            code=code, scopes=scopes, expires_at=time.time() + 90,
            client_id=pending.client.client_id, code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri, resource=self.resource_url,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
        )
        self.authorizations = {key: auth for key, auth in self.authorizations.items() if auth.deadline >= now}
        self.authorizations[code] = PendingAuthorization(authorization, now + 90)
        self.pairing_code = secrets.token_urlsafe(18)
        self.print_pairing_code()
        reply = {"code": code}
        if params.state is not None:
            reply["state"] = params.state
        query = f"{callback.query}&{urlencode(reply)}" if callback.query else urlencode(reply)
        continuation = escape(urlunsplit(callback._replace(query=query)))
        return HTMLResponse(
            '<!doctype html><html lang="ru"><meta charset="utf-8"><title>Подключение Gemini</title>'
            '<h1>Код принят</h1><p>Нажмите ссылку, чтобы завершить привязку.</p>'
            f'<p><a href="{continuation}">Продолжить в Gemini</a></p></html>', headers=FORM_HEADERS,
        )

    async def load_authorization_code(self, client, authorization_code):
        authorization = self.authorizations.get(authorization_code)
        if (authorization and authorization.code.client_id == client.client_id
                and authorization.deadline >= time.monotonic()
                and authorization.code.expires_at >= time.time()):
            return authorization.code
        return None

    async def exchange_authorization_code(self, client, authorization_code):
        authorization_code = await self.load_authorization_code(client, authorization_code.code)
        if authorization_code is None:
            raise TokenError("invalid_grant", "Expired or used authorization code.")
        lifetime = PERSISTENT_SESSION_SECONDS if self.state is not None else SESSION_SECONDS
        refresh = RefreshToken(token=secrets.token_urlsafe(32), client_id=client.client_id,
                               scopes=authorization_code.scopes, expires_at=int(time.time()) + lifetime)
        result = self.issue_access(client, refresh, authorization_code.scopes)
        del self.authorizations[authorization_code.code]
        return result

    def _get_refresh_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._refresh_lock is None or self._refresh_lock_loop is not loop:
            self._refresh_lock_loop = loop
            self._refresh_lock = asyncio.Lock()
        return self._refresh_lock

    def _prune_grace_tokens(self, *, wall_now: float | None = None, mono_now: float | None = None) -> None:
        if not self._grace_tokens:
            return
        w_now = time.time() if wall_now is None else wall_now
        m_now = time.monotonic() if mono_now is None else mono_now
        self._grace_tokens = [
            entry for entry in self._grace_tokens
            if entry.deadline >= m_now and entry.access.expires_at >= w_now
        ][-32:]

    def issue_access(self, client, refresh, scopes):
        if not _remote_scopes_match(scopes, refresh.scopes):
            raise TokenError("invalid_scope", "Restricted grants require the read-only scope alone.")
        wall_now = time.time()
        mono_now = time.monotonic()
        self._prune_grace_tokens(wall_now=wall_now, mono_now=mono_now)
        replaced = [grant for grant in self.grants if _same_secret(grant.refresh.token, refresh.token)]
        restricted = REMOTE_READ_ONLY_SCOPE in refresh.scopes
        if any((REMOTE_READ_ONLY_SCOPE in grant.refresh.scopes) != restricted for grant in replaced):
            raise TokenError("invalid_scope", "An existing grant cannot change its access policy.")
        for old_grant in replaced:
            if old_grant.access.expires_at >= wall_now:
                self._grace_tokens.append(
                    GraceAccessToken(
                        access=old_grant.access,
                        refresh_token=old_grant.refresh.token,
                        deadline=mono_now + ACCESS_GRACE_SECONDS,
                    )
                )
        if len(self._grace_tokens) > 32:
            self._grace_tokens = self._grace_tokens[-32:]
        access = AccessToken(token=secrets.token_urlsafe(32), client_id=client.client_id, scopes=scopes,
                             expires_at=int(wall_now) + ACCESS_SECONDS, resource=self.resource_url)
        # A client ID identifies the Gemini app and can be shared by several account links.
        grants = [grant for grant in self.grants if not _same_secret(grant.refresh.token, refresh.token)]
        self.save_grants([*grants, Grant(client=client, access=access, refresh=refresh)])
        return OAuthToken(access_token=access.token, expires_in=ACCESS_SECONDS,
                          refresh_token=refresh.token, scope=" ".join(scopes))

    async def load_refresh_token(self, client, refresh_token):
        now = time.time()
        for grant in self.grants:
            value = grant.refresh
            if (value.client_id == client.client_id and value.expires_at >= now
                    and _same_secret(value.token, refresh_token)):
                return value
        return None

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        async with self._get_refresh_lock():
            refresh_token = await self.load_refresh_token(client, refresh_token.token)
            if refresh_token is None:
                raise TokenError("invalid_grant", "Expired or revoked refresh token.")
            granted = scopes or refresh_token.scopes
            if not set(granted).issubset(refresh_token.scopes):
                raise TokenError("invalid_scope", "Invalid scope.")
            if self.state is not None:
                refresh_token = refresh_token.model_copy(
                    update={"expires_at": int(time.time()) + PERSISTENT_SESSION_SECONDS}
                )
            return self.issue_access(client, refresh_token, granted)

    async def load_access_token(self, token):
        from codex_relay import local_request
        from session_policy import is_local_read_only_bearer, verify_local_read_only_bearer
        if is_local_read_only_bearer(token):
            if not local_request.get():
                return None
            session_id = verify_local_read_only_bearer(self.local_secret, token)
            if session_id is None:
                return None
            return AccessToken(token=token, client_id=session_id, scopes=[SCOPE],
                               resource=self.resource_url)
        if local_request.get() and _same_secret(self.local_secret, token):
            return AccessToken(token=token, client_id="codex-local", scopes=[SCOPE],
                               resource=self.resource_url)
        wall_now = time.time()
        for grant in self.grants:
            if grant.access.expires_at >= wall_now and _same_secret(grant.access.token, token):
                return _sdk_access_token(grant.access)
        mono_now = time.monotonic()
        self._prune_grace_tokens(wall_now=wall_now, mono_now=mono_now)
        for entry in self._grace_tokens:
            if entry.deadline >= mono_now and entry.access.expires_at >= wall_now and _same_secret(entry.access.token, token):
                return _sdk_access_token(entry.access)
        return None

    async def revoke_token(self, token):
        revoked_refresh: str | None = None
        for grant in self.grants:
            if grant.client.client_id == token.client_id and (
                _same_secret(grant.access.token, token.token) or _same_secret(grant.refresh.token, token.token)
            ):
                revoked_refresh = grant.refresh.token
                self.save_grants([other for other in self.grants if other is not grant])
                break
        if revoked_refresh is None:
            for entry in self._grace_tokens:
                if entry.access.client_id == token.client_id and _same_secret(entry.access.token, token.token):
                    revoked_refresh = entry.refresh_token
                    self.save_grants([
                        grant for grant in self.grants
                        if not _same_secret(grant.refresh.token, revoked_refresh)
                    ])
                    break
        if revoked_refresh is not None:
            self._grace_tokens = [
                entry for entry in self._grace_tokens
                if not _same_secret(entry.refresh_token, revoked_refresh)
            ]

    def save_grants(self, grants):
        now = time.time()
        grants = [grant for grant in grants if max(grant.access.expires_at, grant.refresh.expires_at) >= now]
        if self.state is not None:
            self.state.save(grants)
        self.grants = grants

    async def resource_metadata(self, _request: Request):
        return JSONResponse({
            "resource": self.resource_url,
            "authorization_servers": [self.origin + "/"],
            "scopes_supported": list(SUPPORTED_SCOPES),
            "bearer_methods_supported": ["header"],
        })

    def app(self, server):
        server.custom_route("/pair", methods=["GET", "POST"])(self.pair)
        server.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])(
            self.resource_metadata
        )
        return TrustedHostMiddleware(server.streamable_http_app(),
                                     allowed_hosts=[self.host, "localhost", "127.0.0.1"])

    def run(self, server, port, *, audit=False):
        app = self.app(server)
        if self.state and (self.state.path.parent / "codex-enabled").is_file():
            from codex_relay import serve
            return serve(HttpAudit(app) if audit else app, self, port)
        uvicorn.run(HttpAudit(app) if audit else app,
                    host="127.0.0.1", port=port, access_log=False)
