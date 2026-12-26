"""Replace acceptance terms with an event that names every revision the editor saw."""

import argparse
import json

from qew import ledger_config, ledger_graph, outcome, plan_file, plan_history, plan_input, plan_policy, plan_terms
from qew.ledger_store import ledger_for
from qew.errors import QewError
from qew.ledger_event import State
from qew.ledger_store import actor


def register(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    amend = sub.add_parser("amend", help="record replacement terms and the reason for changing them")
    amend.add_argument("item", help="item id or alias")
    amend.add_argument("--reason", required=True, help="why the agreement is changing")
    amend.add_argument("--from-revision", action="append", default=[], help="revision from plan review, repeat for every conflicting head")
    amend.add_argument("--from-file", help="one JSON object containing only replacement terms, or - for stdin")
    plan_input.term_flags(amend)
    amend.add_argument("--json", action="store_true", help="machine-readable result")


def _terms(arguments: argparse.Namespace) -> plan_terms.Terms:
    spec = plan_input.facts(arguments)
    if arguments.from_file is not None:
        if spec:
            raise QewError("--from-file replaces the direct term flags", 2)
        try:
            raw: object = json.loads(plan_file.read_bytes(arguments.from_file))
        except (ValueError, UnicodeError) as error:
            raise QewError(f"invalid amendment JSON: {error}", 2) from None
        if not isinstance(raw, dict) or raw.keys() - set(plan_terms.FIELDS):
            raise QewError("an amendment is one object containing only acceptance terms", 2)
        spec = raw
    reviewed = plan_terms.review(spec)
    if reviewed.terms is None:
        raise QewError(f"missing {', '.join(reviewed.missing)}. {reviewed.next}", 2)
    return reviewed.terms


def run(arguments: argparse.Namespace) -> None:
    ledger = ledger_for(ledger_config.load())
    mode = plan_policy.policy(ledger)
    if mode is None:
        raise QewError(plan_policy.PILOT, 2)
    reason = arguments.reason.strip()
    if not reason:
        raise QewError("--reason must explain the amendment", 2)
    terms = _terms(arguments)
    snapshot = ledger.snapshot()
    item_id = ledger.resolve(arguments.item, list(snapshot.items))
    state = snapshot.folds[item_id]
    if state.errors or state.state is None:
        raise QewError(f"{item_id}: unreadable history, run qew check", 1)
    if state.state == State.CLAIMED:
        raise QewError(f"release {item_id} before amending its plan", 2)
    if state.state in (State.COMPLETED, State.CLOSED):
        raise QewError(f"reopen {item_id} before amending its plan", 2)
    events = snapshot.events[item_id]
    current = plan_history.current(events)
    previous = sorted(arguments.from_revision)
    revision = current.revision
    if tuple(previous) != current.heads:
        prior = next((event for event in events if event.id == revision), None)
        if not (prior and prior.type == "plan_amended" and prior.get("predecessors") == previous
                and prior.actor == actor() and prior.get("reason") == reason and current.terms == terms):
            raise QewError(f"review {item_id} again and name every current --from-revision: {' '.join(current.heads) or 'none'}", 2)
    else:
        if mode == "required" and terms["scope"] == "goal":
            dependants = ledger_graph.blocks(snapshot).get(item_id, [])
            if dependants:
                raise QewError(f"{item_id} cannot become a goal while needed by {' '.join(dependants)}", 2)
        revision = ledger.append_event(item_id, "plan_amended", predecessors=previous, reason=reason, terms=terms).id
    print(outcome.render(arguments, f"{item_id} plan revision {revision}", id=item_id, revision=revision))
