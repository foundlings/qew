"""`qew pr merge A B C`: pull requests whose heads form one union land through the merge gate once.

One of the pull requests (the lead) has a head that contains every other head. Every member is gated first, the lead is
merged, and each other member must then read as merged on the forge before its mirror record says so.
"""

import argparse
import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from qew import branch_cleanup, code_vcs, pr_budget, pr_gate, pr_block, pr_links, pr_record, replication, untrusted_text, remote_options
from qew.cmd_pr import (
    MERGE_RECHECK_SECONDS, READERS, SCHEMA_VERSION, Build, Loaded, MergeOptions, _merge_options, branch_line, forge_errors, hand_off, land_declared, load,
    merge_pull_request, refusals_for, settle,
)
from qew.ledger_store import ledger_for
from qew.errors import QewError
from qew.ledger_config import Config
from qew.forge import RemotePullRequest


@dataclass
class BatchMerged:
    lead: int
    members: list[int]
    lines: list[str] = field(default_factory=list)
    unmerged: list[int] = field(default_factory=list)

    def render(self, as_json: bool) -> str:
        if as_json:
            return json.dumps({"lead": self.lead, "merged": [n for n in self.members if n not in self.unmerged],
                               "unmerged": self.unmerged, "schema_version": SCHEMA_VERSION}, sort_keys=True)
        return "\n".join(self.lines)


def run(config: Config, arguments: argparse.Namespace, options: MergeOptions) -> bool:
    numbers = list(dict.fromkeys(arguments.number))
    if options.auto:
        raise QewError("--auto does not combine with several pull requests: a batch merges now or not at all", 2)
    members = _members(config, numbers, arguments.target, None, _takeover(options))
    lead = _lead(config, {number: pull for number, (_, pull) in members.items()})  # a follower inside the lead's head never merges alone
    members = _settled(members, lead)
    refusals = [error for number, (loaded, pull) in members.items()
                for error in refusals_for(config, loaded, pull, options, contained=number != lead)]
    if refusals or options.check:
        if refusals:
            raise QewError("; ".join(str(r) for r in refusals), refusals[0].exit_code)
        print(f"pr {', '.join('#' + str(n) for n in numbers)}: qew merge preflight passed (ledger and forge refusals only); nothing was merged")
        return True
    result = merge_batch(config, numbers, arguments.target, options)
    print(result.render(arguments.json))
    if result.unmerged:
        raise QewError(f"pr #{result.lead} merged, but pr {', '.join('#' + str(n) for n in result.unmerged)} did not read as merged on the forge; "
                       "its record was left alone (check the forge, then `qew pr sync` or merge it alone)", 3)
    return True


def _takeover(options: MergeOptions) -> str:
    """The reason that takes over another actor's claim: only with --other-author, as in a single merge."""
    reason = _merge_options(options)
    return reason if options.other_author else ""


def _members(config: Config, numbers: list[int], target: str | None, build: Build | None, reason: str,
             sleep: Callable[[float], None] | None = None) -> dict[int, tuple[Loaded, RemotePullRequest]]:
    """Each pull request with its ledger facts and the forge's reading of it: one ledger snapshot for the batch, the forge read
    side by side. The first failure in the order of the numbers is the one raised, as when they were read one after another."""
    ledger = ledger_for(config)
    shared = (ledger, ledger.snapshot())
    loaded: list[Loaded | QewError] = []
    for number in numbers:
        try:
            loaded.append(load(config, number, target, build, reason, merging=True, shared=shared))
        except QewError as error:
            loaded.append(error)

    batched = _read_together([member for member in loaded if not isinstance(member, QewError)])
    with ThreadPoolExecutor(max_workers=READERS) as pool:
        pending = [member if isinstance(member, QewError) else (member, batched.get(member.record.number) or pool.submit(_read, member))
                   for member in loaded]
        members: dict[int, tuple[Loaded, RemotePullRequest]] = {}
        for number, entry in zip(numbers, pending):
            if isinstance(entry, QewError):
                raise entry
            member, read = entry
            members[number] = (member, read if isinstance(read, RemotePullRequest) else read.result())
        return members


def _read_together(members: list[Loaded]) -> dict[int, RemotePullRequest]:
    """The forge's reading of every member, one batched read per forge target (a union of 36 is a few queries, not 108 calls). A forge
    that cannot answer the batch leaves it to the one-by-one reads, which raise in the order of the numbers."""
    groups: dict[str, list[Loaded]] = {}
    for member in members:
        groups.setdefault(member.record.target, []).append(member)
    found: dict[int, RemotePullRequest] = {}
    for target, group in groups.items():
        try:
            with forge_errors(target):
                found.update(group[0].forge.read_pull_requests([member.record.number for member in group]))
        except QewError:
            continue
    return found


def _settled(members: dict[int, tuple[Loaded, RemotePullRequest]], lead: int,
             sleep: Callable[[float], None] | None = None) -> dict[int, tuple[Loaded, RemotePullRequest]]:
    """Wait for the merge state of the lead only: a follower inside its head is never merged alone, so its own state is not gated."""
    waiting = {lead: members[lead][1]}
    fresh = settle(waiting, lambda number: _read(members[number][0]), sleep)
    return {number: (loaded, fresh.get(number, pull)) for number, (loaded, pull) in members.items()}


def _read(member: Loaded) -> RemotePullRequest:
    with forge_errors(member.record.target):
        return member.forge.read_pull_request(member.record.number)


def _heads(config: Config, numbers: list[int], target: str | None, build: Build | None, reason: str,
           sleep: Callable[[float], None] | None = None) -> dict[int, RemotePullRequest]:
    return {number: pull for number, (_, pull) in _members(config, numbers, target, build, reason, sleep).items()}


def _lead(config: Config, pulls: dict[int, RemotePullRequest]) -> int:
    vcs = code_vcs.detect(config.root)
    for number, pull in pulls.items():
        if all(code_vcs.is_ancestor(config.root, vcs, other.head_sha, pull.head_sha) for n, other in pulls.items() if n != number):
            return number
    branches = [untrusted_text.show(p.head_branch).text for p in pulls.values()]
    first = branches[0]
    remote = remote_options.selected()
    recipe = (f"jj git fetch --remote {remote}; jj new {' '.join(b + '@' + remote for b in branches)}; jj bookmark set {first} -r @; jj git push --remote {remote} --bookmark {first}"
              if vcs == "jj" else
              f"git fetch {remote}; git checkout {first}; git merge {' '.join(remote + '/' + b for b in branches[1:])}; git push {remote} {first}")
    raise QewError(f"no head contains the others, so pr {', '.join('#' + str(n) for n in pulls)} are not one union "
                   f"(or a head is not fetched here yet). Join {', '.join(branches)} into one head: `{recipe}`, then run this again", 2)


def merge_batch(config: Config, numbers: list[int], target: str | None, options: MergeOptions, build: Build | None = None,
                sleep: Callable[[float], None] | None = None) -> BatchMerged:
    reason = _takeover(options)
    members = _members(config, numbers, target, build, reason, sleep)
    pulls = {number: pull for number, (_, pull) in members.items()}
    with forge_errors(members[numbers[0]][0].record.target):
        pr_budget.refuse_if_short(members[numbers[0]][0].forge, pr_budget.needed_for_merge(len(numbers)),
                                  f"merging {len(numbers)} pull requests", "nothing was merged")
    lead = _lead(config, pulls)
    for number, (loaded, pull) in members.items():
        if number != lead:
            pr_gate.require_declared(config, loaded.snapshot, loaded.record, loaded.states, pull.head_sha)
    merged = merge_pull_request(config, lead, target, options, build, sleep, land=False)
    result = BatchMerged(lead, numbers, [*merged.lines])
    landed: list[tuple[Loaded, str]] = [(load(config, lead, target, build, reason, merging=True), pulls[lead].head_sha)]
    followers: list[tuple[int, Loaded, RemotePullRequest, list[str]]] = []  # (number, loaded, pull, branch lines): the forge work, before any ledger write
    for number in numbers:
        if number == lead:
            continue
        loaded = load(config, number, target, build, reason, merging=True)
        forge, slug = loaded.forge, loaded.record.target
        with forge_errors(slug):
            pull = forge.read_pull_request(number)
            if pull.state != "merged":
                (sleep or time.sleep)(MERGE_RECHECK_SECONDS)
                pull = forge.read_pull_request(number)
        if pull.state != "merged":
            result.unmerged.append(number)
            result.lines.append(f"pr #{number}: still {pull.state} on the forge although #{lead} contains its head")
            continue
        cleanup = branch_cleanup.delete_merged_head(forge, pull.head_branch, {pull.base_branch, config.target})
        followers.append((number, loaded, pull, branch_line(cleanup, untrusted_text.show(cleanup.name).text)))
    if followers:
        with replication.section("pr-merge"):  # one write session for every follower's record and released dependents, not two each
            released: dict[int, list[str]] = {}
            for number, loaded, _pull, _branch in followers:
                pr_record.update_mirror(loaded.snapshot.ledger, loaded.record, draft=False, state="merged")
            for number, _loaded, _pull, _branch in followers:
                released[number] = pr_block.release_dependents(config, number, build)
        for number, loaded, pull, branch in followers:
            landed.append((loaded, pull.head_sha))
            result.lines += [f"pr #{number} merged with #{lead} at {pull.head_sha[:12]}", *branch,
                             *([] if loaded.snapshot.ledger.schema >= pr_links.LINKS_SCHEMA else hand_off(loaded, number)), *released[number]]
    if landed[0][0].snapshot.ledger.schema >= pr_links.LINKS_SCHEMA:
        result.lines += land_declared(config, landed, merged.merge_sha, reason or None)
    return result
