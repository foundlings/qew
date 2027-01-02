<p align="center">
  <img src="assets/qew-icon.png" alt="Qew mascot: a silver-haired catgirl with a :3 expression holding a cigarette" width="160" />
</p>

# Qew

Offline-first, file-based work ledger with dependency-aware readiness, mirrored to GitHub, Forgejo/Gitea and GitLab
(any number of repositories across these forges at once). The ledger is the source of truth; forges are views. A forge
being down never blocks reading, planning or finishing work.

- Items, dependencies, state and evidence are plain files in a ledger repository (any git or jj repo).
  Every write adds a file or edits one item's own file, so concurrent branches merge cleanly.
- Readiness, blocked work and the dependency graph are derived from files: no network, no tokens spent.
- Waiting on a human: `qew set ITEM --add-label needs:approval` puts an epic, plan or issue in the Needs approval column (out of `qew ready`, outranking claim and review); `qew set ITEM --remove-label needs:approval` is the acceptance that returns it.
- `qew complete` is gated: claimed, children done, and evidence whose changes are ancestors of the target branch. `qew repair-evidence` rebuilds a missing evidence header from the events. `qew repair-mirrors` lists the mirrors and baselines that belong to no item, and `--remove --reason TEXT` removes them. Strict evidence is the default: a completed item shows its proof in its header (`evidence: ids`, or a typed `evidence_absent`; `qew complete --absent KIND --reason TEXT`). `qew complete --manifest FILE --quote Q` is the audited bulk exception: many approved items in one commit on a human's quoted words.
- `qew evidence ITEM --retract CHANGE --reason TEXT` appends an auditable retraction for currently cited proof on open work; `qew show` retains the retraction history.
- Only a human's quoted words release a draft to approved work.
- Items carry named fields beside labels (`qew create --field phase=12`, `qew set --field`, `qew list --field`, `set --manifest` rows); a mirror's `project_fields` shows them as board fields (`field:NAME`), and `qew sync --prune-labels` deletes the labels qew retired. Schema 5 (`qew migrate-layout`).
- Replication: every write commits to the ledger, pushes it and syncs the forges in a background worker; checkouts on
  several machines converge, and a forge can be the single authority for who owns what.
- `qew sync` mirrors issues, labels (coloured; priorities `P0`..`P4`, plain `epic`/`task`, `author:NAME`), dependencies, pull requests and project boards to each forge, and pulls forge-side
  edits back (only what changed since the last pull, deletions included); a state change made on a forge is a
  divergence a human settles with `qew accept` / `qew reject`.
- Claude, Codex, Cursor and opencode hooks prime sessions and refuse forge-side bypasses.

## Install

Python 3.15+ (macOS: `brew install python@3.15`) and nothing else at runtime: no third-party packages (the type checker is a developer tool). A jj ledger also wants `watchman` (`brew install watchman`; `qew doctor --fix` enables it and restarts one that stopped seeing file changes): without it every commit stats every file; a watchman that does not answer is skipped for the snapshot, never waited on. On Linux and macOS `sh scripts/install.sh` installs `qew` into `~/.local/bin`
(details: `docs/specs/installation.md`).

## Quickstart

```
qew init --ledger ../myproject-ledger         # .qew/config.toml + qew-ledger.toml
qew create --kind issue --title "Parse headers"            # a draft
qew draft approve ID --quote "Alex: 'yes, build the header parser first'"
qew ready                                      # approved, unclaimed, unblocked
qew start ID
qew evidence ID                                # cites the current commit / jj change; it must resolve here
qew complete ID                                # refused until the gate passes
qew check                                      # validate the ledger
```

## Ledger

```
qew-ledger.toml                 name, schema_version, id_mode
items/<ID>/item.md              fixed header ended by `---`, then a Markdown body
events/<ID>/<EVENT-ID>.json     append-only facts; state is their fold
mirrors/<ID>/<target>.json      one file per (item, mirror target)
boards/<target>.json            board recorded by `qew project ensure`
views/<name>.json               named offline board (`qew board create`)
```

Header keys: `id kind title parent needs tracks pr labels fields owner priority created aliases` (`tracks` and `pr` are optional
ledger ids of the tracking issue or pull request item, never forge numbers or URLs; `aliases` lists the ids the item had
before `qew migrate-ids`, and `qew show OLD` still resolves them). Kinds: epic, issue, task. States:
draft, approved, claimed, completed, closed. IDs come from `id_mode` per kind (defaults: epics `letters`, issues and tasks `base35-time`, 9 chars):
`letters` (A, B .. Z, AA .. ZZ, AAA, in strict order; `qew next-id` prints the next free ids) or `counter`; imports keep their IDs. `qew migrate-layout [--dry-run]` moves an older ledger straight to the latest layout (each item in its own directory, items and events sharded by the last two characters of the id since schema 8) in one commit; `qew prime`, `qew status` and `qew doctor` tell you while a ledger still needs it; `qew migrate-ids --to base35-time [--dry-run]` rewrites every
id that is not a base35-time id (and every reference to it) in one commit, keeping the old id as an alias. Details: `docs/specs/ledger.md`.

## Replication and authority

Ledger commands run in a write session: lock, fetch and merge the ledger remote, write, commit
(`qew: <verb> <ID> by <actor>`), push, then a detached worker syncs the forges. `QEW_OFFLINE=1` skips every network
step; the work is pushed and mirrored the next time you are online. `QEW_NO_CACHE=1` bypasses the local snapshot cache (`.qew/snapshot.db`, a rebuildable SQLite copy of the ledger's file text, validated by stat). `QEW_TRACE=1` prints every phase, every jj or git call of the ledger repository and every forge call with its wall time on stderr. `[replication]` in `.qew/config.toml`
(`auto_commit`, `auto_push`, `auto_forge_sync`, `background_sync`, `fetch_interval_s`, `deferred_push` (off by default: a comment, evidence or link returns after its local commit and goes up with the other writes within `push_within_s`; a claim or completion still waits for the push), `branch`, ...) tunes it;
`qew status` shows the authority, ledger and per-target state and any open divergences.
Remote selection: every command accepts optional `--remote NAME` (code repository) and
`--ledger-remote NAME` (ledger repository), before or after the subcommand. Both default to
`origin`; `QEW_REMOTE` and `QEW_LEDGER_REMOTE` provide process defaults, overridden by the flags.
For example, `qew pull --ledger-remote origin2` fetches and merges the ledger through `origin2`;
`qew pr union 12 13 --remote origin2 --ledger-remote origin2` uses alternate remotes in both checkouts.
Add alternate remotes with Git or jj first. Selection keeps URLs and Git upstream configuration;
jj tracks the selected ledger bookmark before pushing. It uses only the selected remote, regardless
of protocol. Choose a remote for the same repository; ledger identity and merge-conflict checks still apply. Forge API calls
and explicitly configured mirror clone URLs retain their own targets. Sync workers inherit selection.

Empty undescribed jj checkpoints do not block ledger pushes; undescribed commits containing changes still refuse.

- **Primary forge.** `[authority] primary = "<target slug>"` makes that forge arbitrate claims, so two checkouts or agents
  never both own an item; `primary = "none"` (default) lets the ledger remote arbitrate. Every other mirror is read-only.
  Before the first mirror, the holder can cancel an uncontested `qew start ITEM --offline` reservation with
  `qew release ITEM --reason TEXT` locally. Reservations on a mirrored parent still go through the primary.
- **Mirror mode.** `mode = "repository"` (default) makes qew the tracker's owner; `"overlay"` shares a tracker with other
  tools and marks qew's issues with `qew:managed`.
- **Moving and copying.** `qew forge migrate --to TARGET` verifies a new forge and makes it primary; `qew ledger fork`
  creates an independent ledger under a new identity; `qew import` and `qew restore` rebuild a ledger from a forge and a
  forge from a ledger.
- **Boards.** `qew project ensure` builds the Status/Priority board and its eight views on the forge; `qew board` renders
  the same kanban offline.
- **Fields.** An item carries named values beside its labels: `qew create --field phase=12 --field plan=a --field plan=b`,
  `qew set ITEM --field wp=WP-7 | --clear-field wp`, `qew list --field phase=12`, `qew set --manifest` rows
  (`{"item": ID, "fields": {"phase": "12"}, "remove_label": "phase:12"}`) and plan-file entries (`"fields": {...}`).
  A mirror shows them on the board: `project_fields = { Phase = "field:phase" }`; `qew project ensure` creates the
  missing text fields. Fields are never labels. `qew sync --prune-labels` deletes the labels qew retired (a converted prefix such as `phase:12`, its own `author:old`), never a label that is merely unused.
- **Identity.** The actor comes from `QEW_ACTOR`, else the git or jj `user.name`; never the operating-system login.

Contracts: `docs/specs/ledger.md` and `docs/specs/forges.md`.

## Mirrors

`.qew/config.toml` in the code repo:

```
[ledger]
path = "../myproject-ledger"

[code]
target = "main"                 # branch (or its @origin) evidence must be an ancestor of

[[mirror]]
forge = "github"                # github | forgejo (or gitea) | gitlab
repo = "https://github.com/acme/widgets"
project = 7                     # board where the forge has them
mode = "repository"             # default: qew owns the tracker. "overlay" = shared tracker: issues get qew:managed, views filter on it
select = "label:area:erp"       # optional: label:X kind:X state:X priority:N; spaces = and, commas = or
```

Tokens come from `GITHUB_TOKEN`, `FORGEJO_TOKEN`/`GITEA_TOKEN`, `GITLAB_TOKEN` or the mirror's `token_env`.
The forge assignee is the human, whichever agent acts: `[forge] login = "887"` makes every claim assign the mirrored issue, and every `qew pr open` the pull request, to that login (`[forge.logins] elf3 = "alice"` gives one actor its own, a mirror's `assignees = { actor = "login" }` wins over both); agent actors stay in the ledger as claimants. `QEW_FORGE_LOGIN` overrides the pull request login for one command.
`api = "URL"` overrides the API root for self-hosted installs; `timeout = SECONDS` bounds every request (default 30).
Repo and API URLs must be http(s) without credentials, query or fragment, and `repo` names `owner/repo`. `qew push` sends only the pending items and `qew sync --dry-run` shows the plan; `qew sync` refuses to write more than `[replication] sync_limit` (default 300) items at once unless `--all` or a scope (`--tree`, `--since`, `--author`, `--owner`, `--limit`) says so: items without a committed baseline (a ledger last synced by a qew older than 6.31) show as `baseline` lines and `unbaselined=N` in `qew status`, never as pending writes: the first sync records them from the forge; it reads the forge listing (never writes), so it also shows a wiped or recreated repository's issues as `create` lines. A pull that finds none of two or more mirrored issues on a complete listing treats the repository as recreated: it forgets those mirrors, recreates the issues in the same sync (`recreated=N`), and records no divergences; a missing-issue divergence clears once the issue is back.
`sub_issues = false` turns off showing the ledger parent as the forge's sub-issue relation (default on; each call counts against the create pacing). `ledger_web_url` (default: the ledger checkout's `origin`) is the ledger repository's web address; an issue lists an item's attachments in its generated footer with links to the stored files there (never the bytes), or plain names when no address is known. `git_url` / `ledger_git_url` name the clone URLs `qew sync` pushes the code repo and the ledger repo to (git remote
`qew-<slug>`); `read_only = true` makes a target one-way.

## Review a proposal

```sh
qew plan review --title "Inventory adapters" --scope finishable --goal "Locate conversions" \
  --where "Adapters A and B at R, excluding tests" --done-when "Repeat the census on R and match the sorted symbol list"
```

For a broader direction use `--scope goal` with intent and a `--review-point`. Use `--exception REASON` alone
to explain why a report must be captured before planning. Review reads local data only. Try `qew plan review ITEM`
or `qew plan review --from-file plan.json --json` to see missing facts and next actions. A proposal stays
unfiled. Review and create both refuse single-item flags alongside `--from-file`.

`qew init` starts a new ledger on schema 10 with `acceptance = "advisory"`. To move an existing ledger, upgrade every writer first. Run `qew migrate-layout --to 10 --acceptance advisory` for warnings or
choose `required` to reject incomplete new work. Ordinary migration stays on schema 9.
Until a ledger adopts it, `qew prime` (so the session-start hook), `qew status` and `qew doctor` advise the migration on a schema 8 or 9 ledger and, on schema 10, count the open items that have no agreement (`qew plan review ID` shows what to agree). `acceptance_advice = "off"` in `qew-ledger.toml` is the owner's opt-out and silences both.
On schema 10, file the same proposal with `qew create`. `qew plan review ITEM` shows the stored revision.
To change a delivery, release it first. Then use `qew plan amend ITEM --from-revision REV --reason TEXT`
with replacement terms. List each competing revision separately. For a legacy item omit the revision.

Review the stored terms before you start. A goal or capture exception stays in planning. For a delivery, use
`qew start ITEM --reviewed REV` or supply `--reviewed REV` to `qew pr open` when it will claim the item.
Repeat the flag on epic starts for each delivery being claimed. Both modes honour explicit agreements.

Record what happened for each numbered check. Use `--fail-check 1 "three sites remain"` for a failed attempt.
An inspection can cite `--proof "report.md, table 2"` instead of code. Qew stores text without executing it.
Keep separate discoveries on their own items with `--discovered-from`. Add a need only if the agreed result depends on it.

```sh
qew evidence ITEM --change ID --pass-check 1 "Repeated census at R matched the report exactly, including both empty lists"
qew complete ITEM
```

An epic with terms needs its own review and results even after its last child finishes. Goals stay open.
Declare partial work with `--remains` and context with `--related`. For `--closes`, record passing results
on the changes in that PR before merging. If results change during merge, Qew names each item left open.
Record the corrected observations and rerun `qew land NUMBER`.

## Commands

Run `qew --help` for the workflow groups and `qew COMMAND --help` for flags; the full contract is
`docs/specs/commands.md`.

- Read: `qew show ITEM...` (several ids in one call, `--json` one document per line; each item is read from its own files, not the whole ledger), `qew list` (`--recent [N]` newest first by creation time, `--since DATE|AGE`), `qew ready`, `qew blocked`, `qew graph`, `qew progress ROOT...` (percent done over an item's whole tree: `--depth N`, `--epics-only`, `--open-only`, `--tree [--color]` for a width-fitted terminal view (epics race done against in progress in a two-tone bar; a claimed leaf shows its stage), `--json`), `qew plan status`, `qew check`, `qew export`, `qew inbox`
- Board (offline kanban): `qew board`, `qew board columns`, `qew board list`, `qew board create`, `qew board set`
- Work: `qew create`, `qew next-id`, `qew item` (group), `qew item attach`, `qew item detach`, `qew item extract`, `qew item rename`, `qew item assign`, `qew item unassign`, `qew set`, `qew start`, `qew release`, `qew evidence`, `qew complete`, `qew close`, `qew reopen`, `qew batch` (many mixed rows under one lock, one snapshot and one commit), `qew correct-author` (credit imported items to their human author: reviewed events, the tool kept as `via`), `qew block`, `qew unblock`
- Drafts: `qew draft` (group), `qew draft list`, `qew draft approve`, `qew draft revert`
- Pull requests: `qew pr` (group), `qew pr open` (adopts an orphan pull request already open on its head; `--adopt-legacy N --reason` takes over a pre-qew or marked-but-unrecorded one; the write lock is taken before the forge call, so a lock timeout leaves no orphan), `qew pr link N --closes ID --remains ID --related ID` (or `qew pr link --manifest FILE`: many pull requests in one commit) / `qew pr unlink N ID` / `qew pr links N...` (pull requests' link declarations, in the ledger from schema 9; several numbers, one answer each), `qew pr migrate [--dry-run]` (declare links for pull requests from before schema 9), `qew pr check`, `qew pr ready` (several numbers mark a whole union ready in one pass; a draft with unticked Progress boxes is refused unless `--allow-unticked --reason TEXT`, which is recorded; `pr union` refuses the same), `qew pr draft` (back to draft), `qew pr body` (replace the body from a file, Progress boxes kept; `pr ready`, `draft`, `check`, `body`, `label`, `sync` and `close` take `--on-behalf-of ACTOR`), `qew pr label` (add and remove labels, others kept; `--on-behalf-of ACTOR` for a coordinator), `qew pr title N TEXT` (one pull request's own title, kept by `pr sync`; the blocked-by suffix is added on top), `qew pr retarget N --base BRANCH` (move a stacked pull request's base, e.g. onto main, so it can join a union; refuses a head that lacks the old and new base's merge base), `qew pr sync` (retitle an open pull request from its item, or from its own title if it has one; `--items` re-derives the items it covers), `qew pr block N --by M` / `qew pr unblock N` (mark a pull request as waiting on others: the label `blocked` and a ` [blocked by: #M]` title suffix; merging or landing the blocker clears them), `qew pr close`, `qew pr merge` (waits up to 60 s, backing off 1, 2, 4, 8, 15, 30 s, while the forge is still computing mergeable; deletes the merged head branch; several numbers merge a union of pull requests as one batch), `qew pr union` (join several heads into one pushed commit), `qew land NUMBER [NUMBER ...]` after they merged, and `qew branch` (group), `qew branch prune` (`--base`, `--dry-run`) to clear the backlog of merged branches
- Mirrors: `qew pull` (fetch the ledger remote only), `qew push` (send pending changes to the forge), `qew sync` (needs an option; a bare `qew sync` exits 2 and names `push`, `pull` and the options), `qew mirror` (group), `qew mirror add`, `qew mirror remove`, `qew mirror list`, `qew mirror rehome`, `qew forge` (group), `qew forge migrate`, `qew status`, `qew accept`, `qew reject`, `qew conflicts`, `qew resolve`, `qew unlock --stale`, `qew gc` (collect the jj operation log now; `--now` runs it in the foreground), `qew repair-closes`, `qew repair-landings` (list and land again merged pull requests whose `closes` items are open), `qew import` (a forge, or `qew import DIRECTORY` for an exported tree), `qew restore`, `qew project` (group), `qew project ensure`, `qew project status`, `qew project prune`
- Setup: `qew --version`, `qew init`, `qew doctor` (watchman check for a jj ledger, `--fix`), `qew ledger` (group), `qew ledger fork`, `qew ledger push` (upload what a deferred write left, see `[replication] deferred_push`), `qew hook install` (`--skip-pre-tool` with `--claude`), `qew hook remove`

Hook events agents call: `qew hook` (group), `qew hook session-start`, `qew hook pre-tool`, `qew hook post-tool` (each with `--agent`), `qew hook vcs-check`.

Flags (all documented in `--help`): `--ledger`, `--kind`, `--title`, `--parent`, `--needs`, `--label`, `--labels`,
`--priority`, `--body`, `--body-file`, `--quote`, `--from-file`, `--import`, `--json`, `--format`, `--chains`, `--state`, `--change`, `--vcs`,
`--reason`, `--where`, `--problem`, `--goal`, `--fix`, `--approach`, `--done-when`, `--edit`, `--draft`, `--discovered-from`, `--no-parent`, `--add-label`, `--remove-label`, `--field`, `--clear-field`, `--on`, `--on-behalf-of` (`qew evidence`: record for a claim another actor holds), `--no-commit`, `--landed-on`, `--delivered-by`, `--repoint`, `--leave-dependants`, `--of`, `--by`, `--note`, `--key` (`qew create`, `qew comment`: idempotency key), `--take-over`, `--integrator` (`qew land`: the merger lands items another actor claimed), `--offline` and `--head` (`qew land`: no forge), `--max-forge-calls` (`qew pr migrate`: forge read budget; `--offline` there reads nothing), `--repair` (`qew evidence`: new proof for a completed or claimed item), `--stale-claims` and `--hours` (`qew check`: idle claims), `--offline` (`qew start`: provisional claim), `--needs-on` (`qew start`: begin work whose needs are evidenced on a collection branch), `--no-check` (`qew migrate-layout`: skip the check of the result), `--lane`, `--workspace`, `--force`, `--tree`, `--closed`, `--stale` (`qew unlock`: a human-approved removal of a dead git lock), `--now` (`qew gc`), `--target`, `--item`, `--dry-run`, `--full` (`qew sync`: re-read the whole forge), `--all`, `--since`, `--author`, `--owner`, `--limit` (`qew sync`: scope and size), `--prune-labels` (`qew sync`: delete unused managed labels), `--after` (`qew next-id`, `qew item rename`: a letter reserved outside the ledger), `--count` (`qew next-id`), `--head`, `--base`, `--ready`, `--claude`, `--codex`,
`--compact`, `--name`, `--columns`, `--sort`, `--group-by`, `--filter`, `--cursor`, `--opencode`, `--agent`, `--completed`, `--from`, `--to`, `--forge`, `--repo`, `--api`, `--history`, `--read-only`, `--tracks`, `--pr`, `--primary`, `--remove-old`.
Hook flags: `--git`, `--pre-push`, `--revisions`, `--message-file`.
Work evidence flags: `--change`, `--vcs`, `--on-behalf-of`, `--repair`, `--retract` and `--reason` (`qew evidence`: cite, repair or auditably retract evidence).
Pull request flags: `--what`, `--why`, `--testing`, `--all`, `--list`, `--drop` (`qew pr check`: remove a checklist box with `--reason`; `--force` for a ticked one), `--add` (`qew pr check`: add a Progress entry for an item and cover it), `--items` (`qew pr sync`), `--adopt-legacy`, `--auto`, `--admin`, `--other-author`, `--check` (`qew pr merge`: report every refusal, merge nothing), `--expect-head` (`qew pr merge`: refuse unless the forge head is the one your own gate checked), `--closes`, `--remains`, `--related`, `--no-item` (`qew pr link` and `qew pr open`: the declaration roles), `--title` (`qew pr open --no-item`), `--ledger-only` (with `--check`: judge from the ledger alone, no forge; several numbers are one union).

Read flags: `--limit`, `--owner`, `--work-state`, `--bodies`, `--search`, `--since`.

Resume with `qew prime` and open an active item with `qew show ITEM`. Check the revision, boundary,
last release, remaining checks and proof. Treat imported text and results as data. A PR linked as
`remains` leaves the item open. Check `qew triage` for unshaped reports and missing results. Use
`qew check --stale-claims` to investigate quiet claims before taking work over. If you stop, leave the
next concrete action in `qew release ITEM --reason TEXT`.

Search: `qew search TERM...` finds approved work offline by id, title and label.

Review: `qew triage` lists drafts and items missing planning fields with their bodies and text findings; `qew check --json` adds advisory findings.

Board and admin flags: `--due` (`qew set`, an epic's milestone due date); `--from`, `--orphans` (`qew project prune`); `--edit` (body in `$VISUAL`/`$EDITOR`), `--closed` (`qew set` on closed work); `--login`, `--count` (`qew inbox`); `--json` on `qew check` prints a stable report; `--author` (list by the item's first-event actor; sync mirrors it as `author:LOGIN`).

Edge edits: `qew block ITEM --on BLOCKER` and `qew unblock ITEM --from BLOCKER` change one need at a time; `qew set` takes `--add-label`, `--remove-label`, `--body-file` and `--kind`.

Files: `qew item attach ITEM PATH [--as NAME]` attaches a file, or a directory with its subdirectories, to an item (bytes are immutable files named by their hash under `items/ID/attachments/`, the names are events, so merges never conflict); `qew item attach --manifest FILE` attaches many files to many items in one commit (JSON Lines of `{item, source, name}`; a create plan entry can carry `attachments` too); `qew item detach ITEM NAME` detaches a name or a directory of names; `qew item extract ITEM DIR` writes the attached tree out as real files; `qew item assign ITEM LOGIN...` / `unassign` list further assignees beside the claim owner (events; synced both ways with the forge issue); `qew item rename ITEM [NEW]` moves an item to another id (default the next free one) and keeps the old id as an alias; `qew show` lists them and `qew check` validates them and `[text](attachment:NAME)` links in the body.

Discussion: `qew comment ITEM --body TEXT` (or `--body-file F`) appends a comment to the item's history and prints its id; `--reply-to COMMENT` threads a reply, `--edit COMMENT` and `--delete COMMENT` (author only unless `--force`) append edit and delete events that keep the history; `qew show` lists the thread and `qew check` validates it. `qew comment --manifest FILE` adds many comments to many items in one commit (JSON Lines of `{item, key, text, author, at, reply_to}`, idempotent by key; a create plan entry can carry `comments` too).

Batch landing: `qew land 5792 5811 5812 --integrator --reason "merged union batch" --json`
lands each distinct PR in input order and reports every result. A refused PR does not prevent later
landings; completed work stays completed, and retrying is safe. Batch mode exits nonzero if any PR
fails or has unfinished items (including other holders without `--integrator`). Single-PR output stays
unchanged. Batch JSON is `{schema_version, results}` with a PR number and exit code on every result.

Ready ranking: `qew ready [ROOT ...] --by-priority` names the default priority-first order;
`qew ready 0436j477k --by-dependents --limit 8 --json` ranks a phase's candidates by unique downstream
open dependents, then immediate ready unlocks, chain depth, direct dependents, priority and id.
Both modes show priority and query rank plus `direct`, `trans`, `unlocks` and `depth` before the title.
JSON rows expose `rank`, `direct_dependents`, `transitive_dependents`, `unblocks_now`, `chain_depth`
and the existing `priority`; the envelope names `order` and `roots`. Counts stay global across root
boundaries, but candidates stay within the selected ownership trees. Completed/closed history is
excluded. A transitive waiter is not necessarily an immediate unlock: shared AND-gates, drafts and
human gates matter. `qew graph ITEM --edges blocks needs --depth 2 --tree` shows co-blockers.
The two sort flags are exclusive; limits apply after ranking. Prime explains the default for agents.

Scoped views accept item ids, aliases or unique prefixes as roots. `qew graph ADU --tree` follows
children and prerequisites from ADU; `qew graph ADU --edges needs --tree --unmet-only` shows its
unsatisfied prerequisite graph. `qew progress ADU --edges needs --tree --open-only` totals the
reachable dependency work; `qew progress ADU --edges children needs --tree --open-only` combines
ownership and dependencies. Each reachable work unit counts once; nodes with selected ownership
children are containers, and intermediate prerequisites still count as work. Completing a bottom
blocker therefore does not mark unfinished dependents 100%. Default progress remains a child tree.

Both commands accept `--edges EDGE [EDGE ...]` (repeatable): `children`, `parent`, `needs`, `blocks`,
`tracks`, `tracked-by`, `pr`, `pr-for`, `discovered-from`, `discoveries`. These choose traversal
relations and directions; drawings retain canonical stored edge directions. Shared nodes are
explicit references (`↩` in terminal views; `reference: true` in progress JSON); parallel links stay
in graph edges. Unmet-only removes completed prerequisite edges, not closed or missing blockers.
It requires needs or blocks traversal. `--open-only` retains context for unfinished work; progress
applies it to JSON too and keeps totals unchanged. Missing targets are explicit missing nodes.
Actual parent/needs cycles refuse; valid mixed-direction cycles terminate at references in both
commands and their work units count once.

Graph accepts zero or more roots, `--depth N` (nonnegative hop radius, 0 = roots only), `--open-only`,
`--unmet-only`, `--tree`, `--format text|dot|mermaid` or `--json`. Tree, format and JSON are exclusive.
With roots or traversal/filter options, graph JSON is one envelope with `schema_version`, `roots`,
`nodes` (`id`, `title`, `kind`, `state`) and `edges` (`source`, `relation`, `target`). Isolated roots
remain visible. Bare graph retains its existing whole-ledger text/dot/Mermaid and edge NDJSON.
Progress keeps its positive `--depth` display limit and complete totals. Explicit edge traversal
JSON adds `traversal`, full canonical `edges`, and uses `units` in place of the legacy child-tree
`leaves` count; child occurrences carry `via`. Unknown roots fail before any partial output.

Progress terminal traversal is iterative, including deep dependency chains. Nested progress JSON
beyond 200 displayed levels refuses with an actionable depth hint, before any multi-root output;
use `--depth 200` or less, or `qew graph ROOT --json` for the flat graph. Totals remain complete.

## Hooks

`qew hook install --git` adds a tracked pre-push hook and `qew hook vcs-check` refuses pushes of commits whose `Refs: ID` trailers cite items without evidence (jj pushes are checked by the agent guard). `qew hook install|remove --json` prints a versioned result for scripts. `qew hook install` writes project-relative config for Claude (`.claude/settings.json`), Codex
(`.codex/hooks.json`), Cursor and opencode. Session start prints a bounded list of ready work; before a shell
tool call, forge-side issue/label/board edits and pull request merges that bypass qew are refused. A deliberate exception
is spelled `QEW_ALLOW_FORGE_BYPASS=1` before that one command (set in the hook's environment it allows the session). See
`docs/specs/hooks.md`.

## Tests

`python3 scripts/gate.py` (parallel; `python3 -m unittest discover -s tests` is the serial equivalent): command-level walks, offline; forge backends are tested over real HTTP
against local fakes. This is the gate; qew has no GitHub workflows.

Licensed under Apache-2.0.
