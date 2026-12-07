"""Check the latest stable GitHub release without blocking the launcher."""

from html import escape
from html.parser import HTMLParser
from http.client import HTTPException
import re
from threading import Lock, Thread
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree


VERSION = "1.2.1"
RELEASES_URL = "https://github.com/M1Ragege/GeminiProjectMCP/releases"
RELEASE_URL_PATTERN = re.compile(re.escape(RELEASES_URL) + r"/tag/v?(\d{1,6}\.\d{1,6}\.\d{1,6})")
ATOM = "{http://www.w3.org/2005/Atom}"
MAX_FEED_BYTES = 512 * 1024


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


class ReleaseNotesHTML(HTMLParser):
    """Keep text formatting from GitHub, excluding attributes and active content."""

    tags = frozenset(("h1", "h2", "h3", "h4", "h5", "h6", "p", "ul", "ol", "li", "strong", "em",
                      "b", "i", "pre", "code", "blockquote"))
    ignored = frozenset(("script", "style", "template", "iframe", "svg", "math"))

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.skipped: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.ignored:
            self.skipped.append(tag)
        elif not self.skipped and (tag in self.tags or tag == "br"):
            self.parts.append(f"<{tag}>")

    def handle_endtag(self, tag):
        if self.skipped:
            if tag == self.skipped[-1]:
                self.skipped.pop()
        elif tag in self.tags:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.skipped:
            self.parts.append(escape(data, quote=False))


def release_notes_from_feed(feed: bytes, release_url: str) -> str:
    for entry in ElementTree.fromstring(feed).findall(f"{ATOM}entry"):
        if not any(link.get("rel") == "alternate" and link.get("href") == release_url
                   for link in entry.findall(f"{ATOM}link")):
            continue
        content = entry.find(f"{ATOM}content")
        if content is None or content.get("type") != "html" or not content.text:
            return ""
        parser = ReleaseNotesHTML()
        parser.feed(content.text)
        parser.close()
        return "".join(parser.parts).strip()
    return ""


def fetch_release_notes(release_url: str) -> str:
    opener = build_opener(NoRedirects())
    request = Request(f"{RELEASES_URL}.atom", headers={"User-Agent": "ProjectFilesMCP"})
    with opener.open(request, timeout=5) as response:
        feed = response.read(MAX_FEED_BYTES + 1)
    if len(feed) > MAX_FEED_BYTES:
        return ""
    return release_notes_from_feed(feed, release_url)


class ReleaseChecker:
    def __init__(self, *, fetch=latest_release_url, fetch_notes=fetch_release_notes):
        self._fetch = fetch
        self._fetch_notes = fetch_notes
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
                if newer:
                    try:
                        result["release_notes_html"] = self._fetch_notes(url)
                    except (OSError, HTTPException, ValueError, ElementTree.ParseError):
                        result["release_notes_html"] = ""
        except (OSError, ValueError, HTTPException):
            pass
        with self._lock:
            self._state = result
