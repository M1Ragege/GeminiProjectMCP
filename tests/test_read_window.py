"""Pure C02 tests. No live workspaces, servers, filesystem fixtures or editors."""

import hashlib
import json
import unittest
from unittest.mock import patch

import read_window
from read_window import ReadWindowError, bound_read_window, validate_read_options


SHA = "ab" * 32


def size(page):
    return len(json.dumps(page, ensure_ascii=False))


def window(text, **fields):
    return {
        "path": "Assets/table.csv", "sha256": SHA, "start_line": 1,
        "end_line": 1, "total_lines": 1, "next_line": None, "text": text, **fields,
    }


class ReadWindowTests(unittest.TestCase):
    def test_unbudgeted_keeps_original_shape_and_identity(self):
        source = window("value\n", start_line=4, end_line=4, total_lines=9, next_line=5)
        before = source.copy()
        for kwargs in ({}, {"if_match": SHA}, {"max_output_chars": None, "if_match": None}):
            self.assertIs(bound_read_window(source, **kwargs), source)
            self.assertEqual(source, before)

    def test_validate_limits_and_digest(self):
        for value in (False, True, 511, 48001, 0, -1, 512.0, "512", [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ReadWindowError, "^invalid_budget:"):
                validate_read_options(max_output_chars=value)
        for value in ("", SHA.upper(), SHA + "\n", SHA[:-1], "g" * 64, 0, True, [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ReadWindowError, "^invalid_value:"):
                validate_read_options(if_match=value)
        for value in (0, -1, True, "1", 1.0):
            with self.subTest(value=value), self.assertRaisesRegex(ReadWindowError, "^invalid_value:"):
                bound_read_window(window("abc"), start_column=value, max_output_chars=512)
        for limit in (512, 48000):
            self.assertEqual(bound_read_window(window("ok"), max_output_chars=limit)["text"], "ok")

    def test_version_checks_before_disclosure_or_budget_error(self):
        for actual, code in ((SHA, "version_mismatch"), (None, "version_unavailable")):
            source = window("not for disclosure", sha256=actual, mtime=1234, path="x" * 600)
            for limit in (None, 512):
                with self.subTest(actual=actual, limit=limit), self.assertRaises(ReadWindowError) as caught:
                    bound_read_window(source, max_output_chars=limit, if_match="f" * 64)
                error = caught.exception
                self.assertEqual(error.code, code)
                for private in (SHA, "f" * 64, source["text"], source["path"]):
                    self.assertNotIn(private, str(error))

    def test_full_window_and_exact_budget_include_all_metadata(self):
        source = window(
            '"\\\t🐍\u0001' * 100, path='Assets/экран "a".txt',
            clamped=True, line_count_clamped=600, next_line=2, total_lines=900,
        )
        before = source.copy()
        expected = dict(source, truncated=False, next_column=1)
        budget = size(expected)
        self.assertEqual(bound_read_window(source, max_output_chars=budget), expected)
        shorter = bound_read_window(source, max_output_chars=budget - 1)
        self.assertLess(size(shorter), budget)
        self.assertTrue(shorter["truncated"])
        self.assertEqual(shorter["truncated_reason"], "output_budget")
        self.assertEqual(shorter["line_count_clamped"], 600)
        self.assertEqual(source, before)

    def test_eof_and_partial_upstream_cursor(self):
        for source in (
            window("", end_line=0, total_lines=0),
            window("", start_line=8, end_line=3, total_lines=3, eof=True),
            window("last\n"),
        ):
            expected = dict(source, truncated=False, next_column=None)
            self.assertEqual(bound_read_window(source, max_output_chars=512), expected)
        partial = window("middle", next_line=1, next_column=123)
        self.assertEqual(
            bound_read_window(partial, start_column=117, max_output_chars=512),
            dict(partial, truncated=False),
        )

    def test_longest_whole_prefix_preserves_normalized_line_numbers(self):
        # Simulates a resolved negative start_line and continuation within that line.
        source = window(
            "end\n\n\u2028\u0085\v\f\n" + "x" * 500 + "\n", start_line=97,
            end_line=100, total_lines=102, next_line=101,
        )
        page = bound_read_window(source, start_column=1027, max_output_chars=512)
        self.assertEqual(page["text"], "end\n\n\u2028\u0085\v\f\n")
        self.assertEqual((page["end_line"], page["next_line"], page["next_column"]), (99, 100, 1))
        self.assertLessEqual(size(page), 512)
        self.assertEqual(page["sha256"], SHA)

    def test_whole_line_binary_search_is_maximal(self):
        lines = ['🐍\t"\\\n'] * 600
        source = window("".join(lines), end_line=600, total_lines=600)
        for limit in (512, 800, 1243):
            page = bound_read_window(source, max_output_chars=limit)
            n = page["end_line"]
            self.assertEqual(page["text"], "".join(lines[:n]))
            self.assertEqual((page["next_line"], page["next_column"]), (n + 1, 1))
            self.assertLessEqual(size(page), limit)
            longer = dict(page, text=page["text"] + lines[n], end_line=n + 1, next_line=n + 2)
            self.assertGreater(size(longer), limit)

    def test_partial_unicode_prefix_is_maximal_and_search_is_bounded(self):
        text = ('\\\t"\x01\u2028💾' * 11000)[:64000]
        source = window(text, next_line=1, next_column=64999)
        with patch.object(read_window, "_size", wraps=read_window._size) as measured:
            page = bound_read_window(source, start_column=999, max_output_chars=48000)
        self.assertLessEqual(measured.call_count, 18)
        n = len(page["text"])
        self.assertEqual(page["text"], text[:n])
        self.assertEqual((page["end_line"], page["next_line"], page["next_column"]), (1, 1, 999 + n))
        self.assertLessEqual(size(page), 48000)
        self.assertGreater(size(dict(page, text=text[:n + 1], next_column=1000 + n)), 48000)

    def test_minimum_is_exact_even_when_final_window_is_cheaper(self):
        for text in ("", "x", "a\n", "\n" * 300, "\x01" * 800, "x\n" + "y" * 999):
            total = text.count("\n") + int(bool(text) and not text.endswith("\n"))
            source = window(text, path="p" * 550, total_lines=total, end_line=total)
            with self.subTest(text_length=len(text)), self.assertRaises(ReadWindowError) as caught:
                bound_read_window(source, max_output_chars=512)
            error = caught.exception
            self.assertEqual(error.code, "budget_too_small")
            minimum = error.minimum_required
            self.assertGreater(minimum, 512)
            self.assertIn(str(minimum), str(error))
            with self.assertRaisesRegex(ReadWindowError, "^budget_too_small:"):
                bound_read_window(source, max_output_chars=minimum - 1)
            page = bound_read_window(source, max_output_chars=minimum)
            self.assertEqual(size(page), minimum)
            self.assertEqual(bool(page["text"]), bool(text))

    def test_large_without_requested_version_preserves_readonly_metadata(self):
        source = window('a' * 4000, sha256=None, read_only_large=True, bytes=10**8)
        page = bound_read_window(source, max_output_chars=512)
        self.assertTrue(page["read_only_large"])
        self.assertEqual(page["bytes"], source["bytes"])
        self.assertIsNone(page["sha256"])
        self.assertLessEqual(size(page), 512)

    def test_reconstruct_normalized_text_across_multiple_windows_and_long_lines(self):
        # Workspace, not this helper, decodes BOMs and normalizes CRLF. Feed
        # synthetic snapshots with its resolved line/column and 64k text cap.
        original = 'header\r\n\r\n' + ('🐍"\\\t\u2028' * 15000) + '\r\nend\r\nпоследняя'
        for encoding in ("utf-8-sig", "utf-16"):
            raw = original.encode(encoding)
            digest = hashlib.sha256(raw).hexdigest()
            normalized = raw.decode(encoding).replace("\r\n", "\n")
            parts = normalized.split("\n")
            rows = [line + "\n" for line in parts[:-1]] + [parts[-1]]
            line = column = 1
            pieces = []
            while line is not None:
                self.assertLess(len(pieces), 250, "non-progressing continuation")
                tail = rows[line - 1][column - 1:]
                chunk = tail[:64000]
                upstream = window(
                    chunk, sha256=digest, start_line=line, end_line=line,
                    total_lines=len(rows), next_line=line + 1 if line < len(rows) else None,
                )
                if len(chunk) < len(tail):
                    upstream.update(next_line=line, next_column=column + len(chunk))
                page = bound_read_window(
                    upstream, start_column=column, max_output_chars=2048,
                    if_match=digest if pieces else None,
                )
                self.assertLessEqual(size(page), 2048)
                self.assertTrue(page["text"])
                self.assertEqual(page["sha256"], digest)
                pieces.append(page["text"])
                line, column = page["next_line"], page["next_column"]
            self.assertIsNone(column)
            self.assertEqual("".join(pieces), normalized)


if __name__ == "__main__":
    unittest.main()
