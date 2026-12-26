"""Shared intake for create, dry run and read-only review."""

import argparse
import os
import sys

from qew import body_sections, editor, ledger_fields, plan_file, plan_terms
from qew.errors import QewError
from qew.ledger_item import title_is_one_line


def term_flags(single: argparse._ActionsContainer) -> None:
    single.add_argument("--where", help="where the work happens")
    single.add_argument("--problem", help="the problem (not with --goal)")
    single.add_argument("--goal", help="the goal (not with --problem)")
    single.add_argument("--done-when", help="what done looks like")
    single.add_argument("--scope", choices=("goal", "finishable"), help="a direction or a bounded delivery")
    single.add_argument("--review-point", help="when to revisit a goal and decide what to do next")
    single.add_argument("--exception", metavar="REASON", help="why this report needs capture before planning")


def facts(arguments: argparse.Namespace) -> dict[str, object]:
    return {key: getattr(arguments, key) for key in plan_terms.FIELDS if getattr(arguments, key) is not None}


def register(parser: argparse.ArgumentParser, *, review: bool = False) -> None:
    parser.add_argument("--from-file", help="a plan: JSON Lines, one object or an array of items, or - for stdin")
    single = parser.add_argument_group("one proposed item")
    single.add_argument("--kind", choices=["epic", "issue", "task"], help="item kind")
    single.add_argument("--title", help="short imperative title")
    single.add_argument("--parent", help="parent item")
    single.add_argument("--needs", nargs="*", help="items this one is blocked by")
    single.add_argument("--label", action="append", help="label, repeatable")
    single.add_argument("--field", action="append", metavar="NAME=VALUE", help="a field, repeatable (a repeated NAME holds several values)")
    single.add_argument("--priority", type=int, help="lower is sooner")
    single.add_argument("--body", help="Markdown body")
    single.add_argument("--discovered-from", metavar="ITEM", help="the item this one was found while working on (not a dependency)")
    term_flags(single)
    if not review:
        single.add_argument("--key", help="idempotency key (one word): a retry with the same key and content returns the first item")
        single.add_argument("--body-file", help="read the body from a file, or - for stdin")
        single.add_argument("--edit", action="store_true", default=None, help="write the body in $VISUAL or $EDITOR")
        single.add_argument("--fix", help="structured body: the fix (not with --approach)")
        single.add_argument("--approach", help="structured body: the approach (not with --fix)")
    # Preserve explicit defaults such as --priority 2, --kind issue and an empty --needs.
    parser.set_defaults(single_flags={a.dest: a.option_strings[0] for a in single._group_actions})


def check_source(arguments: argparse.Namespace) -> None:
    """Refuse ambiguous inputs before any read, editor, lock or replication."""
    item = getattr(arguments, "item", None)
    if item is not None and arguments.from_file is not None:
        raise QewError("give ITEM or --from-file, not both", 2)
    if item is not None or arguments.from_file is not None:
        source = "ITEM" if item is not None else "--from-file"
        for name, flag in arguments.single_flags.items():
            if getattr(arguments, name) is not None:
                raise QewError(f"{source} cannot be combined with {flag}, which describes one proposed item", 2)


def _body(arguments: argparse.Namespace, explicit: bool) -> str:
    body = arguments.body
    sections = argparse.Namespace(fix=arguments.fix, approach=arguments.approach) if explicit else arguments
    structured = body_sections.compose(sections)
    sources = [arguments.body is not None, bool(arguments.body_file), bool(arguments.edit), structured is not None]
    if sum(sources) > 1:
        raise QewError("use only one of --body, --body-file, --edit and the structured flags", 2)
    if arguments.body_file:
        body = sys.stdin.read() if arguments.body_file == "-" else editor.read_body_file(arguments.body_file)
    if arguments.edit:
        body = editor.edit_body()
    if structured is not None:
        body = structured
    return body or ""


def read(arguments: argparse.Namespace, *, review: bool = False) -> plan_file.Plan:
    if arguments.from_file is not None:
        path = arguments.from_file
        return plan_file.parse(plan_file.read_bytes(path), os.path.basename(path))
    if not arguments.title:
        raise QewError("--title is required", 2)
    if not title_is_one_line(arguments.title):
        raise QewError("--title: title must be one line", 2)
    # Without an explicit scope, keep the legacy structured body and its exact --key digest.
    explicit = review or any(getattr(arguments, key) is not None for key in ("scope", "review_point", "exception"))
    return plan_file.single(
        {
            "kind": arguments.kind or "issue",
            "title": arguments.title,
            "parent": arguments.parent,
            "needs": arguments.needs or [],
            "labels": arguments.label or [],
            **({"fields": ledger_fields.parse_pairs(arguments.field)} if arguments.field else {}),
            "priority": 2 if arguments.priority is None else arguments.priority,
            "body": (arguments.body or "") if review else _body(arguments, explicit),
            **({"discovered_from": arguments.discovered_from} if arguments.discovered_from else {}),
            **(facts(arguments) if explicit else {}),
        },
        getattr(arguments, "key", None),
    )
