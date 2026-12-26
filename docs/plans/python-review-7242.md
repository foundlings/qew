# Qew 7.2.42 Python review

Review item `046vsxic4` at jj revision `6205cbf6`. The original review made no runtime changes.
The [agent workflow proposal](agent-acceptance.md) is tracked separately.
See the independent work with `qew list --field plan=python-review-7242`. All twelve slices were implemented for 7.3.0. Counts and findings below describe the review baseline unless marked as results. See the [workflow trials](acceptance-trials-730.md).

**First protect unseen forge edits and retry identity.** Then fix misleading completion advice. For speed, reduce the amount
of work before adding concurrency. The strongest measured opportunities are repeated graph scans and loading unrelated
mirrors.

## Coverage and limits

I enumerated the tracked Python with `jj file list -r 6205cbf6` filtered to `.py`. I read and parsed all files with Python
3.15, inspected definitions, dependencies, exception exits, loops containing IO, duplicate bodies and test calls, then read
selected source paths in detail and exercised them. The manual review concentrated on the paths below. Counts include blank
lines. Generated builds, environments and untracked files are excluded.

| Area | Files | Lines | Focus |
| --- | ---: | ---: | --- |
| src/qew | 198 | 31,113 | Intake, commands, storage, graph, read models, claims, hooks, replication, forges, PRs |
| tests | 371 | 40,474 | 361 test modules plus 10 helpers and fakes, including recovery and scale fixtures |
| scripts and setup.py | 8 | 822 | Test selection, typing, read budgets, installation, packaging and release |
| Total | 577 | 72,409 | 1,935 production function definitions including nested functions and overloads |

The examples below used disposable `tests.ledger_harness.World` repositories and `tests.pr_harness.PrWorld`. Of the review
probes, R1 used HTTP against the local GitHub fake. The performance counts measure work inside the named functions.
Deliberate corruption was confined to scratch fixtures.

The full gate (`python3 scripts/gate.py --timeout 420`, isolated gate cache) reported **2,058 tests across 361 modules, zero
failing modules**, including the package type check. The gate recorded function execution in 194 production files. Its
monitor excludes module bodies. The four files absent from the trace were `__init__.py`, `__main__.py`, `command_modules.py`
and `jsontypes.py`. The trace measures file reach only. The probes below exercise cases missing from the passing baseline.

## Phase 1 · Prevent lost work and false completion

- [x] **R1 · `046vt9e6q` · A failed pull can be followed by a successful overwrite.** In a schema 9 World pointing to
      FakeGitHub, set the fake mirror's `forge_retries` to zero. Sync one issue, edit its title on both sides, inject one
      503 for `/issues/1` and run `sync --item ID`. I saw GET fail, PATCH replace the remote edit and exit 0 with both
      “updated 1” and “pull failed”. In `cmd_sync.py:166–190`, a retry delay skips the push, but other pull failures do not.
      The final status counts push failures. Stop that target before settlement and push when its pull fails, preserve
      pending work, render the failure and continue independent targets. Extend `test_sync_e2e_walk` and
      `test_target_isolation_walk` for scoped and full runs, retry and rate limits. Keep unsupported capabilities distinct.
- [x] **R2 · `046vt9ee6` · A damaged first event can duplicate a keyed create.** Create with a key, truncate its first event
      to an opening brace and repeat exactly. I got two different IDs and two item files on both schemas 7 and 9.
      `plan_apply.py:74–101` treats an unreadable marker as absent. Distinguish an empty directory or valid unmarked event
      from an unreadable first event. Refuse with path before allocation. Extend `test_plan_rerun_walk` for damaged JSON,
      unreadable input, valid orphan adoption and unchanged replay. This is a local retry case, separate from the existing
      remote-mirror investigation `04515nr70`.
- [x] **R3 · `046vt9ekp` · Epic state and advice disagree.** Give an unclaimed epic an external unmet need, finish its only
      child, then compare `show`, `plan status` and `check`. I saw a completed epic, conflicting false/true completable
      values and a `completed_with_open_needs` advisory. Compare `cmd_finish.py:385–415,503–524`, `cmd_plan.py:65–78`,
      `read_view.py:11–22` and `cmd_read.py:252–264`. Reuse a pure decision for eligible automatic completion, explicit
      completion by the holder, terminal state and the reason to wait. Preserve the child result. Include gated, draft,
      mixed completed/closed and all-closed cases. Decide explicitly to suppress redundant hints, since
      `test_plan_status_walk` currently expects one after automatic completion.
- [x] **R4 · `046vt9etv` · The merge hint can tell an agent to undo an intentional partial delivery.** Open a schema 9 PR
      hosted by A with `--remains A --closes B`. Merge a known local head. B completed and A stayed claimed as intended. Yet
      `hook_merge.reminder` recommended evidence and completion for A. List and check called it stale.
      `hook_merge.py:23–55`, `stale_claims.py:9–21` and `cmd_progress.py:144–155` consult host mirrors. Use the declaration
      via `pr_record.entries_of` and `covered_items`, respecting the target, legacy behavior and hostless records. Only
      outstanding closes deserve a completion hint. Cross-check against `pr_audit.unlanded`. Keep the hook silent on
      unavailable data. Test partial, related, hostless and multiple-target cases.
- [x] **R5 · `046vt9ew6` · A valid union can need a second landing solely because of ID order.** Claim A and B with A
      sorting first, set A to need B, and declare both closes. Ledger-only preflight passed. The merge completed B and left
      A pending. Repeating with B closed as not planned and only A declared also passed preflight and left A pending.
      `pr_links.Declaration.items` sorts IDs, `pr_land.py:107–111` orders by nesting depth and
      `pr_preflight_declared.py:72–77` accepts closed needs. Use completed-only need semantics and order the actual union by
      prerequisite-before-dependent and child-before-parent. Include both ID orders, cross-PR edges and a mixed ordering
      cycle. A genuine impossibility deserves an explanation. Preserve post-merge recovery and never reinterpret remains.

## Phase 2 · Make planning and recovery predictable

- [x] **R6 · `046vt9f0o` · Preview can miss invalid plans.** In a fresh letter-mode ledger, explicit epic A then an
      unnamed-ID epic passed dry run. Apply collided at the file write and rolled back cleanly. A missing `discovered_from`
      value of `@missing` raised a raw KeyError on both paths. `plan_file._references` includes only parent and needs.
      `plan_apply.py:181–209` tracks explicit IDs for collision checks but generates from existing IDs and the latest
      automatic IDs. Reserve all explicit IDs before generation and validate discovery refs without turning them into needs.
      Test mixed modes, forward references and a bad final entry with zero writes.
- [x] **R7 · `046vt9f1f` · Export drops provenance and repeatedly sorts the remainder.** File a discovery and compare `show`
      with `export --json`. The source link disappears in `cmd_transfer._spec`. Emit it only when present. In `as_specs`
      wrapping the imported `sort_key` counted 5,050 calls for 100 independent items. Use reverse edges, outstanding counts
      and an ordered queue of free IDs. Preserve the smallest remaining ID fallback when parent and need edges point
      opposite ways. Require at most 3,000 key calls at 1,000 independent items and identical output order, including the
      mixed cycle in `test_export_walk`. The module header and directory help still describe the old Markdown path.
- [x] **R8 · `046vt9f20` · A short cache record crashes search.** Warm search on a git-backed schema 9 ledger, replace just
      one record in the local edge index with an empty array while retaining its head and repeat. I got IndexError at
      `ledger_index.py:222`. Validate length before reading the racy flag just as the signature path does. Rebuild short
      records of lengths zero through two, preserve unchanged-head cost and retain loud failure for damaged source files.
      Extend `test_index_by_head_walk` alongside the existing malformed-cache test.
- [x] **R12 · `046vt9fmg` · A smaller answer can be a failed command.** In `scripts/measure_reads.py:34–81`, fixture start
      and comment results are unchecked and the four reads use stdout alone. Injecting failed reads with empty stdout gave
      four zero-byte measurements. Refuse failed setup and reads, malformed JSON and an unexpected empty answer before
      comparing or recording sizes. Test both modes and preserve the successful budget. Do this before using compactness to
      judge agent guidance.

## Phase 3 · Reduce cost, then test concurrency

- [x] **R9 · `046vt9f3b` · Reuse readiness in plan status.** Create 50 open epics with one approved child each in a schema 9
      plan. Wrap `ledger_graph.ready`, `children` and `is_ready` with counting mocks while calling `cmd_plan.status(config,
      None, True)`. I counted 50, 50 and 5,000 calls respectively. Build one child map and evaluate eligibility once per
      child. Budget one map and at most 100 eligibility calls. Preserve the existing priority and ID tie break,
      malformed-data refusals and output order. The related `cmd_read._epic_facts` uses globally ranked ready work. Preserve
      its ranking semantics when addressing that separate path.
- [x] **R10 · `046vt9fbk` · Scope the push lookup.** Create 100 independent items with no mirrors in PrWorld, wrap
      `Ledger.load_mirrors` and call `sync_target` with one selected item. I counted 103 loads across all 100 IDs. Selecting
      five next gave 115 across all 100. `sync.py:67–76` builds all numbers before narrowing the work. `sync_plan.moved_by`
      scans all items per selection. Use the existing reverse index, include relevant ancestors, dependents, current and
      formerly linked needs, and load their numbers together. Require zero unrelated mirror loads inside the single-item
      push and parity for changed cards and removed links. Keep the structural check in `cmd_sync` intact. This budget
      excludes that check.
- [x] **R11 · `046vt9feu` · Pilot concurrent targeted reads after R1.** At baseline `forge_pull.pull_items` read independent issues
      serially. Use the local HTTP fake with a fixed 50 ms delay per issue read. Check the request counter and the
      concurrency probe in `test_parallel_sync_walk` first. Compare five paired runs for one and 32 issues at concurrency
      one and four. Prefetch only independent GETs, with at most four in flight, then apply results on one writer in the
      same order. Stop scheduling on a rate limit, respect shared retry policy and preserve 404 handling. Adopt only if the
      32-item median falls by at least 25%, the one-item path still avoids a pool, request count does not rise on successful
      runs and normalized event order and end state match. A negative result closes the experiment.

### R11 result

Adopt bounded issue reads. `python3 -m tests.measure_targeted_reads` timed the whole scoped sync against
the local GitHub fake with a 50 ms delay, alternating worker order across five pairs. Times are seconds.

| Issues | Workers | Pair 1 | Pair 2 | Pair 3 | Pair 4 | Pair 5 | Median | Requests per run | Peak overlap |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 0.2017 | 0.2977 | 0.1797 | 0.1639 | 0.1625 | 0.1797 | 1 | 1 |
| 1 | 4 | 0.2994 | 0.4031 | 0.1633 | 0.1632 | 0.1788 | 0.1788 | 1 | 1 |
| 32 | 1 | 2.3400 | 2.3248 | 2.2363 | 2.2422 | 2.5246 | 2.3248 | 32 | 1 |
| 32 | 4 | 0.7415 | 0.8877 | 0.7089 | 0.7474 | 1.6476 | 0.7474 | 32 | 4 |

The 32-item median fell by 67.9% in this fixture. Each steady-state run preserved every event.
`tests/test_targeted_reads_walk.py` checks a separate replay of twelve edited titles. The event order,
resulting list and request count matched serial execution. One item used no pool in either stage.
A first-group 429 or 503 stopped further groups, and a 404 preserved the remaining edits.

Already parallel or batched are large snapshot reads, grouped sync writes, multiple PR reads, GitHub PR stamp queries,
landing lookups and the module gate. Keep the single-writer journal, claim arbitration, dependent pagination, merge order
and per-target divergence settlement ordered. Avoid one future per item across an unbounded ledger. Review imports already
have a request budget in `review_sync.py`. Prove a benefit before spending more of it.

## Design notes for the next touched code

Use these observations to limit the changes above to the affected paths.

* **Keep the CLI out of the domain.** With `scripts.gate.graph(Path("src/qew"), "qew")`, 41 other modules statically import
  `cmd_items`. All 41 use its `ledger_for` factory. The `cmd_items` and `plan_apply` dependency goes both ways. Move
  construction beside `open_ledger` when changing this interface, keep the replication setting, and pin lazy startup. The
  graph includes local and typing-only imports, so cycles here are coupling indicators.
* **Separate the decisions that already disagree.** `cmd_pr.py` spans 1,450 lines and imports 37 Qew modules. Seven modules
  import it. Keep declaration, acceptance and landing decisions in small functions over typed facts. Keep I/O in existing
  command and Forge adapters. `forge_github.py` spans 1,772 lines but has a clear driver boundary. Extract pure response
  parsing or board formatting when changing that area. A new registry, general manager or parallel API would increase the
  surface without solving a measured problem.
* **Audit all completion routes.** Eight literal completed-event sites occur in `cmd_finish` (three), `complete_batch`,
  `cmd_divergence`, `close_repair`, `ledger_import` and `forge_pull`. Imported historical facts and fresh acceptance need
  explicit different handling. Dynamic replay in `plan_apply` is outside this count. Keep the existing header projection in
  `evidence_header`. No second source of truth in Markdown.
* **Keep derived state honest.** Of these 20 newly gated entries, 12 reported `work_state=ready` in list JSON. Zero appeared
  in ready. `ledger_graph.work_state` ignores gate labels. `prime.build` also labels a supported explicit epic claim a
  contradiction. `docs/specs/ledger.md` describes derived-only ownership while `cmd_claim._start_epic` explicitly cascades.
  Resolve these together with A3 and A6. Preserve intentionally supported manual starts on externally gated work.
* **Use existing recovery tools.** `check --stale-claims` considers open PRs, recent citing commits and descendant activity,
  with a default 24-hour window. A claim cap, lanes, release reasons, pending landings and repair already exist. In
  `stale_claim_report._cited`, any failed Git log currently becomes an empty set. Distinguish unavailable history from a
  genuinely quiet checkout before relying on the signal. Never automatically release work based on inactivity.
* **Make walks fail at the right step.** The signature scan found no missing regular argument or return annotations in
  production. The checker exempts scripts from ANN and omits tests from the default Ruff run. The scan found 201 test
  definitions and two script definitions missing such annotations. First pin the intended policy in `test_typecheck_walk`.
  In tests, 109 bare run/qew calls with first literal `start` discarded the immediate result. Some deliberately test later
  effects. Check required setup locally instead of imposing a blanket lint. The same `second_checkout` body appears in the
  batch-primary, claim-authority and offline-claim walks. Share only that fixture if one changes.

Existing items `046pmvsga` (concurrent check), `046prccbc` (write-path defaults), `04515nr70` (scoped create), `045nxv8b6`
and `046qvnp6d` (union work) retain their scope. None was claimed or resolved by this review.
