"""Independent GETs may overlap. Only the ordered consumer changes the ledger."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import unittest
from unittest.mock import patch

from tests.fake_github import TOKEN, FakeGitHub
from tests.ledger_harness import World
from qew import cmd_sync, ledger_config

ENV = {"GITHUB_TOKEN": TOKEN, "QEW_NO_GH_TOKEN": "1", "QEW_RATE_RETRIES": "0"}


class TargetedReadsWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeGitHub().start()
        self.addCleanup(self.fake.stop)
        self.mirror = f'\n[[mirror]]\nforge = "github"\nrepo = "{self.fake.repo_url}"\napi = "{self.fake.api}"\nforge_retries = 0\n'
        replication = "\n[replication]\nauto_forge_sync = false\nauto_push = false\nforge_concurrency = 8\n"
        self.world = World(self.mirror, replication=replication, schema="9")
        self.addCleanup(self.world.close)
        plan = [{"title": f"Count {n}"} for n in range(12)]
        created = self.world.run("create", "--from-file", "-", "--json", stdin=json.dumps(plan))
        self.assertEqual(created.returncode, 0, created.stderr)
        self.ids = sorted(json.loads(created.stdout)["created"].values())
        result = self.world.run("sync", "--all", env=ENV)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.fake.max_inflight = 0
        self.fake.requests.clear()
        self.fake.delay = 0.03
        self.scope = [arg for item in self.ids for arg in ("--item", item)]

    def reads(self) -> list[str]:
        return [path for method, path, _ in self.fake.requests if method == "GET" and re.search(r"/issues/\d+$", path)]

    def test_scoped_reads_overlap_without_duplicate_gets_or_extra_writers(self) -> None:
        result = self.world.run("sync", *self.scope, env=ENV)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.reads()), len(self.ids))
        self.assertEqual(len(set(self.reads())), len(self.ids))
        self.assertGreater(self.fake.max_inflight, 1)
        self.assertLessEqual(self.fake.max_inflight, 4)
        self.assertTrue(all(method == "GET" for method, _, _ in self.fake.requests))
        self.assertEqual(self.world.run("check").returncode, 0)

    def test_first_wave_rate_limit_prevents_further_scheduling(self) -> None:
        self.fake.fail_next(429, "/issues/", count=12, headers={"Retry-After": "60"})
        result = self.world.run("sync", *self.scope, env=ENV)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("retry after 60s", result.stdout + result.stderr)
        self.assertLessEqual(len(self.reads()), 4)

    def test_a_missing_issue_does_not_hide_a_later_edit(self) -> None:
        self.fake.fail_next(404, "/issues/")
        for issue in self.fake.issues.values():
            issue["title"] = "Revised " + issue["title"]
        result = self.world.run("sync", *self.scope, env=ENV)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.reads()), len(self.ids))
        self.assertEqual(self.world.run("list").stdout.count("Revised"), len(self.ids) - 1)

    def test_single_item_has_no_thread_pool(self) -> None:
        config = ledger_config.load(self.world.code)
        with patch.dict(os.environ, {**ENV, "QEW_ACTOR": "tester"}), patch.object(
            ThreadPoolExecutor, "__init__", side_effect=AssertionError("unexpected thread pool")
        ):
            cmd_sync.sync_command(config, None, self.ids[0], False)
        self.assertEqual(len(self.reads()), 1)

    def test_failed_wave_cannot_push_an_unseen_edit_or_start_another_wave(self) -> None:
        self.fake.fail_next(503, "/issues/")
        self.assertEqual(self.world.run("set", self.ids[0], "--title", "local change").returncode, 0)
        result = self.world.run("sync", *self.scope, env=ENV)
        self.assertEqual(result.returncode, 1)
        self.assertIn("pull failed", result.stdout)
        self.assertLessEqual(len(self.reads()), 4)
        self.assertTrue(all(method == "GET" for method, _, _ in self.fake.requests))

    def test_apply_order_and_ledger_state_match_serial_after_remote_edits(self) -> None:
        serial = World(self.mirror, schema="9")
        self.addCleanup(serial.close)
        shutil.copytree(self.world.ledger, serial.ledger, dirs_exist_ok=True)
        for issue in self.fake.issues.values():
            issue["title"] = "Revised " + issue["title"]

        def apply(world: World) -> tuple[list[tuple[str, str]], str, int]:
            self.fake.requests.clear()
            result = world.run("sync", *self.scope, env=ENV)
            self.assertEqual(result.returncode, 0, result.stderr)
            changes: list[tuple[str, str, str]] = []
            for item in self.ids:
                for path in world.home("events", item).glob("*.json"):
                    event: object = json.loads(path.read_text())
                    if isinstance(event, dict) and event.get("type") == "field":
                        changes.append((path.stem, item, event["new"]))
            changes.sort()
            self.assertEqual([item for _, item, _ in changes], self.ids)
            state = world.run("list", "--json")
            self.assertEqual(state.returncode, 0, state.stderr)
            self.assertEqual(state.stdout.count("Revised"), len(self.ids))
            return [(item, title) for _, item, title in changes], state.stdout, len(self.fake.requests)

        self.assertEqual(apply(serial), apply(self.world))
