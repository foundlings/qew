"""Apply a validated plan to the ledger: build every item, check the whole graph, then write.

Re-running the same plan adopts what an earlier run already wrote instead of creating it again: the first
event of each created item carries the plan's sha256 (`plan`), the entry key (`key`) and the plan's file
name (`source`). An event is written before its item file, so a run killed between the two leaves an
orphan event that the rerun adopts by writing the missing item file.
"""

from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
from typing import Any

from qew import evidence_backfill, evidence_resolve, attach_batch, comment_batch, graph_rules, ledger_fields, ledger_labels, ledger_config, plan_history, plan_policy, plan_terms
from qew.cmd_items import ledger_for
from qew.errors import QewError
from qew.jsontypes import JsonObject
from qew.ledger_config import Config
from qew.ledger_event import Event, State, fold, needs_after, parse_event
from qew.ledger_ids import LETTER_JUMP, letter_rank, letters_head, next_id, valid_id
from qew.ledger_item import DEFAULT_PRIORITY, Item, Kind, from_header
from qew.ledger_store import Ledger, Snapshot, actor, now
from qew.plan_file import KEY_SOURCE, Entry, Plan
from qew.requester import require_quote

SCHEMA_VERSION = 1
_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Quoted:
    """Released on a human's quoted words."""

    quote: str


@dataclass(frozen=True)
class Queued:
    """Filed straight into the queue by an agent (no quote); the creator is recorded on the approval."""


@dataclass(frozen=True)
class Drafted:
    """A draft a human asked for; only a human's quote releases it."""


type Release = Quoted | Queued | Drafted


@dataclass(frozen=True)
class Planned:
    entry: Entry
    item: Item
    release: Release
    events: list[Event] | None  # imported history, else None
    terms: plan_terms.Terms | None
    adopted: str | None = None  # None (new), "item" (already complete) or "events" (orphan events, item file missing)
    attachments: tuple[attach_batch.Request, ...] = ()  # files the plan entry brings along
    comments: tuple[comment_batch.Row, ...] = ()  # discussion the plan entry brings along

    @property
    def state(self) -> str:
        return "draft" if isinstance(self.release, Drafted) else "approved"


def _marker(first_event: JsonObject) -> tuple[str, str, str] | None:
    """(plan digest, key, source) of a canonical provenance marker, else None: lookalikes are not provenance."""
    plan, key, source = first_event.get("plan"), first_event.get("key"), first_event.get("source")
    if isinstance(plan, str) and _DIGEST.fullmatch(plan) and isinstance(key, str) and key and isinstance(source, str):
        return plan, key, source
    return None


def _first_event(directory: Path) -> JsonObject | None:
    try:
        first = min((path for path in directory.iterdir() if path.suffix == ".json"), default=None)
    except OSError as error:
        raise QewError(f"cannot list {directory}: {error}", 1) from None
    if first is None:
        return None
    try:
        text = first.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise QewError(f"cannot read {first}: {error}", 1) from None
    return parse_event(first.stem, text, str(first)).data


def _markers(ledger: Ledger) -> dict[str, tuple[str, str, str]]:
    """item id -> marker, for every item (or orphan event directory) whose first event carries one."""
    found: dict[str, tuple[str, str, str]] = {}
    if ledger.events_dir.is_dir():
        for directory in ledger.homes_in(ledger.events_dir):
            first = _first_event(directory)
            marker = _marker(first) if first else None
            if marker:
                found[directory.name] = marker
    return found


def _adoptions(ledger: Ledger, plan: Plan) -> dict[str, str]:
    """key -> id of items an earlier run of this very plan created; refuses ambiguous or revised plans."""
    keys = {entry.key for entry in plan.entries}
    same: dict[str, list[str]] = {}
    revised: list[str] = []
    for item_id, (digest, key, source) in _markers(ledger).items():
        if key not in keys:
            continue
        if digest == plan.digest:
            same.setdefault(key, []).append(item_id)
        elif plan.source != "-" and source == plan.source:
            revised.append(item_id)
    for key, ids in same.items():
        if len(ids) > 1:
            raise QewError(f"ambiguous: entry `{key}` of this plan already exists as {' and '.join(sorted(ids))}", 2)
    if revised and plan.source == KEY_SOURCE:
        raise QewError(f"key `{next(iter(keys))}` already filed {' '.join(sorted(revised))} with different content; "
                       "use another key for different work", 2)
    if revised:
        raise QewError(
            f"plan revision mismatch: {plan.source} changed since it created {' '.join(sorted(revised))}; "
            "finish that work or file the new plan under another name",
            2,
        )
    return {key: ids[0] for key, ids in same.items()}


def _release(entry: Entry, default_quote: str | None, draft: bool) -> Release:
    """How this entry is filed: on a human's words, straight into the queue (the default), or as a draft a human asked for
    (`--draft`, or `approved: false` on the entry)."""
    spec = entry.spec
    own = spec.get("quote")
    verified = require_quote(own, f"{entry.label} quote") if own is not None else None
    if draft:
        if spec.get("approved") is True:
            raise QewError(f"{entry.label}: approved: true conflicts with --draft, which files every item as a draft", 2)
        return Drafted()
    if verified is None and default_quote is not None:
        verified = require_quote(default_quote)
    if spec.get("approved") is True and verified is None:
        raise QewError(f"{entry.label}: approved: true needs a quote (its own or --quote)", 2)
    if spec.get("approved") is False:
        return Drafted()
    return Quoted(verified) if verified is not None else Queued()


def _credit(entry: dict[str, Any], as_author: str) -> dict[str, Any]:
    """`--as NAME`: the entry's events are by NAME, and the actor the file named (the tool) is kept as `via`."""
    actor_name = entry.get("actor")
    if not as_author or actor_name == as_author:
        return entry
    return {**entry, "actor": as_author, **({"via": actor_name} if isinstance(actor_name, str) and "via" not in entry else {})}


def _import_events(item: Item, spec: JsonObject, as_author: str = "") -> list[Event]:
    """The item's own events from an import file, validated as a whole before anything is written."""
    raw = spec.get("events")
    if not isinstance(raw, list) or not raw:
        raise QewError(f"{item.id}: --import needs a non-empty `events` list", 2)
    events = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise QewError(f"{item.id}: event {index} is not an object", 2)
        if entry.get("type") in ("plan_amended", "observation") or any(key in entry for key in ("terms", "reviewed_revision", "observations")):
            raise QewError(f"{item.id}: imported event {index} cannot grant acceptance or review authority", 2)
        events.append(parse_event(f"{index:06d}", json.dumps(_credit(entry, as_author)), f"{item.id} event {index}"))
    folded = fold(events)
    if folded.errors:
        raise QewError(f"{item.id}: {folded.errors[0]}", 2)
    if folded.state == State.COMPLETED and item.kind != Kind.EPIC and not folded.evidence and not folded.imported:
        raise QewError(f"{item.id}: completed without evidence or import provenance", 2)
    return events


def prepare(
    ledger: Ledger, plan: Plan, default_quote: str | None, draft: bool, import_events: bool, mark: bool, as_author: str = ""
) -> list[Planned]:
    """Every entry built and every rule checked; nothing has been written."""
    if draft and default_quote is not None:
        raise QewError("--draft files drafts; a --quote would release them (give one or the other)", 2)
    snapshot = ledger.snapshot()
    existing = list(snapshot.items)
    adopted = _adoptions(ledger, plan) if mark else {}
    for adopted_id in adopted.values():
        if adopted_id not in existing:
            existing.append(adopted_id)  # an orphan's id is in use even though no item file shows it yet
    taken = {name.lower() for name in existing}  # ids in use, for the explicit-id collision check
    ids: dict[str, str] = {}
    for entry in plan.entries:
        if entry.key in adopted:
            ids[entry.key] = adopted[entry.key]
            continue
        imported = entry.spec.get("id")
        if imported is not None:
            if not valid_id(imported):
                raise QewError(f"{entry.label}: `{imported}` is not a valid id", 2)
            if imported.lower() in taken:
                raise QewError(f"{entry.label}: item {imported} already exists", 2)
            kind = entry.spec.get("kind", "issue")
            if not import_events and ledger.id_modes[kind] == "letters" and re.fullmatch(r"[A-Z]+", imported):
                known = [*existing, *ids.values()]
                head = letters_head(known)
                if head is not None and letter_rank(imported) - letter_rank(head) > LETTER_JUMP:
                    expected = next_id("letters", known)
                    raise QewError(f"{entry.label}: {kind} ids run in letter order, so {imported} is far past the end of the sequence; "
                                   f"the next is {expected} (leave the id out, or ask `qew next-id --kind {kind}`)", 2)
            ids[entry.key] = imported
            taken.add(imported.lower())

    # Reserve every explicit name first, including names later in the file.
    reserved = existing + list(ids.values())
    latest: dict[str, str] = {}
    for entry in plan.entries:
        if entry.key in ids:
            continue
        kind = entry.spec.get("kind", "issue")
        candidate = ledger.new_id(kind, reserved + list(latest.values()))
        while candidate.lower() in taken:  # an explicit spelling in another case
            reserved.append(candidate)
            candidate = ledger.new_id(kind, reserved + list(latest.values()))
        ids[entry.key] = latest[kind] = candidate
        taken.add(candidate.lower())

    def reference(value: str) -> str:
        # `@ref` names an entry; a bare id may be an item already in the ledger or an explicit `id` of this plan.
        return ids[value[1:]] if value.startswith("@") else ledger.resolve(value, list(dict.fromkeys(existing + list(ids.values()))))

    mode = plan_policy.policy(ledger)
    planned: list[Planned] = []
    for entry in plan.entries:
        spec = entry.spec
        if "events" in spec and not import_events:
            raise QewError(f"{entry.label}: `events` in a file are accepted only with --import", 2)
        ledger_labels.require_valid(spec.get("labels", []))
        header = {
            "id": ids[entry.key],
            "kind": spec.get("kind", "issue"),
            "title": spec["title"],
            "parent": reference(spec["parent"]) if spec.get("parent") else "",
            "needs": " ".join(reference(need) for need in spec.get("needs", [])),
            "labels": " ".join(spec.get("labels", [])),
            "fields": ledger_fields.encode(ledger_fields.normalise(spec.get("fields", {}), f"{entry.label}: fields")),
            "owner": "",
            "priority": str(spec.get("priority", DEFAULT_PRIORITY)),
            "created": spec.get("created") or now(),
        }
        if spec.get("discovered_from"):
            header["discovered_from"] = reference(spec["discovered_from"])
        item = from_header(header, spec.get("body") or "", entry.label)
        present = snapshot.items.get(item.id)
        how = None
        if entry.key in adopted:
            how = "item" if present else "events"
            item = present or item
        terms = None
        if how == "events" and mode is not None:
            # An interrupted plan already committed the revision and its creation instant.
            original = ledger.load_events(item.id)
            state = plan_history.current(original)
            if state.conflict:
                raise QewError(f"{item.id}: competing plan revisions on an incomplete item", 1)
            terms = state.terms
            if not original:
                raise QewError(f"{item.id}: missing creation event during plan adoption", 1)
            if not spec.get("created"):
                item = replace(item, created=original[0].at)
        if how is None:
            if import_events and not any(key in spec for key in plan_terms.FIELDS):
                terms = plan_policy.imported(ledger).get("terms")
            else:
                terms = plan_policy.intake(spec, mode, f"{entry.label} ({entry.key})")
        planned.append(
            Planned(
                entry,
                item,
                Drafted() if import_events else _release(entry, default_quote, draft),
                _import_events(item, spec, as_author) if import_events else None,
                terms,
                how,
                tuple(attach_batch.Request(item.id, Path(row["source"]), row.get("name"), entry.label) for row in spec.get("attachments", [])),
                tuple(comment_batch.row(raw, item.id, f"{entry.label} comment {n}") for n, raw in enumerate(spec.get("comments", []), 1)),
            )
        )
    fresh = {p.item.id: p.item for p in planned}
    if import_events and mode == "required":
        aliases = ledger.aliases()
        for p in planned:
            needs = needs_after(p.item.needs, p.events or [])
            if not all(isinstance(n, str) for n in needs):
                raise QewError(f"{p.entry.label}: an imported edge needs an item id", 2)
            fresh[p.item.id] = replace(p.item, needs=tuple(aliases.canonical(n) for n in needs))
    if all(not item.needs and not item.parent and item_id not in snapshot.items for item_id, item in fresh.items()):
        graph_rules.validate_edges(fresh, list(fresh))  # new items with no edge cannot join a cycle: the ledger is not read for them
    else:
        graph_rules.validate_edges(_edge_view(snapshot, fresh), list(fresh))
    if mode == "required":
        proposed = {p.item.id: p.terms for p in planned if p.adopted != "item"}
        added = {key: fresh[key].needs for key in proposed if fresh[key].needs}
        plan_policy.check_needs(snapshot, added, proposed)
    attach_batch.plan(ledger, [request for p in planned for request in p.attachments])  # refuse a bad file before any write
    comment_batch.plan(ledger, [found for p in planned for found in p.comments])  # and a bad comment
    return planned


def _edge_view(snapshot: Snapshot, fresh: dict[str, Item]) -> dict[str, graph_rules.Edged]:
    """Every item as the edge rules read it: from the edge index when the snapshot has one (no item is read), else from the items."""
    edges = snapshot.edges()
    if edges is None:
        return {**snapshot.items, **fresh}
    view: dict[str, graph_rules.Edged] = {item_id: graph_rules.Edges(item_id, Kind(node.kind), node.parent, node.needs) for item_id, node in edges.nodes.items()}
    view.update(fresh)
    return view


def operations(planned: list[Planned]) -> list[JsonObject]:
    """The writes a run would do, in apply order: create (or adopt), then each item's parent and needs."""
    keys = {p.item.id: p.entry.key for p in planned}
    steps: list[JsonObject] = []
    for p in planned:
        if p.adopted:
            steps.append({"op": "adopt", "ref": p.entry.key, "id": p.item.id, "title": p.item.title})
        else:
            steps.append({"op": "create", "ref": p.entry.key, "kind": p.item.kind.value, "title": p.item.title, "draft": isinstance(p.release, Drafted)})
        if p.item.parent:
            steps.append({"op": "parent", "ref": p.entry.key, "parent": keys.get(p.item.parent, p.item.parent)})
        for need in p.item.needs:
            steps.append({"op": "need", "ref": p.entry.key, "needs": keys.get(need, need)})
    return steps


def apply(
    config: Config,
    plan: Plan,
    quote: str | None,
    draft: bool = False,
    import_events: bool = False,
    mark: bool = True,
    as_json: bool = False,
    dry_run: bool = False,
    as_author: str = "",
) -> list[str]:
    ledger = ledger_for(config)
    planned = prepare(ledger, plan, quote, draft, import_events, mark and not import_events, as_author)
    if dry_run:
        steps = operations(planned)
        if as_json:
            return [json.dumps({"schema_version": SCHEMA_VERSION, "plan_sha256": plan.digest, "operations": steps})]
        return [_describe(step) for step in steps]
    for p in planned:
        if p.adopted == "item":
            continue
        if p.events is not None:
            ledger.write_item(p.item)
            for index, event in enumerate(p.events):
                data = {**event.data, "terms": p.terms} if index == 0 and p.terms else event.data
                ledger.append_event(p.item.id, event.type, at=event.at, by=event.actor, **data)
            continue
        if p.adopted != "events":
            extra: JsonObject = {"plan": plan.digest, "key": p.entry.key, "source": plan.source} if mark else {}
            if p.terms is not None:
                extra["terms"] = p.terms
            if ledger.schema >= ledger_config.ACCEPTANCE_SCHEMA and not p.entry.spec.get("created"):
                extra["at"] = p.item.created
            match p.release:
                case Quoted(quote):
                    ledger.append_event(p.item.id, "approved", quote=quote, **extra)
                case Queued():
                    ledger.append_event(p.item.id, "approved", filed_by=actor(), **extra)
                case Drafted():
                    ledger.append_event(p.item.id, "drafted", **extra)
        ledger.write_item(p.item)
    imported = {p.item.id for p in planned if p.events is not None}
    if imported:  # imported history shows its proof in the item header like a live completion: ids that landed, else `historical`
        evidence_backfill.apply(ledger, [f for f in evidence_backfill.plan(ledger.snapshot(), evidence_resolve.resolver(config)) if f.item_id in imported])
    requests = [request for p in planned for request in p.attachments]
    if requests:
        attach_batch.apply(ledger, attach_batch.plan(ledger, requests))
    rows = [found for p in planned for found in p.comments]
    if rows:
        comment_batch.apply(ledger, comment_batch.plan(ledger, rows))
    if as_json:
        return [json.dumps({"created": {p.entry.key: p.item.id for p in planned}, "adopted": [p.entry.key for p in planned if p.adopted]})]
    lines = []
    for p in planned:
        if p.events is not None:
            state = fold(p.events).state
            lines.append(f"{p.item.id} {state.value if state else '?'} {p.item.title}")
        else:
            lines.append(f"{p.item.id} {p.state} {p.item.title}")
    return lines


def _describe(step: JsonObject) -> str:
    if step["op"] == "create":
        return f"create {step['ref']} {step['kind']} {step['title']!r}" + (" draft" if step["draft"] else "")
    if step["op"] == "adopt":
        return f"adopt {step['ref']} {step['id']}"
    if step["op"] == "parent":
        return f"parent {step['ref']} -> {step['parent']}"
    return f"need {step['ref']} -> {step['needs']}"
