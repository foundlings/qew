"""`qew repair-closes`: restore items an older pull closed as not planned although the forge closed them as completed."""

import argparse

from qew import pr_links, close_repair, cmd_sync, evidence_backfill, evidence_resolve, forge_registry, ledger_check, ledger_config, replication
from qew.ledger_store import ledger_for
from qew.errors import QewError


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    repair = commands.add_parser("repair-closes", help="restore items a pull wrongly closed as not planned; the forge's first close decides")
    repair.add_argument("--dry-run", action="store_true", help="list the items that would be restored and write nothing")
    landings = commands.add_parser("repair-landings", help="list, and land again, the merged pull requests whose closes items are still open (schema 9)")
    landings.add_argument("--dry-run", action="store_true", help="list the pending items with their pull requests and write nothing")
    rebuild = commands.add_parser("repair-evidence", help="rebuild the missing evidence header of completed items from their events")
    rebuild.add_argument("--dry-run", action="store_true", help="say how many headers would be rebuilt and write nothing")
    mirrors = commands.add_parser("repair-mirrors", help="list, and with --remove --reason remove, the mirrors and baselines that belong to no item")
    mirrors.add_argument("items", nargs="*", metavar="ITEM", help="only these ids (each must be one the listing shows)")
    mirrors.add_argument("--remove", action="store_true", help="remove what the listing shows (without it nothing is written)")
    mirrors.add_argument("--reason", help="why they are removed; kept in the ledger commit message (needed with --remove)")


def repair_evidence(config: ledger_config.Config, dry_run: bool) -> str:
    """Fill the header of completed items that lack one: ids their events cite that did not visibly fail to land, else the
    typed absence; the same rule as the schema 4 migration."""
    ledger = ledger_for(config)
    filled = evidence_backfill.plan(ledger.snapshot(), evidence_resolve.resolver(config))
    if not filled:
        return "nothing to repair"
    if not dry_run:
        evidence_backfill.apply(ledger, filled)
    return f"{'would repair' if dry_run else 'repaired'} {len(filled)} evidence header(s): {evidence_backfill.summary(filled)}"


def repair_landings(config: ledger_config.Config, dry_run: bool) -> str:
    """Every merged pull request that left a `closes` item open: listed with why, and (without `--dry-run`) landed again."""
    from qew import cmd_land, pr_audit  # cmd_land loads the pull request modules

    ledger = ledger_for(config)
    pr_links.require_schema(ledger)
    rows = pr_audit.unlanded(ledger.snapshot())
    if not rows:
        return "nothing to repair"
    lines = [f"pr #{row.number}: {row.item} ({row.state}): {row.why or 'nothing records why'}" for row in rows]
    if dry_run:
        return "\n".join(lines)
    still: list[str] = []
    for number in sorted({row.number for row in rows}):
        try:
            result = cmd_land.land(config, number, None)
        except QewError as error:
            still.append(f"pr #{number}: not landed: {error}")
            continue
        lines += result.lines
        if result.failures or result.held or result.open:
            still.append(f"pr #{number}: items are still open (see above)")
    lines += still
    if still:
        raise QewError("\n".join([*lines]), 2)
    return "\n".join(lines)


def repair_mirrors(config: ledger_config.Config, wanted: list[str], remove: bool, reason: str | None) -> str:
    """The mirror directories whose item does not exist: listed, and with `remove` taken away (mirror, baselines and local state).
    A live item's mirror is never in the list."""
    ledger = ledger_for(config)
    strays = ledger_check.stray_mirror_ids(ledger, ledger.snapshot().items)
    if wanted:
        unknown = [name for name in wanted if name not in strays]
        if unknown:
            raise QewError(f"not an orphaned mirror: {' '.join(unknown)}; run `qew repair-mirrors` to list them", 2)
        strays = [name for name in strays if name in wanted]
    if not strays:
        return "nothing to repair"
    targets = {name: sorted(path.stem for path in ledger.home(ledger.mirrors_dir, name).glob("*.json")) for name in strays}
    lines = [f"{name}: {' '.join(found) or 'no mirror file'}" for name, found in targets.items()]
    if not remove:
        return "\n".join([*lines, "remove them with `qew repair-mirrors --remove --reason TEXT [ITEM...]`"])
    replication.commit_note = f"repair-mirrors: {reason}"
    for name, found in targets.items():
        for target in found:
            ledger.remove_mirror(name, target)
    return "\n".join([f"removed {line}" for line in lines])


def run(arguments: argparse.Namespace) -> bool:
    if arguments.command == "repair-mirrors":
        if arguments.remove and not (arguments.reason or "").strip():
            raise QewError("--remove needs --reason TEXT: say why these mirrors belong to no item", 2)
        if arguments.reason and not arguments.remove:
            raise QewError("--reason belongs to --remove", 2)
        print(repair_mirrors(ledger_config.load(), arguments.items, arguments.remove, arguments.reason))
        return True
    if arguments.command == "repair-landings":
        print(repair_landings(ledger_config.load(), arguments.dry_run))
        return True
    if arguments.command == "repair-evidence":
        print(repair_evidence(ledger_config.load(), arguments.dry_run))
        return True
    if arguments.command != "repair-closes":
        return False
    config = ledger_config.load()
    repaired = close_repair.repair(config, ledger_for(config), forge_registry.build, arguments.dry_run)
    if not repaired:
        print("nothing to repair")
        return True
    verb = "would restore" if arguments.dry_run else "restored"
    for found in repaired:
        print(f"{verb} {found.item_id} (#{found.number}) as completed")
    if not arguments.dry_run:
        print(cmd_sync.sync_command(config, None, [found.item_id for found in repaired], False))
    return True
