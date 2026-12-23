"""Asking which attached files are not committed is one lookup per file, not one set built per file.

Adversary: `qew check` spent 46 s (of 3,317 samples, 638) in `LedgerRepo.uncommitted`, which rebuilt the set of committed paths for
every path it was asked about.
"""

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.ledger_harness import World  # first: it puts src/ on the path
from qew.ledger_repo import LedgerRepo

PATHS = 20_000


class UncommittedWalk(unittest.TestCase):
    def test_twenty_thousand_paths_are_checked_in_one_pass(self) -> None:
        """Prevents a quadratic answer: only the paths missing from the committed tree are returned, in the order asked."""
        world = World(ledger_vcs="git")
        self.addCleanup(world.close)
        paths = [f"items/a{n}/attachments/blob{n}" for n in range(PATHS)]
        committed = paths[: PATHS - 3]
        repo = LedgerRepo(world.ledger, "main")
        answers = iter([SimpleNamespace(returncode=0, stdout="abc\n", stderr=""), SimpleNamespace(returncode=0, stdout="\n".join(committed), stderr="")])
        started = time.monotonic()
        with mock.patch.object(LedgerRepo, "run", lambda self, *args, **kwargs: next(answers)):
            missing = repo.uncommitted(paths)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(missing, paths[PATHS - 3:])


if __name__ == "__main__":
    unittest.main()
