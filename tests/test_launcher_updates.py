import unittest
from unittest.mock import Mock, patch

from launcher_updates import RELEASES_URL, ReleaseChecker, release_notes_from_feed


class ReleaseCheckerTests(unittest.TestCase):
    def test_reports_newer_release_and_rejects_untrusted_urls(self):
        cases = (
            (f"{RELEASES_URL}/tag/v1.10.0", "available"),
            (f"{RELEASES_URL}/tag/v1.2.0", "current"),
            (f"{RELEASES_URL}/tag/v1.1.9", "current"),
            ("https://example.org/releases/tag/v9.9.9", "error"),
        )
        for url, expected in cases:
            with self.subTest(url=url), patch("launcher_updates.VERSION", "1.2.0"), patch("launcher_updates.Thread") as thread:
                fetch_notes = Mock(return_value="<h2>Что изменилось</h2>")
                checker = ReleaseChecker(fetch=lambda: url, fetch_notes=fetch_notes)
                checker.check()
                checker.check()
                thread.assert_called_once()
                self.assertEqual(checker.status()["status"], "checking")
                thread.call_args.kwargs["target"]()
                status = checker.status()
                self.assertEqual(status["status"], expected)
                self.assertEqual(status.get("release_url"), None if expected == "error" else url)
                if expected == "available":
                    fetch_notes.assert_called_once_with(url)
                    self.assertEqual(status["release_notes_html"], "<h2>Что изменилось</h2>")
                else:
                    fetch_notes.assert_not_called()

    def test_notes_failure_preserves_the_update(self):
        url = f"{RELEASES_URL}/tag/v1.10.0"
        with patch("launcher_updates.VERSION", "1.2.0"), patch("launcher_updates.Thread") as thread:
            checker = ReleaseChecker(fetch=lambda: url, fetch_notes=Mock(side_effect=OSError))
            checker.check()
            thread.call_args.kwargs["target"]()
        self.assertEqual(checker.status()["status"], "available")
        self.assertEqual(checker.status()["release_url"], url)
        self.assertEqual(checker.status()["release_notes_html"], "")

    def test_renders_only_formatted_text_from_matching_release(self):
        url = f"{RELEASES_URL}/tag/v1.2.0"
        feed = f"""<feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <link rel="alternate" href="{RELEASES_URL}/tag/v1.3.0-beta"/>
            <content type="html">Not the selected release</content>
          </entry>
          <entry>
            <link rel="alternate" href="{url}"/>
            <content type="html"><![CDATA[<h2 id="changes">Что изменилось</h2>
<ul><li onclick="bad()"><a href="javascript:bad()">Code Mode</a> и <code>&lt;script&gt;</code></li></ul>
<img src="https://example.org/image.png"><script>bad()</script>]]></content>
          </entry>
        </feed>""".encode()
        self.assertEqual(release_notes_from_feed(feed, url),
                         "<h2>Что изменилось</h2>\n<ul><li>Code Mode и <code>&lt;script&gt;</code></li></ul>")
        self.assertEqual(release_notes_from_feed(feed, f"{RELEASES_URL}/tag/v1.0.0"), "")
