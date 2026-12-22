"""`qew pr link --manifest FILE`: many pull requests' declarations recorded in one ledger commit.

Adversary: a merge gate that declares eight pull requests with eight `pr link` calls, each its own lock, commit and push, so a
fleet of writers queues behind it. Each test names the failure it prevents.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew import replication
from tests.pr_harness import PrWorld


class LinkManifestWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        self.main = self.w.item("Main work")
        self.other = self.w.item("Other work")
        self.third = self.w.item("Third work", claim=False)
        self.assertEqual(self.w.open(self.main, "--related", self.main).code, 0)
        self.assertEqual(self.w.qew("pr", "open", self.other, "--head", "second", "--base", "main", "--related", self.other).code, 0)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def manifest(self, *rows: dict) -> str:
        path = self.directory / "links.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return str(path)

    def links(self, number: str) -> dict:
        run = self.w.qew("pr", "links", number, "--json")
        self.assertEqual(run.code, 0, run)
        return json.loads(run.out)

    def test_several_pull_requests_are_declared_in_one_commit(self) -> None:
        """Prevents N declarations costing N ledger commits (and N lock waits): one call, one commit, both declarations read back."""
        with mock.patch.object(replication, "section", wraps=replication.section) as sessions:  # one write session is one lock, commit and push
            run = self.w.qew("pr", "link", "--manifest", self.manifest({"number": 1, "closes": [self.main], "related": [self.third]},
                                                                        {"number": 2, "remains": [self.other]}))
        self.assertEqual(run.code, 0, run)
        self.assertEqual(sessions.call_count, 1)
        self.assertEqual((self.links("1")["closes"], self.links("1")["related"]), ([self.main], [self.third]))
        self.assertEqual(self.links("2")["remains"], [self.other])

    def test_one_bad_row_writes_nothing(self) -> None:
        """Prevents half a manifest being recorded: a row naming an unknown item refuses the whole file before any write."""
        with mock.patch.object(replication, "section", wraps=replication.section) as sessions:
            run = self.w.qew("pr", "link", "--manifest", self.manifest({"number": 1, "closes": [self.main]}, {"number": 2, "closes": ["zzzzzzzzz"]}))
        self.assertEqual(run.code, 2, run)
        self.assertIn("zzzzzzzzz", run.err)
        self.assertEqual(sessions.call_count, 0)
        self.assertEqual(self.links("1")["closes"], [])

    def test_a_number_and_a_manifest_are_refused_together(self) -> None:
        """Prevents a call that names a pull request twice (the flags and the file) guessing which wins."""
        run = self.w.qew("pr", "link", "1", "--manifest", self.manifest({"number": 1, "closes": [self.main]}))
        self.assertEqual(run.code, 2, run)
        self.assertIn("not both", run.err)


if __name__ == "__main__":
    unittest.main()
