"""A read verb builds the ledger once and does not stat or glob every item again for each question it asks.

Adversary: `qew status` on 29,000 items took 118 s under load: two lazy snapshots each fell back to a full build (twice the
parses), `item_ids` stat'ed every item file, and mirrors were globbed item by item twice (320,000 stat calls).
"""

import unittest
from pathlib import Path
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import ledger_store
from qew.ledger_store import Ledger, open_ledger

ITEMS = 8
AFTER = 3


class OneBuildWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9")
        self.addCleanup(self.world.close)
        self.ids = [self.world.create("--title", f"Item {n}", "--quote", QUOTE) for n in range(ITEMS)]

    def test_two_lazy_snapshots_of_one_unchanged_ledger_share_one_full_build(self) -> None:
        """Prevents each snapshot taken by one command parsing every item again once it adapts to a full build."""
        ledger = open_ledger(self.world.ledger, "TST")
        builds = [0]
        original = Ledger._assemble

        def counting(self, verify):
            builds[0] += 1
            return original(self, verify)

        with ledger_store.sharing(), mock.patch.object(ledger_store, "ADAPT_AFTER", AFTER, create=True), mock.patch.object(Ledger, "_assemble", counting):
            first, second = ledger.snapshot(lazy=True), ledger.snapshot(lazy=True)
            self.assertEqual(len(list(first.items.values())), ITEMS)
            self.assertEqual(len(list(second.items.values())), ITEMS)
        self.assertEqual(builds[0], 1)

    def test_a_write_between_two_snapshots_is_seen_by_the_second(self) -> None:
        """Prevents the shared build serving a stale ledger after this process wrote."""
        ledger = open_ledger(self.world.ledger, "TST")
        with ledger_store.sharing(), mock.patch.object(ledger_store, "ADAPT_AFTER", AFTER, create=True):
            self.assertEqual(len(list(ledger.snapshot(lazy=True).items.values())), ITEMS)
            ledger_store.discard(ledger.item_path(self.ids[0]))
            self.assertEqual(len(list(ledger.snapshot(lazy=True).items.values())), ITEMS - 1)

    def test_an_item_another_process_created_since_the_shared_build_is_in_the_next_snapshot(self) -> None:
        """Prevents `KeyError: <item id>` in a long command (push): the second snapshot lists an item another agent created after the
        shared build was made, and must not read it from that older build."""
        ledger = open_ledger(self.world.ledger, "TST")
        with ledger_store.sharing(), mock.patch.object(ledger_store, "ADAPT_AFTER", AFTER, create=True):
            first = ledger.snapshot(lazy=True)
            self.assertEqual(len(list(first.items.values())), ITEMS)  # the build is shared from here on
            created = self.world.create("--title", "Late", "--quote", QUOTE)
            second = ledger.snapshot(lazy=True)
            self.assertIn(created, second.items)
            self.assertEqual(len(list(second.items.values())), ITEMS + 1)
            self.assertEqual(second.items[created].title, "Late")
            self.assertIsNotNone(second.folds[created].state)
            self.assertEqual(len(second.events[created]), 1)

    def test_listing_the_item_ids_does_not_stat_every_item_file(self) -> None:
        """Prevents one stat per item (29,000 on foundlings) for a list the alias index already holds."""
        ledger = open_ledger(self.world.ledger, "TST")
        calls = [0]
        original = Path.is_file

        def counting(self):
            calls[0] += 1
            return original(self)

        with mock.patch.object(Path, "is_file", counting):
            self.assertEqual(ledger.item_ids(), sorted(self.ids))
        self.assertLess(calls[0], ITEMS)

    def test_items_without_a_mirror_directory_are_not_globbed_for_mirrors(self) -> None:
        """Prevents one glob per item for mirrors that are not there: only the items with a mirror directory are read."""
        ledger = open_ledger(self.world.ledger, "TST")
        calls = [0]
        original = Ledger.load_mirrors

        def counting(self, item_id):
            calls[0] += 1
            return original(self, item_id)

        with mock.patch.object(Ledger, "load_mirrors", counting):
            self.assertEqual(ledger.mirrors_by_item(self.ids), {item_id: [] for item_id in self.ids})
        self.assertEqual(calls[0], 0)


if __name__ == "__main__":
    unittest.main()
