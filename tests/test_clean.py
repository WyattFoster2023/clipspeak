import importlib.util
import sys
import unittest
from pathlib import Path

_path = Path(__file__).resolve().parent.parent / "clipspeak.py"
_spec = importlib.util.spec_from_file_location("clipspeak", _path)
cs = importlib.util.module_from_spec(_spec)
sys.modules["clipspeak"] = cs
_spec.loader.exec_module(cs)

ARTICLE = """Skip to main content
Menu
## The Hidden Cost of Cheap Batteries

By Jane Doe | Science
Updated: Nov 3, 2026, 4:15 PM
5 min read
Share

Lithium prices fell 40% in 2024[1], which made â€œbudgetâ€\x9d cells far cheaper than ex-
perts predicted. The ﬁrst wave shipped in Q3 (see https://example.com/report?id=42 for
details), e.g. power banks, scooters, etc.

Advertisement - Scroll to continue

Photo: Getty Images / John Smith
* **Energy density:** 250–300 Wh/kg
* Cycle life: roughly 800 cycles²
Still, as Dr. Lee told [Reuters](https://reuters.com/x), "The savings disappear."​

Read more
Related Articles
42 Comments
"""


def clean(text, **kw):
    return cs.clean_text(text, cs.CleanOptions(**kw))


class CleanTests(unittest.TestCase):
    def test_article(self):
        out = clean(ARTICLE)
        self.assertEqual(
            out.split("\n\n"),
            [
                "The Hidden Cost of Cheap Batteries.",
                'Lithium prices fell 40% in 2024, which made "budget" cells far cheaper than experts '
                "predicted. The first wave shipped in Q3 (see for details), for example power banks, "
                "scooters, et cetera.",
                "Energy density: 250 to 300 Wh/kg.",
                "Cycle life: roughly 800 cycles.",
                'Still, as Dr. Lee told Reuters, "The savings disappear."',
            ],
        )

    def test_mojibake(self):
        self.assertEqual(clean("CafÃ© owners said itâ€™s fine."),
                         "Café owners said it's fine.")

    def test_wrapped_lines_join_even_before_capitals(self):
        text = "The committee met on Tuesday with representatives from\nGermany and France to discuss it.\n"
        self.assertEqual(clean(text), "The committee met on Tuesday with representatives from "
                                      "Germany and France to discuss it.")

    def test_short_heading_not_joined(self):
        self.assertEqual(clean("Introduction to the topic\nThe first point is simple."),
                         "Introduction to the topic.\n\nThe first point is simple.")

    def test_url_modes(self):
        t = "Docs live at https://www.kernel.org/doc/html/latest/ today."
        self.assertEqual(clean(t), "Docs live at today.")
        self.assertEqual(clean(t, urls="domain"), "Docs live at link to kernel.org today.")
        self.assertIn("https://www.kernel.org/doc/html/latest/", clean(t, urls="keep"))

    def test_markdown_table_and_code(self):
        t = "| Name | Size |\n|---|---|\n| foo | 3 |\n\nRun `make install` now."
        self.assertEqual(clean(t), "Name, Size.\n\nfoo, 3.\n\nRun make install now.")

    def test_footnotes_and_wiki_tags(self):
        t = "Paris is the capital[2][citation needed] of France.[a] It is large.^3"
        self.assertEqual(clean(t), "Paris is the capital of France. It is large.")

    def test_replacements_and_extra_drops(self):
        out = clean("k3s runs here.\nSponsored by ACME Corp today\nOk.",
                    replace={r"\bk3s\b": "k three s"}, drop_lines=[r"^sponsored by"])
        self.assertEqual(out, "k three s runs here.\n\nOk.")

    def test_drop_short_off_keeps_single_words(self):
        self.assertEqual(clean("Overview", drop_short=0), "Overview.")
        self.assertEqual(clean("Overview"), "")

    def test_ellipsis_preserved(self):
        self.assertEqual(clean("Wait for it... done."), "Wait for it... done.")

    def test_disabled(self):
        self.assertEqual(clean("  **raw** [1]  ", enabled=False), "**raw** [1]")

    def test_max_chars_cuts_at_sentence(self):
        out = clean("One two three. Four five six. Seven eight nine.", max_chars=35)
        self.assertEqual(out, "One two three. Four five six.")


class FastStartTests(unittest.TestCase):
    def test_splits_first_sentence(self):
        text = "This is the opening sentence of it. " + "More words follow here. " * 10
        head, tail = cs.split_fast_start(text)
        self.assertEqual(head, "This is the opening sentence of it.")
        self.assertTrue(tail.startswith("More words"))

    def test_short_text_single_request(self):
        self.assertEqual(cs.split_fast_start("Hello there."), ["Hello there."])

    def test_does_not_split_on_abbreviation_lowercase(self):
        text = "We met Dr. smith and others at the place. " + "Filler sentence here. " * 10
        head, _ = cs.split_fast_start(text)
        self.assertEqual(head, "We met Dr. smith and others at the place.")


class CliTests(unittest.TestCase):
    def test_default_command_is_speak(self):
        args = cs.build_parser().parse_args(["speak", "-v", "bm_george", "--print"])
        self.assertEqual(args.voice, "bm_george")

    def test_clean_shorthand_after_config(self):
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cs.main(["--config", "/nonexistent", "clean", "-t", "Hello [1] world."])
        self.assertEqual((rc, buf.getvalue().strip()), (0, "Hello world."))

    def test_request_body(self):
        cfg = cs.load_config(Path("/nonexistent"))
        body = cs.build_request(cfg, "hi", "af_heart")
        self.assertEqual(body["response_format"], "pcm")
        self.assertTrue(body["stream"])
        self.assertTrue(body["normalization_options"]["unit_normalization"])

    def test_api_url(self):
        self.assertEqual(cs.api_url({"url": "http://tts.lan"}, "audio/speech"),
                         "http://tts.lan/v1/audio/speech")
        self.assertEqual(cs.api_url({"url": "http://x:8880/v1/"}, "audio/voices"),
                         "http://x:8880/v1/audio/voices")

    def test_voice_alias(self):
        self.assertEqual(cs.resolve_voice({"voices": {"Narrator": "bm_george"}}, "narrator"), "bm_george")


if __name__ == "__main__":
    unittest.main()
