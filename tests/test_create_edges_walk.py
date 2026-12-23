"""Creating an item with a parent or a need checks the graph from the edge index, not from every item read.

Adversary: nearly every item agents file has `--parent` or `--needs`, and each such create validated the edges of the whole ledger by
building every item (3 s on 3,000 items, minutes on 29,000) inside the write lock; the answer must stay the full check's, refusals
included.
"""

import contextlib
import io
import json
import os
import re
import unittest
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import cli, ledger_check, ledger_store
from qew.ledger_store import Ledger

ITEMS = 6
NEW_ID = re.compile(r"\b04[0-9a-z]{7}\b")


def anonymous(text: str) -> str:
    """The message without the ids of the items it names (each run files new ones)."""
    return NEW_ID.sub("ID", text)


class CreateEdgesWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9")
        self.addCleanup(self.world.close)
        self.epic = self.world.create("--kind", "epic", "--title", "Epic", "--quote", QUOTE)
        self.task = self.world.create("--kind", "task", "--title", "Task", "--parent", self.epic, "--quote", QUOTE)
        self.others = [self.world.create("--title", f"Item {n}", "--quote", QUOTE) for n in range(ITEMS)]
        previous = os.getcwd()
        os.chdir(self.world.code)
        self.addCleanup(os.chdir, previous)
        self.main(["list"])  # a first read builds the edge index
        self.main(["list"])

    def main(self, argv: list[str], stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"QEW_ACTOR": "tester", "QEW_NO_FETCH": "1"}), mock.patch("sys.stdin", io.TextIOWrapper(io.BytesIO(stdin.encode()))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(argv)
            except SystemExit as stop:
                code = stop.code if isinstance(stop.code, int) else 2
        return code, out.getvalue(), err.getvalue()

    def builds_during(self, argv: list[str], stdin: str = "") -> tuple[int, tuple[int, str, str]]:
        builds = [0]
        loads, assemble = ledger_check.load, Ledger._assemble

        def counting_load(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            builds[0] += 1
            return loads(*args, **kwargs)

        def counting_assemble(self, verify):  # noqa: ANN001, ANN202
            builds[0] += 1
            return assemble(self, verify)

        with mock.patch.object(ledger_check, "load", counting_load), mock.patch.object(Ledger, "_assemble", counting_assemble), \
                mock.patch.object(ledger_store, "ADAPT_AFTER", 2):
            result = self.main(argv, stdin)
        return builds[0], result

    def test_a_create_under_a_parent_with_a_need_builds_no_whole_ledger_snapshot(self) -> None:
        """Prevents one full read of the ledger per create: parent and need are checked from the index, and the item is made."""
        builds, (code, out, err) = self.builds_during(["create", "--title", "Child", "--parent", self.epic, "--needs", self.others[0], "--quote", QUOTE])
        self.assertEqual(code, 0, err)
        self.assertEqual(builds, 0)
        self.assertIn(self.epic, self.main(["show", out.split()[0]])[1])

    def test_the_refusals_are_the_full_checks(self) -> None:
        """Prevents the index path accepting what the full path refuses: a task under a task, an unknown parent, a need on nothing, a cycle."""
        cases = [
            ["create", "--kind", "task", "--title", "Under a task", "--parent", self.task, "--quote", QUOTE],
            ["create", "--title", "Orphan", "--parent", "NOSUCH", "--quote", QUOTE],
            ["create", "--title", "Needy", "--needs", "NOSUCH", "--quote", QUOTE],
        ]
        for argv in cases:
            with self.subTest(argv=argv[1:]):
                with mock.patch.dict(os.environ, {"QEW_NO_LAZY": "1"}):
                    expected = self.main(argv)
                self.assertEqual(expected[0], 2)
                seen = self.main(argv)
                self.assertEqual((seen[0], anonymous(seen[2])), (expected[0], anonymous(expected[2])))

    def test_a_cycle_among_new_items_is_refused_as_before(self) -> None:
        """Prevents the shortcut missing a cycle: two new items that need each other are refused with the cycle named."""
        plan = json.dumps([{"ref": "a", "title": "A", "needs": ["@b"]}, {"ref": "b", "title": "B", "needs": ["@a"], "parent": self.epic}])
        with mock.patch.dict(os.environ, {"QEW_NO_LAZY": "1"}):
            expected = self.main(["create", "--from-file", "-", "--quote", QUOTE], plan)
        seen = self.main(["create", "--from-file", "-", "--quote", QUOTE], plan)
        self.assertEqual(expected[0], 2)
        self.assertEqual((seen[0], anonymous(seen[2])), (expected[0], anonymous(expected[2])))
        self.assertIn("cycle", seen[2])


if __name__ == "__main__":
    unittest.main()
