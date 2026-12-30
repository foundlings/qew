"""A twin qew retired, and a mirror marker that ran ahead of the committed events.

Adversary: a pull importing qew's own retired duplicate issue as a new item (its comments then read as moved away from the
real item), and one mirror whose `synced_event` is newer than its item's newest event refusing every push of the ledger.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew import cmd_sync, instants, ledger_config, ledger_check
from qew.forge import DUPLICATE_MARKER
from qew.forge_pull import pull_target
from qew.ledger_store import Ledger
from qew.sync import Target, sync_target
from tests.ledger_harness import QUOTE, World
from tests.memory_forge import MemoryForge

OFF = "\n[replication]\nauto_forge_sync = false\nauto_push = false\n"


class RetiredTwinWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.forge = MemoryForge("git.example")
        self.world = World('\n[[mirror]]\nforge = "forgejo"\nrepo = "https://git.example/o/r"\n', replication=OFF)
        self.addCleanup(self.world.close)
        self.config = ledger_config.load(self.world.code)
        self.ledger = Ledger(self.world.ledger, "TST")
        mirror = self.config.mirrors[0]
        self.target = Target(mirror, ledger_config.mirror_slug(mirror), self.forge)
        self.item = self.world.create("--kind", "issue", "--title", "Original", "--quote", QUOTE)
        sync_target(self.ledger, self.target, self.config)

    def items(self) -> list[str]:
        return sorted(self.ledger.snapshot().items)

    def test_a_retired_twin_is_not_imported_as_an_item_open_or_closed(self) -> None:
        """Prevents qew's own duplicate of an item coming back as a new item, with the real item's comments read as deleted."""
        before = self.items()
        for open_ in (False, True):
            self.forge.add_foreign_issue("Original", f"body\n{DUPLICATE_MARKER}\n", open=open_)
        report = pull_target(self.ledger, self.target, full=True, clock=instants.now)
        self.assertEqual((report.new_items, report.failures), (0, []))
        self.assertEqual(self.items(), before)

    def test_a_mirror_ahead_of_its_item_is_healed_by_sync_and_check_names_the_repair(self) -> None:
        """Prevents one mirror whose synced_event ran ahead (a baseline committed without its event) refusing every push."""
        record = next(m for m in self.ledger.load_mirrors(self.item) if m["_target"] == self.target.slug)
        self.ledger.write_mirror(self.item, self.target.slug, {**record, "synced_event": "zzzzzzzzz"})
        problems = ledger_check.check(self.ledger, deep=False)
        self.assertTrue(any("is newer than the item's newest event" in p and "qew sync" in p for p in problems), problems)
        cmd_sync.sync_command(self.config, None, None, False, build=lambda _mirror: self.forge)
        self.assertEqual(ledger_check.check(self.ledger, deep=False), [])


if __name__ == "__main__":
    unittest.main()
