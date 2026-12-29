# Compatibility

> For: anyone choosing a Controller or a Workflow release. Last checked with: Controller 1.19.1; Workflow 2.6.0, 2.7.0, 2.8.0, 2.9.0, 2.9.1, 2.9.2, 2.10.0, 2.11.0, 2.12.0, 2.13.0, 2.14.0, 2.15.0, 2.16.0, 2.18.2, 2.18.5, 2.18.6, 2.18.7, 2.19.1, 2.19.2, 2.20.0, 2.21.0, 2.22.0, 2.23.0, 2.24.0, 2.25.0, 2.25.1, 2.25.2, 2.25.3, 2.25.4, 2.25.5, 2.25.6, 2.25.7, 2.26.0, 2.27.0, 2.28.0, 2.29.0, 2.29.1, 2.29.2, 2.29.3, 2.29.4, 2.29.5, 2.29.6, 2.29.7, 2.29.8, 2.29.9, 2.29.10, 2.29.11, 2.29.12, 2.29.13, 2.29.14, 2.29.15, 2.29.16, 2.29.17, 2.29.18, 2.29.19, 2.29.20, 2.29.21, 2.29.22, 2.29.23, 2.29.24 and 2.29.25.

This page is the one place that says which Controller release admits which
Workflow release. Other pages and other repositories link here instead of
repeating the table.

## Which Controller admits which Workflow

| Controller | Workflow releases admitted | How |
|---|---|---|
| 1.7.0 and later | 2.5.1 and 2.6.0; 2.7.0 and any later release that ships the protocol (2.8.0, 2.9.0, 2.9.1, 2.9.2, 2.10.0, 2.11.0, 2.12.0, 2.13.0, 2.14.0, 2.15.0, 2.16.0, 2.18.2 and 2.18.5 are checked; 1.7.1 is the first release that accepts a `warn` check) | 2.5.1 and 2.6.0 by exact release, in legacy mode; every other release by capability, in protocol mode |
| 1.3.0 to 1.6.x | 2.5.1 and 2.6.0 | by exact release |
| 1.2.1 and earlier | 2.5.1 | by exact release |

Under 1.7.0 and later, a release is admitted by capability when its installation
record lists `scripts/workflow_protocol.py` and that script's `describe` answers
protocol major 1. Workflow 2.7.0 is the first release that does. Controller 1.7.0
admits 2.8.0 this way, with an advisory about action ids it does not know. Controllers 1.7.0 to 1.13.1 stop
at the 2.8 automatic gates; later releases launch `/satisfy-gate` there (see [run](run.md)). Controllers 1.7.0 and 1.7.1 both admit
2.9.0, and 1.7.0 refuses it only when `verify` reports `warn`. Workflow 2.9.1 and 2.9.2
speak the same protocol (1.2) and are admitted the same way; Controller 1.8.0 was checked
against 2.9.2. Workflow 2.10.0 and 2.11.0 speak protocol 1.3 and are admitted the same way; Controller 1.9.0
was checked against 2.10.0, and Controllers 1.10.0 and 1.11.0 against 2.11.0. Workflow 2.12.0 speaks
protocol 1.4, which adds the review round to the next-action snapshot (an additive change), and is
admitted the same way; Controllers 1.11.0, 1.12.0, 1.13.0, 1.13.1, 1.14.0 and 1.15.0 were checked against it. Workflow 2.13.0 speaks the same
protocol (1.4) and is admitted the same way; Controllers 1.13.1, 1.14.0 and 1.15.0 were checked against it. Workflow
2.14.0 also speaks protocol 1.4 and is admitted the same way; Controllers 1.15.0, 1.16.0 and 1.16.1 were checked against it (1.16.0 and 1.16.1 speak the same protocol, 1.4; CU2 and A1 were accepted on it, and the conformance tests pass). Workflow
2.15.0 speaks protocol 1.5, a minor addition (the four per-role round counts in the next-action snapshot's
`review_round`, null for an item created before 2.15.0), and is admitted the same way; Controllers 1.16.0, 1.16.1 and 1.17.0
were checked against it (protocol mode, protocol 1.5). Workflow 2.16.0 keeps protocol 1.5 (it changes only the managed
`workflow-conformance` job, which now runs the acceptance suite in four shards with a coverage check) and is admitted
the same way; Controller 1.17.0 was checked against it. Workflow 2.18.2, 2.18.5, 2.18.6, 2.18.7, 2.19.1, 2.19.2, 2.20.0, 2.21.0, 2.22.0, 2.23.0, 2.24.0, 2.25.0, 2.25.1, 2.25.2, 2.25.3, 2.25.4, 2.25.5, 2.25.6, 2.25.7, 2.26.0, 2.27.0, 2.28.0, 2.29.0, 2.29.1, 2.29.2, 2.29.3, 2.29.4, 2.29.5, 2.29.6, 2.29.7, 2.29.8, 2.29.9, 2.29.10, 2.29.11, 2.29.12, 2.29.13, 2.29.14, 2.29.15, 2.29.16, 2.29.17, 2.29.18, 2.29.19, 2.29.20, 2.29.21, 2.29.22, 2.29.23, 2.29.24 and 2.29.25 also keep protocol 1.5 (2.17.0 adds the
optional backlog file, 2.18.0 the harness-neutral command files, 2.18.1 to 2.18.7 are fixes and speed-ups: 2.18.4 shortens
the conformance job, 2.18.5 and 2.18.6 stop a live same-worktree owner reclaiming a takeover's guard, 2.18.7 adds a checkpoint-start release function with no command yet and ends the 2.18.6 fork-test orphan; 2.19.0 adds the user-only `/release-checkpoint-start` command, which no automatic step uses, 2.19.1 only adds test pins and 2.19.2 only fixes the accuracy of documents and two refusal messages, 2.20.0 adds the read-only retention report `scripts/workflow_retention.py report`, 2.21.0 adds its `archive <id>` command, a dry run by default whose `--apply` writes a verified archive outside the repository, 2.22.0 adds `remove <id>`, a dry run by default whose `--apply` deletes an archived item's review folder only after verifying it against the archive, 2.23.0 adds the user-only `/archive-finished-item` command, 2.24.0 adds the retention prune engine, 2.25.0 adds the user-only `/prune-archives` command, 2.25.1 makes a stat error in the retention engine a coded refusal instead of a traceback, 2.25.2 polishes the retention documents and tests with no behaviour change, 2.25.3 makes the pull-request check judge take the latest run of each check, so a green re-run clears an earlier failure, 2.25.4 fixes a zero-time spelling edge case of that judge, and 2.25.5 and 2.25.6 together make the retention engine refuse with a coded error, instead of a traceback, when an input cannot be read: a state file that is not valid UTF-8, a link whose target cannot be read, a path under `.ai-review` that is not valid UTF-8, and an unreadable sub-directory the report now names more exactly; the Workflow's release notes for 2.25.5 and 2.25.6 do not say which of the two made which change, and both keep protocol 1.5, and 2.25.7 makes an `UnclassifiedPathError` name the undeclared path, the artifact-declaration file that must list it and the sanctioned route, qualified by stage and phase, while what is refused, the exception class and the exit codes are unchanged; the Workflow's release notes for 2.25.7 say only "Workflow release 2.25.7", so this is read from the update's diff, which changes no protocol field, row, action or envelope key and only the release string, and 2.26.0, a minor release, adds the read-only plain command `python3 scripts/workflow_state.py --acceptance-gate <work_item_id>`, which prints the acceptance gate's evaluation (the missing Optional-finding dispositions by key with the skeleton to copy, the blockers and one `ready` answer) and which `/satisfy-gate acceptance` now names; the Workflow's release notes for 2.26.0 say only "Workflow release 2.26.0", so this is read from the update's diff, which changes no protocol operation, field, row, action or envelope key and only the release string in `workflow_protocol.py`, and leaves the gate's rules, refusals, commits and trailers as they were, and 2.27.0, a minor release, adds the plain command `python3 scripts/workflow_state.py --satisfy-acceptance <work_item_id>`, which makes the acceptance stage's phase and registry check and then runs the same state transaction (`satisfy_acceptance_gate`) in one process, prints exactly `{record, trailer}`, and on a refusal prints one JSON object and exits 1; `/satisfy-gate acceptance` now names it as the plain command after the 2.26.0 `--acceptance-gate` report; the Workflow's release notes for 2.27.0 say only "Workflow release 2.27.0", so this is read from the update's diff, which changes no protocol operation, field, row, action or envelope key and only the release string in `workflow_protocol.py`, and states that the new flag writes state through `state_transaction` and is not a protocol operation, and which leaves the gate's rules, refusals, commits and trailers as they were, 2.28.0 adds the plain command `python3 scripts/workflow_state.py --write-findings-record <work_item_id>`, which writes the completed item's findings record file and no state, 2.29.0 adds `--commit-gate-policy-floor <work_item_id>`, which commits the gate-policy floor after the completion commit, 2.29.1 changes no flag and moves a phase guard into the completion (`CompletionPhaseNotReachableError`), 2.29.2 makes `--finding-dispositions` and the acceptance report answer a malformed state or registry with one JSON object instead of a traceback, and 2.29.3 is a wording pass over the plain commands; none of the five changes a protocol operation, field, row, action or envelope key, and the new flags are not protocol operations, as the protocol document's section on protocol 1.5 records; the Workflow's release notes for 2.29.4 to 2.29.22 say only "Workflow release 2.29.N", so the following is read from each update's diff and commit titles, and in every one of them `workflow_protocol.py` changes only its release string, so no protocol operation, field, row, action or envelope key changes and the protocol stays 1.5: 2.29.4 makes the retention engine name an unreadable path and keep the right refusal instead of a traceback or a wrong directory; 2.29.5 makes the acceptance gate report name an ambiguous stored pull-request head instead of ending in an error; 2.29.6 gives the implementation bundle's test record and summary a section per revision and per review round (and the apply commands' wording follows); 2.29.7 only adds retention tests; 2.29.8 makes the bundle-record wording of the apply commands and the `cross_device` next step say what the code does; 2.29.9 only tightens tests and adds a failed-stat retention test; 2.29.10 closes the retention index descriptor when its stat fails; 2.29.11 only strengthens tests; 2.29.12 and 2.29.13 name the true next step and the running command in more refusals of the plain commands; 2.29.14 names the takeover route in the plan-approval guard refusal; 2.29.15 and 2.29.16 only pin and tighten retention tests; 2.29.17 lets the escaped-unicode guard accept a literal backslash-u in a recorded finding; 2.29.18 copies only tracked files inside the repository into review bundles; 2.29.19 counts only pull-request reviews from reviewers with write access in the gate policy's evidence; 2.29.20 takes the reviewed head from a review in the decision state and accepts only minted plan-approval owner tokens; 2.29.21 binds the plan-approval takeover to the live journal's work item; 2.29.22 checks the plan-approval takeover evidence against the live journal before any write; 2.29.23 only changes the managed conformance job, which checks out the repository without `/rust/parity/cases/`; 2.29.24 takes `git`, `gh`, `zstd` and the other programs only from absolute folders of `PATH` outside the repository, and lets the retention commands tell whose an archive is; both change only the release string and how programs are started in `workflow_protocol.py`; 2.29.25 gives the Python programs that `prepare-ai-review.sh` starts the folder of the Workflow's modules, also when `PYTHONSAFEPATH` is set, and changes only the release string in `workflow_protocol.py`) and are admitted the
same way; Controller 1.18.0 was checked against 2.18.2 and Controller 1.19.0 against 2.18.5 and Controller 1.19.1 against 2.18.6 and 2.18.7 (protocol mode, protocol 1.5). The functional tester's sandbox layout does not depend on a Claude build's write-precedence rule, so a build, 2.1.304 and later included, is admitted once `workflow-controller verify-claude` has recorded it. That layout keeps the tester's writable folders outside the clone, behind links the Controller makes, so no write allowance lies below a denied path (resolved through links too). Controller 1.12.0
reads that review round for its review round cap; on an older Workflow it counts the round from its own
job records instead. Controller 1.17.0, which adds the local and external round caps, reads the four per-role counts
(protocol 1.5) and applies each cap to its own count; without them (a Workflow before 2.15.0, or an item with
null counts) it falls back to that single round, checked against the external cap. Controller 1.18.0 and later run the functional review themselves at row 38e (`functional.evidence.external`) under an automatic acceptance gate; they were checked against the vendored Workflow 2.12.0 tree's row 38e answers and need `bubblewrap`, `socat` and a verified native `claude` build (1.18.0: Claude Code 2.1.303) on the host for the tester's sandbox (without them, or with a build that is neither built in nor recorded by `workflow-controller verify-claude`, the step stops at `functional_tester_unavailable`; the recorded digests are per runtime root). Earlier Controllers stop at row 38e. Controller 1.14.0 and later no longer refuse a value a protocol 1.x minor release adds to a closed enum of an answer: it is
advisory, ignored or a stop, by a rule per enum location (a blocked gate before any launch for an action id, worker role or disposition; a `FAILED` job with the evidence reason `workflow_unknown_value` for a reconcile class or record stage) (see
[automation](guide/automation.md#protocol-mode-workflow-27-and-later)); only a protocol major change is refused.
Controller 1.7.1
accepts the Workflow's `warn` check status as advisory: `explain` shows it and nothing is
refused. An undefined status is still refused with exit 20. The advisory lists the action ids it cannot launch (`acceptance.satisfy`,
`implementation.satisfy`, `plan.satisfy` and `pr.apply_review` for 1.7.1 itself; Controllers 1.14.0 and later launch the three `/satisfy-gate` gates and so list only `pr.apply_review`, and none after the pull request defect loop) and any invented id, and
stays silent for the four gates it never launches. Controller 1.7.0 refuses `explain`,
`step` and `run` (exit 20) on a repository whose `verify` reports `warn`: for example an
unadopted gate policy file, or, while it is the newest adoption, one that lowers a gate.
Upgrade to 1.7.1. Workflow 2.29.24 needs Controller 1.35.3 or later: with an earlier one, the regeneration of
the review bundle after a Codex job stops with `GATE_BLOCKED` (`carry_bundle_regeneration_pending`), so update the
Controller first. Workflow 2.29.25 repairs that place in
`prepare-ai-review.sh`, but it was checked with Controller 1.35.3 only: use 1.35.3 or later with it too. Any other release
is refused: 2.5.0 and 2.6.1 as not validated, a release older than the 2.5
line as outside the supported lines, a newer release with no protocol script as
`no_protocol`, and one whose protocol is not major 1 as
`unsupported_protocol_major`.

This repository itself runs Workflow 2.29.25, with automatic gates, since the move of 2026-12-29, made with no work item in flight. It ran 2.29.24 from 2026-12-28, moved in the same way, and 2.29.22 from 2026-12-11, also moved with no work item in flight, so that the Rust port's shadow comparison, which mirrored that release, counted this repository's runs. It ran 2.29.3 from the pull request of work item W1 (2026-11-14), which ran the move through the Manager at `IMPLEMENTING`, between checkpoints (see [W1](items/workflow-controller-w1.md)), 2.27.0 from 2026-11-06, 2.26.0 earlier that day, 2.25.7 from 2026-11-05, 2.25.6 earlier that day, 2.25.4 from 2026-10-31, 2.25.2 earlier that day, 2.25.1 from 2026-10-30, 2.25.0 from 2026-10-28, 2.24.0 and 2.23.0 earlier that day, 2.22.0 from 2026-10-27, 2.21.0 the day before, 2.20.0 earlier that day, 2.19.2 from 2026-10-25, 2.19.1 earlier that day, 2.18.7 from 2026-10-24, 2.18.6 earlier that day, 2.18.5 from 2026-10-23, 2.18.2 from 2026-10-22, 2.16.0 from 2026-10-19, 2.15.0 earlier that day, 2.14.0 from 2026-10-18, 2.13.0 earlier that day, 2.12.0 from 2026-10-16, 2.11.0 from 2026-10-15, 2.10.0 from 2026-10-13, 2.9.2 from 2026-10-11 and 2.9.0 from 2026-10-09, after the milestone
that vendored that release's test tree, and skipped 2.9.1.

## What admitted means

A target is admitted when Workflow Manager verifies its installation and the
release recorded in `.workflow-manager/installation.json` is one the Controller
admits. Admission decides what the Controller reads from the Workflow and what
it asks the Workflow's own queries. It does not change the Workflow's rules.

A target on 2.5.1 behaves under 1.3.0 and later exactly as it did under 1.2.1.

To see what a Controller makes of a repository, run:

```
workflow-controller inspect .
```

It prints the Workflow release it admitted, or why it refused.

## Pinned scripts for exact releases

For a release admitted by exact release that answers its own queries, the
Controller runs only the bytes of that release. It checks the SHA-256 of the two
scripts it reads before it runs anything, and refuses on a mismatch. Release
2.5.1 has no queries, so it has no digests. For 2.6.0 they are:

| Script | SHA-256 |
|---|---|
| `scripts/workflow_state.py` | `f57b8c36d15a3e7b50085712e74e9337a93196a1411fc279ee6d0a0dcc2f0688` |
| `scripts/workflow_fingerprint.py` | `7e7fd9706e431d4c8676c3fa3b47b5c60e12e17ea90c50484fd3ad0aaf0b6092` |

A test keeps this table equal to the digests in the Controller's code.

## Downgrading after a review job

With `reviewer.harness` set, 1.10.0 writes a review job record into the runtime's `jobs` directory with job `schema_version` 2. Controller 1.9.0 and earlier refuse such a record (`unknown_schema_version`) instead of misreading it, so a runtime that holds one cannot be read by 1.9.0. If a review job is not settled, `resume` it with 1.10.0 first, then downgrade. Records written by 1.9.0 (version 1) stay readable by 1.10.0. The settings file is table generation 6; a 1.9.x Controller sharing it warns about the unknown `reviewer` section and ignores it.

## Routing a harness

Since 1.21.0 a routing entry may name a `harness` and the command line gains
`--role-harness`. The settings file is table generation 15 (generation 16 since 1.22.0, below); a Controller before
1.21.0 sharing it warns once about the unknown `harness` key and ignores it, its
`settings clean` refuses, and a `--routing-config` file with `harness` is
refused by it. This release accepts `claude-code` for every routing role and
`codex` for none, and refuses any other pair at load (exit 20, before a job
record exists). Since 1.26.0 `codex` is also accepted for `functional-tester`
(with `gpt-6.1-sol` and an effort `high` or `xhigh` named, as no Codex defaults exist), so a file holding that
pair is valid for it and refused by 1.25.0 and earlier: update the Controller or remove the entry. Since 1.27.0 a `functional-tester` fallback chain is walked before the spawn, and the Codex tester is proven end to end by one real functional round on `codex-cli 0.163.0` (see the [automation guide](guide/automation.md)). A same-provider review record's `worker_route.harness` reads `claude-code`
since 1.21.0 (it read `claude`); a reader that matched the old value needs the
new one.

## Upgrading to 1.22.0

Each harness adapter now declares the models and efforts it supports, and a route
whose model or effort the chosen harness does not declare is refused at the next
`run` or `step`, before any job record is written. Until 1.21.x a routing file or
settings file could name any model or effort and the `claude` CLI was the
authority; these configurations are newly refused:

- a model the harness does not declare (for `claude-code`: anything but
  `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`, `claude-fable-5-1`,
  `opus`, `sonnet`, `haiku`), including the built-in default of a role routed to a
  harness that does not declare it;
- an effort the harness does not declare (for `claude-code`: anything but `low`,
  `medium`, `high`, `xhigh`, `max`).

The refusal is exit 20 with a message such as `role 'review-plan' routes the model
'gpt-5' to the harness 'claude-code', which declares [...]`, followed by the source
of the model, the effort and the harness. The fix for a model is to add it to the
`harness.models` entry of the settings file (there is no command), the
`models` key of its `harness` section:

```json
"harness": {"models": {"claude-code": ["your-model-name"]}}
```

An unsupported effort is changed in the routing; no setting adds an effort. The
settings file is table generation 16: the fill adds `"harness": {"models": {}}`, and a
Controller before 1.22.0 sharing the file warns about the unknown key, ignores it,
and its `settings clean` refuses.

## Shell aliases and worker commands

Since 1.10.0 a worker is told to use `command rm -f` and `command cp -f` in background commands, so an `rm -i` or `cp -i` alias in the operator's shell cannot make it wait for an answer. A script of your own that a worker runs needs the same.

## Where the design is recorded

- [ADR 0006](adr/0006-workflow-release-admission-and-per-release-contracts.md):
  admission by exact release and per-release contracts.
- [ADR 0010](adr/0010-orchestration-protocol-admission-by-capability.md):
  admission by capability.
- [ADR 0013](adr/0013-review-only-harness-seam.md): the review-only harness
  seam and the review job record.
- [Moving a target to another Workflow release](update.md#move-a-repository-to-a-newer-workflow): the steps.
- [Release history](release-history.md) and the [glossary](glossary.md).
