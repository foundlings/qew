"""`qew search` answers from the commit-keyed index and reads only the items it shows.

Adversary: `qew search stock movement` on 29,770 items took 33 s: every read command parsed every item and event and folded every item
to look at titles and labels, and agents search before every new item.
"""

import contextlib
import io
import os
import unittest
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import cli, ledger_check
from qew.ledger_store import Ledger


class SearchReadsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9")
        self.addCleanup(self.world.close)
        self.stock = self.world.create("--title", "Stock movement report", "--priority", "1", "--label", "area:stock", "--quote", QUOTE)
        self.exact = self.world.create("--title", "stock movement", "--quote", QUOTE)
        self.other = self.world.create("--title", "Unrelated billing", "--quote", QUOTE)
        drafted = self.world.run("create", "--draft", "--title", "Stock draft idea")
        self.assertEqual(drafted.returncode, 0, drafted.stderr)
        previous = os.getcwd()
        os.chdir(self.world.code)
        self.addCleanup(os.chdir, previous)

    def search(self, *arguments: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"QEW_ACTOR": "tester", "QEW_NO_FETCH": "1"}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["search", *arguments])
        return code, out.getvalue()

    def test_a_search_builds_no_whole_ledger_snapshot_and_answers_as_the_full_one_does(self) -> None:
        """Prevents `search` parsing every item and folding every event for titles and labels; the ranking and the draft rule are unchanged."""
        self.search("stock")
        self.search("stock")
        with mock.patch.dict(os.environ, {"QEW_NO_LAZY": "1"}):
            expected = self.search("stock", "movement")
            expected_json = self.search("stock", "--json")
        builds = [0]
        loads, assemble = ledger_check.load, Ledger._assemble

        def counting_load(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            builds[0] += 1
            return loads(*args, **kwargs)

        def counting_assemble(self, verify):  # noqa: ANN001, ANN202
            builds[0] += 1
            return assemble(self, verify)

        with mock.patch.object(ledger_check, "load", counting_load), mock.patch.object(Ledger, "_assemble", counting_assemble):
            seen = self.search("stock", "movement")
            seen_json = self.search("stock", "--json")
        self.assertEqual(builds[0], 0)
        self.assertEqual(seen, expected)
        self.assertEqual(seen_json, expected_json)
        self.assertEqual(seen[1].split()[0], self.exact)  # the exact title ranks first
        self.assertNotIn("draft idea", seen_json[1])

    def test_no_match_still_says_so(self) -> None:
        """Prevents a silent empty answer."""
        self.assertEqual(self.search("nothingmatchesthis")[1], "")


if __name__ == "__main__":
    unittest.main()
