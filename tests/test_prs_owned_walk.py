"""The ledger's `prs/` directory is qew's own: a PR event file a killed command left uncommitted is committed by the next write.

Adversary: a PR link or mirror event written but never committed, which then exists on one machine only for weeks.
"""

import unittest

from tests.ledger_harness import World, jj_available


class PrsOwnedWalk(unittest.TestCase):
    vcs = "git"

    def test_an_uncommitted_pr_event_file_is_recovered_by_the_next_write(self) -> None:
        """Prevents a stranded `prs/` event (a link declaration) that no command ever commits."""
        world = World(ledger_vcs=self.vcs)
        self.addCleanup(world.close)
        orphan = world.ledger / "prs" / "_03" / "github-example-pr-7" / "046zzzzzz.json"
        orphan.parent.mkdir(parents=True)
        orphan.write_text('{"at": "2026-12-10T01:25:57Z", "by": "x", "item": "0000000aa", "role": "closes", "type": "link"}\n', encoding="utf-8")
        world.create("--title", "Next", "--draft")
        self.assertEqual(world.ledger_dirty(), [])  # first: a jj ledger exports its branch to git on the next jj command
        self.assertTrue(any("qew: recover 1 files" in subject for subject in world.ledger_log()[:2]), world.ledger_log())


@unittest.skipUnless(jj_available(), "jj is not installed")
class PrsOwnedJjWalk(PrsOwnedWalk):
    vcs = "jj"


if __name__ == "__main__":
    unittest.main()
