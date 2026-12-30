"""`qew repair-mirrors`: list, then remove, the mirror and baseline files that belong to no item.

Adversary: a sync that dropped an item (a retired twin imported and then discarded) leaves its mirror and baseline behind;
nobody edits the ledger by hand, and a command that removes by pattern would also take the mirror of a live item.
"""

import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew import ledger_config
from qew.ledger_store import Ledger
from qew.sync import Target, sync_target
from tests.ledger_harness import QUOTE, World
from tests.memory_forge import MemoryForge

OFF = "\n[replication]\nauto_forge_sync = false\nauto_push = false\n"
ORPHAN = "0499aaaaa"


class RepairMirrorsWalk(unittest.TestCase):
    def setUp(self) -> None:
        forge = MemoryForge("git.example")
        self.world = World('\n[[mirror]]\nforge = "forgejo"\nrepo = "https://git.example/o/r"\n', replication=OFF, ledger_vcs="git")
        self.addCleanup(self.world.close)
        config = ledger_config.load(self.world.code)
        self.ledger = Ledger(self.world.ledger, "TST")
        mirror = config.mirrors[0]
        self.slug = ledger_config.mirror_slug(mirror)
        self.item = self.world.create("--kind", "issue", "--title", "Live", "--quote", QUOTE)
        sync_target(self.ledger, Target(mirror, self.slug, forge), config)
        record = next(m for m in self.ledger.load_mirrors(self.item) if m["_target"] == self.slug)
        self.ledger.write_mirror(ORPHAN, self.slug, record)
        self.assertTrue(self.ledger.load_mirrors(ORPHAN))

    def run_qew(self, *argv: str):
        return self.world.run("repair-mirrors", *argv)

    def test_the_listing_names_only_the_orphan_and_writes_nothing(self) -> None:
        """Prevents a listing that touches a live item's mirror, or removes before anyone looked."""
        run = self.run_qew()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(ORPHAN, run.stdout)
        self.assertNotIn(self.item, run.stdout)
        self.assertTrue(self.ledger.load_mirrors(ORPHAN))

    def test_removing_needs_a_reason_and_takes_only_the_orphans_mirror_and_baseline(self) -> None:
        """Prevents a removal with no recorded why, and one that takes the mirror of an item that exists."""
        self.assertEqual(self.run_qew("--remove").returncode, 2)
        self.assertTrue(self.ledger.load_mirrors(ORPHAN))
        run = self.run_qew("--remove", "--reason", "twin 0499aaaaa was never an item")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.ledger.load_mirrors(ORPHAN), [])
        self.assertTrue(self.ledger.load_mirrors(self.item))
        log = subprocess.run(["git", "-C", str(self.world.ledger), "log", "-5", "--format=%B"], capture_output=True, text=True).stdout
        self.assertIn("twin 0499aaaaa was never an item", log)
        self.assertIn("nothing to repair", self.run_qew().stdout)

    def test_a_named_item_that_exists_is_refused(self) -> None:
        """Prevents naming a live item and losing its mirror."""
        run = self.run_qew("--remove", "--reason", "x", self.item)
        self.assertEqual(run.returncode, 2)
        self.assertTrue(self.ledger.load_mirrors(self.item))


if __name__ == "__main__":
    unittest.main()
