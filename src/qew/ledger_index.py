"""The edge index: who is whose parent, who needs whom, who holds a claim, kept so a write verb need not parse the ledger to ask.

`complete` asks which items are children of an epic and which a completed item releases; `start` counts the claims its actor holds.
Those are questions about every item's parent, needs and claim, and answering them from the full snapshot parses 28,000 items (5 s,
three times for `complete`). This keeps one small record per item in `.qew/index.json` (local, rebuildable, never committed).

A record is trusted only while the signature of what it was read from is unchanged: the item file (mtime, size, inode) and the item's
events directory (mtime, inode: a new event is a new file there). Both are statted on every use (two stats per item, about 0.5 s for
28,000 items), and an item whose signature moved, or that is new, is read again through the lazy snapshot, so a qew write, a hand edit
and a git merge are all seen. A signature younger than `RACY_NS` is read again next time (a second change in the same timestamp tick
would go unseen). Without a file, or when most items changed, the full snapshot builds every record at once. A damaged file or
a format change is a miss: the records are read again from the ledger, never an error. An item that cannot be read is not skipped
(an epic would look finished without the child that is broken): the full snapshot is built, and it names the damage. An item that
carries old ids (aliases) is signed by every events directory it has. With nowhere to store the index (no `.qew`, or
`QEW_NO_CACHE=1`) it is built from the full snapshot each time, in memory.
"""

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from qew.errors import QewError
from qew.ledger_event import Event, Folded, State
from qew.ledger_item import Item

FORMAT = 5
FILE = "index.json"
RACY_NS = 2_000_000_000
REBUILD_FROM = 2000  # more changed items than this are cheaper to read through the full snapshot
RACY = "r"

type Read = Callable[[str], tuple[Item, list[Event], Folded]]


@dataclass(frozen=True)
class Node:
    parent: str
    needs: tuple[str, ...]
    claimed_by: str  # the owner of a claim, "" when the item is not claimed
    discovered_from: str = ""
    duplicate_of: str = ""  # what a closed item names as its original
    superseded_by: str = ""  # what a closed item names as its replacement
    title: str = ""  # what `qew search` looks at: no item file is read to search
    labels: tuple[str, ...] = ()
    fields: tuple[tuple[str, tuple[str, ...]], ...] = ()
    priority: int = 0
    open_to_search: bool = False  # the item has left draft: unapproved text is reachable only through `qew triage`
    kind: str = ""  # what a mirror's `select` and `qew sync` ask without reading the item
    state: str = ""  # the folded state ("" for an item that has none yet)
    last_event: str = ""  # the id of the newest event: a mirror whose `synced_event` differs has an update pending
    watched: bool = False  # carries an open divergence or a provisional claim: the only items `qew status` has to fold


class LedgerIndex:
    def __init__(self, nodes: dict[str, Node]) -> None:
        self.nodes = nodes
        self._children: dict[str, list[str]] | None = None
        self._blocks: dict[str, list[str]] | None = None
        self._discovered: dict[str, list[str]] | None = None

    def children(self) -> dict[str, list[str]]:
        """Parent -> its children, sorted: what `ledger_graph.children` builds from every item."""
        if self._children is None:
            found: dict[str, list[str]] = {}
            for item_id, node in self.nodes.items():
                if node.parent:
                    found.setdefault(node.parent, []).append(item_id)
            self._children = {parent: sorted(ids) for parent, ids in found.items()}
        return self._children

    def blocks(self) -> dict[str, list[str]]:
        """Need -> the items that need it, sorted: what `ledger_graph.blocks` builds from every item."""
        if self._blocks is None:
            found: dict[str, list[str]] = {}
            for item_id, node in self.nodes.items():
                for need in node.needs:
                    found.setdefault(need, []).append(item_id)
            self._blocks = {need: sorted(ids) for need, ids in found.items()}
        return self._blocks

    def claims_of(self, who: str) -> int:
        return sum(1 for node in self.nodes.values() if node.claimed_by == who)

    def discovered(self) -> dict[str, list[str]]:
        """Origin -> the items filed from it, sorted."""
        if self._discovered is None:
            found: dict[str, list[str]] = {}
            for item_id, node in self.nodes.items():
                if node.discovered_from:
                    found.setdefault(node.discovered_from, []).append(item_id)
            self._discovered = {origin: sorted(ids) for origin, ids in found.items()}
        return self._discovered

    def closed_links(self, item_id: str) -> dict[str, list[str]]:
        """The closed items naming `item_id` as their original (`duplicate_of`) or replacement (`superseded_by`), sorted."""
        return {
            "duplicate_of": sorted(other for other, node in self.nodes.items() if node.duplicate_of == item_id),
            "superseded_by": sorted(other for other, node in self.nodes.items() if node.superseded_by == item_id),
        }


def _node(item: Item, folded: Folded, events: list[Event]) -> Node:
    closure = folded.closure
    return Node(item.parent, tuple(item.needs), folded.owner if folded.state == State.CLAIMED and folded.owner else "", item.discovered_from,
                str(closure.get("duplicate_of") or "") if closure is not None else "", str(closure.get("superseded_by") or "") if closure is not None else "",
                item.title, tuple(item.labels), tuple((name, tuple(values)) for name, values in item.fields), item.priority,
                folded.state not in (None, State.DRAFT), item.kind.value, folded.state.value if folded.state else "", events[-1].id if events else "",
                bool(folded.divergences) or any(event.type in ("claimed", "claim_lost") and event.get("provisional") for event in events))


def _signature(path: Path, directory: bool) -> tuple[str, int]:
    """(signature, mtime_ns) of a path, or ("-", 0) when it is missing."""
    try:
        status = os.stat(path)
    except OSError:
        return "-", 0
    ident = f"{status.st_mtime_ns}:{status.st_ino}" if directory else f"{status.st_mtime_ns}:{status.st_size}:{status.st_ino}"
    return ident, status.st_mtime_ns


def _restore(path: Path) -> tuple[dict[str, list[object]], str] | None:
    """(records, the commit they were read at, "" when it is not known)."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if document["format"] != FORMAT or not isinstance(document["records"], dict):
            return None
        head = document.get("head", "")
        return {str(item_id): list(record) for item_id, record in document["records"].items()}, head if isinstance(head, str) else ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _persist(path: Path, records: dict[str, list[object]], head: str) -> None:
    if not path.parent.is_dir():
        return
    temporary = path.with_name(f".{FILE}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps({"format": FORMAT, "head": head, "records": records}, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)  # a read-only `.qew` keeps no index; every use reads the records again


def _record(item_signature: str, events_signature: str, racy: bool, node: Node) -> list[object]:
    return [item_signature, events_signature, RACY if racy else "", node.parent, list(node.needs), node.claimed_by, node.discovered_from,
            node.duplicate_of, node.superseded_by, node.title, list(node.labels), [[name, list(values)] for name, values in node.fields], node.priority,
            node.open_to_search, node.kind, node.state, node.last_event, node.watched]


def _usable(record: list[object] | None, item_signature: str, events_signature: str) -> Node | None:
    """The record's node when it was read from exactly these files and was not racy."""
    if record is None or len(record) != 18 or record[0] != item_signature or record[1] != events_signature or record[2] == RACY:
        return None
    return _node_of(record)


def _node_of(record: list[object] | None) -> Node | None:
    """The record's node, whatever it was read from; None when the record is damaged."""
    if record is None or len(record) != 18:
        return None
    parent, needs, claimed, discovered, duplicate, superseded, title, labels, fields, priority, open_to_search, kind, state, last_event, watched = record[3:18]
    if (not isinstance(parent, str) or not isinstance(needs, list) or not all(isinstance(text, str) for text in (claimed, discovered, duplicate, superseded, title))
            or not isinstance(labels, list) or not isinstance(fields, list) or not isinstance(priority, int) or not isinstance(open_to_search, bool) or not isinstance(watched, bool)
            or not all(isinstance(text, str) for text in (kind, state, last_event))):
        return None
    try:
        kept_fields = tuple((str(name), tuple(str(value) for value in values)) for name, values in fields)
    except (TypeError, ValueError):
        return None
    return Node(parent, tuple(str(need) for need in needs), str(claimed), str(discovered), str(duplicate), str(superseded), str(title),
                tuple(str(label) for label in labels), kept_fields, priority, open_to_search, str(kind), str(state), str(last_event), watched)


@dataclass(frozen=True)
class Commits:
    """What the index asks of the ledger's version control: its commit now, and the files two commits differ in."""

    tip: Callable[[], str]
    changed: Callable[[str, str], list[str] | None]
    canonical: Callable[[str], str]  # an old id to the id that carries it now
    quiet: Callable[[], bool]  # no writer holds the ledger: what is on disk is a committed state
    tip_ns: Callable[[str], int]  # when a commit was made


def _touched(paths: list[str], known: set[str], canonical: Callable[[str], str]) -> set[str]:
    """The items whose files these ledger-relative paths are (items/ID/..., events/_xx/ID/..., an old id counted as its item)."""
    found: set[str] = set()
    for path in paths:
        parts = path.split("/")
        for name in parts[1:3]:
            if canonical(name) in known:
                found.add(canonical(name))
                break
    return found


def current(store: Path | None, ids: list[str], item_file: Callable[[str], Path], events_dirs: Callable[[str], list[Path]], read: Read,
            full: Callable[[], tuple[Mapping[str, Item], Mapping[str, Folded], Mapping[str, list[Event]]]], commits: Commits | None = None) -> LedgerIndex:
    """The index of these items as the files say now. `read` is the lazy reader of one item; `full` builds the whole snapshot and
    returns its (items, folds): used when there is nothing stored, too much changed, or an item cannot be read (it raises then).

    With `commits` the records are trusted for as long as the ledger stands on the commit they were read at, and a moved commit
    names the items to read again: no stat per item. Without a known commit each item's files are statted."""
    path = None if store is None else store / FILE
    restored = _restore(path) if path is not None else None
    stored, stored_head = restored if restored is not None else ({}, "")
    head = commits.tip() if commits is not None and path is not None else ""
    now = time.time_ns()
    signed: dict[str, tuple[str, str, bool]] = {}
    nodes: dict[str, Node] = {}
    stale: list[str] = []
    touched: set[str] | None = None
    if commits is not None and head and stored_head and stored:
        paths = [] if head == stored_head else commits.changed(stored_head, head)
        touched = None if paths is None else _touched(paths, set(ids), commits.canonical)
    if touched is not None:
        for item_id in ids:
            record = stored.get(item_id)
            kept = None if item_id in touched or record is None or record[2] == RACY else _node_of(record)  # racy: read while a writer held the lock
            if kept is None:
                stale.append(item_id)
            else:
                nodes[item_id] = kept
    else:
        quiet = commits is None or commits.quiet()
        since = 0 if quiet or commits is None or not head else commits.tip_ns(head) - RACY_NS  # files this new may be a write not yet committed
        for item_id in ids:
            item_signature, item_time = _signature(item_file(item_id), False)
            homes = [_signature(home, True) for home in events_dirs(item_id)]
            events_signature = "|".join(signature for signature, _ in homes)
            newest = max([item_time, *(moment for _, moment in homes)])
            signed[item_id] = (item_signature, events_signature, newest > now - RACY_NS or (since > 0 and newest >= since))
            kept = _usable(stored.get(item_id), item_signature, events_signature)
            if kept is None:
                stale.append(item_id)
            else:
                nodes[item_id] = kept
    if stale:
        if len(stale) > REBUILD_FROM or not stored:
            items, folds, logs = full()
            for item_id in stale:
                nodes[item_id] = _node(items[item_id], folds[item_id], logs[item_id])
        else:
            for item_id in stale:
                try:
                    item, events, folded = read(item_id)
                except QewError:
                    items, folds, logs = full()  # raises the damage by name; if the damage was only a write in flight, this is a sound snapshot
                    for again in stale:
                        nodes[again] = _node(items[again], folds[again], logs[again])
                    break
                nodes[item_id] = _node(item, folded, events)
    if path is not None:
        quiet = commits is None or commits.quiet()
        if touched is not None:
            # an item read while a writer held the lock may be a state that is rolled back: marked, it is read again next time
            records = {item_id: stored[item_id] if item_id in stored and item_id not in stale else _record("-", "-", not quiet, nodes[item_id]) for item_id in ids}
            trusted = head
        else:
            records = {item_id: _record(*signed[item_id], nodes[item_id]) for item_id in ids}
            trusted = head
        if trusted == "" and stored_head:
            pass  # never replace a known commit with nothing: the next reader can still diff from it
        elif head != stored_head or records != stored:
            _persist(path, records, trusted)
    return LedgerIndex(nodes)


class Lazy:
    """The index of a lazy snapshot, built the first time a question needs it: evidence reads no edges and must not pay for them."""

    def __init__(self, build: Callable[[], LedgerIndex]) -> None:
        self._build = build
        self._value: LedgerIndex | None = None

    def get(self) -> LedgerIndex:
        if self._value is None:
            self._value = self._build()
        return self._value
