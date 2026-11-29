# Continuous integration and releases

> For: maintainers of a repository that releases through the Controller, and of this one. Last checked with: Controller 1.9.0; Workflow 2.10.0.

[Back to the documentation map](../README.md)

## Continuous integration

`CI` (`.github/workflows/ci.yml`) is the one workflow that GitHub starts on
its own. It runs on every pull request, every push to `main` and on
`workflow_dispatch`, and calls two reusable workflows, each of which can also
be run by hand:

```text
pull request, push to main, manual run
  └─ ci.yml  "CI"
       ├─ reuse                         (main only, CI_MAIN_REUSE=on)
       ├─ validate ── tests.yml  "Tests"
       │                ├─ changes, docs-tests (shared python-tests.yml), docs
       │                └─ plan, tests (<i>), tests-result, package
       ├─ after-merge-determinism (2 legs), after-merge-mutations (2 legs)   (after validate, not on a pull request)
       └─ build-publish ── build-publish.yml  "Build and publish"
                             (main only, once validate succeeded)
                             release-plan, release-target-*, build, publish
```

`.github/workflows/tests.yml` is the single definition of required
validation. `CI` calls it, and it can be dispatched by hand on any branch (a
manual run never reuses another run's results). `build-publish.yml` does not
call it: test orchestration belongs to `CI`. `tests.yml` has seven jobs, each on `ubuntu-latest` with
Python 3.12 and read-only permissions (`tests-result` also has
`actions: read`, which only the reuse path below uses):

- `changes`: decides whether the pull request changes anything but
  documentation (`python3 tools/ci_changes.py detect`). It checks out the
  full history, because it compares the merge ref with its first parent,
  and exposes one output, `code`. See
  [Documentation-only pull requests](#documentation-only-pull-requests);
- `docs-tests`: runs the two test modules that read the real documentation
  and backlog files (`tests.test_docs` and `tests.test_backlog`) on every
  event, through the shared `python-tests.yml` workflow of
  `RodrigoFAbreu/action-workflows` (on its `main` branch). The shared
  workflow checks out this repository itself and runs
  `python -m unittest discover` with the inputs given here: the `tests`
  directory, the repository root as the import root, and a file pattern that
  selects exactly those two modules (`DOCS_TEST_PATTERN` in
  `tools/ci_workflows.py`; a test fails if it selects any other file). Generic
  discovery is used only for these two modules: both are stdlib-only, need no
  install and start no process, so it runs them exactly as before. Its check
  is `validate / docs-tests / Python tests`;
- `docs`: runs `python3 tools/check_docs.py` on every event, whatever
  `changes` says, once `docs-tests` succeeded (a failed `docs-tests` skips
  it, and `tests-result` then fails). It is a job of its own so that a
  documentation failure never hides the shards' feedback on a code pull
  request, and so that a pull request that skips the shards still has its
  documentation checked;
- `plan`: (only when `code` is `true`) plans the whole CI selection with
  `tools/run_tests.py plan --profile ci --ci-placement`: every test
  `python3 -m unittest discover -s tests -t .` loads, except the modules the
  committed CI placement (`CI_PLACEMENT`) moves elsewhere, in duration-balanced
  shards, from the committed `tools/test_timings.json`. Since CI2b that
  placement also excludes the nine frozen Workflow conformance suites (the
  managed `workflow-conformance` job runs them) and
  `tests.test_functional_lifecycle` (the `scenario-functional-*` scenarios run
  the same flows). Its outputs are the shard indexes,
  their count and the plan's digest, and it uploads `plan.json`;
- `tests`: (only when `code` is `true`) one matrix job per planned shard (`fail-fast: false`). Each
  recomputes the plan from the checked-out commit, refuses to run unless
  its digest equals `plan`'s, runs its shard (its Controller tests; since CI2b
  a CI shard holds no Workflow conformance suites, which only a local shard runs
  beside its Controller tests, see [How a shard runs](#how-a-shard-runs)) and uploads its result
  record and log as the `results-<i>-attempt-<a>` artifact, where `<a>`
  is the run attempt (`github.run_attempt`), also written into the
  record. A shard that does not pass, or that leaked a process, fails its
  job and prints its failing tests with their traceback tails, or the
  leaked processes, in its own step log;
- `tests-result`: runs even when a shard failed or never started, and
  aggregates every shard's result (see
  [Re-running failed jobs](#re-running-failed-jobs)). When `code` is
  `false` it skips the aggregation and the upload and only checks that
  `changes` and `docs` succeeded (see
  [Documentation-only pull requests](#documentation-only-pull-requests)). It passes only if
  every planned test ran exactly once and passed and no shard leaked a
  process; a missing plan or a missing shard result fails it. It uploads
  the plan and the records it counted as the `timings-ci-attempt-<a>`
  artifact. `tools/test_shards.py`'s CI placement keeps `tests.test_packaged_runtime`
  (run by `package`) and `tests.test_integration_disposable_repo` (which
  needs the live `claude` binary and real spend) out of the plan;
- `package`: builds the wheel, verifies it with
  `tools/release.py verify-wheel --local`, runs the package-placed
  modules (`tests.test_packaged_runtime`), then installs the wheel with
  pipx and checks `--version`'s first line.

What `CI` does depends on the event:

- **A pull request**, milestone branches included (they are validated
  through their Draft PR): `CI` calls `validate` and nothing else; `reuse`,
  the `after-merge-*` checks and `build-publish` are skipped. A newer push to
  the same pull request cancels the run in progress (concurrency group
  `CI-<ref>`). Pushes to other branches without a pull request are not
  validated.
- **A push to `main`**: `CI` calls `validate` (after `reuse` when
  `CI_MAIN_REUSE` is `on`) and, once it succeeded, the two whole-catalogue
  scenario checks that no longer run on a pull request (see
  [Checks that run after the merge](#checks-that-run-after-the-merge)).
  When `validate` succeeded it calls `build-publish.yml`, handing it the
  results of `validate` and of both checks, so the commit is validated once
  before a release. `build-publish.yml`'s `release-plan` job classifies the
  commit, and its `build` and `publish` jobs run only when a release is due
  or resumable (see [Releasing](#releasing)). A failed or cancelled
  `validate` skips `build-publish` entirely. `main`'s runs never cancel one
  another (concurrency group `main-release`). GitHub keeps one running and
  one pending run per group, so a burst of merges can replace a pending
  `main` run. Then the `after-merge-*` checks do not run for the replaced
  commit. Nothing is lost for the release: classification compares with the
  last release tag in the commit's history, not with the previous push, and
  the release gate checks the commit it publishes (see
  [Checks that run after the merge](#checks-that-run-after-the-merge)). So
  `main` is checked on every surviving `main` run, not on every commit.
- **A manual run** (`workflow_dispatch`, no inputs): on `main`, exactly
  what a push does, in the same `main-release` group (reuse is never taken
  for a manual run); on any other branch, `validate` and the `after-merge-*`
  checks, in a concurrency group of the run's own, and no publication. See
  [Running a workflow by hand](#running-a-workflow-by-hand).

`publish` is the only job with write permission (`CI`'s `build-publish`
job grants `contents: write` because a called workflow can never have more
than its caller grants, and `build-publish.yml` gives it to `publish` alone),
and every action outside `tests.yml` is pinned to a commit SHA.
`main.yml`, the separate trunk workflow before `CI` became the one entry
point, is retired: `python3 tools/ci_workflows.py --check` fails while it
exists.

`workflow-conformance.yml` is managed by the Workflow Manager and is
untouched. It runs the nine conformance suites in one job, on every
pull request and every push to `main` (10 to 15 minutes in recent runs), and it is
the one place they run in CI: since CI2b `validate` no longer runs them through the
planner (`CI_PLACEMENT["conformance"]` is `EXCLUDED`), so the managed job is the
gate and its check name, `workflow-conformance`, is a required check (see
[Repository settings](#repository-settings)). `tests-result`'s coverage proof
therefore covers the Controller tests and no longer the conformance suites;
`tools/test_shards.py`'s tests pin that the excluded conformance ids equal the
suites the managed file lists, so a suite added to the managed file is excluded
automatically and one dropped from it cannot stay in the shards. A local full run
(`python3 tools/run_tests.py` with no `--ci-placement`) still runs all nine.
The managed job is a floor on when all of a pull request's checks finish (10 to
15 minutes); the three shards run much longer than that, so the wall time of a
shard counts.

The moved-base residual (accepted in CI2b, open decision O2). `workflow-conformance`
runs on the pull request's own merge tree at its last run. When `main` moved after
that run, the squash commit that lands is a different tree, and `build-publish`
does not wait for the managed job's result on the pushed commit, so such a commit
can be released although the conformance suites never ran on its tree. The managed
job does run on the push to `main`, after or beside the release. Making
`build-publish` wait for it is a change to the release workflow and is its own
backlog item, not part of CI2b.
`release.yml` is gone: pushing a `v*` tag by hand triggers nothing.

The CI plan uses the `ci` profile: a target of 180 s of work per shard,
at least 2 and at most 3 shards (`CI_MAX_SHARDS` in `tools/test_shards.py`),
from the committed `tools/test_timings.json` only. The maximum wins today, so
CI runs three shards. The maximum is a runner budget, set by CI3 (see
[The six-runner limit](#the-six-runner-limit)): the owner's standard is at most six
simultaneous runners per repository, and a higher ceiling is the owner's decision,
not the planner's. Before CI3 the ceiling was six shards; on the timings refreshed
on 2026-11-08 the planner's longest-shard estimate was about 24 minutes (1439 s) at
six shards, 1288 s at seven and 1233 s at eight (the offline plans of CI1b), and
the same work over three shards takes about 54 minutes by the planner's estimate. Refresh `tools/test_timings.json` (see the development
guide) when the longest shard drifts well past that estimate; it was refreshed on
2026-11-17 (CI2) from three real three-shard runs of CI (43855824846, 43864443959
and 43879797542), and drifts within days as the Codex and scenario tests grow. A
ratchet (`MAX_UNTIMED_TEST_SHARE`, 20 percent) fails the suite when the atoms
without an entry hold too much of the CI-placed tests, so an overdue refresh is
noticed. On the refreshed file the planner estimated 3494 s for each of the three
shards; CI2b's placement (below) takes that to 2808 s. A stale or missing entry costs wall time
(the shard count and the balance), never coverage. The plan is
deterministic: each `tests` job recomputes it and refuses to run on a
digest mismatch, so the matrix carries only shard indexes. Every
`tests-result` summary states the coverage check's verdict. A failing
run's summary also names each failing test, its shard, the shard's log,
the artifacts to download (`results-<i>-attempt-<a>` holds the log,
`test-plan` the `plan.json` the replay command reads) and the
reproduction commands.

What bounds the longest shard. Since CI2b the conformance suites are not in the
shards, so the `acceptance_matrix` suite (1153.6 s in the committed timings) is no
longer a floor of any shard; the managed `workflow-conformance` job carries it. Before
that, on a shard it shared with Controller tests the lane contention of 1.15 made it
about 1327 s, and at three shards it was never the floor: the Controller lane was
always the longer one (about 3038 s against the matrix's 1154 s on the shard that held
it, in the plan of CI2), so the shards balanced on the Controller atoms. At the six to eight shards of CI1b the matrix
did set the estimate (at seven every shard was about 1288 s, and at eight it ran
alone while the longest shard was 1233 s, only 55 s below seven). Cutting it
needs the suite's `shards` option, which belongs to the frozen Workflow content, so
that is a separate upstream step and is not done here. The other atoms that stay whole
are the single-test ones: the generated `Scenario_*` classes (the four
`scenario-functional-*` ones are the largest) and, before CI2b, the conformance
`protocol`, `state` and `gate_policy` suites and the four `tests.test_functional_lifecycle`
classes, which have left the shards; a class of one test cannot be made smaller by
moving methods. The largest
checks outside the shard estimate are the two leg classes of `tests.test_catalogue_determinism`
(`CatalogueDeterminismLeg0Test` and `CatalogueDeterminismLeg1Test`, 537.7 s each since CI2h;
the single class they replace was 1075.4 s), which `CI_PLACEMENT` runs on `main` after the merge. Six classes of several
tests that held a shard up were split along their test methods in CI1b, and a ratchet in
`tests.test_test_shards` keeps a multi-test class from growing back past 200 s.

### The six-runner limit

The owner's standard is at most six simultaneous runners per repository
(CI3). `RUNNER_LIMIT = 6` in `tools/ci_workflows.py` is that number, and
`tests.test_ci_workflows.RunnerLimitTest` proves it from the generated
workflow models, with no assumption about how long a job runs: it flattens the
called workflows into one job graph, takes the heaviest set of jobs with no
`needs` path between them, and adds the runners outside that graph for every
event and every `CI_MAIN_REUSE` mode (the managed `workflow-conformance` job,
`PR title` on a pull request, and `reuse-report` of `main-reuse-report.yml` on a
push to `main` where its condition holds). The mechanisms:

- the shard matrix always carries `max-parallel: 3` (`TEST_MAX_PARALLEL`), and
  `CI_MAX_SHARDS` is 3, so three shards are planned and three run at once; a test
  ties the two (`TEST_MAX_PARALLEL <= CI_MAX_SHARDS`, read from the planner);
- `docs-tests`, `docs` and `package` are one lane: `docs` needs `docs-tests`
  and `package` needs `docs` and runs on `!cancelled()`, so an upstream result
  never skips the required `validate / package` check;
- the two `after-merge-*` jobs wait for `validate`, so they no longer run beside the
  shards;
- on a push to `main` after `validate` the runners are the two legs of the
  determinism job, the two legs of the mutation job (see "Checks that run after
  the merge"), the managed `workflow-conformance` job and `reuse-report`: six,
  the limit exactly. A third leg of either check would fail the test, not the run.

The count of `docs-tests` as one runner is an assumption: it calls
`RodrigoFAbreu/action-workflows/.github/workflows/python-tests.yml@main`, a
workflow on a mutable ref that this repository does not pin and the test cannot
read offline (it has one job today). The test pins the `uses` value so a change of
the called workflow is a visible edit. The limit is per run: GitHub has no
cross-run runner limit in workflow files, so several open pull requests, or a pull
request beside a `main` run, add up (the Controller opens one milestone pull
request at a time).

The cost is wall time: the pull request's checks take about 54 minutes by the
planner's estimate (the measured run is in the
[item page](../items/workflow-controller-ci3.md#measured-run)), against the
15 to 20 minute target. [CI2](../items/workflow-controller-ci2.md) starts from
that figure.

### Documentation-only pull requests

A pull request whose every changed path is documentation skips `plan` and
the `tests` shards, about 24 minutes of the roughly 25 a pull request
took. It still runs `docs-tests`, `docs` and `package`, and the required check
`tests-result` still reports. The decision is a job, never a `paths` or
`paths-ignore` filter on the workflow: a filtered workflow would leave the
required check pending forever.

- **The set.** `tools/ci_changes.py` holds the documentation set as data,
  each entry with its reason: the work-item pages under `docs/items/`, the
  release notes under `docs/releases/`, the top-level `docs/*.md` pages and
  `docs/backlog.yaml`. Two top-level pages are not in it, because tests
  read them: `docs/ACTIVE_MILESTONE.md` and `docs/roadmap-archive.md`. The
  guides (`docs/guide/`), the ADRs, `README.md` and the Workflow's own
  records are code for this purpose: a test parses them, so a change to one
  runs the shards. The set holds only paths that no test the shards run
  reads as input.
- **The check: the shards run without the set** (CI2e,
  [#322](https://github.com/RodrigoFAbreu/workflow-controller/issues/322)).
  The `tests` job runs `python3 tools/ci_changes.py hide` after the install
  and before `exec-shard`. `hide` lists the tracked files the set accepts
  (`git ls-files -z`), marks each `skip-worktree`, deletes it from the work
  tree and prints the count, so `git status` stays clean and the checkout is
  otherwise the same. A shard that passes without those files proves, by
  running, that no test it ran needs them, so a change confined to them
  cannot change a shard's result. The `plan` job stays sighted: `exec-shard
  --expect-digest` compares a plan discovered with the set present against an
  inventory discovered without it, so a test generated from a path of the set
  fails loudly. The two documentation-gate modules (`tests.test_docs`,
  `tests.test_backlog`) read the set by design; `CI_PLACEMENT` places them as
  `excluded` from the shards, and `docs-tests` runs them on the real checkout
  (`DOCS_TEST_MODULES`). The step costs no runner. It replaced a static scan
  of the source (about 1,200 lines and four allow-lists) that inferred the
  same thing.
- **What it does not prove.** It proves a path of the set is not needed by
  the tests the shards run. The `main`, package and conformance modules are
  not in the shards, so they do not run blind; a documentation-only change
  still skips only the shards, so their coverage is unchanged. Three limits:
  (1) *Git-object reads*: `hide` changes the work tree and the index view,
  not `HEAD` or the object database, so a test that reads the set through Git
  (`git clone`, `git show HEAD:<path>`, `git archive`, a pinned worktree)
  passes blind while depending on it; the two existing readers
  (`CloneCase` in `tests/test_run_scenarios.py` and the pinned worktree in
  `scripts/workflow_state_demo_test.py`) were checked and name no path of the
  set. (2) *Tolerant readers*: a test that globs a directory of the set, or
  skips when a page is absent, iterates over nothing and passes, so its
  assertions never run against the real files; nothing enforces this now.
  (3) *Successful subtests are invisible*: the runner keeps only the parent
  test's outcome, so no sighted-versus-blind count is compared; the signal is
  a shard that fails or errors.
- **Reproduce it, and move a path out.** In a scratch clone (never in a
  working checkout: nothing restores the files),
  `git clone -q . "$TMPDIR/scratch" && cd "$TMPDIR/scratch" &&
  python3 tools/ci_changes.py hide`, then
  `python3 tools/run_tests.py <modules>`; `hide --dry-run` lists the paths
  without touching them. When a shard fails blind because a test reads a path
  of the set, the path leaves the set; the test does not leave the shards.
  How depends on where the path is classified: a path under `DOCS_PREFIXES`
  or a `DOCS_FILES` entry leaves by narrowing or removing that entry; a
  top-level page leaves by an entry in `DOCS_TOP_LEVEL_EXCEPTIONS` with its
  reader. `NOT_DOCUMENTATION` only records directories already outside the
  set; a line there alone moves nothing.
- **Fail closed.** `code` is `false` only for the three cases below. A
  manual dispatch, a `HEAD` that is not a merge commit (for a pull request),
  an empty diff, a failed `git` call, an unreadable event payload or a path
  outside the set (a rename out of the set counts both ends) all give
  `true`.
- **A push to `main`** (CI2d). `detect` reads the event payload
  (`GITHUB_EVENT_PATH`) and judges the pushed range `before..HEAD`: `code` is
  `false` only when `before` is a real commit, `after` equals `HEAD` and every
  path of the range is documentation. A range of several documentation-only
  commits is `false` too. A new branch (an all-zero `before`), a force-push (a
  `before` that does not resolve) and any doubt are `true`. The skipped push
  runs no `plan` and no shards, but the `after-merge-*` jobs and the release
  gate still run, because they need only `validate` to succeed: about 30
  runner-minutes remain, on purpose, so a documentation-only commit passes
  `validate`. It does not release, though: `tests.yml` exposes the `changes`
  job's `code` as an output, `ci.yml` hands it to `build-publish.yml`, and
  `build` and `publish` (and the `release-target-*` checks) also require
  `code` to be `true`. A documentation-only push could otherwise publish a
  release range that holds unreleased code no shard has run on `main`, for
  instance after a `feat:` push whose shards failed, so that `RELEASE_DUE` or
  `RESUME` waits for the next push that changes code or for a manual `CI`
  dispatch on `main` (always `code=true`). The `release-plan` job says so in a
  notice. The managed `workflow-conformance` job runs as before.
- **A Draft pull request** (CI2d). A pull request whose payload says `draft`
  runs the shards only from the first head the acceptance gate can read: its
  head commit holds a work item whose `phase` is in the review-bound set
  (`REVIEW_BOUND_PHASES` in `tools/ci_changes.py`: from
  `SELF_REVIEWING_IMPLEMENTATION` through the implementation reviews,
  `APPLYING_REVIEW_FEEDBACK`, the functional review, the acceptance and
  technical-approval phases and `MILESTONE_COMPLETE`) and the base commit does
  not hold it at a phase in that set. Until then (`PLANNING`, `IMPLEMENTING`
  and the plan-stage phases, `EXCLUDED_PHASES`) an intermediate push skips the
  shards, which is the waste the item removes (101 cancelled runs since 12
  November cost about 5,500 runner-minutes). A test asserts that the two sets
  partition `workflow_state.KNOWN_PHASES`, so a new phase cannot be skipped
  silently. A missing `draft` key is treated as not a draft (the ordinary
  documentation-path rule applies, so a documentation-only diff is still
  `code=false`); an unreadable state file at either parent runs the shards,
  and so does a pull request that is not a draft and changes code. The reason is the
  Controller's order: it needs green checks at the acceptance commit before it
  marks a pull request ready (`ready_requires_green_checks`), and the
  acceptance gate's `ci_green` reads the checks at the anchor commit, which is
  a draft head. Both need a real run of the shards, so waiting for a
  `ready_for_review` run would deadlock the Controller.
- **`ready_for_review` starts a run.** `ci.yml`'s `pull_request` types are the
  three defaults and `ready_for_review`, so a person who marks a draft ready
  gets the full suite on that head at once. A skipped draft run is a green
  `tests-result` with the reason in the job summary; making it red would turn
  every intermediate push into a defect for the pull-request defect loop. The
  residual: between a person marking a draft ready and the new run registering
  its checks, the draft run's green checks on the same commit are visible for
  a few seconds, so a merge in that window is possible. The Controller never
  does it, and the required checks leave only that window.
- **The aggregate.** In the skipped mode `tests-result` uploads no timings
  and the reuse path is not taken. Its last step, `python3
  tools/ci_changes.py require`, always runs and passes only when `changes`
  and `docs` succeeded and `code` is exactly `true` or `false`; a failed or
  cancelled `changes` job fails the required check.
- **`main` runs everything it cannot prove is documentation.** `CI` calls
  the same workflow on a push and judges the pushed range as above; a
  `workflow_dispatch` is always `true`.
- **Measurement.** On the last 60 first-parent commits of `main` 19 were
  documentation-only under this set, about a third. The live duration of
  the first documentation-only pull request is not recorded yet.

### Checks that run after the merge

Two scenario checks cost about 6 and 16 minutes and no longer run in a pull
request's shards: `tests.test_catalogue_determinism` (every catalogue scenario run
twice, at the same time in two clones, the normalised summaries compared) and `tests.test_scenarios_negative` (the
mutation checks). They stay in a local full run. A pull request keeps a cheap
subset determinism check (`SubsetDeterminismTest` in `tests/test_run_scenarios.py`,
about 10 seconds, three scenarios, the exact name set and equal summaries), which
detects differences these three scenarios expose in the runner or the normaliser
(a break in the normaliser's masking alone does not fail it, because none of the
three observes a volatile value).

On a push to `main`, `CI` runs them as `after-merge-determinism` and
`after-merge-mutations`, each with the same setup as a shard (including
`ALLOW_USERNS`), through `python3 tools/run_tests.py main-check MODULE`. That
command fails closed: it exits non-zero on an empty or short selection, any skip or
any failure, and an older tree that lacks it refuses. They are never reused under
`CI_MAIN_REUSE` and never skipped.

Both checks gate the release. `build` and `publish` need the checks of the exact
commit they publish: the `after-merge-*` jobs when the release target is the pushed
commit, or `release-target-determinism` and `release-target-mutations` when a
`RESUME` targets an ancestor (those run on the target after `release-plan`).
`CI` hands the `after-merge-*` results to `build-publish.yml` as inputs, so
`build-publish` starts once both checks and `validate` have finished (the two
checks wait for `validate`, so the release comes after both in sequence; a
directly dispatched `build-publish.yml` runs neither check and cannot publish). A
missing, pending, failed, cancelled or skipped covering job, or a success for a
different commit, prevents the release. **Timing:** an ordinary release publishes
after `validate` (11.8 to 22.1 minutes across six shards before CI3, much less
under `CI_MAIN_REUSE=on`) and then the `after-merge-*` jobs, which since CI3 run after
`validate` instead of beside it, so an ordinary release now waits the whole duration of
`validate` plus about 15 to 17 minutes for the slower of them
(measured on the first run with them, at 37c80b6, when the two passes ran one after
the other: determinism 32.1 minutes, mutations 17.3; since the passes run at the same
time, the first `main` run after that change, at cbb8d11, measured determinism 17.4 minutes and mutations 14.9), plus
setup and the release jobs. Before CI2d a release therefore waited about
as long as the mutations job after the merge (11.3 to 17.2 minutes measured).
Since CI2d the mutation check is split in legs (below), so the wait was
bounded by the determinism job (12.6 to 15.7 minutes measured); since CI2h the
determinism check is split in two legs as well (below), and the wait is bounded
by a determinism leg. The estimate is about 9 to 10 minutes after `validate`,
not the 6 to 9 the CI2 page hoped for (see "The determinism check in two legs").
Locally on four CPUs the module took a
median of 11.5 minutes before and 6.1 after (three runs each). The two passes use two
clones and never share a checkout; a failed or hung pass fails the test within a
bounded time and leaves no process behind. A `RESUME` of an ancestor adds the target checks
after `release-plan` (another 18 minutes or so) before `build`. A following merge's
run waits behind the `main-release` slot as before. A target that predates the
moved module blocks the release (fail-closed) for the owner to decide. A
non-deterministic scenario or a flow that stops failing under its mutation is
therefore found on `main`, before the release but after the merge.

**The mutation check in legs** (CI2d, two legs since CI2h). `python3 tools/run_tests.py
main-check MODULE --shard I --of N` (both flags or neither; `N` at least 1,
`I` from `0` to `N-1`; anything else exits 2) plans the module for `N` shards
with the committed timings, runs shard `I`, and applies the same fail-closed
rule to that leg's own planned tests: an empty leg, a short or different set,
a skip or a failure fails the leg. `after-merge-mutations` (in `ci.yml`) and
`release-target-mutations` (in `build-publish.yml`) are a `fail-fast: false`
matrix of `shard: [0, 1]` (`MAIN_CHECK_LEGS` in `tools/ci_workflows.py`),
named `<prefix>-mutations (<shard>)`; the job ids, the `needs.<id>.result` the
release gate reads and `build-publish.yml`'s inputs are unchanged, because a
matrix job's result is `success` only when every leg succeeded. A test proves
offline that the legs are disjoint and together equal the module's
inventory. The planner's estimate for `tests.test_scenarios_negative`
(the committed timings, `ci` profile) is 959.7 s for one shard and 480.1 and
479.7 s for the two legs (23 tests each; CI2d used three legs of about 320 s,
CI2h gave one runner back to the determinism check). That
is an estimate and not a measurement: the real job time is read from the first
`main` run after the merge. A release target that predates `--shard` refuses
the flags, so a `RESUME` of such an ancestor fails closed at the target
mutation check, as it already does for a target that lacks `main-check`.

**The determinism check in two legs** (CI2h). `tests/test_catalogue_determinism.py`
holds two generated classes over one base, `CatalogueDeterminismLeg0Test` and
`CatalogueDeterminismLeg1Test` (`LEGS = 2`), and `main-check
tests.test_catalogue_determinism --shard I --of 2` runs one of them, so
`after-merge-determinism` and `release-target-determinism` are a `fail-fast:
false` matrix of `shard: [0, 1]` under the same job ids as before. A leg checks
one part of the catalogue: it runs pass A and pass B of its own scenarios at the
same time in two clones and compares the normalised summaries scenario by
scenario, so the parts together check exactly what the whole-catalogue
comparison checked, and the comparison stays inside a leg (no artifact between
runners, no compare job, no seventh runner). The parts come from `partition` in
the test module: scenarios largest first (by the CI-profile seconds of the
scenario's generated atom in `tools/test_timings.json`; a scenario with no
timing counts as the mean of the timed ones), each placed on the part with the
smallest total so far, ties by name and by the lower part. Every leg lists the
catalogue itself and computes the same partition from the same checkout, so a
new scenario is placed by the rule and no table can go stale. A leg asserts that
its record names equal its part exactly and are not empty, and a test proves the
parts together equal the registered catalogue (at least 15 scenarios).

The timings paragraph: the two checks are about 2035 s of runner time (1075 s
of determinism and 960 s of mutations), so four runners cannot finish before
about 510 s of work plus about a minute of setup per job. The planner estimates a
determinism leg at 549.7 s and 543.7 s (a leg is 537.7 s, the small classes of the
module the rest) and a mutation leg at 480 s, so the critical path is a
determinism leg and the release wait after `validate` is roughly **9 to 10
minutes**, against 12.6 to 15.7 before. That is an estimate: the real figure is
read from the first `main` run after the merge. Reaching 6 to 9 minutes needs
more runners than the six-runner limit allows (open point O1 of the
[CI2h item page](../items/workflow-controller-ci2h.md)). A release target that
predates CI2h still holds the single `CatalogueDeterminismTest`: `main-check`
plans that module into two shards, one leg runs the whole catalogue and the
other only the small classes, which is correct and fail-closed and waits as long
as today, so it is not a regression.

A `workflow_dispatch` of `ci.yml` on a branch still runs the `after-merge-*`
jobs, because they run on any event that is not a pull request once `validate`
succeeded; that is as before and is intended. The automated timings refresh
below starts no such run.

### The automated timings refresh

`tools/test_timings.json` holds the measured seconds per test the planner
balances shards with, and `MAX_UNTIMED_TEST_SHARE` (the staleness ratchet) fails
a pull request when too many placed tests have no timing. CI2 refreshed the file
by hand; since CI2d the scheduled workflow `timings-refresh.yml` does it (Monday
05:17 UTC, and by hand with `workflow_dispatch`). It is a workflow of its own,
with no `pull_request` trigger, so it can never hold `ci.yml`'s `main-release`
slot. `tools/timings_refresh.py` (standard library only) has three steps:

- `collect` lists the newest successful `ci.yml` runs of this repository whose
  event is `pull_request` (never `main`, whose reused runs would duplicate the
  records), downloads the `timings-ci-attempt-*` artifact of at most `--runs`
  of them (default 3) and drops a shard record whose `(plan_digest, shard)` was
  already taken (newest run first, so the newest record is kept). It lists the
  runs in `dirs.txt` oldest first, because the merger's moving average weighs
  a later observation more, so a growing test's estimate ends on its newest
  run;
- `plan-change` runs `run_tests.py timings merge` into a copy, prints the
  untimed share before and after, and writes the merged file only when its
  bytes differ (`changed=true|false`);
- `propose` commits the file on the branch `ci/timings-refresh`, pushes it with
  `--force-with-lease` and updates the one open pull request titled
  `ci: refresh the shard timings (automated)` or opens it; a closed or merged
  earlier pull request is not reused.

Between `plan-change` and `propose` the workflow runs
`python3 tools/run_tests.py tests.test_test_shards` on the merged file, so a
refresh the staleness ratchet would refuse is never opened.

**The token (the owner creates it).** The pull request must start the required
checks (`validate / plan`, `validate / tests-result`, `validate / package`,
`workflow-conformance` and `PR title`), and a pull request opened with
`GITHUB_TOKEN` starts no `pull_request` workflow. So the push and the pull
request use the repository secret `TIMINGS_REFRESH_TOKEN` (a personal access
token or GitHub App token with `contents` and `pull_requests` write), and only
those steps see it. Listing runs and downloading artifacts use
`github.token` with `contents: read` and `actions: read`. Without the secret
the workflow fails the job with a message naming the secret and runs no push
(a refresh that could never merge is worse than none). The repository setting
"Allow GitHub Actions to create and approve pull requests" is not needed.

**Unproven until the first run.** That a pull request opened with the secret
collects all five required checks is GitHub behaviour and cannot be shown
offline; the tests prove the order (collect, merge, ratchet, propose), the
permissions, the idempotence and the missing-token refusal with a fake `gh`.
The first scheduled run is the proof, and this page is corrected by the next
slice that edits it if it is not.

### How a shard runs

A shard has two lanes that run at the same time on its runner. Under
`--ci-placement` (what CI plans with) the conformance family is excluded since
CI2b, so a CI shard has only the Controller lane and the conformance lane below is
local-only: a local plan (no `--ci-placement`) still holds the nine suites and
runs both lanes. The
Controller lane runs the shard's Controller tests through `unittest`, as
before. The conformance lane runs the shard's frozen Workflow suites, one
at a time in plan order, each as `cd scripts && python3 <file>`, in a helper
process (`python3 tools/test_shards.py --conformance-lane`) that the shard
starts before its first test. A shard therefore lasts as long as its longer
lane, and the planner balances that: the conformance suites are placed
first, longest first, and each Controller atom then goes where the shard's
estimate (the longer lane, times 1.15 when both lanes have work) ends up
smallest. The plan records `conformance_lane: true`, so its digest tells
the modes apart. A suite's own slowdown beside the Controller lane was measured at
the shard in CI2: observed `wall_seconds` over the uncontended estimate (the longer
lane) on three runs, with the refreshed timings, was 0.69, 1.08 and 1.07 for the
shard that holds the acceptance matrix and 0.85 to 1.18 for the others (in-sample,
the runs are part of the timings). No suite was above 1.15 in two runs, so the
single factor stays and no matrix-specific one exists; this says only that these
three runs do not justify one.

Nothing else changes: the same per-atom results, the exact-coverage proof,
the leak scan (after both lanes end) and the exit status. A suite's output
is appended to `shard-<i>.log` as one section after the `unittest` output,
so a conformance failure is found after the Controller tests in the log. If
the helper process dies, the shard fails with exit 2; the shard's step log
says the executor refused it, and the `REFUSED` lines in its log name the
conformance lane. The lane files are named per run (`lane-<shard>-<run id>.*` in the results directory) and a shard removes its earlier ones first, so an aborted run's leftovers are never accepted. If the helper dies at any point before the executor ends the lane, even after the suites finished, the shard fails ("conformance lane crashed") and the group's survivors are listed as leaked processes; the guard notices at once, whether or not the executor is still polling, and the executor watches the guard with a pidfd, so an unreaped (zombie) process is seen as dead. The lane is started through a launcher that exits at once, so none of its processes is a child of the shard process (Controller tests there kill and reap children they did not start). A small guard process leads the lane's session, is its child subreaper and starts the helper that runs the suites. The helper stays alive after its suites finish, and so does the guard, until the executor has run its leak scan and ends the lane; a suite's surviving child is adopted by the guard, not by a Controller test in the shard process. The lane ends with the executor by every path: the guard watches a pipe from the executor, so a signal, a crash or `os._exit` in a test ends the guard, the helper and the suite it is running too. A suite's survivors are reported as leaked processes before they are cleaned up, the same as in serial mode (the shard fails). SIGINT and SIGTERM to the executor also end the lane's whole process group, descendants included. Before it deletes the lane files, the executor reads any crash record the guard left, so a helper that died after the suites finished is still reported even if the executor's monitor had not noticed yet.

Known residuals, both accepted. A SIGKILL of the executor cannot run any cleanup in the executor, but the guard holds a pipe from it and ends the whole lane session when the pipe closes, so only a descendant that left the session (`setsid`) can survive. A SIGKILL of the lane's own guard by an outside actor, immediately followed by a SIGINT to the executor, can leave suite descendants running; it is a double fault, and the executor's monitor normally ends the group in between. In both cases GitHub tears the job down, and a local run's supervisor marker scan reports the leftovers, the same as the serial design.

Measured on the pull request of C2b (six shards). At its acceptance head (849a291, CI
run 39806086354) the `CI` workflow took 19.3 minutes (shards 11.0, 19.0, 11.7, 17.2,
18.2 and 13.9 minutes), the managed `Workflow conformance` check 17.5 and `PR title`
0.2, all started together, so a pull request's complete check took 19.3 minutes,
within the 15 to 20 minute target. Earlier measurements: about 85 minutes before C2b;
24.3 at 09a69f1, before the timings refresh; 20.9 at 3a0865f, after it. At that six-shard
layout the vendored acceptance atom, which is placed and not shortened, was the
floor of the longest shard; at three shards it is not (see "What bounds the longest
shard"). [#119](https://github.com/RodrigoFAbreu/workflow-controller/issues/119) is closed.
A local run (`tools/run_tests.py`
without `exec-shard`) uses the same executor and so the same two lanes,
except `--serial`, which plans `conformance_lane: false`: the suites then
run one at a time after the Controller tests, as the serial reference.

Measured on the run of PR #46, which added the conformance lane:

| | Before PR #46 | After |
|---|---|---|
| A pull request's checks finish after | 17.7 to 19.3 minutes | about 14.0 minutes (the `CI` workflow alone 12.7) |
| Peak Linux runners | 6 | 6 |
| Runner-minutes | about 69.5 | about 63.0 |

Parallel workers inside a shard were measured and are not used. In a pinned scratch run with the
one-worker baseline interleaved, two worker processes for the Controller lane cut the wall of the two shards measured by
29 and 36 percent, but one run failed (a killed worker's process group was still present after 15 seconds), which the
reliability rule treats as the end of the setting. Three workers failed a run as well and raised the CPU time by 30 and 41
percent, over the 25 percent limit fixed before the measurement. The conformance lane does not use workers and bounds the
longest shard. The numbers and the rule are in the
[item page](../items/workflow-controller-ci1c.md#measurements-cp1).

### Re-running failed jobs

GitHub's "Re-run failed jobs" counts. Each attempt uploads its own
`results-<i>-attempt-<a>` artifacts, and `tests-result` downloads every
attempt's, one directory each. For each planned shard it takes the
record with the highest attempt, and only those records decide the
result. A shard the re-run did not schedule keeps its earlier record. So
after a flaky shard fails, re-running the failed jobs re-runs that shard
(and `tests-result`), and a green re-run turns `tests-result` green.

Nothing is hidden. The summary gives each shard's attempt, and a
"Superseded attempts" section lists every record it did not count, with
its attempt, its verdict and its failing tests. `tests-result` also
fails (exit 2), naming the job, when this attempt's `plan` or `tests`
job did not succeed but the records it found would pass: a job scheduled
in this attempt failed without leaving a fresh record or plan, and an
earlier attempt's passing record must not stand in for it. The same exit
refuses two records of one shard and attempt, a record from a later
attempt than the aggregating one, and an artifact directory whose name
disagrees with its record.

**A leaked process fails the run.** A test that leaves a process running
after its shard ends gets the verdict `LEAKED`: the process is reported
and killed, and the shard's job and `tests-result` are red, even if
every test passed. The summary's "Leaked processes (failure, killed)"
section names each process, with its shard, pid, age and command line.
Since the shard's own job is red, "Re-run failed jobs" re-runs it, as for
a failed test.

**Nothing is retried automatically.** A failed test is reported failed,
and never run a second time by the runner or the workflows. A retry
would turn an intermittent defect, in a test or in the Controller, into
a green run (one of the flakes 1.4.2 fixed was a Controller defect).
The only re-run is the one a person asks for, and its summary still
shows what it superseded.

`pr-title.yml` (check `PR title`) runs on every pull request when it is
opened, reopened or edited, and on every push to it. It runs
`python3 tools/release.py check-title "$TITLE"` against the policy
committed on the pull request's merge ref, with read-only permissions and
the title passed through the environment, never into the script. Under
the `conventional_commit` trigger it prints `ok: <type> → <bump>` (for
example `ok: feat → minor`), or fails with one line naming what is wrong
with the title (see [Releasing](#releasing)). Under `version_change` the
title is not release input, and the check passes. A title edited on
GitHub re-runs it. The same command works locally:
`python3 tools/release.py check-title "fix: a typo in the gate text"`
reads the policy committed at `HEAD`.

The workflow files `ci.yml`, `tests.yml`, `build-publish.yml`,
`main-reuse-report.yml` and `pr-title.yml` are generated. Edit the model in
`tools/ci_workflows.py`, then run `python3 tools/ci_workflows.py --write`;
`python3 tools/ci_workflows.py --check` (and a test) fails when a
committed file differs from the model, or when a retired file (`release.yml`,
`main.yml`) exists.

The checks of a pull request are `validate / changes`,
`validate / docs-tests / Python tests`, `validate / docs`,
`validate / plan`, `validate / tests (<i>)`, `validate / tests-result`,
`validate / package` and `PR title`. A run on `main` adds
`reuse`, `after-merge-determinism`, `after-merge-mutations` and
`build-publish / <job>` for each job of `build-publish.yml`. See
[Repository settings](#repository-settings) for which of them `main`
requires.

### Running a workflow by hand

Each of the three can be started from the Actions tab or with `gh`
(`gh workflow run <file> --ref <branch>`); none takes inputs.

- **`CI`** on `main` is the manual publish route: it validates the tip
  of `main` once and, if that succeeds, calls `build-publish.yml` exactly
  as a push does, so a manual CI dispatch from `main` also publishes. On another branch it validates and runs the after-merge
  checks, and publishes nothing.
- **`Build and publish`** (`build-publish.yml`) only builds and publishes. A
  direct dispatch hands it no validation result, so `build`, `publish` and the
  `release-target-*` jobs never run (each requires the caller's
  `validate-result` to be `success`); `release-plan` on `main` classifies the
  commit and writes a notice naming the CI dispatch that publishes. To publish
  by hand, dispatch `CI` from `main`.
- **`Tests`** (`tests.yml`) runs the required validation alone, on any
  branch, with `changes` reporting `code=true` (a manual run is never
  documentation-only).

`build-publish.yml` trusts a result only from its inputs, which only a
calling workflow can set: `workflow_dispatch` declares none, so a manual run
cannot claim a validation it did not run. Every run of it has a concurrency
group of its own (`build-publish-<run id>`): a called run's caller already holds
`main-release`, and a direct dispatch runs only `release-plan`.

### Reusing a pull request's results on `main` (`CI_MAIN_REUSE`)

A squash merge makes a new commit, but its **tree** (the files) equals the
tree of the pull request's merge ref whenever `main` did not move after the
pull request's last CI run. For that tree the whole validation already ran.
`CI` on `main` can therefore skip the shards and re-check the recorded results
instead of running the same tests a second time. Whether it does is set by
one repository variable, `CI_MAIN_REUSE` (Settings, Secrets and variables,
Actions, Variables):

| Value | What `CI` does on `main` |
| --- | --- |
| unset, empty or `report` | **Report only (the default).** The separate workflow `main-reuse-report.yml` (job `reuse-report`) works out what it would do and writes it to its job summary. It is not part of `CI`: nothing in `CI` waits for it, it holds no `main-release` concurrency slot and it cannot fail `CI`, so `CI` is exactly as fast as without it. The full validation runs as before. |
| `on` | **Reuse.** The `reuse` job runs first (about a minute, which `validate` waits for). When every check passes, `validate` does not run the shards: `tests-result` verifies the recorded tree and plan digest and re-aggregates the recorded records. Any failed check runs the full shards. |
| `off` | Neither job runs; nothing is looked up and nothing changes. |
| anything else | Treated as `off` (nothing is looked up), and the `reuse-report` summary says so. Values are compared without regard to case (`ON` is `on`) and are not trimmed (`" on "` is an unknown value). |

**What the jobs check** (`reuse` in `ci.yml`, which never runs on a pull request, and `reuse-report` in `main-reuse-report.yml` share the logic in `tools/ci_reuse.py`; permissions `actions: read`,
`contents: read`, `pull-requests: read`; it cannot write). It finds the pull
request that was merged as this commit, requires that it came from this
repository, and takes its latest successful `CI` run on the pull request's
final head. It downloads that run's `timings-ci-attempt-<a>` artifact (the
highest attempt) and computes the plan for this commit. It reuses only if the
artifact's recorded tree equals this commit's tree **and** the recorded plan
digest equals the plan computed here. It never reuses for `workflow_dispatch`,
a fork pull request, a moved base, no successful run, a run
from before reuse existed (its artifact has no `tree.txt`), or any API
error. A reused run still goes through `tests-result`, which verifies the
tree and digest again and fails the run (no release) on a mismatch, and
re-runs `aggregate` on the records: each planned test exactly once, all
passed, no leaked process. `CI`'s `build-publish` job keeps
`needs: validate`, and it and `build-publish.yml`'s `release-plan`, `build`
and `publish` each state in their own `if` that the validation must be
`success` (a skipped `reuse` upstream, as in report and `off` modes,
must not suppress a release; `!cancelled()`, never `always()`).

**Reading the report.** Open the `Main reuse report` run for the push (the `reuse` job's summary in the `CI` run on `main`, once the variable is `on`).
It lists this commit's tree, the merged pull request and its head, the
candidate `CI` run id, the recorded tree and plan digest next to this
commit's (each marked `equal` or `DIFFERENT`), and a last line: `Decision:
would reuse.` or `Decision: would not reuse: <reason>.` To check a decision
against reality, open the candidate run (it is the id in the summary) and
compare: if the report said "would reuse", the full `validate` of this `CI`
run should be green, and its test count equal to the pull request's. A
"would reuse" next to a red `validate` is a bug in the decision. Do three or
more merges before switching to `on`. Three cross-checks (PRs #47, #48 and #45) all matched,
and the owner switched this repository to `on` on 2026-10-15.

**Switching.** `gh variable set CI_MAIN_REUSE --body on` turns reuse on and
`gh variable set CI_MAIN_REUSE --body report` goes back to report only;
`gh variable delete CI_MAIN_REUSE` is the same as `report`, and
`--body off` removes the job's work as well. It is a variable change, not a
code change, and takes effect on the next push to `main`.

**Rolling back.** If a reused `CI` run on `main` is wrong, set the variable to `off`
(or `report`) and choose **Re-run all jobs**: the full shards run. `validate`
is handed a run id only while the variable is `on` when it is evaluated, so
a retry after the change does not reuse. **Re-run failed jobs** is not a
rollback: it keeps the jobs that already succeeded, `reuse` and its old
output among them, and re-runs only the failed ones, so it is not
guaranteed to run the full shards. Use **Re-run all jobs**.

What it gives up: with `on`, a tree is tested once, on the pull request. The
second execution would only catch a flaky pass, a change of the runner image
between the two runs, or a time-dependent test. See
[ADR 0014](../adr/0014-reuse-pull-request-results-on-main.md).

## Releasing

The repository policy's `release` section says how releases are made:
the trigger, the tag format, the build and verify commands, the
artifacts and the publication target. The generic transaction is
`controller/release_txn.py`; `tools/release.py` is this repository's
thin CLI over it. There are two triggers:

- **`conventional_commit`**: the release tags are the version, and the
  Conventional Commit subjects of the commits on `main` decide the next
  one. Nothing in the repository holds a version number. This
  repository runs this model from the
  [cutover](#cutover-from-the-version-file-model) on, and the rest of this
  section describes it.
- **`version_change`**: a committed version file is the version, and a
  release is due when it changes. It is still supported for other
  adopters, and it is how this repository released up to 1.3.0 (see
  [The version-file trigger](#the-version-file-trigger-version_change)).

For this repository, tags are `v{version}` (plain `MAJOR.MINOR.PATCH`,
no pre-releases), and a release is a GitHub Release carrying the wheel
and `SHA256SUMS`. `pyproject.toml` declares `dynamic = ["version"]`: a
release build takes its version from the tag it is built for (see
[Development](development.md#building-from-a-checkout)).

### The pull request title decides the release

Pull requests are squash-merged, so each lands on `main` as one commit
whose subject is the pull request's title, followed by GitHub's
` (#<number>)`. The title must be a Conventional Commit,
`type(scope)!: description`: a lowercase type, an optional lowercase
scope in parentheses, an optional `!`, then `: ` and a description.

The policy's `release.change_types` table maps each type to `minor`,
`patch` or `none`. This repository's table:

| Type | Release |
|---|---|
| `feat` | minor |
| `fix`, `perf`, `refactor`, `revert`, `build`, `style` | patch |
| `docs`, `chore`, `ci`, `test` | none |

- A `!` (`feat!: ...`, `fix(cli)!: ...`) makes a **major** release. It
  is the only way to one: `major` is not a table value, and a
  `BREAKING CHANGE:` footer is not read.
- A `!` on a type that releases nothing (`docs!: ...`) is refused: a
  breaking change must release, so use `feat!` or `fix!`.
- A type the table does not name is refused, and the refusal lists the
  allowed types.

The `PR title` check applies exactly these rules to every pull request
(see [Continuous integration](#continuous-integration)), with the same
code the release uses. Do not edit the squash commit message in GitHub's
merge dialog: the title is what the release reads. A milestone's title
comes from its plan (see
[Milestone branches and pull requests](milestone-branches.md#squash-merges-and-the-pull-request-title)).

### How a commit on `main` is classified

Every push to `main` runs `CI`, which calls `build-publish.yml` once
`validate` succeeded. Its `release-plan` job runs
`tools/release.py classify --commit <sha>` (a full 40-hex SHA of a
commit already on `origin/main`), which prints one state. For a commit
`C`:

1. **The base** is the highest release tag that is an ancestor of `C`.
   With none, the base version is `0.0.0`.
2. **An unsettled base resumes first.** If the base tag has no published
   release (none, or only a draft) and is not in `abandoned_tags`, the
   version is the base's, and `C` classifies `RESUME` at the base tag's
   own commit, whatever came after it. The commits since the base are
   released by the next run: the next push to `main`, or a manual run of
   `CI` or `Build and publish` on `main` (see
   [Running a workflow by hand](#running-a-workflow-by-hand)).
3. **The range** is `C`'s first-parent history since the base tag (all
   of it without one). Each commit in it contributes:
   - nothing, when the policy committed at that commit is absent or uses
     `version_change` (a *legacy* commit, from before the cutover);
   - otherwise, its subject's release under the `change_types` committed
     at that commit.
4. **The version** is the base with the range's highest release applied:
   `major` gives `X+1.0.0`, `minor` `X.Y+1.0`, `patch` `X.Y.Z+1`, and
   `none` keeps the base version. With no base tag and nothing that
   releases, `C` is `NO_CHANGE` at `0.0.0`: an adopter who opts in before
   the first tag never publishes `v0.0.0` for a `docs:` pull request.

The state then follows from that version, the tags and the releases:

| State | Meaning | Outcome |
|---|---|---|
| `INVALID_SUBJECT` | a commit in the range has a subject the policy cannot classify, and no `bump_overrides` entry settles it | fail, naming every such commit ([below](#an-unclassifiable-subject-invalid_subject)) |
| `NO_CHANGE` | the version's tag is published at an earlier commit: nothing since it releases (only `none` types or legacy commits) | success, nothing published (the ordinary `docs`/`chore`/`ci`/`test` merge) |
| `RELEASE_DUE` | a new, higher version with no tag yet | build, verify, tag, publish |
| `RESUME` | the version's tag exists (here or at an earlier commit) with no release, or only a draft | build and verify **the tag's own commit**, then complete publication |
| `ALREADY_RELEASED` | the tag is at this commit and its published assets are consistent | success, no-op |
| `ABANDONED_VERSION` | the version's tag is acknowledged in `abandoned_tags` (today only `v1.1.0`) | success, nothing published |
| `BASELINE_UNRELEASED` | a lower tag in the history has no published release and is not acknowledged | fail, naming every such tag ([below](#an-unreleased-tag-below-a-new-version-baseline_unreleased)) |
| `INVALID_TRANSITION` | under `version_change`, a new version that is not higher than the highest tag in the history | fail |
| `COLLISION_TAG_ELSEWHERE`, `COLLISION_RELEASE_WITHOUT_TAG`, `RELEASE_MISMATCH`, `ABANDONED_TAG_INCONSISTENT` | the tags, releases and policy contradict one another | fail, for a human. `COLLISION_RELEASE_WITHOUT_TAG` fails at once here; the Controller's [release wait](milestone-branches.md#auto-merge-and-the-release-wait) re-reads it for about a minute first, in case the tag is not yet visible |

For `RELEASE_DUE`/`RESUME`, the `build` job checks out exactly the
target commit and runs the policy's build and verify commands (for this
repository, a wheel build with `WORKFLOW_CONTROLLER_RELEASE_TAG` set to
the tag, then `verify-wheel --tag --commit`). It passes the classified
version to them in `RELEASE_VERSION` (`release-plan`'s `version`
output), not as an argument, so a `RESUME` at an older commit still runs
that commit's own tooling unchanged. It then smoke-tests the wheel with
pipx against `workflow-controller $RELEASE_VERSION` and writes
`SHA256SUMS`. `publish` reclassifies with fresh reads, refuses a target
or version that differs from what was built, re-verifies the artifacts,
and only then (for `RELEASE_DUE`) creates the annotated tag at that
commit and pushes it, then publishes the release and verifies the
published assets. The release body is the policy's `notes` template,
which is also the annotated tag's message; a template that uses
`{release_notes}` fills it from the milestones (see
[Release notes from the milestones](#release-notes-from-the-milestones)).
Tags are created with `--cleanup=verbatim`, so a `#`-leading line in the
message survives. A message with no such line and no trailing
whitespace, like this repository's, is stored exactly as before.

The tag is created only after validation and artifact verification, and
it is never moved or deleted. A run interrupted at any point -- before
the tag push, or after it with no release or a half-uploaded draft -- is
completed by the next push to `main`, or by running `CI` or
`Build and publish` on `main` from the Actions tab: each classifies `RESUME`
at the tag's own commit. A draft is
completed from its present assets, which must verify; a draft that does
not is left for a human, never deleted. A failed or bad *published*
release is fixed with a new release: merge a `fix:` pull request.

`build_origin: "release"` in a wheel's `BUILD_INFO.json` is not proof of
origin (see [Runtime identity](runtime.md#runtime-identity)): check the wheel against the release's
`SHA256SUMS`.

### Release notes from the milestones

The policy's `release.publication.notes` template may use the
`{release_notes}` placeholder, which is allowed there only. A repository
opts in with it and with `milestone_branches.pull_request.release_notes`,
which makes readiness put each milestone's notes block in its pull
request body (see
[Milestone branches and pull requests](milestone-branches.md#release-notes-in-the-pull-request-body)).
A template without the placeholder renders exactly as before, and
nothing in this section applies to it.

**Where the text comes from.** Only from the notes blocks in the squash
commit messages of the release range, verified against their digests.
The range is the one classification walks: every first-parent commit
since the base tag, not only the commit being released. A `docs:` merge
that lands while a milestone's run waits replaces that run (the
`main-release` concurrency group), and its release still finds the
milestone's block in the range. The release reads no milestone
narrative, no file of any commit's tree and no forge data. Each block's
notes must hash to its marker's `sha256=`. One block gives its notes as
they stand; several are each preceded by a `### <work_item_id>` line and
separated by blank lines, in commit order. The rendered template, with
trailing whitespace stripped, is both the tag message and the release
notes. A repository with no release tag yet publishes every block its
history holds, each under its work-item id.

**The squash commit must carry the pull request body.** That needs
GitHub's default squash merge commit message "Pull request title and
description" (see [Repository settings](#repository-settings)), and no
edit in the merge dialog. GitHub then rewraps the body in a way that was
measured, not documented: a line longer than 72 characters is broken
greedily, at spaces only; every existing line break is kept, and lines
are never joined; a line of 72 characters or fewer is left alone. That
is why readiness refuses a notes line over 72 bytes: shorter lines reach
the commit byte for byte. A marker line over 72 characters is broken at
a space, and the release reads it with every run of whitespace as one
space. If GitHub ever wraps differently, the digest no longer matches
and the release refuses. It never publishes altered notes.

**Included or refused.** There is no third outcome: an opted-in release
never publishes empty notes. The publish prints the outcome
(`ok: release notes: included <id> (<commit>)`, with any superseded
blocks). The notes are **included** when at least one block is used, and
every used block is well formed, holds a non-blank line and matches its
digest. Anything else is **refused** before the tag is created, so
nothing is tagged or published:

- **missing**: no commit of the range carries a block. A milestone with
  no notes section, one bound before the opt-in, one merged at
  `release_notes_invalid`, a squash commit that lost its body, and a
  release with no milestone in its range all end here;
- **unreadable**: a Git read failed (rerun the publish), or a message
  that holds a marker line is not valid UTF-8;
- **unverified**: a used block is damaged (a malformed start marker, no
  end marker, empty notes, or two blocks for one work item in one
  message), its digest does not match, or a marker line names no work
  item.

An empty notes block is never included, even when its digest is the
SHA-256 of empty text.

**A newer block supersedes an older one.** For each work item the block
of the newest commit of the range that carries one is used. An older
block of the same work item is superseded, whatever it holds, and the
output names it with its commit.

**The fix: supply the notes in a later trunk commit.** The range's
commits cannot change, so a later commit on `main` carries a block for
each work item whose notes are missing or failed. The publish then
releases that commit: no tag was created, so the range grows to include
it. The block is either:

- the merged pull request's block, copied verbatim from its body on
  GitHub, which keeps it as readiness wrote it; or
- your own notes, rendered by
  `python3 tools/release.py notes-block --work-item <id> <file>`. It
  trims outer blank lines, applies readiness's checks, and prints the
  block with its digest, or refuses naming the failed check (an empty
  file included). A release with no milestone in its range takes a
  work-item id of your choosing.

In this repository that commit is the squash merge of a `docs:` pull
request whose body is the block, or several blocks. A `docs:` title
releases nothing by itself, and its merge becomes the release commit of
the pending release. A commit made with `git commit` instead of a squash
merge needs `--cleanup=verbatim` (for example
`git commit --cleanup=verbatim -F message.txt`): Git's default cleanup
strips `#`-leading lines, such as a `### ` heading in the notes, which
changes the digest.

**The opt-out.** Every refusal also names the policy's explicit opt-out:
a trunk commit that removes `{release_notes}` from
`release.publication.notes`. The publish reads the policy committed at
its release commit, so it then renders the fixed text. Two refusals name
no work item a block could supersede, so the opt-out is their only fix:
a marker line that names no work item, and a message that holds a
marker line and is not valid UTF-8. Every refusal clears for the release
that hit it, and none carries into later releases: the next range starts
at the tag this one creates.

**Quoting the marker.** Only marker lines are read: lines that start
with `<!-- workflow-controller: release-notes`. A pull request or
commit body may quote the marker mid-line, in backticks for example,
and that text is ignored. It must never start a line with it outside
readiness's block. A message with no marker line never refuses, whatever
its encoding.

**What is not detected.** A squash commit that lost the pull request
body (a message edited in the merge dialog, or another squash message
setting) is caught only when no other block is in the range, as
**missing**. When another milestone's block is in the range, the release
publishes that block without the lost milestone's notes. Check that the
publish output names every milestone you expect.

**Milestones bound before the opt-in.** Readiness takes the notes
location from the binding's policy snapshot, so a milestone bound before
the repository opted in carries no marker. Its release refuses as
**missing**, unless another block is in the range, until you supply its
notes.

**Resuming a release.** On `RESUME` with no release yet, the publish
reuses the tag's message as the notes, but only after it recomputes the
notes over the tag's own range (from the highest lower release tag that
is an ancestor) and renders the current template with them. The tag's
message must be equal byte for byte. Any difference refuses as an
**unverified tag**: notably a tag created before the opt-in, which holds
the old fixed text, but also a tag made under another template or from
a range whose blocks changed. A tag that is not annotated, or whose
message is not valid UTF-8, also refuses; a failed read clears on a
rerun. When another run pushes the same tag at the same commit just
before this run's push, this run checks the winning tag the same way,
reading its message from the remote rather than from its own local tag.
The publish never edits or re-creates a pushed tag. The fix is to
create the release for that tag by hand, with the right notes. Create it
as a draft: the next run then uploads what the draft lacks and publishes
it, keeping the draft's notes, which are yours.

### An unclassifiable subject: `INVALID_SUBJECT`

The `PR title` check and squash-only merging make it rare, but a commit
can still reach `main` with a subject the policy cannot classify: not a
Conventional Commit at all (for example, a squash message edited in the
merge dialog), a type the table does not name, or a `!` on a `none`
type. It is never counted as a patch. The run fails `INVALID_SUBJECT`,
naming each such commit and its subject, and nothing is tagged.

Settle it with a pull request that adds the commit to
`release.bump_overrides` in `.workflow-controller/policy.json`, with the
release it should have made (`major`, `minor`, `patch` or `none`):

```json
"bump_overrides": {"0123456789abcdef0123456789abcdef01234567": "patch"}
```

The overrides are read from the policy committed at the classified
commit, so the push of that pull request's own squash commit is the
first run that uses the entry. Like `abandoned_tags`, it is an
acknowledgement committed on `main`, never a guess:

- it settles only a commit that cannot otherwise be classified. An entry
  naming a commit in the range whose subject classifies, or a legacy
  commit, makes classification refuse (remove the entry in a pull
  request). A valid title's type always wins;
- an entry naming a commit outside the range is ignored: it settled an
  earlier release;
- a commit in the range whose committed policy cannot be parsed also
  refuses, and the same kind of entry settles it.

### An unreleased tag below a new version: `BASELINE_UNRELEASED`

A tag without a published release is never skipped over. Suppose
`v1.2.0` was pushed but its publication failed, and a hand-pushed
`v1.2.1` then landed above it. `v1.2.1` is now the base, and every later
run fails `BASELINE_UNRELEASED`, naming `v1.2.0`. Under
`conventional_commit` the version only moves up from the highest tag, so
the one resolution is to **acknowledge** it: add `"v1.2.0"` to the
policy's `release.abandoned_tags` in a pull request. It then counts as
settled, and the run proceeds. (An unsettled *highest* tag is not this
case: it is the base, and it resumes first.)

**Acknowledging a tag settles only that tag.** Every lower unreleased
tag in the history is checked, not just the highest: if `v1.1.5` is
also unreleased, acknowledging `v1.2.0` still leaves the next run
`BASELINE_UNRELEASED`, naming `v1.1.5`, until it too is acknowledged. A
release published by hand, outside the transaction, is outside this
guarantee.

### The version-file trigger: `version_change`

Under `version_change` the policy names a `version_source` (for example
`pyproject.toml`'s static `[project].version`), and `change_types` and
`bump_overrides` are refused. A release is made by raising the version in
a commit that reaches `main`; a merge that leaves it unchanged classifies
`NO_CHANGE`. The states are the same, except `INVALID_SUBJECT`, which
does not occur, and `BASELINE_UNRELEASED` has a second resolution:
**resume** the lower tag by setting the version back to it, which
classifies `RESUME` at its commit, then raise it again. The title is not
release input (`check-title` passes any title), and milestone pull
requests may use either merge method. Only `conventional_commit`, with
milestone branches enabled, requires `merge_method: "squash"`: only a
squash commit carries the title to `main`.

### Checking a release by hand

`classify` can be run locally to see what the next push to `main` would
do. It needs an authenticated `gh`, and it reads the policy committed at
the classified commit (a commit without `.workflow-controller/policy.json`
is refused):

```bash
git fetch --tags origin
python3 tools/release.py classify --commit "$(git rev-parse origin/main)"
```

`--commit` takes a full 40-hex SHA of a commit already on `origin/main`.
If a release job fails, fix the cause and run `CI` (or
`Build and publish`) on `main` from the Actions tab, or let the next push to
`main` do it. Never re-push or move
a tag.

With auto-merge on, a milestone whose release did not publish stops at
`release_failed` before close-out (see
[Auto-merge and the release wait](milestone-branches.md#auto-merge-and-the-release-wait)).
The gate names each run of the publishing workflow that did not succeed,
with its URL, or says that the workflow succeeded and published nothing
(nothing to re-run then: publish by hand, or let a later push to `main`
publish a covering release). Resolve it the same way: "Re-run failed jobs" on the named
run (the transaction resumes, `RESUME`), or publish by hand with
`tools/release.py`. The next Controller step classifies the squash
commit again; once the release is published, or a later trunk run has
published a release that covers it, the milestone closes out. The
Controller itself never re-runs, tags or publishes anything.

A release commit that lands on `main` while a milestone is in flight
moves `main` under that milestone: the milestone then ends at
`integration_required` (see
[Milestone branches and pull requests](milestone-branches.md)), which is
expected under Workflow 2.5.1 and 2.6.0 alike, until a Workflow release
provides a base-moving transition
([ADR 0006](../adr/0006-workflow-release-admission-and-per-release-contracts.md)).

## Repository settings

The GitHub settings this repository runs with. They are not read by any
code; the Controller's own checks (readiness, close-out) do not depend on
them, but the release and review flow assumes them. This is the
configuration from the [cutover](#cutover-from-the-version-file-model) on.

- **`main` is protected** by the ruleset "Main Protection", which applies
  to the default branch with no bypass:
  - changes reach `main` only through a pull request (no approving review
    is required, but every review conversation must be resolved);
  - `main` cannot be deleted or force-pushed, and its history must be
    linear ("Require linear history");
  - the only allowed merge method is **squash**;
  - the required checks are `validate / plan`, `validate / tests-result`,
    `validate / package`, `workflow-conformance` and `PR title`. The
    individual `validate / tests (<i>)` shards are deliberately not
    required: their number changes with the plan, and `tests-result`
    fails whenever a shard fails or is missing. `validate / changes`,
    `validate / docs-tests / Python tests` and `validate / docs` are not
    required either, because `tests-result` fails unless `changes` and
    `docs` succeeded, and `docs` runs only after `docs-tests` succeeded.
    The contexts come from `CI`'s job id `validate`, which must stay
    `validate` for them to keep their names. On a
    [documentation-only pull request](#documentation-only-pull-requests)
    `validate / plan` is skipped by its condition, and GitHub reports a
    job skipped that way as a success, so the required check passes and
    the merge is not blocked;
  - a pull request does **not** have to be up to date with `main` to be
    merged. That requirement would block the `integration_required`
    procedure (merging a milestone pull request that `main` moved ahead
    of) under Workflow 2.5.1 and 2.6.0. Milestone pull requests keep their
    freshness check anyway: the Controller marks one ready only when `main`
    is an ancestor of it.
- **Merge methods** (Settings, General, Pull Requests): squash merging
  only; merge commits and rebase merging are off. The default squash
  commit message is **"Pull request title and description"**, so the
  squash commit's subject is the title followed by ` (#<number>)`, and its
  body is the pull request's description. Close-out recognises a milestone
  squash by exactly that subject (see
  [Milestone branches and pull requests](milestone-branches.md#squash-merges-and-the-pull-request-title)),
  and the release reads the milestone's notes block from that body once
  the repository opts in (see
  [Release notes from the milestones](#release-notes-from-the-milestones)).
- **Auto-merge** is allowed, and **head branches are deleted** after a
  merge. The Controller never uses GitHub's auto-merge request. When a
  repository's policy opts in with
  `milestone_branches.pull_request.auto_merge` (from 1.6.0; see
  [Auto-merge and the release wait](milestone-branches.md#auto-merge-and-the-release-wait)),
  the Controller itself squash-merges an accepted milestone pull request,
  through one `gh pr merge --squash --match-head-commit <acceptance
  commit>` per attempt, under the ruleset and its required checks, and
  only after it has seen every check green. That needs squash merging
  allowed, which it is here; the merge runs as the account `gh` is
  authenticated as. The policy's `release_workflow` (default `main.yml`)
  names the workflow whose trunk run publishes the release the Controller
  then waits for. In this repository that is `ci.yml` (its `build-publish`
  job calls `build-publish.yml` within the same run), so an opt-in here sets
  `"release_workflow": "ci.yml"`. A repository that requires a **merge queue** is not
  supported: the queue writes its own squash message, and the merge then
  fails verification (`MERGED_REWRITTEN`). This repository's policy opts
  in: `.workflow-controller/policy.json` sets `"auto_merge": true` and
  `"release_workflow": "ci.yml"` beside `merge_method: "squash"` and
  `ready_requires_green_checks: true`, and a test keeps the named workflow
  real and publishing. The policy is read from the snapshot taken when a
  milestone's branch was bound, so a milestone bound before the opt-in
  never auto-merges and waits for a human; the first milestone bound after
  it is the live check. The operator switch `merge.auto` in the settings
  file (default true) still turns the merge off.
- **Do not press "Update branch"** on a milestone pull request. It
  pushes a merge commit the next Controller step refuses (see
  [Milestone branches and pull requests](milestone-branches.md)).
- **Immutable releases** (Settings, General) is recommended: it makes a
  published release's assets and tag unchangeable, even by an admin, and
  a workflow cannot turn it on for itself. It is currently off.

## Cutover from the version-file model

A repository moves from the version-file trigger to the
`conventional_commit` trigger only when its committed policy says so. The
driving Controller reads the policy at every lifecycle step, and a
Controller before 1.4.0 refuses the new policy (it names the unknown key
`milestone_branches.pull_request.merge_method`), so the switch is its own
small pull request, made between milestones, with no work item in flight:

1. Change the repository settings first: squash merging only, the "Pull
   request title and description" default, the ruleset's merge method
   squash, `PR title` required, and linear history required (see
   [Repository settings](#repository-settings)).
2. The cutover pull request changes two files: `pyproject.toml`'s static
   `version = "..."` becomes `dynamic = ["version"]`, and
   `.workflow-controller/policy.json` gains `"trigger":
   "conventional_commit"`, `change_types` and `"merge_method": "squash"`,
   and loses `version_source`. Its title is a Conventional Commit that
   releases, and it is squash-merged.
3. Install a Controller of 1.4.0 or later once `status` shows `active:
   none`. From then on the bootstrap starts the next milestone as
   `/milestone-plan <main tip>`.

To go back, run a Controller of 1.4.0 or later, or revert the cutover pull
request (a `revert:` squash), which restores the legacy policy and the
static version. Switch the merge settings back too: in merge mode a
squash-merged milestone gates `merge_method_rewrote_history` instead of
closing out.
