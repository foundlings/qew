"""Eligibility and review receipts for the items a claim will actually reserve."""

from collections.abc import Sequence

from qew.errors import QewError
from qew.ledger_config import ACCEPTANCE_SCHEMA
from qew.ledger_store import Snapshot
from qew.plan_history import Current, current


LEGACY = Current(None, None, ())

def agreement(snapshot: Snapshot, item_id: str) -> Current:
    if snapshot.ledger.schema < ACCEPTANCE_SCHEMA:
        return LEGACY
    return current(snapshot.events[item_id])


def refusal(state: Current) -> str | None:
    if state.conflict:
        return "resolve the conflicting plan revisions"
    if state.terms is None:
        return None
    match state.terms["scope"]:
        case "goal":
            return "a goal is for planning. Choose a finishable delivery"
        case "exception":
            return "this is a capture exception. Define the delivery with qew plan amend"
        case "finishable":
            return None


def receipts(snapshot: Snapshot, targets: Sequence[str], reviewed: Sequence[str]) -> dict[str, str]:
    """Validate every revision before reserving anything, including during epic claims."""
    if snapshot.ledger.schema < ACCEPTANCE_SCHEMA and not reviewed:
        return {}
    found: dict[str, str] = {}
    offered = set(reviewed)
    for item_id in targets:
        state = agreement(snapshot, item_id)
        why = refusal(state)
        if why:
            raise QewError(f"cannot start {item_id}: {why}", 2)
        if state.revision:
            if state.revision not in offered:
                raise QewError(f"cannot start {item_id}: review the current revision with `qew plan review {item_id}` "
                               "and supply --reviewed REV for each delivery", 2)
            found[item_id] = state.revision
    if offered != set(found.values()) or len(offered) != len(reviewed):
        raise QewError("unexpected or repeated --reviewed revision. Review the current claim set again", 2)
    return found
