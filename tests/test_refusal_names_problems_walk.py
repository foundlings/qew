"""A refusal over a damaged ledger names the damage.

Adversary: `qew push` refused after 586 s with "the ledger has 3 problem(s); run `qew check`" and a second 25-minute `qew check` was
the only way to learn what they were.
"""

import unittest

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path


class RefusalNamesProblemsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9")
        self.addCleanup(self.world.close)

    def test_the_refusal_prints_the_problems_it_found(self) -> None:
        """Prevents a refusal that only counts: the first problems appear in the message, with the command that shows the rest."""
        item = self.world.create("--title", "Broken", "--quote", QUOTE)
        path = self.world.home("items", item) / "item.md"
        path.write_text("".join(f"needs: NOSUCHITEM\n" if line.startswith("needs:") else line for line in path.read_text().splitlines(True)))
        run = self.world.run("sync", "--dry-run")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("NOSUCHITEM", run.stderr)
        self.assertIn("qew check", run.stderr)


if __name__ == "__main__":
    unittest.main()
