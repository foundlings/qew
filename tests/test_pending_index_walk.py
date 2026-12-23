"""`pending_by_target` (status, push, sync --dry-run) answers from the commit-keyed index and the mirror files of the selected items.

Adversary: `qew status` on 29,770 items spent 79 percent of its time in `pending_by_target`: it built every item, fold and event and
read every mirror file one after the other, to count the few items whose last event the forge had not seen. The answer must stay the
one the full snapshot gives: a stale index must never hide a pending item.
"""

import os
import unittest
from unittest import mock

from tests.fake_forgejo import TOKEN, FakeForgejo
from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import cmd_items, cmd_sync, ledger_check, ledger_config, ledger_store, sync_plan
from qew.ledger_store import Ledger


class PendingIndexWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeForgejo().start()
        self.addCleanup(self.fake.stop)
        mirrors = f'\n[[mirror]]\nforge = "forgejo"\nrepo = "{self.fake.repo_url}"\napi = "{self.fake.api}"\n'
        self.world = World(mirrors, ledger_vcs="git", remote=True, schema="9",
                           replication="\n[replication]\nbackground_sync = false\nauto_forge_sync = false\n")
        self.addCleanup(self.world.close)
        self.ids = [self.world.create("--title", f"Item {n}", "--quote", QUOTE) for n in range(4)]
        synced = self.world.run("sync", "--all", env={"FORGEJO_TOKEN": TOKEN})
        self.assertEqual(synced.returncode, 0, synced.stderr)
        previous = os.getcwd()
        os.chdir(self.world.code)
        self.addCleanup(os.chdir, previous)

    def rows(self) -> dict[str, list[tuple[str, str]]]:
        with mock.patch.dict(os.environ, {"QEW_ACTOR": "tester", "QEW_NO_FETCH": "1", "FORGEJO_TOKEN": TOKEN}):
            config = ledger_config.load(self.world.code)
            ledger = cmd_items.ledger_for(config)
            return cmd_sync.pending_by_target(ledger, cmd_sync.mirrors_with_boards(ledger, config))

    def test_pending_rows_are_the_full_snapshots_and_no_full_snapshot_is_built(self) -> None:
        """Prevents the index changing the answer or the cost: a new event and a new item are pending exactly as the full path says."""
        self.assertEqual(sum(len(rows) for rows in self.rows().values()), 0)
        self.assertEqual(self.world.run("comment", self.ids[1], "--body", "changed").returncode, 0)
        late = self.world.create("--title", "Late", "--quote", QUOTE)
        self.rows()
        self.rows()  # the index is warm
        with mock.patch.dict(os.environ, {"QEW_NO_LAZY": "1"}):
            expected = self.rows()
        builds = [0]
        loads, assemble = ledger_check.load, Ledger._assemble

        def counting_load(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            builds[0] += 1
            return loads(*args, **kwargs)

        def counting_assemble(self, verify):  # noqa: ANN001, ANN202
            builds[0] += 1
            return assemble(self, verify)

        with mock.patch.object(ledger_check, "load", counting_load), mock.patch.object(Ledger, "_assemble", counting_assemble), \
                mock.patch.object(ledger_store, "ADAPT_AFTER", 2):  # reading a few items one by one would adapt to a full build
            seen = self.rows()
        self.assertEqual(seen, expected)
        (rows,) = seen.values()
        self.assertEqual(sorted(rows), sorted([("update", self.ids[1]), ("create", late)]))
        self.assertEqual(builds[0], 0)

    def test_selection_by_the_index_equals_selection_by_the_snapshot(self) -> None:
        """Prevents a different set of items being synced: every select term gives the same ids from the index as from the snapshot."""
        self.assertEqual(self.world.run("start", self.ids[0]).returncode, 0)
        self.assertEqual(self.world.run("set", self.ids[2], "--add-label", "area:stock").returncode, 0)
        with mock.patch.dict(os.environ, {"QEW_ACTOR": "tester", "QEW_NO_FETCH": "1"}):
            ledger = cmd_items.ledger_for(ledger_config.load(self.world.code))
            snapshot = ledger.snapshot()
            edges = snapshot.edges()
            assert edges is not None
            nodes = edges.nodes
            for expression in ("", "kind:issue", "kind:epic", "state:claimed", "state:approved", "label:area:stock", "priority:2",
                               "kind:epic,issue state:approved,claimed", "label:area:stock priority:2"):
                self.assertEqual(sorted(sync_plan.selected_nodes(nodes, expression)), sorted(sync_plan.selected(ledger.snapshot(lazy=False), expression)), expression)


if __name__ == "__main__":
    unittest.main()
