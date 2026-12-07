"""Scoped filesystem operations for a local project."""

import atexit
import codecs
from collections import OrderedDict, deque
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import difflib
import fnmatch
import hashlib
from itertools import islice
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import time

from code_nav import detect_language, extract_outline, resolve_symbol


FILE_LIMIT = 8 * 1024 * 1024
SEARCH_SINGLE_FILE_LIMIT = 32 * 1024 * 1024
SEARCH_STREAM_FILE_LIMIT = 512 * 1024 * 1024
SEARCH_STREAM_CHUNK_BYTES = 1024 * 1024
READ_LIMIT = 64_000
PREVIEW_LIMIT = 192_000
MAX_EDIT_LINES = 2_000
INVENTORY_LIMIT = 20_000
SEARCH_SCAN_LIMIT = 200_000
SEARCH_FILE_LIMIT = 20_000
SEARCH_MATCH_LIMIT = 100
SEARCH_BYTE_LIMIT = 256 * 1024 * 1024
SEARCH_TIER2_FOLLOWUP_BYTES = 24 * 1024 * 1024
SEARCH_TIER3_FOLLOWUP_BYTES = 4 * 1024 * 1024
SEARCH_WORKERS = 6
SEARCH_BATCH_SIZE = 48
BINARY_PROBE_BYTES = 8_192
SEARCH_SINGLE_READ_THRESHOLD = 128 * 1024
SEARCH_CACHE_MAX_FILE_BYTES = 256 * 1024
SEARCH_CACHE_MAX_TOTAL_BYTES = 32 * 1024 * 1024
SEARCH_CACHE_MIN_AGE_NS = 1_000_000_000
OUTLINE_CACHE_MAX_ENTRIES = 128
DIR_CACHE_TTL_SECONDS = 30.0
DIR_CACHE_MAX_DIRS = 8_000
DIR_CACHE_MIN_AGE_NS = 1_000_000_000
NEWLINE = re.compile(r"\r\n|\n|\r")
EXACT_NEWLINE = r"(?:\r\n|(?<!\r)\n|\r(?!\n))"
DEVICE_NAME = re.compile(r"(?i)^(CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])$")
SKIP_SEARCH = {
    ".git", ".next", ".venv", "__pycache__", "node_modules", "vendor",
    "library", "temp", "obj", "logs", "usersettings", "builds",
}
BINARY_SEARCH_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".tga",
    ".tif", ".tiff", ".psd", ".psb", ".exr", ".hdr", ".dds", ".ktx", ".ktx2",
    ".fbx", ".blend", ".3ds", ".dae", ".glb", ".mesh", ".max", ".mb",
    ".mp3", ".wav", ".ogg", ".flac", ".aac", ".m4a", ".aif", ".aiff",
    ".mp4", ".mov", ".avi", ".webm", ".mkv", ".wmv",
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    ".dll", ".exe", ".pdb", ".so", ".dylib", ".a", ".lib", ".o",
    ".zip", ".7z", ".rar", ".gz", ".bz2", ".xz", ".tar", ".unitypackage",
    ".apk", ".aab", ".ipa", ".pdf", ".sqlite", ".sqlite3", ".db", ".bin",
    ".pyc", ".pyo", ".class", ".jar", ".wasm", ".nupkg", ".whl", ".dpapi",
    ".pak", ".bundle", ".resource", ".ress", ".lighting", ".cubemap", ".rendertexture",
    ".npz", ".npy", ".safetensors", ".onnx", ".pt", ".pth", ".ckpt",
})
SEARCH_TIER1_CODE_EXTENSIONS = frozenset({
    ".cs", ".py", ".pyw", ".shader", ".hlsl", ".cginc", ".compute", ".glsl",
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".lua", ".rb", ".php",
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".go", ".rs", ".java",
    ".kt", ".kts", ".swift", ".scala", ".dart", ".sql", ".sh", ".bash", ".zsh",
    ".ps1", ".psm1", ".psd1", ".bat", ".cmd", ".asmdef", ".asmref", ".jslib",
})
SEARCH_TIER2_EXTENSIONS = frozenset({
    ".prefab", ".unity", ".asset", ".controller", ".overridecontroller",
    ".playable", ".uxml", ".uss", ".terrainlayer", ".physicmaterial",
    ".physicsmaterial2d", ".mixer", ".guiskin", ".fontsettings", ".preset",
    ".spriteatlas", ".spriteatlasv2",
})
SEARCH_TIER3_HEAVY_EXTENSIONS = frozenset({
    ".anim", ".gltf", ".obj", ".mtl", ".ply",
})
SEARCH_TIER3_EXTENSIONS = frozenset({
    ".meta", ".mat", ".mask", ".buildreport", ".csproj", ".sln", ".lock",
}) | SEARCH_TIER3_HEAVY_EXTENSIONS
SEARCH_SINGLE_READ_EXTENSIONS = (
    SEARCH_TIER1_CODE_EXTENSIONS
    | SEARCH_TIER2_EXTENSIONS
    | frozenset({
        ".txt", ".md", ".markdown", ".json", ".jsonc", ".yaml", ".yml",
        ".xml", ".html", ".htm", ".css", ".scss", ".less", ".ini", ".cfg",
        ".conf", ".toml", ".csv", ".tsv", ".meta", ".mat", ".csproj", ".sln",
        ".props", ".targets", ".gitignore", ".editorconfig", ".rst", ".tex", ".log",
    })
)

_SEARCH_POOL_LOCK = threading.Lock()
_SEARCH_POOL: ThreadPoolExecutor | None = None
_SEARCH_POOL_WORKERS = 0


def _get_search_executor(workers: int) -> ThreadPoolExecutor | None:
    global _SEARCH_POOL, _SEARCH_POOL_WORKERS
    if workers <= 1:
        return None
    with _SEARCH_POOL_LOCK:
        if _SEARCH_POOL is None or _SEARCH_POOL_WORKERS != workers:
            old_pool = _SEARCH_POOL
            _SEARCH_POOL = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mcp-search")
            _SEARCH_POOL_WORKERS = workers
            if old_pool is not None:
                old_pool.shutdown(wait=False)
        return _SEARCH_POOL


def _shutdown_search_executor() -> None:
    global _SEARCH_POOL, _SEARCH_POOL_WORKERS
    with _SEARCH_POOL_LOCK:
        pool = _SEARCH_POOL
        _SEARCH_POOL = None
        _SEARCH_POOL_WORKERS = 0
    if pool is not None:
        pool.shutdown(wait=False)


atexit.register(_shutdown_search_executor)

SENSITIVE_ROOT_DIRS = frozenset({
    "$recycle.bin", "system volume information", "recovery", "perflogs",
    "msocache", "config.msi", "windows",
})

SENSITIVE_DIR_NAMES = frozenset({
    ".git", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".pki",
    "credentials", "vault", "protect", "crypto", "systemcertificates",
    "keychains", "wallet", "wallets", "electrum", "exodus", "metamask",
    "1password", "bitwarden", "keepass", "keepassxc", "winsxs",
})

SENSITIVE_PATH_SEQUENCES = (
    ("google", "chrome", "user data"),
    ("microsoft", "edge", "user data"),
    ("bravesoftware", "brave-browser", "user data"),
    ("opera software",),
    ("mozilla", "firefox", "profiles"),
    ("vivaldi", "user data"),
    ("yandex", "yandexbrowser", "user data"),
    ("tor browser",),
    ("telegram desktop", "tdata"),
    ("discord", "local storage"),
    ("appdata", "local", "geminiprojectmcp"),
    ("appdata", "roaming", "microsoft", "credentials"),
    ("appdata", "roaming", "microsoft", "protect"),
    ("appdata", "local", "microsoft", "credentials"),
    ("appdata", "local", "microsoft", "vault"),
    ("programdata", "microsoft", "crypto"),
    ("programdata", "microsoft", "protect"),
    ("programdata", "microsoft", "vault"),
)

SENSITIVE_FILE_NAMES = frozenset({
    "login data", "login data for account", "cookies", "local state",
    "web data", "key4.db", "logins.json", "cert9.db",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    "authorized_keys", "netrc", ".netrc", "_netrc", ".npmrc", ".pypirc",
    "credentials.json", "auth.json", "ntuser.dat", "sam", "shadow",
})

SENSITIVE_FILE_EXTENSIONS = frozenset({
    ".dpapi", ".key", ".pem", ".pfx", ".p12", ".jks", ".keystore",
    ".kdbx", ".kdb", ".ppk", ".ovpn",
})

SENSITIVE_ENV_ALLOWED = frozenset({
    ".env.example", ".env.sample", ".env.template", ".env.dist",
})


def is_sensitive_directory(path) -> bool:
    """Return True if a directory path touches OS internals, credentials, or browser profiles."""
    parts = tuple(part.casefold() for part in Path(path).parts if part and part not in ("/", "\\"))
    if not parts:
        return True
    # Drop drive anchor like 'c:\'
    clean = tuple(part.rstrip("\\/") for part in parts if not re.fullmatch(r"[a-z]:\\?", part))
    if not clean:
        return True
    if clean[0] in SENSITIVE_ROOT_DIRS:
        return True
    for segment in clean:
        if segment in SENSITIVE_DIR_NAMES:
            return True
    n = len(clean)
    for seq in SENSITIVE_PATH_SEQUENCES:
        m = len(seq)
        if m <= n:
            for i in range(n - m + 1):
                if clean[i:i + m] == seq:
                    return True
    return False


def is_sensitive_file_name(name: str) -> bool:
    """Return True if a filename looks like a key, token store, or browser credential database."""
    folded = name.strip().casefold()
    if not folded:
        return False
    if folded in SENSITIVE_FILE_NAMES:
        return True
    if folded == ".env" or (folded.startswith(".env.") and folded not in SENSITIVE_ENV_ALLOWED):
        return True
    if folded.startswith(("client_secret", "service_account")) and folded.endswith(".json"):
        return True
    _, ext = os.path.splitext(folded)
    return ext in SENSITIVE_FILE_EXTENSIONS


class WorkspaceError(ValueError):
    pass


def is_link(info):
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT


@dataclass(frozen=True)
class FileVersion:
    path: Path
    raw: bytes
    info: os.stat_result

    @property
    def sha256(self):
        return hashlib.sha256(self.raw).hexdigest()

    @property
    def encoding(self):
        for marker, encoding in ((codecs.BOM_UTF8, "utf-8"),
                                 (codecs.BOM_UTF16_LE, "utf-16-le"),
                                 (codecs.BOM_UTF16_BE, "utf-16-be")):
            if self.raw.startswith(marker):
                return marker, encoding
        return b"", "utf-8"

    @property
    def text(self):
        marker, encoding = self.encoding
        try:
            result = self.raw[len(marker):].decode(encoding)
        except UnicodeDecodeError as exc:
            raise WorkspaceError("Файл должен быть в UTF-8 или UTF-16 с BOM.") from exc
        if "\x00" in result:
            raise WorkspaceError("Файл содержит нулевые байты.")
        return result


@dataclass(frozen=True)
class Edit:
    path: str
    before: FileVersion
    after: bytes
    diff: str


class Workspace:
    def __init__(self, root, *, filter_secrets: bool = False):
        self.root = Path(root).resolve(strict=True)
        root_info = self.root.stat()
        if not stat.S_ISDIR(root_info.st_mode):
            raise WorkspaceError("Выберите папку с файлами.")
        self.root_identity = (root_info.st_dev, root_info.st_ino)
        self.filter_secrets = bool(filter_secrets)
        self._search_cache_lock = threading.Lock()
        # Keyed by rel_name -> (st_mtime_ns, st_size, raw_or_none, raw_len).
        # Note: st_ctime_ns is intentionally omitted because on Windows DirEntry.stat()
        # reports creation time from WIN32_FIND_DATA while os.fstat() reports change time.
        self._search_cache: OrderedDict[str, tuple[int, int, bytes | None, int]] = OrderedDict()
        self._search_cache_bytes = 0
        self._outline_cache: OrderedDict[tuple[str, bool, bool], tuple[int, int, dict]] = OrderedDict()
        # Directory entry cache: rel_dir -> (expires_monotonic, tuple_of_entries)
        self._dir_cache: OrderedDict[str, tuple[float, tuple[tuple, ...]]] = OrderedDict()

    @staticmethod
    def _norm_cache_key(relative: str) -> str:
        key = relative.replace("\\", "/").strip("/")
        while key.startswith("./"):
            key = key[2:].lstrip("/")
        return key

    def _cache_get_search_raw(
        self,
        rel_name: str,
        mtime_ns: int,
        st_size: int,
    ) -> tuple[bool, bytes | None, int]:
        with self._search_cache_lock:
            entry = self._search_cache.get(rel_name)
            if entry is None:
                return False, None, 0
            c_mtime, c_size, c_raw, c_len = entry
            if c_mtime == mtime_ns and c_size == st_size:
                self._search_cache.move_to_end(rel_name)
                return True, c_raw, c_len
            return False, None, 0

    def _cache_put_search_raw(
        self,
        rel_name: str,
        mtime_ns: int,
        st_size: int,
        raw: bytes | None,
        raw_len: int,
    ) -> None:
        if SEARCH_CACHE_MAX_TOTAL_BYTES <= 0 or st_size > SEARCH_CACHE_MAX_FILE_BYTES:
            return
        if SEARCH_CACHE_MIN_AGE_NS > 0 and (time.time_ns() - mtime_ns) < SEARCH_CACHE_MIN_AGE_NS:
            return
        payload_bytes = len(raw) if raw is not None else 0
        with self._search_cache_lock:
            old = self._search_cache.pop(rel_name, None)
            if old is not None and old[2] is not None:
                self._search_cache_bytes -= len(old[2])
            self._search_cache[rel_name] = (mtime_ns, st_size, raw, raw_len)
            self._search_cache_bytes += payload_bytes
            while self._search_cache_bytes > SEARCH_CACHE_MAX_TOTAL_BYTES and len(self._search_cache) > 1:
                _, evicted = self._search_cache.popitem(last=False)
                if evicted[2] is not None:
                    self._search_cache_bytes -= len(evicted[2])

    def _cache_invalidate(self, *rel_paths: str) -> None:
        if not rel_paths:
            return
        with self._search_cache_lock:
            for rel in rel_paths:
                if not isinstance(rel, str):
                    continue
                key = self._norm_cache_key(rel)
                old = self._search_cache.pop(key, None)
                if old is not None and old[2] is not None:
                    self._search_cache_bytes -= len(old[2])
                for inc_f in (True, False):
                    for inc_n in (True, False):
                        self._outline_cache.pop((key, inc_f, inc_n), None)
                parent_dir = key.rsplit("/", 1)[0] if "/" in key else ""
                self._dir_cache.pop(parent_dir, None)
                self._dir_cache.pop(key, None)
                if key:
                    prefix = key + "/"
                    stale_dirs = [k for k in self._dir_cache if k.startswith(prefix)]
                    for k in stale_dirs:
                        self._dir_cache.pop(k, None)

    def _cache_get_dir(self, rel_dir: str, now: float) -> tuple[tuple, ...] | None:
        if DIR_CACHE_TTL_SECONDS <= 0 or DIR_CACHE_MAX_DIRS <= 0:
            return None
        with self._search_cache_lock:
            entry = self._dir_cache.get(rel_dir)
            if entry is None:
                return None
            expires_at, items = entry
            if now < expires_at:
                self._dir_cache.move_to_end(rel_dir)
                return items
            self._dir_cache.pop(rel_dir, None)
            return None

    def _cache_put_dir(
        self,
        rel_dir: str,
        folder_mtime_ns: int,
        items: tuple[tuple, ...],
        now: float,
        now_ns: int,
    ) -> None:
        if DIR_CACHE_TTL_SECONDS <= 0 or DIR_CACHE_MAX_DIRS <= 0:
            return
        if DIR_CACHE_MIN_AGE_NS > 0 and (now_ns - folder_mtime_ns) < DIR_CACHE_MIN_AGE_NS:
            return
        expires_at = now + DIR_CACHE_TTL_SECONDS
        with self._search_cache_lock:
            self._dir_cache.pop(rel_dir, None)
            self._dir_cache[rel_dir] = (expires_at, items)
            while len(self._dir_cache) > DIR_CACHE_MAX_DIRS:
                self._dir_cache.popitem(last=False)

    def _scan_dir_entries(
        self,
        folder: Path,
        folder_rel: str,
        folder_mtime_ns: int,
        now: float,
        now_ns: int,
        *,
        remaining_scan: int,
        deadline: float | None = None,
    ) -> tuple[tuple[tuple, ...], bool, bool]:
        """Return (entries_tuple, hit_scan_limit, hit_deadline) using TTL dir cache when valid."""
        cached = self._cache_get_dir(folder_rel, now)
        if cached is not None:
            if len(cached) > remaining_scan:
                return cached[:remaining_scan], True, False
            return cached, False, False

        items: list[tuple] = []
        hit_scan_limit = False
        hit_deadline = False
        count = 0
        with os.scandir(folder) as stream:
            for entry in stream:
                if count >= remaining_scan:
                    hit_scan_limit = True
                    break
                if deadline is not None and (count & 511) == 0 and time.monotonic() > deadline:
                    hit_deadline = True
                    break
                count += 1
                try:
                    name = entry.name
                    entry_folded = name.casefold()
                    if entry_folded == ".git" or entry.is_symlink():
                        items.append(("s",))
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if entry_folded in SKIP_SEARCH:
                            items.append(("s",))
                            continue
                        is_junc = getattr(entry, "is_junction", None)
                        if is_junc is not None and is_junc():
                            items.append(("s",))
                            continue
                        info = entry.stat(follow_symlinks=False)
                        if is_link(info) or not stat.S_ISDIR(info.st_mode):
                            items.append(("s",))
                            continue
                        entry_path = Path(entry.path)
                        if self.filter_secrets and is_sensitive_directory(entry_path):
                            items.append(("s",))
                            continue
                        rel_dir = f"{folder_rel}/{name}" if folder_rel else name
                        items.append(("d", entry_folded, name, entry_path, rel_dir, info.st_mtime_ns))
                        continue
                    if self.filter_secrets and is_sensitive_file_name(name):
                        items.append(("s",))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        items.append(("s",))
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if is_link(info) or not stat.S_ISREG(info.st_mode):
                        items.append(("s",))
                        continue
                    rel_name = f"{folder_rel}/{name}" if folder_rel else name
                    _, ext = os.path.splitext(entry_folded)
                    is_dev = bool(DEVICE_NAME.fullmatch(name.split(".", 1)[0].rstrip()))
                    nlink_ok = info.st_nlink in (0, 1)
                    items.append((
                        "f",
                        entry_folded,
                        name,
                        ext,
                        Path(entry.path),
                        rel_name,
                        info.st_size,
                        info.st_dev,
                        info.st_ino,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                        is_dev,
                        nlink_ok,
                    ))
                except (OSError, WorkspaceError):
                    items.append(("s",))
                    continue

        result_tuple = tuple(items)
        if not hit_scan_limit and not hit_deadline:
            self._cache_put_dir(folder_rel, folder_mtime_ns, result_tuple, now, now_ns)
        return result_tuple, hit_scan_limit, hit_deadline

    def _cache_get_outline(
        self,
        rel_key: str,
        include_fields: bool,
        include_nested: bool,
        mtime_ns: int,
        st_size: int,
    ) -> dict | None:
        cache_key = (rel_key, include_fields, include_nested)
        with self._search_cache_lock:
            entry = self._outline_cache.get(cache_key)
            if entry is None:
                return None
            c_mtime, c_size, c_payload = entry
            if c_mtime == mtime_ns and c_size == st_size:
                self._outline_cache.move_to_end(cache_key)
                return copy.deepcopy(c_payload)
            return None

    def _cache_put_outline(
        self,
        rel_key: str,
        include_fields: bool,
        include_nested: bool,
        mtime_ns: int,
        st_size: int,
        payload: dict,
    ) -> None:
        if OUTLINE_CACHE_MAX_ENTRIES <= 0:
            return
        if SEARCH_CACHE_MIN_AGE_NS > 0 and (time.time_ns() - mtime_ns) < SEARCH_CACHE_MIN_AGE_NS:
            return
        cache_key = (rel_key, include_fields, include_nested)
        stored = copy.deepcopy(payload)
        with self._search_cache_lock:
            self._outline_cache.pop(cache_key, None)
            self._outline_cache[cache_key] = (mtime_ns, st_size, stored)
            while len(self._outline_cache) > OUTLINE_CACHE_MAX_ENTRIES:
                self._outline_cache.popitem(last=False)

    def _target(self, relative, *, missing_leaf=False):
        if not isinstance(relative, str) or not 1 <= len(relative) <= 1024:
            raise WorkspaceError("Укажите относительный путь к файлу.")
        parts = [] if relative == "." else re.split(r"[/\\]", relative)
        current = self.root
        root_info = current.lstat()
        if (is_link(root_info) or
                (root_info.st_dev, root_info.st_ino) != self.root_identity):
            raise WorkspaceError("Рабочая папка изменилась. Выберите её заново.")
        info = root_info
        for index, part in enumerate(parts):
            if (not part or part.endswith((" ", ".")) or
                    re.search(r'[<>:"|?*\x00-\x1f]', part) or
                    DEVICE_NAME.fullmatch(part.split(".", 1)[0].rstrip())):
                raise WorkspaceError("Используйте путь к файлу внутри рабочей папки.")
            if part.casefold() == ".git":
                raise WorkspaceError("Служебная папка .git недоступна.")
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                if missing_leaf and index == len(parts) - 1:
                    if not current.parent.resolve(strict=True).is_relative_to(self.root):
                        raise WorkspaceError("Папка назначения находится вне проекта.")
                    return current, None
                raise
            if is_link(info):
                raise WorkspaceError("Ссылки и точки подключения недоступны.")
            if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                raise WorkspaceError("Часть пути к файлу должна быть папкой.")
            if self.filter_secrets:
                if stat.S_ISDIR(info.st_mode) and is_sensitive_directory(current):
                    raise WorkspaceError("Доступ к чувствительной папке запрещён в режиме диагностики.")
                if stat.S_ISREG(info.st_mode) and is_sensitive_file_name(part):
                    raise WorkspaceError("Доступ к чувствительному файлу запрещён в режиме диагностики.")
        if not current.resolve(strict=True).is_relative_to(self.root):
            raise WorkspaceError("Файл находится вне рабочей папки.")
        return current, info

    def _new_target(self, relative):
        path, info = self._target(relative, missing_leaf=True)
        if info is not None:
            raise WorkspaceError("Путь назначения уже существует.")
        return path

    def _file(self, relative):
        path, info = self._target(relative)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
        return path

    def _directory(self, relative):
        path, info = self._target(relative)
        if not stat.S_ISDIR(info.st_mode):
            raise WorkspaceError("Укажите папку в проекте.")
        return path

    def exists(self, relative, *, kind: str = "") -> bool:
        if not isinstance(kind, str) or kind not in ("", "file", "dir"):
            raise WorkspaceError("kind должен быть '', 'file' или 'dir'.")
        try:
            _, info = self._target(relative)
        except FileNotFoundError:
            return False
        except WorkspaceError as exc:
            msg = str(exc)
            if "чувствительн" in msg or "Часть пути к файлу должна быть папкой" in msg:
                return False
            raise
        if kind == "file":
            return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        if kind == "dir":
            return stat.S_ISDIR(info.st_mode)
        return stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)

    def _entries(self, folder, *, skip_dependencies):
        entries = []
        with os.scandir(folder) as stream:
            for entry in stream:
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                name = entry.name.casefold()
                is_dir = stat.S_ISDIR(info.st_mode)
                is_reg = stat.S_ISREG(info.st_mode)
                if is_link(info) or name == ".git" or (skip_dependencies and is_dir and name in SKIP_SEARCH):
                    continue
                if not (is_dir or is_reg):
                    continue
                entry_path = Path(entry.path)
                if self.filter_secrets:
                    if is_dir and is_sensitive_directory(entry_path):
                        continue
                    if is_reg and is_sensitive_file_name(entry.name):
                        continue
                entries.append((entry_path, is_dir))
        return sorted(entries, key=lambda item: (not item[1], item[0].name.casefold(), item[0].name))

    @staticmethod
    def _normalize_exclude(exclude) -> tuple[str, ...]:
        if exclude is None or exclude == () or exclude == []:
            return ()
        if isinstance(exclude, str):
            items = (exclude,) if exclude.strip() else ()
        elif isinstance(exclude, (list, tuple, set, frozenset)):
            items = tuple(exclude)
        else:
            raise WorkspaceError("exclude должен быть строкой или списком шаблонов.")
        if len(items) > 50:
            raise WorkspaceError("Слишком много шаблонов в exclude (максимум 50).")
        normalized = []
        for raw in items:
            if not isinstance(raw, str) or not 1 <= len(raw.strip()) <= 120:
                raise WorkspaceError("Каждый шаблон в exclude должен быть непустой строкой до 120 символов.")
            cleaned = raw.strip().replace("\\", "/").strip("/").casefold()
            if cleaned:
                normalized.append(cleaned)
        return tuple(normalized)

    @staticmethod
    def _is_excluded(
        name_folded: str,
        rel_posix_folded: str,
        patterns: tuple[str, ...],
        *,
        is_dir: bool = False,
    ) -> bool:
        if not patterns:
            return False
        for pat in patterns:
            if "/" in pat:
                if (rel_posix_folded == pat or rel_posix_folded.startswith(pat + "/") or
                        fnmatch.fnmatchcase(rel_posix_folded, pat)):
                    return True
            elif name_folded == pat or fnmatch.fnmatchcase(name_folded, pat):
                return True
            if is_dir:
                dir_pat = ""
                if pat.endswith("/**"):
                    dir_pat = pat[:-3].rstrip("/")
                elif pat.endswith("/*"):
                    dir_pat = pat[:-2].rstrip("/")
                if dir_pat and dir_pat not in ("*", "**"):
                    if "/" in dir_pat:
                        if (rel_posix_folded == dir_pat or rel_posix_folded.startswith(dir_pat + "/") or
                                fnmatch.fnmatchcase(rel_posix_folded, dir_pat)):
                            return True
                    elif name_folded == dir_pat or fnmatch.fnmatchcase(name_folded, dir_pat):
                        return True
        return False

    def _inventory(self, folder, depth):
        pending = deque([(folder, depth)])
        while pending:
            current, remaining = pending.popleft()
            current = self._directory(current.relative_to(self.root).as_posix())
            for path, directory in self._entries(current, skip_dependencies=depth > 1):
                entry = {
                    "name": path.name,
                    "type": "directory" if directory else "file",
                    "path": path.relative_to(self.root).as_posix(),
                }
                yield entry
                if directory and remaining > 1:
                    pending.append((path, remaining - 1))

    def list_files(self, relative, offset, depth=1, page_size=100):
        folder = self._directory(relative)
        inventory = self._inventory(folder, depth)
        if depth > 1:
            inventory = islice(inventory, INVENTORY_LIMIT + 1)
        entries = list(islice(inventory, offset, offset + page_size + 1))
        limited = depth > 1 and offset + len(entries) > INVENTORY_LIMIT
        count = min(page_size, INVENTORY_LIMIT - offset) if limited else page_size
        result = {"path": relative, "entries": entries[:count],
                  "next_offset": offset + page_size if len(entries) > page_size and not limited else None}
        if limited:
            result["truncated"] = True
        return result

    def search_text(self, relative, query, pattern="*", max_matches=30, *, regex=False, exclude=()):
        result, _ = self.search_text_with_bytes(
            relative, query, pattern, max_matches, regex=regex, exclude=exclude
        )
        return result

    @staticmethod
    def _decode_search_bytes(raw: bytes) -> str | None:
        if raw.startswith(codecs.BOM_UTF8):
            if b"\x00" in raw:
                return None
            try:
                return raw[len(codecs.BOM_UTF8):].decode("utf-8")
            except UnicodeDecodeError:
                return None
        if raw.startswith(codecs.BOM_UTF16_LE):
            try:
                text = raw[len(codecs.BOM_UTF16_LE):].decode("utf-16-le")
            except UnicodeDecodeError:
                return None
            return None if "\x00" in text else text
        if raw.startswith(codecs.BOM_UTF16_BE):
            try:
                text = raw[len(codecs.BOM_UTF16_BE):].decode("utf-16-be")
            except UnicodeDecodeError:
                return None
            return None if "\x00" in text else text
        if b"\x00" in raw:
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    @staticmethod
    def _compile_glob_patterns(pattern) -> tuple[bool, tuple[str, ...], list[str]]:
        raw_patterns = tuple(pattern) if isinstance(pattern, (list, tuple)) else (pattern,)
        if not 1 <= len(raw_patterns) <= 20:
            raise WorkspaceError("Укажите от 1 до 20 glob-шаблонов для имён файлов.")
        patterns_folded = []
        for raw_pat in raw_patterns:
            if not isinstance(raw_pat, str) or not 1 <= len(raw_pat) <= 120:
                raise WorkspaceError("Укажите glob для имён файлов, например *.py.")
            patterns_folded.append(raw_pat.casefold())
        match_all = any(p == "*" for p in patterns_folded)
        fast_suffixes = []
        glob_patterns = []
        if not match_all:
            for p in patterns_folded:
                if p.startswith("*.") and not any(ch in p[2:] for ch in "*?["):
                    fast_suffixes.append(p[1:])
                else:
                    glob_patterns.append(p)
        return match_all, tuple(fast_suffixes), glob_patterns

    @staticmethod
    def _read_raw_for_search_with_stat(
        entry_path: Path,
        expected_dev: int,
        expected_ino: int,
        max_size: int = SEARCH_SINGLE_FILE_LIMIT,
    ) -> tuple[bytes | None, int, bool, os.stat_result | None]:
        _, ext = os.path.splitext(entry_path.name.casefold())
        single_read_cap = (
            SEARCH_SINGLE_READ_THRESHOLD
            if ext in SEARCH_SINGLE_READ_EXTENSIONS
            else BINARY_PROBE_BYTES
        )
        with entry_path.open("rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > max_size:
                return None, 0, False, None
            # On Windows, DirEntry.stat() leaves st_dev/st_ino as 0; compare when populated.
            if expected_ino and (info.st_dev, info.st_ino) != (expected_dev, expected_ino):
                return None, 0, False, None
            if info.st_size == 0:
                return b"", 0, True, info
            if info.st_size <= single_read_cap:
                read_cap = min(max_size, single_read_cap) + 1
                raw = file.read(read_cap)
                if len(raw) > single_read_cap and single_read_cap < max_size:
                    raw += file.read(max_size + 1 - len(raw))
                if len(raw) > max_size:
                    return None, 0, False, None
                is_utf16_bom = raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE)
                if not is_utf16_bom and b"\x00" in raw:
                    return None, len(raw), True, info
                return raw, len(raw), True, info
            head = file.read(BINARY_PROBE_BYTES)
            if not head:
                return b"", 0, True, info
            is_utf16_bom = head.startswith(codecs.BOM_UTF16_LE) or head.startswith(codecs.BOM_UTF16_BE)
            if not is_utf16_bom and b"\x00" in head:
                return None, len(head), True, info
            if len(head) < BINARY_PROBE_BYTES:
                raw = head
            else:
                rest = file.read(max_size + 1 - len(head))
                raw = head + rest
        if len(raw) > max_size:
            return None, 0, False, None
        if not is_utf16_bom and b"\x00" in raw:
            return None, len(raw), True, info
        return raw, len(raw), True, info

    @staticmethod
    def _read_raw_for_search(
        entry_path: Path,
        expected_dev: int,
        expected_ino: int,
        max_size: int = SEARCH_SINGLE_FILE_LIMIT,
    ) -> tuple[bytes | None, int, bool]:
        raw, raw_len, counted, _ = Workspace._read_raw_for_search_with_stat(
            entry_path, expected_dev, expected_ino, max_size
        )
        return raw, raw_len, counted

    def search_text_with_bytes(self, relative, query, pattern="*", max_matches=30, *,
                               byte_limit=SEARCH_BYTE_LIMIT, deadline=None,
                               regex=False, exclude=()):
        if not isinstance(regex, bool):
            raise WorkspaceError("regex должен быть булевым значением.")
        multi_query = isinstance(query, (list, tuple))
        raw_queries = tuple(query) if multi_query else (query,)
        if not 1 <= len(raw_queries) <= 20:
            raise WorkspaceError("Укажите от 1 до 20 поисковых запросов.")
        compiled_queries = []
        ascii_literal_queries = []
        all_ascii_queries = True
        ascii_regex_prefilters = []
        can_bytes_regex_prefilter = regex
        for raw_q in raw_queries:
            if not isinstance(raw_q, str) or not 1 <= len(raw_q) <= 200 or NEWLINE.search(raw_q):
                raise WorkspaceError("Укажите однострочный поисковый текст до 200 символов.")
            if not raw_q.isascii():
                all_ascii_queries = False
            if regex:
                try:
                    line_re = re.compile(raw_q, re.IGNORECASE)
                    use_pre = not any(tok in raw_q for tok in ("\\A", "\\Z", "\\z"))
                    pre_re = re.compile(raw_q, re.IGNORECASE | re.MULTILINE) if use_pre else None
                    compiled_queries.append((raw_q, line_re, pre_re))
                except re.error as exc:
                    raise WorkspaceError(f"Некорректное регулярное выражение: {exc}") from None
                if can_bytes_regex_prefilter and use_pre and raw_q.isascii() and "$" not in raw_q:
                    try:
                        ascii_regex_prefilters.append(
                            re.compile(raw_q.encode("ascii"), re.IGNORECASE | re.MULTILINE)
                        )
                    except re.error:
                        can_bytes_regex_prefilter = False
                else:
                    can_bytes_regex_prefilter = False
            else:
                compiled_queries.append((raw_q, raw_q.casefold(), None))
                if raw_q.isascii():
                    ascii_literal_queries.append(raw_q)

        bytes_literal_re = (
            re.compile(b"|".join(re.escape(q.encode("ascii")) for q in ascii_literal_queries), re.IGNORECASE)
            if (not regex and ascii_literal_queries)
            else None
        )
        bytes_regex_tuple = tuple(ascii_regex_prefilters) if can_bytes_regex_prefilter else None

        match_all, fast_suffix_tuple, glob_patterns = self._compile_glob_patterns(pattern)
        exclude_patterns = self._normalize_exclude(exclude)
        target, target_info = self._target(relative)
        matches = []
        visited = 0
        scanned = 0
        read_bytes = 0
        effective_byte_limit = min(SEARCH_BYTE_LIMIT, max(0, byte_limit))
        effective_deadline = deadline if deadline is not None else (time.monotonic() + 30.0)

        def scan_text(rel_name: str, text: str, limit: int, *, start_line: int = 1) -> tuple[list[dict], bool]:
            if not text:
                return [], False
            text_norm = text.replace("\r\n", "\n").replace("\r", "\n")
            if regex:
                active = [
                    (raw_q, line_re)
                    for raw_q, line_re, pre_re in compiled_queries
                    if pre_re is None or pre_re.search(text_norm) is not None
                ]
            else:
                text_folded = text_norm.casefold()
                active = [
                    (raw_q, needle)
                    for raw_q, needle, _ in compiled_queries
                    if needle in text_folded
                ]
            if not active:
                return [], False
            file_hits = []
            for number, line in enumerate(text_norm.split("\n"), start_line):
                if (number & 255) == 0 and time.monotonic() > effective_deadline:
                    return file_hits, True
                line_folded = None if regex else line.casefold()
                for raw_q, matcher in active:
                    if regex:
                        found = matcher.search(line)
                        index = found.start() if found else -1
                    else:
                        index = line_folded.find(matcher)
                    if index >= 0:
                        start = max(0, index - 80)
                        hit = {"path": rel_name, "line": number, "text": line[start:start + 360]}
                        if multi_query:
                            hit["query"] = raw_q
                        file_hits.append(hit)
                        if len(file_hits) >= limit:
                            return file_hits, False
            return file_hits, False

        def scan_raw(rel_name: str, raw: bytes, limit: int) -> tuple[list[dict], bool]:
            if not raw:
                return [], False
            is_utf16 = raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE)
            if not is_utf16:
                if not regex:
                    if all_ascii_queries:
                        if bytes_literal_re is None or bytes_literal_re.search(raw) is None:
                            return [], False
                    elif raw.isascii():
                        if bytes_literal_re is None or bytes_literal_re.search(raw) is None:
                            return [], False
                elif bytes_regex_tuple is not None and raw.isascii() and not (b"\r" in raw and b"\n" not in raw):
                    if not any(bre.search(raw) for bre in bytes_regex_tuple):
                        return [], False
            text = Workspace._decode_search_bytes(raw)
            if text is None:
                return [], False
            return scan_text(rel_name, text, limit)

        def stream_search_file(
            entry_path: Path,
            rel_name: str,
            exp_dev: int,
            exp_ino: int,
            *,
            limit: int,
            byte_budget: int,
            strict: bool,
        ) -> tuple[list[dict], int, bool, str | None]:
            if byte_budget <= 0:
                return [], 0, False, "byte_limit"
            with entry_path.open("rb") as file:
                finfo = os.fstat(file.fileno())
                if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink != 1:
                    if strict:
                        raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
                    return [], 0, False, None
                if exp_ino and (finfo.st_dev, finfo.st_ino) != (exp_dev, exp_ino):
                    return [], 0, False, None
                if finfo.st_size > SEARCH_STREAM_FILE_LIMIT:
                    if strict:
                        raise WorkspaceError(
                            f"Размер файла превышает {SEARCH_STREAM_FILE_LIMIT // (1024 * 1024)} МиБ."
                        )
                    return [], 0, False, None
                head_cap = min(BINARY_PROBE_BYTES, byte_budget)
                head = file.read(head_cap)
                used = len(head)
                if not head:
                    return [], 0, True, None
                is_u16_le = head.startswith(codecs.BOM_UTF16_LE)
                is_u16_be = head.startswith(codecs.BOM_UTF16_BE)
                is_u8_bom = head.startswith(codecs.BOM_UTF8)
                if not is_u16_le and not is_u16_be and b"\x00" in head:
                    if strict:
                        raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.")
                    return [], used, True, None

                file_hits: list[dict] = []
                stop_reason: str | None = None
                line_num = 1

                if is_u16_le or is_u16_be:
                    enc = "utf-16-le" if is_u16_le else "utf-16-be"
                    decoder = codecs.getincrementaldecoder(enc)()
                    raw_part = head[2:]
                    text_carry = ""
                    while True:
                        if time.monotonic() > effective_deadline:
                            stop_reason = "deadline"
                            break
                        at_budget = used >= byte_budget
                        more = b"" if at_budget else file.read(min(SEARCH_STREAM_CHUNK_BYTES, byte_budget - used))
                        used += len(more)
                        buf = raw_part + more
                        raw_part = b""
                        eof = (not at_budget and len(more) == 0) or (file.tell() >= finfo.st_size)
                        hit_budget = (not eof) and (used >= byte_budget)
                        try:
                            chunk_text = decoder.decode(buf, final=eof)
                        except UnicodeDecodeError:
                            if strict:
                                raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.") from None
                            return file_hits, used, True, None
                        if "\x00" in chunk_text:
                            if strict:
                                raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.")
                            return file_hits, used, True, None
                        combined = text_carry + chunk_text.replace("\r\n", "\n").replace("\r", "\n")
                        if eof or hit_budget:
                            block_text = combined
                            text_carry = ""
                        else:
                            nl = combined.rfind("\n")
                            if nl >= 0:
                                block_text = combined[:nl]
                                text_carry = combined[nl + 1:]
                            else:
                                text_carry = combined
                                continue
                        if block_text:
                            rem = limit - len(file_hits)
                            hits, hit_dl = scan_text(rel_name, block_text, rem, start_line=line_num)
                            if hits:
                                file_hits.extend(hits)
                                if len(file_hits) >= limit:
                                    stop_reason = "max_matches"
                                    break
                            if hit_dl:
                                stop_reason = "deadline"
                                break
                        if block_text or not (eof or hit_budget):
                            line_num += block_text.count("\n") + 1
                        if eof:
                            break
                        if hit_budget:
                            stop_reason = "byte_limit"
                            break
                    return file_hits, used, True, stop_reason

                # UTF-8 / ASCII streaming path with chunked zero-copy bytes prefilter
                carry = b""
                pending_head = head[len(codecs.BOM_UTF8):] if is_u8_bom else head
                while True:
                    if time.monotonic() > effective_deadline:
                        stop_reason = "deadline"
                        break
                    to_read = min(SEARCH_STREAM_CHUNK_BYTES, max(0, byte_budget - used))
                    more = file.read(to_read) if to_read > 0 else b""
                    used += len(more)
                    buf = pending_head + more
                    pending_head = b""
                    eof = (to_read > 0 and len(more) < to_read) or (file.tell() >= finfo.st_size)
                    hit_budget = (not eof) and (used >= byte_budget)
                    if b"\x00" in buf:
                        if strict:
                            raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.")
                        return file_hits, used, True, None
                    if eof or hit_budget:
                        block = carry + buf
                        carry = b""
                        complete_nl = False
                    else:
                        nl_pos = buf.rfind(b"\n")
                        if nl_pos >= 0:
                            block = carry + buf[:nl_pos + 1]
                            carry = buf[nl_pos + 1:]
                            complete_nl = True
                        else:
                            carry = carry + buf
                            if len(carry) < 2 * SEARCH_STREAM_CHUNK_BYTES:
                                continue
                            block = carry
                            carry = b""
                            complete_nl = False
                    if block:
                        is_cr_only = (b"\r" in block) and (b"\n" not in block)
                        skipped_fast = False
                        if complete_nl and not is_cr_only:
                            if not regex:
                                if all_ascii_queries or block.isascii():
                                    if bytes_literal_re is None or bytes_literal_re.search(block) is None:
                                        line_num += block.count(b"\n")
                                        skipped_fast = True
                            elif bytes_regex_tuple is not None and block.isascii():
                                if not any(bre.search(block) for bre in bytes_regex_tuple):
                                    line_num += block.count(b"\n")
                                    skipped_fast = True
                        if not skipped_fast:
                            try:
                                decoded = block.decode("utf-8", errors="ignore" if hit_budget else "strict")
                            except UnicodeDecodeError:
                                if strict:
                                    raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.") from None
                                return file_hits, used, True, None
                            text_norm = decoded.replace("\r\n", "\n").replace("\r", "\n")
                            if complete_nl and text_norm.endswith("\n"):
                                text_norm = text_norm[:-1]
                            line_count = text_norm.count("\n") + 1
                            rem = limit - len(file_hits)
                            hits, hit_dl = scan_text(rel_name, text_norm, rem, start_line=line_num)
                            if hits:
                                file_hits.extend(hits)
                                if len(file_hits) >= limit:
                                    stop_reason = "max_matches"
                                    break
                            if hit_dl:
                                stop_reason = "deadline"
                                break
                            line_num += line_count
                    if eof:
                        break
                    if hit_budget:
                        stop_reason = "byte_limit"
                        break
                return file_hits, used, True, stop_reason

        if stat.S_ISREG(target_info.st_mode):
            rel_name = target.relative_to(self.root).as_posix()
            if target_info.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            if target_info.st_size > SEARCH_STREAM_FILE_LIMIT:
                raise WorkspaceError(
                    f"Размер файла превышает {SEARCH_STREAM_FILE_LIMIT // (1024 * 1024)} МиБ."
                )
            if target_info.st_size > SEARCH_SINGLE_FILE_LIMIT:
                file_hits, used, counted, stop_reason = stream_search_file(
                    target,
                    rel_name,
                    target_info.st_dev,
                    target_info.st_ino,
                    limit=max_matches,
                    byte_budget=effective_byte_limit,
                    strict=True,
                )
                matches.extend(file_hits)
                read_bytes += used
                out = {
                    "matches": matches,
                    "truncated": stop_reason is not None,
                    "visited": 1 if counted else 0,
                    "scanned": 1,
                }
                if stop_reason is not None:
                    out["truncated_reason"] = stop_reason
                return out, read_bytes
            if target_info.st_size > effective_byte_limit:
                return {
                    "matches": [],
                    "truncated": True,
                    "truncated_reason": "byte_limit",
                    "visited": 0,
                    "scanned": 1,
                }, 0
            with target.open("rb") as file:
                finfo = os.fstat(file.fileno())
                if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink != 1:
                    raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
                if finfo.st_size > SEARCH_SINGLE_FILE_LIMIT:
                    raise WorkspaceError(
                        f"Размер файла превышает {SEARCH_SINGLE_FILE_LIMIT // (1024 * 1024)} МиБ."
                    )
                raw = file.read(SEARCH_SINGLE_FILE_LIMIT + 1)
            if len(raw) > SEARCH_SINGLE_FILE_LIMIT:
                raise WorkspaceError(
                    f"Размер файла превышает {SEARCH_SINGLE_FILE_LIMIT // (1024 * 1024)} МиБ."
                )
            read_bytes += len(raw)
            version_text = FileVersion(target, raw, finfo).text
            file_hits, hit_deadline = scan_text(rel_name, version_text, max_matches)
            matches.extend(file_hits)
            reason = None
            if len(matches) >= max_matches:
                reason = "max_matches"
            elif hit_deadline:
                reason = "deadline"
            out = {"matches": matches, "truncated": reason is not None, "visited": 1, "scanned": 1}
            if reason is not None:
                out["truncated_reason"] = reason
            return out, read_bytes
        if not stat.S_ISDIR(target_info.st_mode):
            raise WorkspaceError("Укажите папку или файл в проекте.")

        # Phase 1: fast cached os.scandir BFS discovery with code-first 3-tier priority bucketing when glob='*'
        target_rel = "" if target == self.root else target.relative_to(self.root).as_posix()
        pending = deque([(target, target_rel, target_info.st_mtime_ns)])
        now_mono = time.monotonic()
        now_ns = time.time_ns()
        tier1_code: list[tuple[Path, str, int, int, int, int, int]] = []
        tier1_data: list[tuple[Path, str, int, int, int, int, int]] = []
        tier2: list[tuple[Path, str, int, int, int, int, int]] = []
        tier3_meta: list[tuple[Path, str, int, int, int, int, int]] = []
        tier3_heavy: list[tuple[Path, str, int, int, int, int, int]] = []
        discovery_truncated_reason: str | None = None
        while pending:
            if time.monotonic() > effective_deadline:
                discovery_truncated_reason = "deadline"
                break
            if scanned >= SEARCH_SCAN_LIMIT:
                discovery_truncated_reason = "scan_limit"
                break
            folder, folder_rel, folder_mtime_ns = pending.popleft()
            try:
                subdirs = []
                folder_t1_code = []
                folder_t1_data = []
                folder_t2 = []
                folder_t3_meta = []
                folder_t3_heavy = []
                dir_entries, hit_scan_limit, hit_deadline = self._scan_dir_entries(
                    folder,
                    folder_rel,
                    folder_mtime_ns,
                    now_mono,
                    now_ns,
                    remaining_scan=SEARCH_SCAN_LIMIT - scanned,
                    deadline=effective_deadline,
                )
                scanned += len(dir_entries)
                for rec in dir_entries:
                    kind = rec[0]
                    if kind == "s":
                        continue
                    if kind == "d":
                        _, entry_folded, name, entry_path, rel_dir, sub_mtime_ns = rec
                        if exclude_patterns and self._is_excluded(
                            entry_folded, rel_dir.casefold(), exclude_patterns, is_dir=True
                        ):
                            continue
                        subdirs.append((entry_folded, name, entry_path, rel_dir, sub_mtime_ns))
                        continue
                    (
                        _,
                        entry_folded,
                        name,
                        ext,
                        entry_path,
                        rel_name,
                        st_size,
                        st_dev,
                        st_ino,
                        st_mtime_ns,
                        st_ctime_ns,
                        is_dev,
                        nlink_ok,
                    ) = rec
                    if match_all:
                        if ext in BINARY_SEARCH_EXTENSIONS:
                            continue
                    else:
                        matched = bool(fast_suffix_tuple and entry_folded.endswith(fast_suffix_tuple))
                        if not matched and glob_patterns:
                            matched = any(fnmatch.fnmatchcase(entry_folded, pat) for pat in glob_patterns)
                        if not matched:
                            continue
                    if exclude_patterns and self._is_excluded(entry_folded, rel_name.casefold(), exclude_patterns):
                        continue
                    if is_dev or not nlink_ok or st_size > SEARCH_STREAM_FILE_LIMIT:
                        continue
                    cand = (
                        entry_folded,
                        name,
                        entry_path,
                        rel_name,
                        st_size,
                        st_dev,
                        st_ino,
                        st_mtime_ns,
                        st_ctime_ns,
                    )
                    if match_all:
                        if ext in SEARCH_TIER3_HEAVY_EXTENSIONS:
                            folder_t3_heavy.append(cand)
                        elif ext in SEARCH_TIER3_EXTENSIONS:
                            folder_t3_meta.append(cand)
                        elif ext in SEARCH_TIER2_EXTENSIONS:
                            folder_t2.append(cand)
                        elif ext in SEARCH_TIER1_CODE_EXTENSIONS:
                            folder_t1_code.append(cand)
                        else:
                            folder_t1_data.append(cand)
                    else:
                        folder_t1_code.append(cand)
                if hit_deadline:
                    discovery_truncated_reason = "deadline"
                elif hit_scan_limit:
                    discovery_truncated_reason = "scan_limit"
                if subdirs:
                    subdirs.sort(key=lambda item: (item[0], item[1]))
                    for _, _, entry_path, rel_dir, sub_mtime_ns in subdirs:
                        pending.append((entry_path, rel_dir, sub_mtime_ns))
                if folder_t1_code:
                    folder_t1_code.sort(key=lambda item: (item[0], item[1]))
                    tier1_code.extend((c[2], c[3], c[4], c[5], c[6], c[7], c[8]) for c in folder_t1_code)
                if folder_t1_data:
                    folder_t1_data.sort(key=lambda item: (item[0], item[1]))
                    tier1_data.extend((c[2], c[3], c[4], c[5], c[6], c[7], c[8]) for c in folder_t1_data)
                if folder_t2:
                    folder_t2.sort(key=lambda item: (item[0], item[1]))
                    tier2.extend((c[2], c[3], c[4], c[5], c[6], c[7], c[8]) for c in folder_t2)
                if folder_t3_meta:
                    folder_t3_meta.sort(key=lambda item: (item[0], item[1]))
                    tier3_meta.extend((c[2], c[3], c[4], c[5], c[6], c[7], c[8]) for c in folder_t3_meta)
                if folder_t3_heavy:
                    folder_t3_heavy.sort(key=lambda item: (item[0], item[1]))
                    tier3_heavy.extend((c[2], c[3], c[4], c[5], c[6], c[7], c[8]) for c in folder_t3_heavy)
                if discovery_truncated_reason is not None:
                    break
            except (OSError, WorkspaceError):
                if folder == self.root:
                    raise

        # Phase 2: zero-copy bytes prefilter + parallel batch scanning in Tier 1 -> Tier 2 -> Tier 3 order
        def worker_scan(cand: tuple[Path, str, int, int, int, int, int]) -> tuple[list[dict], int, bool, bool]:
            entry_path, rel_name, st_size, exp_dev, exp_ino, st_mtime_ns, _st_ctime_ns = cand
            if time.monotonic() > effective_deadline:
                return [], 0, False, True
            if st_size <= SEARCH_CACHE_MAX_FILE_BYTES:
                hit, cached_raw, cached_len = self._cache_get_search_raw(
                    rel_name, st_mtime_ns, st_size
                )
                if hit:
                    if cached_raw is None:
                        return [], cached_len, True, False
                    file_hits, hit_deadline = scan_raw(rel_name, cached_raw, max_matches)
                    return file_hits, cached_len, True, hit_deadline
            try:
                raw, raw_len, counted, finfo = self._read_raw_for_search_with_stat(
                    entry_path, exp_dev, exp_ino, SEARCH_SINGLE_FILE_LIMIT
                )
            except (OSError, WorkspaceError):
                return [], 0, False, False
            if not counted:
                return [], 0, False, False
            if (
                finfo is not None
                and finfo.st_size <= SEARCH_CACHE_MAX_FILE_BYTES
                and finfo.st_mtime_ns == st_mtime_ns
                and finfo.st_size == st_size
            ):
                self._cache_put_search_raw(
                    rel_name, finfo.st_mtime_ns, finfo.st_size, raw, raw_len
                )
            if raw is None:
                return [], raw_len, True, False
            file_hits, hit_deadline = scan_raw(rel_name, raw, max_matches)
            return file_hits, raw_len, True, hit_deadline

        truncated_reason: str | None = None

        def process_batch(
            batch: list[tuple[Path, str, int, int, int, int, int]],
            executor: ThreadPoolExecutor | None,
        ) -> bool:
            nonlocal visited, read_bytes, truncated_reason
            if not batch:
                return False
            if executor is not None and len(batch) > 1:
                results = list(executor.map(worker_scan, batch))
            else:
                results = [worker_scan(item) for item in batch]
            for file_hits, raw_len, counted, hit_deadline in results:
                if counted:
                    visited += 1
                    read_bytes += raw_len
                if file_hits:
                    remaining_slots = max_matches - len(matches)
                    if len(file_hits) >= remaining_slots:
                        matches.extend(file_hits[:remaining_slots])
                        truncated_reason = "max_matches"
                        return True
                    matches.extend(file_hits)
                if hit_deadline:
                    truncated_reason = "deadline"
                    return True
            return False

        tier3 = tier3_meta + tier3_heavy
        tier_plan: tuple[tuple[list[tuple[Path, str, int, int, int, int, int]], int | None], ...] = (
            (tier1_code, None),
            (tier1_data, None),
            (tier2, SEARCH_TIER2_FOLLOWUP_BYTES if match_all else None),
            (tier3, SEARCH_TIER3_FOLLOWUP_BYTES if match_all else None),
        )
        total_candidates = len(tier1_code) + len(tier1_data) + len(tier2) + len(tier3)
        executor = (
            _get_search_executor(SEARCH_WORKERS)
            if (total_candidates >= 8 and SEARCH_WORKERS > 1)
            else None
        )
        batch: list[tuple[Path, str, int, int, int, int, int]] = []
        batch_bytes = 0
        for tier, followup_limit in tier_plan:
            if not tier:
                continue
            # Adaptive followup budget: when upper tiers already found matches on glob='*',
            # bound lower-tier scanning so heavy .prefab/.asset/.anim packs do not burn 256 MiB.
            if followup_limit is not None and matches and (read_bytes + followup_limit) < effective_byte_limit:
                tier_byte_cap = read_bytes + followup_limit
                tier_cap_reason = "tier_budget"
            else:
                tier_byte_cap = effective_byte_limit
                tier_cap_reason = "byte_limit"
            for cand in tier:
                if time.monotonic() > effective_deadline:
                    if process_batch(batch, executor):
                        batch.clear()
                        break
                    batch.clear()
                    if truncated_reason is None:
                        truncated_reason = "deadline"
                    break
                if visited + len(batch) >= SEARCH_FILE_LIMIT:
                    if process_batch(batch, executor):
                        batch.clear()
                        break
                    batch.clear()
                    batch_bytes = 0
                    if visited >= SEARCH_FILE_LIMIT and truncated_reason is None:
                        truncated_reason = "file_limit"
                        break
                cand_size = cand[2]
                if cand_size > SEARCH_SINGLE_FILE_LIMIT:
                    if batch:
                        if process_batch(batch, executor):
                            batch.clear()
                            batch_bytes = 0
                            break
                        batch.clear()
                        batch_bytes = 0
                    if visited >= SEARCH_FILE_LIMIT:
                        truncated_reason = "file_limit"
                        break
                    rem_budget = tier_byte_cap - read_bytes
                    if rem_budget <= 0:
                        truncated_reason = tier_cap_reason
                        break
                    try:
                        file_hits, used, counted, stop_reason = stream_search_file(
                            cand[0],
                            cand[1],
                            cand[3],
                            cand[4],
                            limit=max_matches - len(matches),
                            byte_budget=rem_budget,
                            strict=False,
                        )
                    except (OSError, WorkspaceError):
                        continue
                    if counted:
                        visited += 1
                        read_bytes += used
                    if file_hits:
                        matches.extend(file_hits)
                    if stop_reason is not None:
                        truncated_reason = tier_cap_reason if stop_reason == "byte_limit" else stop_reason
                        break
                    continue
                if read_bytes + batch_bytes + cand_size > tier_byte_cap:
                    if batch:
                        if process_batch(batch, executor):
                            batch.clear()
                            batch_bytes = 0
                            break
                        batch.clear()
                        batch_bytes = 0
                    if read_bytes + cand_size > tier_byte_cap:
                        truncated_reason = tier_cap_reason
                        break
                batch.append(cand)
                batch_bytes += cand_size
                if len(batch) >= SEARCH_BATCH_SIZE:
                    if process_batch(batch, executor):
                        batch.clear()
                        batch_bytes = 0
                        break
                    batch.clear()
                    batch_bytes = 0
            if truncated_reason is not None:
                break
            # Flush at each tier boundary so Tier 2/3 are skipped when Tier 1 already fills max_matches
            if batch:
                if process_batch(batch, executor):
                    batch.clear()
                    batch_bytes = 0
                    break
                batch.clear()
                batch_bytes = 0

        if truncated_reason is None and discovery_truncated_reason is not None:
            truncated_reason = discovery_truncated_reason
        out = {
            "matches": matches,
            "truncated": truncated_reason is not None,
            "visited": visited,
            "scanned": scanned,
        }
        if truncated_reason is not None:
            out["truncated_reason"] = truncated_reason
        return out, read_bytes

    def _read(self, relative):
        name = self._file(relative)
        with name.open("rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            if info.st_size > FILE_LIMIT:
                raise WorkspaceError(f"Размер файла превышает {FILE_LIMIT // (1024 * 1024)} МиБ.")
            raw = file.read(FILE_LIMIT + 1)
            after = os.fstat(file.fileno())
        current = self._file(relative).stat()
        if len(raw) > FILE_LIMIT:
            raise WorkspaceError(f"Размер файла превышает {FILE_LIMIT // (1024 * 1024)} МиБ.")
        if not (self._signature(info) == self._signature(after) == self._signature(current)):
            raise WorkspaceError("Файл изменился во время чтения. Повторите запрос.")
        return FileVersion(name, raw, info)

    @staticmethod
    def _signature(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    @staticmethod
    def _format_read_window(
        relative: str,
        window: list[str],
        start: int,
        total_lines: int,
        column: int,
        *,
        sha256: str | None,
        read_only_large: bool = False,
        file_bytes: int | None = None,
    ) -> dict:
        if start > max(1, total_lines):
            eof_result = {
                "path": relative,
                "sha256": sha256,
                "start_line": start,
                "end_line": total_lines,
                "total_lines": total_lines,
                "next_line": None,
                "eof": True,
                "text": "",
            }
            if read_only_large:
                eof_result["read_only_large"] = True
                if file_bytes is not None:
                    eof_result["bytes"] = file_bytes
            return eof_result
        if column != 1 and (not window or column > len(window[0])):
            raise WorkspaceError("Начальный столбец находится за концом строки.")
        end = start - 1
        size = 0
        chunks = []
        next_column = 1
        for line in window:
            from_column = column if end == start - 1 else 1
            line = line[from_column - 1:]
            if size + len(line) > READ_LIMIT:
                if not chunks:
                    chunks.append(line[:READ_LIMIT])
                    end += 1
                    next_column = from_column + READ_LIMIT
                break
            chunks.append(line)
            size += len(line)
            end += 1
        result = {
            "path": relative,
            "sha256": sha256,
            "start_line": start,
            "end_line": end,
            "total_lines": total_lines,
            "next_line": end if next_column > 1 else (end + 1 if end < total_lines else None),
            "text": "".join(chunks),
        }
        if read_only_large:
            result["read_only_large"] = True
            if file_bytes is not None:
                result["bytes"] = file_bytes
        if next_column > 1:
            result["next_column"] = next_column
        return result

    @staticmethod
    def _iter_decoded_stream_lines(file, encoding: str, start_offset: int, *, check_nul_text: bool):
        file.seek(start_offset)
        decoder = codecs.getincrementaldecoder(encoding)()
        carry = ""
        while True:
            chunk = file.read(SEARCH_STREAM_CHUNK_BYTES)
            eof = not chunk
            if not check_nul_text and b"\x00" in chunk:
                raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.")
            try:
                decoded = decoder.decode(chunk, final=eof)
            except UnicodeDecodeError:
                raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.") from None
            if check_nul_text and "\x00" in decoded:
                raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.")
            buf = carry + decoded
            next_cr = ""
            if not eof and buf.endswith("\r"):
                next_cr = "\r"
                buf = buf[:-1]
            buf = buf.replace("\r\n", "\n").replace("\r", "\n")
            if eof:
                if buf:
                    parts = buf.split("\n")
                    for part in parts[:-1]:
                        yield part + "\n"
                    if parts[-1]:
                        yield parts[-1]
                break
            nl = buf.rfind("\n")
            if nl >= 0:
                head_text = buf[:nl]
                carry = buf[nl + 1:] + next_cr
                for part in head_text.split("\n"):
                    yield part + "\n"
            else:
                carry = buf + next_cr
                if len(carry) > 4 * 1024 * 1024:
                    raise WorkspaceError("Строка в файле слишком длинная для потокового чтения.")

    def _read_large_window_decoded(self, file, encoding: str, start_offset: int, finfo: os.stat_result,
                                   relative: str, start: int, count: int, column: int) -> dict:
        check_nul_text = encoding.startswith("utf-16")
        if start < 0:
            total_lines = 0
            for _ in self._iter_decoded_stream_lines(file, encoding, start_offset, check_nul_text=check_nul_text):
                total_lines += 1
            resolved_start = max(1, total_lines + start + 1)
            window: list[str] = []
            target_end = resolved_start + count - 1
            for line_no, line in enumerate(
                self._iter_decoded_stream_lines(file, encoding, start_offset, check_nul_text=check_nul_text), 1
            ):
                if line_no >= resolved_start:
                    window.append(line)
                if line_no >= target_end:
                    break
            return self._format_read_window(
                relative, window, resolved_start, total_lines, column,
                sha256=None, read_only_large=True, file_bytes=finfo.st_size,
            )
        window = []
        total_lines = 0
        target_end = start + count - 1
        for line_no, line in enumerate(
            self._iter_decoded_stream_lines(file, encoding, start_offset, check_nul_text=check_nul_text), 1
        ):
            total_lines = line_no
            if start <= line_no <= target_end:
                window.append(line)
        return self._format_read_window(
            relative, window, start, total_lines, column,
            sha256=None, read_only_large=True, file_bytes=finfo.st_size,
        )

    def _read_large_window(self, name: Path, relative: str, start: int, count: int, column: int) -> dict:
        with name.open("rb") as file:
            finfo = os.fstat(file.fileno())
            if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            if finfo.st_size > SEARCH_STREAM_FILE_LIMIT:
                raise WorkspaceError(
                    f"Размер файла превышает {SEARCH_STREAM_FILE_LIMIT // (1024 * 1024)} МиБ."
                )
            head = file.read(BINARY_PROBE_BYTES)
            if head.startswith(codecs.BOM_UTF16_LE):
                return self._read_large_window_decoded(file, "utf-16-le", 2, finfo, relative, start, count, column)
            if head.startswith(codecs.BOM_UTF16_BE):
                return self._read_large_window_decoded(file, "utf-16-be", 2, finfo, relative, start, count, column)
            if b"\x00" in head:
                raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.")
            start_offset = len(codecs.BOM_UTF8) if head.startswith(codecs.BOM_UTF8) else 0

            def has_lone_cr(chunk: bytes, prev_cr: bool) -> tuple[bool, bool]:
                if not chunk:
                    return prev_cr, False
                if prev_cr and chunk[0:1] != b"\n":
                    return True, False
                end_cr = chunk.endswith(b"\r")
                body = chunk[:-1] if end_cr else chunk
                if b"\r" in body and body.count(b"\r\n") != body.count(b"\r"):
                    return True, False
                return False, end_cr

            known_total: int | None = None
            if start < 0:
                file.seek(start_offset)
                nl_total = 0
                total_bytes = 0
                last_byte = b""
                prev_cr = False
                while True:
                    chunk = file.read(SEARCH_STREAM_CHUNK_BYTES)
                    if not chunk:
                        if prev_cr:
                            return self._read_large_window_decoded(file, "utf-8", start_offset, finfo, relative, start, count, column)
                        break
                    if b"\x00" in chunk:
                        raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.")
                    lone, prev_cr = has_lone_cr(chunk, prev_cr)
                    if lone:
                        return self._read_large_window_decoded(file, "utf-8", start_offset, finfo, relative, start, count, column)
                    nl_total += chunk.count(b"\n")
                    total_bytes += len(chunk)
                    last_byte = chunk[-1:]
                known_total = nl_total + (1 if total_bytes > 0 and last_byte != b"\n" else 0)
                resolved_start = max(1, known_total + start + 1)
            else:
                resolved_start = start

            file.seek(start_offset)
            line_no = 1
            carry = b""
            prev_cr = False
            window: list[str] = []
            target_end = resolved_start + count - 1
            while True:
                chunk = file.read(SEARCH_STREAM_CHUNK_BYTES)
                eof = not chunk
                if not eof:
                    if b"\x00" in chunk:
                        raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.")
                    lone, prev_cr = has_lone_cr(chunk, prev_cr)
                    if lone:
                        return self._read_large_window_decoded(file, "utf-8", start_offset, finfo, relative, start, count, column)
                elif prev_cr:
                    return self._read_large_window_decoded(file, "utf-8", start_offset, finfo, relative, start, count, column)
                buf = carry + chunk
                if eof:
                    block = buf
                    carry = b""
                else:
                    nl_pos = buf.rfind(b"\n")
                    if nl_pos >= 0:
                        block = buf[:nl_pos + 1]
                        carry = buf[nl_pos + 1:]
                    else:
                        carry = buf
                        if len(carry) > 4 * 1024 * 1024:
                            raise WorkspaceError("Строка в файле слишком длинная для потокового чтения.")
                        continue
                if block:
                    nl_cnt = block.count(b"\n")
                    block_lines = nl_cnt + (1 if not block.endswith(b"\n") else 0)
                    block_end = line_no + block_lines - 1
                    if len(window) < count and block_end >= resolved_start and line_no <= target_end:
                        try:
                            text_block = block.decode("utf-8")
                        except UnicodeDecodeError:
                            raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.") from None
                        text_block = text_block.replace("\r\n", "\n").replace("\r", "\n")
                        parts = text_block.split("\n")
                        blines = [p + "\n" for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
                        slice_start = max(0, resolved_start - line_no)
                        slice_stop = min(len(blines), target_end - line_no + 1)
                        window.extend(blines[slice_start:slice_stop])
                    line_no += block_lines
                    if known_total is not None and line_no > target_end:
                        break
                if eof:
                    break
            total_lines = known_total if known_total is not None else (line_no - 1)
            return self._format_read_window(
                relative, window, resolved_start, total_lines, column,
                sha256=None, read_only_large=True, file_bytes=finfo.st_size,
            )

    def read(self, relative, start, count, column=1):
        if not isinstance(start, int) or isinstance(start, bool) or start == 0:
            raise WorkspaceError("Укажите start_line >= 1 или отрицательное значение для чтения с конца файла.")
        name = self._file(relative)
        stat_info = name.stat()
        if stat_info.st_size > FILE_LIMIT:
            return self._read_large_window(name, relative, start, count, column)
        version = self._read(relative)
        text = NEWLINE.sub("\n", version.text)
        lines = []
        # Only LF is a line delimiter in the protocol. Other Unicode separators
        # may be meaningful characters in source code.
        if text:
            lines = text.split("\n")
            lines = [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])
        if start < 0:
            start = max(1, len(lines) + start + 1)
        window = lines[start - 1:start - 1 + count] if start <= max(1, len(lines)) else []
        return self._format_read_window(
            relative, window, start, len(lines), column,
            sha256=version.sha256,
        )

    def walk_files(self, relative=".", pattern="*", max_files=500, deadline=None, exclude=()):
        match_all, fast_suffix_tuple, glob_patterns = self._compile_glob_patterns(pattern)
        if not isinstance(max_files, int) or isinstance(max_files, bool) or not 1 <= max_files <= 2000:
            raise WorkspaceError("Укажите max_files от 1 до 2000.")
        exclude_patterns = self._normalize_exclude(exclude)
        root_folder, root_info = self._target(relative)
        if not stat.S_ISDIR(root_info.st_mode):
            raise WorkspaceError("Укажите папку в проекте.")
        root_rel = "" if root_folder == self.root else root_folder.relative_to(self.root).as_posix()
        pending = deque([(root_folder, root_rel, root_info.st_mtime_ns)])
        now_mono = time.monotonic()
        now_ns = time.time_ns()
        files = []
        scanned = 0
        while pending:
            if deadline is not None and time.monotonic() > deadline:
                raise WorkspaceError("Превышено время обхода файлов.")
            if scanned >= SEARCH_SCAN_LIMIT:
                return files
            folder, folder_rel, folder_mtime_ns = pending.popleft()
            try:
                subdirs = []
                matched_files = []
                dir_entries, hit_scan_limit, hit_deadline = self._scan_dir_entries(
                    folder,
                    folder_rel,
                    folder_mtime_ns,
                    now_mono,
                    now_ns,
                    remaining_scan=SEARCH_SCAN_LIMIT - scanned,
                    deadline=deadline,
                )
                if hit_deadline:
                    raise WorkspaceError("Превышено время обхода файлов.")
                scanned += len(dir_entries)
                for rec in dir_entries:
                    kind = rec[0]
                    if kind == "s":
                        continue
                    if kind == "d":
                        _, entry_folded, name, entry_path, rel_dir, sub_mtime_ns = rec
                        if exclude_patterns and self._is_excluded(
                            entry_folded, rel_dir.casefold(), exclude_patterns, is_dir=True
                        ):
                            continue
                        subdirs.append((entry_folded, name, entry_path, rel_dir, sub_mtime_ns))
                        continue
                    entry_folded = rec[1]
                    name = rec[2]
                    rel_posix = rec[5]
                    if not match_all:
                        matched = bool(fast_suffix_tuple and entry_folded.endswith(fast_suffix_tuple))
                        if not matched and glob_patterns:
                            matched = any(fnmatch.fnmatchcase(entry_folded, pat) for pat in glob_patterns)
                        if not matched:
                            continue
                    if exclude_patterns and self._is_excluded(entry_folded, rel_posix.casefold(), exclude_patterns):
                        continue
                    matched_files.append((entry_folded, name, rel_posix))
                if matched_files:
                    matched_files.sort(key=lambda item: (item[0], item[1]))
                    for _, _, rel_posix in matched_files:
                        files.append(rel_posix)
                        if len(files) >= max_files:
                            return files
                if hit_scan_limit:
                    return files
                if subdirs:
                    subdirs.sort(key=lambda item: (item[0], item[1]))
                    for _, _, entry_path, rel_dir, sub_mtime_ns in subdirs:
                        pending.append((entry_path, rel_dir, sub_mtime_ns))
            except (OSError, WorkspaceError):
                if folder == root_folder:
                    raise
        return files

    def read_text_with_bytes(self, relative, max_chars=200_000):
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= 1_000_000:
            raise WorkspaceError("Укажите max_chars от 1 до 1 000 000.")
        version = self._read(relative)
        text = NEWLINE.sub("\n", version.text)
        return text[:max_chars], len(version.raw)

    def read_version_with_bytes(self, relative, max_chars=200_000):
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= 1_000_000:
            raise WorkspaceError("Укажите max_chars от 1 до 1 000 000.")
        version = self._read(relative)
        text = NEWLINE.sub("\n", version.text)
        total_lines = 0 if not text else (text.count("\n") + (0 if text.endswith("\n") else 1))
        truncated = len(text) > max_chars
        payload = {
            "path": relative,
            "sha256": version.sha256,
            "bytes": len(version.raw),
            "total_lines": total_lines,
            "truncated": truncated,
            "text": text[:max_chars],
        }
        return payload, len(version.raw)

    def file_info_with_bytes(self, relative):
        target = self._file(relative)
        st = target.stat()
        lang = detect_language(relative)
        if st.st_size > FILE_LIMIT:
            return {
                "path": relative,
                "sha256": None,
                "bytes": st.st_size,
                "total_lines": None,
                "language": lang,
                "read_only_large": True,
            }, 0
        version = self._read(relative)
        payload = {
            "path": relative,
            "sha256": version.sha256,
            "bytes": len(version.raw),
            "language": lang,
        }
        try:
            text = NEWLINE.sub("\n", version.text)
        except WorkspaceError:
            payload["total_lines"] = None
            payload["binary"] = True
        else:
            payload["total_lines"] = 0 if not text else (text.count("\n") + (0 if text.endswith("\n") else 1))
        return payload, len(version.raw)

    def file_outline_with_bytes(
        self,
        relative,
        *,
        include_fields: bool = True,
        include_nested: bool = False,
    ):
        if not isinstance(include_fields, bool):
            raise WorkspaceError("include_fields должен быть булевым значением.")
        if not isinstance(include_nested, bool):
            raise WorkspaceError("include_nested должен быть булевым значением.")
        target = self._file(relative)
        st = target.stat()
        rel_key = self._norm_cache_key(relative)
        cached = self._cache_get_outline(rel_key, include_fields, include_nested, st.st_mtime_ns, st.st_size)
        if cached is not None:
            cached["path"] = relative
            return cached, 0
        version = self._read(relative)
        text = NEWLINE.sub("\n", version.text)
        try:
            outline = extract_outline(
                text, relative, include_fields=include_fields, include_nested=include_nested
            )
        except ValueError as exc:
            raise WorkspaceError(str(exc)) from None
        payload = {
            "path": relative,
            "sha256": version.sha256,
            "bytes": len(version.raw),
            "language": outline["language"],
            "total_lines": outline["total_lines"],
            "symbol_count": len(outline["symbols"]),
            "symbols": outline["symbols"],
        }
        if outline.get("parse_fallback"):
            payload["parse_fallback"] = True
        if outline.get("syntax_error"):
            payload["syntax_error"] = outline["syntax_error"]
        if version.info.st_mtime_ns == st.st_mtime_ns and version.info.st_size == st.st_size:
            self._cache_put_outline(
                rel_key, include_fields, include_nested, version.info.st_mtime_ns, version.info.st_size, payload
            )
        return payload, len(version.raw)

    def read_symbol_with_bytes(
        self,
        relative,
        name: str,
        *,
        include_attributes: bool = True,
        max_chars: int = 200_000,
    ):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200:
            raise WorkspaceError("Укажите непустое имя символа длиной до 200 символов.")
        if not isinstance(include_attributes, bool):
            raise WorkspaceError("include_attributes должен быть булевым значением.")
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= 1_000_000:
            raise WorkspaceError("Укажите max_chars от 1 до 1 000 000.")

        version = self._read(relative)
        text = NEWLINE.sub("\n", version.text)
        rel_key = self._norm_cache_key(relative)

        def _load_symbols(inc_nested: bool) -> tuple[list[dict], str]:
            cached = self._cache_get_outline(
                rel_key, True, inc_nested, version.info.st_mtime_ns, version.info.st_size
            )
            if cached is not None:
                return cached["symbols"], cached["language"]
            try:
                outline = extract_outline(text, relative, include_fields=True, include_nested=inc_nested)
            except ValueError as exc:
                raise WorkspaceError(str(exc)) from None
            syms = outline["symbols"]
            lang = outline["language"]
            cache_payload = {
                "path": relative,
                "sha256": version.sha256,
                "bytes": len(version.raw),
                "language": lang,
                "total_lines": outline["total_lines"],
                "symbol_count": len(syms),
                "symbols": syms,
            }
            if outline.get("parse_fallback"):
                cache_payload["parse_fallback"] = True
            if outline.get("syntax_error"):
                cache_payload["syntax_error"] = outline["syntax_error"]
            self._cache_put_outline(
                rel_key, True, inc_nested, version.info.st_mtime_ns, version.info.st_size, cache_payload
            )
            return syms, lang

        # Check compact cached outline first (reuses default file_outline cache); fallback to nested where supported
        symbols, language = _load_symbols(False)
        try:
            sym, extra = resolve_symbol(symbols, name)
        except LookupError as first_exc:
            if language in ("python", "lua", "javascript", "typescript"):
                nested_symbols, language = _load_symbols(True)
                try:
                    sym, extra = resolve_symbol(nested_symbols, name)
                except LookupError as exc:
                    raise WorkspaceError(str(exc)) from None
            else:
                raise WorkspaceError(str(first_exc)) from None

        if not text:
            lines = []
        else:
            lines = text.split("\n")
            if text.endswith("\n"):
                lines = lines[:-1]
        total_lines = len(lines)
        start_line = sym.get("attr_line", sym["line"]) if include_attributes else sym["line"]
        start_line = max(1, min(start_line, max(1, total_lines)))
        end_line = max(start_line, min(sym["end_line"], total_lines))
        body_lines = lines[start_line - 1:end_line]
        sym_text = "\n".join(body_lines) + ("\n" if body_lines else "")
        truncated = len(sym_text) > max_chars

        payload = {
            "path": relative,
            "sha256": version.sha256,
            "language": language,
            "name": sym["name"],
            "qualified": sym["qualified"],
            "kind": sym["kind"],
            "signature": sym["signature"],
            "start_line": start_line,
            "end_line": end_line,
            "total_lines": total_lines,
            "truncated": truncated,
            "text": sym_text[:max_chars],
        }
        if sym.get("parent"):
            payload["parent"] = sym["parent"]
        if extra:
            payload["overloads"] = [
                {
                    "line": item.get("attr_line", item["line"]) if include_attributes else item["line"],
                    "end_line": item["end_line"],
                    "signature": item["signature"],
                }
                for item in extra[:10]
            ]
        return payload, len(version.raw)

    def _read_for_edit(self, relative, expected_sha):
        if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise WorkspaceError("Передайте sha256 из результата read_file.")
        before = self._read(relative)
        if before.sha256 != expected_sha:
            raise WorkspaceError("Версия файла изменилась. Сначала прочитайте файл заново.")
        return before

    @staticmethod
    def _line_number_at(original: str, offset: int) -> int:
        return len(NEWLINE.findall(original, 0, offset)) + 1

    @staticmethod
    def _format_ambiguous_match_error(original: str, pattern: re.Pattern, *, prefix: str = "") -> str:
        hits: list[tuple[int, int]] = []
        pos = 0
        more = False
        while True:
            found = pattern.search(original, pos)
            if found is None:
                break
            if len(hits) >= 50:
                more = True
                break
            hits.append((found.start(), found.end()))
            pos = found.start() + 1

        count_lbl = f"{len(hits)}+ совпадений" if more else f"{len(hits)} совпадений"
        header = (
            f"{prefix}фрагмент old_text встречается несколько раз ({count_lbl}). Добавьте контекст:"
            if prefix
            else f"Фрагмент old_text встречается несколько раз ({count_lbl}). Добавьте контекст:"
        )
        orig_lines = NEWLINE.sub("\n", original).split("\n")
        details: list[str] = []
        for start, end in hits[:6]:
            s_line = Workspace._line_number_at(original, start)
            e_line = Workspace._line_number_at(original, max(start, end - 1))
            span_lbl = f"L{s_line}" if s_line == e_line else f"L{s_line}-L{e_line}"
            line_txt = orig_lines[s_line - 1].strip()[:100] if 1 <= s_line <= len(orig_lines) else ""
            prev_hint = ""
            for p_idx in range(s_line - 2, max(-1, s_line - 6), -1):
                cand = orig_lines[p_idx].strip()
                if cand and any(ch.isalnum() for ch in cand):
                    prev_hint = f" (после L{p_idx + 1} «{cand[:70]}»)"
                    break
            details.append(f"  {span_lbl}{prev_hint}: {line_txt}")
        if len(hits) > 6 or more:
            details.append("  ...")
        return header + "\n" + "\n".join(details)

    @staticmethod
    def _format_not_found_error(original: str, old: str, *, prefix: str = "") -> str:
        base = (
            f"{prefix}точный фрагмент old_text не найден в файле."
            if prefix
            else "Точный фрагмент old_text не найден в файле."
        )
        orig_lines = NEWLINE.sub("\n", original).split("\n")
        old_lines = NEWLINE.sub("\n", old).split("\n")
        non_empty = [(idx, ln.strip()) for idx, ln in enumerate(old_lines) if ln.strip()]
        if not non_empty or not orig_lines:
            return f"{base} (в файле {len(orig_lines)} строк)."

        head_candidates = non_empty[:6]
        long_candidates = [pair for pair in head_candidates if len(pair[1]) >= 6]
        anchor_rel_idx, anchor_strip = max(
            long_candidates or head_candidates,
            key=lambda pair: len(pair[1]),
        )
        anchor_low = anchor_strip.casefold()

        cand_indices = [i for i, ln in enumerate(orig_lines) if ln.strip() == anchor_strip]
        if not cand_indices and len(anchor_strip) >= 4:
            cand_indices = [i for i, ln in enumerate(orig_lines) if anchor_low in ln.casefold()]
        if not cand_indices and len(orig_lines) <= 4000:
            scored_lines: list[tuple[float, int]] = []
            for i, ln in enumerate(orig_lines):
                s = ln.strip()
                if not s:
                    continue
                sm = difflib.SequenceMatcher(None, anchor_low, s.casefold())
                if sm.quick_ratio() >= 0.55:
                    ratio = sm.ratio()
                    if ratio >= 0.55:
                        scored_lines.append((ratio, i))
            scored_lines.sort(reverse=True)
            cand_indices = [i for _, i in scored_lines[:5]]

        old_stripped = [ln.strip() for ln in old_lines]
        old_joined = "\n".join(old_stripped).casefold()
        best_score = 0.0
        best_start = -1
        ws_mismatch = False
        for cand_i in cand_indices[:25]:
            blk_start = max(0, cand_i - anchor_rel_idx)
            win = orig_lines[blk_start:blk_start + len(old_lines)]
            win_stripped = [ln.strip() for ln in win]
            if win_stripped == old_stripped:
                best_score = 1.0
                best_start = blk_start
                ws_mismatch = True
                break
            score = difflib.SequenceMatcher(None, old_joined, "\n".join(win_stripped).casefold()).ratio()
            if score > best_score:
                best_score = score
                best_start = blk_start

        if best_start < 0 or best_score < 0.45:
            return f"{base} (в файле {len(orig_lines)} строк)."

        ctx_start = max(0, best_start - 2)
        ctx_end = min(len(orig_lines), best_start + max(4, min(len(old_lines) + 2, 8)))
        if ctx_end - ctx_start > 10:
            ctx_end = ctx_start + 10
        snippet = "\n".join(f"  {i + 1}: {orig_lines[i][:140]}" for i in range(ctx_start, ctx_end))
        ws_note = " (вероятно отличие в отступах/пробелах)" if ws_mismatch else ""
        return (
            f"{base}{ws_note} Ближайший фрагмент (строки {ctx_start + 1}–{ctx_end} из {len(orig_lines)}):\n"
            f"{snippet}"
        )

    def prepare_edit(self, relative, expected_sha, old, new):
        if not isinstance(old, str) or not old or "\x00" in old:
            raise WorkspaceError("Укажите непустой фрагмент old_text без нулевых символов.")
        before = self._read_for_edit(relative, expected_sha)
        original = before.text
        pattern = re.compile(EXACT_NEWLINE.join(re.escape(piece) for piece in NEWLINE.split(old)))
        match = pattern.search(original)
        if match is None:
            raise WorkspaceError(self._format_not_found_error(original, old))
        if pattern.search(original, match.start() + 1):
            raise WorkspaceError(self._format_ambiguous_match_error(original, pattern))
        return self._prepare_change(relative, before, original, match.start(), match.end(), new)

    def prepare_batch_edit(self, relative, expected_sha, edits):
        if not isinstance(edits, (list, tuple)) or not 1 <= len(edits) <= 50:
            raise WorkspaceError("Передайте от 1 до 50 замен в edits.")
        before = self._read_for_edit(relative, expected_sha)
        original = before.text
        spans = []
        for idx, pair in enumerate(edits, 1):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise WorkspaceError(f"Правка #{idx}: ожидается пара (old_text, new_text).")
            old, new = pair
            if not isinstance(old, str) or not old or "\x00" in old:
                raise WorkspaceError(f"Правка #{idx}: укажите непустой old_text без нулевых символов.")
            if not isinstance(new, str) or "\x00" in new:
                raise WorkspaceError(f"Правка #{idx}: некорректный new_text.")
            pattern = re.compile(EXACT_NEWLINE.join(re.escape(piece) for piece in NEWLINE.split(old)))
            match = pattern.search(original)
            if match is None:
                raise WorkspaceError(self._format_not_found_error(original, old, prefix=f"Правка #{idx}: "))
            if pattern.search(original, match.start() + 1):
                raise WorkspaceError(
                    self._format_ambiguous_match_error(original, pattern, prefix=f"Правка #{idx}: ")
                )
            spans.append((match.start(), match.end(), new, idx))

        spans.sort(key=lambda item: (item[0], item[1]))
        for prev, curr in zip(spans, spans[1:]):
            if prev[1] > curr[0]:
                raise WorkspaceError(f"Правки #{prev[3]} и #{curr[3]} пересекаются в файле.")

        parts = []
        cursor = 0
        default_ending = NEWLINE.search(original)
        for start, end, new, _ in spans:
            parts.append(original[cursor:start])
            ending = NEWLINE.search(original, start, end) or default_ending
            parts.append(NEWLINE.sub(ending.group() if ending else "\n", new))
            cursor = end
        parts.append(original[cursor:])
        updated = "".join(parts)

        if updated == original:
            raise WorkspaceError("Предложенные правки не меняют содержимое файла.")
        marker, encoding = before.encoding
        after = marker + self._encode(updated, encoding)
        if len(after) > FILE_LIMIT:
            raise WorkspaceError(f"После правки размер файла превысит {FILE_LIMIT // (1024 * 1024)} МиБ.")

        before_lines = NEWLINE.sub("\n", original).split("\n")
        after_lines = NEWLINE.sub("\n", updated).split("\n")
        diff_lines = list(difflib.unified_diff(
            before_lines, after_lines, f"До · {relative}", f"После · {relative}", lineterm=""
        ))
        diff = "\n".join(diff_lines) if diff_lines else f"{relative}\nИзменяются только символы конца строки."
        if len(diff) > PREVIEW_LIMIT:
            raise WorkspaceError("Правка слишком большая для предпросмотра. Разбейте её на части.")
        return Edit(relative, before, after, diff)

    def prepare_line_edit(self, relative, expected_sha, start_line, end_line, new):
        if not 1 <= start_line <= end_line:
            raise WorkspaceError("Укажите диапазон строк в порядке возрастания.")
        if end_line - start_line >= MAX_EDIT_LINES:
            raise WorkspaceError(f"Правка затрагивает более {MAX_EDIT_LINES} строк. Разбейте её на части.")
        before = self._read_for_edit(relative, expected_sha)
        original = before.text
        boundaries = [0]
        for ending in islice(NEWLINE.finditer(original), end_line):
            boundaries.append(ending.end())
        if not original or boundaries[-1] != len(original):
            boundaries.append(len(original))
        if end_line >= len(boundaries):
            raise WorkspaceError(f"В файле {len(boundaries) - 1} строк.")
        start, end = boundaries[start_line - 1], boundaries[end_line]
        if new and original[start:end].endswith(("\r", "\n")) and not new.endswith(("\r", "\n")):
            new += "\n"
        return self._prepare_change(relative, before, original, start, end, new)

    @staticmethod
    def _encode(text, encoding):
        if "\x00" in text:
            raise WorkspaceError("Фрагменты не могут содержать нулевые символы.")
        try:
            return text.encode(encoding)
        except UnicodeEncodeError as exc:
            raise WorkspaceError("Текст содержит некорректные символы Unicode.") from exc

    def _prepare_change(self, relative, before, original, start, end, new):
        ending = NEWLINE.search(original, start, end) or NEWLINE.search(original)
        replacement = NEWLINE.sub(ending.group() if ending else "\n", new)
        updated = original[:start] + replacement + original[end:]
        if updated == original:
            raise WorkspaceError("Предложенная правка не меняет содержимое файла.")
        marker, encoding = before.encoding
        after = marker + self._encode(updated, encoding)
        if len(after) > FILE_LIMIT:
            raise WorkspaceError(f"После правки размер файла превысит {FILE_LIMIT // (1024 * 1024)} МиБ.")

        diff = self._preview(relative, original, updated, start, end, replacement)
        if len(diff) > PREVIEW_LIMIT:
            raise WorkspaceError("Правка слишком большая для предпросмотра. Разбейте её на части.")
        return Edit(relative, before, after, diff)

    @staticmethod
    def _preview(path, original, updated, start, end, replacement):
        before = NEWLINE.sub("\n", original)
        after = NEWLINE.sub("\n", updated)
        first = NEWLINE.sub("\n", original[:start]).count("\n")
        before_end = first + NEWLINE.sub("\n", original[start:end]).count("\n")
        after_end = first + NEWLINE.sub("\n", replacement).count("\n")
        window_start = max(0, first - 3)
        if before_end - first > MAX_EDIT_LINES or after_end - first > MAX_EDIT_LINES:
            raise WorkspaceError(f"Правка затрагивает более {MAX_EDIT_LINES} строк. Разбейте её на части.")
        before_lines = before.split("\n")[window_start:before_end + 4]
        after_lines = after.split("\n")[window_start:after_end + 4]
        diff_lines = difflib.unified_diff(
            before_lines, after_lines, f"До · {path}", f"После · {path}", lineterm=""
        )
        lines = list(diff_lines)
        # Line numbers in a unified diff are relative to the supplied window.
        for index, line in enumerate(lines):
            header = re.fullmatch(r"@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@", line)
            if header:
                old, old_count, new, new_count = header.groups()
                lines[index] = (f"@@ -{int(old) + window_start}{old_count or ''} "
                                f"+{int(new) + window_start}{new_count or ''} @@")
        if not lines:
            return f"{path}\nИзменяются только символы конца строки."
        return "\n".join(lines)

    @staticmethod
    @contextmanager
    def _stage(folder, data):
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=folder, prefix=".gemini-edit-",
                                             suffix=".tmp", delete=False) as stage:
                temp = Path(stage.name)
                stage.write(data)
                stage.flush()
                os.fsync(stage.fileno())
            yield temp
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def apply(self, edit):
        target = self._file(edit.path)
        with self._stage(target.parent, edit.after) as temp:
            current = self._read(edit.path)
            if (current.path != edit.before.path or current.raw != edit.before.raw or
                    self._signature(current.info) != self._signature(edit.before.info)):
                raise WorkspaceError("Файл изменился после предпросмотра. Прочитайте его заново.")
            if not current.info.st_mode & stat.S_IWRITE:
                raise WorkspaceError("Файл доступен только для чтения.")
            os.chmod(temp, stat.S_IMODE(current.info.st_mode))
            os.replace(temp, current.path)
        self._cache_invalidate(edit.path)
        return {
            "path": edit.path,
            "sha256": hashlib.sha256(edit.after).hexdigest(),
            "bytes": len(edit.after),
        }

    def preview_create_file(self, relative, text):
        data = self._encode(text, "utf-8")
        if len(data) > FILE_LIMIT:
            raise WorkspaceError(f"Размер файла превышает {FILE_LIMIT // (1024 * 1024)} МиБ.")
        self._new_target(relative)
        return {
            "path": relative,
            "written": False,
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        }

    def create_file(self, relative, text):
        data = self._encode(text, "utf-8")
        if len(data) > FILE_LIMIT:
            raise WorkspaceError(f"Размер файла превышает {FILE_LIMIT // (1024 * 1024)} МиБ.")
        target = self._new_target(relative)
        with self._stage(target.parent, data) as temp:
            destination = self._new_target(relative)
            if os.name == "nt":
                temp.rename(destination)
            else:
                os.link(temp, destination)
        self._cache_invalidate(relative)
        return {"path": relative, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

    def preview_create_directory(self, relative):
        self._new_target(relative)
        return {"path": relative, "written": False}

    def create_directory(self, relative):
        self._new_target(relative).mkdir()
        self._cache_invalidate(relative)
        return {"path": relative}

    def preview_move_file(self, relative, destination):
        self._file(relative)
        self._new_target(destination)
        return {"source": relative, "destination": destination, "written": False}

    def move_file(self, relative, destination):
        source = self._file(relative)
        target = self._new_target(destination)
        if os.name == "nt":
            source.rename(target)
        else:
            original = source.lstat()
            os.link(source, target, follow_symlinks=False)
            try:
                if not os.path.samestat(original, source.lstat()):
                    raise WorkspaceError("Исходный файл переместился во время операции.")
                source.unlink()
            except (WorkspaceError, OSError):
                if os.path.samestat(original, target.lstat()):
                    target.unlink()
                raise
        self._cache_invalidate(relative, destination)
        return {"source": relative, "destination": destination}
