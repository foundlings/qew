"""Read-only review of proposed acceptance terms and local items."""

import argparse
import json
from typing import TypedDict

from qew import ledger_config, outcome, plan_history, plan_input, plan_terms
from qew.ledger_store import ledger_for
from qew.errors import QewError
from qew.ledger_event import fold
from qew.untrusted_text import show


class Alternative(TypedDict):
    revision: str
    terms: plan_terms.Terms
    actor: str
    reason: str


class Row(TypedDict):
    label: str
    ref: str
    title: str
    terms: plan_terms.Terms | None
    revision: str | None
    missing: list[str]
    next: str
    counterexample: str
    conflict: bool
    heads: list[str]
    alternatives: list[Alternative]


def _row(label: str, ref: str, title: str, review: plan_terms.Review) -> Row:
    prompt = "Could a plausible wrong result pass these checks?"
    if review.terms is not None and review.terms["scope"] == "goal":
        prompt = "What observation would change your next decision?"
    elif review.terms is not None and review.terms["scope"] == "exception":
        prompt = "What could go wrong if someone claimed this before planning?"
    return Row(label=label, ref=ref, title=title, terms=review.terms, revision=review.revision,
               missing=review.missing, next=review.next, counterexample=prompt, conflict=False, heads=[], alternatives=[])


def _rows(arguments: argparse.Namespace) -> list[Row]:
    if arguments.item is not None:
        ledger = ledger_for(ledger_config.load())
        item = ledger.load_item(ledger.resolve(arguments.item))
        events = ledger.load_events(item.id)
        if not events or fold(events).errors:
            raise QewError(f"{item.id}: unreadable history, run qew check", 1)
        state = plan_history.current(events) if ledger.schema >= ledger_config.ACCEPTANCE_SCHEMA else plan_history.current([])
        spec = plan_terms.proposal(state.terms) if state.terms else {}
        row = _row("item", item.id, item.title, plan_terms.review(spec))
        row.update(revision=state.revision, conflict=state.conflict, heads=list(state.heads))
        if state.conflict:
            row["missing"] = ["conflict resolution"]
            row["next"] = "Use qew plan amend with --from-revision for every competing revision."
            row["alternatives"] = [
                Alternative(revision=e.id, actor=e.actor, reason=e.get("reason"), terms=plan_terms.stored(e.get("terms"), e.id))
                for e in events if e.id in state.heads
            ]
        return [row]
    plan = plan_input.read(arguments, review=True)
    return [_row(entry.label, entry.key, entry.spec["title"], plan_terms.review(entry.spec)) for entry in plan.entries]


def _text(row: Row) -> str:
    lines = [f"{row['label']} {show(row['ref']).text} {show(row['title']).text}"]
    if row["terms"] is None:
        lines.append("  missing: " + ", ".join(row["missing"]))
    else:
        for key, value in row["terms"].items():
            lines.append(f"  {key}: {json.dumps(value)}")
        lines.append(f"  revision: {row['revision']}")
    for alternative in row["alternatives"]:
        lines.append(f"  competing revision: {json.dumps(alternative)}")
    lines.extend([f"  next: {row['next']}", f"  {row['counterexample']}"])
    return "\n".join(lines)


def run(arguments: argparse.Namespace) -> None:
    rows = _rows(arguments)
    if outcome.wants_json(arguments):
        print(outcome.render(arguments, "", reviews=rows))
    else:
        print("\n".join(map(_text, rows)))
    if any(row["missing"] for row in rows):
        raise QewError("incomplete acceptance terms; see the next action for each item", 2)
