"""`qew hook session-start` gives up on a slow ledger read and still answers.

Adversary: on 29,770 items the summary took 56 to 68 s; the agents cut a hook off after 10 s and showed "Hook failed" at every start,
with no context at all.
"""

import json
import os
import subprocess
import sys
import time
import unittest

from tests.ledger_harness import PROJECT_ROOT, World

SLOW = """
import sys, time
from qew import cmd_hook, cli
cmd_hook._prime = lambda cwd: time.sleep(60)
sys.exit(cli.main(["hook", "session-start", "--agent", "codex"]))
"""


class HookBudgetWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()
        self.addCleanup(self.world.close)

    def test_a_summary_that_outlasts_the_budget_is_replaced_by_one_line_and_exit_zero(self) -> None:
        """Prevents the agent's own timeout killing the hook: after the budget the hook answers with a short text and exits 0 at once."""
        payload = json.dumps({"cwd": str(self.world.code)})
        started = time.monotonic()
        result = subprocess.run([sys.executable, "-c", SLOW], input=payload, cwd=self.world.code, capture_output=True, text=True, check=False, timeout=30,
                                env={**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src"), "QEW_ACTOR": "tester", "QEW_HOOK_BUDGET_S": "0.5"})
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("skipped", context)
        self.assertIn("qew status", context)


if __name__ == "__main__":
    unittest.main()
