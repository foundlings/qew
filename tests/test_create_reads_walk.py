"""Creating an item with no needs and no parent does not build the whole ledger to check a graph it cannot be in.

Adversary: one `qew create` on 3,000 items parsed every item (3 s, 30 s on 29,000) for the cycle check of a new, edge-free item.
"""

import os
import unittest
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import cli, graph_rules

ITEMS = 6


class CreateReadsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9")
        self.addCleanup(self.world.close)
        self.ids = [self.world.create("--title", f"Item {n}", "--quote", QUOTE) for n in range(ITEMS)]

    def test_an_edge_free_create_does_not_hand_the_whole_ledger_to_the_edge_check(self) -> None:
        """Prevents the cycle check reading every item for an item that has no edges: it is given only the new item."""
        sizes: list[int] = []
        original = graph_rules.validate_edges

        def recording(items, changed):  # noqa: ANN001, ANN202
            sizes.append(len(items))
            return original(items, changed)

        previous = os.getcwd()
        os.chdir(self.world.code)
        self.addCleanup(os.chdir, previous)
        with mock.patch.dict(os.environ, {"QEW_ACTOR": "tester"}), mock.patch.object(graph_rules, "validate_edges", recording):
            self.assertEqual(cli.main(["create", "--title", "Alone", "--quote", QUOTE]), 0)
        self.assertEqual(sizes, [1])

    def test_a_create_under_a_parent_or_with_a_need_is_still_checked(self) -> None:
        """Prevents the shortcut skipping real edges: an unknown parent and a need on an unknown item are refused."""
        bad_parent = self.world.run("create", "--title", "Orphan", "--parent", "NOSUCH", "--quote", QUOTE)
        self.assertEqual(bad_parent.returncode, 2, bad_parent.stderr)
        bad_need = self.world.run("create", "--title", "Needy", "--needs", "NOSUCH", "--quote", QUOTE)
        self.assertEqual(bad_need.returncode, 2, bad_need.stderr)
        epic = self.world.create("--kind", "epic", "--title", "Epic", "--quote", QUOTE)
        ok = self.world.run("create", "--title", "Child", "--parent", epic, "--quote", QUOTE)
        self.assertEqual(ok.returncode, 0, ok.stderr)


if __name__ == "__main__":
    unittest.main()
