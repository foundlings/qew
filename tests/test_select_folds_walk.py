"""A mirror's `select` reads an item's fold only when it names a `state:` term.

Adversary: `kind:epic,issue` folded every event of 29,000 items (10 s and 250,000 event parses in `qew status`) to decide a
question the item header answers.
"""

import unittest
from typing import cast

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import sync_plan
from qew.ledger_store import Snapshot
from qew.ledger_store import open_ledger


class Untouchable:
    def __getitem__(self, key: str) -> object:
        raise AssertionError(f"the fold of {key} was read")


class SelectFoldsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9")
        self.addCleanup(self.world.close)
        self.ids = [self.world.create("--title", f"Item {n}", "--quote", QUOTE) for n in range(3)]
        self.items = dict(open_ledger(self.world.ledger, "TST").snapshot().items)

    def test_a_select_without_state_does_not_read_folds(self) -> None:
        """Prevents folding every item's events for `kind:` / `label:` / `priority:` selects."""
        snapshot = cast(Snapshot, type("Stand", (), {"items": self.items, "folds": Untouchable()})())  # only items and folds are read
        self.assertEqual(sorted(sync_plan.selected(snapshot, "kind:epic,issue")), sorted(i for i, item in self.items.items() if item.kind.value in ("epic", "issue")))

    def test_a_select_with_state_still_reads_them(self) -> None:
        """Prevents `state:ready` selecting by the header alone."""
        snapshot = open_ledger(self.world.ledger, "TST").snapshot()
        self.assertEqual(sorted(sync_plan.selected(snapshot, "state:ready")), sorted(i for i in snapshot.items if getattr(snapshot.folds[i].state, "value", "") == "ready"))


if __name__ == "__main__":
    unittest.main()
