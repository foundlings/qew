"""Post-tool completion hint after the agent ran `qew pr merge N`.

Read-only: it never completes or takes over anything. It speaks only when the
forge says the pull request is merged; any failure to find out is silence.
"""

from pathlib import Path
from collections.abc import Callable

from qew import forge_registry, hook_guard, ledger_config, pr_links, pr_record
from qew.cmd_items import ledger_for
from qew.cmd_sync import mirrors_with_boards
from qew.errors import QewError
from qew.forge import Forge, ForgeError
from qew.ledger_config import Config, Mirror
from qew.ledger_event import State
from qew.ledger_store import Ledger, actor

Build = Callable[[Mirror], Forge]


def reminder(command: str, cwd: Path | None, build: Build = forge_registry.build) -> str | None:
    requests = hook_guard.merge_targets(command)
    if not requests or ledger_config.find_root(cwd) is None:
        return None
    config = ledger_config.load(cwd)
    ledger = ledger_for(config)
    snapshot = ledger.snapshot()
    lines: list[str] = []
    for number, target in requests:
        try:
            record = pr_record.find(ledger, number, target)
        except (QewError, OSError):  # unknown, ambiguous or unreadable records give no advice
            continue
        if ledger.schema >= pr_links.LINKS_SCHEMA and record.closing is None:
            continue
        closing = record.items if record.closing is None else record.closing
        claims = [item for item in closing if item in snapshot.folds and snapshot.folds[item].state == State.CLAIMED]
        if not claims or not _merged(config, ledger, record.target, number, build):
            continue
        for item_id in claims:
            folded = snapshot.folds[item_id]
            if folded.owner != actor():
                lines.append(
                    f"qew: pr #{number} is merged; {item_id} is claimed by {folded.owner}, "
                    f"taking it over is `qew start {item_id} --take-over --reason TEXT`."
                )
            elif folded.evidence:
                lines.append(f"qew: pr #{number} is merged; {item_id}: evidence recorded; `qew complete {item_id}`, or `qew land {number}` for all.")
            else:
                lines.append(
                    f"qew: pr #{number} is merged; record `qew evidence {item_id}`, then `qew complete {item_id}` (or `qew land {number}`)."
                )
    return "\n".join(lines) or None


def _merged(config: Config, ledger: Ledger, slug: str, number: int, build: Build) -> bool:
    try:
        mirror = next(m for m in mirrors_with_boards(ledger, config) if ledger_config.mirror_slug(m) == slug)
        return build(mirror).read_pull_request(number).state == "merged"
    except (StopIteration, ForgeError, QewError, OSError):
        return False
