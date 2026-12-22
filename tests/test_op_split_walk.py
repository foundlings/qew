"""A jj ledger whose working copy sits on a sibling operation integrates it and carries on.

Adversary: two jj processes on one ledger leave the working copy's operation beside the repo's heads; jj then refuses every command
("seems to be a sibling of the working copy's operation") and the whole fleet exits 3 until someone runs `jj op integrate` by hand.
"""

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from qew.errors import QewError
from qew.ledger_repo import LedgerRepo

SPLIT = ("Internal error: The repo was loaded at operation 5f840e846518, which seems to be a sibling of the working copy's operation "
         "85cda38ea11a\nHint: Run `jj op integrate 85cda38ea11a` to add the working copy's operation to the operation log.\n")


class OpSplitWalk(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "calls"
        self.ledger = self.root / "ledger"
        self.ledger.mkdir()

    def fake_jj(self, stays_split: bool = False) -> None:
        """A `jj` that reports the split until `op integrate` ran (or for ever), logging every call."""
        script = self.bin / "jj"
        message = self.root / "message"
        message.write_text(SPLIT, encoding="utf-8")
        fixed = self.root / "integrated"
        script.write_text(
            "#!/bin/sh\n"
            f"echo \"$@\" >> {self.calls}\n"
            "case \"$*\" in *'op integrate'*) "
            + ("" if stays_split else f": > {fixed}; ") + "exit 0;; esac\n"
            f"if [ ! -e {fixed} ]; then cat {message} >&2; exit 1; fi\n"
            "echo ok\n", encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)

    def run_jj(self) -> str:
        repo = LedgerRepo(self.ledger)
        with mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}"}):
            return repo.run(["jj", "--no-pager", "log"]).stdout.strip()

    def test_a_sibling_operation_is_integrated_and_the_command_retried(self) -> None:
        """Prevents a fleet-wide exit 3: qew runs `jj op integrate` on the working copy's operation named in the error, then the command."""
        self.fake_jj()
        self.assertEqual(self.run_jj(), "ok")
        calls = self.calls.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sum("op integrate 85cda38ea11a" in call for call in calls), 1, calls)
        self.assertEqual(len(calls), 3, calls)  # the failing call, the integrate, the retry

    def test_a_split_that_integrating_does_not_heal_is_named_with_its_repair(self) -> None:
        """Prevents a retry loop or a bare jj error: one integrate, one retry, then a message naming the repair command."""
        self.fake_jj(stays_split=True)
        with self.assertRaises(QewError) as caught:
            self.run_jj()
        self.assertIn("jj op integrate 85cda38ea11a", str(caught.exception))
        self.assertEqual(len(self.calls.read_text(encoding="utf-8").splitlines()), 3)


if __name__ == "__main__":
    unittest.main()
