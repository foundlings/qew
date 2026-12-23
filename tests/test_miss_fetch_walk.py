"""A lookup that finds no item fetches the ledger remote again only when this command has not just fetched it.

Adversary: a `qew comment` naming an unknown id fetched the remote before the write lock and, after the miss, a second time while
holding it (3 s of network and a wait for the remote lock, with every other writer queued behind the write lock).
"""

import unittest

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path

QUIET = "\n[replication]\nauto_forge_sync = false\nbackground_sync = false\nforge_concurrency = 1\nfetch_interval_s = {interval}\n"


def fetches(stderr: str) -> int:
    return sum(1 for line in stderr.splitlines() if "run git fetch" in line)


class MissFetchWalk(unittest.TestCase):
    def world(self, interval: int) -> tuple[World, str]:
        world = World(ledger_vcs="git", remote=True, schema="9", replication=QUIET.format(interval=interval))
        self.addCleanup(world.close)
        return world, world.create("--title", "Work", "--quote", QUOTE)

    def test_a_write_naming_an_unknown_id_fetches_once(self) -> None:
        """Prevents the second network fetch under the write lock: the command's own fetch just ran, so the miss does not repeat it."""
        world, _ = self.world(0)
        result = world.run("comment", "NOSUCHITEM", "--body", "x", env={"QEW_TRACE": "1"})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(fetches(result.stderr), 1, result.stderr)

    def test_a_read_naming_an_unknown_id_still_makes_its_own_fetch(self) -> None:
        """Prevents losing the miss pull for a read that did not fetch: a recent fetch skips the read-side one, the miss makes it."""
        world, _ = self.world(3600)
        result = world.run("show", "NOSUCHITEM", env={"QEW_TRACE": "1"})
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(fetches(result.stderr), 1, result.stderr)


if __name__ == "__main__":
    unittest.main()
