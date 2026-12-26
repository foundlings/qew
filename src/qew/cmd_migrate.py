"""`qew migrate-ids --to base35-time` (new ids, old ones kept as aliases) and `qew migrate-layout` (move to the latest schema)."""

import argparse
import os
import re
from pathlib import Path

from qew import evidence_backfill, evidence_resolve, id_migration, ledger_check, ledger_config, ledger_layout, ledger_repo, ledger_store
from qew.cmd_items import ledger_for
from qew.errors import QewError
from qew.ledger_aliases import ITEM_FILE
from qew.ledger_store import Ledger, actor


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    migrate = commands.add_parser("migrate-ids", help="rewrite letter, counter and imported ids to base35-time ids; old ids stay as aliases")
    migrate.add_argument("--to", required=True, choices=["base35-time"], help="the id mode to migrate to (only base35-time)")
    migrate.add_argument("--dry-run", action="store_true", help="list the items that would be migrated and write nothing")
    layout = commands.add_parser("migrate-layout", help="move to schema 9 by default, or opt in to the acceptance pilot")
    layout.add_argument("--to", type=int, choices=[ledger_config.ACCEPTANCE_SCHEMA], help="explicit pilot schema, requires --acceptance")
    layout.add_argument("--acceptance", choices=("advisory", "required"), help="planning policy for --to 10")
    layout.add_argument("--dry-run", action="store_true", help="report what would change and write nothing")
    layout.add_argument("--no-check", action="store_true", help="skip the structural `qew check` of the migrated ledger (minutes on a large one; the move only renames)")


_VERSION_LINE = re.compile(r"^(schema_version\s*=\s*)\d+", re.M)


def _old_item_files(ledger: Ledger) -> list[Path]:
    """The item files of an older layout: `items/<ID>.md` directly in the items directory."""
    if not ledger.items_dir.is_dir():
        return []
    return sorted(p for p in ledger.items_dir.iterdir() if p.is_file() and p.suffix == ".md" and not p.name.startswith("."))


SHARDED_ROOTS = ("items", "events", "mirrors", "baselines")


def _flat_dirs(ledger: Ledger) -> int:
    """How many item directories still sit directly under items, events, mirrors and baselines (not in a shard)."""
    return sum(len(ledger_layout.flat_children(ledger.path / kind)) for kind in SHARDED_ROOTS)


def _shard(ledger: Ledger) -> int:
    """Move every item directory of `items`, `events`, `mirrors` and `baselines` under its shard (`ledger_layout`).

    A shard directory starts with an underscore and an id never does, so a shard can never be an item directory (even on a
    case-insensitive disk), and a half-moved ledger is unambiguous: the flat directories are what is left, and a second run moves
    them. Each moved file is journaled as it goes, so a failure, here or in the commit, moves every one back and removes the
    shards it emptied."""
    count = 0
    for kind in SHARDED_ROOTS:
        root = ledger.path / kind
        for directory in ledger_layout.flat_children(root):
            target = ledger_layout.home(root, directory.name, True)
            target.parent.mkdir(exist_ok=True)
            if target.exists():
                raise QewError(f"{kind}/{directory.name} and {kind}/{target.parent.name}/{directory.name} both exist; settle it by hand, then migrate", 1)
            os.replace(directory, target)
            for path in sorted(target.rglob("*")):
                if path.is_file():
                    ledger_store.moved(directory / path.relative_to(target), path)
            count += 1
    return count


def migrate_layout(config: ledger_config.Config, dry_run: bool, no_check: bool = False, *,
                   to: int | None = None, acceptance: ledger_config.Acceptance | None = None) -> str:
    """Move the ledger straight to the latest layout: each items/<ID>.md becomes items/<ID>/item.md (same bytes), every
    completed item gets its evidence header from what its events recorded (re-resolved against the target), the item
    directories of items, events, mirrors and baselines move under two-character shards, and schema_version becomes the
    latest, in one commit. The result must pass a structural `qew check` (not with `no_check`) and no other login may hold a claim;
    any failure rolls the whole step back to the exact tree it started from, and a run that stopped half way is finished by running
    it again."""
    ledger = ledger_for(config)
    current = ledger_config.ledger_schema(ledger.path)
    if (to is None) != (acceptance is None):
        raise QewError("use --to 10 and --acceptance advisory|required together", 2)
    if acceptance and current == ledger_config.ACCEPTANCE_SCHEMA and ledger_config.acceptance(ledger.path) != acceptance:
        raise QewError("this ledger already has a different acceptance policy", 2)
    latest = to or max(current, ledger_config.CURRENT_SCHEMA)
    old = _old_item_files(ledger)
    if current >= latest and not old and not _flat_dirs(ledger):
        return f"already schema_version {current}: nothing to migrate"
    for path in old:
        target = ledger.item_path(path.stem)
        if target.exists():
            raise QewError(f"{path.stem}: both items/{path.name} and items/{path.stem}/{ITEM_FILE} exist; settle it by hand, then migrate", 1)
    resolve = evidence_resolve.resolver(config)
    if dry_run:
        text = f"would change schema_version {current} -> {latest}"
        if acceptance:
            text += f" with acceptance {acceptance}"
        if old:
            text += f": move {len(old)} item files to items/ID/{ITEM_FILE} (contents unchanged)"
        elif current < 4:
            text += f": evidence headers for completed items: {evidence_backfill.summary(evidence_backfill.plan(ledger.snapshot(), resolve))}"
        else:
            text += ": no item file changes"
        if _flat_dirs(ledger) or current < ledger_layout.SHARDED_SCHEMA:
            text += f"; move {_flat_dirs(ledger)} item directories of items, events, mirrors and baselines under `_xx` shards of the id (the last two characters)"
        if (ledger.path / ".git").exists():
            text += "; sets core.untrackedCache in the ledger's git config (git status of a large ledger gets about 4 times faster)"
        return text + f"{'' if resolve or current >= 4 else ' (no code repository here: cited ids are kept unverified)'}; `qew check` and the claim check run on the result and roll everything back on a problem"
    for path in old:
        text = ledger_store.read_text_exact(path)
        ledger_store.write_new(ledger.item_path(path.stem), text)
        ledger_store.discard(path)
    path = ledger.path / ledger_config.LEDGER_FILE
    text = path.read_text(encoding="utf-8")
    declared = f"schema_version = {latest}"
    fixed = _VERSION_LINE.sub(lambda m: m.group(1) + str(latest), text, count=1) if _VERSION_LINE.search(text) else f"{declared}\n{text}"
    if acceptance and current < ledger_config.ACCEPTANCE_SCHEMA:
        fixed = f'acceptance = "{acceptance}"\n{fixed}'
    ledger_store.write_replacing(path, fixed)
    if ledger_config.ledger_schema(ledger.path) != latest or (acceptance and ledger_config.acceptance(ledger.path) != acceptance):
        raise QewError("the migrated ledger declaration did not read back as written", 1)
    filled: list[evidence_backfill.Filled] = []
    if current < 4:  # a step that moves files or fills headers waits for other logins' claims; 4 to 5 changes one line and keeps them all
        snapshot = ledger.snapshot()
        id_migration.refuse_foreign_claims(snapshot, actor(), "the layout is")
        filled = evidence_backfill.plan(snapshot, resolve)
        evidence_backfill.apply(ledger, filled)
    sharded = _shard(ledger)
    ledger = ledger_for(config)  # the declared schema is the latest now: check reads the layout it wrote
    if not no_check:
        problems = ledger_check.check(ledger, deep=False)  # structure only: the moved files are not committed yet, so no committed-file check
        if problems:
            raise QewError("qew check fails on the migrated ledger; nothing was changed:\n" + "\n".join(problems), 1)
    moved = f"moved {len(old)} item files to items/ID/{ITEM_FILE}; " if old else ""
    moved += f"moved {sharded} item directories under shards; " if sharded else ""
    cached = "core.untrackedCache set; " if ledger_repo.enable_untracked_cache(ledger.path) else ""
    return f"schema_version {current} -> {latest}; {moved}{cached}evidence headers: {evidence_backfill.summary(filled)}"


def run(arguments: argparse.Namespace) -> bool:
    if arguments.command == "migrate-layout":
        print(migrate_layout(ledger_config.load(), arguments.dry_run, arguments.no_check, to=arguments.to, acceptance=arguments.acceptance))
        return True
    if arguments.command != "migrate-ids":
        return False
    report = id_migration.migrate(ledger_for(ledger_config.load()), actor(), arguments.dry_run)
    if report.nothing:
        print("nothing to migrate")
        return True
    for old, new in report.renames:
        print(f"would migrate {old}" if arguments.dry_run else f"{old} -> {new}")
    verb = "would update" if arguments.dry_run else "updated"
    print(f"{'would migrate' if arguments.dry_run else 'migrated'} {len(report.renames)} items; {verb} {report.rewritten} files")
    return True
