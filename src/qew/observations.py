"""Check results are inert facts. A later attempt supersedes an earlier one for the same check."""

from dataclasses import dataclass
from typing import Literal, TypedDict

from qew import code_vcs, plan_claim
from qew.errors import QewError
from qew.ledger_config import Config
from qew.ledger_event import Event, State
from qew.ledger_store import Snapshot
from qew.plan_history import Current


class Delivery(TypedDict, total=False):
    proof: str
    evidence_ref: str
    commits: list[str]


class Result(TypedDict):
    check: int
    outcome: Literal["pass", "fail"]
    actual: str


@dataclass(frozen=True)
class Submission:
    revision: str
    results: list[Result]
    proof: str


def proposed(snapshot: Snapshot, item: str, passed: list[list[str]], failed: list[list[str]], proof: str | None) -> Submission:
    state = plan_claim.agreement(snapshot, item)
    folded = snapshot.folds[item]
    if (state.terms is None or state.terms["scope"] != "finishable" or not state.revision
            or folded.state != State.CLAIMED or not folded.claim or folded.claim.get("reviewed") != state.revision):
        raise QewError(f"{item}: results need a current reviewed claim on a finishable item", 2)
    if proof is not None and not proof.strip():
        raise QewError("--proof needs a nonempty document or report reference", 2)
    results: dict[int, Result] = {}
    for rows, success in ((passed, True), (failed, False)):
        for number, actual in rows:
            if not number.isascii() or not number.isdecimal() or len(number) > 9 or not 1 <= int(number) <= len(state.terms["done_when"]):
                raise QewError(f"{item}: unknown check {number}. Number the checks from 1", 2)
            index = int(number)
            if not actual.strip() or index in results:
                raise QewError(f"{item}: supply one nonempty actual result for check {index}", 2)
            results[index] = Result(check=index, outcome="pass" if success else "fail", actual=actual.strip())
    if not results:
        raise QewError("--proof needs --pass-check or --fail-check", 2)
    return Submission(state.revision, [results[i] for i in sorted(results)], (proof or "").strip())


def latest(snapshot: Snapshot, item: str, state: Current) -> dict[int, tuple[Event, Result]]:
    """Most recent observation per ordinal in this revision and open period, including failures."""
    found: dict[int, tuple[Event, Result]] = {}
    if state.terms is None or state.terms["scope"] != "finishable":
        return found
    checks = len(state.terms["done_when"])
    for event in sorted(snapshot.events[item], key=lambda e: e.id):
        if event.type == "reopened":
            found.clear()
        if event.type != "observation" or event.get("revision") != state.revision:
            continue
        for row in event.get("results"):
            if row["check"] > checks:
                raise QewError(f"{item}: observation {event.id} refers to a nonexistent check", 1)
            found[row["check"]] = event, row
    return found


def record(snapshot: Snapshot, item: str, submission: Submission, evidence: Event | None, commits: list[str]) -> str:
    """The evidence event identifies the citation. Resolved commits also pin a rewritable jj change."""
    previous = latest(snapshot, item, plan_claim.agreement(snapshot, item))
    ref = evidence.id if evidence else ""
    for row in submission.results:
        seen = previous.get(row["check"])
        if seen is None:
            break
        event, result = seen
        if (result != row or event.get("proof") != submission.proof or event.get("evidence_ref") != ref
                or event.get("commits", []) != commits):
            break
    else:
        return f"{item} observations unchanged"
    delivery: Delivery = {"proof": submission.proof} if evidence is None else {"evidence_ref": ref, "commits": commits}
    snapshot.ledger.append_event(item, "observation", revision=submission.revision, results=submission.results, **delivery)
    return f"{item} recorded {len(submission.results)} check result(s)"


def missing(snapshot: Snapshot, item: str, state: Current, evidence: Event | None, commits: list[str]) -> list[int]:
    """Manual results require an explicit reference. Code results must match the selected evidence exactly."""
    return outstanding(state, latest(snapshot, item, state), evidence, commits)


def outstanding(state: Current, results: dict[int, tuple[Event, Result]], evidence: Event | None, commits: list[str]) -> list[int]:
    """Use one delivery for all checks, both in the handoff and when deciding completion."""
    if state.terms is None or state.terms["scope"] != "finishable":
        return []
    remaining = set(range(1, len(state.terms["done_when"]) + 1))
    for index, (event, row) in results.items():
        if row["outcome"] != "pass":
            continue
        if evidence is None:
            if event.get("proof"):
                remaining.discard(index)
        elif event.get("evidence_ref") == evidence.id and event.get("commits") == commits:
            remaining.discard(index)
    return sorted(remaining)


def require(snapshot: Snapshot, item: str, evidence: Event | None = None, commits: list[str] | None = None,
            *, disposition: str = "") -> None:
    state = plan_claim.agreement(snapshot, item)
    if why := plan_claim.refusal(state):
        raise QewError(f"cannot complete {item}: {why}", 2)
    if state.terms is None or disposition == "historical" or disposition.startswith("superseded-by:"):
        return
    outstanding = missing(snapshot, item, state, evidence, commits or [])
    if outstanding:
        raise QewError(f"cannot complete {item}: missing current passing results for checks "
                       f"{', '.join(map(str, outstanding))}. Record the actual results with qew evidence", 2)


def resolve(config: Config, changes: list[str], *, landed: bool) -> list[str]:
    vcs = code_vcs.detect(config.root)
    resolved = code_vcs.landing_many(config.root, vcs, changes, config.target)
    for change in changes:
        where, commit = resolved[change]
        if not commit or where == code_vcs.Landing.UNKNOWN or (landed and where != code_vcs.Landing.LANDED):
            raise QewError(f"{change}: {where.value} {config.target}", 2)
    return [resolved[change][1] for change in changes]


def require_cited(config: Config, snapshot: Snapshot, item: str, changes: list[str], *, landed: bool = True) -> None:
    """Guard a delivery path that supplies its own changes, including bulk and delivered-by."""
    if not plan_claim.agreement(snapshot, item).heads:
        return
    event = next((e for e in snapshot.folds[item].evidence if e.get("change_ids") == changes), None)
    if event is None:
        raise QewError(f"{item}: first record check results with this exact evidence", 2)
    require(snapshot, item, event, resolve(config, changes, landed=landed))
