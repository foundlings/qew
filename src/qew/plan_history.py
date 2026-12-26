"""Acceptance revisions form a graph. Two edits to the same predecessor remain separate heads."""

from collections.abc import Sequence
from dataclasses import dataclass

from qew import plan_terms
from qew.errors import QewError
from qew.ledger_event import Event
from qew.plan_terms import Terms


@dataclass(frozen=True)
class Current:
    revision: str | None
    terms: Terms | None
    heads: tuple[str, ...]

    @property
    def conflict(self) -> bool:
        return len(self.heads) > 1


def current(events: Sequence[Event]) -> Current:
    """Return no terms for legacy work or competing heads. Reject malformed history."""
    revisions: dict[str, Terms] = {}
    heads: set[str] = set()
    proofs: dict[str, int] = {}
    ordered = sorted(events, key=lambda e: e.id)
    for index, event in enumerate(ordered):
        if event.type == "evidence":
            proofs[event.id] = len(event.get("change_ids"))
        if event.type == "observation" or (event.type == "claimed" and "reviewed" in event.data):
            revision = event.get("revision" if event.type == "observation" else "reviewed")
            terms = revisions.get(revision)
            if terms is None or terms["scope"] != "finishable":
                raise QewError(f"{event.id}: missing finishable revision {revision}", 1)
            if event.type == "observation":
                if any(row["check"] > len(terms["done_when"]) for row in event.get("results")):
                    raise QewError(f"{event.id}: check outside revision {revision}", 1)
                if "evidence_ref" in event.data and proofs.get(event.get("evidence_ref")) != len(event.get("commits")):
                    raise QewError(f"{event.id}: missing or inconsistent observation evidence", 1)
        if event.type == "plan_amended":
            if not index:
                raise QewError(f"{event.id}: a plan amendment needs an existing item", 1)
            previous = event.get("predecessors")
            reason = event.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise QewError(f"{event.id}: plan amendment needs a reason", 1)
            if (not isinstance(previous, list) or not all(isinstance(p, str) and p in revisions for p in previous)
                    or len(set(previous)) != len(previous) or (not previous and "terms" in ordered[0].data)):
                raise QewError(f"{event.id}: invalid plan predecessors", 1)
            heads.difference_update(previous)
        elif "terms" not in event.data:
            continue
        elif index or event.type not in ("approved", "drafted"):
            raise QewError(f"{event.id}: terms belong on the first event or a plan amendment", 1)
        if event.id in revisions:
            raise QewError(f"{event.id}: duplicate plan revision", 1)
        revisions[event.id] = plan_terms.stored(event.get("terms"), event.id)
        heads.add(event.id)
    revision = next(iter(heads)) if len(heads) == 1 else None
    return Current(revision, revisions[revision] if revision else None, tuple(sorted(heads)))
