"""Walks of adopting an existing pull request (`qew pr open` over a head that already has one) and `qew pr close`.

Adversary: a crash between the forge accepting a pull request and the ledger recording it leaves an orphan that
re-opening can never fix; adopting must not take over a stranger's pull request; closing must not touch a
finished one or one the caller does not own, and must not report closed when the forge stayed open.
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew import pr_body, pr_links
from qew.forge import PullRequestSpec
from qew.mirror_types import MirrorRecord
from tests.pr_harness import PrWorld


class AdoptWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.w = PrWorld()
        self.addCleanup(self.w.close)

    def record(self, item: str) -> MirrorRecord:
        return next(m for m in self.w.ledger.load_mirrors(item) if m["kind"] == "pr")

    def orphan(self, item: str, head: str = "feature", draft: bool = True, marker_item: str = "") -> int:
        """A pull request qew opened on the forge whose ledger record never got written."""
        issue = next(m for m in self.w.ledger.load_mirrors(item) if m["kind"] == "issue")
        body = pr_body.build_body(marker_item or item, issue["number"], "work", None, None, "")
        return self.w.forge.open_pull_request(PullRequestSpec(head, "main", "Work", body, draft, "tester")).number

    def test_reopening_a_head_adopts_its_orphan_instead_of_opening_a_second_pull_request(self) -> None:
        """Prevents an orphan blocking its head for good: the open is recorded against the pull request that exists."""
        item = self.w.item("Parse headers")
        number = self.orphan(item)
        run = self.w.open(item)
        self.assertEqual(run.code, 0, run)
        self.assertIn(f"pr #{number}", run.out)
        self.assertIn("adopted", run.out)
        self.assertEqual(len(self.w.forge.pulls), 1)
        self.assertEqual(self.w.forge.count("open_pr"), 1)
        self.assertEqual(len(self.w.mirror_files(item)), 1)
        record = self.record(item)
        self.assertEqual((record["number"], record["draft"], record["state"], record["items"], record["opener"]), (number, True, "open", [item], "tester"))
        self.assertEqual(self.w.qew("pr", "ready", str(number)).code, 0)

    def test_a_pull_request_that_is_not_this_items_is_never_adopted(self) -> None:
        """Prevents taking over a stranger's pull request (no marker) or another item's on the same head."""
        item = self.w.item("Mine")
        other = self.w.item("Theirs")
        stranger = self.w.forge.open_pull_request(PullRequestSpec("feature", "main", "Not qew", "plain text", True, "x")).number
        run = self.w.open(item)
        self.assertEqual(run.code, 2, run)
        self.assertIn(f"#{stranger}", run.err)
        self.assertIn("no qew marker", run.err)
        self.w.forge.close_pull_request(stranger)
        self.orphan(other)
        run = self.w.open(item)
        self.assertEqual(run.code, 2, run)
        self.assertIn(other, run.err)
        self.assertEqual((self.w.mirror_files(item), self.w.forge.count("open_pr")), ([], 2))

    def test_a_closed_pull_request_on_the_head_does_not_block_a_fresh_open(self) -> None:
        """Prevents adopting a finished pull request."""
        item = self.w.item()
        number = self.orphan(item)
        self.w.forge.close_pull_request(number)
        run = self.w.open(item)
        self.assertEqual(run.code, 0, run)
        self.assertEqual(len(self.w.forge.pulls), 2)
        self.assertNotIn("adopted", run.out)


class LockedOpenWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.w = PrWorld()
        self.addCleanup(self.w.close)

    def test_an_open_that_cannot_get_the_ledger_lock_creates_no_pull_request(self) -> None:
        """Prevents an orphan: the forge pull request is created only once the write lock is held, so a lock timeout leaves nothing behind."""
        from qew import filelock

        item = self.w.item("Parse headers")
        with filelock.hold(self.w.world.ledger / ".qew" / "lock", verb="evidence", who="tester", wait_s=0, what="the ledger"):
            run = self.w.open(item, env={"QEW_LOCK_WAIT_S": "0.3"})
        self.assertEqual(run.code, 3, run)
        self.assertIn("QEW_LOCK_WAIT_S", run.err)
        self.assertEqual((self.w.forge.count("open_pr"), len(self.w.forge.pulls), self.w.mirror_files(item)), (0, 0, []))
        self.assertEqual(self.w.open(item).code, 0)

    def test_no_item_open_that_cannot_get_the_lock_creates_no_pull_request(self) -> None:
        """Prevents the same orphan for a pull request that relates to no item."""
        from qew import filelock

        self.w.close()
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        with filelock.hold(self.w.world.ledger / ".qew" / "lock", verb="evidence", who="tester", wait_s=0, what="the ledger"):
            run = self.w.qew("pr", "open", "--no-item", "tooling only", "--title", "Tool", "--head", self.w.head, "--base", "main",
                             env={"QEW_LOCK_WAIT_S": "0.3"})
        self.assertEqual(run.code, 3, run)
        self.assertEqual(self.w.forge.count("open_pr"), 0)

    def test_adopt_legacy_names_a_marked_unrecorded_pull_request_of_this_item(self) -> None:
        """Prevents a pull request with this item's marker but no record being neither adoptable nor readyable."""
        item = self.w.item("Parse headers")
        issue = next(m for m in self.w.ledger.load_mirrors(item) if m["kind"] == "issue")
        body = pr_body.build_body(item, issue["number"], "work", None, None, "")
        number = self.w.forge.open_pull_request(PullRequestSpec("feature", "main", "Work", body, True, "tester")).number
        run = self.w.open(item, "--adopt-legacy", str(number), "--reason", "marked but never recorded")
        self.assertEqual(run.code, 0, run)
        self.assertIn("adopted", run.out)
        self.assertEqual((len(self.w.forge.pulls), self.w.forge.count("open_pr")), (1, 1))
        self.assertEqual(self.w.qew("pr", "ready", str(number)).code, 0)

    def test_no_item_open_adopts_the_named_legacy_pull_request_without_reopening_it(self) -> None:
        """Prevents a hostless legacy PR from being duplicated instead of getting a ledger declaration."""
        self.w.close()
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        legacy = self.w.forge.open_pull_request(PullRequestSpec("feature", "main", "Legacy", "legacy body", True, "tester"))

        run = self.w.qew("pr", "open", "--no-item", "tooling only", "--title", "Tooling", "--head", "feature", "--base", "main",
                         "--adopt-legacy", str(legacy.number), "--reason", "the owner assigned this existing PR")

        self.assertEqual(run.code, 0, run)
        self.assertIn(f"pr #{legacy.number}", run.out)
        self.assertIn("adopted", run.out)
        self.assertEqual((len(self.w.forge.pulls), self.w.forge.count("open_pr")), (1, 1))
        records = pr_links.hostless(self.w.ledger)
        self.assertEqual(len(records), 1)
        _, record = records[0]
        self.assertEqual((record["number"], record["head"], record["state"], record["draft"]), (legacy.number, "feature", "open", True))
        self.assertEqual(self.w.forge.read_pull_request(legacy.number).body, "legacy body")

    def test_no_item_adoption_refuses_a_legacy_pull_request_on_another_head(self) -> None:
        """Prevents an explicit legacy number from attaching the wrong branch to a no-item record."""
        self.w.close()
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        legacy = self.w.forge.open_pull_request(PullRequestSpec("other-feature", "main", "Legacy", "legacy body", True, "tester"))

        run = self.w.qew("pr", "open", "--no-item", "tooling only", "--title", "Tooling", "--head", "feature", "--base", "main",
                         "--adopt-legacy", str(legacy.number), "--reason", "the owner assigned this existing PR")

        self.assertEqual(run.code, 2, run)
        self.assertIn("head feature", run.err)
        self.assertEqual((len(self.w.forge.pulls), self.w.forge.count("open_pr"), pr_links.hostless(self.w.ledger)), (1, 1, []))

    def test_no_item_adoption_accepts_the_qew_links_projection(self) -> None:
        """Prevents the no-item links block from being mistaken for an item marker."""
        self.w.close()
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        body = "No ledger item: tooling only.\n\n<!-- qew:links v1 -->\n### Ledger items\n- no item: tooling only\n<!-- /qew:links -->\n"
        legacy = self.w.forge.open_pull_request(PullRequestSpec("feature", "main", "Legacy", body, True, "tester"))

        run = self.w.qew("pr", "open", "--no-item", "tooling only", "--title", "Tooling", "--head", "feature", "--base", "main",
                         "--adopt-legacy", str(legacy.number), "--reason", "the owner assigned this existing PR")

        self.assertEqual(run.code, 0, run)
        self.assertEqual(len(self.w.forge.pulls), 1)

    def test_no_item_adoption_replaces_the_body_when_explicitly_supplied(self) -> None:
        """Prevents a supplied no-item description from being ignored when adopting a legacy PR."""
        self.w.close()
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        legacy = self.w.forge.open_pull_request(PullRequestSpec("feature", "main", "Legacy", "legacy body", True, "tester"))

        run = self.w.qew("pr", "open", "--no-item", "tooling only", "--title", "Tooling", "--head", "feature", "--base", "main",
                         "--what", "Updated description", "--adopt-legacy", str(legacy.number), "--reason", "the owner assigned this existing PR")

        self.assertEqual(run.code, 0, run)
        self.assertIn(f"pr #{legacy.number}", run.out)
        self.assertEqual(self.w.forge.count("open_pr"), 1)
        self.assertIn("Updated description", self.w.forge.read_pull_request(legacy.number).body)

    def test_no_item_adoption_refuses_a_closed_legacy_pull_request(self) -> None:
        """Prevents a closed PR from receiving a new open ledger declaration."""
        self.w.close()
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        legacy = self.w.forge.open_pull_request(PullRequestSpec("feature", "main", "Legacy", "legacy body", True, "tester"))
        self.w.forge.close_pull_request(legacy.number)

        run = self.w.qew("pr", "open", "--no-item", "tooling only", "--title", "Tooling", "--head", "feature", "--base", "main",
                         "--adopt-legacy", str(legacy.number), "--reason", "the owner assigned this existing PR")

        self.assertEqual(run.code, 2, run)
        self.assertIn("not an open", run.err)
        self.assertEqual(pr_links.hostless(self.w.ledger), [])

    def test_no_item_adoption_refuses_a_pull_request_already_recorded_in_the_ledger(self) -> None:
        """Prevents a second no-item declaration for an already adopted PR."""
        self.w.close()
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        legacy = self.w.forge.open_pull_request(PullRequestSpec("feature", "main", "Legacy", "legacy body", True, "tester"))
        args = ("pr", "open", "--no-item", "tooling only", "--title", "Tooling", "--head", "feature", "--base", "main",
                "--adopt-legacy", str(legacy.number), "--reason", "the owner assigned this existing PR")

        self.assertEqual(self.w.qew(*args).code, 0)
        run = self.w.qew(*args)

        self.assertEqual(run.code, 2, run)
        self.assertIn("already recorded", run.err)
        self.assertEqual((len(self.w.forge.pulls), len(pr_links.hostless(self.w.ledger))), (1, 1))


class CloseWalk(unittest.TestCase):
    def record(self, item: str) -> MirrorRecord:
        return next(m for m in self.w.ledger.load_mirrors(item) if m["kind"] == "pr")

    def setUp(self) -> None:
        self.w = PrWorld()
        self.addCleanup(self.w.close)
        self.item = self.w.item()
        self.assertEqual(self.w.open(self.item).code, 0)

    def test_close_closes_the_forge_pull_request_and_records_it_in_the_ledger(self) -> None:
        """Prevents a pull request that stays open on the forge or looks open in the ledger after a close."""
        run = self.w.qew("pr", "close", "1")
        self.assertEqual((run.code, run.out.strip()), (0, "pr #1 closed"))
        self.assertEqual(self.w.forge.pulls[1].state, "closed")
        record = self.record(self.item)
        self.assertEqual(record["state"], "closed")
        self.assertEqual(json.loads(self.w.qew("pr", "close", "1", "--json").out), {"number": 1, "closed": True, "changed": False, "schema_version": 1})
        self.assertEqual(self.w.forge.count("close_pr"), 1)

    def test_a_merged_pull_request_cannot_be_closed(self) -> None:
        """Prevents rewriting a merged pull request's record as closed."""
        self.w.forge.edit_pull(1, state="merged")
        run = self.w.qew("pr", "close", "1")
        self.assertEqual(run.code, 2, run)
        self.assertEqual(self.w.forge.count("close_pr"), 0)

    def test_nobody_but_the_owner_closes_a_pull_request(self) -> None:
        """Prevents closing a teammate's pull request by accident."""
        run = self.w.qew("pr", "close", "1", actor="other")
        self.assertEqual(run.code, 3, run)
        self.assertEqual(self.w.forge.pulls[1].state, "open")

    def test_a_forge_that_stays_open_after_the_close_is_an_indeterminate_failure(self) -> None:
        """Prevents false success when the forge ignored the change."""
        self.w.forge.close_ignored = True
        run = self.w.qew("pr", "close", "1")
        self.assertEqual(run.code, 4, run)
        self.assertIn("still open", run.err)
        record = self.record(self.item)
        self.assertEqual(record["state"], "open")


if __name__ == "__main__":
    unittest.main()
