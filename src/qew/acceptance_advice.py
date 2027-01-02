"""What to tell a ledger that has not adopted acceptance agreements, in prime, status and doctor.

A schema 8 or 9 ledger is told to migrate to advisory acceptance; a schema 10 ledger is told how many open items carry no
agreement. `acceptance_advice = "off"` in qew-ledger.toml is the owner's answer and silences both.
"""

from qew import ledger_config, plan_history
from qew.ledger_event import State
from qew.ledger_layout import SHARDED_SCHEMA
from qew.ledger_store import Snapshot

SINCE = "7.3.0"  # the first qew that reads a schema 10 ledger
SHOWN = 3


def unplanned(snapshot: Snapshot) -> list[str]:
    """Open items (approved or claimed) whose plan history holds no agreement; a conflicting plan is not one of them."""
    found = []
    for item_id, fold in snapshot.folds.items():
        if fold.state in (State.APPROVED, State.CLAIMED):
            current = plan_history.current(snapshot.events[item_id])
            if current.terms is None and not current.conflict:
                found.append(item_id)
    return sorted(found)


def notice(snapshot: Snapshot) -> str:
    """The advice for this ledger, or "" when it has nothing to adopt or its owner opted out."""
    ledger = snapshot.ledger
    if not ledger_config.acceptance_advice(ledger.path):
        return ""
    if SHARDED_SCHEMA <= ledger.schema < ledger_config.ACCEPTANCE_SCHEMA:
        return (f"this ledger has no acceptance agreements. Tell your user to run `qew migrate-layout --to 10 --acceptance advisory` "
                f"once every agent runs qew {SINCE} or newer; opt out with acceptance_advice = \"off\" in qew-ledger.toml.")
    if ledger.schema < ledger_config.ACCEPTANCE_SCHEMA:
        return ""
    missing = unplanned(snapshot)
    if not missing:
        return ""
    many = len(missing) != 1
    shown = " ".join(missing[:SHOWN]) + (f" +{len(missing) - SHOWN}" if len(missing) > SHOWN else "")
    return (f"{len(missing)} open item{'s' if many else ''} {'have' if many else 'has'} no acceptance agreement: "
            f"run `qew plan review ID` ({shown}); opt out with acceptance_advice = \"off\" in qew-ledger.toml.")
