"""Qew v1 command line."""

import argparse
import importlib
import json
import os
import sys
from pathlib import Path
from types import ModuleType
from collections.abc import Sequence

from qew import __version__, ledger_store, body_sections, ledger_fields, evidence_resolve, code_prose, editor, outcome, replication, cmd_draft, cmd_items, ledger_check, ledger_config, plan_apply, plan_file
from qew.command_modules import COMMAND_MODULE, CORE_COMMANDS
from qew.errors import NotFound, QewError
from qew.ledger_item import title_is_one_line


EPILOG = """Commands by workflow:
Read
  qew show        one item with derived edges and evidence
  qew list        items, filtered
  qew search      find approved work by words
  qew ready       ranked ready work: priority or dependency impact
  qew prime       bounded session context
  qew blocked     open work with unmet needs
  qew graph       relationships from roots, or the whole ledger
  qew progress    percent done from roots and selected relationships
  qew board       the offline kanban: seven status columns
  qew triage      review drafts and items missing fields
  qew plan        status: roll up an epic's children
  qew check       validate the ledger
  qew inbox       one person's waiting drafts and assigned work
  qew export      write items as Markdown files or JSON
Work
  qew create      file an item into the queue (a draft only with --draft)
  qew next-id     print the next free id (or ids) for an item kind
  qew set         change header fields
  qew comment     add a comment to an item
  qew item        attach | detach | extract | rename: files owned by an item; move an item to another id
  qew start       claim work
  qew release     give a claim up
  qew evidence    record the code changes that deliver an item
  qew complete    finish claimed work once the gate passes
  qew close       close work that will not be completed
  qew comment     discuss any item without changing it
  qew block       make an item wait for another
  qew unblock     stop an item waiting for another
  qew reopen      reopen completed or closed work (one item, or --manifest)
  qew batch       many start, evidence, complete, close, reopen, set and comment rows in one commit
  qew correct-author credit items to their human author, the tool kept as via
Drafts (only a human's quoted words release work)
  qew draft       list | approve | revert
Pull requests
  qew pr          open | check | ready | sync | merge
  qew land        complete the items of one or more merged pull requests
  qew branch      prune: delete merged branches no open pull request uses
Mirrors
  qew pull        fetch the ledger remote and merge it (no forge call)
  qew push        send pending ledger changes to the forge mirrors (the cheap pass)
  qew sync        reconcile with every mirror target; needs an option (--full, --item, --since, ...)
  qew mirror      add | remove | list mirror targets
  qew forge       migrate the primary forge to another target
  qew project     ensure the board on each target
  qew status      replication state: uncommitted, unpushed, pending per target, divergences
  qew import      read a forge project, or an exported Markdown tree, into the ledger
  qew restore     recreate a forge project from the ledger alone
  qew accept      apply a forge-side change the ledger had not made
  qew reject      keep the ledger value; the next push restores the forge
  qew conflicts   list every open sync conflict with both sides and how to settle it
  qew resolve     settle a sync conflict by taking one side, with a recorded reason
  qew repair-closes restore items a pull wrongly closed as not planned (the forge's first close decides)
  qew repair-evidence rebuild the missing evidence header of completed items from their events
  qew repair-landings list and land again merged pull requests whose closes items are still open
  qew unlock      remove a stale repository lock a crashed git left, with a human's quoted approval
  qew gc          collect the ledger's jj operation log now, holding the write lock a bounded time
Setup
  qew init        create the config and the ledger
  qew doctor      check the environment: watchman for a jj ledger (--fix enables it)
  qew ledger      fork the ledger into a new identity
  qew migrate-ids rewrite letter, counter and imported ids to base35-time ids (old ids stay as aliases)
  qew migrate-layout move an older ledger to the latest layout: each item file into its own directory
  qew hook        install | remove agent hooks; the events agents call

Exit codes: 0 ok, 1 invalid ledger or forge failure, 2 refusal or usage, 3 ownership conflict or environment,
4 indeterminate data (nothing written), 5 already yours, 6 claim cap reached.

Help for one command: qew COMMAND --help. Finishing work is `qew complete`, never a forge-side close."""

# Command modules that own their own subcommands. Each exposes
# `register(commands)` (add its subparsers) and `run(arguments) -> bool` (True when handled).
# A module that does not exist yet is skipped; any other import failure is loud.
_MODULES: tuple[str, ...] = ("cmd_read", "cmd_comment", "cmd_triage", "cmd_search", "cmd_prime", "cmd_hook", "cmd_sync", "cmd_project", "cmd_pr", "cmd_land", "cmd_status", "cmd_divergence", "cmd_forgeio", "cmd_inbox")
_MODULES += ("cmd_board",)
_MODULES += ("cmd_transfer",)
_MODULES += ("cmd_mirror", "cmd_ledger", "cmd_forge")
_MODULES += ("cmd_block", "cmd_plan", "cmd_claim", "cmd_finish", "cmd_batch", "cmd_doctor")
_MODULES += ("cmd_branch", "cmd_migrate", "cmd_conflicts", "cmd_unlock", "cmd_gc", "cmd_repair", "cmd_item_verbs", "cmd_next_id", "cmd_author", "cmd_pull", "cmd_push", "cmd_progress")


def top_level_commands() -> list[str]:
    """Names of the commands `qew --help` lists."""
    return sorted(CORE_COMMANDS | COMMAND_MODULE.keys())


def _wanted_modules(argv: Sequence[str] | None) -> tuple[str, ...]:
    """The command modules a run needs: the one that owns the named command, none for a command cli.py owns, and
    all of them for `--help`, no command, or one this table does not know (so the error lists every command)."""
    for token in sys.argv[1:] if argv is None else argv:
        if token in ("-h", "--help"):
            return _MODULES
        if token == "--version":
            return ()
        if token.startswith("-"):
            continue
        if token in CORE_COMMANDS:
            return ()
        module = COMMAND_MODULE.get(token)
        return (module,) if module else _MODULES
    return _MODULES


def _plugins(names: Sequence[str] = _MODULES) -> list[ModuleType]:
    found: list[ModuleType] = []
    for name in names:
        try:
            found.append(importlib.import_module(f"qew.{name}"))
        except ModuleNotFoundError as error:
            if error.name != f"qew.{name}":
                raise
    return found


def _parser(modules: Sequence[str] = _MODULES) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qew",
        description="Offline-first work ledger mirrored to forges.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"qew {__version__}", help="print the installed version and exit")
    parser.add_argument("--json", dest="json_first", action="store_true", help="machine-readable result, also accepted after a command")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="create .qew/config.toml and the ledger")
    init.add_argument("--ledger", help="path to the ledger checkout, relative to the repo root")

    create = commands.add_parser("create", help="file an item into the queue (Ready, or Backlog while it has unmet needs); a draft only with --draft")
    create.add_argument("--kind", choices=["epic", "issue", "task"], default="issue", help="item kind")
    create.add_argument("--title", help="short imperative title")
    create.add_argument("--parent", help="parent item")
    create.add_argument("--key", help="idempotency key (one word): a retry with the same key and content returns the first item")
    create.add_argument("--needs", nargs="*", default=[], help="items this one is blocked by")
    create.add_argument("--label", action="append", default=[], help="label, repeatable")
    create.add_argument("--field", action="append", default=[], metavar="NAME=VALUE", help="a field, repeatable (a repeated NAME holds several values)")
    create.add_argument("--priority", type=int, default=2, help="lower is sooner")
    create.add_argument("--body", help="Markdown body")
    create.add_argument("--body-file", help="read the body from a file, or - for stdin")
    create.add_argument("--edit", action="store_true", help="write the body in $VISUAL or $EDITOR")
    create.add_argument("--where", help="structured body: where the work happens")
    create.add_argument("--problem", help="structured body: the problem (not with --goal)")
    create.add_argument("--goal", help="structured body: the goal (not with --problem)")
    create.add_argument("--fix", help="structured body: the fix (not with --approach)")
    create.add_argument("--approach", help="structured body: the approach (not with --fix)")
    create.add_argument("--done-when", help="structured body: what done looks like")
    create.add_argument("--discovered-from", metavar="ITEM", help="the item this one was found while working on (not a dependency)")
    create.add_argument("--quote", help="a human's words, \"Name: 'their words'\"; releases the item")
    create.add_argument("--from-file", help="a plan: JSON Lines, one object or an array of items, or - for stdin")
    create.add_argument("--draft", action="store_true", help="file as a draft a human asked for, released only by `qew draft approve --quote` (refuses --quote and approved lines)")
    create.add_argument("--dry-run", action="store_true", help="validate and print the operations without writing")
    create.add_argument("--json", action="store_true", help="machine-readable output")
    create.add_argument("--as", dest="as_author", metavar="ACTOR", help="with --import: credit the entries' events to this author; the actor the file names (the tool) is kept as `via`")
    create.add_argument("--import", dest="import_events", action="store_true", help="with --from-file: keep each item's own events (imported history)")

    set_ = commands.add_parser("set", help="change an item's header fields")
    set_.add_argument("items", nargs="*", help="item ids or aliases (not with --manifest)")
    set_.add_argument("--manifest", metavar="FILE", help="instead of ITEM...: a JSON Lines file of {item, add_label, remove_label, priority, reason} rows, applied in one commit")
    set_.add_argument("--dry-run", action="store_true", help="with --manifest: say what would change and write nothing")
    set_.add_argument("--title", help="new title")
    set_.add_argument("--parent", help="new parent")
    set_.add_argument("--no-parent", action="store_true", help="remove the parent")
    set_.add_argument("--needs", nargs="*", help="replace the needs list")
    set_.add_argument("--tracks", help="ledger id of the tracking issue item (empty clears it)")
    set_.add_argument("--pr", help="ledger id of the pull request item (empty clears it)")
    set_.add_argument("--labels", nargs="*", help="replace the labels")
    set_.add_argument("--field", action="append", default=[], metavar="NAME=VALUE", help="set a field, repeatable (a repeated NAME holds several values; replaces that field)")
    set_.add_argument("--clear-field", action="append", default=[], metavar="NAME", help="remove a field, repeatable")
    set_.add_argument("--priority", type=int, help="new priority")
    set_.add_argument("--due", help="due date YYYY-MM-DD (an epic milestone's due date)")
    set_.add_argument("--body", help="replace the body")
    set_.add_argument("--body-file", help="replace the body from a file, or - for stdin")
    set_.add_argument("--kind", choices=["epic", "issue", "task"], help="new kind (children must still nest under it)")
    set_.add_argument("--add-label", action="append", default=[], help="add one label, repeatable")
    set_.add_argument("--remove-label", action="append", default=[], help="remove one label, repeatable")
    set_.add_argument("--reason", help="with --add-label gated (required then): what outside the repository the work waits on; kept as a comment")
    set_.add_argument("--json", action="store_true", help="machine-readable output")
    set_.add_argument("--edit", action="store_true", help="rewrite the body in $VISUAL or $EDITOR")
    set_.add_argument("--closed", action="store_true", help="allow editing completed or closed work (also with --manifest)")

    check = commands.add_parser("check", help="validate the ledger: schema, cycles, dangling needs, illegal state")
    check.add_argument("--json", action="store_true", help="machine-readable report: valid, cycles, contradictions, text_findings")
    check.add_argument("--stale-claims", action="store_true", help="instead of the validation: list claimed items with no open pull request, no commit citing them and no ledger activity in --hours")
    check.add_argument("--hours", type=float, default=24.0, help="with --stale-claims: the window of activity that keeps a claim off the list (default 24)")

    draft = commands.add_parser("draft", help="drafts and their release by a human")
    draft_commands = draft.add_subparsers(dest="draft_command", required=True)
    draft_list = draft_commands.add_parser("list", help="list drafts")
    draft_list.add_argument("--parent", help="only the direct draft children of this item")
    draft_list.add_argument("--json", action="store_true", help="machine-readable output")
    approve = draft_commands.add_parser("approve", help="release drafts with a human's quoted words")
    approve.add_argument("items", nargs="+", help="items to release")
    approve.add_argument("--tree", action="store_true", help="release every draft below the items too")
    approve.add_argument("--quote", required=True, help="a human's words, \"Name: 'their words'\"")
    approve.add_argument("--json", action="store_true", help="machine-readable output")
    revert = draft_commands.add_parser("revert", help="return approved, unclaimed work to draft")
    revert.add_argument("items", nargs="+", help="items to revert")
    revert.add_argument("--tree", action="store_true", help="return every approved, unclaimed item below the items too")
    revert.add_argument("--reason", required=True, help="why the release is withdrawn")
    revert.add_argument("--quote", required=True, help="a human's words, \"Name: 'their words'\"")
    revert.add_argument("--json", action="store_true", help="machine-readable output")
    for plugin in _plugins(modules):
        plugin.register(commands)
    from qew import remote_options

    remote_options.register(parser)
    return parser


def _plan(arguments: argparse.Namespace) -> plan_file.Plan:
    if arguments.key is not None and arguments.from_file:
        raise QewError("--key names one item; a plan file has its own `ref` per entry", 2)
    if arguments.from_file:
        return plan_file.parse(plan_file.read_bytes(arguments.from_file), os.path.basename(arguments.from_file))
    if not arguments.title:
        raise QewError("--title is required", 2)
    if not title_is_one_line(arguments.title):
        raise QewError("--title: title must be one line", 2)
    body = arguments.body
    structured = body_sections.compose(arguments)
    sources = [bool(arguments.body is not None), bool(arguments.body_file), arguments.edit, structured is not None]
    if sum(sources) > 1:
        raise QewError("use only one of --body, --body-file, --edit and the structured flags", 2)
    if arguments.body_file:
        body = sys.stdin.read() if arguments.body_file == "-" else editor.read_body_file(arguments.body_file)
    if arguments.edit:
        body = editor.edit_body()
    if structured is not None:
        body = structured
    return plan_file.single(
        {
            "kind": arguments.kind,
            "title": arguments.title,
            "parent": arguments.parent,
            "needs": arguments.needs,
            "labels": arguments.label,
            **({"fields": ledger_fields.parse_pairs(arguments.field)} if arguments.field else {}),
            "priority": arguments.priority,
            "body": body or "",
            **({"discovered_from": arguments.discovered_from} if arguments.discovered_from else {}),
        },
        arguments.key,
    )


def _read(path: str) -> str:
    if os.path.islink(path):
        raise QewError(f"{path} is a symlink; name the real file", 2)
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeError) as error:
        raise QewError(f"cannot read {path}: {error}", 2) from None


def _run(arguments: argparse.Namespace) -> None:
    command = arguments.command
    for plugin in _plugins(_wanted_modules([arguments.command])):
        if plugin.run(arguments):
            return
    if command == "init":
        print(cmd_items.init(arguments.ledger))
        return
    config = ledger_config.load()
    if command == "create":
        plan = _plan(arguments)
        code_prose.warn(str(entry.spec.get("body", "")) for entry in plan.entries)
        lines = plan_apply.apply(
            config, plan, arguments.quote, arguments.draft, arguments.import_events,
            mark=bool(arguments.from_file) or arguments.key is not None, as_json=arguments.json, dry_run=arguments.dry_run,
            as_author=arguments.as_author or "",
        )
        print("\n".join(lines))
    elif command == "set" and arguments.manifest:
        if arguments.items or any(getattr(arguments, key) is not None for key in ("title", "parent", "priority", "kind", "tracks", "pr", "due", "needs", "labels", "body", "body_file")) \
                or arguments.add_label or arguments.remove_label or arguments.field or arguments.clear_field or arguments.edit or arguments.no_parent or arguments.reason:
            raise QewError("--manifest replaces ITEM and the other options: give the manifest alone", 2)
        print(cmd_items.set_manifest(config, Path(arguments.manifest), arguments.dry_run, arguments.closed))
    elif command == "set":
        if not arguments.items:
            raise QewError("give ITEM..., or --manifest FILE", 2)
        if arguments.dry_run:
            raise QewError("--dry-run belongs to --manifest", 2)
        changes = {}
        if arguments.no_parent and arguments.parent is not None:
            raise QewError("--no-parent and --parent contradict each other", 2)
        if arguments.no_parent:
            changes["parent"] = ""
        for key in ("title", "parent", "priority", "kind", "tracks", "pr", "due"):
            value = getattr(arguments, key)
            if value is not None:
                changes[key] = str(value)
        for key in ("needs", "labels"):
            value = getattr(arguments, key)
            if value is not None:
                changes[key] = " ".join(value)
        sources = [arguments.body is not None, bool(arguments.body_file), arguments.edit]
        if sum(sources) > 1:
            raise QewError("use only one of --body, --body-file and --edit", 2)
        body = arguments.body
        if arguments.body_file:
            body = sys.stdin.read() if arguments.body_file == "-" else editor.read_body_file(arguments.body_file)
        if arguments.edit:
            body = editor.edit_body()
        code_prose.warn([body or ""])
        changed = cmd_items.set_fields(
            config, arguments.items, changes, body, arguments.closed, arguments.add_label, arguments.remove_label, arguments.reason,
            ledger_fields.parse_pairs(arguments.field), arguments.clear_field,
        )
        if arguments.json:
            print(json.dumps({"changed": [{"item": i, "key": k, "old": o, "new": n} for i, k, o, n in changed]}))
        else:
            print("\n".join(f"{i} {k}: {o} -> {n}" if k != "body" else f"{i} body changed" for i, k, o, n in changed)
                  or f"{' '.join(arguments.items)} unchanged")
    elif command == "check":
        ledger = cmd_items.ledger_for(config)
        if arguments.stale_claims:
            from qew import stale_claim_report

            rows = stale_claim_report.stale(config, ledger.snapshot(), arguments.hours)
            if arguments.json:
                print(json.dumps({"stale_claims": [row.__dict__ for row in rows], "hours": arguments.hours, "schema_version": 1}))
            else:
                print("\n".join([f"{len(rows)} claimed item(s) with no open pull request, citing commit or ledger activity in {arguments.hours:g} h",
                                  *(f"{row.item} {row.kind} {row.owner} idle {row.hours:g} h (last {row.last}): {row.title}" for row in rows)]))
            return
        if arguments.hours != 24.0:
            raise QewError("--hours goes with --stale-claims", 2)
        if arguments.json:
            report = ledger_check.analyse(ledger, resolve=evidence_resolve.resolver(config))
            print(json.dumps(report.as_json()))
            if report.problems:
                raise QewError(f"{len(report.problems)} problem(s)", 1)
            return
        problems, notes = ledger_check.check_report(ledger, resolve=evidence_resolve.resolver(config))
        if problems:
            print("\n".join(problems))
            raise QewError(f"{len(problems)} problem(s)", 1)
        print("\n".join([f"ok {len(ledger.item_ids())} items", *notes]))
    elif command == "draft":
        if arguments.draft_command == "list":
            cmd_draft.list_drafts(config, arguments.parent, arguments.json)
        elif arguments.draft_command == "approve":
            print("\n".join(cmd_draft.approve(config, arguments.items, arguments.tree, arguments.quote, arguments.json)))
        else:
            print("\n".join(cmd_draft.revert(config, arguments.items, arguments.tree, arguments.reason, arguments.quote, arguments.json)))


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser(_wanted_modules(argv)).parse_args(argv)
    arguments.json = outcome.wants_json(arguments)
    try:
        from qew import forge_calls, remote_options

        forge_calls.account(" ".join(part for part in (arguments.command, next((v for k, v in vars(arguments).items() if k.endswith("_command") and isinstance(v, str)), "")) if part))

        with remote_options.session(arguments), ledger_config.old_layout_allowed(arguments.command == "migrate-layout"), replication.session(arguments):
            try:
                with ledger_store.sharing():
                    _run(arguments)
            except NotFound:
                if not ledger_store.pulled_on_miss():  # another machine's work may not be here yet: fetch once, whatever the interval
                    raise
                with ledger_store.sharing():
                    _run(arguments)
    except QewError as error:
        print(f"qew: {error}", file=sys.stderr)
        return error.exit_code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
