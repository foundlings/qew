"""GitHub backend: issues and pull requests over REST, Projects v2 over GraphQL.

Everything the forge answers is untrusted data. Responses are parsed strictly: a
missing or mistyped field raises `ForgeRejected` rather than becoming a default.
"""

import re
import threading
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, TypedDict, override
from collections.abc import Callable, Iterator, Mapping, Sequence
from urllib.parse import quote

from qew import forge_retry, instants, label_style, ledger_ids
from qew.forge import (
    MARKER_PREFIX,
    Budget,
    PullStamp,
    BodyRevision,
    RemoteReview,
    RemoteReviewComment,
    TimelineEntry,
    CLOSE_REASONS,
    close_reason_of,
    is_dead_twin,
    BOARD_VIEWS,
    LEGACY_STATUS,
    PRIORITY_OPTIONS,
    STATUS_OPTIONS,
    Board,
    CachedPage,
    Forge,
    PageListing,
    Placement,
    ForgeAuth,
    ForgeRejected,
    ForgeUnavailable,
    IssueSpec,
    PullRequestSpec,
    RemoteBranch,
    RemoteComment,
    Unsupported,
    RemoteIssue,
    RemotePullRequest,
    Card,
    LabelNotPersisted,
    Milestone,
    MilestoneSpec,
    Transport,
    marker_alone,
)
from qew.forge_http import DEFAULT_WAIT, MAX_PAGES, NotModified, api_base, call_json, get_conditional, resolve_token, split_repo, wait_from
from qew.forge_pages import list_pages
from qew.jsontypes import JsonObject
from qew.ledger_config import Mirror

API_VERSION = "2022-11-28"
DOTCOM_API = "https://api.github.com"
STATUS_FIELD = "Status"
PRIORITY_FIELD = "Priority"
DEFAULT_VIEW = "View 1"
PAGE = 100  # nodes asked per page of a listing; halved (down to MIN_PAGE) when GitHub refuses the call as too large
MIN_PAGE = 5
NODE_LIMIT = 500_000  # GitHub refuses a GraphQL call that could return more nodes than this (every `first` multiplies)
PROJECT_ITEM_LIMIT = 50_000  # GitHub's cap on the items of one project ...
ARCHIVED_ITEM_LIMIT = 10_000  # ... plus the archived ones a listing may still show
_NEXT_LINK = re.compile(r'<([^>]+)>([^,<]*)')

_OWNER_PROJECTS = """
query OwnerProjects($owner: String!, $cursor: String, $page: Int!) {
  repositoryOwner(login: $owner) {
    id
    ... on ProjectV2Owner {
      projectsV2(first: $page, after: $cursor) {
        nodes { id number title url fields(first: 50) { nodes { ... on ProjectV2SingleSelectField { id name options { id name color description } } } } views(first: 50) { nodes { id name layout filter } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}"""
_PROJECT_FIELDS = """
query ProjectFields($projectId: ID!) {
  node(id: $projectId) {
    ... on ProjectV2 {
      fields(first: 50) { nodes { ... on ProjectV2Field { id name dataType } ... on ProjectV2SingleSelectField { id name dataType options { id name } } } }
    }
  }
}"""
_CREATE_TEXT_FIELD = """
mutation CreateTextField($projectId: ID!, $name: String!) {
  createProjectV2Field(input: {projectId: $projectId, dataType: TEXT, name: $name}) {
    projectV2Field { ... on ProjectV2Field { id } }
  }
}"""
_SET_CARD_FIELD = """
mutation SetCardField($projectId: ID!, $itemId: ID!, $fieldId: ID!, $value: ProjectV2FieldValue!) {
  updateProjectV2ItemFieldValue(input: {projectId: $projectId, itemId: $itemId, fieldId: $fieldId, value: $value}) { projectV2Item { id } }
}"""
_BODY_HISTORY = """
query IssueBodyHistory($id: ID!) {
  node(id: $id) { ... on Issue { userContentEdits(first: 50) { nodes { editor { login } editedAt diff } } } }
}"""
STAMPS_PER_QUERY = 100  # pull requests whose state and last change one GraphQL query reads
BATCH_PULLS = 20  # pull requests per GraphQL read of a union
_PULL_FACTS = """
fragment PullFacts on PullRequest {
  id number url state merged isDraft mergeable body title headRefOid headRefName baseRefName
  author { login }
  assignees(first: 1) { nodes { login } }
  labels(first: 100) { nodes { name } }
  autoMergeRequest { enabledAt }
  mergeCommit { oid }
  commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) {
    pageInfo { hasNextPage }
    nodes { __typename ... on CheckRun { status conclusion } ... on StatusContext { state } }
  } } } } }
}"""
_READ_PULL = """
query ReadPull($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) { ...PullFacts } }
}""" + _PULL_FACTS
_FIND_PULLS = """
query FindPulls($owner: String!, $name: String!, $head: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, headRefName: $head, first: 20) { nodes { ...PullFacts } pageInfo { hasNextPage } }
  }
}""" + _PULL_FACTS
_ENABLE_AUTO_MERGE = """
mutation EnableAutoMerge($id: ID!, $sha: GitObjectID) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: MERGE, expectedHeadOid: $sha}) { pullRequest { id } }
}"""
_CREATE_PROJECT = """
mutation CreateProject($ownerId: ID!, $title: String!) {
  createProjectV2(input: {ownerId: $ownerId, title: $title}) {
    projectV2 { id number title url fields(first: 50) { nodes { ... on ProjectV2SingleSelectField { id name options { id name color description } } } } views(first: 50) { nodes { id name layout filter } } }
  }
}"""
_CREATE_STATUS_FIELD = """
mutation CreateStatusField($projectId: ID!, $name: String!, $options: [ProjectV2SingleSelectFieldOptionInput!]) {
  createProjectV2Field(input: {projectId: $projectId, dataType: SINGLE_SELECT, name: $name, singleSelectOptions: $options}) {
    projectV2Field { ... on ProjectV2SingleSelectField { id } }
  }
}"""
_UPDATE_STATUS_FIELD = """
mutation UpdateStatusField($fieldId: ID!, $options: [ProjectV2SingleSelectFieldOptionInput!]) {
  updateProjectV2Field(input: {fieldId: $fieldId, singleSelectOptions: $options}) {
    projectV2Field { ... on ProjectV2SingleSelectField { id } }
  }
}"""
_CREATE_VIEW = """
mutation CreateView($projectId: ID!, $name: String!, $layout: ProjectV2ViewLayout!) {
  createProjectV2View(input: {projectId: $projectId, name: $name, layout: $layout}) { projectV2View { id } }
}"""
_UPDATE_VIEW = """
mutation UpdateView($viewId: ID!, $name: String, $layout: ProjectV2ViewLayout, $filter: String) {
  updateProjectV2View(input: {viewId: $viewId, name: $name, layout: $layout, filter: $filter}) { projectV2View { id } }
}"""
_ITEM_PLACEMENT = """
query ItemPlacement($contentId: ID!) {
  node(id: $contentId) {
    ... on Issue {
      projectItems(first: 50) {
        nodes {
          id
          project { number }
          fieldValues(first: 30) { nodes { ... on ProjectV2ItemFieldSingleSelectValue { name field { ... on ProjectV2FieldCommon { name } } } ... on ProjectV2ItemFieldTextValue { text field { ... on ProjectV2FieldCommon { name } } } } }
        }
      }
    }
  }
}"""
_PROJECT_CARDS = """
query ProjectCards($projectId: ID!, $cursor: String, $page: Int!) {
  node(id: $projectId) {
    ... on ProjectV2 {
      items(first: $page, after: $cursor) {
        nodes {
          id
          content { ... on Issue { number repository { nameWithOwner } } }
          fieldValues(first: 30) { nodes { ... on ProjectV2ItemFieldSingleSelectValue { name field { ... on ProjectV2FieldCommon { name } } } ... on ProjectV2ItemFieldTextValue { text field { ... on ProjectV2FieldCommon { name } } } } }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}"""
_BOARD_ITEMS = """
query BoardItems($owner: String!, $number: Int!, $cursor: String, $page: Int!) {
  repositoryOwner(login: $owner) {
    ... on ProjectV2Owner {
      projectV2(number: $number) {
        items(first: $page, after: $cursor) {
          pageInfo { hasNextPage endCursor }
          nodes {
            id
            content { ... on Issue { number repository { nameWithOwner } } }
            fieldValues(first: 30) { nodes { ... on ProjectV2ItemFieldSingleSelectValue { name field { ... on ProjectV2FieldCommon { name } } } ... on ProjectV2ItemFieldTextValue { text field { ... on ProjectV2FieldCommon { name } } } } }
          }
        }
      }
    }
  }
}"""
_DELETE_ITEM = """
mutation DeleteItem($projectId: ID!, $itemId: ID!) {
  deleteProjectV2Item(input: {projectId: $projectId, itemId: $itemId}) { deletedItemId }
}"""
_ADD_ITEM = """
mutation AddItem($projectId: ID!, $contentId: ID!) {
  addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) { item { id } }
}"""
_SET_STATUS = """
mutation SetStatus($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $projectId, itemId: $itemId, fieldId: $fieldId, value: {singleSelectOptionId: $optionId}}) {
    projectV2Item { id }
  }
}"""
_SET_CARD = """
mutation SetCard($projectId: ID!, $itemId: ID!, $statusField: ID!, $statusOption: String!, $priorityField: ID!, $priorityOption: String!) {
  status: updateProjectV2ItemFieldValue(input: {projectId: $projectId, itemId: $itemId, fieldId: $statusField, value: {singleSelectOptionId: $statusOption}}) {
    projectV2Item { id }
  }
  priority: updateProjectV2ItemFieldValue(input: {projectId: $projectId, itemId: $itemId, fieldId: $priorityField, value: {singleSelectOptionId: $priorityOption}}) {
    projectV2Item { id }
  }
}"""
_MARK_DRAFT = """
mutation MarkDraft($id: ID!) {
  convertPullRequestToDraft(input: {pullRequestId: $id}) { pullRequest { id } }
}"""
_MARK_READY = """
mutation MarkReady($id: ID!) {
  markPullRequestReadyForReview(input: {pullRequestId: $id}) { pullRequest { id } }
}"""


def api_roots(mirror: Mirror) -> tuple[str, str]:
    """(REST root, GraphQL URL): github.com, a GHES host, or the mirror's `api` / `graphql` options."""
    host, _, _ = split_repo(mirror)
    default = DOTCOM_API if host.split("://", 1)[-1] in ("github.com", "www.github.com") else f"{host}/api/v3"
    rest = api_base(mirror, default)
    graphql = mirror.options.get("graphql")
    if isinstance(graphql, str):
        return rest, graphql.rstrip("/")
    root = rest[: -len("/v3")] if rest.endswith("/v3") else rest
    return rest, f"{root}/graphql"


# -- strict parsing ---------------------------------------------------------------

def _malformed(what: str) -> ForgeRejected:
    return ForgeRejected(200, f"malformed GitHub response: {what}")


def _obj(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _malformed(what)
    return value


def _array(value: Any, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise _malformed(what)
    return value


def _str(data: dict[str, Any], key: str, what: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise _malformed(f"{what}.{key}")
    return value


def _int(data: dict[str, Any], key: str, what: str) -> int:
    value = data.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise _malformed(f"{what}.{key}")
    return value


def _bool(data: dict[str, Any], key: str, what: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise _malformed(f"{what}.{key}")
    return value


def _nullable_str(data: dict[str, Any], key: str, what: str) -> str:
    """A key GitHub sends as a string or null (an empty body is null); null reads as empty."""
    if key not in data:
        raise _malformed(f"{what}.{key}")
    value = data[key]
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _malformed(f"{what}.{key}")
    return value


def _assignee_logins(issue: dict[str, Any]) -> tuple[str, ...]:
    """Every assigned login: the `assignees` list, else the single `assignee`."""
    listed = issue.get("assignees")
    if isinstance(listed, list):
        return tuple(str(entry["login"]) for entry in listed if isinstance(entry, dict) and isinstance(entry.get("login"), str))
    single = issue.get("assignee")
    return (str(single["login"]),) if isinstance(single, dict) and isinstance(single.get("login"), str) else ()


def _reaction_counts(summary: object) -> tuple[tuple[str, int], ...]:
    """(name, count) for every reaction with a positive count in the payload's `reactions` summary."""
    if not isinstance(summary, dict):
        return ()
    return tuple((name, count) for name, count in summary.items() if name not in ("url", "total_count") and type(count) is int and count > 0)


def _timeline_detail(event: dict[str, Any]) -> str:
    """What a timeline event changed, as plain text."""
    for key in ("label", "assignee", "milestone", "assigner"):
        named = event.get(key)
        if isinstance(named, dict):
            text = named.get("name") or named.get("login") or named.get("title")
            if isinstance(text, str):
                return text
    rename = event.get("rename")
    if isinstance(rename, dict) and isinstance(rename.get("from"), str) and isinstance(rename.get("to"), str):
        return f"{rename['from']} -> {rename['to']}"
    return ""


def _type_name(value: object) -> str:
    name = value.get("name") if isinstance(value, dict) else None
    return name if isinstance(name, str) else ""


def _wanted_assignees(spec: IssueSpec) -> list[str]:
    """The owner first, then the extra assignees, each once."""
    return list(dict.fromkeys(login for login in (spec.assignee, *spec.assignees) if login))


def _parent_number(url: object) -> int:
    """The issue number at the end of GitHub's `parent_issue_url`, 0 when the issue has no parent."""
    if not isinstance(url, str):
        return 0
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else 0


def parse_issue(data: Any) -> RemoteIssue:
    issue = _obj(data, "issue")
    state = _str(issue, "state", "issue")
    if state not in ("open", "closed"):
        raise _malformed("issue.state")
    labels = tuple(_str(_obj(label, "issue.labels[]"), "name", "label") for label in _array(issue.get("labels"), "issue.labels"))
    if "assignee" not in issue:
        raise _malformed("issue.assignee")
    assignee = "" if issue["assignee"] is None else _str(_obj(issue["assignee"], "issue.assignee"), "login", "assignee")
    reason = issue.get("state_reason")
    return RemoteIssue(
        number=_int(issue, "number", "issue"),
        url=_str(issue, "html_url", "issue"),
        node_id=_str(issue, "node_id", "issue"),
        open=state == "open",
        title=_str(issue, "title", "issue"),
        body=_nullable_str(issue, "body", "issue"),
        labels=labels,
        assignee=assignee,
        comments=_int(issue, "comments", "issue") if "comments" in issue else 0,
        milestone=0 if issue.get("milestone") is None else _int(_obj(issue["milestone"], "issue.milestone"), "number", "milestone"),
        close_reason=close_reason_of(reason) if state == "closed" else "",
        assignees=_assignee_logins(issue),
        issue_type=_type_name(issue.get("type")),
        reactions=_reaction_counts(issue.get("reactions")),
        issue_id=issue["id"] if type(issue.get("id")) is int else 0,
        parent=_parent_number(issue.get("parent_issue_url")),
    )


def parse_milestone(data: Any) -> Milestone:
    found = _obj(data, "milestone")
    state = _str(found, "state", "milestone")
    if state not in ("open", "closed"):
        raise _malformed("milestone.state")
    due = _nullable_str(found, "due_on", "milestone")
    return Milestone(_int(found, "number", "milestone"), _str(found, "title", "milestone"),
                     _nullable_str(found, "description", "milestone"), due[:10], state == "open")


def parse_comment(data: Any) -> RemoteComment:
    comment = _obj(data, "comment")
    return RemoteComment(
        id=str(_int(comment, "id", "comment")),
        author=_str(_obj(comment.get("user"), "comment.user"), "login", "comment.user"),
        body=_nullable_str(comment, "body", "comment"),
        created=_str(comment, "created_at", "comment"),
    )


@dataclass(frozen=True)
class _PullFacts:
    """What one pull request GET says; `checks` needs further calls and is joined later."""

    number: int
    url: str
    node_id: str
    state: str
    draft: bool
    head_sha: str
    head_branch: str
    base_branch: str
    mergeable: bool | None
    body: str
    author: str
    assignee: str
    auto_merge: bool
    merge_sha: str
    title: str = ""
    labels: tuple[str, ...] = ()


def _login(data: dict[str, Any], key: str, what: str, nullable: bool) -> str:
    """The `login` of a user object; a null user reads as "" only where GitHub may send one."""
    if key not in data or (data[key] is None and not nullable):
        raise _malformed(f"{what}.{key}")
    return "" if data[key] is None else _str(_obj(data[key], f"{what}.{key}"), "login", f"{what}.{key}")


def parse_pull(data: Any) -> _PullFacts:
    pull = _obj(data, "pull")
    state = _str(pull, "state", "pull")
    if state not in ("open", "closed"):
        raise _malformed("pull.state")
    head = _obj(pull.get("head"), "pull.head")
    base = _obj(pull.get("base"), "pull.base")
    if "mergeable" not in pull or not (pull["mergeable"] is None or isinstance(pull["mergeable"], bool)):
        raise _malformed("pull.mergeable")
    return _PullFacts(
        number=_int(pull, "number", "pull"),
        url=_str(pull, "html_url", "pull"),
        node_id=_str(pull, "node_id", "pull"),
        state="merged" if _bool(pull, "merged", "pull") else state,
        draft=_bool(pull, "draft", "pull"),
        head_sha=_str(head, "sha", "pull.head"),
        head_branch=_str(head, "ref", "pull.head"),
        base_branch=_str(base, "ref", "pull.base"),
        mergeable=pull["mergeable"],
        body=_nullable_str(pull, "body", "pull"),
        author=_login(pull, "user", "pull", nullable=False),
        assignee=_login(pull, "assignee", "pull", nullable=True),
        auto_merge=_auto_merge(pull),
        merge_sha=_nullable_str(pull, "merge_commit_sha", "pull") if _bool(pull, "merged", "pull") else "",
        title=_nullable_str(pull, "title", "pull"),
        labels=tuple(_str(_obj(label, "pull.labels[]"), "name", "label") for label in _array(pull.get("labels", []), "pull.labels")),
    )


def _auto_merge(pull: dict[str, Any]) -> bool:
    if "auto_merge" not in pull or not (pull["auto_merge"] is None or isinstance(pull["auto_merge"], dict)):
        raise _malformed("pull.auto_merge")
    return pull["auto_merge"] is not None


_STATE_OF = {"OPEN": "open", "CLOSED": "closed", "MERGED": "merged"}
_MERGEABLE_OF: dict[str, bool | None] = {"MERGEABLE": True, "CONFLICTING": False, "UNKNOWN": None}
_STATUS_OUTCOME = {"SUCCESS": "pass", "PENDING": "wait", "EXPECTED": "wait"}  # ERROR and FAILURE fail


def _context_outcome(context: Any) -> str:
    """One check context of GraphQL's rollup as the REST read counts it: a check run by its status and conclusion, a commit status by its state."""
    data = _obj(context, "check context")
    kind = _str(data, "__typename", "check context")
    if kind == "CheckRun":
        if _str(data, "status", "check run") != "COMPLETED":
            return "wait"
        return "pass" if _str(data, "conclusion", "check run") in ("SUCCESS", "NEUTRAL", "SKIPPED") else "fail"
    if kind == "StatusContext":
        return _STATUS_OUTCOME.get(_str(data, "state", "status context"), "fail")
    raise _malformed(f"check context {kind}")


def parse_pull_node(node: Any) -> tuple[_PullFacts, str | None]:
    """A pull request and its checks verdict from one GraphQL node; the verdict is None when the rollup has more contexts than one page
    (the caller then asks REST, which pages): a verdict from the first hundred would not be the REST verdict."""
    pull = _obj(node, "pull request")
    state = _STATE_OF.get(_str(pull, "state", "pull request"))
    if state is None:
        raise _malformed("pull request.state")
    mergeable_name = _str(pull, "mergeable", "pull request")
    if mergeable_name not in _MERGEABLE_OF:
        raise _malformed("pull request.mergeable")
    mergeable = _MERGEABLE_OF[mergeable_name]
    author = pull.get("author")
    assignees = _array(_obj(pull.get("assignees"), "pull request.assignees").get("nodes"), "assignees")
    labels = _array(_obj(pull.get("labels"), "pull request.labels").get("nodes"), "labels")
    merge_commit = pull.get("mergeCommit")
    rollup: Any = None
    for entry in _array(_obj(pull.get("commits"), "pull request.commits").get("nodes"), "commits"):
        rollup = _obj(_obj(entry, "commit node").get("commit"), "commit").get("statusCheckRollup")
    checks: str | None = "none"
    if rollup is not None:
        contexts = _obj(_obj(rollup, "rollup").get("contexts"), "rollup.contexts")
        if _bool(_obj(contexts.get("pageInfo"), "contexts.pageInfo"), "hasNextPage", "contexts.pageInfo"):
            checks = None
        else:
            checks = combine_checks(None, [_context_outcome(context) for context in _array(contexts.get("nodes"), "contexts")])
    facts = _PullFacts(
        number=_int(pull, "number", "pull request"), url=_str(pull, "url", "pull request"), node_id=_str(pull, "id", "pull request"),
        state=state, draft=_bool(pull, "isDraft", "pull request"), head_sha=_str(pull, "headRefOid", "pull request"),
        head_branch=_str(pull, "headRefName", "pull request"), base_branch=_str(pull, "baseRefName", "pull request"), mergeable=mergeable,
        body=_nullable_str(pull, "body", "pull request"),
        author="ghost" if author is None else _str(_obj(author, "pull request.author"), "login", "pull request.author"),
        assignee=_str(_obj(assignees[0], "assignee"), "login", "assignee") if assignees else "",
        auto_merge=pull.get("autoMergeRequest") is not None,
        merge_sha=_str(_obj(merge_commit, "pull request.mergeCommit"), "oid", "mergeCommit") if state == "merged" and merge_commit is not None else "",
        title=_nullable_str(pull, "title", "pull request"),
        labels=tuple(_str(_obj(label, "label"), "name", "label") for label in labels),
    )
    return facts, checks


def combine_checks(status_state: str | None, run_outcomes: list[str]) -> str:
    """Fold a commit status and check-run outcomes ("pass", "fail", "wait") into one verdict."""
    outcomes = list(run_outcomes)
    if status_state is not None:
        outcomes.append({"success": "pass", "pending": "wait"}.get(status_state, "fail"))
    if not outcomes:
        return "none"
    if "fail" in outcomes:
        return "failing"
    return "pending" if "wait" in outcomes else "passing"


def _run_outcome(run: Any) -> str:
    data = _obj(run, "check run")
    if _str(data, "status", "check run") != "completed":
        return "wait"
    conclusion = _str(data, "conclusion", "check run")
    return "pass" if conclusion in ("success", "neutral", "skipped") else "fail"


@dataclass(frozen=True)
class _Option:
    id: str
    name: str
    color: str
    description: str


class CustomField(TypedDict):
    id: str
    type: str  # GraphQL dataType: TEXT, SINGLE_SELECT, ...
    options: dict[str, str]  # option name -> option id (single-select only)


@dataclass(frozen=True)
class _Field:
    id: str
    options: tuple[_Option, ...]


@dataclass(frozen=True)
class _View:
    id: str
    name: str
    layout: str
    filter: str


@dataclass(frozen=True)
class _Project:
    id: str
    number: int
    title: str
    url: str
    fields: Mapping[str, _Field]
    views: tuple[_View, ...]

    @property
    def status_field_id(self) -> str | None:
        field = self.fields.get(STATUS_FIELD)
        return field.id if field else None

    @property
    def status_options(self) -> tuple[tuple[str, str], ...]:  # (option id, name)
        field = self.fields.get(STATUS_FIELD)
        return tuple((o.id, o.name) for o in field.options) if field else ()


def parse_project(data: Any) -> _Project:
    node = _obj(data, "project")
    fields: dict[str, _Field] = {}
    for field in _array(_obj(node.get("fields"), "project.fields").get("nodes"), "project.fields.nodes"):
        field = _obj(field, "project field")
        if not field:  # a field that is not single-select matches no fragment and arrives as {}
            continue
        options = tuple(
            _Option(
                _str(_obj(o, "option"), "id", "option"), _str(o, "name", "option"),
                _nullable_str(o, "color", "option") or "GRAY", _nullable_str(o, "description", "option"),
            )
            for o in _array(field.get("options"), "field.options")
        )
        fields[_str(field, "name", "field")] = _Field(_str(field, "id", "field"), options)
    views = tuple(
        _View(
            _str(_obj(v, "view"), "id", "view"), _str(v, "name", "view"), _str(v, "layout", "view"),
            _nullable_str(v, "filter", "view"),
        )
        for v in _array(_obj(node.get("views"), "project.views").get("nodes"), "project.views.nodes")
    )
    return _Project(
        id=_str(node, "id", "project"), number=_int(node, "number", "project"),
        title=_str(node, "title", "project"), url=_str(node, "url", "project"),
        fields=fields, views=views,
    )


def _next_url(headers: Mapping[str, str]) -> str | None:
    link = next((value for key, value in headers.items() if key.lower() == "link"), "")
    for url, params in _NEXT_LINK.findall(link):
        if re.search(r'rel="?next"?', params):
            return str(url)
    return None


# -- the two wires ----------------------------------------------------------------

class _Wire:
    """Authenticated JSON calls against the REST root and the GraphQL endpoint."""

    def __init__(self, mirror: Mirror, transport: Transport, env: Mapping[str, str]) -> None:
        self._mirror = mirror
        self._transport = transport
        self._env = env
        self._token: str | None = None
        self.rest_root, self.graphql_url = api_roots(mirror)

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            self._token = resolve_token(self._mirror, self._env)
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "qew",
        }

    def rest(self, method: str, path: str, payload: Any | None = None) -> Any:
        data, _ = call_json(self._transport, method, self.rest_root + path, self._headers(), payload)
        return data

    def conditional(self, path: str, etag: str) -> NotModified | tuple[Any, Mapping[str, str]]:
        """One GET of a list page with the cached ETag: NotModified, or (json, headers)."""
        return get_conditional(self._transport, self.rest_root + path, self._headers(), etag)

    def pages(self, path: str) -> Iterator[Any]:
        """Every page of a list endpoint, following Link rel=next on this API root only."""
        url: str | None = self.rest_root + path
        for _ in range(MAX_PAGES):
            if url is None:
                return
            data, headers = call_json(self._transport, "GET", url, self._headers())
            yield data
            url = _next_url(headers)
            if url is not None and not url.startswith(self.rest_root + "/"):
                raise ForgeRejected(200, "pagination link leaves the API root; refusing to follow it")
        if url is not None:
            raise ListingTooLong(200, f"{path.split('?')[0]} has more than {MAX_PAGES} pages; refusing a truncated listing")

    def graphql(self, query: str, variables: Mapping[str, Any]) -> dict[str, Any]:
        """One GraphQL call. A RATE_LIMITED answer refused the request without applying it, so it is waited out and sent
        again (a mutation included); only a limit that outlasts the retries is raised."""
        rate = forge_retry.rate_settings(self._mirror.options, self._env)
        limited = 0
        while True:
            forge_retry.gate_wait()
            data, headers = call_json(self._transport, "POST", self.graphql_url, self._headers(), {"query": query, "variables": dict(variables)})
            answer = _obj(data, "graphql response")
            errors = answer.get("errors")
            if not errors:
                return _obj(answer.get("data"), "graphql data")
            if limited < rate.retries and _is_rate_limited(errors):
                forge_retry.rate_backoff(limited, wait_from(headers) or 0.0, rate)
                limited += 1
                continue
            raise _graphql_error(errors, wait_from(headers), _operation(query))


def _is_rate_limited(errors: Any) -> bool:
    """A typed RATE_LIMITED error, or (GitHub's secondary limit sends no type) a message saying 'rate limit'."""
    return isinstance(errors, list) and any(
        isinstance(e, dict) and (e.get("type") == "RATE_LIMITED" or "rate limit" in str(e.get("message", "")).lower()) for e in errors)


class ListingTooLong(ForgeRejected):
    """A list endpoint ran past MAX_PAGES: reading it would truncate."""


class NodeLimit(ForgeRejected):
    """GitHub refused a GraphQL call because it could return more than NODE_LIMIT nodes: a smaller page may succeed."""

    def __init__(self, operation: str, detail: str) -> None:
        super().__init__(200, f"GraphQL {operation} exceeds GitHub's {NODE_LIMIT:,}-node limit: {detail}")


def _is_node_limit(errors: Any) -> bool:
    return isinstance(errors, list) and any(
        isinstance(e, dict) and ("NODE_LIMIT" in str(e.get("type", "")) or "node limit" in str(e.get("message", "")).lower()) for e in errors)


def _operation(query: str) -> str:
    found = re.search(r"\b(?:query|mutation)\s+(\w+)", query)
    return found.group(1) if found else "call"


def _graphql_error(errors: Any, wait: float | None = None, operation: str = "call") -> Exception:
    entries = [e for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []
    kinds = {e.get("type") for e in entries}
    detail = "; ".join(str(e.get("message", "")) for e in entries)[:300] or "unparseable GraphQL errors"
    if _is_node_limit(errors):
        return NodeLimit(operation, detail)
    if _is_rate_limited(errors):
        return ForgeUnavailable(f"GraphQL: {detail}", wait if wait is not None else DEFAULT_WAIT)
    if kinds & {"FORBIDDEN", "INSUFFICIENT_SCOPES", "UNAUTHORIZED"}:
        return ForgeAuth(f"GraphQL: {detail}")
    return ForgeRejected(200, f"GraphQL: {detail}")


# -- the backend ------------------------------------------------------------------

class GitHub(Forge):
    name = "github"

    def __init__(self, mirror: Mirror, transport: Transport, env: Mapping[str, str]) -> None:
        self.mirror = mirror
        _, namespace, repo = split_repo(mirror)
        self._owner = namespace
        self._repo = repo
        self._repo_path = f"/repos/{quote(namespace, safe='')}/{quote(repo, safe='')}"
        self._wire = _Wire(mirror, transport, env)
        self._env = env
        self._protected: dict[str, bool] = {}  # branch -> whether it requires status checks, read once per process
        self._ids: dict[int, int] = {}  # issue number -> numeric id (sub-issues are linked by it)
        self._nodes: dict[int, str] = {}  # issue number -> GraphQL node id (never changes)
        self._projects: dict[int, _Project] = {}  # project number -> structure read this run
        self._raw_projects: dict[int, dict[str, Any]] = {}  # project number -> the structure node as GitHub sent it
        self._field_defs: dict[str, dict[str, CustomField]] = {}  # project id -> custom fields, read on first use
        self._adopted: set[int] = set()  # project numbers whose structure came from a cache, not from this run
        self._known_labels: set[str] = set()
        self._labels_read = False  # the repository's label list was read this run
        self._lock = threading.RLock()  # sync workers share this forge: one builds the issue index, one creates a label
        self._listed: list[RemoteIssue] | None = None  # every issue the first unscoped lookup read, plus this run's creates
        self._oversized = False  # the repository has more issues than one listing may read

    # issues

    def _remember(self, issue: RemoteIssue) -> RemoteIssue:
        if issue.node_id:
            self._nodes[issue.number] = issue.node_id
        if issue.issue_id:
            self._ids[issue.number] = issue.issue_id
        return issue

    def _issue_id(self, number: int) -> int:
        if number not in self._ids:
            self.read_issue(number)
        if number not in self._ids:
            raise ForgeRejected(422, f"issue #{number} has no numeric id")
        return self._ids[number]

    @override
    def set_parent(self, number: int, parent: int | None, previous: int | None) -> None:
        child = self._issue_id(number)
        if parent:
            self._wire.rest("POST", f"{self._repo_path}/issues/{parent}/sub_issues", {"sub_issue_id": child, "replace_parent": True})
        elif previous:
            self._wire.rest("DELETE", f"{self._repo_path}/issues/{previous}/sub_issue", {"sub_issue_id": child})

    def _node_id(self, number: int) -> str:
        if number not in self._nodes:
            self.read_issue(number)
        return self._nodes[number]

    @override
    def create_pace(self) -> tuple[int, int]:
        # GitHub.com blocks content creation past about 80 a minute and 500 an hour; Enterprise Server's limits are its own
        return (70, 450) if self._wire.rest_root == DOTCOM_API else (0, 0)

    @override
    def find_issue(self, marker: str, recent: bool = False) -> RemoteIssue | None:
        if not recent:
            # One full listing per run: a first sync of N items must not page the whole repository N times.
            with self._lock:
                if self._listed is None and not self._oversized:
                    listed: list[RemoteIssue] = []
                    try:
                        for page in self._wire.pages(f"{self._repo_path}/issues?state=all&per_page=100"):
                            for entry in _array(page, "issue list"):
                                issue = _obj(entry, "issue list entry")
                                if "pull_request" not in issue:
                                    listed.append(self._remember(parse_issue(issue)))
                        self._listed = listed
                    except ListingTooLong:
                        self._oversized = True  # a repository past the cap: look each marker up in the window its item allows
                known = None if self._listed is None else list(self._listed)
            if known is None:
                return self._find_since(marker)
            matches = [i for i in known if marker_alone(i.body, marker)]
            return min(matches, key=lambda found: found.number) if matches else None
        matches = []
        for page in self._wire.pages(f"{self._repo_path}/issues?state=all&sort=created&direction=desc&per_page=100"):
            for entry in _array(page, "issue list"):
                issue = _obj(entry, "issue list entry")
                if "pull_request" in issue:
                    continue
                if marker_alone(_nullable_str(issue, "body", "issue"), marker):
                    matches.append(self._remember(parse_issue(issue)))
            break  # one page of the newest issues: the lookup after a write must not grow with the repository
        return min(matches, key=lambda found: found.number) if matches else None

    def _find_since(self, marker: str) -> RemoteIssue | None:
        """The issue carrying `marker` among those changed since its item was minted (a day's margin for clock skew): an issue
        cannot predate its item. An id that does not say when it was minted has no window, so the truncated listing stays an error."""
        item_id = marker.removeprefix(f"<!-- {MARKER_PREFIX}").removesuffix(" -->")
        minted = ledger_ids.id_instant(item_id)
        if minted is None:
            raise ListingTooLong(200, f"{self._repo_path}/issues has more than {MAX_PAGES} pages and {item_id!r} carries no mint time to "
                                      "narrow the lookup to a since-window; refusing a truncated listing")
        since = quote(instants.format_instant(minted - timedelta(days=1)), safe="")
        matches: list[RemoteIssue] = []
        for page in self._wire.pages(f"{self._repo_path}/issues?state=all&since={since}&per_page=100"):
            for entry in _array(page, "issue list"):
                issue = _obj(entry, "issue list entry")
                if "pull_request" not in issue and marker_alone(_nullable_str(issue, "body", "issue"), marker):
                    matches.append(self._remember(parse_issue(issue)))
        return min(matches, key=lambda found: found.number) if matches else None

    def _repo_label_looks(self) -> dict[str, tuple[str, str]]:
        """Every label defined in the repository with its colour and description."""
        found: dict[str, tuple[str, str]] = {}
        for page in self._wire.pages(f"{self._repo_path}/labels?per_page=100"):
            for entry in _array(page, "label list"):
                label = _obj(entry, "label")
                found[_str(label, "name", "label")] = (_nullable_str(label, "color", "label"), _nullable_str(label, "description", "label"))
        return found

    def _repo_labels(self) -> set[str]:
        return set(self._repo_label_looks())

    def _restyle(self, looks: dict[str, tuple[str, str]]) -> None:
        """Repaint labels that miss the palette or still have the neutral default colour; a colour a human picked stays."""
        for name, (colour, description) in looks.items():
            wanted = label_style.repaint(name, colour, description)
            if wanted is not None:
                self._wire.rest("PATCH", f"{self._repo_path}/labels/{quote(name, safe='')}",
                                {"color": wanted.color, "description": wanted.description})

    @override
    def list_repo_labels(self) -> list[str]:
        return sorted(self._repo_labels())

    @override
    def labels_in_use(self) -> set[str]:
        used: set[str] = set()
        for page in self._wire.pages(f"{self._repo_path}/issues?state=all&per_page=100"):  # pull requests are listed too
            for entry in _array(page, "issue list"):
                issue = _obj(entry, "issue list entry")
                if is_dead_twin(_nullable_str(issue, "body", "issue"), issue.get("state") == "open"):
                    continue
                for label in _array(issue.get("labels", []), "labels"):
                    used.add(_str(_obj(label, "label"), "name", "label"))
        return used

    @override
    def delete_label(self, name: str) -> None:
        try:
            self._wire.rest("DELETE", f"{self._repo_path}/labels/{quote(name, safe='')}")
        except ForgeRejected as error:
            if error.status != 404:
                raise
        self._known_labels.discard(name)

    def _ensure_labels(self, wanted: tuple[str, ...]) -> None:
        """Create the labels the repository lacks (qew's own in the palette, a human's neutral), repaint qew's own that
        are not in the palette, never touch another existing label, and confirm the new ones exist."""
        if not [name for name in dict.fromkeys(wanted) if name not in self._known_labels]:
            return
        with self._lock:
            self._create_missing_labels(wanted)

    def _create_missing_labels(self, wanted: tuple[str, ...]) -> None:
        missing = [name for name in dict.fromkeys(wanted) if name not in self._known_labels]
        if not missing:
            return
        if not self._labels_read:  # the repository's labels are listed and repainted once per run, not once per new label
            looks = self._repo_label_looks()
            self._known_labels = set(looks)
            self._restyle(looks)
            self._labels_read = True
        missing = [name for name in missing if name not in self._known_labels]
        for name in missing:
            try:
                style = label_style.style_of(name)
                self._wire.rest("POST", f"{self._repo_path}/labels",
                                {"name": name, "color": style.color, "description": style.description})
            except ForgeRejected as error:
                if error.status != 422:  # 422: it appeared in the meantime, which is fine
                    raise
        if missing:
            self._known_labels = self._repo_labels()
            absent = [name for name in missing if name not in self._known_labels]
            if absent:
                raise LabelNotPersisted(absent)

    @override
    def find_milestone(self, title: str) -> Milestone | None:
        for page in self._wire.pages(f"{self._repo_path}/milestones?state=all&per_page=100"):
            for entry in _array(page, "milestone list"):
                found = parse_milestone(entry)
                if found.title == title:
                    return found
        return None

    @override
    def create_milestone(self, spec: MilestoneSpec) -> Milestone:
        return parse_milestone(self._wire.rest("POST", f"{self._repo_path}/milestones", _milestone_payload(spec)))

    @override
    def update_milestone(self, number: int, spec: MilestoneSpec) -> Milestone:
        return parse_milestone(self._wire.rest("PATCH", f"{self._repo_path}/milestones/{number}", _milestone_payload(spec)))

    @override
    def read_milestone(self, number: int) -> Milestone:
        return parse_milestone(self._wire.rest("GET", f"{self._repo_path}/milestones/{number}"))

    @override
    def set_milestone_open(self, number: int, open: bool) -> Milestone:
        return parse_milestone(self._wire.rest("PATCH", f"{self._repo_path}/milestones/{number}",
                                               {"state": "open" if open else "closed"}))

    @override
    def assign_milestone(self, number: int, milestone: int) -> RemoteIssue:
        return self._remember(parse_issue(self._wire.rest("PATCH", f"{self._repo_path}/issues/{number}", {"milestone": milestone})))

    @override
    def create_issue(self, spec: IssueSpec) -> RemoteIssue:
        _check_reason(spec)
        self._ensure_labels(spec.labels)
        payload: dict[str, Any] = {"title": spec.title, "body": spec.body, "labels": list(spec.labels)}
        if _wanted_assignees(spec):
            payload["assignees"] = _wanted_assignees(spec)
        if spec.issue_type:
            payload["type"] = spec.issue_type
        created = self._remember(parse_issue(self._wire.rest("POST", f"{self._repo_path}/issues", payload)))
        with self._lock:
            if self._listed is not None:
                self._listed.append(created)
        if spec.open:
            return created
        return self.update_issue(created.number, spec)

    @override
    def update_issue(self, number: int, spec: IssueSpec) -> RemoteIssue:
        _check_reason(spec)
        self._ensure_labels(spec.labels)
        payload: dict[str, Any] = {
            "title": spec.title, "body": spec.body, "labels": list(spec.labels),
            "assignees": _wanted_assignees(spec),
            "state": "open" if spec.open else "closed",
        }
        if spec.issue_type:
            payload["type"] = spec.issue_type
        if not spec.open and spec.close_reason:
            payload["state_reason"] = spec.close_reason
        if spec.keep_state:  # the forge's open or closed state stays as it is
            payload.pop("state", None)
            payload.pop("state_reason", None)
        path = f"{self._repo_path}/issues/{number}"
        try:
            return self._remember(parse_issue(self._wire.rest("PATCH", path, payload)))
        except ForgeRejected as error:
            if error.status != 422 or "state_reason" not in error.detail or spec.open:
                raise
        # GitHub will not switch the reason of an already closed issue: reopen it, then close with the wanted reason.
        self._wire.rest("PATCH", path, {"state": "open"})
        return self._remember(parse_issue(self._wire.rest("PATCH", path, payload)))

    @override
    def read_issue(self, number: int) -> RemoteIssue:
        return self._remember(parse_issue(self._wire.rest("GET", f"{self._repo_path}/issues/{number}")))

    @override
    def list_issues(self, since: str = "") -> list[RemoteIssue]:
        found: list[RemoteIssue] = []
        window = f"&since={quote(since, safe='')}" if since else ""
        for page in self._wire.pages(f"{self._repo_path}/issues?state=all&sort=created&direction=asc&per_page=100{window}"):
            for entry in _array(page, "issue list"):
                if "pull_request" not in _obj(entry, "issue list entry"):
                    found.append(self._remember(parse_issue(entry)))
        return found

    @override
    def list_issue_pages(self, cached: Mapping[int, CachedPage]) -> PageListing:
        base = f"{self._repo_path}/issues?state=all&sort=created&direction=asc&per_page=100"

        def fetch(number: int, etag: str) -> NotModified | tuple[tuple[RemoteIssue, ...], int, Mapping[str, str], bool]:
            try:
                answer = self._wire.conditional(f"{base}&page={number}", etag)
            except ForgeRejected as error:
                if error.status == 422 and "page parameter" in error.detail:  # a large dataset: only Link cursors page it, and those carry no ETags
                    raise Unsupported("conditional_listing") from error
                raise
            if isinstance(answer, NotModified):
                return answer
            data, headers = answer
            entries = _array(data, "issue list")
            issues = tuple(self._remember(parse_issue(e)) for e in entries if "pull_request" not in _obj(e, "issue list entry"))
            return issues, len(entries), headers, _next_url(headers) is not None

        return list_pages(fetch, cached)

    @override
    def close_history(self, number: int) -> tuple[str, ...]:
        found: list[str] = []
        for page in self._wire.pages(f"{self._repo_path}/issues/{number}/events?per_page=100"):
            for entry in _array(page, "issue event list"):
                event = _obj(entry, "issue event")
                if event.get("event") == "closed":
                    reason = event.get("state_reason")
                    found.append(reason if reason in ("completed", "not_planned", "duplicate") else "")
        return tuple(found)

    @override
    def body_history(self, issue: RemoteIssue) -> list[BodyRevision]:
        answer = self._wire.graphql(_BODY_HISTORY, {"id": issue.node_id})
        node = answer.get("node")
        edits = node.get("userContentEdits") if isinstance(node, dict) else None
        nodes = edits.get("nodes") if isinstance(edits, dict) else None
        found: list[BodyRevision] = []
        for entry in nodes if isinstance(nodes, list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("editedAt"), str) or not isinstance(entry.get("diff"), str):
                continue
            editor = entry.get("editor")
            login = editor.get("login") if isinstance(editor, dict) else None
            found.append(BodyRevision(login if isinstance(login, str) else "unknown", entry["editedAt"], entry["diff"]))
        return sorted(found, key=lambda r: r.when)

    @override
    def timeline(self, number: int) -> list[TimelineEntry]:
        found: list[TimelineEntry] = []
        for page in self._wire.pages(f"{self._repo_path}/issues/{number}/events?per_page=100"):
            for entry in _array(page, "issue event list"):
                event = _obj(entry, "issue event")
                kind, when = event.get("event"), event.get("created_at")
                actor = event.get("actor")
                if not isinstance(kind, str) or not isinstance(when, str):
                    continue
                login = actor.get("login") if isinstance(actor, dict) else None
                found.append(TimelineEntry(kind, login if isinstance(login, str) else "unknown", when, _timeline_detail(event)))
        return found

    @override
    def list_comments(self, number: int) -> list[RemoteComment]:
        found: list[RemoteComment] = []
        for page in self._wire.pages(f"{self._repo_path}/issues/{number}/comments?per_page=100"):
            found.extend(parse_comment(entry) for entry in _array(page, "comment list"))
        return found

    @override
    def create_comment(self, number: int, body: str) -> RemoteComment:
        return parse_comment(self._wire.rest("POST", f"{self._repo_path}/issues/{number}/comments", {"body": body}))

    @override
    def list_reviews(self, number: int) -> list[RemoteReview]:
        found: list[RemoteReview] = []
        for page in self._wire.pages(f"{self._repo_path}/pulls/{number}/reviews?per_page=100"):
            for entry in _array(page, "review list"):
                review = _obj(entry, "review")
                found.append(RemoteReview(str(_int(review, "id", "review")), _str(_obj(review.get("user") or {"login": "ghost"}, "review.user"), "login", "review.user"),
                                          _str(review, "state", "review"), _nullable_str(review, "body", "review"), _nullable_str(review, "submitted_at", "review")))
        return found

    @override
    def list_review_comments(self, number: int) -> list[RemoteReviewComment]:
        found: list[RemoteReviewComment] = []
        for page in self._wire.pages(f"{self._repo_path}/pulls/{number}/comments?per_page=100"):
            for entry in _array(page, "review comment list"):
                comment = _obj(entry, "review comment")
                line = comment.get("line") or comment.get("original_line") or 0
                found.append(RemoteReviewComment(str(_int(comment, "id", "review comment")),
                                                 _str(_obj(comment.get("user") or {"login": "ghost"}, "comment.user"), "login", "comment.user"),
                                                 _nullable_str(comment, "body", "review comment"), _nullable_str(comment, "path", "review comment"),
                                                 line if type(line) is int else 0, _nullable_str(comment, "created_at", "review comment")))
        return found

    @override
    def update_comment(self, number: int, comment_id: str, body: str) -> RemoteComment:
        return parse_comment(self._wire.rest("PATCH", f"{self._repo_path}/issues/comments/{int(comment_id)}", {"body": body}))

    @override
    def delete_comment(self, number: int, comment_id: str) -> None:
        self._wire.rest("DELETE", f"{self._repo_path}/issues/comments/{int(comment_id)}")

    @override
    def link_dependency(self, number: int, blocked_by: int) -> None:
        path = f"{self._repo_path}/issues/{number}/dependencies/blocked_by"
        for page in self._wire.pages(f"{path}?per_page=100"):
            if any(_int(_obj(entry, "dependency"), "number", "dependency") == blocked_by for entry in _array(page, "dependencies")):
                return
        blocker = _obj(self._wire.rest("GET", f"{self._repo_path}/issues/{blocked_by}"), "issue")
        self._wire.rest("POST", path, {"issue_id": _int(blocker, "id", "issue")})

    @override
    def unlink_dependency(self, number: int, blocked_by: int) -> None:
        path = f"{self._repo_path}/issues/{number}/dependencies/blocked_by"
        for page in self._wire.pages(f"{path}?per_page=100"):
            for entry in _array(page, "dependencies"):
                if _int(_obj(entry, "dependency"), "number", "dependency") == blocked_by:
                    self._wire.rest("DELETE", f"{path}/{_int(_obj(entry, 'dependency'), 'id', 'dependency')}")
                    return

    # pull requests

    @override
    def open_pull_request(self, spec: PullRequestSpec) -> RemotePullRequest:
        payload = {"title": spec.title, "head": spec.head, "base": spec.base, "body": spec.body, "draft": spec.draft}
        created = parse_pull(self._wire.rest("POST", f"{self._repo_path}/pulls", payload))
        if spec.assignee:
            # A pull request is assigned through its issue; the create call has no such field. The pull
            # request already exists, so a login the forge will not assign leaves it unassigned (the caller
            # reads `assignee` back) instead of failing and orphaning it.
            try:
                self._wire.rest("PATCH", f"{self._repo_path}/issues/{created.number}", {"assignees": [spec.assignee]})
            except ForgeRejected:
                pass
            return self.read_pull_request(created.number)
        return self.read_pull_request(created.number)

    @override
    def find_open_pull_requests(self, head: str) -> list[RemotePullRequest]:
        if not self._env.get("QEW_NO_GRAPHQL"):
            try:
                data = self._wire.graphql(_FIND_PULLS, {"owner": self._owner, "name": self._repo, "head": head})
                listing = _obj(_obj(_obj(data.get("repository"), "repository").get("pullRequests"), "pull requests"), "pull requests")
                if not _bool(_obj(listing.get("pageInfo"), "pull requests.pageInfo"), "hasNextPage", "pull requests.pageInfo"):
                    found = [parse_pull_node(node) for node in _array(listing.get("nodes"), "pull requests")]
                    return [self._remote(facts, self._checks(facts.head_sha) if checks is None else checks) for facts, checks in found]
            except ForgeRejected:
                pass  # a server without these reads, or an answer qew does not understand: the REST listing answers
        numbers: list[int] = []
        for page in self._wire.pages(f"{self._repo_path}/pulls?state=open&per_page=100"):
            for entry in _array(page, "pull request list"):
                pull = _obj(entry, "pull request")
                if _str(_obj(pull.get("head"), "pull request head"), "ref", "pull request head") == head:
                    numbers.append(_int(pull, "number", "pull request"))
        return [self.read_pull_request(number) for number in numbers]

    @override
    def close_pull_request(self, number: int) -> RemotePullRequest:
        if self._read_pull(number).state == "open":
            self._wire.rest("PATCH", f"{self._repo_path}/pulls/{number}", {"state": "closed"})
        return self.read_pull_request(number)

    @override
    def update_pull_request_base(self, number: int, base: str) -> RemotePullRequest:
        self._wire.rest("PATCH", f"{self._repo_path}/pulls/{number}", {"base": base})
        return self.read_pull_request(number)

    @override
    def update_pull_request_title(self, number: int, title: str) -> RemotePullRequest:
        self._wire.rest("PATCH", f"{self._repo_path}/pulls/{number}", {"title": title})
        return self.read_pull_request(number)

    @override
    def update_pull_request_body(self, number: int, body: str) -> RemotePullRequest:
        self._wire.rest("PATCH", f"{self._repo_path}/pulls/{number}", {"body": body})
        return self.read_pull_request(number)

    @override
    def set_pull_request_labels(self, number: int, labels: tuple[str, ...]) -> RemotePullRequest:
        self._ensure_labels(labels)
        self._wire.rest("PATCH", f"{self._repo_path}/issues/{number}", {"labels": list(labels)})  # a pull request is an issue to GitHub
        return self.read_pull_request(number)

    @override
    def requires_status_checks(self, branch: str) -> bool:
        if branch not in self._protected:  # two REST calls, and the answer does not change within one command
            self._protected[branch] = self._read_requires_status_checks(branch)
        return self._protected[branch]

    def _read_requires_status_checks(self, branch: str) -> bool:
        name = quote(branch, safe="")
        rules = _array(self._wire.rest("GET", f"{self._repo_path}/rules/branches/{name}"), "branch rules")
        if any(_str(_obj(rule, "branch rule"), "type", "branch rule") == "required_status_checks" for rule in rules):
            return True
        try:
            protection = _obj(self._wire.rest("GET", f"{self._repo_path}/branches/{name}/protection"), "branch protection")
        except ForgeRejected as error:
            if error.status == 404:  # the forge's "Branch not protected"
                return False
            raise
        return protection.get("required_status_checks") is not None

    @override
    def enable_auto_merge(self, number: int, expected_head_sha: str) -> RemotePullRequest:
        facts = self._read_pull(number)
        if facts.head_sha != expected_head_sha:
            raise ForgeRejected(409, f"head moved: expected {expected_head_sha}, found {facts.head_sha}")
        if not facts.auto_merge:
            self._wire.graphql(_ENABLE_AUTO_MERGE, {"id": facts.node_id, "sha": expected_head_sha})
        return self.read_pull_request(number)

    @override
    def read_pull_request(self, number: int) -> RemotePullRequest:
        facts, checks = self._pull(number)
        return self._remote(facts, checks)

    @override
    def pull_stamps(self, numbers: Sequence[int]) -> dict[int, PullStamp] | None:
        if self._env.get("QEW_NO_GRAPHQL"):
            return None
        wanted = list(dict.fromkeys(numbers))
        found: dict[int, PullStamp] = {}
        for start in range(0, len(wanted), STAMPS_PER_QUERY):
            chunk = wanted[start:start + STAMPS_PER_QUERY]
            aliases = " ".join(f"p{int(number)}: pullRequest(number: {int(number)}) {{ state updatedAt }}" for number in chunk)
            query = "query PullStamps($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { " + aliases + " } }"
            try:
                repository = _obj(self._wire.graphql(query, {"owner": self._owner, "name": self._repo}).get("repository"), "repository")
            except ForgeRejected:
                return None  # a server without these reads: the caller reads each pull request
            for number in chunk:
                node = repository.get(f"p{number}")
                if node is not None:
                    data = _obj(node, "pull request stamp")
                    found[number] = PullStamp(_str(data, "state", "pull request stamp") == "OPEN", _str(data, "updatedAt", "pull request stamp"))
        return found

    @override
    def budget(self) -> Budget | None:
        try:
            resources = _obj(_obj(self._wire.rest("GET", "/rate_limit"), "rate limit").get("resources"), "rate limit.resources")
            core = _obj(resources.get("core"), "rate limit.core")
            return Budget(_int(core, "remaining", "rate limit.core"), float(_int(core, "reset", "rate limit.core")), "core")
        except ForgeRejected:
            return None  # a server without a rate limit endpoint reports no figure

    @override
    def read_pull_requests(self, numbers: Sequence[int]) -> dict[int, RemotePullRequest]:
        wanted = list(dict.fromkeys(numbers))
        found: dict[int, RemotePullRequest] = {}
        if not self._env.get("QEW_NO_GRAPHQL"):
            for start in range(0, len(wanted), BATCH_PULLS):
                chunk = wanted[start:start + BATCH_PULLS]
                aliases = " ".join(f"p{number}: pullRequest(number: {int(number)}) {{ ...PullFacts }}" for number in chunk)
                query = ("query ReadPulls($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { " + aliases + " } }"
                         + _PULL_FACTS)
                try:
                    repository = _obj(self._wire.graphql(query, {"owner": self._owner, "name": self._repo}).get("repository"), "repository")
                    parsed = {number: parse_pull_node(repository[f"p{number}"]) for number in chunk if repository.get(f"p{number}") is not None}
                except ForgeRejected:
                    continue  # this chunk is read one by one below
                for number, (facts, checks) in parsed.items():
                    found[number] = self._remote(facts, self._checks(facts.head_sha) if checks is None else checks)
        for number in wanted:
            if number not in found:
                found[number] = self.read_pull_request(number)  # the REST read, which raises as a lone read does
        return {number: found[number] for number in numbers}

    @override
    def mark_pull_request_ready(self, number: int) -> RemotePullRequest:
        facts, checks = self._pull(number)
        if not facts.draft:
            return self._remote(facts, checks)
        self._wire.graphql(_MARK_READY, {"id": facts.node_id})
        return self.read_pull_request(number)

    @override
    def mark_pull_request_draft(self, number: int) -> RemotePullRequest:
        facts, checks = self._pull(number)
        if facts.draft:
            return self._remote(facts, checks)
        self._wire.graphql(_MARK_DRAFT, {"id": facts.node_id})
        return self.read_pull_request(number)

    @override
    def merge_pull_request(self, number: int, expected_head_sha: str, bypass_checks: bool = False) -> RemotePullRequest:
        # GitHub has no bypass flag: an administrator's token merges past protection with this same call.
        facts = self._read_pull(number)
        if facts.head_sha != expected_head_sha:
            raise ForgeRejected(409, f"head moved: expected {expected_head_sha}, found {facts.head_sha}")
        if facts.state != "merged":
            self._wire.rest("PUT", f"{self._repo_path}/pulls/{number}/merge", {"merge_method": "merge", "sha": expected_head_sha})
        return self.read_pull_request(number)

    def _read_node(self, number: int) -> tuple[_PullFacts, str | None] | None:
        """The pull request and its checks verdict from one GraphQL query (a point of the GraphQL budget, not three calls of the core REST
        one); None when this read is off (`QEW_NO_GRAPHQL=1`), the server refuses it or the pull request is not in the answer: REST answers."""
        if self._env.get("QEW_NO_GRAPHQL"):
            return None
        try:
            data = self._wire.graphql(_READ_PULL, {"owner": self._owner, "name": self._repo, "number": number})
            node = _obj(data.get("repository"), "repository").get("pullRequest")
            return None if node is None else parse_pull_node(node)
        except ForgeRejected:
            return None

    def _read_pull(self, number: int) -> _PullFacts:
        found = self._read_node(number)
        return found[0] if found is not None else parse_pull(self._wire.rest("GET", f"{self._repo_path}/pulls/{number}"))

    def _pull(self, number: int) -> tuple[_PullFacts, str]:
        """The facts and the checks verdict of one pull request."""
        found = self._read_node(number)
        if found is not None:
            facts, checks = found
            return facts, self._checks(facts.head_sha) if checks is None else checks
        facts = parse_pull(self._wire.rest("GET", f"{self._repo_path}/pulls/{number}"))
        return facts, self._checks(facts.head_sha)

    def _remote(self, facts: _PullFacts, checks: str) -> RemotePullRequest:
        return RemotePullRequest(
            number=facts.number, url=facts.url, state=facts.state, draft=facts.draft,
            head_sha=facts.head_sha, head_branch=facts.head_branch, base_branch=facts.base_branch,
            mergeable=facts.mergeable, checks=checks, body=facts.body,
            author=facts.author, assignee=facts.assignee, auto_merge=facts.auto_merge, merge_sha=facts.merge_sha,
            title=facts.title, labels=facts.labels,
        )

    def _with_checks(self, facts: _PullFacts) -> RemotePullRequest:
        return self._remote(facts, self._checks(facts.head_sha))

    def _checks(self, sha: str) -> str:
        base = f"{self._repo_path}/commits/{quote(sha, safe='')}"
        status = _obj(self._wire.rest("GET", f"{base}/status"), "combined status")
        state = _str(status, "state", "combined status") if _int(status, "total_count", "combined status") else None
        runs: list[str] = []
        for page in self._wire.pages(f"{base}/check-runs?per_page=100"):
            runs.extend(_run_outcome(run) for run in _array(_obj(page, "check runs").get("check_runs"), "check_runs"))
        return combine_checks(state, runs)

    # branches

    @override
    def list_branches(self) -> list[RemoteBranch]:
        default = _str(_obj(self._wire.rest("GET", self._repo_path), "repository"), "default_branch", "repository")
        found: list[RemoteBranch] = []
        for page in self._wire.pages(f"{self._repo_path}/branches?per_page=100"):
            for entry in _array(page, "branch list"):
                branch = _obj(entry, "branch")
                name = _str(branch, "name", "branch")
                found.append(RemoteBranch(name, name == default, _bool(branch, "protected", "branch")))
        return found

    @override
    def branch_is_merged(self, name: str, base: str) -> bool:
        spec = f"{quote(base, safe='/')}...{quote(name, safe='/')}"
        comparison = _obj(self._wire.rest("GET", f"{self._repo_path}/compare/{spec}"), "comparison")
        return _int(comparison, "ahead_by", "comparison") == 0

    @override
    def delete_branch(self, name: str) -> None:
        try:
            self._wire.rest("DELETE", f"{self._repo_path}/git/refs/heads/{quote(name, safe='/')}")
        except ForgeRejected as error:
            if error.status != 422 or "does not exist" not in error.detail:  # a ref that is already gone is success
                raise

    @override
    def list_open_pull_heads(self) -> list[str]:
        heads: list[str] = []
        for page in self._wire.pages(f"{self._repo_path}/pulls?state=open&per_page=100"):
            for entry in _array(page, "pull request list"):
                head = _obj(_obj(entry, "pull request").get("head"), "pull request head")
                heads.append(_str(head, "ref", "pull request head"))
        return heads

    # boards

    @override
    def ensure_board(self, columns: tuple[str, ...], managed_filter: str = "") -> Board:
        project, fresh = self._find_or_create_project()
        self._projects.pop(project.number, None)
        notes: list[str] = []
        status = _status_options(columns)
        self._ensure_select(project, STATUS_FIELD, status, LEGACY_STATUS, notes, fresh)
        self._ensure_select(project, PRIORITY_FIELD, PRIORITY_OPTIONS, {}, notes, fresh)
        self._ensure_views(project, managed_filter, notes)
        return Board(id=str(project.number), url=project.url, columns=tuple(columns), title=project.title, notes=tuple(notes))

    def _ensure_select(self, project: _Project, name: str, desired: Sequence[tuple[str, str, str]], legacy: Mapping[str, str], notes: list[str], fresh: bool) -> None:
        field = project.fields.get(name)
        if field is None:
            options = [{"name": n, "color": c, "description": d} for n, c, d in desired]
            self._wire.graphql(_CREATE_STATUS_FIELD, {"projectId": project.id, "name": name, "options": options})
            return
        # a project created a moment ago holds only GitHub's stock options and no cards: replace them
        inputs, changed = reconcile_options(name, () if fresh else field.options, desired, legacy, notes)
        if changed:
            self._wire.graphql(_UPDATE_STATUS_FIELD, {"fieldId": field.id, "options": inputs})

    def _ensure_views(self, project: _Project, managed_filter: str, notes: list[str]) -> None:
        existing = {v.name: v for v in project.views}
        claimed = {name for name, _layout, _filter in BOARD_VIEWS}
        spare = [v for v in project.views if v.name not in claimed]
        for name, layout, text in BOARD_VIEWS:
            wanted = f"{managed_filter} {text}".strip()
            view = existing.get(name)
            if view is None and name == BOARD_VIEWS[0][0] and spare and spare[0].name == DEFAULT_VIEW:
                view = spare[0]  # the project's untouched default view becomes Kanban
                self._wire.graphql(_UPDATE_VIEW, {"viewId": view.id, "name": name, "layout": layout, "filter": wanted})
                continue
            if view is None:
                made = self._wire.graphql(_CREATE_VIEW, {"projectId": project.id, "name": name, "layout": layout})
                created = _obj(_obj(made.get("createProjectV2View"), "createProjectV2View").get("projectV2View"), "view")
                if wanted:
                    self._wire.graphql(_UPDATE_VIEW, {"viewId": _str(created, "id", "view"), "name": name, "layout": layout, "filter": wanted})
                continue
            if view.layout != layout or view.filter != wanted:
                self._wire.graphql(_UPDATE_VIEW, {"viewId": view.id, "name": name, "layout": layout, "filter": wanted})
                notes.append(f"view {name} corrected: was {view.layout} `{view.filter}`, now {layout} `{wanted}`")

    def _board_project(self, board: Board, fresh: bool = False) -> _Project:
        """The project's structure, read once per backend instance (`fresh` forces a re-read)."""
        wanted = _project_number(board.id)
        if fresh or wanted not in self._projects:
            self._adopted.discard(wanted)
            _, projects = self._owner_projects()
            project = next((p for p in projects if p.number == wanted), None)
            if project is None:
                raise ForgeRejected(404, f"project number {wanted} not found for {self._owner}")
            self._projects[wanted] = project
        return self._projects[wanted]

    @override
    def board_layout(self, board: Board) -> JsonObject | None:
        node = self._raw_projects.get(_project_number(board.id))
        if node is None:
            return None
        return {"project": {key: value for key, value in node.items() if key != "views"} | {"views": {"nodes": []}}}

    @override
    def adopt_board_layout(self, board: Board, layout: JsonObject) -> None:
        number = _project_number(board.id)
        try:
            node = _obj(layout.get("project"), "cached project")
            self._projects[number] = parse_project(node)
        except ForgeRejected:
            return  # a damaged cache is only a missed shortcut
        self._raw_projects[number] = node
        self._adopted.add(number)

    @override
    def place_on_board(self, board: Board, number: int, column: str, priority: str = "") -> None:
        wanted = _project_number(board.id)
        try:
            self._place(board, number, column, priority)
        except ForgeRejected:
            if wanted not in self._adopted:
                raise
            # the cached structure predates a human's edit of the board: read it again once, then place
            self._adopted.discard(wanted)
            self._projects.pop(wanted, None)
            self._raw_projects.pop(wanted, None)
            self._place(board, number, column, priority)

    def _place(self, board: Board, number: int, column: str, priority: str) -> None:
        node_id = self._node_id(number)
        project = self._board_project(board)
        if not _has_options(project, column, priority):
            project = self._board_project(board, fresh=True)  # the cached structure may predate a human's edit
        status = project.fields.get(STATUS_FIELD)
        options = {o.name: o.id for o in status.options} if status else {}
        if status is None or column not in options:
            raise ForgeRejected(400, f"board has no `{column}` column in its {STATUS_FIELD} field; run `qew project ensure`")
        urgency = project.fields.get(PRIORITY_FIELD)
        urgent = {o.name: o.id for o in urgency.options} if urgency else {}
        if priority and priority not in urgent:
            raise ForgeRejected(400, f"board has no `{priority}` option in its {PRIORITY_FIELD} field; run `qew project ensure`")
        item_id = self._item_on_board(board, project, number, node_id)
        if priority and urgency is not None:  # one request sets both fields
            self._wire.graphql(_SET_CARD, {
                "projectId": project.id, "itemId": item_id, "statusField": status.id, "statusOption": options[column],
                "priorityField": urgency.id, "priorityOption": urgent[priority],
            })
            return
        self._wire.graphql(_SET_STATUS, {
            "projectId": project.id, "itemId": item_id, "fieldId": status.id, "optionId": options[column],
        })

    def _item_on_board(self, board: Board, project: _Project, number: int, node_id: str) -> str:
        """The card's item id, adding the issue unless it is already there (GitHub refuses a second add)."""
        try:
            added = self._wire.graphql(_ADD_ITEM, {"projectId": project.id, "contentId": node_id})
        except ForgeRejected as error:
            if "already exists" not in error.detail:
                raise
            found = self._placement(board, number)
            if found is None:
                raise
            return found[0]
        item = _obj(_obj(added.get("addProjectV2ItemById"), "addProjectV2ItemById").get("item"), "item")
        return _str(item, "id", "item")

    @override
    def read_board_placements(self, board: Board) -> dict[int, Placement]:
        """One paged listing of the board: this repository's issues and the Status and Priority each shows."""
        return {number: Placement(values.get(STATUS_FIELD, ""), values.get(PRIORITY_FIELD, ""))
                for number, values in self._board_values(board).items()}

    @override
    def read_board_fields(self, board: Board) -> dict[int, dict[str, str]]:
        return self._board_values(board)

    def _pages(self, query: str, variables: Mapping[str, Any], listing: Callable[[dict[str, Any]], dict[str, Any]], what: str, limit: int) -> Iterator[list[Any]]:
        """The node arrays of a paged connection. A page GitHub refuses as too large (the node limit) is halved down to
        MIN_PAGE and asked again; a listing past `limit` nodes is refused, never cut short."""
        size, cursor, seen, calls = PAGE, None, 0, 0
        while True:
            calls += 1
            try:
                data = self._wire.graphql(query, {**variables, "cursor": cursor, "page": size})
            except NodeLimit as error:
                if size <= MIN_PAGE:
                    raise ForgeRejected(200, f"{error.args[0].removeprefix('HTTP 200: ')}; reading {what} failed even at {MIN_PAGE} per page") from error
                size = max(MIN_PAGE, size // 2)
                continue
            connection = listing(data)
            nodes = _array(connection.get("nodes"), f"{what}.nodes")
            seen += len(nodes)
            yield nodes
            info = _obj(connection.get("pageInfo"), "pageInfo")
            if not _bool(info, "hasNextPage", "pageInfo"):
                return
            if seen >= limit or calls > limit // MIN_PAGE + 2:  # the second bound ends a listing that claims more pages but sends no nodes
                raise ForgeRejected(200, f"more than {limit:,} {what}: GitHub caps a project at {PROJECT_ITEM_LIMIT:,} items (plus {ARCHIVED_ITEM_LIMIT:,} archived), "
                                         "so this listing is past that cap; refusing a truncated listing")
            cursor = _str(info, "endCursor", "pageInfo")

    def _board_values(self, board: Board) -> dict[int, dict[str, str]]:
        wanted = _project_number(board.id)
        found: dict[int, dict[str, str]] = {}

        def listing(data: dict[str, Any]) -> dict[str, Any]:
            project = _obj(data.get("repositoryOwner"), "repositoryOwner").get("projectV2")
            if project is None:
                raise ForgeRejected(404, f"project number {wanted} not found for {self._owner}")
            return _obj(_obj(project, "projectV2").get("items"), "items")

        for nodes in self._pages(_BOARD_ITEMS, {"owner": self._owner, "number": wanted}, listing, "board items", PROJECT_ITEM_LIMIT + ARCHIVED_ITEM_LIMIT):
            for entry in nodes:
                entry = _obj(entry, "board item")
                content = entry.get("content")
                if not isinstance(content, dict) or not content:
                    continue  # a draft item, pull request or redacted card
                repository = _obj(content.get("repository"), "item.repository")
                if _str(repository, "nameWithOwner", "item.repository") != f"{self._owner}/{self._repo}":
                    continue
                found[_int(content, "number", "item.content")] = _field_values(entry)
        return found

    @override
    def ensure_text_fields(self, board: Board, names: Sequence[str]) -> list[str]:
        project = self._board_project(board)
        have = self._custom_fields(project.id)
        made = [name for name in names if name not in have]
        for name in made:
            self._wire.graphql(_CREATE_TEXT_FIELD, {"projectId": project.id, "name": name})
        if made:
            self._field_defs.pop(project.id, None)
        return made

    @override
    def set_card_fields(self, board: Board, number: int, values: Mapping[str, str]) -> None:
        project = self._board_project(board)
        defs = self._custom_fields(project.id)
        item_id = self._item_on_board(board, project, number, self._node_id(number))
        for name, text in values.items():
            field = defs.get(name)
            if field is None:
                raise ForgeRejected(400, f"board has no `{name}` field; add it to the project or fix the mirror's project_fields")
            if field["type"] == "TEXT":
                value: dict[str, str] = {"text": text}
            else:
                option = field["options"].get(text)
                if option is None:
                    raise ForgeRejected(400, f"board field `{name}` has no `{text}` option")
                value = {"singleSelectOptionId": option}
            self._wire.graphql(_SET_CARD_FIELD, {"projectId": project.id, "itemId": item_id, "fieldId": field["id"], "value": value})

    def _custom_fields(self, project_id: str) -> dict[str, CustomField]:
        """The project's fields by name with their type and option ids, read once per backend instance."""
        if project_id not in self._field_defs:
            data = self._wire.graphql(_PROJECT_FIELDS, {"projectId": project_id})
            nodes = _array(_obj(_obj(data.get("node"), "node").get("fields"), "fields").get("nodes"), "fields.nodes")
            defs: dict[str, CustomField] = {}
            for node in nodes:
                node = _obj(node, "project field")
                if not node:
                    continue
                options = node.get("options")
                defs[_str(node, "name", "field")] = {
                    "id": _str(node, "id", "field"), "type": _str(node, "dataType", "field"),
                    "options": {_str(_obj(o, "option"), "name", "option"): _str(o, "id", "option") for o in options} if isinstance(options, list) else {},
                }
            self._field_defs[project_id] = defs
        return self._field_defs[project_id]

    def _placement(self, board: Board, number: int) -> tuple[str, Placement] | None:
        data = self._wire.graphql(_ITEM_PLACEMENT, {"contentId": self._node_id(number)})
        node = _obj(data.get("node"), "node")
        wanted = _project_number(board.id)
        for entry in _array(_obj(node.get("projectItems"), "projectItems").get("nodes"), "projectItems.nodes"):
            entry = _obj(entry, "project item")
            if _int(_obj(entry.get("project"), "item.project"), "number", "item.project") != wanted:
                continue
            values = _field_values(entry)
            return _str(entry, "id", "item"), Placement(values.get(STATUS_FIELD, ""), values.get(PRIORITY_FIELD, ""))
        return None

    @override
    def read_placement(self, board: Board, number: int) -> Placement | None:
        found = self._placement(board, number)
        return found[1] if found else None

    @override
    def read_board_cards(self, board: Board) -> tuple[Card, ...]:
        project_id = self._board_project(board).id
        cards: list[Card] = []
        for nodes in self._pages(_PROJECT_CARDS, {"projectId": project_id}, lambda data: _obj(_obj(data.get("node"), "node").get("items"), "items"),
                                 "cards", PROJECT_ITEM_LIMIT + ARCHIVED_ITEM_LIMIT):
            for entry in nodes:
                entry = _obj(entry, "card")
                content = _obj(entry.get("content"), "card.content")
                if not content:  # a pull request or draft card is not an issue of ours
                    continue
                values = _field_values(entry)
                cards.append(Card(
                    _str(entry, "id", "card"), _str(_obj(content.get("repository"), "card.repository"), "nameWithOwner", "card.repository"),
                    _int(content, "number", "card.content"), values.get(STATUS_FIELD, ""), values.get(PRIORITY_FIELD, ""),
                ))
        return tuple(cards)

    @override
    def delete_card(self, board: Board, card_id: str) -> None:
        self._wire.graphql(_DELETE_ITEM, {"projectId": self._board_project(board).id, "itemId": card_id})

    @override
    def remove_from_board(self, board: Board, number: int) -> None:
        found = self._placement(board, number)
        if found is not None:
            self._wire.graphql(_DELETE_ITEM, {"projectId": self._board_project(board).id, "itemId": found[0]})

    def _find_or_create_project(self) -> tuple[_Project, bool]:
        """The project and whether this call created it."""
        owner_id, projects = self._owner_projects()
        if self.mirror.project is not None:
            number = _project_number(self.mirror.project)
            for project in projects:
                if project.number == number:
                    wanted = self.mirror.options.get("project_title")
                    if isinstance(wanted, str) and wanted and wanted != project.title:
                        raise ForgeRejected(409, f"project number {number} is titled {project.title!r}, not project_title {wanted!r}; "
                                                 "remove one of them (a different board is never reconciled)")
                    return project, False
            raise ForgeRejected(404, f"project number {number} not found for {self._owner}")
        title = self._project_title()
        for project in projects:
            if project.title == title:
                return project, False
        created = self._wire.graphql(_CREATE_PROJECT, {"ownerId": owner_id, "title": title})
        return parse_project(_obj(_obj(created.get("createProjectV2"), "createProjectV2").get("projectV2"), "projectV2")), True

    def _owner_projects(self) -> tuple[str, list[_Project]]:
        projects: list[_Project] = []
        owner_id = ""

        def listing(data: dict[str, Any]) -> dict[str, Any]:
            nonlocal owner_id
            if data.get("repositoryOwner") is None:
                raise ForgeRejected(404, f"owner {self._owner} not found")
            owner = _obj(data["repositoryOwner"], "repositoryOwner")
            owner_id = _str(owner, "id", "repositoryOwner")
            return _obj(owner.get("projectsV2"), "projectsV2")

        for nodes in self._pages(_OWNER_PROJECTS, {"owner": self._owner}, listing, "projects", MAX_PAGES * PAGE):
            for node in nodes:
                project = parse_project(node)
                projects.append(project)
                self._raw_projects[project.number] = _obj(node, "project")
        return owner_id, projects

    def _project_title(self) -> str:
        title = self.mirror.options.get("project_title")
        return title if isinstance(title, str) and title else self._repo


def _milestone_payload(spec: MilestoneSpec) -> dict[str, Any]:
    return {"title": spec.title, "description": spec.description, "due_on": f"{spec.due}T00:00:00Z" if spec.due else None}


def _check_reason(spec: IssueSpec) -> None:
    if spec.close_reason not in CLOSE_REASONS:
        raise ForgeRejected(422, f"close_reason must be one of {CLOSE_REASONS}, got {spec.close_reason!r}")


def _field_values(entry: dict[str, Any]) -> dict[str, str]:
    """Field name -> chosen option name (single-select) or text for the values of a project item."""
    values: dict[str, str] = {}
    for value in _array(_obj(entry.get("fieldValues"), "fieldValues").get("nodes"), "fieldValues.nodes"):
        value = _obj(value, "field value")
        if value:  # other field kinds match no fragment and arrive as {}
            shown = value.get("name") if "name" in value else value.get("text")
            if isinstance(shown, str):  # an emptied text field arrives as null: it shows nothing
                values[_str(_obj(value.get("field"), "value.field"), "name", "value.field")] = shown
    return values


def _has_options(project: _Project, column: str, priority: str) -> bool:
    status, urgency = project.fields.get(STATUS_FIELD), project.fields.get(PRIORITY_FIELD)
    return (
        status is not None and any(o.name == column for o in status.options)
        and (not priority or (urgency is not None and any(o.name == priority for o in urgency.options)))
    )


def _status_options(columns: tuple[str, ...]) -> tuple[tuple[str, str, str], ...]:
    known = {name: (name, color, description) for name, color, description in STATUS_OPTIONS}
    return tuple(known.get(name, (name, "GRAY", "")) for name in columns)


def reconcile_options(field: str, existing: tuple[_Option, ...], desired: Sequence[tuple[str, str, str]], legacy: Mapping[str, str], notes: list[str],
) -> tuple[list[dict[str, str]], bool]:
    """The option list to send and whether it differs from `existing`.

    A wanted option keeps its id (so cards stay) and takes the wanted color and description. A legacy name is
    renamed in place to the option it became, or dropped when that option already exists. Anything else is a
    foreign option: kept after ours, untouched, and reported.
    """
    by_name = {o.name: o for o in existing}
    wanted_names = {name for name, _c, _d in desired}
    inputs: list[dict[str, str]] = []
    used: set[str] = set()
    for name, color, description in desired:
        found = by_name.get(name)
        if found is None:
            old = next((o for o, target in legacy.items() if target == name and o in by_name and o not in wanted_names), None)
            found = by_name.get(old) if old else None
            if found is not None:
                notes.append(f"{field} option {found.name} renamed to {name}")
        entry = {"name": name, "color": color, "description": description}
        if found is not None:
            used.add(found.name)
            entry["id"] = found.id
        inputs.append(entry)
    for option in existing:
        if option.name in used:
            continue
        if legacy.get(option.name) in wanted_names:
            notes.append(f"{field} option {option.name} dropped: {legacy[option.name]} already exists")
            continue
        notes.append(f"{field} option {option.name} ({option.color}) is not part of the model; kept")
        inputs.append({"id": option.id, "name": option.name, "color": option.color, "description": option.description})
    current = [(o.id, o.name, o.color, o.description) for o in existing]
    proposed = [(i.get("id"), i["name"], i["color"], i["description"]) for i in inputs]
    return inputs, current != proposed


def _project_number(value: str) -> int:
    if not value.isdigit():
        raise ForgeRejected(400, f"mirror `project` must be a project number, got {value!r}")
    return int(value)
