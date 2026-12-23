"""`qew status` looks at the folds of the few items that carry a divergence or a provisional claim, not of every item.

Adversary: `qew status` on 29,770 items folded every item's events to find the handful with an open divergence, a provisional claim
or a contested claim; the answer must stay the one the full snapshot gives.
"""

import os
import subprocess
import unittest
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import cmd_status, ledger_check, ledger_config, ledger_store
from qew.ledger_store import Ledger

GIT = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


class StatusFlagsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9", ledger_vcs="git")
        self.addCleanup(self.world.close)
        self.claimed, self.diverged, self.plain = [self.world.create("--title", name, "--quote", QUOTE) for name in ("Claimed", "Diverged", "Plain")]
        self.event(self.claimed, "ZZZZZZZZY", '{"type": "claimed", "at": "2026-12-01T00:00:00Z", "actor": "tester", "owner": "tester", "provisional": true}')
        self.event(self.diverged, "ZZZZZZZZZ", '{"type": "forge_divergence", "at": "2026-12-01T00:00:00Z", "actor": "tester", "target": "gh", '
                                              '"field": "title", "ledger": "Diverged", "forge": "Other"}')
        for command in (["add", "-A"], ["commit", "-q", "-m", "events"]):
            subprocess.run(["git", "-C", str(self.world.ledger), *command], check=True, capture_output=True, env=GIT)
        previous = os.getcwd()
        os.chdir(self.world.code)
        self.addCleanup(os.chdir, previous)

    def event(self, item: str, name: str, text: str) -> None:
        (self.world.home("events", item) / f"{name}.json").write_text(text + "\n")

    def collect(self) -> dict:
        with mock.patch.dict(os.environ, {"QEW_ACTOR": "tester", "QEW_NO_FETCH": "1"}):
            return dict(cmd_status.collect(ledger_config.load(self.world.code)))

    def test_status_equals_the_full_snapshots_answer_and_builds_no_full_snapshot(self) -> None:
        """Prevents status folding every item: the divergence, the provisional claim and the conflict are found from the flagged items."""
        self.collect()
        self.collect()  # the index is warm
        with mock.patch.dict(os.environ, {"QEW_NO_LAZY": "1"}):
            expected = self.collect()
        builds = [0]
        loads, assemble = ledger_check.load, Ledger._assemble

        def counting_load(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            builds[0] += 1
            return loads(*args, **kwargs)

        def counting_assemble(self, verify):  # noqa: ANN001, ANN202
            builds[0] += 1
            return assemble(self, verify)

        # three items: reading all of them one by one adapts to a full build, reading the two flagged ones does not
        with mock.patch.object(ledger_check, "load", counting_load), mock.patch.object(Ledger, "_assemble", counting_assemble), \
                mock.patch.object(ledger_store, "ADAPT_AFTER", 2):
            seen = self.collect()
        self.assertEqual(seen, expected)
        self.assertEqual([row["item"] for row in seen["claims"]["provisional"]], [self.claimed])  # type: ignore[index]
        self.assertEqual([row["item"] for row in seen["divergences"]], [self.diverged])  # type: ignore[union-attr]
        self.assertEqual(builds[0], 0)


if __name__ == "__main__":
    unittest.main()
