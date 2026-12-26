"""Claims whose pull request already merged: reported with the fix, never changed."""


from qew.ledger_event import State
from qew.ledger_store import Snapshot


def merged_pull_requests(snapshot: Snapshot, item_id: str) -> list[int]:
    """Only an outstanding delivery can leave a stale claim."""
    if snapshot.folds[item_id].state != State.CLAIMED:
        return []
    records = snapshot.closing_requests.get(item_id, ())
    return sorted({r["number"] for r in records if r.get("state") == "merged" and type(r.get("number")) is int})
