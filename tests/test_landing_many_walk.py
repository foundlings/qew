"""Checking where many changes landed on a jj target is not evidence times commits.

Adversary: `qew check` on a ledger with thousands of cited changes against a repository with tens of thousands of commits ran for 25
minutes in one `next(... startswith ...)` per evidence id over every commit on the target.
"""

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from pathlib import Path

import tests.ledger_harness  # noqa: F401  first: it puts src/ on the path

from qew import code_vcs
from qew.code_vcs import Landing

COMMITS = 40_000
WANTED = 8_000


def ids(n: int) -> tuple[str, str]:
    """(change id, commit id): 32 letters and 40 hex digits derived from n."""
    return f"{n:032x}"[::-1].translate(str.maketrans("0123456789abcdef", "kltrqpoznmyxwvus")), f"{n * 7919:040x}"[::-1]


class LandingManyWalk(unittest.TestCase):
    def test_eight_thousand_changes_against_forty_thousand_commits_resolve_in_seconds(self) -> None:
        """Prevents a quadratic scan: each wanted prefix is found by a sorted lookup, and the first commit on the target wins."""
        pairs = [ids(n) for n in range(1, COMMITS + 1)]
        listing = "".join(f"{change} {commit}\n" for change, commit in pairs)
        wanted = [pairs[n * 5][0][:12] for n in range(WANTED)] + [pairs[n * 5 + 1][1][:12] for n in range(WANTED // 4)]
        answered = SimpleNamespace(returncode=0, stdout=listing, stderr="")
        started = time.monotonic()
        with mock.patch.object(code_vcs, "_run", return_value=answered), mock.patch.object(code_vcs, "_jj_target", return_value="main"):
            found = code_vcs._landing_many_jj(Path("."), wanted, "main")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(found[wanted[3]], (Landing.LANDED, pairs[15][1]))
        self.assertEqual(found[wanted[WANTED]], (Landing.LANDED, pairs[1][1]))
        self.assertEqual(len(found), len(wanted))


if __name__ == "__main__":
    unittest.main()
