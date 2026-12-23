"""A check that ran while writers worked reports only the problems that are there on a second look.

Adversary: `qew check` ran 30 minutes on a busy ledger and reported 6 problems that were only races with writers (an event whose item
was committed a moment later, a pull request linking an item written during the run); `qew push` refused after 586 s for the same.
"""

import unittest
from dataclasses import replace
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import ledger_check, ledger_head
from qew.ledger_store import open_ledger


class CheckRacesWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9", ledger_vcs="git")
        self.addCleanup(self.world.close)
        self.world.create("--title", "One", "--quote", QUOTE)
        self.ledger = open_ledger(self.world.ledger, "TST")

    def run_analysis(self, passes: list[list[str]], tips: list[str]) -> tuple[list[str], int]:
        base = ledger_check._analyse_once(self.ledger, deep=False)
        reports = iter([replace(base, problems=problems) for problems in passes])
        looked = iter(tips)
        calls = [0]

        def once(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            calls[0] += 1
            return next(reports)

        with mock.patch.object(ledger_check, "_analyse_once", once), mock.patch.object(ledger_head, "tip", lambda path: next(looked)), \
                mock.patch.object(ledger_check, "SETTLE_S", 0.0):
            return ledger_check.analyse(self.ledger, deep=False, audit=False).problems, calls[0]

    def test_a_problem_that_was_a_race_with_a_writer_is_dropped_on_the_second_look(self) -> None:
        """Prevents refusing a push for events/X belonging to no item when the item was committed while the check ran."""
        problems, passes = self.run_analysis([["events/X: belongs to no item"], []], ["aaa", "bbb", "bbb", "bbb"])
        self.assertEqual((problems, passes), ([], 2))

    def test_a_real_problem_survives_the_second_look(self) -> None:
        """Prevents the second look hiding damage: a problem present both times is reported, and a racy extra one is not."""
        problems, passes = self.run_analysis([["items/Y/item.md: bad", "events/X: belongs to no item"], ["items/Y/item.md: bad"]],
                                             ["aaa", "bbb", "bbb", "bbb"])
        self.assertEqual((problems, passes), (["items/Y/item.md: bad"], 2))

    def test_a_ledger_that_did_not_move_is_looked_at_once(self) -> None:
        """Prevents doubling the cost of a check on a quiet ledger that has a real problem."""
        problems, passes = self.run_analysis([["items/Y/item.md: bad"]], ["aaa", "aaa"])
        self.assertEqual((problems, passes), (["items/Y/item.md: bad"], 1))

    def test_a_long_pass_is_not_repeated(self) -> None:
        """Prevents tripling a 25-minute check: a pass that took longer than the repeat limit is reported as it found things."""
        with mock.patch.object(ledger_check, "REPEAT_UNDER_S", 0.0):
            problems, passes = self.run_analysis([["events/X: belongs to no item"], []], ["aaa", "bbb", "bbb", "bbb"])
        self.assertEqual((problems, passes), (["events/X: belongs to no item"], 1))


if __name__ == "__main__":
    unittest.main()
