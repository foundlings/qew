"""A handoff derived from ledger facts. Only completion resolves the cited changes against a checkout."""

from collections import Counter
import json
from typing import Literal, NotRequired, TypedDict

from qew import ledger_graph, observations, pr_links, stale_claims
from qew.ledger_event import Event, State
from qew.ledger_item import Kind
from qew.ledger_store import Snapshot
from qew.plan_history import Current
from qew.plan_terms import Terms


type Scope = Literal["finishable", "goal", "exception", "conflict"]


class Summary(TypedDict):
    id: str
    scope: Scope
    revision: str | None
    checks: int
    outstanding: list[int]
    failed: list[int]
    evidence_ref: str | None
    next_action: str


class Attempt(observations.Delivery):
    id: str
    actor: str
    revision: str
    results: list[observations.Result]
    change_ids: NotRequired[list[str]]


class Note(TypedDict):
    actor: str
    at: str
    reason: str | None


class Pending(TypedDict):
    number: int
    why: str


class Detail(Summary):
    terms: Terms | None
    heads: list[str]
    observations: list[Attempt]
    last_release: Note | None
    amendment: Note | None
    remains: list[int]
    pending: list[Pending]


def scope(agreement: Current) -> Scope | None:
    if agreement.conflict:
        return "conflict"
    return agreement.terms["scope"] if agreement.terms else None


def _action(snapshot: Snapshot, item: str, agreement: Current, missing: list[int], merged: list[int]) -> str:
    folded = snapshot.folds[item]
    if folded.state in (State.COMPLETED, State.CLOSED):
        return "No further work."
    if agreement.conflict:
        return f"Resolve conflicting revisions with qew plan amend {item}."
    if agreement.terms and agreement.terms["scope"] == "exception":
        return f"Define the delivery with qew plan amend {item}."
    if folded.state == State.DRAFT:
        return "Await human approval."
    if agreement.terms and agreement.terms["scope"] == "goal":
        return "Review the next decision and identify a bounded delivery."
    if set(snapshot.items[item].labels) & {ledger_graph.APPROVAL_LABEL, ledger_graph.GATED_LABEL}:
        return "Wait for the gate to clear."
    if needs := ledger_graph.blockers(snapshot, item):
        return "Resolve needs " + " ".join(needs)
    if folded.state != State.CLAIMED:
        return f"Review with qew plan review {item} before claiming."
    if not folded.claim or folded.claim.get("reviewed") != agreement.revision:
        return "Release and review the current revision."
    if missing:
        return f"Record check {missing[0]} with qew evidence {item}."
    if snapshot.items[item].kind == Kind.EPIC:
        return f"Check children with qew plan status {item}."
    if folded.evidence:
        if merged:
            return f"Retry qew land {merged[0]}."
        return f"Verify landing with qew complete {item}."
    return f"For non-code delivery use qew complete {item} --no-commit WHY."


def _candidate(snapshot: Snapshot, item: str, results: dict[int, tuple[Event, observations.Result]]) -> tuple[Event | None, list[str]]:
    """Show the best recorded coverage of one active citation. Never combine pins or resurrect a retraction."""
    evidence = snapshot.folds[item].evidence
    if not evidence or snapshot.items[item].kind == Kind.EPIC:
        return None, []
    active = {event.id: event for event in evidence}
    counts: Counter[tuple[str, tuple[str, ...]]] = Counter()
    for event, row in results.values():
        ref = event.get("evidence_ref")
        commits = event.get("commits", [])
        if ref in active and len(commits) == len(active[ref].get("change_ids")) and row["outcome"] == "pass":
            counts[ref, tuple(commits)] += 1
    if not counts:
        return evidence[-1], []
    ref, pin = max(counts, key=lambda key: (counts[key], key))
    return active[ref], list(pin)


def summary(snapshot: Snapshot, item: str, agreement: Current, *, include_pr: bool = False) -> Summary | None:
    kind = scope(agreement)
    if kind is None:
        return None
    results = observations.latest(snapshot, item, agreement)
    evidence, pins = _candidate(snapshot, item, results)
    missing = observations.outstanding(agreement, results, evidence, pins)
    failed = sorted(index for index, (_, row) in results.items() if row["outcome"] == "fail")
    terms = agreement.terms
    checks = len(terms["done_when"]) if terms and terms["scope"] == "finishable" else 0
    merged = stale_claims.merged_pull_requests(snapshot, item) if include_pr else []
    return Summary(id=item, scope=kind, revision=agreement.revision, checks=checks, outstanding=missing, failed=failed,
                   evidence_ref=evidence.id if evidence else None, next_action=_action(snapshot, item, agreement, missing, merged))


def detail(snapshot: Snapshot, item: str, agreement: Current) -> Detail | None:
    row = summary(snapshot, item, agreement, include_pr=True)
    if not row:
        return None
    attempts: list[Attempt] = []
    citations: dict[str, list[str]] = {}
    release = amendment = None
    for event in sorted(snapshot.events[item], key=lambda e: e.id):
        if event.type == "evidence":
            citations[event.id] = event.get("change_ids")
        elif event.type == "observation":
            attempt = Attempt(id=event.id, actor=event.actor, revision=event.get("revision"), results=event.get("results"))
            if event.get("proof"):
                attempt["proof"] = event.get("proof")
            else:
                ref = event.get("evidence_ref")
                attempt.update(evidence_ref=ref, commits=event.get("commits"), change_ids=citations[ref])
            attempts.append(attempt)
        elif event.type == "released":
            release = Note(actor=event.actor, at=event.at, reason=event.get("reason"))
        elif event.type == "plan_amended" and event.id == agreement.revision:
            amendment = Note(actor=event.actor, at=event.at, reason=event.get("reason"))
    remains = sorted({r["number"] for r in snapshot.partial_requests.get(item, ())})
    pending: list[Pending] = []
    if snapshot.folds[item].state not in (State.COMPLETED, State.CLOSED):
        for request in snapshot.closing_requests.get(item, ()):
            if request.get("state") == "merged":
                reason = pr_links.pending(snapshot.ledger, request["_target"]).get(item)
                if reason:
                    pending.append(Pending(number=request["number"], why=reason))
    return Detail(**row, terms=agreement.terms, heads=list(agreement.heads), observations=attempts,
                  last_release=release, amendment=amendment, remains=remains, pending=pending)


def lines(row: Detail) -> list[str]:
    """Free-form text is explicit data, JSON quoted so a newline cannot forge a next action."""
    out = [f"scope: {row['scope']}", "revision: " + " ".join(row["heads"])]
    if terms := row["terms"]:
        for key, value in terms.items():
            if key == "done_when" and terms["scope"] == "finishable":
                for index, check in enumerate(terms["done_when"], 1):
                    out.append(f"check {index}: {json.dumps(check)}")
            elif key != "scope":
                out.append(f"{key}: {json.dumps(value)}")
    for label, note in (("amendment", row["amendment"]), ("last release", row["last_release"])):
        if note:
            out.append(f"{label} by {json.dumps(note['actor'])} at {note['at']}: {json.dumps(note['reason'])}")
    if row["remains"]:
        out.append("remains: " + " ".join(f"#{number}" for number in row["remains"]))
    for held in row["pending"]:
        out.append(f"pending #{held['number']}: {json.dumps(held['why'])}")
    for attempt in row["observations"]:
        reference = json.dumps(attempt.get("proof") or attempt.get("change_ids"))
        out.append(f"observation on {attempt['revision']} by {json.dumps(attempt['actor'])}, proof {reference}")
        for result in attempt["results"]:
            out.append(f"  check {result['check']} {result['outcome']}: {json.dumps(result['actual'])}")
    if row["checks"]:
        out.append("outstanding: " + (", ".join(map(str, row["outstanding"])) or "none"))
    if row["failed"]:
        out.append("failed: " + ", ".join(map(str, row["failed"])))
    out.append(f"next action: {row['next_action']}")
    return out
