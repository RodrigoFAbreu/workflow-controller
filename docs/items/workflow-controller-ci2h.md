# CI2h: split the after-merge determinism check

Item id: `workflow-controller-ci2h`.

Status: implemented on the milestone branch (three checkpoints); plan: [CONTROLLER_CI2H_PLAN.md](../ai-workflow/CONTROLLER_CI2H_PLAN.md) (revision 4). A `ci:` change that edits tests, the generated workflows, the committed timings and pages; it publishes no release. A follow-up of [CI2d](workflow-controller-ci2d.md) (its open decision O1 and design decision D5). Depends on CI2d. Source: [#317](https://github.com/RodrigoFAbreu/workflow-controller/issues/317). Complexity: medium.

## Scope

One mechanism: `tests.test_catalogue_determinism`, which ran every catalogue scenario twice, in two clones, and compared the normalised summaries inside one test (12.6 to 15.7 minutes measured), runs as two legs, so the after-merge determinism job stops bounding the release wait on its own. The planning rules are on [Planning rules](../planning-rules.md#next-in-order-and-the-sizing-rules).

## What was done

- **Two legs, each with both passes.** A leg runs pass A and pass B of one part of the catalogue and compares them, so the parts together check what the whole comparison checked; the comparison stays inside a leg (the item's first wording, "comparing across legs", is met as "comparing inside a leg, over a disjoint part": a cross-runner comparison needs an artifact, a compare job and a seventh runner, and proves nothing more).
- **The partition** (`partition` in `tests/test_catalogue_determinism.py`) places scenarios largest first by their committed CI-profile seconds on the part with the smallest total; every leg computes it from its own checkout, so no table exists to go stale.
- **The planner separates the legs by construction.** Every class of the module has a hand-seeded timing, so no module-mean estimate applies and the two leg classes are the two largest atoms; a test proves from the real planner that they land on different shards.
- **The runner budget is held.** `MAIN_CHECK_LEGS` is `{"determinism": 2, "mutations": 2}`: four runners for the two checks, as before, so the six-runner peak on a push to `main` is unchanged; job ids, the release gate and `build-publish.yml`'s inputs are unchanged.
- **Pages.** [CI and releases](../guide/ci-and-releases.md#checks-that-run-after-the-merge) and the [development guide](../guide/development.md) state the split, the partition rule and the hand-kept timings.

## Estimate

A determinism leg is estimated at 549.7 s and 543.7 s and a mutation leg at 480 s (committed timings, `ci` profile), so the release wait after `validate` is roughly 9 to 10 minutes against 12.6 to 15.7 before. This is an estimate, not a measurement: the real figure is read from the first `main` run after the merge and is added to this page by the next change that edits it. A release target that predates this item still runs the whole catalogue in one leg and waits as long as today.

## Open points

- **O1. The 6 to 9 minute target needs more than six runners.** The two checks are about 2035 s of runner time, so four runners cannot finish before about 510 s of work plus setup. Reaching 6 to 9 minutes needs a higher runner limit, which is the owner's decision (CI3), not this item's.
- **O2. The module's timings are hand-seeded.** The weekly refresh collects only pull-request runs and the after-merge jobs upload no timings artifact, so measured leg times would need an `upload-artifact` of the `main-check` results and a `push`-event collection in `timings_refresh.py`. Until then a class added to the module needs a timing entry in the same change.
