"""`qew doctor [--fix]`: check the environment this ledger runs in and say what to change."""

import argparse

from qew import acceptance_advice, forge_calls, fsmonitor, ledger_config, ledger_layout, ledger_store
from qew.errors import QewError


def register(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    doctor = commands.add_parser("doctor", help="check the environment (watchman for a jj ledger); --fix applies what qew can")
    doctor.add_argument("--fix", action="store_true", help="enable watchman for this ledger's jj repository when it is installed (exit 4 when it is not)")


def run(arguments: argparse.Namespace) -> bool:
    if arguments.command != "doctor":
        return False
    config = ledger_config.load()
    if arguments.fix:
        fsmonitor.enable(config.ledger_path)
        ignored = fsmonitor.ignore_cache(config.ledger_path)  # `.qew/` is written on every read: watchman need not watch it
        if fsmonitor.state(config.ledger_path) is fsmonitor.State.ENABLED:
            try:
                crawled = fsmonitor.recrawls(config.ledger_path)
            except QewError:
                crawled = 0  # a watchman that does not answer is named by the report below; there is nothing to reset
            if crawled or ignored:  # a watch made before the config exists does not know it
                try:
                    fsmonitor.reset(config.ledger_path)
                except QewError as error:
                    print(f"warning: {error}; the watch was not reset")
                else:
                    print(f"reset the watchman watch of {config.ledger_path}; the next jj snapshot scans the tree once")
    found = fsmonitor.state(config.ledger_path)
    problem = fsmonitor.warning(config.ledger_path)
    stalled = found is fsmonitor.State.ENABLED and not fsmonitor.check(config.ledger_path)
    if stalled and arguments.fix and fsmonitor.restart(config.ledger_path):
        print("restarted watchman: it answers again; the next jj snapshot scans the tree once")
        stalled = False
    if stalled:
        print("warning: watchman is not observing this ledger's files (its sync timed out), so every jj snapshot waits a minute; "
              "qew snapshots without it meanwhile. Run `qew doctor --fix` to restart it")
    else:
        print(problem or f"ok: {found.value}" if found is not fsmonitor.State.NOT_JJ else "ok: git ledger, nothing to check")
    if found is fsmonitor.State.ENABLED and not stalled:
        try:
            count = fsmonitor.recrawls(config.ledger_path)
        except QewError as error:
            print(f"warning: {error}; jj snapshots of this ledger may be waiting on it")
        else:
            if count:
                print(f"warning: watchman has re-crawled this ledger's watch {count} times because the system dropped file events; "
                      "each crawl makes every jj snapshot wait, so a commit can take a minute. Run `qew doctor --fix`")
    totals, by_verb = forge_calls.calls_in_the_last_hour(config.ledger_path / ".qew")
    if totals:
        ranked = sorted(by_verb.items(), key=lambda row: -sum(row[1].values()))[:6]
        print("forge calls by qew in the last hour: " + ", ".join(f"{resource} {count}" for resource, count in sorted(totals.items()))
              + " (the token's budget is shared with everything else that uses it: other machines, agents' own gh calls)")
        print("  by verb: " + ", ".join(f"{verb} {sum(counts.values())}" for verb, counts in ranked))
    layout = ledger_layout.notice(ledger_config.ledger_schema(config.ledger_path))
    if layout:
        print(f"layout: {layout}")
    advice = acceptance_advice.notice(ledger_store.ledger_for(config).snapshot())
    if advice:
        print(f"acceptance: {advice}")
    return True
