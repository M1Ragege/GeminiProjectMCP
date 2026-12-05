"""Check the latest stable GitHub release without blocking the launcher."""

from http.client import HTTPException
import re
from threading import Lock, Thread
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


VERSION = "1.1.0"
RELEASES_URL = "https://github.com/M1Ragege/GeminiProjectMCP/releases"
RELEASE_URL_PATTERN = re.compile(re.escape(RELEASES_URL) + r"/tag/v?(\d{1,6}\.\d{1,6}\.\d{1,6})")


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def latest_release_url() -> str:
    opener = build_opener(NoRedirects())
    request = Request(f"{RELEASES_URL}/latest", method="HEAD", headers={"User-Agent": "ProjectFilesMCP"})
    try:
        with opener.open(request, timeout=5) as response:
            return response.geturl()
    except HTTPError as error:
        with error:
            if error.code in (301, 302, 303, 307, 308):
                return error.headers.get("Location", "")
            raise


class ReleaseChecker:
    def __init__(self, *, fetch=latest_release_url):
        self._fetch = fetch
        self._lock = Lock()
        self._state = {"current_version": VERSION, "status": "idle"}

    def status(self) -> dict:
        with self._lock:
            return self._state.copy()

    def check(self) -> None:
        with self._lock:
            if self._state["status"] == "checking":
                return
            self._state = {"current_version": VERSION, "status": "checking"}
        Thread(target=self._run, name="mcp-release-check", daemon=True).start()

    def _run(self) -> None:
        result = {"current_version": VERSION, "status": "error"}
        try:
            url = self._fetch()
            match = RELEASE_URL_PATTERN.fullmatch(url)
            if match is not None:
                latest = match[1]
                newer = tuple(map(int, latest.split("."))) > tuple(map(int, VERSION.split(".")))
                result.update(status="available" if newer else "current", latest_version=latest, release_url=url)
        except (OSError, ValueError, HTTPException):
            pass
        with self._lock:
            self._state = result
