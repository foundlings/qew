# Qew 7.3.0 acceptance trials

Five of five cases in the [pilot plan](agent-acceptance.md) matched their expected outcomes at
jj change `zxynxkql`. Each case started with a disposable schema 10 ledger. Each command ran in a fresh
process. The PR case used the local HTTP fake. To inspect the exact arguments, JSON inputs, output and
refusals, run `qew item extract 046vt9e2q trial-record` and open `trial-record/acceptance-trials.txt`.
The IDs below belong to the fixtures. Each ledger passed `qew check`.

| Case | Expected | Observed |
| --- | --- | --- |
| Goal and inventory | Offer only the census. Deliver a report even at zero. | Starting A refused. Task `046vyccb7` was ready. Searching the release candidate with `rg -l 'cmd_items\.ledger_for' src/qew -g '*.py'` returned zero files after the factory move (`kmmkmrkx`). The agent cited line 1 of report.md. A stayed open. |
| Manual | Refuse partial coverage and finish once. | For `046vychah`, the installation command on line 1 of GUIDE.md left check 2 outstanding. The verification command on line 2 satisfied it. Repeating completion produced one completion event. |
| Code | Require current observations, including after reopening. | Ancestry alone failed for `046vycpdp` on both `1330c0c60808` and `9e9a793690ef`. Each passed with a fresh observation of the fixture value. Separate jj walks also invalidate results after a rewrite of the same change. |
| Scope drift | Resume with the actual blocker and leave the discovery independent. | A second actor recovered the missing check for `046vyd1ds` from the ledger. Start refused until `046vyd401` finished. The original then finished while discovery `046vyd399` stayed open. |
| PR and epics | Preserve partial work and require the finite epic's own proof. | PR 5 preflight refused missing results for `046vydfad`, then passed after observing Blue on `034ab173f36b`. Ledger-only preflight warned that the remote head was unavailable locally. Offline landing with the explicit head completed that delivery and left `046vydfbb` claimed. B waited for manual proof. Goal A stayed open. |

## Cost and recommendation

One extra read, `qew plan review ITEM`, yielded the revision for `qew start ITEM --reviewed REV`.
Recording `--pass-check 1 "actual result"` alongside `qew evidence ITEM --change ID` took no extra write.
A manual check used `--proof "location"` and a reason with `complete --no-commit`. A failed check can be
recorded with `--fail-check`. A new session can read `qew show ITEM --json` and inspect
`acceptance.next_action`. No separate approval was needed.

Adopt explicit agreements on opted-in ledgers after the full gate. Keep schema 9 as the default.
Upgrade all readers and writers before choosing advisory or required at migration. Advisory lets a team
try the workflow on selected items. Both modes enforce agreements once recorded. A reasoned exception
stays out of execution until amended. A migration retry cannot switch the chosen policy.

These trials establish the mechanics. Whether the check bounds the work well enough to quote a price
still requires judgment. Ask which inputs count, what to inspect, and which result ends the job.
