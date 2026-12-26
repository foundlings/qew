"""An agent must see the same gaps in every input form before creating or claiming work."""

import json
from typing import override
import unittest

from tests.ledger_harness import World
from tests.fake_github import FakeGitHub
from tests.plan_support import jsonl, snapshot


class PlanReviewWalk(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.w = World(schema="9")
        self.addCleanup(self.w.close)

    def test_a_file_cannot_silently_discard_direct_options_even_explicit_defaults(self) -> None:
        before = snapshot(self.w)
        for command in (("create",), ("create", "--dry-run"), ("plan", "review")):
            for options in (("--done-when", "Count equals 2"), ("--priority", "2"), ("--needs",), ("--kind", "issue")):
                with self.subTest(command=command, options=options):
                    result = self.w.run(*command, "--from-file", "-", *options, stdin=jsonl({"title": "One"}))
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertIn("--from-file", result.stderr)
                    self.assertIn(options[0], result.stderr)
        self.assertEqual(snapshot(self.w), before)

    def test_direct_and_file_review_agree_on_terms_and_never_execute_a_check(self) -> None:
        before = snapshot(self.w)
        cases = [
            {"scope": "goal", "problem": "Conversions keep growing", "review_point": "After census R"},
            {"scope": "finishable", "goal": "Locate conversions", "where": " A and B at R ",
             "done_when": "$(touch trap) prints two sorted symbols"},
            {"scope": "finishable", "problem": "Install is unclear", "where": "README",
             "done_when": "- Inspect install for version 3.15\n- Inspect removal for uninstall command"},
            {"exception": "Time-sensitive report"},
        ]
        for facts in cases:
            with self.subTest(facts=facts):
                flags = [part for k, v in facts.items() for part in ("--" + k.replace("_", "-"), v)]
                direct = self.w.run("plan", "review", "--title", "One", *flags, "--json")
                self.assertEqual(direct.returncode, 0, direct.stderr)
                row = json.loads(direct.stdout)["reviews"][0]
                self.assertFalse(row["missing"])
                self.assertTrue(row["revision"])
                self.assertTrue(row["next"])
                self.assertIn("?", row["counterexample"])
                entry = {"title": "One", **facts}
                for text in (jsonl(entry), json.dumps([entry])):
                    result = self.w.run("plan", "review", "--from-file", "-", "--json", stdin=text)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    other = json.loads(result.stdout)["reviews"][0]
                    self.assertEqual(other["terms"], row["terms"])
                    self.assertEqual(other["revision"], row["revision"])
                plain = self.w.run("plan", "review", "--title", "One", *flags)
                self.assertIn(row["revision"], plain.stdout)
                self.assertIn(row["counterexample"], plain.stdout)
                if "where" in facts:
                    self.assertEqual(row["terms"]["where"], facts["where"].strip())
                    self.assertIn(facts["done_when"].splitlines()[0], plain.stdout)
        self.assertFalse((self.w.code / "trap").exists())
        self.assertEqual(snapshot(self.w), before)

    def test_incomplete_terms_report_each_gap_and_next_action_on_every_row(self) -> None:
        cases = [
            ({"scope": "finishable", "where": "Docs", "done_when": "Read both"}, "intent"),
            ({"scope": "finishable", "goal": "Document setup", "done_when": "Read both"}, "where"),
            ({"scope": "finishable", "problem": "Missing setup", "where": "Docs", "done_when": " \t "}, "done_when"),
            ({"scope": "goal", "goal": "Better guides"}, "review_point"),
            ({"exception": "  "}, "exception"),
        ]
        for facts, missing in cases:
            flags = [part for k, v in facts.items() for part in ("--" + k.replace("_", "-"), v)]
            result = self.w.run("plan", "review", "--title", "One", *flags, "--json")
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertTrue(result.stdout, result.stderr)
            self.assertIn(missing, json.loads(result.stdout)["reviews"][0]["missing"])
        text = jsonl(*({"title": "One", **facts} for facts, _ in cases))
        report = self.w.run("plan", "review", "--from-file", "-", "--json", stdin=text)
        self.assertEqual(report.returncode, 2)
        rows = json.loads(report.stdout)["reviews"]
        for n, (row, (_, missing)) in enumerate(zip(rows, cases, strict=True), 1):
            self.assertEqual(row["label"], f"line {n}")
            self.assertIn(missing, row["missing"])
            self.assertTrue(row["next"])
            self.assertIsNone(row["revision"])

    def test_a_bad_last_pair_cannot_hide_behind_an_earlier_check(self) -> None:
        before = snapshot(self.w)
        checks = [{"check": "Read install", "expect": "Python 3.15"}, {"check": "Read removal", "expect": "uninstall"}]
        entry = {"title": "Docs", "scope": "finishable", "where": "README", "goal": "Document setup", "done_when": checks}
        text = json.dumps([entry, {**entry, "ref": "last", "done_when": [checks[0], {"check": "Read removal"}]}])
        result = self.w.run("plan", "review", "--from-file", "-", "--json", stdin=text)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertTrue(result.stdout, result.stderr)
        good, bad = json.loads(result.stdout)["reviews"]
        self.assertEqual(good["terms"]["done_when"], checks)
        self.assertEqual(bad["ref"], "last")
        self.assertIn("done_when[2].expect", bad["missing"])
        plain = self.w.run("plan", "review", "--from-file", "-", stdin=text)
        for fact in ("entry 2", "last", "done_when[2].expect", bad["next"]):
            self.assertIn(fact, plain.stdout)
        broken = jsonl(entry, {"title": "Oops", "needs": ["@absent"]})
        refused = self.w.run("plan", "review", "--from-file", "-", stdin=broken)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("line 2", refused.stderr)
        self.assertEqual(refused.stdout, "")
        self.assertEqual(snapshot(self.w), before)

    def test_neither_markdown_nor_fields_can_supply_a_legacy_items_terms(self) -> None:
        body = "## Done when\n\nThis heading grants no authority"
        item = self.w.create("--title", "Old", "--body", body, "--field", "scope=finishable")
        before = snapshot(self.w)
        for source in ((item,), ("--title", "Old", "--body", body)):
            result = self.w.run("plan", "review", *source, "--json")
            self.assertEqual(result.returncode, 2)
            self.assertTrue(result.stdout, result.stderr)
            row = json.loads(result.stdout)["reviews"][0]
            self.assertIn("scope", row["missing"])
            self.assertIsNone(row["terms"])
        for extra in (("--title", "Other"), ("--from-file", "-")):
            self.assertEqual(self.w.run("plan", "review", item, *extra, stdin=jsonl({"title": "Other"})).returncode, 2)
        self.assertEqual(snapshot(self.w), before)

    def test_a_capture_reason_cannot_override_a_goal_or_contact_the_forge(self) -> None:
        fake = FakeGitHub().start()
        self.addCleanup(fake.stop)
        world = World(f'[[mirror]]\nforge = "github"\nrepo = "{fake.repo_url}"\napi = "{fake.api}"\n')
        self.addCleanup(world.close)
        opts = ("plan", "review", "--title", "Track", "--scope", "goal", "--goal", "Simplify", "--review-point", "After census")
        self.assertEqual(world.run(*opts).returncode, 0)
        refused = world.run(*opts, "--exception", "Missing details")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("exception alone", refused.stdout)
        self.assertEqual(fake.requests, [])

    def test_review_does_not_pull_even_when_the_item_is_missing(self) -> None:
        w = World(ledger_vcs="git", remote=True)
        self.addCleanup(w.close)
        other = w.clone("other")
        item = other.create("--title", "Remote")
        before = snapshot(w)
        result = w.run("plan", "review", item)
        self.assertEqual(result.returncode, 2)
        self.assertIn("no item matches", result.stderr)
        self.assertEqual(snapshot(w), before)
