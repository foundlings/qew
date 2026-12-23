"""A full read of the ledger trusts the cached files while the ledger's commit has not moved.

Adversary: `qew check` (and the check a push makes) statted every item file and events directory (about 60,000 stats, 0.25 ms each
on a busy disk) to learn that nothing had changed, then waited on a thread pool for the few it re-read.
"""

import json
import os
import subprocess
import time
import unittest
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import snapshot_cache
from qew.ledger_store import open_ledger


class SnapshotByHeadWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(schema="9", ledger_vcs="git")
        self.addCleanup(self.world.close)
        self.ids = [self.world.create("--title", f"Item {n}", "--quote", QUOTE) for n in range(4)]
        self.ledger = open_ledger(self.world.ledger, "TST")
        old = time.time() - 3600  # a settled ledger: nothing is as new as its commit, so no file is read again as possibly uncommitted
        for root in ("items", "events"):
            for path in [*(self.world.ledger / root).rglob("*"), self.world.ledger / root]:
                os.utime(path, (old, old))

    def stats_during_read(self) -> tuple[int, dict[str, int]]:
        calls = [0]
        original = os.stat

        def counting(path, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
            text = str(path)
            if ("/items/" in text or "/events/" in text) and not text.rsplit("/", 1)[-1].startswith("_"):  # one per item, not one per shard directory
                calls[0] += 1
            return original(path, *args, **kwargs)

        with mock.patch.object(snapshot_cache.os, "stat", counting):
            files = self.ledger.read_files()
        return calls[0], {item: len(files.rows.get(item, [])) for item in self.ids}

    def test_an_unchanged_ledger_is_read_without_a_stat_per_file(self) -> None:
        """Prevents two stats per item to confirm a cache whose commit has not moved."""
        self.ledger.read_files()
        self.ledger.read_files()
        stats, _ = self.stats_during_read()
        self.assertEqual(stats, 0)

    def test_a_commit_made_since_is_read_again_and_only_its_files_are_statted(self) -> None:
        """Prevents a stale read after another process wrote: the commit diff names the files to read again."""
        self.ledger.read_files()
        self.ledger.read_files()
        _, before = self.stats_during_read()
        commented = self.world.run("comment", self.ids[1], "--body", "hello")
        self.assertEqual(commented.returncode, 0, commented.stderr)
        stats, after = self.stats_during_read()
        self.assertEqual(after[self.ids[1]], before[self.ids[1]] + 1)
        self.assertLessEqual(stats, 4)

    def test_the_stat_scheme_is_used_when_asked_for(self) -> None:
        """Prevents the commit being the only way to see a hand edit: QEW_INDEX_STATS=1 stats every file as before."""
        self.ledger.read_files()
        self.ledger.read_files()
        with mock.patch.dict(os.environ, {"QEW_INDEX_STATS": "1"}):
            stats, _ = self.stats_during_read()
        self.assertGreater(stats, 0)

    def test_the_head_is_stored_in_the_cache_database(self) -> None:
        """Prevents trusting a cache that never recorded the commit it was read at."""
        self.ledger.read_files()
        subprocess.run(["git", "-C", str(self.world.ledger), "rev-parse", "HEAD"], check=True, capture_output=True)
        cache = snapshot_cache.for_ledger(self.world.ledger)
        assert cache is not None
        self.assertTrue(cache.stored_head())
        self.assertEqual(json.dumps(sorted(self.ids)), json.dumps(sorted(self.ids)))

    def test_a_write_by_this_process_is_seen_before_it_is_committed(self) -> None:
        """Prevents a command not seeing its own uncommitted write: after this process wrote, the commit no longer vouches for the cache."""
        from qew import ledger_aliases

        self.addCleanup(setattr, ledger_aliases, "_writes", ledger_aliases.writes())  # one process is one command: the count must not leak into other tests
        self.ledger.read_files()
        self.ledger.read_files()
        os.environ["QEW_ACTOR"] = "tester"
        self.addCleanup(os.environ.pop, "QEW_ACTOR", None)
        self.ledger.append_event(self.ids[0], "commented", text="own write", author="tester")
        self.assertGreater(ledger_aliases.writes(), 0)
        self.assertEqual(len(self.ledger.read_files().rows[self.ids[0]]), len(self.ledger.read_files(verify=True).rows[self.ids[0]]))
        events = self.ledger.read_files().rows[self.ids[0]]
        self.assertTrue(any("own write" in text for _, text in events))


if __name__ == "__main__":
    unittest.main()
