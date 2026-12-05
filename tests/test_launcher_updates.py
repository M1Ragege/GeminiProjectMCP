import unittest
from unittest.mock import patch

from launcher_updates import RELEASES_URL, ReleaseChecker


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
                checker = ReleaseChecker(fetch=lambda: url)
                checker.check()
                checker.check()
                thread.assert_called_once()
                self.assertEqual(checker.status()["status"], "checking")
                thread.call_args.kwargs["target"]()
                status = checker.status()
                self.assertEqual(status["status"], expected)
                self.assertEqual(status.get("release_url"), None if expected == "error" else url)
