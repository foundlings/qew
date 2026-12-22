"""`qew show ID` reads the named item and what it refers to, not the whole ledger.

Adversary: `qew show ONE-ID` on 29,770 items took 25 s and 600 MB because every read command parsed every item, event and mirror.
"""

import contextlib
import io
import json
import os
import unittest
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import cli, ledger_check
from qew.ledger_store import Ledger

OTHERS = 6


class ShowReadsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9")
        self.addCleanup(self.world.close)
        self.epic = self.world.create("--kind", "epic", "--title", "Epic", "--quote", QUOTE)
        self.base = self.world.create("--title", "Base", "--parent", self.epic, "--quote", QUOTE)
        self.top = self.world.create("--title", "Top", "--parent", self.epic, "--needs", self.base, "--quote", QUOTE)
        self.others = [self.world.create("--title", f"Other {n}", "--quote", QUOTE) for n in range(OTHERS)]
        previous = os.getcwd()
        os.chdir(self.world.code)
        self.addCleanup(os.chdir, previous)

    def show(self, *arguments: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"QEW_ACTOR": "tester"}), contextlib.redirect_stdout(out):
            code = cli.main(["show", *arguments])
        return code, out.getvalue()

    def test_showing_one_item_builds_no_whole_ledger_snapshot(self) -> None:
        """Prevents `show` parsing every item: neither the checked load nor the full build runs, and the answer is the full one."""
        _, expected = self.show(self.base, "--json")
        builds = [0]
        loads = ledger_check.load
        assemble = Ledger._assemble

        def counting_load(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            builds[0] += 1
            return loads(*args, **kwargs)

        def counting_assemble(self, verify):  # noqa: ANN001, ANN202
            builds[0] += 1
            return assemble(self, verify)

        with mock.patch.object(ledger_check, "load", counting_load), mock.patch.object(Ledger, "_assemble", counting_assemble):
            code, seen = self.show(self.base, "--json")
        self.assertEqual(code, 0)
        self.assertEqual(builds[0], 0)
        self.assertEqual(json.loads(seen), json.loads(expected))
        document = json.loads(seen)
        self.assertEqual([row["id"] for row in document["blocking"]], [self.top])

    def test_the_lazy_show_matches_the_full_one_for_an_epic_and_its_children(self) -> None:
        """Prevents the lazy path changing what `show` says: edges, progress and state equal the full snapshot's, as text and as JSON."""
        for item in (self.epic, self.top, self.base):
            for extra in ((), ("--json",)):
                with mock.patch.dict(os.environ, {"QEW_NO_LAZY": "1"}):
                    full = self.show(item, *extra)
                self.assertEqual(self.show(item, *extra), full, (item, extra))

    def test_several_ids_answer_in_order_and_an_unknown_one_prints_nothing(self) -> None:
        """Prevents a fleet paying one process per item: one document per line, in the order asked, and a bad id refuses the whole call."""
        code, seen = self.show(self.top, self.epic, "--json")
        self.assertEqual(code, 0)
        self.assertEqual([json.loads(line)["id"] for line in seen.splitlines()], [self.top, self.epic])
        code, text = self.show(self.top, self.epic)
        self.assertEqual(code, 0)
        self.assertEqual(text.count("\nid: "), 2)
        self.assertIn(f"id: {self.epic}", text)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, seen = self.show(self.top, "NOSUCH", "--json")
        self.assertEqual((code, seen), (2, ""))

    def test_an_unknown_id_is_still_refused(self) -> None:
        """Prevents a lazy read answering for an item that does not exist."""
        result = self.world.run("show", "NOSUCH")
        self.assertEqual(result.returncode, 2, result.stderr)


if __name__ == "__main__":
    unittest.main()
