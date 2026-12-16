"""Bounded unfiltered reads must preserve Unity search results and scope rules."""
from pathlib import Path
import unittest
from unittest.mock import patch

from project_scopes import EMPTY_SCOPE, ProjectScope
from unity_index import UnityProjectIndex


GUID = "abcd0123" * 4


class TrackedRows(list):
    """Record iterations; flag a full index walk without a timing assertion."""

    def __iter__(self):
        for row in super().__iter__():
            self.visited += 1
            yield row

    def __init__(self, rows):
        super().__init__(rows)
        self.visited = 0


def row(i, source="Assets/Visible/Main.unity"):
    return dict(source_path=source, line=i + 1, class_id=114,
                doc_file_id=i, ref_file_id=11500000, owner_name=f"Test{i}")


class BoundedFindRefsTests(unittest.TestCase):
    def setUp(self):
        # No editor or project scan. A rebuild under the Python index lock
        # produces exactly this ordered list of flat, immutable-valued rows.
        with patch("unity_index._get_native_fastcore", return_value=(None, None)):
            self.index = UnityProjectIndex(Path(__file__).parent)
        self.impl = self.index._impl

    def test_unfiltered_counts_all_but_visits_only_the_cap(self):
        rows = TrackedRows(row(i) for i in range(8192))
        self.impl._reverse_refs[GUID] = rows
        result = self.index.find_refs(GUID.upper(), max_results=3, auto_refresh=False,
                                      scope=EMPTY_SCOPE)
        self.assertEqual(result["total_refs"], 8192)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["refs"], [row(i) for i in range(3)])
        self.assertEqual(rows.visited, 3)
        self.assertNotIn("scope_applied", result)
        result["refs"][0]["line"] = -1
        self.assertEqual(rows[0], row(0))

    def test_empty_exact_and_clamped_limits(self):
        for size, cap, count in ((0, 1, 0), (1, 1, 1), (2, 0, 1), (5001, 9999, 5000)):
            with self.subTest(size=size, cap=cap):
                self.impl._reverse_refs = ({GUID: [row(i) for i in range(size)]}
                                           if size else {})
                result = self.index.find_refs(GUID, max_results=cap, auto_refresh=False)
                self.assertEqual(result["total_refs"], size)
                self.assertEqual(len(result["refs"]), count)
                self.assertEqual(result["truncated"], size > count)

    def test_filters_count_after_scope_and_prefix_even_beyond_cap(self):
        rows = [row(0, "Assets/Hidden/Other.prefab"),
                row(1, "Assets/Visible/Skip.unity"),
                row(2), row(3), row(4, "Assets/Visible2/Ok.prefab")]
        self.impl._reverse_refs[GUID] = rows
        scope = ProjectScope(unity_scenes=("Assets/Visible/Main.unity",),
                             excluded_dirs=("Assets/Hidden",))
        for active, prefix, total, first in ((scope, "", 3, 2),
                                             (None, "assets/VISIBLE/", 3, 1),
                                             (scope, "Assets/Visible", 2, 2)):
            with self.subTest(scope=active, prefix=prefix):
                result = self.index.find_refs(GUID, path_prefix=prefix, scope=active,
                                              max_results=1, auto_refresh=False)
                self.assertEqual(result["refs"], [rows[first]])
                self.assertEqual(result["total_refs"], total)
                self.assertTrue(result["truncated"])
                self.assertEqual("scope_applied" in result, active is not None)

    def test_refresh_precedes_read_without_caching_previous_result(self):
        self.impl._reverse_refs[GUID] = [row(0), row(1)]
        before = self.index.find_refs(GUID, max_results=1, auto_refresh=False)
        self.assertEqual(before["total_refs"], 2)

        def refresh():
            self.assertTrue(self.impl._lock.locked())
            self.impl._reverse_refs[GUID] = [row(9)]

        with patch.object(self.impl, "_refresh_locked", side_effect=refresh) as updated:
            after = self.index.find_refs(GUID, max_results=1)
        updated.assert_called_once_with()
        self.assertEqual(after["refs"], [row(9)])
        self.assertEqual(after["total_refs"], 1)
        self.assertFalse(after["truncated"])
