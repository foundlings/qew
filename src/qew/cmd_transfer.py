"""`qew export` writes items as Markdown files or JSON; `qew import DIR` reads such a tree back.

The tree is `DIR/items/<ID>/item.md` (the ledger's own item files) plus `DIR/events.json`, a summary that
import ignores. Import is mechanical: header-only parse, every file validated before the first write.
"""

import argparse
import heapq
import json
from pathlib import Path

from qew import cmd_items, cmd_read, graph_rules, ledger_config, ledger_fields, ledger_graph, ledger_labels, plan_file, plan_history, plan_policy, plan_terms, untrusted_text
from qew.errors import QewError
from qew.jsontypes import JsonObject
from qew.ledger_aliases import ITEM_FILE
from qew.ledger_config import Config
from qew.ledger_ids import sort_key, valid_id
from qew.ledger_item import Item, check_header_values, parse_item, render_item
from qew.ledger_store import Snapshot
from qew.requester import require_quote

MAX_FILE_BYTES = 1024 * 1024
USAGE = "export needs a directory or --json, not both and not neither"


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    export = commands.add_parser("export", help="write every item as Markdown files in a new directory, or as JSON")
    export.add_argument("directory", nargs="?", help="new or empty directory for items/ID/item.md files and events.json")
    export.add_argument("--json", action="store_true", help="print the items as the JSON array `create --from-file` accepts")


def run(arguments: argparse.Namespace) -> bool:
    if arguments.command != "export":
        return False
    if arguments.json == (arguments.directory is not None):
        raise QewError("export needs a directory or --json, not both and not neither (a directory or --json)", 2)
    snapshot = cmd_read.snapshot_for(ledger_config.load())
    _require_whole_graph(snapshot)
    if arguments.json:
        print(json.dumps(as_specs(snapshot), sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    else:
        print(f"exported {write_tree(snapshot, Path(arguments.directory))} items to {arguments.directory}")
    return True


def _require_whole_graph(snapshot: Snapshot) -> None:
    """An export of a graph with missing or circular edges would import into a broken ledger."""
    for item_id in sorted(snapshot.items, key=sort_key):
        item = snapshot.items[item_id]
        for need in item.needs:
            if need not in snapshot.items:
                raise QewError(f"{item_id}: dangling need {need}; fix the ledger (`qew check`) before exporting", 1)
        if item.parent and item.parent not in snapshot.items:
            raise QewError(f"{item_id}: dangling parent {item.parent}; fix the ledger (`qew check`) before exporting", 1)
    edges = {i: [n for n in item.needs] for i, item in snapshot.items.items()}
    for cycle in ledger_graph.find_cycles(edges):
        raise QewError(f"needs cycle {' -> '.join(cycle)}; fix the ledger (`qew check`) before exporting", 1)
    parents = {i: [item.parent] if item.parent else [] for i, item in snapshot.items.items()}
    for cycle in ledger_graph.find_cycles(parents):
        raise QewError(f"parent cycle {' -> '.join(cycle)}; fix the ledger (`qew check`) before exporting", 1)


def as_specs(snapshot: Snapshot) -> list[JsonObject]:
    """Every item as a `create --from-file` object, each after the items it references (ties by id).

    Parent and need edges can point opposite ways (an epic that needs its own child) without being a cycle of either
    kind, and import creates every item before applying edges: when no item is free, the smallest id goes next."""
    ids = sorted(snapshot.items, key=sort_key)
    ranks = {item_id: rank for rank, item_id in enumerate(ids)}
    waiting: dict[str, int] = {}
    dependents: dict[str, list[str]] = {}
    free: list[int] = []
    for item_id in ids:
        item = snapshot.items[item_id]
        dependencies = {item.parent, *item.needs} - {""}
        waiting[item_id] = len(dependencies)
        for dependency in dependencies:
            dependents.setdefault(dependency, []).append(item_id)
        if not dependencies:
            free.append(ranks[item_id])  # already in heap order

    fallback = iter(ids)
    ordered: list[JsonObject] = []
    while waiting:
        chosen = ids[heapq.heappop(free)] if free else next(key for key in fallback if key in waiting)
        ordered.append({**_spec(snapshot.items[chosen]), **_proposal(snapshot, chosen)})
        del waiting[chosen]
        for dependent in dependents.get(chosen, ()):
            if dependent in waiting:
                waiting[dependent] -= 1
                if not waiting[dependent]:
                    heapq.heappush(free, ranks[dependent])
    return ordered


def _proposal(snapshot: Snapshot, item_id: str) -> dict[str, object]:
    if snapshot.ledger.schema < ledger_config.ACCEPTANCE_SCHEMA:
        return {}
    current = plan_history.current(snapshot.events[item_id])
    if current.conflict:
        raise QewError(f"{item_id}: resolve competing plan revisions before export", 2)
    return plan_terms.proposal(current.terms) if current.terms else {}


def _spec(item: Item) -> JsonObject:
    return {
        "id": item.id,
        "kind": item.kind.value,
        "title": item.title,
        "parent": item.parent,
        "needs": list(item.needs),
        **({"discovered_from": item.discovered_from} if item.discovered_from else {}),
        "labels": list(item.labels),
        **({"fields": ledger_fields.as_dict(item.fields)} if item.fields else {}),
        "priority": item.priority,
        "created": item.created,
        "body": item.body,
    }


def write_tree(snapshot: Snapshot, directory: Path) -> int:
    if directory.is_symlink():
        raise QewError(f"{directory} is a symbolic link; export to a real directory", 2)
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise QewError(f"{directory} is not empty; export writes a new tree and never overwrites", 2)
    ids = sorted(snapshot.items, key=sort_key)
    for item_id in ids:
        if not valid_id(item_id):
            raise QewError(f"`{item_id}` is not a valid id", 1)
    proposals = {i: _proposal(snapshot, i) for i in ids}
    summary = {
        item_id: [{"type": e.type, "at": e.at, "actor": e.actor} for e in snapshot.events[item_id]] for item_id in ids
    }
    try:
        (directory / "items").mkdir(parents=True)
        for item_id in ids:
            folder = directory / "items" / item_id
            folder.mkdir()
            if proposals[item_id]:
                (folder / "proposal.json").write_text(json.dumps(proposals[item_id], indent=2) + "\n", encoding="utf-8")
            (directory / "items" / item_id / ITEM_FILE).write_text(render_item(snapshot.items[item_id]), encoding="utf-8")
        (directory / "events.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except OSError as error:
        raise QewError(f"cannot write {directory}: {error}", 3) from None
    return len(ids)


def import_directory(config: Config, directory: str, quote: str | None) -> list[str]:
    """Read DIR/items/ID/item.md into the ledger as drafts (approved with a human's quote), ids kept; the exported tree is a transfer of someone else's work, so without a quote it stays a draft."""
    verified = require_quote(quote) if quote is not None else None
    ledger = cmd_items.ledger_for(config)
    parsed = _read_tree(Path(directory))
    snapshot = ledger.snapshot()
    existing = snapshot.items
    taken = {i.lower() for i in existing}
    for item in parsed.values():
        if item.id.lower() in taken:
            raise QewError(f"item {item.id} already exists in the ledger; nothing was imported", 2)
    combined = {**existing, **parsed}
    for name, item in parsed.items():
        for reference in (*item.needs, *([item.parent] if item.parent else [])):
            if reference not in combined:
                raise QewError(f"{name}.md: refers to unknown item {reference}", 2)
    graph_rules.validate_edges(combined, [item.id for item in parsed.values()])
    mode = plan_policy.policy(ledger)
    proposals: dict[str, plan_terms.Terms | None] = {}
    for name in parsed:
        path = Path(directory) / "items" / name / "proposal.json"
        if not path.exists() and not path.is_symlink():
            proposals[name] = plan_policy.imported(ledger).get("terms")
            continue
        try:
            raw: object = json.loads(plan_file.read_bytes(str(path)))
        except ValueError as error:
            raise QewError(f"{path}: invalid JSON ({error})", 2) from None
        if not isinstance(raw, dict) or not raw or raw.keys() - set(plan_terms.FIELDS):
            raise QewError(f"{path}: expected acceptance terms only", 2)
        proposals[name] = plan_policy.intake(raw, mode, name)
    plan_policy.check_needs(snapshot, {item.id: item.needs for item in parsed.values()}, proposals)
    lines = []
    for item_id in sorted(parsed, key=sort_key):
        item = parsed[item_id]
        terms = proposals[item_id]
        extra: plan_policy.Initial = {"terms": terms} if terms is not None else {}
        if verified:
            ledger.append_event(item.id, "approved", quote=verified, **extra)
        else:
            ledger.append_event(item.id, "drafted", **extra)
        ledger.write_item(item)
        lines.append(f"{item.id} {'approved' if verified else 'draft'} {untrusted_text.show(item.title).text}")
    return lines


def _read_tree(root: Path) -> dict[str, Item]:
    items_dir = root / "items"
    if not items_dir.is_dir() or items_dir.is_symlink():
        raise QewError(f"{root}: no items directory (an exported tree holds items/ID/item.md files)", 2)
    parsed: dict[str, Item] = {}
    lowered: dict[str, str] = {}
    for directory in sorted(items_dir.iterdir(), key=lambda p: p.name):
        name = directory.name
        if directory.is_symlink():
            raise QewError(f"{name}: is a symbolic link; import reads regular files only", 2)
        path = directory / ITEM_FILE
        if path.is_symlink():
            raise QewError(f"{name}: {ITEM_FILE} is a symbolic link; import reads regular files only", 2)
        if not directory.is_dir() or not path.is_file():
            raise QewError(f"{name}: is not an item directory holding {ITEM_FILE}", 2)
        if path.stat().st_size > MAX_FILE_BYTES:
            raise QewError(f"{name}: exceeds {MAX_FILE_BYTES} bytes", 2)
        try:
            item = parse_item(path.read_text(encoding="utf-8"), name)
        except QewError as error:
            raise QewError(str(error), 2) from None
        except (OSError, UnicodeError) as error:
            raise QewError(f"{name}: cannot read: {error}", 2) from None
        if item.id != name:
            raise QewError(f"{name}: header id {item.id} does not match the directory name", 2)
        problems = check_header_values(item)
        if problems:
            raise QewError(f"{name}: {problems[0]}", 2)
        ledger_labels.require_valid(item.labels)
        if item.id.lower() in lowered:
            raise QewError(f"{name}: duplicate id (also {lowered[item.id.lower()]})", 2)
        lowered[item.id.lower()] = name
        parsed[item.id] = item
    if not parsed:
        raise QewError(f"{items_dir}: holds no item directories", 2)
    return parsed
