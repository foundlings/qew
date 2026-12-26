# What would convince a second agent that this is done?

**Implemented in 7.3.0, tracked in epic `046vt9dbg`.** See the [five trials](acceptance-trials-730.md)
and [current syntax](../specs/commands.md). The rehearsal records 7.2.42 behavior. The [Python review](python-review-7242.md) records the observations behind the design.

The useful question at intake is **what could I promise for a fixed price?** Keep the long-term direction and commit to a
bounded result. A change ID establishes what landed. A check written before starting establishes what to look for. An
observation records what actually happened. Keep all three visible together.

## The review an agent should do

Imagine handing this item to someone who has none of the conversation. They should be able to answer four questions.

1. What defect, request or outcome justifies the work? Give one example that would fail today where applicable.
2. Which population or artifact is fixed? Name the revision, input set or named cases, the allowable changes and what is
   outside scope.
3. What will the next person inspect, and exactly what result counts as passing? Would a plausible wrong implementation fail
   this check?
4. If the work expands, when will I stop? Split independently deliverable results. If the population is unknown, sell the
   measurement first.

| Too open to claim | A bounded delivery | What the next session can verify |
| --- | --- | --- |
| Remove JSON conversions | Inventory conversions at revision R in the two named adapters. Exclude tests and generated files. Deliver a list, even when it is empty. | Re-run the named census on R. The sorted file and symbol list matches the attached report. A positive and an excluded fixture give one and zero hits. |
| Fix the census results | Remove the three named calls in that report. Other conversions get separate items. | Those three keys go from three hits to zero and the two named round-trip tests pass. New keys appear separately. |
| Improve setup docs | Revise the install and removal sections of one guide for one supported platform. | A reader in a clean checkout can identify the required interpreter, install command and removal command without another document. Record the three locations. |

The examples are illustrative. Foundlings' `tools/scripts/xw_result_string_census.py` is a useful real pattern. It
identifies a specific syntactic population, masks misleading fixtures, lists blind spots and calls for remeasurement before
carving work. An exact count can still measure the wrong thing. Pin the input and instrument, then reconcile drift before
starting. If the scope changes after the claim, record the delta and renegotiate it explicitly.

## Rehearsal with the current CLI

I used `--field scope=goal` or `--field scope=finishable` as a convention and put the intent, boundary and checks in the
body. This works for a pilot today. Those fields confer no enforcement. In a plan file use `fields` and `body`. Single-item
structured flags currently compose Markdown and are ignored alongside `--from-file`.

```sh
qew plan status 046vt9dbg
qew list --field plan=agent-acceptance
qew show 046vt9dfb
qew ready 046vt9dbg
```

Every proposed item carries its own `needs:approval` label. It keeps the proposals out of ready. The label is not inherited
and direct start can still claim a labelled item today. Leave those labels in place until the work is authorized.

In an isolated schema 9 ledger I previewed all 20 entries, filed them, replayed them and got 20 adoptions. No entry was
ready. Removing just A1's label exposed only A1 under the epic. I started it, left a next step in a comment, released it and
read the scope and next step from a fresh process. An independent walk filed a third comparison with `--discovered-from` and
finished the first two without taking on the third. That is the behavior to preserve.

The negative walk is more revealing. A parented task with a whitespace-only `--done-when` cleared triage, ready and start.
Complete refused missing evidence. An unrelated empty commit on the target satisfied ancestry and the task completed. Its
unclaimed epic completed with an unmet need. The tool did its ancestry check correctly. It had no recorded acceptance
decision to consult.

A practical handoff today is a short Qew comment with four facts. For example, “At revision R, compared two specified
labels. Both read Blue. The third label is outside this item and tracked separately. Next action is to record the report
change and complete once it lands.” A release reason alone can be easy to miss in the next session.

## Proposed behavior

**Kind and scope answer different questions.** Keep epic, issue and task. Give each the same scope choices. A goal records
intent and a next decision. Exclude the goal itself from ready, start, automatic completion and completion percentages. Its
finite deliveries can still be counted and claimed individually. It remains visible in planning. Refine it into a finishable
item or close it with a disposition. Do not let a goal satisfy a need. A finishable item has intent, a boundary including
exclusions and at least one check with an expected observation. A finite epic additionally needs children and its own
acceptance decision. A task can express a goal even though a task cannot own children.

**Use relationships deliberately.** The web consists of deliverables, shared prerequisites, discoveries and PR
contributions. A parent owns a real part of one deliverable. It cannot represent another project's stake, a discovery or a
prerequisite. Keep those links through shared fields, `discovered_from`, `needs` and PR roles. No new hierarchy. For this
pilot the seven tasks deliver the trial, while independent fixes stay outside the epic. A duration guess, label, child count
or percentage is insufficient evidence.

**Separate capture from permission to execute.** Existing ledgers keep their behavior. Offer a read-only review first. On an
explicitly upgraded pilot ledger, warn on incomplete new entries in advisory mode. In required mode reject incomplete new
work before any write, with the missing facts and a corrected example. Allow a reasoned capture exception for a
time-sensitive report. Record actor and reason and show it in triage. It stays out of execution until shaped. This is an
intake exception only. Keep drafts, human quotes, external gates and claim arbitration independent. Never infer human
approval. In advisory mode a warning alone must not block existing workflows. In required mode reject new needs on goals and
keep legacy items legible without retroactively blocking them.

**Make review cheap.** Reuse the current problem or goal text as intent, where as the boundary and done-when as the check.
Keep `--goal` as intent wording. An explicit scope selects goal or finishable. A check may be a sentence, checklist entry,
script reference plus expected output, or manual inspection. A single check is enough. The proposed `plan review` view shows
the facts, one counterexample prompt and the revision. A start that cites that revision acknowledges the review. No second
human or mandatory extra approval meeting. The agent must reject vague promises like “looks better” even if syntactically
complete. Qew can validate shape, freshness and coverage. It cannot judge truth or price the work.

**Stop expanding the job.** If the agreed check can pass without a discovery, file it separately after searching, with
`--discovered-from`. Leave parent and needs untouched. If the check truly cannot pass, record the failing case and a bounded
blocker, add a need and release with the next action when work stops. If the check or population itself changes, amend with
a reason and review again. Do not count a weaker check as the original success.

## Implementation slices

The examples below preserve the original proposal. Build behind the existing command and ledger boundaries with stdlib only. Each
slice starts with a failing command walk and a separate passing change. Include help, README and command spec in the slice
that changes the interface. Run the changed gate per slice and the full gate for the trial. Stop after the trial report.
Changing defaults is a separate decision.

### Phase 1 · Review without writing · A1 `046vt9dfb`

- [x] Accept an item or proposed plan in a read-only review. Share normalization with direct creation, JSON Lines, arrays
      and dry run. Report line or ref, missing fact and next action in text and machine output. Keep the existing whole-file
      validation before writes. Reject mixed file and single-item inputs.
- [x] Exercise both direct and file input with a goal, an inventory, a manual checklist, missing intent, missing boundary,
      whitespace-only check, missing expectation and an exception without a reason. Include a bad final entry, literal
      shell-looking text and Markdown containing a fake heading. No writes, code execution or forge calls. Keep `--body`
      free-form.

### Phase 2 · Preserve the agreement · A2 `046vt9dks`

- [x] After A1 and R6, define one typed representation. Use a goal with intent and review point, a finishable scope with
      intent, boundary and ordered checks, or an exception with reason. Unclassified old items retain legacy behavior. For a
      direct item, one done-when sentence can describe both the check and expected result. For a file, allow the same
      shorthand or explicit pairs. The following example uses one pair.

```json
{
  "kind": "task",
  "title": "Inventory adapters A and B",
  "scope": "finishable",
  "problem": "Conversion sites are unknown",
  "where": "Adapters A and B at R, excluding tests",
  "done_when": [
    {
      "check": "Repeat the inventory on R",
      "expect": "Sorted symbols equal the attached report, including an empty list"
    }
  ]
}
```

- [x] Store authoritative terms on the first ledger event. Append revisions with predecessor, reason and actor. Reference a
      check by revision and ordinal. Render from those facts. Never parse edited bodies, comments, labels or forge
      checkboxes back into terms. A competing revision stays a visible conflict until an explicit resolution references
      both. No shared mutable planning file.
- [x] Coordinate a schema and minimum-reader boundary before writing new event types. Refuse old writers on upgraded
      ledgers. Cover all kinds, aliases, retries, interrupted adoption, two-clone edits, JSON round trips and old fixtures.
      Transfer proposed terms only, never transfer review authority or passing observations as fresh proof. Historical
      imports remain historical. Keep enforcement disabled until all write paths are covered.

### Phase 3 · Review at claim time · A3 `046vt9doo`

- [x] Use one eligibility decision for execution, with specific reasons for missing review, conflicting revision or goal.
      Keep dependency eligibility, explicit epic claims and existing external gate semantics distinct. Return the reviewed
      revision in the start receipt. Keep the contract readable through `show`.
- [x] Check direct start, offline, takeover, staged needs, batch, epic cascade and PR auto-claim. Validate the whole
      proposed claim set before arbitration or PR creation and recheck the revision under the write lock. A stale review
      refuses without a new claim. Explain any PR already created in a race using the existing recovery path. Preserve
      claims in flight before adoption.

### Phase 4 · Record results · A4 `046vt9dsh`

- [x] Add an observation to the evidence flow. Record the check reference, actual result, pass or fail, actor and proof
      reference. Support one submission for multiple checks. A passed checkbox alone is insufficient. A manual check may
      cite a document location or attached report. Never execute supplied commands. Keep jj change IDs and Git ancestry
      checks.
- [x] Match results to the selected evidence and resolved commit, or the explicit non-code delivery. Reopening, replacing
      terms, retracting proof or rewriting the cited commit requires fresh affected results. Keep earlier attempts readable.
      Show missing or failed checks and refuse until all pass. Repeat success is idempotent.
- [x] Test direct and batch completion, delivered-by, repair and takeover. Preserve explicit historical, superseded and
      quoted exceptions as visibly distinct dispositions, never verified passes. Missing or malformed facts fail loudly. A
      failed row must leave a bulk operation untouched.

### Phase 5 · Close the right items · A5 `046vt9duu`

- [x] After R3 and R5, apply the same decision in PR preflight, merge, offline land, repair, divergence acceptance and
      automatic parent completion. An epic with terminal children awaits its own checks. A goal stays open. Count closed
      children separately from delivered ones.
- [x] Check a union with a shared need and all three roles. A partial contribution may merge as `remains`. Only `closes`
      promises acceptance. A known missing result blocks that promise before merge. A race after merge produces a named
      pending item. Retry after observation finishes it exactly once. Imported forge text cannot attest a check.

### Phase 6 · Resume without guessing · A6 `046vt9e1e`

- [x] After R4, show scope, outstanding checks, proof and next action on explicit reads. Keep compact surfaces to counts and
      IDs. Reuse triage, plan status and the existing stale and pending reports. Keep bounded hooks free of bodies and
      commands from items. Include a valid claimed epic without calling it a contradiction.
- [x] Simulate two sessions with a release, a discovery, a partial PR, an actual blocker and a changed revision. The second
      agent can identify the next missing result and the excluded work from the ledger alone. No auto-release, background
      reminder service or idle timeout that changes ownership.

### Phase 7 · Decide from five trials · A7 `046vt9e2q`

- [x] Run each row in a disposable ledger, starting the second session without chat history. Log exact commands, item IDs,
      expected and actual outcome, extra interactions and proof IDs. Include one real Qew maintenance slice from the review
      in the trial if implemented. Keep the fixed five cases.

| Case | Required observation |
| --- | --- |
| Broad goal plus finite census | Only the census is offered. A zero-hit result still delivers a report. |
| Manual checklist | One missing result refuses. Two inspected locations finish once with stated non-code proof. |
| Code delivery | Ancestry alone refuses. Matched observation passes. A reopen and changed commit need fresh proof. |
| Scope drift | Independent discovery does not block. A real blocker does. The next session resumes from the recorded gap. |
| Epic and partial PR | Remains stays open with no false completion hint. A finite epic awaits its own check. A goal survives its last child. |

- [x] Recommend adoption only if all five match, legacy walks and the full gate pass, and normal single-check work needs no
      separate human approval or standalone review write. Otherwise report the failing rows and recommend holding the
      rollout. The report itself finishes the trial either way.
