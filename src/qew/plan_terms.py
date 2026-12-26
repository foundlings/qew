"""Acceptance proposals. Only explicit facts can supply a check, never prose in an item body."""

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
from typing import Literal, TypedDict

FIELDS = ("scope", "problem", "goal", "where", "done_when", "review_point", "exception")


class Check(TypedDict):
    check: str
    expect: str


class Finishable(TypedDict):
    scope: Literal["finishable"]
    intent: str
    where: str
    done_when: list[Check | str]


class Goal(TypedDict):
    scope: Literal["goal"]
    intent: str
    review_point: str


class ExceptionTerms(TypedDict):
    scope: Literal["exception"]
    reason: str


type Terms = Finishable | Goal | ExceptionTerms


@dataclass(frozen=True)
class Review:
    terms: Terms | None
    missing: list[str]
    next: str

    @property
    def revision(self) -> str | None:
        """Content identifier for a proposal. It confers no approval or claim."""
        if self.terms is None:
            return None
        return hashlib.sha256(json.dumps(self.terms, sort_keys=True).encode()).hexdigest()


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _checks(raw: object, missing: list[str]) -> list[Check | str]:
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    if not isinstance(raw, list) or not raw:
        missing.append("done_when")
        return []
    checks: list[Check | str] = []
    for index, pair in enumerate(raw, 1):
        name = f"done_when[{index}]"
        if not isinstance(pair, dict) or pair.keys() - {"check", "expect"}:
            missing.append(f"{name} (check and expect only)")
            continue
        check, expect = _text(pair.get("check")), _text(pair.get("expect"))
        if not check:
            missing.append(f"{name}.check")
        if not expect:
            missing.append(f"{name}.expect")
        if check and expect:
            checks.append({"check": check, "expect": expect})
    return checks


def review(spec: Mapping[str, object]) -> Review:
    """Normalize the proposal or explain all missing facts for its scope."""
    if "exception" in spec:
        if any(key in spec for key in FIELDS if key != "exception"):
            return Review(None, ["scope"], "Use exception alone or supply the work terms without an exception.")
        reason = _text(spec["exception"])
        if not reason:
            return Review(None, ["exception"], "Explain why this report needs capture before planning.")
        return Review({"scope": "exception", "reason": reason}, [], "Capture only. Define the work before claiming it.")
    scope = spec.get("scope")
    if scope not in ("goal", "finishable"):
        return Review(None, ["scope"], "Choose scope goal or finishable, or give an exception reason.")
    if "problem" in spec and "goal" in spec:
        return Review(None, ["intent"], "Give only one of problem or goal for the intent.")
    intent = _text(spec.get("problem", spec.get("goal")))
    missing = [] if intent else ["intent"]
    if scope == "goal":
        if "where" in spec or "done_when" in spec:
            return Review(None, ["scope"], "Move where and done_when to a finishable delivery.")
        point = _text(spec.get("review_point"))
        if not point:
            missing.append("review_point")
        if missing:
            return Review(None, missing, "Give a problem or goal and the next decision point.")
        return Review({"scope": "goal", "intent": intent, "review_point": point}, [],
                      "Plan a bounded delivery at the review point.")
    if "review_point" in spec:
        return Review(None, ["scope"], "Keep review_point on a goal.")
    where = _text(spec.get("where"))
    if not where:
        missing.append("where")
    checks = _checks(spec.get("done_when"), missing)
    if missing:
        return Review(None, missing, "Give a problem or goal, a fixed boundary and a check with its expected result.")
    return Review({"scope": "finishable", "intent": intent, "where": where, "done_when": checks}, [],
                  "Confirm the exclusions and test the checks against a plausible wrong result.")


def proposal(terms: Terms) -> dict[str, object]:
    """Portable facts only. Another ledger assigns its own event and check references."""
    if terms["scope"] == "exception":
        return {"exception": terms["reason"]}
    if terms["scope"] == "goal":
        return {"scope": "goal", "goal": terms["intent"], "review_point": terms["review_point"]}
    checks = terms["done_when"]
    return {"scope": "finishable", "problem": terms["intent"], "where": terms["where"],
            "done_when": checks[0] if len(checks) == 1 and isinstance(checks[0], str) else checks}


def stored(value: object, where: str) -> Terms:
    """Require the exact normalized structure on disk, including ordered, nonempty checks."""
    from qew.errors import QewError

    if isinstance(value, dict):
        scope = value.get("scope")
        spec: dict[str, object] = {"scope": scope, "goal": value.get("intent")}
        if scope == "goal":
            spec["review_point"] = value.get("review_point")
        elif scope == "exception":
            spec = {"exception": value.get("reason")}
        else:
            checks = value.get("done_when")
            if isinstance(checks, list) and len(checks) == 1 and isinstance(checks[0], str):
                checks = checks[0]
            spec.update(where=value.get("where"), done_when=checks)
        terms = review(spec).terms
        if terms is not None and terms == value:
            return terms
    raise QewError(f"{where}: invalid acceptance terms", 1)
