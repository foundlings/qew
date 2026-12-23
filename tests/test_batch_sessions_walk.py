"""A union merge writes its followers' ledger records in one write session, not two per follower.

Adversary: `qew pr merge` of 47 pull requests opened two write sessions per follower (mirror state, then released dependents), each a
fetch, a lock, a commit and a push: 92 round trips to the ledger remote for one batch, during which the integrator was busy and
every other writer interleaved with it.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew import replication
from tests.pr_harness import PrWorld


class BatchSessionsWalk(unittest.TestCase):
    def sessions_for(self, count: int) -> int:
        world = PrWorld()
        self.addCleanup(world.close)
        items = []
        for n in range(1, count + 1):  # one linear history: each head contains the one before it
            item = world.item(f"Work {n}")
            items.append(item)
            world.head = f"branch-{n}"
            self.assertEqual(world.open(item).code, 0)
            sha = world.commit(f"work {n}")
            world.forge.edit_pull(n, head_sha=sha)
            self.assertEqual(world.qew("evidence", item, "--change", sha).code, 0)
            self.assertEqual(world.qew("pr", "ready", str(n)).code, 0)
        world.forge.merges_with = {count: list(range(1, count))}
        opened = [0]
        original = replication._session

        def counting(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            opened[0] += 1
            return original(*args, **kwargs)

        with mock.patch.object(replication, "_session", counting):
            run = world.qew("pr", "merge", *[str(n) for n in range(1, count + 1)])
        self.assertEqual(run.code, 0, run)
        self.assertEqual([world.forge.pulls[n].state for n in range(1, count + 1)], ["merged"] * count)
        for item in items:
            records = [r for r in world.ledger.load_mirrors(item) if r.get("kind") == "pr"]
            self.assertEqual([r.get("state") for r in records], ["merged"])
        return opened[0]

    def test_the_number_of_write_sessions_does_not_grow_with_the_number_of_followers(self) -> None:
        """Prevents two sessions per follower: three followers more cost no further session."""
        self.assertEqual(self.sessions_for(6), self.sessions_for(3))


if __name__ == "__main__":
    unittest.main()
