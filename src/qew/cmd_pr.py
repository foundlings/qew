"""`qew pr`: open a pull request for an item, tick its checklist, mark it ready, merge only its checked head.

The pull request never carries a closing keyword: finishing work is `qew complete`
(or `qew land`), not a forge side effect. The ledger, not the forge, says who opened a
pull request and which items it covers.
"""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
import re
import sys
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor

from qew import code_vcs, pr_budget, cmd_claim, plan_claim, cmd_pr_link, pr_links, pr_projection, ledger_graph, sync_plan, branch_cleanup, pr_adopt, forge_registry, ledger_config, pr_body, pr_checklist, pr_gate, pr_record, pr_unticked, replication, untrusted_text, vcs
from qew.cmd_sync import mirrors_with_boards
from qew.errors import QewError
from qew.forge import Forge, ForgeError, PullRequestSpec, RemotePullRequest, Unsupported
from qew.ledger_config import Config, Mirror
from qew.ledger_event import State
from qew.ledger_ids import valid_id
from qew.ledger_item import Kind
from qew.ledger_store import Ledger, Snapshot, actor, ledger_for, now
from qew.mirror_types import MirrorRecord
from qew.pr_record import PrRecord
from qew.pr_verify import Outcome, apply_and_verify

Build = Callable[[Mirror], Forge]
SCHEMA_VERSION = 1
LOGIN_VARIABLE = "QEW_FORGE_LOGIN"  # the forge login a pull request is assigned to, when it differs from the actor
MERGE_RECHECK_SECONDS = 1.0
MERGE_STATE_DELAYS = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0)  # waits while the forge still computes `mergeable`: 60 s in all
READERS = 8  # forge calls in flight at once, in a batch
_TARGET_HELP = "mirror target (slug or unique part)"
_REASON_HELP = "why: required with --admin and --other-author"


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    pr = commands.add_parser("pr", help="pull requests for items")
    sub = pr.add_subparsers(dest="pr_command", required=True)
    opened = sub.add_parser("open", help="open a draft pull request for an item")
    opened.add_argument("item", nargs="?", help="item id or alias (left out with --no-item)")
    opened.add_argument("--title", help="with --no-item: the pull request's title")
    opened.add_argument("--target", help=_TARGET_HELP)
    opened.add_argument("--head", help="pushed branch; default is the current branch")
    opened.add_argument("--base", help="base branch; default is the configured target branch")
    opened.add_argument("--reviewed", metavar="REV", help="acknowledge the plan revision for an automatic claim")
    opened.add_argument("--ready", action="store_true", help="open ready for review instead of as a draft (never for a draft item)")
    opened.add_argument("--what", help="the What section; default is the item body")
    opened.add_argument("--why", help="the Why section")
    opened.add_argument("--testing", help="the Testing section")
    opened.add_argument("--body-file", help="append this file to the body, e.g. a `## Progress` checklist of `- [ ] text <!-- pr-progress:ID -->` lines")
    opened.add_argument("--adopt-legacy", type=int, metavar="NUMBER", help="take over this pull request qew never recorded on --head (unmarked, from before qew, or marked for this item): it keeps its number and head (needs --reason)")
    opened.add_argument("--reason", help="why: required with --adopt-legacy")
    opened.add_argument("--closes", nargs="+", default=[], metavar="ITEM", help="schema 9: items this pull request completes when it merges (the item opened for must be named under some role)")
    opened.add_argument("--remains", nargs="+", default=[], metavar="ITEM", help="schema 9: items it touches or partly delivers; they stay open")
    opened.add_argument("--related", nargs="+", default=[], metavar="ITEM", help="schema 9: items for context only")
    opened.add_argument("--no-item", metavar="REASON", help="schema 9: the pull request relates to no ledger item")
    opened.add_argument("--json", action="store_true", help="machine-readable output")
    check = sub.add_parser("check", help="tick progress checklist items in a pull request body")
    check.add_argument("number", type=int, help="pull request number")
    check.add_argument("ids", nargs="*", help="checklist items to tick: marker id, position, or @position")
    check.add_argument("--all", action="store_true", help="tick every open item")
    check.add_argument("--list", action="store_true", help="show the items and whether they are ticked; write nothing")
    check.add_argument("--drop", metavar="ID", help="remove this item's box (the PR will not finish it); every other tick stays (needs --reason)")
    check.add_argument("--reason", help="why: required with --drop")
    check.add_argument("--add", action="append", metavar="ITEM", help="add an unticked Progress entry for this item (its title) after the last box; repeat for several")
    check.add_argument("--force", action="store_true", help="with --drop: also drop a box that is already ticked")
    check.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    check.add_argument("--target", help=_TARGET_HELP)
    ready = sub.add_parser("ready", help="mark a draft pull request ready for review")
    ready.add_argument("number", type=int, nargs="+", help="pull request number; several are marked ready in one pass (one ledger snapshot, forge writes side by side)")
    ready.add_argument("--allow-unticked", action="store_true", help="mark ready although Progress boxes are unticked (needs --reason; recorded on the items and in the body)")
    ready.add_argument("--reason", help="why the boxes stay unticked: required with --allow-unticked")
    ready.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    ready.add_argument("--target", help=_TARGET_HELP)
    ready.add_argument("--json", action="store_true", help="machine-readable output")
    drafted = sub.add_parser("draft", help="move a ready pull request back to draft (the inverse of ready)")
    drafted.add_argument("number", type=int, help="pull request number")
    drafted.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    drafted.add_argument("--target", help=_TARGET_HELP)
    drafted.add_argument("--json", action="store_true", help="machine-readable output")
    bodied = sub.add_parser("body", help="replace a pull request's body from a file, keeping its Progress boxes and the ticks already earned")
    bodied.add_argument("number", type=int, help="pull request number")
    bodied.add_argument("--body-file", required=True, metavar="FILE", help="the new body; it must keep every pr-progress box and tick none")
    bodied.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    bodied.add_argument("--target", help=_TARGET_HELP)
    bodied.add_argument("--json", action="store_true", help="machine-readable output")
    labelled = sub.add_parser("label", help="add and remove labels on a pull request, keeping the others")
    labelled.add_argument("number", type=int, help="pull request number")
    labelled.add_argument("--add", action="append", default=[], metavar="LABEL", help="label to add, repeatable")
    labelled.add_argument("--remove", action="append", default=[], metavar="LABEL", help="label to remove, repeatable")
    labelled.add_argument("--on-behalf-of", metavar="ACTOR", help="label as this actor would: allowed only where ACTOR could label the pull request (its opener, or the holder of its claims)")
    labelled.add_argument("--target", help=_TARGET_HELP)
    labelled.add_argument("--json", action="store_true", help="machine-readable output")
    blocked = sub.add_parser("block", help="mark a pull request as waiting on others: the label `blocked` and a title suffix [blocked by: #N]")
    blocked.add_argument("number", type=int, help="pull request number")
    blocked.add_argument("--by", type=int, action="append", default=[], metavar="NUMBER", help="the blocking pull request, repeatable")
    blocked.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    blocked.add_argument("--target", help=_TARGET_HELP)
    unblocked = sub.add_parser("unblock", help="remove blockers from a pull request (all, or the --by ones); the label and title suffix go with the last")
    unblocked.add_argument("number", type=int, help="pull request number")
    unblocked.add_argument("--by", type=int, action="append", default=[], metavar="NUMBER", help="the blocker to remove, repeatable; none: every blocker")
    unblocked.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    unblocked.add_argument("--target", help=_TARGET_HELP)
    closed = sub.add_parser("close", help="close an unmerged pull request without merging it")
    closed.add_argument("number", type=int, help="pull request number")
    closed.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    closed.add_argument("--target", help=_TARGET_HELP)
    closed.add_argument("--item", metavar="ID", help="a pull request qew never recorded (a legacy draft): adopt it onto this item, which carries its remainder, then close it")
    closed.add_argument("--reason", help="with --item: why it is closed (kept in the ledger)")
    closed.add_argument("--json", action="store_true", help="machine-readable output")
    titled = sub.add_parser("title", help="set one pull request's own title, kept by `pr sync` (several pull requests of one item otherwise all read the item's title)")
    titled.add_argument("number", type=int, help="pull request number")
    titled.add_argument("text", help="the title: one line, at most 256 characters; a blocked-by suffix is added while it is blocked")
    titled.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    titled.add_argument("--target", help=_TARGET_HELP)
    titled.add_argument("--json", action="store_true", help="machine-readable output")
    retargeted = sub.add_parser("retarget", help="point an open pull request at another base branch (a stacked lane onto main), kept in the ledger; refuses a head that lacks the old and new base's merge base")
    retargeted.add_argument("number", type=int, help="pull request number")
    retargeted.add_argument("--base", required=True, help="the new base branch")
    retargeted.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    retargeted.add_argument("--target", help=_TARGET_HELP)
    retargeted.add_argument("--json", action="store_true", help="machine-readable output")
    synced = sub.add_parser("sync", help="set an open pull request's title from its item's current title, or with --items re-derive the items it covers")
    synced.add_argument("number", type=int, help="pull request number")
    synced.add_argument("--items", action="store_true", help="instead of the title, re-derive the covered items: recorded + the root's open descendants + items with a Progress box")
    synced.add_argument("--on-behalf-of", metavar="ACTOR", help="act as this actor would: allowed only where ACTOR could (its opener, or the holder of its claims)")
    synced.add_argument("--target", help=_TARGET_HELP)
    synced.add_argument("--json", action="store_true", help="machine-readable output")
    union = sub.add_parser("union", help="join the heads of several open pull requests into one commit and push it as the first one's branch")
    union.add_argument("number", type=int, nargs="+", help="pull request numbers; the first is the lead whose branch receives the union")
    union.add_argument("--target", help=_TARGET_HELP)
    union.add_argument("--other-author", action="store_true", help="move the branch of a pull request someone else opened (needs --reason)")
    union.add_argument("--allow-unticked", action="store_true", help="join pull requests with unticked Progress boxes (needs --reason; recorded on the items)")
    union.add_argument("--reason", help=_REASON_HELP + "; with --allow-unticked, why the boxes stay unticked")
    union.add_argument("--dry-run", action="store_true", help="build the union and report conflicts, push nothing")
    cmd_pr_link.register(sub, _TARGET_HELP)
    merge = sub.add_parser("merge", help="merge a ready, conflict-free, green pull request at its checked head")
    merge.add_argument("number", type=int, nargs="+", help="pull request number; several merge as one batch when one head contains all the others")
    merge.add_argument("--target", help=_TARGET_HELP)
    merge.add_argument("--auto", action="store_true", help="merge once the checks pass, only where the base branch requires checks")
    merge.add_argument("--admin", action="store_true", help="merge past pending or failing checks only (needs --reason)")
    merge.add_argument("--other-author", action="store_true", help="merge a pull request someone else opened (needs --reason)")
    merge.add_argument("--reason", help=_REASON_HELP)
    merge.add_argument("--expect-head", metavar="SHA", help="the head your own gate checked (12 or more hex digits): refuse, merging nothing, when the forge head is another")
    merge.add_argument("--check", action="store_true", help="run every refusal the merge would apply, then stop: merges and writes nothing, exits as the merge would")
    merge.add_argument("--ledger-only", action="store_true", help="with --check: judge from the ledger and the local checkout alone, never the forge (works offline; several numbers are one union)")
    merge.add_argument("--json", action="store_true", help="machine-readable output")


def run(arguments: argparse.Namespace) -> bool:
    if arguments.command != "pr":
        return False
    config = ledger_config.load()
    command = arguments.pr_command
    linked = cmd_pr_link.run(config, arguments)
    if linked is not None:
        print(linked)
        return True
    if command == "open":
        options = OpenOptions(
            arguments.target, arguments.head, arguments.base, arguments.ready,
            arguments.what, arguments.why, arguments.testing, arguments.body_file, arguments.adopt_legacy, arguments.reason,
            tuple(arguments.closes), tuple(arguments.remains), tuple(arguments.related), arguments.no_item, arguments.title, arguments.reviewed,
        )
        opened = open_without_item(config, options) if arguments.item is None else open_pull_request(config, arguments.item, options)
        print(opened.render(arguments.json))
        if opened.unassigned:
            print(
                f"qew: pr #{opened.number} was not assigned to {opened.unassigned} (the forge refused); "
                f"the opener is recorded in the ledger; set [forge] login in .qew/config.toml (or {LOGIN_VARIABLE}) to your forge login",
                file=sys.stderr,
            )
    elif command == "check":
        print(check_pull_request(config, arguments.number, arguments.ids, arguments.all, arguments.list, arguments.target,
                                 drop=arguments.drop, reason=arguments.reason, force=arguments.force, add=arguments.add, on_behalf_of=arguments.on_behalf_of))
    elif command == "ready":
        if not pr_unticked.gates(ledger_for(config)):
            if arguments.allow_unticked or arguments.reason:
                print(pr_unticked.IGNORED_NOTE, file=sys.stderr)
            print_readied(config, arguments.number, arguments.target, arguments.json, arguments.on_behalf_of, None)
        else:
            override = pr_unticked.reason_for(arguments.allow_unticked, arguments.reason)
            print_readied(config, arguments.number, arguments.target, arguments.json, arguments.on_behalf_of, override if arguments.allow_unticked else None)
    elif command == "body":
        print(replace_body(config, arguments.number, arguments.body_file, arguments.target, on_behalf_of=arguments.on_behalf_of).render(arguments.json))
    elif command == "draft":
        print(mark_draft(config, arguments.number, arguments.target, on_behalf_of=arguments.on_behalf_of).render(arguments.json))
    elif command == "close":
        print(close_pull_request(config, arguments.number, arguments.target, item=arguments.item, reason=arguments.reason, on_behalf_of=arguments.on_behalf_of).render(arguments.json))
    elif command == "label":
        print(label_pull_request(config, arguments.number, arguments.add, arguments.remove, arguments.target, on_behalf_of=arguments.on_behalf_of).render(arguments.json))
    elif command in ("block", "unblock"):
        from qew import pr_block  # imports this module for the loading pieces

        act = pr_block.block if command == "block" else pr_block.unblock
        print(act(config, arguments.number, arguments.by, arguments.target, on_behalf_of=arguments.on_behalf_of))
    elif command == "title":
        print(set_title(config, arguments.number, arguments.text, arguments.target, on_behalf_of=arguments.on_behalf_of).render(arguments.json))
    elif command == "retarget":
        from qew import pr_retarget  # imports this module for the loading pieces

        print(pr_retarget.retarget(config, arguments.number, arguments.base, arguments.target, on_behalf_of=arguments.on_behalf_of).render(arguments.json))
    elif command == "sync":
        if arguments.items:
            print(sync_items(config, arguments.number, arguments.target, on_behalf_of=arguments.on_behalf_of))
        else:
            print(sync_title(config, arguments.number, arguments.target, on_behalf_of=arguments.on_behalf_of).render(arguments.json))
            if project_links(config, arguments.number, arguments.target, on_behalf_of=arguments.on_behalf_of).drifted:
                print(f"qew: pr #{arguments.number}: the ledger items block on the forge had drifted from the ledger's declaration; rewrote it", file=sys.stderr)
    elif command == "union":
        from qew import pr_union  # imports this module for the loading pieces

        print(pr_union.union(config, arguments))
    else:
        merge_options = MergeOptions(arguments.auto, arguments.admin, arguments.other_author, arguments.reason, arguments.check, arguments.expect_head)
        if arguments.expect_head and (arguments.ledger_only or len(arguments.number) > 1):
            raise QewError("--expect-head names the head of one pull request, read from the forge: pass one number, without --ledger-only", 2)
        if arguments.ledger_only:
            return _ledger_only(config, arguments, merge_options)
        if len(arguments.number) > 1:
            from qew import pr_batch  # imports this module for the single-merge pieces

            return pr_batch.run(config, arguments, merge_options)
        arguments.number = arguments.number[0]
        if arguments.check:
            return _report_check(arguments, merge_check(config, arguments.number, arguments.target, merge_options))
        print(merge_pull_request(config, arguments.number, arguments.target, merge_options).render(arguments.json))
    return True


def _ledger_only(config: Config, arguments: argparse.Namespace, options: MergeOptions) -> bool:
    """`pr merge N [M ...] --check --ledger-only`: the bookkeeping refusals from the ledger alone; exit code of the first refusal."""
    from qew import pr_preflight, pr_preflight_declared  # import this module for the loading pieces

    if not options.check:
        raise QewError("--ledger-only judges without merging: pass it with --check", 2)
    numbers = list(dict.fromkeys(arguments.number))
    verdict = pr_preflight.check(config, numbers, arguments.target, _merge_options(options) if options.other_author else "")
    shown = ", ".join(f"#{n}" for n in numbers)
    if arguments.json:
        print(verdict.render_json())
    elif len(numbers) > 1 and verdict.union is not None:
        print("\n".join(pr_preflight_declared.summary(verdict, numbers)))
    elif not verdict.refusals:
        print(f"pr {shown}: qew merge preflight passed (ledger-only: no forge was read, so draft, conflicts and checks are not judged); nothing was merged")
    for warning in verdict.warnings:
        print(f"qew: warning: {warning}", file=sys.stderr)
    if verdict.refusals:
        first = verdict.refusals[0]
        if arguments.json:
            raise SystemExit(first.exit_code)
        for refusal in verdict.refusals[1:]:
            print(f"qew: {refusal.line()}", file=sys.stderr)
        raise QewError(first.line(), first.exit_code)
    return True


def _report_check(arguments: argparse.Namespace, refusals: list[QewError]) -> bool:
    """Print what `pr merge --check` found and exit with the code the merge would exit with (the first refusal's)."""
    if arguments.json:
        rows = [{"message": str(r), "exit_code": r.exit_code} for r in refusals]
        print(json.dumps({"number": arguments.number, "mergeable": not refusals, "refusals": rows, "schema_version": SCHEMA_VERSION}, sort_keys=True))
    elif not refusals:
        print(f"pr #{arguments.number}: qew merge preflight passed (ledger and forge refusals only); nothing was merged")
    if refusals:
        if not arguments.json:
            for refusal in refusals[1:]:
                print(f"qew: {refusal}", file=sys.stderr)
        raise QewError(str(refusals[0]), refusals[0].exit_code) if not arguments.json else SystemExit(refusals[0].exit_code)
    return True


# -- shared plumbing ---------------------------------------------------------------

@contextmanager
def forge_errors(target: str) -> Generator[None]:
    """A forge failure is one stderr line naming the target, exit 1; never a traceback."""
    try:
        yield
    except ForgeError as error:
        raise QewError(f"{target}: {error.detail}", 1) from None


def mirror_for(config: Config, ledger: Ledger, slug: str) -> Mirror:
    for mirror in mirrors_with_boards(ledger, config):
        if ledger_config.mirror_slug(mirror) == slug:
            return mirror
    raise QewError(f"target {slug} is not configured in .qew/config.toml", 2)


def _build(build: Build | None, mirror: Mirror) -> Forge:
    return (build or forge_registry.build)(mirror)


@dataclass(frozen=True)
class Loaded:
    """A recorded pull request with the ledger facts every command needs, and its forge."""

    snapshot: Snapshot
    record: PrRecord
    states: dict[str, State]
    forge: Forge
    note: str  # printed before the result when an override was used


def load(
    config: Config, number: int, target: str | None, build: Build | None,
    reason: str = "", merging: bool = False, owned: bool = True, on_behalf_of: str | None = None,
    shared: tuple[Ledger, Snapshot] | None = None,
) -> Loaded:
    """The recorded pull request, after the ownership rule (exit 3) and a readable-history check (exit 4).

    A read-only command passes `owned=False`: anyone may look. `on_behalf_of` judges the rule for that actor instead of the caller.
    A batch passes `shared`, the ledger and the one snapshot it took, so its members do not each read the ledger again.
    """
    pr_record.positive_number(number)
    if shared is None:
        ledger = ledger_for(config)
        shared = (ledger, ledger.snapshot())
    ledger, snapshot = shared
    record = pr_record.find(ledger, number, target)
    states = pr_record.known_states(snapshot, record)
    note = pr_record.require_owner(snapshot, record, states, on_behalf_of or actor(), reason, merging) if owned else ""
    forge = _build(build, mirror_for(config, ledger, record.target))
    return Loaded(snapshot, record, states, forge, note)


def refuse_held(loaded: Loaded, verb: str) -> None:
    held = pr_record.drafts(loaded.states)
    if held:
        raise QewError(
            f"pr #{loaded.record.number} is held: {' '.join(held)} is a draft, so it cannot {verb} "
            f"until a human releases it (`qew draft approve {' '.join(held)} --quote ...`)",
            2,
        )


def refuse_finished(number: int, pull: RemotePullRequest, verb: str) -> None:
    if pull.state != "open":
        raise QewError(f"pr #{number} is {pull.state}; it cannot {verb}", 2)


# -- open --------------------------------------------------------------------------

@dataclass(frozen=True)
class OpenOptions:
    target: str | None = None
    head: str | None = None
    base: str | None = None
    ready: bool = False
    what: str | None = None
    why: str | None = None
    testing: str | None = None
    body_file: str | None = None
    adopt_legacy: int | None = None
    reason: str | None = None
    closes: tuple[str, ...] = ()
    remains: tuple[str, ...] = ()
    related: tuple[str, ...] = ()
    no_item: str | None = None
    title: str | None = None
    reviewed: str | None = None


@dataclass(frozen=True)
class Opened:
    item: str
    number: int
    url: str
    draft: bool
    unassigned: str = ""  # the login the forge would not assign, "" when assigned
    adopted: bool = False  # the pull request already existed on the forge; only the ledger record was written

    def render(self, as_json: bool) -> str:
        if as_json:
            return json.dumps(
                {"item": self.item, "number": self.number, "url": self.url, "draft": self.draft, "schema_version": SCHEMA_VERSION},
                sort_keys=True,
            )
        return f"{self.item or 'no item'} pr #{self.number} {self.url}{' (draft)' if self.draft else ''}{' adopted' if self.adopted else ''}"


def _body_file(path: str | None) -> str:
    if path is None:
        return ""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeError) as error:
        raise QewError(f"cannot read --body-file {path}: {error}", 2) from None


def _refuse_other_items_branch(snapshot: Snapshot, head: str, covered: list[str]) -> None:
    """A branch named for another item than the one being opened belongs to that other item."""
    tokens = {t.lower() for t in re.split(r"[^A-Za-z0-9]+", head) if len(t) >= 6}
    named = [i for i in snapshot.items if i.lower() in tokens and valid_id(i)]
    if named and not set(named) & set(covered):
        raise QewError(
            f"branch {head} names {' '.join(named)} but the pull request is for {covered[0]}; "
            "open it for that item or pass a different --head",
            2,
        )


def _ancestor_issues(config: Config, ledger: Ledger, snapshot: Snapshot, item_id: str, target: str | None) -> list[MirrorRecord]:
    """For each mirror that does not select the item, the issue record of its nearest ancestor that has one on that target."""
    found: list[MirrorRecord] = []
    for mirror in mirrors_with_boards(ledger, config):
        slug = ledger_config.mirror_slug(mirror)
        if (target and target not in slug) or sync_plan.selects(snapshot, item_id, mirror.select):
            continue  # a selected item gets its own issue from `qew push`
        seen, cursor = {item_id}, snapshot.items[item_id].parent
        while cursor and cursor not in seen and cursor in snapshot.items:
            seen.add(cursor)
            record = next((m for m in ledger.load_mirrors(cursor) if m.get("kind") == "issue" and m["_target"] == slug), None)
            if record is not None:
                found.append(record)
                break
            cursor = snapshot.items[cursor].parent
    return found


def open_pull_request(config: Config, reference: str, options: OpenOptions = OpenOptions(), build: Build | None = None) -> Opened:
    extra = _body_file(options.body_file)
    if options.adopt_legacy is not None:
        pr_record.positive_number(options.adopt_legacy)
        if not (options.reason or "").strip():
            raise QewError("--adopt-legacy needs --reason TEXT: say who assigned the pull request to this item and why", 2)
    ledger = ledger_for(config)
    snapshot = ledger.snapshot()
    item_id = ledger.resolve(reference, list(snapshot.items))
    item = snapshot.items[item_id]
    folded = snapshot.folds[item_id]
    if folded.state in (State.COMPLETED, State.CLOSED):
        raise QewError(f"{item_id} is {folded.state.value}; reopen it before opening a pull request", 2)
    wanted = cmd_pr_link.declaration(ledger, snapshot, item_id, options.closes, options.remains, options.related, options.no_item)
    covered = [i for i, role in wanted.items() if role != "related"] if wanted else pr_record.covered_by(snapshot, item_id)
    held = [i for i in covered if snapshot.folds[i].state == State.DRAFT]
    if options.ready and held:
        raise QewError(
            f"{item_id} cannot open ready: {' '.join(held)} is a draft, and a pull request over a draft is always a draft", 2
        )
    claiming = folded.state == State.APPROVED  # the opener claims it in the write section, after the forge call
    reviewed = () if options.reviewed is None else (options.reviewed,)
    if claiming:
        plan_claim.receipts(snapshot, [item_id], reviewed)
        unmet = ledger_graph.blockers(snapshot, item_id)
        if item.kind == Kind.EPIC:
            raise QewError(f"{item_id} is an unclaimed epic; run `qew start {item_id}` before opening its pull request", 2)
        if unmet:
            raise QewError(f"cannot start {item_id}: it needs {' '.join(unmet)} completed first", 2)
    if folded.state == State.CLAIMED and folded.owner != actor():
        raise QewError(f"{item_id} is claimed by {folded.owner}, not {actor()}; its pull request is theirs to open", 2)
    issues = [m for m in ledger.load_mirrors(item_id) if m.get("kind") == "issue"]
    if options.target:
        issues = [m for m in issues if options.target in m["_target"]]
    if not issues:  # an item no mirror selects (a task under epics-and-issues mirrors) has no issue: its nearest mirrored ancestor's stands in
        issues = _ancestor_issues(config, ledger, snapshot, item_id, options.target)
    if len(issues) != 1:
        raise QewError(f"{item_id} has {len(issues)} matching issue mirrors; run `qew push` first or pass --target", 2)
    issue = issues[0]
    head = vcs.synced_branch(options.head)
    _refuse_other_items_branch(snapshot, head, covered)
    what = options.what if options.what is not None else item.body
    links = pr_projection.render(snapshot, pr_links.Declaration(wanted)) if wanted else ""
    body = pr_body.build_body(item_id, issue["number"], what, options.why, options.testing, extra, links)
    pr_body.refuse_closing_references(body, "the pull request body")
    mirror = mirror_for(config, ledger, issue["_target"])
    login = os.environ.get(LOGIN_VARIABLE) or sync_plan.assignee_of(mirror.options.get("assignees"), actor()) or actor()
    spec = PullRequestSpec(head, options.base or config.target, item.title, body, not options.ready, login)
    forge = _build(build, mirror)
    base = options.base or config.target
    with replication.section("pr-open"):  # the lock first: a timeout here must not leave a forge pull request with no record
        if claiming:
            plan_claim.receipts(ledger.snapshot(), [item_id], reviewed)
        with forge_errors(issue["_target"]):
            remote = pr_adopt.find_adoptable(ledger, issue["_target"], forge, head, base, item_id, options.adopt_legacy)
            adopted = remote is not None
            if remote is None:
                remote = forge.open_pull_request(spec)
        if claiming:
            try:
                cmd_claim.start(config, item_id, reviewed=reviewed)
            except QewError as error:
                raise QewError(f"pull request #{remote.number} is open but {item_id} could not be claimed: {error}; fix that, then rerun "
                               f"`qew pr open {item_id}` (it adopts #{remote.number})", error.exit_code) from None
        ledger.write_mirror(
            item_id,
            f"{issue['_target']}-pr-{remote.number}",
            {
                "forge": mirror.forge,
                "url": mirror.repo,
                "kind": "pr",
                "draft": remote.draft,
                "state": "open",
                "number": remote.number,
                "pr_url": remote.url,
                "head": head,
                "opener": actor(),
                "items": covered,
                "synced_at": now(),
            },
        )
        if wanted:
            pr_links.link(ledger, f"{issue['_target']}-pr-{remote.number}", wanted)
        if options.adopt_legacy is not None:
            ledger.append_event(item_id, "commented", text=f"adopted legacy pull request #{remote.number}: {(options.reason or '').strip()}", author=actor())
    return Opened(item_id, remote.number, remote.url, remote.draft, "" if remote.assignee == login else login, adopted)


def open_without_item(config: Config, options: OpenOptions, build: Build | None = None) -> Opened:
    """`pr open --no-item REASON --title TEXT`: a pull request that relates to no ledger item. Its record is events under `prs/`
    (schema 9), so no item hosts it; the declaration says why it has none."""
    reason = " ".join((options.no_item or "").split())
    if not reason:
        raise QewError("name the item to open the pull request for, or declare there is none with `--no-item REASON --title TEXT`", 2)
    if options.closes or options.remains or options.related:
        raise QewError("--no-item excludes --closes, --remains and --related", 2)
    if not (options.title or "").strip():
        raise QewError("a pull request with no item needs --title TEXT (there is no item to take it from)", 2)
    if options.adopt_legacy is not None:
        pr_record.positive_number(options.adopt_legacy)
        if not (options.reason or "").strip():
            raise QewError("--adopt-legacy needs --reason TEXT: say who assigned the pull request and why", 2)
    elif options.reason:
        raise QewError("--reason is only used with --adopt-legacy", 2)
    ledger = ledger_for(config)
    pr_links.require_schema(ledger)
    pr_body.refuse_closing_references(reason, "the --no-item reason")
    if "<!--" in reason or "-->" in reason:
        raise QewError("the --no-item reason carries a comment marker", 2)
    candidates = [m for m in mirrors_with_boards(ledger, config) if not options.target or options.target in ledger_config.mirror_slug(m)]
    if len(candidates) != 1:
        raise QewError(f"{len(candidates)} mirror targets match; pass --target to say which forge the pull request is opened on", 2)
    mirror = candidates[0]
    slug = ledger_config.mirror_slug(mirror)
    head = vcs.synced_branch(options.head)
    snapshot = ledger.snapshot()
    links = pr_projection.render(snapshot, pr_links.Declaration(no_item=reason))
    body = pr_body.build_no_item_body(reason, options.what, options.why, options.testing, _body_file(options.body_file), links)
    pr_body.refuse_closing_references(body, "the pull request body")
    login = os.environ.get(LOGIN_VARIABLE) or sync_plan.assignee_of(mirror.options.get("assignees"), actor()) or actor()
    base = options.base or config.target
    title = " ".join((options.title or "").split())
    spec = PullRequestSpec(head, base, title, body, not options.ready, login)
    forge = _build(build, mirror)
    with replication.section("pr-open"):  # the lock first, as in `open_pull_request`
        with forge_errors(slug):
            if options.adopt_legacy is None:
                remote = forge.open_pull_request(spec)
                adopted = False
            else:
                remote = pr_adopt.find_adoptable_no_item(ledger, slug, forge, head, base, options.adopt_legacy)
                adopted = True
                if options.body_file or options.what is not None or options.why is not None or options.testing is not None:
                    if remote.body != body:
                        remote = forge.update_pull_request_body(remote.number, body)
                if remote.title and remote.title != title:
                    remote = forge.update_pull_request_title(remote.number, title)
                if options.ready and remote.draft:
                    remote = forge.mark_pull_request_ready(remote.number)
        key = f"{slug}-pr-{remote.number}"
        pr_links.declare_pr(ledger, key, {"forge": mirror.forge, "url": mirror.repo, "number": remote.number, "pr_url": remote.url, "head": head,
                                          "opener": actor(), "pr_title": title, "draft": remote.draft, "state": "open", "synced_at": now()})
        pr_links.declare_no_item(ledger, key, reason)
    return Opened("", remote.number, remote.url, remote.draft, "" if remote.assignee == login else login, adopted)


# -- check -------------------------------------------------------------------------

def _describe(box: pr_checklist.Box) -> str:
    return f"[{'x' if box.ticked else ' '}] {box.address} {box.text}"


def check_pull_request(
    config: Config, number: int, names: list[str], every: bool, listing: bool, target: str | None,
    build: Build | None = None, drop: str | None = None, reason: str | None = None, force: bool = False,
    add: list[str] | None = None, on_behalf_of: str | None = None,
) -> str:
    if add:
        if names or every or listing or drop is not None or reason or force:
            raise QewError("--add stands alone: it cannot be combined with ticking, --all, --list, --drop, --reason or --force", 2)
        return _add_items(config, number, add, target, build, on_behalf_of)
    if drop is not None:
        if names or every or listing:
            raise QewError("--drop stands alone: it cannot be combined with ticking, --all or --list", 2)
        if not (reason or "").strip():
            raise QewError("--drop needs --reason TEXT: say why the item will not be finished", 2)
        return _drop_item(config, number, drop, reason or "", force, target, build, on_behalf_of)
    if reason or force:
        raise QewError("--reason and --force belong to --drop", 2)
    chosen = [bool(names), every, listing]
    if sum(chosen) != 1:
        raise QewError("name checklist items, or pass exactly one of --all and --list", 2)
    loaded = load(config, number, target, build, owned=not listing, on_behalf_of=on_behalf_of)
    with forge_errors(loaded.record.target):
        first = loaded.forge.read_pull_request(number)
    if first.state == "merged" and not pr_unticked.gates(loaded.snapshot.ledger):
        pass  # schema 9: the boxes are a display of work steps, so a merge that came first still lets them be ticked
    else:
        refuse_finished(number, first, "have its checklist edited")
    items = pr_checklist.boxes(first.body)
    if listing:
        return "\n".join(_describe(b) for b in items) or f"pr #{number} has no checklist"
    targets = [b for b in items if not b.ticked] if every else pr_checklist.resolve(items, names)
    targets = [b for b in targets if not b.ticked]
    if not targets:
        return f"pr #{number} checked: nothing to tick"
    edited = pr_checklist.tick(first.body, targets)
    _write_body(loaded, number, first, edited)
    return f"pr #{number} checked: {' '.join(b.address for b in targets)}"


def _write_body(loaded: Loaded, number: int, first: RemotePullRequest, edited: str) -> None:
    """Write `edited` only if the body is still what `first` read, and succeed only once the forge shows it."""
    with forge_errors(loaded.record.target):
        latest = loaded.forge.read_pull_request(number)
        if latest.body != first.body:
            raise QewError(f"pr #{number} body changed while it was being edited; nothing written, run again", 3)
        written = loaded.forge.update_pull_request_body(number, edited)
    if written.body != edited:
        raise QewError(f"pr #{number} body did not take the edit; the forge still shows the old checklist", 3)


@dataclass(frozen=True)
class Projected:
    changed: bool
    drifted: bool  # the block on the forge differed from the ledger's declaration (and was not simply missing)


def project_links(config: Config, number: int, target: str | None, build: Build | None = None, on_behalf_of: str | None = None,
                  owned: bool = True) -> Projected:
    """Write the ledger's link declaration into the open pull request's description block; nothing else in the body changes.
    A schema 8 ledger has no block, and a finished pull request keeps the one it was merged with."""
    loaded = load(config, number, target, build, owned=owned, on_behalf_of=on_behalf_of)
    ledger = loaded.snapshot.ledger
    if ledger.schema < pr_links.LINKS_SCHEMA:
        return Projected(False, False)
    landed = pr_links.last_report(ledger, loaded.record.mirror_file)
    block = pr_projection.render(loaded.snapshot, pr_links.load(ledger, loaded.record.mirror_file), landed)
    with forge_errors(loaded.record.target):
        first = loaded.forge.read_pull_request(number)
    if first.state != "open" and not landed:  # a finished pull request keeps the block it was merged with, unless a landing report is to be added
        return Projected(False, False)
    shown = pr_projection.current(first.body)
    edited = pr_projection.apply(first.body, block)
    if edited == first.body:
        return Projected(False, False)
    _write_body(loaded, number, first, edited)
    return Projected(True, shown is not None)


def _entry_text(snapshot: Snapshot, item_id: str) -> str:
    title = " ".join(snapshot.items[item_id].title.split())
    if "<!--" in title or "-->" in title:
        raise QewError(f"{item_id}: the title carries a comment marker; rename the item first", 2)
    pr_body.refuse_closing_references(title, f"the title of {item_id}")
    return title


def _add_items(config: Config, number: int, references: list[str], target: str | None, build: Build | None, on_behalf_of: str | None) -> str:
    """Add an unticked Progress entry for each item (named by its title), keep every other byte, and note it on the covered items."""
    loaded = load(config, number, target, build, on_behalf_of=on_behalf_of)
    ledger = loaded.snapshot.ledger
    if not pr_unticked.gates(ledger):
        return _add_steps(loaded, number, references)
    ids = [ledger.resolve(reference, list(loaded.snapshot.items)) for reference in references]
    if len(set(ids)) != len(ids):
        raise QewError("an item is named twice", 2)
    entries = [(item_id, _entry_text(loaded.snapshot, item_id)) for item_id in ids]
    with forge_errors(loaded.record.target):
        first = loaded.forge.read_pull_request(number)
    refuse_finished(number, first, "have its checklist edited")
    edited = pr_checklist.add(first.body, entries)
    _write_body(loaded, number, first, edited)
    for item_id in pr_record.comment_targets(loaded.record):
        ledger.append_event(item_id, "commented", text=f"added progress entries to pull request #{number}: {' '.join(ids)}", author=actor())
    _cover(ledger, loaded.record, ids)
    return f"pr #{number} added: {' '.join(ids)}"


def _add_steps(loaded: Loaded, number: int, texts: list[str]) -> str:
    """Schema 9: `--add` appends free-text work steps (no item, no marker, nothing covered) after the last box."""
    steps = []
    for text in texts:
        one = " ".join(text.split())
        if not one or "<!--" in one or "-->" in one:
            raise QewError("a checklist step is one line of text without comment markers", 2)
        pr_body.refuse_closing_references(one, "the checklist step")
        steps.append(("", one))
    with forge_errors(loaded.record.target):
        first = loaded.forge.read_pull_request(number)
    refuse_finished(number, first, "have its checklist edited")
    _write_body(loaded, number, first, pr_checklist.add(first.body, steps))
    return f"pr #{number} added {len(steps)} step(s)"


def _cover(ledger: Ledger, record: pr_record.PrRecord, wanted: list[str]) -> list[str]:
    """Append the items not yet covered to the pull request record; returns the ones added."""
    added = [i for i in dict.fromkeys(wanted) if i not in record.items]
    if added:
        pr_record.update_mirror(ledger, record, items=[*record.items, *added])
    return added


def sync_items(config: Config, number: int, target: str | None, build: Build | None = None, on_behalf_of: str | None = None) -> str:
    """Re-derive the covered items: the recorded ones, the root's open descendants, and every item with a Progress box.

    Only adds: a covered item never leaves the record here (that is `--drop`). Items whose box was dropped are not re-added."""
    loaded = load(config, number, target, build, on_behalf_of=on_behalf_of)
    snapshot = loaded.snapshot
    if not pr_unticked.gates(snapshot.ledger):
        raise QewError(f"on this ledger a pull request covers what its link declaration says: change it with `qew pr link {number} --closes ITEM...` / `--remains` / `pr unlink`", 2)
    with forge_errors(loaded.record.target):
        body = loaded.forge.read_pull_request(number)
    refuse_finished(number, body, "have its covered items changed")
    held = pr_record.mirror_of(snapshot.ledger, loaded.record)
    dropped = {str(d).split(":", 1)[0] for d in (held.get("dropped", []) if held else [])}
    boxed = [b.address for b in pr_checklist.boxes(body.body) if b.address in snapshot.items]
    wanted = [i for i in [*pr_record.covered_by(snapshot, loaded.record.host), *boxed] if i not in dropped]
    added = _cover(snapshot.ledger, loaded.record, wanted)
    if added:
        for item_id in loaded.record.items:
            snapshot.ledger.append_event(item_id, "commented", text=f"pull request #{number} now covers: {' '.join(added)}", author=actor())
    return f"pr #{number} covers {' '.join([*loaded.record.items, *added])}" + (f" (added {' '.join(added)})" if added else " (unchanged)")


def _drop_item(config: Config, number: int, name: str, reason: str, force: bool, target: str | None, build: Build | None, on_behalf_of: str | None) -> str:
    """Remove one checklist box from the body, keep every other byte, and record the drop on the item and the pull request record."""
    loaded = load(config, number, target, build, on_behalf_of=on_behalf_of)
    with forge_errors(loaded.record.target):
        first = loaded.forge.read_pull_request(number)
    refuse_finished(number, first, "have its checklist edited")
    (box,) = pr_checklist.resolve(pr_checklist.boxes(first.body), [name])
    if box.ticked and not force:
        raise QewError(f"checklist item `{name}` is already ticked: it is finished work; pass --force to drop it anyway", 2)
    covered = box.address in loaded.record.items
    if covered and loaded.record.items == (box.address,):
        raise QewError(f"pr #{number} covers only {box.address}: dropping it would leave nothing; close the pull request instead (`qew pr close {number}`)", 2)
    edited = pr_checklist.drop(first.body, box)
    _write_body(loaded, number, first, edited)
    ledger = loaded.snapshot.ledger
    text = reason.strip()
    for item_id in pr_record.comment_targets(loaded.record):
        ledger.append_event(item_id, "commented", text=f"dropped checklist item {box.address} ({box.text}) from pull request #{number}: {text}", author=actor())
    current = pr_record.mirror_of(ledger, loaded.record)
    previously = list(current.get("dropped", [])) if current else []
    kept = [i for i in loaded.record.items if i != box.address]
    pr_record.update_mirror(ledger, loaded.record, dropped=[*previously, f"{box.address}: {text}"],
                            **({"items": kept} if covered else {}))
    return f"pr #{number} dropped: {box.address}"


# -- ready -------------------------------------------------------------------------

@dataclass(frozen=True)
class Readied:
    number: int
    changed: bool

    def render(self, as_json: bool) -> str:
        if as_json:
            return json.dumps({"number": self.number, "ready": True, "changed": self.changed, "schema_version": SCHEMA_VERSION}, sort_keys=True)
        return f"pr #{self.number} ready" if self.changed else f"pr #{self.number} already ready (unchanged)"


def mark_ready(
    config: Config, number: int, target: str | None, build: Build | None = None,
    sleep: Callable[[float], None] | None = None, on_behalf_of: str | None = None,
) -> Readied:
    result = ready_many(config, [number], target, build, sleep, on_behalf_of)[0]
    if isinstance(result, QewError):
        raise result
    return result


def ready_many(
    config: Config, numbers: list[int], target: str | None, build: Build | None = None,
    sleep: Callable[[float], None] | None = None, on_behalf_of: str | None = None, override: str | None = None,
) -> list[Readied | QewError]:
    """Mark each pull request ready, in the order of the numbers: one ledger snapshot for all, the forge writes side by side,
    the ledger records written one after another. A refusal on one member is that member's result; the others still go.
    A draft with unticked Progress boxes is refused unless `override` (a reason) is given; the override is then recorded."""
    ledger = ledger_for(config)
    shared = (ledger, ledger.snapshot())
    loaded: list[Loaded | QewError] = []
    for number in numbers:
        try:
            member = load(config, number, target, build, on_behalf_of=on_behalf_of, shared=shared)
            refuse_held(member, "be marked ready")
            loaded.append(member)
        except QewError as error:
            loaded.append(error)

    def flip(member: Loaded) -> tuple[Outcome, RemotePullRequest]:
        number, forge = member.record.number, member.forge
        with forge_errors(member.record.target):
            before = forge.read_pull_request(number)
            refuse_finished(number, before, "be marked ready")
            if before.draft and override is None and pr_unticked.gates(member.snapshot.ledger):
                pr_unticked.refuse(number, before.body, override=True)
            outcome = apply_and_verify(
                before,
                lambda: forge.mark_pull_request_ready(number),
                lambda: forge.read_pull_request(number),
                lambda pull: not pull.draft,
                sleep=sleep,
            )
            return outcome, before

    results: list[Readied | QewError] = []
    with ThreadPoolExecutor(max_workers=READERS) as pool:
        pending = [member if isinstance(member, QewError) else (member, pool.submit(flip, member)) for member in loaded]
        for number, entry in zip(numbers, pending):
            if isinstance(entry, QewError):
                results.append(entry)
                continue
            member, future = entry
            try:
                outcome, before = future.result()
            except QewError as error:
                results.append(error)
                continue
            if outcome == Outcome.NOT_APPLIED:
                results.append(QewError(f"pr #{number} is still a draft after the forge accepted the change; nothing is known to have changed", 4))
                continue
            with replication.section("pr-ready"):
                pr_record.update_mirror(member.snapshot.ledger, member.record, draft=False)
            boxes = pr_unticked.unticked(before.body) if before.draft and pr_unticked.gates(member.snapshot.ledger) else []
            if override is not None and boxes:
                try:
                    record_override(member, before, boxes, override)
                except QewError as error:
                    results.append(error)
                    continue
            results.append(Readied(number, outcome == Outcome.VERIFIED))
    return results


def record_override(loaded: Loaded, first: RemotePullRequest, boxes: list[pr_checklist.Box], reason: str) -> None:
    """Leave the integrator the trace of an override: a comment on each unticked item and a line in the body (who, when, why)."""
    number = loaded.record.number
    ledger = loaded.snapshot.ledger
    for box in boxes:
        if box.address in loaded.snapshot.items:
            ledger.append_event(box.address, "commented", text=f"pull request #{number} went ahead with this box unticked: {reason}", author=actor())
    line = pr_unticked.override_line(actor(), now(), boxes, reason)
    _write_body(loaded, number, first, first.body.rstrip("\n") + "\n\n" + line + "\n")


def print_readied(config: Config, numbers: list[int], target: str | None, as_json: bool, on_behalf_of: str | None, override: str | None = None) -> None:
    """One pull request prints as before; several print one line (or one JSON list) in the order given, then the refusals
    are raised together with the first one's exit code."""
    results = ready_many(config, list(dict.fromkeys(numbers)), target, on_behalf_of=on_behalf_of, override=override)
    done = [result for result in results if isinstance(result, Readied)]
    failed = [result for result in results if isinstance(result, QewError)]
    if len(results) == 1 and done:
        print(done[0].render(as_json))
    elif as_json and done:
        print(json.dumps([json.loads(readied.render(True)) for readied in done]))
    elif done:
        print("\n".join(readied.render(False) for readied in done))
    if failed:
        raise QewError("; ".join(str(error) for error in failed), failed[0].exit_code)


@dataclass(frozen=True)
class Drafted:
    number: int
    changed: bool

    def render(self, as_json: bool) -> str:
        if as_json:
            return json.dumps({"number": self.number, "draft": True, "changed": self.changed, "schema_version": SCHEMA_VERSION}, sort_keys=True)
        return f"pr #{self.number} draft" if self.changed else f"pr #{self.number} already a draft (unchanged)"


def mark_draft(
    config: Config, number: int, target: str | None, build: Build | None = None,
    sleep: Callable[[float], None] | None = None, on_behalf_of: str | None = None,
) -> Drafted:
    """Move a recorded pull request back to draft (same ownership as ready), read back; a pull request that is not an open
    ready one is refused or unchanged. The inverse of `mark_ready`, so no covered item's state is touched."""
    loaded = load(config, number, target, build, on_behalf_of=on_behalf_of)
    forge = loaded.forge
    with forge_errors(loaded.record.target):
        before = forge.read_pull_request(number)
        refuse_finished(number, before, "be moved back to draft")
        outcome = apply_and_verify(
            before,
            lambda: forge.mark_pull_request_draft(number),
            lambda: forge.read_pull_request(number),
            lambda pull: pull.draft,
            sleep=sleep,
        )
    if outcome == Outcome.NOT_APPLIED:
        raise QewError(f"pr #{number} is still ready after the forge accepted the change; nothing is known to have changed", 4)
    pr_record.update_mirror(loaded.snapshot.ledger, loaded.record, draft=True)
    return Drafted(number, outcome == Outcome.VERIFIED)


@dataclass(frozen=True)
class Rebodied:
    number: int
    changed: bool

    def render(self, as_json: bool) -> str:
        if as_json:
            return json.dumps({"number": self.number, "changed": self.changed, "schema_version": SCHEMA_VERSION}, sort_keys=True)
        return f"pr #{self.number} body replaced" if self.changed else f"pr #{self.number} body (unchanged)"


def replace_body(config: Config, number: int, body_file: str, target: str | None, build: Build | None = None, on_behalf_of: str | None = None) -> Rebodied:
    """Replace a recorded, open pull request's body with the file's text (same ownership as ready), keeping the Progress boxes."""
    proposed = _body_file(body_file)
    if not proposed.strip():
        raise QewError(f"--body-file {body_file} is empty", 2)
    pr_body.refuse_closing_references(proposed, "the new body")
    loaded = load(config, number, target, build, on_behalf_of=on_behalf_of)
    with forge_errors(loaded.record.target):
        first = loaded.forge.read_pull_request(number)
    refuse_finished(number, first, "have its body replaced")
    edited = pr_checklist.replace(first.body, proposed)
    if edited == first.body:
        return Rebodied(number, False)
    _write_body(loaded, number, first, edited)
    return Rebodied(number, True)


# -- label -------------------------------------------------------------------------

@dataclass(frozen=True)
class Labelled:
    number: int
    changed: bool
    labels: tuple[str, ...]

    def render(self, as_json: bool) -> str:
        if as_json:
            return json.dumps({"number": self.number, "changed": self.changed, "labels": list(self.labels), "schema_version": SCHEMA_VERSION}, sort_keys=True)
        return f"pr #{self.number} labels: {', '.join(self.labels) or 'none'}" + ("" if self.changed else " (unchanged)")


def _label_name(name: str) -> str:
    if not name.strip() or name != name.strip() or len(name) > 50 or "," in name or not name.isprintable():
        raise QewError(f"label {name!r} is not a label name: 1 to 50 printable characters, no comma, no edge whitespace", 2)
    return name


def label_pull_request(
    config: Config, number: int, add: list[str], remove: list[str], target: str | None, build: Build | None = None,
    sleep: Callable[[float], None] | None = None, on_behalf_of: str | None = None,
) -> Labelled:
    """Add and remove labels on a recorded pull request (same ownership as ready, judged for `on_behalf_of` when given), keeping
    every other label, and succeed only once the forge shows the wanted set."""
    adding, removing = [_label_name(n) for n in dict.fromkeys(add)], [_label_name(n) for n in dict.fromkeys(remove)]
    if not adding and not removing:
        raise QewError("name labels to --add or --remove", 2)
    clash = sorted(set(adding) & set(removing))
    if clash:
        raise QewError(f"{', '.join(clash)} is both added and removed", 2)
    loaded = load(config, number, target, build, on_behalf_of=on_behalf_of)
    forge = loaded.forge
    with forge_errors(loaded.record.target):
        before = forge.read_pull_request(number)
        wanted = tuple(dict.fromkeys([*(l for l in before.labels if l not in removing), *adding]))
        if set(wanted) == set(before.labels):
            return Labelled(number, False, before.labels)
        outcome = apply_and_verify(
            before,
            lambda: forge.set_pull_request_labels(number, wanted),
            lambda: forge.read_pull_request(number),
            lambda pull: set(pull.labels) == set(wanted),
            sleep=sleep,
        )
        after = forge.read_pull_request(number)
    if outcome == Outcome.NOT_APPLIED:
        raise QewError(f"pr #{number} does not show {', '.join(adding + removing)} after the forge accepted the change; nothing is known to have changed", 4)
    return Labelled(number, True, after.labels)


# -- sync --------------------------------------------------------------------------

@dataclass(frozen=True)
class Retitled:
    number: int
    changed: bool

    def render(self, as_json: bool) -> str:
        if as_json:
            return json.dumps({"number": self.number, "retitled": self.changed, "schema_version": SCHEMA_VERSION}, sort_keys=True)
        return f"pr #{self.number} title updated" if self.changed else f"pr #{self.number} title unchanged"


def sync_title(
    config: Config, number: int, target: str | None, build: Build | None = None, sleep: Callable[[float], None] | None = None,
    on_behalf_of: str | None = None,
) -> Retitled:
    """Set an open pull request's title to its item's current title, read it back and record the change on the item.

    Only the title: the body is composed once at open from --what/--why/--testing and carries the checklist's ticks, so it is
    never regenerated."""
    loaded = load(config, number, target, build, on_behalf_of=on_behalf_of)
    from qew import pr_block  # imports this module for the loading pieces

    base = loaded.record.title or loaded.snapshot.items[pr_record.comment_targets(loaded.record)[0]].title
    wanted = base + pr_block.suffix(loaded.record.blockers)
    forge = loaded.forge
    with forge_errors(loaded.record.target):
        before = forge.read_pull_request(number)
        refuse_finished(number, before, "be retitled")
        if before.title == wanted:
            return Retitled(number, False)
        outcome = apply_and_verify(
            before,
            lambda: forge.update_pull_request_title(number, wanted),
            lambda: forge.read_pull_request(number),
            lambda pull: pull.title == wanted,
            sleep=sleep,
        )
    if outcome == Outcome.NOT_APPLIED:
        raise QewError(f"pr #{number} still has its old title after the forge accepted the change; nothing is known to have changed", 4)
    pr_record.note(loaded.snapshot.ledger, loaded.record, f"pull request #{number} retitled: {before.title!r} -> {wanted!r}")
    return Retitled(number, True)


@dataclass(frozen=True)
class Titled:
    number: int
    title: str
    changed: bool

    def render(self, as_json: bool) -> str:
        if as_json:
            return json.dumps({"number": self.number, "title": self.title, "changed": self.changed, "schema_version": SCHEMA_VERSION}, sort_keys=True)
        return f"pr #{self.number} titled {self.title!r}" if self.changed else f"pr #{self.number} title unchanged"


TITLE_LIMIT = 256  # the forge's own limit on a pull request title


def set_title(
    config: Config, number: int, text: str, target: str | None, build: Build | None = None, sleep: Callable[[float], None] | None = None,
    on_behalf_of: str | None = None,
) -> Titled:
    """Give one pull request its own title: the forge shows it (plus the blocked-by suffix while it is blocked), the ledger keeps it
    on the pull request's record, and `pr sync` writes it back instead of the item's title."""
    title = text.strip()
    if not title or "\n" in title or "\r" in title or len(title) > TITLE_LIMIT:
        raise QewError(f"a pull request title is one line of 1 to {TITLE_LIMIT} characters", 2)
    loaded = load(config, number, target, build, on_behalf_of=on_behalf_of)
    from qew import pr_block  # imports this module for the loading pieces

    wanted = title + pr_block.suffix(loaded.record.blockers)
    forge = loaded.forge
    changed = False
    with forge_errors(loaded.record.target):
        before = forge.read_pull_request(number)
        refuse_finished(number, before, "be retitled")
        if before.title != wanted:
            outcome = apply_and_verify(
                before,
                lambda: forge.update_pull_request_title(number, wanted),
                lambda: forge.read_pull_request(number),
                lambda pull: pull.title == wanted,
                sleep=sleep,
            )
            if outcome == Outcome.NOT_APPLIED:
                raise QewError(f"pr #{number} still has its old title after the forge accepted the change; nothing is known to have changed", 4)
            changed = True
    if loaded.record.title != title:
        with replication.section("pr-title"):
            pr_record.update_mirror(loaded.snapshot.ledger, loaded.record, pr_title=title)
            pr_record.note(loaded.snapshot.ledger, loaded.record, f"pull request #{number} titled {title!r}")
    return Titled(number, title, changed)


# -- close -------------------------------------------------------------------------

@dataclass(frozen=True)
class Closed:
    number: int
    changed: bool

    def render(self, as_json: bool) -> str:
        if as_json:
            return json.dumps({"number": self.number, "closed": True, "changed": self.changed, "schema_version": SCHEMA_VERSION}, sort_keys=True)
        return f"pr #{self.number} closed" if self.changed else f"pr #{self.number} already closed (unchanged)"


def close_pull_request(
    config: Config, number: int, target: str | None, build: Build | None = None,
    sleep: Callable[[float], None] | None = None, item: str | None = None, reason: str | None = None, on_behalf_of: str | None = None,
) -> Closed:
    """Close a recorded, unmerged pull request, read it back, then record `closed` in its mirror.

    `item` names the item that carries the remainder of a pull request qew never recorded (a legacy draft): it is
    adopted onto that item and closed, with `reason` kept in the ledger. A merged one is refused either way."""
    if item is not None:
        return _close_legacy(config, number, target, build, sleep, item, reason)
    loaded = load(config, number, target, build, on_behalf_of=on_behalf_of)
    forge = loaded.forge
    with forge_errors(loaded.record.target):
        before = forge.read_pull_request(number)
        if before.state == "merged":
            raise QewError(f"pr #{number} is merged; a merged pull request cannot be closed", 2)
        outcome = apply_and_verify(
            before,
            lambda: forge.close_pull_request(number),
            lambda: forge.read_pull_request(number),
            lambda pull: pull.state == "closed",
            sleep=sleep,
        )
    if outcome == Outcome.NOT_APPLIED:
        raise QewError(f"pr #{number} is still open after the forge accepted the close; nothing is known to have changed", 4)
    with replication.section("pr-close"):
        pr_record.update_mirror(loaded.snapshot.ledger, loaded.record, state="closed")
        ledger = loaded.snapshot.ledger
        if ledger.schema >= pr_links.LINKS_SCHEMA:  # the declaration stays as history; the items it named are told it will not land
            for item_id, role in pr_links.load(ledger, loaded.record.mirror_file).roles.items():
                if item_id in loaded.snapshot.items:
                    ledger.append_event(item_id, "commented", text=f"pull request #{number} was closed unmerged; its {role} link no longer applies", author=actor())
    return Closed(number, outcome == Outcome.VERIFIED)


def _close_legacy(config: Config, number: int, target: str | None, build: Build | None, sleep: Callable[[float], None] | None,
                  item: str, reason: str | None) -> Closed:
    pr_record.positive_number(number)
    if not (reason or "").strip():
        raise QewError("closing an unrecorded pull request needs --reason TEXT: say why it is closed", 2)
    ledger = ledger_for(config)
    try:
        recorded = pr_record.find(ledger, number, target)
    except QewError:
        recorded = None
    snapshot = ledger.snapshot()
    item_id = ledger.resolve(item, list(snapshot.items))
    if recorded is not None:
        if item_id in recorded.items:  # a rerun of the adoption: closed already is the answer, else the ordinary close
            with forge_errors(recorded.target):
                if _build(build, mirror_for(config, ledger, recorded.target)).read_pull_request(number).state == "closed":
                    return Closed(number, True)
            return close_pull_request(config, number, target, build, sleep)
        raise QewError(f"pull request #{number} is already recorded for {' '.join(recorded.items)}; close it without --item", 2)
    mirrors = [m for m in mirrors_with_boards(ledger, config) if not target or target in ledger_config.mirror_slug(m)]
    if len(mirrors) != 1:
        raise QewError(f"{len(mirrors)} mirror targets match; pass --target", 2)
    mirror = mirrors[0]
    slug = ledger_config.mirror_slug(mirror)
    forge = _build(build, mirror)
    with forge_errors(slug):
        before = forge.read_pull_request(number)
        if before.state == "merged":
            raise QewError(f"pr #{number} is merged; a merged pull request cannot be closed", 2)
        outcome = Outcome.VERIFIED
        if before.state == "open":
            outcome = apply_and_verify(
                before,
                lambda: forge.close_pull_request(number),
                lambda: forge.read_pull_request(number),
                lambda pull: pull.state == "closed",
                sleep=sleep,
            )
    if outcome == Outcome.NOT_APPLIED:
        raise QewError(f"pr #{number} is still open after the forge accepted the close; nothing is known to have changed", 4)
    with replication.section("pr-close"):
        text = (reason or "").strip()
        ledger.write_mirror(item_id, f"{slug}-pr-{number}", {
            "forge": mirror.forge, "url": mirror.repo, "kind": "pr", "draft": before.draft, "state": "closed", "number": number,
            "pr_url": before.url, "head": before.head_branch, "opener": "", "items": [item_id], "synced_at": now(),
        })
        ledger.append_event(item_id, "commented", text=f"closed legacy pull request #{number}: {text}", author=actor())
    return Closed(number, outcome == Outcome.VERIFIED)


# -- merge -------------------------------------------------------------------------

@dataclass(frozen=True)
class MergeOptions:
    auto: bool = False
    admin: bool = False
    other_author: bool = False
    reason: str | None = None
    check: bool = False
    expect_head: str | None = None  # the head the caller's own gate checked: a different head on the forge is refused


@dataclass(frozen=True)
class Merged:
    number: int
    head_sha: str
    merge_sha: str
    merged: bool  # False when auto-merge was only enabled
    items: tuple[str, ...]
    lines: tuple[str, ...]

    def render(self, as_json: bool) -> str:
        if as_json:
            payload = {"merged": self.merged, "number": self.number, "head_sha": self.head_sha, "items": list(self.items), "schema_version": SCHEMA_VERSION}
            if not self.merged:
                payload["auto_merge"] = True
            return json.dumps(payload, sort_keys=True)
        return "\n".join(self.lines)


def _merge_options(options: MergeOptions) -> str:
    reason = (options.reason or "").strip()
    if options.auto and options.admin:
        raise QewError("--auto and --admin contradict each other: auto waits for checks, admin skips them", 2)
    if (options.admin or options.other_author) and not reason:
        raise QewError("--admin and --other-author each need --reason TEXT", 2)
    if reason and not (options.admin or options.other_author):
        raise QewError("--reason only goes with --admin or --other-author", 2)
    if options.expect_head is not None and not re.fullmatch(r"[0-9a-f]{12,64}", options.expect_head):
        raise QewError(f"--expect-head takes the checked head as 12 to 64 lowercase hex digits, not `{options.expect_head}`", 2)
    return reason


def _enable_auto(loaded: Loaded, pull: RemotePullRequest) -> RemotePullRequest:
    forge, target = loaded.forge, loaded.record.target
    try:
        required = forge.requires_status_checks(pull.base_branch)
    except Unsupported:
        raise QewError(f"{target} cannot report whether {pull.base_branch} requires status checks; --auto is refused", 4) from None
    except ForgeError as error:
        raise QewError(f"{target}: cannot read the rules of {pull.base_branch}: {error.detail}", 4) from None
    if not required:
        raise QewError(
            f"pr #{pull.number} would merge immediately: {pull.base_branch} requires no status checks, so --auto would skip CI", 3
        )
    try:
        after = forge.enable_auto_merge(pull.number, pull.head_sha)
    except Unsupported:
        raise QewError(f"{target} does not support auto-merge; nothing was changed", 3) from None
    if not after.auto_merge:
        raise QewError(f"pr #{pull.number} does not show auto-merge enabled after the forge accepted it", 3)
    return after


def land_declared(config: Config, merged: list[tuple[Loaded, str]], merge_sha: str, integrator: str | None = None) -> list[str]:
    """Land the declarations of pull requests that just merged (schema 9): the slow part (fetching the target, listing each
    pull request's own changes) runs first, the ledger writes in one short section, and nothing here refuses: the merge is done."""
    from qew import pr_land  # imports this module for the loading pieces

    ledger = merged[0][0].snapshot.ledger
    code_vcs.refresh(config.root)
    members = [pr_land.Member(loaded.record, head, pr_links.load(ledger, loaded.record.mirror_file)) for loaded, head in merged]
    with code_vcs.remembering():  # every question about the target is asked of git or jj once, before the lock, and answered from memory inside it
        pr_land.prefetch(config, members)
        own = {member.record.number: pr_land._own(config, member, merge_sha) for member in members}
        with replication.section("pr-land"):
            lines = pr_land.land(config, members, merge_sha, own, integrator).lines
            pr_links.record_report(ledger, members[0].record.mirror_file, lines)
    try:
        project_links(config, members[0].record.number, None, owned=False)
    except QewError as error:
        print(f"qew: pr #{members[0].record.number}: landed, but its description was not updated with the report ({error})", file=sys.stderr)
    return lines


def hand_off(loaded: Loaded, number: int) -> list[str]:
    """What is left per covered item once the merge landed; the gate already proved evidence and children."""
    lines = []
    for item_id in pr_gate.open_work(loaded.states, loaded.record):
        if loaded.states[item_id] != State.CLAIMED:
            lines.append(f"{item_id}: {loaded.states[item_id].value}, unclaimed; nothing to complete yet")
        elif loaded.snapshot.items[item_id].kind == Kind.EPIC:
            lines.append(f"{item_id}: qew complete {item_id} (after its children)")
        else:
            lines.append(f"{item_id}: evidence recorded; qew complete {item_id}")
    lines.append(f"or land everything at once: qew land {number}")
    return lines


def branch_line(cleanup: branch_cleanup.HeadFate, branch: str) -> list[str]:
    """The merge output about the head branch; a failure to delete it is a warning on stderr, never an error."""
    if cleanup.fate == branch_cleanup.Fate.DELETED:
        return [f"branch {branch} deleted"]
    if cleanup.fate == branch_cleanup.Fate.KEPT:
        return [f"branch {branch} kept: {cleanup.note}"]
    print(f"qew: branch {branch} not deleted: {untrusted_text.show(cleanup.note).text}", file=sys.stderr)
    return []


def _merge_gates(
    config: Config, loaded: Loaded, pull: RemotePullRequest, options: MergeOptions, contained: bool = False,
) -> list[Callable[[], None]]:
    """Every refusal `pr merge` applies before it touches anything, in the order it applies them; each raises `QewError`.
    `contained` is a batch follower whose head the lead holds: it is never merged itself, so its own conflicts do not count."""
    number = loaded.record.number

    def expected() -> None:
        if options.expect_head is not None and not pull.head_sha.startswith(options.expect_head):
            raise QewError(f"pr #{number} head moved: your gate checked {options.expect_head[:12]} but the forge head is {pull.head_sha[:12]}; "
                           "nothing was merged. Check the new head, then merge again", 2)

    def draft() -> None:
        if pull.draft:
            raise QewError(f"pr #{number} is a draft; run `qew pr ready {number}`", 2)

    def mergeable() -> None:
        if pull.mergeable is None:
            raise QewError(f"pr #{number} merge state still unknown after waiting {sum(MERGE_STATE_DELAYS):g}s; the forge is slow to compute it, "
                           "retry in a moment", 2)
        if not pull.mergeable:
            raise QewError(f"pr #{number} has conflicts with {pull.base_branch}", 2)

    def boxes() -> None:
        unticked = [b for b in pr_checklist.boxes(pull.body) if not b.ticked] if pr_unticked.gates(loaded.snapshot.ledger) else []
        if unticked:
            raise QewError(pr_unticked.explain(number, unticked), 2)

    def checks() -> None:
        if pull.checks not in ("passing", "none", "failing", "pending"):
            raise QewError(f"pr #{number} checks are {pull.checks!r}, which is not a known state; refusing to guess", 4)
        if pull.checks == "failing" and not options.admin:
            raise QewError(f"pr #{number} checks are failing", 3)
        if pull.checks == "pending" and not options.admin and not options.auto:
            raise QewError(f"pr #{number} checks are pending (wait, or pass --auto where the base branch requires checks)", 3)

    def declared() -> None:
        if not pr_links.load(loaded.snapshot.ledger, loaded.record.mirror_file).declared:
            raise QewError(f"pr #{number} has no link declaration: a pull request must say what it does to ledger items "
                           f"(`qew pr link {number} --closes ITEM...`, `--remains`, `--related`, or `--no-item REASON`; a pre-schema-9 record: `qew pr migrate {number}`)", 2)

    if loaded.snapshot.ledger.schema >= pr_links.LINKS_SCHEMA:  # the declaration decides; its bookkeeping is landed after the merge, never refused after it
        return [
            lambda: refuse_held(loaded, "merge"),
            lambda: refuse_finished(number, pull, "merge"),
            expected, declared, draft, *([] if contained else [mergeable]),
            lambda: pr_gate.require_declared(config, loaded.snapshot, loaded.record, pull.head_sha),
            checks,
        ]
    return [
        lambda: refuse_held(loaded, "merge"),
        lambda: refuse_finished(number, pull, "merge"),
        expected, draft, *([] if contained else [mergeable]), boxes,
        lambda: pr_gate.refuse_open_children(loaded.snapshot, loaded.record, loaded.states),
        lambda: pr_gate.refuse_missing_evidence(config, loaded.snapshot, loaded.record, loaded.states, pull.head_sha),
        checks,
    ]


def _computing(pull: RemotePullRequest) -> bool:
    return pull.mergeable is None and pull.state == "open" and not pull.draft


def settle(pulls: dict[int, RemotePullRequest], reread: Callable[[int], RemotePullRequest],
           sleep: Callable[[float], None] | None = None) -> dict[int, RemotePullRequest]:
    """Wait out pull requests whose forge `mergeable` is still None (GitHub computes it for seconds after a push or a base move).
    All of them share one budget (`MERGE_STATE_DELAYS`, 60 s): each round re-reads only the ones still unknown, side by side, and
    the wait ends as soon as every one has a bool. Those still None when the budget runs out are left as they are for the gate to
    refuse."""
    pulls = dict(pulls)
    for delay in MERGE_STATE_DELAYS:
        unknown = [number for number, pull in pulls.items() if _computing(pull)]
        if not unknown:
            break
        (sleep or time.sleep)(delay)
        with ThreadPoolExecutor(max_workers=READERS) as pool:
            pulls.update(zip(unknown, pool.map(reread, unknown)))
    return pulls


def read_settled(forge: Forge, number: int, sleep: Callable[[float], None] | None = None) -> RemotePullRequest:
    """One pull request read for a merge gate, waited on while the forge computes its merge state."""
    return settle({number: forge.read_pull_request(number)}, forge.read_pull_request, sleep)[number]


def merge_check(
    config: Config, number: int, target: str | None, options: MergeOptions = MergeOptions(), build: Build | None = None,
    contained: bool = False, sleep: Callable[[float], None] | None = None,
) -> list[QewError]:
    """Every refusal `pr merge` would raise for these options, without merging or writing anything; empty when it would go ahead."""
    pr_record.positive_number(number)
    reason = _merge_options(options)
    try:
        loaded = load(config, number, target, build, reason if options.other_author else "", merging=True)
        with forge_errors(loaded.record.target):
            pull = read_settled(loaded.forge, number, sleep)
    except QewError as error:
        return [error]
    return refusals_for(config, loaded, pull, options, contained)


def refusals_for(config: Config, loaded: Loaded, pull: RemotePullRequest, options: MergeOptions, contained: bool = False) -> list[QewError]:
    """The refusals `pr merge` would raise for an already loaded pull request and the forge's reading of it."""
    found: list[QewError] = []
    for gate in _merge_gates(config, loaded, pull, options, contained):
        try:
            gate()
        except QewError as error:
            found.append(error)
    return found


def merge_pull_request(
    config: Config, number: int, target: str | None, options: MergeOptions = MergeOptions(),
    build: Build | None = None, sleep: Callable[[float], None] | None = None, land: bool = True,
) -> Merged:
    pr_record.positive_number(number)
    reason = _merge_options(options)
    loaded = load(config, number, target, build, reason if options.other_author else "", merging=True)
    forge, slug = loaded.forge, loaded.record.target
    with forge_errors(slug):
        pr_budget.refuse_if_short(forge, pr_budget.needed_for_merge(1), f"merging pr #{number}", "nothing was merged")
        pull = read_settled(forge, number, sleep)
    for gate in _merge_gates(config, loaded, pull, options):
        gate()
    waiting = pull.checks == "pending" and not options.admin
    covered = tuple(loaded.record.items)
    lead = [loaded.note] if loaded.note else []
    if waiting:
        with forge_errors(slug):
            enabled = _enable_auto(loaded, pull)
        lines = (*lead, f"pr #{number} auto-merge enabled at {pull.head_sha[:12]}; it merges when the checks pass", *hand_off(loaded, number))
        return Merged(number, pull.head_sha, enabled.merge_sha, False, covered, lines)
    with forge_errors(slug):
        try:
            outcome = apply_and_verify(
                pull,
                lambda: forge.merge_pull_request(number, pull.head_sha, bypass_checks=options.admin),
                lambda: forge.read_pull_request(number),
                lambda current: current.state == "merged",
                delays=(MERGE_RECHECK_SECONDS,),
                sleep=sleep,
            )
        except Unsupported:
            raise QewError(f"{slug} cannot merge past branch protection; nothing was merged", 3) from None
    if outcome == Outcome.NOT_APPLIED:
        raise QewError(f"pr #{number} merge not visible: the forge accepted the call but the pull request is still open", 3)
    ledger = loaded.snapshot.ledger
    with replication.section("pr-merge"):
        pr_record.update_mirror(ledger, loaded.record, draft=False, state="merged")
        if options.admin:
            for item_id in pr_gate.open_work(loaded.states, loaded.record):
                ledger.append_event(item_id, "field", key="admin_merge", old="", new=reason)
    if options.admin:
        lead.append(f"admin merge: {reason}")
    with forge_errors(slug):
        merged = forge.read_pull_request(number)
    where = f" (merge commit {merged.merge_sha[:12]})" if merged.merge_sha else ""
    cleanup = branch_cleanup.delete_merged_head(forge, pull.head_branch, {pull.base_branch, config.target})
    branch = untrusted_text.show(cleanup.name).text
    from qew import pr_block  # imports this module for the loading pieces

    with replication.section("pr-merge"):
        released = pr_block.release_dependents(config, number, build)
    if loaded.snapshot.ledger.schema >= pr_links.LINKS_SCHEMA:
        landing = land_declared(config, [(loaded, pull.head_sha)], merged.merge_sha) if land else []
        lines = (*lead, f"pr #{number} merged at {pull.head_sha[:12]}{where}", *branch_line(cleanup, branch), *landing, *released)
        return Merged(number, pull.head_sha, merged.merge_sha, True, covered, lines)
    lines = (*lead, f"pr #{number} merged at {pull.head_sha[:12]}{where}", *branch_line(cleanup, branch), *hand_off(loaded, number), *released)
    return Merged(number, pull.head_sha, merged.merge_sha, True, covered, lines)
