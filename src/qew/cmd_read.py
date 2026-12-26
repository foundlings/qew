"""The read commands over items: show, list, ready, blocked, graph."""

import argparse
import sys
from typing import cast

from qew import ready_rank, graph_scope, graph_view, instants, ledger_fields, show_history, text_findings, blocked_chains, ledger_author, graph_render, show_lifecycle, untrusted_text, read_filter, ledger_check, ledger_config, ledger_graph, read_view, readfmt
from qew.errors import QewError
from qew.jsontypes import JsonObject
from qew.ledger_config import Config
from qew.assignees import assignees_after
from qew.ledger_event import State, attachments_after
from qew.references import external_references
from qew.ledger_item import Kind
from qew.ledger_ids import sort_key
from qew.ledger_store import Snapshot, ledger_for


READY_LIMIT = 30


def _absence_view(text: str) -> dict[str, str] | None:
    """The header's `KIND: reason` as {kind, reason}; None when the item has no absence."""
    kind, _, reason = text.partition(": ")
    return {"kind": kind, "reason": reason} if text else None


RECENT_DEFAULT = 100


def limit_type(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"`{value}` is not a whole number") from None
    if number < 0:
        raise argparse.ArgumentTypeError("a limit is zero (all) or more")
    return number


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    show = commands.add_parser("show", help="show items with derived edges and evidence")
    show.add_argument("item", nargs="+", help="item id or alias (several: one answer each, in order)")
    show.add_argument("--json", action="store_true", help="machine-readable output (several items: one JSON document per line)")

    list_ = commands.add_parser("list", help="list items, actionable work first")
    list_.add_argument("--kind", choices=["epic", "issue", "task"], help="only this kind")
    list_.add_argument("--state", choices=["draft", "approved", "claimed", "completed", "closed"], help="only this state")
    list_.add_argument("--work-state", choices=ledger_graph.WORK_STATES, help="only this derived work state")
    list_.add_argument("--field", action="append", default=[], metavar="NAME[=VALUE]", help="only items holding this field (repeat: every one)")
    list_.add_argument("--label", action="append", default=[], help="only items carrying this label (repeat: every label)")
    list_.add_argument("--owner", help="only items this person currently holds")
    list_.add_argument("--author", help="only items this person created")
    list_.add_argument("--parent", help="only children of this item")
    list_.add_argument("--limit", type=limit_type, default=0, help="at most N items (0 = all)")
    list_.add_argument("--recent", nargs="?", const=RECENT_DEFAULT, type=limit_type, metavar="N",
                       help=f"the newest N items first by creation time (default {RECENT_DEFAULT}; 0 = all of them, still newest first)")
    list_.add_argument("--since", help="only items created at or after this UTC instant, date (YYYY-MM-DD) or age (90m, 2h, 3d, 1w)")
    list_.add_argument("--bodies", action="store_true", help="also print the body of each approved item (explicit inspection)")
    list_.add_argument("--json", action="store_true", help="machine-readable output")

    ready = commands.add_parser("ready", help="approved, unclaimed work with every need completed")
    ready.add_argument("root", nargs="*", help="limit candidates to these roots and their ownership descendants; impact counts stay global")
    ordering = ready.add_mutually_exclusive_group()
    ordering.add_argument("--by-priority", dest="ready_order", action="store_const", const=ready_rank.Order.PRIORITY,
                          help="priority first, then longest chain, direct open dependents and id (default)")
    ordering.add_argument("--by-dependents", dest="ready_order", action="store_const", const=ready_rank.Order.DEPENDENTS,
                          help="unique transitive open dependents first, then immediate unlocks, chain depth, direct dependents, priority and id")
    ready.set_defaults(ready_order=ready_rank.Order.PRIORITY)
    ready.add_argument("--limit", type=limit_type, default=READY_LIMIT, help=f"at most N items, default {READY_LIMIT} (0 = all)")
    ready.add_argument("--json", action="store_true", help="machine-readable output")
    blocked = commands.add_parser("blocked", help="open work with unmet needs")
    blocked.add_argument("--json", action="store_true", help="machine-readable output")
    blocked.add_argument("--chains", action="store_true", help="show each item's longest unmet chain down to its root blocker")
    graph = commands.add_parser("graph", help="draw item relationships from selected roots, or the whole ledger, as text, dot or mermaid")
    graph.add_argument("root", nargs="*", help="item ids or aliases to start from; omit for the whole ledger")
    graph_scope.register(graph)
    graph.add_argument("--depth", type=graph_scope.nonnegative, metavar="N", help="follow at most N hops from the roots (0 draws roots only)")
    graph.add_argument("--open-only", action="store_true", help="omit finished branches, retaining paths to open work and unmet blockers")
    graph.add_argument("--tree", action="store_true", help="terminal traversal with explicit shared-node references; not with --json or --format")
    graph.add_argument("--json", action="store_true", help="machine-readable output")
    graph.add_argument("--format", choices=["text", "dot", "mermaid"], help="drawing syntax (default text); not with --json")


def run(arguments: argparse.Namespace) -> bool:
    command = arguments.command
    if command not in ("show", "list", "ready", "blocked", "graph"):
        return False
    config = ledger_config.load()
    snapshot = scoped_snapshot_for(config) if command == "show" else snapshot_for(config)
    if command == "show":
        references = list(dict.fromkeys(arguments.item))
        for reference in references:  # every id is resolved before anything prints
            snapshot.ledger.resolve(reference, list(snapshot.items))
        for number, reference in enumerate(references):
            if number and not arguments.json:
                print()
            show(config, snapshot, reference, arguments.json)
    elif command == "list":
        list_items(snapshot, arguments, arguments.json)
    elif command == "ready":
        ready(snapshot, arguments.limit, arguments.json, arguments.root, arguments.ready_order)
    elif command == "blocked":
        blocked(snapshot, arguments.json, arguments.chains)
    else:
        scoped = bool(arguments.root or arguments.edges or arguments.depth is not None or arguments.open_only or arguments.unmet_only or arguments.tree)
        if scoped:
            if arguments.tree and (arguments.json or arguments.format) or arguments.json and arguments.format:
                raise QewError("ask for --tree, --json and --format separately", 2)
            roots = list(dict.fromkeys(snapshot.ledger.resolve(r, list(snapshot.items)) for r in arguments.root))
            view = graph_scope.select(snapshot, roots, arguments.edges or [graph_scope.Walk.CHILDREN, graph_scope.Walk.NEEDS],
                                      arguments.depth, arguments.open_only, arguments.unmet_only)
            if arguments.json:
                print(readfmt.dumps(graph_view.document(snapshot, view)))
            elif arguments.tree:
                print(graph_view.tree(snapshot, view, arguments.depth), end="")
            else:
                print(graph_render.RENDERERS[arguments.format or "text"](snapshot, view), end="")
        else:
            graph(snapshot, arguments.json, arguments.format)
    return True


def snapshot_for(config: Config) -> Snapshot:
    return ledger_check.read_snapshot(ledger_for(config))


def scoped_snapshot_for(config: Config) -> Snapshot:
    """The lazy snapshot for a read of named items: each item, its events and its fold are read when first asked for, so the cost is what
    the read touches; damage in an item it never reads is `qew check`'s to report."""
    return ledger_for(config).snapshot()


def print_rows(snapshot: Snapshot, ids: list[str], as_json: bool, work_state: bool = False, progress: bool = False, bodies: bool = False) -> None:
    """Rows as text or NDJSON; `bodies` adds the body of each non-draft item, the one place a list prints bodies."""
    shown = [i for i in ids if bodies and snapshot.folds[i].state != State.DRAFT and snapshot.items[i].body.strip()]
    if as_json:
        found = read_view.rows(snapshot, ids, work_state, progress)
        for row in found:
            if row["id"] in shown:
                row["body"] = snapshot.items[str(row["id"])].body.rstrip("\n")
        for line in readfmt.ndjson(found):
            print(line)
        return
    for item_id in ids:
        print(read_view.text_row(snapshot, item_id, progress))
        if item_id in shown:
            for line in read_view.plain(snapshot.items[item_id].body.rstrip()).split("\n"):
                print(f"  {line}")


def _bounded(ids: list[str], limit: int, what: str) -> list[str]:
    """The first `limit` ids (0 = all); a cut is announced on stderr."""
    if limit and len(ids) > limit:
        print(f"qew: {what} truncated: showing {limit} of {len(ids)} (--limit 0 shows all)", file=sys.stderr)
        return ids[:limit]
    return ids


def list_items(snapshot: Snapshot, arguments: argparse.Namespace, as_json: bool) -> None:
    ids = sorted(
        snapshot.items,
        key=lambda i: (ledger_graph.WORK_STATES.index(ledger_graph.work_state(snapshot, i)), snapshot.items[i].priority, sort_key(i)),
    )
    if arguments.kind:
        ids = [i for i in ids if snapshot.items[i].kind.value == arguments.kind]
    if arguments.state:
        ids = [i for i in ids if (snapshot.derived[i][0] or State.DRAFT).value == arguments.state]
    if arguments.work_state:
        ids = [i for i in ids if ledger_graph.work_state(snapshot, i) == arguments.work_state]
    if arguments.label:
        ids = [i for i in ids if read_filter.has_all_labels(snapshot.items[i].labels, arguments.label)]
    if arguments.field:
        ids = [i for i in ids if all(ledger_fields.matches(snapshot.items[i].fields, wanted) for wanted in arguments.field)]
    if arguments.owner:
        ids = [i for i in ids if read_filter.fold(snapshot.folds[i].owner) == read_filter.fold(arguments.owner)]
    if arguments.author:
        ids = [i for i in ids if read_filter.fold(ledger_author.author(snapshot, i)) == read_filter.fold(arguments.author)]
    if arguments.parent:
        parent = snapshot.ledger.resolve(arguments.parent, list(snapshot.items))
        ids = [i for i in ids if snapshot.items[i].parent == parent]
    if arguments.kind == "epic" and not arguments.state and not arguments.work_state:
        ids = [i for i in ids if snapshot.folds[i].state != State.CLOSED]  # a named epic still shows
    if arguments.since:
        start = instants.format_instant(instants.require_since(arguments.since))
        ids = [i for i in ids if snapshot.items[i].created >= start]
    if arguments.recent is not None:
        ids = sorted(ids, key=lambda i: (snapshot.items[i].created, sort_key(i)), reverse=True)
        if arguments.recent:
            ids = ids[:arguments.recent]
    print_rows(snapshot, _bounded(ids, arguments.limit, "list"), as_json, work_state=True, progress=True, bodies=arguments.bodies)


def ready(snapshot: Snapshot, limit: int, as_json: bool, references: list[str] | None = None,
          order: ready_rank.Order = ready_rank.Order.PRIORITY) -> None:
    roots = list(dict.fromkeys(snapshot.ledger.resolve(r, list(snapshot.items)) for r in references or []))
    scope = graph_scope.select(snapshot, roots, [graph_scope.Walk.CHILDREN]).nodes if roots else snapshot.items
    candidates = [item_id for item_id in scope if ledger_graph.is_ready(snapshot, item_id)]
    ranking = ready_rank.ranked(snapshot, candidates, order, limit)
    shown = _bounded(ranking.ids, limit, "ready")
    if as_json:
        rows = []
        for rank, item_id in enumerate(shown, 1):
            row = read_view.row_data(snapshot, item_id)
            row.update(ranking.impacts[item_id].document(rank))
            rows.append(row)
        print(readfmt.document({"items": rows, "total": len(ranking.ids), "truncated": len(shown) < len(ranking.ids),
                                "order": order.value, "roots": roots}))
    else:
        for rank, item_id in enumerate(shown, 1):
            print(read_view.text_row(snapshot, item_id, facts=ranking.impacts[item_id].facts(rank, order)))


def blocked(snapshot: Snapshot, as_json: bool, with_chains: bool = False) -> None:
    ids = ledger_graph.blocked(snapshot)
    found = blocked_chains.chains(snapshot, ids) if with_chains else {}
    if as_json:
        rows = [
            {**read_view.row_data(snapshot, i), "blocked_by": [read_view.related(snapshot, b) for b in ledger_graph.blockers(snapshot, i)]}
            for i in ids
        ]
        for row in rows:
            row_id = row["id"]
            if isinstance(row_id, str) and row_id in found:
                chain = found[row_id]
                row["chain"] = chain
                row["root"] = {"id": chain[-1], "state": blocked_chains.root_state(snapshot, chain[-1])}
        print(readfmt.envelope(rows, len(rows), False))
        return
    for item_id in ids:
        print(f"{read_view.text_row(snapshot, item_id)} <- {' '.join(ledger_graph.blockers(snapshot, item_id))}")
        if item_id in found:
            chain = found[item_id]
            print(f"  chain: {' -> '.join(chain)} [root {blocked_chains.root_state(snapshot, chain[-1])}]")


def graph(snapshot: Snapshot, as_json: bool, form: str | None = None) -> None:
    if as_json and form:
        raise QewError("ask for --json and --format separately, not both", 2)
    if as_json:
        for line in readfmt.ndjson({"item": a, kind: b} for a, kind, b in graph_render.edges(snapshot)):
            print(line)
        return
    print(graph_render.RENDERERS[form or "text"](snapshot, None), end="")


def _plain(text: str) -> str:
    """`text` with control characters other than newline replaced by spaces, for a terminal."""
    return "".join(" " if (ord(c) < 0x20 and c != "\n") or 0x7F <= ord(c) <= 0x9F else c for c in text)


def _epic_facts(snapshot: Snapshot, item_id: str, kids: list[str]) -> JsonObject:
    """Draft count, the next workable child and the completion command (None unless it would be accepted)."""
    progress = read_view.epic_progress(snapshot, item_id)
    ready = [k for k in ledger_graph.ready(snapshot) if snapshot.items[k].parent == item_id]
    facts: JsonObject = {
        **progress,
        "children_drafts": sum(1 for k in kids if snapshot.folds[k].state in (None, State.DRAFT)),
        "complete_command": f"qew complete {item_id}" if progress["completable"] else None,
    }
    if ready:
        first = snapshot.items[ready[0]]
        hidden = untrusted_text.findings(first.title)
        facts["next"] = {"id": ready[0], "priority": first.priority, "title": None if hidden else first.title}
    return facts


def _progress_text(snapshot: Snapshot, kids: list[str], facts: JsonObject, draft: bool) -> str:
    """`C/T completed[, D drafts]` over the children that are not closed, plus `(draft epic)`."""
    if "children_closed" in facts:
        done = facts["children_done"]
        text = f"{done}/{done + facts['children_open']} completed, {facts['children_closed']} closed, {facts['children_goals']} goals"
    else:
        states = [snapshot.folds[k].state for k in kids]
        text = f"{states.count(State.COMPLETED)}/{len(kids) - states.count(State.CLOSED)} completed"
    if facts["children_drafts"]:
        text += f", {facts['children_drafts']} drafts"
    return text + (" (draft epic)" if draft else "")


def _threaded(entries: list[dict[str, object]], by_id: dict[str, dict[str, object]]) -> list[tuple[int, dict[str, object]]]:
    """(depth, comment) with every reply right after its parent."""
    children: dict[str, list[dict[str, object]]] = {}
    roots: list[dict[str, object]] = []
    for entry in entries:
        parent = str(entry["reply_to"])
        if parent and parent in by_id:
            children.setdefault(parent, []).append(entry)
        else:
            roots.append(entry)
    ordered: list[tuple[int, dict[str, object]]] = []

    def walk(entry: dict[str, object], depth: int) -> None:
        ordered.append((depth, entry))
        for child in children.get(str(entry["id"]), []):
            walk(child, depth + 1)

    for root in roots:
        walk(root, 0)
    return ordered


def show(config: Config, snapshot: Snapshot, reference: str, as_json: bool) -> None:
    ledger = snapshot.ledger
    item_id = ledger.resolve(reference, list(snapshot.items))
    item = snapshot.items[item_id]
    folded = snapshot.folds[item_id]
    draft = folded.state in (None, State.DRAFT)
    kids = ledger_graph.children(snapshot).get(item_id, [])
    blocks = ledger_graph.blocks(snapshot).get(item_id, [])
    mirrors = [{"target": m["_target"], "number": m.get("number"), "url": m.get("url")} for m in ledger.load_mirrors(item_id)]
    evidence = [event.data for event in folded.evidence]
    evidence_retractions = [event.data for event in folded.evidence_retractions]
    comments = text_findings.comments_of(snapshot, item_id)
    findings = text_findings.item_findings(snapshot, item_id)
    epic = _epic_facts(snapshot, item_id, kids) if item.kind == Kind.EPIC else {}
    data = read_view.row_data(snapshot, item_id)
    data["author"] = ledger_author.author(snapshot, item_id) or "unknown"
    if tool := ledger_author.via(snapshot, item_id):
        data["via"] = tool
    links = read_view.link_urls(snapshot, item_id)
    data["draft"] = draft
    data.pop("text_findings", None)
    if findings:
        data["text_findings"] = findings
    data.update(epic)
    tree = attachments_after(snapshot.events[item_id])
    extra_assignees = assignees_after(snapshot.events[item_id])
    timeline = [e.data for e in sorted((e for e in snapshot.events[item_id] if e.type == "forge_timeline"), key=lambda e: e.id)]
    cross = external_references(item.body, *(str(c["text"]) for c in comments))
    reactions: dict[str, int] = next((m["reactions"] for m in ledger.load_mirrors(item_id) if m.get("reactions")), {})
    related = (
        ("blocked_by", [read_view.related(snapshot, n) for n in ledger_graph.blockers(snapshot, item_id)]),
        ("blocking", [read_view.related(snapshot, b) for b in blocks]),
        ("children", [read_view.related(snapshot, k) for k in kids]),
        ("links", links), ("approvals", show_history.approvals(snapshot.events[item_id])), ("evidence", evidence),
        ("evidence_retractions", evidence_retractions), ("mirrors", mirrors), ("comments", comments),
        ("attachments", [{"path": a.path, "size": a.size, "hash": a.digest} for a in tree.values()]),
        ("assignees", list(extra_assignees)), ("reactions", reactions), ("references", cross), ("timeline", timeline),
        ("evidence_ids", list(item.evidence)), ("evidence_absent", _absence_view(item.evidence_absent)), ("body", item.body),
    )
    for key, value in related:
        if value:
            data[key] = value
    extra, lines = show_lifecycle.extras(snapshot, item_id)
    data.update(extra)
    if snapshot.ledger.schema >= ledger_config.ACCEPTANCE_SCHEMA:
        from qew import plan_claim, plan_resume

        if acceptance := plan_resume.detail(snapshot, item_id, plan_claim.agreement(snapshot, item_id)):
            data["acceptance"] = acceptance
            if not as_json:
                lines.extend(plan_resume.lines(acceptance))
    if item.parent:
        data["parent"] = read_view.related(snapshot, item.parent)
    if as_json:
        print(readfmt.document(data))
        return
    print(read_view.text_row(snapshot, item_id))
    print(f"id: {item_id}")
    print(f"kind: {item.kind.value}")
    print(f"title: {untrusted_text.show(item.title).text}")
    print(f"state: {data['state']}")
    for line in show_history.release_lines(snapshot.events[item_id]):
        print(line)
    if folded.owner:
        print(f"owner: {folded.owner}")
    print(f"priority: {item.priority}")
    needs = [n if n in snapshot.items else f"{n} (missing)" for n in item.needs]
    for link in links:
        print(" ".join([f"{link['key']}: {link['item']}", *cast(list[str], link["urls"])]))
    print(f"author: {data['author']}" + (f" (via {data['via']})" if "via" in data else ""))
    for key in ("children_open", "children_done", "completable"):
        if key in data:
            print(f"{key}: {str(data[key]).lower() if isinstance(data[key], bool) else data[key]}")
    for key, values in (("parent", [item.parent] if item.parent else []), ("needs", needs), ("children", kids), ("blocks", blocks), ("labels", item.labels)):
        if values:
            print(f"{key}: {' '.join(values)}")
    for name, values in item.fields:
        print(f"field {name}: {', '.join(untrusted_text.show(v).text for v in values)}")
    if epic:
        print(f"progress: {_progress_text(snapshot, kids, epic, draft)}")
        if "next" in epic:
            print(f"next: {epic['next']['id']} p{epic['next']['priority']} {untrusted_text.show(snapshot.items[epic['next']['id']].title).text}")
        if epic["complete_command"]:
            print(f"complete: {epic['complete_command']}")
    for event in folded.evidence:
        print(f"evidence: {event.get('vcs')} {' '.join(event.get('change_ids'))}")
    for event in folded.evidence_retractions:
        reason = untrusted_text.show(str(event.get("reason"))).text
        print(f"evidence retracted: {event.get('vcs')} {event.get('change_id')} ({reason})")
    for mirror in mirrors:
        print(f"mirror: {mirror['target']} #{mirror['number']}")
    for line in lines:
        print(line)
    if item.evidence:
        print(f"evidence: {' '.join(item.evidence)}")
    if item.evidence_absent:
        print(f"evidence absent: {item.evidence_absent}")
    if extra_assignees:
        print(f"assignees: {' '.join(extra_assignees)}")
    if timeline:
        print("timeline:")
        for e in timeline:
            print("  " + " ".join(p for p in (str(e["when"]), str(e["who"]), str(e["kind"]), str(e.get("detail", ""))) if p))
    if cross:
        print(f"references: {' '.join(cross)}")
    if reactions:
        print("reactions: " + ", ".join(f"{name} {count}" for name, count in reactions.items()))
    if tree:
        print("attachments:")
        for path, row in sorted(tree.items()):
            print(f"  {path}  {row.size} bytes  {row.digest[:12]}")
    if comments:
        print("comments:")
        by_id = {str(entry["id"]): entry for entry in comments}
        for depth, entry in _threaded(comments, by_id):
            pad = "    " * depth
            mark = " (edited)" if entry["edited"] else ""
            print(f"  {pad}{entry['index']} @{_plain(str(entry['author']))} {entry['at']} [{str(entry['id'])[:9]}]{mark}:")
            body = "[deleted]" if entry["deleted"] else _plain(str(entry["text"])).rstrip("\n")
            for line in body.split("\n"):
                print(f"  {pad}    {line}")
    if findings:
        print("text findings:")
        for finding in findings:
            print(f"  {text_findings.where(finding)}: {text_findings.describe(finding)}")
    if item.body.strip():
        print("---")
        print(item.body.rstrip())
