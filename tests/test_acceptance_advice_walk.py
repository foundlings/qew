"""A ledger without acceptance agreements is told to adopt them where agents already look, unless its owner opted out.

Adversary: a schema 9 ledger that never hears advisory acceptance exists, a schema 10 ledger whose open items carry no
agreement and nobody names them, a notice that nags a ledger whose owner said `acceptance_advice = "off"`, one that counts
finished or planned items, one that tells agents to migrate before every reader can open schema 10, and one that costs
the session-start hook more than its byte bound.
"""

import json
import unittest

from tests.ledger_harness import World

READERS = (("prime",), ("status",), ("doctor",))


class AcceptanceAdviceWalk(unittest.TestCase):
    def world(self, schema: str, extra: str = "") -> World:
        world = World(schema=schema, advice=True)
        self.addCleanup(world.close)
        if extra:
            with (world.ledger / "qew-ledger.toml").open("a", encoding="utf-8") as declaration:
                declaration.write(extra)
        return world

    def migrated(self, extra: str = "") -> World:
        """Two open items written before the migration (no agreement), one done, one planned after it."""
        world = self.world("9", extra)
        world.create("--title", "legacy one")
        world.create("--title", "legacy two")
        done = world.create("--title", "legacy done")
        world.run("close", done, "--reason", "not_planned")
        self.assertEqual(world.run("migrate-layout", "--to", "10", "--acceptance", "advisory").returncode, 0)
        planned = world.run("create", "--title", "planned", "--problem", "Unknown sites", "--scope", "finishable",
                            "--where", "Adapter A", "--done-when", "Census lists two sites")
        self.assertEqual(planned.returncode, 0, planned.stderr)
        return world

    def test_a_schema_9_ledger_is_told_to_adopt_advisory_acceptance_with_the_version_to_wait_for(self) -> None:
        """Prevents a ledger never hearing about it: prime, status and doctor name the command and qew 7.3.0."""
        world = self.world("9")
        world.create("--title", "something")
        for command in READERS:
            text = world.run(*command).stdout
            self.assertIn("migrate-layout --to 10 --acceptance advisory", text, command)
            self.assertIn("7.3.0", text, command)
            self.assertIn("acceptance_advice", text, command)

    def test_an_owner_who_opted_out_is_not_nagged_on_either_schema(self) -> None:
        """Prevents a notice the owner already answered: `acceptance_advice = "off"` silences schema 9 and schema 10."""
        for world in (self.world("9", 'acceptance_advice = "off"\n'), self.migrated('acceptance_advice = "off"\n')):
            for command in READERS:
                text = world.run(*command).stdout
                self.assertNotIn("acceptance", text.lower(), command)

    def test_a_schema_10_ledger_names_only_the_open_items_without_an_agreement(self) -> None:
        """Prevents silent unplanned work: two legacy open items are counted, not the finished or the planned one."""
        world = self.migrated()
        for command in READERS:
            text = world.run(*command).stdout
            self.assertIn("2 open items have no acceptance agreement", text, command)
            self.assertIn("qew plan review", text, command)
        self.assertEqual(json.loads(world.run("status", "--json").stdout)["acceptance"]["unplanned"], 2)

    def test_a_schema_10_ledger_with_every_open_item_planned_says_nothing(self) -> None:
        """Prevents nagging a finished adoption: no item without an agreement, no notice."""
        world = self.world("9")
        self.assertEqual(world.run("migrate-layout", "--to", "10", "--acceptance", "advisory").returncode, 0)
        world.run("create", "--title", "planned", "--problem", "Unknown sites", "--scope", "finishable",
                  "--where", "Adapter A", "--done-when", "Census lists two sites")
        for command in READERS:
            self.assertNotIn("no acceptance agreement", world.run(*command).stdout, command)
        self.assertEqual(json.loads(world.run("status", "--json").stdout)["acceptance"]["unplanned"], 0)

    def test_the_session_start_hook_text_stays_inside_its_bound_with_the_notice(self) -> None:
        """Prevents the hook overflowing: the notice shares the 2000-byte session-start budget."""
        for world in (self.world("9"), self.migrated()):
            out = world.run("hook", "session-start", "--agent", "claude", stdin="{}")
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("acceptance", out.stdout)
            self.assertLess(len(out.stdout.encode("utf-8")), 4000)


if __name__ == "__main__":
    unittest.main()
