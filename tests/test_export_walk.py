"""Walks of `qew export`: Markdown files with fixed headers, and the JSON that `create --from-file` accepts.

Adversary: an export that depends on run order or time, writes outside its directory or over
existing files, or emits JSON that `create --from-file` cannot read back (a child listed
before its parent, a changed field).
"""

import json
import os
import re
import unittest
from unittest.mock import patch

from tests.ledger_harness import World
from tests.spec_loader import load, spec
from qew import cmd_read, cmd_transfer, ledger_config, ledger_ids


def populate(world: World) -> None:
    """The parent Z sorts after its children so file order alone would not be dependency order."""
    load(
        world,
        spec("Z", "Epic Z", kind="epic"),
        spec("A", "Child A", parent="Z", labels=["area:x"], priority=1, body="Line one\n\nLine `two`\n"),
        spec("B", "Task B", kind="task", parent="Z", needs=["A"], body="Body"),
    )


def read(path) -> str:
    return path.read_text(encoding="utf-8")


class ExportWalk(unittest.TestCase):
    def setUp(self) -> None:
        self.world = World()
        self.addCleanup(self.world.close)
        populate(self.world)
        self.out = self.world.base / "out"

    def test_export_writes_the_item_files_and_a_deterministic_events_summary(self) -> None:
        """Item files are the ledger's own files; the summary orders by id and carries no wall clock of its own."""
        w = self.world
        result = w.run("export", str(self.out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"exported 3 items to {self.out}")
        for item_id in ("A", "B", "Z"):
            self.assertEqual(read(self.out / "items" / f"{item_id}" / "item.md"), read(w.home("items", f"{item_id}") / "item.md"))
        summary = json.loads(read(self.out / "events.json"))
        self.assertEqual(list(summary), ["A", "B", "Z"])
        self.assertEqual([event["type"] for event in summary["A"]], ["approved"])
        self.assertEqual(summary["A"][0]["actor"], "tester")
        again = w.base / "again"
        self.assertEqual(w.run("export", str(again)).returncode, 0)
        self.assertEqual(read(again / "events.json"), read(self.out / "events.json"))

    def test_export_refuses_a_used_directory_a_symlink_and_a_hostile_id(self) -> None:
        """Nothing is overwritten, followed through a link, or written outside the target directory."""
        w = self.world
        self.out.mkdir()
        (self.out / "keep.txt").write_text("mine")
        used = w.run("export", str(self.out))
        self.assertEqual(used.returncode, 2, used.stderr)
        self.assertIn("not empty", used.stderr)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["keep.txt"])

        elsewhere = w.base / "elsewhere"
        elsewhere.mkdir()
        link = w.base / "link"
        os.symlink(elsewhere, link)
        linked = w.run("export", str(link))
        self.assertEqual(linked.returncode, 2, linked.stderr)
        self.assertIn("symbolic link", linked.stderr)
        self.assertEqual(list(elsewhere.iterdir()), [])

        (w.home("items", "evil") / "item.md").parent.mkdir(exist_ok=True)
        (w.home("items", "evil") / "item.md").write_text(
            "id: ../../escape\nkind: issue\ntitle: x\ncreated: 2026-01-01T00:00:00Z\n---\n"
        )
        fresh = w.base / "fresh" / "deep"
        hostile = w.run("export", str(fresh))
        self.assertNotEqual(hostile.returncode, 0)
        self.assertIn("not a valid id", hostile.stderr)
        self.assertFalse((w.base / "fresh").exists(), "nothing is created before the ledger reads whole")
        self.assertFalse((w.base / "escape.md").exists())

    def test_export_refuses_a_graph_it_cannot_describe_whole(self) -> None:
        """A dangling need or a cycle would export a file set that imports into a broken ledger."""
        w = self.world
        path = w.home("items", "A") / "item.md"
        original = read(path)
        path.write_text(re.sub(r"(?m)^needs:.*$", "needs: GONE", original))
        for arguments in ([str(self.out)], ["--json"]):
            dangling = w.run("export", *arguments)
            self.assertEqual(dangling.returncode, 1, dangling.stdout)
            self.assertIn("dangling need GONE", dangling.stderr)
        path.write_text(re.sub(r"(?m)^needs:.*$", "needs: B", original))
        cycle = w.run("export", "--json")
        self.assertEqual(cycle.returncode, 1, cycle.stdout)
        self.assertIn("cycle", cycle.stderr)
        self.assertFalse(self.out.exists())

    def test_export_needs_exactly_one_destination(self) -> None:
        """A directory and --json together, or neither, is a usage mistake and not a guess."""
        both = self.world.run("export", str(self.out), "--json")
        self.assertEqual(both.returncode, 2)
        self.assertIn("a directory or --json", both.stderr)
        neither = self.world.run("export")
        self.assertEqual(neither.returncode, 2)
        self.assertIn("a directory or --json", neither.stderr)

    def test_an_epic_that_needs_its_own_child_exports_and_round_trips(self) -> None:
        """Prevents a false 'parent edges form a cycle': parent and need edges pointing opposite ways is a legal graph."""
        w = self.world
        self.assertEqual(w.run("set", "Z", "--needs", "A").returncode, 0)
        exported = w.run("export", "--json")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        target = World()
        self.addCleanup(target.close)
        created = target.run("create", "--from-file", "-", stdin=exported.stdout)
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertEqual(target.run("export", "--json").stdout, exported.stdout)
        self.assertEqual(w.run("export", str(self.out)).returncode, 0)

    def test_a_real_parent_cycle_is_still_refused_in_both_forms(self) -> None:
        """Prevents the false-cycle fix letting a genuine parent loop export into a broken ledger."""
        w = self.world
        path = w.home("items", "Z") / "item.md"
        text = read(path)
        self.assertRegex(text, r"(?m)^parent:")
        path.write_text(re.sub(r"(?m)^parent:.*$", "parent: A", text))
        for arguments in (["--json"], [str(self.out)]):
            refused = w.run("export", *arguments)
            self.assertEqual(refused.returncode, 1, refused.stdout)
            self.assertIn("cycle", refused.stderr)
        self.assertFalse(self.out.exists())


class ExportJsonWalk(unittest.TestCase):
    def test_json_retains_discoveries_without_ordering_them_as_needs(self) -> None:
        source, target = World(), World()
        self.addCleanup(source.close)
        self.addCleanup(target.close)
        load(source, spec("A", discovered_from="Z"), spec("Z"))
        exported = source.run("export", "--json")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        rows = json.loads(exported.stdout)
        self.assertEqual([row["id"] for row in rows], ["A", "Z"])
        self.assertNotIn("discovered_from", rows[1])
        self.assertEqual(rows[0].get("discovered_from"), "Z")
        applied = target.run("create", "--from-file", "-", stdin=exported.stdout)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("discovered-from: Z", target.run("show", "A").stdout)

    def test_independent_items_are_not_sorted_again_after_each_selection(self) -> None:
        w = World()
        self.addCleanup(w.close)
        ids = [str(i) for i in range(1, 1001)]
        load(w, *(spec(i) for i in reversed(ids)))
        snapshot = cmd_read.snapshot_for(ledger_config.load(w.code))
        calls = 0

        def count(item_id: str) -> tuple[int, str]:
            nonlocal calls
            calls += 1
            return ledger_ids.sort_key(item_id)

        with patch.object(cmd_transfer, "sort_key", count):
            rows = cmd_transfer.as_specs(snapshot)
        self.assertEqual([row["id"] for row in rows], ids)
        self.assertLessEqual(calls, 3000)

    def test_export_json_round_trips_through_create_from_file(self) -> None:
        """What export prints, create --from-file accepts, parents first, and the item files come out equal."""
        source, target = World(), World()
        self.addCleanup(source.close)
        self.addCleanup(target.close)
        populate(source)
        exported = source.run("export", "--json")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        items = json.loads(exported.stdout)
        self.assertEqual([item["id"] for item in items], ["Z", "A", "B"])
        self.assertEqual(
            set(items[0]), {"id", "kind", "title", "parent", "needs", "labels", "priority", "created", "body"}
        )
        created = target.run("create", "--from-file", "-", stdin=exported.stdout)
        self.assertEqual(created.returncode, 0, created.stderr)
        for item_id in ("A", "B", "Z"):
            self.assertEqual(read(target.home("items", f"{item_id}") / "item.md"), read(source.home("items", f"{item_id}") / "item.md"))
        self.assertEqual(target.run("export", "--json").stdout, exported.stdout)


if __name__ == "__main__":
    unittest.main()
