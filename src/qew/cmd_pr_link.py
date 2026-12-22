"""`qew pr link|unlink|links`: read and change a pull request's link declaration in the ledger (see `pr_links`).

The ledger is the source of truth, so these never call a forge: they work offline and with no token.
"""

import argparse
import json
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from qew import pr_links, pr_record, replication
from qew.cmd_items import ledger_for
from qew.errors import NotFound, QewError
from qew.ledger_config import Config
from qew.ledger_store import Ledger, Snapshot, actor
from qew.pr_links import Role

SCHEMA_VERSION = 1


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser], target_help: str) -> None:
    link = sub.add_parser("link", help="declare which items a pull request closes, leaves open (remains), or only relates to; idempotent, re-roles an item")
    link.add_argument("number", type=int, nargs="?", help="pull request number (not with --manifest)")
    link.add_argument("--manifest", metavar="FILE", help="instead of NUMBER: a JSON Lines file of {number, closes, remains, related, no_item, target} rows, "
                      "recorded in one write; one bad row refuses the file")
    link.add_argument("--closes", nargs="+", default=[], metavar="ITEM", help="items this pull request completes when it merges (commas or spaces)")
    link.add_argument("--remains", nargs="+", default=[], metavar="ITEM", help="items it touches or partly delivers; they stay open")
    link.add_argument("--related", nargs="+", default=[], metavar="ITEM", help="items for context only")
    link.add_argument("--no-item", metavar="REASON", help="the pull request relates to no ledger item (the reason is recorded); excludes the item flags")
    link.add_argument("--target", help=target_help)
    link.add_argument("--json", action="store_true", help="machine-readable output")
    unlink = sub.add_parser("unlink", help="remove items from a pull request's declaration; idempotent")
    unlink.add_argument("number", type=int, help="pull request number")
    unlink.add_argument("items", nargs="+", metavar="ITEM", help="items to remove (commas or spaces)")
    unlink.add_argument("--target", help=target_help)
    unlink.add_argument("--json", action="store_true", help="machine-readable output")
    migrate = sub.add_parser("migrate", help="declare links for pull requests recorded before schema 9, from their checklist and recorded items (--dry-run first)")
    migrate.add_argument("number", type=int, nargs="*", help="pull request numbers (none: every open or merged one without a declaration)")
    migrate.add_argument("--dry-run", action="store_true", help="print each pull request's declaration and write nothing (works on a schema 8 ledger)")
    migrate.add_argument("--offline", action="store_true", help="read nothing from the forge: open pull requests keep every recorded item as remains, flagged box state unknown")
    migrate.add_argument("--max-forge-calls", type=int, default=300, metavar="N", help="forge reads allowed (only open pull requests are read; default 300); the rest are flagged")
    migrate.add_argument("--json", action="store_true", help="machine-readable output")
    links = sub.add_parser("links", help="show pull requests' link declarations")
    links.add_argument("number", type=int, nargs="+", help="pull request number (several: one answer each, in order)")
    links.add_argument("--target", help=target_help)
    links.add_argument("--json", action="store_true", help="machine-readable output")


def _split(values: Iterable[str]) -> list[str]:
    return [part for value in values for part in value.replace(",", " ").split()]


def _items(ledger: Ledger, snapshot: Snapshot, values: Iterable[str]) -> list[str]:
    found: list[str] = []
    for reference in _split(values):
        try:
            item_id = ledger.resolve(reference, list(snapshot.items))
        except NotFound as error:
            raise QewError(str(error), 2) from None
        if item_id not in found:
            found.append(item_id)
    return found


def _record(config: Config, number: int, target: str | None) -> tuple[Ledger, Snapshot, pr_record.PrRecord]:
    pr_record.positive_number(number)
    ledger = ledger_for(config)
    snapshot = ledger.snapshot()
    return ledger, snapshot, pr_record.find(ledger, number, target)


def _allowed(snapshot: Snapshot, record: pr_record.PrRecord) -> None:
    states = pr_record.known_states(snapshot, record)
    pr_record.require_owner(snapshot, record, states, actor(), "", merging=False)


def _wanted(ledger: Ledger, snapshot: Snapshot, arguments: argparse.Namespace) -> dict[str, Role]:
    wanted: dict[str, Role] = {}
    for role, values in (("closes", arguments.closes), ("remains", arguments.remains), ("related", arguments.related)):
        for item_id in _items(ledger, snapshot, values):
            if item_id in wanted:
                raise QewError(f"{item_id} is named under two roles ({wanted[item_id]} and {role}); an item has one role per pull request", 2)
            wanted[item_id] = role  # the loop's role names are the Role literals
    return wanted


def _project(config: Config, number: int, target: str | None) -> None:
    """Write the declaration into the description on the forge. The ledger already has it, so a forge failure is a note, never an error."""
    from qew import cmd_pr  # imports this module for the registration

    try:
        cmd_pr.project_links(config, number, target, owned=False)
    except QewError as error:
        print(f"qew: pr #{number}: the declaration is recorded, but its description block was not updated ({error}); `qew pr sync {number}` writes it", file=sys.stderr)


def describe(declaration: pr_links.Declaration) -> str:
    if declaration.no_item is not None:
        return f"no item: {declaration.no_item}"
    parts = [f"{role} {' '.join(declaration.items(role))}" for role in pr_links.ROLES if declaration.items(role)]
    return "; ".join(parts) or "no declaration"


@dataclass(frozen=True)
class Plan:
    """One pull request's validated declaration change: nothing is written until every plan of the call is valid."""
    record: pr_record.PrRecord
    target: str | None
    wanted: dict[str, Role]
    no_item: str | None


def _plan(config: Config, ledger: Ledger, snapshot: Snapshot, number: int, target: str | None, closes: list[str], remains: list[str],
          related: list[str], no_item: str | None) -> Plan:
    pr_record.positive_number(number)
    record = pr_record.find(ledger, number, target)
    _allowed(snapshot, record)
    wanted = _wanted(ledger, snapshot, argparse.Namespace(closes=closes, remains=remains, related=related))
    if no_item is not None:
        if wanted:
            raise QewError("--no-item excludes --closes, --remains and --related: a pull request relates to no item or to some", 2)
    else:
        if not wanted:
            raise QewError("name what the pull request does: --closes, --remains, --related or --no-item REASON", 2)
        finished = [i for i, role in wanted.items() if role == "closes" and snapshot.folds[i].state in pr_record.CLOSED_STATES]
        if finished:
            raise QewError(f"{' '.join(finished)} is already finished; a pull request cannot close it (use --related, or --remains to note the delivery)", 2)
    return Plan(record, target, wanted, no_item)


def _apply(ledger: Ledger, plan: Plan) -> list[str]:
    if plan.no_item is not None:
        return ["no-item"] if pr_links.declare_no_item(ledger, plan.record.mirror_file, plan.no_item) else []
    return pr_links.link(ledger, plan.record.mirror_file, plan.wanted)


def _rows(path: str) -> list[dict[str, object]]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as error:
        raise QewError(f"cannot read {path}: {error.strerror or error}", 2) from None
    rows: list[dict[str, object]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as error:
            raise QewError(f"{path} line {number}: not JSON ({error.msg})", 2) from None
        if not isinstance(row, dict):
            raise QewError(f"{path} line {number}: a row is a JSON object", 2)
        rows.append(row)
    if not rows:
        raise QewError(f"{path} has no rows", 2)
    return rows


def _row_list(row: dict[str, object], key: str, where: str) -> list[str]:
    value = row.get(key, [])
    if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
        raise QewError(f"{where}: {key} is a list of item ids", 2)
    return [entry for entry in value if isinstance(entry, str)]


def _manifest(config: Config, arguments: argparse.Namespace) -> str:
    if arguments.number is not None:
        raise QewError("name a pull request number or --manifest, not both", 2)
    if arguments.closes or arguments.remains or arguments.related or arguments.no_item is not None or arguments.target:
        raise QewError("--manifest rows carry their own closes, remains, related, no_item and target; pass none of those flags", 2)
    ledger = ledger_for(config)
    snapshot = ledger.snapshot()
    pr_links.require_schema(ledger)
    plans: list[Plan] = []
    for index, row in enumerate(_rows(arguments.manifest), 1):
        where = f"{arguments.manifest} row {index}"
        number, target, no_item = row.get("number"), row.get("target"), row.get("no_item")
        if type(number) is not int:
            raise QewError(f"{where}: number is a pull request number", 2)
        if target is not None and not isinstance(target, str) or no_item is not None and not isinstance(no_item, str):
            raise QewError(f"{where}: target and no_item are strings", 2)
        try:
            plans.append(_plan(config, ledger, snapshot, number, target, _row_list(row, "closes", where), _row_list(row, "remains", where),
                               _row_list(row, "related", where), no_item))
        except QewError as error:
            raise QewError(f"{where} (pr #{number}): {error}", error.exit_code) from None
    with replication.section("pr-link"):
        changes = [_apply(ledger, plan) for plan in plans]
    lines = []
    for plan, changed in zip(plans, changes):
        _project(config, plan.record.number, plan.target)
        lines.append(f"pr #{plan.record.number} links: {describe(pr_links.load(ledger, plan.record.mirror_file))}" + ("" if changed else " (unchanged)"))
    if arguments.json:
        return json.dumps({"pull_requests": [{"number": plan.record.number, "changed": changed} for plan, changed in zip(plans, changes)],
                           "schema_version": SCHEMA_VERSION}, sort_keys=True)
    return "\n".join(lines)


def link(config: Config, arguments: argparse.Namespace) -> str:
    if arguments.manifest is not None:
        return _manifest(config, arguments)
    if arguments.number is None:
        raise QewError("name a pull request number, or --manifest FILE", 2)
    ledger, snapshot, _ = _record(config, arguments.number, arguments.target)
    pr_links.require_schema(ledger)
    plan = _plan(config, ledger, snapshot, arguments.number, arguments.target, _split(arguments.closes), _split(arguments.remains),
                 _split(arguments.related), arguments.no_item)
    with replication.section("pr-link"):
        changed = _apply(ledger, plan)
    record = plan.record
    declaration = pr_links.load(ledger, record.mirror_file)
    _project(config, record.number, arguments.target)
    if arguments.json:
        return json.dumps({"number": record.number, "changed": changed, **_fields(declaration), "schema_version": SCHEMA_VERSION}, sort_keys=True)
    return f"pr #{record.number} links: {describe(declaration)}" + ("" if changed else " (unchanged)")


def unlink(config: Config, arguments: argparse.Namespace) -> str:
    ledger, snapshot, record = _record(config, arguments.number, arguments.target)
    pr_links.require_schema(ledger)
    _allowed(snapshot, record)
    with replication.section("pr-link"):
        removed = pr_links.unlink(ledger, record.mirror_file, _items(ledger, snapshot, arguments.items))
    declaration = pr_links.load(ledger, record.mirror_file)
    _project(config, record.number, arguments.target)
    if arguments.json:
        return json.dumps({"number": record.number, "removed": removed, **_fields(declaration), "schema_version": SCHEMA_VERSION}, sort_keys=True)
    return f"pr #{record.number} links: {describe(declaration)}" + ("" if removed else " (unchanged)")


def _fields(declaration: pr_links.Declaration) -> dict[str, object]:
    return {"closes": declaration.items("closes"), "remains": declaration.items("remains"), "related": declaration.items("related"),
            "no_item": declaration.no_item, "declared": declaration.declared}


def show(config: Config, arguments: argparse.Namespace) -> str:
    lines: list[str] = []
    for number in dict.fromkeys(arguments.number):
        ledger, _, record = _record(config, number, arguments.target)
        declaration = pr_links.load(ledger, record.mirror_file) if ledger.schema >= pr_links.LINKS_SCHEMA else pr_links.Declaration()
        if arguments.json:
            lines.append(json.dumps({"number": record.number, **_fields(declaration), "schema_version": SCHEMA_VERSION}, sort_keys=True))
        else:
            lines.append(f"pr #{record.number}: {describe(declaration)}")
    return "\n".join(lines)


def migrate(config: Config, arguments: argparse.Namespace) -> str:
    from qew import pr_migrate  # imports this module for the registration

    if arguments.max_forge_calls < 0:
        raise QewError("--max-forge-calls cannot be negative", 2)
    planned = pr_migrate.plan(config, list(dict.fromkeys(arguments.number)), offline=arguments.offline, budget=arguments.max_forge_calls)
    rows = planned.rows
    if not arguments.dry_run:
        pr_links.require_schema(ledger_for(config))
        with replication.section("pr-migrate"):
            pr_migrate.apply(config, rows)
    if arguments.json:
        payload = [{"number": r.number, "state": r.state, "flags": r.flags, "no_item": r.no_item,
                    "items": [{"item": i, "role": role, "why": why} for i, role, why in r.roles]} for r in rows]
        return json.dumps({"pull_requests": payload, "dry_run": arguments.dry_run, "forge_reads": planned.reads, "stopped": planned.stopped,
                           "schema_version": SCHEMA_VERSION}, sort_keys=True)
    lines = [f"{'would declare' if arguments.dry_run else 'declared'} {len(rows)} pull request(s); forge reads: {planned.reads}"]
    if planned.stopped:
        lines.append(f"forge reads stopped: {planned.stopped}; the rest are declared remains and flagged")
    for row in rows:
        shown = f"no item: {row.no_item}" if row.no_item else "; ".join(f"{role} {i} ({why})" for i, role, why in row.roles)
        lines.append(f"pr #{row.number} ({row.state}): {shown}")
        lines += [f"  FLAG {flag}" for flag in row.flags]
    return "\n".join(lines)


def run(config: Config, arguments: argparse.Namespace) -> str | None:
    """The output of `pr link|unlink|links|migrate`, or None when the command is another one."""
    if arguments.pr_command == "migrate":
        return migrate(config, arguments)
    return {"link": link, "unlink": unlink, "links": show}[arguments.pr_command](config, arguments) if arguments.pr_command in ("link", "unlink", "links") else None


def declaration(ledger: Ledger, snapshot: Snapshot, host: str, closes: Iterable[str], remains: Iterable[str], related: Iterable[str],
                no_item: str | None) -> dict[str, Role]:
    """The roles `pr open ITEM` was given, validated before anything reaches the forge; empty on a ledger that has no links yet.

    On schema 9 a declaration is mandatory and the item opened for must be in it; on schema 8 the flags are refused."""
    given = bool(list(closes) or list(remains) or list(related) or no_item is not None)
    if ledger.schema < pr_links.LINKS_SCHEMA:
        if given:
            pr_links.require_schema(ledger)
        return {}
    if no_item is not None:
        raise QewError("--no-item opens a pull request that has no item: leave ITEM out (or declare the item with --closes, --remains or --related)", 2)
    if not given:
        raise QewError(f"declare what this pull request does to ledger items: `qew pr open {host} --closes {host} ...` (completes it when it merges), "
                       f"`--remains {host}` (partly delivered, stays open) or `--related {host}`; `--closes`, `--remains` and `--related` take several items", 2)
    arguments = argparse.Namespace(closes=list(closes), remains=list(remains), related=list(related))
    wanted = _wanted(ledger, snapshot, arguments)
    if host not in wanted:
        raise QewError(f"{host} is the item this pull request is opened for, so the declaration must name it: add `--closes {host}`, `--remains {host}` or `--related {host}`", 2)
    finished = [i for i, role in wanted.items() if role == "closes" and snapshot.folds[i].state in pr_record.CLOSED_STATES]
    if finished:
        raise QewError(f"{' '.join(finished)} is already finished; a pull request cannot close it", 2)
    return wanted
