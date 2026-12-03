# FT2: host rerun reads commands only from an explicit command block

Item id: `workflow-controller-ft2`.

Status: implemented, awaiting review (plan [revision 3](../ai-workflow/CONTROLLER_FT2_PLAN.md)). Owner request 2026-12-02. Priority: high (the next item after [FT1](workflow-controller-ft1.md), because it closes a fail-open in FT1's host rerun). Complexity: medium. The item stays `next` until acceptance. GitHub issue: [#395](https://github.com/RodrigoFAbreu/workflow-controller/issues/395).

## Why

[FT1](workflow-controller-ft1.md) reruns environment-failed functional flows on the host. It was accepted at its review round cap (10). Rounds 6 to 10 each found one Important edge in the free-text prose parsing of the checklist's Run steps (`controller/functional_review.py`, `_EXPECTED_REGION_RE` and its neighbours). In round 10 a stray backtick between `Expected:` and `Run` let a command named only in Expected prose run on the host.

Each fix closed one input shape and the next round found another, so the class stays open: a command that only prose names can still reach the host. That is a fail-open on a path that executes commands outside the tester sandbox.

## Scope

- Host commands come only from an explicit machine-readable command block in the checklist. The plan defines the block syntax (for example a fenced block with a fixed info string, one command per line, bound to its flow) and what a flow without a block means.
- A flow with no block fails closed: the run stops for a person, as it does today for a product failure.
- The prose regex path (`_EXPECTED_REGION_RE` and the code that depends on it) is removed, not kept as a fallback.
- The checklist convention and its documentation are updated, and so are the `prepare-functional-review` expectations, so new checklists carry the block.
- Tests cover the block, the missing-block stop, and the corner inputs of FT1 review rounds 6 to 10 (including the stray backtick between `Expected:` and `Run`) as must-not-run cases.

## Acceptance

A command named only in prose, in any shape, never runs on the host. A flow with a well-formed command block still reruns as in FT1; a flow without one stops for a person. The round 6 to 10 inputs are tests that assert nothing runs.

Documentation: update the pages that describe the functional review and the checklist convention (see [Documentation map](../README.md)) and [Common problems](../common-problems.md) for the stop.

The planning rules are on [Planning rules](../planning-rules.md#next-in-order-and-the-sizing-rules).

## Owner point

A checklist written without the Controller's note (a manual `/prepare-functional-review`, or one written before FT2) has no `host-rerun` blocks, so none of its environment-failed flows reruns on the host and the step stops for a person. The owner may want the installed command to carry the convention in the Workflow repository (a separate change there); `.claude/commands/prepare-functional-review.md` is not edited here.
