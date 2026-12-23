"""A landing killed in the middle leaves nothing lost and nothing half done.

Adversary: a union landing wrote 26 `completed` events into the working copy over 27 minutes before its single commit; killed there,
those completions must not be rejected, lost or left as a dirty ledger: the next write commits them, and the bookkeeping the landing
did not reach (`prs/` records) is what `qew land` repairs.
"""

import json
import subprocess
import unittest

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path


class KilledLandingWalk(unittest.TestCase):
    vcs = "git"

    def setUp(self) -> None:
        self.world = World(ledger_vcs=self.vcs, remote=True, schema="9", replication="\n[replication]\nauto_forge_sync = false\nbackground_sync = false\nforge_concurrency = 1\n")
        self.addCleanup(self.world.close)

    def test_completions_a_killed_landing_left_uncommitted_are_committed_by_the_next_write(self) -> None:
        """Prevents lost or rejected work: the files and the `writing` marker a kill leaves are swept into a commit by the next write."""
        left = [self.world.create("--title", f"Landed {n}", "--quote", QUOTE) for n in range(3)]
        other = self.world.create("--title", "Other", "--quote", QUOTE)
        for number, item in enumerate(left):  # what the killed section had written: events in the working copy, no commit
            (self.world.home("events", item) / f"ZZZZZZZZ{number}.json").write_text(json.dumps(
                {"type": "commented", "at": "2026-12-01T00:00:00Z", "actor": "tester", "text": f"left behind {number}", "author": "tester"}) + "\n")
        (self.world.ledger / ".qew").mkdir(exist_ok=True)
        (self.world.ledger / ".qew" / "writing").touch()
        self.assertTrue([line for line in self.world.ledger_dirty() if "ZZZZZZZZ" in line])
        self.assertEqual(self.world.run("comment", other, "--body", "next write").returncode, 0)
        self.assertEqual([line for line in self.world.ledger_dirty() if "ZZZZZZZZ" in line], [])
        for number, item in enumerate(left):
            shown = self.world.run("show", item, "--json")
            self.assertIn(f"left behind {number}", shown.stdout)
        committed = subprocess.run(["git", "-C", str(self.world.ledger), "log", "--format=%s", "-n", "6"], capture_output=True, text=True, check=True).stdout
        self.assertIn("qew: recover", committed)


class KilledLandingJujutsuWalk(KilledLandingWalk):
    vcs = "jj"


if __name__ == "__main__":
    unittest.main()
