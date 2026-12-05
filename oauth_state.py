"""Persist OAuth grants and client registrations under the current Windows user."""

import hashlib
import os
from pathlib import Path
import tempfile

from mcp.server.auth.provider import AccessToken, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import BaseModel, TypeAdapter


class Grant(BaseModel):
    client: OAuthClientInformationFull
    access: AccessToken
    refresh: RefreshToken


class ClientRegistration(BaseModel):
    client: OAuthClientInformationFull
    registered_at: float


GRANTS = TypeAdapter(list[Grant] | Grant)
REGISTRATIONS = TypeAdapter(dict[str, ClientRegistration])


class WindowsOAuthState:
    def __init__(self, path: Path, resource_url: str):
        if os.name != "nt":
            raise ValueError("OAuth state storage requires Windows DPAPI.")
        import pywintypes
        import win32crypt

        self.path = path.resolve()
        self.registrations_path = self.path.with_name(self.path.name + ".registrations")
        self.entropy = hashlib.sha256(resource_url.encode("utf-8")).digest()
        self.crypto = win32crypt
        self.crypto_error = pywintypes.error

    def load(self) -> list[Grant]:
        state = self._load(self.path, GRANTS)
        return [state] if isinstance(state, Grant) else state or []

    def load_registrations(self) -> dict[str, ClientRegistration]:
        return self._load(self.registrations_path, REGISTRATIONS) or {}

    def _load(self, path, schema):
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            _, plaintext = self.crypto.CryptUnprotectData(data, self.entropy, None, None, 1)
            return schema.validate_json(plaintext) if plaintext else None
        except (self.crypto_error, ValueError) as error:
            raise ValueError("Не удалось открыть OAuth-состояние. Проверьте URL и пользователя Windows.") from error

    def save(self, grants: list[Grant]) -> None:
        self._save(self.path, GRANTS.dump_json(grants))

    def save_registrations(self, registrations: dict[str, ClientRegistration]) -> None:
        self._save(self.registrations_path, REGISTRATIONS.dump_json(registrations))

    def _save(self, path, plaintext):
        data = self.crypto.CryptProtectData(
            plaintext, "Gemini Project Files OAuth", self.entropy, None, None, 1
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        staging = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                staging = Path(file.name)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(staging, path)
        finally:
            if staging is not None:
                staging.unlink(missing_ok=True)
