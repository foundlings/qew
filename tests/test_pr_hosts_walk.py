"""Finding the items that hold pull request records does not open every item's mirror directory each time.

Adversary: `qew pr links N` on 29,770 items took 20 s of a busy disk's directory listings to find the few items with a `-pr-` file.
"""

import os
import subprocess
import unittest
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import pr_hosts, pr_record
from qew.ledger_store import Ledger, open_ledger


class PrHostsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9", ledger_vcs="git")
        self.addCleanup(self.world.close)
        self.ids = [self.world.create("--title", f"Item {n}", "--quote", QUOTE) for n in range(4)]
        self.ledger = open_ledger(self.world.ledger, "TST")

    def commit_pr_file(self, item_id: str, number: int, text: str = "{}") -> None:
        directory = self.ledger.home(self.ledger.mirrors_dir, item_id)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"gh-pr-{number}.json").write_text(text)
        for command in (["add", "-A"], ["commit", "-q", "-m", f"pr {number}"]):
            subprocess.run(["git", "-C", str(self.world.ledger), *command], check=True, capture_output=True,
                           env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})

    def listings_during(self) -> tuple[int, set[str]]:
        calls = [0]
        original = os.scandir

        def counting(path):  # noqa: ANN001, ANN202
            calls[0] += 1
            return original(path)

        with mock.patch.object(os, "scandir", counting):
            found = pr_hosts.hosts(self.ledger)
        return calls[0], found

    def test_a_second_ask_at_the_same_commit_lists_no_directory(self) -> None:
        """Prevents one directory listing per mirrored item (29,000) to find the few pull request hosts again."""
        self.commit_pr_file(self.ids[0], 1)
        first, found = self.listings_during()
        self.assertGreater(first, 0)
        self.assertEqual(found, {self.ids[0]})
        again, found = self.listings_during()
        self.assertEqual((again, found), (0, {self.ids[0]}))

    def test_a_pull_request_committed_since_is_found_from_the_commit_diff(self) -> None:
        """Prevents a stale host list: a record committed after the index was stored is named by the diff between the two commits."""
        self.commit_pr_file(self.ids[0], 1)
        self.listings_during()
        self.commit_pr_file(self.ids[1], 2)
        listed, found = self.listings_during()
        self.assertEqual(listed, 0)
        self.assertEqual(found, {self.ids[0], self.ids[1]})

    def test_one_pull_request_is_found_without_loading_the_others(self) -> None:
        """Prevents `pr links N` loading the mirrors of every pull request's item (11,000 on foundlings) to find one number."""
        for number, item in enumerate(self.ids[:3], 1):
            self.commit_pr_file(item, number, f'{{"kind": "pr", "number": {number}, "items": ["{item}"]}}')
        pr_hosts.hosts(self.ledger)  # the index is stored
        loaded: list[str] = []
        original = Ledger.load_mirrors

        def counting(ledger, item_id):  # noqa: ANN001, ANN202
            loaded.append(item_id)
            return original(ledger, item_id)

        with mock.patch.object(Ledger, "load_mirrors", counting):
            found = pr_record.find(self.ledger, 2, None)
        self.assertEqual((found.number, found.host), (2, self.ids[1]))
        self.assertEqual(loaded, [self.ids[1]])


if __name__ == "__main__":
    unittest.main()
