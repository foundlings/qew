"""`[replication] deferred_push = true`: a comment, evidence or link returns after its local commit and is uploaded with the rest.

Adversary: ten agents wrote to one ledger checkout, each waiting for the remote lock and its own network push (15 s of a 22 s write), so
every other agent waited minutes for the locks. A claim and a completion keep waiting for the upload (the first push to land decides a
claim); nothing a write returned for may be lost when its process ends; two machines writing at once still merge.
"""

import subprocess
import unittest

from tests.ledger_harness import QUOTE, World  # first: it puts src/ on the path
from qew import filelock

DEFERRED = ("\n[replication]\nauto_forge_sync = false\nbackground_sync = false\nforge_concurrency = 1\n"
            "deferred_push = true\npush_within_s = 3600\npush_warn_s = 3600\n")


def unpushed(world: World) -> int:
    done = subprocess.run(["git", "-C", str(world.ledger), "rev-list", "--count", "origin/main..main"], capture_output=True, text=True, check=True)
    return int(done.stdout.strip())


class DeferredPushWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World(ledger_vcs="git", remote=True, schema="9", replication=DEFERRED)
        self.addCleanup(self.world.close)
        self.item = self.world.create("--title", "Work", "--quote", QUOTE)
        self.pending = self.world.ledger / ".qew" / "push-pending"

    def comment(self, world: World | None = None, text: str = "note") -> None:
        result = (world or self.world).run("comment", self.item, "--body", text)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_comment_returns_after_its_local_commit_and_is_marked_for_upload(self) -> None:
        """Prevents a comment waiting for the remote lock and the network: it is committed here, not yet on the remote, and pending."""
        self.assertEqual(unpushed(self.world), 0)
        self.comment()
        self.assertEqual(unpushed(self.world), 1)
        self.assertTrue(self.pending.exists())

    def test_ledger_push_uploads_everything_pending_in_one_push_and_clears_the_mark(self) -> None:
        """Prevents lost or doubled uploads: three deferred writes become one push, and nothing stays pending."""
        for number in range(3):
            self.comment(text=f"note {number}")
        self.assertEqual(unpushed(self.world), 3)
        pushed = self.world.run("ledger", "push")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual((unpushed(self.world), self.pending.exists()), (0, False))

    def test_a_claim_is_not_deferred_and_carries_the_deferred_writes_along(self) -> None:
        """Prevents a claim returning before the remote has decided it: `start` pushes, and the earlier comment goes up with it."""
        self.comment()
        started = self.world.run("start", self.item)
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertEqual((unpushed(self.world), self.pending.exists()), (0, False))

    def test_the_next_command_uploads_what_a_finished_process_left_when_it_is_due(self) -> None:
        """Prevents loss when the writing process ends: once the window has passed, any later command uploads the pending commits."""
        self.world.code.joinpath(".qew", "config.toml").write_text(
            self.world.code.joinpath(".qew", "config.toml").read_text().replace("push_within_s = 3600", "push_within_s = 0"), encoding="utf-8")
        self.comment()
        self.assertEqual(unpushed(self.world), 1)
        self.assertEqual(self.world.run("list").returncode, 0)
        self.assertEqual((unpushed(self.world), self.pending.exists()), (0, False))

    def test_a_write_that_is_not_yet_due_is_left_pending_by_a_read(self) -> None:
        """Prevents every read pushing: inside the window the commits stay local, so writes in the window go up together."""
        self.comment()
        self.world.run("list")
        self.assertEqual(unpushed(self.world), 1)

    def test_two_machines_writing_still_merge(self) -> None:
        """Prevents a deferred upload overwriting or refusing another machine's work: the upload merges and both comments reach the remote."""
        other = self.world.clone("b", replication=DEFERRED.replace("deferred_push = true", "deferred_push = false"))
        self.addCleanup(other.close)
        self.comment(other, "from the other machine")
        self.comment(text="from this machine")
        pushed = self.world.run("ledger", "push")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        subjects = subprocess.run(["git", "-C", str(self.world.remote), "log", "--format=%s", "main"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(subjects.count("qew: comment"), 2)

    def test_the_upload_does_not_need_the_write_lock(self) -> None:
        """Prevents the upload queueing behind writers: it succeeds while another process holds the write lock."""
        self.comment()
        with filelock.hold(self.world.ledger / ".qew" / "lock", "test"):
            pushed = self.world.run("ledger", "push")
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        self.assertEqual(unpushed(self.world), 0)

    def test_a_pending_upload_is_named_by_status_and_warned_about_when_old(self) -> None:
        """Prevents silent loss of replication: after push_warn_s every command says so, and status names the commits."""
        self.world.code.joinpath(".qew", "config.toml").write_text(
            self.world.code.joinpath(".qew", "config.toml").read_text().replace("push_warn_s = 3600", "push_warn_s = 0"), encoding="utf-8")
        self.comment()
        listed = self.world.run("list")
        self.assertIn("not uploaded", listed.stderr)
        status = self.world.run("status", "--json")
        self.assertIn("qew: comment", status.stdout)

    def test_without_the_setting_a_comment_is_pushed_as_before(self) -> None:
        """Prevents the default changing: with deferred_push off the write returns after the push."""
        plain = World(ledger_vcs="git", remote=True, schema="9", replication=DEFERRED.replace("deferred_push = true", "deferred_push = false"))
        self.addCleanup(plain.close)
        item = plain.create("--title", "Plain", "--quote", QUOTE)
        self.assertEqual(plain.run("comment", item, "--body", "x").returncode, 0)
        self.assertEqual(unpushed(plain), 0)


if __name__ == "__main__":
    unittest.main()
