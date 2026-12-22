"""A merged pull request's `remains` declaration is history: it does not block a later pull request that closes the same item.

Adversary: PR A landed (a `merged_seen` event, no merged state on its mirror record) with `--remains X`; PR B declares `--closes X`; the ledger-only preflight of B refused because A "still left X open".
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew import pr_links, pr_record
from tests.pr_harness import PrWorld
from tests.test_pr_preflight_walk import NoForge


class MergedRemainsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        self.slice = self.w.item("The whole")
        self.first = self.w.item("First slice")
        self.second = self.w.item("Second slice")

    def open(self, head: str, item: str, *flags: str) -> None:
        self.w.head = head
        self.assertEqual(self.w.open(item, *flags).code, 0)

    def check(self, number: int):
        return self.w.qew("pr", "merge", str(number), "--check", "--ledger-only", "--json", forge=NoForge())

    def test_a_merged_remains_does_not_block_a_later_closes_but_an_open_one_does(self) -> None:
        """Prevents a landed slice's remains being read as an unfinished claim on the item a later pull request finishes."""
        self.open("a", self.first, "--closes", self.first, "--remains", self.slice)
        self.open("b", self.second, "--closes", self.second, self.slice)
        blocked = self.check(2)
        self.assertEqual(blocked.code, 2, blocked)  # #1 is open and leaves the item: refused
        record = pr_record.find(self.w.ledger, 1, None)  # a landing records `merged_seen` and no state change on the mirror
        self.assertTrue(pr_links.merged_seen(self.w.ledger, record.mirror_file, "a" * 40, "b" * 40, "qew"))
        allowed = self.check(2)
        self.assertEqual(allowed.code, 0, allowed)  # #1 is merged: its remains is history


if __name__ == "__main__":
    unittest.main()
