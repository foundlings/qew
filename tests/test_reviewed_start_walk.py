"""No stale, open-ended or unreviewed delivery can escape through a second claim path."""

import json
import unittest

from tests.pr_harness import PrWorld

BOUNDED = ("--scope", "finishable", "--problem", "Missing count", "--where", "Adapter A only", "--done-when", "Count is zero")
GOAL = ("--scope", "goal", "--goal", "Fewer conversions", "--review-point", "After the first audit")


class ReviewedStartWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        self.legacy = self.make("Earlier")
        self.ok("migrate-layout", "--to", "10", "--acceptance", "required")

    def ok(self, *args: str) -> str:
        result = self.w.qew(*args)
        self.assertEqual(result.code, 0, (args, result))
        return result.out

    def make(self, name: str, *args: str) -> str:
        return self.ok("create", "--title", name, *args).split()[0]

    def review(self, item: str) -> str:
        return json.loads(self.ok("plan", "review", item, "--json"))["reviews"][0]["revision"]

    def test_ready_board_prime_and_direct_claim_agree_on_what_is_executable(self) -> None:
        later = self.make("Direction", *GOAL)
        idea = self.make("Capture", "--exception", "Need a reproducer")
        finite = self.make("Census", *BOUNDED)
        self.ok("set", self.legacy, "--add-label", "needs:approval")
        board = json.loads(self.ok("board", "--json"))
        offered = [card["id"] for group in board["groups"] if group["name"] == "Ready" for card in group["cards"]]
        self.assertEqual(offered, [finite])
        for command in (("ready",), ("list", "--work-state", "ready"), ("prime",)):
            text = self.ok(*command)
            self.assertIn(finite, text)
            for item in (later, idea, self.legacy):
                self.assertNotIn(item, text)
        for item in (later, idea, finite):
            for flags in ((), ("--offline",)):
                refused = self.w.qew("start", item, *flags)
                self.assertEqual(refused.code, 2, refused)
                self.assertNotIn("claimed", [e["type"] for e in self.w.events(item)])
        self.ok("start", self.legacy)
        revision = self.review(finite)
        receipt = json.loads(self.ok("start", finite, "--reviewed", revision, "--offline", "--json"))
        self.assertEqual(receipt["reviewed"], revision)
        self.assertEqual(self.w.events(finite)[-1]["reviewed"], revision)
        self.assertEqual(self.w.qew("start", finite, "--take-over", "--reason", "handoff", actor="second").code, 2)
        self.assertEqual(json.loads(self.ok("show", finite, "--json"))["owner"], "tester")

    def test_amendment_invalidates_a_start_receipt_before_pr_creation_and_batch_writes(self) -> None:
        item = self.make("Census", *BOUNDED)
        old = self.review(item)
        self.ok("plan", "amend", item, "--from-revision", old, "--reason", "new input", *BOUNDED[:-1], "Count is one")
        new = self.review(item)
        self.assertNotEqual(new, old)
        self.w.sync()
        for revision in ([], ["--reviewed", old]):
            denied = self.w.open(item, "--closes", item, *revision)
            self.assertEqual(denied.code, 2, denied)
            self.assertFalse(self.w.forge.pulls)
        manifest = self.w.world.base / "claims.jsonl"
        manifest.write_text(json.dumps({"op": "start", "item": self.legacy}) + "\n" +
                            json.dumps({"op": "start", "item": item, "reviewed": old}) + "\n")
        self.assertEqual(self.w.qew("batch", "--manifest", str(manifest)).code, 2)
        self.assertNotIn("claimed", [e["type"] for e in self.w.events(self.legacy)])
        manifest.write_text(json.dumps({"op": "start", "item": item, "reviewed": new}) + "\n")
        self.ok("batch", "--manifest", str(manifest))
        self.assertEqual(self.w.events(item)[-1]["reviewed"], new)
        self.ok("release", item, "--reason", "handoff")
        self.assertEqual(self.w.open(item, "--closes", item, "--reviewed", new).code, 0)
        self.assertEqual(self.w.events(item)[-1]["reviewed"], new)

    def test_epic_claim_validates_the_entire_set_and_records_each_revision(self) -> None:
        epic = self.make("Review", "--kind", "epic", *BOUNDED)
        child = self.make("Inspect", "--parent", epic, *BOUNDED)
        start = ("start", epic, "--reviewed", self.review(epic))
        self.assertEqual(self.w.qew(*start).code, 2)
        for item in (epic, child):
            self.assertNotIn("claimed", [e["type"] for e in self.w.events(item)])
        self.ok(*start, "--reviewed", self.review(child))
        for item in (epic, child):
            self.assertEqual(self.w.events(item)[-1]["reviewed"], self.review(item))

    def test_staging_a_prerequisite_cannot_waive_review(self) -> None:
        self.ok("start", self.legacy)
        self.ok("evidence", self.legacy, "--change", self.w.commit())
        item = self.make("Blocked", "--needs", self.legacy, *BOUNDED)
        args = ("start", item, "--needs-on", "main")
        denied = self.w.qew(*args)
        self.assertEqual(denied.code, 2, denied)
        self.ok(*args, "--reviewed", self.review(item))

    def test_batch_epic_requires_every_revision_before_any_claim(self) -> None:
        epic = self.make("Bounded inventory", "--kind", "epic", *BOUNDED)
        child = self.make("Count", "--parent", epic, *BOUNDED)
        manifest = self.w.world.base / "batch"
        revisions = [self.review(epic), self.review(child)]
        manifest.write_text(json.dumps({"op": "start", "item": epic, "reviewed": revisions}))
        self.ok("batch", "--manifest", str(manifest))
        self.assertEqual(self.w.events(child)[-1]["reviewed"], revisions[1])
