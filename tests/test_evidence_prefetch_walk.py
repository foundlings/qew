"""`qew evidence` and `qew complete` ask the code repository about the cited changes before they take the write lock.

Adversary: a `qew evidence` with two changes held the write lock for 14 s under load, 6 of them in about ten git/jj calls that
resolve the changes against the target branch, all inside the lock while 12 other writers waited.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew import code_vcs, replication
from tests.pr_harness import PrWorld


class EvidencePrefetchWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = PrWorld(schema="9")
        self.addCleanup(self.world.close)
        self.item = self.world.item("Work")

    def calls_under_the_lock(self, *argv: str) -> tuple[int, int]:
        """(code repository calls made while the write lock was held, all of them) by `qew ARGV`."""
        under, total = [0], [0]
        original = code_vcs._run

        def counting(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            total[0] += 1
            under[0] += int(replication._HOLDING)
            return original(*args, **kwargs)

        with mock.patch.object(code_vcs, "_run", counting):
            run = self.world.qew(*argv)
        self.assertEqual(run.code, 0, run)
        return under[0], total[0]

    def test_evidence_resolves_its_changes_before_the_lock(self) -> None:
        """Prevents the git/jj lookups of the cited changes running while every other writer waits."""
        first, second = self.world.commit("one"), self.world.commit("two")
        under, total = self.calls_under_the_lock("evidence", self.item, "--change", first, "--change", second)
        self.assertGreater(total, 0)
        self.assertEqual(under, 0)

    def test_complete_resolves_the_cited_evidence_before_the_lock(self) -> None:
        """Prevents the completion gate's lookups running inside the lock."""
        sha = self.world.commit("done")
        self.assertEqual(self.world.qew("evidence", self.item, "--change", sha).code, 0)
        under, total = self.calls_under_the_lock("complete", self.item)
        self.assertGreater(total, 0)
        self.assertEqual(under, 0)


if __name__ == "__main__":
    unittest.main()
