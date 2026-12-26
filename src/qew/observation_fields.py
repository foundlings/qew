"""Validate persisted result shapes independently of the ledger or VCS."""

from qew.errors import QewError
from qew.jsontypes import JsonObject


def validate(value: JsonObject, where: str) -> None:
    results = value.get("results")
    if not isinstance(value["revision"], str) or not isinstance(results, list) or not results:
        raise QewError(f"{where}: an observation needs a revision and results", 1)
    seen: set[int] = set()
    for result in results:
        if not isinstance(result, dict):
            raise QewError(f"{where}: expected a check result", 1)
        check = result.get("check")
        actual = result.get("actual")
        if (type(check) is not int or check < 1 or check in seen or result.get("outcome") not in ("pass", "fail")
                or not isinstance(actual, str) or not actual.strip()):
            raise QewError(f"{where}: invalid or repeated check result", 1)
        seen.add(check)
    if "proof" in value:
        if not isinstance(value["proof"], str) or not value["proof"].strip() or "evidence_ref" in value or "commits" in value:
            raise QewError(f"{where}: invalid manual proof reference", 1)
    else:
        ref, commits = value.get("evidence_ref"), value.get("commits")
        if (not isinstance(ref, str) or not ref.strip() or not isinstance(commits, list) or not commits
                or not all(isinstance(c, str) and c.strip() for c in commits)):
            raise QewError(f"{where}: an observation needs evidence and its resolved commits", 1)
