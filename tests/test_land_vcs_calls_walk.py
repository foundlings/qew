"""Landing a merged pull request asks the code repository about each cited change once, not once per item and per check.

Adversary: `qew pr merge` of a union of 47 pull requests held the write lock for more than 17 minutes: for every item it completed,
`cmd_finish.evidence` and `cmd_finish.complete` asked git or jj (two `jj log` calls) whether each cited change is on the target,
over a long history, again and again, with the commit only at the end.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew import code_vcs
from tests.pr_harness import PrWorld


class LandVcsCallsWalk(unittest.TestCase):
    def merged_calls(self, items: int) -> int:
        world = PrWorld(schema="9")
        self.addCleanup(world.close)
        ids = [world.item(f"Work {n}") for n in range(items)]
        world.head = "branch-1"
        opened = world.open(ids[0], "--closes", *ids)
        self.assertEqual(opened.code, 0, opened)
        sha = world.commit("work")
        world.forge.edit_pull(1, head_sha=sha, draft=False)
        calls = [0]
        original = code_vcs._run

        def counting(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            calls[0] += 1
            return original(*args, **kwargs)

        with mock.patch.object(code_vcs, "_run", counting):
            merged = world.qew("pr", "merge", "1")
        self.assertEqual(merged.code, 0, merged)
        for item in ids:
            self.assertIn("completed", world.qew("show", item).out)
        return calls[0]

    def test_the_vcs_is_asked_a_bounded_number_of_times_however_many_items_a_pull_request_closes(self) -> None:
        """Prevents one lookup per cited change per check inside the write lock: eight items cost about what two do."""
        few, many = self.merged_calls(2), self.merged_calls(8)
        self.assertLessEqual(many - few, 12, (few, many))  # at most two calls per extra item (the ancestor test of the head), not seven


if __name__ == "__main__":
    unittest.main()
