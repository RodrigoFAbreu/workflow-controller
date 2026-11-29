# Development and the test runner

> For: contributors and maintainers working from a checkout. Last checked with: Controller 1.7.1; Workflow 2.6.0, 2.7.0, 2.9.0 and 2.12.0.

[Back to the documentation map](../README.md)

## Working from a checkout

```bash
pip install -e .
python3 tools/run_tests.py                          # everything, in parallel shards (about 1.5 min)
python3 -m unittest discover -s tests -t .          # the Controller's own suite, serially (about 8 min)
CONTROLLER_REQUIRE_PACKAGING_TESTS=1 python3 -m unittest tests.test_packaged_runtime -v  # wheel build + venv install
CONTROLLER_LIVE_WORKER=1 python3 -m unittest tests.test_integration_disposable_repo -v  # opt-in: live claude, real spend
CONTROLLER_LIVE_CLAUDE_TESTS=1 python3 -m unittest tests.test_functional_enforcement -v  # opt-in: live sandbox probes, real spend, own HOME
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -m unittest tests.test_codex_sandbox_live -v  # opt-in: live Codex tester sandbox probes, one short model turn, own CODEX_HOME
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -m unittest tests.test_codex_tester_live -v  # opt-in: one live Codex tester run, one model turn
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_worker_sandbox_live -v  # opt-in: live Codex worker sandbox probes (codex sandbox, then one short model turn), own CODEX_HOME
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_worker_live -v  # opt-in: one live Codex worker launch through the launcher, one model turn
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_worker_job_live -v  # opt-in: one live Codex worker turn recorded as a job through execute_step, one model turn
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_worker_ownership_live -v  # opt-in: a child Controller running a real Codex worker is killed, then `resume` must leave no process of the job's tag, one model turn
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_worker_clone_live -v  # opt-in: one live Codex worker turn in a private clone whose plain commit the Controller lands, one model turn
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_worker_usage_live -v  # opt-in: one live Codex worker turn under a real usage gate over a scratch runtime, the admission and the `usage` block, one model turn
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_review_live -v  # opt-in: a routed Codex review of each stage through execute_step on a scratch repository, one model turn per stage; prints the measured tokens for tests/harness_contract/codex/review_role.txt
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_apply_live -v  # opt-in: a routed Codex apply of each role (carry in and out, landing, the guarded generator run and its gate) through execute_step on a scratch repository, one model turn per role; prints the measured tokens for tests/harness_contract/codex/apply_roles.txt
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_implement_live -v  # opt-in: a routed Codex `milestone-implement` checkpoint through execute_step (clone, guard, surface and state checks, landing), one model turn; prints the measured tokens and whether the narrow test ran in the sandbox
CONTROLLER_LIVE_CODEX_TESTS=1 python3 -B -m unittest tests.test_codex_selfreview_live -v  # opt-in: a routed Codex `milestone-implement-self-review` through execute_step (clone, carry, landing, guarded generator run), one model turn; prints the measured tokens
CONTROLLER_TEST_OLD_GIT=/path/to/git-2.35 python3 -m unittest tests.test_workflow_contract -k fsmonitor  # opt-in: a Git before 2.36
python -m pip wheel --no-deps -w dist .             # a local wheel (build_origin "local")
```

The packaging tests skip when a build prerequisite is missing, unless
`CONTROLLER_REQUIRE_PACKAGING_TESTS=1` makes that a failure. A local wheel
build refuses a stale `build/` directory left by an earlier build that
held files this one does not; delete `build/` and rebuild.

The live probes are one implementation, `controller/claude_build.py`, shared
by these tests and by `workflow-controller verify-claude`; a test with a fake
`claude` exercises it without a model. The probes run on the layout the launch
uses: the writable folders are outside the clone, the clone holds a link to each,
and a `link` probe checks the link cannot be replaced. The fake tester judges a
write as Claude Code 2.1.304 and later do (a deny above the path wins), so a
layout those builds refuse fails the fake suite too.

The live sandbox probes run in their own empty home, into which they copy
`.credentials.json` from the operator's Claude home (`CLAUDE_CONFIG_DIR`, else
`~/.claude`); they pass no `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`.
Without that file every live probe skips (preparation refuses before any probe
runs, so the `missing_component` probe, which makes no model call, skips too)
and the run can still report `OK`; only a run with no skips proves the
enforcement.

`CONTROLLER_TEST_OLD_GIT` names a Git older than 2.36, built from source
if need be. It runs the live check that such a Git runs a boolean
`core.fsmonitor` as a program, which the Controller refuses. The rest of
the suite needs a recent Git: an older one lacks some of what the Git
isolation tests plant, such as `GIT_CONFIG_GLOBAL` (2.32) and configured
hooks.

Do not set `PYTHONPATH=.`: `tests.test_identity`'s decoy-package test
then imports its decoy and fails. Some tests need package-index access,
because `fixtures.editable_install` runs a build-isolated `pip install -e`.
Run the suite in the foreground: a job backgrounded with a plain `&`
ignores SIGINT, and the Ctrl-C tests then fail spuriously.

## Install from a checkout

Prefer a [release](../install.md). Build from a checkout only to test unreleased code, or when no release is reachable. There are two ways, and they give different runtimes.

**A local wheel (a `package` runtime, like a release).** Build the wheel and install it with pipx:

```bash
git clone https://github.com/RodrigoFAbreu/workflow-controller.git
cd workflow-controller
python3 -m pip wheel --no-deps -w dist .
pipx install --force ./dist/workflow_controller-*-py3-none-any.whl
workflow-controller --version    # runtime: package (local build from <commit>)
```

The build records the checkout's commit, whether it had uncommitted
changes, and a digest of the package. The wheel's version is the checkout's:
the highest release tag reachable from `HEAD`, so a checkout ahead of
`v1.4.0` builds `workflow_controller-1.4.0-py3-none-any.whl` (see
[Building from a checkout](#building-from-a-checkout)). A clone that reaches
no release tag, a shallow one for example, builds `0.0.0`, so build from a
full clone. The line `package (local build from <commit>)`, not the
version, tells such a wheel apart from a release. A wheel built from
uncommitted changes, or with no verifiable provenance, needs
`--allow-dirty-source` to run `step`, `run` or `resume`. A plain
`pip install .` also gives a `package` runtime.

**An editable install (a `source` runtime, for development).** `pip install -e .`
runs the checkout itself. `step`, `run` and `resume` snapshot the checkout's
committed `HEAD` with `git archive`, so what runs is always a commit. With
uncommitted changes to the Controller's own files they refuse
(`DirtyControllerSourceError`) unless you pass `--allow-dirty-source`, which
snapshots the working tree instead. A source runtime keeps its state in
`<checkout>/.controller/` (row 3 of the
[runtime root ladder](runtime.md#controller-owned-runtime-state); see also
[Runtime identity](runtime.md#runtime-identity)).

## Building from a checkout

Once `pyproject.toml` declares `dynamic = ["version"]` (this repository
from the [cutover](ci-and-releases.md#cutover-from-the-version-file-model)
on), no file holds the version. `setup.py` supplies it at build time:

- a local build (`python -m pip wheel --no-deps -w dist .`, or
  `pip install -e .`) gets the highest `v<MAJOR.MINOR.PATCH>` tag
  reachable from `HEAD`, or `0.0.0` without one, or outside Git.
  `python3 tools/release.py version` prints it, and
  `tools/release.py verify-wheel --local` expects it;
- a release build sets `WORKFLOW_CONTROLLER_RELEASE_TAG` to the tag
  (the policy's build command does it, from `{tag}`), and the wheel gets
  that tag's version. A malformed tag fails the build.
  `verify-wheel --tag TAG` expects the tag's version.

A checkout between two releases therefore builds the last release's
version, not a development version; `BUILD_INFO.json`'s commit and
`build_origin: "local"` tell the build apart. With a static
`version = "..."` line (the legacy model), setuptools reads it, and a
release tag that does not match it fails the build.

The tests never depend on the real tags: `tests/fixtures.build_checkout()`
writes a static version into every disposable clone and never tags it.
Only the tests that exercise tag derivation keep the dynamic form, and
they create their own tags.

## Verification policy

- A checkpoint is verified by the tests its plan selects, not by the full
  suite. Every checkpoint section of a plan ends with a `**Tests:**`
  paragraph that lists, in backticks, the test modules or classes that
  cover the changed code and the tests the checkpoint adds. The worker runs
  `python3 tools/run_tests.py <those names>`; the runner's coverage check
  proves every selected test ran exactly once. A checkpoint with no code or
  test change (documentation only, as `tools/ci_changes.py` classifies it)
  runs `python3 tools/check_docs.py`. A worker that finds the paragraph
  missing runs the modules of the files it changed plus the guards below,
  says so in `docs/ACTIVE_MILESTONE.md`, and never falls back to the full
  suite.
- The repository-wide guards ride along when the tree changes. A checkpoint
  that adds, moves or removes a file under `controller/`, `tools/`, `tests/`
  or `docs/` also runs `tests.test_package_structure`,
  `tests.test_write_containment` and `tests.test_docs`; one that changes
  `tools/ci_changes.py` or a path it classifies also runs
  `tests.test_ci_changes`. A checkpoint that edits a path
  `tools/ci_changes.py` keeps as code because a test reads it (its
  `NOT_DOCUMENTATION` table) also runs the readers that table names; any
  `docs/guide/` edit runs at least `tests.test_plan_document_consistency`,
  which parses every guide's invocation lines against the live CLI parser.
- The full suite is CI's. CI runs it on every pull request (about 19
  minutes), apart from the two modules that run after the merge (below).
  At most one local full run happens: at the self-review of the whole diff,
  only when the diff touches shared code (a diff `tools/ci_changes.py`
  classifies as `docs` needs none), and never at a checkpoint or in a
  review-fix pass.
- In this repository "the full required verification" of
  `/milestone-implement` step 3 means that single self-review run (or
  `python3 tools/check_docs.py` when the diff is documentation only), and
  "the full suite" of `/apply-implementation-review` step 5 is not rerun in
  a fix pass: a fix pass runs its fixes' selections plus the guards above
  and leaves the full suite to CI on the pushed pull request.
- Two exceptions run after the merge, not on the pull request:
  `tests.test_catalogue_determinism` and `tests.test_scenarios_negative`
  run in `main.yml` and gate the release (pull request validation uses
  `--ci-placement`, `tools/test_shards.py`). A regression that only one of
  them detects can therefore pass the pull request and surface after the
  merge as a failed release gate; a change that touches the scenario
  catalogue or its runner selects both in its `**Tests:**` paragraph. This
  is the accepted cost of leaving the full suite to CI.
- Two full suites never run at once. Before a full run, check that no other
  run is live with
  `pgrep -af '^[^ ]*python[0-9.]*( -[^ ]+)* [^ ]*tools/run_tests\.py'`
  (exit 0 means a run is live, exit 1 means none), and wait or ask the
  orchestrator if one is. The pattern is anchored to an interpreter running
  the runner: the unanchored `pgrep -af 'tools/run_tests.py'` matches the
  caller's own shell wrapper and always reports a live run. This is a
  rule, not a lock.
- A serial run (`--serial`, `--jobs 1`, `--shards 1`) is reference
  evidence for an exceptional question, such as whether a failure depends
  on co-residency. It is not a routine confidence rerun.
- Evidence that already exists is reused while its identity holds: the
  same implementation revision and the same test inventory. Rerun only
  when something relevant changed, never because a longer run feels more
  thorough.
- CI and local timing evidence is reusable on the same terms.

## The test runner

`tools/run_tests.py` (with its library `tools/test_shards.py`, both
stdlib only and outside the wheel) runs a selection of tests in
duration-balanced parallel shards. `python3 -m unittest ...` and
`cd scripts && python3 <suite>` keep working unchanged; the runner is
additive. The design record is
[ADR 0005](../adr/0005-adaptive-test-sharding.md).

```bash
python3 tools/run_tests.py                                  # the full selection
python3 tools/run_tests.py tests.test_worker tests.test_cli.RunRecordCtrlCTest conformance:workflow_state_test.py
python3 tools/run_tests.py --serial [names]                 # the same selection in one process, in order
python3 tools/run_tests.py --plan-only [names]              # print the plan and exit
python3 tools/run_tests.py --replay RESULTS/plan.json [--shard i]   # re-run a recorded plan, or one shard of it
```

- **Selection.** With no names the selection is every test
  `python3 -m unittest discover -s tests -t .` loads plus the frozen
  Workflow conformance suites of the installed release (seven up to 2.7.0; nine
  from 2.9.0, which adds `workflow_protocol_test.py` and
  `workflow_gate_policy_test.py`). The planner reads the suites from the managed
  `workflow-conformance.yml`: one `run: python3 <file>` line per suite (up to
  2.9.x) or the single `suites="a.py b.py ..."` assignment of 2.10.0; a file
  with both forms, several assignments, an empty list or a missing script is
  refused. A name is a unittest dotted name (`tests`,
  a module, a class or a test), `conformance` (every suite) or
  `conformance:<file>`. A name that matches nothing is refused.
- **Shards.** A class is the smallest unit of placement (a whole module
  when it defines `setUpModule`/`tearDownModule`, a whole file for a
  conformance suite), so class fixtures run once, as serially. Each
  shard is a separate process in its own session, with its own `TMPDIR`
  and `XDG_STATE_HOME`. The shard count is planned from recorded
  durations: about 60 s of work per shard, at least 2, at most
  `min(8, CPUs)`. CI plans from the `ci` profile, which has a ceiling of three shards
  (`CI_MAX_SHARDS`, tied to the six-runner limit; a higher ceiling is the owner's
  runner-budget decision, see
  [The six-runner limit](ci-and-releases.md#the-six-runner-limit)).
  Under `--ci-placement` (what CI plans with) two more things are out of the
  shards since CI2b: the nine conformance suites, which the managed
  `workflow-conformance` job runs once on a pull request, and
  `tests.test_functional_lifecycle`, whose four flows run as the four
  `scenario-functional-*` scenarios. A local plan and a local full run (no
  `--ci-placement`) keep both.
  Two modules stay out of the CI plan and run on `main` instead
  (`tests.test_catalogue_determinism` and `tests.test_scenarios_negative`, see
  [Checks that run after the merge](ci-and-releases.md#checks-that-run-after-the-merge));
  a local full run still runs them, and
  `python3 tools/run_tests.py main-check MODULE` runs one the way `CI` does
  on `main` (it fails on an empty selection, a skip or a failure);
  `main-check MODULE --shard I --of N` runs leg `I` of `N` of the module's plan
  (CI runs the mutation check and the determinism check as two legs each, each
  failing closed on its own tests; the determinism module's legs are the
  generated classes `CatalogueDeterminismLeg0Test` and `...Leg1Test`, and a new
  scenario is placed on a leg by `partition` in `tests/test_catalogue_determinism.py`
  from the committed timings, so it needs no table entry). `--shards N` pins it, `--jobs J` runs at most `J` at
  once, and `--target-seconds`, `--min-shards` and `--max-shards`
  override the planning parameters. A local shard runs its conformance suites
  (CI's do not, see above) in a helper process beside its Controller tests (the same executor in
  CI and locally), so it lasts as long as its longer lane and the planner
  balances by that; see
  [How a shard runs](ci-and-releases.md#how-a-shard-runs).
- **Workers.** A shard runs its Controller tests in one process; there is no
  option for several. Two and three workers were measured and not adopted: a
  run with workers failed a test in each setting, which ends the setting, and
  three workers also passed the CPU limit set beforehand (+29.7% and +41.1%
  on the two shards measured). How it was measured, with the patch and
  commands to reproduce it, and the result are in
  [the CI1c item page](../items/workflow-controller-ci1c.md#measurements-cp1)
  and its [reproduction page](../items/workflow-controller-ci1c-reproduction.md).
- **Proof.** A run passes only if every planned test ran exactly once and
  passed; a missing, extra, duplicated or substituted test id fails the
  run and is named. The summary states the check's verdict either way
  (`coverage: exact; ...` or `coverage: NOT exact; ...`, with the
  missing, unplanned and duplicate counts). A failed test is never
  retried. The exit status is 0 (pass), 1 (a test or fixture failed, or
  a process leaked), 2 (refused, crashed, not run, or a coverage
  violation) or 130 (interrupted: Ctrl-C stops every shard's process
  group).
- **Results.** Each run writes `plan.json`, one `shard-<i>.json` and
  `shard-<i>.log` per shard, and `SUMMARY.md` under
  `$TMPDIR/workflow-controller-tests/<run_id>/` (or `--results-dir`). The
  summary names every failing test with its traceback, its shard's log,
  and two reproduction commands: `python3 -m unittest <id>` alone, and
  `--replay ... --shard <i>` for the exact co-resident order.
- **Namespace.** A local run starts each shard inside an isolated PID namespace
  (`unshare --user --map-current-user --pid --fork --kill-child --mount-proc`), so a stray
  `kill(-1, SIGKILL)` in a test reaches only that shard (#329). `--namespace auto|require|off`
  sets the strictness; the default is `$CONTROLLER_TEST_NAMESPACE`, else `auto`.
  - `auto` probes once whether the host allows an unprivileged user namespace
    (the probe runs the same argv with `true`, so an `unshare` that lacks a flag fails the
    probe, never a shard). If it fails the run goes on unwrapped with one notice naming the reason.
  - `require` makes a failed probe a usage error (exit 2), and refuses a selection that holds a
    namespace-unsafe module (below), because `require` means never unwrapped.
  - `off` never probes and never wraps. `--plan-only` never probes. The header says
    `namespace: isolated`, `namespace: none (<reason>)` or
    `namespace: isolated for N of M shards (unwrapped: <modules>)`.
  - **Unwrapped shards (the limit).** Wrapping breaks tests that read the lock probe or `/proc`
    outside the init PID namespace (the probe then answers `unknown`, never `free`), tests that
    expect a zombie to be reaped (the namespace's init does not reap), and a golden that
    regenerates the scenario catalogue. `tools/test_shards.NAMESPACE_UNSAFE_MODULES` lists those
    modules, each with its reason, found by comparing a wrapped and a bare full run (34
    failures and 44 skips wrapped, 5 failures and 39 skips bare, over 6621 tests in 8 shards),
    and a shard that holds one runs unwrapped as a whole, with one notice. A module also counts
    when the namespace makes its tests skip: the init-namespace `free` tests of
    `tests.test_observe` skip when wrapped, so they would silently stop running; CI is
    unwrapped and runs them. **The planner spreads a module's atoms over several shards, so a
    full or `--serial` local run wraps no shard** (`namespace: isolated for 0 of 8 shards`),
    and `--namespace require` cannot run the full suite. The protection reaches a narrow
    selection (a test file, a module, a fast loop: what a worker runs). A
    follow-up item makes the suite namespace-clean and empties the list.
  - **In a functional tester's sandbox.** Both testers' sandboxes refuse the launcher (TS1). A checklist
    flow that needs `--namespace require`, or a test that proves the namespace, is an **operator flow**: the
    tester records it `failed` with reason `environment`, and an operator runs it on the host and records it with
    `record-external-result --kind functional_evidence`.
  - **Not wrapped at all:** CI (it calls `exec-shard` directly, on disposable runners), and a bare
    `python3 -m unittest ...`. Controller workers should run tests through `tools/run_tests.py`.
  - **Ctrl-C.** The executor is PID 1 of its namespace and the kernel drops a signal from outside
    to it unless it has a handler, so for a wrapped shard the runner sends SIGKILL to the shard's
    group at once; `--kill-child` and the namespace's end take every process with it. An
    unwrapped shard keeps SIGTERM, then SIGKILL after `INTERRUPT_GRACE_SECONDS`.
  - **Leak signal.** When the namespace's init exits the kernel kills every other process in it, so
    the runner's post-exit scan of a wrapped shard finds nothing: cleanup is stronger and the
    leak report weaker. The executor's own in-namespace scan still runs, and CI keeps the full
    signal, which is where a leak fails a run (see
    [ADR 0005](../adr/0005-adaptive-test-sharding.md)).
- **Leaks.** A test must end every process it starts. A process that
  outlives its shard is reported, then killed, and fails the run: the
  shard's verdict is `LEAKED` (exit 1) even if every test passed, unless
  something worse happened to it. The summary's "Leaked processes
  (failure, killed)" section names each one with its shard, pid, age and
  command line.
- **Leftovers of a killed test run.** A test run killed mid-suite used to
  leave a fake worker and its stdin anchor behind, and inside a
  Controller-launched worker those held the real job draining for hours.
  Now `tests/fake_claude.py` ends itself and its process group
  `FAKE_CLAUDE_ORPHAN_SECONDS` (default 300) after its parent dies, and
  writes `FAKE_CLAUDE_ORPHAN_READY_FILE` once that watchdog runs, so a test
  that orphans a fake on purpose waits for the file first. Every other
  process a test starts that can outlive it (detached helpers, daemons,
  sleepers, release loops) lives at most
  `LEFTOVER_LIFETIME_SECONDS` (600) in `tests/process_fixtures.py`, and a
  child Controller ends with its test, by a parent guard (`-c` scripts) or
  an independent `timeout` deadline (`-m` and console-script children).
  `LEFTOVER_INVENTORY` lists each shape, and a check over every process
  start keeps a new one from going unclassified. A new test that orphans a
  fake on purpose must finish within that time or set the variable.
- **Timings.** Durations only decide where a test runs, never whether it
  runs. Local runs plan from the untracked
  `$XDG_CACHE_HOME/workflow-controller-tests/timings-local.json`
  (updated after every run), falling back to the committed
  `tools/test_timings.json`, which is all CI plans from. A missing or
  corrupt file falls back to defaults with a warning. A committed (CI)
  estimate used as the local fallback counts in the total and the
  assignment, but never sets the local largest-atom floor: CI seconds are
  not local seconds, so only local-machine estimates can hold the local
  shard count down. The committed
  profile changes only through an explicit, reviewed refresh, for
  example from the `timings-ci-attempt-<a>` artifact of a CI run's
  highest attempt, which holds the plan and only the records
  `tests-result` counted:
  `python3 tools/run_tests.py timings merge --into tools/test_timings.json DIR...`.
  The scheduled `timings-refresh.yml` does this weekly through
  `python3 tools/timings_refresh.py collect|plan-change|propose` and opens a
  pull request (see
  [The automated timings refresh](ci-and-releases.md#the-automated-timings-refresh));
  the manual merge stays for a one-off measurement.
  Ordinary drift needs no refresh and costs wall time (the shard count
  and the balance), never coverage: a class
  whose test count changed is scaled per test, and a new class is
  estimated from its module's mean. A removed or renamed class is
  different: its old entry names an atom that no longer exists, which
  `CommittedTimingsTest` rejects until a `timings merge` prunes it (the
  merge drops every entry the inventory no longer contains).
  **Hand-kept entries.** The entries of `tests.test_catalogue_determinism` in
  `tools/test_timings.json` are seeded by hand and never refreshed: the weekly
  refresh collects only pull-request runs, `CI_PLACEMENT` places that module on
  `main`, and the after-merge job uploads no timings artifact, so no record of
  it reaches `timings merge`. A class added to the module therefore needs a
  timing entry in the same change, which `tests.test_ci_workflows` enforces (an
  untimed class would shift the module mean and could put both legs on one
  shard).
  **Staleness ratchet.** Nothing else rejects an atom with no entry, so
  `CommittedTimingsTest` also fails when the atoms absent from the committed file
  hold more than `MAX_UNTIMED_TEST_SHARE` (20 percent) of the tests of the atoms the
  CI plan places on a shard (`--ci-placement`; `main`, `package` and excluded atoms
  are never refreshed by a pull request's records and are not counted). The limit is
  derived: the untimed share grew about 1.2 points a day after the refresh of
  2026-11-08, 17.2 points over the 14 days the owner accepts between manual
  refreshes, rounded up to a multiple of 5. Crossing it means the refresh is overdue by
  a clear margin, not that a pull request added a few tests: refresh from three
  recent CI runs (oldest first, dropping duplicate shard records of a run that
  `CI_MAIN_REUSE` re-uploaded). The refresh of 2026-11-17 used runs
  43855824846, 43864443959 and 43879797542 (1,179 to 1,291 atoms).
  **Ratchet.** `CommittedTimingsTest` fails when a class atom of more than one
  test has more than 200 s (`MAX_SPLITTABLE_ATOM_SECONDS`) in the committed
  file: split the class along its test methods, keeping helpers in a base without
  test methods (it may itself subclass `TestCase`), as CI1b did. A single-test atom is exempt because it cannot be split by class.
  **Apportioning a split.** A merge drops the old class, so its new classes get
  seconds from a base: the old class's committed value folded with the CI
  artifacts' observations (`EWMA_WEIGHT`, oldest first, only runs where every test
  of the old class passed once), times each new class's local share of the sum
  over the classes that replaced it, written as `{seconds, samples: 1, tests}`.
  When the old class's test count changed, the first observation is taken
  outright (the `update_timings` count rule); each new class is measured alone
  in its own process, so the apportioned sum is a lower bound. The next merge
  from CI blends those entries with observed seconds (EWMA).
- **Serialization.** A test runs alone only if `EXCLUSIVE_ATOMS` in
  `tools/test_shards.py` lists its class, with a reason. It is empty;
  an entry needs evidence that the race cannot be fixed in the test.
- **Job ids in tests that spawn tagged processes.** A job id is the
  ownership tag, and the cleanup at the end of a launch kills every process
  of the user whose environment carries it. A test that spawns a fake worker
  or reviewer therefore has to launch an id of its own: two copies of the
  suite at once (two pinned runs, for example) that
  launch `job1` kill each other's fakes, which shows as `did not run`
  refusals and `-9` exits. `FakeLaunchTest` in `tests.test_review` and
  `tests.test_review_claude` adds the pid through `jid`, and the Codex worker
  landing fixtures build theirs with `per_test_job_id`. A tag set by hand
  does the same: the detached-descendant test in `RunnerTest` adds the pid to
  its own. Check a new test of
  this kind with `taskset -c 0,1` and two or three copies started together.
- **The Ctrl-C test under load (#342).** Neither of two repros caught
  `test_a_kill_in_the_middle_of_a_bundle_rewrite_is_run_again_by_resume` or
  its companion `test_a_kill_during_the_run_is_run_again_by_resume` failing:
  `ImplGuardedRunTest` in six copies pinned with `taskset -c 0,1` ten times
  (60 runs), and a full `tools/run_tests.py` run pinned to two CPUs with four
  busy loops. Both tests now fail with one message (`interrupted_or_explained`)
  that names which end happened: the patched `run_in_place` calls, the
  generator result, and the refusal's `regeneration` cause and detail. Read it
  before guessing at a cause. The functional review's first run then found a
  neighbour in the same file: `test_a_generator_that_survives_a_kill_is_ended_before_resume_runs_it_again`
  read the survivor's `/proc/<pid>/environ` once, right after `Popen` returned,
  and saw it empty (the kernel publishes the new environment a moment after
  the exec is committed). It now polls, bounded at 10 s, until the ownership
  tag shows.

## Running signal tests safely

`os.killpg(1, SIGKILL)` is `kill(-1, SIGKILL)`: it signals every process the user may signal and ends the whole desktop
session. A test that records a fake process with pid and group `1` and mocks only the liveness check did this four times
on 2026-11-09. Two layers stop it:

- The Controller's own code never signals a group that is not a worker group (`runtime.signalable_group`: an integer
  above 1 that is not this process's own group), so a damaged or fake record reaches no signal.
- `tests/__init__.py` installs a guard in every test process: `os.kill` and `os.killpg` refuse a real signal to pid or
  group `1`, `0` or `-1` with an `AssertionError`. Signal `0` and every other target pass through, and a test that mocks
  `os.kill`/`os.killpg` replaces the guard. A command run through `subprocess` (`kill -9 -1`) is not covered.

A third layer is the PID namespace `tools/run_tests.py` puts a namespace-safe shard in (see
[The test runner](#the-test-runner), "Namespace" for the setting and its limits).
A test that must send real signals to a broad target, and any run of a suite you do not trust yet, goes in an isolated
PID namespace, where a stray `kill(-1)` reaches only the processes inside it:

```bash
unshare -Urpf --mount-proc python3 -m unittest tests.test_worker
```

Inside the namespace the process is `root` (a test that expects an unwritable directory to stay unwritable fails) and its
init does not reap zombies (a test that waits for a killed group to vanish can fail); both are artifacts of the
namespace, not of the code under test. Never replace a mock with a real signal to make a test "more real".

## Documentation checks

`tools/check_docs.py` keeps the documentation true without a network or a
running Controller. It uses only the standard library, and
`tests/test_docs.py` runs it on the repository and tries every rule on
small synthetic trees. They run in the Tests workflow's `docs` job on every
pull request, and in the `tests` shards of a pull request that changes code.

```bash
python3 tools/check_docs.py             # exit 0 when clean, 1 with one line per problem
python3 tools/check_docs.py --root DIR  # check another tree
python3 -m unittest tests.test_docs tests.test_backlog
```

These are the commands of the `docs` job, so a clean run locally is a clean
`docs` job. A pull request that changes only documentation also skips the test
shards (see [Documentation-only pull requests](ci-and-releases.md#documentation-only-pull-requests)).
Which paths count as documentation is `tools/ci_changes.py`'s set, and
`python3 -m unittest tests.test_ci_changes` tests the classification. The
proof that no shard test reads the set is run, not scanned: the `tests` job
runs `python3 tools/ci_changes.py hide` (`--dry-run` lists the paths) before
the shards, which deletes the set from the checkout and marks it
`skip-worktree`. Run it only in a scratch clone: nothing restores the files.
When a new test reads a path of the set, its shard fails on the pull request;
take the path out of the set (or read it only from the two gate modules),
because a path a test reads is code. See
[Documentation-only pull requests](ci-and-releases.md#documentation-only-pull-requests)
for what the run does not prove.

What it checks:

- **Links and anchors.** Every relative Markdown link and `#anchor` in
  `README.md`, `docs/*.md`, `docs/guide/`, `docs/adr/`,
  `docs/releases/` and `docs/items/` (the backlog's item pages) must reach an
  existing file and, for a Markdown file, a heading, using GitHub's anchor
  rule (lowercase, inline-code text kept,
  letters, digits, underscores and hyphens preserved, a repeated heading
  numbered `-1`, `-2`, ...). `docs/ROADMAP.md` (generated),
  `docs/roadmap-archive.md` (a frozen historical record) and
  `docs/ACTIVE_MILESTONE.md` are skipped, and so are the Workflow's own
  records under `docs/ai-workflow/` and `docs/milestones/`. A link to
  github.com must name one of the three repositories
  (`workflow-controller`, `workflow-manager`, `workflow`) in a known form
  (`#readme`, `blob/<ref>/<path>`, `tree/...`, `releases`, `issues/N`,
  `pull/N`); any other host must be on the check's short allow-list.
- **Commands and flags.** Every `workflow-controller` line in a fenced
  code block of `README.md`, `docs/install.md`, `docs/run.md`,
  `docs/update.md` and `docs/common-problems.md` is parsed with the
  Controller's own argument parser, never run: each subcommand, option and
  choice must exist. `--help` and `--version` are accepted without running
  anything, but the rest of the line is still checked. `<placeholders>`
  and shell variables are replaced by fixed words first; a block marked
  `text` is not checked.
- **User pages.** Each page in the check's `USER_PAGES` list opens with
  the `> For: <reader>. Last checked with: <versions>.` line right after
  its title, and names no internal id (checkpoint or review-finding
  numbers, work item ids).
- **Facts kept in one place.** The [exit-code page](../exit-codes.md) lists exactly the
  Controller's exit statuses (and the shell's 130 for Ctrl-C), matching
  ADR 0001's table; the compatibility page carries exactly the pinned
  script digests of `controller/workflow_contract.py`; the
  `docs/guide/installation.md` stub keeps its three headings, which older
  ADRs and release notes link to.
- **The harness table.** The region of
  [`docs/guide/harnesses.md`](harnesses.md) between its two
  `harness-table` markers must be what `python3 tools/harness_table.py`
  prints, which reads the adapter registry and the routing check. After a
  change to the registry, regenerate it with
  `python3 tools/harness_table.py --write`; `--check` reports a stale region
  without writing, the way the golden generators take `--check`.

Adding a page: put a new user page in `USER_PAGES`, and in
`COMMAND_PAGES` too if it shows commands. A page written in the same change
uses the current `ACTIVE_THROUGH` value; a page that does not exist yet is
registered at `ACTIVE_THROUGH + 1`, and `ACTIVE_THROUGH` is raised when the
page lands (the way the harness page was added). The per-page numbers already
in the file are historical. When a release changes a page,
update its "Last checked with" line by hand; the check only asserts the line is there and has that shape.

## The backlog and the roadmap page

The list of planned work is `docs/backlog.yaml`, declared by the `backlog` key
in `docs/ai-workflow/WORKFLOW_CONFIG.json`. `docs/ROADMAP.md` is **generated**
from it by `scripts/workflow_backlog.py`; never edit the page by hand. The
roadmap as it stood before the backlog file is kept unchanged in
`docs/roadmap-archive.md`. The rules a planner applies to the list (the
clean-up limit, the sizing rule, what is deferred, the principles) are on
[Planning rules](../planning-rules.md).

- To add, reorder or retitle an item, edit `docs/backlog.yaml`, then run
  `python3 scripts/workflow_backlog.py generate` and commit both files.
- An item's description and decisions are on its page `docs/items/<id>.md`,
  named by the item's `detail` line; `/milestone-plan` reads that page as the
  milestone's description. An item with no `detail` line is described by its
  title alone. A page holds no status: status lives only in the backlog file.
- `python3 scripts/workflow_backlog.py check` validates the file;
  `python3 scripts/workflow_backlog.py next` names the item `/milestone-plan`
  would take (read-only).
- Acceptance marks the item `done` and regenerates the page inside the
  acceptance commit.
- `tests/test_backlog.py` pins the file against the archive and checks that the
  page equals what `generate` would write, byte for byte.

The file's accepted form and every command are in
[the backlog file](../ai-workflow/BACKLOG_FILE.md).

## Lifecycle scenarios

A scenario is a scripted run of one whole lifecycle path (a full lifecycle to
merge, a human gate, a worker failure, a killed Controller and its recovery,
a squash release, notifications, a usage pause, the read-only commands, the
settings file, a review loop stopped at the round cap, the four review modes) against disposable repositories, a scratch origin and the
fake `claude`, `gh`, `workflow-manager` and SignalHub. It launches no model
and touches no network. Scenarios are test-side code: they live in
`tests/scenarios/`, the runner is `tools/run_scenarios.py`, and `controller/`
gains nothing, so adding one is never a release.

```bash
python3 tools/run_scenarios.py list                  # the catalogue
python3 tools/run_scenarios.py run                   # all of it, about 40 s
python3 tools/run_scenarios.py run scenario-trunk-drift
python3 tools/run_scenarios.py check                 # re-validate what run wrote
```

`list` and `run` both load the scenarios inside the sandbox, so on a machine
without user namespaces they exit 2 unless `--degraded-diagnostic` is passed
(its reports are not evidence).

`run` writes one `<flow_id>.json` per scenario and an `index.json` under
`.ai-review/scenario-evidence/` (or `--output DIR`). Each record has the keys
of the protocol's `functional_evidence` (`flow_id`, `status`, `head`,
`ran_at`, `summary`, `log_digest`, `run_ref`, `reporter`), and the Workflow's
own `ingest_functional_evidence` accepts it. Flow ids are
`scenario-<name>`, and `scenario-kill-and-resume-<point>` for the six kill
points. The `summary` is the ordered observations (exit codes, phases,
commit subjects, worker invocation counts, normalised record digests), with
scratch paths, timestamps, pids, tokens and commit ids normalised, so two
runs against the same commit give the same `summary`. `run` exits 0 when
every scenario passed, 1 when one failed (a `failed` record is still
written), and 2 when it is refused and writes nothing: the code paths
(`controller/`, `tests/`, `tools/`, packaging) differ from `HEAD`, or the
sandbox is unavailable. `--check-budget` makes the runner exit 1 when the
catalogue exceeds 120 s.

**The sandbox.** Every scenario runs in user, network and mount namespaces
that each descendant inherits: no connection beyond loopback, every real
location (the checkout and its Git directories, the Controller's config and
state directories, the real runtime root) read-only, a `PATH` of only the
fakes and the allowed tools, and a sanitised Git environment. It is set up
in a privileged phase and then runs as your uid with no capability. There is
no PID namespace, on purpose: the Controller's liveness and lock answers
must match a host run. Without user namespaces (some distributions
restrict them) the runner exits 2 and the suite skips the scenarios; under
`CI` they fail instead, so a green CI run means the sandbox was exercised.
GitHub's `ubuntu-latest` image restricts them through AppArmor
(`kernel.apparmor_restrict_unprivileged_userns=1`), so the generated
`tests.yml` lifts the restriction in the `tests` job before the shard runs;
on such an image locally, run
`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` or use the
diagnostic.
`--degraded-diagnostic` runs without enforcement for local debugging and
writes reports that are not evidence.

**What is enforced, and what is only detected.** The namespaces and the
`PATH` are enforcement. An audit hook that fails a scenario launching an
executable outside the scratch `bin/` is a detector only: it covers the
in-process Controller and child Controllers started through the kit's
bootstrap, not what an allowed shell or git hook launches, a `python -E`
child, or a re-exec.

**The fixture's base and the classification guard.** The scenario fixture
measures its work item from the checkout's own tip (`pin_base_to_checkout` in
`tests/test_run_scenarios.py`), not from a commit recorded in a state file, so
a file added to the repository can never reach the Workflow's
implementation-stage classification through an old base. A guard test,
`FixtureClassificationTest`, checks that classification without the sandbox:
it fails naming any file the fixture commits that the work item's declaration
neither lists nor excludes, so CI catches it even where the scenarios are
skipped.

**What a `passed` record proves.** That a scripted path ran on that commit
and produced those observations. It does not prove a real worker behaves:
the fakes follow the contract suite in `tests/test_fake_claude_contract.py`,
and the live-worker test stays opt-in. One path is not covered: anything a real
forge or SignalHub does that the fakes do not. (`scenario-review-mode-single-provider`, in `tests/scenarios/review.py`, drives `auto`, `cross-model`, `single-provider` and `manual` through `cli.main` against the fake `codex` and the fake review `claude`; the lowered-policy signal is the captured one, patched in, because the stub manager reports no adoption. A usage limit reached
*mid-job* is covered by the `usage-limit-mid-job-waits-and-repeats`
scenario, with the sanitised real stream replayed by a fake worker.) Records carry no signature; the gate policy
(step C10) decides what to require and whether the reporter and commit are
trusted.

**Adding a scenario.** Register a function with `@scenario(flow_id,
covers=...)` in a module `tests/scenarios/catalogue.py` imports. It receives
the kit, drives the real `cli.main`, records `kit.observe(name, value)` and
asserts outcomes only, never a function's branches (those stay in the unit
tests). Add a mutation check to `tests/test_scenarios_negative.py` that
breaks its claim and requires the scenario to fail, so it cannot pass
vacuously. `tests/test_scenarios.py` generates one `TestCase` class per
scenario, which the shard planner treats as one atom; add its measured time
to `tools/test_timings.json` with `tools/run_tests.py timings merge`.

## Shared lifecycle snapshots

The protocol lifecycle test classes (`tests/test_protocol_lifecycle.py` and the
classes built on it) used to drive a whole repository to the same row once per
case. `Lifecycle.reach(name, drive)` now drives to a row once per test process,
keeps the built tree (`fixtures.take_snapshot`), and gives every later life
with the same inputs a copy (`fixtures.restore_snapshot`) instead of driving
again. The snapshot is never writable by a test; a write to one copy is not seen
by the next. A copy is put back at the path of the first build, because a
bundle's `MANIFEST.md` records `worktree_root` and its `bundle_id` hashes it, so
a relocated copy would fail verification. If that path is in use, or the copy
fails, the life drives fresh and nothing is overwritten. Use `reach` for a new
lifecycle class that rebuilds the same row; the scenario kit (`stub_dir`) always
drives. `tests/test_shared_snapshot.py` proves the isolation, the rebased paths
and the fallbacks.

A key holds what the drive reads and nothing else. `snapshot_inputs()` returns
a mapping from a part name to its value, and `reach(name, drive, late=(...))`
builds the key from the parts not named late. A late part is one the drive for
that row never reads: it is read only through `life.late(name)`, which raises
`AssertionError` while a drive that declared it late runs, so a drive that does
read it fails in the test that declared it. After the drive or the restore
`reach` puts the life's own value back (`apply_late`). A part the guard trips on
stays in the key, and so does one the guard cannot see (`LoopLifecycle`'s
`world`, read through the forge seam). `_ReviewCase.setUp`
(`tests/test_review_job.py`) reaches the plan gate through `reach` too; the
clock its drive wrote records at is saved with the tree (`review_now`), and a
class that cannot share sets `SHARE_SNAPSHOT = False` and says why.

Every outcome is counted by row name (`fixtures.snapshot_counts()`: `built`,
`restored`, `in_use`, `copy_failed`, `unkept`, and the no-op `missing` and
`already_kept`; `kit_drove` from `reach`). Set `WFC_SNAPSHOT_REPORT` to a file
and each test process appends one JSON line with its counts when it exits; it
is off by default and changes no decision. A refusal for a path in use is
correct, not a miss: a tree records its own path, so a second live copy of one
row in one test must drive. The counts are per process, so a row is built once
on every shard that reaches it; the scenario kit always drives and counts
`kit_drove`, which is 0 in a full run.

### Placing the classes that share a snapshot

A snapshot is kept per test process, so a row is driven once on every shard
that runs a test reaching it. The planner (`tools/test_shards.py`) therefore
prefers to put the classes that reach one snapshot key on one shard, so that
shard drives the row once and restores it for the rest.

- **The table.** `SNAPSHOT_AFFINITY` maps a group name to a tuple of atom keys.
  A group is one snapshot *key*, not a row: the name is the key's label, the
  row name plus the first ten hex digits of a SHA-256 of the key's canonical
  JSON (`fixtures.snapshot_key_label`, the same in every process), so two
  inputs of one row are two groups. An atom is in at most one group: a class
  that reaches several keys is declared under the key most of its test ids
  reached, ties by the lower label.
- **The bound.** A group is placed as one unit of the members that fit
  `AFFINITY_MAX_SHARE` (0.5) of the mean shard load, walked largest first; a
  member that does not fit is skipped, a smaller one still joins, and the rest
  are placed alone. So one group never takes more than half an even shard. The
  shard count is still the formula's over the atoms, and while there are fewer
  units than shards the smallest unit is split back, so no shard is empty.
  Only controller atoms join a unit. An empty table gives today's plan.
- **Advisory.** The table decides where a class runs, never whether it runs. A
  member that no longer names an atom is ignored by the planner; a rename or a
  deletion never refuses a plan or a run. `tests.test_test_shards`
  (`CommittedSnapshotAffinityTest`) fails on a stale or duplicated member, an
  atom in two groups, a group of one, a conformance or exclusive atom, and a
  module placed out of the shard matrix, so the table is kept honest in CI and
  not at plan time. A stale table costs only the saving.
- **Measure and refresh.** Plan the modules that reach a row, then run the plan
  with the report on, and read the `users` object of each report line (the test
  ids per key label); map the ids to atoms and group them as above. `<modules>`
  is every module that calls `reach` or subclasses a class that does (find them
  with `grep -ln "\.reach(\|test_protocol_lifecycle\|test_review_job" tests/test_*.py`,
  then add the modules their tests import a lifecycle from); the 21 that
  CI2g measured are listed on [its page](../items/workflow-controller-ci2g.md#measured):

  ```
  python3 tools/run_tests.py plan --profile ci --ci-placement --output plan.json <modules>
  WFC_SNAPSHOT_REPORT=report.jsonl python3 tools/run_tests.py --replay plan.json --jobs 3 --results-dir res
  ```

  Sum `built` per row over the lines for the saving; run it once with the
  table emptied and once filled to compare. The figures are local, not a
  runner's.
- **A new snapshot-reaching class.** Nothing is required: it runs, and without
  a group it only costs a build per shard that runs it. To get the saving,
  measure as above and add it to the group of the key it reached most; the
  guard test names a wrong entry.

## Process starts per lifecycle step

A lifecycle step in the tests starts many processes: each protocol query is
one interpreter plus six `git` calls of its isolation, and every
`managed_repo.inspect` is one `describe`, two stub-manager runs and about seven
`git` calls. The drivers ask for fewer of them; the production path does not.

- **What production keeps.** `job.execute_step` still asks the Workflow for
  `describe` at admission, `verify` (the preflight), `next-action` to decide,
  a second `next-action` bound to the state identity (`check_currency`), the
  `describe` calls that compare the release after a worker, and `reconcile`.
  Each is a safety check and no test change touches one. `managed_repo.inspect`
  is never cached in production.
- **The decided row.** A driver used to record the row with a direct
  `next-action` query before the step, and the step's `decide` asked the same
  question again. `Lifecycle.decided_row(rows)` (`tests/test_protocol_lifecycle.py`)
  wraps `protocol.next_action` for one step, passes every call through, keeps
  the row of the first call made without `expect_state_identity` (the decision;
  the `check_currency` call carries the identity) and appends it in a `finally`,
  so a step that raises still records its row. A step that never decided asks
  directly afterwards. Use it in a new driver in place of a pre-step query; the
  post-step `row()` assertions stay.
- **The cached inspect.** `fixtures.inspect_unchanged(root, manager_bin)` returns
  a deep copy of the previous successful `managed_repo.inspect` while its key is
  equal. The key is the root, the stub's path, bytes and mode bits, the bytes of
  `.workflow-manager/installation.json` and the sha256 and mode of every file
  that record lists as managed. A refusal is raised again and never kept; one
  entry is kept per root. It assumes the target's Git configuration and hook
  files do not change between two steps of one test. The four lifecycle drivers'
  `inspect()` call it; a test of `managed_repo.inspect` itself calls that
  directly.
- **Counting.** `fixtures.count_process_starts()` hooks `subprocess.Popen.__init__`
  and counts each start as `git`, `protocol:<operation>`, `manager` or `other`,
  restoring the hook on exit and on error. Prove a saving as a relative count
  (the same step with and without the call differs by exactly the removed
  query), as `tests/test_step_cost.py` does, not as an absolute budget.

## Throwaway Git repositories

Every Git repository a test creates goes through `fixtures.git_init` or
`fixtures.git_clone` (`tests/fixtures.py`). Both write
`maintenance.auto=false` and `gc.auto=0` into the new repository's own
config, so no Git command a test runs starts automatic maintenance in
the background. Those detached maintenance processes outlive the test,
are re-parented to whichever process is the nearest subreaper (a
supervising Controller, when the suite runs inside a worker), and
accumulate there. The keys are written per repository rather than set
through `GIT_CONFIG_*`, because many tests replace the environment on
purpose. `tests/test_fixtures_git_hygiene.py` fails on any other
`git init` or `git clone` under `tests/` (the vendored
`tests/workflow_releases/` trees excepted).

## Workflow release trees

Every Workflow-derived check in the Controller's tests reads a vendored tree,
with one named exception: the review-round tests (`tests/test_review_rounds.py`
and `tests/test_review_round_lifecycle.py`) read this repository's installed
`scripts/`, because they compare the Controller's copy to the Workflow's
current behaviour and call `workflow_protocol._plan_review_round`, which no
vendored tree before 2.12.0 has. Every Workflow release the Controller admits
(`controller.managed_repo.VALIDATED_WORKFLOW_RELEASES`, and each protocol-mode
release that is checked: 2.7.0, 2.9.0 and 2.12.0) is vendored under
`tests/workflow_releases/<release>/`: the `.claude/commands/*.md` files (seventeen
up to 2.7.0, twenty-two for 2.9.0 and 2.12.0),
`scripts/workflow_state.py`, `scripts/workflow_fingerprint.py` and
`scripts/prepare-ai-review.sh`, at their target paths and modes, and, for a
release that ships the protocol, `scripts/workflow_protocol.py`, its sibling
`scripts/workflow_test_harness.py` and
`docs/ai-workflow/orchestration-protocol-v1.schema.json`. A release that ships
gate policy (2.9.0 and 2.12.0) adds `scripts/workflow_forge.py` and
`scripts/workflow_gate_policy.py`; without them the tree could not import. Each tree's
`RELEASE.json` records the Workflow Manager commit it was taken from and each
file's sha256 and executable flag, equal to the Manager's manifest. The
Workflow-derived inventories (the phase set, the command partition, the
user-only set, property 5), the decision goldens, the query tests and the
migration tests all run against these trees, once per admitted release.
`WorkflowGivenRoundTest` in `tests/test_review_round_lifecycle.py` runs the review round cap on the vendored
2.12.0 tree, where the Workflow's own answer carries `snapshot.review_round`, and checks that the cap gate and
`telemetry` report that number; the other lifecycle tests run on 2.7.0, where the Controller's count is the only
source. A plan in a disposable repository carries a `<!-- CPn -->` anchor pair for each checkpoint, which 2.12.0
requires and older releases ignore.
This repository's own installed Workflow needs no vendored tree.
`InstalledReleaseTest` reads the installation record and admits it through the Controller's own capability rule
(the release manifest, the release contract and the profile check that
`managed_repo` applies), with no version literal, and checks the installed
files against the digests and modes in `installation.json`; a modified, missing
or extra file fails by name. Protocol major 1 itself is pinned by a separate
test that installs every vendored protocol tree into a disposable repository.
So updating the installed tree through Workflow Manager needs no code change.

Only `tools/workflow_releases.py` (stdlib only) writes these trees:

```bash
python3 tools/workflow_releases.py check     # every tree against its RELEASE.json; exit 1 names each problem
python3 tools/workflow_releases.py sync 2.6.0 --from ../workflow-manager/distribution/workflow
python3 tools/workflow_releases.py sync 2.7.0 --from DIR --archive-sha256 SHA256   # DIR/2.7.0: the published archive, unpacked
```

A tree taken from a published release archive, as 2.7.0's is, records the
archive's sha256 (`archive-sha256:<digest>`) as its provenance instead of a
Workflow Manager commit.

`check` also reports a file the record does not name and an admitted
release with no tree. `sync` copies the subset from a Workflow Manager
checkout's `distribution/workflow` directory and refuses when that
release's directory differs from the recorded commit
(`--manager-commit`, default `HEAD`) or a file's digest differs from the
manifest. With a local Workflow Manager checkout (a sibling
`../workflow-manager`, or `WORKFLOW_MANAGER_DISTRIBUTION` naming its
`distribution/workflow` directory), `tests.test_workflow_releases` also
compares each record with the Manager's manifest; CI has no checkout and
skips that class.

The decision goldens have one file per admitted release. Their generators
take `--release` (default `2.5.1`, the reference release), and `--check`
compares without writing:

```bash
python3 tests/golden/generate_plan_stage_decisions.py --release 2.6.0 --check
python3 tests/golden/generate_external_implementation_review_decisions.py --release 2.6.0 --check
python3 tests/golden/generate_no_policy_lifecycle.py --check                 # 2.5.1 only
python3 tests/golden/generate_protocol_vs_legacy_differences.py --check     # 2.7.0 against 2.6.0
```

Without `--check` a generator rewrites its golden, so only run it that way
to change the golden on purpose. The 2.5.1 plan-stage generator's `--check`
reports one known difference (the `AMENDING_PLAN` decline reason), which
`tests.test_golden_plan_stage_decisions` reverts as its one permitted
difference before comparing; that test, not the bare `--check`, is the
check for that file, and a failing bare `--check` on the default file is
expected.

`tests/golden/protocol_vs_legacy_differences.json` runs the same fixture
repositories through the Workflow's `next-action` (2.7.0, protocol mode)
and through 1.6.0's own decisions (2.6.0, legacy mode), and records where
they differ: exactly the seven differences D1-D7 of
[Protocol mode](automation.md#protocol-mode-workflow-27-and-later).
`tests.test_protocol_equivalence` asserts each by name, so a new
difference fails the suite until it is reviewed.

**How a release is admitted** (1.7.0 and later) is two-way, in
`managed_repo.inspect`. A release with a
`controller.workflow_contract.RELEASE_CONTRACTS` entry (2.5.1, 2.6.0) is
legacy mode, by exact release, as below. Any other release is admitted by
capability, with no code change: protocol mode when its installation
record's `managed` map lists `scripts/workflow_protocol.py` and `describe`
answers protocol major 1 (`controller.protocol.PROTOCOL_MAJOR`), else
refused (`no_protocol`, `unsupported_protocol_major`, or the older
reasons). A later protocol-mode release therefore needs no entry; to test
against one, vendor it and rerun the suite. A protocol answer is validated
against `controller/protocol_schema.json`, a byte-for-byte copy of the
2.7.0 schema whose sha256 a test pins. The record
is [ADR 0010](../adr/0010-orchestration-protocol-admission-by-capability.md).

**Admitting a future legacy-mode Workflow release** is a deliberate act in
a reviewed plan, never a version-string edit:

1. vendor it: `python3 tools/workflow_releases.py sync <release> --from ...`;
2. measure what changed against the previous release: the phase set, the
   command files and the user-only set, the state writers each automatic
   command declares (property 5), and anything the Controller reads from
   Workflow's files or asks Workflow's queries. For a release that runs
   queries, list the Git commands each query can run: the query's Git
   isolation (`workflow_contract._git_isolation`) relies on 2.6.0's queries
   never asking Git for a patch, a log, a checkout or a fetch, and on
   `post-index-change` being the only hook they fire
   (`workflow_contract._QUERY_HOOK_EVENTS`, which a hook the query fires
   refuses). `tests.test_workflow_contract.GitIsolationTest` pins both for
   2.6.0: it installs every hook githooks(5) names and runs the release's
   queries in place;
3. give it a `controller.workflow_contract.RELEASE_CONTRACTS` entry, with
   the query scripts' sha256 from the Manager manifest when it runs queries,
   and per-release writer declarations in `job.expected_outcomes_for` where
   its commands write differently;
4. add it to `VALIDATED_WORKFLOW_RELEASES`, generate its decision goldens,
   and run the whole suite, which runs every per-release inventory for it;
5. prove the migration from the previous release
   (`tests/test_workflow_release_migration.py` is the model).

The record of the 2.6.0 admission is
[ADR 0006](../adr/0006-workflow-release-admission-and-per-release-contracts.md).

## Adding a harness or a git host

**A harness** is one adapter, one converter and one captured sample:

1. Add a `HarnessAdapter` to `controller/harness.py` and to `ADAPTERS`: its
   name, reviewer name, family, roles, restriction abilities, usage reporting,
   the command that verifies a build of it (`build_verification`, or `None`
   when the Controller checks no build), and the version its captures were taken
   from (`pinned_version`, informational). Extend the pinning tests in `tests/test_harness.py` so
   the objects that launch the harness cannot drift from the declaration.
   Then run `python3 tools/harness_table.py --write`, which rewrites
   [`docs/guide/harnesses.md`](harnesses.md); the same applies when an existing
   adapter gains or loses a role or its `pinned_version` changes, which every
   pin bump does (a pin bump changes the informational version only, not
   which builds launch).
   A harness that declares the `worker` role also registers a launcher in
   `LAUNCHERS` in `controller/worker_launch.py` (the object that starts its
   worker; `ClaudeCodeLauncher` is the only one today); a test fails when the
   adapters declaring the role and the registered launchers disagree.
2. Add a converter to `controller/usage_record.py` that builds a `UsageRecord`
   from the harness's own output, following the record's meanings (input
   excludes cached tokens, output includes reasoning) and returning `null` with
   quality `unknown` for any figure the harness does not give.
3. Capture a real sample under `tests/harness_contract/<harness>/` and test the
   converter against it. A derived sample is labelled as derived in its first
   line.

**A git host** is a `ForgeAdapter` in `controller/forge.py` (`FORGES`): its
`kind`, the constructor of the class implementing the `Forge` protocol and its
`ForgeCapabilities`. The registry's keys must equal `repo_policy.FORGE_KINDS`
(a test pins this), and an unregistered kind raises
`ForgeKindUnregisteredError`.

**Maintaining the price table.** `controller/prices.json` holds a `version`, the
`currency`, the `unit` (price per token, in the table's currency), the `date`,
the `source` and the prices per model identifier. A price change adds a new table
`version` with its source and date; it never edits history. A price is taken from
the provider's published API pricing page on the day it is entered, never from
memory, and the page URL and the day are recorded in `source` and `date`. A model
the Controller launches by default needs a complete price (a test collects them
and fails for one that has none); an alias names no fixed model and gets none. The table
holds one price per group: a model priced by prompt length is entered at its lower tier,
and a cache write at the provider's shortest-duration write rate (five minutes for
Claude, 30 minutes for OpenAI), and `source` says so, because a
cost derived from the table is then a lower bound for longer prompts and for longer-lived
cache writes (a cost the harness reports is kept as it is). A changed converter,
or a new version of a harness, is a new converter version. Stored records keep
the version they were computed under and are never rewritten.

## Design records

Every design decision behind the Controller is recorded either in an ADR or in
the reviewed plan of the milestone that made it. The
[documentation map](../README.md#design-decisions) lists them all.
