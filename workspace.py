"""Scoped filesystem operations for a local project."""

import atexit
import base64
import codecs
from collections import OrderedDict, deque
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import difflib
import fnmatch
import hashlib
from itertools import chain, islice
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

from code_nav import detect_language, extract_outline, resolve_symbol
from outcomes import (
    tag_failure as _tag_failure,
    tag_filesystem_failure as _tag_filesystem_failure,
    tag_read_window_failure as _tag_read_window_failure,
)
from project_scopes import EMPTY_SCOPE, ProjectScope
from read_window import (
    ReadLineIndexCache, ReadWindowBuffer, ReadWindowError, VerifiedLargeLineCache,
    normalize_read_ranges, validate_read_options,
)
from unity_index import UnityProjectIndex, UnityVerificationError, normalize_guid


FILE_LIMIT = 8 * 1024 * 1024
IMAGE_FILE_LIMIT = 4 * 1024 * 1024
IMAGE_MAX_LIMIT = 8 * 1024 * 1024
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
SEARCH_YAML_MAX_BYTES = 48 * 1024 * 1024
SEARCH_WORKERS = 6
SEARCH_BATCH_SIZE = 48
SEARCH_RG_ENABLED = True
SEARCH_RG_MIN_ENTRIES = 64
SEARCH_RG_MIN_BYTE_LIMIT = 4 * 1024 * 1024
SEARCH_RG_BUDGETED_THRESHOLD = 64 * 1024 * 1024
SEARCH_RG_ARG_MAX_CHARS = 20_000
SEARCH_RG_ARG_MAX_FILES = 250
_RG_UNSUPPORTED_REGEX_RE = re.compile(
    r"\(\?(?:=|!|<=|<!|P=|\()|\\[1-9]|\\A|\\Z|\\z"
)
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
    ".git", ".next", ".venv", ".mcp_trash", "__pycache__", "node_modules", "vendor",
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
SEARCH_HEAVY_ASSET_EXTENSIONS = SEARCH_TIER2_EXTENSIONS | SEARCH_TIER3_EXTENSIONS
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

_RG_PATH_LOCK = threading.Lock()
_RG_PATH_CACHE: tuple[tuple[str, str, str], str | None] | None = None
_RUST_SEARCH_LOCK = threading.Lock()
_RUST_SEARCH_CACHE: tuple[str, object | None, str | None] | None = None
RUST_SEARCH_BATCH_SIZE = 256


def reset_ripgrep_cache() -> None:
    """Clear cached search backend resolution (Rust fastcore and ripgrep; useful in tests)."""
    global _RG_PATH_CACHE, _RUST_SEARCH_CACHE
    with _RG_PATH_LOCK:
        _RG_PATH_CACHE = None
    with _RUST_SEARCH_LOCK:
        _RUST_SEARCH_CACHE = None


def _rg_backend_mode() -> str:
    """Return 'auto', 'rust', 'ripgrep', or 'python' based on environment settings."""
    if os.environ.get("MCP_DISABLE_RG", "").strip().casefold() in ("1", "true", "yes", "on"):
        return "python"
    raw = os.environ.get("MCP_SEARCH_BACKEND", "").strip().casefold()
    if raw in ("python", "py", "builtin"):
        return "python"
    if raw in ("rust", "native", "fastcore"):
        return "rust"
    if raw in ("ripgrep", "rg"):
        return "ripgrep"
    return "auto"


def _get_native_search() -> tuple[object | None, str | None]:
    """Return (_mcp_fastcore.search_files, version) when native Rust search is enabled and compiled."""
    global _RUST_SEARCH_CACHE
    mode = _rg_backend_mode()
    if mode in ("python", "ripgrep"):
        return None, None
    with _RUST_SEARCH_LOCK:
        if _RUST_SEARCH_CACHE is not None and _RUST_SEARCH_CACHE[0] == mode:
            return _RUST_SEARCH_CACHE[1], _RUST_SEARCH_CACHE[2]
    fn: object | None = None
    ver: str | None = None
    try:
        import _mcp_fastcore  # type: ignore[import-not-found]

        cand = getattr(_mcp_fastcore, "search_files", None)
        if callable(cand):
            fn = cand
            ver = str(getattr(_mcp_fastcore, "__version__", "") or "") or None
    except Exception:
        fn = None
        ver = None
    with _RUST_SEARCH_LOCK:
        _RUST_SEARCH_CACHE = (mode, fn, ver)
    return fn, ver


def _find_ripgrep() -> str | None:
    """Locate ripgrep (rg) executable safely with env-aware caching."""
    global _RG_PATH_CACHE
    if not SEARCH_RG_ENABLED:
        return None
    mode = _rg_backend_mode()
    if mode in ("python", "rust"):
        return None
    env_key = (
        os.environ.get("MCP_RG_PATH", "").strip(),
        os.environ.get("MCP_SEARCH_BACKEND", "").strip(),
        os.environ.get("MCP_DISABLE_RG", "").strip(),
    )
    with _RG_PATH_LOCK:
        if _RG_PATH_CACHE is not None and _RG_PATH_CACHE[0] == env_key:
            return _RG_PATH_CACHE[1]

    resolved: str | None = None
    explicit = env_key[0]
    if explicit:
        cand = Path(explicit)
        if cand.is_file():
            resolved = str(cand)
    else:
        exe_name = "rg.exe" if os.name == "nt" else "rg"
        bundled = Path(__file__).resolve().parent / "bin" / exe_name
        if bundled.is_file():
            resolved = str(bundled)
        else:
            found = shutil.which("rg")
            if found:
                resolved = found
            elif os.name == "nt":
                extra_candidates = [Path.home() / ".cargo" / "bin" / "rg.exe"]
                local_app = os.environ.get("LOCALAPPDATA", "").strip()
                if local_app:
                    extra_candidates.append(Path(local_app) / "Microsoft" / "WinGet" / "Links" / "rg.exe")
                for cand in extra_candidates:
                    try:
                        if cand.is_file():
                            resolved = str(cand)
                            break
                    except OSError:
                        continue

    with _RG_PATH_LOCK:
        _RG_PATH_CACHE = (env_key, resolved)
    return resolved


def _native_search_supports_files_only(rust_fn: object | None) -> bool:
    if rust_fn is None:
        return False
    try:
        import _mcp_fastcore  # type: ignore[import-not-found]

        if getattr(_mcp_fastcore, "search_files", None) is rust_fn:
            info_fn = getattr(_mcp_fastcore, "backend_info", None)
            if callable(info_fn):
                caps = info_fn().get("capabilities") or ()
                return "search_files_only" in caps
    except Exception:
        pass
    try:
        import inspect

        sig = inspect.signature(rust_fn)  # type: ignore[arg-type]
        return "files_only" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        return False


def search_backend_info() -> dict:
    """Return active search_text backend diagnostics (rust -> ripgrep -> python)."""
    mode = _rg_backend_mode()
    rust_fn, rust_ver = _get_native_search()
    rg_path = _find_ripgrep()
    if rust_fn is not None:
        backend = "rust"
    elif rg_path:
        backend = "ripgrep"
    else:
        backend = "python"
    return {
        "backend": backend,
        "mode": mode,
        "rust_available": bool(rust_fn),
        "rust_files_only": _native_search_supports_files_only(rust_fn),
        "rust_version": rust_ver,
        "rg_enabled": bool(SEARCH_RG_ENABLED),
        "rg_available": bool(rg_path),
        "rg_path": rg_path,
        "min_entries": SEARCH_RG_MIN_ENTRIES,
    }


def _rg_ext_glob(extensions: frozenset[str] | set[str], *, negate: bool = False) -> str | None:
    """Build a compact ripgrep brace glob like '*.{cs,py}' or '!*.{png,jpg}'."""
    clean = sorted(ext[1:] for ext in extensions if ext.startswith(".") and len(ext) > 1)
    if not clean:
        return None
    prefix = "!" if negate else ""
    if len(clean) == 1:
        return f"{prefix}*.{clean[0]}"
    return f"{prefix}*.{{{','.join(clean)}}}"


def _rg_supports_queries(raw_queries: tuple[str, ...], *, regex: bool) -> bool:
    if not regex:
        return True
    for raw_q in raw_queries:
        if _RG_UNSUPPORTED_REGEX_RE.search(raw_q):
            return False
    return True


def _chunk_rg_file_args(
    rel_files: list[str],
    *,
    max_chars: int | None = None,
    max_files: int | None = None,
) -> list[list[str]]:
    """Split relative file paths into Windows-safe argv chunks."""
    if not rel_files:
        return []
    eff_max_chars = SEARCH_RG_ARG_MAX_CHARS if max_chars is None else max_chars
    eff_max_files = SEARCH_RG_ARG_MAX_FILES if max_files is None else max_files
    chunks: list[list[str]] = []
    current: list[str] = []
    cur_chars = 0
    for path_str in rel_files:
        # Reserve space for quotes + separator in CreateProcess command line
        add_chars = len(path_str) + 4
        if current and (len(current) >= eff_max_files or cur_chars + add_chars > eff_max_chars):
            chunks.append(current)
            current = []
            cur_chars = 0
        current.append(path_str)
        cur_chars += add_chars
    if current:
        chunks.append(current)
    return chunks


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


class _ExcludedPath(WorkspaceError):
    """A hidden directory or one of its descendants, even if not created yet."""


def is_link(info):
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _file_name_extension(name: str) -> str:
    """Return the extension of a basename with splitext's leading-dot behavior."""
    dot = name.rfind(".")
    if dot <= 0 or (name[0] == "." and not name[:dot].lstrip(".")):
        return ""
    return name[dot:]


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
    match_mode: str | None = None
    match_modes: tuple[str, ...] = ()


@dataclass(frozen=True)
class DirtyCsRevision:
    """Private to a Workspace; retain neither the source nor an open file."""
    revision: int
    sha256: str
    _owner: object
    _file_identity: tuple[int, int]
    _size: int


class DirtyCsChanged(WorkspaceError):
    """Pending C# writes changed during a scoped read."""


_READ_LINE_INDEX = ReadLineIndexCache()
_LARGE_READ_LINE_INDEX = VerifiedLargeLineCache()
_READ_TAIL_CACHE_BYTES = 4 * 1024 * 1024


@contextmanager
def _work_phase(sink, name: str):
    if sink is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        sink(name, (time.perf_counter() - started) * 1000.0)


class _WindowReadStream:
    """Count bytes pulled from the file, including any bounded fallback pass."""

    def __init__(self, file, size: int, max_scan_bytes: int | None, deadline: float | None,
                 on_read=None, phase_sink=None):
        self.file = file
        self.size = size
        self.max_scan_bytes = max_scan_bytes
        self.deadline = deadline
        self.on_read = on_read
        self.phase_sink = phase_sink
        self.input_bytes = 0

    def seek(self, offset: int):
        return self.file.seek(offset)

    def read(self, limit: int) -> bytes:
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise WorkspaceError("Чтение не завершилось до истечения времени запроса.")
        if self.max_scan_bytes is not None:
            remaining = self.max_scan_bytes - self.input_bytes
            if remaining <= 0:
                if self.file.tell() >= self.size:
                    return b""
                raise WorkspaceError("Превышен бюджет чтения файла для диапазонов.")
            limit = min(limit, remaining)
        with _work_phase(self.phase_sink, "source_read"):
            chunk = self.file.read(limit)
        self.input_bytes += len(chunk)
        if chunk and self.on_read is not None:
            self.on_read(len(chunk))
        return chunk


class Workspace:
    def __init__(
        self,
        root,
        *,
        filter_secrets: bool = False,
        scope: ProjectScope | None = None,
        scope_provider=None,
    ):
        self.root = Path(root).resolve(strict=True)
        root_info = self.root.stat()
        if not stat.S_ISDIR(root_info.st_mode):
            raise WorkspaceError("Выберите папку с файлами.")
        self.root_identity = (root_info.st_dev, root_info.st_ino)
        self.filter_secrets = bool(filter_secrets)
        self._static_scope: ProjectScope = scope if isinstance(scope, ProjectScope) else EMPTY_SCOPE
        self._scope_provider = scope_provider
        self._search_cache_lock = threading.Lock()
        # Keyed by rel_name -> (st_mtime_ns, st_size, raw_or_none, raw_len).
        # Note: st_ctime_ns is intentionally omitted because on Windows DirEntry.stat()
        # reports creation time from WIN32_FIND_DATA while os.fstat() reports change time.
        self._search_cache: OrderedDict[str, tuple[int, int, bytes | None, int]] = OrderedDict()
        self._search_cache_bytes = 0
        self._outline_cache: OrderedDict[tuple[str, bool, bool], tuple[int, int, dict]] = OrderedDict()
        # A directory holds either a full listing or one suffix-filtered listing.
        # The empty suffix key denotes a full listing; filtered entries retain
        # placeholders so enumeration order and scan-budget accounting agree.
        self._dir_cache: OrderedDict[str, tuple[float, tuple[tuple, ...], tuple[str, ...]]] = OrderedDict()
        # Key by native path semantics; preserve spelling for the legacy list.
        self._dirty_cs_files: dict[str, tuple[str, int]] = {}
        self._dirty_cs_owner = object()
        self._dirty_cs_revision = 0  # Never reset, even on clear/delete/recreate.
        # Lazy Unity GUID & YAML reference index (Rust _mcp_fastcore or Python fallback)
        self._unity_index: UnityProjectIndex | None = None

    def set_scope(self, scope: ProjectScope | None) -> None:
        self._static_scope = scope if isinstance(scope, ProjectScope) else EMPTY_SCOPE

    def set_scope_provider(self, provider) -> None:
        self._scope_provider = provider

    def active_scope(self) -> ProjectScope:
        provider = self._scope_provider
        if provider is not None:
            try:
                loaded = provider(self.root)
                if isinstance(loaded, ProjectScope):
                    return loaded
            except Exception as error:
                raise WorkspaceError("Не удалось проверить область проекта.") from error
            raise WorkspaceError("Некорректная область проекта.")
        return self._static_scope

    @staticmethod
    def _norm_cache_key(relative: str) -> str:
        key = relative.replace("\\", "/").strip("/")
        while key.startswith("./"):
            key = key[2:].lstrip("/")
        return key

    def _mark_dirty_cs(self, *paths: str, removed: tuple[str, ...] = ()) -> None:
        with self._search_cache_lock:
            for rel in removed:
                self._dirty_cs_files.pop(os.path.normcase(self._norm_cache_key(rel)), None)
            for rel in paths:
                key = self._norm_cache_key(rel)
                if key.casefold().endswith(".cs"):
                    self._dirty_cs_revision += 1
                    self._dirty_cs_files[os.path.normcase(key)] = (key, self._dirty_cs_revision)

    def _unmark_dirty_cs(self, *paths: str) -> None:
        self._mark_dirty_cs(removed=paths)

    def _dirty_cs_marks(self) -> dict[str, int]:
        with self._search_cache_lock:
            return dict(self._dirty_cs_files.values())

    def dirty_cs_files(self) -> list[str]:
        return sorted(self._dirty_cs_marks())

    def clear_dirty_cs(self, paths: list[str] | set[str] | tuple[str, ...] | None = None) -> None:
        if paths is None:
            with self._search_cache_lock:
                self._dirty_cs_files.clear()
        else:
            self._unmark_dirty_cs(*paths)

    def _read_dirty_cs_revision(self, path, revision, on_read, *, expected_size=None) -> DirtyCsRevision:
        # Scoped, stable bytes; never use the search cache.
        version = self._read(path, expected_size=expected_size)
        if on_read is not None:
            on_read(path, version)
        return DirtyCsRevision(revision, version.sha256, self._dirty_cs_owner,
                               (version.info.st_dev, version.info.st_ino), len(version.raw))

    def snapshot_dirty_cs(self, *, on_read=None) -> dict[str, DirtyCsRevision]:
        """Pass the exact FileVersion to optional syntax/I/O checks outside the lock."""
        marks = self._dirty_cs_marks()
        snapshot = {path: self._read_dirty_cs_revision(path, marks[path], on_read)
                    for path in sorted(marks)}
        if marks != self._dirty_cs_marks():
            raise DirtyCsChanged("Pending C# writes changed during preflight.")
        return snapshot

    def acknowledge_dirty_cs(self, snapshot: dict[str, DirtyCsRevision], *,
                             on_read=None, reserve_bytes=None) -> list[str]:
        """After verified compilation, consume only unchanged writes from this Workspace.

        Reserve the read budget before I/O. Any optional observers run in a
        separate pass before fingerprinting. Commit the in-memory marks only
        after all reads succeed. This cannot lock out external filesystem writers.
        """
        marks = self._dirty_cs_marks()
        candidates = [(path, old) for path, old in snapshot.items()
                      if old._owner is self._dirty_cs_owner and marks.get(path) == old.revision]
        if candidates and reserve_bytes is not None:
            passes = 1 if on_read is None else 2
            reserve_bytes(passes * sum(old._size for _, old in candidates))

        def matches(path, old, observer):
            try:
                return self._read_dirty_cs_revision(path, old.revision, observer,
                                                    expected_size=old._size) == old
            except DirtyCsChanged:
                return False

        if on_read is not None:
            candidates = [(path, old) for path, old in candidates if matches(path, old, on_read)]
        # A version mismatch skips that path. A scoped read failure must abort
        # the entire operation before any mark has been removed.
        verified = [(path, os.path.normcase(path), old.revision)
                    for path, old in candidates if matches(path, old, None)]
        cleared = []
        with self._search_cache_lock:
            for path, key, revision in verified:
                if self._dirty_cs_files.get(key) == (path, revision):
                    del self._dirty_cs_files[key]
                    cleared.append(path)
        return sorted(cleared)

    def _get_unity_index(self) -> UnityProjectIndex:
        with self._search_cache_lock:
            idx = self._unity_index
            if idx is None:
                idx = UnityProjectIndex(self.root)
                self._unity_index = idx
            return idx

    def _check_index_path(self, query: str) -> None:
        # The index accepts ./ prefixes, suffix queries and .meta paths.
        # Check the asset path before either backend treats it as an explicit file.
        path = query.strip().replace("\\", "/").strip("/")
        while path.startswith("./"):
            path = path[2:]
        if path.casefold().endswith(".meta"):
            path = path[:-5]
        if path:
            self._target(path, missing_leaf=True, allow_missing_parents=True)

    @staticmethod
    def _hide_excluded_asset(asset: dict, scope: ProjectScope) -> bool:
        path = asset.get("path")
        if path and scope.is_dir_excluded(path.replace("\\", "/").casefold()):
            asset.update(found=False, path=None, meta_path=None, kind=None, builtin=False)
            return True
        return False

    @staticmethod
    def _require_verified_unity_option(verify_content: bool, auto_refresh: bool) -> bool:
        if not isinstance(verify_content, bool):
            raise WorkspaceError("verify_content must be a bool.")
        if verify_content and not auto_refresh:
            raise WorkspaceError("verify_content requires a fresh index observation.")
        return verify_content

    def _run_verified_unity(
        self, operation: str, value=None, *, path_prefix: str = "", max_results: int = 100,
        verification_budget=None, verify_paths=None,
    ) -> dict:
        scope = self.active_scope()
        kwargs = {}
        if verify_paths is not None:
            kwargs["asset_paths"] = verify_paths
        if verification_budget is not None:
            byte_budget, deadline, on_read = verification_budget
            kwargs.update(byte_budget=byte_budget, deadline=deadline, on_read=on_read)
        try:
            result = self._get_unity_index().verified_query(
                operation, value, scope=scope, approve=self._target,
                path_prefix=path_prefix, max_results=max_results, **kwargs,
            )
        except UnityVerificationError as exc:
            if exc.reason in {"byte_limit", "file_limit", "entry_limit", "reference_limit", "deadline"}:
                category = "LIMIT_EXCEEDED"
            elif exc.reason in {"changed_during_scan", "changed_during_read"}:
                category = "VERSION_MISMATCH"
            elif exc.reason in {"unsupported_file", "targeted_scope_denied"}:
                category = "ACCESS_DENIED"
            elif exc.reason == "invalid_verify_paths":
                category = "INVALID_ARGUMENT"
            else:
                category = "VERSION_UNAVAILABLE"
            raise _tag_failure(WorkspaceError(str(exc)), category) from None
        if self.active_scope() != scope:
            raise _tag_failure(WorkspaceError("Workspace scope changed during index verification."),
                               "VERSION_MISMATCH")
        return result

    def unity_resolve_guid(
        self, guid: str, *, auto_refresh: bool = True, verify_content: bool = False,
        verification_budget=None, verify_paths=None,
    ) -> dict:
        if not isinstance(guid, str) or not guid.strip():
            raise WorkspaceError("Укажите непустой GUID.")
        if verify_paths is not None and verify_content is not True:
            raise _tag_failure(WorkspaceError("verify_paths requires verify_content=True."), "INVALID_ARGUMENT")
        if self._require_verified_unity_option(verify_content, auto_refresh):
            return self._run_verified_unity(
                "resolve_guid", guid, verification_budget=verification_budget, verify_paths=verify_paths,
            )
        result = self._get_unity_index().resolve_guid(guid, auto_refresh=auto_refresh)
        self._hide_excluded_asset(result, self.active_scope())
        return result

    def unity_resolve_guids(
        self, guids, *, auto_refresh: bool = True, verify_content: bool = False,
        verification_budget=None, verify_paths=None,
    ) -> dict:
        if not isinstance(guids, (list, tuple)) or not 1 <= len(guids) <= 500:
            raise WorkspaceError("Укажите список от 1 до 500 GUID.")
        clean_guids: list[str] = []
        for g in guids:
            if not isinstance(g, str) or not g.strip():
                raise WorkspaceError("Каждый GUID в списке должен быть непустой строкой.")
            clean_guids.append(g.strip())
        if verify_paths is not None and verify_content is not True:
            raise _tag_failure(WorkspaceError("verify_paths requires verify_content=True."), "INVALID_ARGUMENT")
        if self._require_verified_unity_option(verify_content, auto_refresh):
            return self._run_verified_unity(
                "resolve_guids", clean_guids, verification_budget=verification_budget, verify_paths=verify_paths,
            )
        result = self._get_unity_index().resolve_guids(clean_guids, auto_refresh=auto_refresh)
        scope = self.active_scope()
        for asset in result["results"].values():
            if self._hide_excluded_asset(asset, scope):
                result["found"] -= 1
                result["missing"] += 1
        return result

    def unity_find_refs(
        self,
        path_or_guid: str,
        *,
        path: str = "",
        max_results: int = 100,
        auto_refresh: bool = True,
        verify_content: bool = False,
        verification_budget=None,
    ) -> dict:
        if not isinstance(path_or_guid, str) or not path_or_guid.strip():
            raise WorkspaceError("Укажите путь к ассету или 32-символьный GUID.")
        if not isinstance(path, str):
            raise WorkspaceError("path должен быть строкой.")
        if not isinstance(max_results, int) or isinstance(max_results, bool) or not 1 <= max_results <= 5000:
            raise WorkspaceError("max_results должен быть целым числом от 1 до 5000.")
        self._check_index_path(path)
        if normalize_guid(path_or_guid) is None:
            self._check_index_path(path_or_guid)
        if self._require_verified_unity_option(verify_content, auto_refresh):
            return self._run_verified_unity(
                "find_refs", path_or_guid, path_prefix=path, max_results=max_results,
                verification_budget=verification_budget,
            )
        scope = self.active_scope()
        result = self._get_unity_index().find_refs(
            path_or_guid,
            path_prefix=path,
            max_results=max_results,
            auto_refresh=auto_refresh,
            scope=scope,
        )
        # A GUID or a short suffix may resolve to a hidden asset.
        target = result.get("target")
        if target and scope.is_dir_excluded((target.get("path") or "").replace("\\", "/").casefold()):
            result.update(found=False, target=None, refs=[], total_refs=0, truncated=False)
        return result

    def unity_missing_refs(
        self,
        *,
        path: str = "",
        max_results: int = 200,
        auto_refresh: bool = True,
        verify_content: bool = False,
        verification_budget=None,
    ) -> dict:
        if not isinstance(path, str):
            raise WorkspaceError("path должен быть строкой.")
        if not isinstance(max_results, int) or isinstance(max_results, bool) or not 1 <= max_results <= 5000:
            raise WorkspaceError("max_results должен быть целым числом от 1 до 5000.")
        self._check_index_path(path)
        if self._require_verified_unity_option(verify_content, auto_refresh):
            return self._run_verified_unity(
                "missing_refs", path_prefix=path, max_results=max_results,
                verification_budget=verification_budget,
            )
        return self._get_unity_index().missing_refs(
            path_prefix=path,
            max_results=max_results,
            auto_refresh=auto_refresh,
            scope=self.active_scope(),
        )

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

    def _cache_get_dir(
        self, rel_dir: str, now: float, *, suffix_filter: tuple[str, ...] = (),
    ) -> tuple[tuple, ...] | None:
        if DIR_CACHE_TTL_SECONDS <= 0 or DIR_CACHE_MAX_DIRS <= 0:
            return None
        with self._search_cache_lock:
            entry = self._dir_cache.get(rel_dir)
            if entry is None:
                return None
            expires_at, items, cached_filter = entry
            if now >= expires_at:
                self._dir_cache.pop(rel_dir, None)
                return None
            if cached_filter and cached_filter != suffix_filter:
                return None
            self._dir_cache.move_to_end(rel_dir)
            return items

    def _cache_put_dir(
        self,
        rel_dir: str,
        folder_mtime_ns: int,
        items: tuple[tuple, ...],
        now: float,
        now_ns: int,
        *,
        suffix_filter: tuple[str, ...] = (),
    ) -> None:
        if DIR_CACHE_TTL_SECONDS <= 0 or DIR_CACHE_MAX_DIRS <= 0:
            return
        if DIR_CACHE_MIN_AGE_NS > 0 and (now_ns - folder_mtime_ns) < DIR_CACHE_MIN_AGE_NS:
            return
        expires_at = now + DIR_CACHE_TTL_SECONDS
        with self._search_cache_lock:
            if suffix_filter:
                previous = self._dir_cache.get(rel_dir)
                if previous is not None and previous[0] > now and not previous[2]:
                    return  # Do not displace a full listing published concurrently.
            self._dir_cache.pop(rel_dir, None)
            self._dir_cache[rel_dir] = (expires_at, items, suffix_filter)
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
        suffix_filter: tuple[str, ...] = (),
    ) -> tuple[tuple[tuple, ...], bool, bool]:
        """Return full or suffix-filtered entries, retaining scanned positions."""
        cached = self._cache_get_dir(folder_rel, now, suffix_filter=suffix_filter)
        if cached is not None:
            if len(cached) > remaining_scan:
                return cached[:remaining_scan], True, False
            return cached, False, False

        items: list[tuple] = []
        hit_scan_limit = False
        hit_deadline = False
        omitted_file_records = False
        count = 0
        rel_prefix = f"{folder_rel}/" if folder_rel else ""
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
                        rel_dir = rel_prefix + name
                        items.append(("d", entry_folded, name, entry_path, rel_dir, info.st_mtime_ns))
                        continue
                    # Skip non-candidates before allocating file records or
                    # asking for their metadata. Directory guards ran above.
                    if suffix_filter and not entry_folded.endswith(suffix_filter):
                        omitted_file_records = True
                        items.append(("s",))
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
                    ext = _file_name_extension(entry_folded)
                    is_dev = bool(DEVICE_NAME.fullmatch(name.split(".", 1)[0].rstrip()))
                    nlink_ok = info.st_nlink in (0, 1)
                    items.append((
                        "f",
                        entry_folded,
                        name,
                        ext,
                        entry.path,
                        rel_prefix + name,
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
            # If the suffix eliminated nothing, any consumer can use this full inventory.
            self._cache_put_dir(
                folder_rel, folder_mtime_ns, result_tuple, now, now_ns,
                suffix_filter=suffix_filter if omitted_file_records else (),
            )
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

    def _check_resolved_target(self, existing: Path, scope: ProjectScope, remaining=()):
        resolved = existing.resolve(strict=True)
        if not resolved.is_relative_to(self.root):
            raise _tag_failure(WorkspaceError("Путь находится вне рабочей папки."), 'ACCESS_DENIED')
        if scope.excluded_dirs:
            # Windows can expand an 8.3 alias in an existing parent. Include
            # pending components so that creation cannot bypass the exclusion.
            canonical = resolved.relative_to(self.root).joinpath(*remaining)
            if scope.is_dir_excluded(canonical.as_posix().casefold()):
                raise _tag_failure(_ExcludedPath("Доступ к скрытой папке запрещён областью проекта."), 'ACCESS_DENIED')

    def _target(self, relative, *, missing_leaf=False, allow_missing_parents=False):
        if not isinstance(relative, str) or not 1 <= len(relative) <= 1024:
            raise WorkspaceError("Укажите относительный путь к файлу.")
        parts = [] if relative == "." else re.split(r"[/\\]", relative)
        scope = self.active_scope()
        # Scene selection filters discovery only. Folder exclusions also
        # apply to explicit paths, before probing the disk or any file cache.
        if scope.is_dir_excluded("/".join(parts).casefold()):
            raise _tag_failure(_ExcludedPath("Доступ к скрытой папке запрещён областью проекта."), 'ACCESS_DENIED')
        current = self.root
        root_info = current.lstat()
        if (is_link(root_info) or
                (root_info.st_dev, root_info.st_ino) != self.root_identity):
            raise WorkspaceError("Рабочая папка изменилась. Выберите её заново.")
        info = root_info
        missing_from = None
        for index, part in enumerate(parts):
            if (not part or part.endswith((" ", ".")) or
                    re.search(r'[<>:"|?*\x00-\x1f]', part) or
                    DEVICE_NAME.fullmatch(part.split(".", 1)[0].rstrip())):
                raise WorkspaceError("Используйте путь к файлу внутри рабочей папки.")
            if part.casefold() == ".git":
                raise _tag_failure(WorkspaceError("Служебная папка .git недоступна."), 'ACCESS_DENIED')
            current = current / part
            if missing_from is not None:
                if self.filter_secrets:
                    if index < len(parts) - 1 and is_sensitive_directory(current):
                        raise WorkspaceError("Доступ к чувствительной папке запрещён в режиме диагностики.")
                    if index == len(parts) - 1 and is_sensitive_file_name(part):
                        raise WorkspaceError("Доступ к чувствительному файлу запрещён в режиме диагностики.")
                continue
            try:
                info = current.lstat()
            except PermissionError as exc:
                _tag_filesystem_failure(exc)
                raise
            except FileNotFoundError as exc:
                if missing_leaf:
                    self._check_resolved_target(current.parent, scope, parts[index:])
                if missing_leaf and index == len(parts) - 1:
                    if self.filter_secrets and is_sensitive_file_name(part):
                        raise WorkspaceError("Доступ к чувствительному файлу запрещён в режиме диагностики.")
                    return current, None
                if missing_leaf and allow_missing_parents:
                    if self.filter_secrets and is_sensitive_directory(current):
                        raise WorkspaceError("Доступ к чувствительной папке запрещён в режиме диагностики.")
                    missing_from = index
                    continue
                _tag_filesystem_failure(exc)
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
        if missing_from is not None:
            return current, None
        self._check_resolved_target(current, scope)
        return current, info

    def _new_target(self, relative, *, create_parents=False):
        path, info = self._target(
            relative,
            missing_leaf=True,
            allow_missing_parents=bool(create_parents),
        )
        if info is not None:
            raise WorkspaceError("Путь назначения уже существует.")
        return path

    def _missing_parent_rel_dirs(self, target: Path) -> list[str]:
        rel_parent = target.parent.relative_to(self.root)
        missing: list[str] = []
        current = self.root
        for part in rel_parent.parts:
            current = current / part
            try:
                current.lstat()
            except FileNotFoundError:
                missing.append(current.relative_to(self.root).as_posix())
        return missing

    def _ensure_missing_parents(self, target: Path) -> list[str]:
        rel_parent = target.parent.relative_to(self.root)
        created: list[str] = []
        current = self.root
        for part in rel_parent.parts:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                if not current.parent.resolve(strict=True).is_relative_to(self.root):
                    raise WorkspaceError("Папка назначения находится вне проекта.")
                current.mkdir(exist_ok=True)
                info = current.lstat()
                if is_link(info) or not stat.S_ISDIR(info.st_mode):
                    raise WorkspaceError("Часть пути к файлу должна быть папкой.")
                created.append(current.relative_to(self.root).as_posix())
                continue
            if is_link(info):
                raise WorkspaceError("Ссылки и точки подключения недоступны.")
            if not stat.S_ISDIR(info.st_mode):
                raise WorkspaceError("Часть пути к файлу должна быть папкой.")
        return created

    def _file(self, relative):
        try:
            path, info = self._target(relative)
        except FileNotFoundError as error:
            suggestions = self._similar_files(relative)
            if not suggestions:
                raise
            missing = FileNotFoundError(
                error.errno, "Файл не найден. Похожие файлы: " + ", ".join(suggestions), relative
            )
            _tag_filesystem_failure(missing)
            raise missing from None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
        return path

    def _similar_files(self, relative: str) -> list[str]:
        """Suggest only visible, readable siblings. Never substitute a path."""
        parent, _, name = relative.replace("\\", "/").rpartition("/")
        wanted = name.casefold()
        stem = Path(wanted.removesuffix(".meta")).stem
        if not stem or len(wanted) > 255:
            return []
        ranked = []
        try:
            folder = self._directory(parent or ".")
            for path, is_dir in self._entries(folder, skip_dependencies=True,
                                              scope=self.active_scope(), scan_limit=1500):
                if is_dir:
                    continue
                candidate = path.name.casefold()
                same_stem = Path(candidate.removesuffix(".meta")).stem == stem
                if not same_stem and candidate[:1] != wanted[:1]:
                    continue
                score = difflib.SequenceMatcher(None, wanted, candidate).ratio()
                if same_stem or score >= 0.75:
                    ranked.append((not same_stem, candidate.endswith(".meta") != wanted.endswith(".meta"),
                                   -score, path.relative_to(self.root).as_posix()))
        except (OSError, WorkspaceError):
            return []
        suggestions = []
        for *_, candidate in sorted(ranked):
            try:
                # Windows DirEntry.stat() may report zero for st_nlink.
                if self.exists(candidate, kind="file"):
                    suggestions.append(candidate)
                    if len(suggestions) == 3:
                        break
            except (WorkspaceError, OSError):
                continue
        return suggestions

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
        except (FileNotFoundError, _ExcludedPath):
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

    def _entries(self, folder, *, skip_dependencies, scope: ProjectScope | None = None, scan_limit=None):
        entries = []
        has_scope = scope is not None and not scope.is_empty
        folder_rel = "" if folder == self.root else folder.relative_to(self.root).as_posix()
        rel_prefix = f"{folder_rel}/" if folder_rel else ""
        with os.scandir(folder) as stream:
            for entry in islice(stream, scan_limit):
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
                if has_scope:
                    rel_folded = (rel_prefix + entry.name).casefold()
                    if is_dir and scope.is_dir_excluded(rel_folded):
                        continue
                    if is_reg and scope.is_file_excluded(rel_folded):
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

    def _inventory(self, folder, depth, scope: ProjectScope | None = None):
        pending = deque([(folder, depth)])
        while pending:
            current, remaining = pending.popleft()
            current = self._directory(current.relative_to(self.root).as_posix())
            for path, directory in self._entries(current, skip_dependencies=depth > 1, scope=scope):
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
        scope = self.active_scope()
        has_scope = not scope.is_empty
        folder_rel = "" if folder == self.root else folder.relative_to(self.root).as_posix()
        if has_scope and folder_rel and scope.is_dir_excluded(folder_rel.casefold()):
            return {"path": relative, "entries": [], "next_offset": None, "scope_applied": True}
        inventory = self._inventory(folder, depth, scope=scope if has_scope else None)
        if depth > 1:
            inventory = islice(inventory, INVENTORY_LIMIT + 1)
        entries = list(islice(inventory, offset, offset + page_size + 1))
        limited = depth > 1 and offset + len(entries) > INVENTORY_LIMIT
        count = min(page_size, INVENTORY_LIMIT - offset) if limited else page_size
        result = {"path": relative, "entries": entries[:count],
                  "next_offset": offset + page_size if len(entries) > page_size and not limited else None}
        if limited:
            result["truncated"] = True
        if has_scope:
            result["scope_applied"] = True
        return result

    def search_text(
        self,
        relative,
        query,
        pattern="*",
        max_matches=50,
        *,
        regex=False,
        exclude=(),
        max_per_file=None,
        max_bytes=None,
        files_only=False,
    ):
        result, _ = self.search_text_with_bytes(
            relative,
            query,
            pattern,
            max_matches,
            regex=regex,
            exclude=exclude,
            max_per_file=max_per_file,
            max_bytes=max_bytes,
            files_only=files_only,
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
    def _directory_suffix_filter(match_all, fast_suffixes, glob_patterns) -> tuple[str, ...]:
        # Shared by the two in-process directory consumers. A mixed or
        # unrestricted glob needs the normal full inventory.
        return tuple(sorted(set(fast_suffixes))) if not match_all and not glob_patterns else ()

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

    def _dir_meets_rg_threshold(
        self,
        target: Path,
        target_rel: str,
        target_mtime_ns: int,
        min_entries: int,
        deadline: float,
    ) -> bool:
        """Fast bounded dir-cache-backed probe to skip subprocess startup cost on tiny directories."""
        if min_entries <= 0:
            return True
        pending = deque([(target, target_rel, target_mtime_ns)])
        now_mono = time.monotonic()
        now_ns = time.time_ns()
        seen = 0
        while pending:
            if time.monotonic() > deadline:
                return False
            folder, folder_rel, folder_mtime_ns = pending.popleft()
            try:
                dir_entries, hit_scan_limit, hit_dl = self._scan_dir_entries(
                    folder,
                    folder_rel,
                    folder_mtime_ns,
                    now_mono,
                    now_ns,
                    remaining_scan=min_entries - seen,
                    deadline=deadline,
                )
            except (OSError, WorkspaceError):
                continue
            seen += len(dir_entries)
            if hit_scan_limit or seen >= min_entries:
                return True
            if hit_dl:
                return False
            for rec in dir_entries:
                if rec[0] == "d":
                    _, _entry_folded, _name, entry_path, rel_dir, sub_mtime_ns = rec
                    pending.append((entry_path, rel_dir, sub_mtime_ns))
        return False

    def _validate_rg_matched_path(
        self,
        target: Path,
        target_rel: str,
        raw_rel: str,
        *,
        match_all: bool,
        fast_suffix_tuple: tuple[str, ...],
        glob_patterns: list[str],
        exclude_patterns: tuple[str, ...],
        valid_cache: dict[str, tuple[bool, str, int, bool]],
        scope: ProjectScope | None = None,
    ) -> tuple[bool, str, int, bool]:
        """Validate a ripgrep-emitted relative path against every Workspace security invariant.

        Returns (is_valid, rel_posix_from_root, file_size, is_heavy_asset).
        """
        norm = raw_rel.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        norm = norm.strip("/")
        if not norm:
            return False, "", 0, False
        cached = valid_cache.get(norm)
        if cached is not None:
            return cached

        parts = norm.split("/")
        cur = target
        cur_rel = target_rel
        for idx, part in enumerate(parts):
            if (
                not part
                or part in (".", "..")
                or part.endswith((" ", "."))
                or re.search(r'[<>:"|?*\x00-\x1f]', part)
                or DEVICE_NAME.fullmatch(part.split(".", 1)[0].rstrip())
            ):
                res = (False, "", 0, False)
                valid_cache[norm] = res
                return res
            part_folded = part.casefold()
            if part_folded == ".git":
                res = (False, "", 0, False)
                valid_cache[norm] = res
                return res
            cur = cur / part
            cur_rel = f"{cur_rel}/{part}" if cur_rel else part
            is_leaf = idx == len(parts) - 1
            try:
                info = cur.lstat()
            except OSError:
                res = (False, "", 0, False)
                valid_cache[norm] = res
                return res
            if is_link(info):
                res = (False, "", 0, False)
                valid_cache[norm] = res
                return res
            if not is_leaf:
                if not stat.S_ISDIR(info.st_mode) or part_folded in SKIP_SEARCH:
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
                if self.filter_secrets and is_sensitive_directory(cur):
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
                cur_rel_folded = cur_rel.casefold()
                if scope is not None and not scope.is_empty and scope.is_dir_excluded(cur_rel_folded):
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
                if exclude_patterns and self._is_excluded(
                    part_folded, cur_rel_folded, exclude_patterns, is_dir=True
                ):
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
            else:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
                if info.st_size > SEARCH_STREAM_FILE_LIMIT:
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
                if self.filter_secrets and is_sensitive_file_name(part):
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
                _, ext = os.path.splitext(part_folded)
                if match_all:
                    if ext in BINARY_SEARCH_EXTENSIONS:
                        res = (False, "", 0, False)
                        valid_cache[norm] = res
                        return res
                else:
                    matched = bool(fast_suffix_tuple and part_folded.endswith(fast_suffix_tuple))
                    if not matched and glob_patterns:
                        matched = any(fnmatch.fnmatchcase(part_folded, pat) for pat in glob_patterns)
                    if not matched:
                        res = (False, "", 0, False)
                        valid_cache[norm] = res
                        return res
                cur_rel_folded = cur_rel.casefold()
                if scope is not None and not scope.is_empty and scope.is_file_excluded(cur_rel_folded):
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
                if exclude_patterns and self._is_excluded(part_folded, cur_rel_folded, exclude_patterns):
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
                try:
                    if not cur.resolve(strict=True).is_relative_to(self.root):
                        res = (False, "", 0, False)
                        valid_cache[norm] = res
                        return res
                except OSError:
                    res = (False, "", 0, False)
                    valid_cache[norm] = res
                    return res
                res = (True, cur_rel, info.st_size, ext in SEARCH_HEAVY_ASSET_EXTENSIONS)
                valid_cache[norm] = res
                return res
        return False, "", 0, False

    def _build_rg_exclude_globs(
        self,
        target_rel: str,
        exclude_patterns: tuple[str, ...],
        scope: ProjectScope | None = None,
    ) -> list[str]:
        """Build negative ripgrep --iglob rules for SKIP_SEARCH, secrets, scope, and user exclude."""
        globs: list[str] = []
        for skip_dir in sorted(SKIP_SEARCH):
            globs.append(f"!{skip_dir}/")
        if self.filter_secrets:
            for sens_dir in sorted(SENSITIVE_DIR_NAMES):
                if sens_dir not in SKIP_SEARCH:
                    globs.append(f"!{sens_dir}/")
            for sens_file in sorted(SENSITIVE_FILE_NAMES):
                globs.append(f"!{sens_file}")
            globs.append("!.env")
            ext_neg = _rg_ext_glob(SENSITIVE_FILE_EXTENSIONS, negate=True)
            if ext_neg:
                globs.append(ext_neg)
        target_prefix = f"{target_rel.casefold()}/" if target_rel else ""
        if scope is not None and not scope.is_empty:
            for raw_ex in scope.excluded_dirs:
                ex_low = raw_ex.casefold()
                sub = ex_low
                if target_prefix:
                    if ex_low.startswith(target_prefix):
                        sub = ex_low[len(target_prefix):]
                    else:
                        continue
                if sub:
                    globs.append(f"!/{sub}")
                    globs.append(f"!/{sub}/")
        for pat in exclude_patterns:
            if "/" not in pat:
                globs.append(f"!{pat}")
                globs.append(f"!{pat}/")
                continue
            sub = pat
            if target_prefix:
                if pat.startswith(target_prefix):
                    sub = pat[len(target_prefix):]
                elif pat == target_rel.casefold():
                    continue
                elif not pat.startswith("*"):
                    continue
            if not sub:
                continue
            globs.append(f"!{sub}")
            if sub.endswith("/**"):
                dir_part = sub[:-3].rstrip("/")
                if dir_part and dir_part not in ("*", "**"):
                    globs.append(f"!{dir_part}/")
            elif sub.endswith("/*"):
                dir_part = sub[:-2].rstrip("/")
                if dir_part and dir_part not in ("*", "**"):
                    globs.append(f"!{dir_part}/")
        return globs

    def _collect_rg_budgeted_files(
        self,
        target: Path,
        target_rel: str,
        target_mtime_ns: int,
        *,
        include_exts: frozenset[str] | None,
        exclude_exts: frozenset[str] | None,
        fast_suffix_tuple: tuple[str, ...],
        glob_patterns: list[str],
        exclude_patterns: tuple[str, ...],
        byte_budget: int,
        max_files: int,
        deadline: float,
        scope: ProjectScope | None = None,
    ) -> tuple[list[str], int, bool, int, bool]:
        """Collect relative file paths (from target) in deterministic BFS order strictly within byte_budget.

        Uses the TTL-cached ``_scan_dir_entries`` walker so repeated heavy-tier searches do not re-stat
        the entire project tree and stops early once >=90% of ``byte_budget`` is filled.
        Returns ``(rel_files, selected_bytes, budget_clipped, skipped_over_budget, hit_deadline)``.
        """
        pending = deque([(target, target_rel, target_mtime_ns)])
        now_mono = time.monotonic()
        now_ns = time.time_ns()
        target_prefix = f"{target_rel}/" if target_rel else ""
        selected: list[str] = []
        selected_bytes = 0
        budget_clipped = False
        skipped_over_budget = 0
        hit_deadline = False
        scanned_entries = 0
        stop_fill_bytes = int(byte_budget * 0.90)
        stop_walk = False

        while pending:
            if time.monotonic() > deadline:
                hit_deadline = True
                break
            if scanned_entries >= SEARCH_SCAN_LIMIT:
                budget_clipped = True
                break
            folder, folder_rel, folder_mtime_ns = pending.popleft()
            try:
                dir_entries, hit_scan_limit, hit_dl = self._scan_dir_entries(
                    folder,
                    folder_rel,
                    folder_mtime_ns,
                    now_mono,
                    now_ns,
                    remaining_scan=SEARCH_SCAN_LIMIT - scanned_entries,
                    deadline=deadline,
                )
            except (OSError, WorkspaceError):
                continue
            scanned_entries += len(dir_entries)
            subdirs: list[tuple[str, str, Path, str, int]] = []
            folder_files: list[tuple[str, str, str, int]] = []

            for rec in dir_entries:
                kind = rec[0]
                if kind == "s":
                    continue
                if kind == "d":
                    _, entry_folded, name, entry_path, rel_dir, sub_mtime_ns = rec
                    rel_dir_folded = rel_dir.casefold()
                    if scope is not None and not scope.is_empty and scope.is_dir_excluded(rel_dir_folded):
                        continue
                    if exclude_patterns and self._is_excluded(
                        entry_folded, rel_dir_folded, exclude_patterns, is_dir=True
                    ):
                        continue
                    subdirs.append((entry_folded, name, entry_path, rel_dir, sub_mtime_ns))
                    continue
                (
                    _,
                    entry_folded,
                    name,
                    ext,
                    _entry_path,
                    rel_name,
                    st_size,
                    _st_dev,
                    _st_ino,
                    _st_mtime_ns,
                    _st_ctime_ns,
                    is_dev,
                    nlink_ok,
                ) = rec
                if is_dev or not nlink_ok or st_size > SEARCH_STREAM_FILE_LIMIT:
                    continue
                if include_exts is not None:
                    if ext not in include_exts:
                        continue
                elif exclude_exts is not None:
                    if ext in exclude_exts:
                        continue
                else:
                    matched = bool(fast_suffix_tuple and entry_folded.endswith(fast_suffix_tuple))
                    if not matched and glob_patterns:
                        matched = any(fnmatch.fnmatchcase(entry_folded, pat) for pat in glob_patterns)
                    if not matched:
                        continue
                rel_name_folded = rel_name.casefold()
                if scope is not None and not scope.is_empty and scope.is_file_excluded(rel_name_folded):
                    continue
                if exclude_patterns and self._is_excluded(entry_folded, rel_name_folded, exclude_patterns):
                    continue
                rel_from_target = rel_name[len(target_prefix):] if target_prefix else rel_name
                folder_files.append((entry_folded, name, rel_from_target, st_size))

            if folder_files:
                folder_files.sort(key=lambda item: (item[0], item[1]))
                for _, _, rel_from_target, st_size in folder_files:
                    if len(selected) >= max_files:
                        budget_clipped = True
                        skipped_over_budget += 1
                        stop_walk = True
                        break
                    if st_size > byte_budget:
                        budget_clipped = True
                        skipped_over_budget += 1
                        continue
                    if selected_bytes + st_size > byte_budget:
                        budget_clipped = True
                        skipped_over_budget += 1
                        if selected_bytes >= stop_fill_bytes:
                            stop_walk = True
                            break
                        continue
                    selected.append(rel_from_target)
                    selected_bytes += st_size

            if stop_walk:
                break
            if hit_dl:
                hit_deadline = True
                break
            if hit_scan_limit:
                budget_clipped = True
                break
            if subdirs:
                subdirs.sort(key=lambda item: (item[0], item[1]))
                for _, _, entry_path, rel_dir, sub_mtime_ns in subdirs:
                    pending.append((entry_path, rel_dir, sub_mtime_ns))

        return selected, selected_bytes, budget_clipped, skipped_over_budget, hit_deadline

    def _search_with_ripgrep(
        self,
        rg_path: str,
        target: Path,
        target_rel: str,
        target_mtime_ns: int,
        raw_queries: tuple[str, ...],
        compiled_queries: list[tuple],
        multi_query: bool,
        *,
        pattern,
        match_all: bool,
        fast_suffix_tuple: tuple[str, ...],
        glob_patterns: list[str],
        exclude_patterns: tuple[str, ...],
        regex: bool,
        max_matches: int,
        per_file_cap: int,
        effective_byte_limit: int,
        explicit_byte_cap: bool,
        effective_deadline: float,
        scope: ProjectScope | None = None,
        files_only: bool = False,
    ) -> tuple[dict, int] | None:
        """Run tiered ripgrep search with cumulative byte-budget enforcement and post-validation.

        Returns ``None`` to fall back cleanly to the built-in Python search engine.
        """
        has_scope = scope is not None and not scope.is_empty
        has_scene_filter = bool(has_scope and scope.unity_scenes)
        base_excludes = self._build_rg_exclude_globs(target_rel, exclude_patterns, scope=scope)
        raw_patterns = tuple(pattern) if isinstance(pattern, (list, tuple)) else (pattern,)

        # Pass tuple:
        # (inc_globs, extra_excludes, include_exts, exclude_exts, pass_fast_suf, pass_globs, followup_limit, is_heavy_tier)
        passes: list[
            tuple[
                list[str],
                list[str],
                frozenset[str] | None,
                frozenset[str] | None,
                tuple[str, ...],
                list[str],
                int | None,
                bool,
            ]
        ] = []
        if match_all:
            t1_code_inc = _rg_ext_glob(SEARCH_TIER1_CODE_EXTENSIONS, negate=False)
            if t1_code_inc:
                passes.append(([t1_code_inc], [], SEARCH_TIER1_CODE_EXTENSIONS, None, (), [], None, False))

            t1_data_ex_exts = (
                BINARY_SEARCH_EXTENSIONS
                | SEARCH_TIER1_CODE_EXTENSIONS
                | SEARCH_TIER2_EXTENSIONS
                | SEARCH_TIER3_EXTENSIONS
            )
            t1_data_ex = [
                g for g in (
                    _rg_ext_glob(BINARY_SEARCH_EXTENSIONS, negate=True),
                    _rg_ext_glob(SEARCH_TIER1_CODE_EXTENSIONS, negate=True),
                    _rg_ext_glob(SEARCH_TIER2_EXTENSIONS, negate=True),
                    _rg_ext_glob(SEARCH_TIER3_EXTENSIONS, negate=True),
                ) if g
            ]
            passes.append(([], t1_data_ex, None, t1_data_ex_exts, (), [], None, False))

            t2_inc = _rg_ext_glob(SEARCH_TIER2_EXTENSIONS, negate=False)
            if t2_inc:
                passes.append(([t2_inc], [], SEARCH_TIER2_EXTENSIONS, None, (), [], SEARCH_TIER2_FOLLOWUP_BYTES, True))

            t3_meta_exts = SEARCH_TIER3_EXTENSIONS - SEARCH_TIER3_HEAVY_EXTENSIONS
            t3_meta_inc = _rg_ext_glob(t3_meta_exts, negate=False)
            if t3_meta_inc:
                passes.append(([t3_meta_inc], [], t3_meta_exts, None, (), [], SEARCH_TIER3_FOLLOWUP_BYTES, True))

            t3_heavy_inc = _rg_ext_glob(SEARCH_TIER3_HEAVY_EXTENSIONS, negate=False)
            if t3_heavy_inc:
                passes.append(([t3_heavy_inc], [], SEARCH_TIER3_HEAVY_EXTENSIONS, None, (), [], SEARCH_TIER3_FOLLOWUP_BYTES, True))
        else:
            light_raw: list[str] = []
            heavy_raw: list[str] = []
            for raw_p in raw_patterns:
                if not isinstance(raw_p, str) or not raw_p.strip():
                    continue
                cleaned = raw_p.strip()
                folded = cleaned.casefold()
                if folded.startswith("*.") and not any(ch in folded[2:] for ch in "*?["):
                    if folded[1:] in SEARCH_HEAVY_ASSET_EXTENSIONS:
                        heavy_raw.append(cleaned)
                    else:
                        light_raw.append(cleaned)
                else:
                    matches_heavy = any(fnmatch.fnmatchcase(f"x{ext}", folded) for ext in SEARCH_HEAVY_ASSET_EXTENSIONS)
                    matches_code = any(fnmatch.fnmatchcase(f"x{ext}", folded) for ext in SEARCH_TIER1_CODE_EXTENSIONS)
                    if matches_heavy and not matches_code:
                        heavy_raw.append(cleaned)
                    else:
                        light_raw.append(cleaned)
            if light_raw:
                _, l_suf, l_globs = self._compile_glob_patterns(light_raw)
                passes.append((light_raw, [], None, None, l_suf, l_globs, None, False))
            if heavy_raw:
                _, h_suf, h_globs = self._compile_glob_patterns(heavy_raw)
                passes.append((heavy_raw, [], None, None, h_suf, h_globs, None, True))

        matches: list[dict] = []
        visited = 0
        read_bytes = 0
        heavy_asset_bytes = 0
        skipped_heavy_files = 0
        truncated_reason: str | None = None
        apply_yaml_soft_cap = not explicit_byte_cap
        valid_cache: dict[str, tuple[bool, str, int, bool]] = {}
        seen_files: set[str] = set()
        per_file_counts: dict[str, int] = {}
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

        for (
            inc_globs,
            extra_excludes,
            include_exts,
            exclude_exts,
            pass_fast_suf,
            pass_globs,
            followup_limit,
            is_heavy_tier,
        ) in passes:
            if len(matches) >= max_matches:
                truncated_reason = "max_matches"
                break
            remaining_sec = effective_deadline - time.monotonic()
            if remaining_sec <= 0.02:
                truncated_reason = "deadline"
                break

            # Mirror Python's adaptive budget for heavy YAML/asset tiers
            if followup_limit is not None and matches and (read_bytes + followup_limit) < effective_byte_limit:
                tier_byte_cap = read_bytes + followup_limit
                tier_cap_reason = "tier_budget"
            elif is_heavy_tier and apply_yaml_soft_cap:
                rem_yaml = max(0, SEARCH_YAML_MAX_BYTES - heavy_asset_bytes)
                if (read_bytes + rem_yaml) < effective_byte_limit:
                    tier_byte_cap = read_bytes + rem_yaml
                    tier_cap_reason = "tier_budget"
                else:
                    tier_byte_cap = effective_byte_limit
                    tier_cap_reason = "byte_limit"
            else:
                tier_byte_cap = effective_byte_limit
                tier_cap_reason = "byte_limit"

            rem_budget = tier_byte_cap - read_bytes
            if rem_budget <= 0:
                truncated_reason = tier_cap_reason
                break

            # Enforce cumulative byte budgets on heavy tiers, explicit max_bytes, or low remaining budget
            # by pre-selecting files up to rem_budget rather than letting rg scan hundreds of MiB.
            use_budgeted_files = (
                is_heavy_tier
                or explicit_byte_cap
                or rem_budget < SEARCH_RG_BUDGETED_THRESHOLD
            )
            budget_clipped = False
            use_explicit_targets = False
            if use_budgeted_files:
                rem_files = max(0, SEARCH_FILE_LIMIT - visited)
                if rem_files <= 0:
                    truncated_reason = "file_limit"
                    break
                rel_files, _sel_bytes, budget_clipped, skipped_cnt, hit_dl = self._collect_rg_budgeted_files(
                    target,
                    target_rel,
                    target_mtime_ns,
                    include_exts=include_exts,
                    exclude_exts=exclude_exts,
                    fast_suffix_tuple=pass_fast_suf,
                    glob_patterns=pass_globs,
                    exclude_patterns=exclude_patterns,
                    byte_budget=rem_budget,
                    max_files=rem_files,
                    deadline=effective_deadline,
                    scope=scope,
                )
                if hit_dl:
                    truncated_reason = "deadline"
                    break
                if is_heavy_tier and skipped_cnt > 0:
                    skipped_heavy_files += skipped_cnt
                if not rel_files:
                    if budget_clipped:
                        truncated_reason = tier_cap_reason
                        break
                    continue
                target_chunks = _chunk_rg_file_args(rel_files)
                if not budget_clipped and len(target_chunks) > 1 and not (is_heavy_tier and has_scene_filter):
                    # Entire pass fits in budget; one rg process with --iglob beats spawning dozens of chunks.
                    target_chunks = [["."]]
                    use_explicit_targets = False
                else:
                    use_explicit_targets = True
            else:
                target_chunks = [["."]]

            max_filesize = min(rem_budget, SEARCH_STREAM_FILE_LIMIT)
            pass_hits: list[dict] = []
            pass_file_agg: dict[str, dict] = {}
            pass_files: set[str] = set()
            pass_matched_bytes = 0
            pass_visited = 0
            pass_bytes = 0
            timed_out = False

            for chunk_targets in target_chunks:
                remaining_sec = effective_deadline - time.monotonic()
                if remaining_sec <= 0.02:
                    timed_out = True
                    break

                argv: list[str] = [
                    rg_path,
                    "--json",
                    "--stats",
                    "--no-config",
                    "--no-ignore",
                    "--hidden",
                    "--ignore-case",
                    "--crlf",
                    "--color=never",
                ]
                if not files_only:
                    argv.extend(["--max-count", str(per_file_cap)])
                argv.extend(["--max-filesize", str(max(1, max_filesize))])
                if not regex:
                    argv.append("--fixed-strings")
                if not use_explicit_targets:
                    # Positive globs first, negative globs last so exclusions always win
                    for g in inc_globs:
                        argv.extend(["--iglob", g])
                    for g in extra_excludes:
                        argv.extend(["--iglob", g])
                    for g in base_excludes:
                        argv.extend(["--iglob", g])
                for raw_q in raw_queries:
                    argv.extend(["-e", raw_q])
                argv.append("--")
                argv.extend(chunk_targets)

                try:
                    proc = subprocess.Popen(
                        argv,
                        cwd=str(target),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        creationflags=creationflags,
                    )
                except OSError:
                    return None

                chunk_timed_out = False

                def _kill_on_deadline(p=proc) -> None:
                    nonlocal chunk_timed_out
                    chunk_timed_out = True
                    try:
                        p.kill()
                    except OSError:
                        pass

                timer = threading.Timer(max(0.05, remaining_sec), _kill_on_deadline)
                timer.daemon = True
                timer.start()

                saw_summary = False
                early_stopped = False
                summary_searches = 0
                summary_bytes = 0
                chunk_files: set[str] = set()
                chunk_matched_bytes = 0

                try:
                    assert proc.stdout is not None
                    for raw_line in proc.stdout:
                        if time.monotonic() > effective_deadline:
                            chunk_timed_out = True
                            early_stopped = True
                            try:
                                proc.kill()
                            except OSError:
                                pass
                            break
                        if not raw_line:
                            continue
                        try:
                            event = json.loads(raw_line)
                        except (ValueError, UnicodeDecodeError):
                            return None
                        etype = event.get("type")
                        if etype == "match":
                            data = event.get("data") or {}
                            path_obj = data.get("path") or {}
                            raw_rel = path_obj.get("text")
                            if not isinstance(raw_rel, str):
                                continue
                            is_ok, rel_name, file_size, _is_heavy = self._validate_rg_matched_path(
                                target,
                                target_rel,
                                raw_rel,
                                match_all=match_all,
                                fast_suffix_tuple=fast_suffix_tuple,
                                glob_patterns=glob_patterns,
                                exclude_patterns=exclude_patterns,
                                valid_cache=valid_cache,
                                scope=scope,
                            )
                            if not is_ok:
                                continue
                            lines_obj = data.get("lines") or {}
                            line_text = lines_obj.get("text")
                            line_num = data.get("line_number")
                            if not isinstance(line_text, str) or not isinstance(line_num, int):
                                continue
                            line_clean = line_text.rstrip("\r\n")
                            if files_only:
                                agg = pass_file_agg.get(rel_name)
                                if agg is None and (len(matches) + len(pass_file_agg)) >= max_matches:
                                    early_stopped = True
                                    truncated_reason = "max_matches"
                                    try:
                                        proc.terminate()
                                    except OSError:
                                        pass
                                    break
                                if rel_name not in chunk_files:
                                    chunk_files.add(rel_name)
                                    chunk_matched_bytes += file_size
                                if rel_name not in pass_files:
                                    pass_files.add(rel_name)
                                    pass_matched_bytes += file_size
                                if not multi_query:
                                    if agg is None:
                                        pass_file_agg[rel_name] = {
                                            "path": rel_name,
                                            "line": line_num,
                                            "count": 1,
                                        }
                                    else:
                                        agg["count"] += 1
                                else:
                                    line_folded = None if regex else line_clean.casefold()
                                    for raw_q, matcher, _ in compiled_queries:
                                        matched_q = (
                                            matcher.search(line_clean) is not None
                                            if regex
                                            else (matcher in line_folded)
                                        )
                                        if matched_q:
                                            if agg is None:
                                                agg = {
                                                    "path": rel_name,
                                                    "line": line_num,
                                                    "count": 1,
                                                    "query": raw_q,
                                                }
                                                pass_file_agg[rel_name] = agg
                                            else:
                                                agg["count"] += 1
                            else:
                                cur_file_hits = per_file_counts.get(rel_name, 0)
                                if cur_file_hits >= per_file_cap:
                                    continue
                                if rel_name not in chunk_files:
                                    chunk_files.add(rel_name)
                                    chunk_matched_bytes += file_size
                                if rel_name not in pass_files:
                                    pass_files.add(rel_name)
                                    pass_matched_bytes += file_size
                                line_folded = None if regex else line_clean.casefold()
                                for raw_q, matcher, _ in compiled_queries:
                                    if regex:
                                        found = matcher.search(line_clean)
                                        idx = found.start() if found else -1
                                    else:
                                        idx = line_folded.find(matcher)
                                    if idx >= 0:
                                        start = max(0, idx - 80)
                                        hit = {
                                            "path": rel_name,
                                            "line": line_num,
                                            "text": line_clean[start:start + 360],
                                        }
                                        if multi_query:
                                            hit["query"] = raw_q
                                        pass_hits.append(hit)
                                        cur_file_hits += 1
                                        per_file_counts[rel_name] = cur_file_hits
                                        if len(matches) + len(pass_hits) >= max_matches:
                                            early_stopped = True
                                            truncated_reason = "max_matches"
                                            try:
                                                proc.terminate()
                                            except OSError:
                                                pass
                                            break
                                        if cur_file_hits >= per_file_cap:
                                            break
                                if early_stopped:
                                    break
                        elif etype == "summary":
                            saw_summary = True
                            stats = (event.get("data") or {}).get("stats") or {}
                            summary_searches = int(stats.get("searches") or 0)
                            summary_bytes = int(stats.get("bytes_searched") or 0)
                finally:
                    timer.cancel()
                    try:
                        if proc.stdout is not None:
                            proc.stdout.close()
                    except OSError:
                        pass
                    if early_stopped or chunk_timed_out:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                    try:
                        returncode = proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                            returncode = proc.wait(timeout=1.0)
                        except OSError:
                            returncode = -1

                if chunk_timed_out:
                    timed_out = True
                    pass_visited += max(summary_searches, len(chunk_files))
                    pass_bytes += max(summary_bytes, chunk_matched_bytes)
                    break

                # Exit code 2 without summary means rg rejected flags/regex -> fall back cleanly to Python
                if not early_stopped and returncode not in (0, 1) and not saw_summary:
                    return None

                pass_visited += summary_searches if saw_summary else len(chunk_files)
                pass_bytes += summary_bytes if saw_summary else chunk_matched_bytes

                if early_stopped:
                    break

            if files_only and pass_file_agg:
                pass_hits = list(pass_file_agg.values())

            if timed_out:
                if pass_hits:
                    pass_hits.sort(key=lambda h: (h["path"].casefold(), h["path"], h["line"]))
                    matches.extend(pass_hits[: max_matches - len(matches)])
                seen_files.update(pass_files)
                visited += pass_visited
                read_bytes += pass_bytes
                truncated_reason = "deadline"
                break

            if pass_hits:
                pass_hits.sort(key=lambda h: (h["path"].casefold(), h["path"], h["line"]))
                rem_slots = max_matches - len(matches)
                matches.extend(pass_hits[:rem_slots])

            seen_files.update(pass_files)
            visited += pass_visited
            read_bytes += pass_bytes
            if is_heavy_tier:
                heavy_asset_bytes += pass_bytes

            if truncated_reason is not None:
                break
            if budget_clipped or (read_bytes >= tier_byte_cap and pass_bytes > 0):
                truncated_reason = tier_cap_reason
                break

        if truncated_reason is None and skipped_heavy_files > 0:
            truncated_reason = "tier_budget"
        out: dict = {
            "matches": matches,
            "truncated": truncated_reason is not None,
            "visited": visited,
            "scanned": max(visited, len(seen_files)),
        }
        if truncated_reason is not None:
            out["truncated_reason"] = truncated_reason
        if skipped_heavy_files > 0:
            out["skipped_heavy_files"] = skipped_heavy_files
        if has_scope:
            out["scope_applied"] = True
        return out, read_bytes

    def search_text_with_bytes(self, relative, query, pattern="*", max_matches=50, *,
                               byte_limit=SEARCH_BYTE_LIMIT, deadline=None,
                               regex=False, exclude=(), max_per_file=None, max_bytes=None,
                               files_only=False, phase_sink=None):
        if not isinstance(files_only, bool):
            raise WorkspaceError("files_only должен быть булевым значением.")
        out, read_bytes = self._search_text_with_bytes_impl(
            relative, query, pattern, max_matches,
            byte_limit=byte_limit, deadline=deadline,
            regex=regex, exclude=exclude, max_per_file=max_per_file, max_bytes=max_bytes,
            files_only=files_only, phase_sink=phase_sink,
        )
        if files_only:
            by_file: dict[str, dict] = {}
            file_list: list[str] = []
            for hit in out.get("matches") or ():
                fpath = hit.get("path")
                if not isinstance(fpath, str):
                    continue
                hit_count = int(hit.get("count") or 1)
                existing = by_file.get(fpath)
                if existing is not None:
                    existing["count"] += hit_count
                    continue
                file_list.append(fpath)
                compact_hit: dict = {
                    "path": fpath,
                    "line": hit.get("line", 1),
                    "count": hit_count,
                }
                if "query" in hit:
                    compact_hit["query"] = hit["query"]
                by_file[fpath] = compact_hit
            compact_matches = [by_file[fp] for fp in file_list]
            total_matches = sum(int(item["count"]) for item in compact_matches)
            out = {
                **out,
                "files": file_list,
                "matches": compact_matches,
                "total_matches": total_matches,
                "files_only": True,
            }
        return out, read_bytes

    def _search_text_with_bytes_impl(self, relative, query, pattern="*", max_matches=50, *,
                                     byte_limit=SEARCH_BYTE_LIMIT, deadline=None,
                                     regex=False, exclude=(), max_per_file=None, max_bytes=None,
                                     files_only=False, phase_sink=None):
        if not isinstance(regex, bool):
            raise WorkspaceError("regex должен быть булевым значением.")
        if max_per_file is not None:
            if (
                not isinstance(max_per_file, int)
                or isinstance(max_per_file, bool)
                or not 1 <= max_per_file <= SEARCH_MATCH_LIMIT
            ):
                raise WorkspaceError(f"max_per_file должен быть целым числом от 1 до {SEARCH_MATCH_LIMIT}.")
        if max_bytes is not None:
            if (
                not isinstance(max_bytes, int)
                or isinstance(max_bytes, bool)
                or not 1 <= max_bytes <= SEARCH_BYTE_LIMIT
            ):
                raise WorkspaceError(f"max_bytes должен быть целым числом от 1 до {SEARCH_BYTE_LIMIT}.")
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
        explicit_byte_cap = max_bytes is not None
        effective_byte_limit = min(SEARCH_BYTE_LIMIT, max(0, byte_limit))
        if max_bytes is not None:
            effective_byte_limit = min(effective_byte_limit, max_bytes)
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
            if files_only:
                first_line = 0
                first_query: str | None = None
                hit_count = 0
                for number, line in enumerate(text_norm.split("\n"), start_line):
                    if (number & 255) == 0 and time.monotonic() > effective_deadline:
                        if hit_count > 0:
                            hit: dict = {"path": rel_name, "line": first_line, "count": hit_count}
                            if multi_query and first_query is not None:
                                hit["query"] = first_query
                            return [hit], True
                        return [], True
                    line_folded = None if regex else line.casefold()
                    for raw_q, matcher in active:
                        matched = (
                            matcher.search(line) is not None
                            if regex
                            else (matcher in line_folded)
                        )
                        if matched:
                            if first_line == 0:
                                first_line = number
                                if multi_query:
                                    first_query = raw_q
                            hit_count += 1
                if hit_count > 0:
                    hit = {"path": rel_name, "line": first_line, "count": hit_count}
                    if multi_query and first_query is not None:
                        hit["query"] = first_query
                    return [hit], False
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
                            rem = limit if files_only else (limit - len(file_hits))
                            hits, hit_dl = scan_text(rel_name, block_text, rem, start_line=line_num)
                            if hits:
                                if files_only:
                                    if file_hits:
                                        file_hits[0]["count"] = int(file_hits[0].get("count") or 1) + int(hits[0].get("count") or 1)
                                    else:
                                        file_hits.append(hits[0])
                                else:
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
                            rem = limit if files_only else (limit - len(file_hits))
                            hits, hit_dl = scan_text(rel_name, text_norm, rem, start_line=line_num)
                            if hits:
                                if files_only:
                                    if file_hits:
                                        file_hits[0]["count"] = int(file_hits[0].get("count") or 1) + int(hits[0].get("count") or 1)
                                    else:
                                        file_hits.append(hits[0])
                                else:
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

        if phase_sink is not None:
            unmeasured_stream = stream_search_file

            def stream_search_file(*args, **kwargs):
                with _work_phase(phase_sink, "search_backend"):
                    return unmeasured_stream(*args, **kwargs)

        if stat.S_ISREG(target_info.st_mode):
            rel_name = target.relative_to(self.root).as_posix()
            if target_info.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            if target_info.st_size > SEARCH_STREAM_FILE_LIMIT:
                raise WorkspaceError(
                    f"Размер файла превышает {SEARCH_STREAM_FILE_LIMIT // (1024 * 1024)} МиБ."
                )
            single_limit = min(max_matches, max_per_file) if max_per_file is not None else max_matches
            if target_info.st_size > SEARCH_SINGLE_FILE_LIMIT:
                file_hits, used, counted, stop_reason = stream_search_file(
                    target,
                    rel_name,
                    target_info.st_dev,
                    target_info.st_ino,
                    limit=single_limit,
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
            with _work_phase(phase_sink, "search_backend"):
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
                file_hits, hit_deadline = scan_text(rel_name, version_text, single_limit)
            matches.extend(file_hits)
            reason = None
            if not files_only and len(matches) >= single_limit:
                reason = "max_matches"
            elif hit_deadline:
                reason = "deadline"
            out = {"matches": matches, "truncated": reason is not None, "visited": 1, "scanned": 1}
            if reason is not None:
                out["truncated_reason"] = reason
            return out, read_bytes
        if not stat.S_ISDIR(target_info.st_mode):
            raise WorkspaceError("Укажите папку или файл в проекте.")

        # Phase 0: select native Rust in-process search (preferred) or ripgrep (rg) subprocess
        target_rel = "" if target == self.root else target.relative_to(self.root).as_posix()
        scope = self.active_scope()
        has_scope = not scope.is_empty
        if has_scope and target_rel and scope.is_dir_excluded(target_rel.casefold()):
            return {
                "matches": [],
                "truncated": False,
                "visited": 0,
                "scanned": 0,
                "scope_applied": True,
            }, 0
        per_file_cap = min(max_matches, max_per_file) if max_per_file is not None else max_matches
        rust_search_fn, _ = _get_native_search()
        use_rust_batch = bool(
            rust_search_fn is not None
            and _rg_supports_queries(raw_queries, regex=regex)
            and (not files_only or _native_search_supports_files_only(rust_search_fn))
        )
        rg_path = None if use_rust_batch else _find_ripgrep()
        if rg_path is not None and _rg_supports_queries(raw_queries, regex=regex):
            rg_mode = _rg_backend_mode()
            force_rg = rg_mode == "ripgrep"
            byte_caps_allow_rg = (
                force_rg
                or (
                    effective_byte_limit >= SEARCH_RG_MIN_BYTE_LIMIT
                    and (explicit_byte_cap or SEARCH_YAML_MAX_BYTES >= SEARCH_RG_MIN_BYTE_LIMIT)
                    and (
                        not match_all
                        or (
                            SEARCH_TIER2_FOLLOWUP_BYTES >= SEARCH_RG_MIN_BYTE_LIMIT
                            and SEARCH_TIER3_FOLLOWUP_BYTES >= SEARCH_RG_MIN_BYTE_LIMIT
                        )
                    )
                )
            )
            use_rg = force_rg
            if byte_caps_allow_rg and not force_rg:
                with _work_phase(phase_sink, "search_walk"):
                    use_rg = self._dir_meets_rg_threshold(
                        target, target_rel, target_info.st_mtime_ns, SEARCH_RG_MIN_ENTRIES, effective_deadline,
                    )
            if byte_caps_allow_rg and use_rg:
                with _work_phase(phase_sink, "search_backend"):
                    rg_result = self._search_with_ripgrep(
                        rg_path,
                        target,
                        target_rel,
                        target_info.st_mtime_ns,
                        raw_queries,
                        compiled_queries,
                        multi_query,
                        pattern=pattern,
                        match_all=match_all,
                        fast_suffix_tuple=fast_suffix_tuple,
                        glob_patterns=glob_patterns,
                        exclude_patterns=exclude_patterns,
                        regex=regex,
                        max_matches=max_matches,
                        per_file_cap=per_file_cap,
                        effective_byte_limit=effective_byte_limit,
                        explicit_byte_cap=explicit_byte_cap,
                        effective_deadline=effective_deadline,
                        scope=scope if has_scope else None,
                        files_only=files_only,
                    )
                if rg_result is not None:
                    return rg_result

        # Phase 1: fast cached os.scandir BFS discovery with code-first 3-tier priority bucketing when glob='*'
        suffix_filter = self._directory_suffix_filter(match_all, fast_suffix_tuple, glob_patterns)
        narrow_scan = {"suffix_filter": suffix_filter} if suffix_filter else {}
        pending = deque([(target, target_rel, target_info.st_mtime_ns)])
        now_mono = time.monotonic()
        now_ns = time.time_ns()
        tier1_data: list[tuple[str, str, int, int, int, int, int, bool]] = []
        tier2: list[tuple[str, str, int, int, int, int, int, bool]] = []
        tier3_meta: list[tuple[str, str, int, int, int, int, int, bool]] = []
        tier3_heavy: list[tuple[str, str, int, int, int, int, int, bool]] = []
        discovery_truncated_reason: str | None = None

        def discover_folder():
            nonlocal scanned, discovery_truncated_reason
            if time.monotonic() > effective_deadline:
                discovery_truncated_reason = "deadline"
                return ()
            if scanned >= SEARCH_SCAN_LIMIT:
                discovery_truncated_reason = "scan_limit"
                return ()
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
                    **narrow_scan,
                )
                scanned += len(dir_entries)
                for rec in dir_entries:
                    kind = rec[0]
                    if kind == "s":
                        continue
                    if kind == "d":
                        _, entry_folded, name, entry_path, rel_dir, sub_mtime_ns = rec
                        rel_dir_folded = rel_dir.casefold()
                        if has_scope and scope.is_dir_excluded(rel_dir_folded):
                            continue
                        if exclude_patterns and self._is_excluded(
                            entry_folded, rel_dir_folded, exclude_patterns, is_dir=True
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
                    rel_name_folded = rel_name.casefold()
                    if has_scope and scope.is_file_excluded(rel_name_folded):
                        continue
                    if exclude_patterns and self._is_excluded(entry_folded, rel_name_folded, exclude_patterns):
                        continue
                    if is_dev or not nlink_ok or st_size > SEARCH_STREAM_FILE_LIMIT:
                        continue
                    is_heavy_asset = ext in SEARCH_HEAVY_ASSET_EXTENSIONS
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
                        is_heavy_asset,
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
                if folder_t1_data:
                    folder_t1_data.sort(key=lambda item: (item[0], item[1]))
                    tier1_data.extend((c[2], c[3], c[4], c[5], c[6], c[7], c[8], c[9]) for c in folder_t1_data)
                if folder_t2:
                    folder_t2.sort(key=lambda item: (item[0], item[1]))
                    tier2.extend((c[2], c[3], c[4], c[5], c[6], c[7], c[8], c[9]) for c in folder_t2)
                if folder_t3_meta:
                    folder_t3_meta.sort(key=lambda item: (item[0], item[1]))
                    tier3_meta.extend((c[2], c[3], c[4], c[5], c[6], c[7], c[8], c[9]) for c in folder_t3_meta)
                if folder_t3_heavy:
                    folder_t3_heavy.sort(key=lambda item: (item[0], item[1]))
                    tier3_heavy.extend((c[2], c[3], c[4], c[5], c[6], c[7], c[8], c[9]) for c in folder_t3_heavy)
                return folder_t1_code
            except (OSError, WorkspaceError):
                if folder == self.root:
                    raise
                return ()

        def first_tier():
            # The original order is BFS, sorted within each folder. Its code
            # prefix cannot be displaced by a file in a later directory.
            while pending and discovery_truncated_reason is None:
                if phase_sink is None:
                    discovered = discover_folder()
                else:
                    with _work_phase(phase_sink, "search_walk"):
                        discovered = discover_folder()
                for candidate in discovered:
                    yield candidate[2:]

        # Phase 2: zero-copy bytes prefilter + parallel batch scanning in Tier 1 -> Tier 2 -> Tier 3 order

        def worker_scan(cand: tuple[str, str, int, int, int, int, int, bool]) -> tuple[list[dict], int, bool, bool, bool]:
            entry_path, rel_name, st_size, exp_dev, exp_ino, st_mtime_ns, _st_ctime_ns, is_heavy = cand
            if time.monotonic() > effective_deadline:
                return [], 0, False, True, is_heavy
            if st_size <= SEARCH_CACHE_MAX_FILE_BYTES:
                hit, cached_raw, cached_len = self._cache_get_search_raw(
                    rel_name, st_mtime_ns, st_size
                )
                if hit:
                    if cached_raw is None:
                        return [], cached_len, True, False, is_heavy
                    file_hits, hit_deadline = scan_raw(rel_name, cached_raw, per_file_cap)
                    return file_hits, cached_len, True, hit_deadline, is_heavy
            try:
                raw, raw_len, counted, finfo = self._read_raw_for_search_with_stat(
                    Path(entry_path), exp_dev, exp_ino, SEARCH_SINGLE_FILE_LIMIT
                )
            except (OSError, WorkspaceError):
                return [], 0, False, False, is_heavy
            if not counted:
                return [], 0, False, False, is_heavy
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
                return [], raw_len, True, False, is_heavy
            file_hits, hit_deadline = scan_raw(rel_name, raw, per_file_cap)
            return file_hits, raw_len, True, hit_deadline, is_heavy

        truncated_reason: str | None = None
        heavy_asset_bytes = 0
        skipped_heavy_files = 0
        apply_yaml_soft_cap = not explicit_byte_cap

        def process_batch(
            batch: list[tuple[str, str, int, int, int, int, int, bool]],
            executor: ThreadPoolExecutor | None,
        ) -> bool:
            nonlocal visited, read_bytes, heavy_asset_bytes, truncated_reason, use_rust_batch
            if not batch:
                return False
            if use_rust_batch and rust_search_fn is not None:
                rem_slots = max(1, max_matches - len(matches))
                rem_secs = max(0.05, effective_deadline - time.monotonic())
                rust_files = [(item[0], item[1], item[2]) for item in batch]
                try:
                    if files_only:
                        rep = rust_search_fn(
                            rust_files,
                            list(raw_queries),
                            regex=regex,
                            max_matches=rem_slots,
                            max_per_file=per_file_cap,
                            timeout_secs=rem_secs,
                            files_only=True,
                        )
                    else:
                        rep = rust_search_fn(
                            rust_files,
                            list(raw_queries),
                            regex=regex,
                            max_matches=rem_slots,
                            max_per_file=per_file_cap,
                            timeout_secs=rem_secs,
                        )
                except Exception:
                    use_rust_batch = False
                else:
                    b_visited = int(rep.get("visited") or 0)
                    b_bytes = int(rep.get("read_bytes") or 0)
                    visited += b_visited
                    read_bytes += b_bytes
                    if any(item[7] for item in batch):
                        if all(item[7] for item in batch):
                            heavy_asset_bytes += b_bytes
                        else:
                            heavy_asset_bytes += sum(int(item[2]) for item in batch[:b_visited] if item[7])
                    b_hits = rep.get("matches") or []
                    if b_hits:
                        remaining_slots = max_matches - len(matches)
                        if len(b_hits) >= remaining_slots:
                            matches.extend(b_hits[:remaining_slots])
                            truncated_reason = "max_matches"
                            return True
                        matches.extend(b_hits)
                    b_reason = rep.get("truncated_reason")
                    if b_reason:
                        truncated_reason = str(b_reason)
                        return True
                    return False
            if executor is not None and len(batch) > 1:
                results = list(executor.map(worker_scan, batch))
            else:
                results = [worker_scan(item) for item in batch]
            for file_hits, raw_len, counted, hit_deadline, is_heavy in results:
                if counted:
                    visited += 1
                    read_bytes += raw_len
                    if is_heavy:
                        heavy_asset_bytes += raw_len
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

        if phase_sink is not None:
            unmeasured_batch = process_batch

            def process_batch(batch, executor):
                if not batch:
                    return False
                with _work_phase(phase_sink, "search_backend"):
                    return unmeasured_batch(batch, executor)

        # Exhaust the code iterator before consuming the deferred lower tiers.
        # chain, unlike concatenation, observes the entries added during BFS.
        tier_plan = (
            (first_tier(), None, False),
            (tier1_data, None, False),
            (tier2, SEARCH_TIER2_FOLLOWUP_BYTES if match_all else None, True),
            (chain(tier3_meta, tier3_heavy), SEARCH_TIER3_FOLLOWUP_BYTES if match_all else None, True),
        )
        effective_batch_size = RUST_SEARCH_BATCH_SIZE if use_rust_batch else SEARCH_BATCH_SIZE
        # A single short prefix avoids discovering most of a tree for a few
        # common hits. Keep normal batches for misses and mixed asset budgets.
        batch_limit = effective_batch_size
        if max_matches <= 16 and (match_all or (
            not glob_patterns and all(ext in SEARCH_TIER1_CODE_EXTENSIONS for ext in fast_suffix_tuple)
        )):
            batch_limit = min(16, effective_batch_size)
        executor: ThreadPoolExecutor | None = None
        batch: list[tuple[str, str, int, int, int, int, int, bool]] = []
        batch_bytes = 0
        batch_heavy_bytes = 0
        for tier, followup_limit, is_heavy_tier in tier_plan:
            if not tier:
                continue
            # Adaptive budget for heavy YAML/asset tiers:
            # 1) On glob='*' with upper-tier matches -> tight followup budget (24 MiB / 4 MiB).
            # 2) On glob='*' without upper-tier matches -> default 48 MiB YAML cap unless max_bytes is set.
            if followup_limit is not None and matches and (read_bytes + followup_limit) < effective_byte_limit:
                tier_byte_cap = read_bytes + followup_limit
                tier_cap_reason = "tier_budget"
            elif is_heavy_tier and apply_yaml_soft_cap:
                rem_yaml = max(0, SEARCH_YAML_MAX_BYTES - heavy_asset_bytes)
                if (read_bytes + rem_yaml) < effective_byte_limit:
                    tier_byte_cap = read_bytes + rem_yaml
                    tier_cap_reason = "tier_budget"
                else:
                    tier_byte_cap = effective_byte_limit
                    tier_cap_reason = "byte_limit"
            else:
                tier_byte_cap = effective_byte_limit
                tier_cap_reason = "byte_limit"
            for cand in tier:
                if time.monotonic() > effective_deadline:
                    if process_batch(batch, executor):
                        batch.clear()
                        batch_bytes = 0
                        batch_heavy_bytes = 0
                        break
                    batch.clear()
                    batch_bytes = 0
                    batch_heavy_bytes = 0
                    if truncated_reason is None:
                        truncated_reason = "deadline"
                    break
                if visited + len(batch) >= SEARCH_FILE_LIMIT:
                    if process_batch(batch, executor):
                        batch.clear()
                        batch_bytes = 0
                        batch_heavy_bytes = 0
                        break
                    batch.clear()
                    batch_bytes = 0
                    batch_heavy_bytes = 0
                    if visited >= SEARCH_FILE_LIMIT and truncated_reason is None:
                        truncated_reason = "file_limit"
                        break
                cand_size = cand[2]
                cand_is_heavy = cand[7]
                # On explicit globs (e.g. glob=['*.cs', '*.unity', '*.prefab']), cap heavy YAML assets
                # at SEARCH_YAML_MAX_BYTES without aborting remaining Tier-1 code files!
                enforce_inline_yaml_cap = (not match_all) and cand_is_heavy and apply_yaml_soft_cap
                if cand_size > SEARCH_SINGLE_FILE_LIMIT:
                    if batch:
                        if process_batch(batch, executor):
                            batch.clear()
                            batch_bytes = 0
                            batch_heavy_bytes = 0
                            break
                        batch.clear()
                        batch_bytes = 0
                        batch_heavy_bytes = 0
                    if visited >= SEARCH_FILE_LIMIT:
                        truncated_reason = "file_limit"
                        break
                    rem_budget = tier_byte_cap - read_bytes
                    if enforce_inline_yaml_cap:
                        rem_yaml_cap = SEARCH_YAML_MAX_BYTES - heavy_asset_bytes
                        if rem_yaml_cap <= 0:
                            skipped_heavy_files += 1
                            continue
                        stream_budget = min(rem_budget, rem_yaml_cap)
                        yaml_bounded = rem_yaml_cap < rem_budget
                    else:
                        stream_budget = rem_budget
                        yaml_bounded = False
                    if stream_budget <= 0:
                        truncated_reason = tier_cap_reason
                        break
                    stream_limit = min(max_matches - len(matches), per_file_cap)
                    try:
                        file_hits, used, counted, stop_reason = stream_search_file(
                            Path(cand[0]),
                            cand[1],
                            cand[3],
                            cand[4],
                            limit=stream_limit,
                            byte_budget=stream_budget,
                            strict=False,
                        )
                    except (OSError, WorkspaceError):
                        continue
                    if counted:
                        visited += 1
                        read_bytes += used
                        if cand_is_heavy:
                            heavy_asset_bytes += used
                    if file_hits:
                        matches.extend(file_hits)
                    if stop_reason == "max_matches":
                        if len(matches) >= max_matches:
                            truncated_reason = "max_matches"
                            break
                        # Stopped because per_file_cap was reached for this file; continue searching other files.
                        continue
                    if stop_reason == "byte_limit" and yaml_bounded:
                        skipped_heavy_files += 1
                        continue
                    if stop_reason is not None:
                        truncated_reason = tier_cap_reason if stop_reason == "byte_limit" else stop_reason
                        break
                    continue
                if enforce_inline_yaml_cap and (heavy_asset_bytes + batch_heavy_bytes + cand_size > SEARCH_YAML_MAX_BYTES):
                    if batch:
                        if process_batch(batch, executor):
                            batch.clear()
                            batch_bytes = 0
                            batch_heavy_bytes = 0
                            break
                        batch.clear()
                        batch_bytes = 0
                        batch_heavy_bytes = 0
                    if heavy_asset_bytes + cand_size > SEARCH_YAML_MAX_BYTES:
                        skipped_heavy_files += 1
                        continue
                if read_bytes + batch_bytes + cand_size > tier_byte_cap:
                    if batch:
                        if process_batch(batch, executor):
                            batch.clear()
                            batch_bytes = 0
                            batch_heavy_bytes = 0
                            break
                        batch.clear()
                        batch_bytes = 0
                        batch_heavy_bytes = 0
                    if read_bytes + cand_size > tier_byte_cap:
                        truncated_reason = tier_cap_reason
                        break
                batch.append(cand)
                batch_bytes += cand_size
                if cand_is_heavy:
                    batch_heavy_bytes += cand_size
                if not use_rust_batch and executor is None and len(batch) >= 8 and SEARCH_WORKERS > 1:
                    executor = _get_search_executor(SEARCH_WORKERS)
                if len(batch) >= batch_limit:
                    batch_limit = effective_batch_size
                    if process_batch(batch, executor):
                        batch.clear()
                        batch_bytes = 0
                        batch_heavy_bytes = 0
                        break
                    batch.clear()
                    batch_bytes = 0
                    batch_heavy_bytes = 0
            if truncated_reason is not None:
                break
            batch_limit = effective_batch_size
            # Flush at each tier boundary so Tier 2/3 are skipped when Tier 1 already fills max_matches
            if batch:
                if process_batch(batch, executor):
                    batch.clear()
                    batch_bytes = 0
                    batch_heavy_bytes = 0
                    break
                batch.clear()
                batch_bytes = 0
                batch_heavy_bytes = 0

        if truncated_reason is None and skipped_heavy_files > 0:
            truncated_reason = "tier_budget"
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
        if skipped_heavy_files > 0:
            out["skipped_heavy_files"] = skipped_heavy_files
        if has_scope:
            out["scope_applied"] = True
        return out, read_bytes

    def _read(self, relative, *, expected_size=None, on_read=None, phase_sink=None):
        name = self._file(relative)
        with name.open("rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            if info.st_size > FILE_LIMIT:
                raise _tag_failure(WorkspaceError(f"Размер файла превышает {FILE_LIMIT // (1024 * 1024)} МиБ."), 'LIMIT_EXCEEDED')
            if expected_size is not None and info.st_size != expected_size:
                raise DirtyCsChanged("C# file size changed before verification.")
            with _work_phase(phase_sink, "source_read"):
                raw = file.read(FILE_LIMIT + 1 if expected_size is None else expected_size)
            if raw and on_read is not None:
                on_read(len(raw))
            if expected_size is not None and len(raw) != expected_size:
                raise DirtyCsChanged("C# file size changed during verification.")
            after = os.fstat(file.fileno())
        current = self._file(relative).stat()
        if len(raw) > FILE_LIMIT:
            raise _tag_failure(WorkspaceError(f"Размер файла превышает {FILE_LIMIT // (1024 * 1024)} МиБ."), 'LIMIT_EXCEEDED')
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
    def _iter_decoded_stream_blocks(file, encoding: str, start_offset: int, *, check_nul_text: bool,
                                    first: bytes | None = None, checkpoints=None, needs_text=None,
                                    phase_sink=None):
        if first is None:
            file.seek(start_offset)
        decoder = codecs.getincrementaldecoder(encoding)()
        carry = ""
        while True:
            chunk = file.read(SEARCH_STREAM_CHUNK_BYTES) if first is None else first
            first = None
            eof = not chunk
            block = None
            lines = 0
            with _work_phase(phase_sink, "line_processing"):
                digest, known = checkpoints.verify(chunk) if checkpoints is not None and not eof else (None, None)
                if (known is not None and known.decoder_state is not None
                        and (known.lines == 0 or not needs_text(known.lines))):
                    # Raw bytes and every preceding input block matched. The
                    # exact cached CR carry and partial codec bytes are safe.
                    decoder.setstate(known.decoder_state)
                    carry = known.carry
                    lines = known.lines
                    checkpoints.blocks.append(known)
                else:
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
                        block = buf if buf else None
                    else:
                        nl = buf.rfind("\n")
                        if nl >= 0:
                            carry = buf[nl + 1:] + next_cr
                            block = buf[:nl + 1]
                        else:
                            carry = buf + next_cr
                            if len(carry) > 4 * 1024 * 1024:
                                raise WorkspaceError("Строка в файле слишком длинная для потокового чтения.")
                    if checkpoints is not None:
                        lines = block.count("\n") + int(not block.endswith("\n")) if block else 0
                        if not eof:
                            checkpoints.record(digest, lines, decoder.getstate(), carry)
            if checkpoints is not None:
                if lines:
                    yield lines, block
            elif block is not None:
                yield block
            if eof:
                break

    @staticmethod
    def _iter_decoded_stream_lines(file, encoding: str, start_offset: int, *, check_nul_text: bool):
        for block in Workspace._iter_decoded_stream_blocks(
            file, encoding, start_offset, check_nul_text=check_nul_text,
            phase_sink=getattr(file, "phase_sink", None),
        ):
            parts = block.split("\n")
            for part in parts[:-1]:
                yield part + "\n"
            if parts[-1]:
                yield parts[-1]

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

    def _read_large_window(self, name: Path, relative: str, start: int, count: int, column: int,
                           *, on_read=None, phase_sink=None) -> dict:
        with name.open("rb") as file:
            finfo = os.fstat(file.fileno())
            if not stat.S_ISREG(finfo.st_mode) or finfo.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            if finfo.st_size > SEARCH_STREAM_FILE_LIMIT:
                raise WorkspaceError(
                    f"Размер файла превышает {SEARCH_STREAM_FILE_LIMIT // (1024 * 1024)} МиБ."
                )
            if on_read is not None or phase_sink is not None:
                file = _WindowReadStream(file, finfo.st_size, None, None, on_read, phase_sink)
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

    def read(self, relative, start, count, column=1, *, if_match: str | None = None,
             on_read=None, phase_sink=None):
        if not isinstance(start, int) or isinstance(start, bool) or start == 0:
            raise WorkspaceError("Укажите start_line >= 1 или отрицательное значение для чтения с конца файла.")
        name = self._file(relative)
        if if_match is not None and (
            not isinstance(if_match, str) or not re.fullmatch(r"[0-9a-f]{64}", if_match)
        ):
            raise _tag_failure(WorkspaceError("invalid_value: if_match must be a lowercase SHA-256 digest."), 'INVALID_ARGUMENT')
        stat_info = name.stat()
        if stat_info.st_size > FILE_LIMIT:
            if if_match is not None:
                raise _tag_failure(WorkspaceError("version_unavailable: This read has no SHA-256 digest."), 'VERSION_UNAVAILABLE')
            return self._read_large_window(name, relative, start, count, column,
                                           on_read=on_read, phase_sink=phase_sink)
        version = self._read(relative, on_read=on_read, phase_sink=phase_sink)
        with _work_phase(phase_sink, "line_processing"):
            # Check the same authorized snapshot before decoding or applying an old column.
            digest = version.sha256
            if if_match is not None and digest != if_match:
                raise _tag_failure(WorkspaceError("version_mismatch: The file changed; restart the read."), 'VERSION_MISMATCH')
            index = _READ_LINE_INDEX.for_snapshot(digest, lambda: version.text)
        if start < 0:
            start = max(1, index.total_lines + start + 1)
        return self._format_read_window(
            relative, list(index.lines(start, count)), start, index.total_lines, column,
            sha256=digest,
        )

    def _verify_stream_read(self, relative: str, file, before: os.stat_result) -> None:
        after = os.fstat(file.fileno())
        current = self._file(relative).stat()
        if (not stat.S_ISREG(after.st_mode) or after.st_nlink != 1
                or after.st_ctime_ns != before.st_ctime_ns
                or not (self._signature(before) == self._signature(after) == self._signature(current))):
            raise _tag_failure(WorkspaceError("Файл изменился во время чтения. Повторите запрос."), 'VERSION_MISMATCH')

    @staticmethod
    def _read_stream_encoding(head: bytes) -> tuple[str, int]:
        if head.startswith(codecs.BOM_UTF16_LE):
            return "utf-16-le", len(codecs.BOM_UTF16_LE)
        if head.startswith(codecs.BOM_UTF16_BE):
            return "utf-16-be", len(codecs.BOM_UTF16_BE)
        if b"\x00" in head:
            raise WorkspaceError("Поддерживаются только текстовые файлы в кодировке UTF-8 или UTF-16 с BOM.")
        return "utf-8", len(codecs.BOM_UTF8) if head.startswith(codecs.BOM_UTF8) else 0

    @staticmethod
    def _take_read_block(block: str, start: int, end: int, buffers: list[ReadWindowBuffer]) -> None:
        selected = [buf for buf in buffers if not buf.done and buf.start <= end
                    and buf.start + buf.count - 1 >= start]
        if selected:
            parts = block.split("\n")
            for buf in selected:
                buf.add_block(parts, start, end)

    def read_windows(self, relative, ranges, *, if_match: str | None = None,
                     deadline: float | None = None, max_scan_bytes: int | None = None,
                     on_read=None, phase_sink=None) -> tuple[list[dict], int]:
        """Read ordered windows of one authorized file; count source bytes, not output bytes."""
        try:
            requests = normalize_read_ranges(ranges)
            validate_read_options(if_match=if_match)
            if max_scan_bytes is not None and (
                not isinstance(max_scan_bytes, int) or isinstance(max_scan_bytes, bool) or max_scan_bytes < 0
            ):
                raise WorkspaceError("max_scan_bytes must be a nonnegative integer.")
            if deadline is not None and time.monotonic() >= deadline:
                raise WorkspaceError("Чтение не завершилось до истечения времени запроса.")
            name = self._file(relative)
            selected = name.stat()
            if selected.st_size > FILE_LIMIT and if_match is not None:
                raise _tag_failure(WorkspaceError("version_unavailable: This read has no SHA-256 digest."), 'VERSION_UNAVAILABLE')
            if max_scan_bytes is not None and selected.st_size > max_scan_bytes:
                raise _tag_failure(WorkspaceError("Превышен бюджет чтения файла для диапазонов."), 'LIMIT_EXCEEDED')
            if selected.st_size <= FILE_LIMIT:
                try:
                    version = self._read(relative, expected_size=selected.st_size, on_read=on_read,
                                         phase_sink=phase_sink)
                except DirtyCsChanged as exc:
                    raise _tag_failure(WorkspaceError("Файл изменился во время чтения. Повторите запрос."), 'VERSION_MISMATCH') from exc
                with _work_phase(phase_sink, "line_processing"):
                    digest = version.sha256
                    if if_match is not None and digest != if_match:
                        raise _tag_failure(WorkspaceError("version_mismatch: The file changed; restart the read."), 'VERSION_MISMATCH')
                    index = _READ_LINE_INDEX.for_snapshot(digest, lambda: version.text)
                pages = []
                for start, count, column in requests:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise WorkspaceError("Чтение не завершилось до истечения времени запроса.")
                    start = max(1, index.total_lines + start + 1) if start < 0 else start
                    buf = ReadWindowBuffer(start, count, column, READ_LIMIT)
                    for line in index.lines(start, count):
                        buf.add(line)
                        if buf.done:
                            break
                    pages.append(buf.finish(relative, index.total_lines, sha256=digest))
                return pages, len(version.raw)
            return self._read_large_windows(name, relative, selected, requests,
                                            deadline=deadline, max_scan_bytes=max_scan_bytes,
                                            on_read=on_read, phase_sink=phase_sink)
        except ReadWindowError as exc:
            raise _tag_read_window_failure(WorkspaceError(str(exc)), exc) from None

    def _read_large_windows(self, name: Path, relative: str, selected: os.stat_result, requests,
                            *, deadline: float | None, max_scan_bytes: int | None,
                            on_read=None, phase_sink=None) -> tuple[list[dict], int]:
        if selected.st_size > SEARCH_STREAM_FILE_LIMIT:
            raise _tag_failure(WorkspaceError(f"Размер файла превышает {SEARCH_STREAM_FILE_LIMIT // (1024 * 1024)} МиБ."), 'LIMIT_EXCEEDED')
        with name.open("rb") as file:
            before = os.fstat(file.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            if self._signature(before) != self._signature(selected):
                raise _tag_failure(WorkspaceError("Файл изменился во время чтения. Повторите запрос."), 'VERSION_MISMATCH')
            stream = _WindowReadStream(file, before.st_size, max_scan_bytes, deadline, on_read, phase_sink)
            head = stream.read(SEARCH_STREAM_CHUNK_BYTES)
            encoding, offset = self._read_stream_encoding(head)
            nul_text = encoding.startswith("utf-16")
            buffers = [ReadWindowBuffer(start, count, column, READ_LIMIT) if start > 0 else None
                       for start, count, column in requests]
            forward = [buf for buf in buffers if buf is not None]
            has_tail = len(forward) != len(requests)
            tail = deque()
            tail_weight = 0
            total = 0
            cache_key = (str(name), encoding, offset)
            checkpoints = None if has_tail else _LARGE_READ_LINE_INDEX.start(cache_key)

            def needs_text(lines: int) -> bool:
                return any(not buf.done and buf.start <= total + lines
                           and buf.start + buf.count - 1 > total for buf in forward)

            for item in self._iter_decoded_stream_blocks(
                stream, encoding, offset, check_nul_text=nul_text, first=head[offset:],
                checkpoints=checkpoints, needs_text=needs_text, phase_sink=phase_sink,
            ):
                start = total + 1
                if checkpoints is not None:
                    lines, block = item
                else:
                    block = item
                    lines = block.count("\n") + int(not block.endswith("\n"))
                total += lines
                if block is None:
                    continue
                with _work_phase(phase_sink, "line_processing"):
                    self._take_read_block(block, start, total, forward)
                if has_tail:
                    weight = sys.getsizeof(block) + 128
                    if weight > _READ_TAIL_CACHE_BYTES:
                        tail.clear()
                        tail_weight = 0
                    else:
                        while tail and tail_weight + weight > _READ_TAIL_CACHE_BYTES:
                            tail_weight -= tail.popleft()[3]
                        tail.append((start, total, block, weight))
                        tail_weight += weight
            self._verify_stream_read(relative, file, before)

            replay: list[ReadWindowBuffer] = []
            cached: list[ReadWindowBuffer] = []
            for i, (start, count, column) in enumerate(requests):
                if start >= 0:
                    continue
                buf = ReadWindowBuffer(max(1, total + start + 1), count, column, READ_LIMIT)
                buffers[i] = buf
                (cached if tail and buf.start >= tail[0][0] else replay).append(buf)
            if cached:
                for start, end, block, _ in tail:
                    self._take_read_block(block, start, end, cached)
            if replay:
                # Very distant tail-relative windows can start outside the
                # bounded tail. Replay one shared prefix, not one scan per range.
                scanned = 0
                last = max(buf.start + buf.count - 1 for buf in replay)
                for block in self._iter_decoded_stream_blocks(
                    stream, encoding, offset, check_nul_text=nul_text, phase_sink=phase_sink,
                ):
                    start = scanned + 1
                    scanned += block.count("\n") + int(not block.endswith("\n"))
                    self._take_read_block(block, start, scanned, replay)
                    if scanned >= last or all(buf.done for buf in replay):
                        break
                self._verify_stream_read(relative, file, before)
            if deadline is not None and time.monotonic() >= deadline:
                raise WorkspaceError("Чтение не завершилось до истечения времени запроса.")
            pages = [buf.finish(relative, total, sha256=None, read_only_large=True, file_bytes=before.st_size)
                     for buf in buffers]
            if checkpoints is not None:
                _LARGE_READ_LINE_INDEX.commit(cache_key, checkpoints)
            return pages, stream.input_bytes

    def read_large_unity_scene_sample(self, relative, max_chars: int, *,
                                      max_scan_bytes: int, on_read, tick) -> dict | None:
        """Private Unity .unity report path: bounded prefix, SHA only when completely read."""
        if not isinstance(relative, str) or not relative.casefold().endswith(".unity"):
            raise WorkspaceError("Large scene sampling requires a .unity path.")
        if (not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= 1_000_000
                or not isinstance(max_scan_bytes, int) or isinstance(max_scan_bytes, bool) or max_scan_bytes < 0):
            raise WorkspaceError("Invalid large Unity scene sample limits.")
        name = self._file(relative)
        selected = name.stat()
        if selected.st_size <= FILE_LIMIT:
            return None
        with name.open("rb") as file:
            before = os.fstat(file.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            if self._signature(before) != self._signature(selected):
                raise WorkspaceError("Файл изменился во время чтения. Повторите запрос.")
            full = before.st_size <= min(max_scan_bytes, SEARCH_STREAM_FILE_LIMIT)
            goal = before.st_size if full else min(max_scan_bytes, 4 * (max_chars + 1) + 4)
            if not full and goal < 4:  # Not enough bytes to distinguish a partial BOM.
                goal = 0
            digest = hashlib.sha256() if full else None
            sample: list[str] = []
            chars = 0
            offset = 0
            decoder = None
            while offset < goal:
                tick()
                chunk = file.read(min(SEARCH_STREAM_CHUNK_BYTES, goal - offset))
                if not chunk:
                    break
                on_read(len(chunk))
                if digest is not None:
                    digest.update(chunk)
                if decoder is None:
                    encoding, bom = self._read_stream_encoding(chunk)
                    decoder = codecs.getincrementaldecoder(encoding)()
                else:
                    bom = 0
                offset += len(chunk)
                try:
                    decoded = decoder.decode(chunk[bom:], final=full and offset == goal)
                except UnicodeDecodeError:
                    raise WorkspaceError("Файл должен быть в UTF-8 или UTF-16 с BOM.") from None
                if "\x00" in decoded:
                    raise WorkspaceError("Файл содержит нулевые байты.")
                if chars <= max_chars:
                    prefix = decoded[:max_chars + 1 - chars]
                    sample.append(prefix)
                    chars += len(prefix)
                if not full and chars > max_chars:
                    break
            tick()
            self._verify_stream_read(relative, file, before)
            if full and offset != before.st_size:
                raise WorkspaceError("Файл изменился во время чтения. Повторите запрос.")
            text = "".join(sample)
            truncated = not full or len(text) > max_chars
            text = text[:max_chars]
            if truncated and len(text) and not text.endswith(("\n", "\r")):
                last = max(text.rfind("\n"), text.rfind("\r"))
                text = text[:last + 1]
            return {"path": relative, "bytes": before.st_size, "text": text, "truncated": truncated,
                    "read_only_large": True, "sha256": digest.hexdigest() if digest is not None else None,
                    "stream_limited": not full}


    def scan_unity_scene(self, relative, *, max_scan_bytes: int, on_read, tick, on_chunk,
                         phase_sink=None) -> dict:
        """Feed bounded decoded chunks from one authorized .unity stream to its offline parser."""
        if not isinstance(relative, str) or not relative.casefold().endswith(".unity"):
            raise WorkspaceError("Full scene scanning requires a .unity path.")
        if not isinstance(max_scan_bytes, int) or isinstance(max_scan_bytes, bool) or max_scan_bytes < 0:
            raise WorkspaceError("Invalid full Unity scene scan budget.")
        tick()
        name = self._file(relative)
        selected = name.stat()
        with name.open("rb", buffering=0) as file:
            before = os.fstat(file.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            # On Windows path stat and descriptor stat need not represent ctime
            # alike. Keep their shared identity/size/mtime comparison; the final
            # check still compares ctime before and after on this same handle.
            if (self._signature(before) != self._signature(selected)
                    or (os.name != "nt" and before.st_ctime_ns != selected.st_ctime_ns)):
                raise _tag_failure(WorkspaceError("Файл изменился во время чтения."), 'VERSION_MISMATCH')
            goal = min(before.st_size, max_scan_bytes, SEARCH_STREAM_FILE_LIMIT)
            if goal < 4 and goal < before.st_size:
                goal = 0  # A partial BOM cannot be safely classified.
            offset = 0
            decoder = None
            stopped = False
            digest = hashlib.sha256()
            while offset < goal:
                tick()
                with _work_phase(phase_sink, "source_read"):
                    chunk = file.read(min(SEARCH_STREAM_CHUNK_BYTES, goal - offset))
                offset += len(chunk)
                if chunk:
                    on_read(len(chunk))
                if not chunk or (decoder is None and len(chunk) < min(4, goal)):
                    raise _tag_failure(WorkspaceError("Файл изменился во время чтения."), 'VERSION_MISMATCH')
                with _work_phase(phase_sink, "line_processing"):
                    digest.update(chunk)
                    bom = 0
                    if decoder is None:
                        encoding, bom = self._read_stream_encoding(chunk)
                        decoder = codecs.getincrementaldecoder(encoding)()
                    try:
                        decoded = decoder.decode(chunk[bom:], final=offset == before.st_size)
                    except UnicodeDecodeError:
                        raise WorkspaceError("Файл должен быть в UTF-8 или UTF-16 с BOM.") from None
                    if "\x00" in decoded:
                        raise WorkspaceError("Файл содержит нулевые байты.")
                    if decoded and on_chunk(decoded) is False:
                        stopped = True
                if stopped:
                    break
            tick()
            self._verify_stream_read(relative, file, before)
            tick()
            complete = offset == before.st_size
            return {"path": relative, "bytes": before.st_size, "scanned_bytes": offset,
                    "sha256": digest.hexdigest() if complete else None, "scan_complete": complete,
                    "stream_limited": not stopped and not complete}

    def walk_files(self, relative=".", pattern="*", max_files=500, deadline=None, exclude=()):
        match_all, fast_suffix_tuple, glob_patterns = self._compile_glob_patterns(pattern)
        suffix_filter = self._directory_suffix_filter(match_all, fast_suffix_tuple, glob_patterns)
        narrow_scan = {"suffix_filter": suffix_filter} if suffix_filter else {}
        if not isinstance(max_files, int) or isinstance(max_files, bool) or not 1 <= max_files <= 2000:
            raise WorkspaceError("Укажите max_files от 1 до 2000.")
        exclude_patterns = self._normalize_exclude(exclude)
        root_folder, root_info = self._target(relative)
        if not stat.S_ISDIR(root_info.st_mode):
            raise WorkspaceError("Укажите папку в проекте.")
        root_rel = "" if root_folder == self.root else root_folder.relative_to(self.root).as_posix()
        scope = self.active_scope()
        has_scope = not scope.is_empty
        if has_scope and root_rel and scope.is_dir_excluded(root_rel.casefold()):
            return []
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
                    **narrow_scan,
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
                        rel_dir_folded = rel_dir.casefold()
                        if has_scope and scope.is_dir_excluded(rel_dir_folded):
                            continue
                        if exclude_patterns and self._is_excluded(
                            entry_folded, rel_dir_folded, exclude_patterns, is_dir=True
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
                    rel_posix_folded = rel_posix.casefold()
                    if has_scope and scope.is_file_excluded(rel_posix_folded):
                        continue
                    if exclude_patterns and self._is_excluded(entry_folded, rel_posix_folded, exclude_patterns):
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

    def read_version_with_bytes(self, relative, max_chars=200_000, *, include_text: bool = True):
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= 1_000_000:
            raise WorkspaceError("Укажите max_chars от 1 до 1 000 000.")
        if not isinstance(include_text, bool):
            raise WorkspaceError("include_text должен быть булевым значением.")
        version = self._read(relative)
        text = NEWLINE.sub("\n", version.text)
        total_lines = 0 if not text else (text.count("\n") + (0 if text.endswith("\n") else 1))
        truncated = include_text and len(text) > max_chars
        payload = {
            "path": relative,
            "sha256": version.sha256,
            "bytes": len(version.raw),
            "total_lines": total_lines,
            "truncated": truncated,
            "text": text[:max_chars] if include_text else "",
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

    @staticmethod
    def _detect_image_info(raw: bytes, relative: str) -> tuple[str, int | None, int | None]:
        """Detect image MIME type and (width, height) from magic bytes without external deps."""
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            w = h = None
            if len(raw) >= 24 and raw[12:16] == b"IHDR":
                w, h = struct.unpack(">II", raw[16:24])
            return "image/png", w, h
        if raw.startswith(b"\xff\xd8\xff"):
            w = h = None
            pos = 2
            n = len(raw)
            while pos + 4 <= n:
                if raw[pos] != 0xFF:
                    break
                while pos < n and raw[pos] == 0xFF:
                    pos += 1
                if pos >= n:
                    break
                marker = raw[pos]
                pos += 1
                if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                    continue
                if pos + 2 > n:
                    break
                seg_len = struct.unpack(">H", raw[pos:pos + 2])[0]
                if seg_len < 2 or pos + seg_len > n:
                    break
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    if pos + 7 <= n:
                        h, w = struct.unpack(">HH", raw[pos + 3:pos + 7])
                    break
                pos += seg_len
            return "image/jpeg", w, h
        if raw.startswith((b"GIF87a", b"GIF89a")):
            w = h = None
            if len(raw) >= 10:
                w, h = struct.unpack("<HH", raw[6:10])
            return "image/gif", w, h
        if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            w = h = None
            if len(raw) >= 30 and raw[12:16] == b"VP8X":
                w = 1 + int.from_bytes(raw[24:27], "little")
                h = 1 + int.from_bytes(raw[27:30], "little")
            elif len(raw) >= 30 and raw[12:16] == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
                raw_w, raw_h = struct.unpack("<HH", raw[26:30])
                w, h = raw_w & 0x3FFF, raw_h & 0x3FFF
            elif len(raw) >= 25 and raw[12:16] == b"VP8L" and raw[20] == 0x2F:
                bits = struct.unpack("<I", raw[21:25])[0]
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
            return "image/webp", w, h
        _, ext = os.path.splitext((relative or "").casefold())
        raise WorkspaceError(
            f"Файл '{relative}' не является поддерживаемым изображением (поддерживаются PNG, JPEG, WebP, GIF; расширение '{ext or 'нет'}')."
        )

    def read_image(self, relative: str, *, max_bytes: int = IMAGE_FILE_LIMIT) -> dict:
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or not 1024 <= max_bytes <= IMAGE_MAX_LIMIT:
            raise WorkspaceError(f"Укажите max_bytes от 1024 до {IMAGE_MAX_LIMIT}.")
        name = self._file(relative)
        with name.open("rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
            if info.st_size > max_bytes:
                raise WorkspaceError(
                    f"Размер изображения ({info.st_size} байт) превышает лимит {max_bytes // (1024 * 1024)} МиБ."
                )
            raw = file.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise WorkspaceError(
                f"Размер изображения превышает лимит {max_bytes // (1024 * 1024)} МиБ."
            )
        if not raw:
            raise WorkspaceError(f"Файл '{relative}' пуст.")
        mime_type, width, height = self._detect_image_info(raw, relative)
        payload = {
            "path": relative,
            "mime_type": mime_type,
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "data_base64": base64.b64encode(raw).decode("ascii"),
        }
        if width is not None and height is not None:
            payload["width"] = width
            payload["height"] = height
        return payload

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
        at_line: int | None = None,
        if_match: str | None = None,
        on_outline=None,
        on_read=None,
    ):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200:
            raise WorkspaceError("Укажите непустое имя символа длиной до 200 символов.")
        if not isinstance(include_attributes, bool):
            raise WorkspaceError("include_attributes должен быть булевым значением.")
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= 1_000_000:
            raise WorkspaceError("Укажите max_chars от 1 до 1 000 000.")

        if at_line is not None and (type(at_line) is not int or at_line < 1):
            raise _tag_failure(WorkspaceError("at_line must be a positive declaration line."), "INVALID_ARGUMENT")
        try:
            validate_read_options(if_match=if_match)
        except ReadWindowError as exc:
            raise _tag_read_window_failure(WorkspaceError(str(exc)), exc) from None

        version = self._read(relative) if on_read is None else self._read(relative, on_read=on_read)
        digest = version.sha256
        if if_match is not None and digest != if_match:
            raise _tag_failure(WorkspaceError("The file changed; refresh the source outline."), "VERSION_MISMATCH")
        text = NEWLINE.sub("\n", version.text)
        if at_line is not None and at_line > text.count("\n") + int(bool(text) and not text.endswith("\n")):
            raise _tag_failure(WorkspaceError("at_line is outside the source file."), "INVALID_ARGUMENT")
        rel_key = self._norm_cache_key(relative)
        verify_snapshot = at_line is not None or if_match is not None or on_outline is not None

        def _load_symbols(inc_nested: bool) -> tuple[list[dict], str]:
            cached = self._cache_get_outline(
                rel_key, True, inc_nested, version.info.st_mtime_ns, version.info.st_size
            )
            if cached is not None and (not verify_snapshot or cached.get("sha256") == digest):
                return cached["symbols"], cached["language"]
            try:
                outline = extract_outline(text, relative, include_fields=True, include_nested=inc_nested)
            except ValueError as exc:
                raise WorkspaceError(str(exc)) from None
            syms = outline["symbols"]
            lang = outline["language"]
            cache_payload = {
                "path": relative,
                "sha256": digest,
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

        nested_symbols = None
        if at_line is not None:
            # Explicit selection must see every declaration the outline can describe.
            nested_symbols, language = _load_symbols(True)
            try:
                sym, extra = resolve_symbol(nested_symbols, name, at_line=at_line)
            except LookupError as exc:
                raise WorkspaceError(str(exc)) from None
        else:
            # Keep the legacy compact-first lookup and nested fallback.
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
        if at_line is not None and not (1 <= start_line <= at_line <= sym["end_line"] <= total_lines):
            raise WorkspaceError("This declaration has no exact source span. Use read_file.")
        start_line = max(1, min(start_line, max(1, total_lines)))
        end_line = max(start_line, min(sym["end_line"], total_lines))
        body_lines = lines[start_line - 1:end_line]
        sym_text = "\n".join(body_lines) + ("\n" if body_lines else "")
        truncated = len(sym_text) > max_chars

        payload = {
            "path": relative,
            "sha256": digest,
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
        if on_outline is not None:
            on_outline(nested_symbols if nested_symbols is not None else _load_symbols(True)[0])
        return payload, len(version.raw)

    def _read_for_edit(self, relative, expected_sha):
        if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise WorkspaceError("Передайте sha256 из результата read_file.")
        before = self._read(relative)
        if before.sha256 != expected_sha:
            raise _tag_failure(WorkspaceError("Версия файла изменилась. Сначала прочитайте файл заново."), 'VERSION_MISMATCH')
        return before

    @staticmethod
    def _line_number_at(original: str, offset: int) -> int:
        return len(NEWLINE.findall(original, 0, offset)) + 1

    @staticmethod
    def _format_ambiguous_spans_error(
        original: str,
        hits: list[tuple[int, int]],
        *,
        more: bool = False,
        prefix: str = "",
        mode_note: str = "",
    ) -> str:
        count_lbl = f"{len(hits)}+ совпадений" if more else f"{len(hits)} совпадений"
        header = (
            f"{prefix}фрагмент old_text встречается несколько раз ({count_lbl}{mode_note}). Добавьте контекст или укажите near_line:"
            if prefix
            else f"Фрагмент old_text встречается несколько раз ({count_lbl}{mode_note}). Добавьте контекст или укажите near_line:"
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
    def _format_ambiguous_match_error(
        original: str,
        pattern: re.Pattern,
        *,
        prefix: str = "",
        mode_note: str = "",
    ) -> str:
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
        return Workspace._format_ambiguous_spans_error(
            original, hits, more=more, prefix=prefix, mode_note=mode_note
        )

    @staticmethod
    def _detect_escape_mismatch(original: str, old: str) -> tuple[int, int, str] | None:
        if not old or len(old) > 4000:
            return None
        old_norm = NEWLINE.sub("\n", old)
        # Direction A: non-raw string literal in Python unescaped \n / \t / \\ into real chars
        if "\n" in old_norm or "\t" in old_norm or "\\" in old_norm:
            parts: list[str] = []
            has_special = False
            for ch in old_norm:
                if ch == "\n":
                    parts.append(r"(?:\\n|" + EXACT_NEWLINE + r")")
                    has_special = True
                elif ch == "\t":
                    parts.append(r"(?:\\t|\t)")
                    has_special = True
                elif ch == "\\":
                    parts.append(r"(?:\\\\|\\)")
                    has_special = True
                else:
                    parts.append(re.escape(ch))
            if has_special:
                match = re.compile("".join(parts)).search(original)
                if match is not None:
                    return (
                        match.start(),
                        match.end(),
                        "вероятно экранирование \\n/\\t/\\\\ в не-raw строке — используйте r\"\"\"...\"\"\"",
                    )
        # Direction B: literal \n / \t / \r / \\ in old_text while file has real newlines/tabs/chars
        if any(seq in old_norm for seq in ("\\n", "\\t", "\\r", "\\\\")):
            parts = []
            idx = 0
            length = len(old_norm)
            while idx < length:
                if old_norm[idx] == "\\" and idx + 1 < length and old_norm[idx + 1] in ("n", "t", "r", "\\"):
                    nxt = old_norm[idx + 1]
                    if nxt == "n":
                        parts.append(r"(?:\\n|" + EXACT_NEWLINE + r")")
                    elif nxt == "t":
                        parts.append(r"(?:\\t|\t)")
                    elif nxt == "r":
                        parts.append(r"(?:\\r|\r)")
                    else:
                        parts.append(r"(?:\\\\|\\)")
                    idx += 2
                elif old_norm[idx] == "\n":
                    parts.append(EXACT_NEWLINE)
                    idx += 1
                else:
                    parts.append(re.escape(old_norm[idx]))
                    idx += 1
            match = re.compile("".join(parts)).search(original)
            if match is not None:
                return (
                    match.start(),
                    match.end(),
                    "в old_text переданы буквальные \\n/\\t/\\\\ вместо реальных переносов/символов файла — проверьте экранирование или r\"\"\"...\"\"\"",
                )
        return None

    @staticmethod
    def _format_not_found_error(original: str, old: str, *, prefix: str = "") -> str:
        base = (
            f"{prefix}точный фрагмент old_text не найден в файле."
            if prefix
            else "Точный фрагмент old_text не найден в файле."
        )
        orig_lines = NEWLINE.sub("\n", original).split("\n")
        old_lines = NEWLINE.sub("\n", old).split("\n")
        esc_hit = Workspace._detect_escape_mismatch(original, old)
        if esc_hit is not None and orig_lines:
            m_start, m_end, esc_note = esc_hit
            best_start = max(0, Workspace._line_number_at(original, m_start) - 1)
            end_line = Workspace._line_number_at(original, max(m_start, m_end - 1))
            best_win_len = max(1, end_line - best_start)
            ctx_start = max(0, best_start - 2)
            ctx_end = min(len(orig_lines), best_start + max(4, min(best_win_len + 2, 8)))
            if ctx_end - ctx_start > 10:
                ctx_end = ctx_start + 10
            snippet = "\n".join(f"  {i + 1}: {orig_lines[i][:140]}" for i in range(ctx_start, ctx_end))
            actual_win = orig_lines[best_start:best_start + best_win_len]
            diff_lines = [
                ln[:140]
                for ln in difflib.unified_diff(old_lines, actual_win, fromfile="old_text", tofile="file", lineterm="", n=1)
                if not ln.startswith(("---", "+++", "@@"))
            ]
            diff_section = ""
            if diff_lines:
                shown = diff_lines[:8]
                if len(diff_lines) > 8:
                    shown.append(f"... (+{len(diff_lines) - 8} diff lines)")
                diff_section = "\nОтличия (- old_text / + файл):\n" + "\n".join(f"  {ln}" for ln in shown)
            return (
                f"{base} ({esc_note}). Ближайший фрагмент (строки {ctx_start + 1}–{ctx_end} из {len(orig_lines)}):\n"
                f"{snippet}{diff_section}"
            )
        non_empty = [(idx, ln.strip()) for idx, ln in enumerate(old_lines) if ln.strip()]
        if not non_empty or not orig_lines:
            return f"{base} (в файле {len(orig_lines)} строк)."

        # Pick up to 3 distinct anchors (longest non-empty lines across old_text)
        # so a single typo or extra line does not break block localization.
        long_candidates = [pair for pair in non_empty if len(pair[1]) >= 6]
        pool = long_candidates or non_empty
        ranked_anchors = sorted(pool, key=lambda pair: (-len(pair[1]), pair[0]))
        anchors: list[tuple[int, str]] = []
        seen_anchor_txt: set[str] = set()
        for pair in ranked_anchors:
            key = pair[1].casefold()
            if key not in seen_anchor_txt:
                seen_anchor_txt.add(key)
                anchors.append(pair)
                if len(anchors) >= 3:
                    break

        orig_stripped = [ln.strip() for ln in orig_lines]
        orig_low = [s.casefold() for s in orig_stripped]

        cand_starts: list[int] = []
        seen_starts: set[int] = set()

        def _add_start(idx: int) -> None:
            s_idx = max(0, min(idx, max(0, len(orig_lines) - 1)))
            if s_idx not in seen_starts:
                seen_starts.add(s_idx)
                cand_starts.append(s_idx)

        for a_rel, a_strip in anchors:
            for i, s in enumerate(orig_stripped):
                if s == a_strip:
                    _add_start(i - a_rel)
                    if len(cand_starts) >= 35:
                        break
            if len(cand_starts) >= 35:
                break

        if not cand_starts:
            for a_rel, a_strip in anchors:
                if len(a_strip) < 4:
                    continue
                a_low = a_strip.casefold()
                for i, s_low in enumerate(orig_low):
                    if a_low in s_low:
                        _add_start(i - a_rel)
                        if len(cand_starts) >= 35:
                            break
                if len(cand_starts) >= 35:
                    break

        if not cand_starts and len(orig_lines) <= 4000:
            scored_starts: list[tuple[float, int]] = []
            for a_rel, a_strip in anchors[:2]:
                a_low = a_strip.casefold()
                for i, s_low in enumerate(orig_low):
                    if not s_low:
                        continue
                    sm = difflib.SequenceMatcher(None, a_low, s_low)
                    if sm.quick_ratio() >= 0.55:
                        ratio = sm.ratio()
                        if ratio >= 0.55:
                            scored_starts.append((ratio, max(0, i - a_rel)))
            scored_starts.sort(reverse=True)
            for _, st in scored_starts[:10]:
                _add_start(st)

        old_stripped = [ln.strip() for ln in old_lines]
        old_joined = "\n".join(old_stripped).casefold()
        old_len = len(old_lines)
        win_lengths = [old_len]
        if old_len > 1:
            win_lengths.append(old_len - 1)
        win_lengths.append(old_len + 1)

        best_score = 0.0
        best_start = -1
        best_win_len = old_len
        ws_mismatch = False
        for blk_start in cand_starts[:35]:
            # Check blk_start and +-1 shift for extra/missing leading line
            for shift in (0, -1, 1):
                st = blk_start + shift
                if st < 0 or st >= len(orig_lines):
                    continue
                for wlen in win_lengths:
                    win_stripped = orig_stripped[st:st + wlen]
                    if not win_stripped:
                        continue
                    if wlen == old_len and win_stripped == old_stripped:
                        best_score = 1.0
                        best_start = st
                        best_win_len = wlen
                        ws_mismatch = True
                        break
                    score = difflib.SequenceMatcher(
                        None, old_joined, "\n".join(win_stripped).casefold()
                    ).ratio()
                    if score > best_score:
                        best_score = score
                        best_start = st
                        best_win_len = wlen
                if ws_mismatch:
                    break
            if ws_mismatch:
                break

        if best_start < 0 or best_score < 0.45:
            return f"{base} (в файле {len(orig_lines)} строк)."

        ctx_start = max(0, best_start - 2)
        ctx_end = min(len(orig_lines), best_start + max(4, min(best_win_len + 2, 8)))
        if ctx_end - ctx_start > 10:
            ctx_end = ctx_start + 10
        snippet = "\n".join(f"  {i + 1}: {orig_lines[i][:140]}" for i in range(ctx_start, ctx_end))
        ws_note = " (вероятно отличие в отступах/пробелах)" if ws_mismatch else ""
        sim_note = f", схожесть {int(round(best_score * 100))}%" if best_score >= 0.55 and not ws_mismatch else ""
        diff_section = ""
        if best_score >= 0.55:
            actual_win = orig_lines[best_start:best_start + best_win_len]
            diff_lines = [
                ln[:140]
                for ln in difflib.unified_diff(old_lines, actual_win, fromfile="old_text", tofile="file", lineterm="", n=1)
                if not ln.startswith(("---", "+++", "@@"))
            ]
            if diff_lines:
                shown = diff_lines[:8]
                if len(diff_lines) > 8:
                    shown.append(f"... (+{len(diff_lines) - 8} diff lines)")
                diff_section = "\nОтличия (- old_text / + файл):\n" + "\n".join(f"  {ln}" for ln in shown)
        return (
            f"{base}{ws_note} Ближайший фрагмент (строки {ctx_start + 1}–{ctx_end} из {len(orig_lines)}{sim_note}):\n"
            f"{snippet}{diff_section}"
        )

    @classmethod
    def _resolve_pattern_match(
        cls,
        original: str,
        pattern: re.Pattern,
        *,
        near_line: int | None = None,
        prefix: str = "",
        mode_note: str = "",
    ) -> tuple[int, int] | None:
        first = pattern.search(original)
        if first is None:
            return None
        second = pattern.search(original, first.start() + 1)
        if second is None:
            return first.start(), first.end()
        if near_line is None:
            raise WorkspaceError(
                cls._format_ambiguous_match_error(original, pattern, prefix=prefix, mode_note=mode_note)
            )

        # Collect all occurrences and pick the uniquely closest match to near_line.
        scored: list[tuple[int, int, int, int]] = []
        pos = first.start()
        while len(scored) < 500:
            found = pattern.search(original, pos)
            if found is None:
                break
            line_no = cls._line_number_at(original, found.start())
            scored.append((abs(line_no - near_line), found.start(), found.end(), line_no))
            pos = found.start() + 1
        scored.sort(key=lambda item: (item[0], item[1]))
        if len(scored) >= 2 and scored[0][0] == scored[1][0]:
            raise WorkspaceError(
                cls._format_ambiguous_match_error(original, pattern, prefix=prefix, mode_note=mode_note)
                + f"\n(near_line={near_line} равноудалена от L{scored[0][3]} и L{scored[1][3]}.)"
            )
        return scored[0][1], scored[0][2]

    @staticmethod
    def _reindent_replacement(new_text: str, base_old: str, base_file: str) -> str | None:
        if not new_text:
            return ""
        n_ends_nl = bool(NEWLINE.search(new_text[-1:]))
        n_all = NEWLINE.split(new_text)
        n_core = n_all[:-1] if n_ends_nl else n_all
        out: list[str] = []
        for ln in n_core:
            if not ln.strip(" \t"):
                out.append("")
                continue
            if base_old and not ln.startswith(base_old):
                return None
            out.append(base_file + ln[len(base_old):])
        res = "\n".join(out)
        if n_ends_nl:
            res += "\n"
        return res

    @classmethod
    def _resolve_indent_adjusted_match(
        cls,
        original: str,
        old: str,
        new: str,
        *,
        near_line: int | None = None,
        prefix: str = "",
    ) -> tuple[int, int, str] | None:
        old_ends_nl = bool(NEWLINE.search(old[-1:]))
        old_all = NEWLINE.split(old)
        old_core = old_all[:-1] if old_ends_nl else old_all
        if not old_core:
            return None

        old_meta: list[tuple[str, str]] = []
        non_empty_indices: list[int] = []
        for idx, ln in enumerate(old_core):
            stripped = ln.strip(" \t")
            indent = ln[:len(ln) - len(ln.lstrip(" \t"))]
            old_meta.append((stripped, indent))
            if stripped:
                non_empty_indices.append(idx)
        if not non_empty_indices:
            return None

        # Base old indent = shortest indent among non-empty lines; every other non-empty line must share it as prefix.
        base_idx = min(non_empty_indices, key=lambda idx: (len(old_meta[idx][1]), idx))
        base_old_indent = old_meta[base_idx][1]
        for idx in non_empty_indices:
            if base_old_indent and not old_meta[idx][1].startswith(base_old_indent):
                return None

        orig_spans: list[tuple[int, int, int, str]] = []
        pos = 0
        for m_nl in NEWLINE.finditer(original):
            c_end = m_nl.start()
            l_end = m_nl.end()
            orig_spans.append((pos, c_end, l_end, original[pos:c_end]))
            pos = l_end
        if pos < len(original) or not orig_spans:
            orig_spans.append((pos, len(original), len(original), original[pos:]))

        n = len(old_core)
        if n > len(orig_spans):
            return None
        orig_stripped = [sp[3].strip(" \t") for sp in orig_spans]
        old_stripped = [m[0] for m in old_meta]

        anchor_rel = non_empty_indices[0]
        anchor_txt = old_stripped[anchor_rel]
        candidates: list[tuple[int, int, str, int]] = []
        for i, line_txt in enumerate(orig_stripped):
            if line_txt != anchor_txt:
                continue
            st = i - anchor_rel
            if st < 0 or st + n > len(orig_spans):
                continue
            if orig_stripped[st:st + n] != old_stripped:
                continue
            if old_ends_nl and orig_spans[st + n - 1][2] == orig_spans[st + n - 1][1]:
                continue
            f_base_line = orig_spans[st + base_idx][3]
            base_file_indent = f_base_line[:len(f_base_line) - len(f_base_line.lstrip(" \t"))]
            uniform = True
            for k in non_empty_indices:
                rel_indent = old_meta[k][1][len(base_old_indent):]
                f_line = orig_spans[st + k][3]
                f_indent = f_line[:len(f_line) - len(f_line.lstrip(" \t"))]
                if f_indent != base_file_indent + rel_indent:
                    uniform = False
                    break
            if not uniform:
                continue
            adj_new = cls._reindent_replacement(new, base_old_indent, base_file_indent)
            if adj_new is None:
                continue
            span_start = orig_spans[st][0]
            span_end = orig_spans[st + n - 1][2] if old_ends_nl else orig_spans[st + n - 1][1]
            candidates.append((span_start, span_end, adj_new, st + 1))

        if not candidates:
            return None
        if len(candidates) == 1:
            c0 = candidates[0]
            return c0[0], c0[1], c0[2]
        cand_spans = [(c[0], c[1]) for c in candidates]
        mode_note = ", с учётом сдвига отступа"
        if near_line is None:
            raise WorkspaceError(
                cls._format_ambiguous_spans_error(original, cand_spans, prefix=prefix, mode_note=mode_note)
            )
        scored = sorted(
            ((abs(c[3] - near_line), c[0], c[1], c[2], c[3]) for c in candidates),
            key=lambda item: (item[0], item[1]),
        )
        if len(scored) >= 2 and scored[0][0] == scored[1][0]:
            raise WorkspaceError(
                cls._format_ambiguous_spans_error(original, cand_spans, prefix=prefix, mode_note=mode_note)
                + f"\n(near_line={near_line} равноудалена от L{scored[0][4]} и L{scored[1][4]}.)"
            )
        return scored[0][1], scored[0][2], scored[0][3]

    @classmethod
    def _resolve_text_match(
        cls,
        original: str,
        old: str,
        *,
        new: str = "",
        near_line: int | None = None,
        prefix: str = "",
    ) -> tuple[int, int, str, str]:
        if near_line is not None:
            if not isinstance(near_line, int) or isinstance(near_line, bool) or near_line < 1:
                raise WorkspaceError(f"{prefix}near_line должен быть целым числом >= 1.")

        # 1. Exact match (with normalized line endings)
        old_lines = NEWLINE.split(old)
        exact_pattern = re.compile(EXACT_NEWLINE.join(re.escape(piece) for piece in old_lines))
        exact_hit = cls._resolve_pattern_match(
            original, exact_pattern, near_line=near_line, prefix=prefix
        )
        if exact_hit is not None:
            return exact_hit[0], exact_hit[1], new, "exact"

        # 2. Trailing horizontal whitespace tolerance (rstrip)
        old_rstripped = [ln.rstrip(" \t") for ln in old_lines]
        if any(ln.strip(" \t") for ln in old_lines) and (len(old_lines) >= 2 or old_rstripped != old_lines):
            rs_parts = [re.escape(piece) + r"[ \t]*" for piece in old_rstripped[:-1]]
            last_raw = old_lines[-1]
            last_rs = old_rstripped[-1]
            if last_raw == "":
                rs_parts.append("")
            elif last_raw != last_rs:
                rs_parts.append(re.escape(last_rs) + r"[ \t]*(?=\r|\n|$)")
            else:
                rs_parts.append(re.escape(last_rs))
            rstrip_pattern = re.compile(EXACT_NEWLINE.join(rs_parts))
            rstrip_hit = cls._resolve_pattern_match(
                original,
                rstrip_pattern,
                near_line=near_line,
                prefix=prefix,
                mode_note=", без учёта хвостовых пробелов",
            )
            if rstrip_hit is not None:
                return rstrip_hit[0], rstrip_hit[1], new, "rstrip"

        # 3. Uniform indentation shift across full lines (indent_adjusted)
        indent_hit = cls._resolve_indent_adjusted_match(
            original, old, new, near_line=near_line, prefix=prefix
        )
        if indent_hit is not None:
            return indent_hit[0], indent_hit[1], indent_hit[2], "indent_adjusted"

        raise WorkspaceError(cls._format_not_found_error(original, old, prefix=prefix))

    @staticmethod
    def _format_batch_match_errors(errors: list[tuple[int, str, str]]) -> str:
        idx_list = ", ".join(f"#{idx}" for idx, _, _ in errors)
        kinds = {kind for _, kind, _ in errors}
        if kinds == {"match_not_found"}:
            header = f"Не найдены фрагменты old_text для {len(errors)} правок ({idx_list}):"
        elif kinds == {"ambiguous_match"}:
            header = f"Фрагменты old_text встречаются несколько раз для {len(errors)} правок ({idx_list}):"
        else:
            header = f"Не удалось сопоставить фрагменты old_text для {len(errors)} правок ({idx_list}):"
        max_details = 5
        blocks = [msg for _, _, msg in errors[:max_details]]
        if len(errors) > max_details:
            rest = ", ".join(f"#{idx}" for idx, _, _ in errors[max_details:])
            blocks.append(f"... и ещё {len(errors) - max_details} правок с ошибками ({rest}).")
        return header + "\n\n" + "\n\n".join(blocks)

    def prepare_edit(self, relative, expected_sha, old, new, *, near_line=None):
        if not isinstance(old, str) or not old or "\x00" in old:
            raise WorkspaceError("Укажите непустой фрагмент old_text без нулевых символов.")
        if not isinstance(new, str) or "\x00" in new:
            raise WorkspaceError("Укажите корректный фрагмент new_text без нулевых символов.")
        before = self._read_for_edit(relative, expected_sha)
        original = before.text
        start, end, adj_new, match_mode = self._resolve_text_match(
            original, old, new=new, near_line=near_line
        )
        return self._prepare_change(
            relative, before, original, start, end, adj_new, match_mode=match_mode
        )

    def prepare_batch_edit(self, relative, expected_sha, edits):
        if not isinstance(edits, (list, tuple)) or not 1 <= len(edits) <= 50:
            raise WorkspaceError("Передайте от 1 до 50 замен в edits.")
        before = self._read_for_edit(relative, expected_sha)
        original = before.text
        parsed: list[tuple[int, str, str, int | None]] = []
        for idx, item in enumerate(edits, 1):
            near_line = None
            if isinstance(item, dict):
                allowed = {"old_text", "new_text", "near_line"}
                if not {"old_text", "new_text"}.issubset(item.keys()) or not set(item.keys()).issubset(allowed):
                    raise WorkspaceError(
                        f"Правка #{idx}: ожидаются ключи 'old_text', 'new_text' и опционально 'near_line'."
                    )
                old, new = item["old_text"], item["new_text"]
                near_line = item.get("near_line")
            elif isinstance(item, (list, tuple)) and len(item) in (2, 3):
                old, new = item[0], item[1]
                if len(item) == 3:
                    near_line = item[2]
            else:
                raise WorkspaceError(
                    f"Правка #{idx}: ожидается (old_text, new_text[, near_line]) или словарь."
                )
            if not isinstance(old, str) or not old or "\x00" in old:
                raise WorkspaceError(f"Правка #{idx}: укажите непустой old_text без нулевых символов.")
            if not isinstance(new, str) or "\x00" in new:
                raise WorkspaceError(f"Правка #{idx}: некорректный new_text.")
            if near_line is not None and (not isinstance(near_line, int) or isinstance(near_line, bool) or near_line < 1):
                raise WorkspaceError(f"Правка #{idx}: near_line должен быть целым числом >= 1.")
            parsed.append((idx, old, new, near_line))

        spans: list[tuple[int, int, str, int, str]] = []
        match_errors: list[tuple[int, str, str]] = []
        for idx, old, new, near_line in parsed:
            try:
                start, end, adj_new, mode = self._resolve_text_match(
                    original, old, new=new, near_line=near_line, prefix=f"Правка #{idx}: "
                )
            except WorkspaceError as exc:
                msg = str(exc)
                kind = "ambiguous_match" if "встречается несколько раз" in msg else "match_not_found"
                match_errors.append((idx, kind, msg))
            else:
                spans.append((start, end, adj_new, idx, mode))

        if match_errors:
            if len(match_errors) == 1:
                raise WorkspaceError(match_errors[0][2])
            raise WorkspaceError(self._format_batch_match_errors(match_errors))

        spans.sort(key=lambda item: (item[0], item[1]))
        for prev, curr in zip(spans, spans[1:]):
            if prev[1] > curr[0]:
                raise WorkspaceError(f"Правки #{prev[3]} и #{curr[3]} пересекаются в файле.")

        parts = []
        cursor = 0
        default_ending = NEWLINE.search(original)
        for start, end, adj_new, _, _ in spans:
            parts.append(original[cursor:start])
            ending = NEWLINE.search(original, start, end) or default_ending
            parts.append(NEWLINE.sub(ending.group() if ending else "\n", adj_new))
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
        ordered_modes = tuple(mode for _, _, _, _, mode in sorted(spans, key=lambda item: item[3]))
        non_exact = {m for m in ordered_modes if m != "exact"}
        if not non_exact:
            summary_mode = "exact"
        elif len(non_exact) == 1:
            summary_mode = next(iter(non_exact))
        else:
            summary_mode = "mixed"
        return Edit(relative, before, after, diff, match_mode=summary_mode, match_modes=ordered_modes)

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

    def _prepare_change(self, relative, before, original, start, end, new, *, match_mode: str | None = None):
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
        return Edit(relative, before, after, diff, match_mode=match_mode)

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
                raise _tag_failure(WorkspaceError("Файл изменился после предпросмотра. Прочитайте его заново."), 'VERSION_MISMATCH')
            if not current.info.st_mode & stat.S_IWRITE:
                raise _tag_failure(WorkspaceError("Файл доступен только для чтения."), 'ACCESS_DENIED')
            os.chmod(temp, stat.S_IMODE(current.info.st_mode))
            os.replace(temp, current.path)
        self._cache_invalidate(edit.path)
        self._mark_dirty_cs(edit.path)
        return {
            "path": edit.path,
            "sha256": hashlib.sha256(edit.after).hexdigest(),
            "bytes": len(edit.after),
        }

    def preview_create_file(self, relative, text, *, create_parents: bool = True):
        data = self._encode(text, "utf-8")
        if len(data) > FILE_LIMIT:
            raise WorkspaceError(f"Размер файла превышает {FILE_LIMIT // (1024 * 1024)} МиБ.")
        target = self._new_target(relative, create_parents=create_parents)
        reply = {
            "path": relative,
            "written": False,
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        }
        if create_parents:
            missing_dirs = self._missing_parent_rel_dirs(target)
            if missing_dirs:
                reply["created_dirs"] = missing_dirs
        return reply

    def create_file(self, relative, text, *, create_parents: bool = True):
        data = self._encode(text, "utf-8")
        if len(data) > FILE_LIMIT:
            raise WorkspaceError(f"Размер файла превышает {FILE_LIMIT // (1024 * 1024)} МиБ.")
        target = self._new_target(relative, create_parents=create_parents)
        created_dirs = self._ensure_missing_parents(target) if create_parents else []
        with self._stage(target.parent, data) as temp:
            destination = self._new_target(relative)
            if os.name == "nt":
                temp.rename(destination)
            else:
                os.link(temp, destination)
        self._cache_invalidate(*created_dirs, relative)
        self._mark_dirty_cs(relative)
        reply = {"path": relative, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        if created_dirs:
            reply["created_dirs"] = created_dirs
        return reply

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
        self._mark_dirty_cs(destination, removed=(relative,))
        return {"source": relative, "destination": destination}

    def _validate_deletable_file(self, relative: str) -> tuple[Path, os.stat_result, str | None]:
        clean = str(relative or "").strip().replace("\\", "/").strip("/")
        while clean.startswith("./"):
            clean = clean[2:].lstrip("/")
        if clean == ".mcp_trash" or clean.startswith(".mcp_trash/"):
            raise WorkspaceError("Нельзя удалять файлы внутри служебной корзины .mcp_trash.")
        source = self._file(relative)
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise WorkspaceError("Укажите обычный файл без жёстких ссылок.")
        sha: str | None = None
        if info.st_size <= FILE_LIMIT:
            try:
                sha = hashlib.sha256(source.read_bytes()).hexdigest()
            except OSError:
                sha = None
        return source, info, sha

    def preview_delete_file(self, relative: str) -> dict:
        _, info, sha = self._validate_deletable_file(relative)
        return {
            "path": relative,
            "bytes": info.st_size,
            "sha256": sha,
            "written": False,
            "would_trash": True,
        }

    def delete_file(self, relative: str) -> dict:
        source, info, sha = self._validate_deletable_file(relative)
        rel_posix = source.relative_to(self.root).as_posix()
        stamp = time.strftime("%Y%m%d_%H%M%S")
        rand_tag = hashlib.sha256(f"{rel_posix}:{time.time_ns()}".encode("utf-8")).hexdigest()[:6]
        trash_rel = f".mcp_trash/{stamp}_{rand_tag}/{rel_posix}"
        trash_target = self._new_target(trash_rel, create_parents=True)
        self._ensure_missing_parents(trash_target)
        trash_target = self._new_target(trash_rel)
        if os.name == "nt":
            source.rename(trash_target)
        else:
            shutil.move(str(source), str(trash_target))
        self._cache_invalidate(relative)
        self._unmark_dirty_cs(relative)
        return {
            "path": relative,
            "trash_path": trash_rel,
            "bytes": info.st_size,
            "sha256": sha,
        }
