"""The derived claim of an epic: in progress while a direct child is claimed, held by those children's actors.

Nothing here is stored. Only claimed non-epic items under it count, directly or through nested epics (not `needs`
edges); a completed or closed epic shows nothing derived.
"""

from collections.abc import ItemsView, Iterator, Mapping, ValuesView
from typing import override

from qew.ledger_event import State
from qew.ledger_item import Kind
from qew.ledger_store import Snapshot


def derive(snapshot: Snapshot) -> dict[str, tuple[State | None, tuple[str, ...]]]:
    """Every item's effective state and holders; only epics differ from their folded state."""
    held: dict[str, set[str]] = {}
    for item in snapshot.items.values():
        if item.kind == Kind.EPIC or snapshot.folds[item.id].state != State.CLAIMED:
            continue
        seen = {item.id}
        above = item.parent
        while above and above in snapshot.items and above not in seen:  # every epic above, through nested epics
            seen.add(above)
            held.setdefault(above, set()).add(snapshot.folds[item.id].owner)
            above = snapshot.items[above].parent
    result: dict[str, tuple[State | None, tuple[str, ...]]] = {}
    for item_id, item in snapshot.items.items():
        folded = snapshot.folds[item_id]
        holders = {folded.owner} if folded.owner else set()
        state = folded.state
        if item.kind == Kind.EPIC and state in (State.APPROVED, State.CLAIMED):
            holders |= held.get(item_id, set())
            state = State.CLAIMED if holders else State.APPROVED
        result[item_id] = (state, tuple(sorted(holders)))
    return result


type Derived = tuple[State | None, tuple[str, ...]]


class Lazy(Mapping[str, Derived]):
    """`derive` for a lazy snapshot, answered one item at a time: an item that is not an open epic reads only its own fold, an open epic
    walks the children its edge index names and reads only the claimed ones. Iterating every item falls back to `derive`."""

    def __init__(self, snapshot: Snapshot) -> None:
        self._snapshot = snapshot
        self._all: dict[str, Derived] | None = None

    @override
    def __getitem__(self, item_id: str) -> Derived:
        if self._all is not None:
            return self._all[item_id]
        snapshot = self._snapshot
        item, folded = snapshot.items[item_id], snapshot.folds[item_id]
        holders = {folded.owner} if folded.owner else set()
        state = folded.state
        if item.kind == Kind.EPIC and state in (State.APPROVED, State.CLAIMED):
            holders |= self._held(item_id)
            state = State.CLAIMED if holders else State.APPROVED
        return state, tuple(sorted(holders))

    def _held(self, epic: str) -> set[str]:
        """The owners of the claimed non-epic items below `epic`, through nested epics."""
        edges = self._snapshot.edges()
        if edges is None:
            return set(derive(self._snapshot)[epic][1])
        children = edges.children()
        held: set[str] = set()
        seen = {epic}
        pending = list(children.get(epic, []))
        while pending:
            child = pending.pop()
            if child in seen:
                continue
            seen.add(child)
            pending.extend(children.get(child, []))
            node = edges.nodes.get(child)
            if node is not None and node.claimed_by and self._snapshot.items[child].kind != Kind.EPIC:
                held.add(node.claimed_by)
        return held

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(self._snapshot.items)

    @override
    def __len__(self) -> int:
        return len(self._snapshot.items)

    def _everything(self) -> dict[str, Derived]:
        if self._all is None:
            self._all = derive(self._snapshot)
        return self._all

    @override
    def items(self) -> ItemsView[str, Derived]:
        return self._everything().items()

    @override
    def values(self) -> ValuesView[Derived]:
        return self._everything().values()
