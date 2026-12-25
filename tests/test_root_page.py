"""root/page/: what the files themselves must say (design §16.4 step 2). The screens and the checks before a signature are
tested by tests/page/run.sh, in Node and in a browser."""
import json
import re
import unittest

from tests.root_support import ROOT
from zeus_root import runner, webauthn
from zeus_root_gate import refusal

PAGE = ROOT / "page"


class PageTest(unittest.TestCase):
    def test_the_files(self):
        self.assertEqual(sorted(p.name for p in PAGE.iterdir()), ["core.js", "icon.svg", "index.html", "page.css", "page.js"])

    def test_nothing_from_elsewhere_and_nothing_inline(self):
        """The policy of the design, word for word, and a page that keeps to it: only files of its own folder."""
        html = (PAGE / "index.html").read_text(encoding="utf-8")
        policy = "default-src 'self'; base-uri 'none'; form-action 'none'; object-src 'none'"
        self.assertIn('<meta http-equiv="Content-Security-Policy" content="%s">' % policy, html)
        self.assertLess(html.index("Content-Security-Policy"), html.index("<script"))
        self.assertEqual(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S), [""])
        self.assertIsNone(re.search(r"\son\w+=|<style|style=|javascript:", html))
        self.assertEqual(sorted(re.findall(r'(?:src|href)="([^"]+)"', html)), ["icon.svg", "page.css", "page.js"])

    def test_the_scripts_build_no_html_and_run_no_text(self):
        for name in ("core.js", "page.js"):
            text = (PAGE / name).read_text(encoding="utf-8")
            for word in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "import(",
                         "postMessage", "window.open(", "document.cookie"):
                self.assertFalse(word in text, (name, word))
            for address in re.findall(r"https?://[^\s\"']+", text):
                self.assertIn(address, ("http://www.w3.org/2000/svg", "https://"), name)

    def test_the_page_knows_every_refusal_of_the_gate(self):
        text = (PAGE / "core.js").read_text(encoding="utf-8")
        block = text[text.index("const REFUSALS = new Set(["):]
        known = json.loads("[" + block[block.index("[") + 1:block.index("]);")].strip().rstrip(",") + "]")
        self.assertEqual(sorted(known), sorted({m for _, m in refusal.RULES.values()}))

    def test_the_page_knows_every_sentence_of_root(self):
        """Each way a run can end, through the runner's and the reach check's own code, reads back as one of the page's."""
        text = (PAGE / "core.js").read_text(encoding="utf-8")
        block = text[text.index("const SENTENCES = ["):]
        known = json.loads(block[block.index("["):block.index("\n];")].rstrip().rstrip(",") + "]")
        for table in (runner.RUNNER_REFUSALS, webauthn.REFUSALS):
            for reason, (_, _, sentence) in table.items():
                self.assertIn(sentence, known, reason)
        for name, sentence in runner.SENTENCES.items():
            self.assertTrue(sentence in known or sentence + "." in known, name)
        source = (ROOT / "zeus_root" / "reach.py").read_text(encoding="utf-8")
        for said in ("%s was put back: %s.", "%s could not be put back after %s: its undo failed.",
                     "%s was followed by a newer run, so it is not put back."):
            self.assertIn('"' + said, source)
            self.assertTrue(any(k.startswith("{title}" + said[2:].split("%s")[0]) for k in known), said)
        self.assertEqual(sorted(set(re.findall(r'"(no check-in[^"]*|root stopped[^"]*)"', source))),
                         ["no check-in", "no check-in, ", "no check-in, after %d minutes of game", "no check-in, after a restart",
                          "root stopped before it was finished"])

    def test_every_request_leaves_the_cookies_at_home(self):
        text = (PAGE / "page.js").read_text(encoding="utf-8")
        self.assertEqual(text.count("fetch("), text.count('credentials: "omit"'))
        self.assertEqual(text.count("fetch("), text.count('cache: "no-store"'))
        self.assertEqual(text.count("fetch("), 3)


if __name__ == "__main__":
    unittest.main()
