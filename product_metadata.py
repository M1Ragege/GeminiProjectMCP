"""The Project Files release, host MCP SDK and loaded build are separate identities."""

from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version as distribution_version


PRODUCT_VERSION = "1.3.1"


@lru_cache(maxsize=1)
def sdk_version() -> str | None:
    """Report the server process's SDK distribution, not the negotiated protocol."""
    try:
        return distribution_version("mcp") or None
    except PackageNotFoundError:
        # A bundled runtime may omit dist-info. Do not guess from requirements.
        return None


def product_identity(running_build: str | None) -> dict:
    """Return new response metadata; only the server knows its loaded build."""
    return {
        "product_version": PRODUCT_VERSION,
        "sdk_version": sdk_version(),
        "build": {"running": running_build},
    }
