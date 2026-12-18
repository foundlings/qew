"""`qew pr merge --expect-head SHA` and the pinned `--auto`: a merge is of the head somebody checked, never of a newer one.

A caller's own gate (a hook that builds the pull request's head for minutes) checks one head; two commits were pushed meanwhile, and qew
then read the newest head, gated and pinned THAT, and merged code the gate never saw. The caller hands qew the sha it checked.
Adversary: a head that moved after the caller's gate, an abbreviated or malformed sha taken as a match, a batch that applies one
pull request's sha to another, and an auto-merge armed on a head the gates did not see.
"""

import unittest

from tests.test_pr_merge_walk import MergeBase

MOVED = "f" * 40


class ExpectHeadWalk(MergeBase):
    def test_a_head_that_moved_after_the_callers_gate_is_refused_naming_both_shas(self) -> None:
        """Prevents merging commits pushed while the caller's gate ran: nothing is merged and both heads are named."""
        checked = self.sha
        self.w.forge.edit_pull(1, head_sha=MOVED)
        run = self.merge("--expect-head", checked)
        self.assertEqual(run.code, 2, run)
        self.assertIn("head moved", run.err)
        self.assertIn(checked[:12], run.err)
        self.assertIn(MOVED[:12], run.err)
        self.nothing_merged()

    def test_the_head_the_caller_checked_merges_and_a_prefix_of_it_counts(self) -> None:
        """Prevents the flag refusing the common case: the full sha and its 12-character prefix both match."""
        self.assertEqual(self.merge("--expect-head", self.sha[:12]).code, 0)
        self.assertEqual(self.w.forge.merged, [(1, self.sha)])

    def test_a_malformed_or_short_sha_is_refused_and_never_matches_by_accident(self) -> None:
        """Prevents `--expect-head a` matching any head that starts with `a`."""
        for value in ("a", self.sha[:6], "not-a-sha", MOVED + "0"):
            with self.subTest(value):
                run = self.merge("--expect-head", value)
                self.assertEqual(run.code, 2, run)
                self.nothing_merged()

    def test_the_check_run_applies_the_same_pin(self) -> None:
        """Prevents a preflight that passes for a head the merge itself would refuse."""
        self.w.forge.edit_pull(1, head_sha=MOVED)
        run = self.merge("--check", "--expect-head", self.sha)
        self.assertEqual(run.code, 2, run)
        self.assertIn("head moved", run.err)

    def test_a_batch_refuses_a_single_sha(self) -> None:
        """Prevents one pull request's sha being applied to another in a batch."""
        run = self.w.qew("pr", "merge", "1", "2", "--expect-head", self.sha)
        self.assertEqual(run.code, 2, run)
        self.assertIn("--expect-head", run.err)
        self.nothing_merged()


class AutoPinWalk(MergeBase):
    def test_auto_merge_is_armed_only_on_the_head_the_gates_saw(self) -> None:
        """Prevents an auto-merge armed on a head pushed after the gates read the pull request: it would merge once checks pass, ungated."""
        self.w.forge.edit_pull(1, checks="pending")
        self.w.forge.required_checks["main"] = True
        original = self.w.forge.requires_status_checks

        def push_then_answer(branch: str) -> bool:
            self.w.forge.edit_pull(1, head_sha=MOVED)  # a push lands between the gates and the enable call
            return original(branch)

        self.w.forge.requires_status_checks = push_then_answer  # type: ignore[method-assign]
        run = self.merge("--auto")
        self.assertNotEqual(run.code, 0, run)
        self.assertIn("head moved", run.err)
        self.assertFalse(self.w.forge.pulls[1].auto_merge)


if __name__ == "__main__":
    unittest.main()
