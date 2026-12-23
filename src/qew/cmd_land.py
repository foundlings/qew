"""`qew land`: after a pull request merged, record its head as evidence and complete the items it delivered."""

import argparse
from dataclasses import dataclass, field
from typing import Literal, TypedDict, cast

from qew import cmd_claim, pr_record, remote_options, cmd_finish, pr_block, pr_land, pr_links, code_vcs, ledger_config, outcome, pr_checklist, pr_gate, pr_unticked
from qew.cmd_pr import Build, Loaded, forge_errors, load
from qew.errors import QewError
from qew.jsontypes import JsonObject
from qew.ledger_config import Config
from qew.ledger_event import State
from qew.ledger_item import Kind
from qew.cmd_items import ledger_for
from qew.ledger_store import Ledger, actor
from qew.pr_record import positive_number


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    land = commands.add_parser("land", help="after pull requests merged, record their heads as evidence and complete their claimed items")
    land.add_argument("number", type=int, nargs="+", help="one or more merged pull request numbers, processed in order (duplicates once)")
    land.add_argument("--target", help="mirror target (slug or unique part)")
    land.add_argument("--integrator", action="store_true", help="land the items another actor claimed too, as the one who merged (needs --reason)")
    land.add_argument("--reason", help="with --integrator: why the merger lands them, recorded on each item")
    land.add_argument("--offline", action="store_true", help="schema 9: land from the ledger and this checkout alone, no forge (merged = the head is an ancestor of the target)")
    land.add_argument("--head", help="with --offline: the pull request's head commit (default: its recorded branch, looked up locally)")
    land.add_argument("--json", action="store_true", help="machine-readable output")


def run(arguments: argparse.Namespace) -> bool:
    if arguments.command != "land":
        return False
    config = ledger_config.load()
    if len(arguments.number) > 1:
        _batch(config, arguments)
        return True
    if arguments.head and not arguments.offline:
        raise QewError("--head only goes with --offline", 2)
    if arguments.offline:
        result = _land_offline(config, arguments.number[0], arguments.target, arguments.integrator, arguments.reason, arguments.head)
    else:
        result = land(config, arguments.number[0], arguments.target, integrator=arguments.integrator, reason=arguments.reason)
    if arguments.json:
        print(outcome.render(arguments, "", state=result.state, landed=result.landed, held=result.held,
                             clean=result.clean, open=result.open))
    else:
        print("\n".join(result.lines))
    if result.failures:
        raise QewError(f"{result.failures} item(s) were not completed; the lines above say why", 2)
    return True


@dataclass
class Landing:
    """What one `qew land` did: the report lines and the same facts as lists for a caller to parse."""

    state: str = "merged"
    lines: list[str] = field(default_factory=list)
    failures: int = 0
    landed: list[str] = field(default_factory=list)
    held: list[JsonObject] = field(default_factory=list)
    clean: list[str] = field(default_factory=list)
    open: list[str] = field(default_factory=list)


class LandedPull(TypedDict):
    number: int
    state: Literal["merged"]
    landed: list[str]
    held: list[JsonObject]
    clean: list[str]
    open: list[str]
    failures: int
    messages: list[str]
    exit_code: int


class RefusedPull(TypedDict):
    number: int
    state: Literal["error"]
    error: str
    exit_code: int


def _options(integrator: bool, reason: str | None) -> None:
    if integrator and not (reason or "").strip():
        raise QewError("--integrator needs --reason TEXT: say why the merger lands items another actor claimed", 2)
    if reason is not None and not integrator:
        raise QewError("--reason is only for --integrator", 2)


def _batch(config: Config, arguments: argparse.Namespace) -> None:
    """Independent landings in input order; persist progress and return every PR's typed outcome."""
    numbers = list(dict.fromkeys(arguments.number))
    for number in numbers:
        positive_number(number)
    _options(arguments.integrator, arguments.reason)
    rows: list[LandedPull | RefusedPull] = []
    lines: list[str] = []
    exit_code = 0
    incomplete = 0
    for number in numbers:
        try:
            result = land(config, number, arguments.target, integrator=arguments.integrator, reason=arguments.reason)
        except QewError as error:
            rows.append({"number": number, "state": "error", "error": str(error), "exit_code": error.exit_code})
            lines.append(f"pr #{number}: not landed: {error}")
            exit_code = max(exit_code, error.exit_code)
            incomplete += 1
            continue
        code = 2 if result.failures or result.held or result.open else 0
        rows.append({"number": number, "state": "merged", "landed": result.landed, "held": result.held,
                     "clean": result.clean, "open": result.open, "failures": result.failures,
                     "messages": result.lines, "exit_code": code})
        lines += [f"pr #{number}:", *result.lines]
        exit_code = max(exit_code, code)
        incomplete += bool(code)
    print(outcome.render(arguments, "\n".join(lines), results=rows))
    if exit_code:
        raise QewError(f"{incomplete} pull request(s) were not fully landed; the results above say why", exit_code)


def _order(loaded: Loaded, ids: list[str]) -> list[str]:
    """Children before their epics, so an epic completes after what it covers."""
    kinds = loaded.snapshot.items
    return sorted(ids, key=lambda item_id: kinds[item_id].kind == Kind.EPIC)


def _boxed(loaded: Loaded, body: str) -> list[str]:
    """The items the merged body's Progress boxes name that the record does not cover: the record froze at open, and a merged
    pull request can no longer have its covered items synced."""
    if not pr_unticked.gates(loaded.snapshot.ledger):
        return []  # the declaration decides what a pull request completes; boxes are the agent's own steps
    named = [box.address for box in pr_checklist.boxes(body) if box.address in loaded.snapshot.items]
    return [item_id for item_id in dict.fromkeys(named) if item_id not in loaded.record.items]


def land(config: Config, number: int, target: str | None, build: Build | None = None, integrator: bool = False,
         reason: str | None = None) -> Landing:
    """Evidence and completion for every claimed item the merged pull request covered: the recorded ones, and the ones its
    Progress boxes name (completed only when their evidence is on the merged head, since the head is not proof for them).

    `integrator`: the caller merged it and lands the items another actor holds too, on the take-over path with `reason`."""
    positive_number(number)
    _options(integrator, reason)
    loaded = load(config, number, target, build, owned=False)  # the holder is checked per item below, not per pull request
    with forge_errors(loaded.record.target):
        pull = loaded.forge.read_pull_request(number)
    if pull.state != "merged":
        raise QewError(f"pr #{number} is {pull.state}, not merged; merge it first with `qew pr merge {number}`", 2)
    result = Landing()
    if not code_vcs.valid_change(code_vcs.detect(config.root), pull.head_sha):
        raise QewError(f"indeterminate: pr #{number} merged at `{pull.head_sha}`, which is not a commit id; nothing was written", 4)
    if loaded.snapshot.ledger.schema >= pr_links.LINKS_SCHEMA:
        return _land_declared(config, loaded, pull.head_sha, pull.merge_sha, number, build, integrator, reason, result)
    boxed = []
    states = dict(loaded.states)
    for item_id in _boxed(loaded, pull.body):
        folded = loaded.snapshot.folds[item_id]
        if folded.errors or folded.state is None or any(e.type == "claimed" for e in folded.divergences):
            result.lines.append(f"{item_id}: named by a Progress box in pr #{number}, but its history cannot be read or its owner is contested; not landed (run `qew check`)")
            result.open.append(item_id)
            continue
        states[item_id] = folded.state
        boxed.append(item_id)
    completing = loaded.record.items if loaded.record.closing is None else loaded.record.closing  # `remains` and `related` items are never completed here
    for item_id in _order(loaded, [*completing, *boxed]):
        state = states[item_id]
        owner = loaded.snapshot.folds[item_id].owner
        mine = owner == actor() or cmd_claim.holds_ancestor(loaded.snapshot, item_id, actor())
        if state in (State.COMPLETED, State.CLOSED):
            result.lines.append(f"{item_id}: already {state.value}")
            result.clean.append(item_id)
        elif state != State.CLAIMED:
            result.lines.append(f"{item_id}: {state.value}, unclaimed; not landed")
            result.open.append(item_id)
        elif not mine and not integrator:
            result.lines.append(f"{item_id}: claimed by {owner}; not landed (to finish it anyway: qew complete {item_id} --take-over --reason TEXT, or qew land {number} --integrator --reason TEXT if you merged it)")
            result.held.append({"id": item_id, "holder": owner})
        elif pull.base_branch != config.target:
            result.lines.append(f"{item_id}: still open: merged into {pull.base_branch}, not the target {config.target}")
            result.open.append(item_id)
        elif item_id in boxed and loaded.snapshot.items[item_id].kind != Kind.EPIC and not pr_gate.evidence_covers(
                config, loaded.snapshot.folds[item_id].evidence, pull.head_sha):
            result.lines.append(f"{item_id}: has a Progress box in pr #{number} but no evidence on its merged head; not landed "
                                f"(record it with `qew evidence {item_id} --change CHANGE`, then `qew land {number}` again)")
            result.open.append(item_id)
        else:
            takeover = f"integrator landed pr #{number} (held by {owner}): {reason}" if not mine and integrator else None
            result.failures += _land_one(config, loaded, item_id, pull.head_sha, result, takeover)
    result.lines += pr_block.release_dependents(config, number, build)  # a landing is also a merge seen late
    if not result.landed and not result.failures:
        everything_done = bool(result.clean) and len(result.clean) == len(completing) + len(boxed)
        result.lines.append("nothing to land: all covered items complete" if everything_done else "nothing to land")
    return result


def _land_offline(config: Config, number: int, target: str | None, integrator: bool, reason: str | None, head: str | None) -> Landing:
    """`qew land N --offline`: what a merge left to land, judged with no forge at all. The pull request counts as merged when its head is
    an ancestor of the target branch in this checkout; the head is named, or read from the recorded branch."""
    positive_number(number)
    _options(integrator, reason)
    ledger = ledger_for(config)
    if ledger.schema < pr_links.LINKS_SCHEMA:
        raise QewError("--offline needs a schema 9 ledger: before it, landing reads the pull request from its forge", 2)
    record = pr_record.find(ledger, number, target)
    declaration = pr_links.load(ledger, record.mirror_file)
    if not declaration.declared:
        raise QewError(f"pr #{number} has no link declaration, so nothing says what its merge completes: `qew pr link {number} --closes ITEM...` (or `--no-item REASON`), or `qew pr migrate {number}`", 2)
    sha = head or _local_head(config, ledger, record)
    vcs = code_vcs.detect(config.root)
    if not code_vcs.valid_change(vcs, sha):
        raise QewError(f"`{sha}` is not a {vcs} commit id", 2)
    where, _ = code_vcs.landing(config.root, vcs, sha, config.target)
    if where == code_vcs.Landing.UNKNOWN:
        raise QewError(f"pr #{number}: head {sha[:12]} is unknown to this checkout (fetch it, or name the right commit with --head)", 4)
    if where != code_vcs.Landing.LANDED:
        raise QewError(f"pr #{number}: head {sha[:12]} is not an ancestor of {config.target} in this checkout, so it is not merged here (fetch, then run this again)", 2)
    member = pr_land.Member(record, sha, declaration)
    with code_vcs.remembering():
        pr_land.prefetch(config, [member])
        own = {number: pr_land._own(config, member, "")}
        report = pr_land.land(config, [member], "", own, reason if integrator else None)
    pr_record.update_mirror(ledger, record, state="merged")
    result = Landing()
    result.lines += report.lines or ["nothing to land"]
    result.landed += [item_id for _, item_id, _ in report.completed]
    result.clean += report.clean
    for held in report.pending:
        if held.kind == "held":
            result.held.append({"id": held.item, "holder": held.holder})
        else:
            result.open.append(held.item)
        result.failures += held.kind == "failed"
    return result


def _local_head(config: Config, ledger: Ledger, record: pr_record.PrRecord) -> str:
    mirror = pr_record.mirror_of(ledger, record)
    branch = str(mirror.get("head", "")) if mirror else ""
    if branch and code_vcs.valid_branch(branch):
        for ref in (f"refs/remotes/{remote_options.selected()}/{branch}", f"refs/heads/{branch}"):
            found = code_vcs.run_git(config.root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
            if found.returncode == 0 and found.stdout.strip():
                return found.stdout.strip()
    raise QewError(f"pr #{record.number}: its head branch `{branch}` is not in this checkout; name the commit with --head SHA", 4)


def _land_declared(config: Config, loaded: Loaded, head_sha: str, merge_sha: str, number: int, build: Build | None, integrator: bool,
                   reason: str | None, result: Landing) -> Landing:
    """Schema 9: land what the pull request's declaration says (see `pr_land`); the repair for a merge that left items pending."""
    ledger = loaded.snapshot.ledger
    declaration = pr_links.load(ledger, loaded.record.mirror_file)
    if not declaration.declared:
        raise QewError(f"pr #{number} has no link declaration, so nothing says what its merge completes: declare it with "
                       f"`qew pr link {number} --closes ITEM...` (or `--no-item REASON`), or migrate a pre-schema-9 record with `qew pr migrate {number}`", 2)
    code_vcs.refresh(config.root)
    member = pr_land.Member(loaded.record, head_sha, declaration)
    with code_vcs.remembering():
        pr_land.prefetch(config, [member])
        own = {number: pr_land._own(config, member, merge_sha)}
        report = pr_land.land(config, [member], merge_sha, own, reason if integrator else None)
    result.lines += report.lines
    result.landed += [item_id for _, item_id, _ in report.completed]
    result.clean += report.clean
    for held in report.pending:
        if held.kind == "held":
            result.held.append({"id": held.item, "holder": held.holder})
        else:
            result.open.append(held.item)
        result.failures += held.kind == "failed"
    result.lines += pr_block.release_dependents(config, number, build)
    if not report.lines:
        result.lines.append("nothing to land")
    return result


def _land_one(config: Config, loaded: Loaded, item_id: str, head_sha: str, result: Landing, takeover: str | None = None) -> int:
    snapshot = loaded.snapshot.ledger.snapshot()
    holder = snapshot.folds[item_id].owner
    if snapshot.folds[item_id].state == State.COMPLETED:  # an epic finishes by itself with its last child
        result.lines.append(f"{item_id}: completed with its children")
        result.landed.append(item_id)
        return 0
    if snapshot.items[item_id].kind != Kind.EPIC and not pr_gate.evidence_covers(config, snapshot.folds[item_id].evidence, head_sha):
        cmd_finish.evidence(config, item_id, [head_sha], None, holder if takeover else None)
    try:
        result.lines.append(cast(str, cmd_finish.complete(config, item_id, takeover, takeover is not None)["line"]))
        result.landed.append(item_id)
    except QewError as error:
        result.lines.append(f"{item_id}: not completed: {error}")
        return 1
    return 0
