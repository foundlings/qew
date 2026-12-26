"""PR roles and the last child cannot speak for a reviewed delivery."""

import json
import unittest
from unittest.mock import patch

from tests.pr_harness import PrWorld
from qew.forge import RemotePullRequest
from qew.ledger_store import ledger_for


class AcceptanceLandingWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        self.ok("migrate-layout", "--to", "10", "--acceptance", "required")

    def ok(self, *args: str) -> str:
        result = self.w.qew(*args)
        self.assertEqual(result.code, 0, (args, result))
        return result.out

    def item(self, title: str, *extra: str, goal: bool = False) -> str:
        terms = ("--scope", "goal", "--review-point", "After the first inventory") if goal else (
            "--scope", "finishable", "--where", "Two fixtures only", "--done-when", "Both fixture counts are zero")
        return self.ok("create", "--title", title, "--problem", "Unbounded queue", *terms, *extra).split()[0]

    def start(self, item: str) -> None:
        row = json.loads(self.ok("plan", "review", item, "--json"))["reviews"][0]
        self.ok("start", item, "--reviewed", row["revision"])

    def state(self, item: str) -> str:
        return json.loads(self.ok("show", item, "--json"))["state"]

    def test_finite_epic_needs_its_own_result_and_its_goal_survives_the_last_child(self) -> None:
        goal = self.item("Reduce conversions", "--kind", "epic", goal=True)
        epic = self.item("Count both", "--kind", "epic", "--parent", goal)
        child = self.item("Count the fixtures", "--parent", epic)
        dropped = self.item("Unused fixture", "--parent", epic)
        self.ok("close", dropped, "--reason", "not_planned")
        self.start(child)
        self.ok("evidence", child, "--proof", "report.md", "--pass-check", "1", "A=0 B=0")
        self.ok("complete", child, "--no-commit", "audit")
        self.assertEqual(self.state(epic), "approved")
        self.start(epic)
        self.assertNotEqual(self.w.qew("complete", epic).code, 0)
        self.ok("evidence", epic, "--proof", "table.md", "--pass-check", "1", "Both rows have zero hits")
        self.ok("complete", epic)
        self.assertEqual(self.state(epic), "completed")
        event = next(e for e in self.w.events(epic) if e["type"] == "completed")
        self.assertIn("1 completed, 1 closed", event["absent_reason"])
        self.assertEqual(self.state(goal), "approved")
        self.ok("check")

    def test_preflight_refuses_only_missing_closes_result_then_landing_keeps_remains(self) -> None:
        host, delivery = self.item("More work"), self.item("Ship count")
        context = self.item("Reference", goal=True)
        self.start(host)
        self.start(delivery)
        self.w.sync()
        opened = self.w.open(host, "--remains", host, "--closes", delivery, "--related", context)
        self.assertEqual(opened.code, 0, opened)
        head = self.w.commit()
        self.w.forge.edit_pull(1, head_sha=head, draft=False)
        self.ok("evidence", delivery, "--change", head)
        check = ("pr", "merge", "1", "--check", "--ledger-only")
        denied = self.w.qew(*check)
        self.assertNotEqual(denied.code, 0, denied)
        self.assertIn(delivery, denied.err + denied.out)
        for flags in (("--check",), ()):
            denied = self.w.qew("pr", "merge", "1", *flags)
            self.assertNotEqual(denied.code, 0, denied)
            self.assertIn(delivery, denied.err + denied.out)
        self.assertFalse(self.w.forge.merged)
        self.ok("evidence", delivery, "--change", head, "--pass-check", "1", "Zero in each fixture")
        self.ok(*check)
        self.ok("pr", "merge", "1")
        self.assertEqual(self.state(delivery), "completed")
        self.assertEqual(self.state(host), "claimed")
        self.assertEqual(self.state(context), "approved")
        self.ok("check")

    def pull(self, item: str, number: int = 1, *roles: str) -> str:
        self.w.head = f"branch-{number}"
        opened = self.w.open(item, "--closes", item, *roles)
        self.assertEqual(opened.code, 0, opened)
        head = self.w.commit(f"work {number}")
        self.w.forge.edit_pull(number, head_sha=head, draft=False)
        return head

    def test_unrelated_results_do_not_cover_the_head_even_for_offline_land(self) -> None:
        item = self.item("Count")
        self.start(item)
        self.w.sync()
        head = self.pull(item)
        self.ok("evidence", item, "--change", head)
        self.ok("evidence", item, "--change", self.w.commit("Later"), "--pass-check", "1", "Zero after later fix")
        for args in (("pr", "merge", "1", "--check"), ("land", "1", "--offline", "--head", head)):
            denied = self.w.qew(*args)
            self.assertNotEqual(denied.code, 0, denied)
            self.assertIn(item, denied.err + denied.out)
            self.assertEqual(self.state(item), "claimed", denied)
        self.ok("evidence", item, "--change", head, "--pass-check", "1", "Zero on the actual head")
        self.ok("land", "1", "--offline", "--head", head)
        self.assertEqual(self.state(item), "completed")

    def test_failed_recheck_during_merge_becomes_pending_then_repairs_once(self) -> None:
        item = self.item("Count")
        self.start(item)
        self.w.sync()
        head = self.pull(item)
        self.ok("evidence", item, "--change", head, "--pass-check", "1", "Zero in each fixture")
        observed = next(e for e in self.w.events(item) if e["type"] == "observation")
        merge = self.w.forge.merge_pull_request

        def race(number: int, expected_head_sha: str, bypass_checks: bool = False) -> RemotePullRequest:
            pull = merge(number, expected_head_sha, bypass_checks)
            ledger_for(self.w.config).append_event(
                item, "observation", revision=observed["revision"], evidence_ref=observed["evidence_ref"],
                commits=[head], results=[{"check": 1, "outcome": "fail", "actual": "Second fixture has one"}])
            return pull

        with patch.object(self.w.forge, "merge_pull_request", race):
            merged = self.ok("pr", "merge", "1")
        self.assertIn(item, merged)
        self.assertIn("passing results", merged)
        self.assertIn(item, self.ok("repair-landings", "--dry-run"))
        self.assertNotEqual(self.w.qew("repair-landings").code, 0)
        self.assertEqual(self.state(item), "claimed")
        self.ok("evidence", item, "--change", head, "--pass-check", "1", "Both zero after restoring fixture")
        self.ok("repair-landings")
        self.ok("land", "1")
        self.assertEqual(self.state(item), "completed")
        self.assertEqual(sum(e["type"] == "completed" for e in self.w.events(item)), 1)
        self.ok("check")

    def test_forge_close_cannot_supply_a_passing_observation(self) -> None:
        item = self.item("Report")
        self.start(item)
        head = self.w.commit()
        self.ok("evidence", item, "--change", head)
        ledger_for(self.w.config).append_event(item, "forge_divergence", target="forgejo-git.example-o-r", field="state",
                                              forge="closed", ledger="open", forge_reason="completed", remote_ref="1")
        denied = self.w.qew("accept", item)
        self.assertNotEqual(denied.code, 0, denied)
        self.assertIn("passing results", denied.err)
        self.assertEqual(self.state(item), "claimed")
        self.ok("evidence", item, "--change", head, "--pass-check", "1", "Zero in both")
        self.ok("accept", item)
        self.assertEqual(self.state(item), "completed")
        self.ok("check")

    def test_repair_closes_does_not_turn_reviewed_work_into_a_historical_delivery(self) -> None:
        item = self.item("Report")
        self.w.sync()
        ledger_for(self.w.config).append_event(item, "closed", reason="not_planned", provenance="forge-import")
        with patch.object(self.w.forge, "close_history", return_value=("completed",)):
            self.assertIn("nothing to repair", self.ok("repair-closes", "--dry-run"))
            self.w.qew("repair-closes")
        self.assertEqual(self.state(item), "closed")
        self.ok("check")

    def test_union_requires_a_result_for_the_shared_need_before_merging_either_delivery(self) -> None:
        need, first, second = self.item("Fixture"), self.item("First"), self.item("Second")
        partial, context = self.item("Later"), self.item("Context", goal=True)
        for item in (need, first, second, partial):
            self.start(item)
        for item in (first, second):
            self.ok("set", item, "--needs", need)
        self.w.sync()
        one = self.pull(first, 1, need, "--remains", partial, "--related", context)
        two = self.pull(second, 2)
        self.w.forge.merges_with[2] = [1]
        for item, head in ((first, one), (second, two)):
            self.ok("evidence", item, "--change", head, "--pass-check", "1", "Both zero")
        denied = self.w.qew("pr", "merge", "1", "2")
        self.assertNotEqual(denied.code, 0, denied)
        self.assertIn(need, denied.err + denied.out)
        self.assertFalse(self.w.forge.merged)
        self.ok("evidence", need, "--change", one, "--pass-check", "1", "Both zero")
        self.ok("pr", "merge", "1", "2", "--check", "--ledger-only")
        self.ok("pr", "merge", "1", "2")
        self.assertEqual([self.state(i) for i in (need, first, second, partial, context)],
                         ["completed", "completed", "completed", "claimed", "approved"])
        self.ok("check")

    def test_historical_or_dropped_work_cannot_be_promised_again_by_an_open_pull(self) -> None:
        delivery = self.item("Count")
        context = self.item("Fixture migration")
        self.start(delivery)
        self.start(context)
        self.w.sync()
        self.pull(delivery, 1, context)
        self.ok("close", delivery, "--reason", "not_planned")
        self.ok("complete", context, "--absent", "historical", "--reason", "Imported from the archived project")
        for flags in (("--check", "--ledger-only"), ("--check",), ()):
            denied = self.w.qew("pr", "merge", "1", *flags)
            self.assertNotEqual(denied.code, 0, denied)
            self.assertTrue(any(i in denied.err for i in (delivery, context)), denied)
            self.assertFalse(self.w.forge.merged)
        self.ok("pr", "link", "1", "--related", delivery)
        denied = self.w.qew("pr", "merge", "1")
        self.assertNotEqual(denied.code, 0, denied)
        self.assertIn(context, denied.err)
        self.assertFalse(self.w.forge.merged)
        self.ok("pr", "link", "1", "--related", context)
        self.ok("pr", "merge", "1")
        self.assertEqual(self.state(delivery), "closed")
        self.assertEqual(sum(e["type"] == "completed" for e in self.w.events(context)), 1)
        self.ok("check")
