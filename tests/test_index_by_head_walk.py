"""The edge index trusts the ledger's commit, not a stat of every item.

Adversary: `qew show` on 29,770 items made 68,489 stat calls (25 s at 0.25 ms each on a loaded disk) to confirm an index that had not
changed; and the baseline lookup of one mirror loaded the whole snapshot database (6 s).
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import cli, filelock, ledger_index, snapshot_cache


class IndexByHeadWalk(unittest.TestCase):
    vcs = "git"

    def setUp(self) -> None:
        self.world = World(schema="9", ledger_vcs=self.vcs)
        self.addCleanup(self.world.close)
        self.epic = self.world.create("--kind", "epic", "--title", "Epic", "--quote", QUOTE)
        self.base = self.world.create("--title", "Base", "--parent", self.epic, "--quote", QUOTE)
        self.top = self.world.create("--title", "Top", "--parent", self.epic, "--needs", self.base, "--quote", QUOTE)
        previous = os.getcwd()
        os.chdir(self.world.code)
        self.addCleanup(os.chdir, previous)

    def show(self, *arguments: str) -> dict:
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"QEW_ACTOR": "tester", "QEW_NO_FETCH": "1"}), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["show", *arguments, "--json"]), 0)
        return json.loads(out.getvalue().splitlines()[0])

    def stats_during(self, *arguments: str) -> tuple[int, dict]:
        calls = [0]
        original = ledger_index._signature

        def counting(path, directory):  # noqa: ANN001, ANN202
            calls[0] += 1
            return original(path, directory)

        with mock.patch.object(ledger_index, "_signature", counting):
            shown = self.show(*arguments)
        return calls[0], shown

    def test_short_records_on_a_matching_commit_are_cache_misses(self) -> None:
        """A short row must never crash search or change the result of a fresh search."""
        warm = self.world.run("search", "Base")
        self.assertEqual(warm.returncode, 0, warm.stderr)
        self.assertIn(self.base, warm.stdout)
        index = self.world.ledger / ".qew" / "index.json"
        for length in (0, 1, 2):
            with self.subTest(length=length):
                document = json.loads(index.read_text())
                self.assertTrue(document["head"])
                document["records"][self.base] = [0] * length
                index.write_text(json.dumps(document))
                result = self.world.run("search", "Base")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, warm.stdout)
                self.assertGreater(len(json.loads(index.read_text())["records"][self.base]), 2)

    def test_an_unchanged_ledger_is_trusted_without_a_stat_per_item(self) -> None:
        """Prevents two stats per item (68,000 on foundlings) to confirm an index whose commit has not moved."""
        self.show(self.base)  # builds and stores the index
        self.show(self.base)
        stats, shown = self.stats_during(self.base)
        self.assertEqual(stats, 0)
        self.assertEqual([row["id"] for row in shown["blocking"]], [self.top])

    def test_a_commit_made_since_is_seen_and_only_its_items_are_read_again(self) -> None:
        """Prevents a stale index after another process wrote: the diff between the two commits names the items to read again."""
        self.show(self.epic)
        self.show(self.epic)
        child = self.world.create("--title", "Late", "--parent", self.epic, "--needs", self.top, "--quote", QUOTE)
        stats, shown = self.stats_during(self.epic)
        self.assertEqual(stats, 0)
        self.assertIn(child, [row["id"] for row in shown["children"]])
        _, top = self.stats_during(self.top)
        self.assertEqual([row["id"] for row in top["blocking"]], [child])

    def test_a_write_lock_held_all_the_time_does_not_keep_the_index_from_the_commit(self) -> None:
        """Prevents reads under a held write lock (ten agents writing in turn) never trusting the commit: the stored commit stays, reads stay stat-free."""
        self.show(self.epic)
        self.show(self.epic)
        child = self.world.create("--title", "Late", "--parent", self.epic, "--quote", QUOTE)
        with filelock.hold(self.world.ledger / ".qew" / "lock", "test"):
            stats, shown = self.stats_during(self.epic)
            self.assertEqual(stats, 0)
            self.assertIn(child, [row["id"] for row in shown["children"]])
            stored = json.loads((self.world.ledger / ".qew" / "index.json").read_text())["head"]
            self.assertTrue(stored)
            stats, _ = self.stats_during(self.epic)
            self.assertEqual(stats, 0)
        self.assertEqual(json.loads((self.world.ledger / ".qew" / "index.json").read_text())["head"], stored)

    def test_an_index_without_a_commit_gets_one_even_while_the_lock_stays_held(self) -> None:
        """Prevents an index stored by an older version (no commit) staying on the stat path for ever when writers never pause."""
        self.show(self.epic)
        self.show(self.epic)
        index = self.world.ledger / ".qew" / "index.json"
        document = json.loads(index.read_text())
        document["head"] = ""
        index.write_text(json.dumps(document))
        with filelock.hold(self.world.ledger / ".qew" / "lock", "test"):
            stats, _ = self.stats_during(self.epic)
            self.assertGreater(stats, 0)
            self.assertTrue(json.loads(index.read_text())["head"])
            stats, shown = self.stats_during(self.epic)
            self.assertEqual(stats, 0)
            self.assertEqual(sorted(row["id"] for row in shown["children"]), sorted([self.base, self.top]))

    def test_the_stat_scheme_is_still_there_when_asked_for(self) -> None:
        """Prevents the commit key being the only way to see a hand edit: QEW_INDEX_STATS=1 stats every item as before."""
        self.show(self.base)
        with mock.patch.dict(os.environ, {"QEW_INDEX_STATS": "1"}):
            stats, _ = self.stats_during(self.base)
        self.assertGreater(stats, 0)


class IndexByHeadJujutsuWalk(IndexByHeadWalk):
    vcs = "jj"


class UncommittedIndexWalk(unittest.TestCase):
    def test_a_ledger_that_never_commits_is_not_read_through_its_commit(self) -> None:
        """Prevents a stale index when `auto_commit = false`: a claim made since the commit must show as the epic's holder."""
        world = World(schema="9", ledger_vcs="git", replication="\n[replication]\nauto_commit = false\nauto_push = false\n")
        self.addCleanup(world.close)
        epic = world.create("--kind", "epic", "--title", "Epic", "--quote", QUOTE)
        child = world.create("--title", "Child", "--parent", epic, "--quote", QUOTE)
        previous = os.getcwd()
        os.chdir(world.code)
        self.addCleanup(os.chdir, previous)

        def show(item: str) -> dict:
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"QEW_ACTOR": "tester", "QEW_NO_FETCH": "1"}), contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["show", item, "--json"]), 0)
            return json.loads(out.getvalue().splitlines()[0])

        show(epic)
        show(epic)
        started = world.run("start", child)
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertEqual(show(epic)["holders"], ["tester"])


class BaselineLookupWalk(unittest.TestCase):
    def test_reading_one_baseline_does_not_load_the_whole_database(self) -> None:
        """Prevents a mirror's baseline lookup reading every cached item, event and baseline (6 s on 29,000 items)."""
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory)
            (ledger / ".qew").mkdir()
            home = ledger / "baselines" / "ITEM" / "gh"
            home.mkdir(parents=True)
            (home / "stem.json").write_text("{}")
            os.utime(home, (1, 1))  # an old directory: its cached row is trusted
            reads = [0]

            def read(path: Path) -> tuple[str, str] | None:
                reads[0] += 1
                return ("stem", "{}")

            def locate(name: str) -> Path:
                return ledger / "baselines" / name

            first = snapshot_cache.SnapshotCache(ledger)
            first.baseline(locate, "ITEM", "gh", read)
            first.flush_baselines()
            fresh = snapshot_cache.SnapshotCache(ledger)
            with mock.patch.object(snapshot_cache.SnapshotCache, "_load", side_effect=AssertionError("loaded everything")):
                self.assertEqual(fresh.baseline(locate, "ITEM", "gh", read), ("stem", "{}"))
            self.assertEqual(reads[0], 1)


if __name__ == "__main__":
    unittest.main()
