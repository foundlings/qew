"""What must be true of the covered items before a pull request may merge.

Pure over the ledger and the code repo: it never calls a forge.
"""

from collections.abc import Sequence

from qew import code_vcs, ledger_graph, observations, plan_claim
from qew.errors import QewError
from qew.ledger_config import Config
from qew.ledger_event import Event, State
from qew.ledger_item import Kind
from qew.ledger_store import Snapshot
from qew.pr_record import CLOSED_STATES, PrRecord


def open_work(states: dict[str, State], record: PrRecord) -> list[str]:
    """The covered items that still have to be completed."""
    return [item_id for item_id in (record.items if record.closing is None else record.closing) if states[item_id] not in CLOSED_STATES]


def delivering(states: dict[str, State], record: PrRecord) -> list[str]:
    """The covered items someone is working on: only these can have delivered anything through the head."""
    return [item_id for item_id in (record.items if record.closing is None else record.closing) if states[item_id] == State.CLAIMED]


def open_children(snapshot: Snapshot, record: PrRecord, states: dict[str, State]) -> dict[str, list[str]]:
    """Claimed covered items with children that are neither finished nor covered by this same pull request."""
    covered = set(record.items)
    kids = ledger_graph.children(snapshot)
    found: dict[str, list[str]] = {}
    for item_id in delivering(states, record):
        blocking = [k for k in kids.get(item_id, []) if snapshot.folds[k].state not in CLOSED_STATES and k not in covered]
        if blocking:
            found[item_id] = blocking
    return found


def refuse_open_children(snapshot: Snapshot, record: PrRecord, states: dict[str, State]) -> None:
    found = open_children(snapshot, record, states)
    if found:
        shown = "; ".join(f"{item_id} has open children {' '.join(kids)}" for item_id, kids in found.items())
        raise QewError(f"pr #{record.number} cannot merge half-done work: {shown}", 2)


def evidence_covers(config: Config, events: Sequence[Event], head_sha: str) -> bool:
    """True when some recorded change is the pull request head or one of its ancestors.

    A change the checkout cannot resolve (an ambiguous short id, an unfetched head) does not end the search: a later event may
    cover the head. Only when none does, the first such failure is the refusal, naming the change and the VCS's own reason."""
    kind = code_vcs.detect(config.root)
    failure: str | None = None
    for event in events:
        if event.get("vcs") != kind:
            continue
        for change in event.get("change_ids"):
            try:
                if code_vcs.is_ancestor(config.root, kind, change, head_sha):
                    return True
            except QewError as error:
                failure = failure or f"cannot check evidence `{change}` against head {head_sha[:12]}: {error}"
    if failure:
        raise QewError(failure, 4)
    return False


def refuse_missing_evidence(config: Config, snapshot: Snapshot, record: PrRecord, states: dict[str, State], head_sha: str) -> None:
    missing = [
        item_id
        for item_id in delivering(states, record)
        if snapshot.items[item_id].kind != Kind.EPIC
        and not evidence_covers(config, snapshot.folds[item_id].evidence, head_sha)
    ]
    if missing:
        hints = "; ".join(f"qew evidence {item_id} --change CHANGE" for item_id in missing)
        raise QewError(
            f"pr #{record.number} head {head_sha[:12]} is not covered by recorded evidence of {' '.join(missing)} ({hints})", 2
        )


def require_declared(config: Config, snapshot: Snapshot, record: PrRecord, head_sha: str) -> None:
    """Only a closes declaration promises delivery. Recheck each member against its own head."""
    if record.closing is None:
        return
    with code_vcs.remembering():
        for item in record.closing:
            require_results(config, snapshot, item, head_sha)


def require_results(config: Config, snapshot: Snapshot, item: str, head_sha: str | None, *, landed: bool = False) -> list[str] | None:
    """Return the observed changes, [] for an epic or None for legacy work. Only offline preflight may lack a head."""
    agreement = plan_claim.agreement(snapshot, item)
    if not agreement.heads:
        return None
    if why := plan_claim.refusal(agreement):
        raise QewError(f"cannot complete {item}: {why}", 2)
    folded = snapshot.folds[item]
    if folded.state in CLOSED_STATES:
        raise QewError(f"{item} is already finished. Change its link to --related or remove it before merging", 2)
    if folded.state != State.CLAIMED:
        raise QewError(f"cannot complete {item}: claim the reviewed delivery first", 2)
    if snapshot.items[item].kind == Kind.EPIC:
        observations.require(snapshot, item)
        return []
    # All checks must cite one event, so the first check identifies the only possible candidate.
    first = observations.latest(snapshot, item, agreement).get(1)
    ref = first[0].get("evidence_ref") if first else None
    event = next((e for e in folded.evidence if e.id == ref), None)
    if event is None:
        raise QewError(f"cannot complete {item}: record passing results on the pull request's changes with qew evidence", 2)
    vcs = code_vcs.detect(config.root)
    if event.get("vcs") != vcs:
        raise QewError(f"cannot complete {item}: evidence uses {event.get('vcs')} but this checkout is {vcs}", 3)
    if head_sha is not None and not code_vcs.valid_change(vcs, head_sha):
        raise QewError(f"cannot complete {item}: invalid pull request head", 4)
    changes: list[str] = event.get("change_ids")
    try:
        commits = observations.resolve(config, changes, landed=landed)
        if head_sha is not None and not all(commit == head_sha or code_vcs.is_ancestor(config.root, vcs, commit, head_sha)
                                            for commit in commits):
            raise QewError(f"observed changes do not all belong to head {head_sha[:12]}", 2)
    except QewError as error:
        raise QewError(f"cannot complete {item}: {error}", error.exit_code) from error
    observations.require(snapshot, item, event, commits)
    return changes
