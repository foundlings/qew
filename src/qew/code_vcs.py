"""Ask the code repo's VCS (jj or git) whether a change is an ancestor of the target branch."""

import bisect
from collections.abc import Callable, Generator
from contextlib import contextmanager
from enum import Enum
from typing import cast
import os
from pathlib import Path
import re
import subprocess

from qew.errors import QewError
from qew import remote_options, trace

_GIT_ID = re.compile(r"[0-9a-fA-F]{7,64}")
_JJ_ID = re.compile(r"[a-z0-9]{4,64}")
_JJ_READ = ["jj", "--ignore-working-copy", "--no-pager"]  # a resolution never needs the working copy snapshotted


def detect(root: Path) -> str:
    """`jj` when the checkout is Jujutsu (colocated or not), else `git`."""
    return "jj" if (root / ".jj").is_dir() else "git"


def _run(root: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except OSError as error:
        raise QewError(f"cannot run `{' '.join(argv)}`: {error}", 3) from None


def run_git(root: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    """One `git` command in the checkout, never prompting; the caller reads the return code."""
    return _run(root, ["git", *argv])


_MEMO: dict[tuple[object, ...], object] | None = None  # answers of this landing, while `remembering` is active


@contextmanager
def remembering() -> Generator[None]:
    """Inside the block the read-only questions about the target branch (which commit it is, whether a change is on it, whether one
    change is an ancestor of another) are asked of git or jj once and answered from memory after: a landing asks about the same
    changes for every item and every check. Nothing outlives the block, and a change does not leave the target, so an answer taken
    at the start of the landing stays true for it."""
    global _MEMO
    previous, _MEMO = _MEMO, {}
    try:
        yield
    finally:
        _MEMO = previous


def _remembered[T](key: tuple[object, ...], compute: Callable[[], T]) -> T:
    if _MEMO is not None and key in _MEMO:
        return cast(T, _MEMO[key])  # the key names the computation that stored it
    with trace.phase(f"code vcs {key[0]}"):  # the trace names the lookups of the code repository (the ledger's own calls are `run ...` lines)
        answer = compute()
    if _MEMO is not None:
        _MEMO[key] = answer
    return answer


def _jj_target_uncached(root: Path, target: str) -> str:
    """The revset naming the target branch. A bookmark that two sides moved is conflicted and `present(main)` refuses it, so the
    revset then names every side (a change on either side is on the branch); a name nothing carries is exit 3. The remote's own
    branch (`main@REMOTE`) joins it: a forge merge lands there, and a local main that is behind it or sits on a duplicate local
    merge is not the branch the change missed."""
    remote_name = remote_options.selected()
    probe = _run(root, _JJ_READ + ["log", "--no-graph", "-r", f"present({target})", "-T", 'commit_id ++ "\\n"'])
    remote = ""
    if "@" not in target:
        seen = _run(root, _JJ_READ + ["log", "--no-graph", "-r", f"present({target}@{remote_name})", "-T", 'commit_id ++ "\\n"'])
        remote = f" | {target}@{remote_name}" if seen.returncode == 0 and seen.stdout.strip() else ""
    if probe.returncode == 0 and probe.stdout.strip():
        return f"({target}{remote})"
    if "conflicted" in probe.stderr and "@" not in target:
        sides = _run(root, _JJ_READ + ["log", "--no-graph", "-r", f'bookmarks(exact:"{target}")', "-T", 'commit_id ++ "\\n"'])
        if sides.returncode == 0 and sides.stdout.strip():
            return f'(bookmarks(exact:"{target}"){remote})'
    if remote:
        return f"({target}@{remote_name})"
    raise QewError(f"target `{target}` does not exist in this repo", 3)


def _jj_target(root: Path, target: str) -> str:
    return _remembered(("target", str(root), target, remote_options.selected()), lambda: _jj_target_uncached(root, target))


def _jj_change(change: str) -> str:
    """The revset for a cited change: every commit of a change id (a divergent one is refused as a bare symbol), or the commit
    of a hex id. jj reads only k-z as a change id and only 0-9a-f as a commit id and refuses the other as a parse error, so
    exactly one function fits; a string that is neither names nothing."""
    if _CHANGE_ID.fullmatch(change):
        return f"change_id({change})"
    return f"commit_id({change})" if _HEX.fullmatch(change) else "none()"


def _jj_log(root: Path, revset: str, template: str) -> str:
    """The output of one read-only `jj log`; a failed revset is exit 3, never an empty answer."""
    result = _run(root, _JJ_READ + ["log", "--no-graph", "-r", revset, "-T", template])
    if result.returncode != 0:
        raise QewError(f"jj could not resolve `{revset}`: {result.stderr.strip()}", 3)
    return result.stdout


def valid_change(vcs: str, change: str) -> bool:
    return bool((_JJ_ID if vcs == "jj" else _GIT_ID).fullmatch(change))


def current_change(root: Path, vcs: str) -> str:
    """The change to cite when none is named: git HEAD, or jj `@` when it has changes else `@-`."""
    if vcs == "git":
        result = _run(root, ["git", "rev-parse", "HEAD"])
        if result.returncode != 0:
            raise QewError(f"cannot read git HEAD: {result.stderr.strip()}", 3)
        return str(result.stdout.strip())
    for revision in ("@ & ~empty()", "@-"):
        result = _run(root, ["jj", "log", "--no-graph", "-r", revision, "-T", 'change_id.short(12) ++ "\\n"'])
        if result.returncode != 0:
            raise QewError(f"cannot read the jj working copy: {result.stderr.strip()}", 3)
        if result.stdout.strip():
            return str(result.stdout.split()[0])
    raise QewError("no change to cite; pass --change", 2)


def repository_url(root: Path) -> str:
    return _remembered(("url", str(root), remote_options.selected()), lambda: _repository_url(root))


def _repository_url(root: Path) -> str:
    result = _run(root, ["git", "config", "--get", f"remote.{remote_options.selected()}.url"])
    url = result.stdout.strip() if result.returncode == 0 else ""
    return url or f"local:{root.name}"


def is_ancestor(root: Path, vcs: str, change: str, target: str) -> bool:
    return _remembered(("ancestor", str(root), vcs, change, target), lambda: _is_ancestor(root, vcs, change, target))


def _is_ancestor(root: Path, vcs: str, change: str, target: str) -> bool:
    """True when `change` is `target` or one of its ancestors; False when it is not or does not resolve."""
    if not valid_change(vcs, change) or target.startswith("-") or not target:
        return False
    if vcs == "git":
        if _run(root, ["git", "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"]).returncode != 0:
            raise QewError(f"target branch `{target}` does not exist in this repo", 3)
        if _run(root, ["git", "rev-parse", "--verify", "--quiet", f"{change}^{{commit}}"]).returncode != 0:
            return False
        return _run(root, ["git", "merge-base", "--is-ancestor", change, target]).returncode == 0
    revset = _jj_target(root, target)
    return bool(_jj_log(root, f"::({revset}) & ({_jj_change(change)})", 'commit_id ++ "\\n"').strip())


_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@+-]*")


def valid_branch(name: str) -> bool:
    """A branch name safe to hand to git or jj: no leading `-`, no revision operators (`..`), no spaces."""
    return bool(_BRANCH.fullmatch(name)) and ".." not in name


class Landing(Enum):
    LANDED = "landed"  # the change is the target or one of its ancestors
    NOT_ANCESTOR = "not an ancestor"  # the checkout knows the change and it is not in the target
    UNKNOWN = "unknown to this checkout"  # the checkout cannot resolve the change (typo, or never fetched)


def landing(root: Path, vcs: str, change: str, target: str) -> tuple[Landing, str]:
    return _remembered(("landing", str(root), vcs, change, target), lambda: _landing(root, vcs, change, target))


def _landing(root: Path, vcs: str, change: str, target: str) -> tuple[Landing, str]:
    """Where `change` stands against `target`, with the full commit id when it resolves.

    A missing target branch is an environment failure (exit 3), never a statement about the change.
    """
    if not valid_change(vcs, change) or not valid_branch(target):
        raise QewError(f"refusing to query the VCS with `{change}` / `{target}`", 2)
    if vcs == "git":
        if _run(root, ["git", "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"]).returncode != 0:
            raise QewError(f"target branch `{target}` does not exist in this repo", 3)
        found = _run(root, ["git", "rev-parse", "--verify", "--quiet", f"{change}^{{commit}}"])
        full = found.stdout.strip()
        if found.returncode != 0 or not full:
            return Landing.UNKNOWN, ""
        merged = _run(root, ["git", "merge-base", "--is-ancestor", full, target]).returncode == 0
        return (Landing.LANDED if merged else Landing.NOT_ANCESTOR), full
    revset = _jj_target(root, target)
    ids = _jj_log(root, _jj_change(change), 'commit_id ++ "\\n"').split()
    if not ids:
        return Landing.UNKNOWN, ""
    landed = _jj_log(root, f"::({revset}) & ({_jj_change(change)})", 'commit_id ++ "\\n"').split()
    return (Landing.LANDED, landed[0]) if landed else (Landing.NOT_ANCESTOR, ids[0])


_HEX = re.compile(r"[0-9a-f]+")
_CHANGE_ID = re.compile(r"[k-z]+")
_CHUNK = 100  # ids per revset when the ones not on the target are looked up


def landing_many(root: Path, vcs: str, changes: list[str], target: str) -> dict[str, tuple[Landing, str]]:
    """`landing` for many changes in a few read-only calls: the target's ancestors once, then one revset for the rest."""
    wanted = list(dict.fromkeys(changes))
    if not valid_branch(target) or not all(valid_change(vcs, c) for c in wanted):
        raise QewError(f"refusing to query the VCS with an unusable change or target `{target}`", 2)
    known = {change: cast(tuple[Landing, str], _MEMO[("landing", str(root), vcs, change, target)]) for change in wanted if _MEMO is not None and ("landing", str(root), vcs, change, target) in _MEMO}
    missing = [change for change in wanted if change not in known]
    if len(missing) <= 2:
        return {change: landing(root, vcs, change, target) for change in wanted}
    found = _landing_many_git(root, missing, target) if vcs == "git" else _landing_many_jj(root, missing, target)
    if _MEMO is not None:
        for change, answer in found.items():
            _MEMO[("landing", str(root), vcs, change, target)] = answer
    return {change: known[change] if change in known else found[change] for change in wanted}


def _landing_many_git(root: Path, wanted: list[str], target: str) -> dict[str, tuple[Landing, str]]:
    if _run(root, ["git", "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"]).returncode != 0:
        raise QewError(f"target branch `{target}` does not exist in this repo", 3)
    history = _run(root, ["git", "rev-list", target])
    ancestors = set(history.stdout.split()) if history.returncode == 0 else set()
    try:
        checked = subprocess.run(["git", "cat-file", "--batch-check"], cwd=root, input="".join(f"{c}^{{commit}}\n" for c in wanted),
                                 capture_output=True, text=True, check=False, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except OSError as error:
        raise QewError(f"cannot run git: {error}", 3) from None
    found: dict[str, tuple[Landing, str]] = {}
    for change, line in zip(wanted, checked.stdout.splitlines(), strict=False):
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "commit":
            found[change] = (Landing.LANDED if parts[0] in ancestors else Landing.NOT_ANCESTOR), parts[0]
        else:
            found[change] = (Landing.UNKNOWN, "")
    return {change: found.get(change, (Landing.UNKNOWN, "")) for change in wanted}


class _Prefixes:
    """The first of (change id, commit id) pairs, in the order given, whose change id or commit id starts with a prefix: a sorted lookup
    for each, not a scan of every pair per prefix."""

    def __init__(self, pairs: list[tuple[str, ...]]) -> None:
        self._tables = (sorted((change_id, order, commit) for order, (change_id, commit) in enumerate(pairs)),
                        sorted((commit, order, commit) for order, (_, commit) in enumerate(pairs)))

    def first(self, prefix: str) -> str | None:
        best: tuple[str, int, str] | None = None
        for table in self._tables:
            at = bisect.bisect_left(table, (prefix,))
            while at < len(table) and table[at][0].startswith(prefix):
                if best is None or table[at][1] < best[1]:
                    best = table[at]
                at += 1
        return None if best is None else best[2]


def _landing_many_jj(root: Path, wanted: list[str], target: str) -> dict[str, tuple[Landing, str]]:
    revset = _jj_target(root, target)
    history = _run(root, _JJ_READ + ["log", "--no-graph", "-r", f"::({revset})", "-T", 'change_id ++ " " ++ commit_id ++ "\\n"'])
    on_target = [tuple(line.split()) for line in history.stdout.splitlines() if len(line.split()) == 2] if history.returncode == 0 else []
    found: dict[str, tuple[Landing, str]] = {}
    landed = _Prefixes(on_target)
    for change in wanted:
        hit = landed.first(change)
        if hit is not None:
            found[change] = (Landing.LANDED, hit)
    rest = [c for c in wanted if c not in found]
    for start in range(0, len(rest), _CHUNK):
        chunk = rest[start:start + _CHUNK]
        seen = _jj_log(root, " | ".join(_jj_change(c) for c in chunk), 'change_id ++ " " ++ commit_id ++ "\\n"')
        known = [tuple(line.split()) for line in seen.splitlines() if len(line.split()) == 2]
        seen_by_prefix = _Prefixes(known)
        for change in chunk:
            hit = seen_by_prefix.first(change)
            found[change] = (Landing.NOT_ANCESTOR, hit) if hit is not None else (Landing.UNKNOWN, "")
    return found


_LIMIT = 500  # a pull request's own changes beyond this are not listed one by one


def own_changes(root: Path, vcs: str, merge_sha: str, head_sha: str) -> list[str]:
    """The changes a merged pull request brought: those of its head that the first parent of its merge commit did not have, as change
    ids (jj) or commit ids (git). Empty when the merge is not a two-parent merge of this head, or either commit is not in this checkout:
    the caller then cites the head itself."""
    if not (_HEX.fullmatch(merge_sha) and _HEX.fullmatch(head_sha)):
        return []
    if vcs == "git":
        parents = _run(root, ["git", "rev-list", "--parents", "-n", "1", merge_sha])
        fields = parents.stdout.split() if parents.returncode == 0 else []
        if len(fields) != 3 or head_sha not in fields[1:]:
            return []
        base = fields[1] if fields[2] == head_sha else fields[2]
        listed = _run(root, ["git", "rev-list", f"--max-count={_LIMIT}", f"{base}..{head_sha}"])
        return listed.stdout.split() if listed.returncode == 0 else []
    try:
        found = _jj_log(root, f"parents({merge_sha})", 'commit_id ++ "\\n"').split()
        if len(found) != 2 or head_sha not in found:
            return []
        base = found[0] if found[1] == head_sha else found[1]
        return _jj_log(root, f"{base}..{head_sha}", 'change_id.short(12) ++ "\\n"').split()[:_LIMIT]
    except QewError:
        return []


def refresh(root: Path) -> None:
    """Fetch the selected remote so the target branch shows what just merged; a failure is silent (no remote, offline): evidence that
    cannot be proven on the target is then flagged for `qew land`, never recorded."""
    remote = remote_options.selected()
    if _run(root, ["git", "remote", "get-url", remote]).returncode == 0:
        _run(root, ["git", "fetch", "--quiet", remote])
