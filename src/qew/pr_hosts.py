"""The items that hold pull request records: the hosts of the `-pr-` mirror files."""

import os

from qew.ledger_store import Ledger


def hosts(ledger: Ledger) -> set[str]:
    return scan(ledger)


def scan(ledger: Ledger) -> set[str]:
    found: set[str] = set()
    for directory in ledger.homes_in(ledger.mirrors_dir):
        with os.scandir(directory) as listing:
            if any("-pr-" in entry.name and entry.name.endswith(".json") for entry in listing):
                found.add(ledger.aliases().canonical(directory.name))
    return found
