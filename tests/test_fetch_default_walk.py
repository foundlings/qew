"""A read fetches the ledger remote at most every 60 s by default: at 10 s a fleet of slow reads (20 to 60 s each) paid the 3.8 s fetch on every one."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from qew.ledger_config import Replication, _replication


class FetchDefaultWalk(unittest.TestCase):
    def test_default_interval_is_one_minute(self) -> None:
        """Failure prevented: a ledger without [replication] fetches on nearly every read."""
        self.assertEqual(Replication().fetch_interval_s, 60.0)
        self.assertEqual(_replication({}).fetch_interval_s, 60.0)

    def test_configured_interval_still_wins(self) -> None:
        """Failure prevented: the new default overriding a ledger's own setting."""
        self.assertEqual(_replication({"fetch_interval_s": 3}).fetch_interval_s, 3)


if __name__ == "__main__":
    unittest.main()
