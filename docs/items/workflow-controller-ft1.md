# FT1: functional tester environment failures stop the lane; record host-run evidence

Item id: `workflow-controller-ft1`.

Status: implementing, plan revision 4 ([plan](../ai-workflow/CONTROLLER_FT1_PLAN.md)). Owner request 2026-11-29. Priority: high (the very next item after [CI2h](workflow-controller-ci2h.md), because it blocks normal development). Complexity: medium. The item stays `next` until acceptance.

## Why

At `AWAITING_FUNCTIONAL_REVIEW` the automated functional tester (job `functional.test`) runs the checklist's flows in its own sandbox: no network, no `unshare`, a read-only `/tmp` and a non-init PID namespace. A flow that needs any of these fails for an environmental reason, not because the product is wrong. The run then ends `GATE_BLOCKED` (exit 10) with `functional_flows_passed unmet`, and the lane stalls until an orchestrator:

1. reruns the failed flows on the host;
2. records `functional_evidence` per flow with `python3 scripts/workflow_protocol.py record-external-result --work-item <wi> --kind functional_evidence --input <file>` (the head, the checklist blob and the log digest);
3. writes the dispositions file; and
4. accepts by hand.

It happened on CI2g (flow-1), CI2h (flow-1 and flow-2) and repeatedly before. The Settle lane reports the same for npm projects (no `node_modules`, no network in the tester sandbox). Separately, the watchdog gives up after a gate, so a stall can go unnoticed for hours.

A second stall of the same kind: after CI2h's plan review a Codex review refused because of two lock files in the Codex home (`auth.json.lock` and `.sqlite-maintenance.lock`) that `CODEX_STATE_ENTRIES` in `controller/review.py` does not list.

## Scope

Five parts, one pull request if it stays small, otherwise split by part.

- (a) **Classify.** A tester failure carries the reason `environment` when the failure is the sandbox's (no network, no `unshare`, read-only `/tmp`, a non-init PID namespace), distinct from a product failure.
- (b) **Host rerun.** For flows classified `environment`, the Controller reruns the checklist's declared commands itself, outside the tester sandbox, under the isolation rules it already uses for its own checks, and records the `functional_evidence` itself, bound to the head, the checklist blob and the log digest. A real product failure still stops the run.
- (c) **Opt out.** A setting turns the host rerun off; with it off the behaviour is today's.
- (d) **Watchdog notice.** When a run ends at a gate the watchdog does not handle, it notifies (SignalHub and the configured notification) instead of idling silently.
- (e) **Codex-home locks.** `auth.json.lock` and `.sqlite-maintenance.lock` join `CODEX_STATE_ENTRIES` in `controller/review.py`, and a Codex review that still refuses for a Codex-home entry is retried once inside the step.

## Acceptance

A tester sandbox failure no longer stops the lane when the host rerun passes. A product failure, and a host rerun that fails, still stop it. The setting, the watchdog notice and the Codex-home retry each have a test.

Documentation: update the pages that describe the functional review and the settings (see [Documentation map](../README.md)) and [Common problems](../common-problems.md) for the pages that describe this stop.

The planning rules are on [Planning rules](../planning-rules.md#next-in-order-and-the-sizing-rules).

## Owner points

The plan states two points as the owner's, not finalised silently:

1. **A host pass rests on exit statuses.** The Controller judges a rerun flow on the exit status of its commands (without the trailing `; echo rc=$?`). The checklist's `Expected` text is prose and is not machine-checked, which is weaker than the tester reading the output against it.
2. **`functional.host_rerun` defaults to `true`.** The checklist's commands then run on the host at the implementer's trust, the same as the test modules `run_tests` already runs, in a private clone, an allowlisted environment and a PID namespace, which protect the operator's checkout from an honest command and not from a hostile one. An owner who wants a stricter default can set it to `false` in the settings file.

## The watchdog

The watchdog is the operator's own restart script, outside this repository, and the Controller cannot make it handle a gate. What the Controller owns, and this item delivers, is the notice: a run that stops at `flows_not_runnable` or `functional_rounds_exhausted` now sends `lane_blocked`.
