"""The orphan check of every read does not stat one directory per item.

Adversary: `qew search` on 29,770 items spent 265 of 780 samples in one `is_dir` per item home, to learn that every directory
under events/ and items/ belongs to an item that is in the snapshot.
"""

import unittest
from pathlib import Path
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import ledger_check
from qew.ledger_store import open_ledger

ITEMS = 8


class StraysWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9")
        self.addCleanup(self.world.close)
        for n in range(ITEMS):
            self.world.create("--title", f"Item {n}", "--quote", QUOTE)
        self.ledger = open_ledger(self.world.ledger, "TST")

    def test_directories_of_known_items_are_not_statted(self) -> None:
        """Prevents one is_dir per item: only a name that is no item (a possible stray) is looked at."""
        snapshot, problems = ledger_check.load(self.ledger)
        self.assertEqual(problems, [])
        calls = [0]
        original = Path.is_dir

        def counting(self):  # noqa: ANN001, ANN202
            calls[0] += 1
            return original(self)

        aliases = self.ledger.aliases()
        with mock.patch.object(Path, "is_dir", counting):
            found = ledger_check._strays(self.ledger, self.ledger.events_dir, snapshot.items, aliases)
        self.assertEqual(found, [])
        self.assertLess(calls[0], ITEMS)

    def test_a_directory_that_is_no_item_is_still_found(self) -> None:
        """Prevents the shortcut hiding a real stray: history with no item is named."""
        ghost = self.world.home("events", "GHOST")
        ghost.mkdir(parents=True)
        (ghost / "X.json").write_text("{}")
        snapshot, _ = ledger_check.load(self.ledger)
        self.assertEqual(ledger_check._strays(self.ledger, self.ledger.events_dir, snapshot.items, self.ledger.aliases()), ["GHOST"])


if __name__ == "__main__":
    unittest.main()
