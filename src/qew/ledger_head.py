"""Which commit a ledger checkout stands on, and which ledger files changed between two commits: the key of the edge index.

A stat per item costs 0.25 ms on a loaded disk (25 s for 29,000 items); a commit id costs one file read (git) or one jj query that does
not snapshot the working copy. Every qew write commits, so a moved commit names exactly the files to read again. A change that was never
committed (a hand edit) is not seen until it is: `QEW_INDEX_STATS=1`, `qew check` and a write the item is part of read the files.
"""

import os
import subprocess
from pathlib import Path

from qew import ledger_aliases

TIMEOUT_S = 20.0


def tip(ledger: Path) -> str:
    """The commit the checkout stands on (git HEAD, jj the working copy when it holds changes, else its parent); "" when unknown."""
    if os.environ.get("QEW_INDEX_STATS") or ledger_aliases.writes():  # a process that has written holds uncommitted files: its commit says nothing about them
        return ""
    if (ledger / ".jj").is_dir():
        found = _run(["jj", "--ignore-working-copy", "--no-pager", "--color", "never", "-R", str(ledger), "log", "--no-graph", "-r",
                      "coalesce(@ ~ empty(), @-)", "-T", "commit_id"])
        return found.strip() if found is not None and len(found.strip()) == 40 else ""
    return _git_head(ledger / ".git")


def _git_head(git: Path) -> str:
    try:
        text = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not text.startswith("ref: "):
            return text if len(text) == 40 else ""
        ref = text[5:]
        try:
            return (git / ref).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines():
                if line.endswith(f" {ref}") and not line.startswith(("#", "^")):
                    return line.split(" ", 1)[0]
    except (OSError, UnicodeError):
        pass
    return ""


def tip_time_ns(ledger: Path, commit: str) -> int:
    """When `commit` was made, in nanoseconds; 0 when git cannot say."""
    found = _run(["git", "-C", str(ledger), "show", "-s", "--format=%ct", commit])
    try:
        return int(found.strip()) * 1_000_000_000 if found is not None else 0
    except ValueError:
        return 0


def changed(ledger: Path, old: str, new: str, directories: tuple[str, ...] = ("items", "events")) -> list[str] | None:
    """The ledger-relative paths under `directories` that differ between two commits; None when git cannot say (an unknown commit)."""
    found = _run(["git", "-C", str(ledger), "diff-tree", "-r", "--name-only", "--no-renames", "-z", old, new, "--", *directories])
    return None if found is None else [path for path in found.split("\0") if path]


def _run(argv: list[str]) -> str | None:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None
