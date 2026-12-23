"""Deferred ledger uploads: a write that need not wait for the remote returns after its local commit.

With `[replication] deferred_push = true` the writes of `DEFERRED_VERBS` (a comment, evidence, a link: nothing the first push to land
decides, as it decides a claim) commit locally and leave `.qew/push-pending`. One upload then carries every commit waiting, within
`push_within_s` of the first: a detached uploader (`qew ledger push`) started by that write, or the next command of any kind once the
window has passed, so a process that ends right after its commit loses nothing. The upload takes the remote lock for the network
operation only, never the write lock. A claim, a completion and every other write still push before they return, and carry the
deferred commits along. A pending upload older than `push_warn_s` is named by every command, and `qew status` lists the commits.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from qew import filelock, ledger_store
from qew.errors import QewError
from qew.ledger_config import Config
from qew.ledger_repo import LedgerRepo

PENDING = "push-pending"
UPLOADER = "uploader.lock"
LAST_PUSH = "last-push"
AFTER_ENV = "QEW_UPLOAD_AFTER_S"  # set for a detached uploader: it waits until the first pending write is this old
DEFERRED_VERBS = frozenset({"comment", "evidence", "set", "block", "unblock", "pr-link", "pr-check", "assign", "unassign", "attach", "detach"})


def _cache(config: Config) -> Path:
    return config.ledger_path / ".qew"


def enabled(config: Config, verb: str | None) -> bool:
    rep = config.replication
    return bool(verb in DEFERRED_VERBS and rep.deferred_push and not rep.offline and rep.auto_push)


def pending(config: Config) -> dict[str, float] | None:
    """{since, last} (seconds, and the time of the newest deferred write) or None when nothing waits."""
    try:
        found = json.loads((_cache(config) / PENDING).read_text(encoding="utf-8"))
        return {"since": float(found["since"]), "last": float(found["last"])}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def mark(config: Config) -> None:
    """A deferred write was committed: keep the time of the first one waiting (the window) and note this one."""
    now = time.time()
    held = pending(config)
    _cache(config).mkdir(exist_ok=True)
    marker = _cache(config) / PENDING
    temporary = marker.with_name(f".{PENDING}.{os.getpid()}")
    temporary.write_text(json.dumps({"since": held["since"] if held else now, "last": now}), encoding="utf-8")
    os.replace(temporary, marker)


def settled(config: Config, seen: dict[str, float] | None) -> None:
    """A push carried every commit that existed before `seen` was read: forget the mark unless a deferred write came after."""
    if seen is not None and pending(config) == seen:
        (_cache(config) / PENDING).unlink(missing_ok=True)
        (_cache(config) / LAST_PUSH).touch()


def due(config: Config) -> bool:
    held = pending(config)
    return held is not None and time.time() - held["since"] >= config.replication.push_within_s


def _uploading(config: Config) -> bool:
    return filelock.is_held(_cache(config) / UPLOADER)


def defer(config: Config) -> None:
    """After a deferred write's commit: leave the mark and, unless one runs, start the detached uploader (never waits for it)."""
    mark(config)
    start(config)


def start(config: Config) -> None:
    rep = config.replication
    if not rep.background_sync or os.environ.get("QEW_BACKGROUND") or _uploading(config):
        return
    try:
        with open(_cache(config) / "upload.log", "ab") as handle:
            subprocess.Popen([sys.executable, "-m", "qew", "ledger", "push"], cwd=config.root, stdin=subprocess.DEVNULL, stdout=handle, stderr=handle,
                             start_new_session=True, env={**os.environ, "QEW_NO_FETCH": "1", AFTER_ENV: str(rep.push_within_s)})
    except OSError as error:
        print(f"qew: warning: could not start the ledger uploader ({error}); the next command uploads", file=sys.stderr)


def catch_up(config: Config) -> None:
    """Before a command reads or writes: upload what a finished process left once its window has passed."""
    if not due(config) or _uploading(config):
        return
    if config.replication.background_sync and not os.environ.get("QEW_BACKGROUND"):
        start(config)
    else:
        upload(config, wait=False)


def warn(config: Config) -> None:
    held = pending(config)
    if held is not None and time.time() - held["since"] > config.replication.push_warn_s:
        waiting = LedgerRepo(config.ledger_path, config.replication.branch).unpushed()
        print(f"qew: warning: {waiting} ledger commit{'' if waiting == 1 else 's'} not uploaded for {int((time.time() - held['since']) / 60)} min; "
              "other machines cannot see this work; `qew ledger push` uploads it (`qew status` names them)", file=sys.stderr)


def upload(config: Config, wait: bool) -> str:
    """Push every commit waiting (merging a remote that moved first) until no deferred write is left. `wait` holds until the window
    of the first one has passed, so writes made inside it go up together. Returns what happened, in a line."""
    from qew import replication

    repo = LedgerRepo(config.ledger_path, config.replication.branch)
    rep = config.replication
    try:
        with filelock.hold(_cache(config) / UPLOADER, verb="upload", who=replication._who(), wait_s=0, what="the ledger uploader"):
            while True:
                seen = pending(config)
                if seen is None:
                    return "nothing to upload"
                if wait and (left := seen["since"] + rep.push_within_s - time.time()) > 0:
                    time.sleep(left)
                    continue
                with ledger_store.sharing():
                    result = repo.push_strict(rep.timeout_s)
                    if result == "rejected":  # the merge brought the remote's commits in: push the merge
                        result = repo.push(rep.timeout_s)
                replication._note(config, "ok" if result in ("ok", "no-remote") else "offline", repo.last_failure)
                if result not in ("ok", "no-remote"):
                    return f"not uploaded: {repo.last_failure or 'the remote did not take the push'}; it is retried by the next command"
                settled(config, seen)
                wait = False
    except filelock.LockTimeout:
        return "another upload is running"
    except QewError:
        raise
