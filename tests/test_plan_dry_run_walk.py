"""Walks of `create --from-file --dry-run`: review a plan without applying it.

Adversary: reviewing a plan by applying it, a dry run that passes what the real run refuses, and a draft
plan whose preview hides that every item will be a draft.
"""

import hashlib
import json
import unittest

from tests.ledger_harness import QUOTE, World
from tests.plan_support import jsonl, snapshot


class PlanDryRunWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()
        self.addCleanup(self.world.close)

    def test_golden_dry_run_lists_the_operations_in_order_and_writes_nothing(self) -> None:
        """The preview must be exact enough to review and must leave the ledger byte-identical."""
        w = self.world
        existing = w.create("--title", "Existing", "--draft")
        text = jsonl(
            {"ref": "e", "kind": "epic", "title": "Epic"},
            {"ref": "a", "kind": "issue", "title": "First", "parent": "@e", "needs": [existing]},
            {"ref": "b", "kind": "issue", "title": "Second", "parent": "@e", "needs": ["@a"]},
        )
        before = snapshot(w)
        result = w.run("create", "--from-file", "-", "--dry-run", "--json", stdin=text)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["plan_sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(
            report["operations"],
            [
                {"op": "create", "ref": "e", "kind": "epic", "title": "Epic", "draft": False},
                {"op": "create", "ref": "a", "kind": "issue", "title": "First", "draft": False},
                {"op": "parent", "ref": "a", "parent": "e"},
                {"op": "need", "ref": "a", "needs": existing},
                {"op": "create", "ref": "b", "kind": "issue", "title": "Second", "draft": False},
                {"op": "parent", "ref": "b", "parent": "e"},
                {"op": "need", "ref": "b", "needs": "a"},
            ],
        )
        self.assertEqual(snapshot(w), before)
        plain = w.run("create", "--from-file", "-", "--dry-run", stdin=text)
        self.assertIn("create a issue 'First'", plain.stdout)
        self.assertNotIn("draft", plain.stdout)
        self.assertIn("need b -> a", plain.stdout)

    def test_explicit_ids_are_reserved_even_after_generated_entries(self) -> None:
        """Automatic letter and counter allocations must survive apply in either input order."""
        w = self.world
        with (w.ledger / "qew-ledger.toml").open("a") as config:
            config.write('id_mode = { issue = "counter" }\n')
        text = jsonl(
            {"kind": "epic", "title": "Named", "id": "A"},
            {"kind": "epic", "title": "Generated", "ref": "auto"},
            {"title": "Discovery", "ref": "discovery", "discovered_from": "@source"},
            {"title": "Source", "ref": "source", "id": "1"},
            {"title": "First task", "kind": "task", "ref": "first"},
            {"title": "Explicit task", "kind": "task", "id": "000000001"},
            {"title": "Last task", "kind": "task", "ref": "last"},
        )
        before = snapshot(w)
        dry = w.run("create", "--from-file", "-", "--dry-run", stdin=text)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(snapshot(w), before)
        result = w.run("create", "--from-file", "-", "--json", stdin=text)
        self.assertEqual(result.returncode, 0, result.stderr)
        created = json.loads(result.stdout)["created"]
        self.assertEqual((created["auto"], created["discovery"]), ("B", "2"))
        self.assertEqual(len(set(created.values())), 7)
        self.assertLess(created["first"], created["last"])
        self.assertIn("discovered-from: 1", w.run("show", "2").stdout)
        self.assertIn("Discovery", w.run("ready").stdout)

    def test_unknown_discovery_ref_is_a_line_error_before_any_write(self) -> None:
        w = self.world
        before = snapshot(w)
        text = jsonl({"title": "Fine"}, {"title": "Last", "discovered_from": "@missing"})
        for extra in (["--dry-run"], []):
            with self.subTest(extra=extra):
                result = w.run("create", "--from-file", "-", *extra, stdin=text)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("line 2: `@missing` names no entry", result.stderr)
                self.assertEqual(snapshot(w), before)

    def test_a_dry_run_shows_whether_each_item_would_be_a_draft(self) -> None:
        """Surprise releases must be visible in the preview: quoted and plain entries go to the queue, `approved: false` and `--draft` make drafts."""
        text = jsonl({"ref": "x", "title": "Quoted", "quote": QUOTE}, {"ref": "y", "title": "Plain"}, {"ref": "z", "title": "Asked", "approved": False})
        released = json.loads(self.world.run("create", "--from-file", "-", "--dry-run", "--json", stdin=text).stdout)
        self.assertEqual([op["draft"] for op in released["operations"]], [False, False, True])
        drafts = json.loads(self.world.run("create", "--from-file", "-", "--dry-run", "--draft", "--json", stdin=text).stdout)
        self.assertEqual([op["draft"] for op in drafts["operations"]], [True, True, True])

    def test_a_dry_run_of_an_invalid_plan_fails_with_the_same_message_as_a_real_run(self) -> None:
        """A dry run that passes what the real run refuses defeats its purpose."""
        text = jsonl({"title": "Fine"}, {"title": "Typo", "need": []})
        dry = self.world.run("create", "--from-file", "-", "--dry-run", stdin=text)
        real = self.world.run("create", "--from-file", "-", stdin=text)
        self.assertEqual((dry.returncode, real.returncode), (2, 2))
        self.assertEqual(dry.stderr, real.stderr)

    def test_a_dry_run_after_a_partial_run_reports_what_it_would_adopt_without_changing_it(self) -> None:
        """The dry run must reflect rerun behaviour so the reviewer knows nothing will be duplicated."""
        w = self.world
        path = w.base / "plan.jsonl"
        path.write_text(jsonl({"ref": "a", "title": "A"}, {"ref": "b", "title": "B"}))
        self.assertEqual(w.run("create", "--from-file", str(path)).returncode, 0)
        before = snapshot(w)
        report = json.loads(w.run("create", "--from-file", str(path), "--dry-run", "--json").stdout)
        self.assertEqual([op["op"] for op in report["operations"]], ["adopt", "adopt"])
        self.assertEqual(snapshot(w), before)


if __name__ == "__main__":
    unittest.main()
