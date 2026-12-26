"""Pure planning for sync: which items a target mirrors, and what each should look like."""

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping

from qew import label_style, ledger_author, ledger_graph, rollup
from qew.mirror_types import Seen
from qew.errors import QewError
from qew.ledger_index import Node
from qew.forge import COLUMNS, CloseReason, MANAGED_FILTER, MARKER_PREFIX, PRIORITY_OPTIONS, IssueSpec, RemoteIssue, marker_for
from qew.assignees import assignees_after
from qew.attachments import Attachment
from qew.ledger_event import State, attachments_after
from qew.ledger_item import Item, Kind
from qew.ledger_store import Snapshot

# GitHub has no "superseded" reason; a replaced item is the closest to a duplicate, and neither shows as "not planned"
_CLOSE_REASON: dict[str, CloseReason] = {"completed": "completed", "not_planned": "not_planned", "duplicate": "duplicate", "superseded": "duplicate"}


def _select_terms(expression: str) -> list[tuple[str, str]]:
    terms = []
    for term in expression.split():
        key, colon, value = term.partition(":")
        if not colon or key not in ("label", "kind", "state", "priority") or not value:
            raise QewError(f"select term `{term}` must be label:X, kind:X, state:X or priority:N", 1)
        terms.append((key, value))
    return terms


def selects(snapshot: Snapshot, item_id: str, expression: str) -> bool:
    """Whether a mirror's `select` expression takes this item (an empty expression takes every item)."""
    return _matches(snapshot, item_id, _select_terms(expression))


def _matches(snapshot: Snapshot, item_id: str, terms: list[tuple[str, str]]) -> bool:
    item = snapshot.items[item_id]

    def in_state(wanted: str) -> bool:  # the fold is read only for a `state:` term
        state = snapshot.folds[item_id].state
        return state is not None and state.value == wanted

    checks: dict[str, Callable[[str], bool]] = {
        "label": lambda v: v in item.labels,
        "kind": lambda v: item.kind.value == v,
        "state": in_state,
        "priority": lambda v: str(item.priority) == v,
    }
    # `kind:epic,issue` matches either; separate terms must all match.
    return all(any(checks[key](option) for option in value.split(",")) for key, value in terms)


def selected(snapshot: Snapshot, expression: str) -> list[str]:
    """Item ids matching every space-separated `label:`, `kind:`, `state:` or `priority:` term."""
    terms = _select_terms(expression)
    return [item_id for item_id in snapshot.items if _matches(snapshot, item_id, terms)]


def selected_nodes(nodes: Mapping[str, Node], expression: str) -> list[str]:
    """`selected` over the edge index: the same terms, answered from each item's kind, state, labels and priority without reading the item."""
    terms = _select_terms(expression)
    found = []
    for item_id, node in nodes.items():
        checks: dict[str, Callable[[str], bool]] = {
            "label": lambda v, node=node: v in node.labels,
            "kind": lambda v, node=node: node.kind == v,
            "state": lambda v, node=node: node.state == v,
            "priority": lambda v, node=node: str(node.priority) == v,
        }
        if all(any(checks[key](option) for option in value.split(",")) for key, value in terms):
            found.append(item_id)
    return found


def topological(snapshot: Snapshot, ids: list[str]) -> list[str]:
    """Needs and parents before the items that name them (the graph is acyclic after `check`)."""
    return topological_by(ids, lambda item_id: (*snapshot.items[item_id].needs, snapshot.items[item_id].parent))


def topological_by(ids: list[str], dependencies: Callable[[str], Iterable[str]]) -> list[str]:
    """`topological` for any source of each item's needs and parent (the snapshot's items, or the edge index's nodes)."""
    wanted = set(ids)
    order: list[str] = []
    seen = set()
    for start in sorted(ids):
        stack = [(start, False)]
        while stack:
            item_id, expanded = stack.pop()
            if expanded:
                order.append(item_id)
                continue
            if item_id in seen:
                continue
            seen.add(item_id)
            stack.append((item_id, True))
            for dependency in sorted({*dependencies(item_id)} - {""}, reverse=True):
                if dependency in wanted and dependency not in seen:
                    stack.append((dependency, False))
    return order


DRAFT, BACKLOG, READY, NEEDS_APPROVAL, GATED, IN_PROGRESS, IN_REVIEW, DONE, CLOSED = COLUMNS


def column(snapshot: Snapshot, item_id: str) -> str:
    """The Status of an item, first match wins; the one derivation shared by sync, the board and `ready`."""
    item = snapshot.items[item_id]
    state = snapshot.folds[item_id].state
    if state == State.COMPLETED:
        return DONE
    if state == State.CLOSED:
        return CLOSED  # not planned, duplicate or superseded: never shown beside delivered work
    if state == State.DRAFT or state is None:
        return DRAFT
    rolled = _rolled_up(snapshot, item_id)
    if ledger_graph.APPROVAL_LABEL in item.labels:
        return NEEDS_APPROVAL
    if ledger_graph.GATED_LABEL in item.labels:
        return GATED  # whatever the kind: an item labelled gated never sits in another column
    if item.kind == Kind.EPIC:
        return rolled or BACKLOG
    if _has_open_pull_request(snapshot, item_id):
        return IN_REVIEW
    if state == State.CLAIMED:
        return IN_PROGRESS
    if rolled:
        return rolled
    if not ledger_graph.blockers(snapshot, item_id):
        return READY
    return BACKLOG


def touched(snapshot: Snapshot, chosen: Iterable[str]) -> set[str]:
    """Named issues, their direct dependents and all ancestors of the named issues."""
    blocks = ledger_graph.blocks(snapshot)
    touched_ids = set()
    for item_id in chosen:
        touched_ids.update(blocks.get(item_id, ()))
        ancestor = item_id
        seen: set[str] = set()
        while ancestor and ancestor in snapshot.items and ancestor not in seen:
            seen.add(ancestor)
            ancestor = snapshot.items[ancestor].parent
        touched_ids.update(seen)
    return touched_ids


def _rolled_up(snapshot: Snapshot, item_id: str) -> str | None:
    """The column the item's subtree asks for, or None: a claimed descendant is In progress; open work that is all gated is
    Gated; some finished work with open work left is In progress. Display only: the item's own state is unchanged."""
    below = rollup.of(snapshot).get(item_id)
    if below is None:
        return None
    if below.claimed:
        return IN_PROGRESS
    if below.open_work and below.gated_work == below.open_work:
        return GATED
    if below.finished and below.open_work:
        return IN_PROGRESS
    return None


def _has_open_pull_request(snapshot: Snapshot, item_id: str) -> bool:
    """A recorded pull request counts until its recorded state says merged or closed."""
    return any(
        m.get("kind") == "pr" and m.get("state", "open") not in ("merged", "closed")
        for m in snapshot.ledger.load_mirrors(item_id)
    )


class InvalidAuthor(QewError):
    """The item's author cannot be a label; the item is reported and nothing is sent for it."""

    def __init__(self, item_id: str, detail: str) -> None:
        super().__init__(f"{item_id}: author label: {detail}", 1)
        self.item_id = item_id
        self.detail = detail


def priority_option(priority: int) -> tuple[str, bool]:
    """The Priority option name for an item priority, and whether it was clamped to the last option."""
    last = len(PRIORITY_OPTIONS) - 1
    return PRIORITY_OPTIONS[min(priority, last)][0], priority > last


DIVERGED_LABEL = "qew:diverged"


def diverged_fields(snapshot: Snapshot, item_id: str, slug: str) -> frozenset[str]:
    """The fields with an open divergence on this target. A contested claim is arbitrated elsewhere, and a missing issue
    (`exists`) has nothing to label or move: neither counts."""
    return frozenset(str(e.get("field")) for e in snapshot.folds[item_id].divergences
                     if e.type != "claimed" and e.get("target") == slug and e.get("field") != "exists")


def managed_filter(mode: str) -> str:
    """Overlay mirrors keep human issues off the board; repository mode (qew owns the tracker) is bare."""
    return MANAGED_FILTER if mode == "overlay" else ""


STATUS_LABELS = {READY: "ready", IN_PROGRESS: "in-progress", GATED: "gated"}  # the columns that also show as a label
DERIVED_LABELS = frozenset(STATUS_LABELS.values())


def status_label(snapshot: Snapshot, item_id: str) -> str | None:
    """The label that shows the item's board column in an issue list, or None: one status drives column and label."""
    return STATUS_LABELS.get(column(snapshot, item_id))


def labels(snapshot: Snapshot, item: Item, overlay: bool = False, diverged: bool = False,
           logins: Mapping[str, object] | object = None) -> tuple[str, ...]:
    """The item's own labels, its priority, its author and `epic`/`task`, and the label of its status (`ready`,
    `in-progress`, `gated`: derived, display only; the ledger's own `gated` shows only while the item sits in Gated);
    overlay mirrors add the state and Status labels. The author label names the forge login the mirror maps the author to
    (`logins`, the mirror's `assignees`): authors are people, not the agents that filed for them.

    Repository mode keeps the tracker quiet: the board's Status field carries state, so no `qew:` or `status:` label.
    """
    managed = [priority_option(item.priority)[0]]
    if item.kind != Kind.ISSUE:
        managed.append(item.kind.value)
    if overlay:
        state = snapshot.folds[item.id].state
        managed = ["qew:managed", f"qew:{state.value if state else 'unknown'}", f"status:{column(snapshot, item.id)}", *managed]
    if diverged:  # a contested issue is marked, and a managed mirror stops claiming it (board views filter on qew:managed)
        managed = [label for label in managed if label != "qew:managed"]
        managed.append(DIVERGED_LABEL)
    author = ledger_author.author(snapshot, item.id)
    if author:
        shown_author = assignee_of(logins, author) or author
        problem = ledger_author.label_problem(shown_author)
        if problem:
            raise InvalidAuthor(item.id, problem)
        managed.append(f"author:{shown_author}")
    shown = status_label(snapshot, item.id)
    own = [label for label in item.labels if label not in DERIVED_LABELS]
    return tuple(dict.fromkeys((*own, *managed, *([shown] if shown else []))))


def issue_spec(
    snapshot: Snapshot, item: Item, numbers: dict[str, int], assignees: dict[str, str], overlay: bool = False,
    link: Callable[[str, str], str | None] | None = None, diverged: bool = False,
) -> IssueSpec:
    """The desired remote issue; `numbers` maps already-mirrored item ids to this target's issue numbers."""
    folded = snapshot.folds[item.id]
    state = folded.state
    closed_reason: CloseReason = ""
    if state == State.COMPLETED:
        closed_reason = "completed"
    elif state == State.CLOSED:
        closing = [e for e in snapshot.events[item.id] if e.type == "closed"]
        closed_reason = _CLOSE_REASON.get(closing[-1].get("reason"), "not_planned") if closing else "not_planned"
    return IssueSpec(
        title=item.title,
        body=_body(item, state, numbers, attachments_after(snapshot.events[item.id]), link),
        labels=labels(snapshot, item, overlay, diverged, assignees),
        open=state not in (State.COMPLETED, State.CLOSED),
        close_reason=closed_reason,
        assignee=assignee_of(assignees, folded.owner),
        assignees=tuple(login for login in assignees_after(snapshot.events[item.id]) if login != assignee_of(assignees, folded.owner)),
    )


def _size(size: int) -> str:
    return f"{size} B" if size < 1024 else f"{size / 1024:.0f} KB" if size < 1024 * 1024 else f"{size / (1024 * 1024):.1f} MB"


def _escaped(name: str) -> str:
    return re.sub(r"([\\`*_{}\[\]()<>#+!|~&])", r"\\\1", name)


def _body(item: Item, state: State | None, numbers: dict[str, int], files: dict[str, Attachment] | None = None,
          link: Callable[[str, str], str | None] | None = None) -> str:
    lines = [marker_for(item.id), "", item.body.strip(), "", "---", f"{item.id} · {state.value if state else '?'} · {item.kind.value}"]
    if item.parent in numbers:
        lines.append(f"Parent: #{numbers[item.parent]}")
    blockers = [f"#{numbers[need]}" for need in item.needs if need in numbers]
    if blockers:
        lines.append(f"Blocked by: {', '.join(blockers)}")
    if files:
        lines.append("Attachments (stored in the ledger repository):")
        for name, row in sorted(files.items()):
            url = link(item.id, row.blob) if link else None
            label = f"[{_escaped(name)}]({url})" if url else _escaped(name)
            lines.append(f"- {label} · {_size(row.size)} · {row.digest[:12]}")
    return "\n".join(lines).replace("\n\n\n", "\n\n") + "\n"


def issue_type_for(mapping: object, item: Item) -> str:
    """The issue type a mirror's `issue_types` map gives an item: `pN` for its priority first, then its kind; "" when unmapped."""
    if not isinstance(mapping, dict):
        return ""
    for key in (f"p{item.priority}", item.kind.value if hasattr(item.kind, "value") else str(item.kind)):
        name = mapping.get(key)
        if isinstance(name, str) and name:
            return name
    return ""


def project_field_values(mapping: object, snapshot: Snapshot, item: Item) -> dict[str, str]:
    """Card field -> value for a mirror's `project_fields` map. A source is `kind`, `priority`, `state`, `field:NAME`
    (the field's values joined by `, `) or `label:PREFIX` (the part after `PREFIX:` of the item's first such label); a source that gives nothing sets nothing."""
    if not isinstance(mapping, dict):
        return {}
    folded = snapshot.folds[item.id]
    found: dict[str, str] = {}
    for field_name, source in sorted(mapping.items()):
        if not isinstance(source, str):
            continue
        if source == "kind":
            value = item.kind.value if hasattr(item.kind, "value") else str(item.kind)
        elif source == "priority":
            value = priority_option(item.priority)[0]
        elif source == "state":
            value = folded.state.value if folded.state else ""
        elif source.startswith("field:"):
            value = ", ".join(next((values for name, values in item.fields if name == source[len("field:"):]), ()))
        elif source.startswith("label:"):
            prefix = source[len("label:"):] + ":"
            value = next((l[len(prefix):] for l in item.labels if l.startswith(prefix)), "")
        else:
            value = ""
        if value:
            found[str(field_name)] = value
    return found


def fingerprint(spec: IssueSpec, extra: object = None) -> str:
    fields = {k: v for k, v in spec.__dict__.items() if (k != "issue_type" or v) and (k != "keep_state" or v)}  # an unset optional leaves existing fingerprints alone
    payload = json.dumps([fields, extra], sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def user_labels(labels: Iterable[str]) -> list[str]:
    """Labels qew does not manage: the ones a human may add on the forge."""
    return sorted(l for l in labels if not label_style.is_managed(l))


def assignee_of(mapping: Mapping[str, object] | object, owner: str) -> str:
    """The forge login a claim owner is shown as: the mirror's `assignees` entry for them, else its `*` default, else none."""
    if not owner or not isinstance(mapping, dict):
        return ""
    return str(mapping.get(owner) or mapping.get("*") or "")


def imported_labels(labels: Iterable[str]) -> list[str]:
    """The labels of a forge issue that become ledger labels when it is imported: a human's, and `gated` (the ledger's own gate)."""
    return sorted({*user_labels(labels), *(l for l in labels if l == ledger_graph.GATED_LABEL)})


def body_from_remote(text: str) -> str:
    """The item's own body inside a mirrored issue body (inverse of `_body`): no marker, no footer."""
    lines = text.split("\n")
    if lines and lines[0].startswith("<!-- " + MARKER_PREFIX):
        lines = lines[1:]
    joined = "\n".join(lines)
    if "\n---\n" in joined:
        joined = joined.rsplit("\n---\n", 1)[0]
    return joined.strip()


def seen_of(remote: RemoteIssue, comment_ids: Iterable[str]) -> Seen:
    """What the forge showed at the last sync or pull: the baseline a later pull diffs against."""
    return {
        "title": remote.title,
        "body": body_from_remote(remote.body),
        "labels": user_labels(remote.labels),
        "open": remote.open,
        "assignee": remote.assignee,
        "assignees": list(remote.assignees),
        "type": remote.issue_type,
        "comments": list(comment_ids),
    }
