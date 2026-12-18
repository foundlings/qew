"""A watchman that no longer sees file changes must not make every ledger write wait a minute.

Seen live: a watchman daemon that had run for weeks stopped observing its own cookie files ("syncToNow: timed out waiting for cookie file
to be observed"), so every jj snapshot of an fsmonitor ledger waited its full 60 s sync timeout, twice per write (the commit and the sweep
of strays), under the ledger lock. Six agents queued minutes behind each other; `watchman shutdown-server` brought a snapshot from 60 s to 1 s.
Adversary: a write that stalls on a dead watcher, a fallback that hides the cause, and a probe that costs every write a watchman call.
The watchman here is a script: the walks control what it answers.
"""

import shutil
import stat
import subprocess
import unittest

from tests.ledger_harness import World

SCRIPT = """#!/bin/sh
if [ "$1" = "-j" ]; then
  request=$(cat)
  echo "probe $request" >> "$WATCHMAN_LOG"
  if [ -n "$WATCHMAN_STALLED" ] && [ ! -f "$WATCHMAN_FIXED" ]; then
    echo '{"version": "t", "error": "std::__1::system_error: syncToNow: timed out waiting for cookie file to be observed by watcher within 2000 milliseconds"}'
  else
    echo '{"version": "t", "clock": "c:1:2:3:4"}'
  fi
  exit 0
fi
echo "$@" >> "$WATCHMAN_LOG"
[ "$1" = "shutdown-server" ] && : > "$WATCHMAN_FIXED"
echo '{"version": "t", "watch": "p"}'
"""


class WatchmanStalledWalk(unittest.TestCase):
    def jj_world(self) -> tuple[World, dict[str, str]]:
        world = World(ledger_vcs="jj", schema="8", replication="\n[replication]\nauto_forge_sync = false\nforge_concurrency = 1\n")
        self.addCleanup(world.close)
        directory = world.base / "pathdir"
        directory.mkdir()
        for name in ("jj", "git"):
            (directory / name).symlink_to(shutil.which(name) or name)
        script = directory / "watchman"
        script.write_text(SCRIPT)
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        subprocess.run(["jj", "--ignore-working-copy", "config", "set", "--repo", "fsmonitor.backend", "watchman"], cwd=world.ledger, check=True,
                       capture_output=True)
        self.log = world.base / "watchman.log"
        return world, {"PATH": str(directory), "WATCHMAN_LOG": str(self.log), "WATCHMAN_STALLED": "1", "WATCHMAN_FIXED": str(world.base / "restarted")}

    def probes(self) -> list[str]:
        return [line for line in self.log.read_text().splitlines() if line.startswith("probe")] if self.log.exists() else []

    def test_a_write_snapshots_without_a_watchman_that_does_not_answer(self) -> None:
        """Prevents a 60 s wait per jj snapshot on a dead watcher: the write succeeds, commits, and says why it skipped watchman."""
        world, env = self.jj_world()
        made = world.run("create", "--title", "written while watchman is stalled", env=env)
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.assertIn("watchman", made.stderr)
        self.assertIn("qew doctor", made.stderr)
        listed = world.run("list", env=env)
        self.assertIn("written while watchman is stalled", listed.stdout)
        committed = subprocess.run(["jj", "--ignore-working-copy", "--no-pager", "log", "--no-graph", "-r", "main", "-T", "description"], cwd=world.ledger,
                                   capture_output=True, text=True, check=False).stdout
        self.assertIn("qew: ", committed)

    def test_the_verdict_is_kept_so_a_write_probes_watchman_once_not_each_time(self) -> None:
        """Prevents a watchman call (and a 2 s wait on a stalled one) on every write of a busy fleet."""
        world, env = self.jj_world()
        for title in ("one", "two", "three"):
            self.assertEqual(world.run("create", "--title", title, env=env).returncode, 0)
        self.assertEqual(len(self.probes()), 1, self.probes())

    def test_doctor_names_a_watchman_that_does_not_answer_and_fix_restarts_it(self) -> None:
        """Prevents a stalled watcher passing as `ok: watchman is enabled`: the report names it and --fix restarts the daemon."""
        world, env = self.jj_world()
        report = world.run("doctor", env=env)
        self.assertIn("not observing", report.stdout)
        self.assertIn("qew doctor --fix", report.stdout)
        self.assertNotIn("ok: watchman is enabled", report.stdout)
        fixed = world.run("doctor", "--fix", env=env)
        self.assertEqual(fixed.returncode, 0, fixed.stdout + fixed.stderr)
        self.assertIn("shutdown-server", self.log.read_text().splitlines())
        self.assertIn("restarted watchman", fixed.stdout)

    def test_a_healthy_watchman_adds_nothing(self) -> None:
        """Prevents noise on a healthy ledger: doctor stays one line."""
        world, env = self.jj_world()
        env.pop("WATCHMAN_STALLED")
        report = world.run("doctor", env=env)
        self.assertEqual(report.stdout.strip(), "ok: watchman is enabled")


if __name__ == "__main__":
    unittest.main()
