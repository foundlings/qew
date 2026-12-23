"""The items that hold pull request records: the hosts of the `-pr-` mirror files.

Listing every item's mirror directory to find them costs 20 s on 29,000 items of a busy disk. The hosts are kept in
`.qew/pr-hosts.json` with the ledger commit they were found at (the edge index's key, `ledger_head`): at the same commit they are
read back, at a later one the mirror files the commits added name the new hosts, and a host whose file is gone is harmless
(`load_mirrors` of it finds no record). A process that has written a mirror, an unknown commit, a ledger that does not commit or
`QEW_INDEX_STATS=1` lists the directories.
"""

import json
import os
from pathlib import Path

from qew import ledger_head, ledger_store
from qew.ledger_store import Ledger

FILE = "pr-hosts.json"


def hosts(ledger: Ledger) -> set[str]:
    store = ledger.path / ".qew"
    head = ledger_head.tip(ledger.path) if ledger.commits and store.is_dir() and ledger_store.MIRROR_EPOCH == 0 else ""
    if not head:
        return scan(ledger)
    stored_head, stored = _restore(store / FILE)
    if stored_head == head:
        return stored
    paths = ledger_head.changed(ledger.path, stored_head, head, ("mirrors",)) if stored_head else None
    found = scan(ledger) if paths is None else stored | {ledger.aliases().canonical(_host(path)) for path in paths if _is_record(path)}
    _persist(store / FILE, head, found)
    return found


def scan(ledger: Ledger) -> set[str]:
    found: set[str] = set()
    for directory in ledger.homes_in(ledger.mirrors_dir):
        with os.scandir(directory) as listing:
            if any("-pr-" in entry.name and entry.name.endswith(".json") for entry in listing):
                found.add(ledger.aliases().canonical(directory.name))
    return found


def _is_record(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return "-pr-" in name and name.endswith(".json")


def _host(path: str) -> str:
    return path.split("/")[-2]


def _restore(path: Path) -> tuple[str, set[str]]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        head, found = document["head"], document["hosts"]
        if isinstance(head, str) and isinstance(found, list):
            return head, {str(host) for host in found}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "", set()


def _persist(path: Path, head: str, found: set[str]) -> None:
    temporary = path.with_name(f".{FILE}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps({"head": head, "hosts": sorted(found)}, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)  # a read-only `.qew` keeps nothing: the next ask lists the directories
