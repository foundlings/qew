"""Watchman for a jj ledger: jj stats every file of the working copy on each snapshot, and a ledger is one file per event.

With `fsmonitor.backend = "watchman"` jj asks watchman which files changed instead (a 171,000-file ledger snapshots in 0.4 s
instead of 2 s, and qew commits snapshot once per write). A git ledger has nothing to configure.
"""

from enum import Enum
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from qew.errors import QewError

INSTALL = "brew install watchman"
WATCHMAN_WAIT_S = 30.0
RECRAWLED = re.compile(r"Recrawled this watch (\d+) times?")
PROBE_WAIT_MS = 2000  # a healthy watchman syncs in milliseconds; jj itself would wait 60 s for one that does not
PROBE_TTL_S = 30.0  # a verdict is kept this long, so a fleet of writers probes once, not each
STAMP = "watchman-probe"
_VERDICTS: dict[Path, bool] = {}
_TOLD: set[Path] = set()


class State(Enum):
    NOT_JJ = "not a jj ledger"
    MISSING = "watchman is not installed"
    DISABLED = "watchman is installed but not enabled for this ledger"
    ENABLED = "watchman is enabled"


def _jj(ledger: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["jj", "--ignore-working-copy", "--no-pager", *arguments], cwd=ledger, capture_output=True, text=True, check=False)
    except OSError as error:
        raise QewError(f"cannot run jj: {error}", 3) from None


def state(ledger: Path) -> State:
    if not (ledger / ".jj").is_dir():
        return State.NOT_JJ
    configured = _jj(ledger, "config", "get", "fsmonitor.backend")
    if configured.returncode == 0 and configured.stdout.strip() == "watchman":
        return State.ENABLED
    return State.DISABLED if shutil.which("watchman") else State.MISSING


def warning(ledger: Path) -> str | None:
    """One line saying what to do, or None when the ledger needs nothing."""
    found = state(ledger)
    if found is State.MISSING:
        return f"warning: {found.value}; every commit of this jj ledger stats every file. Install it with `{INSTALL}`, then run `qew doctor --fix`"
    if found is State.DISABLED:
        return f"warning: {found.value}; run `qew doctor --fix`"
    return None


def enable(ledger: Path) -> None:
    """Turn watchman on for this ledger's repository only (never the user's global jj config)."""
    found = state(ledger)
    if found is State.MISSING:
        raise QewError(f"{found.value}: `{INSTALL}` first", 4)
    if found is State.NOT_JJ:
        raise QewError(f"{ledger} is not a jj ledger: nothing to enable", 2)
    if found is State.DISABLED:
        done = _jj(ledger, "config", "set", "--repo", "fsmonitor.backend", "watchman")
        if done.returncode != 0 or state(ledger) is not State.ENABLED:
            raise QewError(f"could not enable watchman in {ledger}: {done.stderr.strip()[:200]}", 4)



def ignore_cache(ledger: Path) -> bool:
    """Tell watchman to ignore `.qew/` (the caches qew writes on every read) in this ledger's `.watchmanconfig`, kept out of the repository
    through `.git/info/exclude`. True when the file changed; an existing config keeps its other settings and one that is not JSON is
    left alone. A watch made before the change needs `reset` to learn it."""
    config = ledger / ".watchmanconfig"
    try:
        document: object = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
    except (OSError, ValueError):
        return False
    if not isinstance(document, dict):
        return False
    ignored = document.get("ignore_dirs", [])
    if not isinstance(ignored, list) or ".qew" in ignored:
        return False
    config.write_text(json.dumps({**document, "ignore_dirs": [*ignored, ".qew"]}, indent=2) + "\n", encoding="utf-8")
    exclude = ledger / ".git" / "info" / "exclude"
    if exclude.parent.is_dir():
        text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if ".watchmanconfig" not in text.split():
            exclude.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".watchmanconfig\n", encoding="utf-8")
    return True


def _watchman(*arguments: str) -> dict[str, object]:
    try:
        done = subprocess.run(["watchman", *arguments], capture_output=True, text=True, timeout=WATCHMAN_WAIT_S, check=False)
    except subprocess.TimeoutExpired:
        raise QewError(f"watchman did not answer within {WATCHMAN_WAIT_S:.0f} s", 3) from None
    except OSError as error:
        raise QewError(f"cannot run watchman: {error}", 3) from None
    if done.returncode != 0:
        raise QewError(f"watchman did not answer: {done.stderr.strip()[:200] or 'exit ' + str(done.returncode)}", 3)
    try:
        value = json.loads(done.stdout)
    except ValueError:
        raise QewError(f"watchman answered something that is not JSON: {done.stdout.strip()[:200]}", 3) from None
    return value if isinstance(value, dict) else {}


def recrawls(ledger: Path) -> int:
    """How many times watchman re-crawled this ledger's watch since it was set up (0 when it never did). The system drops file
    events when its queue overflows; watchman then crawls the whole tree again and every query, so every jj snapshot, waits for it."""
    warning = _watchman("watch-project", str(ledger)).get("warning")
    found = RECRAWLED.search(warning) if isinstance(warning, str) else None
    return int(found.group(1)) if found else 0


def reset(ledger: Path) -> None:
    """Forget the watch and set it up again: the one thing that clears the recrawl count. The first jj snapshot afterwards scans the
    tree once."""
    _watchman("watch-del", str(ledger))
    _watchman("watch-project", str(ledger))


def _probe(ledger: Path) -> bool:
    """Does watchman answer a synced `clock` of this ledger's watch? A daemon that no longer observes its cookie files answers with an
    error after the sync timeout, and every jj snapshot would wait 60 s for that same answer."""
    request = json.dumps(["clock", str(ledger), {"sync_timeout": PROBE_WAIT_MS}])
    try:
        done = subprocess.run(["watchman", "-j", "--no-pretty"], input=request, capture_output=True, text=True,
                              timeout=PROBE_WAIT_MS / 1000 + 5, check=False)
        answer = json.loads(done.stdout)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return False
    return done.returncode == 0 and isinstance(answer, dict) and "error" not in answer


def responsive(ledger: Path) -> bool:
    """The probe's verdict, kept in `.qew/watchman-probe` for PROBE_TTL_S and in memory for this process."""
    if ledger in _VERDICTS:
        return _VERDICTS[ledger]
    stamp = ledger / ".qew" / STAMP
    try:
        if time.time() - stamp.stat().st_mtime < PROBE_TTL_S:
            _VERDICTS[ledger] = stamp.read_text(encoding="utf-8").strip() == "ok"
            return _VERDICTS[ledger]
    except OSError:
        pass
    _VERDICTS[ledger] = _probe(ledger)
    try:
        stamp.parent.mkdir(exist_ok=True)
        stamp.write_text("ok" if _VERDICTS[ledger] else "stalled", encoding="utf-8")
    except OSError:
        pass  # a read-only `.qew` keeps no verdict; each process probes
    return _VERDICTS[ledger]


def check(ledger: Path) -> bool:
    """A fresh probe (doctor asks now, not the kept verdict); the verdict is stored for the writers."""
    _VERDICTS.pop(ledger, None)
    (ledger / ".qew" / STAMP).unlink(missing_ok=True)
    return responsive(ledger)


def skip_for_snapshot(ledger: Path) -> bool:
    """True when jj should snapshot this ledger without watchman: it is enabled but does not answer. Says why once per process."""
    if state(ledger) is not State.ENABLED or responsive(ledger):
        return False
    if ledger not in _TOLD:
        _TOLD.add(ledger)
        print("qew: warning: watchman does not answer for this ledger (it no longer sees file changes), so jj snapshots without it this time; "
              "run `qew doctor --fix` to restart it", file=sys.stderr)
    return True


def restart(ledger: Path) -> bool:
    """Shut the watchman daemon down (it starts again on the next use) and report whether it now answers."""
    try:
        _watchman("shutdown-server")
    except QewError:
        return False  # a daemon that cannot be told to stop is named by the doctor's warning
    _VERDICTS.pop(ledger, None)
    (ledger / ".qew" / STAMP).unlink(missing_ok=True)
    return responsive(ledger)
