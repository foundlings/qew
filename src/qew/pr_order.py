"""Order one declared union using both dependency and child edges.

Sync sends parents first. Completion must finish children first, so a child needing
its own parent can block a landing even when each graph alone is acyclic.
"""

from collections.abc import Iterable
from graphlib import CycleError, TopologicalSorter

from qew.ledger_event import State
from qew.ledger_store import Snapshot


def landing_order(snapshot: Snapshot, items: Iterable[str], children: dict[str, list[str]]) -> tuple[list[str], dict[str, str]]:
    """Return the orderable deliveries and a reason for each delivery blocked by a cycle."""
    closing = dict.fromkeys(item for item in items if item in snapshot.items)
    active = {item for item in closing if snapshot.folds[item].state not in (State.COMPLETED, State.CLOSED)}
    graph: TopologicalSorter[str] = TopologicalSorter()
    for item in closing:
        before = (*snapshot.items[item].needs, *children.get(item, [])) if item in active else ()
        graph.add(item, *(other for other in before if other in active))
    try:
        graph.prepare()
    except CycleError:
        # Independent components can still land after an attested merge.
        pass
    order: list[str] = []
    while graph.is_active():
        batch = graph.get_ready()
        order.extend(batch)
        graph.done(*batch)
    stuck = active.difference(order)
    blocked: dict[str, str] = {}
    for item in sorted(stuck):
        waits = stuck.intersection((*snapshot.items[item].needs, *children.get(item, [])))
        blocked[item] = f"landing order cycle among needs and children blocks {item}, waiting on {' '.join(sorted(waits))}"
    return order, blocked
