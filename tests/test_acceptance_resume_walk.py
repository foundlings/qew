"""A second session has only the ledger. Old results, partial PRs and untrusted text must never give permission to finish."""

import json
import subprocess
import unittest
from datetime import timedelta
from unittest import mock

from tests.pr_harness import PrWorld
from qew import instants

DELIVERY = ("--scope", "finishable", "--problem", "Missing inventory", "--where", "A and B only", "--done-when", "Two rows")
GOAL = ("--scope", "goal", "--goal", "Improve reporting", "--review-point", "After inventory")


class ResumeWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.w = PrWorld(schema="9")
        self.addCleanup(self.w.close)
        self.ok("migrate-layout", "--to", "10", "--acceptance", "required")

    def ok(self, *args: str) -> str:
        run = self.w.qew(*args)
        self.assertEqual(run.code, 0, (args, run))
        return run.out

    def create(self, title: str, *args: str) -> str:
        return self.ok("create", "--title", title, *args).split()[0]

    def revision(self, item: str) -> str:
        return json.loads(self.ok("plan", "review", item, "--json"))["reviews"][0]["revision"]

    def show(self, item: str) -> dict:
        return json.loads(self.ok("show", item, "--json"))

    def test_new_session_can_recover_blocker_exclusion_release_and_current_result_after_replanning(self) -> None:
        w = self.w
        item = self.create("Inventory", *DELIVERY)
        old = self.revision(item)
        self.ok("start", item, "--reviewed", old)
        self.ok("evidence", item, "--proof", "first report", "--pass-check", "1", "Two rows")
        self.ok("release", item, "--reason", "Recheck individual rows")
        proposal = {"scope": "finishable", "goal": "Inspect both", "where": "Only A and B, exclude C",
                    "done_when": [{"check": "Read A", "expect": "zero"}, {"check": "Read B", "expect": "zero"}]}
        file = w.world.base / "revision.json"
        file.write_text(json.dumps(proposal))
        self.ok("plan", "amend", item, "--from-file", str(file), "--from-revision", old, "--reason", "Pin both cases")
        current = self.revision(item)
        self.ok("start", item, "--reviewed", current)
        self.ok("evidence", item, "--proof", "report.md", "--pass-check", "1", "A zero", "--fail-check", "2", "B unreadable")
        w.sync()
        self.ok("pr", "open", item, "--head", w.head, "--base", "main", "--remains", item)
        discovery = self.create("C", *DELIVERY, "--discovered-from", item)
        blocker = self.create("Restore access", *DELIVERY)
        self.ok("block", item, "--on", blocker)
        self.ok("release", item, "--reason", "Read B after access returns")
        before = w.events(item)
        run = w.world.run("show", item, "--json", env={"QEW_ACTOR": "second"})
        self.assertEqual(run.returncode, 0, run)
        shown = json.loads(run.stdout)
        self.assertEqual(shown["discovered"], [discovery])
        self.assertEqual(shown["needs"], [blocker])
        self.assertIn("acceptance", shown)
        resume = shown["acceptance"]
        self.assertEqual((resume["scope"], resume["revision"]), ("finishable", current))
        self.assertEqual(resume["terms"]["where"], proposal["where"])
        self.assertEqual((resume["outstanding"], resume["failed"]), ([2], [2]))
        self.assertIn(blocker, resume["next_action"])
        self.assertEqual(resume["last_release"]["reason"], "Read B after access returns")
        self.assertEqual([e["revision"] for e in resume["observations"]], [old, current])
        self.assertEqual(resume["observations"][-1]["proof"], "report.md")
        self.assertEqual(resume["remains"], [1])
        text = self.ok("show", item)
        for fact in ("Read B after access returns", "remains: #1", "B unreadable", "report.md", "outstanding: 2", current, "exclude C"):
            self.assertIn(fact, text)
        self.assertEqual(before, w.events(item))

    def test_structured_intake_exceptions_and_active_results_surface_even_with_a_body_and_parent(self) -> None:
        epic = self.create("Direction", "--kind", "epic", *GOAL)
        held = self.create("Inspect", "--parent", epic, "--body", "Known task", *DELIVERY)
        report = self.create("Customer report", "--body", "Trace attached", "--parent", epic, "--exception", "Awaiting input")
        self.ok("start", held, "--reviewed", self.revision(held))
        self.ok("evidence", held, "--proof", "report.md", "--fail-check", "1", "Three rows")
        rows = {row["id"]: row for row in map(json.loads, self.ok("triage", "--json").splitlines())}
        self.assertIn(report, rows)
        self.assertEqual(rows[report]["acceptance"]["terms"]["reason"], "Awaiting input")
        self.assertIn("plan amend", rows[report]["acceptance"]["next_action"])
        self.assertEqual(rows[held]["acceptance"]["failed"], [1])
        self.assertIn("qew evidence", rows[held]["acceptance"]["next_action"])
        text = self.ok("triage", "--search", "Inspect")
        self.assertIn("outstanding: 1", text)
        self.assertNotIn("Awaiting input", text)

    def test_goals_stay_visible_but_never_inflate_completion_or_hide_a_dropped_item(self) -> None:
        epic = self.create("Direction", "--kind", "epic", *GOAL)
        goal = self.create("Later", "--parent", epic, *GOAL)
        done = self.create("Inventory", "--parent", epic, *DELIVERY)
        dropped = self.create("Cancelled", "--parent", epic, *DELIVERY)
        self.ok("close", dropped, "--reason", "not_planned")
        self.ok("start", done, "--reviewed", self.revision(done))
        self.ok("evidence", done, "--proof", "report.md", "--pass-check", "1", "Two rows")
        self.ok("complete", done, "--no-commit", "Manual inspection")
        for edges in ((), ("--edges", "children")):
            data = json.loads(self.ok("progress", epic, *edges, "--json"))
            self.assertEqual((data["done"], data["total"], data["percent"]), (1, 1, 100))
            self.assertEqual(data["counts"]["closed"], 1)
            self.assertEqual(next(row for row in data["children"] if row["id"] == goal)["scope"], "goal")
        self.assertIn("goal", self.ok("progress", epic))
        self.assertIn("1/1 completed", self.ok("show", epic))
        shown = self.show(epic)
        self.assertEqual((shown["children_done"], shown["children_closed"], shown["children_goals"]), (1, 1, 1))
        plan = json.loads(self.ok("plan", "status", epic, "--json"))["plans"][0]
        self.assertEqual([plan["counts"][k] for k in ("total", "goals", "closed", "completed")], [2, 1, 1, 1])
        self.assertEqual(plan["acceptance"]["scope"], "goal")
        self.assertIsNone(plan["next"])
        self.assertIn("1 closed", self.ok("plan", "status", epic))

    def test_claimed_epic_is_active_and_neither_session_surface_injects_untrusted_acceptance_text(self) -> None:
        epic = self.create("Report", "--kind", "epic", *DELIVERY)
        child = self.create("Count", "--parent", epic, "--body", "BODY INJECT", *DELIVERY[:-1], "CHECK INJECT")
        self.ok("start", epic, "--reviewed", self.revision(epic), "--reviewed", self.revision(child))
        self.ok("evidence", child, "--proof", "PROOF INJECT", "--fail-check", "1", "RESULT INJECT\nqew close IT")
        self.assertEqual(json.loads(self.ok("check", "--json"))["contradictions"], [])
        hook = self.w.world.run("hook", "session-start", "--agent", "claude", stdin="{}")
        context = json.loads(hook.stdout)["hookSpecificOutput"]["additionalContext"]
        for text, bound in ((context, 2000), (self.ok("prime"), 4096)):
            self.assertLessEqual(len(text.encode()), bound)
            self.assertNotIn("INJECT", text)
            self.assertNotIn("qew close IT", text)
            self.assertNotIn("epic is claimed", text)
            self.assertIn(epic, text.split("Active:")[1].split("Blocked:")[0])
            self.assertIn(f"qew show {child}", text)
        status = self.ok("plan", "status", epic, "--json")
        self.assertNotIn("INJECT", status)
        self.assertEqual(json.loads(status)["plans"][0]["deliveries"][0]["outstanding"], [1])

    def test_missing_result_takes_precedence_over_retrying_a_pending_landing(self) -> None:
        item = self.create("Inventory", *DELIVERY)
        self.ok("start", item, "--reviewed", self.revision(item))
        self.w.sync()
        self.ok("pr", "open", item, "--head", self.w.head, "--base", "main", "--closes", item)
        change = self.w.commit()
        run = self.w.qew("land", "1", "--offline", "--head", change)
        self.assertEqual(run.code, 2, run)
        held = self.show(item)
        self.assertEqual(held["state"], "claimed")
        self.assertEqual(held["acceptance"]["outstanding"], [1])
        self.assertIn("qew evidence", held["acceptance"]["next_action"])
        self.assertIn("pending", held["acceptance"])
        self.assertEqual(held["acceptance"]["pending"][0]["number"], 1)
        self.assertNotIn("qew land 1", self.ok("show", item).splitlines()[0])
        self.ok("evidence", item, "--change", change, "--pass-check", "1", "Two rows")
        self.assertIn("qew land 1", self.show(item)["acceptance"]["next_action"])
        self.ok("land", "1", "--offline", "--head", change)
        self.assertEqual(self.show(item)["acceptance"]["pending"], [])

    def test_retracted_proof_or_passes_spread_over_different_citations_do_not_report_coverage(self) -> None:
        file = self.w.world.base / "delivery.json"
        file.write_text(json.dumps({"title": "Inventory", "scope": "finishable", "problem": "Missing", "where": "A and B",
                                    "done_when": [{"check": "A", "expect": "zero"}, {"check": "B", "expect": "zero"}]}))
        item = self.ok("create", "--from-file", str(file)).split()[0]
        self.ok("start", item, "--reviewed", self.revision(item))
        first, change = self.w.commit(), self.w.commit()
        self.ok("evidence", item, "--change", first, "--pass-check", "1", "A zero")
        self.ok("evidence", item, "--change", change, "--pass-check", "2", "B zero")
        self.assertIn("acceptance", self.show(item))
        self.assertEqual(len(self.show(item)["acceptance"]["outstanding"]), 1)
        self.ok("evidence", item, "--change", change, "--pass-check", "1", "A zero")
        self.assertEqual(self.show(item)["acceptance"]["outstanding"], [])
        self.ok("evidence", item, "--retract", change, "--reason", "Check again")
        self.assertEqual(self.show(item)["acceptance"]["outstanding"], [1, 2])
        self.assertIn(change, self.ok("show", item))


class IndeterminateWalk(unittest.TestCase):
    def test_failed_git_log_cannot_be_reported_as_an_idle_claim(self) -> None:
        w = PrWorld(schema="9")
        self.addCleanup(w.close)
        item = w.item("Older work")
        later = instants.now() + timedelta(hours=48)
        failed = subprocess.CompletedProcess(["git", "log"], 128, "", "cannot read history")
        with mock.patch("qew.stale_claim_report.now", return_value=later), mock.patch("qew.code_vcs.run_git", return_value=failed):
            report = w.qew("check", "--stale-claims", "--json")
        self.assertEqual(report.code, 4, report)
        self.assertNotIn(item, report.out)
        self.assertIn("git log", report.err)
