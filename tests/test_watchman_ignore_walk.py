"""Watchman is told to ignore `.qew/`, the cache directory qew writes on every read.

Adversary: `snapshot.db` and `forge-calls.log` change all the time inside the watched tree, so every jj snapshot waited for the
watcher to settle on them; the only changed files in a 65,000-file ledger were those two.
"""

import json
import unittest

from tests.ledger_harness import World  # first: it puts src/ on the path
from qew import fsmonitor


class WatchmanIgnoreWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(ledger_vcs="git")
        self.addCleanup(self.world.close)
        self.config = self.world.ledger / ".watchmanconfig"

    def test_the_cache_directory_is_ignored_and_the_file_is_kept_out_of_the_ledger(self) -> None:
        """Prevents the cache directory being watched, and the config file being committed as ledger content."""
        self.assertTrue(fsmonitor.ignore_cache(self.world.ledger))
        self.assertEqual(json.loads(self.config.read_text())["ignore_dirs"], [".qew"])
        self.assertIn(".watchmanconfig", (self.world.ledger / ".git" / "info" / "exclude").read_text().split())
        self.assertFalse(fsmonitor.ignore_cache(self.world.ledger))  # again: nothing to change

    def test_an_existing_config_keeps_its_other_settings(self) -> None:
        """Prevents overwriting a user's watchman settings: `.qew` is added to their ignore list, the rest stays."""
        self.config.write_text(json.dumps({"ignore_dirs": ["build"], "settle": 20}))
        self.assertTrue(fsmonitor.ignore_cache(self.world.ledger))
        written = json.loads(self.config.read_text())
        self.assertEqual((written["ignore_dirs"], written["settle"]), (["build", ".qew"], 20))

    def test_a_config_that_is_not_json_is_left_alone(self) -> None:
        """Prevents destroying a file qew cannot read: it is reported as unchanged, never rewritten."""
        self.config.write_text("not json")
        self.assertFalse(fsmonitor.ignore_cache(self.world.ledger))
        self.assertEqual(self.config.read_text(), "not json")


if __name__ == "__main__":
    unittest.main()
