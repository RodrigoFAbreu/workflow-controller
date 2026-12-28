# NX1: run Workflow's native executable through the private runner (compatibility release)

Item id: `workflow-controller-nx1`.

**Status: implemented, awaiting review.** Plan: [`CONTROLLER_NX1_PLAN.md`](../ai-workflow/CONTROLLER_NX1_PLAN.md) (revision 3, approved by policy). Four checkpoints: selection and digest check (CP1), private copy and handoff (CP2), admission, identity, carry and generator checks (CP3), and these pages (CP4).

Still to show: the integration with the real native artifact and its launcher (Manager verify and status, the generator checks, and a change to the target after the copy is prepared); the checkpoints used a Python script standing in for the executable. Owner points of the plan's open decisions: a `noexec` private directory is refused with `protocol_private_dir_noexec` and no other directory is tried (the operator points `TMPDIR` at an executable filesystem), and the record-digest check covers only the executable, not the Python files of current releases (that needs a separate decision).

Owner decision 2026-12-17. Priority: high (the next item; the Controller must ship this compatibility release before Workflow ships its first release that contains a native executable). Complexity: medium. May need splitting in planning.

## Why

Workflow will gain a managed native executable at `scripts/workflow` (Linux x86-64 only at first). The Python entry scripts become thin launchers that exec it. The Controller never runs managed scripts in place: its private runner copies them into a private directory and runs them there. Today that copy takes only flat non-test `.py` files, so a release that carries the executable would run launchers with nothing to exec, and admission and identity would not cover the executable's bytes.

A Controller that does not know the executable must not meet such a release. This item is the compatibility release that Workflow waits for.

## Scope

- **Private runner.** Read `scripts/workflow` once as a regular file, check its SHA-256 against the installation record, copy those same bytes into the private directory with mode 0700, and pass its absolute path to the launcher in `WORKFLOW_PRIVATE_EXECUTABLE`. The path is set only from a successfully prepared copy. The private directory lives until the subprocess ends and is removed as today.
- **Admission and identity.** The qualifying managed-script selection takes the exact executable name in addition to the flat `.py` files. The executable's path and observed digest join the identity map that is compared with the admitted digests, so a coherent change of record and bytes after admission is refused.
- **Generator checks.** `generator_run` pre-run and post-run tree checks cover the executable as a flat managed file in `scripts/`, with no filename exception.
- **Recorder map.** The review recorder shares the same digest map and must agree with admission. It keeps running its Python driver and its import path; it does not receive the executable handoff.
- **Inherited handoff removal.** Every shared runner entry point removes any inherited `WORKFLOW_PRIVATE_EXECUTABLE` before it builds the child environment, and sets it only for a release that carries the executable (including failure paths).
- Diagnostics and "managed scripts" wording in the CLI and identity consumers are updated where they would now be wrong. The live pages that define the Python-only set are updated: [ADR 0010](../adr/0010-orchestration-protocol-admission-by-capability.md), [Automation](../guide/automation.md), and, if their text changes meaning, [ADR 0006](../adr/0006-workflow-release-admission-and-per-release-contracts.md) and [Troubleshooting](../guide/troubleshooting.md).

## Must stay unchanged for Python-only releases

Every release that has no `scripts/workflow` (all current ones) behaves exactly as today:

- The same files are selected, copied and run, with the same identity map, the same admission result and the same diagnostics.
- The executable record-digest check is not extended to the Python files of those releases; that needs a separate decision. Decided since: the check covers every managed script that is copied, see [ADR 0010](../adr/0010-orchestration-protocol-admission-by-capability.md).
- No `WORKFLOW_PRIVATE_EXECUTABLE` reaches the child, and one inherited from the caller is removed.
- The fixed legacy state and fingerprint query contracts keep their Python-only verified sources until their launchers convert.

## Out of scope

- Building, packaging or publishing the native artifact, the manifest entry and the Manager's install handling: these belong to Workflow and the Manager.
- Platforms other than Linux x86-64, including a per-platform executable table and Windows.
- Running the executable anywhere except through the private runner.

## Risks

- The private directory comes from a temporary directory whose location and mode depend on the platform. A `noexec` mount prevents launching the copy. The plan decides the supported configuration and the diagnostic.
- The record digest is checked at each read; a coherent record and byte change is caught by the admitted identity. Missing, malformed, symlink, non-regular, read, write, chmod and cleanup paths each need their own coverage.
- The spike used a Python script as the executable. Integration with the real native artifact and launcher is still to be shown, including Manager verify and status, the generator checks, and a change to the target after the copy is prepared.
- The recorder's driver imports modules and does not run their entry points. If imports ever gain launcher behaviour, check whether the recorder should get the handoff; add coverage that the map agrees and that import, signature and constants behaviour is unchanged.
- Inherited-handoff removal must hold in all shared runner entry points and failures.

## Suggested checkpoints (guidance for the plan)

A spike prototyped the change (about 93 added and 6 removed lines in `controller/protocol.py`, `controller/workflow_contract.py` and `tests/test_protocol.py`). The plan decides the real split; the spike proposed four checkpoints:

- CP1: exact managed executable selection, single-read digest validation and identity pinning, including malformed entries and old releases. **Tests:** `tests.test_protocol tests.test_managed_repo`.
- CP2: private execution and environment handoff, copy, mode and error paths, recorder identity and imports. **Tests:** `tests.test_protocol tests.test_workflow_contract tests.test_review_recorder`.
- CP3: integrated admission, job identity, carry and generator checks with a candidate executable and launcher. **Tests:** `tests.test_managed_repo tests.test_generator_run tests.test_protocol_decision tests.test_protocol_job tests.test_protocol_lifecycle tests.test_protocol_equivalence tests.test_codex_apply_regeneration tests.test_workflow_releases`.
- CP4: documentation and final verification, with the repository-required guards. **Tests:** `tests.test_docs tests.test_protocol tests.test_managed_repo tests.test_workflow_contract tests.test_review_recorder tests.test_generator_run` plus the plan's named guards.

Other code to review: `controller/job.py`, `controller/protocol_decision.py`, `controller/decision.py`, `controller/cli.py`, `controller/codex_carry.py`, `controller/errors.py`, `tests/fixtures.py` and `tests/golden/generate_protocol_vs_legacy_differences.py`. `tests/test_protocol.py::QualifyingKeysTest.test_only_one_segment_scripts_py_files_qualify` pins the current flat `.py` rule and changes with CP1.

## Acceptance

A release that carries `scripts/workflow` is admitted only when the executable's bytes match the installation record and the admitted identity, runs from the private copy through its absolute path in `WORKFLOW_PRIVATE_EXECUTABLE`, and is covered by the generator and recorder digest checks. A Python-only release behaves exactly as before.

The planning rules are on [Planning rules](../planning-rules.md#next-in-order-and-the-sizing-rules).
