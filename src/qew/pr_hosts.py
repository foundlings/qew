"""The items that hold pull request records: the hosts of the `-pr-` mirror files, and the numbers each holds.

Listing every item's mirror directory to find them costs 20 s on 29,000 items of a busy disk, and loading every host's mirrors to find
one pull request cost as much again. The hosts and the numbers in the names of their `<target>-pr-<N>.json` files are kept in
`.qew/pr-hosts.json` with the ledger commit they were found at (the edge index's key, `ledger_head`): at the same commit they are
read back, at a later one the mirror files the commits added name the new ones, and a host whose file is gone is harmless
(`load_mirrors` of it finds no record). A process that has written a mirror, an unknown commit, a ledger that does not commit or
`QEW_INDEX_STATS=1` lists the directories.
"""

import json
import os
import re
from pathlib import Path

from qew import ledger_head, ledger_store
from qew.ledger_store import Ledger

FILE = "pr-hosts.json"
ANY = -1  # a `-pr-` file whose name carries no number: its host answers every number
_NUMBER = re.compile(r"-pr-(\d+)\.json$")

type Index = dict[str, set[int]]


def hosts(ledger: Ledger) -> set[str]:
    return set(_index(ledger))


def hosts_of(ledger: Ledger, number: int) -> set[str]:
    """The hosts that may hold pull request `number` (a superset: the record's own number is checked by the reader)."""
    return {host for host, numbers in _index(ledger).items() if number in numbers or ANY in numbers}


def _index(ledger: Ledger) -> Index:
    store = ledger.path / ".qew"
    head = ledger_head.tip(ledger.path) if ledger.commits and store.is_dir() and ledger_store.MIRROR_EPOCH == 0 else ""
    if not head:
        return scan(ledger)
    stored_head, stored = _restore(store / FILE)
    if stored_head == head:
        return stored
    paths = ledger_head.changed(ledger.path, stored_head, head, ("mirrors",)) if stored_head else None
    if paths is None:
        found = scan(ledger)
    else:
        found = stored
        for path in paths:
            if _is_record(path):
                found.setdefault(ledger.aliases().canonical(_host(path)), set()).add(_number(path))
    _persist(store / FILE, head, found)
    return found


def scan(ledger: Ledger) -> Index:
    found: Index = {}
    for directory in ledger.homes_in(ledger.mirrors_dir):
        with os.scandir(directory) as listing:
            numbers = {_number(entry.name) for entry in listing if _is_record(entry.name)}
        if numbers:
            found.setdefault(ledger.aliases().canonical(directory.name), set()).update(numbers)
    return found


def _is_record(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return "-pr-" in name and name.endswith(".json")


def _number(path: str) -> int:
    found = _NUMBER.search(path.rsplit("/", 1)[-1])
    return int(found.group(1)) if found else ANY


def _host(path: str) -> str:
    return path.split("/")[-2]


def _restore(path: Path) -> tuple[str, Index]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        head, found = document["head"], document["hosts"]
        if isinstance(head, str) and isinstance(found, dict):
            return head, {str(host): {int(n) for n in numbers} for host, numbers in found.items()}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "", {}


def _persist(path: Path, head: str, found: Index) -> None:
    temporary = path.with_name(f".{FILE}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps({"head": head, "hosts": {host: sorted(numbers) for host, numbers in sorted(found.items())}}, separators=(",", ":")),
                             encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        temporary.unlink(missing_ok=True)  # a read-only `.qew` keeps nothing: the next ask lists the directories
