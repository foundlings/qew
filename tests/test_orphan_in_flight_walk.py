"""A check never calls a create in flight an orphan, however long the check ran; a real orphan is still reported.

Adversary (seen on foundlings, twice): right after `qew create`, every other `qew push` refused with
`events/ID and items/ID belong to no item (orphans=2)` and minutes later the ledger read clean. A check of a big ledger takes longer
than the time it waits for a writer, and an item that appeared after the check listed the items was an orphan to it. The verdict is
taken on each directory at the end of the pass: an item file that is there now is an item, a young directory under another process's
write lock is a write in flight, and an old one (or one with no writer left) is damage.
"""

import os
import subprocess
import sys
import time
import unittest

from tests.ledger_harness import PROJECT_ROOT, World  # first: it puts src/ on the path
from tests.test_filelock_walk import start_holder

from qew import ledger_check
from qew.ledger_store import Ledger

STALLED_CREATE = """
import os, runpy, sys, time
from qew import ledger_store
real = ledger_store.Ledger.write_item
def slow(self, item, overwrite=False):
    if not overwrite:
        time.sleep(float(os.environ["STALL_S"]))  # the events are written, the item file is not yet
    return real(self, item, overwrite)
ledger_store.Ledger.write_item = slow
sys.argv = ["qew", "create", "--title", "Halfway"]
runpy.run_module("qew.cli", run_name="__main__")
"""


class OrphanInFlightWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()
        self.addCleanup(self.world.close)
        self.item = self.world.run("create", "--title", "Subject", "--draft").stdout.split()[0]
        self.ledger = Ledger(self.world.ledger, "TST")
        self.item_file = self.world.home("items", self.item) / "item.md"
        self.aside = self.world.ledger / ".qew" / "aside.md"
        self.aside.parent.mkdir(parents=True, exist_ok=True)
        self.lock = self.world.ledger / ".qew" / "lock"
        for name in ("SETTLE_S", "WRITER_SETTLE_S"):  # a bound shorter than the write: what a long pass leaves
            self.addCleanup(setattr, ledger_check, name, getattr(ledger_check, name))
            setattr(ledger_check, name, 0.5)

    def orphans(self) -> list[str]:
        return [p for p in ledger_check.check(self.ledger, deep=False) if "belongs to no item" in p]

    def age(self, minutes: int) -> None:
        past = time.time() - minutes * 60
        for path in (self.world.home("events", self.item), self.world.home("items", self.item)):
            for each in (*path.rglob("*"), path):
                os.utime(each, (past, past))

    def test_a_create_stopped_halfway_is_not_an_orphan_while_it_holds_the_lock_however_long_the_check_took(self) -> None:
        """Prevents refusing every push for the minutes a create takes between its events and its item file."""
        environment = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src"), "QEW_ACTOR": "tester", "STALL_S": "6"}
        create = subprocess.Popen([sys.executable, "-c", STALLED_CREATE], cwd=self.world.code, env=environment,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(create.kill)
        halfway = self.world.ledger / "events"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and len([p for p in self.ledger.homes_in(halfway) if p.name != self.item]) < 1:
            time.sleep(0.05)
        self.assertEqual(self.orphans(), [])  # the lock bound is 0.5 s; the create outlasts it
        create.communicate(timeout=60)
        self.assertEqual(create.returncode, 0)
        self.assertEqual(self.orphans(), [])

    def test_an_item_that_appeared_after_the_items_were_listed_is_not_an_orphan(self) -> None:
        """Prevents a push refused because a create landed during a long pass: its item file is there at the end."""
        found = ledger_check._strays(self.ledger, self.ledger.events_dir, {}, self.ledger.aliases())
        self.assertEqual(found, [])

    def test_an_orphan_that_is_old_is_reported_even_while_another_writer_holds_the_lock(self) -> None:
        """Prevents hiding real damage behind any live writer: only a young directory counts as a write in flight."""
        self.item_file.rename(self.aside)
        self.age(30)
        holder = start_holder(self.lock)
        self.addCleanup(holder.kill)
        self.assertEqual(len(self.orphans()), 1)

    def test_a_young_orphan_with_no_writer_left_is_reported_at_once(self) -> None:
        """Prevents a killed create hiding behind the age rule: with the lock free nothing is in flight."""
        self.item_file.rename(self.aside)
        started = time.monotonic()
        self.assertEqual(len(self.orphans()), 1)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_a_young_orphan_under_a_live_writer_is_not_reported(self) -> None:
        """Prevents the orphan verdict on a directory a live writer made seconds ago."""
        self.item_file.rename(self.aside)
        holder = start_holder(self.lock)
        self.addCleanup(holder.kill)
        started = time.monotonic()
        self.assertEqual(self.orphans(), [])
        self.assertLess(time.monotonic() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
