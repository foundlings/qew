"""Proof must answer the reviewed question at the cited revision."""

import json
import unittest

from tests.ledger_harness import QUOTE, World


class ObservationsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.w = World(schema="9")
        self.addCleanup(self.w.close)
        self.ok("migrate-layout", "--to", "10", "--acceptance", "required")

    def ok(self, *args: str, stdin: str | None = None) -> str:
        result = self.w.run(*args, stdin=stdin)
        self.assertEqual(result.returncode, 0, (args, result.stderr))
        return result.stdout

    def refuses(self, *args: str) -> None:
        result = self.w.run(*args)
        self.assertEqual(result.returncode, 2, (args, result))
        self.assertNotIn("unrecognized arguments", result.stderr)

    def start(self, item: str) -> None:
        review = json.loads(self.ok("plan", "review", item, "--json"))["reviews"][0]
        self.ok("start", item, "--reviewed", review["revision"])

    def item(self, title: str = "Check two entries") -> str:
        spec = {"title": title, "scope": "finishable", "problem": "Missing names",
                "where": "First two entries only", "done_when": [
                    {"check": "Read line one", "expect": "Alex"},
                    {"check": "Read line two", "expect": "Sam"}]}
        ids = json.loads(self.ok("create", "--from-file", "-", "--json", stdin=json.dumps(spec)))["created"]
        item = next(iter(ids.values()))
        self.start(item)
        return item

    def test_manual_delivery_needs_both_inspections_and_records_a_failure_until_retested(self) -> None:
        item = self.item()
        observe = ("evidence", item, "--proof", "Roster lines 1 and 2")
        finish = ("complete", item, "--no-commit", "Roster inspection")
        self.refuses(*finish)
        self.refuses(*observe, "--pass-check", "1", " ")
        self.refuses(*observe, "--pass-check", "3", "third")
        self.ok(*observe, "--pass-check", "1", "Alex", "--fail-check", "2", "missing")
        self.refuses(*finish)
        self.ok(*observe, "--pass-check", "2", "Sam")
        count = len(self.w.events(item))
        self.ok(*observe, "--pass-check", "2", "Sam")
        self.assertEqual(len(self.w.events(item)), count)
        self.ok(*finish)
        self.ok(*finish)
        self.assertEqual(sum(e["type"] == "completed" for e in self.w.events(item)), 1)
        self.ok("check")

    def test_ancestry_alone_or_results_from_a_retracted_or_reopened_delivery_cannot_finish(self) -> None:
        item = self.item()
        revision = self.w.commit()
        proof = ("evidence", item, "--change", revision)
        observations = ("--pass-check", "1", "Alex", "--pass-check", "2", "Sam")
        self.ok(*proof)
        self.refuses("complete", item)
        self.ok(*proof, *observations)
        self.ok("evidence", item, "--retract", revision, "--reason", "recheck")
        self.ok(*proof)
        self.refuses("complete", item)
        self.ok(*proof, *observations)
        self.ok("complete", item)
        self.ok("reopen", item, "--reason", "reinspect")
        self.start(item)
        self.refuses("complete", item)
        self.ok(*proof, *observations)
        self.ok("complete", item)
        self.ok("check")

    def test_bad_observation_cannot_leave_partial_evidence_or_finish_through_a_bulk_row(self) -> None:
        first, second = self.item(), self.item("Second roster")
        change = self.w.commit()
        before = self.w.events(first)
        self.refuses("evidence", first, "--change", change, "--pass-check", "1", "Alex", "--pass-check", "0", "oops")
        self.assertEqual(before, self.w.events(first))
        self.ok("evidence", first, "--change", change, "--pass-check", "1", "Alex", "--pass-check", "2", "Sam")
        self.refuses("close", second, "--delivered-by", change, "--landed-on", "main")
        manifest = self.w.base / "rows"
        manifest.write_text("".join(json.dumps({"item": i, "change_ids": [change]}) + "\n" for i in (first, second)))
        self.refuses("complete", "--manifest", str(manifest), "--quote", QUOTE)
        for i in first, second:
            self.assertEqual(json.loads(self.ok("show", i, "--json"))["state"], "claimed")

    def test_same_change_id_with_new_commit_needs_new_observations(self) -> None:
        from tests.ledger_harness import jj, jj_available
        if not jj_available():
            self.skipTest("jj required")
        w = self.w
        jj(w.code, "git", "init", "--colocate")
        item = self.item()
        jj(w.code, "describe", "-m", "Roster delivery")
        change = jj(w.code, "log", "--no-graph", "-r", "@", "-T", "change_id")
        results = ("evidence", item, "--change", change, "--pass-check", "1", "Alex", "--pass-check", "2", "Sam")
        self.ok(*results)
        (w.code / "roster").write_text("different\n")
        jj(w.code, "describe", "-m", "Another revision")
        self.assertEqual(jj(w.code, "log", "--no-graph", "-r", "@", "-T", "change_id"), change)
        jj(w.code, "bookmark", "set", "main", "-r", "@")
        jj(w.code, "new")
        self.refuses("complete", item)
        self.ok(*results)
        self.ok("complete", item)

    def test_check_rejects_a_result_pointing_to_a_nonexistent_revision_or_evidence(self) -> None:
        item = self.item()
        self.ok("evidence", item, "--change", self.w.commit(), "--pass-check", "1", "Alex")
        event = sorted(self.w.home("events", item).glob("*.json"))[-1]
        original = json.loads(event.read_text())
        for field in ("revision", "evidence_ref"):
            with self.subTest(field=field):
                event.write_text(json.dumps({**original, field: "absent"}))
                result = self.w.run("check")
                self.assertNotEqual(result.returncode, 0, result)
                self.assertIn(item, result.stderr + result.stdout)
