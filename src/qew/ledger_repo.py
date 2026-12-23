"""The ledger checkout as a VCS repository (git, or jj colocated): commit, fetch, push."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import time
from contextlib import AbstractContextManager, nullcontext
from collections.abc import Sequence

from qew import filelock, fsmonitor, snapshot_reuse, trace
from qew import ledger_lineage, remote_options
from qew.errors import QewError

# Directories and files whose changes are qew's own writes (never a human's notes).
JJ_SNAPSHOT_LIMIT = 128 * 1024 * 1024  # jj refuses to snapshot a NEW file over `snapshot.max-new-file-size` (1 MiB by default); qew's own attachment limit is 100 MiB
JJ_READ = ["jj", "--ignore-working-copy", "--no-pager"]  # a query, a fetch or a push never needs the working copy snapshotted: that scans every file
OWNED = ("items", "events", "mirrors", "baselines", "boards", "views", "proposals", "prs")
SHOWN_CONFLICTS = 5
JJ_FILESET_BYTES = 100_000  # beyond this the paths no longer fit one command line: name the owned directories instead


def _jj_filesets(paths: Sequence[str]) -> list[str]:
    """One `root-file:` fileset per path; a write too large for a command line commits the directories qew owns."""
    if sum(len(p) + 14 for p in paths) <= JJ_FILESET_BYTES:
        return [f'root-file:"{p}"' for p in paths]
    directories = [f'root:"{name}"' for name in OWNED if any(p == name or p.startswith(name + "/") for p in paths)]
    others = [f'root-file:"{p}"' for p in paths if p.split("/", 1)[0] not in OWNED]  # qew-ledger.toml and the like are written too
    return [*directories, *others]


def summary_paths(summary: str) -> list[str]:
    """The files named by `jj diff --summary`. A rename is printed `R dir/{old => new}` (or `R old => new`), which is no path: it
    expands to the real old and new files, so nothing downstream builds a fileset from a brace expression."""
    paths: list[str] = []
    for line in summary.splitlines():
        text = line[2:].strip()
        if text:
            paths.extend(_expand_rename(text))
    return paths


def _expand_rename(text: str) -> list[str]:
    if " => " not in text:
        return [text]
    if "{" in text and "}" in text:
        head, rest = text.split("{", 1)
        inner, tail = rest.split("}", 1)
        old, new = inner.split(" => ", 1)
        return [(head + old + tail).replace("//", "/"), (head + new + tail).replace("//", "/")]
    old, new = text.split(" => ", 1)
    return [old, new]


# git (and jj through its git backend) report a held repository lock this way; the lock is a sentinel file, not a
# kernel lock, so a crashed git leaves it behind. qew waits for a live one, names a dead one, and never deletes it.
LOCK_ERROR = re.compile(r"Unable to create '[^']*\.lock'|Another git process seems to be running|cannot lock ref|unable to lock|could not lock|Failed to lock"
                        r"|The lockfile at ['\"][^'\"]*\.lock['\"]", re.IGNORECASE)  # the last is jj's own (gix) wording for a held or dead ref lock; jj 0.48 quotes the path with "
TRANSIENT_ERROR = re.compile(r"Could not persist loose object", re.IGNORECASE)  # `jj util gc` pruned an object directory as jj wrote into it: asking again works
TRANSIENT_RETRY_S = 10.0
SPLIT_OPERATION = re.compile(r"sibling of the working copy's operation ([0-9a-f]+)")  # two jj processes left the working copy's operation beside the heads
LOCK_PATH = re.compile(r"(?:Unable to create|The lockfile at) ['\"]([^'\"]*\.lock)['\"]", re.IGNORECASE)
STALE_AFTER_S = 60.0
DEFAULT_REPO_LOCK_WAIT_S = 20.0


def repo_lock_wait() -> float:
    try:
        return max(0.0, float(os.environ.get("QEW_REPO_LOCK_WAIT_S", DEFAULT_REPO_LOCK_WAIT_S)))
    except ValueError:
        return DEFAULT_REPO_LOCK_WAIT_S


def git_is_running() -> bool:
    """Whether any git process exists on this machine; unknown counts as running (so a lock is never called stale by guess)."""
    argv = ["tasklist", "/FO", "CSV", "/NH"] if os.name == "nt" else ["ps", "-A", "-o", "comm="]
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return True
    names = [Path(line.strip().strip('"').split('","')[0]).name.lower() for line in out.splitlines() if line.strip()]
    return any(name in ("git", "git.exe") for name in names)


def lock_in_use(path: str) -> bool | None:
    """Whether some process has this lock file open right now (git holds index.lock open while it works); None when unknown."""
    lsof = shutil.which("lsof")
    if lsof is None:
        return None
    try:
        found = subprocess.run([lsof, "-t", "--", path], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return bool(found.stdout.strip())


def lock_is_dead(path: str, age: float) -> bool:
    """Old enough, and provably unused: no process has it open (lsof), or, without lsof, no git process runs at all."""
    if age < STALE_AFTER_S:
        return False
    open_now = lock_in_use(path)
    return (not git_is_running()) if open_now is None else not open_now


def lock_age(stderr: str) -> tuple[str, float] | None:
    """(path, seconds old) of the lock file a git error names, when it can be read."""
    found = LOCK_PATH.search(stderr)
    if not found:
        return None
    try:
        return found.group(1), max(0.0, time.time() - os.stat(found.group(1)).st_mtime)
    except OSError:
        return found.group(1), 0.0  # it vanished between the error and now: the next attempt will see


class RepoLocked(QewError):
    """A repository lock (index.lock, a ref lock) stayed held: environment trouble, exit 3, never a data problem."""

    def __init__(self, message: str) -> None:
        super().__init__(message, 3)


def stale_lock_error(stderr: str, waited: float) -> RepoLocked | None:
    """The error for a lock that looks dead (old, and no git process anywhere); None while it may still be live."""
    named = lock_age(stderr)
    if named is None or not lock_is_dead(named[0], named[1]):
        return None
    return RepoLocked(f"git cannot proceed: {named[0]} is {named[1]:.0f}s old and no process has it open, so the lock looks "
                      f"stale; it was not removed (qew never deletes a repository lock on its own). To remove it with a "
                      f"human's approval: qew unlock --stale --quote \"Name: 'their words'\"")


def held_lock_error(stderr: str, waited: float) -> RepoLocked:
    named = lock_age(stderr)
    where = f"{named[0]} ({named[1]:.0f}s old)" if named else "a repository lock"
    return RepoLocked(f"git cannot proceed: {where} is still held after {waited:.0f}s; another process is using the repository "
                      "(raise QEW_REPO_LOCK_WAIT_S to wait longer); the lock was not removed")


JJ_MIN_TIMEOUT = 60.0  # seconds: a jj command snapshots the whole working copy first, so the network timeout is too tight for it


def jj_timeout_floor() -> float:
    """The least time a jj command gets; `QEW_JJ_TIMEOUT_S` overrides it."""
    value = os.environ.get("QEW_JJ_TIMEOUT_S", "")
    try:
        return float(value) if value and float(value) > 0 else JJ_MIN_TIMEOUT
    except ValueError:
        return JJ_MIN_TIMEOUT


TERMINATE_GRACE_S = 15.0  # how long a timed-out jj or git call may take to release its locks before it is killed


class CommandTimeout(QewError):
    """A git or jj command ran out of time. Fetch and push treat it like an unreachable remote."""

    def __init__(self, argv: Sequence[str], timeout: float | None) -> None:
        super().__init__(f"`{' '.join(argv[:3])}` timed out after {timeout}s (the remote may only be slow: raise [replication] timeout_s)", 3)


MERGE_MARKER = "merge-conflict.json"  # in the ledger's local-only .qew/ cache
MAX_DISCARDED_CHARS = 20_000


ROUTINE_CONFLICT = (
    "Conflicts between writers are routine: resolve them yourself, do not escalate. Run `qew conflicts`, inspect both sides, "
    "`qew resolve REF --take SIDE --reason TEXT`, then `qew push` and confirm unpushed=0. Which side: keep your own evidence "
    "and comments and everyone's items; baseline snapshot files are qew's own bookkeeping, either side will do. "
    "See `qew resolve --help`.")


def conflict_message(remote: str, files: Sequence[str], path: Path | str) -> str:
    """One short line: a few conflicting files and the count, never the whole list."""
    files = list(files)
    shown = ", ".join(files[:SHOWN_CONFLICTS]) or "unknown files"
    more = f" and {len(files) - SHOWN_CONFLICTS} more ({len(files)} files)" if len(files) > SHOWN_CONFLICTS else (f" ({len(files)} files)" if len(files) > 1 else "")
    return (f"ledger conflict while merging {remote}: {shown}{more}; see `qew conflicts`, then "
            f"`qew resolve ledger --take ours|theirs --reason TEXT` (or resolve it by hand in {path}). {ROUTINE_CONFLICT}")


class LedgerConflict(QewError):
    """The remote and the local ledger changed the same file differently and cannot merge."""

    def __init__(self, remote: str, files: Sequence[str], path: Path, ours: str, theirs: str) -> None:
        super().__init__(conflict_message(remote, files, path), 1)
        self.remote = remote
        self.files = list(files)
        self.ours = ours
        self.theirs = theirs


@dataclass(frozen=True)
class MergeConflict:
    """What the last failed merge left behind: the files and the two commits that disagree."""
    remote: str
    files: tuple[str, ...]
    ours: str
    theirs: str


@dataclass(frozen=True)
class Resolution:
    """A settled merge: the files it touched and the text of the side that was not kept (None: absent there)."""
    took: str
    discarded: dict[str, str | None]


def only_mirrors(files: Sequence[str]) -> bool:
    """Mirror and baseline files hold forge bookkeeping that older clients rewrote everywhere; the remote's copy is as good."""
    files = list(files)
    return bool(files) and all(f.startswith(("mirrors/", "baselines/")) for f in files)


def enable_untracked_cache(ledger: Path) -> bool:
    """Set `core.untrackedCache` in a ledger whose working tree has a `.git` (a git ledger, or a colocated jj one): git then skips
    directories it already knows are unchanged, so a `git status` of 165,000 files takes about 0.5 s, not 2 s. True when it changed
    the setting; a ledger without `.git`, or one git cannot configure, is left alone."""
    if not (ledger / ".git").exists():
        return False
    try:
        current = subprocess.run(["git", "-C", str(ledger), "config", "--local", "--get", "core.untrackedCache"],
                                 capture_output=True, text=True, check=False)
        if current.stdout.strip() == "true":
            return False
        return subprocess.run(["git", "-C", str(ledger), "config", "--local", "core.untrackedCache", "true"],
                              capture_output=True, text=True, check=False).returncode == 0
    except OSError:
        return False


def _porcelain_paths(out: str) -> set[str]:
    """The paths of `git status --porcelain -z`: a rename or copy entry is `XY new` followed by `old`, and both are changed paths."""
    found: set[str] = set()
    entries = iter(out.split("\0"))
    for entry in entries:
        if len(entry) < 4:
            continue
        found.add(entry[3:])
        if entry[0] in "RC" or entry[1] in "RC":
            found.add(next(entries, ""))
    found.discard("")
    return found


class LedgerRepo:
    def __init__(self, path: Path, branch: str = "main") -> None:
        self.path = path
        self.branch = branch
        self.remote = remote_options.selected(ledger=True)
        self.last_failure = ""  # why the last fetch or push failed: stderr's last line, for the status file and messages
        if (path / ".jj").is_dir():
            self.vcs: str | None = "jj"
        elif (path / ".git").exists():
            self.vcs = "git"
        else:
            self.vcs = None

    # -- plumbing
    def run(self, argv: Sequence[str], timeout: float | None = None, check: bool = True,
            stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        started = time.monotonic()
        attempt = 0
        integrated = False
        if argv and argv[0] == "jj":  # every jj call of qew's snapshots with a limit above what qew accepts as an attachment
            argv = [argv[0], "--config", f"snapshot.max-new-file-size={JJ_SNAPSHOT_LIMIT}", *argv[1:]]
            if "--ignore-working-copy" not in argv and fsmonitor.skip_for_snapshot(self.path):  # a watchman that does not answer stalls the snapshot 60 s
                argv = [argv[0], "--config", "fsmonitor.backend=none", *argv[1:]]
            if timeout is not None:
                timeout = max(timeout, jj_timeout_floor())
        while True:
            result = self._run_once(argv, timeout, stdin)
            if result.returncode == 0:
                break
            split = SPLIT_OPERATION.search(result.stderr or "")
            if split and argv[0] == "jj":
                if integrated:  # one integrate per call: a split that stays means something else is wrong, and the message names the repair
                    raise QewError(f"the jj operation log of {self.path} is split and integrating the working copy's operation did not heal it; "
                                   f"run `jj --ignore-working-copy op integrate {split.group(1)}` in it: {(result.stderr or '').strip()[:200]}", 3)
                self._run_once([argv[0], "--no-pager", "--ignore-working-copy", "op", "integrate", split.group(1)], timeout, None)
                integrated = True
                continue
            transient = bool(TRANSIENT_ERROR.search(result.stderr or ""))
            if not transient and not LOCK_ERROR.search(result.stderr or ""):
                break
            waited = time.monotonic() - started
            if transient:
                if waited >= TRANSIENT_RETRY_S:
                    break
                time.sleep(0.1 + random.uniform(0, 0.1))
                continue
            stale = stale_lock_error(result.stderr, waited)
            if stale is not None:
                raise stale
            if waited >= repo_lock_wait():
                raise held_lock_error(result.stderr, waited)
            time.sleep(min(0.5, 0.05 * 2 ** min(attempt, 4)) + random.uniform(0, 0.05))
            attempt += 1
        if check and result.returncode != 0:
            raise QewError(f"`{' '.join(argv[:4])}` failed: {(result.stderr or result.stdout).strip()[:300]}", 3)
        return result

    def _run_once(self, argv: Sequence[str], timeout: float | None, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        shown = [word for word in argv if not word.startswith("snapshot.max-new-file-size=") and word != "--config"]
        with trace.phase(f"run {' '.join(shown)[:100]}"):  # QEW_TRACE=1 names the slow jj or git call
            return self._spawn(argv, timeout, stdin)

    def _spawn(self, argv: Sequence[str], timeout: float | None, stdin: str | None) -> subprocess.CompletedProcess[str]:
        try:
            child = subprocess.Popen(
                list(argv), cwd=self.path, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except OSError as error:
            raise QewError(f"cannot run `{argv[0]}`: {error}", 3) from None
        try:
            out, err = child.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            child.terminate()  # git and jj release the ref locks they hold when asked to stop; a SIGKILL leaves them for good
            try:
                child.communicate(timeout=TERMINATE_GRACE_S)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
            raise CommandTimeout(argv, timeout) from None
        return subprocess.CompletedProcess(list(argv), child.returncode, out, err)

    def exclude_cache(self) -> None:
        """Keep `.qew/` (lock, log) out of the repository without committing anything."""
        exclude = self.path / ".git" / "info" / "exclude"
        if self.vcs is None or not exclude.parent.is_dir():
            return
        text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if ".qew/" not in text.split():
            exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".qew/\n", encoding="utf-8")

    # -- state
    def uncommitted(self, paths: Sequence[str]) -> list[str]:
        """Of these ledger-relative files, the ones missing from the committed tree (git HEAD, jj `@-`): on disk, never committed."""
        if self.vcs is None or not paths:
            return []
        if self.vcs == "git":
            if self.run(["git", "rev-parse", "--verify", "-q", "HEAD"], check=False).returncode != 0:
                return list(paths)
            listed = self.run(["git", "ls-tree", "-r", "--name-only", "HEAD", "--", *paths], check=False).stdout.splitlines()
        else:
            listed = self.run([*JJ_READ, "file", "list", "-r", "@-", *_jj_filesets(paths)], check=False).stdout.splitlines()
        committed = set(listed)
        return [path for path in paths if path not in committed]

    def dirty_owned(self) -> list[str]:
        """Changed or untracked paths inside qew's own directories."""
        if self.vcs == "git":
            out = self.run(["git", "status", "--porcelain", "-z", "--untracked-files=all", "--", *OWNED]).stdout
            return sorted(_porcelain_paths(out))
        if self.vcs == "jj":
            out = self.run(["jj", "--no-pager", "diff", "--summary"]).stdout
            return sorted({p for p in summary_paths(out) if p.split("/", 1)[0] in OWNED})
        return []

    def unpushed(self) -> int:
        """Commits on the branch the remote does not have (0 without a remote)."""
        if not self.has_remote():
            return 0
        if self.vcs == "git":
            ref = f"{self.remote}/{self.branch}"
            if self.run(["git", "rev-parse", "--verify", "-q", ref], check=False).returncode != 0:
                return int(self.run(["git", "rev-list", "--count", "HEAD"]).stdout.strip() or 0)
            return int(self.run(["git", "rev-list", "--count", f"{ref}..HEAD"]).stdout.strip() or 0)
        remote = f'remote_bookmarks(exact:"{self.branch}", exact:"{self.remote}")'
        return len(self._jj_ids(f'bookmarks(exact:"{self.branch}") ~ ::({remote})')) and len(
            self._jj_ids(f'::bookmarks(exact:"{self.branch}") ~ ::({remote}) ~ empty()'))

    def unpushed_subjects(self, limit: int = 20) -> list[str]:
        """The messages of the commits the remote does not have, newest first (at most `limit`); empty without a remote or git history."""
        if not self.has_remote():
            return []
        ref = f"{self.remote}/{self.branch}"
        known = self.run(["git", "rev-parse", "--verify", "-q", ref], check=False).returncode == 0
        listed = self.run(["git", "log", "--format=%s", f"--max-count={limit}", f"{ref}..{self.branch}" if known else self.branch], check=False)
        return listed.stdout.splitlines() if listed.returncode == 0 else []

    def tip(self) -> str:
        """The commit the checked-out ledger stands on ("" before its first commit)."""
        if self.vcs == "git":
            return self.run(["git", "rev-parse", "-q", "--verify", "HEAD"], check=False).stdout.strip()
        found = self._jj_ids("coalesce(@ ~ empty(), @-)")
        return found[0] if found else ""

    def count_between(self, old: str, new: str) -> int:
        """How many commits `new` has that `old` does not."""
        if not new or old == new:
            return 0
        if self.vcs == "git":
            return int(self.run(["git", "rev-list", "--count", f"{old}..{new}" if old else new]).stdout.strip() or 0)
        return len(self._jj_ids(f"{old}..{new}" if old else f"::{new}"))

    def changed_between(self, old: str, new: str) -> list[str]:
        """The ledger paths that differ between two tips, as the fetch brought them in."""
        if not old or not new or old == new:
            return []
        if self.vcs == "git":
            return self.run(["git", "diff", "--name-only", old, new]).stdout.splitlines()
        shown = self.run([*JJ_READ, "diff", "--summary", "--from", old, "--to", new]).stdout
        return summary_paths(shown)

    def has_remote(self) -> bool:
        if self.vcs is None:
            return False
        held = snapshot_reuse.held()  # inside a batch the remote does not change between rows: ask git once
        if held is not None and (self.path, "remote") in held:
            return bool(held[(self.path, "remote")][0])
        found = bool(self.run(["git", "remote"], check=False).stdout.strip())
        if held is not None:
            held[(self.path, "remote")] = (found, 0)
        return found

    # -- writing
    def commit(self, paths: Sequence[str], message: str, sweep: bool = True) -> None:
        if self.vcs == "git":
            # paths go to git on stdin: an import can touch more files than one command line can name
            names = "\0".join(paths) + "\0"
            from_stdin = ["--pathspec-from-file=-", "--pathspec-file-nul"]
            present = [path for path in paths if (self.path / path).exists()]  # a deleted or renamed-away path is committed by the commit below
            if present:
                self.run(["git", "add", "-A", *from_stdin], stdin="\0".join(present) + "\0")
            try:
                self.run(["git", "commit", "-q", "-m", message, *from_stdin], stdin=names)
            except QewError as error:
                if "nothing to commit" in str(error):
                    return  # a concurrent writer (the sync worker beside a foreground command) already committed exactly these paths
                self.run(["git", "reset", "-q", *from_stdin], stdin=names, check=False)
                raise
        elif self.vcs == "jj":
            self.run(["jj", "--no-pager", "commit", "-m", message, *_jj_filesets(paths)])  # the one command that snapshots the working copy
            self._advance_branch()
            if sweep:
                self._sweep_strays()

    def _advance_branch(self) -> None:
        """Point the branch at the commit just made (`@-`). When the branch is not an ancestor of it, the working copy sat beside
        the branch (an earlier write failed, or a merge moved the branch past it): moving the bookmark would be refused as sideways
        and every later write would pile onto a chain the branch never holds, so the two are merged first."""
        if self._jj_ids(f'bookmarks(exact:"{self.branch}") ~ ::@-'):
            self.run(["jj", "--no-pager", "new", self.branch, "@-", "-m", "qew: merge"])
            if self._jj_ids("conflicts()"):
                files = [line.split()[0] for line in self.run(["jj", "--no-pager", "resolve", "--list"], check=False).stdout.splitlines() if line.strip()]
                if not only_mirrors(files):
                    self.run(["jj", "--no-pager", "undo"], check=False)
                    raise LedgerConflict(self.branch, files, self.path, self.branch, "@-")
                self.run(["jj", "--no-pager", "resolve", "--tool", ":theirs"])
            self.run([*JJ_READ, "bookmark", "set", self.branch, "-r", "@"])
            self.run(["jj", "--no-pager", "new"])
        else:
            self.run([*JJ_READ, "bookmark", "set", self.branch, "-r", "@-"])

    def _sweep_strays(self) -> None:
        """Commit the qew-owned files that the commit's own snapshot picked up beyond the paths it named (a killed writer's, or a file
        jj had refused): they now sit in the working-copy commit, so no second scan is needed to find them."""
        shown = self.run([*JJ_READ, "diff", "--summary", "-r", "@"]).stdout
        paths = sorted(set(summary_paths(shown)))
        stray = [path for path in paths if path.split("/", 1)[0] in OWNED]
        if stray:
            self.commit(stray, f"qew: recover {len(stray)} files", sweep=False)

    # -- replication (best effort; the caller decides what a failure means)
    @trace.traced("ledger fetch")
    def fetch_remote(self, timeout: float) -> str:
        """Only the network half of `fetch_merge`: bring the remote's commits into the repository without touching the branch or the
        working copy, so a writer can do it before it takes the write lock. Returns `ok`, `no-remote` or `offline`."""
        if not self.has_remote():
            return "no-remote"
        try:
            with self._remote_refs():
                return self._fetch(timeout)
        except CommandTimeout as slow:
            self.last_failure = str(slow)
            return "offline"

    def _fetch(self, timeout: float) -> str:
        if self.vcs == "git":
            try:
                fetched = self.run(["git", "fetch", "-q", self.remote], timeout=timeout, check=False)
            except QewError:
                return "offline"
        else:
            fetched = self.run([*JJ_READ, "git", "fetch", "--remote", self.remote], timeout=timeout, check=False)
        if fetched.returncode != 0:
            self._remember_failure(fetched)
            return "offline"
        return "ok"

    @trace.traced("ledger fetch+merge")
    def fetch_merge(self, timeout: float, fetched: bool = False) -> str:
        """Bring remote commits in. Returns `ok`, `no-remote` or `offline`; a real conflict raises `LedgerConflict`. `fetched` says
        `fetch_remote` just succeeded, so only the local merge is left and no network call is made."""
        if not self.has_remote():
            return "no-remote"
        try:
            with nullcontext() if fetched else self._remote_refs():
                result = self._git_fetch_merge(timeout, fetched) if self.vcs == "git" else self._jj_fetch_merge(timeout, fetched)
        except CommandTimeout as slow:
            self.last_failure = str(slow)
            return "offline"
        except LedgerConflict as conflict:
            self._marker().parent.mkdir(exist_ok=True)
            self._marker().write_text(json.dumps({"remote": conflict.remote, "files": conflict.files,
                                                  "ours": conflict.ours, "theirs": conflict.theirs}), encoding="utf-8")
            raise
        if result == "ok":
            self._marker().unlink(missing_ok=True)
        return result

    # -- a merge conflict agents settle with `qew resolve ledger`
    def _marker(self) -> Path:
        return self.path / ".qew" / MERGE_MARKER

    def pending_conflict(self) -> MergeConflict | None:
        """The unresolved merge conflict recorded by the last failed fetch, or None (also when it was merged since)."""
        try:
            data = json.loads(self._marker().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            raise QewError(f"{self._marker()} is unreadable: {error}", 1) from None
        found = MergeConflict(data["remote"], tuple(data["files"]), data["ours"], data["theirs"])
        if self._contains(found.theirs):
            self._marker().unlink(missing_ok=True)
            return None
        return found

    def _contains(self, commit: str) -> bool:
        """Whether the checked-out ledger already has `commit` in its history."""
        if self.vcs == "git":
            return self.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], check=False).returncode == 0
        return bool(self._jj_ids(f"{commit} & ::@"))  # not the bookmark: a diverged bookmark lists the remote tip as a side

    def file_at(self, revision: str, relative: str) -> str | None:
        """The text of a ledger file at a commit, or None when that commit has no such file."""
        argv = (["git", "show", f"{revision}:{relative}"] if self.vcs == "git"
                else [*JJ_READ, "file", "show", "-r", revision, relative])
        shown = self.run(argv, check=False)
        return shown.stdout if shown.returncode == 0 else None

    def resolve_merge(self, take: str, timeout: float) -> Resolution:
        """Merge the remote now, settling every conflicted file by taking `ours` or `theirs` whole.

        Only ledger-owned files are ever settled; a conflict anywhere else aborts the merge untouched. The text of
        the side not kept is returned so the caller can record it (it also stays in the merge's other parent).
        """
        if take not in ("ours", "theirs"):
            raise QewError(f"a ledger merge is settled with ours or theirs, not {take}", 2)
        if not self.has_remote():
            raise QewError("no ledger merge conflict: the ledger has no remote", 2)
        if self.vcs == "git":
            return self._git_resolve(take, timeout)
        return self._jj_resolve(take, timeout)

    def _foreign(self, files: Sequence[str]) -> list[str]:
        return [f for f in files if f.split("/")[0] not in OWNED]

    def _refuse_unowned(self, foreign: Sequence[str]) -> QewError:
        return QewError(f"{', '.join(foreign)} is not a file qew owns; qew never settles it: resolve it by hand in {self.path}", 2)

    def _git_resolve(self, take: str, timeout: float) -> Resolution:
        remote = f"{self.remote}/{self.branch}"
        self.run(["git", "fetch", "-q", self.remote], timeout=timeout, check=False)
        self.run(["git", "merge", "-q", "-X", "no-renames", "--no-commit", "--no-ff", remote], check=False)
        files = self.run(["git", "diff", "--name-only", "--diff-filter=U"], check=False).stdout.split()
        if not files:
            self.run(["git", "merge", "--abort"], check=False)
            self._marker().unlink(missing_ok=True)
            raise QewError("no ledger merge conflict to resolve", 2)
        foreign = self._foreign(files)
        if foreign:
            self.run(["git", "merge", "--abort"], check=False)
            raise self._refuse_unowned(foreign)
        discarded: dict[str, str | None] = {}
        other_stage, kept_flag = (":3", "--ours") if take == "ours" else (":2", "--theirs")
        for relative in files:
            shown = self.run(["git", "show", f"{other_stage}:{relative}"], check=False)
            discarded[relative] = shown.stdout if shown.returncode == 0 else None
            checked = self.run(["git", "checkout", kept_flag, "--", relative], check=False)
            if checked.returncode == 0:
                self.run(["git", "add", "--", relative])
            else:  # the kept side deleted the file
                self.run(["git", "rm", "-q", "-f", "--", relative])
        self.run(["git", "commit", "-q", "--no-edit", "-m", f"qew: merge (conflict resolved: took {take}: {', '.join(files)})"])
        self._marker().unlink(missing_ok=True)
        return Resolution(take, discarded)

    def _jj_resolve(self, take: str, timeout: float) -> Resolution:
        self.run(["jj", "--no-pager", "git", "fetch", "--remote", self.remote], timeout=timeout, check=False)
        remote = self._jj_ids(f'remote_bookmarks(exact:"{self.branch}", exact:"{self.remote}")')
        sides = self._jj_ids(f'bookmarks(exact:"{self.branch}")')
        if not remote or not sides:
            raise QewError("no ledger merge conflict to resolve", 2)
        tip = remote[0]
        local = [x for x in sides if x != tip]
        if not local or self._jj_ids(f"{tip} & ::{local[0]}"):
            self._marker().unlink(missing_ok=True)
            raise QewError("no ledger merge conflict to resolve", 2)
        self.run(["jj", "--no-pager", "new", *local, tip, "-m", f"qew: merge (conflict resolved: took {take})"])
        files = [line.split()[0] for line in self.run(["jj", "--no-pager", "resolve", "--list"], check=False).stdout.splitlines() if line.strip()]
        if not files:
            self.run(["jj", "--no-pager", "undo"], check=False)
            self._marker().unlink(missing_ok=True)
            raise QewError("no ledger merge conflict to resolve", 2)
        foreign = self._foreign(files)
        if foreign:
            self.run(["jj", "--no-pager", "undo"], check=False)
            raise self._refuse_unowned(foreign)
        dropped = tip if take == "ours" else local[0]
        discarded = {relative: self.file_at(dropped, relative) for relative in files}
        self.run(["jj", "--no-pager", "resolve", "--tool", ":ours" if take == "ours" else ":theirs"])
        self.run(["jj", "--no-pager", "bookmark", "set", self.branch, "-r", "@"])
        self.run(["jj", "--no-pager", "new"])
        self._marker().unlink(missing_ok=True)
        return Resolution(take, discarded)

    def _git_fetch_merge(self, timeout: float, fetched: bool = False) -> str:
        if not fetched and self._fetch(timeout) == "offline":
            return "offline"
        remote = f"{self.remote}/{self.branch}"
        if self.run(["git", "rev-parse", "--verify", "-q", remote], check=False).returncode != 0:
            return "ok"
        self._refuse_foreign(self.run(["git", "show", f"{remote}:qew-ledger.toml"], check=False), remote)
        counts = self.run(["git", "rev-list", "--left-right", "--count", f"HEAD...{remote}"]).stdout.split()
        ahead, behind = int(counts[0]), int(counts[1])
        if behind == 0:
            return "ok"
        if ahead == 0:
            self.run(["git", "merge", "-q", "--ff-only", remote])
            return "ok"
        merged = self.run(["git", "merge", "-q", "-X", "no-renames", "--no-edit", "-m", "qew: merge", remote], check=False)
        if merged.returncode != 0:
            files = self.run(["git", "diff", "--name-only", "--diff-filter=U"], check=False).stdout.split()
            if only_mirrors(files):
                for relative in files:  # take the remote's copy; a path the remote deleted goes too
                    if self.run(["git", "checkout", "--theirs", "--", relative], check=False).returncode == 0:
                        self.run(["git", "add", "--", relative])
                    else:
                        self.run(["git", "rm", "-q", "-f", "--", relative])
                self.run(["git", "commit", "-q", "--no-edit", "-m", "qew: merge (mirror bookkeeping taken from the remote)"])
                return "ok"
            self.run(["git", "merge", "--abort"], check=False)
            ours = self.run(["git", "rev-parse", "HEAD"]).stdout.strip()
            theirs = self.run(["git", "rev-parse", remote]).stdout.strip()
            raise LedgerConflict(remote, files, self.path, ours, theirs)
        return "ok"

    def _refuse_foreign(self, remote_file: subprocess.CompletedProcess[str], remote: str) -> None:
        """A remote ledger with another identity (a fork or its origin) is never merged."""
        local = self.path / "qew-ledger.toml"
        if remote_file.returncode != 0 or not local.is_file():
            return
        ledger_lineage.refuse_foreign_merge(local.read_text(encoding="utf-8"), remote_file.stdout, remote)

    def _jj_ids(self, revset: str) -> list[str]:
        out = self.run([*JJ_READ, "log", "--no-graph", "-r", revset, "-T", 'commit_id ++ "\n"']).stdout
        return out.split()

    def _jj_fetch_merge(self, timeout: float, fetched: bool = False) -> str:
        if not fetched and self._fetch(timeout) == "offline":
            return "offline"
        remote = self._jj_ids(f'remote_bookmarks(exact:"{self.branch}", exact:"{self.remote}")')
        sides = self._jj_ids(f'bookmarks(exact:"{self.branch}")')
        if not remote or not sides:
            return "ok"
        tip = remote[0]
        self._refuse_foreign(self.run([*JJ_READ, "file", "show", "-r", tip, "qew-ledger.toml"], check=False), f"{self.branch}@{self.remote}")
        local = [x for x in sides if x != tip]  # a conflicted bookmark lists the remote tip as one side
        if not local:
            if len(sides) == 1:
                self._move_working_copy()
            return "ok"
        containing = [x for x in local if self._jj_ids(f"{tip} & ::{x}")]
        if containing:  # local already has everything the remote has
            if len(sides) > 1:
                self.run([*JJ_READ, "bookmark", "set", self.branch, "-r", containing[0]])
            return "ok"
        if all(self._jj_ids(f"{x} & ::{tip}") for x in local):  # remote is ahead: fast-forward
            self.run([*JJ_READ, "bookmark", "set", self.branch, "-r", tip])
            self._move_working_copy()
            return "ok"
        sides = local
        parents = list(dict.fromkeys([*sides, tip]))
        self.run(["jj", "--no-pager", "new", *parents, "-m", "qew: merge"])
        if self._jj_ids("conflicts()"):
            files = [line.split()[0] for line in self.run(["jj", "--no-pager", "resolve", "--list"], check=False).stdout.splitlines() if line.strip()]
            if only_mirrors(files):
                self.run(["jj", "--no-pager", "resolve", "--tool", ":theirs"])
            else:
                self.run(["jj", "--no-pager", "undo"], check=False)
                raise LedgerConflict(f"{self.branch}@{self.remote}", files, self.path, local[0], tip)
        self.run(["jj", "--no-pager", "bookmark", "set", self.branch, "-r", "@"])
        self.run(["jj", "--no-pager", "new"])
        return "ok"

    def _remote_refs(self) -> AbstractContextManager[None]:
        """Fetch and push both rewrite the selected remote refs; two of them at once in one checkout fail with 'Failed to update
        refs'. This innermost lock (held only for the one network operation, never while waiting for another lock) serializes
        them, whichever of the write lock, the push lock or neither the caller holds."""
        return filelock.hold(self.path / ".qew" / "remote.lock", verb="remote sync", wait_s=120.0, what="the ledger remote refs")

    def _remember_failure(self, result: subprocess.CompletedProcess[str]) -> None:
        lines = [line.strip() for line in (result.stderr or result.stdout or "").splitlines() if line.strip()]
        self.last_failure = (lines[-1] if lines else f"exit {result.returncode}")[:300]

    def _move_working_copy(self) -> None:
        """After the branch moved, re-seat an empty working copy on its tip (qew's own commits leave it empty)."""
        if self._jj_ids("@ & empty()") and self._jj_ids(f'bookmarks(exact:"{self.branch}") ~ ::@'):
            self.run(["jj", "--no-pager", "new", self.branch])

    @trace.traced("ledger push (strict)")
    def push_strict(self, timeout: float) -> str:
        """Push and say why it failed: `ok`, `rejected` (the remote moved: fetch and merge) or `offline`."""
        if self.push(timeout) == "ok":
            return "ok"
        return "offline" if self.fetch_merge(timeout) == "offline" else "rejected"

    @trace.traced("ledger push")
    def push(self, timeout: float) -> str:
        """Push the branch. Returns `ok`, `no-remote` or `offline`."""
        if not self.has_remote():
            return "no-remote"
        try:
            with self._remote_refs():
                if self.unpushed() == 0:
                    return "ok"  # a push that held the remote lock before this one carried every commit waiting: one push serves them all
                if self.vcs == "git":
                    pushed = self.run(["git", "push", "-q", self.remote, f"{self.branch}:{self.branch}"], timeout=timeout, check=False)
                else:
                    # An existing alternate bookmark is initially untracked; jj refuses to push over it.
                    if self.remote != "origin" and self._jj_ids(f'remote_bookmarks(exact:"{self.branch}", exact:"{self.remote}")'):
                        self.run([*JJ_READ, "bookmark", "track", self.branch, "--remote", self.remote])
                    # Empty checkpoints carry no ledger change to describe. Keep their history intact, but retain
                    # jj's description check if any unpublished content commit is undescribed.
                    undescribed_content = self._jj_ids(
                        f'(::bookmarks(exact:"{self.branch}") ~ ::remote_bookmarks()) & description(exact:"") ~ empty()')
                    description_args = [] if undescribed_content else ["--allow-empty-description"]
                    pushed = self.run([*JJ_READ, "git", "push", "--remote", self.remote, "--bookmark", self.branch, *description_args],
                                      timeout=timeout, check=False)
        except CommandTimeout as slow:
            self.last_failure = str(slow)  # the commit is local; the next write or `qew push` pushes it
            return "offline"
        if pushed.returncode != 0:
            self._remember_failure(pushed)
        return "ok" if pushed.returncode == 0 else "offline"
