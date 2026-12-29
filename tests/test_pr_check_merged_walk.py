"""Walk of `qew pr check` after a merge.

Adversary: an agent merges first and ticks its work steps afterwards. On a schema 9 ledger the checklist is a display
of steps and carries no item bookkeeping, so refusing the tick leaves a finished pull request with a box that can never
be ticked. A schema 8 ledger keeps the refusal (its boxes gate and cover), and a closed pull request stays untouched.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from tests.pr_harness import PrWorld

STEPS = "## Progress\n\n- [x] docs written\n- [ ] live checks passed\n\nTrailer: kept as is.\n"
MARKED = "## Progress\n\n- [ ] RED test <!-- pr-progress:red -->\n"


class CheckMergedWalk(unittest.TestCase):
    def world(self, schema: str, body: str) -> PrWorld:
        w = PrWorld(schema=schema)
        self.addCleanup(w.close)
        if schema == "9":
            run = w.qew("pr", "open", "--no-item", "docs", "--title", "Docs", "--head", "docs-fix", "--base", "main")
        else:
            run = w.open(w.item())
        self.assertEqual(run.code, 0, run.err)
        w.forge.edit_pull(1, body=body)
        return w

    def test_a_merged_pull_request_on_schema_9_still_has_its_steps_ticked(self) -> None:
        """Prevents a box that stays unticked forever because the merge came before the tick."""
        w = self.world("9", STEPS)
        w.forge.edit_pull(1, state="merged")
        run = w.qew("pr", "check", "1", "--all")
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual(w.forge.pulls[1].body, STEPS.replace("- [ ] live", "- [x] live"))

    def test_a_closed_pull_request_on_schema_9_is_still_not_edited(self) -> None:
        """Prevents editing a pull request that never landed."""
        w = self.world("9", STEPS)
        w.forge.edit_pull(1, state="closed")
        self.assertEqual(w.qew("pr", "check", "1", "--all").code, 2)
        self.assertEqual(w.forge.body_writes, [])

    def test_a_merged_pull_request_on_schema_8_is_still_refused(self) -> None:
        """Prevents ticking a box that gates and covers an item after the merge."""
        w = self.world("8", MARKED)
        w.forge.edit_pull(1, state="merged")
        self.assertEqual(w.qew("pr", "check", "1", "red").code, 2)
        self.assertEqual(w.forge.body_writes, [])


if __name__ == "__main__":
    unittest.main()
