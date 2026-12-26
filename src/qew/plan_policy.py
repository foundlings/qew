"""Intake and new dependency rules of the opt-in acceptance pilot."""

from collections.abc import Iterable, Mapping
import sys
from typing import TypedDict

from qew import ledger_config, plan_history, plan_terms
from qew.errors import QewError
from qew.ledger_config import Acceptance
from qew.ledger_store import Ledger, Snapshot
from qew.plan_terms import Terms

PILOT = "use qew migrate-layout --to 10 --acceptance advisory|required to opt in"
EXAMPLE = '--scope finishable --problem "Unknown sites" --where "Adapter A at R" --done-when "Census on R lists two sites"'


def policy(ledger: Ledger) -> Acceptance | None:
    return ledger_config.acceptance(ledger.path) if ledger.schema >= ledger_config.ACCEPTANCE_SCHEMA else None


class Initial(TypedDict, total=False):
    terms: Terms


def imported(ledger: Ledger) -> Initial:
    """History or forge text cannot certify a new agreement."""
    if ledger.schema < ledger_config.ACCEPTANCE_SCHEMA:
        return {}
    return {"terms": {"scope": "exception", "reason": "Imported history requires a local plan before new work."}}


def intake(spec: Mapping[str, object], mode: Acceptance | None, where: str) -> Terms | None:
    if mode is None:
        if any(key in spec for key in plan_terms.FIELDS):
            raise QewError(f"{where}: acceptance terms require schema 10, {PILOT}", 2)
        return None
    review = plan_terms.review(spec)
    if review.terms is None:
        issue = f"{where}: missing {', '.join(review.missing)}. {review.next} Example: {EXAMPLE}"
        if mode == "required":
            raise QewError(issue, 2)
        print(f"qew: warning: {issue}", file=sys.stderr)
    return review.terms


def check_needs(snapshot: Snapshot, changes: Mapping[str, Iterable[str]],
                proposals: Mapping[str, Terms | None] | None = None) -> None:
    """Check additions, including forward references in a file. An old edge can always be removed."""
    if not changes or policy(snapshot.ledger) != "required":
        return
    goals: dict[str, bool] = {}
    for item_id, needs in changes.items():
        previous = snapshot.items[item_id].needs if item_id in snapshot.items else ()
        for need in needs:
            if need in previous:
                continue
            if need not in goals:
                if proposals is not None and need in proposals:
                    terms = proposals[need]
                else:
                    state = plan_history.current(snapshot.events[need])
                    if state.conflict:
                        raise QewError(f"{item_id}: resolve the conflicting plan for {need} before adding it as a need", 2)
                    terms = state.terms
                goals[need] = terms is not None and terms["scope"] == "goal"
            if goals[need]:
                raise QewError(f"{item_id}: {need} is a goal. Name a finishable delivery as the need.", 2)
