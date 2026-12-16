"""Exact versioned navigation on synthetic source files, without an editor."""
from unittest.mock import patch

from code_mode import run_query
from code_nav import resolve_symbol

if __package__:
    from .test_mcp_contract import OfflineFixture
else:
    from test_mcp_contract import OfflineFixture


SOURCE = """namespace Game.UI
{
    public class PanelManager
    {
        public bool OpenPanel(RectTransform panelTransform)
        {
            return false;
        }

        [Marker]
        public void OpenPanel(PanelConfig config)
        {
            Prepare(config);
        }

        private void Prepare(PanelConfig config)
        {
        }
    }
}
"""


class TestSymbolOverloadSelection(OfflineFixture):
    def setUp(self):
        super().setUp()
        self.path = "Assets/PanelManager.cs"
        (self.root / self.path).write_bytes(SOURCE.encode("utf-8"))
        self.outline = self.ws.file_outline_with_bytes(self.path, include_nested=True)[0]
        self.options = [s for s in self.outline["symbols"] if s["name"] == "OpenPanel"]
        self.assertEqual(len(self.options), 2)
        self.primary, self.other = self.options
        self.name = self.other["qualified"]
        self.sha = self.outline["sha256"]

    def query(self, code):
        return run_query(self.ws, code)

    def test_default_and_exact_read_symbol(self):
        old = f"read_symbol({self.path!r},{self.name!r})"
        guarded = f"read_symbol({self.path!r},{self.name!r},if_match={self.sha!r})"
        pick = f"read_symbol({self.path!r},{self.name!r},at_line={self.other['line']},if_match={self.sha!r}"
        first, same, second, bare, short = self.query(
            f"result=[{old},{guarded},{pick}),{pick},include_attributes=False),{pick},max_chars=12)]"
        )["result"]
        self.assertEqual(first, same)
        self.assertIn("RectTransform panelTransform", first["text"])
        self.assertIn("Prepare(config)", second["text"])
        self.assertNotIn("RectTransform", second["text"])
        self.assertEqual(second["sha256"], self.sha)
        self.assertEqual(second["overloads"][0]["signature"], self.primary["signature"])
        self.assertLessEqual(second["start_line"], self.other["line"])
        self.assertEqual(bare["start_line"], self.other["line"])
        self.assertTrue(short["truncated"])
        self.assertEqual(short["text"], second["text"][:12])
        help_text = self.query("result=api_help('files')")["result"]
        self.assertIn("read_symbol(path, name, include_attributes=True, max_chars=200000, project='')", help_text)
        self.assertNotIn("at_line", help_text)

    def test_context_works_from_one_source_snapshot(self):
        with patch.object(self.ws, "file_outline_with_bytes", side_effect=AssertionError("extra outline read")):
            value = self.query(
                f"result=code_context({self.path!r},{self.name!r},at_line={self.other['line']},if_match={self.sha!r})"
            )
        context = value["result"]
        self.assertEqual(context["symbol"]["signature"], self.other["signature"])
        self.assertEqual(context["symbol"]["sha256"], self.sha)
        self.assertIn("Prepare(config)", context["symbol"]["text"])
        self.assertIn("Game.UI.PanelManager.Prepare", [s["name"] for s in context["related_declarations"]])
        self.assertTrue(all(s["line"] != self.other["line"] for s in context["possible_calls"]))
        self.assertEqual(value["stats"]["io_calls"], 2)
        self.assertEqual((self.root / self.path).read_bytes(), SOURCE.encode("utf-8"))

    def test_outline_cache_must_match_actual_source_digest(self):
        older_outline = {"sha256": "0" * 64, "symbols": [], "language": "csharp"}
        with patch.object(self.ws, "_cache_get_outline", return_value=older_outline) as old:
            result, raw_bytes = self.ws.read_symbol_with_bytes(
                self.path, self.name, at_line=self.other["line"], if_match=self.sha
            )
        old.assert_called_once()
        self.assertEqual(result["signature"], self.other["signature"])
        self.assertEqual(raw_bytes, len(SOURCE.encode("utf-8")))

    def test_two_declarations_at_one_line_are_not_guessed(self):
        other = {**self.other, "line": self.primary["line"]}
        with self.assertRaisesRegex(LookupError, "More than one declaration"):
            resolve_symbol([self.primary, other], self.name, at_line=self.primary["line"])

    async def test_invalid_or_stale_selector_does_not_return_a_body(self):
        app = self.server(code_mode_only=True)
        good_line = self.other["line"]
        for method, args, expected in [
            ("read_symbol", "at_line=True", "INVALID_ARGUMENT"),
            ("read_symbol", "at_line=0", "INVALID_ARGUMENT"),
            ("read_symbol", "at_line=1000", "INVALID_ARGUMENT"),
            ("read_symbol", "if_match='bad'", "INVALID_ARGUMENT"),
            ("read_symbol", f"at_line={self.other['end_line']}", "SCRIPT_FAILED"),
            ("code_context", f"at_line={good_line},if_match={'0' * 64!r}", "VERSION_MISMATCH"),
        ]:
            with self.subTest(method=method, args=args):
                reply = await app.call_tool(
                    "run_code", {"code": f"result={method}({self.path!r},{self.name!r},{args})", "outcome_version": 1}
                )
                self.assertTrue(reply.isError)
                self.assertIsNone(reply.structuredContent.get("result"))
                outcome = reply.structuredContent["outcome"]
                self.assertEqual(outcome["effect"], "none")
                self.assertEqual(outcome["issues"][0]["code"], expected)
