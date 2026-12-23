"""A landing under the write lock says how far it is.

Adversary: a 47-pull-request landing held the write lock for 40 minutes while twelve writers waited with no way to tell whether to
wait or go on; the holder's record named the verb and the age and nothing else.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew import filelock, pr_land
from tests.pr_harness import PrWorld


class LandingProgressWalk(unittest.TestCase):
    def test_each_item_is_announced_on_stderr_and_in_the_lock_holders_record(self) -> None:
        """Prevents a silent long hold: 'landing K of N' on stderr, and the same text in `.qew/lock` for the waiters to read."""
        world = PrWorld(schema="9")
        self.addCleanup(world.close)
        ids = [world.item(f"Work {n}") for n in range(3)]
        world.head = "branch-1"
        self.assertEqual(world.open(ids[0], "--closes", *ids).code, 0)
        world.forge.edit_pull(1, head_sha=world.commit("work"), draft=False)
        seen: list[object] = []
        original = pr_land._land_one

        def watching(config, member, item_id, changes, integrator, report):  # noqa: ANN001, ANN202
            holder = filelock.read_holder(world.world.ledger / ".qew" / "lock") or {}
            seen.append(holder.get("detail"))
            return original(config, member, item_id, changes, integrator, report)

        with mock.patch.object(pr_land, "_land_one", watching):
            merged = world.qew("pr", "merge", "1")
        self.assertEqual(merged.code, 0, merged)
        self.assertEqual(seen, ["landing 1 of 3", "landing 2 of 3", "landing 3 of 3"])
        for step in (1, 2, 3):
            self.assertIn(f"landing {step} of 3", merged.err)

    def test_a_waiter_is_told_what_the_holder_is_doing(self) -> None:
        """Prevents the hint staying out of the waiter's message: the lock timeout names the holder's detail."""
        text = filelock._describe({"pid": 1, "verb": "land", "who": "rudolph", "since": 0, "detail": "landing 26 of 58"})
        self.assertIn("landing 26 of 58", text)


if __name__ == "__main__":
    unittest.main()
