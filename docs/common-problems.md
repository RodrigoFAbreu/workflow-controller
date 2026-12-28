# Common problems

> For: anyone whose run stopped and wants the quick fix. Last checked with: Controller 1.7.1; Workflow 2.6.0, 2.7.0, 2.8.0 and 2.9.0.

Start with `workflow-controller explain <repo>`. It is read-only, exits 0 (but refuses with exit 20 when the repository is not admitted, as on an unmanaged one, and under Controller 1.7.0 also when `verify` reports `warn`), and prints the pending job files with the command that clears each one, the next decision with its evidence and, at a gate, exactly what a person must do. Each entry below is the symptom, the one-line fix and where the detail is. What each exit status means is in [exit codes](exit-codes.md); the long account of every stop is the [troubleshooting guide](guide/troubleshooting.md).

## The run stopped and exited 10

Not a failure: it is a [gate stop](glossary.md#gate-stop), the Controller waiting for you. Run `workflow-controller explain <repo>`, do what it says, then run again. See [run](run.md#steps).

## The run stopped at a Workflow 2.8 automatic gate

Controller 1.7.0 to 1.13.1 report `workflow_unknown_disposition` here and show the action (`plan.satisfy`, `implementation.satisfy` or `acceptance.satisfy`) but no command to run: run `/satisfy-gate plan|implementation|acceptance <id>` yourself in a Claude session, or update the Controller. Later releases launch it themselves; a refused validation (a requirement unmet) is a stop with no progress, and `explain` shows the unmet requirement. At acceptance, `explain` may first report `functional_evidence_needed` (record the functional result) or `pr_evidence_needed` (push the pull request, wait for its checks, then run `/satisfy-gate acceptance <id>`), or you can set `gates.acceptance.human: true`, commit the file, run `/adopt-gate-policy` in a Claude session, and accept with `/accept-milestone`. See [run](run.md#steps), which has an example command. To switch the repository to human gates, see the Workflow's [gates page](https://github.com/RodrigoFAbreu/workflow/blob/main/docs/gates.md), commit the policy file (`docs/ai-workflow/GATE_POLICY.json`) and run `/adopt-gate-policy` in a Claude session (see the next entry and the [gate policy reference](https://github.com/RodrigoFAbreu/workflow/blob/main/payload/docs/ai-workflow/GATE_POLICY.md), which explains when to commit and adopt it).

## The run refuses with "protocol verify gave an answer outside the protocol" and `'warn'` (exit 20)

Fixed in Controller 1.7.1: it treats a `warn` check as advisory, so `explain`, `step` and `run` carry on and `explain` shows the check's detail as a `verify <check>: warn: ...` line. Later releases treat a status or other value a protocol 1.x minor release adds as advisory, or, where a decision depends on it, stop: an unlisted action id, worker role or disposition is a blocked gate before any launch (`workflow_unknown_action`, `workflow_unknown_worker_role`, `workflow_unknown_disposition`), and an unlisted reconcile class or record stage, which arrives after the worker ran, ends the job `FAILED` with the evidence reason `workflow_unknown_value`; only a protocol major change is refused with exit 20. Controller 1.7.0 does not know `warn`: the Workflow's `verify` reported a check as `warn`, so it refuses `explain`, `step` and `run` (`inspect` still works); upgrade to 1.7.1 or later. The `warn` itself has a cause to clear: for example, the gate policy file (`docs/ai-workflow/GATE_POLICY.json`) is present, committed or not, and not adopted yet. Commit the policy file, then run `/adopt-gate-policy` in a Claude session (the timing advice is under Human gates in [run](run.md#steps)). Some causes are not cleared by adoption. To see which one, run `python3 scripts/workflow_protocol.py --protocol-major 1 --repo-root . verify` in the repository and read the `gate_policy` check's detail.

A lowered gate is such a cause. While an adoption that lowers a gate (for example, switching a gate back to automatic) is the newest adoption, Workflow 2.8.0 and later report `warn`; Controller 1.7.1 shows it and carries on, and 1.7.0 refuses. The warning stays until a later adoption that lowers nothing becomes the newest. Do not adopt again only to hide it: the Workflow treats the warning as the expected signal of a lowered gate. See the [gate policy reference](https://github.com/RodrigoFAbreu/workflow/blob/main/payload/docs/ai-workflow/GATE_POLICY.md) and [compatibility](compatibility.md).

## The run exited 16

`run` reached `--max-steps` with work still outstanding. Run it again, or raise `--max-steps`. See [run](run.md).

## A step refuses because of a pending job (exit 20)

A previous [job](glossary.md#job) was never reconciled. Run `workflow-controller resume <repo>`. A record `resume` cannot reconcile needs `workflow-controller resume --abandon <job-id> <repo>`. See [job dispositions](guide/workers.md#job-dispositions).

## A worker failed or stopped (exit 30 or 35)

`explain` shows what was checked and why the job's expected outcome was not met. Fix what it names and run again, or finish the step by hand. The job's log, which `workflow-controller follow <repo>` and `status` point to, shows what the worker did. See [troubleshooting](guide/troubleshooting.md#common-situations).

## A Codex worker's landing was refused

This applies to every role that runs a Codex worker in a private clone: the fixture role behind the seam (H4e), the two apply roles (H4e3) and `milestone-implement` (H4f) and `milestone-implement-self-review` (H4g). The job ended `FAILED` with `reconciliation_evidence.code` `CodexLandingRefused`, a `cause` and the clone's path in `reconciliation_evidence.clone`. The commits the worker made are in that clone, nothing was landed, and the managed repository is exactly as it was, except for `landing_unverified` and `merge_left_tree_dirty` below. The mechanism is in [harnesses](guide/harnesses.md#a-codex-workers-private-clone-and-its-landing). By cause:

- `managed_branch_moved`, `managed_tree_not_clean`: the managed branch moved, or the tree gained a change, between the clone and the landing. Put the repository back (commit or discard the change) and run again. A file ignored only through your own global ignore file (`~/.config/git/ignore`) counts as untracked here, because the Controller reads with a scrubbed environment; ignore it in the repository's `.gitignore` or `.git/info/exclude` instead.
- `runtime_inside_managed`: the runtime root is inside the managed repository. Keep it outside, for example with `--runtime-dir` on a path elsewhere.
- `managed_hooks_configured`: the managed repository's configuration defines a Git hook (`hook.*`). Remove it for the run.
- `clone_git_changed`, `extra_refs`, `sandbox_breach`: the worker changed the clone's `.git` (hooks, config, a link, alternates), made a tag, branch or stash, or the launcher judged the run a breach. Inspect the clone; the Controller lands none of it.
- `not_a_descendant`, `merge_commit`, `too_many_commits` (more than 200), `submodule`: the worker's commits are not a linear stack of at most 200 commits on the base without a submodule. Rework them in the clone or by hand.
- `fetch_failed`, `tip_moved`, `would_overwrite_ignored`, `fast_forward_failed`, `landing_error`: Git refused the fetch or the fast-forward, the clone's tip moved after it was checked, or the move would overwrite an ignored file in the managed tree. The record's `message` carries Git's words. The managed repository is unchanged.
- `landing_unverified`: the managed branch moved, or cannot be shown unmoved (`moved` is `true` in the landing block). Look at `git log` and the tree before anything else; nothing was repaired. One ordinary way to get here: a commit that removes a path from `.gitignore` lands, and the files it stops ignoring are then untracked, so the check after the move fails.
- `merge_left_tree_dirty`: the branch is still at the base but a failed merge left the worker's content in the tree and the index (the paths are in the landing block's `dirty` list). This is also why the next job refuses with `managed_tree_not_clean`. Clear it with `git restore --staged --worktree .` in the managed repository. If the merge was killed by the Controller's Git timeout, it may have left `.git/index.lock`: remove that file first, because the restore cannot run while it exists.
- `landing_interrupted`: the Controller was lost during the landing, before the branch moved. `resume` landed nothing and deleted any leftover `refs/controller/landing/<job id>`.
- `landing_unreadable`: the record's `clone` or `landing` block or the repository could not be read when `resume` looked, so whether the branch moved is not known (`moved` is `null`). `resume` touched nothing in the repository, so a leftover `refs/controller/landing/<job id>` stays. Fix what could not be read, look at `git log`, and delete that ref by hand if it is there.

A refused landing keeps its clone. If `clone_removed` is `true` in the landing block and `clone` is `null`, the clone is not on disk (an earlier recovery or you removed it) and there is nothing to remove. Otherwise remove it with `rm -rf` of the exact path in `reconciliation_evidence.clone` (Git's object files are read-only, so name the path; do not glob). Any other job that leaves a clone on disk, a `FINISHED` one included, names it the same way, with the code `CodexCloneKept` when it has no evidence of its own. There is no `runtime` command to do it and no retention. A landing whose ref could not be deleted afterwards keeps its outcome, with `ref_left: true`, the ref's name in `ref` and the command in `message`; delete it with `git update-ref -d refs/controller/landing/<job id>` in the managed repository.

If `.git` or the managed root is removed under a `COMPLETED` Codex record, `resume` and `resume --abandon` both refuse (`NotARepositoryError` on the command, `GitDirectoryUnresolvableError` in the job layer) and write nothing. Removing the directory does not make `--abandon` run. Restore `.git`, or the repository at the same path, and run `resume --abandon`. If the repository is gone for good, remove the record file and the kept clone by hand.

## A Codex checkpoint was refused (`surface_touched`, `state_touched` or `managed_*`)

This applies when `milestone-implement` is routed to `codex` ([harnesses](guide/harnesses.md#the-checkpoint-role-on-codex)).

- `surface_touched` (the job ended `FAILED`, `CodexLandingRefused`, clone kept): the worker's commits change a path under `scripts/`, `.workflow-manager/`, `.claude/` or `.codex/`, or the root `.mcp.json` (a deletion counts), add or change a symbolic link, flip a file's mode or leave a diff the Controller cannot read. The evidence lists up to 50 paths. Nothing reached the managed branch. Read the clone named in `reconciliation_evidence.clone`; a change to those paths is made by you, not by a worker. Remove the clone (`rm -rf` of that exact path) and run again, or route the role to `claude-code`.
- `state_touched`: the worker's commits change `docs/ai-workflow/WORKFLOW_STATE.json` outside this work item's checkpoint fields (`checkpoints`, `current_checkpoint_id`, `last_completed_checkpoint_id`, `phase`, `state_revision`, `last_transition`), change another item's entry or a top-level key, or leave a file that is absent, unparseable or too large. Handle it as `surface_touched`.
- `managed_tree_not_clean`, `managed_claim_present`, `managed_claim_unreadable`, `managed_amendment_open`, `managed_amendment_stale`, `managed_amendment_conflict`, `managed_amendment_lagging`, `managed_amendment_unreadable`: refused **before** the clone was made (`WorkerNotStarted`), so nothing is left. Each names its remedy: commit or reset the managed tree's own uncommitted work; resume or release the claim with the Workflow's commands; finish the amendment and merge its approval, or merge the resolved one (`managed_amendment_conflict` also names an older linked worktree whose `HEAD` resolves the amendment differently: discard that approval there and merge the recorded one; for `managed_amendment_lagging`, finish or discard the amendment in the older linked worktree, or merge the Workflow update into its branch); or repair the claim or witness by hand. Routing the role to `claude-code` avoids all of them.
- A job that ended `FAILED` with `reconcile_invalid` after a Codex checkpoint landed: `state_touched` limits which state fields a checkpoint changes, not their values, and the Workflow's `reconcile` judged the landed state invalid (for example a wrong `phase` or checkpoint id). The clean clone is already removed, so read the landed commits in the managed repository (`git log <base>..HEAD -- docs/ai-workflow/WORKFLOW_STATE.json` on the managed branch, `<base>` the job record's `codex_worker.clone.base`), restore `docs/ai-workflow/WORKFLOW_STATE.json` from the base commit with the Workflow's own commands or `git`, and run again.
- A clean checkpoint kept as `unfinished_work` in a repository that does not ignore `.ai-review/`: the clone's `.ai-review/runtime/` files count as uncommitted work. Ignore `.ai-review/` in the repository, as the Workflow's installer does ([harnesses](guide/harnesses.md#the-checkpoint-role-on-codex)).
- Worktrees that disagree on `amendment_history` are not caught by a clone, which sees one worktree and treats an absent amendment witness as no amendment. Reconcile them with the Workflow before routing a Codex checkpoint ([harnesses](guide/harnesses.md#the-checkpoint-role-on-codex)).
- A `FINISHED` job whose record has `tree_left = {reason: unfinished_work, ...}`: the commit landed, but the clone holds uncommitted work the worker did not commit. It is kept and never carried; read it, apply what you want by hand and remove the clone. With `reason: unseen_work` the clone holds something that `git status` does not show: `refs` names each ref at a commit that did not land (`git log <ref>` in the clone), `unwatched` counts tracked files marked in the index (`git ls-files -v`, a lower-case letter or `S`), `changed` counts tracked files that differ although the index says that they do not (`git update-index --really-refresh` and then `git status`), and `ignored` counts files that only an ignore rule of the worker hides (`git status --ignored`).

Every other cause of a refused landing is in [A Codex worker's landing was refused](#a-codex-workers-landing-was-refused).

## A Codex wrap-up was refused or stopped early

This applies when `milestone-implement-self-review` is routed to `codex` ([harnesses](guide/harnesses.md#the-wrap-up-role-on-codex)).

- `state_touched` with the profile named `self-review` in its message and evidence: the worker's commits change the state file outside the wrap-up's fields (`phase`, `state_revision`, `last_transition`, `implementation_revision`, `reviewed_implementation_head`), for example a checkpoint, a plan or review approval, another item's entry or a gate policy field. `surface_touched` is the checkpoint role's: a change under `scripts/`, `.workflow-manager/`, `.claude/`, `.codex/` or the root `.mcp.json`. Nothing reached the managed branch and the clone is kept; handle them as in [a Codex checkpoint was refused](#a-codex-checkpoint-was-refused-surface_touched-state_touched-or-managed_).
- `carry_member_refused` (`CodexCarryRefused`): one of the five out members under `.ai-review/<item>/current/` is a link, a special file or holds a private-key armour line in the clone. Refused before the landing, so the managed repository is unchanged and the clone is kept; remove the clone and run again.
- `managed_tree_not_clean`, `managed_claim_present` and the other `managed_*` causes: refused before the clone was made, as for the checkpoint role. A dirty tree is never carried for this role.
- `carry_bundle_regeneration_pending` with `copy_source_unsafe` in `reconciliation_evidence.regeneration`: the landing succeeded, but the bundle's `current/CONTEXT_FILES.txt` names a path outside the repository or a link, so the Controller did not run the generator. The landed commits (the generation record included) and the carried author files stay. Fix the list and run the generator by hand as the gate's text says, or ask for a new round.
- A `FINISHED` or stopped job with the item still at `SELF_REVIEWING_IMPLEMENTATION` and no `regeneration` block: a partial self-review. The worker committed the phase change (or code) but stopped before the generation record, so the Controller started no generator. Run `/milestone-implement` again; the next invocation continues from the phase.

## A Codex apply was refused (`carry_*`)

This applies when `apply-plan-review` or `apply-implementation-review` is routed to `codex` ([harnesses](guide/harnesses.md#routing-the-two-apply-roles-to-codex)). The job ended `FAILED`, and the shape of the record depends on when it was refused. A refusal **before the worker was launched** (`carry_foreign_dirt`, `carry_commit_pending_failed`, `carry_member_refused` and `carry_managed_changed` at carry in) has `reconciliation_evidence.code` `WorkerNotStarted` and the cause at `reconciliation_evidence.evidence.cause`; nothing was launched. A refusal **after the worker ran** has `reconciliation_evidence.code` `CodexCarryRefused` with the `cause`, the clone's path and `codex_carry` (the `stage` and `not_written`, the members the managed repository does not hold yet, the state file among them when the worker's entry was not carried out; a refusal found at the check, before any write, names in `not_written` only the state file, and only when it caused the refusal, so read `not_written` there as "the state file was refused", not as the list of what the worker changed). After `--abandon` or a drifted release, `codex_carry` in the evidence says the same: the abandon writes nothing, so members already written stay and the state file is the old one. By cause:

- `carry_foreign_dirt`: the managed repository has uncommitted paths outside the role's carry set (the message names them; a staged rename counts its source path as well as its destination). Commit or discard them, then run again. The Controller never carries or leaves alone a path outside the set. The plan role's set is five files: the plan, the registry, the mapping, the artifacts file and the state file. An item whose artifacts file declares more `plan_stage.protected_paths` than those (`workflow-v2-1-core` declares five, `docs/TECHNICAL_DECISIONS.md` among them) is refused by this cause when one of the extra paths is dirty, and by `carry_out_of_set` when the worker edits one: apply that item's plan or review change by hand.
- `carry_commit_pending_failed`: the implementation role's pending feedback entry could not be committed through the Workflow's writer, or the commit is not the only step on the branch. Look at `git status` and `git log`, finish the commit with the Workflow's own command, then run again.
- `carry_member_refused`: a carried path is a symbolic link, a special file, a submodule, outside the repository, a credential-like name, over the size bound or holds a private-key armour line, or a carried-out member went missing from the clone. The `detail` names the check; fix or remove that path. (A hardlink is not refused: its bytes are copied, and the managed file is replaced by a rename, never written through.)
- `carry_unexpected_commit`, `clone_git_changed`, `carry_index_changed`: the worker made a commit, ref or tag in a clone that should have none (the plan role), changed the clone's `.git`, or changed the intent-to-add set. Nothing was carried out. Inspect the kept clone; do not copy from it blindly.
- `carry_out_of_set`: the worker changed a file outside the carry set (a staged rename out of the set counts: its source is checked as well as its destination), including a plan-stage protected path the item's artifacts file declares beyond the five carried files (see `carry_foreign_dirt`). Nothing was carried out. The clone is kept so you can see what it changed.
- `carry_state_foreign`: the worker's state file changed something other than this work item's entry, or is not a state document. Nothing was carried out.
- `carry_managed_changed`: a member of the managed repository, or this work item's own entry of the state file, changed while the worker ran, or between the Controller reading it and recording it as the carried-in copy (someone else edited it; this item's entry is checked even when the worker did not change the state file; another item's entry changing is kept and is not a refusal). A refusal at carry in wrote nothing and kept no clone: run again once your own edit has settled. A change found at the check writes nothing, and `codex_carry.not_written` then names only the state file when it caused the refusal (a changed plan or registry member that caused it is not listed there). A change found when `resume` finishes an interrupted carry out, before its outstanding writes, writes nothing more, and so does a write that failed part-way. Nothing already written is undone; `resume` finishes a carry out that was interrupted at a member boundary, and a member someone else changed must be reconciled by hand from the kept clone (a carry out has one).
- `carry_clone_gone`: the clone was removed before the carry out finished. The evidence names the members not yet written; redo the apply for them.

A refusal after the worker ran keeps the clone; remove it with `rm -rf` of the exact path in the evidence once you no longer need it.

## A routed apply stopped at `carry_bundle_regeneration_pending`

The Codex apply succeeded and its files are in the managed repository, but the Controller did not regenerate the review bundle, so the lane stops at its own gate (the job is `GATE_BLOCKED`). The Controller runs the managed `scripts/prepare-ai-review.sh` itself when its checks pass ([what it runs](guide/harnesses.md#what-the-controller-runs-after-a-landing)); this gate now means one of its checks refused, or the generator failed. The gate text and `reconciliation_evidence.regeneration` name the `cause` and the `detail`:

- `surface_landing_touched`: the implementation role's landed range touched `scripts/` or `.workflow-manager/` (the detail names each path and status letter). Read the range (`git log -p <carry base>..<landed head>`, both in `reconciliation_evidence`). If the change is wrong, revert it; if it is intended, it is the Workflow's to update (`workflow-manager`), not a worker's. The generator is not the only thing that runs the landed `scripts/`: `explain` and every later Controller step also run the Workflow's queries over them, checked only against the committed `.workflow-manager/installation.json`, which the landing can edit together with a script. Restore or verify `scripts/` and `.workflow-manager/` before you run any Controller step, `explain` included.
- `surface_script_modified`: a managed file of `scripts/` is not the installed release's bytes. Restore it (`workflow-manager verify .` and the update path say how) and run again.
- `surface_foreign_entry`: `scripts/` holds a file or directory the installed release did not put there (a `sitecustomize.py`, a module named like a standard-library one, a `.pyc`, a package). Look at it, then remove it.
- `surface_unreadable`: the installation record or `scripts/` could not be read or digested. Repair the record or the directory, then run again.
- `generator_not_managed`: the installation record is absent or has no managed map, or `scripts/prepare-ai-review.sh` is not among the installed release's files. Reinstall or update the Workflow.
- `git_not_isolated`: the Controller could not give the generator an isolated Git (hooks, filters, fsmonitor and transports off), so it ran nothing. The detail carries the Controller's message; fix the Git or the repository configuration it names.
- `generator_failed` and `generator_timed_out`: the generator exited non-zero or ran past 600 seconds. The detail holds a short excerpt (the exit status and at most the last 500 characters; a timeout names only the limit); the bounded 4 KiB tails of both streams are in the job record's `regeneration` block. The generator's own refusals (a missing input, a stale declaration) are yours to fix; then run the steps below.
- `copy_source_unsafe`: a changed path or a context-list line is absolute, has a `..`, is a link, or resolves outside the repository (the detail names the list or diff, the path and the reason). Remove the line or the link; nothing was copied.
- `surface_changed_during_run`: the tree or a copy source no longer passed after the generator ran. Do not trust the bundle: remove `.ai-review/<work item>/current/` and the archive, find what changed, then run again.

After you have cleared the cause, in the managed repository:

1. After an **implementation-role** landing, read the landed range first (`git log -p <carry base>..<landed head>`): the generator executes `scripts/`.
2. Run the generator the gate names: `scripts/prepare-ai-review.sh <base> plan <work item>` for the plan role, `scripts/prepare-ai-review.sh <base> post-fix <work item>` for the implementation role. A refusal ends at a gate, and `resume` leaves a gate-blocked job as it is, so it does not run the generator again: run the generator by hand. (`resume` runs the checks and the generator again only for a run that was cut off before it finished, which is not a refusal.)
3. Take the next step (the gate prints the command).

The gate holds only for the `run` that ended on it: it stores nothing. If you run again without regenerating, the stale bundle does not reach a reviewer. The Workflow's own check answers first (`bundle_unverified`, or `bundle_generation_mismatch` for the implementation stage), so the next `run` ends `GATE_BLOCKED` on that answer, launches no review and records nothing, and the remedy is the same: regenerate, then run. Behind that check, the recorder's own preconditions (`assert_local_generation_matches`, the manifest identity check and the bound-bundle check) refuse a verdict against a stale bundle, so a review that did reach them would end `FAILED` with nothing recorded.

## A Codex review ended `read_only_violated` on a clone the worker did not change

This applies when `review-plan` or `review-implementation` is routed to `codex` ([harnesses](guide/harnesses.md#routing-the-two-local-review-roles-to-codex)). After the run the Controller compares the clone with the base commit tree entry by entry, by type, executable bit and raw bytes, and a file whose bytes do not equal its blob is a change. Two attributes make Git rewrite a file at checkout in a way the comparison does not undo, so the clone differs from the base on a path nobody touched, and the verdict is discarded as `read_only_violated` (nothing is recorded):

- a path under the **`ident`** attribute (checkout expands `$Id$` to `$Id: <blob id> $`);
- a path under **`working-tree-encoding`** (checkout writes, for example, UTF-16 for a UTF-8 blob).

Line-ending conversion (`text`, `eol=crlf`, `core.autocrlf`) is not one of them: a file whose bytes equal the blob after each CRLF becomes LF is accepted, which also means an edit that changes only line endings is accepted. The refusal fails closed, nothing is accepted that should not be. Route that repository's review through a role other than the Codex review role, or remove the attribute for the review. The Controller does not compute the checkout bytes, because that needs a Git 2.40 or later and a second reading of the base's attributes.

## The command exited 45 and nothing was launched

The worktree is held: another Controller, a `run` waiting for checks or a merge, or a worker that may still be running holds its lock. Nothing is wrong. Wait, or follow the message; after a Ctrl-C or a drain timeout, `workflow-controller resume <repo>` re-attaches. See [restart](guide/workers.md#restart-resume-re-attaches) and [the drain bound](guide/workers.md#owned-processes-the-daemon-list-and-the-drain-bound).

## The command exited 17 and nothing was started

The usage budget held the job back before it started, so there is no job to resume. (A message that says a worker "reached the usage limit mid-job" is a different case: see [a worker hit a usage limit while it ran](#a-worker-hit-a-usage-limit-while-it-ran).) The message says which of two causes it was:

- **A timed pause**: the Claude or Codex window would pass its threshold (`usage.pause_at_percent`, `usage.weekly_pause_at_percent`). `run` normally waits for it by itself; `step`, or a wait longer than `usage.max_wait_seconds`, stops instead. Run again after the resume time the message names (in local time).
- **A cap**: the run or the repository has spent `usage.run_cap_percent` or `usage.repository_cap_percent`, counting work still outstanding. No reset time is waited for. Raise the cap or `--usage-cap`, start a new run for a run cap, or for a repository cap run again after the five-hour window resets, when its spending falls.

`workflow-controller usage` shows the readings and reservations. See [pausing for usage limits](run.md#pausing-for-usage-limits), [`usage`](guide/commands.md#usage) and [exit codes](exit-codes.md).

## No notifications arrive

Nothing in the lifecycle depends on a notification, so a step that succeeded
is not undone by one that did not send. To find out why none arrived:

1. Run `workflow-controller notifications`. It names where it looked for the
   server address and the key and which it used (never the key). "Not
   configured" means neither was found: set `notifications.url` and
   `notifications.api_key_file`, or the `SIGNALHUB_URL` and
   `SIGNALHUB_API_KEY_FILE` variables, in the environment the run starts in.
   A run started by a script that does not export them finds only the
   settings file.
2. Check that the type is on. `notifications.enabled: false`, a file named
   `disabled` in `~/.config/signalhub/`, or `enabled: false` for the event
   type (`usage_released` and `usage_reservation_expired` are off by
   default) sends nothing.
3. Run `workflow-controller notifications --test`. It exits `0` when the
   server accepted the test, `1` when it rejected it, `3` when it could not
   be reached and `2` when nothing was sent.
4. Read `runs/<run_id>/notifications.jsonl` in the runtime root (outside a
   run, `notifications.jsonl` there). Each line is one event's outcome and
   its key: `sent` and `duplicate` arrived; `rejected` (a refused request),
   `conflict` (the server holds that key for different content) and `failed`
   (attempts spent) did not; `skipped` is the pause after repeated failures;
   `dropped` means the queue was full. The run's `events.jsonl` ends with a
   `notifications_summary`.

A notice for a step that was cut off when the process died is derived again
by `resume`, for a job that ended in the last 30 minutes. See
[unattended runs](guide/automation.md#notifications-from-an-unattended-run).

## A review the Controller ran did not finish

Only when the Controller ran the review itself (`reviewer.harness` set, or a same-provider review under `review.mode`; the same outcomes apply to the Claude reviewer, with the Claude windows). The Controller started the external review itself and the job did not hand a verdict to the Workflow. `explain` and the job record say which of these it was; the external review gate is still open in every case, so you can always do the review by hand and paste the verdict.

- **Exit 35, `INCOMPLETE`**: the reviewer hit a usage limit, passed `reviewer.timeout_seconds`, ended with no verdict, or the repository or the Workflow state changed while it ran (the verdict is then never ingested). Run again. After a limit, that `run` is held at admission (exit 17 for `step`) until the reviewer's own window resets (the Codex windows for a Codex review, the Claude windows for a Claude review), because the review's retained rollout or stream is counted.
- **Exit 30, `FAILED`**: the verdict's header did not match the bundle exactly even after the one retry, the retry's `Status:` differed from the first verdict's (the two attempts disagreed; both verdicts are in the job record and nothing is ingested), the Workflow refused the ingest (`refused`, or `not_applicable` because the stage had moved), or the reviewer failed with no limit text. A limit is recognised only from the harness's own record (Codex's rollout, or the rate-limit result in the Claude reviewer's stream), never from words in the transcript, so a review whose files merely mention a rate limit is `FAILED`, not `INCOMPLETE`. Nothing was ingested. Fix what the record names, or review by hand.
- **Exit 20 before anything started**: `reviewer.harness` names a harness that is not registered. Nothing was recorded.
- **Exit 30, `ReviewLaunchRefused`**: the launch boundary was not reproduced. For Codex: an outside configuration layer, an MCP server in one, an unlisted feature, a managed provider, `model_catalog_json`, no credential file. For Claude: a command line that differs from the pinned one (`argv`), a `reviewer.same_provider_model` that is not a full model id such as `claude-opus-5-5` (an alias like `opus` is refused), a session whose `init` event reports another model, tools, MCP servers or permission mode (`init`), no credential file (`credentials`), an unexpected entry in the scratch home (`home`), or a managed settings or MCP layer on the host that carries content (`layer`). The record is `FAILED` and the message names the check. The checks made before launch (`argv`, the model id, `credentials`, `home`, `layer`, and the Codex causes) leave `not_started: true`: no reviewer was run and nothing was spent. The `init` check is made only after the Claude process has run, so an `init` refusal, or any refusal at the retry's re-check, follows a charged run: the record has `not_started: false`, and the run's cost and tokens are in `review.telemetry` for a Claude review. A Codex review keeps no figures, and neither does a Claude run whose stream had no `result` event.
  - **After a Codex update:** the refusal names the check and the feature, layer, state entry or flag that changed (for 0.163.0, three newly enabled features), never a version string, because none is checked; an update that changes none of them is accepted. The refusal is correct: run the Codex review by hand until a person re-measures the pin (the free part of `tests/harness_contract/codex/README.md`) and moves it. `verify-codex` (planned) will replace this manual step.
- **Exit 20, a Codex review failed with `refusing to remove ... is a symbolic link`** (the record is `FAILED`, `outcome: error`, `not_started: true`): the worktree's `.agents` is a symbolic link. The review removes `.agents/skills` and `.agents/plugins` from its private copy of the worktree, and the Controller refuses to remove a path below a link. The link's destination is untouched and nothing was spent. Remove the link from the repository, or replace it with a real folder, then run again.
- **It cost more than expected**: the reviewer spawned a sub-agent, which forks the parent's context. The job record's `review.subagents` and the step's event give the count and the tokens. The prompt asks the reviewer not to spawn; Codex offers no switch that removes the tool.
- **After Ctrl-C or a crash**: `workflow-controller resume <repo>` ends the review's process group, copies the credentials back, removes the copy and closes the record.

See [pausing for usage limits](run.md#pausing-for-usage-limits), [`resume`](guide/workers.md#restart-resume-re-attaches) and [ADR 0013](adr/0013-review-only-harness-seam.md).

## A run stopped at review_mode_unavailable

`step` or `run` exits `10` with the reason `review_mode_unavailable` at an external review gate. Nothing was launched. Three causes:

- **`cross-model` without a distinct provider**: `reviewer.harness` is unset or names the workers' own provider. Set `reviewer.harness` to a distinct one, or run with `--review-mode manual`.
- **Worker roles on more than one provider family** (`auto`, `cross-model` or `single-provider`): there is no single provider for a reviewer to be distinct from, so the step stops. The message names the stage's local review role (`review-plan` or `review-implementation`), its harness and family, and `reviewer.harness` and its family, and says whether the two are of one family or distinct; when they are distinct, the other roles cause the stop. Route every worker role to harnesses of one family (and, for a collision, route the local review role or `reviewer.harness` to another family), or run with `--review-mode manual`, which this stop never applies to.
- **`single-provider` without the lowered-policy signal**, or a same-provider review the Workflow refused (`DistinctReviewerModelsRequiredError`, job `INCOMPLETE`). The stop holds while the state and the policy signal are unchanged and the mode again selects a same-family reviewer. The message names the ways out that apply to the mode and phase:
  1. lower the stage's `require` by adopting a policy (`docs/ai-workflow/GATE_POLICY.md`); an open review bundle is not changed by it, so withdraw the bundle and generate it again first;
  2. under `auto` only: turn the stage's gate human with an uncommitted edit of `docs/ai-workflow/GATE_POLICY.json`, which makes the next step stop at the ordinary gate;
  3. record a verdict from a distinct model by hand (the Workflow's external-result ingest), turn on a distinct provider (`reviewer.harness` or `--review-mode cross-model`), or run with `--review-mode manual`.

`explain` prints the same text. See [the mode table](guide/runtime.md#what-it-holds) and [the same-provider reviewer](guide/workers.md#the-same-provider-reviewer).

## A run stopped at the review round cap

`run` or `step` exits `10` at a gate whose reason code is `review_round_cap_reached`. The plan or the implementation stage has reached a review round cap, so the next `apply_review`, local review or external review was not launched. Nothing ran and the Workflow state is unchanged; the stop is one `GATE_BLOCKED` job record, which no round count includes. The gate text names the stage, which cap fired (`local`, `review.local_round_cap`, default 6, or `external`, `review.external_round_cap`, default 4), the round and the cap (for example `plan review external round 4 has reached the external round cap of 4`; with the single fallback number, `plan review round 4 has reached ...`), and where the rounds came from: `given by the Workflow as split counts` means the Workflow gave both the local and the external round (Workflow 2.15.0 and later); `the Workflow gave no split counts, so this single number is checked against the external cap` means it gave neither, and the text then names the one number used, which is the Workflow's own `review_round` (`given by the Workflow`) or the Controller's count from its job records (`counted from the Controller's job records`, and for the plan stage the Workflow's own count may then be higher; a work item the Workflow governs as `"1"` is counted at `AWAITING_EXTERNAL_PLAN_REVIEW`). The Controller cannot tell an older Workflow, an item created before the counts, a promoted item and a malformed counter apart, so the text names no reason. The Controller never accepts at the cap itself. You choose, in this order:

1. **Raise the cap that fired and run again**: `workflow-controller run --review-local-round-cap N <repo>` or `--review-external-round-cap N`, or set `review.local_round_cap` or `review.external_round_cap`. The option applies to that command only, so the next plain `run` stops again at the next capped action of the item. `explain` shows the settings' caps, not an option's. `workflow-controller settings show` prints the caps in force and their origin. The deprecated `--review-round-cap` and `review.round_cap` still set every cap you have not set yourself.
2. **Accept at the cap** with `/approve-review`, where the Workflow's gate is reachable (after a `REVISE`, with the confirmation it asks for).
3. **Withdraw and re-scope** with `/milestone-plan <work-item-id>`.

## A Codex review refused for an entry in its home

The record is `FAILED`, the refusal is `ReviewLaunchRefused` with the check `home`, and the message reads "the minimal Codex home holds the unexpected entry ...". Codex writes some state files into the job's private home. `auth.json.lock` and `.sqlite-maintenance.lock` are on the list of expected entries from the FT1 release (before it they refused a review). From that release a refusal for an unexpected **regular file** is retried once inside the step: the Controller removes that one file from the job's Codex home, checks again, and keeps the first refusal in the result's detail. Nothing else is touched, so `auth.json` (which Codex may have refreshed) and `sessions/` (counted for the usage record) stay. A second refusal, an unexpected directory or symlink, the `config.toml` digest and every startup-loaded entry (`hooks`, `hooks.bak`, `skills/...`, `*.toml`) are never retried, because they mean something wrote configuration into the home; the Claude harness is not retried. If a review still ends here, the message names the entry: a deterministic writer fails both checks, so add the entry to `CODEX_STATE_ENTRIES` in `controller/review.py` only after you know what writes it, or review by hand.

## The usage record cannot be read

`step` or `run` stops with "the usage record ... is not a version 2 object" or "cannot be read". `usage.json` in the runtime root is either damaged or was written by a newer Controller release than this one. It is never overwritten. To keep working, set `usage.enabled: false` (the budget is then off and the record is not touched), or install the release that wrote it. Deleting the file also works but forgets every lane's reservations and spend. A job whose accounting was pending is settled by repairing or restoring the original record in place, but only before the next `step`, `run` or `resume`: one of those that runs on a fresh record finds the job's reservation unknown and marks its accounting done with no charge (an `usage_accounting_orphan` event), and restoring the record afterwards no longer settles it. Restore the record first. (`usage` alone does not do this.) `step`, `run` and `resume` never lose a job's outcome to it: the accounting is skipped with a warning, the job stays unaccounted, and a release that can read the record settles it later. The `usage` view itself reports the error.

## A worker hit a usage limit while it ran

The budget forecasts, it cannot stop a job that exceeds its forecast. The Controller recognises the provider's limit from structured fields in the worker's stream (a rejected rate-limit event, a 429 result and the reset time), not from text. What happens next depends on what the worker did first:

- **It changed nothing** (no commit, no tracked-file edit; untracked files do not count): the job is recorded `INTERRUPTED` and `run` waits for the reset plus `usage.resume_grace_seconds`, with no lock held, then repeats the step without counting it. This works with `usage.enabled` false too. `step` stops with exit 17 and a line naming the reset time; run it again after that time. A wait longer than `usage.max_wait_seconds`, or three limited attempts in a row, also stops with exit 17, and the line says the worker ran (it never says "nothing was started").
- **It had changed state**: the job is `FAILED` (exit 30) and its evidence carries the limit. Do not repeat it blindly: run `explain`, check what the worker left, wait for the reset (`workflow-controller usage`), then run again.

See [pausing for usage limits](run.md#pausing-for-usage-limits) and [how the limit is recognised](guide/workers.md#how-a-usage-limit-is-recognised).

## A pause that should have lifted

`run`, `step` or a lane's watchdog still reports a usage hold such as "codex weekly usage 99% ... reaches the 99% threshold" after the provider's window reset. The stored reading is only replaced when a session records a newer one, so it can outlive its window. Re-read both limits, then ask the gate:

```bash
workflow-controller usage --refresh --provider codex
workflow-controller usage --check --provider codex
```

`usage --check` asks about one provider and defaults to Claude, so name the provider that holds: here `codex`. To check both, run `--check --provider claude` and `--check --provider codex` separately.

A watchdog or restart script makes these two calls before it acts on a hold; the Controller's own `run` and `step` admission does not refresh by itself. `--refresh` spends a few tokens of your own allowance on one probe per provider and prints what it read, when, and which stored windows have already reset. It clears the hold only when the provider reports a new window: a reset that does not move `resets_at` by more than `WINDOW_JITTER_SECONDS` (120 seconds) is the same window, and `usage.merge_reading` keeps the stored higher percent. If a probe read nothing, `--refresh` exits `1`, names the cause and changes nothing; the other provider is still probed. A `--refresh` that was killed can leave a layout under `<runtime>/usage-probe/`; the next refresh removes it once it is 300 seconds old. See [`usage`](guide/commands.md#usage).

## A worker's shell command waits for a y/n answer

An operator's shell can alias `rm` to `rm -i` and `cp` to `cp -i`, and a background command in a worker then waits for an answer nobody gives. The worker lifecycle note now tells workers to use `command rm -f` and `command cp -f`. In a command you run for a worker, or in a script it calls, do the same.

## I pressed Ctrl-C

Only the Controller stopped. The worker keeps running headless and keeps the worktree locked. Run `workflow-controller resume <repo>` to re-attach and let it finish. See [troubleshooting](guide/troubleshooting.md#common-situations).

## The repository is refused as unmanaged or unsupported (exit 20)

Workflow Manager must verify the installation, and the Controller must admit its Workflow release. Run `workflow-manager verify <repo>` to see what is wrong with the installation, and check [compatibility](compatibility.md) for the release. See [troubleshooting](guide/troubleshooting.md#the-repository-is-refused-as-unmanaged-or-unsupported).

## A protocol step refuses with `protocol_script_modified` or `protocol_private_dir_noexec` (exit 20)

`protocol_script_modified` means a managed file of `scripts/` is missing or differs from the installation record; nothing was run. Restore a file that is missing or was edited. When the file is the release's own, the record is wrong: `workflow-manager --release-version VERSION update TARGET` with the installed release writes it again, and refuses when a file was edited. `protocol_private_dir_noexec` means the temporary directory is on a `noexec` mount: set `TMPDIR` to a directory on an executable filesystem and run again. See [troubleshooting](guide/troubleshooting.md#workflow_protocol_failed-and-workflow_protocol_unsupported).

## A step refuses with WORKFLOW_RELEASE_CHANGED

The repository's Workflow release changed after the command started, usually because Workflow Manager's `update` ran. Nothing was launched; run again and the new release is admitted if the Controller supports it. See [troubleshooting](guide/troubleshooting.md#workflow_release_changed-and-workflow_release_changed).

## A plan or milestone was refused as malformed

A work item whose state names a registry file that does not exist is refused before any decision. Finish the planning command in a supervised session, then run again. See [troubleshooting](guide/troubleshooting.md#common-situations).

## A run or step refuses a model or effort (exit 20)

Since 1.22.0 the message reads `role '<role>' routes the model '<value>' to the harness '<harness>', which declares [...]` (or the effort), followed by where the model, effort and harness came from, and nothing was written or launched. A model the harness does not list is added to the `harness.models` entry of the settings file; an effort it does not list is changed in the routing. A Codex model the adapter does not declare is looked up with `codex debug models` first (cached 24 hours under `model-catalog/`), so a model the CLI lists is accepted; a refusal then ends with `(accepted for codex: declared [...]; ...)`, which names the declared, discovered (or why the lookup was unavailable, or that the cache is stale) and added models. `explain` does not run the lookup. See [Upgrading to 1.22.0](compatibility.md#upgrading-to-1220) and [the routing section](guide/runtime.md#the-routing-section).

## The settings file is refused (exit 20)

The message names the file and the key. Fix that key by hand and run again, or move the file aside and the next `step`, `run`, `resume` or `milestone-binding` creates a fresh one. `workflow-controller settings path` prints the file in use. See [troubleshooting](guide/troubleshooting.md#the-settings-file-is-refused-settingserror).

## The run stopped at the functional review (row 38e)

From Controller 1.18.0, under an automatic acceptance gate, the Controller runs the functional tester itself and stops for a person only for a fault: `flows_not_runnable` (flows that need the network, a pull request or a tool outside the sandbox, and that the Controller's own rerun on the host, `functional.host_rerun`, did not pass: it fails, is off or the flow has no well-formed `host-rerun` block (the Controller never reads a command from the flow's prose: add a block opened exactly as ```` ```host-rerun ````, one command per line; see [the host rerun](guide/automation.md#the-host-rerun-of-environment-failed-flows)); the message names each failed command, its exit status and the rerun's log path; a host pass rests on exit statuses alone, so repeat a failed one from that path before you decide; it sends a `lane_blocked` notice, as does `functional_rounds_exhausted`), `functional_tester_unavailable` (see below), `checklist_unrecognised` (no flow recognised, or only some items of the checklist, or a flow of another shape that lies outside the flows read: the message names the others; or text between two flows that no flow holds; or a bold `Flow` line that no shape reads, such as `**Flow: Title**`, `**Flow 1 Title**` or `**Flow 1**: Title` next to a recognised flow (the message names its line; write it as `**Flow K: Title.**` or a `### Flow K: Title` heading, or put it inside a flow); or a link that leaves the repository; a missing section names the heading to write), `results_invalid`, `isolation_breach`, `tested_bytes_unbound`, `recording_refused` or `functional_rounds_exhausted` (three failed tester runs). Each message names its remedy: run the head's flows by hand and record one `functional_evidence` result per flow, or set `functional.automated` to `false`. See [the automated functional review](guide/automation.md#protocol-mode-workflow-27-and-later) and [troubleshooting](guide/troubleshooting.md#common-situations).

### `functional_tester_unavailable`

The Controller stopped before it launched the tester. The message names the cause. The host causes (the first five
below) are found before any usage is reserved, so the stop is one record and the usage budget shows no reservation for it;
the others arise at launch, because they need a job or a built sandbox:

- **No `claude` binary found.** Install `claude` or put it on `PATH`, outside the target repository.
- **The functional-tester role was refused** (for example by the routing file). Fix the role in the routing file.
- **`bwrap` or `socat` is not installed**, or `bwrap` cannot make an unprivileged namespace here. Install them, or
  allow user namespaces on the host.
- **The kernel does not accept a seccomp filter**, so the sandbox cannot block Unix sockets. Use a kernel that does.
- **The `claude` build is not a verified one.** Only a native build whose SHA-256 is in `VERIFIED_NATIVE_BUILDS`
  (Claude Code 2.1.303 for 1.18.0) or recorded by `workflow-controller verify-claude` is admitted; a launcher or a
  script-launched `claude` is refused. The message names the build's digest. Run `workflow-controller verify-claude`:
  it runs the live sandbox probes against the `claude` on `PATH` (up to two short model turns, with your
  credentials) and records the digest only when every probe holds, Claude Code 2.1.304 and later included (the tester's
  writable folders lie outside the clone behind links, so the build's deny-above-wins rule does not refuse them). The record belongs to one runtime root, so a
  source checkout and the shared install each need their own run. If the message says the record was ignored, the
  file is malformed, a symlink, or owned by someone else or writable by others; delete it and run the command again.
- **The fresh clone did not match the manifest** of the candidate the Controller captured (`clone_mismatch`). Run
  the step again; if it repeats, look at the repository for files that change on checkout.
- **No folder is short enough for the tester's `TMPDIR`.** Claude's bridge sockets need a path of at most 107 bytes.
  Set `XDG_RUNTIME_DIR` to a short path, or make `/tmp` usable.
- **The runtime root lies inside your Claude home.** The tester's read deny on that home would cover its own folders.
  Move the runtime root out of it.
- **The tree cannot be tested here**: it holds a submodule, the checklist is not tracked at the head, or the sandbox
  folder already exists.

Whatever the cause, you can run the head's flows by hand and record one `functional_evidence` result per flow, or set
`functional.automated` to `false` to keep the person's stop.

## The release wait ended with COLLISION_RELEASE_WITHOUT_TAG

`release_failed` with `COLLISION_RELEASE_WITHOUT_TAG: a release named vX.Y.Z exists without the tag`. The release wait already re-read the classification five times over about a minute (2, 4, 8, 16 and 30 seconds) before giving up, so a tag that was only slow to become visible is unlikely to be the cause. Look at the tag and the release on the forge (`git ls-remote --tags origin`, `gh release view vX.Y.Z`), and see [Checking a release by hand](guide/ci-and-releases.md#checking-a-release-by-hand). Release wait: [milestone branches](guide/milestone-branches.md#auto-merge-and-the-release-wait). Controllers before the retry stop at once and can report this when the tag appears a moment later; run the Controller again and it classifies the release as done.

## The milestone stopped at a pull request or release gate

`checks_pending`, `checks_failing`, `integration_required`, `pr_title_invalid`, `merge_pending`, `release_pending` and the others are named gates with their own fixes. See [milestone branches](guide/milestone-branches.md) and [troubleshooting](guide/troubleshooting.md#common-situations).
