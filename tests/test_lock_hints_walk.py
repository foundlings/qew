"""A dry run does not queue for the write lock, and the lock's holder record names the qew that holds it.

Adversary: `qew create --dry-run` waited 35 s behind another writer's create to validate a plan that writes nothing, and the lock line
named the holder's verb and age but not which qew version it was, so a slow holder could not be told from an old one.
"""

import os
import subprocess
import sys
import unittest

from tests.ledger_harness import PROJECT_ROOT, World  # first: it puts src/ on the path
from qew import __version__, filelock


class LockHintsWalk(unittest.TestCase):
    def test_a_create_dry_run_does_not_wait_for_the_write_lock(self) -> None:
        """Prevents a plan check queueing behind writers: with the write lock held elsewhere it answers at once and writes nothing."""
        world = World(schema="9")
        self.addCleanup(world.close)
        with filelock.hold(world.ledger / ".qew" / "lock", "create"):
            run = subprocess.run([sys.executable, "-m", "qew.cli", "create", "--title", "Probe", "--dry-run"], cwd=world.code, capture_output=True, text=True,
                                 check=False, timeout=60, env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src"), "QEW_ACTOR": "tester", "QEW_LOCK_WAIT_S": "2"})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Probe", run.stdout)
        self.assertEqual(world.run("list").stdout.strip(), "")

    def test_the_holders_record_and_the_waiters_message_name_its_version(self) -> None:
        """Prevents a slow holder passing for an old one: the record carries the version, and the lock line prints it."""
        world = World(schema="9")
        self.addCleanup(world.close)
        path = world.ledger / ".qew" / "lock"
        with filelock.hold(path, "create"):
            holder = filelock.read_holder(path) or {}
        self.assertEqual(holder.get("version"), __version__)
        self.assertIn(f"qew {__version__}", filelock._describe({"pid": 1, "verb": "create", "who": "887", "since": 0, "version": __version__}))


if __name__ == "__main__":
    unittest.main()
