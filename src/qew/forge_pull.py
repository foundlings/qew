"""Pull forge-side changes into the ledger.

Content edits (title, body, labels, comments, new issues) merge as events with provenance `forge`; a
STATE change (closed, reopened, assignee, deleted) never overrides ledger state and is recorded as a
`forge_divergence` for `qew accept` / `qew reject`. The baseline for "changed on the forge" is the
`seen` snapshot of the mirror file, written by every push and pull. Forge text is untrusted data:
titles are flattened to one safe line, bodies lose control characters.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
import hashlib
from itertools import batched
import re
from collections.abc import Callable, Collection, Iterable

from qew.forge_text import clean_body, clean_line
from qew.assignees import assignees_after
from qew import comment_sync, forge_divergence, label_style, review_sync, instants, plan_policy, page_cache, pull_cursor, sync_plan
from qew.mirror_types import MirrorRecord, Seen, updated
from qew.forge import DUPLICATE_MARKER, ForgeError, ForgeRejected, ForgeUnavailable, IssueSpec, RemoteIssue, Unsupported, marker_for
from qew.ledger_event import State, valid_actor
from qew.ledger_item import Item
from qew.ledger_store import Ledger, Snapshot
from qew.sync import Target, new_record



@dataclass
class PullReport:
    slug: str
    applied: int = 0
    divergences: int = 0
    new_items: int = 0
    comments: int = 0
    duplicates: int = 0
    recreated: int = 0  # mirrors forgotten because the forge repo was wiped; the push recreates their issues
    skipped: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    retry_after: float = 0.0  # seconds a rate-limited forge asked us to wait
    mode: str = ""  # how the issues were listed: conditional, incremental or full
    pages_fetched: int = 0  # conditional listing: pages that came over the wire
    pages_reused: int = 0  # conditional listing: pages answered 304


CONDITIONAL_MAX_PAGES = 20  # a longer listing is pulled by `since` between the daily complete listings (`pull_cursor.FULL_EVERY`)


def clean_labels(labels: Iterable[str]) -> list[str]:
    return sorted({l for l in labels if l and not any(c.isspace() or c == "," for c in l) and len(l) <= 60})


def _list(ledger: Ledger, target: Target, report: PullReport, cursor: pull_cursor.Cursor | None, started: datetime,
          full: bool) -> tuple[list[RemoteIssue], bool]:
    """(issues, complete): the whole set through conditional pages when the forge sends ETags, else a `since` listing."""
    cached = {} if full else page_cache.load(ledger.read_page_files(target.slug))
    since = pull_cursor.since_of(cursor, started, full)
    if since and (not cached or len(cached) > CONDITIONAL_MAX_PAGES):  # one request per page on every sync is minutes at thousands of issues; no cached page means the forge would not page conditionally
        report.mode = "incremental"
        return target.forge.list_issues(since), False
    try:
        listing = target.forge.list_issue_pages(cached)
    except Unsupported as error:
        if error.capability != "conditional_listing":
            raise
    else:
        ledger.write_page_files(target.slug, page_cache.dump(listing.pages))
        report.mode, report.pages_fetched, report.pages_reused = "conditional", listing.fetched, listing.reused
        return listing.issues(), True
    report.mode = "incremental" if since else "full"
    return target.forge.list_issues(since), not since


def wiped(mirrored: Collection[int], remote_numbers: Collection[int]) -> bool:
    """A complete listing holding none of at least two mirrored issues is a deleted and recreated repository.

    One missing issue stays a divergence for a human; the ledger is the source of truth, so recreating many is safe.
    """
    return len(mirrored) >= 2 and not set(mirrored) & set(remote_numbers)


def pull_target(ledger: Ledger, target: Target, full: bool = False, clock: Callable[[], datetime] = instants.now) -> PullReport:
    """Pull one target. `full` ignores the cursor and every cached page. The cursor advances only when the whole pull succeeded."""
    report = PullReport(target.slug)
    started = clock()
    cursor = pull_cursor.parse(ledger.read_cursor(target.slug))
    try:
        remote, complete = _list(ledger, target, report, cursor, started, full)
    except Unsupported as error:
        report.skipped.append(error.capability)
        return report
    except ForgeError as error:
        report.failures.append(error.detail)
        report.retry_after = getattr(error, "retry_after", 0.0)
        return report
    snapshot = ledger.snapshot()
    aliases = ledger.aliases()
    by_number = {issue.number: issue for issue in remote}
    mirrored: dict[int, str] = {}
    prs: list[tuple[str, MirrorRecord]] = []
    for item_id, records in ledger.mirrors_by_item(snapshot.items).items():
        for record in records:
            if record["_target"] == target.slug and record.get("kind") == "issue":
                mirrored[record["number"]] = item_id
            elif record["_target"].startswith(f"{target.slug}-pr-") and record.get("kind") == "pr":  # a pull request's own mirror file
                prs.append((item_id, record))
    unnoticed = {n: i for n, i in mirrored.items()  # an issue whose deletion was already noticed is a deliberate one
                 if not any(d.get("field") == "exists" for d in snapshot.folds[i].divergences)}
    if complete and wiped(unnoticed, by_number):
        for item_id in sorted(set(mirrored.values())):
            ledger.remove_mirror(item_id, target.slug)
        report.recreated, mirrored = len(mirrored), {}
    try:
        for number, item_id in sorted(mirrored.items()):
            issue = by_number.get(number)
            if issue is None and not complete:
                continue  # unchanged since the cursor; only the complete set can show a deletion
            _pull_item(ledger, snapshot, target, report, item_id, issue)
        twins: dict[str, list[tuple[RemoteIssue, str]]] = {}
        for issue in () if target.read_only else remote:
            if issue.number in mirrored:
                continue
            marker = _MARKER.search(issue.body)
            if marker is None and DUPLICATE_MARKER in issue.body:
                continue  # qew's own retired twin of an item: never an item of its own
            if marker is None:
                _import_issue(ledger, snapshot, target, report, issue)
            elif aliases.canonical(marker.group(1)) in snapshot.items:  # an old marker names the item it was renamed to
                twins.setdefault(aliases.canonical(marker.group(1)), []).append((issue, marker.group(1)))
        for item_id, found in sorted(twins.items()):
            _settle_twins(ledger, target, report, item_id, found, mirrored, snapshot, started, complete)
        report.comments += review_sync.pull(ledger, snapshot, target, sorted(prs, key=lambda pair: pair[1]["number"]))
    except Unsupported as error:
        report.skipped.append(error.capability)
    except ForgeError as error:
        report.failures.append(error.detail)
        report.retry_after = getattr(error, "retry_after", 0.0)
    if not report.failures and not report.skipped:
        ledger.write_cursor(target.slug, pull_cursor.after_pull(cursor, started, report.mode).to_json())
    if full:
        report.mode = "full"
    return report


def pull_items(ledger: Ledger, target: Target, item_ids: Iterable[str], workers: int) -> PullReport:
    """Pull only the named items' issues (one read each): forge-side edits land before the push can overwrite them.

    Finish one bounded group of GETs before applying any replies in item order. A failed group prevents
    the next group from starting. New issues and deletions are handled by a full pull.
    """
    report = PullReport(target.slug)
    report.mode = "items"
    snapshot = ledger.snapshot()
    jobs = [(item_id, record["number"]) for item_id in sorted(set(item_ids) & set(snapshot.items))
            for record in ledger.load_mirrors(item_id) if record["_target"] == target.slug and record.get("kind") == "issue"]
    if not jobs:
        return report

    def read(number: int) -> RemoteIssue | ForgeError:
        try:
            return target.forge.read_issue(number)
        except ForgeError as error:
            return error  # collect all retry delays, even if the first failure has none

    width = min(4, workers, len(jobs))
    try:
        with ThreadPoolExecutor(max_workers=width) if width > 1 else nullcontext() as pool:
            for wave in batched(jobs, width):
                numbers = [number for _, number in wave]
                replies = list(pool.map(read, numbers)) if pool else [read(number) for number in numbers]
                report.retry_after = max((reply.retry_after for reply in replies if isinstance(reply, ForgeUnavailable)), default=0.0)
                for (item_id, _), reply in zip(wave, replies, strict=True):
                    if isinstance(reply, ForgeRejected) and reply.status == 404:
                        continue  # a vanished issue is reported by the next full pull
                    if isinstance(reply, ForgeError):
                        raise reply
                    _pull_item(ledger, snapshot, target, report, item_id, reply)
    except Unsupported as error:
        report.skipped.append(error.capability)
    except ForgeError as error:
        report.failures.append(error.detail)
        report.retry_after = max(report.retry_after, getattr(error, "retry_after", 0.0))
    return report


_MARKER = re.compile(r"<!-- qew:([A-Za-z0-9][A-Za-z0-9._-]*) -->")


DUPLICATE_GRACE_SECONDS = 600


def _settle_twins(ledger: Ledger, target: Target, report: PullReport, item_id: str, found: list[tuple[RemoteIssue, str]],
                  mirrored: dict[int, str], snapshot: Snapshot, started: datetime, complete: bool) -> None:
    """Issues carrying the marker of an item but not mirrored for it (a crash orphan, another checkout's create).

    The mirror is the authority: an open twin above the mirrored issue closes at once. One below it closes too, but only
    once the mirror is old enough that no merge of a rival checkout's mirror can still be in flight (two checkouts that
    each closed the other's issue would close both). An item with no mirror adopts its lowest-numbered open marker
    issue (when the listing is complete) and closes the rest; sync then brings the adopted issue up to date.
    """
    keeper = min((n for n, i in mirrored.items() if i == item_id), default=None)
    finished = snapshot.folds[item_id].state in (State.COMPLETED, State.CLOSED)
    open_twins = sorted(((i, named) for i, named in found if i.open), key=lambda pair: pair[0].number)
    if keeper is None:
        if not complete or not open_twins:
            return
        winner = open_twins[0][0]
        ledger.write_mirror(item_id, target.slug, new_record(target, winner, snapshot, item_id, ""))
        mirrored[winner.number] = item_id
        open_twins = open_twins[1:]
        keeper = winner.number
        settled = True
    else:
        settled = _mirror_is_settled(ledger, item_id, target.slug, started)
    for issue, named in open_twins:
        if issue.number > keeper or finished or settled:
            body = issue.body.replace(marker_for(named), DUPLICATE_MARKER)
            target.forge.update_issue(issue.number, IssueSpec(issue.title, body, tuple(issue.labels), False, "duplicate", ""))
            report.duplicates += 1


def _mirror_is_settled(ledger: Ledger, item_id: str, slug: str, started: datetime) -> bool:
    """True once the recorded mirror is older than the grace; a mirror without a local sync time (a fresh clone) is settled."""
    record = next((m for m in ledger.load_mirrors(item_id) if m["_target"] == slug and m.get("kind") == "issue"), None)
    at = instants.parse_instant(str(record.get("synced_at") or "") if record else "")
    return at is None or (started - at).total_seconds() > DUPLICATE_GRACE_SECONDS


def _record(ledger: Ledger, item_id: str, slug: str) -> MirrorRecord:
    return next(m for m in ledger.load_mirrors(item_id) if m["_target"] == slug)


def _save(ledger: Ledger, item_id: str, slug: str, record: MirrorRecord, seen: Seen) -> None:
    ledger.write_mirror(item_id, slug, updated(record, seen=seen))


def _diverge(ledger: Ledger, snapshot: Snapshot, target: Target, report: PullReport, item_id: str, number: int,
             field_name: str, forge_value: str, ledger_value: str, close_reason: str = "") -> None:
    if forge_divergence.record(ledger, snapshot, target.slug, item_id, number, field_name, forge_value, ledger_value, close_reason):
        report.divergences += 1


def _state_changed(ledger: Ledger, snapshot: Snapshot, target: Target, report: PullReport, item_id: str, issue: RemoteIssue) -> None:
    """The forge's open or closed state moved since the baseline. It is a divergence only when it disagrees with what the
    ledger projects (an open item closed by a human, a done item reopened); when the forge already agrees, the baseline
    was stale (the close landed after it was written) and the caller just records the new one."""
    ledger_open = snapshot.folds[item_id].state not in (State.COMPLETED, State.CLOSED)
    if issue.open == ledger_open:
        return
    _diverge(ledger, snapshot, target, report, item_id, issue.number, "state",
             "open" if issue.open else "closed", "open" if ledger_open else "closed", issue.close_reason)


def _assignees_changed(ledger: Ledger, snapshot: Snapshot, target: Target, report: PullReport, item_id: str, issue: RemoteIssue,
                       seen: Seen) -> bool:
    """The claim owner's login leaving the forge issue is a divergence; every other assignee change is an event."""
    seen_all = list(seen["assignees"]) if "assignees" in seen else ([seen["assignee"]] if seen["assignee"] else [])
    now = list(issue.assignees) if issue.assignees else ([issue.assignee] if issue.assignee else [])
    if now == seen_all:
        return False
    mapping = target.mirror.options.get("assignees", {})
    owner_login = sync_plan.assignee_of(mapping, snapshot.folds[item_id].owner)
    if owner_login and owner_login in seen_all and owner_login not in now:
        _diverge(ledger, snapshot, target, report, item_id, issue.number, "assignee", now[0] if now else "(none)", owner_login)
    ours = set(assignees_after(snapshot.events[item_id]))
    before, after = set(seen_all) - {owner_login}, set(now) - {owner_login}
    for login in sorted(after - before - ours):
        if valid_actor(login):
            ledger.append_event(item_id, "assigned", login=login, provenance="forge")
            report.applied += 1
    for login in sorted((before - after) & ours):
        ledger.append_event(item_id, "unassigned", login=login, provenance="forge")
        report.applied += 1
    return True


def _apply_header(ledger: Ledger, item: Item, key: str, value: str) -> Item:
    old = item.header()[key]
    updated = item.with_value(key, value)
    ledger.write_item(updated, overwrite=True)
    ledger.append_event(item.id, "field", key=key, old=old, new=value, provenance="forge")
    return updated


def _pull_item(ledger: Ledger, snapshot: Snapshot, target: Target, report: PullReport, item_id: str,
               issue: RemoteIssue | None) -> None:
    record = _record(ledger, item_id, target.slug)
    seen = record.get("seen")
    if seen is not None:  # baselines written before a prefix became managed may still hold such labels
        seen = seen.copy()
        seen["labels"] = sync_plan.user_labels(seen.get("labels", []))
    item = snapshot.items[item_id]
    if issue is None:
        _diverge(ledger, snapshot, target, report, item_id, record["number"], "exists", "missing", "present")
        return
    for stale in snapshot.folds[item_id].divergences:  # the issue is back: a missing-issue divergence is over
        if stale.get("field") == "exists":
            ledger.append_event(item_id, "divergence_rejected", ref=stale.id, reason="the issue exists on the forge again")
    current = sync_plan.seen_of(issue, seen["comments"] if seen else [])
    if seen is None:
        # No baseline on this machine (new checkout, or a mirror from before pulling existed): we cannot tell who changed
        # what, so a difference is a divergence for a human to settle, never something a later push overwrites.
        title = clean_line(issue.title)
        if title != item.title:
            _diverge(ledger, snapshot, target, report, item_id, issue.number, "title", title, item.title)
        labels = clean_labels(current["labels"])
        if labels != sync_plan.user_labels(item.labels):
            _diverge(ledger, snapshot, target, report, item_id, issue.number, "labels", " ".join(labels), " ".join(item.labels))
        _save(ledger, item_id, target.slug, updated(record, baselined=True), current)
        return
    if target.read_only:
        _pull_state_only(ledger, snapshot, target, report, item_id, record, issue, seen, current)
        return
    changed = False
    title = clean_line(issue.title)
    if title != seen["title"]:
        if item.title == seen["title"] and title:
            item = _apply_header(ledger, item, "title", title)
            report.applied += 1
        else:
            _diverge(ledger, snapshot, target, report, item_id, issue.number, "title", title, item.title)
        changed = True
    body = clean_body(current["body"])
    if body != seen["body"]:
        if item.body.strip() == seen["body"]:
            ledger.write_item(replace(item, body=body), overwrite=True)
            ledger.append_event(item_id, "field", key="body", old="", new="(changed on the forge)", provenance="forge")
            item = replace(item, body=body)
            report.applied += 1
        else:
            _diverge(ledger, snapshot, target, report, item_id, issue.number, "body", "(edited)", "(edited)")
        changed = True
    labels = clean_labels(current["labels"])
    if labels != seen["labels"]:
        if sync_plan.user_labels(item.labels) == seen["labels"]:
            kept = [label for label in item.labels if label_style.is_managed(label)]  # the ledger's own `gated` is not a forge edit
            item = _apply_header(ledger, item, "labels", " ".join([*labels, *kept]))
            report.applied += 1
        else:
            _diverge(ledger, snapshot, target, report, item_id, issue.number, "labels", " ".join(labels), " ".join(item.labels))
        changed = True
    if issue.open != seen["open"]:
        _state_changed(ledger, snapshot, target, report, item_id, issue)
        changed = True
    recorded_parent = record.get("parent_number")
    if recorded_parent is not None and issue.parent != recorded_parent:  # someone moved it on the forge: report it, never override silently
        _diverge(ledger, snapshot, target, report, item_id, issue.number, "parent",
                 f"#{issue.parent}" if issue.parent else "none", f"#{recorded_parent}" if recorded_parent else "none")
        changed = True
    if "issue_types" in target.mirror.options and "type" in seen and issue.issue_type != seen["type"]:
        _diverge(ledger, snapshot, target, report, item_id, issue.number, "type", issue.issue_type or "(none)", seen["type"] or "(none)")
        changed = True
    if _assignees_changed(ledger, snapshot, target, report, item_id, issue, seen):
        changed = True
    if dict(issue.reactions) != record.get("reactions", {}):  # interest is shown, never work state: no event, no divergence
        record = updated(record, reactions=dict(issue.reactions))
        changed = True
    comment_ids = list(seen["comments"])
    if issue.comments > len(comment_ids) or record.get("cmap"):  # a new comment, or linked ones that may have been edited or removed
        comment_ids, links = comment_sync.pull(ledger, snapshot, target, report, item_id, issue.number, record, comment_ids)
        record = updated(record, cmap=links)
        changed = True
    wanted_status = sync_plan.status_label(snapshot, item_id)
    if set(issue.labels) & sync_plan.DERIVED_LABELS != ({wanted_status} if wanted_status else set()) and not record.get("baselined"):
        record = updated(record, synced_hash="")  # a hand-edited status label is recomputed by the next push: no event, no divergence
        changed = True
    if changed:
        _save(ledger, item_id, target.slug, record, {**current, "title": title, "body": body, "labels": labels,
                                                      "comments": comment_ids})


def _pull_state_only(ledger: Ledger, snapshot: Snapshot, target: Target, report: PullReport, item_id: str, record: MirrorRecord,
                     issue: RemoteIssue, seen: Seen, current: Seen) -> None:
    """A one-way mirror: edits made there are not imported; only a close or reopen is flagged."""
    if issue.open == seen["open"]:
        return
    _state_changed(ledger, snapshot, target, report, item_id, issue)
    _save(ledger, item_id, target.slug, record, {**seen, "open": issue.open})


CLOSED_ON_FORGE_QUOTE = "forge-import: the issue was closed on the forge before it reached the ledger"


def append_forge_close(ledger: Ledger, item_id: str, reason: str) -> None:
    """Record a close the forge made with the reason the forge gave: not planned and duplicate stay closes, anything else
    (completed, or no reason, which is how GitHub shows a plain close) is completed work, never invented as not planned."""
    if reason in ("not_planned", "duplicate"):
        ledger.append_event(item_id, "closed", reason=reason, provenance="forge-import")
        return
    ledger.append_event(item_id, "approved", quote=CLOSED_ON_FORGE_QUOTE, provenance="forge-import")
    ledger.append_event(item_id, "completed", provenance="forge-import")


BODY_REVISION_LIMIT = 4000  # characters of an earlier wording kept; the hash covers the whole text


def _record_body_history(ledger: Ledger, target: Target, item_id: str, issue: RemoteIssue) -> None:
    """Earlier wordings of a newly imported issue's body, once; the current body stays the item body."""
    if target.mirror.options.get("body_history", True) is False:
        return
    try:
        revisions = target.forge.body_history(issue)
    except Unsupported:
        return
    for revision in revisions:
        who, when = clean_line(revision.editor).replace(" ", "_"), clean_line(revision.when)
        if not who or not when:
            continue
        text = clean_body(revision.text)
        ledger.append_event(item_id, "body_revision", who=who, when=when, hash=hashlib.sha256(text.encode()).hexdigest(),
                            text=text[:BODY_REVISION_LIMIT], provenance="forge-import")


TIMELINE_LIMIT = 200  # entries kept per imported issue


def _record_timeline(ledger: Ledger, target: Target, item_id: str, number: int) -> None:
    """The forge's activity history, once, when the issue is first imported; text only, no effect on state."""
    if target.mirror.options.get("timeline", True) is False:
        return
    try:
        entries = target.forge.timeline(number)
    except Unsupported:
        return
    for entry in entries[:TIMELINE_LIMIT]:
        fields = {"kind": clean_line(entry.kind), "who": clean_line(entry.actor).replace(" ", "_") or "unknown",
                  "when": clean_line(entry.when)}
        if not all(fields.values()):
            continue
        detail = clean_line(entry.detail)
        ledger.append_event(item_id, "forge_timeline", **fields, **({"detail": detail} if detail else {}), provenance="forge-import")


def _import_issue(ledger: Ledger, snapshot: Snapshot, target: Target, report: PullReport, issue: RemoteIssue) -> None:
    from qew.ledger_item import from_header
    from qew.ledger_store import now

    known = list(snapshot.items)
    item_id = ledger.new_id("issue", known)
    labels = clean_labels(sync_plan.imported_labels(issue.labels))
    item = from_header({
        "id": item_id, "kind": "issue", "title": clean_line(issue.title) or f"Imported issue {issue.number}",
        "parent": "", "needs": "", "labels": " ".join(labels), "owner": "", "priority": "2", "created": now(),
    }, clean_body(issue.body), "imported issue")
    ledger.write_item(item)
    ledger.append_event(item_id, "drafted", provenance="forge-import", **plan_policy.imported(ledger))
    if not issue.open:
        append_forge_close(ledger, item_id, issue.close_reason)
    _record_timeline(ledger, target, item_id, issue.number)
    _record_body_history(ledger, target, item_id, issue)
    seen = sync_plan.seen_of(issue, [])
    seen["title"] = item.title
    seen["body"] = item.body.strip()
    seen["labels"] = labels
    ledger.write_mirror(item_id, target.slug, {
        "forge": target.mirror.forge, "url": target.mirror.repo, "kind": "issue", "number": issue.number,
        "node_id": issue.node_id, "issue_url": issue.url, "synced_at": now(),
        "synced_event": "", "synced_hash": "", "linked": [], "seen": seen,
    })
    report.new_items += 1
