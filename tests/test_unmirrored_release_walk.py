"""Only an uncontested local reservation can be cancelled without a primary issue."""

import json

from tests.test_offline_claim_walk import ENV, OfflineClaimWalk, types


class LocalReleaseWalk(OfflineClaimWalk):
    def test_retry_does_not_republish_or_resurrect_a_released_claim(self) -> None:
        fresh = self.a.create("--title", "Offline note")
        self.fake.requests.clear()
        start = self.a.run("start", fresh, "--offline", env=ENV)
        self.assertEqual(start.returncode, 0, start.stderr)
        args = ("release", fresh, "--reason", "Hand off")
        self.assertEqual(self.a.run(*args, env={**ENV, "QEW_ACTOR": "other"}).returncode, 3)
        for _ in range(2):
            release = self.a.run(*args, env=ENV)
            self.assertEqual(release.returncode, 0, release.stderr)
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(types(self.a, fresh).count("released"), 1)
        self.assertEqual(self.a.run("sync", "--all", env=ENV).returncode, 0)
        self.assertNotIn("claim_confirmed", types(self.a, fresh))
        self.assertFalse(any(f"qew:claim {fresh} " in body for body in self.comments()))
        self.assertEqual(json.loads(self.a.run("show", fresh, "--json").stdout)["state"], "approved")

    def test_later_claim_by_same_owner_never_settles_the_released_period(self) -> None:
        fresh = self.a.create("--title", "Try twice")
        self.assertEqual(self.a.run("start", fresh, "--offline", env=ENV).returncode, 0)
        self.assertEqual(self.a.run("release", fresh, "--reason", "pause", env=ENV).returncode, 0)
        self.assertEqual(self.a.run("start", fresh, "--offline", env=ENV).returncode, 0)
        self.assertEqual(self.a.run("sync", "--all", env=ENV).returncode, 0)
        self.assertEqual(types(self.a, fresh).count("claim_confirmed"), 1)

    def test_confirmed_reservation_still_requires_a_successful_primary_release(self) -> None:
        self.assertEqual(self.a.run("start", self.item, env=ENV).returncode, 0)
        self.fake.down = True
        refused = self.a.run("release", self.item, "--reason", "Hand off", env=ENV)
        self.assertEqual(refused.returncode, 3, refused.stderr)
        self.assertNotIn("released", types(self.a, self.item))

    def test_github_claim_on_a_mirrored_parent_cannot_be_dropped_as_a_private_note(self) -> None:
        from tests.fake_github import FakeGitHub, TOKEN
        from tests.ledger_harness import World

        fake = FakeGitHub().start()
        self.addCleanup(fake.stop)
        env = {"GITHUB_TOKEN": TOKEN, "QEW_NO_GH_TOKEN": "1"}
        slug = "github-" + fake.repo_url.split("//")[1].replace("/", "-").lower()
        config = f'\n[[mirror]]\nforge = "github"\nrepo = "{fake.repo_url}"\napi = "{fake.api}"\nselect = "kind:epic,issue"\nforge_retries = 0\n'
        w = World(config, replication=f'\n[authority]\nprimary = "{slug}"\n[replication]\nauto_forge_sync = false\n')
        self.addCleanup(w.close)
        parent = w.create("--title", "Shared")
        self.assertEqual(w.run("start", parent, "--offline", env=env).returncode, 0)
        self.assertEqual(w.run("release", parent, "--reason", "Give back", env=env).returncode, 0)
        self.assertEqual(fake.requests, [])
        self.assertEqual(w.run("sync", "--all", env=env).returncode, 0)
        child = w.create("--title", "Reservation", "--kind", "task", "--parent", parent)
        self.assertEqual(w.run("start", child, "--offline", env=env).returncode, 0)
        fake.fail_next(503, "/comments")
        result = w.run("release", child, "--reason", "Verify primary", env=env)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn("released", types(w, child))

    def test_reclaiming_the_same_mirrored_issue_settles_only_the_new_period(self) -> None:
        self.assertEqual(self.a.run("start", self.item, "--offline", env=ENV).returncode, 0)
        self.assertEqual(self.a.run("release", self.item, "--reason", "Pause", env=ENV).returncode, 0)
        self.assertEqual(self.a.run("start", self.item, "--offline", env=ENV).returncode, 0)
        latest = sorted(self.a.home("events", self.item).glob("*.json"))[-1].stem
        self.assertEqual(self.a.run("sync", "--all", env=ENV).returncode, 0)
        self.assertEqual([e["ref"] for e in self.a.events(self.item) if e["type"] == "claim_confirmed"], [latest])

    def test_force_and_conflicting_or_settled_claims_still_require_the_primary(self) -> None:
        from qew.ledger_store import Ledger

        fresh = self.a.create("--title", "Contested")
        self.assertEqual(self.a.run("start", fresh, "--offline", env=ENV).returncode, 0)
        args = ("release", fresh, "--reason", "Hand off")
        self.assertEqual(self.a.run(*args, "--force", env=ENV).returncode, 2)
        ledger = Ledger(self.a.ledger)
        ledger.append_event(fresh, "claimed", owner="other", by="other")
        self.assertEqual(self.a.run(*args, env=ENV).returncode, 2)
        self.assertNotIn("released", types(self.a, fresh))
        settled = self.a.create("--title", "Settled")
        self.assertEqual(self.a.run("start", settled, "--offline", env=ENV).returncode, 0)
        claimed = sorted(self.a.home("events", settled).glob("*.json"))[-1].stem
        ledger.append_event(settled, "claim_confirmed", ref=claimed, by="tester")
        self.assertEqual(self.a.run("release", settled, "--reason", "Pause", env=ENV).returncode, 2)
        self.assertNotIn("released", types(self.a, settled))


class FallbackReleaseWalk(OfflineClaimWalk):
    ALLOW = 'offline_claims = "allow"\n'

    def test_automatic_fallback_without_an_issue_is_not_an_explicit_offline_claim(self) -> None:
        fresh = self.a.create("--title", "Automatic fallback")
        self.assertEqual(self.a.run("start", fresh, env=ENV).returncode, 0)
        self.assertTrue(self.a.events(fresh)[-1]["provisional"])
        result = self.a.run("release", fresh, "--reason", "Hand off", env=ENV)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("released", types(self.a, fresh))

    def test_a_lost_reply_to_a_real_claim_post_requires_a_primary_release(self) -> None:
        from tests.fake_github import FakeGitHub, TOKEN
        from tests.ledger_harness import World

        fake = FakeGitHub().start()
        self.addCleanup(fake.stop)
        env = {"GITHUB_TOKEN": TOKEN, "QEW_NO_GH_TOKEN": "1"}
        slug = "github-" + fake.repo_url.split("//")[1].replace("/", "-").lower()
        config = f'\n[[mirror]]\nforge = "github"\nrepo = "{fake.repo_url}"\napi = "{fake.api}"\nforge_retries = 0\n'
        w = World(config, replication=f'\n[authority]\nprimary = "{slug}"\n{self.ALLOW}\n[replication]\nauto_forge_sync = false\n')
        self.addCleanup(w.close)
        item = w.create("--title", "Pending")
        self.assertEqual(w.run("sync", "--all", env=env).returncode, 0)
        fake.fail_next(503, "POST /comments", after=True)
        self.assertEqual(w.run("start", item, env=env).returncode, 0)
        self.assertTrue(w.events(item)[-1]["provisional"])
        self.assertNotIn("unmirrored_primary", w.events(item)[-1])
        self.assertTrue(any(f"qew:claim {item} " in c["body"] for issue in fake.issues.values() for c in issue["discussion"]))
        fake.fail_next(503, "POST /comments")
        self.assertEqual(w.run("release", item, "--reason", "Hand off", env=env).returncode, 3)
        self.assertNotIn("released", types(w, item))
