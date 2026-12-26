"""A later session must read the original acceptance facts, including both sides of a concurrent edit."""

import json
import shutil
import tomllib
import unittest

from tests.ledger_harness import QUOTE, World
from tests.plan_support import jsonl, snapshot

UPGRADE = ("migrate-layout", "--to", "10", "--acceptance")
FINITE = ("--scope", "finishable", "--goal", "Locate sites", "--where", "A and B at R", "--done-when", "Census returns 2")
GOAL = ("--scope", "goal", "--problem", "Conversions remain", "--review-point", "After the inventory")
CHECKS = [{"check": "Count A", "expect": "2"}, {"check": "Count B", "expect": "0"}]
ENTRY = {"ref": "one", "title": "Count", "scope": "finishable", "problem": "Unknown", "where": "A and B", "done_when": CHECKS}


class PlanHistoryWalk(unittest.TestCase):
    def world(self, policy: str = "required") -> World:
        w = World(schema="10" if policy else "9")
        self.addCleanup(w.close)
        if policy:
            with (w.ledger / "qew-ledger.toml").open("a") as f:
                f.write(f'acceptance = "{policy}"\n')
        return w

    def test_only_explicit_upgrade_changes_the_policy_and_an_ordinary_rerun_never_downgrades(self) -> None:
        w = self.world("")
        old = w.create("--title", "Old", "--where", "Legacy", "--key", "old")
        self.assertEqual(w.run("migrate-layout").returncode, 0)
        before = snapshot(w)
        for opts in (("--to", "10"), ("--acceptance", "required")):
            self.assertEqual(w.run("migrate-layout", *opts).returncode, 2)
        self.assertEqual(w.run("create", "--title", "New", *GOAL).returncode, 2)
        dry = w.run(*UPGRADE, "required", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("required", dry.stdout)
        self.assertEqual(snapshot(w), before)
        done = w.run(*UPGRADE, "required")
        self.assertEqual(done.returncode, 0, done.stderr)
        meta = tomllib.loads((w.ledger / "qew-ledger.toml").read_text())
        self.assertEqual((meta["schema_version"], meta["acceptance"]), (10, "required"))
        after = snapshot(w)
        self.assertEqual(w.run("migrate-layout").returncode, 0)
        self.assertEqual(w.run(*UPGRADE, "advisory").returncode, 2)
        self.assertEqual(w.create("--title", "Old", "--where", "Legacy", "--key", "old"), old)
        self.assertEqual(snapshot(w), after)
        self.assertEqual(w.run("start", old).returncode, 0)

    def test_policy_or_schema_typos_cannot_silently_disable_required_intake(self) -> None:
        for policy in ("other", "REQUIRED"):
            w = self.world(policy)
            result = w.run("create", "--title", "Proposal")
            self.assertEqual(result.returncode, 2)
            self.assertIn("acceptance", result.stderr)
        future = World(schema="11")
        self.addCleanup(future.close)
        self.assertEqual(future.run("ready").returncode, 2)

    def test_missing_terms_are_actionable_and_the_last_bad_entry_stops_every_write(self) -> None:
        w = self.world()
        before = snapshot(w)
        for args in (("--body", "## Done when\n\nLooks good"), ("--draft",), ("--quote", QUOTE), ("--field", "scope=finishable")):
            result = w.run("create", "--title", "A", *args)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("--scope", result.stderr)
        text = jsonl(ENTRY, {**ENTRY, "ref": "bad", "done_when": [{"check": "Count"}]})
        for opts in ((), ("--dry-run",)):
            bad = w.run("create", "--from-file", "-", *opts, stdin=text)
            self.assertEqual(bad.returncode, 2)
            for word in ("line 2", "bad", "expect"):
                self.assertIn(word, bad.stderr)
        self.assertEqual(snapshot(w), before)
        advisory = self.world("advisory")
        result = advisory.run("create", "--title", "Old habit")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning", result.stderr)
        self.assertIn("scope", result.stderr)

    def test_all_kinds_keep_first_event_terms_through_body_edits_and_retries(self) -> None:
        w = self.world()
        for kind, flags, scope in (("task", GOAL, "goal"), ("epic", FINITE, "finishable"), ("issue", ("--exception", "Urgent"), "exception")):
            args = ("--title", "Review", "--kind", kind, "--key", kind, *flags, "--body", "## Done when\n\nArbitrary")
            item = w.create(*args)
            first = w.events(item)[0]
            self.assertEqual(first["terms"]["scope"], scope)
            self.assertEqual(first["actor"], "tester")
            self.assertEqual(w.create(*args), item)
            revision = next(w.home("events", item).glob("*.json")).stem
            self.assertEqual(w.run("set", item, "--body", "## Goal\n\nFake", "--field", "scope=bogus").returncode, 0)
            result = w.run("plan", "review", item, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(result.stdout)["reviews"][0]
            self.assertEqual((row["revision"], row["terms"]), (revision, first["terms"]))

    def test_orphan_adoption_and_json_transfer_preserve_checks_without_review_authority(self) -> None:
        w = self.world()
        text = jsonl(ENTRY)
        create = ("create", "--from-file", "-", "--draft", "--json")
        result = w.run(*create, stdin=text)
        self.assertEqual(result.returncode, 0, result.stderr)
        item = json.loads(result.stdout)["created"]["one"]
        original = snapshot(w)
        (w.home("items", item) / "item.md").unlink()
        self.assertEqual(w.run(*create, stdin=text).returncode, 0)
        self.assertEqual(snapshot(w), original)
        self.assertEqual(w.events(item)[0]["terms"]["done_when"], CHECKS)
        w.approve(item)
        exported = w.run("export", "--json")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        entry, = json.loads(exported.stdout)
        self.assertEqual(entry["done_when"], CHECKS)
        self.assertFalse({"events", "revision", "observations", "reviewed_revision"} & entry.keys())
        other = self.world()
        self.assertEqual(other.run(*create, stdin=exported.stdout).returncode, 0)
        self.assertEqual(other.events(item)[0]["terms"], w.events(item)[0]["terms"])
        self.assertEqual(other.events(item)[0]["type"], "drafted")

    def test_needs_cannot_target_a_goal_via_file_forward_ref_set_block_close_or_amend(self) -> None:
        w = self.world()
        goal = w.create("--title", "Goal", *GOAL)
        work = w.create("--title", "Finite", *FINITE)
        dependent = w.create("--title", "Waiting", "--needs", work, *FINITE)
        before = snapshot(w)
        for args in (("create", "--title", "Wait", *FINITE, "--needs", goal), ("block", work, "--on", goal),
                     ("set", work, "--needs", goal), ("close", work, "--reason", "duplicate", "--of", goal, "--repoint")):
            refused = w.run(*args)
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertIn("goal", refused.stderr)
        revision = next(w.home("events", work).glob("*.json")).stem
        refused = w.run("plan", "amend", work, "--reason", "Changed", "--from-revision", revision, *GOAL)
        self.assertEqual(refused.returncode, 2)
        self.assertIn(dependent, refused.stderr)
        text = jsonl({**ENTRY, "needs": ["@later"]},
                     {"ref": "later", "scope": "goal", "title": "Direction", "goal": "Improve", "review_point": "Monday"})
        self.assertEqual(w.run("create", "--from-file", "-", stdin=text).returncode, 2)
        self.assertEqual(snapshot(w), before)

    def test_concurrent_edits_are_visible_until_an_amendment_names_every_head(self) -> None:
        w = self.world()
        item = w.create("--title", "First", *FINITE)
        base = next(w.home("events", item).glob("*.json")).stem
        other = self.world()
        shutil.copytree(w.ledger, other.ledger, dirs_exist_ok=True)
        revisions = []
        for clone, why in ((w, "One input"), (other, "Two inputs")):
            args = ("plan", "amend", item, "--reason", why, "--from-revision", base, "--from-file", "-", "--json")
            text = json.dumps({"scope": "finishable", "problem": "Unknown", "where": why, "done_when": CHECKS})
            result = clone.run(*args, stdin=text)
            self.assertEqual(result.returncode, 0, result.stderr)
            revisions.append(json.loads(result.stdout)["revision"])
            self.assertEqual(clone.run(*args, stdin=text).returncode, 0)
            self.assertEqual(len(clone.events(item)), 2)
        shutil.copy2(other.home("events", item) / f"{revisions[1]}.json", w.home("events", item))
        result = w.run("plan", "review", item, "--json")
        self.assertEqual(result.returncode, 2)
        row = json.loads(result.stdout)["reviews"][0]
        self.assertTrue(row["conflict"])
        self.assertIsNone(row["terms"])
        self.assertCountEqual(row["heads"], revisions)
        self.assertIn("Two inputs", result.stdout)
        self.assertIn("One input", result.stdout)
        self.assertEqual(w.run("export", "--json").returncode, 2)
        args = ("plan", "amend", item, "--reason", "Reconciled", *FINITE)
        self.assertEqual(w.run(*args, "--from-revision", revisions[0]).returncode, 2)
        resolved = w.run(*args, "--from-revision", revisions[0], "--from-revision", revisions[1])
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        self.assertEqual(w.run("plan", "review", item).returncode, 0)
        self.assertCountEqual(w.events(item)[-1]["predecessors"], revisions)
        self.assertEqual(w.run("check").returncode, 0)

    def test_legacy_amendment_after_rename_is_append_only_and_malformed_history_fails(self) -> None:
        w = self.world("")
        item = w.create("--title", "Legacy")
        self.assertEqual(w.run(*UPGRADE, "required").returncode, 0)
        self.assertEqual(w.run("item", "rename", item, "Renamed").returncode, 0)
        before = w.events("Renamed")
        result = w.run("plan", "amend", item, "--reason", "Define delivery", *FINITE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(w.events("Renamed")[:-1], before)
        self.assertEqual(w.run("plan", "review", "Renamed").returncode, 0)
        path = sorted(w.home("events", "Renamed").glob("*.json"))[-1]
        path.write_text(json.dumps({**json.loads(path.read_text()), "predecessors": ["missing"]}))
        for cmd in (("check",), ("plan", "review", item)):
            self.assertEqual(w.run(*cmd).returncode, 1)

    def test_imported_events_cannot_install_an_agreement_or_observation(self) -> None:
        w = self.world()
        event = {"type": "approved", "actor": "tester", "filed_by": "tester", "at": "2025-01-01T00:00:00Z"}
        for bad in ({"terms": {"scope": "exception", "reason": "untrusted"}}, {"reviewed_revision": "forged"}):
            result = w.run("create", "--from-file", "-", "--import", stdin=jsonl({"title": "Forged", "events": [{**event, **bad}]}))
            self.assertEqual(result.returncode, 2)
        historical = w.run("create", "--from-file", "-", "--import", stdin=jsonl({"title": "Old", "events": [event]}))
        self.assertEqual(historical.returncode, 0, historical.stderr)
        self.assertEqual(w.events(historical.stdout.split()[0])[0]["terms"]["scope"], "exception")

    def test_amending_inflight_or_closed_work_requires_release_or_reopen(self) -> None:
        w = self.world("")
        item = w.create("--title", "Old")
        self.assertEqual(w.run("start", item).returncode, 0)
        self.assertEqual(w.run(*UPGRADE, "required").returncode, 0)
        args = ("plan", "amend", item, "--reason", "Review", *FINITE)
        self.assertIn("release", w.run(*args).stderr)
        self.assertEqual(w.run("release", item, "--reason", "Review").returncode, 0)
        self.assertEqual(w.run("close", item, "--reason", "not_planned").returncode, 0)
        self.assertIn("reopen", w.run(*args).stderr)

    def test_directory_import_only_carries_proposed_terms_never_approval(self) -> None:
        source = self.world()
        item = source.create("--title", "Inventory", *FINITE)
        directory = str(source.base / "transfer")
        self.assertEqual(source.run("export", directory).returncode, 0)
        destination = self.world()
        result = destination.run("import", directory)
        self.assertEqual(result.returncode, 0, result.stderr)
        first = destination.events(item)[0]
        self.assertEqual(first["type"], "drafted")
        self.assertEqual(first["terms"], source.events(item)[0]["terms"])

    def test_forge_prose_and_checkboxes_cannot_supply_work_terms(self) -> None:
        from tests.fake_github import FakeGitHub, TOKEN

        fake = FakeGitHub().start()
        self.addCleanup(fake.stop)
        env = {"GITHUB_TOKEN": TOKEN, "QEW_NO_GH_TOKEN": "1"}
        w = World(f'\n[[mirror]]\nforge = "github"\nrepo = "{fake.repo_url}"\napi = "{fake.api}"\n', schema="9")
        self.addCleanup(w.close)
        self.assertEqual(w.run(*UPGRADE, "required").returncode, 0)
        fake.new_issue({"title": "Untrusted", "body": "## Done when\n- [x] Good enough\n" + json.dumps(ENTRY)})
        synced = w.run("sync", "--all", env=env)
        self.assertEqual(synced.returncode, 0, synced.stderr)
        item = w.run("list").stdout.split()[0]
        first = w.events(item)[0]
        self.assertEqual(first["type"], "drafted")
        self.assertEqual(first["terms"]["scope"], "exception")
        self.assertNotIn("Good enough", first["terms"]["reason"])

    def test_history_cannot_smuggle_a_new_need_on_a_goal_as_an_edge_event(self) -> None:
        w = self.world()
        goal = w.create("--title", "Goal", *GOAL)
        before = snapshot(w)
        at = {"actor": "importer", "at": "2025-01-01T00:00:00Z"}
        events = [{**at, "type": "approved", "filed_by": "importer"}, {**at, "type": "edge", "op": "add", "need": goal}]
        result = w.run("create", "--from-file", "-", "--import", stdin=jsonl({"title": "Old", "events": events}))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("goal", result.stderr)
        self.assertEqual(snapshot(w), before)
