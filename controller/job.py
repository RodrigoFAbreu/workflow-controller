"""Job execution: durable Controller-owned job records, pre-state capture,
persist-before-launch, worker launch and result recording, and post-state
verification (capabilities 5, 7, 8, ``docs/ACTIVE_MILESTONE.md``; CP6 and
CP6B, ``docs/ai-workflow/CONTROLLER_GEN1_PLAN.md``, "CP6 -- Job execution,
part 1" and "CP6B -- Job execution, part 2: post-state validation").

:func:`execute_step` is this module's own entry point, and it is **one**
function that spans all nine of the plan's job-execution steps -- CP6 owns
steps 1-6 (inspect and capture pre-state; decide; check for a pending
generation handoff; write the job record in two flushes, ``PLANNED`` then
``LAUNCHED``, before the worker is spawned; launch the worker; record its
result as ``COMPLETED``). **CP6B extends this same function** with steps
7-9 (a fresh post-state re-read, ``expected_transition`` verification, and
``FINISHED``/``FAILED``/``INCOMPLETE``) -- it does not add a second
function. (``workflow-controller-automatic-lifecycle-orchestration`` CP5
moved the nine steps, unchanged in order, into ``_execute_step_locked``,
which :func:`execute_step` runs under the target worktree's lifecycle
lock, after refusing on any job still pending reconciliation.)

Dependency graph (``docs/ai-workflow/CONTROLLER_GEN1_PLAN.md``,
"Dependency direction"): ``job -> {managed_repo, target_state, evidence,
worker, handoff} -> decision -> {identity, runtime, errors}``. Step 3's
pending-handoff check reads ``<runtime_root>/handoff.json`` directly
through ``controller.runtime.read_json`` -- the exact read
``controller.cli``'s own ``status`` command already performs. It was
written that way in CP6, before ``controller/handoff.py`` existed, and it
stays that way now that CP8 has added it: ``controller.handoff`` *publishes*
that record (``controller.handoff.write_handoff_record``) and exposes no
reader, so there is nothing there for this check to call. Detecting a
*new* handoff is the orchestration boundary's job
(``controller.cli._run_one_step``), never this function's -- step 3 only
asks whether one is already on disk.

**A deliberate name shadow.** :func:`execute_step`'s own parameters are
named ``identity`` (an already-resolved
``controller.identity.ControllerIdentity``) and ``runtime`` (the resolved
runtime-root ``Path``) -- the plan's own declared signature -- which
shadow this module's ``controller.identity``/``controller.runtime``
imports *inside that one function's body*. This is intentional, not an
oversight: every module-level helper below that actually performs I/O
(:func:`_persist`, :func:`_pending_handoff`, :func:`_create_worker_streams`)
is defined *outside* :func:`execute_step`, where the real modules are
still in scope, and takes the runtime root as an explicit ``runtime_root``
parameter -- never named ``runtime`` -- so :func:`execute_step` calls them
by passing its own (shadowed) local values in. This is also what keeps
"spy on ``controller.job.runtime.write_json``" a valid test technique: the
module-level import is the only thing ever called. The same holds for
:func:`execute_step`'s ``routing`` parameter (``workflow-controller-
automatic-lifecycle-orchestration`` CP6), the resolved
``controller.routing.RoutingOptions``, which shadows the ``controller.
routing`` import inside :func:`execute_step` and
:func:`_execute_step_locked`: the module-level :func:`_worker_route` is
what calls into ``controller.routing``.

**CP6B's own scope note on step 7's "fresh ``managed_repo.inspect``".**
The plan's own step 7 text asks for both "a fresh ``managed_repo.inspect``
and a fresh state read." ``target_state.read`` only ever reads
``managed_repo.root`` (never ``.manifest``/``.workflow_version``/
``.profile``/``.verify``/``.status``), so a fresh :func:`target_state.read`
plus a fresh :func:`target_state.select_work_item` already re-derives
every fact the verification rule below reads, from disk, live -- never
from the ``snapshot``/``work_item`` captured before the worker ran. A
*second* ``managed_repo.inspect()`` call would additionally re-run
Workflow Manager's own ``verify``/``status`` subprocesses -- a genuine
installation-drift re-check, but an orthogonal question from "did the
selected action's own phase transition happen," and one this module's
``execute_step`` signature does not currently have a ``manager_bin`` to
resolve with (nothing else in the package threads one through yet). This
checkpoint therefore performs the fresh *state* read only, deliberately,
and leaves re-inspecting installation health mid-job to a later checkpoint
if one needs it.

**The installed Workflow release** (``workflow-controller-workflow-2-6-
integration`` CP3, invariant I3) is the one exception, and it is a plain
read of ``.workflow-manager/installation.json``, never a Manager call:
before every decision, right after the repository preflight, it must still
be the release ``inspect`` admitted (:func:`_refuse_changed_release`), and
before every verification it must still be the release the job record
carries (:func:`_verification_contract`, inside
:func:`_row_clauses_failure`). That release's Workflow contract, bound
once per decision, pre-state capture and verification, is what every
feedback-path read uses.
"""

from __future__ import annotations

import calendar
import contextlib
import copy
import dataclasses
import datetime
import fcntl
import functools
import hashlib
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from controller import harness as adapters
from controller import (
    anchor, checkpoint_claims, codex_carry, codex_review_role, codex_tester, codex_worker, codex_worker_job, codex_worker_landing, codex_worker_sandbox, codex_worker_tree, evidence, functional_review, generator_run, gitrepo, host_programs, identity, lock, milestone_branch, notify, pr_report, protocol, protocol_decision, review, review_mode, review_rounds,
    route_select, routing, runtime, target_state, telemetry, usage, usage_record, worker, worker_launch, worker_stream, workflow_contract,
)
from controller.decision import (
    BRANCH_GATE_PHASE,
    NO_PHASE,
    NO_PHASE_WIRE,
    Decision,
    branch_human_gate,
    decide_no_work_item,
    explain_gate_command,
    phase_from_wire,
    phase_to_wire,
)
from controller.errors import (
    BranchInvariantViolatedError,
    ControllerError,
    GitOperationError,
    HumanGateError,
    JobAbandonRefusedError,
    LifecycleWorkerActiveError,
    LifecycleWorkerUnverifiableError,
    MalformedInstallationManifestError,
    OwnedWorkDetachedError,
    PendingJobReconciliationError,
    ReviewLaunchRefusedError,
    RuntimeContainmentError,
    StaleJobRecordError,
    UnmanagedRepositoryError,
    UnreconcilableJobError,
    UnsupportedWorkflowVersionError,
    UsageRecordError,
    UserOnlyCommandError,
    WorkerLaunchError,
    WorkflowProtocolFailedError,
    WorkflowProtocolUnsupportedError,
    WorkflowQueryError,
    WorkflowReleaseChangedError,
)
from controller.managed_repo import installed_workflow_version
from controller.workflow_contract import BoundContract

JobRecord = dict[str, Any]

SCHEMA_VERSION = 1

#: A review job (codex-reviewer D15) is a record of its own kind. It carries
#: job ``schema_version`` 2, so a 1.9.0 reader (``SCHEMA_VERSION == 1``) refuses
#: it as ``unknown_schema_version`` instead of misreading it; this release
#: accepts 1 and 2, each for its own kind only.
REVIEW_KIND = "review"
REVIEW_SCHEMA_VERSION = 2


def is_review_record(record: Any) -> bool:
    """Whether ``record`` is a review job's: kind ``review`` at schema 2."""
    return (isinstance(record, Mapping) and record.get("kind") == REVIEW_KIND
            and record.get("schema_version") == REVIEW_SCHEMA_VERSION)

# ---------------------------------------------------------------------------
# The closed, ten-member job-status enumeration. `execute_step` writes the
# first six; CP6B writes `FINISHED`/`FAILED`/`INCOMPLETE`; CP7's `resume`
# writes the record-level `INTERRUPTED` on reconciliation.
# ---------------------------------------------------------------------------

STATUS_PLANNED = "PLANNED"
STATUS_LAUNCHED = "LAUNCHED"
STATUS_COMPLETED = "COMPLETED"
STATUS_FINISHED = "FINISHED"  # CP6B
STATUS_FAILED = "FAILED"  # CP6B
STATUS_INTERRUPTED = "INTERRUPTED"  # CP7 (record-level, resume-time)
STATUS_INCOMPLETE = "INCOMPLETE"  # CP6B
STATUS_GATE_BLOCKED = "GATE_BLOCKED"
STATUS_DECLINED = "DECLINED"
STATUS_HANDOFF_PENDING = "HANDOFF_PENDING"

#: The no-action reason of a step whose repository preflight closed out a
#: milestone after its release wait and stopped (auto-merge-release-wait
#: D.4): no `/milestone-plan` is launched in the same step, and no job
#: record is written.
REASON_CLOSED_OUT_RELEASED = "closed_out_released"

#: `PRE_STATE_FIELDS` -- the single declaration both `_capture_pre_state`
#: and (in CP6B) the record-completeness property read, so the two cannot
#: drift (the plan's own stated defect history: a field declared in the
#: schema and never captured, round 8's B3). Five of these nineteen are a
#: predicate *input* (`bundle_manifest_bundle_id`, `bundle_generated_digest`,
#: `pre_work_item_keys`, `checkpoints` and `target_head` -- CP6B's own
#: concern, widened by `workflow-controller-automatic-lifecycle-
#: orchestration`'s CP2); the postconditions also read
#: `bundle_manifest_bundle_id`, `bundle_manifest_generation_head` and
#: `pre_work_item_keys`. The rest are report data for
#: `inspect`/`explain`/`status` and for a later generation's own use --
#: including `bundle_id`, which is `work_item.current_bundle_id`, a field
#: no Workflow 2.5.1 writer ever sets (2.6.0's `bind_plan_review_bundle`
#: does, and the Controller still does not read it), and so never a
#: predicate input again (CP2's plan-stage `BLOCK`-predicate fix).
#:
#: `bundle_manifest_bundle_id` (CP2) is the pre-state bundle
#: ``MANIFEST.md``'s own ``bundle_id:`` line -- the bundle a review job
#: started from. A record written before it existed lacks the key, and
#: every predicate/postcondition reading it treats that absence as "not
#: satisfied" (fail closed).
PRE_STATE_FIELDS: frozenset[str] = frozenset({
    "phase",
    "governing_workflow_version",
    "target_head",
    "state_revision",
    "plan_revision",
    "implementation_revision",
    "last_completed_checkpoint_id",
    "checkpoints",
    "bundle_id",
    "bundle_manifest_readable",
    "bundle_manifest_bundle_id",
    "bundle_manifest_generation_head",
    "bundle_generated_digest",
    "rejected_marker_present",
    "child_work_item_ids",
    "functional_review_consumed_blob",
    "functional_checklist_evidence",
    "pre_work_item_keys",
    "tracked_changes",
})

#: `auto` is the default for lifecycle workers against this (real,
#: managed) target repository: `acceptEdits` permits file edits but denies
#: the Bash/Python Workflow operations a non-interactive lifecycle worker
#: must run. `bypassPermissions` is reserved for disposable throwaway
#: repositories only, which `execute_step` never targets, and is never a
#: default. Any explicit `--permission-mode` is passed through unchanged --
#: the `claude` CLI, not Controller, is the authority over which modes exist.
DEFAULT_PERMISSION_MODE = "auto"

#: No limit (`workflow-controller-automatic-lifecycle-orchestration` CP5,
#: "Time is not termination"): `worker.launch` waits until the worker
#: returns control -- its direct child has exited and its process group is
#: empty (release-runtime-observability CP4) -- however long or silent it
#: is. `--timeout` stays the operator's explicit opt-in; when set, it kills
#: the whole process group before classifying. The Controller has no other
#: path that concludes a worker has ended.
DEFAULT_WORKER_TIMEOUT = None

#: The generator-written subset of `<bundle_dir>` that `_bundle_generated_
#: digest` covers -- exactly what `prepare-ai-review.sh` writes on every
#: supported invocation form (the plan's own "bundle_generated_digest --
#: what row 5 reads"). Explicitly excludes every author-written file,
#: `MANIFEST.md` and `PLAN.md`.
_BUNDLE_GENERATED_TOP_LEVEL_FILES = ("CHANGED_FILES.txt", "COMMITS.txt", "DIFF.patch")

# ---------------------------------------------------------------------------
# pre_state capture (step 1).
# ---------------------------------------------------------------------------


def _current_head(root: Path) -> str | None:
    result = host_programs.run_git(root, ["rev-parse", "HEAD"], text=True)
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _bundle_generated_digest(root: Path, bundle_dir: Path) -> str | None:
    """SHA-256 over the generator-written subset of ``<bundle_dir>`` --
    :data:`_BUNDLE_GENERATED_TOP_LEVEL_FILES` and everything under
    ``files/`` -- as a mapping of POSIX-relative path to the file's own
    SHA-256, canonically serialised and hashed (the same shape
    ``controller.identity.compute_tree_digest`` uses for the source
    snapshot, scoped here to a fixed, named file set instead of a whole
    directory). ``None`` when ``bundle_dir`` does not exist or none of
    the covered paths are present -- "nothing generated to answer the
    question with" is distinct from an empty digest."""
    full_dir = root / bundle_dir
    covered: list[Path] = []
    for name in _BUNDLE_GENERATED_TOP_LEVEL_FILES:
        candidate = full_dir / name
        if candidate.is_file():
            covered.append(candidate)
    files_subdir = full_dir / "files"
    if files_subdir.is_dir():
        covered.extend(p for p in files_subdir.rglob("*") if p.is_file())
    if not covered:
        return None
    mapping = {
        p.relative_to(full_dir).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in covered
    }
    canonical = json.dumps(mapping, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _functional_review_consumed_blob(root: Path, work_item_id: str, bound: BoundContract) -> str | None:
    """The current Git blob hash of ``FUNCTIONAL_REVIEW.md`` -- report
    data only (not a predicate input; see :data:`PRE_STATE_FIELDS`'s own
    note on which fields are), ``None`` when the file does not exist. The
    path is ``bound``'s feedback path, so under a ``workflow_query``
    contract a query failure raises here, before any decision."""
    findings_path = root / evidence.functional_review_findings_path(root, work_item_id, bound)
    if not findings_path.is_file():
        return None
    result = host_programs.run_git(root, ["hash-object", "--", os.path.abspath(findings_path)], text=True)
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _tracked_changes_baseline(root: Path) -> dict | None:
    """The content-sensitive tracked-change baseline of a launch
    (:func:`controller.gitrepo.tracked_change_digests`), or ``None`` when Git
    cannot answer -- a record without a mapping is not comparable, so the
    usage-limit rule fails closed for it. Report data for the mid-job
    usage-limit classification, not a predicate input."""
    try:
        return gitrepo.tracked_change_digests(root)
    except GitOperationError:
        return None


def _capture_pre_state(managed_repo: Any, snapshot: Any, work_item: Any) -> dict:
    """Capture every :data:`PRE_STATE_FIELDS` member -- the record's most
    consequential block (the plan's own "pre_state is revision 7's
    addition"): every input any CP6B `ExpectedOutcome` predicate reads
    must be a field of it, not merely held in the executing process's own
    memory, because at `resume` (CP7) the process that captured it is
    gone and this record is the entire input.

    ``pre_work_item_keys`` (revision 63's B2 addition, row 7's own
    `predicate_input`) is captured here for **every** call, normal or
    bootstrap alike -- a `frozenset` of the pre-snapshot's own
    `work_items` keys, serialised in sorted order so two runs over the
    same pre-state produce byte-identical records; the *post*-snapshot's
    own keys are read fresh at verification time (CP6B) and never
    captured here.

    ``work_item is target_state.NoWorkItemYet`` (revision 63's B2, the
    `NoWorkItemYet` bootstrap) is the one case with no `WorkItemView` to
    read: there is no work item yet, so every work-item-scoped member is
    its own field's report-only default (`None`/empty/``False``) and
    `phase` is the in-memory :data:`~controller.decision.NO_PHASE`
    sentinel -- never a synthetic phase string, and never Python's
    `None`, which the schema already gives a distinct meaning ("field
    absent"). `child_work_item_ids` is `[]` rather than every
    top-level (`parent_work_item_id is None`) entry in the snapshot: a
    work item that does not exist yet cannot have children, and a naive
    `parent_work_item_id == work_item_id` comparison with
    `work_item_id=None` would match every top-level entry instead.

    The feedback path it reads (``functional_review_consumed_blob``) is
    resolved under the admitted release's contract, bound here for this
    capture alone (``workflow-controller-workflow-2-6-integration`` CP3). A
    ``WorkflowQueryError`` propagates: this runs before ``decide``, so it is
    a decision-time refusal, with no worker launched and no record written."""
    root = managed_repo.root
    target_head = _current_head(root)
    tracked_changes = _tracked_changes_baseline(root)
    pre_work_item_keys = sorted(snapshot.work_items.keys())

    if work_item is target_state.NoWorkItemYet:
        return {
            "phase": NO_PHASE,
            "governing_workflow_version": None,
            "target_head": target_head,
            "state_revision": None,
            "plan_revision": None,
            "implementation_revision": None,
            "last_completed_checkpoint_id": None,
            "checkpoints": {},
            "bundle_id": None,
            "bundle_manifest_readable": False,
            "bundle_manifest_bundle_id": None,
            "bundle_manifest_generation_head": None,
            "bundle_generated_digest": None,
            "rejected_marker_present": False,
            "child_work_item_ids": [],
            "functional_review_consumed_blob": None,
            "functional_checklist_evidence": None,
            "pre_work_item_keys": pre_work_item_keys,
            "tracked_changes": tracked_changes,
        }

    work_item_id = work_item.work_item_id
    phase = work_item.phase

    if managed_repo.target_protocol is not None:
        # A protocol target's lifecycle files (bundle, manifest, feedback,
        # checklist evidence) are the Workflow's to read, not the
        # Controller's (orchestration-protocol-v1 I8): only the state's own
        # fields are captured, and the file-derived ones are empty.
        return {
            "phase": phase,
            "governing_workflow_version": work_item.governing_workflow_version,
            "target_head": target_head,
            "state_revision": work_item.state_revision,
            "plan_revision": work_item.plan_revision,
            "implementation_revision": work_item.implementation_revision,
            "last_completed_checkpoint_id": work_item.last_completed_checkpoint_id,
            "checkpoints": work_item.checkpoints,
            "bundle_id": work_item.current_bundle_id,
            "bundle_manifest_readable": False,
            "bundle_manifest_bundle_id": None,
            "bundle_manifest_generation_head": None,
            "bundle_generated_digest": None,
            "rejected_marker_present": False,
            "child_work_item_ids": sorted(
                wid for wid, view in snapshot.work_items.items() if view.parent_work_item_id == work_item_id),
            "functional_review_consumed_blob": None,
            "functional_checklist_evidence": None,
            "pre_work_item_keys": pre_work_item_keys,
            "tracked_changes": tracked_changes,
        }

    bound = workflow_contract.bind_release(managed_repo.workflow_version)

    bundle_dir = evidence.resolve_bundle_dir(root, work_item_id, phase=phase)
    manifest = evidence.read_manifest_fields(root, bundle_dir)
    rejected_present, _detail = evidence.rejected_marker_detail(root, work_item_id)
    child_work_item_ids = sorted(
        wid for wid, view in snapshot.work_items.items()
        if view.parent_work_item_id == work_item_id
    )

    return {
        "phase": phase,
        "governing_workflow_version": work_item.governing_workflow_version,
        "target_head": target_head,
        "state_revision": work_item.state_revision,
        "plan_revision": work_item.plan_revision,
        "implementation_revision": work_item.implementation_revision,
        "last_completed_checkpoint_id": work_item.last_completed_checkpoint_id,
        "checkpoints": work_item.checkpoints,
        "bundle_id": work_item.current_bundle_id,
        "bundle_manifest_readable": manifest["_exists"],
        "bundle_manifest_bundle_id": manifest["bundle_id"],
        "bundle_manifest_generation_head": manifest["generation_head"],
        "bundle_generated_digest": _bundle_generated_digest(root, bundle_dir),
        "rejected_marker_present": rejected_present,
        "child_work_item_ids": child_work_item_ids,
        "functional_review_consumed_blob": _functional_review_consumed_blob(root, work_item_id, bound),
        "functional_checklist_evidence": evidence.functional_checklist_evidence(
            root, work_item_id, work_item.base_commit, target_head, work_item.implementation_revision,
        ),
        "pre_work_item_keys": pre_work_item_keys,
        "tracked_changes": tracked_changes,
    }


# ---------------------------------------------------------------------------
# CP6B -- the `ExpectedOutcome` table (plan section "CP6B -- Job execution,
# part 2", the table transcribed under "An `ExpectedOutcome` is data, not
# prose"). Eighteen rows: one per automatic `(from_phase,
# governing_workflow_version, action)` triple -- CP6B's own six, revision
# 63's B2 `NoWorkItemYet` bootstrap row (whose `from_phase` is `NO_PHASE`,
# never a phase CP4's dispatch table is keyed on), the four `"2.2"`
# plan-review rows the `workflow-controller-protocol-2-2-compatibility`
# milestone's CP1 added, and the seven implementation-stage rows (12-18)
# `workflow-controller-automatic-lifecycle-orchestration`'s CP2 added.
# `to_any_of` alone drives step 4's `expected_transition`; the
# `predicate`/`predicate_inputs`/`writer_calls` columns -- and the per-phase
# `postconditions` (`workflow-controller-worker-execution-hardening`'s CP3
# added a single `postcondition`/`postcondition_phases` pair; this
# milestone's CP2 generalised it to one postcondition per phase set) -- are
# step 8's own verification concern.
# ---------------------------------------------------------------------------

WRITER_KIND_COMPLETION = "COMPLETION"
WRITER_KIND_ENTRY = "ENTRY"
WRITER_KIND_CONDITIONAL = "CONDITIONAL"


@dataclasses.dataclass(frozen=True)
class BranchSpec:
    """A located span of one frozen `.claude/commands/<file>.md` file's
    own text -- the plan's own "branch is a span of the file's text"
    (CP6B, "The text model"), narrowed to the two marker forms this
    table's own two branch-bearing rows actually need:

    - ``kind="bullet"``: a ``- `<label>`:`` / ``- <label>:`` dispatch
      bullet (row 3's `BLOCK` verdict) -- located by stripped-line match
      so its own indentation under the enclosing numbered step is never
      significant; ends at the next such bullet, or at the next
      *unindented* top-level numbered step, whichever comes first.
    - ``kind="step"``: a numbered step's own opening marker (``<label>.``
      at column 0) -- row 5's own remedy (this checkpoint's plan text,
      "CP6B cannot pass its own verification gate while row 5 stays
      unresolved": *"restate row 5's own declared branch to point at
      step 5's text directly"*, chosen here over the alternative of
      teaching the model to follow a "steps N-M execute" cross-reference,
      since step 5 already runs unconditionally on both governing-version
      branches -- its own numbered span already contains the declared
      call in full, no cross-reference needed). Ends at the next
      unindented top-level numbered step.
    """

    kind: str
    label: str


@dataclasses.dataclass(frozen=True)
class WriterCall:
    """One declared `(function, file, kind, branch)` fact about a frozen
    command file, plus the literal text `property_declaration_against_
    artifact_violations` searches a located branch's own span for
    (`match_text`, defaulting to ``f"{function}("``) -- CP6B's own
    simplification of the plan's three-form (i)/(ii)/(iii) call-admission
    grammar to a single literal substring search, deliberately: every
    call this table names is either a `workflow_state.<fn>(` invocation or
    a bare backtick-quoted `` `<fn>(...)` ``/script-name occurrence, and a
    literal search for the function's own identifier followed by ``(``
    (or, for row 5's shell-script call, the script's own basename) finds
    it under either form without needing to discriminate which form
    matched.

    ``trailing_calls`` (`workflow-controller-automatic-lifecycle-
    orchestration` CP2) is an explicit, per-call allowlist of
    ``(function, justification)`` pairs: ``workflow_state.<function>(``
    calls the frozen text legitimately makes *after* the declared call
    inside the declared span, which property 5 would otherwise report as a
    further durable write (`milestone-implement.md` step 1f's post-guard
    ``committed_checkpoint_status`` read and ``release_checkpoint``
    claim-record release). Property 5 skips only those named functions,
    and only after the declared call; an entry naming a function that does
    not occur there is itself a violation, so the allowlist cannot go
    stale silently. Empty for every call that needs none -- none is added
    speculatively."""

    function: str
    file: str
    location: str
    kind: str
    branch: BranchSpec | None = None
    match_text: str | None = None
    trailing_calls: tuple[tuple[str, str], ...] = ()

    def match(self) -> str:
        return self.match_text if self.match_text is not None else f"{self.function}("


#: A row's predicate: ``(root, work_item_id, pre_state, bound) -> bool``.
#: ``bound`` (`workflow-controller-workflow-2-6-integration` CP3) is the
#: job's recorded release's contract, bound once per verification by
#: :func:`_row_clauses_failure` and passed explicitly to every clause; a
#: clause that reads no Workflow answer ignores it.
PredicateFn = Callable[[Path, str, dict, BoundContract], bool]

#: A predicate stated with its reason (`workflow-controller-worker-
#: lifecycle-ownership` CP6): ``(root, work_item_id, pre_state, bound) ->
#: None`` when the row's predicate holds, else a short code naming the first
#: unmet condition, written to ``reconciliation_evidence.predicate_detail``.
PredicateDetailFn = Callable[[Path, str, dict, BoundContract], "str | None"]

#: A row's artifact postcondition (`workflow-controller-worker-execution-
#: hardening` CP3): ``(root, work_item_id, pre_state, bound) -> (satisfied,
#: detail)``, evaluated fresh against disk. Distinct from
#: :data:`PredicateFn`: a predicate disambiguates a self-loop, a
#: postcondition asserts that the durable artifact a completion phase
#: promises is actually coherent, whichever way the phase was reached.
PostconditionFn = Callable[[Path, "str | None", dict, BoundContract], tuple[bool, str]]

#: One ``ExpectedOutcome.postconditions`` entry: the observed post-phases
#: it applies to, and the postcondition evaluated there.
PostconditionEntry = tuple[frozenset[str], PostconditionFn]


@dataclasses.dataclass(frozen=True)
class ExpectedOutcome:
    """One row of the plan's own `ExpectedOutcome` table.

    ``from_phase`` is ``str`` for every row but one: row 7 (the
    `NoWorkItemYet` bootstrap, revision 63's B2) carries the
    :data:`~controller.decision.NO_PHASE` sentinel instead, since there is
    no work item and so no real phase string to name -- never the bare
    string ``"None"`` or Python's own ``None``, which the
    ``governing_version`` wildcard convention already claims."""

    from_phase: "str | Any"
    governing_version: str | None
    action: str
    to_any_of: frozenset[str]
    predicate: PredicateFn | None
    predicate_inputs: frozenset[str]
    writer_calls: tuple[WriterCall, ...]
    #: Per-phase artifact postconditions (`workflow-controller-automatic-
    #: lifecycle-orchestration` CP2, generalising the single
    #: ``postcondition``/``postcondition_phases`` pair): the entry whose
    #: phase set contains the observed post-phase is evaluated, and no
    #: other. The phase sets are non-empty, pairwise disjoint and each a
    #: subset of ``to_any_of`` (:func:`property_table_violations`); a row
    #: may declare none. Not subject to the predicate's own "iff
    #: self-loop" rule.
    postconditions: tuple[PostconditionEntry, ...] = ()
    #: The row's predicate stated with a reason (CP6). When set, it is what
    #: :func:`_row_clauses_failure` evaluates -- once, never alongside
    #: ``predicate`` -- and ``predicate`` must hold exactly when it returns
    #: ``None``. Only a predicate-bearing row may declare one.
    predicate_detail: PredicateDetailFn | None = None


def _row_branch(outcome: ExpectedOutcome) -> BranchSpec | None:
    """The row's own single ``branch`` (CP6B, step 8's revision-65/66
    repair; Property 3's "total, fail-closed derivation"), derived across
    every declared :class:`WriterCall` rather than read off one
    arbitrarily -- ``writer_calls`` is a tuple precisely because a row
    *can* name more than one call (round 6's corollary), so a row whose
    entries disagree on ``branch`` is a table-construction defect, never
    silently resolved by picking the first. Every real row in
    :data:`EXPECTED_OUTCOMES` declares exactly one ``WriterCall``, so this
    is the identity on the table as it stands; it exists because step 8's
    trigger now dispatches on this value, and a field a rule dispatches on
    must be total at the level the rule names it. Raises
    ``AssertionError`` -- an invariant violation, never ordinary
    control-flow, the same shape as this module's other table-invariant
    checks -- when ``outcome`` itself was never validated by
    :func:`property_table_violations`, for either of the two shapes that
    leave no single value to return: ``writer_calls`` entries that
    disagree on ``branch``, or no ``writer_calls`` at all.
    :func:`property_table_violations` reports **both** as data instead,
    for a row that is being validated rather than executed."""
    branches = {wc.branch for wc in outcome.writer_calls}
    if len(branches) != 1:
        raise AssertionError(
            f"ExpectedOutcome writer_calls disagree on branch: {sorted(branches, key=repr)!r}"
        )
    return next(iter(branches))


def _postcondition_for_phase(outcome: ExpectedOutcome, phase: Any) -> PostconditionFn | None:
    """The postcondition of ``outcome``'s entry whose phase set contains
    ``phase``, or ``None`` when no entry does. The phase sets are pairwise
    disjoint (:func:`property_table_violations`), so at most one entry
    can match."""
    for phases, postcondition in outcome.postconditions:
        if phase in phases:
            return postcondition
    return None


def _block_feedback_bound_to_pre_state_bundle(
    root: Path, work_item_id: str, pre_state: dict, bound: BoundContract, *,
    role_matches: Callable[[str | None], bool],
) -> bool:
    """The one ``BLOCK``-self-loop evidence rule both review rows share
    (row 3's plan-stage ``/review-plan`` and row 16's ``"2.2"``
    ``/review-implementation``): a ``REVIEW_FEEDBACK.md`` read fresh from
    disk now declares ``Status: BLOCK``, a reviewer role ``role_matches``
    accepts, and a ``Reviewed bundle ID:`` equal to the bundle the job
    started from -- the pre-state ``MANIFEST.md``'s own ``bundle_id``
    (``pre_state["bundle_manifest_bundle_id"]``). Both sides must be
    non-null: a feedback file missing its binding line, a pre-state with no
    readable manifest, or a record written before the field existed is
    "not satisfied", never ``None == None`` (fail closed)."""
    expected_bundle_id = pre_state.get("bundle_manifest_bundle_id")
    if not isinstance(expected_bundle_id, str) or not expected_bundle_id:
        return False
    feedback_dir = evidence.resolve_feedback_dir(root, work_item_id, bound)
    feedback = evidence.read_feedback_fields(root, feedback_dir)
    if feedback is None:
        return False
    # `expected_bundle_id` is a non-empty string here, so equality alone
    # already refuses a feedback file whose binding line is missing.
    return (
        feedback.get("status") == "BLOCK"
        and role_matches(feedback.get("reviewer_role"))
        and feedback.get("reviewed_bundle_id") == expected_bundle_id
    )


def _predicate_row3_block_feedback_current(
    root: Path, work_item_id: str, pre_state: dict, bound: BoundContract,
) -> bool:
    """Row 3's predicate: a current-round ``REVIEW_FEEDBACK.md`` now
    exists whose ``Reviewed bundle ID:`` matches the bundle the pre-state
    plan ``MANIFEST.md`` carried, whose ``Reviewer role:`` is
    ``LOCAL_MODEL_PLAN_REVIEW`` (legacy spellings normalised exactly as
    ``evidence._normalize_role`` does), and whose ``Status:`` is ``BLOCK``
    -- read fresh from disk, never from `pre_state` itself (the file did
    not exist, or held a different round's content, before the worker
    ran).

    CP2's fix: the binding side used to be ``pre_state["bundle_id"]``
    (``work_item.current_bundle_id``), which no Workflow 2.5.1 writer ever
    sets, so a genuine ``BLOCK`` never verified while a feedback file
    *missing* its binding line did (``None == None``). Workflow 2.6.0's
    ``bind_plan_review_bundle`` writes it; the Controller still does not
    read it."""
    return _block_feedback_bound_to_pre_state_bundle(
        root, work_item_id, pre_state, bound,
        role_matches=lambda role: evidence._normalize_role(role) == "LOCAL_MODEL_PLAN_REVIEW",
    )


def _predicate_local_implementation_block_current(
    root: Path, work_item_id: str, pre_state: dict, bound: BoundContract,
) -> bool:
    """Row 16's predicate (the ``"2.2"`` ``/review-implementation``
    ``BLOCK`` no-op): a fresh ``REVIEW_FEEDBACK.md`` whose role is exactly
    ``LOCAL_MODEL_IMPLEMENTATION_REVIEW`` (no alias -- the implementation
    ledger was introduced fresh at ``"2.2"``), ``Status: BLOCK``, bound to
    the pre-state manifest's non-null ``bundle_id``."""
    return _block_feedback_bound_to_pre_state_bundle(
        root, work_item_id, pre_state, bound,
        role_matches=lambda role: role == evidence.LOCAL_IMPLEMENTATION_ROLE,
    )


def _predicate_row5_bundle_regenerated(
    root: Path, work_item_id: str, pre_state: dict, bound: BoundContract,
) -> bool:
    """Row 5's predicate: the freshly recomputed `bundle_generated_digest`
    differs from the one `pre_state` captured -- the generator's own
    completed output, never trusted from `MANIFEST.md`'s stale
    `bundle_id` or from the generation-record commit alone (plan section
    "`bundle_generated_digest` -- what row 5 reads")."""
    bundle_dir = evidence.resolve_bundle_dir(root, work_item_id, phase=pre_state["phase"])
    post_digest = _bundle_generated_digest(root, bundle_dir)
    return post_digest != pre_state.get("bundle_generated_digest")


def _predicate_row7_new_work_item_created(
    root: Path, work_item_id: Any, pre_state: dict, bound: BoundContract,
) -> bool:
    """Row 7's predicate (revision 63's B2, "Row 7's predicate is the
    plan's own key-set-difference rule, restated as data"): the
    post-snapshot's own `work_items` key set, read fresh from disk through
    the one real reader (`target_state.read`) -- never trusted to a
    captured post-value, the same discipline row 5's own
    `bundle_generated_digest` predicate follows -- differs from
    `pre_state["pre_work_item_keys"]` by exactly one new key. Structurally
    optional (row 7's `to_any_of` never contains `NO_PHASE`, so property
    3 does not require a predicate here), kept anyway for the same
    defence-in-depth reason every predicate-bearing row carries one: a
    `/milestone-plan` that reaches `AWAITING_LOCAL_PLAN_REVIEW` without
    actually creating a new entry must not verify. `work_item_id` is
    unused -- row 7's action never supplies one -- and accepted only to
    keep :data:`PredicateFn`'s signature uniform across every row. Any
    read/validation failure is treated as "the predicate does not hold"
    (fail-closed: never a false verification)."""
    try:
        post_snapshot = target_state.read(SimpleNamespace(root=root))
    except ControllerError:
        return False
    post_keys = frozenset(post_snapshot.work_items)
    pre_keys = frozenset(pre_state.get("pre_work_item_keys") or ())
    return len(post_keys - pre_keys) == 1


def _postcondition_plan_bundle_coherent(
    root: Path, work_item_id: "str | None", pre_state: dict, bound: BoundContract,
) -> tuple[bool, str]:
    """The plan-bundle-producing rows' postcondition (CP3): the current
    plan bundle's ``MANIFEST.md`` belongs to the work item's fresh
    post-state ``plan_revision`` -- :func:`controller.evidence.
    plan_bundle_coherence`, the single definition the decision-time gate
    shares. Row 7's ``work_item_id`` is ``None``; the id is then the
    single new key against ``pre_state["pre_work_item_keys"]``, exactly
    as :func:`_observe_post_phase` resolves it (no single new key -> not
    satisfied). Any read failure is "not satisfied", never a false
    verification.

    Under a ``workflow_query`` contract, for a ``"2.1"``/``"2.2"`` item
    (`workflow-controller-workflow-2-6-integration` CP4), it is Workflow's
    answer instead: the item is at ``AWAITING_LOCAL_PLAN_REVIEW`` and
    ``--plan-review-publication-status`` reports it ``BOUND``
    (:func:`controller.evidence.plan_review_bound`). A query failure
    raises ``WorkflowQueryError``, which :func:`_row_clauses_failure`
    records as ``workflow_query_failed``."""
    try:
        post_snapshot = target_state.read(SimpleNamespace(root=root))
    except ControllerError as exc:
        return False, f"post-state could not be read: {exc}"
    if work_item_id is None:
        new_keys = frozenset(post_snapshot.work_items) - frozenset(pre_state.get("pre_work_item_keys") or ())
        if len(new_keys) != 1:
            return False, f"expected exactly one new work item, found {len(new_keys)}: {sorted(new_keys)!r}"
        work_item_id = next(iter(new_keys))
    post_work_item = post_snapshot.work_items.get(work_item_id)
    if post_work_item is None:
        return False, f"work item {work_item_id!r} is absent from the post-state"
    if evidence.queries_plan_review_publication_status(bound, post_work_item.governing_workflow_version):
        return evidence.plan_review_bound(root, work_item_id, post_work_item.phase, bound)
    return evidence.plan_bundle_coherence(root, work_item_id, post_work_item.plan_revision)


# ---------------------------------------------------------------------------
# `workflow-controller-automatic-lifecycle-orchestration` CP2 -- the
# implementation-stage predicates and postconditions (rows 12-18). Each is
# read fresh from disk and the target's own Git history, never from process
# memory, and every read failure is "not satisfied" (fail closed). Like the
# plan-stage postcondition they compare revisions, bindings and committed
# facts only; nothing here recomputes `bundle_id`/`review_content_id`.
# ---------------------------------------------------------------------------

_SELF_REVIEWING_IMPLEMENTATION = "SELF_REVIEWING_IMPLEMENTATION"


def _fresh_work_item(root: Path, work_item_id: str | None) -> tuple[Any, str | None]:
    """``(work_item_view, None)`` for ``work_item_id`` in a fresh
    post-state read, or ``(None, detail)`` when the state cannot be read or
    carries no such work item."""
    try:
        post_snapshot = target_state.read(SimpleNamespace(root=root))
    except ControllerError as exc:
        return None, f"post-state could not be read: {exc}"
    post_work_item = post_snapshot.work_items.get(work_item_id)
    if post_work_item is None:
        return None, f"work item {work_item_id!r} is absent from the post-state"
    return post_work_item, None


def _checkpoint_status(checkpoint: Any) -> Any:
    return checkpoint.get("status") if isinstance(checkpoint, Mapping) else None


#: The closed set of ``reconciliation_evidence.predicate_detail`` values
#: :func:`_checkpoint_completion_failure` returns (`workflow-controller-
#: worker-lifecycle-ownership` CP6, plan section F): each names the first
#: unmet condition of the same-phase durable-progress rule.
CHECKPOINT_PROGRESS_DETAILS: frozenset[str] = frozenset({
    "pre_state_incomplete",
    "head_unchanged",
    "state_unreadable",
    "no_newly_completed_checkpoint",
    "completion_not_committed_at_head",
    "last_completed_not_committed",
})


def _checkpoint_completion_failure(
    root: Path, work_item_id: str, pre_state: dict, bound: BoundContract,
) -> str | None:
    """The same-phase durable-progress rule, stated once with a reason
    (CP6): ``None`` when it holds, else the first unmet condition, one of
    :data:`CHECKPOINT_PROGRESS_DETAILS`.

    The rule is unchanged: ``HEAD`` moved off ``pre_state["target_head"]``,
    and at least one checkpoint is ``COMPLETE`` in the fresh state, was not
    ``COMPLETE`` in ``pre_state["checkpoints"]``, and is ``COMPLETE`` in the
    state committed at ``HEAD``. When checkpoints newly completed but none
    is committed at ``HEAD``, the detail is ``last_completed_not_committed``
    if ``last_completed_checkpoint_id`` advanced to a checkpoint that is not
    ``COMPLETE`` in the committed state (the "working-tree-only completion"
    shape), else ``completion_not_committed_at_head``. An unreadable
    ``HEAD`` counts as ``state_unreadable``."""
    pre_checkpoints = pre_state.get("checkpoints")
    pre_head = pre_state.get("target_head")
    if not isinstance(pre_checkpoints, Mapping) or not isinstance(pre_head, str):
        return "pre_state_incomplete"
    head = _current_head(root)
    if head is None:
        return "state_unreadable"
    if head == pre_head:
        return "head_unchanged"
    post_work_item, _detail = _fresh_work_item(root, work_item_id)
    if post_work_item is None or not isinstance(post_work_item.checkpoints, Mapping):
        return "state_unreadable"
    committed = evidence.committed_checkpoint_statuses(root, "HEAD")
    if committed is None:
        return "state_unreadable"
    newly_complete = [
        checkpoint_id for checkpoint_id, checkpoint in post_work_item.checkpoints.items()
        if _checkpoint_status(checkpoint) == "COMPLETE"
        and _checkpoint_status(pre_checkpoints.get(checkpoint_id)) != "COMPLETE"
    ]
    if not newly_complete:
        return "no_newly_completed_checkpoint"
    if any(committed.get((work_item_id, checkpoint_id)) == "COMPLETE" for checkpoint_id in newly_complete):
        return None
    last_completed = post_work_item.last_completed_checkpoint_id
    if (
        last_completed is not None
        and last_completed != pre_state.get("last_completed_checkpoint_id")
        and committed.get((work_item_id, last_completed)) != "COMPLETE"
    ):
        return "last_completed_not_committed"
    return "completion_not_committed_at_head"


def _predicate_checkpoint_completed_durably(
    root: Path, work_item_id: str, pre_state: dict, bound: BoundContract,
) -> bool:
    """Rows 12/13's self-loop predicate (``/milestone-implement`` from
    ``IMPLEMENTING`` back to ``IMPLEMENTING``): :func:`_checkpoint_completion_failure`
    finds no unmet condition. Step 1f persists the completion and commits
    it in one guard window, so a completion left only in the working tree
    is not durable and does not verify; a pre-state lacking either input
    is "not satisfied"."""
    return _checkpoint_completion_failure(root, work_item_id, pre_state, bound) is None


def _postcondition_self_review_entered_durably(
    root: Path, work_item_id: "str | None", pre_state: dict, bound: BoundContract,
) -> tuple[bool, str]:
    """Rows 12/13's ``SELF_REVIEWING_IMPLEMENTATION`` postcondition: the
    fresh ``registry_complete`` is ``True``, every registry checkpoint is
    ``COMPLETE`` in the state committed at ``HEAD``, and the work item's
    committed phase at ``HEAD`` is ``SELF_REVIEWING_IMPLEMENTATION``.

    It deliberately does not require a checkpoint to have *newly*
    completed: from ``IMPLEMENTING`` with every checkpoint already
    ``COMPLETE`` (the ``NO_CHECKPOINT`` path after a plan re-approval),
    ``/milestone-implement`` step 2 commits the transition alone, and a
    run that stops right after that commit is a legal partial run. On the
    ordinary path step 1f's own checkpoint commit makes every clause hold.

    Registry completion at ``HEAD`` is derived by
    ``target_state._resolve_registry_complete`` -- the one reader of the
    registry's declared checkpoint ids -- over the committed statuses."""
    post_work_item, detail = _fresh_work_item(root, work_item_id)
    if post_work_item is None:
        return False, detail
    if post_work_item.registry_complete is not True:
        return False, (
            f"the post-state registry_complete is {post_work_item.registry_complete!r}, not True "
            f"(a registry checkpoint is not COMPLETE)"
        )
    committed_entry = evidence.committed_work_item(root, work_item_id, "HEAD")
    committed_statuses = evidence.committed_checkpoint_statuses(root, "HEAD")
    if committed_entry is None or committed_statuses is None:
        return False, f"{work_item_id!r}'s WORKFLOW_STATE.json entry could not be read at HEAD"
    own_committed = {
        checkpoint_id: {"status": status}
        for (owner, checkpoint_id), status in committed_statuses.items() if owner == work_item_id
    }
    try:
        committed_complete = target_state._resolve_registry_complete(
            root, work_item_id,
            {"registry_path": committed_entry.get("registry_path"), "checkpoints": own_committed},
        )
    except ControllerError as exc:
        return False, f"registry completion at HEAD could not be derived: {exc}"
    if committed_complete is None:
        return False, f"{work_item_id!r}'s entry committed at HEAD declares no registry_path"
    if committed_complete is not True:
        statuses = {checkpoint_id: entry["status"] for checkpoint_id, entry in sorted(own_committed.items())}
        return False, (
            f"not every registry checkpoint is COMPLETE in the state committed at HEAD "
            f"(committed statuses {statuses!r}): the checkpoint completion is uncommitted"
        )
    committed_phase = committed_entry.get("phase")
    if committed_phase != _SELF_REVIEWING_IMPLEMENTATION:
        return False, (
            f"the committed phase at HEAD is {committed_phase!r}, not "
            f"{_SELF_REVIEWING_IMPLEMENTATION!r}: the transition is uncommitted"
        )
    return True, (
        f"every registry checkpoint is COMPLETE and the phase is "
        f"{_SELF_REVIEWING_IMPLEMENTATION!r} in the state committed at HEAD"
    )


def _postcondition_implementation_bundle_coherent(
    root: Path, work_item_id: "str | None", pre_state: dict, bound: BoundContract,
) -> tuple[bool, str]:
    """The implementation-bundle-producing phases' postcondition (rows
    12-15, and the coherence half of row 18's): no ``REJECTED`` marker
    (``evidence.rejected_marker_detail``), and the current implementation
    bundle belongs to the fresh post-state's round at the live ``HEAD``
    (``evidence.implementation_bundle_coherence`` with
    ``require_current_generation_head=True``: every generation-record
    commit lands immediately before its generation, so a completed round
    leaves ``generation_head == HEAD``)."""
    post_work_item, detail = _fresh_work_item(root, work_item_id)
    if post_work_item is None:
        return False, detail
    rejected, marker_detail = evidence.rejected_marker_detail(root, work_item_id)
    if rejected:
        marker_path = evidence.resolve_rejected_marker_path(root, work_item_id)
        return False, (
            f"the REJECTED marker at {marker_path} is present ({marker_detail}): the "
            f"implementation bundle was withdrawn"
        )
    coherent, _clause, coherence_detail = evidence.implementation_bundle_coherence(
        root, post_work_item, _current_head(root), require_current_generation_head=True,
    )
    return coherent, coherence_detail


def _postcondition_implementation_bundle_regenerated(
    root: Path, work_item_id: "str | None", pre_state: dict, bound: BoundContract,
) -> tuple[bool, str]:
    """Row 18's postcondition (``"2.2"`` ``/apply-implementation-review``):
    the coherent clause, plus a manifest ``generation_head`` different from
    ``pre_state["bundle_manifest_generation_head"]`` -- a new generation
    must have run in this job. The revision-level clauses alone cannot see
    a ``same_content`` post-fix, whose ``implementation_revision`` and
    ``reviewed_implementation_head`` deliberately do not move."""
    if "bundle_manifest_generation_head" not in pre_state:
        return False, "the pre-state carries no bundle_manifest_generation_head to compare against"
    coherent, detail = _postcondition_implementation_bundle_coherent(root, work_item_id, pre_state, bound)
    if not coherent:
        return False, detail
    manifest = evidence.read_manifest_fields(root, evidence.implementation_bundle_dir(root, work_item_id))
    pre_generation_head = pre_state["bundle_manifest_generation_head"]
    if manifest["generation_head"] == pre_generation_head:
        return False, (
            f"manifest generation_head {pre_generation_head!r} is the pre-state's own: no bundle "
            f"generation ran in this job"
        )
    return True, f"{detail}; regenerated since generation_head {pre_generation_head!r}"


def _implementation_manifest(root: Path, work_item_id: str) -> dict[str, Any]:
    return evidence.read_manifest_fields(root, evidence.implementation_bundle_dir(root, work_item_id))


def _feedback_verdict_failure(
    root: Path, work_item_id: str, bound: BoundContract, *, role: str, status: str,
    bundle_id: str | None, bundle_source: str,
) -> tuple[dict | None, str | None]:
    """``(feedback, None)`` when ``REVIEW_FEEDBACK.md`` (read fresh, at
    ``bound``'s feedback path) is on file with reviewer role exactly
    ``role``, ``Status`` exactly ``status`` and ``Reviewed bundle ID`` equal
    to a non-null ``bundle_id``; otherwise ``(feedback_or_None, detail)``
    naming the first failing clause. ``bundle_source`` names where
    ``bundle_id`` came from."""
    feedback_dir = evidence.resolve_feedback_dir(root, work_item_id, bound)
    feedback = evidence.read_feedback_fields(root, feedback_dir)
    if feedback is None:
        return None, f"no REVIEW_FEEDBACK.md is on file at {feedback_dir}"
    if feedback.get("reviewer_role") != role:
        return feedback, f"feedback Reviewer role {feedback.get('reviewer_role')!r} != {role!r}"
    if feedback.get("status") != status:
        return feedback, f"feedback Status {feedback.get('status')!r} != {status!r}"
    if not bundle_id:
        return feedback, f"{bundle_source} is {bundle_id!r}, so the feedback's binding cannot be checked"
    if feedback.get("reviewed_bundle_id") != bundle_id:
        return feedback, (
            f"feedback Reviewed bundle ID {feedback.get('reviewed_bundle_id')!r} != "
            f"{bundle_source} {bundle_id!r}"
        )
    return feedback, None


def _postcondition_local_implementation_approve_recorded(
    root: Path, work_item_id: "str | None", pre_state: dict, bound: BoundContract,
) -> tuple[bool, str]:
    """Row 16's ``AWAITING_MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW``
    postcondition (a local ``APPROVE``): the fresh ledger records
    ``LOCAL_MODEL_IMPLEMENTATION_REVIEW`` against the current manifest's
    ``bundle_id`` and ``review_content_id``, no manual stage yet, and the
    feedback on file is that role's ``APPROVE`` bound to the manifest's
    ``bundle_id``. There is deliberately no clause on the feedback's own
    content-id line: ``review-implementation.md`` A5 requires the value
    "as its own labelled line" without naming the label, and the ledger
    clause already binds the content."""
    post_work_item, detail = _fresh_work_item(root, work_item_id)
    if post_work_item is None:
        return False, detail
    ledger = evidence.read_implementation_review_ledger(post_work_item)
    if ledger.malformed is not None:
        return False, f"implementation_review_stages is malformed: {ledger.malformed}"
    manifest = _implementation_manifest(root, work_item_id)
    if not manifest["_exists"]:
        return False, "the implementation bundle MANIFEST.md is missing or unreadable"
    manifest_bundle_id = manifest["bundle_id"]
    manifest_content_id = manifest["review_content_id"]
    if ledger.local is None:
        return False, f"the ledger records no {evidence.LOCAL_IMPLEMENTATION_ROLE} stage"
    if not manifest_bundle_id or ledger.local["bundle_id"] != manifest_bundle_id:
        return False, (
            f"ledger {evidence.LOCAL_IMPLEMENTATION_ROLE} bundle_id {ledger.local['bundle_id']!r} != "
            f"manifest bundle_id {manifest_bundle_id!r}"
        )
    if not manifest_content_id or ledger.review_content_id != manifest_content_id:
        return False, (
            f"ledger review_content_id {ledger.review_content_id!r} != manifest review_content_id "
            f"{manifest_content_id!r}"
        )
    if ledger.manual is not None:
        return False, f"the ledger already records {evidence.MANUAL_IMPLEMENTATION_ROLE}"
    _feedback, failure = _feedback_verdict_failure(
        root, work_item_id, bound, role=evidence.LOCAL_IMPLEMENTATION_ROLE, status="APPROVE",
        bundle_id=manifest_bundle_id, bundle_source="manifest bundle_id",
    )
    if failure is not None:
        return False, failure
    return True, (
        f"{evidence.LOCAL_IMPLEMENTATION_ROLE} APPROVE recorded for bundle {manifest_bundle_id} and "
        f"review_content_id {manifest_content_id}"
    )


def _postcondition_local_implementation_revise_recorded(
    root: Path, work_item_id: "str | None", pre_state: dict, bound: BoundContract,
) -> tuple[bool, str]:
    """Row 16's ``APPLYING_REVIEW_FEEDBACK`` postcondition (a local
    ``REVISE``): the feedback on file is role exactly
    ``LOCAL_MODEL_IMPLEMENTATION_REVIEW``, ``Status: REVISE``, bound to the
    bundle the job started from (a non-null
    ``pre_state["bundle_manifest_bundle_id"]``), for this work item."""
    feedback, failure = _feedback_verdict_failure(
        root, work_item_id, bound, role=evidence.LOCAL_IMPLEMENTATION_ROLE, status="REVISE",
        bundle_id=pre_state.get("bundle_manifest_bundle_id"),
        bundle_source="the pre-state manifest bundle_id",
    )
    if failure is not None:
        return False, failure
    if feedback.get("work_item") != work_item_id:
        return False, f"feedback Work item {feedback.get('work_item')!r} != {work_item_id!r}"
    return True, f"{evidence.LOCAL_IMPLEMENTATION_ROLE} REVISE on file for bundle {feedback['reviewed_bundle_id']}"


def _postcondition_manual_implementation_approve_recorded(
    root: Path, work_item_id: "str | None", pre_state: dict, bound: BoundContract,
) -> tuple[bool, str]:
    """Row 17's ``AWAITING_EXTERNAL_IMPLEMENTATION_REVIEW`` postcondition
    (a manual ``APPROVE``): the fresh ledger records both stages against
    the manifest's ``review_content_id``, and the manual stage's
    ``bundle_id`` equals the feedback's ``Reviewed bundle ID`` -- recorded
    verbatim by contract (``record-manual-implementation-review.md`` step
    7), even when it differs from the current bundle."""
    post_work_item, detail = _fresh_work_item(root, work_item_id)
    if post_work_item is None:
        return False, detail
    ledger = evidence.read_implementation_review_ledger(post_work_item)
    if ledger.malformed is not None:
        return False, f"implementation_review_stages is malformed: {ledger.malformed}"
    if ledger.local is None or ledger.manual is None:
        missing = [
            role for role, stage in (
                (evidence.LOCAL_IMPLEMENTATION_ROLE, ledger.local),
                (evidence.MANUAL_IMPLEMENTATION_ROLE, ledger.manual),
            ) if stage is None
        ]
        return False, f"the ledger does not record {' or '.join(missing)}"
    manifest = _implementation_manifest(root, work_item_id)
    if not manifest["_exists"]:
        return False, "the implementation bundle MANIFEST.md is missing or unreadable"
    manifest_content_id = manifest["review_content_id"]
    if not manifest_content_id or ledger.review_content_id != manifest_content_id:
        return False, (
            f"ledger review_content_id {ledger.review_content_id!r} != manifest review_content_id "
            f"{manifest_content_id!r}"
        )
    feedback = evidence.read_feedback_fields(root, evidence.resolve_feedback_dir(root, work_item_id, bound))
    if feedback is None:
        return False, "no REVIEW_FEEDBACK.md is on file to bind the manual stage to"
    reviewed_bundle_id = feedback.get("reviewed_bundle_id")
    if not reviewed_bundle_id or ledger.manual["bundle_id"] != reviewed_bundle_id:
        return False, (
            f"ledger {evidence.MANUAL_IMPLEMENTATION_ROLE} bundle_id {ledger.manual['bundle_id']!r} != "
            f"feedback Reviewed bundle ID {reviewed_bundle_id!r}"
        )
    return True, (
        f"both implementation-review stages APPROVE recorded for review_content_id {manifest_content_id}"
    )


def _postcondition_manual_implementation_revise_recorded(
    root: Path, work_item_id: "str | None", pre_state: dict, bound: BoundContract,
) -> tuple[bool, str]:
    """Row 17's ``APPLYING_REVIEW_FEEDBACK`` postcondition (a manual
    ``REVISE``): the feedback on file is role exactly
    ``MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW`` with ``Status: REVISE``, and
    the ledger's manual stage is still unrecorded -- the ``REVISE`` branch
    writes no ledger entry. A malformed ledger is "not satisfied"."""
    feedback = evidence.read_feedback_fields(root, evidence.resolve_feedback_dir(root, work_item_id, bound))
    if feedback is None:
        return False, "no REVIEW_FEEDBACK.md is on file"
    if feedback.get("reviewer_role") != evidence.MANUAL_IMPLEMENTATION_ROLE:
        return False, (
            f"feedback Reviewer role {feedback.get('reviewer_role')!r} != "
            f"{evidence.MANUAL_IMPLEMENTATION_ROLE!r}"
        )
    if feedback.get("status") != "REVISE":
        return False, f"feedback Status {feedback.get('status')!r} != 'REVISE'"
    post_work_item, detail = _fresh_work_item(root, work_item_id)
    if post_work_item is None:
        return False, detail
    ledger = evidence.read_implementation_review_ledger(post_work_item)
    if ledger.malformed is not None:
        return False, f"implementation_review_stages is malformed: {ledger.malformed}"
    if ledger.manual is not None:
        return False, f"the ledger records {evidence.MANUAL_IMPLEMENTATION_ROLE}, which a REVISE never writes"
    return True, f"{evidence.MANUAL_IMPLEMENTATION_ROLE} REVISE on file; the manual stage is unrecorded"


#: The `milestone-implement.md` step 1f calls that follow `complete_checkpoint`
#: inside its own declared span (property 5's `trailing_calls` allowlist).
_STEP_1F_TRAILING_CALLS: tuple[tuple[str, str], ...] = (
    ("committed_checkpoint_status",
     "a read: once the guard is released, step 1f verifies the completion is committed before "
     "releasing the claim; it writes nothing"),
    ("release_checkpoint",
     "the checkpoint claim-record release under .ai-review/runtime, made only after the "
     "completion is durable; it never writes WORKFLOW_STATE.json"),
)


def _milestone_implement_rows(version: str, review_phase: str) -> tuple[ExpectedOutcome, ...]:
    """Rows 12/13 and 14/15 for one governing version: ``/milestone-implement``
    from ``IMPLEMENTING`` (one checkpoint per invocation, or -- when every
    checkpoint is already ``COMPLETE`` -- steps 2 and 4) and from
    ``SELF_REVIEWING_IMPLEMENTATION`` (step 4), where ``review_phase`` is
    ``bundle_generation_target_phase("implementation", version)``."""
    return (
        ExpectedOutcome(
            from_phase="IMPLEMENTING", governing_version=version, action="/milestone-implement",
            to_any_of=frozenset({"IMPLEMENTING", _SELF_REVIEWING_IMPLEMENTATION, review_phase}),
            predicate=_predicate_checkpoint_completed_durably,
            predicate_inputs=frozenset({"checkpoints", "target_head"}),
            predicate_detail=_checkpoint_completion_failure,
            writer_calls=(
                WriterCall("complete_checkpoint", "milestone-implement.md", "milestone-implement.md:183",
                           WRITER_KIND_COMPLETION, branch=BranchSpec(kind="step", label="1f"),
                           trailing_calls=_STEP_1F_TRAILING_CALLS),
            ),
            postconditions=(
                (frozenset({_SELF_REVIEWING_IMPLEMENTATION}), _postcondition_self_review_entered_durably),
                (frozenset({review_phase}), _postcondition_implementation_bundle_coherent),
            ),
        ),
        ExpectedOutcome(
            from_phase=_SELF_REVIEWING_IMPLEMENTATION, governing_version=version,
            action="/milestone-implement",
            to_any_of=frozenset({review_phase}),
            predicate=None, predicate_inputs=frozenset(),
            writer_calls=(
                WriterCall("record_bundle_generation", "milestone-implement.md",
                           "milestone-implement.md:309", WRITER_KIND_COMPLETION,
                           branch=BranchSpec(kind="step", label="4")),
            ),
            postconditions=((frozenset({review_phase}), _postcondition_implementation_bundle_coherent),),
        ),
    )


#: The eighteen rows, transcribed verbatim from the plan's own table (CP6B,
#: "An `ExpectedOutcome` is data, not prose"; row 7 added by revision 63's
#: B2, the `NoWorkItemYet` bootstrap; the four `"2.2"` plan-review rows
#: added by the `workflow-controller-protocol-2-2-compatibility` milestone's
#: CP1 -- each byte-identical to its `"2.1"` counterpart except for
#: `governing_version`, since `docs/ai-workflow/MILESTONE_WORKFLOW.md`'s own
#: two-stage plan-review protocol does not branch on `"2.1"` vs. `"2.2"` at
#: all; rows 12-18, the implementation stage, added by
#: `workflow-controller-automatic-lifecycle-orchestration`'s CP2 -- no `"1"`
#: row, since the `"1"` branch of `/milestone-implement` writes no state, so
#: a job could not be verified).
EXPECTED_OUTCOMES: tuple[ExpectedOutcome, ...] = (
    ExpectedOutcome(
        from_phase="PLANNING", governing_version="2.1", action="/milestone-plan",
        to_any_of=frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}),
        predicate=None, predicate_inputs=frozenset(),
        writer_calls=(
            WriterCall("publish_plan_revision", "milestone-plan.md", "milestone-plan.md:202",
                       WRITER_KIND_COMPLETION),
        ),
        postconditions=((frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}), _postcondition_plan_bundle_coherent),),
    ),
    ExpectedOutcome(
        from_phase="PLANNING", governing_version="2.2", action="/milestone-plan",
        to_any_of=frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}),
        predicate=None, predicate_inputs=frozenset(),
        writer_calls=(
            WriterCall("publish_plan_revision", "milestone-plan.md", "milestone-plan.md:202",
                       WRITER_KIND_COMPLETION),
        ),
        postconditions=((frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}), _postcondition_plan_bundle_coherent),),
    ),
    ExpectedOutcome(
        from_phase="PLANNING", governing_version="1", action="/milestone-plan",
        to_any_of=frozenset({"AWAITING_EXTERNAL_PLAN_REVIEW"}),
        predicate=None, predicate_inputs=frozenset(),
        writer_calls=(
            WriterCall("publish_plan_revision", "milestone-plan.md", "milestone-plan.md:202",
                       WRITER_KIND_COMPLETION),
        ),
        postconditions=((frozenset({"AWAITING_EXTERNAL_PLAN_REVIEW"}), _postcondition_plan_bundle_coherent),),
    ),
    ExpectedOutcome(
        from_phase="AWAITING_LOCAL_PLAN_REVIEW", governing_version="2.1", action="/review-plan",
        to_any_of=frozenset({
            "AWAITING_MANUAL_EXTERNAL_PLAN_REVIEW", "REVISING_PLAN", "AWAITING_LOCAL_PLAN_REVIEW",
        }),
        predicate=_predicate_row3_block_feedback_current,
        predicate_inputs=frozenset({"bundle_manifest_bundle_id"}),
        writer_calls=(
            WriterCall("record_local_plan_review", "review-plan.md", "review-plan.md:107",
                       WRITER_KIND_COMPLETION, branch=BranchSpec(kind="bullet", label="BLOCK")),
        ),
    ),
    ExpectedOutcome(
        from_phase="AWAITING_LOCAL_PLAN_REVIEW", governing_version="2.2", action="/review-plan",
        to_any_of=frozenset({
            "AWAITING_MANUAL_EXTERNAL_PLAN_REVIEW", "REVISING_PLAN", "AWAITING_LOCAL_PLAN_REVIEW",
        }),
        predicate=_predicate_row3_block_feedback_current,
        predicate_inputs=frozenset({"bundle_manifest_bundle_id"}),
        writer_calls=(
            WriterCall("record_local_plan_review", "review-plan.md", "review-plan.md:107",
                       WRITER_KIND_COMPLETION, branch=BranchSpec(kind="bullet", label="BLOCK")),
        ),
    ),
    ExpectedOutcome(
        from_phase="AWAITING_MANUAL_EXTERNAL_PLAN_REVIEW", governing_version="2.1",
        action="/record-manual-plan-review",
        to_any_of=frozenset({"AWAITING_PLAN_APPROVAL", "REVISING_PLAN"}),
        predicate=None, predicate_inputs=frozenset(),
        writer_calls=(
            WriterCall("record_manual_plan_review", "record-manual-plan-review.md",
                       "record-manual-plan-review.md:96", WRITER_KIND_COMPLETION),
        ),
    ),
    ExpectedOutcome(
        from_phase="AWAITING_MANUAL_EXTERNAL_PLAN_REVIEW", governing_version="2.2",
        action="/record-manual-plan-review",
        to_any_of=frozenset({"AWAITING_PLAN_APPROVAL", "REVISING_PLAN"}),
        predicate=None, predicate_inputs=frozenset(),
        writer_calls=(
            WriterCall("record_manual_plan_review", "record-manual-plan-review.md",
                       "record-manual-plan-review.md:96", WRITER_KIND_COMPLETION),
        ),
    ),
    ExpectedOutcome(
        from_phase="AWAITING_EXTERNAL_PLAN_REVIEW", governing_version="1", action="/apply-plan-review",
        to_any_of=frozenset({"AWAITING_EXTERNAL_PLAN_REVIEW"}),
        predicate=_predicate_row5_bundle_regenerated,
        predicate_inputs=frozenset({"bundle_generated_digest"}),
        writer_calls=(
            WriterCall("prepare-ai-review.sh", "apply-plan-review.md", "apply-plan-review.md:125",
                       WRITER_KIND_COMPLETION, branch=BranchSpec(kind="step", label="5"),
                       match_text="prepare-ai-review.sh"),
        ),
        postconditions=((frozenset({"AWAITING_EXTERNAL_PLAN_REVIEW"}), _postcondition_plan_bundle_coherent),),
    ),
    ExpectedOutcome(
        from_phase="REVISING_PLAN", governing_version="2.1", action="/apply-plan-review",
        to_any_of=frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}),
        predicate=None, predicate_inputs=frozenset(),
        writer_calls=(
            WriterCall("transition_to_awaiting_local_plan_review", "apply-plan-review.md",
                       "apply-plan-review.md:145", WRITER_KIND_COMPLETION),
        ),
        postconditions=((frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}), _postcondition_plan_bundle_coherent),),
    ),
    ExpectedOutcome(
        from_phase="REVISING_PLAN", governing_version="2.2", action="/apply-plan-review",
        to_any_of=frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}),
        predicate=None, predicate_inputs=frozenset(),
        writer_calls=(
            WriterCall("transition_to_awaiting_local_plan_review", "apply-plan-review.md",
                       "apply-plan-review.md:145", WRITER_KIND_COMPLETION),
        ),
        postconditions=((frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}), _postcondition_plan_bundle_coherent),),
    ),
    ExpectedOutcome(
        from_phase=NO_PHASE, governing_version=None, action="/milestone-plan",
        to_any_of=frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}),
        predicate=_predicate_row7_new_work_item_created,
        predicate_inputs=frozenset({"pre_work_item_keys"}),
        writer_calls=(
            WriterCall("publish_plan_revision", "milestone-plan.md", "milestone-plan.md:208",
                       WRITER_KIND_COMPLETION),
        ),
        postconditions=((frozenset({"AWAITING_LOCAL_PLAN_REVIEW"}), _postcondition_plan_bundle_coherent),),
    ),
    # Rows 12 and 14 ("2.1"), 13 and 15 ("2.2").
    *_milestone_implement_rows("2.1", "AWAITING_EXTERNAL_IMPLEMENTATION_REVIEW"),
    *_milestone_implement_rows("2.2", "AWAITING_LOCAL_IMPLEMENTATION_REVIEW"),
    # Row 16: the "2.2" authoritative `/review-implementation` branch (A6).
    ExpectedOutcome(
        from_phase="AWAITING_LOCAL_IMPLEMENTATION_REVIEW", governing_version="2.2",
        action="/review-implementation",
        to_any_of=frozenset({
            "AWAITING_MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW", "APPLYING_REVIEW_FEEDBACK",
            "AWAITING_LOCAL_IMPLEMENTATION_REVIEW",
        }),
        predicate=_predicate_local_implementation_block_current,
        predicate_inputs=frozenset({"bundle_manifest_bundle_id"}),
        writer_calls=(
            WriterCall("record_local_implementation_review", "review-implementation.md",
                       "review-implementation.md:459", WRITER_KIND_COMPLETION,
                       branch=BranchSpec(kind="bullet", label="BLOCK")),
        ),
        postconditions=(
            (frozenset({"AWAITING_MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW"}),
             _postcondition_local_implementation_approve_recorded),
            (frozenset({"APPLYING_REVIEW_FEEDBACK"}), _postcondition_local_implementation_revise_recorded),
        ),
    ),
    # Row 17: manual-verdict ingestion (step 7).
    ExpectedOutcome(
        from_phase="AWAITING_MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW", governing_version="2.2",
        action="/record-manual-implementation-review",
        to_any_of=frozenset({"AWAITING_EXTERNAL_IMPLEMENTATION_REVIEW", "APPLYING_REVIEW_FEEDBACK"}),
        predicate=None, predicate_inputs=frozenset(),
        writer_calls=(
            WriterCall("record_manual_implementation_review", "record-manual-implementation-review.md",
                       "record-manual-implementation-review.md:108", WRITER_KIND_COMPLETION,
                       branch=BranchSpec(kind="step", label="7")),
        ),
        postconditions=(
            (frozenset({"AWAITING_EXTERNAL_IMPLEMENTATION_REVIEW"}),
             _postcondition_manual_implementation_approve_recorded),
            (frozenset({"APPLYING_REVIEW_FEEDBACK"}), _postcondition_manual_implementation_revise_recorded),
        ),
    ),
    # Row 18: the "2.2" post-fix regeneration (step 7).
    ExpectedOutcome(
        from_phase="APPLYING_REVIEW_FEEDBACK", governing_version="2.2",
        action="/apply-implementation-review",
        to_any_of=frozenset({"AWAITING_LOCAL_IMPLEMENTATION_REVIEW"}),
        predicate=None, predicate_inputs=frozenset(),
        writer_calls=(
            WriterCall("record_bundle_generation", "apply-implementation-review.md",
                       "apply-implementation-review.md:147", WRITER_KIND_COMPLETION,
                       branch=BranchSpec(kind="step", label="7")),
        ),
        postconditions=(
            (frozenset({"AWAITING_LOCAL_IMPLEMENTATION_REVIEW"}), _postcondition_implementation_bundle_regenerated),
        ),
    ),
)

_EXPECTED_OUTCOMES_BY_KEY: dict[tuple["str | Any", str | None, str], ExpectedOutcome] = {
    (eo.from_phase, eo.governing_version, eo.action): eo for eo in EXPECTED_OUTCOMES
}


#: `milestone-plan.md` step 6's `[2.1]` bind bullet in Workflow 2.6.0, the
#: sole writer of `AWAITING_LOCAL_PLAN_REVIEW` from `PLANNING`.
_BIND_FROM_MILESTONE_PLAN_2_6_0 = WriterCall(
    "bind_plan_review_bundle", "milestone-plan.md", "milestone-plan.md:445", WRITER_KIND_COMPLETION,
)

#: `apply-plan-review.md` step 7' in Workflow 2.6.0: the same bind, the sole
#: writer of `AWAITING_LOCAL_PLAN_REVIEW` from `REVISING_PLAN`
#: (`transition_to_awaiting_local_plan_review` is retired there).
_BIND_FROM_APPLY_PLAN_REVIEW_2_6_0 = WriterCall(
    "bind_plan_review_bundle", "apply-plan-review.md", "apply-plan-review.md:294", WRITER_KIND_COMPLETION,
)

#: The calls a `"1"` item's `publish_plan_revision` now precedes in Workflow
#: 2.6.0's `milestone-plan.md` (property 5's `trailing_calls` allowlist).
_STEP_6_BIND_TRAILING_CALLS: tuple[tuple[str, str], ...] = tuple(
    (function, "a [2.1] bullet a \"1\" item never reaches")
    for function in ("verify_plan_review_bundle", "state_transaction", "bind_plan_review_bundle")
)

#: Each release's writer declarations, where they differ from
#: :data:`EXPECTED_OUTCOMES` (the 2.5.1 table): exactly the rows property 5
#: flags against that release's command files.
_WRITER_CALLS_BY_RELEASE: Mapping[str, Mapping[tuple["str | Any", str | None, str], tuple[WriterCall, ...]]] = {
    "2.5.1": {},
    "2.6.0": {
        ("PLANNING", "2.1", "/milestone-plan"): (_BIND_FROM_MILESTONE_PLAN_2_6_0,),
        ("PLANNING", "2.2", "/milestone-plan"): (_BIND_FROM_MILESTONE_PLAN_2_6_0,),
        (NO_PHASE, None, "/milestone-plan"): (_BIND_FROM_MILESTONE_PLAN_2_6_0,),
        ("PLANNING", "1", "/milestone-plan"): (
            WriterCall("publish_plan_revision", "milestone-plan.md", "milestone-plan.md:372",
                       WRITER_KIND_COMPLETION, trailing_calls=_STEP_6_BIND_TRAILING_CALLS),
        ),
        ("REVISING_PLAN", "2.1", "/apply-plan-review"): (_BIND_FROM_APPLY_PLAN_REVIEW_2_6_0,),
        ("REVISING_PLAN", "2.2", "/apply-plan-review"): (_BIND_FROM_APPLY_PLAN_REVIEW_2_6_0,),
    },
}


def expected_outcomes_for(release: str) -> tuple[ExpectedOutcome, ...]:
    """:data:`EXPECTED_OUTCOMES` with ``release``'s own writer declarations
    substituted (`workflow-controller-workflow-2-6-integration` CP4,
    Design D): the table property 5 checks against that release's command
    files. Only ``writer_calls`` differ, and each substituted row keeps its
    branch, so the phases, predicates, postconditions and triples -- and
    so verification, which reads :data:`EXPECTED_OUTCOMES` -- are the same
    for every release. A release with no declarations is
    ``UnsupportedWorkflowVersionError``."""
    substitutions = _WRITER_CALLS_BY_RELEASE.get(release)
    if substitutions is None:
        raise UnsupportedWorkflowVersionError(
            f"the Controller declares no Workflow writers for release {release!r} "
            f"(declared releases: {sorted(_WRITER_CALLS_BY_RELEASE)})",
            evidence={"observed_workflow_version": release,
                      "declared_workflow_releases": sorted(_WRITER_CALLS_BY_RELEASE),
                      "reason": "no_writer_declarations"},
        )
    outcomes = []
    for eo in EXPECTED_OUTCOMES:
        writer_calls = substitutions.get((eo.from_phase, eo.governing_version, eo.action))
        if writer_calls is None:
            outcomes.append(eo)
            continue
        fields = {field.name: getattr(eo, field.name) for field in dataclasses.fields(eo)}
        fields["writer_calls"] = writer_calls
        outcomes.append(ExpectedOutcome(**fields))
    return tuple(outcomes)


def property_table_violations(
    outcomes: "tuple[ExpectedOutcome, ...] | list[ExpectedOutcome]" = EXPECTED_OUTCOMES,
) -> list[str]:
    """Properties 1, 3 (structural half) and 6 (documented, not
    mechanically checked -- see below) over ``outcomes`` (defaulting to
    :data:`EXPECTED_OUTCOMES`), no filesystem or process needed. Returns a
    list of violation descriptions; empty means the table is well-formed.
    ``outcomes`` is a parameter (rather than always reading the module
    global) so ``tests/test_job_validation.py`` can exercise the negative
    instantiation of every property below against a synthetic, deliberately
    broken row, per the plan's own "a property that cannot fail is not a
    property."

    - **Coverage** (property 1): no two rows share a
      ``(from_phase, governing_version, action)`` triple.
    - **Predicate presence and validity** (property 3, the structural
      half): a row whose ``to_any_of`` contains its own ``from_phase``
      must carry a predicate, and vice versa; every ``writer_calls`` entry
      on a predicate-bearing row must be ``WRITER_KIND_COMPLETION``. The
      converse direction exempts a row whose ``from_phase`` **is**
      :data:`~controller.decision.NO_PHASE` by name -- row 7, revision
      63's B2 -- since that row carries a predicate for an independent
      defence-in-depth reason its own docstring states, not because its
      ``to_any_of`` (which can never contain ``NO_PHASE``: it names real
      Workflow phases only) requires one. The exemption is keyed to
      ``from_phase is NO_PHASE``, never to "fails the containment test",
      so a synthetic non-``NO_PHASE`` row in the same shape still fails
      this property. **Property 3 also states a total, fail-closed
      derivation** (revision 65/66, step 8's own repair): every
      ``WriterCall`` on one row must declare the identical ``branch`` --
      a row whose entries disagree fails here, naming the row and every
      distinct value found, and so does a row that declares **no**
      ``writer_calls`` at all, which is the other shape that leaves
      :func:`_row_branch` without a single value to return
      (:func:`_row_branch` is what step 8's ``_verify_transition`` calls
      at runtime to read this same, already total, value back, and it
      raises for both shapes alike -- so both must be reported as data
      here rather than one of them reaching execution unvalidated).
    - **Postcondition shape** (`workflow-controller-worker-execution-
      hardening` CP3, made per-phase by `workflow-controller-automatic-
      lifecycle-orchestration` CP2): every ``postconditions`` entry pairs
      a non-empty phase set with a callable; each phase set is a subset of
      ``to_any_of``; the phase sets are pairwise disjoint; a row may
      declare none. A postcondition is not subject to the predicate's
      "iff self-loop" rule.
    - **``trailing_calls`` shape** (CP2): each entry is a
      ``(function identifier, non-empty justification)`` pair naming a
      function other than the declared call, at most once. Property 5
      checks the rest (that each one really occurs after the call).
    - **Completion** (property 6): asserted narratively against the
      plan's own per-row analysis and exercised by
      ``tests/test_job_validation.py``'s reachability cases (calling
      ``evidence.decide`` from each row's own ``from_phase``/
      ``governing_version``) rather than by a second, independent
      mechanical check here -- "produced when the action completes" vs.
      "producible by the action's writers" is not a distinction this
      table's own data can decide without executing the real command.
    """
    violations: list[str] = []
    seen: set[tuple[str, str | None, str]] = set()
    for eo in outcomes:
        key = (eo.from_phase, eo.governing_version, eo.action)
        if key in seen:
            violations.append(f"duplicate ExpectedOutcome triple {key!r}")
        seen.add(key)

        own_phase_reachable = eo.from_phase in eo.to_any_of
        if own_phase_reachable and eo.predicate is None:
            violations.append(
                f"{key!r}: to_any_of contains its own from_phase but declares no predicate"
            )
        if not own_phase_reachable:
            # `O4` (MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW round 2): the
            # `NO_PHASE` exemption documented above is scoped to exactly
            # one check -- "`to_any_of` never contains `from_phase`", which
            # can never hold for row 7 by construction (`NO_PHASE` names no
            # real Workflow phase) -- not to "`predicate_inputs` declared
            # with no predicate", an independent malformation this table
            # would still want caught on a `NO_PHASE` row. Only the first
            # check is gated on `eo.from_phase is not NO_PHASE`; the second
            # is gated on `eo.predicate is None` instead (the condition its
            # own message names), which is what lets row 7's real
            # `predicate`+`predicate_inputs` pair -- a legitimate
            # defence-in-depth predicate, not an error -- stay clean under
            # the now-narrower `NO_PHASE` exemption.
            if eo.predicate is not None and eo.from_phase is not NO_PHASE:
                violations.append(
                    f"{key!r}: predicate declared but to_any_of never contains from_phase"
                )
            if eo.predicate is None and eo.predicate_inputs:
                violations.append(f"{key!r}: predicate_inputs declared with no predicate")
        if eo.predicate is None and eo.predicate_detail is not None:
            violations.append(f"{key!r}: predicate_detail declared with no predicate")

        if eo.predicate is not None:
            for wc in eo.writer_calls:
                if wc.kind != WRITER_KIND_COMPLETION:
                    violations.append(
                        f"{key!r}: predicate-bearing row carries a non-COMPLETION "
                        f"writer_call {wc.function!r} (kind={wc.kind!r})"
                    )

        row_branches = {wc.branch for wc in eo.writer_calls}
        if not eo.writer_calls:
            # The *other* shape that makes `_row_branch` non-total (and so
            # the other way a row reaches `_verify_transition`/
            # `_row2_verified` and raises `AssertionError` at execution
            # time instead of being reported as data here): zero declared
            # writer calls, which derives an empty branch set rather than
            # a disagreeing one. Property 3's derivation is only "total
            # and fail-closed" if this row fails validation too -- and
            # property 5 says nothing about it either, since its own
            # per-call loop simply does not run.
            violations.append(f"{key!r}: declares no writer_calls at all")
        elif len(row_branches) > 1:
            violations.append(
                f"{key!r}: writer_calls disagree on branch: {sorted(row_branches, key=repr)!r}"
            )

        violations.extend(_postconditions_violations(key, eo))
        for wc in eo.writer_calls:
            violations.extend(_trailing_calls_shape_violations(key, wc))
    return violations


_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _postconditions_violations(key: tuple, eo: ExpectedOutcome) -> list[str]:
    """The per-phase postcondition shape (CP2): every entry is a
    ``(non-empty phase set, callable)`` pair, each phase set is a subset of
    ``to_any_of``, and the phase sets are pairwise disjoint -- so at most
    one postcondition ever applies to an observed phase. A row may declare
    none."""
    violations: list[str] = []
    claimed: set[str] = set()
    for index, entry in enumerate(eo.postconditions):
        if not (isinstance(entry, tuple) and len(entry) == 2 and isinstance(entry[0], frozenset)):
            violations.append(
                f"{key!r}: postconditions entry {index} is not a (frozenset of phases, "
                f"postcondition) pair: {entry!r}"
            )
            continue
        phases, postcondition = entry
        if not phases:
            violations.append(f"{key!r}: postconditions entry {index} declares an empty phase set")
        if not callable(postcondition):
            violations.append(
                f"{key!r}: postconditions entry {index} ({sorted(phases)!r}) declares no callable "
                f"postcondition: {postcondition!r}"
            )
        stray_phases = phases - eo.to_any_of
        if stray_phases:
            violations.append(
                f"{key!r}: postconditions phases {sorted(stray_phases)!r} are not members of to_any_of"
            )
        overlap = phases & claimed
        if overlap:
            violations.append(
                f"{key!r}: postconditions phase sets overlap on {sorted(overlap)!r}"
            )
        claimed |= phases
    return violations


def _trailing_calls_shape_violations(key: tuple, wc: WriterCall) -> list[str]:
    """``trailing_calls`` misuse visible without reading the frozen text:
    every entry is a ``(function identifier, non-empty justification)``
    pair, names a function other than the declared call itself, and
    appears once. Whether each named function actually occurs after the
    declared call is property 5's check."""
    violations: list[str] = []
    seen: set[str] = set()
    for entry in wc.trailing_calls:
        if not (isinstance(entry, tuple) and len(entry) == 2):
            violations.append(
                f"{key!r} ({wc.function!r}): trailing_calls entry {entry!r} is not a "
                f"(function, justification) pair"
            )
            continue
        function, justification = entry
        if not isinstance(function, str) or not _IDENTIFIER_RE.fullmatch(function):
            violations.append(
                f"{key!r} ({wc.function!r}): trailing_calls entry names {function!r}, which is "
                f"not a function identifier"
            )
            continue
        if not isinstance(justification, str) or not justification.strip():
            violations.append(
                f"{key!r} ({wc.function!r}): trailing_calls entry {function!r} carries no justification"
            )
        if function == wc.function:
            violations.append(
                f"{key!r} ({wc.function!r}): trailing_calls names the declared call itself, "
                f"which property 5 already admits"
            )
        if function in seen:
            violations.append(f"{key!r} ({wc.function!r}): trailing_calls names {function!r} twice")
        seen.add(function)
    return violations


def property_record_completeness_violations(
    outcomes: "tuple[ExpectedOutcome, ...] | list[ExpectedOutcome]" = EXPECTED_OUTCOMES,
    pre_state_fields: frozenset[str] = PRE_STATE_FIELDS,
) -> list[str]:
    """Property 4: every ``predicate_inputs`` member, over every row, is a
    member of ``pre_state_fields`` (defaulting to :data:`PRE_STATE_FIELDS`)
    -- a field declared as a predicate input that the pre-state capture
    never gathers would make the predicate unevaluable at `resume` (CP7),
    where the capturing process is long gone and the record is the entire
    input. The companion half of this property -- a captured record's own
    key set equals :data:`PRE_STATE_FIELDS` exactly -- is asserted
    directly against a real ``execute_step`` capture in
    ``tests/test_job.py``'s ``test_planned_flush_carries_and_omits_the_
    right_fields`` (CP6) and restated in ``tests/test_job_validation.py``
    (CP6B's own ownership of the property statement)."""
    union_inputs: set[str] = set()
    for eo in outcomes:
        union_inputs |= eo.predicate_inputs
    missing = union_inputs - pre_state_fields
    return [f"predicate_input {field!r} is not a member of PRE_STATE_FIELDS" for field in sorted(missing)]


def _branch_span(lines: list[str], branch: BranchSpec | None) -> tuple[int, int] | None:
    """Locate ``branch``'s own span in ``lines`` as a half-open
    ``(start, end)`` line-index pair (0-indexed, ``end`` exclusive), or
    ``None`` if its own opening marker cannot be found. ``branch=None``
    is the whole file, end-to-end."""
    if branch is None:
        return (0, len(lines))

    top_level_step = re.compile(r"^\d+[.\']\s")
    if branch.kind == "bullet":
        marker = re.compile(rf"^-\s+`?{re.escape(branch.label)}`?:")
        bullet_sibling = re.compile(r"^-\s+`?[A-Za-z_]+`?:")
    elif branch.kind == "step":
        marker = re.compile(rf"^{re.escape(branch.label)}\.\s")
    else:
        raise AssertionError(f"unknown BranchSpec.kind {branch.kind!r}")

    start = None
    for i, raw in enumerate(lines):
        probe = raw.strip() if branch.kind == "bullet" else raw
        if marker.match(probe):
            start = i
            break
    if start is None:
        return None

    end = len(lines)
    for j in range(start + 1, len(lines)):
        raw = lines[j]
        if branch.kind == "bullet" and bullet_sibling.match(raw.strip()):
            end = j
            break
        if top_level_step.match(raw):
            end = j
            break
    return (start, end)


_FURTHER_WRITE_RE = re.compile(r"workflow_state\.([A-Za-z_][A-Za-z0-9_]*)\(")


def property_declaration_against_artifact_violations(
    repo_root: Path,
    outcomes: "tuple[ExpectedOutcome, ...] | list[ExpectedOutcome]" = EXPECTED_OUTCOMES,
) -> list[str]:
    """Property 5: for every ``outcomes`` row's every ``WriterCall``, the
    declared branch is locatable in the frozen ``.claude/commands/
    <file>.md``, the declared call is found within that branch's own
    span, and no *different* durable write (``workflow_state.<writer>(``,
    other than a repeated call to the same declared function, or a
    function the call's own ``trailing_calls`` allowlist names) occurs
    later in plain file order within that same span. Every
    ``trailing_calls`` entry must itself occur there, after the declared
    call, or it is reported as a stale entry (CP2). ``repo_root`` is the
    Controller's own checkout (this repository is itself a frozen
    Workflow installation -- 2.5.1 since revision 64's baseline update --
    and its seventeen command files are the same external artifact a
    target managed repository carries; see
    ``tests/fixtures.copy_real_commands_dir``'s own docstring)."""
    violations: list[str] = []
    for eo in outcomes:
        key = (eo.from_phase, eo.governing_version, eo.action)
        for wc in eo.writer_calls:
            path = repo_root / ".claude" / "commands" / wc.file
            try:
                text = path.read_text()
            except OSError as exc:
                violations.append(f"{key!r} ({wc.function!r}): {wc.file} could not be read: {exc}")
                continue
            lines = text.splitlines()
            span = _branch_span(lines, wc.branch)
            if span is None:
                violations.append(
                    f"{key!r} ({wc.function!r}): declared branch {wc.branch!r} not found in {wc.file}"
                )
                continue
            start, end = span
            located = None
            for i in range(start, end):
                if wc.match() in lines[i]:
                    located = i
                    break
            if located is None:
                violations.append(
                    f"{key!r} ({wc.function!r}): no call found in {wc.file}'s declared branch "
                    f"(lines {start + 1}-{end})"
                )
                continue
            allowed = {
                entry[0] for entry in wc.trailing_calls
                if isinstance(entry, tuple) and len(entry) == 2 and isinstance(entry[0], str)
            }
            trailing_seen: set[str] = set()
            for i in range(located + 1, end):
                for m in _FURTHER_WRITE_RE.finditer(lines[i]):
                    name = m.group(1)
                    if name == wc.function:
                        continue
                    if name in allowed:
                        trailing_seen.add(name)
                        continue
                    violations.append(
                        f"{key!r} ({wc.function!r}): a further durable write to "
                        f"{name!r} occurs after it at {wc.file}:{i + 1}, within the "
                        f"same declared branch"
                    )
            for name in sorted(allowed - trailing_seen):
                violations.append(
                    f"{key!r} ({wc.function!r}): trailing_calls names {name!r}, which does not "
                    f"occur after the declared call in {wc.file}'s declared branch (lines "
                    f"{located + 1}-{end}) -- a stale allowlist entry"
                )
    return violations


# ---------------------------------------------------------------------------
# expected_transition (step 4's LAUNCHED-only addition).
# ---------------------------------------------------------------------------


def _expected_outcome_for(phase: Any, governing_workflow_version: str | None, decision: Decision) -> ExpectedOutcome:
    """The single :data:`EXPECTED_OUTCOMES` row an automatic ``decision``
    about to be launched corresponds to. The combined CP4/CP4B decision
    engine can only ever produce an automatic ``Decision`` for one of
    these eighteen triples (row 7's own `from_phase` is
    :data:`~controller.decision.NO_PHASE`, the `NoWorkItemYet` bootstrap),
    so a miss here is an invariant violation, never an ordinary
    control-flow path (the same shape as ``cli._reexec``'s own
    ``AssertionError`` after ``os.execve``). Takes ``phase``/
    ``governing_workflow_version`` explicitly, rather than a ``work_item``
    object, because a `NoWorkItemYet` target has no ``WorkItemView`` to
    read either off of."""
    command_token = decision.action.command.split()[0]
    key = (phase, governing_workflow_version, command_token)
    outcome = _EXPECTED_OUTCOMES_BY_KEY.get(key)
    if outcome is None:
        raise AssertionError(
            f"decide() produced an automatic action with no known expected transition: "
            f"phase={phase!r} governing_workflow_version="
            f"{governing_workflow_version!r} command={decision.action.command!r}"
        )
    return outcome


def _expected_transition(phase: Any, governing_workflow_version: str | None, decision: Decision) -> dict:
    """``{"from": <phase>, "to_any_of": [...]}`` for the automatic
    ``decision`` about to be launched (step 4's own ``LAUNCHED``-only
    addition). ``from`` is written through :func:`~controller.decision.
    phase_to_wire`, the single declared writer every "no phase" site uses,
    so row 7's record reads ``{"from": "__NO_PHASE__", ...}`` on disk
    rather than failing to serialise the in-memory sentinel at all."""
    outcome = _expected_outcome_for(phase, governing_workflow_version, decision)
    return {"from": phase_to_wire(phase), "to_any_of": sorted(outcome.to_any_of)}


# ---------------------------------------------------------------------------
# CP6B -- steps 7-9: fresh post-state re-read and verification.
# ---------------------------------------------------------------------------


def _observe_post_phase(managed_repo: Any, work_item_id: str | None, pre_state: dict) -> "str | Any":
    """A fresh post-state phase read, live from disk -- shared by
    `execute_step`'s own step 7 (CP6B) and CP7's own `resume` (through
    `_reconcile_launched`/`_reconcile_completed`), which need the identical
    bootstrap-aware read for the identical reason (CP6B's own scope note on
    step 7's "fresh `managed_repo.inspect`", carried over rather than
    duplicated a second time -- a duplicate copy is exactly what let CP7's
    own resume path drift from this rule until revision 64's B1 named it: a
    row-7 (`NoWorkItemYet`) record has no `WorkItemView` to re-select by
    id -- `work_item_id` is `None` for it -- so its own post-read is a
    direct key-set comparison against `pre_state["pre_work_item_keys"]`,
    never a second `select_work_item(work_item_id=None)` call: that call's
    own "more than one candidate" branch is `AmbiguousWorkItemError`
    (CP3), which would crash the caller on exactly the two-or-more-key case
    this checkpoint's own declared row-7 cases require to fail *closed*
    instead (`observed_phase_after=NO_PHASE`, never a member of any row's
    `to_any_of`, so verification fails with the ordinary
    `phase_not_in_to_any_of` reason). Row 7's own predicate
    (`_predicate_row7_new_work_item_created`) performs the identical
    key-set comparison independently, at verification time -- the two
    checks are deliberately redundant (defence in depth), not merged."""
    post_snapshot = target_state.read(managed_repo)
    if work_item_id is None:
        new_work_item_keys = frozenset(post_snapshot.work_items) - frozenset(
            pre_state.get("pre_work_item_keys") or ()
        )
        if len(new_work_item_keys) == 1:
            return post_snapshot.work_items[next(iter(new_work_item_keys))].phase
        return NO_PHASE
    post_work_item = target_state.select_work_item(post_snapshot, work_item_id=work_item_id)
    return post_work_item.phase


#: The first clause of step 8's rule (CP6B, "The verification rule, stated
#: in full and in one form"), **stated positively** -- total by
#: construction: an unrecognised `worker_outcome` fails it wherever it
#: appears, so a fifth outcome a later generation adds is non-verifying by
#: default rather than admitted by a negative guard's own hole.
_VERIFYING_WORKER_OUTCOMES = frozenset({"SUCCESS", "INTERRUPTED"})

#: Landing at a phase that is a legal *effect* of an action but never a
#: *completion* of it -- checked before step 8's own "otherwise" clause,
#: which it takes precedence over. Empty after revision 10's narrowing
#: (plan section "CP6B -- Job execution, part 2": "no Generation 1 action
#: can produce it"), and still empty now that rows 12-18 automate the
#: implementation stage (`workflow-controller-automatic-lifecycle-
#: orchestration` CP2): every "worker stopped early" case either leaves the
#: phase unchanged (`FAILED` on execute; `INTERRUPTED` on a `LAUNCHED`
#: resume when `HEAD` is also unchanged) or moves `HEAD`/state without
#: verifying (`FAILED`/`UnreconcilableJobError`), exactly as at the plan
#: stage -- row 18's `/apply-implementation-review` never lists
#: `APPLYING_REVIEW_FEEDBACK` in its `to_any_of`. Kept as a per-row
#: mapping, not deleted, because a record written by a *future* generation
#: that does drive such a landing must still be classifiable by `resume`
#: (CP7)'s own closed status table.
_INCOMPLETE_EFFECT_PHASES: dict[tuple[str, str | None, str], frozenset[str]] = {}


# ---------------------------------------------------------------------------
# `workflow-controller-workflow-2-6-integration` CP3 -- the installed-release
# re-check, before every decision and before every verification (I3).
# ---------------------------------------------------------------------------

#: :func:`_row_clauses_failure`'s two Workflow reasons. Whenever
#: verification runs, at launch or at `resume`, each records a terminal
#: `FAILED` job carrying ``workflow_error``, and leaves no pending job.
WORKFLOW_RELEASE_CHANGED_REASON = "workflow_release_changed"
WORKFLOW_QUERY_FAILED_REASON = "workflow_query_failed"
WORKFLOW_ERROR_REASONS: frozenset[str] = frozenset({WORKFLOW_RELEASE_CHANGED_REASON, WORKFLOW_QUERY_FAILED_REASON})


def _installed_release(root: Path) -> tuple[str | None, dict | None]:
    """``(installed, None)``: the release the target's installation manifest
    declares right now (``managed_repo.installed_workflow_version``, a plain
    file read). ``(None, manifest_error)`` when it cannot be established:
    the manifest is missing or unreadable, and ``manifest_error`` is the
    parser error's ``{"code", "message"}``."""
    try:
        return installed_workflow_version(root), None
    except (UnmanagedRepositoryError, MalformedInstallationManifestError) as exc:
        return None, {"code": exc.code, "message": exc.message}


def _workflow_error(exc: WorkflowReleaseChangedError | WorkflowQueryError) -> dict:
    """``workflow_error``: the error's ``code``, ``message`` and full
    ``evidence``, as a job record carries it."""
    return {"code": exc.code, "message": exc.message, "evidence": exc.evidence}


def _verification_contract(root: Path, recorded: Any) -> BoundContract:
    """The contract a job verifies under: the release its record carries
    (``target_workflow_version``, written at launch from the admitted
    ``ManagedRepository``), bound once -- provided the target still runs
    that release. :class:`~controller.errors.WorkflowReleaseChangedError`
    when it does not, when the installed release cannot be established
    (``installed`` is ``None`` and ``manifest_error`` says why), or when
    the recorded value is missing or names a release with no contract.
    ``evidence`` is ``{"recorded", "installed"}`` plus the reason's own
    key."""
    installed, manifest_error = _installed_release(root)
    evidence_dict: dict = {"recorded": recorded, "installed": installed}
    if manifest_error is not None:
        evidence_dict["manifest_error"] = manifest_error
        raise WorkflowReleaseChangedError(
            f"the installed Workflow release of {root} cannot be established ({manifest_error['code']}: "
            f"{manifest_error['message']}); the job was launched under Workflow {recorded!r} and is not "
            "verified under any other",
            evidence=evidence_dict,
        )
    if installed != recorded:
        raise WorkflowReleaseChangedError(
            f"{root} now runs Workflow {installed!r}, not Workflow {recorded!r}, which the job was launched "
            "under; it is not verified under any other",
            evidence=evidence_dict,
        )
    try:
        return workflow_contract.bind_release(recorded)
    except UnsupportedWorkflowVersionError as exc:
        raise WorkflowReleaseChangedError(
            f"the job was launched under Workflow {recorded!r}, for which this Controller holds no "
            "Workflow contract; it is not verified",
            evidence={**evidence_dict, "contract_error": {"code": exc.code, "message": exc.message}},
        ) from exc


def _no_currency(exc: ControllerError) -> str:
    """Why the check before a start gave no currency. A release that changed is an answer of that check."""
    return exc.message if isinstance(exc, WorkflowReleaseChangedError) else "the currency check could not run"


def _protocol_identity_change(managed_repo: Any) -> tuple[str, str, dict] | None:
    """The per-step re-check of a protocol target's identity (orchestration-
    protocol-v1 B.3, M1): the release ``describe`` reports and the managed-
    script digest map, derived afresh, against the identity ``inspect``
    admitted for this invocation. ``None`` for a legacy target or when they
    are equal; else ``(what, then, evidence)`` for
    :func:`_refuse_changed_release`. A file outside the installation record's
    ``managed`` map never enters the identity, so an edit to it is not a
    change. An identity that cannot be derived is a change as well: nothing
    is decided under a Workflow that cannot answer."""
    if getattr(managed_repo, "target_protocol", None) is None:
        return None
    admitted_release = managed_repo.target_protocol["release"]
    admitted_digests = dict(managed_repo.script_digests or {})
    try:
        now = protocol.identity(managed_repo.root)
    except (WorkflowProtocolFailedError, WorkflowProtocolUnsupportedError) as exc:
        changed = protocol.changed_scripts(managed_repo.root, admitted_digests)
        what = (f"{managed_repo.root}'s Workflow identity changed since this step was admitted under Workflow "
                f"{admitted_release}; {protocol.managed_word(changed)} changed: {', '.join(changed)} ({exc.message})"
                if changed else
                f"{managed_repo.root}'s Workflow protocol script no longer answers ({exc.message}); this step was "
                f"admitted under Workflow {admitted_release}")
        return (what,
                "restore the Workflow's scripts (the Workflow Manager's update or repair), then re-run",
                {"protocol_error": {"code": exc.code, "message": exc.message, "evidence": exc.evidence},
                 "changed_scripts": changed})
    changed = sorted(key for key in {*admitted_digests, *now.digests}
                     if admitted_digests.get(key) != now.digests.get(key))
    if now.release == admitted_release and not changed:
        return None
    return (f"{managed_repo.root}'s Workflow identity changed since this step was admitted: it reported release "
            f"{admitted_release} and now reports {now.release}"
            + (f"; {protocol.managed_word(changed)} changed: {', '.join(changed)}" if changed else ""),
            "re-run: a fresh inspect admits the installed Workflow, or refuses it",
            {"admitted_protocol_release": admitted_release, "installed_protocol_release": now.release,
             "changed_scripts": changed})


def _refuse_changed_release(managed_repo: Any, preflight: Any, preflight_events: list[str]) -> None:
    """The installed-release re-check before every decision (I3): right
    after the repository preflight returns -- a ``Gate`` or a ``Proceed``;
    close-out can switch to a trunk that runs another release -- and before
    a preflight gate is recorded, the pre-state is captured or ``decide``
    runs, all of which can resolve the feedback path.

    Returns when the installed release is the one ``managed_repo.inspect``
    admitted. Otherwise raises
    :class:`~controller.errors.WorkflowReleaseChangedError` (exit 20):
    nothing is decided or launched and no job record is written. The
    evidence names what the preflight did -- ``preflight_action`` (its
    ``Proceed.action``, or ``gate``), ``preflight_gate`` (the gate's code, or
    ``None``) and ``preflight_events`` (the binding events it wrote in this
    step, in order) -- and the message says it in words, so a completed
    close-out is never mistaken for a failed one."""
    admitted = managed_repo.workflow_version
    installed, manifest_error = _installed_release(managed_repo.root)
    protocol_change = None
    if manifest_error is None and installed == admitted:
        protocol_change = _protocol_identity_change(managed_repo)
        if protocol_change is None:
            return
    is_gate = isinstance(preflight, milestone_branch.Gate)
    action = "gate" if is_gate else preflight.action
    evidence_dict: dict = {
        "admitted": admitted, "installed": installed, "preflight_action": action,
        "preflight_gate": preflight.code if is_gate else None, "preflight_events": list(preflight_events),
    }
    if protocol_change is not None:
        what, then, extra = protocol_change
        evidence_dict.update(extra)
    elif manifest_error is not None:
        evidence_dict["manifest_error"] = manifest_error
        what = (f"the installed Workflow release of {managed_repo.root} cannot be established "
                f"({manifest_error['code']}: {manifest_error['message']}); this step was admitted under "
                f"Workflow {admitted}")
        then = "restore .workflow-manager/installation.json, then re-run, and a fresh inspect admits it again"
    else:
        what = (f"{managed_repo.root} now runs Workflow {installed}, not Workflow {admitted}, which this step "
                "was admitted under")
        then = "re-run: a fresh inspect admits the installed release, or refuses it"
    sentences = [f"{what}. Only the decision was refused: nothing was decided or launched, and no job "
                 "record was written."]
    closed_out = not is_gate and action == "closed_out"
    if "closed" in preflight_events:
        if closed_out:
            sentences.append("A milestone close-out completed and was recorded.")
        else:
            returned = f"the {preflight.code} gate" if is_gate else f"the {action} action"
            sentences.append(f"A milestone close-out completed and was recorded; the repository preflight then "
                             f"returned {returned}.")
    if is_gate:
        sentences.append(f"The repository preflight returned the {preflight.code} gate, which was not recorded; "
                         "the next invocation rediscovers it.")
    elif action != "none" and not (closed_out and "closed" in preflight_events):
        sentences.append(f"The repository preflight's {action} action completed and was recorded.")
    sentences.append(f"Next: {then}.")
    raise WorkflowReleaseChangedError(" ".join(sentences), evidence=evidence_dict)


def _row_clauses_failure(
    *, root: Path, work_item_id: str | None, outcome: ExpectedOutcome, pre_state: dict,
    observed_phase_after: "str | Any", release: Any,
) -> tuple[str | None, str | None, str | None, dict | None]:
    """The phase, predicate and postcondition clauses of step 8's rule,
    stated once and shared by :func:`_verify_transition` (``execute_step``)
    and :func:`_row2_verified` (``resume``) -- so the two sites cannot
    drift again (the drift :func:`_row2_verified`'s own docstring records,
    revision 64's `B1`). The worker-outcome clause stays with each caller,
    since only they know whether an outcome exists at all.

    Returns ``(reason, postcondition_detail, predicate_detail,
    workflow_error)``: ``reason`` is ``None`` when every clause holds, else
    ``"workflow_release_changed"``, ``"phase_not_in_to_any_of"``,
    ``"predicate_not_satisfied"``, ``"postcondition_not_satisfied"`` or
    ``"workflow_query_failed"``; ``postcondition_detail`` is the
    postcondition's own detail string, set only for
    ``postcondition_not_satisfied``; ``predicate_detail`` is the first unmet
    condition a row's ``predicate_detail`` names (CP6), set only for
    ``predicate_not_satisfied`` on such a row; ``workflow_error`` (the
    error's ``code``, ``message`` and ``evidence``) is set only for the two
    Workflow reasons.

    **The Workflow contract** (``workflow-controller-workflow-2-6-integration``
    CP3). Before any clause, ``release`` -- the job record's
    ``target_workflow_version`` -- is checked against the installed release
    and bound once (:func:`_verification_contract`); every predicate,
    ``predicate_detail`` and postcondition receives that binding. A release
    that changed, or cannot be established, is ``workflow_release_changed``;
    a ``WorkflowQueryError`` from any clause is ``workflow_query_failed``.
    Both are caught here, the one helper launch and ``resume`` share, so
    neither can escape after the ``COMPLETED`` flush and leave the job
    pending; each caller records ``FAILED``. A 2.5.1 job never queries, so
    it verifies exactly as before.

    The predicate clause's trigger is keyed on the row's own
    :func:`_row_branch` (revision 65's repair, round 64's `B1`): evaluated
    **unconditionally** when that branch is ``None`` (row 7's own
    unconditional writer -- its ``from_phase`` is
    :data:`~controller.decision.NO_PHASE`, which can never equal a real
    observed phase), exactly when ``observed_phase_after`` equals
    ``outcome.from_phase`` otherwise (rows 3, 5, 12/13 and 16, whose
    writer runs on one named branch only). The postcondition clause (CP3)
    is evaluated after both: the one ``outcome.postconditions`` entry
    whose phase set contains ``observed_phase_after``, if any
    (:func:`_postcondition_for_phase`; per-phase since CP2)."""
    try:
        bound = _verification_contract(root, release)
    except WorkflowReleaseChangedError as exc:
        return WORKFLOW_RELEASE_CHANGED_REASON, None, None, _workflow_error(exc)
    if observed_phase_after not in outcome.to_any_of:
        return "phase_not_in_to_any_of", None, None, None
    branch = _row_branch(outcome)
    try:
        if outcome.predicate is not None and (branch is None or observed_phase_after == outcome.from_phase):
            if outcome.predicate_detail is not None:
                predicate_detail = outcome.predicate_detail(root, work_item_id, pre_state, bound)
                if predicate_detail is not None:
                    return "predicate_not_satisfied", None, predicate_detail, None
            elif not outcome.predicate(root, work_item_id, pre_state, bound):
                return "predicate_not_satisfied", None, None, None
        postcondition = _postcondition_for_phase(outcome, observed_phase_after)
        if postcondition is not None:
            satisfied, detail = postcondition(root, work_item_id, pre_state, bound)
            if not satisfied:
                return "postcondition_not_satisfied", detail, None, None
    except WorkflowQueryError as exc:
        return WORKFLOW_QUERY_FAILED_REASON, None, None, _workflow_error(exc)
    return None, None, None, None


def _verify_transition(
    *, root: Path, work_item_id: str | None, outcome: ExpectedOutcome, pre_state: dict,
    observed_phase_after: "str | Any", worker_outcome: str, release: Any,
) -> tuple[bool, dict]:
    """Step 8's rule, stated in full and in one form (CP6B): ``verified``
    is ``True`` iff ``worker_outcome`` is ``SUCCESS`` or ``INTERRUPTED``,
    **and** every clause of :func:`_row_clauses_failure` holds --
    ``observed_phase_after`` is in ``outcome.to_any_of``, the row's
    evidence predicate (if any, on its own trigger) holds, and the row's
    postcondition (if any, for the observed phase) is satisfied --
    each evaluated fresh, against disk, never against process memory,
    since `resume` has none. Returns ``(verified, evidence)`` --
    ``evidence`` is a ``TransitionNotObservedError``-shaped dict naming the
    expected set, the observed phase, the worker outcome, the failing
    clause as ``reason``, and (for the postcondition clause) its
    ``postcondition_detail``; ``{}`` when ``verified``. ``release`` is the
    job record's ``target_workflow_version``, the contract the clauses are
    evaluated under (CP3)."""
    workflow_error = None
    if worker_outcome not in _VERIFYING_WORKER_OUTCOMES:
        reason, postcondition_detail, predicate_detail = "worker_outcome", None, None
    else:
        reason, postcondition_detail, predicate_detail, workflow_error = _row_clauses_failure(
            root=root, work_item_id=work_item_id, outcome=outcome, pre_state=pre_state,
            observed_phase_after=observed_phase_after, release=release,
        )
        if reason is None:
            return True, {}
    return False, _transition_not_observed_evidence(
        outcome=outcome, observed_phase_after=phase_to_wire(observed_phase_after),
        worker_outcome=worker_outcome, reason=reason, postcondition_detail=postcondition_detail,
        predicate_detail=predicate_detail, workflow_error=workflow_error,
    )


def _transition_not_observed_evidence(
    *, outcome: ExpectedOutcome, observed_phase_after: str, worker_outcome: str | None,
    reason: str, postcondition_detail: str | None, predicate_detail: str | None = None,
    workflow_error: dict | None = None,
) -> dict:
    """The ``TransitionNotObservedError``-shaped ``reconciliation_evidence``
    ``execute_step``, ``_reconcile_completed`` and (for the two Workflow
    reasons) ``_reconcile_launched`` write. The optional
    ``postcondition_detail`` key is present only on the
    ``postcondition_not_satisfied`` reason, the optional
    ``predicate_detail`` key (CP6) only on ``predicate_not_satisfied`` for a
    row whose predicate states its reason, and the optional
    ``workflow_error`` key (``workflow-controller-workflow-2-6-integration``
    CP3) only on ``workflow_release_changed`` and ``workflow_query_failed``."""
    evidence_dict = {
        "code": "TransitionNotObservedError",
        "reason": reason,
        "expected_to_any_of": sorted(outcome.to_any_of),
        "observed_phase": observed_phase_after,
        "worker_outcome": worker_outcome,
    }
    if postcondition_detail is not None:
        evidence_dict["postcondition_detail"] = postcondition_detail
    if predicate_detail is not None:
        evidence_dict["predicate_detail"] = predicate_detail
    if workflow_error is not None:
        evidence_dict["workflow_error"] = workflow_error
    return evidence_dict


# ---------------------------------------------------------------------------
# CP7 -- durable resume (``docs/ai-workflow/CONTROLLER_GEN1_PLAN.md``, "CP7
# -- Durable resume"). `resume` loads every job record this Controller
# generation ever wrote for one target repository and reconciles each
# non-terminal one against authoritative Workflow/Git state -- never the
# Controller's own optimism, and never by relaunching a worker: this
# module's only worker-launch call site is `execute_step`'s own step 5,
# which `resume` never calls.
# ---------------------------------------------------------------------------

#: The three non-terminal statuses `execute_step` can leave a record at if
#: the process dies mid-job -- the only members `resume`'s closed
#: reconciliation table actually judges.
NON_TERMINAL_STATUSES: frozenset[str] = frozenset({STATUS_PLANNED, STATUS_LAUNCHED, STATUS_COMPLETED})

#: The remaining seven members of the closed, ten-member enumeration --
#: every one of `execute_step`'s own terminal outcomes, plus `resume`'s own
#: `INTERRUPTED` write. A terminal record is reported, never reconciled.
TERMINAL_STATUSES: frozenset[str] = frozenset({
    STATUS_FINISHED, STATUS_FAILED, STATUS_INTERRUPTED, STATUS_INCOMPLETE,
    STATUS_GATE_BLOCKED, STATUS_DECLINED, STATUS_HANDOFF_PENDING,
})

#: The worker outcomes a `COMPLETED` record's own `worker_outcome` must be
#: one of to pass validation-pass case 3 -- the same closed four-member set
#: `controller.worker.launch` itself ever classifies into.
_KNOWN_WORKER_OUTCOMES: frozenset[str] = frozenset({"SUCCESS", "FAILURE", "AMBIGUOUS", "INTERRUPTED"})


@dataclasses.dataclass(frozen=True)
class Validity:
    """The result of one :func:`validate_record` call -- the plan's own
    named ``Validity`` return type. ``valid=True`` carries nothing else.
    An invalid result carries ``terminal`` (whether :func:`resume` should
    raise ``StaleJobRecordError`` or surface the record marked, per round
    8's I2 carve-out -- decided from the record's own ``status``, never
    guessed), ``case`` (which of the four validation-pass cases fired, for
    tests and diagnostics), and a ``code``/``reason``/``message``/
    ``evidence`` describing why. :func:`validate_record` itself never
    raises -- :func:`resume` is the sole place a refusal becomes an
    exception, which is what lets every case be asserted directly against
    a plain returned value."""

    valid: bool
    terminal: bool = False
    case: int | None = None
    code: str = ""
    reason: str = ""
    message: str = ""
    evidence: dict = dataclasses.field(default_factory=dict)


#: The single shared "nothing wrong" result -- reused rather than
#: reconstructed, so ``validate_record(record, ...) == VALID`` is a plain
#: dataclass equality check in tests.
VALID = Validity(valid=True)


def _record_status_is_terminal(record: JobRecord) -> bool:
    """The carve-out's own terminality read, over the record's own
    ``status`` -- never over which validation case fired. A status this
    generation does not recognise (or an absent one) is treated as
    **non-terminal**, the fail-closed direction round 19's I2 chose: the
    carve-out's premise (protecting *this generation's own history*) does
    not hold for a record whose status this generation cannot even read."""
    return record.get("status") in TERMINAL_STATUSES


def _invalid(record: JobRecord, *, case: int, code: str, reason: str, message: str, evidence: dict) -> Validity:
    return Validity(
        valid=False, terminal=_record_status_is_terminal(record), case=case,
        code=code, reason=reason, message=message, evidence=evidence,
    )


def validate_record(record: JobRecord, *, managed_repo: Any, identity: Any) -> Validity:
    """The named validation pass CP7's own plan text states: four cases,
    in a stated order, each answering *"can this record be believed?"*
    Every case that fails returns an invalid :class:`Validity` -- never
    raises; :func:`resume` alone turns an invalid, non-terminal result
    into a raised :class:`~controller.errors.StaleJobRecordError`, per the
    carve-out :func:`_record_status_is_terminal` reads.

    ``managed_repo`` and ``identity`` are needed for case 2 (does the
    record's own target still resolve, and does its ``work_item_id``
    still exist there) and case 1's own ``controller_generation``
    comparison respectively -- the plan's own shorthand signature
    ``validate_record(record) -> Validity`` elides both, since neither is
    optional in a real implementation of case 1 or case 2.

    Case 1 and case 2 read no field this repository's target could not
    have written by accident; none of the four cases reads the target's
    **post-state** (that is what the reconciliation table below is for) --
    case 2 is the only one that touches the target at all, and only to ask
    whether it and its work item still exist.
    """
    # Case 1: uninterpretable record.
    schema_version = record.get("schema_version")
    if schema_version != SCHEMA_VERSION and not is_review_record(record) and not is_functional_record(record):
        return _invalid(
            record, case=1, code="StaleJobRecordError", reason="unknown_schema_version",
            message=(
                f"job {record.get('job_id')!r} declares schema_version={schema_version!r}, "
                f"which this generation does not recognise (expected {SCHEMA_VERSION!r})"
            ),
            evidence={"job_id": record.get("job_id"), "schema_version": schema_version},
        )
    record_generation = record.get("controller_generation")
    running_generation = identity.generation
    if (
        isinstance(record_generation, int) and isinstance(running_generation, int)
        and record_generation > running_generation
    ):
        return _invalid(
            record, case=1, code="StaleJobRecordError", reason="newer_controller_generation",
            message=(
                f"job {record.get('job_id')!r} was written by controller_generation="
                f"{record_generation!r}, which is newer than this generation's own "
                f"{running_generation!r} -- possibly-live work belonging to a generation "
                f"that supersedes this one"
            ),
            evidence={
                "job_id": record.get("job_id"), "record_generation": record_generation,
                "running_generation": running_generation,
            },
        )

    # Case 2: unresolvable subject. The loader (`resume`) has already
    # confined `record` to this call's own `managed_repo` (its own
    # `target_repo` field equals `str(managed_repo.root)`, by construction
    # -- see `resume`'s own docstring), so "does target_repo resolve" is a
    # fresh, live re-check of that same directory, never a re-parse of the
    # record's own string.
    if not managed_repo.root.is_dir():
        return _invalid(
            record, case=2, code="StaleJobRecordError", reason="target_repo_unresolvable",
            message=(
                f"job {record.get('job_id')!r} names target_repo "
                f"{record.get('target_repo')!r}, which no longer resolves to a directory"
            ),
            evidence={"job_id": record.get("job_id"), "target_repo": record.get("target_repo")},
        )
    work_item_id = record.get("work_item_id")
    try:
        snapshot = target_state.read(managed_repo)
    except ControllerError as exc:
        # Any of target_state.read's own named refusals (missing/malformed
        # WORKFLOW_STATE.json, an unknown phase, a malformed registry) --
        # never a bare `Exception` catch, which would also swallow a real
        # programming error here rather than surfacing it as evidence.
        return _invalid(
            record, case=2, code="StaleJobRecordError", reason="target_state_unreadable",
            message=(
                f"job {record.get('job_id')!r}'s target state at {managed_repo.root} could not "
                f"be read: {exc}"
            ),
            evidence={"job_id": record.get("job_id"), "target_repo": record.get("target_repo"),
                      "error": str(exc)},
        )

    # A `null` `work_item_id` is not an unresolvable subject (revision 64,
    # round 63's B2): it is the declared literal for a row-7 (`NoWorkItemYet`
    # bootstrap) record -- frozen Workflow alone derives the id, the
    # Controller never supplies one -- whose own subject is the target
    # repository the two checks above already confirmed resolvable, not a
    # name to look up in `snapshot.work_items`. A row-7 record is
    # distinguishable from a malformed one without guessing, because
    # `expected_transition.from` reconstructs to the NO_PHASE wire literal
    # exactly for those records and to a real phase string for every other
    # row: "`work_item_id` is null" and "`expected_transition.from` is the
    # NO_PHASE wire literal" must agree, and a record in which one holds and
    # the other does not is itself a refusal, naming both fields. A `PLANNED`
    # bootstrap record carries no `expected_transition` at all yet (step 4's
    # own `LAUNCHED`-only addition), so there is nothing to disagree with --
    # `null` alone is enough for that record.
    expected_transition = record.get("expected_transition")
    expected_from = expected_transition.get("from") if isinstance(expected_transition, dict) else None
    if work_item_id is None:
        if expected_transition is not None and expected_from != NO_PHASE_WIRE:
            return _invalid(
                record, case=2, code="StaleJobRecordError",
                reason="null_work_item_id_disagrees_with_expected_transition",
                message=(
                    f"job {record.get('job_id')!r} carries work_item_id=null but its "
                    f"expected_transition.from is {expected_from!r}, not the NO_PHASE wire "
                    f"literal {NO_PHASE_WIRE!r} -- a null work_item_id is only valid for a "
                    f"row-7 bootstrap record"
                ),
                evidence={"job_id": record.get("job_id"), "work_item_id": work_item_id,
                          "expected_transition_from": expected_from},
            )
    else:
        if expected_transition is not None and expected_from == NO_PHASE_WIRE:
            return _invalid(
                record, case=2, code="StaleJobRecordError",
                reason="expected_transition_no_phase_disagrees_with_work_item_id",
                message=(
                    f"job {record.get('job_id')!r} carries expected_transition.from="
                    f"{NO_PHASE_WIRE!r} but a non-null work_item_id {work_item_id!r} -- the "
                    f"NO_PHASE wire literal is only valid for a null-work_item_id bootstrap "
                    f"record"
                ),
                evidence={"job_id": record.get("job_id"), "work_item_id": work_item_id,
                          "expected_transition_from": expected_from},
            )
        if work_item_id not in snapshot.work_items:
            return _invalid(
                record, case=2, code="StaleJobRecordError", reason="work_item_absent",
                message=(
                    f"job {record.get('job_id')!r} names work_item_id {work_item_id!r}, which is "
                    f"absent from {managed_repo.root}'s current Workflow state"
                ),
                evidence={"job_id": record.get("job_id"), "work_item_id": work_item_id},
            )

    # Case 3: worker_outcome disagrees with the step that owns the
    # record's status -- stated over the three named non-terminal
    # statuses, one rule each, keyed on presence/membership rather than on
    # a class test, so an unrecognised status simply is not one of the
    # three and falls through to case 4 untouched.
    status = record.get("status")
    if status in (STATUS_PLANNED, STATUS_LAUNCHED):
        if "worker_outcome" in record:
            return _invalid(
                record, case=3, code="StaleJobRecordError", reason="worker_outcome_present",
                message=(
                    f"job {record.get('job_id')!r} is {status!r} but carries a worker_outcome "
                    f"({record.get('worker_outcome')!r}) -- {status} is written before the "
                    f"worker exists and never carries one"
                ),
                evidence={"job_id": record.get("job_id"), "status": status,
                          "worker_outcome": record.get("worker_outcome")},
            )
    elif status == STATUS_COMPLETED:
        worker_outcome = record.get("worker_outcome")
        if worker_outcome not in _KNOWN_WORKER_OUTCOMES:
            return _invalid(
                record, case=3, code="StaleJobRecordError", reason="worker_outcome_invalid",
                message=(
                    f"job {record.get('job_id')!r} is COMPLETED but its worker_outcome "
                    f"{worker_outcome!r} is absent or outside {sorted(_KNOWN_WORKER_OUTCOMES)}"
                ),
                evidence={"job_id": record.get("job_id"), "status": status,
                          "worker_outcome": worker_outcome},
            )
    if status in (STATUS_LAUNCHED, STATUS_COMPLETED):
        worker_state_breach = _worker_state_breach(record, status)
        if worker_state_breach is not None:
            reason, message, breach_evidence = worker_state_breach
            return _invalid(
                record, case=3, code="StaleJobRecordError", reason=reason,
                message=f"job {record.get('job_id')!r} is {status!r} but {message}",
                evidence={"job_id": record.get("job_id"), "status": status, **breach_evidence},
            )

    # A pending record's usage-limit block, where it is present, has the fact's shape.
    if status in NON_TERMINAL_STATUSES and "usage_limit" in record and not usage_limit_valid(record["usage_limit"]):
        return _invalid(
            record, case=3, code="StaleJobRecordError", reason="usage_limit_malformed",
            message=f"job {record.get('job_id')!r} is {status!r} and carries a malformed usage_limit block",
            evidence={"job_id": record.get("job_id"), "status": status, "usage_limit": record["usage_limit"]},
        )

    # The review-kind case (codex-reviewer D15): a review record carries its
    # `review` block and the harness route, and no worker session.
    if record.get("kind") == REVIEW_KIND:
        review_block = record.get("review")
        route_block = record.get("worker_route")
        problem = None
        if schema_version != REVIEW_SCHEMA_VERSION:
            problem = f"a review record carries schema_version {schema_version!r}, not {REVIEW_SCHEMA_VERSION}"
        elif not isinstance(review_block, Mapping) or review_block.get("stage") not in review.STAGES:
            problem = "its review block is absent or names no known stage"
        elif not isinstance(route_block, Mapping) or not isinstance(route_block.get("harness"), str):
            problem = "its worker_route names no harness"
        elif "worker_state" in record:
            problem = "it carries worker_state, which a review job never has"
        if problem is not None:
            return _invalid(
                record, case=3, code="StaleJobRecordError", reason="review_record_malformed",
                message=f"job {record.get('job_id')!r} is a review record but {problem}",
                evidence={"job_id": record.get("job_id"), "status": status},
            )

    # The tester-kind case (automated-functional-review D2): a tester record carries its `functional`
    # block and the harness route, and no worker session.
    if record.get("kind") == FUNCTIONAL_KIND:
        functional_block = record.get("functional")
        route_block = record.get("worker_route")
        problem = None
        if schema_version != REVIEW_SCHEMA_VERSION:
            problem = f"a tester record carries schema_version {schema_version!r}, not {REVIEW_SCHEMA_VERSION}"
        elif not isinstance(functional_block, Mapping) or not isinstance(functional_block.get("launched"), bool):
            problem = "its functional block is absent or says nothing about a launch"
        elif not isinstance(route_block, Mapping) or not isinstance(route_block.get("harness"), str):
            problem = "its worker_route names no harness"
        elif "worker_state" in record:
            problem = "it carries worker_state, which a tester job never has"
        if problem is not None:
            return _invalid(
                record, case=3, code="StaleJobRecordError", reason="functional_record_malformed",
                message=f"job {record.get('job_id')!r} is a tester record but {problem}",
                evidence={"job_id": record.get("job_id"), "status": status},
            )

    # Case 4: derived-field disagreement. `status` is derived from
    # `selected_action.declined` at record-write time; ranges only over
    # the enumeration's own (recognised) members -- an unrecognised status
    # has no terminality this generation can determine and falls through
    # unjudged to the reconciliation table's own unknown-status row.
    declined = (record.get("selected_action") or {}).get("declined")
    if status == STATUS_DECLINED and declined is not True:
        return _invalid(
            record, case=4, code="StaleJobRecordError", reason="declined_status_without_flag",
            message=(
                f"job {record.get('job_id')!r} is DECLINED but selected_action.declined is "
                f"{declined!r}, not True"
            ),
            evidence={"job_id": record.get("job_id"), "status": status, "declined": declined},
        )
    if status in TERMINAL_STATUSES | NON_TERMINAL_STATUSES and status != STATUS_DECLINED and declined is True:
        return _invalid(
            record, case=4, code="StaleJobRecordError", reason="declined_flag_without_status",
            message=(
                f"job {record.get('job_id')!r} carries selected_action.declined=True but its "
                f"status is {status!r}, not DECLINED"
            ),
            evidence={"job_id": record.get("job_id"), "status": status, "declined": declined},
        )

    return VALID


#: The worker states a record may carry an ``ending_offset`` at: the
#: supervisor flushed it with ``ENDING``, and a worker whose anchor was lost
#: reaches ``DRAINING``/``ENDED`` without one (plan D).
_ENDED_SESSION_WORKER_STATES = frozenset({worker.ENDING, worker.DRAINING, worker.ENDED})

#: The supervisor facts flushed together with ``ENDING`` (plan C), each of
#: which therefore needs ``ending_offset`` beside it.
_ENDING_FACTS = ("wakeup_overdue_declared_at", "command_lifecycle_overdue_declared_at", "settled_wakeups")


def _worker_state_breach(record: JobRecord, status: str) -> tuple[str, str, dict] | None:
    """Validation case 3's ``worker_state`` rule for a ``LAUNCHED``/
    ``COMPLETED`` record (``workflow-controller-worker-lifecycle-ownership``
    plan D), as ``(reason, message, evidence)``, or ``None``. A record
    without ``worker_state`` (a 1.2.x shape) is judged on its supervisor
    facts alone, which it never carries."""
    worker_state = record.get("worker_state")
    state = None
    if "worker_state" in record:
        state = worker_state.get("state") if isinstance(worker_state, Mapping) else None
        if state not in worker.WORKER_STATES:
            return ("worker_state_invalid",
                    f"its worker_state {state!r} is not one of {list(worker.WORKER_STATES)}",
                    {"worker_state": state})
        if status == STATUS_COMPLETED and state != worker.ENDED:
            return ("worker_state_not_ended",
                    f"its worker_state is {state!r} -- COMPLETED is written only after the worker ENDED",
                    {"worker_state": state})
    has_offset = record.get("ending_offset") is not None
    if has_offset and state not in _ENDED_SESSION_WORKER_STATES:
        return ("ending_offset_before_ending",
                f"it carries ending_offset with worker_state {state!r}, not one of "
                f"{sorted(_ENDED_SESSION_WORKER_STATES)}",
                {"worker_state": state, "ending_offset": record.get("ending_offset")})
    present = [key for key in _ENDING_FACTS
               if (record.get(key) not in (None, []) if key == "settled_wakeups" else record.get(key) is not None)]
    if present and not has_offset:
        return ("ending_fact_without_ending_offset",
                f"it carries {', '.join(present)} without ending_offset -- they are flushed with ENDING",
                {"facts": present})
    if record.get("command_lifecycle_overdue_declared_at") is not None:
        command_uuid = record.get("command_lifecycle_overdue_command_uuid")
        if not isinstance(command_uuid, str) or not command_uuid:
            return ("command_lifecycle_overdue_without_command_uuid",
                    f"its command_lifecycle_overdue_declared_at names no command_uuid ({command_uuid!r})",
                    {"command_lifecycle_overdue_command_uuid": command_uuid})
    if "settled_wakeups" in record:
        settled = record.get("settled_wakeups")
        if not isinstance(settled, list) or not all(isinstance(item, str) and item for item in settled) \
                or len(set(settled)) != len(settled):
            return ("settled_wakeups_invalid",
                    f"its settled_wakeups {settled!r} is not a list of distinct non-empty strings",
                    {"settled_wakeups": settled})
    return None


def _expected_outcome_for_record(record: JobRecord) -> ExpectedOutcome:
    """The single :data:`EXPECTED_OUTCOMES` row a ``LAUNCHED``/``COMPLETED``
    record's own ``pre_state`` and ``selected_action`` correspond to -- the
    resume-time mirror of :func:`_expected_outcome_for`, reading from a
    persisted record instead of a live ``work_item``/``Decision`` pair. A
    miss here is an invariant violation, never ordinary control flow: by
    the time :func:`resume` calls this, :func:`validate_record` has
    already confirmed the record is a genuine Generation-1 write (case 1's
    ``controller_generation`` check), and `execute_step` never launches a
    worker for any key outside this table.

    ``pre_state["phase"]`` is read off the persisted record, so it is
    already in its durable (wire) form -- ``"__NO_PHASE__"`` for a row-7
    (bootstrap) record, every real phase's own name otherwise
    (:func:`~controller.job._durable_pre_state`) -- and is mapped back
    through :func:`~controller.decision.phase_from_wire` before the table
    lookup, the same single reader every "no phase" site on the resume
    path uses. :data:`EXPECTED_OUTCOMES`' own table is keyed on the
    in-memory :data:`~controller.decision.NO_PHASE` sentinel for row 7,
    never on its wire literal, so looking the wire string up directly
    would always miss."""
    pre_state = record.get("pre_state") or {}
    selected_action = record.get("selected_action") or {}
    command = selected_action.get("command")
    command_token = command.split()[0] if isinstance(command, str) and command else None
    phase = phase_from_wire(pre_state.get("phase"))
    key = (phase, pre_state.get("governing_workflow_version"), command_token)
    outcome = _EXPECTED_OUTCOMES_BY_KEY.get(key)
    if outcome is None:
        raise AssertionError(
            f"resume reached a non-terminal record with no known expected transition: "
            f"job_id={record.get('job_id')!r} key={key!r}"
        )
    return outcome


def _row2_verified(
    *, root: Path, work_item_id: str, outcome: ExpectedOutcome, pre_state: dict,
    observed_phase_after: str, status: str, worker_outcome: str | None, release: Any,
) -> tuple[bool, str | None, str | None, str | None, dict | None]:
    """The ``LAUNCHED``/``COMPLETED`` row's own rule (CP7's reconciliation
    table, row 2), stated once for both statuses. ``worker_outcome`` is
    guaranteed absent on a ``LAUNCHED`` record and present-and-known on a
    ``COMPLETED`` one by the time this runs (:func:`validate_record`'s own
    case 3), so a ``LAUNCHED`` record's own clause-1 is always satisfied --
    stated positively here rather than by substituting a fake outcome
    value, so the returned reason (when unverified) never misreports what
    the record actually carried. Returns ``(verified, reason,
    postcondition_detail, predicate_detail, workflow_error)`` -- ``reason``
    is one of ``"worker_outcome"``, ``"workflow_release_changed"``,
    ``"phase_not_in_to_any_of"``, ``"predicate_not_satisfied"``,
    ``"postcondition_not_satisfied"`` or ``"workflow_query_failed"``,
    ``None`` when verified; ``postcondition_detail`` is set only for
    ``postcondition_not_satisfied``, ``predicate_detail`` (CP6) only for
    ``predicate_not_satisfied``, and ``workflow_error``
    (``workflow-controller-workflow-2-6-integration`` CP3) only for the two
    Workflow reasons. ``release`` is the record's
    ``target_workflow_version``.

    Every clause after the worker-outcome one is
    :func:`_row_clauses_failure`, the helper :func:`_verify_transition`
    also calls -- this function used to restate the predicate trigger
    itself, on raw phase equality alone, which is what left row 7's
    predicate declared and never evaluated on the resume path (revision
    64's `B1`); sharing the helper is what keeps the two sites from
    drifting again."""
    if status == STATUS_COMPLETED:
        outcome_ok = worker_outcome in _VERIFYING_WORKER_OUTCOMES
    else:
        outcome_ok = True  # STATUS_LAUNCHED, validated absent by case 3.
    if not outcome_ok:
        return False, "worker_outcome", None, None, None
    reason, postcondition_detail, predicate_detail, workflow_error = _row_clauses_failure(
        root=root, work_item_id=work_item_id, outcome=outcome, pre_state=pre_state,
        observed_phase_after=observed_phase_after, release=release,
    )
    return reason is None, reason, postcondition_detail, predicate_detail, workflow_error


def _reconcile_planned(record: JobRecord, *, runtime_root: Path) -> JobRecord:
    """Row 1: ``PLANNED``, anything observed -- nothing can have happened,
    since the record was flushed before the launch was even prepared.
    Mark ``INTERRUPTED`` and allow a fresh ``step``. No observed reality is
    read at all (there is none to read: no ``expected_transition`` was
    ever written for this record)."""
    now = _now()
    reconciled = {**record, "status": STATUS_INTERRUPTED, "reconciled_at": now, "updated_at": now}
    return _persist(runtime_root, record["job_id"], reconciled, event="reconciled",
                    details=_reconciled_details(reconciled))


def _reconcile_launched(record: JobRecord, *, managed_repo: Any, runtime_root: Path) -> JobRecord:
    """Rows 2-4: ``LAUNCHED``. A fresh post-state re-read (never the
    ``pre_state`` this record itself captured) decides between "already
    succeeded" (row 2, never relaunch), "nothing durable happened" (row 3,
    ``INTERRUPTED``, a fresh ``step`` may retry), and "cannot be
    reconciled" (row 4, :class:`~controller.errors.UnreconcilableJobError`,
    fail closed and require a human). The post-state read is
    :func:`_observe_post_phase`, the bootstrap-aware helper shared with
    ``execute_step``'s own step 7 (CP6B) -- a row-7 record's own
    ``work_item_id`` is ``None``, so this is never a second
    ``select_work_item(work_item_id=None)`` call, whose own "more than one
    candidate" branch is ``AmbiguousWorkItemError`` (CP3), which would
    abort the whole ``resume`` call on exactly the two-key case row 7's own
    declared cases require to fail closed instead (revision 64's `B1`).

    The two Workflow reasons (``workflow-controller-workflow-2-6-integration``
    CP3) come first among the unverified outcomes: a release that changed
    or cannot be established, or a query that cannot be answered, means the
    transition cannot be judged either way, so the record is ``FAILED``
    with that evidence -- never ``INTERRUPTED`` (a fresh ``step`` would
    retry blind) and never ``UnreconcilableJobError``."""
    if isinstance(record.get("protocol"), dict):
        return _reconcile_protocol(record, managed_repo=managed_repo, runtime_root=runtime_root)
    root = managed_repo.root
    work_item_id = record["work_item_id"]
    pre_state = record.get("pre_state") or {}
    outcome = _expected_outcome_for_record(record)

    observed_phase_after = _observe_post_phase(managed_repo, work_item_id, pre_state)
    observed_phase_after_wire = phase_to_wire(observed_phase_after)
    observed_head = _current_head(root)

    verified, reason, postcondition_detail, predicate_detail, workflow_error = _row2_verified(
        root=root, work_item_id=work_item_id, outcome=outcome, pre_state=pre_state,
        observed_phase_after=observed_phase_after, status=STATUS_LAUNCHED, worker_outcome=None,
        release=record.get("target_workflow_version"),
    )
    now = _now()
    branch_violation = _branch_invariant_violation(root, runtime_root, record) if verified else None
    if branch_violation is not None:
        return _branch_violation_failed(record, runtime_root, observed_phase_after_wire, branch_violation, now)
    if verified:
        reconciled = {
            **record, "status": STATUS_FINISHED, "transition_verified": True,
            "observed_phase_after": observed_phase_after_wire, "reconciled_at": now, "updated_at": now,
        }
        return _persist(runtime_root, record["job_id"], reconciled, event="reconciled",
                        details=_reconciled_details(reconciled))

    if reason in WORKFLOW_ERROR_REASONS:
        failed = {
            **record, "status": STATUS_FAILED, "transition_verified": False,
            "observed_phase_after": observed_phase_after_wire,
            "reconciliation_evidence": _transition_not_observed_evidence(
                outcome=outcome, observed_phase_after=observed_phase_after_wire, worker_outcome=None,
                reason=reason, postcondition_detail=None, workflow_error=workflow_error,
            ),
            "reconciled_at": now, "updated_at": now,
        }
        return _persist(runtime_root, record["job_id"], failed, event="reconciled",
                        details=_reconciled_details(failed))

    phase_unchanged = observed_phase_after_wire == pre_state.get("phase")
    head_unchanged = observed_head == pre_state.get("target_head")
    if phase_unchanged and head_unchanged:
        reconciled = {
            **record, "status": STATUS_INTERRUPTED, "observed_phase_after": observed_phase_after_wire,
            "reconciled_at": now, "updated_at": now,
        }
        return _persist(runtime_root, record["job_id"], reconciled, event="reconciled",
                        details=_reconciled_details(reconciled))

    unreconcilable_evidence = {
        "job_id": record["job_id"], "work_item_id": work_item_id,
        "pre_phase": pre_state.get("phase"), "observed_phase_after": observed_phase_after_wire,
        "pre_target_head": pre_state.get("target_head"), "observed_target_head": observed_head,
    }
    message = (
        f"job {record['job_id']!r} for {work_item_id!r} cannot be reconciled: pre-phase "
        f"{pre_state.get('phase')!r} -> observed {observed_phase_after_wire!r}, pre-state target_head "
        f"{pre_state.get('target_head')!r} -> observed {observed_head!r}"
    )
    # CP3: moved state that failed only its artifact postcondition says why
    # it did not verify -- the one purpose `_row2_verified`'s reason is not
    # discarded for here.
    if reason == "postcondition_not_satisfied":
        unreconcilable_evidence["postcondition_detail"] = postcondition_detail
        message += f"; postcondition not satisfied: {postcondition_detail}"
    if predicate_detail is not None:
        # CP6: likewise a same-phase self-loop that did not verify names
        # the first unmet condition of its predicate.
        unreconcilable_evidence["predicate_detail"] = predicate_detail
        message += f"; predicate not satisfied: {predicate_detail}"
    if "lifecycle_lock" in record:
        # Automatic-lifecycle-orchestration CP5: the terminal disposition.
        # This record was written under the lifecycle lock, so its worker
        # inherited the descriptor; `resume` holds the lock now, and the
        # liveness verdict was `inactive` (or no worker process was ever
        # recorded) -- the worker has definitively ended, so "cannot be
        # reconciled" is a verdict about a finished job. Persist it FAILED
        # first, so the next `step` decides from evidence instead of
        # refusing on this record forever; then raise as before, so this
        # `resume` still exits 20 and a human sees it once.
        failed = {
            **record, "status": STATUS_FAILED, "transition_verified": False,
            "observed_phase_after": observed_phase_after_wire,
            "reconciliation_evidence": {"code": "UnreconcilableJobError", **unreconcilable_evidence},
            "reconciled_at": now, "updated_at": now,
        }
        _persist(runtime_root, record["job_id"], failed, event="reconciled", details=_reconciled_details(failed))
        message += (
            " -- the worker has ended (the lifecycle lock is free and no running member of its "
            "process group is observed), so the record is now FAILED; the next `step` decides "
            "from the target's evidence"
        )
    else:
        message += (
            f" -- this record was written before the lifecycle lock existed, so nothing proves its "
            f"worker gone; once you have confirmed it has ended, "
            f"`{_abandon_command(record['job_id'], root)}` marks it FAILED"
        )
    raise UnreconcilableJobError(message, evidence=unreconcilable_evidence)


def _branch_violation_failed(record: JobRecord, runtime_root: Path, observed_phase_after_wire: Any,
                             violation: dict, now: str) -> JobRecord:
    """A reconciled job whose transition verified but whose post-step
    branch verification did not (CP8): ``FAILED``, never ``FINISHED``."""
    failed = {
        **record, "status": STATUS_FAILED, "transition_verified": False,
        "observed_phase_after": observed_phase_after_wire, "reconciliation_evidence": violation,
        "reconciled_at": now, "updated_at": now,
    }
    return _persist(runtime_root, record["job_id"], failed, event="reconciled", details=_reconciled_details(failed))


# ---------------------------------------------------------------------------
# `workflow-controller-orchestration-protocol-v1` CP5 -- the outcome of a
# protocol job comes from the Workflow's own `reconcile` (plan E), on launch
# and on `resume`; no release contract names a protocol target's phases.
# ---------------------------------------------------------------------------

WORKFLOW_PROTOCOL_FAILED_REASON = "workflow_protocol_failed"
RECONCILE_INVALID_REASON = "reconcile_invalid"
COMPLETION_NOT_COMMITTED_REASON = "completion_not_committed_at_head"
_RECONCILE_CLASSES = frozenset({"progress", "gate_reached", "no_progress", "invalid"})
#: The one action whose `progress` answer the Controller backs with the
#: committed-state fact (plan E.3).
_CHECKPOINT_ACTION = "implementation.checkpoint"


#: The ``reconciliation_evidence.code`` of a job that stopped at the usage
#: limit having moved nothing (``INTERRUPTED``, mid-job usage limit D3).
USAGE_LIMIT_REACHED_CODE = "UsageLimitReached"


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value - value == 0


def usage_limit_valid(value: Any) -> bool:
    """Whether ``value`` has the shape of the stream's usage-limit fact:
    a finite ``resets_at`` and a string-or-null ``rate_limit_type`` and
    ``window``."""
    return (isinstance(value, Mapping) and _finite_number(value.get("resets_at"))
            and all(value.get(key) is None or isinstance(value.get(key), str)
                    for key in ("rate_limit_type", "window")))


def usage_limit_of(record: Mapping) -> dict | None:
    """The usage-limit fact of a job whose worker ended ``FAILURE`` with the
    stream's structured fact (``worker.stream_diagnosis.usage_limit``), else
    ``None``. A malformed fact is none: the job is an ordinary failure."""
    if record.get("worker_outcome") != "FAILURE":
        return None
    worker_block = record.get("worker")
    diagnosis = worker_block.get("stream_diagnosis") if isinstance(worker_block, Mapping) else None
    fact = diagnosis.get("usage_limit") if isinstance(diagnosis, Mapping) else None
    return dict(fact) if usage_limit_valid(fact) else None


def _tracked_tree_unchanged(root: Path, pre_state: Mapping) -> bool:
    """Whether the tracked-change baseline captured at launch still equals the
    tree's. A record without a mapping baseline, or any changed path that
    cannot be compared (a symlink, an unmerged stage, an unreadable file) in
    either snapshot, is not unchanged: the rule fails closed."""
    baseline = pre_state.get("tracked_changes")
    if not isinstance(baseline, Mapping):
        return False
    try:
        now = gitrepo.tracked_change_digests(root)
    except GitOperationError:
        return False
    if any(not isinstance(entry, Mapping) or entry.get("comparable") is not True
           for snapshot in (baseline, now) for entry in snapshot.values()):
        return False
    return dict(baseline) == now


def _limit_moved_nothing(root: Path, pre_state: Mapping, observed_phase: str) -> bool:
    """The three-part test of a limited job that changed nothing durable: the
    phase, ``HEAD`` and the tracked-change baseline are all as at launch."""
    head = _current_head(root)
    return (observed_phase == phase_to_wire(pre_state.get("phase")) and head is not None
            and head == pre_state.get("target_head") and _tracked_tree_unchanged(root, pre_state))


def _usage_limit_interrupted(limit: Mapping, observed_phase: str) -> dict:
    """The record fields of a limited job that moved nothing."""
    return {"status": STATUS_INTERRUPTED, "observed_phase_after": observed_phase, "usage_limit": dict(limit),
            "reconciliation_evidence": {"code": USAGE_LIMIT_REACHED_CODE, "usage_limit": dict(limit),
                                        "observed_phase": observed_phase}}


def _protocol_failure_evidence(reason: str, *, observed_phase: str, worker_outcome: str | None, **extra: Any) -> dict:
    """The ``TransitionNotObservedError``-shaped ``reconciliation_evidence``
    of a protocol job: there is no expected phase set, only the ``reason``."""
    return {"code": "TransitionNotObservedError", "reason": reason, "expected_to_any_of": [],
            "observed_phase": observed_phase, "worker_outcome": worker_outcome, **extra}


def _protocol_release_change(root: Path, record: Mapping) -> dict | None:
    """The job record's release identity against the target's, derived afresh
    (plan B.3/E.1, K1): ``None`` when the release and the managed-script
    digest map are the ones the job was decided under, else the
    ``workflow_error`` of the change. A Workflow that cannot answer, or an
    installation manifest that cannot be read, is a change as well: nothing
    is judged under an identity that cannot be established. A non-Workflow
    ``scripts/extra.py`` never enters the map."""
    block = record["protocol"]
    recorded_release = block.get("workflow_release")
    recorded_digests = dict(block.get("script_sha256") or {})
    installed, manifest_error = _installed_release(root)
    if manifest_error is not None:
        return {"code": WorkflowReleaseChangedError.code, "message": (
            f"the installed Workflow release of {root} cannot be established ({manifest_error['code']}: "
            f"{manifest_error['message']}); the job was decided under Workflow {recorded_release}"),
            "evidence": {"recorded": recorded_release, "installed": None, "manifest_error": manifest_error}}
    try:
        now = protocol.identity(root)
    except (WorkflowProtocolFailedError, WorkflowProtocolUnsupportedError) as exc:
        changed = protocol.changed_scripts(root, recorded_digests)
        return {"code": WorkflowReleaseChangedError.code, "message": (
            f"{root}'s Workflow identity changed since the job was decided under Workflow {recorded_release}; "
            f"{protocol.managed_word(changed)} changed: {', '.join(changed)} ({exc.message})" if changed else
            f"{root}'s Workflow protocol script no longer answers ({exc.message}); the job was decided under "
            f"Workflow {recorded_release}"),
            "evidence": {"recorded": recorded_release, "protocol_error": {
                "code": exc.code, "message": exc.message, "evidence": exc.evidence},
                "changed_scripts": changed}}
    changed = sorted(key for key in {*recorded_digests, *now.digests}
                     if recorded_digests.get(key) != now.digests.get(key))
    if now.release == recorded_release and not changed and installed == record.get("target_workflow_version"):
        return None
    return {"code": WorkflowReleaseChangedError.code, "message": (
        f"{root} now reports Workflow {now.release} (installed {installed}), not Workflow {recorded_release}, which "
        "the job was decided under" + (f"; {protocol.managed_word(changed)} changed: {', '.join(changed)}" if changed else "")
        + "; it is not reconciled under any other"),
        "evidence": {"recorded": recorded_release, "installed": installed, "reported": now.release,
                     "changed_scripts": changed}}


def _protocol_observed_phase(managed_repo: Any, record: Mapping) -> str:
    """The phase a protocol job's work item is at now, in wire form; the
    pre-state's own when it cannot be read."""
    pre_state = record.get("pre_state") or {}
    try:
        return phase_to_wire(_observe_post_phase(managed_repo, record.get("work_item_id"), pre_state))
    except ControllerError:
        return str(pre_state.get("phase"))


def _protocol_uncommitted_facts(managed_repo: Any, work_item_id: str | None) -> tuple[str, ...]:
    """Plan E.3's committed-state fact for a checkpoint ``progress``: what the
    working tree records ``COMPLETE`` that ``HEAD`` does not."""
    snapshot = target_state.read(managed_repo)
    work_item = target_state.select_work_item(snapshot, work_item_id=work_item_id)
    return evidence.uncommitted_implementation_state(managed_repo.root, work_item)


def _protocol_resolution(record: Mapping, *, managed_repo: Any, runtime_root: Path,
                         worker_outcome: str | None) -> dict:
    """What a protocol job's outcome writes, as record fields (plan E.1):
    ``status``, ``transition_verified``, ``observed_phase_after``, the
    ``protocol`` block with ``reconcile`` filled and, for a failure,
    ``reconciliation_evidence``. ``worker_outcome`` is ``None`` for a record
    whose worker's end was never recorded (a ``LAUNCHED`` job at ``resume``).

    Order, as the table fixes it: the release identity first, before the
    worker outcome is read, then a failed or timed-out worker (no state is
    trusted, ``reconcile`` is not called), then ``reconcile`` from a private
    copy equal to the recorded map."""
    root = managed_repo.root
    block = dict(record["protocol"])
    work_item_id = record.get("work_item_id")
    pre_phase = str((record.get("pre_state") or {}).get("phase"))

    limit = usage_limit_of(record) if worker_outcome == "FAILURE" else None
    limit_evidence = {"usage_limit": limit} if limit is not None else {}

    def failed(reason: str, observed: str, reconcile: Any = None, **extra: Any) -> dict:
        extra = {**limit_evidence, **extra}
        return {
            "status": STATUS_FAILED, "transition_verified": False, "observed_phase_after": observed,
            "protocol": {**block, "reconcile": reconcile},
            "reconciliation_evidence": _protocol_failure_evidence(
                reason, observed_phase=observed, worker_outcome=worker_outcome, **extra),
        }

    change = _protocol_release_change(root, record)
    if change is not None:
        return failed(WORKFLOW_RELEASE_CHANGED_REASON, _protocol_observed_phase(managed_repo, record),
                      workflow_error=change)
    if worker_outcome is not None and worker_outcome not in _VERIFYING_WORKER_OUTCOMES and limit is None:
        return failed("worker_outcome", _protocol_observed_phase(managed_repo, record))

    decision_rel = f"jobs/{record['job_id']}/decision.json"
    decision_path = runtime.write_json(runtime_root, decision_rel, dict(block["decision"]))
    try:
        answer = protocol.reconcile(root, decision_path, work_item_id,
                                    expected_digests=dict(block.get("script_sha256") or {}))
    except WorkflowReleaseChangedError as exc:
        return failed(WORKFLOW_RELEASE_CHANGED_REASON, _protocol_observed_phase(managed_repo, record),
                      workflow_error={"code": exc.code, "message": exc.message, "evidence": exc.evidence})
    except (WorkflowProtocolFailedError, WorkflowProtocolUnsupportedError) as exc:
        return failed(WORKFLOW_PROTOCOL_FAILED_REASON, _protocol_observed_phase(managed_repo, record),
                      workflow_error={"code": exc.code, "message": exc.message, "evidence": exc.evidence})
    summary = {
        "class": answer.outcome,
        "invalid_reasons": [{"code": code, "text": text} for code, text in answer.invalid_reasons],
        "evidence": dict(answer.evidence),
        "from": None if answer.from_ is None else dataclasses.asdict(answer.from_),
        "to": None if answer.to is None else dataclasses.asdict(answer.to),
        "next": answer.next,
    }
    observed = pre_phase if answer.to is None else answer.to.phase
    if answer.outcome not in _RECONCILE_CLASSES:
        return failed(WORKFLOW_PROTOCOL_FAILED_REASON, observed, summary, workflow_error={
            "code": WorkflowProtocolFailedError.code,
            "message": f"reconcile answered the class {answer.outcome!r}, which this Controller does not know",
            "evidence": {"reason": protocol.UNKNOWN_VALUE, "field": "reconcile.class", "value": answer.outcome}})
    if limit is not None:
        # A worker that stopped at the usage limit: INTERRUPTED only when it
        # verifiably moved nothing (reconcile's `no_progress` ignores HEAD and
        # the tree, so the Controller adds those clauses); anything else is
        # FAILED as a failed worker is, with the limit named.
        observed_now = _protocol_observed_phase(managed_repo, record)
        if answer.outcome == "no_progress" and _limit_moved_nothing(
                root, record.get("pre_state") or {}, observed_now):
            return {**_usage_limit_interrupted(limit, observed_now), "protocol": {**block, "reconcile": summary}}
        return failed("worker_outcome", observed_now)
    if answer.outcome == "invalid":
        return failed(RECONCILE_INVALID_REASON, observed, summary, reconcile_class="invalid",
                      invalid_reasons=summary["invalid_reasons"])
    if answer.outcome == "progress" and block.get("action_id") == _CHECKPOINT_ACTION:
        facts = _protocol_uncommitted_facts(managed_repo, work_item_id)
        if facts:
            return failed(COMPLETION_NOT_COMMITTED_REASON, observed, summary, facts=list(facts))
    if answer.outcome == "no_progress" and worker_outcome != "SUCCESS":
        # An interrupted worker, or one whose end was never recorded, that
        # moved nothing: the existing interrupted-job handling.
        return {"status": STATUS_INTERRUPTED, "observed_phase_after": observed,
                "protocol": {**block, "reconcile": summary}}
    if answer.outcome == "no_progress":
        block["progress"] = "none"
    return {"status": STATUS_FINISHED, "transition_verified": True, "observed_phase_after": observed,
            "protocol": {**block, "reconcile": summary}}


def _reconcile_protocol(record: JobRecord, *, managed_repo: Any, runtime_root: Path) -> JobRecord:
    """``resume``'s protocol branch for a ``LAUNCHED`` or ``COMPLETED`` job:
    the same resolution as the launch path, from the stored decision. A
    post-verification branch violation fails the job, as for a legacy one."""
    worker_outcome = record.get("worker_outcome") if record.get("status") == STATUS_COMPLETED else None
    fields = _protocol_resolution(record, managed_repo=managed_repo, runtime_root=runtime_root,
                                  worker_outcome=worker_outcome)
    now = _now()
    if fields["status"] == STATUS_FINISHED:
        violation = _branch_invariant_violation(managed_repo.root, runtime_root, record)
        if violation is not None:
            fields = {**fields, "status": STATUS_FAILED, "transition_verified": False,
                      "reconciliation_evidence": violation}
    reconciled = {**record, **fields, "reconciled_at": now, "updated_at": now}
    return _persist(runtime_root, record["job_id"], reconciled, event="reconciled",
                    details=_reconciled_details(reconciled))


def _resume_drifted_protocol(record: JobRecord, *, managed_repo: Any, runtime_root: Path) -> JobRecord:
    """A pending protocol job under a drifted installation whose managed-file
    digest map differs from its record's: ``FAILED``
    ``workflow_release_changed``, from the manifest and the files' bytes
    alone -- no Workflow script ran."""
    observed = str((record.get("pre_state") or {}).get("phase"))
    worker_outcome = record.get("worker_outcome") if record.get("status") == STATUS_COMPLETED else None
    recovery = None
    if _is_codex_worker_record(record) and record.get("status") == STATUS_COMPLETED:
        # H4e (D7): the drift ending keeps its status and code and adds the final landing block.
        record, recovery = _apply_codex_landing(record, managed_repo=managed_repo, runtime_root=runtime_root)
    elif _is_codex_worker_record(record):
        # An ended `LAUNCHED` record keeps `tree` and the sessions alone (D7); the caller settled the credentials.
        _settle_codex_worker_dir(runtime_root, str(record["job_id"]), keep_tree=True)
    elif _is_codex_carry_record(record):
        # H4e3 (D9): the drift ending of a routed apply carries nothing out and keeps the clone when the worker ran.
        record, recovery = _end_carry_without_carry_out(record, managed_repo=managed_repo, runtime_root=runtime_root)
    review_ending = None
    if _is_codex_review_record(record):
        # H4e2b (D4): the drift ending of a routed Codex review removes its clone and records nothing.
        review_ending = codex_review_role.recover(runtime_root, str(record["job_id"]), record["codex_review"], "drift")
    now = _now()
    block = dict(record["protocol"])
    current = protocol.managed_digests(managed_repo.root)
    if current is None:
        # The bytes became unreadable between the decision and here: no difference is established.
        raise managed_repo.drift
    changed_keys = _changed_scripts(block.get("script_sha256"), current)
    failed = {
        **record, "status": STATUS_FAILED, "transition_verified": False, "observed_phase_after": observed,
        "protocol": {**block, "reconcile": None},
        "reconciliation_evidence": _with_landing_evidence(_protocol_failure_evidence(
            WORKFLOW_RELEASE_CHANGED_REASON, observed_phase=observed, worker_outcome=worker_outcome,
            workflow_error={
                "code": WorkflowReleaseChangedError.code,
                "message": (f"{managed_repo.root}'s Workflow installation has drifted and its "
                            f"{protocol.managed_word(changed_keys)} are not the ones the job was decided under; it is not reconciled"),
                "evidence": {"changed_scripts": changed_keys}}),
            record, recovery),
        "reconciled_at": now, "updated_at": now,
    }
    if review_ending is not None:
        failed["reconciliation_evidence"] = {**failed["reconciliation_evidence"],
                                             "codex_review": dict(review_ending.evidence)}
    if _is_codex_carry_record(record):
        # H4e3 (D9, O2): what the managed repository holds of the worker's work, as the post-spawn handler names it.
        failed["reconciliation_evidence"] = {**failed["reconciliation_evidence"],
                                             "codex_carry": _carry_progress(record["codex_carry"], managed_repo.root)}
    if _is_codex_worker_record(record) or _is_codex_carry_record(record):
        # H4e leftovers, D1 site 4: a clone this ending kept is named (a refused landing already carries its own).
        failed = _name_kept_clone(failed, runtime_root)
    return _persist(runtime_root, record["job_id"], failed, event="reconciled", details=_reconciled_details(failed))


def _with_landing_evidence(evidence: dict, record: Mapping, recovery: codex_worker_landing.Recovery | None) -> dict:
    """``evidence`` of a drift or abandon ending, plus the landing ``cause`` and the clone's path when the landing did
    not land (H4e, D7); unchanged for a record that had no landing to recover or whose commits landed."""
    if recovery is None or not recovery.refused:
        return evidence
    block = (record.get("codex_worker") or {}).get("landing") or {}
    named = {**evidence, "landing_cause": block.get("cause"), "clone": recovery.clone}
    if block.get("clone_removed"):
        named["message"] = _CLONE_NOT_ON_DISK  # H4e leftovers, D2: `clone: null` says why, as a `resume` ending does
    return named


def _changed_scripts(recorded: Any, current: Mapping[str, str]) -> list[str]:
    recorded_map = dict(recorded or {})
    current_map = dict(current)
    return sorted(key for key in {*recorded_map, *current_map} if recorded_map.get(key) != current_map.get(key))


def _drift_decides(record: Mapping, managed_repo: Any) -> bool:
    """Whether a pending record is one a drifted installation may still end:
    a protocol job whose recorded managed-script digest map differs from the
    one the manifest and the files' bytes give now (no script executed). An
    unreadable map is unknown, not a difference: the record is left alone."""
    block = record.get("protocol")
    if not isinstance(block, dict):
        return False
    current = protocol.managed_digests(managed_repo.root)
    return current is not None and bool(_changed_scripts(block.get("script_sha256"), current))


#: How long `resume` waits for a killed review group to leave the process table.
_REVIEW_KILL_SETTLE_SECONDS = 5.0


def _group_label(record: Mapping) -> str:
    """What a group-ending message calls the record: a Codex worker's own name, else ``<harness> review``."""
    if _is_codex_worker_record(record) or _is_codex_carry_record(record):
        return "Codex worker"
    if _is_codex_review_record(record):
        return "Codex review"
    return f"{_review_display(record)} review"


def _is_codex_worker_record(record: Mapping) -> bool:
    """A Codex worker's record (H4c2, D5): a non-review, non-tester record carrying the ``codex_worker`` block that
    ``_run_codex_worker`` persists before it prepares the tree. The adapter's name is never read."""
    return (not is_review_record(record) and not is_functional_record(record)
            and isinstance(record.get("codex_worker"), Mapping) and not _is_codex_carry_record(record))


def _is_codex_owned_record(record: Mapping) -> bool:
    """A record whose process is a Codex one -- a Codex worker or a routed Codex review. `resume` ends such an
    orphan and never follows it (H4c2, D7), so process handling tests this, not :func:`_is_codex_worker_record`."""
    return _is_codex_worker_record(record) or _is_codex_review_record(record) or _is_codex_carry_record(record)


def _is_codex_carry_record(record: Mapping) -> bool:
    """A routed Codex apply role's record (workflow-controller-h4e3, D9): a protocol job record carrying the
    ``codex_carry`` block that :func:`_run_codex_apply` persists before it makes the clone. The block, never the
    adapter's name, identifies it. It also carries the ``codex_worker`` block (the credentials, the clone and the
    landing), but it is kept apart from :func:`_is_codex_worker_record`: a carry record never reaches
    :func:`_reconcile_codex_worker`, whose recovery knows nothing of the members to carry out."""
    return (not is_review_record(record) and not is_functional_record(record)
            and isinstance(record.get("codex_carry"), Mapping))


def _is_codex_review_record(record: Mapping) -> bool:
    """A routed Codex review's record (workflow-controller-h4e2b, D4): a protocol job record carrying the
    ``codex_review`` block that :func:`_run_codex_review` persists. The block, never the adapter's name, identifies
    it, and it is kept apart from :func:`_is_codex_worker_record` (a review record has no ``codex_worker`` block and
    never reaches the worker reconciler)."""
    return (not is_review_record(record) and not is_functional_record(record)
            and isinstance(record.get("codex_review"), Mapping))


@dataclasses.dataclass(frozen=True)
class _JobProcesses:
    """What runs of a job by its record (:func:`_job_processes`). ``assessment`` is the recorded worker's (``None``:
    no worker is recorded), ``entries`` are the job's other processes, ``anchor`` is
    :func:`worker.recorded_anchor_state`, and ``undecided`` says why something cannot be judged (``None``: all can)."""

    assessment: worker.LivenessAssessment | None
    entries: list[dict]
    anchor: str
    undecided: str | None

    @property
    def leader_counts(self) -> bool:
        """The recorded leader is there, or it is a zombie and its group runs."""
        return self.assessment is not None and self.assessment.verdict == worker.ACTIVE

    @property
    def leader_runs(self) -> bool:
        """The recorded leader runs. A zombie does not."""
        return self.leader_counts and self.assessment.process is not None \
            and self.assessment.process.basis == "leader_running"

    @property
    def run(self) -> bool:
        return self.leader_counts or bool(self.entries)

    def liveness(self) -> dict | None:
        return None if self.assessment is None else self.assessment.to_dict()


def _job_processes(record: Mapping) -> _JobProcesses:
    """The one rule for what is a job's, asked by `resume`, `--abandon` and its flag for every kind of record:

    1. A process is the job's when it is the recorded leader or anchor (number, start time and boot; a zombie leader
       counts), carries the job's mark, or is named in ``owned_processes`` with its start time, in this boot.
    2. A group's members are the job's while its leader is matched so. In another boot, or when another process has the
       leader's number, the group is over, and its number says nothing. When the leader has only ended, a running
       member that is not the job's by 1 cannot be decided.
    3. What cannot be decided (such a member, no start time, a foreign or unreadable ``/proc``, a damaged block) is
       never ended and never waited for: the refusal names the flag."""
    entries, verifiable = _scan_record_owned(record)
    assessment = recorded_worker(record, entries)
    anchor = worker.recorded_anchor_state(record)
    undecided = None
    if assessment is not None and assessment.verdict == worker.UNVERIFIABLE:
        undecided = "its recorded worker cannot be verified"
    elif not verifiable:
        undecided = "its processes cannot be verified"
    elif anchor == worker.POSSIBLY_LIVE:
        undecided = "its recorded stdin anchor cannot be verified"
    return _JobProcesses(assessment, entries, anchor, undecided)


def recorded_worker(record: Mapping, entries: list[dict] | None = None) -> worker.LivenessAssessment | None:
    """The liveness of ``record``'s worker, without the members of its group that are surely the job's (``entries``:
    :func:`_scan_record_owned`'s). ``None``: no worker is recorded."""
    process = record.get("worker_process")
    if process is None:
        return None
    process = process if isinstance(process, Mapping) else {}
    regeneration = record.get("regeneration")
    tags = [holder.get("ownership_tag") for holder in (record, regeneration) if isinstance(holder, Mapping)]
    tags = [tag for tag in tags if isinstance(tag, str) and tag]
    assessment = worker.assess_worker_liveness(process)
    if assessment.process is None or assessment.process.basis != "leader_gone":
        return assessment
    entries = _scan_record_owned(record)[0] if entries is None else entries
    rest = worker.rest_of_group(assessment, owned=(entry["pid"] for entry in entries), tags=tags)
    if rest.verdict == worker.INACTIVE:
        return rest
    # A member may have ended or started between the two looks.
    assessment, entries = worker.assess_worker_liveness(process), _scan_record_owned(record)[0]
    return worker.rest_of_group(assessment, owned=(entry["pid"] for entry in entries), tags=tags)


def _undecided_guidance(record: Mapping, found: _JobProcesses, root: Path) -> str:
    """What a person can do about ``found.undecided``. No process is named to end."""
    job_id = record.get("job_id")
    if found.assessment is not None and found.assessment.verdict == worker.UNVERIFIABLE:
        guidance = _unverifiable_guidance(job_id, found.assessment, root)
        return guidance if found.anchor == worker.NOT_LIVE else f"{guidance} {_anchor_end()}"
    if found.anchor == worker.POSSIBLY_LIVE:
        anchor = record.get("worker_anchor")
        pid = anchor.get("pid") if isinstance(anchor, Mapping) else None
        return (f"Job {job_id}'s recorded stdin anchor (pid {pid!r}) cannot be verified from here: a process with "
                f"that number may be another program's, so it gets no signal. {_anchor_end()} "
                f"{_after_the_anchor(job_id, root)}.")
    return (f"Job {job_id}'s processes cannot be verified from here: /proc could not be listed or belongs to another "
            f"pid namespace, a same-uid process's stat could not be read, or a process has the number of a recorded "
            f"one that has no start time, so none is assumed gone. If they are gone, state so with "
            f"`{_abandon_command(job_id, root, acknowledge=True)}`.")


def _anchor_end() -> str:
    """What becomes of a stdin anchor that gets no signal."""
    return (f"The stdin anchor ends itself within {int(anchor_orphan_seconds())} s of the last process that carries the "
            f"job's mark, and holds the lifecycle lock until then. The open record keeps `step` away until it is "
            f"closed.")


def _after_the_anchor(job_id: Any, root: Path) -> str:
    """The way on after that. The number of an anchor that cannot be judged can stay in use."""
    then = _resume_command(root) if root.is_dir() else _abandon_command(job_id, root)
    return (f"After that run `{then}`; if the number is still in use then, close the record with "
            f"`{_abandon_command(job_id, root, acknowledge=True)}`, which signals nothing that is not surely the job's")


#: What a person can do about a process that no signal of the Controller ends.
_BY_HAND = ("End them by hand with the account that may, wait until they have ended, or restart the computer; then "
            "run")


def _end_by_hand(assessment: worker.LivenessAssessment) -> str:
    """The command that ends a worker whose recorded leader is matched: its group, or its number alone when it is not
    in its own group. For a zombie the running members are named then."""
    group, process = worker.recorded_group(assessment.recorded, assessment), assessment.process
    if group is not None:
        return f"kill -TERM -- -{group}"
    if process is not None and process.basis == "member_scan":
        return f"kill {' '.join(str(pid) for pid in process.members)}"
    return f"kill {assessment.recorded.get('pid')}"


def _ending_command(job_id: Any, root: Path) -> str:
    """The command that ends the processes of a review, a tester or a Codex job. `resume` refuses a record whose root
    is gone."""
    return _resume_command(root) if root.is_dir() else _abandon_command(job_id, root)


def _refuse_running_group(record: Mapping, found: _JobProcesses, root: Path) -> None:
    """No flag closes a record while a process that is surely the job's runs. ``resume`` ends those."""
    if not found.run:
        return
    job_id = record.get("job_id")
    if found.leader_counts:
        recorded = found.assessment.recorded
        listed = f"pid {recorded.get('pid')}, process group {recorded.get('pid')}"
        by_hand = _end_by_hand(found.assessment)
        evidence: dict = {"worker_liveness": found.liveness()}
    else:
        listed = f"pids {', '.join(str(entry['pid']) for entry in found.entries)}"
        by_hand = f"kill {' '.join(str(entry['pid']) for entry in found.entries)}"
        evidence = {"owned_processes": found.entries}
    raise LifecycleWorkerActiveError(
        f"`resume --abandon {job_id!r}` refused, and no flag overrides it: job {job_id}'s {_group_label(record)} "
        f"processes run ({listed}). `{_ending_command(job_id, root)}` ends them; or end them yourself (`{by_hand}`) and run "
        f"this again",
        evidence={"job_id": job_id, **evidence})


#: What a record says of the group when the operator closed it with ``--acknowledge-unverifiable-worker``.
_ACKNOWLEDGED_END = ("its operator stated that its processes are gone or that what still runs is not the job's, no "
                     "signal was sent")


def _end_review_group(record: Mapping, root: Path, *, acknowledge: bool = False) -> dict | None:
    """End what is the job's (D9; :func:`_job_processes`) for a review, a
    tester and a Codex job, or verify it gone. The mark in the environment
    finds the group of a Controller killed between the spawn and the
    `worker_process` flush. What got a signal is the job's until it has
    gone (:class:`worker.SignalledProcesses`). What cannot be decided gets
    no signal and is refused after that, never waited for and never guessed
    gone.

    With ``acknowledge`` the operator says that what cannot be judged is not
    the job's: nothing is signalled, and the liveness that was acknowledged
    is returned for the record. It is still refused while something runs that
    is surely the job's."""
    job_id = record.get("job_id")
    found = _job_processes(record)
    if acknowledge:
        _refuse_running_group(record, found, root)
        liveness = found.liveness()
        return None if liveness is None else {**liveness, "acknowledged": found.undecided is not None}
    deadline = time.monotonic() + _REVIEW_KILL_SETTLE_SECONDS
    # A number is signalled only where it names the same process.
    own_numbers = worker._proc_numbers_own_namespace(worker._proc_root())
    signalled, exiting = worker.SignalledProcesses(), []
    while found.run or exiting:
        if found.leader_counts:
            process = record["worker_process"]
            group = worker.recorded_group(process, found.assessment)
            if group is not None:
                signalled.group = group
            elif process["pid"] > 1 and worker.identity_alive(process["pid"], process["start_ticks"]):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(process["pid"], signal.SIGKILL)
        if signalled.group is not None:
            with contextlib.suppress(PermissionError):
                worker._kill_drained_group(signalled.group)
        for entry in found.entries if own_numbers else ():
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(entry["pid"], signal.SIGKILL)
            signalled.entries.add((entry["pid"], entry["start_ticks"]))
        if time.monotonic() >= deadline:
            pids = [entry["pid"] for entry in found.entries]
            pids = ([found.assessment.recorded["pid"]] if found.leader_counts else []) + pids
            pids = list(dict.fromkeys(pids + exiting))
            raise LifecycleWorkerActiveError(
                f"job {job_id}'s {_group_label(record)} process group could not be ended (pids "
                f"{', '.join(str(pid) for pid in pids)}); nothing was reconciled. {_BY_HAND} "
                f"`{_ending_command(job_id, root)}`",
                evidence={"job_id": job_id, "owned_processes": found.entries})
        time.sleep(0.05)
        exiting = signalled.running()  # before the look at the record: what has gone is not in that
        found = _job_processes(record)
    if found.undecided is not None:
        raise LifecycleWorkerUnverifiableError(
            f"job {job_id}'s {_group_label(record)} processes cannot be judged from here: "
            f"{_undecided_guidance(record, found, root)}",
            evidence={"job_id": job_id, "worker_liveness": found.liveness()})
    return None


def _settle_codex_credentials(record: Mapping, runtime_root: Path) -> None:
    """A Codex worker record's credentials (H4c2, D6b): copy the credential back when the block holds a digest and the
    copy exists, then always remove the copy. Each step is guarded so one failure never skips the next."""
    job_id = record["job_id"]
    block = record.get("codex_worker") if isinstance(record.get("codex_worker"), Mapping) else {}
    layout = codex_worker_sandbox.WorkerLayout(runtime_root, job_id)
    digest, operator_home = block.get("captured_digest"), block.get("operator_home")
    if (isinstance(digest, str) and isinstance(operator_home, str)
            and (layout.codex_home / review.CODEX.credential_file).is_file()):
        with contextlib.suppress(Exception):
            review.copy_back_credentials(layout.job, Path(operator_home), digest, review.CODEX)
    with contextlib.suppress(Exception):
        runtime.remove_tree(runtime_root, layout.rel("codex-home", review.CODEX.credential_file))


def _reconcile_codex_review(record: JobRecord, *, managed_repo: Any, runtime_root: Path) -> JobRecord:
    """The ``resume`` branch of a non-terminal routed Codex review record (workflow-controller-h4e2b, D4): end its
    process group and every process carrying its tag, settle the credentials, then take the ending
    ``codex_review_role.recover`` gives for the block's stage. Nothing is recorded again, no clone is left and the
    record never reaches the worker reconciler. A group that cannot be judged or ended raises before anything is
    written."""
    _end_review_group(record, managed_repo.root)
    _settle_codex_credentials(record, runtime_root)
    job_id = str(record["job_id"])
    ending = codex_review_role.recover(runtime_root, job_id, record["codex_review"], "resume")
    fields = _codex_review_fields(ending, record, managed_repo=managed_repo, runtime_root=runtime_root)
    return _codex_review_terminal(record, fields, runtime_root=runtime_root, job_id=job_id, event="reconciled",
                                  recovered=True)


def _reconcile_codex_worker(record: JobRecord, *, managed_repo: Any, runtime_root: Path) -> JobRecord:
    """The ``resume`` branch of a non-terminal Codex worker record (H4c2, D1, D6): end its process group and every
    process carrying its tag (never re-attached to), settle the credentials, then the shared ``LAUNCHED`` or
    ``COMPLETED`` reconciliation. A group that cannot be judged or ended raises before anything is written."""
    _end_review_group(record, managed_repo.root)
    _settle_codex_credentials(record, runtime_root)
    if record.get("status") == STATUS_COMPLETED:
        # H4e (D7): one recovery helper for every ending of a COMPLETED Codex record. `resume` never fetches or
        # merges; it reads refs and the tree, and writes only what `_apply_codex_landing` names.
        record, recovery = _apply_codex_landing(record, managed_repo=managed_repo, runtime_root=runtime_root)
        if recovery.refused:
            now = _now()
            block = record["codex_worker"]["landing"]
            failed = {**record, "status": STATUS_FAILED, "transition_verified": False,
                      "reconciliation_evidence": _landing_refusal_evidence(block, recovery.clone),
                      "reconciled_at": now, "updated_at": now}
            return _persist(runtime_root, record["job_id"], failed, event="reconciled",
                            details=_reconciled_details(failed))
        # The clone of a recovery that kept it is named (H4e leftovers, D1 site 3): the path check says whether it did.
        return _persist_named_clone(
            _reconcile_completed(record, managed_repo=managed_repo, runtime_root=runtime_root), runtime_root)
    try:
        reconciled = _reconcile_launched(record, managed_repo=managed_repo, runtime_root=runtime_root)
    except UnreconcilableJobError:
        # H4e leftovers, D1 site 2: the reconciliation persisted the record `FAILED` before it raised (the variant
        # that persisted nothing proves no worker gone and settles nothing); the clone is kept and named, then the
        # error goes on.
        persisted = _read_job_record(Path(runtime_root) / "jobs" / f"{record['job_id']}.json")
        if persisted is not None and persisted.get("status") == STATUS_FAILED:
            _settle_codex_worker_dir(runtime_root, record["job_id"], keep_tree=True)
            _persist_named_clone(persisted, runtime_root)
        raise
    # The clone of an ended `LAUNCHED` record is kept as `tree` and the sessions alone (D7); the credentials were
    # settled above, so the copy-back has run.
    _settle_codex_worker_dir(runtime_root, record["job_id"], keep_tree=True)
    # The clone is kept and named, whatever the ending (H4e leftovers, D1 site 1): a worker that committed before the
    # Controller was lost landed nothing. A kill between `prepare` and the `clone` block leaves no record of it; the
    # path follows from the job id, and a tree no record names is never removed here. A tree that is gone names nothing.
    seed = ({"code": "CodexWorkerInterrupted",
             "message": "the Controller was lost with the Codex worker running; nothing of its commits landed, and "
                        "the clone is kept"}
            if reconciled.get("status") == STATUS_INTERRUPTED else None)
    return _persist_named_clone(reconciled, runtime_root, seed=seed)


def _codex_clone_path(record: Mapping, runtime_root: Path) -> str | None:
    """The clone a Codex worker record names, else the path derived from the job id when a tree stands there."""
    block = record.get("codex_worker") if isinstance(record.get("codex_worker"), Mapping) else {}
    clone = block.get("clone")
    if isinstance(clone, Mapping) and isinstance(clone.get("path"), str):
        return clone["path"]
    derived = codex_worker_sandbox.WorkerLayout(runtime_root, str(record.get("job_id"))).worktree
    return str(derived) if derived.exists() else None


#: What a refused landing's record says when its clone is no longer on disk (H4e leftovers, D2): a path check cannot
#: tell an earlier recovery's removal from the operator's.
_CLONE_NOT_ON_DISK = "the clone is not on disk (an earlier recovery or the operator removed it)"

#: ``reconciliation_evidence.code`` of a ``FINISHED`` (or other) Codex record that ends with its clone still on disk
#: and has no evidence of its own to carry the path (H4e leftovers, D1).
CODEX_CLONE_KEPT_CODE = "CodexCloneKept"


def _standing_clone_path(record: Mapping, runtime_root: Path) -> str | None:
    """The path of the Codex worker's clone when a tree **stands on disk** there, else ``None``: the path the record
    names, or the one that follows from the job id. ``_codex_clone_path`` alone returns a recorded path without looking,
    so a record whose tree is gone would be told "kept" (H4e leftovers, D1)."""
    clone = _codex_clone_path(record, runtime_root)
    return clone if clone is not None and os.path.lexists(clone) else None


def _with_kept_clone(evidence: Mapping | None, record: Mapping, runtime_root: Path) -> dict | None:
    """``evidence`` with ``clone`` set to the path of the Codex worker's clone, when a tree stands there and the
    evidence has no ``clone`` **key** (a ``clone: null`` of a removed clone is left alone, H4e leftovers D2). No
    evidence at all becomes a ``CodexCloneKept`` block. It reads the path and writes nothing; an ending that removed
    the tree calls nothing, and a tree that is gone leaves ``evidence`` as it was."""
    if isinstance(evidence, Mapping) and "clone" in evidence:
        return dict(evidence)
    clone = _standing_clone_path(record, runtime_root)
    if clone is None:
        return None if evidence is None else dict(evidence)
    if evidence is None:
        return {"code": CODEX_CLONE_KEPT_CODE, "clone": clone,
                "message": "the Codex worker's clone is kept on disk; remove it with rm -rf of exactly this path "
                           "when its commits no longer matter"}
    return {**evidence, "clone": clone}


def _name_kept_clone(record: JobRecord, runtime_root: Path, *, seed: Mapping | None = None) -> JobRecord:
    """``record`` with its ``reconciliation_evidence`` naming the clone that stands on disk (:func:`_with_kept_clone`),
    or ``record`` itself when nothing is to be named. ``seed`` is the evidence a record with none of its own gets
    (instead of the generic ``CodexCloneKept`` block), and is written only when a clone is named."""
    current = record.get("reconciliation_evidence")
    named = _with_kept_clone(current if current is not None else seed, record, runtime_root)
    if named is None or "clone" not in named or (isinstance(current, Mapping) and "clone" in current):
        return record
    return {**record, "reconciliation_evidence": named}


def _persist_named_clone(record: JobRecord, runtime_root: Path, *, seed: Mapping | None = None) -> JobRecord:
    """:func:`_name_kept_clone` as a second write, for a terminal record that was already persisted (the naming
    window the guides name: a kill between the two writes leaves the path in ``codex_worker.clone.path`` alone)."""
    named = _name_kept_clone(record, runtime_root, seed=seed)
    if named is record:
        return record
    return _persist(runtime_root, record["job_id"], {**named, "updated_at": _now()}, event="codex_clone_named",
                    details={"clone": named["reconciliation_evidence"]["clone"]})


def _reconcile_review(record: JobRecord, *, runtime_root: Path, acknowledge: bool = False) -> JobRecord:
    """The `resume` review-job branch (D9), run in phase 2 under the lifecycle
    lock the dead Controller no longer holds (the review's group never held it):
    end the group or verify it dead, copy the credentials back (D4), remove the
    disposable copy, and write the record terminal -- `INTERRUPTED`, or
    `INCOMPLETE` when the deadline had passed -- **without calling `reconcile`**.
    The reservation is left to the usage sweep, which settles a launched
    review at the forecast and releases only one that never started (the
    `review` block's intent decides, :func:`_review_never_launched`). The next
    step re-runs the review, which is idempotent. ``acknowledge`` is
    :func:`_end_review_group`'s."""
    job_id = record["job_id"]
    block = record.get("review") if isinstance(record.get("review"), Mapping) else {}
    liveness = _end_review_group(record, Path(record.get("target_repo") or "."), acknowledge=acknowledge)
    is_statement = acknowledge and (liveness is None or liveness["acknowledged"])
    layout = review.JobLayout(runtime_root, job_id)
    credentials = None
    digest = block.get("captured_digest")
    operator_home = block.get("operator_home")
    selected = review.HARNESSES.get(block.get("harness")) or review.CODEX  # a record from before Claude ran is Codex's
    if (isinstance(digest, str) and isinstance(operator_home, str)
            and (layout.base / selected.home_name / selected.credential_file).is_file()):
        with contextlib.suppress(Exception):
            credentials = review.copy_back_credentials(layout, Path(operator_home), digest, selected)
    held = {"verdicts": [dict(entry) for entry in block.get("verdicts") or [] if isinstance(entry, Mapping)]}
    with contextlib.suppress(Exception):
        review.retain_pending_verdict(held, runtime_root, layout)  # a verdict the dead run left is kept first
    review.settle_job_dir(runtime_root, job_id)
    launched = block.get("launched") is True
    timed_out = False
    started, limit = block.get("launched_at"), block.get("timeout_seconds")
    if launched and isinstance(started, str) and isinstance(limit, (int, float)):
        with contextlib.suppress(ValueError):
            begun = calendar.timegm(time.strptime(started, "%Y-%m-%dT%H:%M:%SZ"))
            timed_out = time.time() - begun > limit
    status = STATUS_INCOMPLETE if timed_out else STATUS_INTERRUPTED
    code = REVIEW_TIMEOUT_CODE if timed_out else REVIEW_INTERRUPTED_CODE
    now = _now()
    reconciled: JobRecord = {
        **record, "status": status, "transition_verified": False,
        "review": {**block, "outcome": "interrupted", "credentials": credentials, "verdicts": held["verdicts"]},
        "reconciliation_evidence": {"code": code, "abandoned_status": record.get("status"),
                                    "message": "the Controller that ran this review ended before it finished; "
                                               + (_ACKNOWLEDGED_END if is_statement else
                                                  f"its {_review_display(record)} group was ended")
                                               + " and the next step re-runs the review"},
        "reconciled_at": now, "updated_at": now,
    }
    if liveness is not None:
        reconciled["worker_liveness"] = liveness
    return _persist(runtime_root, job_id, reconciled, event="reconciled", details=_reconciled_details(reconciled))


def _abandon_review(managed_repo: Any, *, runtime_root: Path, job_id: str, record: dict,
                    acknowledge: bool = False) -> JobRecord:
    """`resume --abandon` of a review record: the same branch as `resume`
    (D9), after the target and terminality checks every abandon makes."""
    if record.get("target_repo") != str(managed_repo.root):
        raise JobAbandonRefusedError(
            f"`resume --abandon {job_id!r}` refused: job {job_id} belongs to target "
            f"{record.get('target_repo')!r}, not {managed_repo.root}",
            evidence={"job_id": job_id, "target_repo": record.get("target_repo")})
    status = record.get("status")
    if isinstance(status, str) and status in TERMINAL_STATUSES:
        raise JobAbandonRefusedError(
            f"`resume --abandon {job_id!r}` refused: job {job_id} is already terminal ({status}) -- "
            f"it is history, not a pending job", evidence={"job_id": job_id, "status": status})
    return _reconcile_review(record, runtime_root=runtime_root, acknowledge=acknowledge)


def _reconcile_functional(record: JobRecord, *, runtime_root: Path, acknowledge: bool = False) -> JobRecord:
    """The `resume` branch of a tester job (the review's, D9, for the tester): end its process group or verify
    it dead, copy the credentials back, remove the sandbox, and write the record terminal -- `INTERRUPTED`, or
    `INCOMPLETE` when its deadline had passed -- without calling `reconcile`. Nothing the tester wrote is
    recorded: the next step runs a fresh tester. ``acknowledge`` is :func:`_end_review_group`'s."""
    job_id = record["job_id"]
    block = record.get("functional") if isinstance(record.get("functional"), Mapping) else {}
    liveness = _end_review_group(record, Path(record.get("target_repo") or "."), acknowledge=acknowledge)
    is_statement = acknowledge and (liveness is None or liveness["acknowledged"])
    layout = review.JobLayout(runtime_root, job_id, area=functional_review.SANDBOX_AREA)
    credentials = None
    digest, operator_home = block.get("captured_digest"), block.get("operator_home")
    selected = review.CODEX if block.get("harness") == review.CODEX.name else review.CLAUDE
    if (isinstance(digest, str) and isinstance(operator_home, str)
            and (layout.base / selected.home_name / selected.credential_file).is_file()):
        with contextlib.suppress(Exception):
            credentials = review.copy_back_credentials(layout, Path(operator_home), digest, selected)
    with contextlib.suppress(Exception):
        functional_review.remove_sandbox(runtime_root, job_id)
    timed_out = False
    started, limit = block.get("launched_at"), block.get("timeout_seconds")
    if block.get("launched") is True and isinstance(started, str) and isinstance(limit, (int, float)):
        with contextlib.suppress(ValueError):
            begun = calendar.timegm(time.strptime(started, "%Y-%m-%dT%H:%M:%SZ"))
            timed_out = time.time() - begun > limit
    now = _now()
    reconciled: JobRecord = {
        **record, "status": STATUS_INCOMPLETE if timed_out else STATUS_INTERRUPTED, "transition_verified": False,
        "functional": {**block, "outcome": functional_review.OUTCOME_INTERRUPTED, "credentials": credentials},
        "reconciliation_evidence": {"code": FUNCTIONAL_INTERRUPTED_CODE, "abandoned_status": record.get("status"),
                                    "message": "the Controller that ran this tester ended before it finished; "
                                               + (_ACKNOWLEDGED_END if is_statement else
                                                  "its process group was ended")
                                               + ", its sandbox removed and the next step runs a fresh tester"},
        "reconciled_at": now, "updated_at": now,
    }
    if liveness is not None:
        reconciled["worker_liveness"] = liveness
    return _persist(runtime_root, job_id, reconciled, event="reconciled", details=_reconciled_details(reconciled))


def _abandon_functional(managed_repo: Any, *, runtime_root: Path, job_id: str, record: dict,
                        acknowledge: bool = False) -> JobRecord:
    """`resume --abandon` of a tester record: the `resume` branch, after the target and terminality checks."""
    if record.get("target_repo") != str(managed_repo.root):
        raise JobAbandonRefusedError(
            f"`resume --abandon {job_id!r}` refused: job {job_id} belongs to target "
            f"{record.get('target_repo')!r}, not {managed_repo.root}",
            evidence={"job_id": job_id, "target_repo": record.get("target_repo")})
    status = record.get("status")
    if isinstance(status, str) and status in TERMINAL_STATUSES:
        raise JobAbandonRefusedError(
            f"`resume --abandon {job_id!r}` refused: job {job_id} is already terminal ({status}) -- "
            f"it is history, not a pending job", evidence={"job_id": job_id, "status": status})
    return _reconcile_functional(record, runtime_root=runtime_root, acknowledge=acknowledge)


def _reconcile_completed(record: JobRecord, *, managed_repo: Any, runtime_root: Path) -> JobRecord:
    """Row 2 (verifying) / row 5 (failing): ``COMPLETED``. Mirrors CP6B
    step 8/9's own verification rule exactly -- "exactly as CP6B step 8
    would have" -- against a fresh post-state re-read, never the
    long-gone process's own memory. The post-state read is
    :func:`_observe_post_phase`, the same bootstrap-aware helper
    ``_reconcile_launched`` and ``execute_step``'s own step 7 (CP6B) use."""
    if isinstance(record.get("protocol"), dict):
        return _reconcile_protocol(record, managed_repo=managed_repo, runtime_root=runtime_root)
    root = managed_repo.root
    work_item_id = record["work_item_id"]
    pre_state = record.get("pre_state") or {}
    worker_outcome = record.get("worker_outcome")
    outcome = _expected_outcome_for_record(record)

    observed_phase_after = _observe_post_phase(managed_repo, work_item_id, pre_state)
    observed_phase_after_wire = phase_to_wire(observed_phase_after)

    verified, reason, postcondition_detail, predicate_detail, workflow_error = _row2_verified(
        root=root, work_item_id=work_item_id, outcome=outcome, pre_state=pre_state,
        observed_phase_after=observed_phase_after, status=STATUS_COMPLETED, worker_outcome=worker_outcome,
        release=record.get("target_workflow_version"),
    )
    now = _now()
    branch_violation = _branch_invariant_violation(root, runtime_root, record) if verified else None
    if branch_violation is not None:
        return _branch_violation_failed(record, runtime_root, observed_phase_after_wire, branch_violation, now)
    if verified:
        reconciled = {
            **record, "status": STATUS_FINISHED, "transition_verified": True,
            "observed_phase_after": observed_phase_after_wire, "reconciled_at": now, "updated_at": now,
        }
        return _persist(runtime_root, record["job_id"], reconciled, event="reconciled",
                        details=_reconciled_details(reconciled))

    evidence_block = _transition_not_observed_evidence(
        outcome=outcome, observed_phase_after=observed_phase_after_wire,
        worker_outcome=worker_outcome, reason=reason, postcondition_detail=postcondition_detail,
        predicate_detail=predicate_detail, workflow_error=workflow_error,
    )
    limit = usage_limit_of(record)
    if limit is not None and _limit_moved_nothing(root, pre_state, observed_phase_after_wire):
        reconciled = {**record, **_usage_limit_interrupted(limit, observed_phase_after_wire),
                      "transition_verified": False, "reconciled_at": now, "updated_at": now}
        return _persist(runtime_root, record["job_id"], reconciled, event="reconciled",
                        details=_reconciled_details(reconciled))
    if limit is not None:
        evidence_block = {**evidence_block, "usage_limit": limit}
    reconciled = {
        **record,
        "status": STATUS_FAILED,
        "transition_verified": False,
        "observed_phase_after": observed_phase_after_wire,
        "reconciliation_evidence": evidence_block,
        "reconciled_at": now,
        "updated_at": now,
    }
    return _persist(runtime_root, record["job_id"], reconciled, event="reconciled",
                    details=_reconciled_details(reconciled))


def resume(managed_repo: Any, *, identity: Any, runtime: Path,
           drain_detach_seconds: float | None = None) -> list[JobRecord]:
    """Restart reconciliation: load every job record this Controller ever
    wrote for ``managed_repo`` (``<runtime>/jobs/*.json`` whose own
    ``target_repo`` equals ``str(managed_repo.root)`` -- the runtime root
    is resolved from the Controller's own origin checkout, not from the
    target, so one runtime root can carry jobs for more than one target
    repository over time; this is the "for this target repository" load
    scope), and reconcile each **non-terminal** one against authoritative
    Workflow/Git state. Terminal records are reported, never reconciled.

    Never relaunches a worker: this function contains no call to
    ``controller.worker.launch`` at all -- ``execute_step``'s own step 5 is
    the package's sole launch site, and ``resume`` never calls it,
    structurally, not by a runtime guard.

    Raises :class:`~controller.errors.StaleJobRecordError` (aborting the
    whole call) for the first record that fails :func:`validate_record`
    while its own status is non-terminal, or whose (valid) non-terminal
    status is outside the closed reconciliation table's enumeration.
    Raises :class:`~controller.errors.UnreconcilableJobError` for a
    ``LAUNCHED`` record whose observed target state the table's own row 4
    covers. A **terminal** record failing :func:`validate_record` is never
    raised for -- it is returned in the result, augmented with a
    ``resume_marked`` block naming why (``outcome`` is ``"malformed"`` for
    a case-4 failure, ``"unreadable"`` for case 1 or 2) -- the record on
    disk is never rewritten (a terminal record is history, and one bad
    file from an old generation must not stop the reconciliation of live
    work beside it).

    Every record that was **non-terminal on read** and went through one of
    the three reconciliation branches below (``PLANNED``/``LAUNCHED``/
    ``COMPLETED``) carries ``reconciled_this_call: True`` in the returned
    dict -- an in-memory-only marker, added after :func:`_persist` has
    already written the record's real, unmarked shape to disk, so it is
    never part of the persisted job-record schema and never read back on a
    later invocation. This is what lets a caller (``cli.cmd_resume``,
    exit 40) distinguish a record this very invocation reconciled to
    ``INTERRUPTED`` from a record that was *already* terminal
    ``INTERRUPTED`` history returned unchanged by the ``status in
    TERMINAL_STATUSES`` branch, which never carries the marker (fixes
    `I2`, MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW round 1: exit 40 must mean
    "the Controller itself was interrupted, or `resume` reconciled a
    record to `INTERRUPTED`" -- a historical terminal record satisfies
    neither clause).

    **Worker lifecycle** (automatic-lifecycle-orchestration CP5). ``resume``
    takes the target's lifecycle lock first (held ->
    :class:`~controller.errors.LifecycleWorkerActiveError`, exit 45,
    nothing reconciled). The one exception is a target root that no longer
    resolves to a directory: there is no worktree to protect and no git
    directory to lock, so no lock is taken and ``validate_record`` case 2
    decides exactly as before. A root that exists but whose git directory
    cannot be resolved is :class:`~controller.errors.GitDirectoryUnresolvableError`
    (exit 20), never a skipped lock. A ``LAUNCHED`` record carrying
    ``worker_process`` is reconciled only when its liveness verdict
    (``worker.assess_worker_liveness``) is ``inactive``; ``active`` and
    ``unverifiable`` leave it ``LAUNCHED`` and return it with
    ``resume_marked.outcome`` ``"worker_active"``/``"worker_unverifiable"``
    (``cli.cmd_resume`` exits 45). A job file that is not a regular file
    is never opened (round 1's O2 of the manual external plan review): it is
    :class:`~controller.errors.StaleJobRecordError`, naming its manual
    removal.

    **Two phases** (``workflow-controller-worker-lifecycle-ownership`` CP5,
    plan E). Phase 1 (:func:`_supervise_records`) takes no lifecycle lock:
    for each non-terminal record of this target that carries
    ``worker_state`` it takes that job's supervisor lock (held by another
    Controller -> exit 45, naming it) and, for a ``LAUNCHED`` one,
    re-attaches to the unsupervised worker (:func:`worker.reattach`),
    follows it to its end, drains its owned work, ends the anchor and
    flushes ``COMPLETED`` -- or, for a session no supervisor ended, only
    drains and ends the anchor. It never reconciles and never launches.
    Phase 2 is today's path under the lifecycle lock, with the ownership
    hold generalised (:func:`_owned_work_hold`): a ``LAUNCHED`` or
    ``COMPLETED`` record whose worker or any owned process is alive, or
    whose ownership scan is unverifiable, is never reconciled.

    ``drain_detach_seconds`` (settings-and-telemetry CP2) bounds phase 1's
    re-attached drain (``None``: :data:`worker.DRAIN_DETACH_SECONDS`).

    **Usage accounting** (``workflow-controller-usage-budget`` CP3, D6).
    The replay sweep (:func:`_settle_usage`) runs at the start and again
    after phase 2, so the records this very call made terminal are settled
    before they are reported; then the dispatch (:func:`_usage_dispatch`)
    marks a terminal record whose token is already settled, or neither
    present nor settled (``usage_accounting_orphan``), ``done`` with no
    charge."""
    _settle_usage(runtime)
    with contextlib.suppress(Exception):
        review.sweep_retained(runtime, now=usage_now())  # retained review sessions whose windows have reset
    results = _resume_phases(managed_repo, identity=identity, runtime=runtime,
                             drain_detach_seconds=drain_detach_seconds)
    # The first sweep has already warned; the event still records each skip.
    _settle_usage(runtime, quiet=True)
    return _usage_dispatch(runtime, results, quiet=True)


def _resume_phases(managed_repo: Any, *, identity: Any, runtime: Path,
                   drain_detach_seconds: float | None = None) -> list[JobRecord]:
    """:func:`resume`'s two phases (its docstring)."""
    if getattr(managed_repo, "drift", None) is not None:
        _refuse_drift_unless_decided(managed_repo, runtime)
    if not managed_repo.root.is_dir():
        return _resume_records(managed_repo, identity=identity, runtime_root=runtime)
    # Worker-lifecycle-ownership CP5 (plan E): phase 1, the supervision
    # pre-pass, runs before the lifecycle lock -- the recorded anchor holds
    # that lock for as long as the worker or its owned work lives -- and
    # only then phase 2, today's reconciliation under the lock.
    _supervise_records(managed_repo, identity=identity, runtime_root=runtime,
                       drain_detach_seconds=drain_detach_seconds)
    with _acquire_lifecycle_lock(runtime, managed_repo):
        return _resume_records(managed_repo, identity=identity, runtime_root=runtime)


def _refuse_drift_unless_decided(managed_repo: Any, runtime_root: Path) -> None:
    """Under a drifted installation (``managed_repo.drift``), ``resume`` goes
    on only when every pending record for this target is a protocol job whose
    managed-file digest map differs from its record's -- the one thing it may
    end without the Workflow. Otherwise the ``DriftedInstallationError`` is
    re-raised before any write: a legacy record, a map that is equal, or
    nothing pending at all leaves every record untouched."""
    pending = []
    for path in _job_file_paths(runtime_root):
        if not _is_regular_job_file(path):
            continue
        try:
            record = json.loads(path.read_text())
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            continue
        if (isinstance(record, dict) and record.get("target_repo") == str(managed_repo.root)
                and record.get("status") in NON_TERMINAL_STATUSES and not is_review_record(record)
                and not is_functional_record(record)):
            pending.append(record)
    if not pending or not all(_drift_decides(record, managed_repo) for record in pending):
        raise managed_repo.drift


def _resume_records(managed_repo: Any, *, identity: Any, runtime_root: Path) -> list[JobRecord]:
    """:func:`resume`'s body, run under the lifecycle lock (or with none,
    for a target root that no longer resolves)."""
    runtime = runtime_root
    root = managed_repo.root
    target_repo_str = str(root)
    paths = _job_file_paths(runtime)

    results: list[JobRecord] = []
    for path in paths:
        if not _is_regular_job_file(path):
            raise StaleJobRecordError(
                f"job file {path} is not a regular file (a symlink, directory, FIFO or other special "
                f"file); it is never opened, and `resume --abandon` handles only regular files -- "
                f"remove it by hand",
                evidence={"path": str(path), "job_id": path.stem, "clearing_command": _manual_removal(path)},
            )
        try:
            record = json.loads(path.read_text())
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StaleJobRecordError(
                f"job record at {path} could not be read or parsed as JSON: {exc} -- "
                f"`{_abandon_command(path.stem, root)}` sets its bytes aside under jobs/abandoned/ "
                f"and replaces it with a terminal record",
                evidence={"path": str(path), "error": str(exc),
                          "clearing_command": _abandon_command(path.stem, root)},
            ) from exc
        except OSError as exc:
            raise StaleJobRecordError(
                f"job file {path} cannot be read: {exc} -- `resume --abandon` cannot set unreadable "
                f"bytes aside, so it is cleared by hand: {_unreadable_clearing(path)}",
                evidence={"path": str(path), "error": str(exc), "clearing_command": _unreadable_clearing(path)},
            ) from exc
        if not isinstance(record, dict) or record.get("target_repo") != target_repo_str:
            continue  # not "for this target repository" -- left untouched.
        status = record.get("status")
        if record.get("job_id") != path.stem and not (isinstance(status, str) and status in TERMINAL_STATUSES):
            # Everything the job writes is found by its id: with another one it would go to another job's files.
            clearing = _abandon_command(path.stem, root)
            raise StaleJobRecordError(
                f"job file {path} holds a record of job {record.get('job_id')!r}, not of {path.stem!r}: it was copied, "
                f"renamed or damaged, and nothing was written -- `{clearing}` marks it FAILED",
                evidence={"path": str(path), "job_id": path.stem, "recorded_job_id": record.get("job_id"),
                          "clearing_command": clearing})

        validity = validate_record(record, managed_repo=managed_repo, identity=identity)
        if not validity.valid:
            if validity.terminal:
                outcome_word = "malformed" if validity.case == 4 else "unreadable"
                results.append({
                    **record,
                    "resume_marked": {
                        "outcome": outcome_word, "case": validity.case, "code": validity.code,
                        "reason": validity.reason, "message": validity.message,
                    },
                })
                continue
            clearing = _invalid_record_clearing_command(record, validity, path.stem, root)
            raise StaleJobRecordError(
                f"{validity.message} -- {clearing}",
                evidence={**validity.evidence, "clearing_command": clearing},
            )

        status = record.get("status")
        drifted = getattr(managed_repo, "drift", None) is not None
        if is_review_record(record) and status in NON_TERMINAL_STATUSES:
            # Codex-reviewer D9: a review job's own branch, chosen by the
            # record's kind before any reconcile (which accepts `automatic`
            # protocol decisions only and would fail the record).
            results.append({**_reconcile_review(record, runtime_root=runtime), "reconciled_this_call": True})
        elif is_functional_record(record) and status in NON_TERMINAL_STATUSES:
            results.append({**_reconcile_functional(record, runtime_root=runtime), "reconciled_this_call": True})
        elif (not drifted and status in (STATUS_LAUNCHED, STATUS_COMPLETED)
              and _is_codex_review_record(record)):
            # H4e2b (D4): a routed Codex review ends as `recover` says for its block's stage.
            results.append({**_reconcile_codex_review(record, managed_repo=managed_repo, runtime_root=runtime),
                            "reconciled_this_call": True})
        elif (not drifted and status in (STATUS_LAUNCHED, STATUS_COMPLETED)
              and _is_codex_carry_record(record)):
            # H4e3 (D9): a routed apply record never reaches the Codex worker's reconciler.
            results.append({**_reconcile_codex_carry(record, managed_repo=managed_repo, runtime_root=runtime),
                            "reconciled_this_call": True})
        elif (not drifted and status in (STATUS_LAUNCHED, STATUS_COMPLETED)
              and _is_codex_worker_record(record)):
            results.append({**_reconcile_codex_worker(record, managed_repo=managed_repo, runtime_root=runtime),
                            "reconciled_this_call": True})
        elif drifted and status in NON_TERMINAL_STATUSES:
            marked = _owned_work_hold(record, root) if status != STATUS_PLANNED else None
            if marked is not None:
                results.append(marked)
            elif _drift_decides(record, managed_repo):
                if _is_codex_owned_record(record):
                    _settle_codex_credentials(record, runtime)
                results.append({**_resume_drifted_protocol(record, managed_repo=managed_repo, runtime_root=runtime),
                                "reconciled_this_call": True})
            else:
                raise managed_repo.drift
        elif status in TERMINAL_STATUSES:
            results.append(record)  # reported, never reconciled, never relaunched.
        elif status == STATUS_PLANNED:
            results.append({**_reconcile_planned(record, runtime_root=runtime), "reconciled_this_call": True})
        elif status == STATUS_LAUNCHED:
            marked = _owned_work_hold(record, root)
            if marked is not None:
                results.append(marked)  # left LAUNCHED on disk; nothing reconciled.
                continue
            results.append({
                **_reconcile_launched(record, managed_repo=managed_repo, runtime_root=runtime),
                "reconciled_this_call": True,
            })
        elif status == STATUS_COMPLETED:
            marked = _owned_work_hold(record, root)
            if marked is not None:
                results.append(marked)  # D7: left COMPLETED on disk; nothing reconciled.
                continue
            results.append({
                **_reconcile_completed(record, managed_repo=managed_repo, runtime_root=runtime),
                "reconciled_this_call": True,
            })
        else:
            # The closed table's own last row: a status outside the
            # ten-member enumeration entirely (or absent) is dispatched as
            # non-terminal -- validate_record's own cases could not judge
            # its terminality either, so this is what judges it.
            raise StaleJobRecordError(
                f"job {record.get('job_id')!r} has status {status!r}, which is outside the "
                f"closed job-status enumeration this generation recognises -- "
                f"`{_abandon_command(path.stem, root)}` marks it FAILED",
                evidence={"job_id": record.get("job_id"), "status": status,
                          "clearing_command": _abandon_command(path.stem, root)},
            )
    # Notifications (D13): re-derive the events a dead Controller may have
    # failed to enqueue. Enqueue-only; never raises.
    _recover_merge_notices(managed_repo, runtime)
    _recover_job_notices(results, runtime, managed_repo)
    return results


# ---------------------------------------------------------------------------
# The apply relaunch bound's job history (automatic-lifecycle-orchestration
# CP4B, "Where the job history comes from").
# ---------------------------------------------------------------------------

_APPLYING_REVIEW_FEEDBACK = "APPLYING_REVIEW_FEEDBACK"
_APPLY_IMPLEMENTATION_REVIEW = "/apply-implementation-review"

#: `reconciliation_evidence.code` of a record whose worker never started --
#: no process ever touched the bundle, so the relaunch bound never counts it.
WORKER_NOT_STARTED_CODE = "WorkerNotStarted"


def _launched_apply_job_view(
    record: Any, target_repo: str, work_item_id: str,
) -> tuple[tuple[str, str], evidence.LaunchedJobView] | None:
    """``((created_at, job_id), view)`` when ``record`` is a candidate J
    for :func:`last_launched_apply_job_view`, else ``None`` -- never
    raises. A candidate is a JSON object for this target and work item,
    whose status is terminal, which reached ``LAUNCHED`` (it carries
    ``expected_transition``) from ``APPLYING_REVIEW_FEEDBACK`` with the
    ``/apply-implementation-review`` token, whose worker was not recorded
    as never started, and which carries every field read here. A missing
    ``pre_state.bundle_manifest_bundle_id`` (a record written before CP2)
    reads as ``None``, which the bound counts as the same bundle (fail
    closed) -- never as a reason to skip the record."""
    if not isinstance(record, dict):
        return None
    if record.get("target_repo") != target_repo or record.get("work_item_id") != work_item_id:
        return None
    status = record.get("status")
    if not isinstance(status, str) or status not in TERMINAL_STATUSES:
        return None
    expected_transition = record.get("expected_transition")
    if not isinstance(expected_transition, dict) or expected_transition.get("from") != _APPLYING_REVIEW_FEEDBACK:
        return None
    selected_action = record.get("selected_action")
    command = selected_action.get("command") if isinstance(selected_action, dict) else None
    if not isinstance(command, str) or not command.split() or command.split()[0] != _APPLY_IMPLEMENTATION_REVIEW:
        return None
    reconciliation_evidence = record.get("reconciliation_evidence")
    if isinstance(reconciliation_evidence, dict) and reconciliation_evidence.get("code") == WORKER_NOT_STARTED_CODE:
        return None
    job_id = record.get("job_id")
    created_at = record.get("created_at")
    pre_state = record.get("pre_state")
    if not isinstance(job_id, str) or not isinstance(created_at, str) or not isinstance(pre_state, dict):
        return None
    bundle_id = pre_state.get("bundle_manifest_bundle_id")
    return (created_at, job_id), evidence.LaunchedJobView(
        job_id=job_id, command=_APPLY_IMPLEMENTATION_REVIEW, from_phase=_APPLYING_REVIEW_FEEDBACK,
        status=status, pre_bundle_manifest_bundle_id=bundle_id if isinstance(bundle_id, str) else None,
    )


def last_launched_apply_job_view(
    runtime_root: Path, target_root: Path, work_item_id: str | None,
) -> evidence.LaunchedJobView | None:
    """J for the apply relaunch bound (``evidence.relaunch_bound_applies``):
    the most recent (by ``created_at``, then ``job_id``) **terminal**
    ``/apply-implementation-review`` record this Controller launched for
    ``work_item_id`` against ``target_root`` from ``APPLYING_REVIEW_FEEDBACK``
    (:func:`_launched_apply_job_view`), or ``None``. A non-terminal record
    is never J, and a ``WorkerNotStarted`` record is skipped, so an earlier
    attempt behind it still counts.

    Reads tolerantly, over the same non-recursive ``jobs/*.json`` scan
    :func:`resume` makes, and never raises on a job file: a file that does
    not read or parse as a JSON object, another target's record (including
    a record whose ``target_repo`` is ``null``), and a record missing a
    field it reads are all skipped -- so ``explain`` still reports its
    decision while such a file is on disk."""
    if work_item_id is None:
        return None
    jobs_dir = Path(runtime_root) / "jobs"
    try:
        paths = sorted(jobs_dir.glob("*.json")) if jobs_dir.is_dir() else []
    except OSError:
        return None
    target_repo = str(target_root)
    best: tuple[tuple[str, str], evidence.LaunchedJobView] | None = None
    for path in paths:
        if not _is_regular_job_file(path):
            continue  # never opened: a FIFO would block (CP5)
        try:
            record = json.loads(path.read_text())
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            continue
        candidate = _launched_apply_job_view(record, target_repo, work_item_id)
        if candidate is not None and (best is None or candidate[0] > best[0]):
            best = candidate
    return best[1] if best is not None else None


# ---------------------------------------------------------------------------
# Worker lifecycle and concurrency (automatic-lifecycle-orchestration CP5,
# "Concurrency and worker lifecycle"): the lifecycle lock's refusal text,
# the pending-reconciliation scan, the liveness hold `resume` applies, and
# `resume --abandon`.
# ---------------------------------------------------------------------------

#: `reconciliation_evidence.code` of a record `resume --abandon` disposed of.
OPERATOR_ABANDONED_CODE = "OperatorAbandoned"

#: `reconciliation_evidence.code` of a record `resume` persisted `FAILED`
#: because it could not be reconciled after its worker definitively ended.
UNRECONCILABLE_JOB_CODE = "UnreconcilableJobError"

#: `resume_marked.outcome` for a `LAUNCHED` record `resume` left alone
#: because its recorded worker may still run (`cli.cmd_resume` exits 45).
RESUME_WORKER_ACTIVE = "worker_active"
RESUME_WORKER_UNVERIFIABLE = "worker_unverifiable"
#: ``resume_marked.outcome`` for a record `resume` left alone because a
#: process its job owns is still running (plan E, worker-lifecycle-ownership
#: CP5; ``cli.cmd_resume`` exits 45).
RESUME_OWNED_WORK_ACTIVE = "owned_work_active"
#: Every ``resume_marked.outcome`` of a record held for a live (or
#: undecidable) worker or owned process.
RESUME_HELD_OUTCOMES = (RESUME_WORKER_ACTIVE, RESUME_WORKER_UNVERIFIABLE, RESUME_OWNED_WORK_ACTIVE)

_JOB_ENTRY_REGULAR = "regular"
_JOB_ENTRY_VANISHED = "vanished"
_JOB_ENTRY_OTHER = "other"


def _job_file_paths(runtime_root: Path) -> list[Path]:
    """The one scan every job-file reader makes: ``sorted(<runtime>/jobs/
    .glob("*.json"))``. It is not recursive, so ``jobs/abandoned/`` (whose
    copies are unparseable by construction) is outside it."""
    jobs_dir = Path(runtime_root) / "jobs"
    return sorted(jobs_dir.glob("*.json")) if jobs_dir.is_dir() else []


def _job_entry_kind(path: Path) -> str:
    """``lstat`` before anything opens a job entry (round 1's O2 of the
    manual external plan review): a regular file, an entry that vanished,
    or anything else -- a symlink, directory, FIFO or other special file,
    which is never opened (a FIFO would block the reader) and which
    ``--abandon`` never replaces."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return _JOB_ENTRY_VANISHED
    except OSError:
        return _JOB_ENTRY_OTHER
    return _JOB_ENTRY_REGULAR if stat.S_ISREG(mode) else _JOB_ENTRY_OTHER


def _is_regular_job_file(path: Path) -> bool:
    return _job_entry_kind(path) == _JOB_ENTRY_REGULAR


def _resume_command(root: Path, runtime_root: Path | None = None) -> str:
    """``resume``'s hint for ``root``. With ``runtime_root`` (the
    ``status``/``inspect``/``explain``/``follow`` activity hint,
    :func:`controller.observe.resume_command`) it carries ``--runtime-dir``,
    exactly as :func:`follow_command` does."""
    if runtime_root is None:
        return f"workflow-controller resume {root}"
    return f"workflow-controller --runtime-dir {runtime_root} resume {root}"


def follow_command(runtime_root: Path, root: Path) -> str:
    """The command that follows ``root``'s active run or orphaned worker
    (``workflow-controller-release-runtime-observability`` CP6) -- the hint
    every exit-45 and orphan message carries."""
    return f"workflow-controller --runtime-dir {runtime_root} follow {root}"


def _abandon_command(job_id: str, root: Path, *, acknowledge: bool = False) -> str:
    flag = " --acknowledge-unverifiable-worker" if acknowledge else ""
    return f"workflow-controller resume --abandon {job_id}{flag} {root}"


def _manual_removal(path: Path) -> str:
    return f"remove {path} by hand"


def _unreadable_clearing(path: Path) -> str:
    """The clearing command for a regular job file whose bytes cannot be
    read (after a permissions change, say): ``--abandon`` cannot set
    unreadable bytes aside, so only a human clears it."""
    return f"make {path} readable again, or remove it by hand"


def _newer_generation(record: Mapping, identity: Any) -> int | None:
    """The record's ``controller_generation`` when it is an integer newer
    than the running Controller's (``validate_record`` case 1,
    ``newer_controller_generation``), else ``None``."""
    recorded, running = record.get("controller_generation"), identity.generation
    if (isinstance(recorded, int) and not isinstance(recorded, bool) and isinstance(running, int)
            and recorded > running):
        return recorded
    return None


def _newer_generation_clearing(generation: int, root: Path) -> str:
    return f"{_resume_command(root)}, run by Controller generation {generation}"


def _invalid_record_clearing_command(record: Mapping, validity: Validity, stem: str, root: Path) -> str:
    """The sentence ``resume``'s ``StaleJobRecordError`` for a non-terminal
    record ends with: ``--abandon``, except for a newer generation's record,
    which that generation's own ``resume`` clears."""
    if validity.reason == "newer_controller_generation":
        generation = record.get("controller_generation")
        return (f"it belongs to Controller generation {generation}, newer than this one, and is left "
                f"untouched: `{_newer_generation_clearing(generation, root)}` clears it")
    return f"`{_abandon_command(stem, root)}` marks it FAILED"


@dataclasses.dataclass(frozen=True)
class PendingJob:
    """One job file pending reconciliation for a target: its ``job_id``
    (the file stem), its ``status`` (``None`` for a file that is unreadable
    or not a JSON object, or whose status is not a string), the command
    that clears it, and why it is pending."""

    job_id: str
    status: str | None
    clearing_command: str
    reason: str

    def to_dict(self) -> dict:
        return {"job_id": self.job_id, "status": self.status, "clearing_command": self.clearing_command}


def _validity_or_none(record: Mapping, managed_repo: Any, identity: Any) -> Validity | None:
    """``validate_record`` for a report, never raising on a job file's own
    content (``None`` when a malformed field made it raise)."""
    try:
        return validate_record(record, managed_repo=managed_repo, identity=identity)
    except (AttributeError, TypeError, ValueError, KeyError, OSError):
        return None


def _pending_record(record: dict, stem: str, managed_repo: Any, identity: Any) -> PendingJob:
    root = managed_repo.root
    status = record.get("status")
    status_str = status if isinstance(status, str) else None
    generation = _newer_generation(record, identity)
    if generation is not None:
        return PendingJob(stem, status_str, _newer_generation_clearing(generation, root),
                          f"written by Controller generation {generation}, newer than this one; that "
                          f"generation's own `resume` clears it")
    validity = _validity_or_none(record, managed_repo, identity)
    if validity is None or not validity.valid:
        why = "its fields could not be read" if validity is None else validity.reason
        return PendingJob(stem, status_str, _abandon_command(stem, root),
                          f"`resume` cannot reconcile it ({why})")
    if status_str not in NON_TERMINAL_STATUSES:
        return PendingJob(stem, status_str, _abandon_command(stem, root),
                          f"its status {status!r} is outside the job-status enumeration")
    if "worker_state" in record and status_str in (STATUS_LAUNCHED, STATUS_COMPLETED):
        # Worker-lifecycle-ownership CP5: what the pending job is doing.
        return PendingJob(stem, status_str, _resume_command(root), _pending_activity(record, root))
    return PendingJob(stem, status_str, _resume_command(root), "not yet reconciled")


def pending_reconciliation_jobs(runtime_root: Path, managed_repo: Any, identity: Any) -> list[PendingJob]:
    """Every job file ``resume`` would reconcile or raise on for
    ``managed_repo`` -- the one read-only scan behind ``execute_step``'s
    :class:`~controller.errors.PendingJobReconciliationError` refusal and
    behind ``explain``'s pending report. Never raises on a job file, and
    writes nothing.

    Pending, over the non-recursive ``jobs/*.json`` scan ``resume`` makes:

    - a record whose ``target_repo`` is this target and whose status is not
      terminal: ``PLANNED``, ``LAUNCHED``, ``COMPLETED``, or a status
      outside the enumeration (which ``resume`` raises on);
    - any entry that does not parse as a JSON object: its target cannot be
      read, and it could be this target's ``LAUNCHED`` record (fail
      closed);
    - any regular file that cannot be read at all (cleared by hand, because
      ``--abandon`` cannot set unreadable bytes aside);
    - any entry that is not a regular file (never opened; cleared by hand,
      because ``--abandon`` replaces only regular files).

    Each carries its clearing command: ``resume`` for a record ``resume``
    can reconcile; ``resume --abandon JOB_ID`` for one it cannot (an
    unparseable file, a record failing ``validate_record``, an unknown
    status); for a newer generation's record, that generation's own
    ``resume``; by hand for the two kinds of entry above."""
    root = managed_repo.root
    target_repo = str(root)
    pending: list[PendingJob] = []
    for path in _job_file_paths(runtime_root):
        kind = _job_entry_kind(path)
        if kind == _JOB_ENTRY_VANISHED:
            continue
        if kind != _JOB_ENTRY_REGULAR:
            pending.append(PendingJob(path.stem, None, _manual_removal(path),
                                      "not a regular file: it is never opened, and `resume --abandon` "
                                      "replaces only regular files"))
            continue
        try:
            record = json.loads(path.read_text())
        except (UnicodeDecodeError, ValueError, RecursionError):
            record = None
            parsed = False
        except OSError as exc:
            pending.append(PendingJob(path.stem, None, _unreadable_clearing(path),
                                      f"it cannot be read ({exc}), and `resume --abandon` cannot set "
                                      "unreadable bytes aside (it could be this target's record)"))
            continue
        else:
            parsed = isinstance(record, dict)
        if not parsed:
            pending.append(PendingJob(path.stem, None, _abandon_command(path.stem, root),
                                      "it does not parse as a JSON object, so its target cannot be read "
                                      "(it could be this target's record)"))
            continue
        if record.get("target_repo") != target_repo:
            continue
        status = record.get("status")
        if isinstance(status, str) and status in TERMINAL_STATUSES:
            continue
        pending.append(_pending_record(record, path.stem, managed_repo, identity))
    return pending


def _refuse_pending_reconciliation(runtime_root: Path, managed_repo: Any, identity: Any) -> None:
    """``execute_step``'s refusal, under the lock and before deciding: no
    launch over an unreconciled job, so a ``LAUNCHED`` record left by a
    Controller that died can never be silently replaced by a second
    worker."""
    pending = pending_reconciliation_jobs(runtime_root, managed_repo, identity)
    if not pending:
        return
    listed = "; ".join(
        f"job {entry.job_id} ({entry.status or 'unreadable'}: {entry.reason}) -- clear it with "
        f"`{entry.clearing_command}`"
        for entry in pending
    )
    raise PendingJobReconciliationError(
        f"refusing to decide or launch for {managed_repo.root}: {len(pending)} earlier job file(s) "
        f"are pending reconciliation, and `step`/`run` refuse until each is cleared -- {listed}",
        evidence={"pending_jobs": [entry.to_dict() for entry in pending]},
    )


_OTHER_HOLDER_SENTENCE = (
    "Any holder those commands name that is not a recorded worker is that job's recorded stdin anchor "
    "(worker_anchor), which holds the lock for the job's whole owned lifetime -- while the worker waits "
    "on background work and while owned processes drain -- or a member of the worker's own process "
    "group; a tool process the worker started never receives the descriptor. The lock is released "
    "only when the job's owned work has ended."
)


def _active_guidance(job_id: Any, assessment: worker.LivenessAssessment, root: Path, *,
                     then: str | None = None, followed: bool = False) -> str:
    """What to do about an ``active`` recorded worker (round 1's O3 of the
    manual external plan review): the process group to end when the
    recorded leader itself was matched; the members too, when that leader is
    a zombie. ``then`` is the command to run
    afterwards (``resume`` by default). ``followed``: ``resume`` waits for
    them itself, up to the drain bound."""
    then = then or _resume_command(root)
    pid = pgid = assessment.recorded.get("pid")  # it leads its own group
    process, by_hand = assessment.process, _end_by_hand(assessment)
    if process is not None and process.basis == "member_scan":
        members = ", ".join(str(member) for member in process.members)
        waits = (f" `{_resume_command(root)}` itself waits for them, for at most the drain bound (the "
                 f"`worker.drain_detach_seconds` setting, {worker.DRAIN_DETACH_SECONDS:g} s by default).") if followed else ""
        return (
            f"Job {job_id}'s recorded worker leader (pid {pid}) has ended, but running process(es) {members} are in "
            f"its process group {pgid}. Wait for them, or end that group (`{by_hand}`); then run `{then}`."
            f"{waits}"
        )
    return (
        f"Job {job_id}'s recorded worker is running: pid {pid}, process group {pgid}. Wait for it, or "
        f"end that group (`{by_hand}`); then run `{then}`."
    )


def _is_followed(record: Mapping) -> bool:
    """`resume` re-attaches to this record's worker (a Claude worker with ``worker_state``)."""
    return "worker_state" in record and not _is_codex_owned_record(record)


def _context_text(context: Mapping) -> str:
    return ", ".join(
        f"{field}={context.get(field)!r}" for field in ("hostname", "machine_id", "boot_id", "pid_namespace")
    )


def _unverifiable_guidance(job_id: Any, assessment: worker.LivenessAssessment, root: Path) -> str:
    """What to do about an ``unverifiable`` recorded worker. It names **no**
    process group to end: nothing observable here ties the recorded one to a
    running process."""
    process, command = assessment.process, _abandon_command(job_id, root, acknowledge=True)
    if process is not None and process.basis == "leader_gone":
        # `resume` refuses a record whose root is gone.
        then = _resume_command(root) if root.is_dir() else _abandon_command(job_id, root)
        return (
            f"Job {job_id}'s recorded worker cannot be verified from here: {assessment.reason}. They get no signal. "
            f"Look at them (`ps -o pid,pgid,lstart,args -p {','.join(str(pid) for pid in process.members)}`). When "
            f"they have ended, run `{then}`. If they are not the job's, state so with `{command}`."
        )
    text = (
        f"Job {job_id}'s recorded worker cannot be verified from here: {assessment.reason}. "
        f"Recorded context: {_context_text(assessment.recorded)}; current context: "
        f"{_context_text(assessment.current)}. "
    )
    if assessment.process is not None and assessment.process.basis == "killpg_possibly_live":
        text += "killpg cannot tell a running member of the recorded process group from a zombie. "
    return text + (
        "No process group is named, because the recorded one cannot be tied to anything running here. "
        f"If that worker is gone, state so with `{command}`."
    )


def _launched_worker_records(runtime_root: Path, root: Path) -> list[dict]:
    """This target's ``LAUNCHED`` records carrying a ``worker_process``,
    read tolerantly (for the exit-45 message only)."""
    records = []
    for path in _job_file_paths(runtime_root):
        if not _is_regular_job_file(path):
            continue
        try:
            record = json.loads(path.read_text())
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            continue
        if (isinstance(record, dict) and record.get("target_repo") == str(root)
                and record.get("status") == STATUS_LAUNCHED and isinstance(record.get("worker_process"), dict)):
            records.append(record)
    return records


def _recorded_worker_detail(runtime_root: Path, root: Path) -> tuple[str, list[dict]]:
    """The exit-45 lock-refusal's recorded-worker half: the recorded worker
    pid/pgid only for a ``LAUNCHED`` record whose liveness verdict is
    ``active``; for any other verdict, the processes that surely are the
    job's, or why the recorded group is not named (after a reboot its
    number may name an unrelated live group)."""
    parts: list[str] = []
    recorded: list[dict] = []
    records = _launched_worker_records(runtime_root, root)
    if not records:
        parts.append("No recorded worker process group is named: no LAUNCHED job record for this "
                     "target carries a worker process.")
    for record in records:
        assessment = recorded_worker(record)
        recorded.append({"job_id": record.get("job_id"), "verdict": assessment.verdict})
        if assessment.verdict == worker.ACTIVE:
            parts.append(_active_guidance(record.get("job_id"), assessment, root, followed=_is_followed(record)))
        elif assessment.verdict == worker.UNVERIFIABLE:
            parts.append(_unverifiable_guidance(record.get("job_id"), assessment, root))
        elif entries := _scan_record_owned(record)[0]:
            parts.append(_owned_guidance(record.get("job_id"), entries, root,
                                         resume_ends=_is_codex_owned_record(record)))
        else:
            parts.append(
                f"Job {record.get('job_id')}'s recorded worker process group is not named: its "
                f"liveness verdict is {assessment.verdict} ({assessment.reason}), so its number may "
                f"name an unrelated process group here (for example after a reboot)."
            )
        anchor_sentence = _recorded_anchor_sentence(record, assessment, root, runtime_root)
        if anchor_sentence is not None:
            parts.append(anchor_sentence)
    parts.append(_OTHER_HOLDER_SENTENCE)
    return " ".join(parts), recorded


def _recorded_anchor_sentence(record: Mapping, assessment: worker.LivenessAssessment, root: Path,
                              runtime_root: Path) -> str | None:
    """The exit-45 text for a live recorded stdin anchor (worker-lifecycle-
    ownership CP5, plan E): it holds the lock, and what clears it -- ``resume``
    re-attaches while its worker or owned work lives; otherwise it ends
    itself within the orphan lifetime of its last owned process."""
    anchor = record.get("worker_anchor")
    state, job_id = worker.recorded_anchor_state(record), record.get("job_id")
    if state == worker.NOT_LIVE:
        return None
    if state == worker.POSSIBLY_LIVE:
        pid = anchor.get("pid") if isinstance(anchor, Mapping) else None
        return (f"Job {job_id}'s recorded stdin anchor (pid {pid!r}) cannot be verified from here and may hold the "
                f"lock. {_anchor_end()} Then run this again.")
    head = f"Job {job_id}'s stdin anchor (pid {anchor.get('pid')}) holds the lock"
    supervisor, holders = supervisor_probe(runtime_root, record)
    if supervisor == SUPERVISOR_ATTACHED:
        return (f"{head}, and a Controller (pid {', '.join(str(pid) for pid in holders)}) is attached to "
                f"the job, supervising it.")
    entries, _verifiable = _scan_record_owned(record) if "worker_state" in record else ([], True)
    if assessment.verdict == worker.UNVERIFIABLE:
        return f"{head}, and no Controller is attached. {_anchor_end()}"
    if assessment.verdict != worker.INACTIVE or entries:
        return (f"{head} for the job's owned lifetime, and no Controller is attached: "
                f"`{_resume_command(root)}` re-attaches to it.")
    return (f"{head}; its worker and owned work have ended, so it ends itself within "
            f"{int(anchor_orphan_seconds())} s of its last owned process, or `{_resume_command(root)}` ends it now.")


def _waiting_run(runtime_root: Path, root: Path) -> tuple[str, dict] | None:
    """The live ``run`` that holds ``root``'s lifecycle lock while it waits
    at a gate (checks, merge or release), as ``(run_id, its last "waiting"
    event)``, or ``None``. Read tolerantly, for the exit-45 message only: a
    run counts when its record is ``running`` for this target, its recorded
    Controller process is alive, is not this one and is a taker of the
    lifecycle lock (``/proc/locks``), and the last event of its log is the
    ``waiting`` event."""
    try:
        paths = sorted((Path(runtime_root) / "runs").glob("*.json"))
    except OSError:
        return None
    holders = lock.lifecycle_lock_holders(root)
    for path in paths:
        try:
            record = json.loads(path.read_text())
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            continue
        if not (isinstance(record, dict) and runtime.plain_name(record.get("run_id"))
                and record.get("state") == RUN_STATE_RUNNING and record.get("target_repo") == str(root)):
            continue
        process = record.get("controller_process")
        pid = process.get("pid") if isinstance(process, Mapping) else None
        if pid == os.getpid() or pid not in holders or not (isinstance(process, Mapping)
                                      and worker.identity_alive(pid, process.get("start_ticks")) is True):
            continue
        try:
            lines = (Path(runtime_root) / "runs" / record["run_id"] / "events.jsonl").read_text().splitlines()
            last = json.loads(lines[-1])
        except (OSError, UnicodeDecodeError, ValueError, IndexError, RecursionError):
            continue
        if isinstance(last, dict) and last.get("event") == "waiting":
            return record["run_id"], last
    return None


def _acquire_lifecycle_lock(runtime_root: Path, managed_repo: Any) -> lock.LifecycleLock:
    """``lock.acquire_lifecycle_lock`` for ``managed_repo``, with the exit-45
    refusal's message completed from this Controller's own job records:
    the lock path and how to find every holder (``lock``'s own text), the
    recorded worker's pid/pgid only when its verdict is ``active``, and
    the "any other holder is the recorded anchor or a group member" sentence."""
    try:
        return lock.acquire_lifecycle_lock(managed_repo.root)
    except LifecycleWorkerActiveError as exc:
        waiting = _waiting_run(runtime_root, managed_repo.root)
        if waiting is not None:
            run_id, event = waiting
            # The holder is the user's own waiting `run`, not a worker.
            raise LifecycleWorkerActiveError(
                f"{exc.message}. Run {run_id} holds it: it is waiting at {event.get('gate')} until "
                f"{event.get('deadline')} (for checks, the merge or the release), and no worker is running. "
                f"Wait for it, or press Ctrl-C in that run (the next step continues from the binding's last "
                f"state). Follow it: `{follow_command(runtime_root, managed_repo.root)}`",
                evidence={**exc.evidence, "recorded_workers": [], "waiting_run": run_id},
            ) from exc
        detail, recorded = _recorded_worker_detail(runtime_root, managed_repo.root)
        raise LifecycleWorkerActiveError(
            f"{exc.message}. {detail} Follow it: `{follow_command(runtime_root, managed_repo.root)}`",
            evidence={**exc.evidence, "recorded_workers": recorded},
        ) from exc


def _worker_liveness_hold(record: JobRecord, root: Path) -> JobRecord | None:
    """``resume``'s second, independent check for a ``LAUNCHED`` record
    carrying ``worker_process`` (the lock is the first): ``None`` when its
    verdict is ``inactive`` (reconcile it), else the record, unchanged on
    disk, with ``resume_marked`` naming the ``worker_active`` or
    ``worker_unverifiable`` outcome. A record without ``worker_process``
    reconciles exactly as before."""
    worker_process = record.get("worker_process")
    if worker_process is None:
        return None
    assessment = recorded_worker(record)
    if assessment.verdict == worker.INACTIVE:
        return None
    job_id = record.get("job_id")
    if assessment.verdict == worker.UNVERIFIABLE and "worker_state" in record:
        entries, _verifiable = _scan_record_owned(record)
        if entries:  # what carries the mark of the job is its own, whatever the block of its worker says
            return _owned_hold(record, entries, root, ended=False)
    if assessment.verdict == worker.ACTIVE:
        outcome = RESUME_WORKER_ACTIVE
        reason = _active_guidance(job_id, assessment, root, followed=_is_followed(record))
    else:
        outcome, reason = RESUME_WORKER_UNVERIFIABLE, _unverifiable_guidance(job_id, assessment, root)
    return {**record, "resume_marked": {"outcome": outcome, "reason": reason, "liveness": assessment.to_dict()}}


def _owned_guidance(job_id: Any, entries: list[dict], root: Path, *, then: str | None = None,
                    resume_ends: bool = False, ended: bool = True) -> str:
    """What to do about a job whose owned processes still run (plan E):
    each pid with its command line, and the two ways on (``then``, the
    command to run afterwards: ``resume`` by default). ``resume_ends`` is a Codex worker's record,
    whose orphan ``resume`` ends (H4c2, D7): the worker may not have ended, and ``resume`` is the way on."""
    listed = ", ".join(f"pid {entry.get('pid')} ({entry.get('cmdline') or 'command line unreadable'})"
                       for entry in entries)
    pids = " ".join(str(entry.get("pid")) for entry in entries)
    if resume_ends:
        return (
            f"Job {job_id}'s {len(entries)} process(es) it owns are still running: {listed}. "
            f"`{_resume_command(root)}` ends them (it ends a Codex worker it finds); or end them yourself "
            f"(`kill {pids}`) and then run `{then or _resume_command(root)}`."
        )
    head = f"Job {job_id}'s worker has ended, but" if ended else f"Job {job_id}'s worker cannot be verified, and"
    return (
        f"{head} {len(entries)} process(es) it owns are still running: "
        f"{listed}. Wait for them, or end them (`kill {pids}`); then run `{then or _resume_command(root)}`."
    )


def _scan_record_owned(record: Mapping) -> tuple[list[dict], bool]:
    """:func:`worker.scan_recorded_owned_processes` for ``record``."""
    worker_state = record.get("worker_state") if isinstance(record.get("worker_state"), Mapping) else {}
    owned = worker_state.get("owned_processes")
    tag = record.get("ownership_tag")
    entries, verifiable = worker.scan_recorded_owned_processes(
        ownership_tag=tag if isinstance(tag, str) and tag else None,
        worker_process=record.get("worker_process") if isinstance(record.get("worker_process"), Mapping) else None,
        anchor=record.get("worker_anchor") if isinstance(record.get("worker_anchor"), Mapping) else None,
        owned_processes=owned if isinstance(owned, list) else (),
    )
    regeneration = record.get("regeneration") if isinstance(record.get("regeneration"), Mapping) else {}
    run_tag = regeneration.get("ownership_tag")
    if isinstance(run_tag, str) and run_tag:
        # I2 of the h4e3b review: the guarded generator run carries a tag of its own, recorded before it starts.
        more, more_verifiable = worker.scan_recorded_owned_processes(
            ownership_tag=run_tag, worker_process=None, anchor=None, owned_processes=())
        seen = {entry["pid"] for entry in entries}
        entries = entries + [entry for entry in more if entry["pid"] not in seen]
        verifiable = verifiable and more_verifiable
    return entries, verifiable


def _owned_hold(record: JobRecord, entries: list[dict], root: Path, *, ended: bool = True) -> JobRecord:
    return {**record, "resume_marked": {"outcome": RESUME_OWNED_WORK_ACTIVE,
                                        "reason": _owned_guidance(record.get("job_id"), entries, root, ended=ended),
                                        "owned_processes": entries}}


def _owned_work_hold(record: JobRecord, root: Path) -> JobRecord | None:
    """``resume``'s ownership hold (worker-lifecycle-ownership CP5, plan E;
    ``_worker_liveness_hold`` generalised): ``None`` when the record may be
    reconciled, else the record, unchanged on disk, with ``resume_marked``
    naming why not.

    A record without ``worker_state`` (1.2.x or earlier, I9) is judged
    exactly as before: a ``LAUNCHED`` one by its recorded worker's liveness
    verdict, a ``COMPLETED`` one not at all. A record with it -- ``LAUNCHED``
    or ``COMPLETED`` (D7) -- is held while its recorded worker is ``active``
    or ``unverifiable``, while any process its job owns is alive (the
    worker's recorded group, the ownership tag, the recorded
    ``owned_processes`` whose identity still matches; recognised daemons
    excluded), or while that scan is unverifiable. A live anchor alone is
    not owned work: ``resume``'s phase 1 disposes of it."""
    if "worker_state" not in record:
        return _worker_liveness_hold(record, root) if record.get("status") == STATUS_LAUNCHED else None
    held = _worker_liveness_hold(record, root)
    if held is not None:
        return held
    job_id = record.get("job_id")
    entries, verifiable = _scan_record_owned(record)
    if entries:
        return _owned_hold(record, entries, root)
    if not verifiable:
        return {**record, "resume_marked": {
            "outcome": RESUME_WORKER_UNVERIFIABLE,
            "reason": (f"Job {job_id}'s owned processes cannot be verified from here: /proc could not be "
                       f"listed or belongs to another pid namespace, or a same-uid process's stat could not be read, "
                       f"so none is assumed gone. "
                       f"Run `{_resume_command(root)}` again once /proc is readable. If they are gone, state so with "
                       f"`{_abandon_command(job_id, root, acknowledge=True)}`."),
        }}
    return None


def _pending_activity(record: JobRecord, root: Path) -> str:
    """``pending_reconciliation_jobs``' reason for a record carrying
    ``worker_state`` (plan E): what its worker or owned work is doing."""
    held = _owned_work_hold(record, root)
    if held is not None:
        return f"not yet reconciled, and held: {held['resume_marked']['reason']}"
    state = (record.get("worker_state") or {}).get("state") if isinstance(record.get("worker_state"), Mapping) \
        else None
    return f"not yet reconciled (worker_state {state}; no worker or owned process is running)"


# ---------------------------------------------------------------------------
# `resume`'s and `--abandon`'s phase 1: supervision before the lifecycle
# lock (worker-lifecycle-ownership CP5, plan E).
# ---------------------------------------------------------------------------


def _read_job_record(path: Path) -> dict | None:
    """A regular job file's record, or ``None`` when it is not a regular
    file, cannot be read, or is not a JSON object (phase 2 reports those)."""
    if not _is_regular_job_file(path):
        return None
    try:
        record = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _supervision_candidate(path: Path, managed_repo: Any, identity: Any, *, valid: bool = True) -> dict | None:
    """The record at ``path`` when phase 1 considers it: this target's,
    named by its own file, ``LAUNCHED`` or ``COMPLETED`` (non-terminal
    for ``--abandon``, ``valid=False``), carrying ``worker_state`` (I9:
    a legacy record goes straight to phase 2), and -- for ``resume`` --
    passing :func:`validate_record` (phase 2 raises on one that does not)."""
    record = _read_job_record(path)
    if record is None or record.get("target_repo") != str(managed_repo.root) or record.get("job_id") != path.stem \
            or "worker_state" not in record:
        return None
    status = record.get("status")
    if valid:
        if status not in (STATUS_LAUNCHED, STATUS_COMPLETED):
            return None
        validity = _validity_or_none(record, managed_repo, identity)
        if validity is None or not validity.valid:
            return None
    elif record.get("schema_version") != SCHEMA_VERSION or not isinstance(status, str) \
            or status in TERMINAL_STATUSES or _newer_generation(record, identity) is not None:
        return None
    return record


def _supervise_records(managed_repo: Any, *, identity: Any, runtime_root: Path,
                       drain_detach_seconds: float | None = None) -> None:
    """Phase 1 of :func:`resume`: under each candidate job's supervisor lock
    (never the lifecycle lock), :func:`_supervise_record`. Only one job per
    target can have held the lifecycle lock at a time, so at most one is
    actually re-attached to."""
    for path in _job_file_paths(runtime_root):
        candidate = _supervision_candidate(path, managed_repo, identity)
        if candidate is not None and not _is_codex_owned_record(candidate):
            _supervise_record(managed_repo, identity=identity, runtime_root=runtime_root, path=path,
                              drain_detach_seconds=drain_detach_seconds)


def _supervise_record(managed_repo: Any, *, identity: Any, runtime_root: Path, path: Path,
                      drain_detach_seconds: float | None = None) -> None:
    """One phase-1 record, under its supervisor lock (plan E, "Re-attach").
    Another Controller attached -> exit 45 naming it, nothing touched. A
    ``COMPLETED`` record is left to phase 2. A ``LAUNCHED`` one:

    - with no recorded worker (a Controller lost between spawn and the
      ``on_spawn`` flush): a live process carrying the job's tag is exit 45,
      naming it and the by-hand remedy; with none, phase 2 fails it closed;
    - a recorded worker that has ended while processes that cannot be judged
      run in its group: exit 45, and the anchor, which holds the lifecycle
      lock, goes on;
    - a recorded worker whose liveness is otherwise ``unverifiable``: phase 2
      holds it;
    - a stdin anchor that cannot be judged, or a live worker whose anchor
      is missing or gone: exit 45, before anything is followed;
    - the worker alive, or gone with ``ending_offset`` recorded (a
      supervisor ended the session): re-attach, follow it to its end, drain,
      end the anchor, flush ``ENDED`` and ``COMPLETED`` with the stream's
      classification (exit status unknown);
    - the worker gone with no ``ending_offset``: no re-attach -- drain its
      owned work with the same bound, end the anchor, and leave the record
      to phase 2's fail-closed ``_reconcile_launched`` (I7).

    A drain that outlives ``drain_detach_seconds`` (``None``:
    :data:`worker.DRAIN_DETACH_SECONDS`) detaches as
    ``execute_step`` does: ``drain_detached_at`` and
    ``worker_drain_detached`` are written, the supervisor lock released and
    :class:`~controller.errors.OwnedWorkDetachedError` raised (exit 45)."""
    root = managed_repo.root
    job_id = path.stem
    candidate = _supervision_candidate(path, managed_repo, identity) or {}
    with _supervisor_lock(runtime_root, job_id, record=candidate, nothing_done="nothing was reconciled"):
        record = _supervision_candidate(path, managed_repo, identity)
        if record is None or record.get("status") != STATUS_LAUNCHED:
            return
        worker_process = record.get("worker_process")
        if not isinstance(worker_process, Mapping):
            _refuse_unrecorded_worker(record, root)
            found = _job_processes(record)
            if found.assessment is None and found.anchor == worker.POSSIBLY_LIVE:
                _refuse_unusable_anchor(record, found, root, runtime_root, alive=False)
            return
        streams = record.get("worker_streams") if isinstance(record.get("worker_streams"), Mapping) else {}
        if not isinstance(streams.get("stdout_path"), str) or not isinstance(streams.get("stderr_path"), str):
            return
        found = _job_processes(record)
        _refuse_unjudged_group(record, found, root)
        if found.assessment.verdict == worker.UNVERIFIABLE:
            return
        alive = found.leader_runs
        _refuse_unusable_anchor(record, found, root, runtime_root, alive=alive)
        if found.undecided is not None and not found.run:
            return
        _reattach(runtime_root, root, record, streams, classify=alive or record.get("ending_offset") is not None,
                  drain_detach_seconds=drain_detach_seconds, alive=alive)


def _refuse_unjudged_group(record: JobRecord, found: _JobProcesses, root: Path) -> None:
    """Exit 45 before anything is waited for or signalled while processes that may be the job's run in the group of a
    worker that has ended."""
    assessment = found.assessment
    process = assessment.process
    if assessment.verdict != worker.UNVERIFIABLE or process is None or process.basis != "leader_gone":
        return
    job_id = record.get("job_id")
    guidance = (_owned_guidance(job_id, found.entries, root, ended=False) if found.entries
                else _undecided_guidance(record, found, root))
    raise LifecycleWorkerUnverifiableError(
        f"job {job_id} was not followed and nothing was reconciled. {guidance}",
        evidence={"job_id": job_id, "worker_liveness": found.liveness(), "owned_processes": found.entries})


def _refuse_unusable_anchor(record: JobRecord, found: _JobProcesses, root: Path, runtime_root: Path, *,
                            alive: bool) -> None:
    """Exit 45 before anything is followed when the job's stdin anchor cannot be judged, or when the worker is
    ``alive`` and its anchor is missing or gone: without an anchor to signal, the worker's stdin stays open and its
    session does not end. Nothing is signalled."""
    if found.anchor == worker.LIVE or (found.anchor == worker.NOT_LIVE and not alive):
        return
    job_id, anchor = record.get("job_id"), record.get("worker_anchor")
    shown = f"stdin anchor (pid {anchor.get('pid')!r})" if isinstance(anchor, Mapping) else "stdin anchor"
    if found.anchor == worker.NOT_LIVE:
        why = f"{shown} is not running or not recorded"
    elif isinstance(anchor, Mapping) and not worker.start_recorded(anchor):
        why = (f"{shown} was recorded without its start time: the process with that number may be another program's "
               f"and gets no signal")
    else:
        why = f"{shown} cannot be judged from its record and gets no signal"
    evidence = {"job_id": job_id, "worker_anchor": dict(anchor) if isinstance(anchor, Mapping) else anchor,
                "worker_liveness": found.liveness()}
    head = f"job {job_id}'s {why}, so the job was not followed and nothing was reconciled. "
    if not alive:
        raise LifecycleWorkerUnverifiableError(
            f"{head}{_anchor_end()} {_after_the_anchor(job_id, root)}", evidence=evidence)
    raise LifecycleWorkerUnverifiableError(
        head + _let_it_finish(record, root, runtime_root, anchor=found.anchor), evidence=evidence)


def _let_it_finish(record: Mapping, root: Path, runtime_root: Path, *, anchor: str) -> str:
    """What to do about a worker that surely is the job's and that cannot be followed. The command that ends it is
    named only while the recorded leader is matched at this moment."""
    text = (f"Its worker may still be doing good work: watch its log with "
            f"`{follow_command(runtime_root, root)}` and let its turn finish")
    assessment = recorded_worker(record)
    then = f"run `{_resume_command(root)}`"
    if anchor == worker.POSSIBLY_LIVE:
        then = f"wait up to {int(anchor_orphan_seconds())} s, in which the anchor ends itself, and {then}"
    if assessment is None or assessment.verdict != worker.ACTIVE:
        return f"{text}; then {then}"
    return (f"{text}. It does not end by itself then, because its input stays open: when its turn has finished, or to "
            f"stop it now, end it (`{_end_by_hand(assessment)}`); then {then}")


def _refuse_unrecorded_worker(record: JobRecord, root: Path) -> None:
    """A ``STARTING`` record with no recorded worker (plan E, round 2's
    O2): nothing to re-attach to. A live process carrying its tag is exit
    45, naming it; with none, phase 2 fails the record closed."""
    tag = record.get("ownership_tag")
    if not isinstance(tag, str) or not tag:
        return
    entries, _verifiable = worker.scan_recorded_owned_processes(
        ownership_tag=tag, worker_process=None, anchor=None, owned_processes=(),
    )
    if not entries:
        return
    listed = ", ".join(f"pid {entry['pid']} ({entry.get('cmdline') or 'command line unreadable'})"
                       for entry in entries)
    pids = " ".join(str(entry["pid"]) for entry in entries)
    job_id = record.get("job_id")
    raise LifecycleWorkerActiveError(
        f"job {job_id}'s Controller was lost between spawning its worker and recording it, so there is "
        f"nothing to re-attach to, but process(es) carrying its ownership tag are running: {listed}. End "
        f"that worker by hand (`kill {pids}`); its stdin anchor then ends itself within "
        f"{int(anchor_orphan_seconds())} s, and a later `{_resume_command(root)}` reconciles the record "
        f"(fail-closed) -- nothing was reconciled",
        evidence={"job_id": job_id, "tagged_processes": entries},
    )


def anchor_orphan_seconds() -> float:
    """The stdin anchor's orphan lifetime (``controller.anchor``), read at
    call time."""
    return worker.anchor_module.ANCHOR_ORPHAN_SECONDS


def _reattach(runtime_root: Path, root: Path, record: JobRecord, streams: Mapping, *, classify: bool,
              drain_detach_seconds: float | None = None, alive: bool = False) -> None:
    """Run :func:`worker.reattach` for ``record``, persisting each
    ``on_state_change`` exactly as ``execute_step`` does (the record stays
    ``LAUNCHED``), then the drain detach, or ``COMPLETED`` (after
    ``ENDED``) when the stream was classified.

    Usage budget (CP3, D6, R7): for a job found ``alive`` carrying a usage
    token, the reservation is renewed at once -- reviving it if it lapsed
    while no Controller ran -- and then on the renewal timer until the
    re-attachment ends. The ``COMPLETED`` write carries the end figures,
    and the job is then accounted from its reservation (live or lapsed),
    never from the block alone, and marked ``done`` on that record."""
    job_id = record["job_id"]
    current = {"record": record}
    usage_block = record.get("usage") if isinstance(record.get("usage"), Mapping) else None
    ticker = None
    if alive and usage_block is not None and usage_block.get("token") and usage_block.get("accounting") == "open":
        ticker = _usage_ticker(runtime_root, usage_block["token"], _usage_reservation_seconds(record))
        try:
            usage.renew(runtime_root, usage_block["token"], reservation_seconds=_usage_reservation_seconds(record),
                        now=usage_now())
        except Exception as exc:  # noqa: BLE001 -- a renewal never fails the job
            usage.append_event(runtime_root, "usage_renew_failed", now=usage_now(), token=usage_block["token"],
                               reason=f"{type(exc).__name__}: {exc}")
        ticker.start()

    def on_state_change(state: str, details: Mapping) -> None:
        before = current["record"]
        state_changed = (before.get("worker_state") or {}).get("state") != state
        updated = _with_worker_state(before, state, details)
        current["record"] = _persist(runtime_root, job_id, updated, event=_worker_state_event(state),
                                     details=_worker_state_event_details(updated, details,
                                                                         state_changed=state_changed))

    worker_state = record.get("worker_state") if isinstance(record.get("worker_state"), Mapping) else {}
    owned = worker_state.get("owned_processes")
    settled = record.get("settled_wakeups")
    try:
        result = worker.reattach(
            stdout_path=streams["stdout_path"], stderr_path=streams["stderr_path"],
            worker_process=record["worker_process"], anchor=record.get("worker_anchor"),
            ownership_tag=record.get("ownership_tag"), state=worker_state.get("state"),
            owned_processes=owned if isinstance(owned, list) else (),
            owned_processes_seen_count=worker_state.get("owned_processes_seen_count"),
            ending_offset=record.get("ending_offset"),
            wakeup_overdue_declared_at=record.get("wakeup_overdue_declared_at"),
            command_lifecycle_overdue_declared_at=record.get("command_lifecycle_overdue_declared_at"),
            command_lifecycle_overdue_command_uuid=record.get("command_lifecycle_overdue_command_uuid"),
            settled_wakeups=settled if isinstance(settled, list) else (),
            on_state_change=on_state_change, classify=classify, drain_detach_seconds=drain_detach_seconds,
        )
    finally:
        if ticker is not None:
            ticker.stop()
    record = current["record"]
    if isinstance(result, worker.DrainDetached):
        _record_drain_detached(runtime_root, root, job_id, record, result,
                               worker_pid=record["worker_process"].get("pid"))
    if result is None:
        return
    if (record.get("worker_state") or {}).get("state") != worker.ENDED:
        record = _with_worker_state(record, worker.ENDED, {})
    completed_at = _now()
    block = _telemetry_block(record, streams, completed_at=completed_at, reattached=True)
    record = {
        **record,
        "status": STATUS_COMPLETED,
        "worker": _worker_dict(result, stdout_path=streams["stdout_path"], stderr_path=streams["stderr_path"]),
        "worker_outcome": result.outcome,
        "telemetry": block,
        **_worker_usage_fields(streams),
        "updated_at": completed_at,
    }
    first: dict = {}
    last: dict = {}
    if usage_block is not None and usage_block.get("accounting") == "open":
        record["usage"], first, last = _usage_end_block(usage_block, streams["stdout_path"])
    record = _persist(runtime_root, job_id, record, event="completed",
                      details={"outcome": result.outcome, "exit_code": result.returncode, "reattached": True,
                               "telemetry": telemetry.completed_summary(block)})
    if usage_block is not None:
        # This `COMPLETED` record is held under the job's supervisor lock;
        # `resume`'s phase 2 spreads it, the `done` flag included, into the
        # terminal write.
        _usage_account(runtime_root, record, end_readings=list(last.values()), stream_start=first,
                       statuses=TERMINAL_STATUSES | {STATUS_COMPLETED})


def _telemetry_block(record: Mapping, streams: Mapping, *, completed_at: str,
                     spawned_at: str | None = None, reattached: bool = False) -> dict:
    """The completed record's ``telemetry`` block (settings-and-telemetry
    CP3, plan Design C), and the failure boundary (I6): it never raises an
    ``Exception``. A read or computation that fails gives
    :func:`telemetry.failed_block` -- no figures, one ``telemetry_failed``
    problem -- so the completion write it precedes carries the status,
    outcome and event it would carry without telemetry. ``KeyboardInterrupt``
    and ``SystemExit`` are not caught.

    The block is :func:`telemetry.session_block` of the worker's stdout,
    plus ``job_seconds`` (``created_at`` to ``completed_at``),
    ``worker_seconds`` and :func:`telemetry.dimensions`. The worker ran
    from the ``on_spawn`` flush (``spawned_at``; on the re-attach path the
    ``worker_spawned`` event's time, ``None`` when that line is missing) to
    its exit: the drain's ``direct_child_exited_at`` when its process group
    outlived it, else ``completed_at`` live -- ``launch`` returns at the
    exit -- and the stdout's last write on re-attach, where the worker may
    have exited long before this Controller looked."""
    try:
        block = telemetry.session_block(telemetry.read_worker_stdout(streams["stdout_path"]))
        drain = record.get("worker_group_drain")
        exited_at = drain.get("direct_child_exited_at") if isinstance(drain, Mapping) else None
        if reattached:
            events_path = streams.get("events_path")
            if not isinstance(events_path, str) or not events_path:
                events_path = str(Path(streams["stdout_path"]).parent / "events.jsonl")
            spawned_at = telemetry.first_event_time(telemetry.read_events(events_path), "worker_spawned")
            exited_at = exited_at or telemetry.mtime_time(streams["stdout_path"])
        else:
            exited_at = exited_at or completed_at
        block.update(
            job_seconds=telemetry.seconds_between(record.get("created_at"), completed_at),
            worker_seconds=telemetry.seconds_between(spawned_at, exited_at),
            **telemetry.dimensions(record),
        )
        return block
    except Exception as exc:  # the failure boundary: never raised into the completion write
        return telemetry.failed_block(exc)


def _usage_fields(build: Callable[[], "usage_record.UsageRecord"]) -> dict:
    """The ``usage_record`` key of a job record (adapters-1 D6, D9) and its failure boundary: the record is
    advisory data, so a build that raises gives ``usage_record_failed`` with the exception text and the job
    record is otherwise what it would be without the record. ``KeyboardInterrupt`` and ``SystemExit`` are not
    caught."""
    try:
        return {"usage_record": build().to_dict()}
    except Exception as exc:  # noqa: BLE001 -- the failure boundary: never raised into the completion write
        return {"usage_record_failed": f"{type(exc).__name__}: {exc}"}


def _worker_usage_fields(streams: Mapping) -> dict:
    """``usage_record`` of a completed worker job, from its stdout's ``result`` events (the same source as
    its ``telemetry`` block, D9a)."""
    def build() -> "usage_record.UsageRecord":
        data = Path(streams["stdout_path"]).read_bytes()  # the record is independent of the telemetry block
        return usage_record.from_claude_results([entry["event"] for entry in worker_stream.read_stream(data).results])

    return _usage_fields(build)


def _codex_tester_telemetry(record: Mapping, *, seconds: float | None) -> dict:
    """The ``telemetry`` block of a launched Codex tester (C10g-3c2 D7): a session block of no stream, with the
    ``no_stream`` problem ``telemetry.derive_block`` gives a record with none, the job's wall time and the
    dimensions. Its tokens and cost are in the ``usage`` record. Never raises an ``Exception``."""
    try:
        block = worker_stream.session_telemetry([])
        block["problems"] = [{"kind": telemetry.PROBLEM_NO_STREAM, "path": None}]
        block.update(job_seconds=seconds, **telemetry.dimensions(record))
        return block
    except Exception as exc:  # the failure boundary of every telemetry block
        return telemetry.failed_block(exc)


def _review_usage_fields(harness: Any, out: Mapping, *, model: str, wall_ms: int | None) -> dict:
    """``usage_record`` of a review job in which an attempt ran. A Codex review's figures are the rollouts of
    the end-of-job scan (``usage_rollouts``, each root once whatever the retry did); a Claude review's are the
    attempts' summed figures (``telemetry``) and reasoning (``usage_reasoning``), as the harness left them in
    ``out`` (D8, D9a)."""
    if out.get("usage_reasoning_failed"):  # the harness's reasoning reading raised (D9)
        return {"usage_record_failed": out["usage_reasoning_failed"]}

    def build() -> "usage_record.UsageRecord":
        if harness.keeps_sessions:
            return usage_record.from_codex_rollouts(out.get("usage_rollouts") or [], model=model, wall_ms=wall_ms)
        return usage_record.from_claude_block(out.get("telemetry"), reasoning=out.get("usage_reasoning"),
                                              model=model, wall_ms=wall_ms)

    return _usage_fields(build)


def _record_drain_detached(runtime_root: Path, root: Path, job_id: str, record: JobRecord,
                           result: worker.DrainDetached, *, worker_pid: Any) -> None:
    """A :class:`worker.DrainDetached` (plan C step 3, D): the record stays
    ``LAUNCHED`` at ``DRAINING`` with ``drain_detached_at``, the
    ``worker_drain_detached`` event follows it -- both while the caller
    still holds the job's supervisor lock -- then
    :class:`~controller.errors.OwnedWorkDetachedError` (exit 45), whose
    unwinding releases that lock. The anchor keeps the lifecycle lock."""
    record = _with_worker_state(record, worker.DRAINING, {
        **result.worker_state, "supervisor_facts": result.supervisor_facts,
    })
    # Settings-and-telemetry CP2: the bound this drain applied, next to
    # `drain_detached_at`, so every message printing it -- this one and
    # `status`/`follow`'s, in any later invocation -- prints the real one.
    record = {**record, "drain_detached_at": result.drain_detached_at,
              "drain_detach_seconds": result.drain_detach_seconds}
    remaining = [{"pid": entry.get("pid"), "cmdline": entry.get("cmdline")} for entry in result.remaining]
    _persist(runtime_root, job_id, record, event="worker_drain_detached", details={
        "drain_detached_at": result.drain_detached_at, "remaining": remaining,
    })
    raise OwnedWorkDetachedError(
        f"worker pid {worker_pid} exited, but {len(remaining)} owned "
        f"process(es) are still running after {applied_drain_bound(record)} s: "
        + ", ".join(f"{entry['pid']} ({entry['cmdline']})" for entry in remaining)
        + f" -- job {job_id} stays held (LAUNCHED, DRAINING); either run "
        f"`{_resume_command(root)}` to re-attach and keep draining, or end them, "
        f"then run it",
        evidence={"job_id": job_id, "drain_detached_at": result.drain_detached_at,
                  "remaining": list(result.remaining)},
    )


def applied_drain_bound(record: Mapping) -> Any:
    """The drain bound ``record``'s detached drain applied: its recorded
    ``drain_detach_seconds``, or, for a record written before the field
    existed, :data:`worker.DRAIN_DETACH_SECONDS`."""
    recorded = record.get("drain_detach_seconds")
    if isinstance(recorded, (int, float)) and not isinstance(recorded, bool):
        return recorded
    return worker.DRAIN_DETACH_SECONDS


def _abandon_supervision(managed_repo: Any, *, identity: Any, runtime_root: Path, path: Path,
                         acknowledge: bool) -> None:
    """Phase 1 of ``resume --abandon`` (plan E), for the named record only,
    when it carries ``worker_state``: under its supervisor lock, refuse
    while its worker or any owned process is ``active`` (exit 45, naming
    the pids and how to end them), or ``unverifiable`` without
    ``acknowledge``; once both are verified gone, end a leftover stdin
    anchor (identity-checked ``SIGKILL``: Controller infrastructure, not
    work), before any lifecycle-lock attempt."""
    root = managed_repo.root
    job_id = path.stem
    candidate = _supervision_candidate(path, managed_repo, identity, valid=False)
    if candidate is None:
        return
    with _supervisor_lock(runtime_root, job_id, record=candidate, nothing_done="nothing was abandoned"):
        record = _supervision_candidate(path, managed_repo, identity, valid=False)
        if record is None:
            return
        found = _job_processes(record)
        _refuse_abandon(record, found, root, runtime_root, acknowledge)
        if found.anchor == worker.LIVE and not worker.end_recorded_process(record["worker_anchor"]):
            anchor = record["worker_anchor"]
            raise LifecycleWorkerActiveError(
                f"`resume --abandon {job_id!r}` could not end job {job_id}'s stdin anchor (pid "
                f"{anchor.get('pid')}), which holds the lifecycle lock -- nothing was abandoned. {_BY_HAND} this again",
                evidence={"job_id": job_id, "worker_anchor": dict(anchor)},
            )


def _refuse_abandon(record: Mapping, found: _JobProcesses, root: Path, runtime_root: Path, acknowledge: bool) -> None:
    """``--abandon``'s refusals for a worker's record: while something of the job runs, which no flag overrides, and,
    without ``acknowledge``, while something cannot be judged."""
    job_id = record.get("job_id")
    codex = _is_codex_owned_record(record)
    refused = f"`resume --abandon {job_id!r}` refused, and no flag overrides it: "
    if found.leader_counts:
        if found.leader_runs and _is_followed(record) and root.is_dir() and found.anchor != worker.LIVE:
            raise LifecycleWorkerActiveError(
                f"{refused}job {job_id}'s worker (pid {found.assessment.recorded.get('pid')}) runs, and its stdin "
                f"anchor cannot be used. {_let_it_finish(record, root, runtime_root, anchor=found.anchor)}",
                evidence={"job_id": job_id, "worker_liveness": found.liveness()})
        if not root.is_dir():
            # `resume` refuses a record whose root is gone and ends nothing, so it is not named (H4c2, D7).
            then, way_on = _abandon_command(job_id, root), ""
        elif codex:
            # A Codex orphan is ended by `resume`, never followed (H4c2, D7).
            then, way_on = None, f" `{_resume_command(root)}` ends a Codex worker it finds."
        else:
            then, way_on = None, f" Follow it: `{follow_command(runtime_root, root)}`"
        guidance = _active_guidance(job_id, found.assessment, root, then=then,
                                    followed=then is None and _is_followed(record))
        raise LifecycleWorkerActiveError(
            f"{refused}{guidance}{way_on}",
            evidence={"job_id": job_id, "worker_liveness": found.liveness()})
    if found.entries:
        ended = found.assessment is None or found.assessment.verdict != worker.UNVERIFIABLE
        guidance = _owned_guidance(job_id, found.entries, root, then=_abandon_command(job_id, root),
                                   resume_ends=codex and root.is_dir(), ended=ended)
        raise LifecycleWorkerActiveError(
            f"{refused}{guidance}",
            evidence={"job_id": job_id, "owned_processes": found.entries})
    if found.undecided is not None and not acknowledge:
        raise LifecycleWorkerUnverifiableError(
            f"`resume --abandon {job_id!r}` refused without --acknowledge-unverifiable-worker: "
            f"{_undecided_guidance(record, found, root)}",
            evidence={"job_id": job_id, "worker_liveness": found.liveness()})


_JOB_ID_CONSTRAINT = (
    "JOB_ID must name a pending job file directly: the non-empty, bare stem (no '/', no NUL, not '.' "
    "or '..') of a regular file <runtime>/jobs/<JOB_ID>.json -- not a symlink, and not under "
    "jobs/abandoned/"
)


def _abandon_path(runtime_root: Path, managed_repo: Any, identity: Any, job_id: str) -> Path:
    """The ``JOB_ID`` constraint, checked before the file is read or anything
    is written: ``jobs/<JOB_ID>.json`` must be one of the entries the
    ``jobs/*.json`` scan yields, a regular file (not a symlink) whose
    resolved parent is ``jobs/`` itself. ``runtime.write_json`` contains
    writes to the runtime *root*, not to ``jobs/``, so without this a
    ``JOB_ID`` of ``../identity`` would replace the runtime's own
    ``identity.json``."""
    jobs_dir = Path(runtime_root) / "jobs"

    def refuse(detail: str) -> JobAbandonRefusedError:
        stems = sorted(entry.job_id for entry in pending_reconciliation_jobs(runtime_root, managed_repo, identity))
        return JobAbandonRefusedError(
            f"`resume --abandon {job_id!r}` refused: {detail}. {_JOB_ID_CONSTRAINT}. Pending job files "
            f"for {managed_repo.root}: {', '.join(stems) if stems else 'none'}",
            evidence={"job_id": job_id, "pending_job_ids": stems},
        )

    if not job_id or "/" in job_id or "\0" in job_id or job_id in (".", ".."):
        raise refuse("it is not a bare job-file stem")
    path = jobs_dir / f"{job_id}.json"
    if path not in _job_file_paths(runtime_root):
        raise refuse(f"there is no job file {path}")
    if _job_entry_kind(path) != _JOB_ENTRY_REGULAR:
        raise refuse(f"{path} is not a regular file (a symlink, directory, FIFO or other special file is "
                     f"never read or replaced -- remove it by hand)")
    if path.resolve().parent != jobs_dir.resolve():
        raise refuse(f"{path} does not resolve directly under {jobs_dir}")
    return path


def abandon(
    managed_repo: Any, *, identity: Any, runtime: Path, job_id: str,
    acknowledge_unverifiable_worker: bool = False,
) -> JobRecord:
    """``workflow-controller resume --abandon JOB_ID
    [--acknowledge-unverifiable-worker]``: the operator disposition for
    every pending job file ``resume`` cannot reconcile, and for a record
    whose worker is ``unverifiable``. Runs under the lifecycle lock (none
    for a target root that no longer resolves) and launches nothing. Writes
    the Controller's own runtime, through ``runtime.write_json``/
    ``runtime.write_bytes``, and -- for a ``COMPLETED`` Codex worker record
    only (H4e, D7) -- deletes ``refs/controller/landing/<job id>`` in the
    managed repository, the Controller's own job-specific ref, and removes
    the worker's clone when its commits landed or there were none. Returns
    the terminal record it wrote.

    - **Marked ``FAILED`` in place**: a parseable record with a known
      ``schema_version``, for this target, whose status is not terminal --
      ``reconciliation_evidence: {"code": "OperatorAbandoned",
      "abandoned_status", "validity"}`` (``validate_record``'s failure
      reason, recorded as evidence only, never to decide), plus
      ``worker_liveness`` for a record carrying ``worker_process``.
    - **Replaced**: a file that does not parse as a JSON object, or a
      record with an unknown ``schema_version`` (no field can be trusted):
      its bytes are copied unchanged to ``jobs/abandoned/<file name>``,
      then it is replaced by a minimal terminal record with a ``null``
      ``target_repo`` -- from any target, since its target cannot be read.
    - **Refused**: a ``JOB_ID`` breaking the constraint, a file whose bytes
      cannot be read (nothing can be set aside, so it is cleared by hand), a
      terminal record, another target's record, or a newer generation's
      record (:class:`~controller.errors.JobAbandonRefusedError`, exit 20); a
      recorded worker that is ``active``
      (:class:`~controller.errors.LifecycleWorkerActiveError`, exit 45 --
      no flag overrides it), or another process that is the job's; or one
      that cannot be judged, without ``acknowledge_unverifiable_worker``
      (:class:`~controller.errors.LifecycleWorkerUnverifiableError`, exit
      45).

    **Phase 1** (worker-lifecycle-ownership CP5, plan E): for a record
    carrying ``worker_state``, :func:`_abandon_supervision` runs first,
    under the job's supervisor lock and before the lifecycle lock -- it
    refuses while the worker or any owned process lives and ends a leftover
    anchor, so ``abandon`` with only an orphaned anchor left succeeds at
    once."""
    path = _abandon_path(runtime, managed_repo, identity, job_id)
    if not managed_repo.root.is_dir():
        return _abandon_locked(managed_repo, identity=identity, runtime_root=runtime, path=path,
                               acknowledge=acknowledge_unverifiable_worker)
    # Worker-lifecycle-ownership CP5 (plan E): phase 1 before the lifecycle
    # lock, which a leftover anchor may still hold.
    _abandon_supervision(managed_repo, identity=identity, runtime_root=runtime, path=path,
                         acknowledge=acknowledge_unverifiable_worker)
    with _acquire_lifecycle_lock(runtime, managed_repo):
        return _abandon_locked(managed_repo, identity=identity, runtime_root=runtime, path=path,
                               acknowledge=acknowledge_unverifiable_worker)


def _abandon_locked(managed_repo: Any, *, identity: Any, runtime_root: Path, path: Path,
                    acknowledge: bool) -> JobRecord:
    root = managed_repo.root
    job_id = path.stem
    if not _is_regular_job_file(path):
        raise JobAbandonRefusedError(
            f"`resume --abandon {job_id!r}` refused: {path} is no longer a regular file",
            evidence={"job_id": job_id},
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise JobAbandonRefusedError(
            f"`resume --abandon {job_id!r}` refused: {path} cannot be read ({exc}), so its bytes cannot "
            f"be set aside under jobs/abandoned/ -- {_unreadable_clearing(path)}",
            evidence={"job_id": job_id, "error": str(exc), "clearing_command": _unreadable_clearing(path)},
        ) from exc
    try:
        record = json.loads(raw)
    except (UnicodeDecodeError, ValueError, RecursionError):
        record = None
    if isinstance(record, dict):
        generation = _newer_generation(record, identity)
        if generation is not None:
            raise JobAbandonRefusedError(
                f"`resume --abandon {job_id!r}` refused: job {job_id} was written by Controller "
                f"generation {generation}, newer than this one ({identity.generation}); it is left "
                f"untouched, and `{_newer_generation_clearing(generation, root)}` clears it",
                evidence={"job_id": job_id, "record_generation": generation,
                          "running_generation": identity.generation},
            )
        record = {**record, "job_id": job_id}  # the file names the job, also where the record says something else
        if is_review_record(record):
            return _abandon_review(managed_repo, runtime_root=runtime_root, job_id=job_id, record=record,
                                   acknowledge=acknowledge)
        if is_functional_record(record):
            return _abandon_functional(managed_repo, runtime_root=runtime_root, job_id=job_id, record=record,
                                       acknowledge=acknowledge)
        if record.get("schema_version") == SCHEMA_VERSION:
            return _abandon_mark_failed(managed_repo, identity=identity, runtime_root=runtime_root,
                                        job_id=job_id, record=record, acknowledge=acknowledge)
    return _abandon_replace(runtime_root, path, raw,
                            prior_event_seq=_event_seq(record) if isinstance(record, dict) else None)


def _abandon_mark_failed(managed_repo: Any, *, identity: Any, runtime_root: Path, job_id: str,
                         record: dict, acknowledge: bool) -> JobRecord:
    root = managed_repo.root
    if record.get("target_repo") != str(root):
        raise JobAbandonRefusedError(
            f"`resume --abandon {job_id!r}` refused: job {job_id} belongs to target "
            f"{record.get('target_repo')!r}, not {root}",
            evidence={"job_id": job_id, "target_repo": record.get("target_repo")},
        )
    status = record.get("status")
    if isinstance(status, str) and status in TERMINAL_STATUSES:
        raise JobAbandonRefusedError(
            f"`resume --abandon {job_id!r}` refused: job {job_id} is already terminal ({status}) -- "
            f"it is history, not a pending job",
            evidence={"job_id": job_id, "status": status},
        )
    found = _job_processes(record)
    _refuse_abandon(record, found, root, runtime_root, acknowledge)
    worker_liveness = found.liveness()
    if worker_liveness is not None:
        worker_liveness["acknowledged"] = found.undecided is not None
    recovery = None
    if _is_codex_worker_record(record):
        _settle_codex_credentials(record, runtime_root)
        if status == STATUS_COMPLETED:
            # H4e (D7): the same recovery helper as `resume`; it never stops the abandon.
            record, recovery = _apply_codex_landing(record, managed_repo=managed_repo, runtime_root=runtime_root)
        else:
            # An ended `LAUNCHED` record keeps `tree` and the sessions alone (D7), as `resume` does (round 3, O1).
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=True)
    elif _is_codex_carry_record(record):
        # H4e3 (D9): the abandon of a routed apply carries nothing out, keeps the clone when the worker ran.
        _settle_codex_credentials(record, runtime_root)
        record, recovery = _end_carry_without_carry_out(record, managed_repo=managed_repo, runtime_root=runtime_root)
    review_ending = None
    if _is_codex_review_record(record):
        # H4e2b (D4): the abandon of a routed Codex review removes its clone and records nothing.
        _settle_codex_credentials(record, runtime_root)
        review_ending = codex_review_role.recover(runtime_root, job_id, record["codex_review"], "abandon")
    validity = _validity_or_none(record, managed_repo, identity)
    now = _now()
    abandoned: JobRecord = {
        **record,
        "status": STATUS_FAILED,
        "transition_verified": False,
        "reconciliation_evidence": _with_landing_evidence({
            "code": OPERATOR_ABANDONED_CODE,
            "abandoned_status": status,
            "validity": (
                "validate_record could not read the record's fields" if validity is None
                else (None if validity.valid else validity.reason)
            ),
        }, record, recovery),
        "reconciled_at": now,
        "updated_at": now,
    }
    if review_ending is not None:
        abandoned["reconciliation_evidence"] = {**abandoned["reconciliation_evidence"],
                                                "codex_review": dict(review_ending.evidence)}
    if _is_codex_carry_record(record):
        abandoned["reconciliation_evidence"] = {
            **abandoned["reconciliation_evidence"],
            "codex_carry": _carry_progress(record["codex_carry"], managed_repo.root)}
    if _is_codex_worker_record(record) or _is_codex_carry_record(record):
        # H4e leftovers, D1 site 5: the abandon of a `COMPLETED` or `LAUNCHED` record names the clone it kept (a
        # refused landing already carries its own).
        abandoned = _name_kept_clone(abandoned, runtime_root)
    if worker_liveness is not None:
        abandoned["worker_liveness"] = worker_liveness
    return _persist(runtime_root, job_id, abandoned, event="abandoned",
                    details={"abandoned_status": status})


def _abandon_replace(runtime_root: Path, path: Path, raw: bytes, *,
                     prior_event_seq: int | None = None) -> JobRecord:
    """Copy the file's original bytes unchanged to ``jobs/abandoned/``
    (outside the ``jobs/*.json`` scan), then replace it with a minimal
    terminal record. An existing copy of the same name is never
    overwritten. ``prior_event_seq`` is the replaced object's own
    ``event_seq``, when it had a positive integer one, so the job's event
    log continues rather than repeating a ``seq``; nothing else from an
    untrusted record is carried."""
    copy_name = path.name
    if (Path(runtime_root) / "jobs" / "abandoned" / copy_name).exists():
        copy_name = f"{path.name}.{_new_job_id()}"
    original = f"jobs/abandoned/{copy_name}"
    runtime.write_bytes(runtime_root, original, raw)
    now = _now()
    evidence: dict = {"code": OPERATOR_ABANDONED_CODE, "original": original}
    # H4e leftovers, D1 site 8: an unreadable record names no clone, but the path follows from the job id and a tree
    # standing there is named, so the operator can remove it.
    standing = codex_worker_sandbox.WorkerLayout(runtime_root, path.stem).worktree
    if os.path.lexists(standing):
        evidence["clone"] = str(standing)
    minimal: JobRecord = {
        "schema_version": SCHEMA_VERSION,
        "job_id": path.stem,
        "target_repo": None,
        "status": STATUS_FAILED,
        "reconciliation_evidence": evidence,
        "reconciled_at": now,
        "updated_at": now,
    }
    if prior_event_seq is not None:
        minimal["event_seq"] = prior_event_seq
    return _persist(runtime_root, path.stem, minimal, event="abandoned", details={"original": original})


# ---------------------------------------------------------------------------
# Record assembly.
# ---------------------------------------------------------------------------


def _new_job_id() -> str:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{ts}-{secrets.token_hex(4)}"


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _selected_action_dict(decision: Decision) -> dict:
    """``selected_action``. ``task_addendum`` (automatic-lifecycle-
    orchestration CP4B, additive) records the addendum the worker's task
    carried after the command, ``None`` when the task was the bare
    command; ``command`` stays the bare command every reader keys on."""
    return {
        "kind": "slash_command",
        "command": decision.action.command if decision.action is not None else None,
        "task_addendum": decision.action.task_addendum if decision.action is not None else None,
        "automatic": decision.automatic,
        "declined": decision.declined,
        "reason": decision.reason,
        "evidence": list(decision.evidence),
    }


def worker_task(action: Any) -> str:
    """The task a worker is launched with: ``action.command`` when it
    carries no ``task_addendum``, else ``f"{command}\\n\\n{task_addendum}"``
    (CP4B). ``worker.launch``'s user-only scan sees this whole string."""
    if action.task_addendum is None:
        return action.command
    return f"{action.command}\n\n{action.task_addendum}"


def _human_gate_dict(gate: Any) -> dict:
    return {
        "repository": gate.repository,
        "work_item_id": gate.work_item_id,
        "phase": gate.phase,
        "what_is_required": gate.what_is_required,
        "artifact_path": gate.artifact_path,
        "safe_resume_command": gate.safe_resume_command,
    }


def _identity_block(
    managed_repo: Any, ident: Any, work_item_id: str | None, observed_phase: Any, job_id: str,
) -> dict:
    """``work_item_id``/``observed_phase`` are accepted explicitly, rather
    than derived from a ``work_item`` object, because a `NoWorkItemYet`
    target (row 7, revision 63's B2) has neither: its record's
    ``work_item_id`` is the declared literal ``None`` (never a name the
    Controller chose -- frozen Workflow alone derives one), and
    ``observed_phase_before`` is written from :attr:`Decision.observed_phase`
    through :func:`~controller.decision.phase_to_wire`, so it carries
    ``"__NO_PHASE__"`` for that one row and every real phase's own name
    otherwise -- one writer, no second representation."""
    return {
        "schema_version": SCHEMA_VERSION,
        "job_id": job_id,
        "controller_generation": ident.generation,
        "controller_source_commit": ident.source_commit,
        "controller_source_tree_digest": ident.tree_digest,
        # Additive (release-runtime-observability CP2): `validate_record`
        # reads none of it, so a record without it stays valid.
        "controller_runtime": identity.runtime_record(ident),
        "target_repo": str(managed_repo.root),
        "target_workflow_version": managed_repo.workflow_version,
        "work_item_id": work_item_id,
        "observed_phase_before": phase_to_wire(observed_phase),
    }


def _durable_pre_state(pre_state: dict) -> dict:
    """``pre_state``'s own JSON-durable form: ``phase`` written through
    :func:`~controller.decision.phase_to_wire` -- the same single writer
    ``observed_phase_before`` and ``expected_transition.from`` go through
    -- every other field unchanged. The in-memory ``pre_state`` a caller
    already holds keeps the :data:`~controller.decision.NO_PHASE` sentinel
    (`_capture_pre_state`'s own contract); only the copy embedded in a
    persisted record is mapped, here, once, so every one of the record's
    "no phase" sites agrees on the same wire literal."""
    return {**pre_state, "phase": phase_to_wire(pre_state["phase"])}


def _worker_dict(result: worker.WorkerResult, *, stdout_path: str, stderr_path: str) -> dict:
    result_excerpt = result.result
    if isinstance(result_excerpt, str) and len(result_excerpt) > 4000:
        result_excerpt = result_excerpt[:4000]
    return {
        "session_id": result.session_id,
        "exit_code": result.returncode,
        "is_error": result.is_error,
        "subtype": result.subtype,
        "num_turns": result.num_turns,
        "duration_ms": result.duration_ms,
        "total_cost_usd": result.total_cost_usd,
        "permission_denials": result.permission_denials,
        "terminal_reason": result.terminal_reason,
        "stop_reason": result.stop_reason,
        "result_excerpt": result_excerpt,
        "stdout_path": stdout_path,
        "stderr_path": stderr_path,
        # CP4 (worker-lifecycle-ownership): why the outcome is what it is,
        # and what the supervisor owned (plan C step 4, D).
        "stream_diagnosis": result.stream_diagnosis,
        "owned_processes_seen": result.owned_processes_seen,
    }


#: The ``worker_state`` fields the record keeps from ``on_state_change``'s
#: ``details`` (plan D): presentation data, rewritten at each flush, never
#: an input to the stream state (replay rebuilds that).
_WORKER_STATE_DETAIL_FIELDS = ("turns", "waiting_on", "owned_processes", "owned_processes_seen_count",
                               "excluded_processes", "scan")


def _with_worker_state(record: JobRecord, state: str, details: Mapping) -> JobRecord:
    """``record`` with ``worker_state`` at ``state`` (``since`` kept while
    the state is unchanged) and the supervisor facts ``details`` carries
    once the session was ended (``ending_offset``, the two breach
    declarations, ``settled_wakeups``) lifted to the record's top level,
    where ``validate_record`` and a re-attaching ``resume`` read them."""
    previous = record.get("worker_state") if isinstance(record.get("worker_state"), Mapping) else {}
    since = previous.get("since") if previous.get("state") == state and previous.get("since") else _now()
    worker_state = {key: previous[key] for key in _WORKER_STATE_DETAIL_FIELDS if key in previous}
    worker_state.update({key: details[key] for key in _WORKER_STATE_DETAIL_FIELDS if key in details})
    updated = {**record, "worker_state": {"state": state, "since": since, **worker_state}, "updated_at": _now()}
    facts = details.get("supervisor_facts") if isinstance(details.get("supervisor_facts"), Mapping) else {}
    ending_offset = details.get("ending_offset", facts.get("ending_offset"))
    if ending_offset is not None:
        updated["ending_offset"] = ending_offset
    for key in ("wakeup_overdue_declared_at", "command_lifecycle_overdue_declared_at",
                "command_lifecycle_overdue_command_uuid"):
        if facts.get(key) is not None:
            updated[key] = facts[key]
    if facts.get("settled_wakeups"):
        updated["settled_wakeups"] = list(facts["settled_wakeups"])
    return updated


def _worker_state_event(state: str) -> str:
    """``worker_running``, ``worker_waiting``, ``worker_ending``,
    ``worker_draining`` or ``worker_ended`` (plan D)."""
    return f"worker_{state.lower()}"


def _worker_state_event_details(record: JobRecord, details: Mapping, *, state_changed: bool) -> dict:
    """A ``worker_<state>`` event's compact ``details``: whether the state
    itself changed (``False`` for a flush of what the worker waits on or
    owns), the turn count, what it waits on by id, how many processes it
    owns, and ``ending_offset`` once the session was ended."""
    waiting_on = details.get("waiting_on") if isinstance(details.get("waiting_on"), Mapping) else {}
    compact = {
        "state_changed": state_changed,
        "turns": details.get("turns"),
        "tasks": [task.get("task_id") for task in waiting_on.get("tasks") or []],
        "wakeups": [{"tool_use_id": w.get("tool_use_id"), "state": w.get("state")}
                    for w in waiting_on.get("wakeups") or []],
        "command_lifecycles": [b.get("command_uuid") for b in waiting_on.get("command_lifecycles") or []],
        "owned_processes": len(details.get("owned_processes") or []),
    }
    if record.get("ending_offset") is not None:
        compact["ending_offset"] = record["ending_offset"]
    return compact


# ---------------------------------------------------------------------------
# I/O -- defined here (module scope), never inside `execute_step`, so the
# real `controller.runtime` import is always what they call. See this
# module's own docstring, "A deliberate name shadow".
# ---------------------------------------------------------------------------


#: The version every lifecycle event line carries as ``v``
#: (``workflow-controller-release-runtime-observability`` CP5).
EVENT_LOG_VERSION = 1


def _persist(runtime_root: Path, job_id: str, record: JobRecord, *, event: str,
             details: Mapping | None = None) -> JobRecord:
    """Write the job record, then append ``event`` to
    ``jobs/<job_id>/events.jsonl``, and return the record written.

    ``event_seq`` (additive, CP5) is incremented on the record before the
    write -- a record without it starts at ``1`` -- and the event carries
    that value as ``seq``, so ``resume`` and ``--abandon`` continue the
    sequence from the record alone, never reading the log. The record write
    is the authority and raises as before; the append after it is
    best-effort (``runtime.append_jsonl_best_effort``), so a lost line is a
    gap in ``seq``, never a repeat and never a lifecycle failure. Every
    caller keeps the returned record, so the next write continues from it."""
    seq = (_event_seq(record) or 0) + 1
    record = {**record, "event_seq": seq}
    runtime.write_json(runtime_root, f"jobs/{job_id}.json", record)
    runtime.append_jsonl_best_effort(runtime_root, f"jobs/{job_id}/events.jsonl", {
        "v": EVENT_LOG_VERSION, "seq": seq, "at": _now(), "job_id": job_id, "event": event,
        **(details or {}),
    })
    return record


def _event_seq(record: Mapping) -> int | None:
    """``record``'s ``event_seq`` when it is a positive integer, else
    ``None``. ``validate_record`` does not read the field, so a malformed
    value must not raise here, inside ``resume`` or ``--abandon``; the
    sequence restarts at ``1`` instead."""
    value = record.get("event_seq")
    return value if type(value) is int and value > 0 else None


def _final_event(status: str) -> str:
    """The job event a final (or no-launch) status is recorded under."""
    return status.lower()


def _reconciled_details(record: JobRecord) -> dict:
    """The ``reconciled`` event's details: the new status and, when the
    reconciliation recorded one, its evidence code."""
    evidence_block = record.get("reconciliation_evidence")
    code = evidence_block.get("code") if isinstance(evidence_block, Mapping) else None
    return {"status": record.get("status"), "code": code}


# ---------------------------------------------------------------------------
# Notifications (`workflow-controller-signalhub-notifications` CP3): the
# events a Controller step derives from what it already records. Every
# derivation is a function of the record it reads (D4 b: a re-derived event
# repeats the stored body byte for byte), and every send only enqueues:
# `notify.send` never raises and nothing here changes an exit code, a job
# record or a step count.
# ---------------------------------------------------------------------------

#: How long after a job record was written a `resume` re-derives its event
#: (D13), and how many of the most recent terminal records it examines.
RECOVERY_WINDOW_SECONDS = 1800
RECOVERY_RECORD_LIMIT = 50

#: The meaning `run_finished` gives each exit code (`docs/exit-codes.md`).
RUN_EXIT_MEANING = {
    0: "completed, nothing pending", 10: "stopped at a gate", 15: "next action not automated",
    17: "stopped for the usage budget", 20: "refused (fail closed)", 30: "a worker failed its expected outcome",
    35: "a worker stopped without completing", 45: "the worktree is held", 50: "a generation handoff is pending",
}


@dataclasses.dataclass(frozen=True)
class DerivedEvent:
    """One event derived from a record: what `notify.send` is called with.
    ``ident`` is the occurrence identity of D4 (never an invocation's)."""

    event_type: str
    ident: str
    title: str
    work_item: str | None = None
    message: str | None = None
    link: str | None = None
    #: The event type the same stop sent before it was reclassified, so a stop whose
    #: old notice was already handled is not announced a second time.
    supersedes: str | None = None

    def key(self, repository: str) -> str:
        return notify.idempotency_key(self.event_type, repository, self.ident)


def _send_derived(events: "list[DerivedEvent]", repository: str, *, run_id: str | None = None,
                  recovered: bool = False) -> None:
    notifier = notify.installed()
    runtime_root = notifier.runtime_root if notifier is not None else None
    for event in events:
        if event.supersedes and _superseded_handled(event, repository, runtime_root, spent=False):
            continue
        notify.send(event.event_type, repository=repository, ident=event.ident, title=event.title,
                    work_item=event.work_item, message=event.message, link=event.link, run_id=run_id,
                    recovered=recovered)


def _record_command(record: Mapping) -> str:
    action = record.get("selected_action")
    command = action.get("command") if isinstance(action, Mapping) else None
    return command.split()[0] if isinstance(command, str) and command.split() else ""


def derive_job_event(record: Mapping, *, new_work_item_id: str | None = None) -> "list[DerivedEvent]":
    """The events a finished job record maps to (D2): the **single** source
    of the job-outcome events. ``FINISHED`` gives ``step_done`` and, by the
    action and the validated post-state phase, ``milestone_started``,
    ``milestone_planned``, ``approval_recorded`` or ``milestone_accepted``;
    ``FAILED`` and ``INCOMPLETE`` give ``lane_blocked``; a ``GATE_BLOCKED``
    lifecycle gate gives ``user_gate``, or ``lane_blocked`` when the Workflow's own
    disposition was ``blocked`` (gate-policy D7). A branch-gate record gives nothing
    (it cannot be re-derived to its key; the live path sends branch gates
    through :func:`derive_branch_gate_event`), and neither do ``DECLINED``,
    ``HANDOFF_PENDING`` or a non-terminal record. Reads the record only,
    never the live state: ``new_work_item_id`` is the work item a bootstrap
    job created, which its record cannot name."""
    status = record.get("status")
    job_id = record.get("job_id")
    work_item = record.get("work_item_id") or new_work_item_id
    command = _record_command(record)
    pre_state = record.get("pre_state") if isinstance(record.get("pre_state"), Mapping) else {}
    after = record.get("observed_phase_after")
    out: list[DerivedEvent] = []
    if status == STATUS_FINISHED and job_id:
        suffix = f" ({work_item})" if work_item else ""
        out.append(DerivedEvent("step_done", str(job_id), f"Step done: {command or 'job'}{suffix}", work_item,
                                f"{command} finished; the work item is now at {after}."
                                + (review_subagent_note(record.get("review")) if record.get("kind") == REVIEW_KIND else "")))
        if command == "/milestone-plan" and record.get("observed_phase_before") == NO_PHASE_WIRE and work_item:
            out.append(DerivedEvent("milestone_started", str(work_item), f"Milestone started: {work_item}",
                                    work_item, "The first plan was requested for a new work item."))
        if after == "AWAITING_LOCAL_PLAN_REVIEW" and work_item:
            out.append(DerivedEvent("milestone_planned", str(job_id), f"Plan ready for review: {work_item}",
                                    work_item, f"{command} produced a plan awaiting review."))
        if command == "/satisfy-gate" and work_item and record.get("observed_phase_before") != after:
            # A refused validation leaves the phase unchanged and writes nothing, so it is a
            # step_done only (gate-policy D5); the reconcile class cannot tell, as it reads
            # ``gate_reached`` for a real approval whose next answer is a human or external gate.
            out.append(DerivedEvent("approval_recorded", str(job_id), f"Approval recorded: {work_item}",
                                    work_item, f"{command} recorded the approval; the work item is now at {after}."))
        if after == "MILESTONE_COMPLETE" and work_item:
            out.append(DerivedEvent("milestone_accepted", str(work_item), f"Milestone accepted: {work_item}",
                                    work_item, "The milestone is complete."))
    elif record.get("kind") == REVIEW_KIND and status in (STATUS_FAILED, STATUS_INCOMPLETE) and job_id:
        out.append(DerivedEvent("lane_blocked", str(job_id),
                                f"Blocked: the {_review_display(record)} review {'failed' if status == STATUS_FAILED else 'stopped'}"
                                + (f" ({work_item})" if work_item else ""), work_item, _review_message(record)))
    elif status in (STATUS_FAILED, STATUS_INCOMPLETE) and job_id:
        evidence_block = record.get("reconciliation_evidence")
        reason = evidence_block.get("code") if isinstance(evidence_block, Mapping) else None
        word = "failed" if status == STATUS_FAILED else "stopped without completing"
        out.append(DerivedEvent("lane_blocked", str(job_id), f"Blocked: {command or 'job'} {word}"
                                + (f" ({work_item})" if work_item else ""), work_item,
                                f"{command} {word}" + (f" ({reason})" if reason else "") + "."))
    elif status == STATUS_GATE_BLOCKED:
        gate = record.get("human_gate_pending")
        if isinstance(gate, Mapping) and gate.get("phase") != BRANCH_GATE_PHASE and work_item:
            code = notify.identity(gate.get("what_is_required"), gate.get("safe_resume_command"))[:16]
            ident = notify.lifecycle_gate_identity(str(work_item), str(gate.get("phase")),
                                                   pre_state.get("state_revision"), code)
            body = f"{gate.get('what_is_required')} Next: {gate.get('safe_resume_command')}"
            waits = _pending_checks_wait(record)
            if waits is False:
                # Pending checks are a normal end of a step that did not wait, as for a branch gate
                # (pull-request-defect-loop D8): nothing asks a person for anything.
                pass
            elif waits is True:
                # A spent wait on pending checks: nothing is wrong until they have been pending long.
                if _pending_checks_long(_record_pending_seconds(record)):
                    out.append(DerivedEvent("lane_blocked", ident, f"Blocked: {work_item}", work_item, body))
                else:
                    out.append(DerivedEvent("checks_wait", ident, _checks_wait_title(work_item), work_item, body,
                                            supersedes="lane_blocked"))
            elif _protocol_disposition(record) == "blocked" or _functional_blocker(record):
                # The Workflow itself calls the stop a blocker, so no person's decision is asked for
                # (gate-policy D7); the identity is the gate's, so a re-derived event cannot duplicate.
                out.append(DerivedEvent("lane_blocked", ident, f"Blocked: {work_item}", work_item, body))
            elif (wait_title := _review_wait_title(record, work_item)) is not None:
                out.append(DerivedEvent("review_wait", ident, wait_title, work_item, body, supersedes="user_gate"))
            elif (stop_kind := _orchestrator_stop(record)) == "wait":
                out.append(DerivedEvent("orchestrator_wait", ident, f"Waiting: {_stop_name(record)} ({work_item})",
                                        work_item, body, supersedes="user_gate"))
            elif stop_kind == "blocked":
                out.append(DerivedEvent("lane_blocked", ident, f"Blocked: {work_item}", work_item, body,
                                        supersedes="user_gate"))
            else:
                out.append(DerivedEvent("user_gate", ident, f"Your decision is needed: {work_item}", work_item, body))
    return out


#: The phases that host the wait for the manual external reviewer's verdict (rows 14 and 28).
REVIEW_WAIT_PHASES = frozenset({"AWAITING_MANUAL_EXTERNAL_PLAN_REVIEW", "AWAITING_MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW"})
REVIEW_WAIT_ACTIONS = frozenset({"plan.review.external", "implementation.review.external"})


def _protocol_gate(record: Mapping) -> Mapping | None:
    """The protocol gate block (``{row, disposition, action_id, reason_code, code}``) a gate record carries,
    or ``None`` for every record written without one (a legacy target, a record of an earlier release)."""
    block = record.get("protocol_gate")
    return block if isinstance(block, Mapping) else None


#: NF3 D4: the closed tables of the stops an orchestrator session handles. A Controller gate code maps to the
#: row it is handled at (``None``: any row); a Workflow reason code is read only when the gate has no Controller code.
ORCHESTRATOR_HANDLED_CODES: Mapping[str, str | None] = {
    protocol_decision.NO_PROGRESS_REPEATED: None, pr_report.GATE_UNCHANGED: pr_report.ROW_EVIDENCE_NEEDED}
ORCHESTRATOR_HANDLED_REASONS = frozenset({"pr_evidence_needed", "functional_evidence_needed"})
ORCHESTRATOR_BLOCKED_CODES = frozenset({protocol_decision.WORKFLOW_UNHEALTHY})


def _orchestrator_stop(record: Mapping) -> str | None:
    """``"wait"`` or ``"blocked"`` for a gate record whose stop no person has to decide (NF3 D1-D4), else
    ``None`` (``user_gate``). A non-null Controller ``code`` decides alone; the Workflow's reason code and
    disposition are read only for a gate with no code. A record without the block, or without its
    ``code`` and ``reason_code`` keys (written by an earlier release), is ``None``."""
    block = _protocol_gate(record)
    if block is None or "code" not in block or "reason_code" not in block:
        return None
    code = block.get("code")
    if code is not None:
        if code in ORCHESTRATOR_BLOCKED_CODES:
            return "blocked"
        if code in ORCHESTRATOR_HANDLED_CODES:
            row = ORCHESTRATOR_HANDLED_CODES[code]
            return "wait" if row is None or block.get("row") == row else None
        return None
    if block.get("disposition") == "blocked":
        return "blocked"
    if block.get("disposition") == "external_gate" and block.get("reason_code") in ORCHESTRATOR_HANDLED_REASONS:
        return "wait"
    return None


def _stop_name(record: Mapping) -> str:
    block = _protocol_gate(record) or {}
    return str(block.get("code") or block.get("reason_code") or "stop")


def _review_wait_title(record: Mapping, work_item: object) -> str | None:
    """The title of a ``review_wait`` for a gate record that only waits for a reviewer or a tester, else
    ``None`` (the stop asks a person). Two sources, never the phase alone: a protocol gate the Workflow
    disposed ``external_gate`` for a review action at a manual-external phase, and a tester fault stop
    other than ``isolation_breach``."""
    gate = record.get("human_gate_pending")
    functional = record.get("functional")
    if isinstance(functional, Mapping):
        code = functional.get("gate")
        if code in functional_review.FAULT_GATES and code != functional_review.GATE_ISOLATION_BREACH:
            return f"Waiting: {code} ({work_item})"
        return None
    protocol_gate = _protocol_gate(record)
    if (protocol_gate is not None and isinstance(gate, Mapping) and gate.get("phase") in REVIEW_WAIT_PHASES
            and protocol_gate.get("code") is None
            and protocol_gate.get("disposition") == "external_gate"
            and protocol_gate.get("action_id") in REVIEW_WAIT_ACTIONS):
        return f"Waiting for the external review: {work_item}"
    return None


def _superseded_handled(event: DerivedEvent, repository: str, runtime_root: "Path | None", *, spent: bool,
                        logs: dict | None = None) -> bool:
    """Whether the stop's notice under the **superseded** event type was already handled, in the
    notification log of any of the :data:`RECOVERY_RECORD_LIMIT` newest runs. ``spent=False`` asks
    whether the server holds the key (delivered outcomes only), the live question; ``spent=True`` asks
    whether attempts were spent (``failed`` and ``rejected`` too), the recovery question. A symlinked
    run directory or log, an unreadable or oversize log and an unresolvable root are skipped: the
    event is then sent, the safe direction."""
    if not event.supersedes or runtime_root is None:
        return False
    if logs is None:
        logs = {}
    key = notify.idempotency_key(event.supersedes, repository, event.ident)
    accepted = _HANDLED_OUTCOMES if spent else frozenset({notify.SENT, notify.CONFLICT})
    try:
        runs = Path(runtime_root) / "runs"
        resolved_runs = runs.resolve(strict=True)
        names = sorted((p.name for p in runs.iterdir() if p.is_dir() and not p.is_symlink()), reverse=True)
        names = names[:RECOVERY_RECORD_LIMIT]
    except OSError:
        return False
    for name in names:
        slot = ("contained", name)
        if slot not in logs:
            log = runs / name / notify.NOTIFICATIONS_LOG
            try:
                contained = not log.is_symlink() and log.resolve(strict=True).parent == resolved_runs / name
            except OSError:
                contained = False
            logs[slot] = _outcome_lines(Path(runtime_root), name) if contained else None
        for line in logs[slot] or ():
            if line.get("idempotency_key") != key:
                continue
            status = line.get("status")
            if status in accepted or (status == notify.DUPLICATE and line.get("source") == "server"):
                return True
    return False


#: How long a pull request's checks may stay pending before a spent wait is a blocker rather than
#: the info event ``checks_wait``: ten times the usual CI run, four times the default ``merge.wait_seconds``.
CHECKS_PENDING_LONG_SECONDS = 4 * 60 * 60


def _pending_checks_long(pending_seconds: object) -> bool:
    """Whether ``pending_seconds`` is over :data:`CHECKS_PENDING_LONG_SECONDS`; a missing or
    unreadable age is short, so the stop is still announced."""
    return (isinstance(pending_seconds, (int, float)) and not isinstance(pending_seconds, bool)
            and pending_seconds > CHECKS_PENDING_LONG_SECONDS)


def _pending_seconds(events: "list[dict]", now: str | None) -> int | None:
    """The seconds from the newest binding event to ``now`` (the clock's ISO time), else ``None``
    for an empty log or an unreadable time."""
    try:
        began = datetime.datetime.strptime(str(events[-1]["at"]), "%Y-%m-%dT%H:%M:%SZ")
        ended = datetime.datetime.strptime(str(now), "%Y-%m-%dT%H:%M:%SZ")
    except (IndexError, KeyError, ValueError):
        return None
    return max(0, int((ended - began).total_seconds()))


def _record_pending_seconds(record: Mapping) -> object:
    block = record.get("pr_report")
    wait = block.get("wait") if isinstance(block, Mapping) else None
    return wait.get("pending_seconds") if isinstance(wait, Mapping) else None


def _checks_wait_title(work_item: object) -> str:
    return "Waiting for the pull request's checks" + (f" ({work_item})" if work_item else "")


def _pending_checks_wait(record: Mapping) -> bool | None:
    """For a reporter record that stopped on pending checks: whether its step waited (the
    budget was spent, so the stop is announced); ``None`` for any other record."""
    block = record.get("pr_report")
    if record.get("kind") != PR_REPORT_KIND or not isinstance(block, Mapping) \
            or block.get("outcome") != pr_report.PENDING:
        return None
    wait = block.get("wait")
    return bool(wait.get("waited")) if isinstance(wait, Mapping) else False


def _protocol_disposition(record: Mapping) -> str | None:
    """The disposition the Workflow gave the job's decision, or ``None`` for a record without a
    protocol block (a legacy target, a Controller gate) or without a readable disposition."""
    block = record.get("protocol")
    decision = block.get("decision") if isinstance(block, Mapping) else None
    disposition = decision.get("disposition") if isinstance(decision, Mapping) else None
    return disposition if isinstance(disposition, str) else None


def _bootstrap_work_item(record: Mapping) -> str | None:
    """The work item a FINISHED bootstrap job created: the one key the
    state now has beyond the record's pre-state keys, else ``None``."""
    pre_state = record.get("pre_state") if isinstance(record.get("pre_state"), Mapping) else {}
    try:
        snapshot = target_state.read(SimpleNamespace(root=Path(str(record.get("target_repo")))))
    except Exception:  # noqa: BLE001 -- notification is best effort
        return None
    new = set(snapshot.work_items) - set(pre_state.get("pre_work_item_keys") or ())
    return next(iter(new)) if len(new) == 1 else None


def _job_events(record: Mapping, root: str | os.PathLike) -> "list[DerivedEvent]":
    """:func:`derive_job_event` with what the repository at ``root`` adds: the
    work item that a first plan created, and whether the completion of a
    milestone is committed. ``milestone_accepted`` waits for the commit, and
    ``resume`` recovers it afterwards."""
    new_id = None
    if (record.get("status") == STATUS_FINISHED and not record.get("work_item_id")
            and _record_command(record) == "/milestone-plan"):
        new_id = _bootstrap_work_item(record)
    return [event for event in derive_job_event(record, new_work_item_id=new_id)
            if event.event_type != "milestone_accepted" or _completion_committed(Path(root), event.ident)]


def _completion_committed(root: Path, work_item_id: str) -> bool:
    """Whether ``HEAD`` records the milestone as complete; a state that cannot be read does not."""
    try:
        entry = evidence.committed_work_item(root, work_item_id)
    except (OSError, ValueError):
        return False
    return entry is not None and entry.get("phase") == "MILESTONE_COMPLETE"


def _notify_job_record(record: Mapping, run_id: str | None, *, recovered: bool = False) -> None:
    """Derive and enqueue the events of a terminal job record. Never raises."""
    try:
        if notify.installed() is None:
            return
        root = str(record.get("target_repo"))
        _send_derived(_job_events(record, root), notify.repository_name(root),
                      run_id=record.get("run_id") or run_id, recovered=recovered)
    except Exception:  # noqa: BLE001
        pass


def _binding_events(runtime_root: Path, key: str, record: Mapping) -> "list[dict]":
    """The binding events of ``record``'s current generation, oldest first.
    The log is presentation: a torn or unreadable line is skipped."""
    path = Path(runtime_root) / milestone_branch.events_rel(key, record["work_item_id"])
    out: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("binding_generation") == record.get("binding_generation"):
            out.append(event)
    return out


def derive_branch_gate_event(gate: Any, binding_record: Mapping | None, *, waited: bool, spent: bool,
                             events: "list[dict] | None" = None,
                             state_revision: object = None,
                             pending_seconds: int | None = None) -> "DerivedEvent | None":
    """The event of a branch gate the preflight returned (D2, D4): a user
    gate for ``merge_pull_request`` and ``merge_held``, a blocker for the
    blocker class, and for a wait code only when the run waited and the wait
    is spent (a non-waitable outcome of a wait code is a blocker). The
    identity is the work item, ``binding_generation``, the gate code and the
    gate's own occurrence component (:data:`milestone_branch.GATE_OCCURRENCE`).
    ``checks_pending`` is the exception to the blocker: a spent wait, or a step
    that cannot wait (no auto-merge), is the info event ``checks_wait`` until
    the checks have been pending over :data:`CHECKS_PENDING_LONG_SECONDS`."""
    kind = milestone_branch.classify(gate)
    if kind == milestone_branch.GATE_WAIT:
        if not (waited and spent):
            return None
        kind = milestone_branch.GATE_BLOCKER
    checks_wait = (kind == milestone_branch.GATE_BLOCKER and gate.code == milestone_branch.GATE_CHECKS_PENDING
                   and not _pending_checks_long(pending_seconds))
    if kind is None:
        return None
    record = binding_record or {}
    stored = (record.get("last_observation") or {}).get("gate") or {}
    streak = stored.get("streak", 0) if stored.get("code") == gate.code else 0
    occurrence_kind = milestone_branch.GATE_OCCURRENCE.get(gate.code, milestone_branch.OCCURRENCE_HEAD)
    log = events or []
    if occurrence_kind == milestone_branch.OCCURRENCE_RELEASE_EVENT:
        occurrence: object = next((e.get("at") for e in reversed(log) if e.get("event") == "release_failed"), None)
    elif occurrence_kind == milestone_branch.OCCURRENCE_STREAK:
        occurrence = streak
    else:
        head = (record.get("pr") or {}).get("head_oid")
        at = log[-1].get("at") if log else None
        occurrence = f"{head}|{at}|{streak}" if head or at else f"rev{state_revision}|{streak}"
    work_item = gate.work_item_id or record.get("work_item_id")
    ident = notify.branch_gate_identity(str(work_item), record.get("binding_generation"), gate.code, occurrence)
    event_type = "user_gate" if kind == milestone_branch.GATE_USER else "lane_blocked"
    link = (record.get("pr") or {}).get("url")
    exits = f" Next: {gate.exits[0]}" if gate.exits else ""
    if checks_wait:
        return DerivedEvent("checks_wait", ident, _checks_wait_title(work_item), work_item,
                            f"{gate.message}{exits}", link, supersedes="lane_blocked")
    title = (f"Your decision is needed: {gate.code}" if event_type == "user_gate" else f"Blocked: {gate.code}")
    return DerivedEvent(event_type, ident, f"{title} ({work_item})" if work_item else title,
                        work_item, f"{gate.message}{exits}", link)


def _notify_branch_gate(managed_repo: Any, runtime_root: Path, gate: Any, *, wait_seconds: int,
                        run_id: str | None, now: str | None = None) -> None:
    """Send the event of the gate the step's preflight ended on. Never raises."""
    try:
        if notify.installed() is None:
            return
        key = milestone_branch.repo_key(gitrepo.common_dir(managed_repo.root))
        record = (milestone_branch.read_record(runtime_root, key, gate.work_item_id)
                  if gate.work_item_id else None)
        log = _binding_events(runtime_root, key, record) if record else []
        state_revision = None
        if record is None or not ((record.get("pr") or {}).get("head_oid") or log):
            view = target_state.read(managed_repo).work_items.get(gate.work_item_id)
            state_revision = None if view is None else view.state_revision
        event = derive_branch_gate_event(gate, record, waited=wait_seconds > 0, spent=wait_seconds > 0,
                                         events=log, state_revision=state_revision,
                                         pending_seconds=_pending_seconds(log, now))
        if event is not None:
            _send_derived([event], notify.repository_name(managed_repo.root), run_id=run_id)
    except Exception:  # noqa: BLE001
        pass


def derive_pr_merged(record: Mapping) -> "DerivedEvent | None":
    """The ``pr_merged`` event of a binding record that observed a merge
    (D2): keyed on the work item and pull request number, or, for the
    PR-less close-out, the work item and ``binding_generation`` (O4)."""
    work_item = record.get("work_item_id")
    if not work_item:
        return None
    pr = record.get("pr") if isinstance(record.get("pr"), Mapping) else None
    if pr and pr.get("number") is not None:
        return DerivedEvent("pr_merged", notify.identity("pr", work_item, pr["number"]),
                            f"Pull request #{pr['number']} merged: {work_item}", work_item,
                            f"Pull request #{pr['number']} of {work_item} was merged.", pr.get("url"))
    return DerivedEvent("pr_merged", notify.identity("pr-less", work_item, record.get("binding_generation")),
                        f"Milestone branch merged: {work_item}", work_item,
                        f"The milestone branch of {work_item} was merged.")


def _notify_merge_events(managed_repo: Any, runtime_root: Path, step_started: str,
                         preflight_events: "list[str]", run_id: str | None) -> None:
    """The step's preflight observed a merge (`merged` / `merged_squashed`):
    send ``pr_merged`` for each binding whose merge event was written in this
    step. Runs in a ``finally`` on every exit of the preflight, including a
    raise; it only enqueues and never raises, so the original exception is
    never hidden."""
    try:
        if notify.installed() is None or not ({"merged", "merged_squashed"} & set(preflight_events)):
            return
        key = milestone_branch.repo_key(gitrepo.common_dir(managed_repo.root))
        events: list[DerivedEvent] = []
        for record in milestone_branch.live_records(runtime_root, key).values():
            merged = [e for e in _binding_events(runtime_root, key, record)
                      if e.get("event") in ("merged", "merged_squashed") and str(e.get("at", "")) >= step_started]
            derived = derive_pr_merged(record) if merged else None
            if derived is not None:
                events.append(derived)
        _send_derived(events, notify.repository_name(managed_repo.root), run_id=run_id)
    except Exception:  # noqa: BLE001
        pass


def _recover_merge_notices(managed_repo: Any, runtime_root: Path, run_id: str | None = None) -> None:
    """Command-entry recovery of ``pr_merged`` (D13): a binding still at
    ``MERGED``/``MERGED_SQUASHED`` was observed by a Controller that may
    have died before enqueueing the notice. Runs before the preflight moves
    the binding; the key is stable, so a notice the server holds answers
    ``200``. Never raises."""
    try:
        notifier = notify.installed()
        if notifier is None or not notifier.active:
            return
        key = milestone_branch.repo_key(gitrepo.common_dir(managed_repo.root))
        events = []
        for record in milestone_branch.live_records(runtime_root, key).values():
            if record.get("state") in milestone_branch.CLOSE_OUT_STATES:
                derived = derive_pr_merged(record)
                if derived is not None:
                    events.append(derived)
        _send_derived(events, notify.repository_name(managed_repo.root), run_id=run_id, recovered=True)
    except Exception:  # noqa: BLE001
        pass


def _notify_release_published(managed_repo: Any, binding: Mapping, run_id: str | None) -> None:
    """``release_published`` for the auto-merge release-wait close-out
    (D2): keyed on the release tag, else the work item and
    ``binding_generation``. Never raises."""
    try:
        if notify.installed() is None:
            return
        release = binding.get("release") or {}
        work_item = binding.get("work_item_id")
        tag = release.get("tag")
        ident = notify.identity("release", tag) if tag else notify.identity(
            "release", work_item, binding.get("binding_generation"))
        title = f"Release published: {tag}" if tag else f"Release settled: {work_item}"
        event = DerivedEvent("release_published", ident, title, work_item,
                             milestone_branch.release_text(release), release.get("url"))
        _send_derived([event], notify.repository_name(managed_repo.root), run_id=run_id)
    except Exception:  # noqa: BLE001
        pass


def notify_refusal(repo: "str | os.PathLike", exc: ControllerError) -> None:
    """``lane_blocked`` for a fail-closed refusal (exit 20) caught in
    ``cli.main`` for ``step``, ``run`` and ``resume`` (D2). The refusal
    writes no job record, so the identity is the SHA-256 of the error class,
    its stable evidence and its message, never the invocation. Never raises."""
    try:
        if notify.installed() is None:
            return
        evidence_block = exc.evidence if isinstance(exc.evidence, Mapping) else {}
        stable = {name: evidence_block.get(name) for name in
                  ("work_item_id", "branch", "state", "binding_generation", "state_revision")}
        ident = notify.identity("refusal", type(exc).__name__, json.dumps(stable, sort_keys=True, default=str),
                                exc.message)
        work_item = evidence_block.get("work_item_id")
        event = DerivedEvent("lane_blocked", ident, f"Blocked: {type(exc).__name__}", work_item, exc.message[:1000])
        # The raw argument (`step .`) has no name; resolved, it names the
        # directory every other event of this repository names.
        _send_derived([event], notify.repository_name(Path(repo).resolve()))
    except Exception:  # noqa: BLE001
        pass


def _outcome_lines(runtime_root: Path, run_id: str) -> "list[dict] | None":
    """The lines of ``runs/<run_id>/notifications.jsonl``, or ``None`` when
    the log does not exist or cannot be read."""
    if not runtime.plain_name(run_id):
        return None
    path = Path(runtime_root) / "runs" / run_id / notify.NOTIFICATIONS_LOG
    try:
        if path.stat().st_size > (1 << 22):
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = []
    for raw in text.splitlines():
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            lines.append(parsed)
    return lines


#: The outcome states that mean "the notice was handled" (D13 iii): attempts
#: were spent or the server holds the key. A server-422 ``duplicate`` counts;
#: an in-process ``duplicate`` says nothing about the first copy.
_HANDLED_OUTCOMES = frozenset({notify.SENT, notify.CONFLICT, notify.REJECTED, notify.FAILED})


def _recoverable(record: Mapping, runtime_root: Path, event: DerivedEvent, repository: str,
                 config_events: Mapping | None, logs: dict | None = None) -> bool:
    """D13 (ii)-(iv): the run that wrote the record had an active notifier,
    its log holds no handled outcome for the derived key, and the event type
    is enabled now."""
    run_id = record.get("run_id")
    if not run_id:
        return False
    if logs is None:
        logs = {}
    if str(run_id) not in logs:  # D6: each examined run's log is read once
        logs[str(run_id)] = _outcome_lines(runtime_root, str(run_id))
    lines = logs[str(run_id)]
    if not lines or not any(line.get("status") == "notifier_active" for line in lines):
        return False
    key = event.key(repository)
    for line in lines:
        if line.get("idempotency_key") != key:
            continue
        status = line.get("status")
        if status in _HANDLED_OUTCOMES or (status == notify.DUPLICATE and line.get("source") == "server"):
            return False
    if event.supersedes and _superseded_handled(event, repository, runtime_root, spent=True, logs=logs):
        return False
    return notify.resolve(event.event_type, config_events).enabled


def _recover_job_notices(results: "list[JobRecord]", runtime_root: Path, managed_repo: Any) -> None:
    """`resume`'s recovery of job events (D13): a record this call
    reconciled to terminal, or a terminal record written within
    :data:`RECOVERY_WINDOW_SECONDS` (at most the :data:`RECOVERY_RECORD_LIMIT`
    most recent), is re-derived and enqueued when :func:`_recoverable`. The
    keys and bodies equal the original's, so a notice the server holds
    answers ``200``. Never raises, and never changes a record."""
    try:
        notifier = notify.installed()
        if notifier is None or not notifier.active:
            return
        repository = notify.repository_name(managed_repo.root)
        now = datetime.datetime.now(datetime.timezone.utc)
        terminal = [r for r in results if r.get("status") in TERMINAL_STATUSES and isinstance(r.get("job_id"), str)]
        terminal.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
        # D13: the bound is on historical records; those reconciled in this call are all examined.
        fresh = [r for r in terminal if r.get("reconciled_this_call")]
        history = [r for r in terminal if not r.get("reconciled_this_call")][:RECOVERY_RECORD_LIMIT]
        logs: dict = {}
        for record in fresh + history:
            if not record.get("reconciled_this_call"):
                try:
                    age = (now - datetime.datetime.fromisoformat(str(record.get("updated_at")))).total_seconds()
                except ValueError:
                    continue
                if age > RECOVERY_WINDOW_SECONDS:
                    continue
            eligible = [e for e in _job_events(record, managed_repo.root)
                        if _recoverable(record, runtime_root, e, repository, notifier.config.events, logs)]
            _send_derived(eligible, repository, run_id=record.get("run_id"), recovered=True)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Run records (`workflow-controller-release-runtime-observability` CP5):
# `runs/<run_id>.json` and `runs/<run_id>/events.jsonl`, written by the one
# process that owns the run. Both are best-effort and read by no lifecycle
# decision.
# ---------------------------------------------------------------------------

RUN_SCHEMA_VERSION = 1
RUN_STATE_RUNNING = "running"
RUN_STATE_ENDED = "ended"
RUN_STATE_INTERRUPTED = "interrupted"


class RunRecord:
    """One ``step``/``run`` invocation's run record and event log. The
    per-run ``seq`` is held here, in the owning process; nothing else
    appends to the log. Every write is best-effort."""

    def __init__(self, runtime_root: Path, *, command: str, target_repo: str, max_steps: int | None,
                 ident: Any) -> None:
        self.runtime_root = runtime_root
        self.run_id = _new_job_id()
        self._seq = 0
        now = _now()
        self.record: dict = {
            "schema_version": RUN_SCHEMA_VERSION,
            "run_id": self.run_id,
            "command": command,
            "target_repo": target_repo,
            "max_steps": max_steps,
            "controller_process": _controller_process(),
            "controller_runtime": identity.runtime_record(ident),
            "state": RUN_STATE_RUNNING,
            "exit_code": None,
            "job_ids": [],
            "current_job_id": None,
            "started_at": now,
            "updated_at": now,
            "ended_at": None,
        }
        self._flush()
        self.event("run_started")
        notify.note_run_opened(self.run_id)

    def _flush(self) -> None:
        self.record["updated_at"] = _now()
        runtime.write_json_best_effort(self.runtime_root, f"runs/{self.run_id}.json", self.record)

    def event(self, event: str, **details: Any) -> None:
        self._seq += 1
        runtime.append_jsonl_best_effort(self.runtime_root, f"runs/{self.run_id}/events.jsonl", {
            "v": EVENT_LOG_VERSION, "seq": self._seq, "at": _now(), "run_id": self.run_id, "event": event,
            **details,
        })

    def job_started(self, job_id: str) -> None:
        self.record["job_ids"] = [*self.record["job_ids"], job_id]
        self.record["current_job_id"] = job_id
        self._flush()
        self.event("job_started", job_id=job_id)

    def job_ended(self, job_id: str, status: str) -> None:
        self.record["current_job_id"] = None
        self._flush()
        self.event("job_ended", job_id=job_id, status=status)

    def close(self, exit_code: int) -> None:
        self.record.update(state=RUN_STATE_ENDED, exit_code=exit_code, ended_at=_now())
        self._flush()
        self.event("run_ended", exit_code=exit_code)
        self._notify_finished(exit_code)
        _OPEN_RUNS.pop(self.run_id, None)

    def _notify_finished(self, exit_code: int) -> None:
        """``run_finished`` (D2, D5): enqueued before the final flush so it
        is never lost with the daemon thread, then the counts at close are
        written to this log from the main thread (single writer). Not sent
        for exit 16 (``--max-steps``, the run's normal end, D11). Never
        raises."""
        try:
            notifier = notify.installed()
            if notifier is None:
                return
            if exit_code != 16:
                meaning = RUN_EXIT_MEANING.get(exit_code, f"exit {exit_code}")
                notify.send("run_finished", repository=notify.repository_name(str(self.record["target_repo"])),
                            ident=str(self.run_id), title=f"Run finished: {meaning}",
                            message=f"The {self.record['command']} run ended with exit code {exit_code}: {meaning}.",
                            run_id=self.run_id)
            notify.flush()
            if notifier.active:
                self.event("notifications_summary", **notify.summary())
        except Exception:  # noqa: BLE001
            pass

    def interrupt(self) -> None:
        """Ctrl-C: ``current_job_id`` is kept -- its worker may still run."""
        self.record.update(state=RUN_STATE_INTERRUPTED, exit_code=None, ended_at=_now())
        self._flush()
        self.event("run_interrupted")
        _OPEN_RUNS.pop(self.run_id, None)

    def discard(self) -> None:
        """Unregister without writing: the record stays ``running``."""
        _OPEN_RUNS.pop(self.run_id, None)


def _controller_process() -> dict | None:
    """This process's identity, as ``worker.capture_worker_process`` records
    a worker's -- ``None`` if it cannot be read, since the run record is
    best-effort and must never stop the run it describes."""
    try:
        return worker.capture_worker_process(os.getpid()).to_dict()
    except Exception:  # noqa: BLE001 -- best-effort by contract
        return None


#: Runs open in this process, by id -- how :func:`execute_step`'s
#: ``run_id`` reaches the run whose log it mirrors job events into.
_OPEN_RUNS: dict[str, RunRecord] = {}


def open_run(runtime_root: Path, *, command: str, target_repo: str, max_steps: int | None,
             ident: Any) -> RunRecord:
    """Create and register a run record (state ``running``). Never raises
    for a failed write: the record is best-effort."""
    run = RunRecord(runtime_root, command=command, target_repo=target_repo, max_steps=max_steps, ident=ident)
    _OPEN_RUNS[run.run_id] = run
    return run


def _run_job_started(run_id: str | None, job_id: str) -> None:
    run = _OPEN_RUNS.get(run_id) if run_id is not None else None
    if run is not None:
        run.job_started(job_id)


def _run_job_ended(run_id: str | None, job_id: str, status: str, record: Mapping | None = None) -> None:
    """Mirror a job's end into its run, then hand the terminal ``record`` it
    wrote to the notifier (`derive_job_event` is the single source of the
    job-outcome events; this only passes the record on)."""
    run = _OPEN_RUNS.get(run_id) if run_id is not None else None
    if run is not None:
        run.job_ended(job_id, status)
    if record is not None:
        _notify_job_record(record, run_id)


def _pending_handoff(runtime_root: Path) -> dict | None:
    return runtime.read_json(runtime_root / "handoff.json")


#: The ``worker_streams.format`` every ``LAUNCHED`` record written since
#: ``workflow-controller-release-runtime-observability`` CP4 carries.
WORKER_STREAM_FORMAT = "stream-json"


def _create_worker_streams(runtime_root: Path, job_id: str) -> dict:
    """Create ``jobs/<job_id>/worker.stdout`` and ``worker.stderr`` empty
    (``runtime.create_log_file``: contained, ``O_EXCL``, mode ``0o600``)
    before the worker is spawned, and return the record's
    ``worker_streams`` block, so a follower can find the logs before the
    worker writes anything. ``events_path`` names the job's lifecycle event
    log beside them. An ``OSError`` is wrapped in
    :class:`~controller.errors.WorkerLaunchError`: no worker exists yet, so
    the caller records ``WorkerNotStarted``, exactly as for a ``Popen``
    failure."""
    paths = {}
    for key, name in (("stdout_path", "worker.stdout"), ("stderr_path", "worker.stderr")):
        rel = f"jobs/{job_id}/{name}"
        try:
            paths[key] = str(runtime.create_log_file(runtime_root, rel))
        except OSError as exc:
            raise WorkerLaunchError(
                f"could not create the worker's stream file {rel} under {runtime_root}: {exc}",
                evidence={"runtime_root": str(runtime_root), "path": rel, "os_error": str(exc)},
            ) from exc
    return {
        "format": WORKER_STREAM_FORMAT,
        **paths,
        "events_path": str(Path(paths["stdout_path"]).parent / "events.jsonl"),
    }


def _announce_group_drain(pid: int, remaining_pids: list[int]) -> None:
    """The drain line. An ``OSError`` writing it is ignored: a closed
    stderr must not end the worker's group (``on_group_drain``'s own
    contract would)."""
    if remaining_pids:
        waiting = (f"waiting for {len(remaining_pids)} process(es) still in its process group: "
                   f"{' '.join(str(member) for member in remaining_pids)}")
    else:
        waiting = "waiting for an unknown number of processes still in its process group"
    try:
        print(f"worker pid {pid} exited; {waiting}", file=sys.stderr, flush=True)
    except OSError:
        pass


def _protocol_gate_block(decision: Decision) -> dict | None:
    """The job record's ``protocol_gate`` block of a gate ``decision`` (NF3 D1): the Workflow's ``row``,
    ``disposition``, ``action_id`` and ``reason_code`` of the answer it was made over (all ``None`` for a gate
    with no answer) and the Controller's own ``code`` (``None`` for a gate the Workflow answered itself).
    ``None`` for a decision with neither, so a legacy gate record is unchanged."""
    info = decision.protocol
    if info is None and decision.gate_code is None:
        return None
    reason = info.document.get("reason") if info is not None else None
    reason_code = reason.get("code") if isinstance(reason, Mapping) else None
    return {"row": None if info is None else info.row, "disposition": None if info is None else info.disposition,
            "action_id": None if info is None else info.action_id,
            "reason_code": reason_code if isinstance(reason_code, str) else None, "code": decision.gate_code}


def _no_launch_record(
    runtime_root: Path, managed_repo: Any, ident: Any, work_item_id: str | None, observed_phase: Any,
    pre_state: dict, decision: Decision, *, status: str, run_id: str | None = None,
    extra: Mapping | None = None,
) -> JobRecord:
    """The single-flush record for every outcome that never reaches a
    worker launch: ``GATE_BLOCKED``, ``DECLINED``, ``HANDOFF_PENDING``.
    ``extra`` adds additive fields (the tester step's ``functional`` block).
    Its one event is the status itself, carrying the decision's reason;
    a run mirrors it as a job that started and ended at once."""
    job_id = _new_job_id()
    now = _now()
    record: JobRecord = {
        **_identity_block(managed_repo, ident, work_item_id, observed_phase, job_id),
        "pre_state": _durable_pre_state(pre_state),
        "selected_action": _selected_action_dict(decision),
        "status": status,
        "human_gate_pending": (
            _human_gate_dict(decision.gate) if status == STATUS_GATE_BLOCKED else None
        ),
        "handoff_pending": status == STATUS_HANDOFF_PENDING,
        "created_at": now,
        "updated_at": now,
    }
    if run_id is not None:
        record["run_id"] = run_id
    if status == STATUS_GATE_BLOCKED and (block := _protocol_gate_block(decision)) is not None:
        record["protocol_gate"] = block
    if extra:
        record.update(extra)
    details: dict = {"reason": decision.reason}
    if status == STATUS_GATE_BLOCKED:
        details["what_is_required"] = decision.gate.what_is_required
    _run_job_started(run_id, job_id)
    record = _persist(runtime_root, job_id, record, event=_final_event(status), details=details)
    _run_job_ended(run_id, job_id, status, record)
    return record


#: ``reconciliation_evidence.code`` of a job whose worker left the bound
#: milestone branch, or rewrote it (trunk-branch-pr-release-orchestration
#: CP8).
BRANCH_INVARIANT_VIOLATED_CODE = "BranchInvariantViolated"


def _branch_binding_block(binding: Mapping, pre_step_tip: str | None) -> dict:
    return {"work_item_id": binding["work_item_id"], "branch": binding["branch"], "pre_step_tip": pre_step_tip}


def _worker_disallowed_tools(route: routing.ResolvedRoute, binding: Mapping | None) -> tuple[str, ...]:
    return routing.worker_disallowed_tools(route, branch_bound=binding is not None)


def _branch_invariant_violation(root: Path, runtime_root: Path, record: Mapping) -> dict | None:
    """The post-step verification of a job launched under a binding (its
    record's ``branch_binding``): ``None`` when it holds or no binding
    governed the job, else the ``BranchInvariantViolated`` evidence. A
    missing pre-step tip is itself a violation: there is nothing the new
    tip can be shown to descend from."""
    block = record.get("branch_binding")
    if block is None:
        return None
    ctx = milestone_branch.Context(repo_root=root, runtime_root=runtime_root)
    try:
        if block.get("pre_step_tip") is None:
            raise BranchInvariantViolatedError(
                f"the job recorded no pre-step tip for {block.get('branch')}", evidence=dict(block))
        milestone_branch.verify_post_step(ctx, block, block["pre_step_tip"])
    except ControllerError as exc:  # an undecidable Git read fails closed too (I9)
        return {"code": BRANCH_INVARIANT_VIOLATED_CODE, "error": type(exc).__name__, "message": exc.message,
                "evidence": exc.evidence}
    return None


def _branch_gate_record(runtime_root: Path, managed_repo: Any, ident: Any, snapshot: Any,
                        gate: milestone_branch.Gate, *, run_id: str | None) -> JobRecord:
    """A repository-preflight gate (CP8), recorded through
    :func:`_no_launch_record` as ``GATE_BLOCKED``: the gate's work item and
    its Workflow phase when the state has it (``NO_PHASE`` otherwise, as for
    ``bound_item_missing`` or a trunk gate), and the preflight's
    :class:`~controller.decision.HumanGate`, phase ``MILESTONE_BRANCH``."""
    view = snapshot.work_items.get(gate.work_item_id) if gate.work_item_id is not None else None
    work_item = target_state.NoWorkItemYet if view is None else view
    phase = NO_PHASE if view is None else view.phase
    decision = Decision(
        observed_phase=phase,
        evidence=(f"repository preflight: {gate.code} ({gate.branch})",
                  *(f"exit: {exit_}" for exit_ in gate.exits)),
        action=None, automatic=False, gate=branch_human_gate(str(managed_repo.root), gate),
        declined=False, reason=gate.message,
    )
    pre_state = _capture_pre_state(managed_repo, snapshot, work_item)
    return _no_launch_record(runtime_root, managed_repo, ident, gate.work_item_id, phase, pre_state, decision,
                             status=STATUS_GATE_BLOCKED, run_id=run_id)


def _protocol_block(decision: Decision) -> dict:
    """The job record's optional ``protocol`` block (plan D.1), written only
    for a protocol job: the decision as received, its state identity, the
    release and protocol version and the managed-script digest map it was
    made under (the reference for that job's own verification and
    ``resume``), and ``reconcile``, filled when the outcome is."""
    info = decision.protocol
    document = dict(info.document)
    return {
        "decision": document,
        "envelope_digest": hashlib.sha256(
            json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest(),
        "action_id": info.action_id,
        "state_identity": info.state_identity,
        "workflow_release": info.release,
        "protocol_version": info.protocol_version,
        "script_sha256": dict(info.script_digests or {}),
        "decided_ns": time.time_ns(),
        "reconcile": None,
    }


def _unstable_gate(managed_repo: Any, work_item: Any, decision: Decision, seen: list,
                   advisories: tuple[str, ...] = ()) -> Decision:
    """The ``decision_unstable`` gate after :data:`protocol_decision.
    MAX_DECISIONS_PER_STEP` stale answers in one step, naming the last two
    state identities (or, for ``plan.start``, the last two
    ``snapshot.work_item_ids``)."""
    last = [value for value in seen[-2:]]
    what = "work item ids" if decision.protocol.state_identity is None else "state identities"
    return protocol_decision.gate_for(
        managed_repo, work_item, decision, protocol_decision.DECISION_UNSTABLE,
        f"the Workflow's state changed under {len(seen)} consecutive decisions, so none was launched; the last "
        f"{what} were {' and '.join(str(value) for value in last)}. Something else is writing the target "
        "repository's state; stop it, then re-run", advisories=advisories)


def _decide_protocol_current(
    managed_repo: Any, *, runtime: Path, snapshot: Any, work_item: Any, work_item_id: str | None,
    pre_state: dict, base: str | None, review_round_caps: review_rounds.RoundCaps = review_rounds.DEFAULT_ROUND_CAPS,
) -> tuple[Decision, Any, dict]:
    """The protocol path's decision, current (plan D.2.1): ``(decision,
    work_item, pre_state)``. The Workflow's ``verify`` runs first (plan A.3):
    an unhealthy repository is the ``workflow_unhealthy`` gate and nothing is
    decided. An ``automatic`` decision is checked against the
    Workflow before anything is recorded and, when stale, discarded and
    re-decided from a fresh read -- at most
    :data:`protocol_decision.MAX_DECISIONS_PER_STEP` decisions per step,
    after which the answer is the ``decision_unstable`` gate. The loop guard
    (:func:`_no_progress_gate`) then the review round cap
    (:func:`_review_cap_gate`) apply to the decision that stands.
    Every other disposition is a gate or a no-action answer that launches
    nothing, so it is returned as the Workflow gave it."""
    # Plan A.3: the Workflow's own `verify` is the step's protocol preflight;
    # an unhealthy answer is a gate, and nothing is decided.
    # The first decision is the shared entry point `explain` also uses
    # (D4): one preflight per step; a retry re-decides with its advisories.
    seen: list = []
    advisories: tuple[str, ...] = ()
    for _attempt in range(protocol_decision.MAX_DECISIONS_PER_STEP):
        if _attempt == 0:
            decision, advisories = protocol_decision.decide_after_preflight(managed_repo, work_item, base=base)
        else:
            decision = protocol_decision.decide(managed_repo, work_item, base=base, advisories=advisories)
        if decision.protocol is None or not decision.automatic:
            return decision, work_item, pre_state
        info = decision.protocol
        seen.append(info.state_identity if info.state_identity is not None
                    else tuple((info.document.get("snapshot") or {}).get("work_item_ids") or ()))
        if protocol_decision.check_currency(managed_repo, decision).current:
            gate = _no_progress_gate(runtime, managed_repo, work_item, decision, advisories=advisories) \
                or _review_cap_gate(runtime, managed_repo, work_item, decision, review_round_caps,
                                    advisories=advisories)
            return (decision if gate is None else gate), work_item, pre_state
        snapshot = target_state.read(managed_repo)
        work_item = target_state.select_work_item(snapshot, work_item_id=work_item_id)
        pre_state = _capture_pre_state(managed_repo, snapshot, work_item)
    return _unstable_gate(managed_repo, work_item, decision, seen, advisories), work_item, pre_state


def _protocol_job_class(record: Any, target_repo: str, work_item_id: str | None, action_id: str) -> tuple | None:
    """For the loop guard: ``((created_at, decided_ns, job_id), counted, end_identity,
    start_identity, worker_report)``
    of a record that is a protocol job of this repository for this ``(work
    item, action id)`` pair, else ``None``. ``counted`` is ``None`` for a job
    that is neither a ``no_progress`` nor a reset (a ``FAILED`` job, an
    interrupted one, one with no reconcile class yet), else the reconcile
    class; ``end_identity`` is the state identity the job's reconcile found
    the work item at when it ended, ``start_identity`` the one it was decided
    at; either is ``None`` when the record keeps none. ``worker_report`` is
    :func:`_worker_report` (one line of at most 400 characters), empty when the job is not counted."""
    if not isinstance(record, dict) or record.get("target_repo") != target_repo:
        return None
    block = record.get("protocol")
    if not isinstance(block, dict) or block.get("action_id") != action_id \
            or record.get("work_item_id") != work_item_id:
        return None
    decided_ns = block.get("decided_ns")
    key = (str(record.get("created_at")), decided_ns if isinstance(decided_ns, int) else 0,
           str(record.get("job_id")))
    reconcile = block.get("reconcile")
    reconcile_class = reconcile.get("class") if isinstance(reconcile, dict) else None
    reconcile_to = reconcile.get("to") if isinstance(reconcile, dict) else None
    end_identity = reconcile_to.get("state_identity") if isinstance(reconcile_to, dict) else None
    if record.get("status") == STATUS_FINISHED and isinstance(reconcile_class, str):
        return key, reconcile_class, end_identity, block.get("state_identity"), _worker_report(record)
    return key, None, None, None, ""


_REPORT_LIMIT = 400

#: The requirements a gate policy can name in a refusal (``REQUIRE_VALUES`` of the Workflow's gate policy;
#: keep in step with it -- a requirement missing here falls back to the ``unmet`` rule).
_POLICY_REQUIREMENTS = ("distinct_reviewer_models",)


def _names_requirement(after_unmet: str) -> bool:
    """The text after an ``unmet:`` begins an entry list (``[``) or a requirement the policy names
    (up to the next ``;``), not an unrelated mention."""
    rest = after_unmet.lstrip()
    return rest.startswith("[") or rest.split(";", 1)[0].startswith(_POLICY_REQUIREMENTS)


def _worker_report(record: dict) -> str:
    """What the worker said it did, one line of at most 400 characters: a refused
    ``/satisfy-gate`` names the requirement that is unmet there, and ``explain``
    and the loop guard repeat it. A report over the limit is cut
    from its last ``unmet:`` that is followed by a requirement, else from the first named
    requirement, else from the last ``unmet:``, else from the word ``unmet``, so the
    requirement survives the length limit."""
    worker_block = record.get("worker")
    excerpt = worker_block.get("result_excerpt") if isinstance(worker_block, dict) else None
    if not isinstance(excerpt, str):
        return ""
    line = " ".join(excerpt.split())
    if len(line) <= _REPORT_LIMIT:
        return line
    lowered = line.lower()
    # The refusal names its requirement after the last ``unmet:`` that is followed by one; failing
    # that, at the first requirement the policy knows by name; failing that, from the last
    # ``unmet:``, then the first word ``unmet``.
    marker = -1
    at = lowered.rfind("unmet:")
    while at >= 0 and marker < 0:
        if _names_requirement(lowered[at + len("unmet:"):]):
            marker = at
        at = lowered.rfind("unmet:", 0, at)
    if marker < 0:
        named = [at for at in (lowered.find(name) for name in _POLICY_REQUIREMENTS) if at >= 0]
        marker = min(named) if named else (lowered.rfind("unmet:") if "unmet:" in lowered else lowered.find("unmet"))
    if marker > 0:
        line = line[marker:]
    return line if len(line) <= _REPORT_LIMIT else line[:_REPORT_LIMIT - 1] + "\u2026"


def _protocol_job_classes(runtime_root: Path, managed_repo: Any, work_item_id: str | None,
                          action_id: str) -> list[tuple]:
    """The reconciled protocol jobs for ``(work item, action id)``, unordered, each as
    ``_protocol_job_class`` returns it; a job not yet reconciled is left out."""
    found = []
    for record in _stored_job_records(runtime_root):
        classified = _protocol_job_class(record, str(managed_repo.root), work_item_id, action_id)
        if classified is not None and classified[1] is not None:
            found.append(classified)
    return found


def last_refusal_report(runtime_root: Path, managed_repo: Any, work_item: Any, decision: Decision) -> str:
    """What the most recent worker for the decided action reported, when that job ended
    without progress and the work item has not moved since (else ``""``): ``explain``
    shows it so a refused ``/satisfy-gate``'s unmet requirement is visible after the
    first refusal, before the loop guard applies."""
    info = decision.protocol
    if info is None or info.action_id is None:
        return ""
    work_item_id = None if work_item is target_state.NoWorkItemYet else work_item.work_item_id
    if info.action_id == protocol_decision.PLAN_START:
        work_item_id = None
    found = _protocol_job_classes(runtime_root, managed_repo, work_item_id, info.action_id)
    if not found:
        return ""
    last = max(found, key=lambda entry: entry[0])
    if last[1] != "no_progress":
        return ""
    if info.state_identity is not None and last[2] is not None and last[2] != info.state_identity:
        return ""
    return last[4]


def _no_progress_gate(runtime_root: Path, managed_repo: Any, work_item: Any, decision: Decision,
                      advisories: tuple[str, ...] = ()) -> Decision | None:
    """The loop guard of a protocol target (plan D.3): the ``no_progress_repeated``
    gate when the two most recent protocol jobs for this ``(work item,
    action id)`` pair both ended ``no_progress``, else ``None``. A job that
    made progress or reached a gate resets the count; a ``FAILED`` or
    interrupted job, or one not yet reconciled, is skipped -- neither counted
    nor a reset. Keyed on the pair, never on the state identity; but a streak
    ends once the work item has moved since a counted job ended (the next
    job was decided at, or the current decision has, a state identity that
    differs from the one that job's reconcile left), because that change did
    not come from the counted jobs themselves; the two jobs counted must
    form one contiguous streak."""
    info = decision.protocol
    if info.action_id is None:
        return None
    work_item_id = None if work_item is target_state.NoWorkItemYet else work_item.work_item_id
    if info.action_id == protocol_decision.PLAN_START:
        work_item_id = None
    found = _protocol_job_classes(runtime_root, managed_repo, work_item_id, info.action_id)
    recent = sorted(found, key=lambda entry: entry[0], reverse=True)[:2]
    if len(recent) < 2 or any(entry[1] != "no_progress" for entry in recent):
        return None
    last_end = recent[0][2]
    if info.state_identity is not None and last_end is not None and last_end != info.state_identity:
        return None
    # The two must be one contiguous streak: the newer job was decided where the older one ended.
    older_end, newer_start = recent[1][2], recent[0][3]
    if older_end is not None and newer_start is not None and older_end != newer_start:
        return None
    jobs = " and ".join(entry[0][2] for entry in recent)
    report = recent[0][4]
    return protocol_decision.gate_for(
        managed_repo, work_item, decision, protocol_decision.NO_PROGRESS_REPEATED,
        f"the last two jobs for {info.action_id}"
        + ("" if work_item_id is None else f" on {work_item_id}")
        + f" ({jobs}) both ended without progress, so a third is not launched; read their records, then "
        "change the work item (take the action by hand, or fix what stops it) and the count restarts"
        + (f"; the last worker reported: {report}" if report else ""),
        advisories=advisories)


def _stored_job_records(runtime_root: Path) -> list[dict]:
    """Every readable job record under ``runtime_root``, in file order; an
    unreadable or non-object file is skipped (the same reads the loop guard
    makes)."""
    jobs_dir = Path(runtime_root) / "jobs"
    try:
        paths = sorted(jobs_dir.glob("*.json")) if jobs_dir.is_dir() else []
    except OSError:
        return []
    records = []
    for path in paths:
        if not _is_regular_job_file(path):
            continue
        try:
            record = json.loads(path.read_text())
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _review_cap_gate(runtime_root: Path, managed_repo: Any, work_item: Any, decision: Decision,
                     caps: review_rounds.RoundCaps, advisories: tuple[str, ...] = ()) -> Decision | None:
    """The review round cap of a protocol target (review-convergence D2, D3,
    D4; workflow-controller-round-caps D2, D5): the ``review_round_cap_reached``
    gate when the decision is a capped action. With the Workflow's split
    counts, an apply stops at either cap and a local review at the local one;
    without them the single round is checked against the external cap as the
    one cap was (``apply_review`` at round >= cap, ``review.local`` at round >
    cap). That round is the Workflow's own, else the Controller's count over
    the stored records (:mod:`controller.review_rounds`). Nothing is launched
    or written."""
    info = decision.protocol
    if info is None or info.action_id not in review_rounds.CAPPED_ACTIONS \
            or work_item is target_state.NoWorkItemYet:
        return None
    stage = review_rounds.stage_of(info.action_id)
    snapshot = info.document.get("snapshot") if isinstance(info.document, dict) else None
    split = review_rounds.split_rounds(snapshot, stage)
    if split is not None:
        fired = review_rounds.split_cap_decision(info.action_id, split, caps)
        if fired is None:
            return None
        return _cap_gate(managed_repo, work_item, decision, stage, fired, caps, advisories,
                         f"local round {split.local} and external round {split.external} "
                         "(given by the Workflow as split counts)",
                         split.local if fired == review_rounds.CAP_LOCAL else split.external, split=True)
    round_number, source = review_rounds.current_round(
        snapshot, stage, _stored_job_records(runtime_root),
        target_repo=str(managed_repo.root), work_item_id=work_item.work_item_id)
    if not review_rounds.cap_decision(info.action_id, round_number, caps.external):
        return None
    counted = ""
    if source == review_rounds.SOURCE_WORKFLOW:
        counted = " (given by the Workflow"
    elif source == review_rounds.SOURCE_JOBS:
        counted = " (counted from the Controller's job records, not given by the Workflow"
        counted += "; the Workflow's own count may be higher" if stage == review_rounds.STAGE_PLAN else ""
    counted += ("; " if counted else " (") + "the Workflow gave no split counts, so this single number is checked against the external cap)"
    return _cap_gate(managed_repo, work_item, decision, stage, review_rounds.CAP_EXTERNAL, caps, advisories,
                     f"round {round_number}{counted}", round_number)


def external_review_cap_gate(managed_repo: Any, work_item: Any, decision: Decision,
                             caps: review_rounds.RoundCaps, advisories: tuple[str, ...] = ()) -> Decision | None:
    """The external cap at an external review gate a review job would courier
    (workflow-controller-round-caps D2): the ``review_round_cap_reached`` gate
    when the Workflow gave split counts and the external count has reached its
    cap, else ``None`` (no split counts means no external cap, as before).
    ``step`` calls it once it has chosen to run a review and ``explain`` where
    it reports that choice, so both answer the same gate."""
    info = decision.protocol
    if info is None or info.action_id not in review_rounds.EXTERNAL_REVIEW_ACTIONS \
            or work_item is target_state.NoWorkItemYet:
        return None
    stage = review_rounds.stage_of(info.action_id)
    snapshot = info.document.get("snapshot") if isinstance(info.document, dict) else None
    split = review_rounds.split_rounds(snapshot, stage)
    if split is None or review_rounds.split_cap_decision(info.action_id, split, caps) is None:
        return None
    return _cap_gate(managed_repo, work_item, decision, stage, review_rounds.CAP_EXTERNAL, caps, advisories,
                     f"local round {split.local} and external round {split.external} "
                     "(given by the Workflow as split counts)", split.external, split=True)


def _cap_gate(managed_repo: Any, work_item: Any, decision: Decision, stage: str, fired: str,
              caps: review_rounds.RoundCaps, advisories: tuple[str, ...], where: str, count: int,
              split: bool = False) -> Decision:
    """The ``review_round_cap_reached`` gate (D5): the stage, which cap fired,
    the round and the cap, and the three ways on. ``split`` names the fired
    cap's round beside the cap (the ``where`` text names both rounds)."""
    info = decision.protocol
    cap = caps.local if fired == review_rounds.CAP_LOCAL else caps.external
    setting = f"review.{fired}_round_cap"
    option = f"--review-{fired}-round-cap"
    round_of = f"{fired} round {count}" if split else f"round {count}"
    return protocol_decision.gate_for(
        managed_repo, work_item, decision, protocol_decision.REVIEW_ROUND_CAP_REACHED,
        f"{work_item.work_item_id} is at {stage} review {where}; {stage} review {round_of} has reached the "
        f"{fired} round cap of {cap} ({setting}), so {info.action_id} is not launched. The Controller never "
        f"accepts at the cap itself; you can (1) raise the cap and re-run (`{option} N`, or the {setting} "
        f"setting; the cap applies to one command, so the next plain run stops again at the next capped "
        f"action, and `explain` shows the setting's cap, not a flag's); (2) accept at the cap with "
        f"/approve-review, where the Workflow's gate is reachable (after a REVISE, with the confirmation it asks for); or "
        f"(3) withdraw and re-scope with /milestone-plan {work_item.work_item_id}",
        advisories=advisories)


def _worker_route(decision: Decision, work_item: Any, options: routing.RoutingOptions) -> routing.ResolvedRoute:
    """The launched worker's route (automatic-lifecycle-orchestration CP6):
    its role, from durable state only (the observed phase, the selected
    command and the work item's ``registry_complete``; a ``NoWorkItemYet``
    bootstrap has none), resolved against the operator's overrides."""
    if decision.protocol is not None:
        # A protocol job is routed by its action id's route key, never by a
        # command stem (orchestration-protocol-v1 C.3).
        return options.resolve(decision.protocol.route)
    registry_complete = None if work_item is target_state.NoWorkItemYet else work_item.registry_complete
    role = routing.role_for(decision.observed_phase, decision.action.command, registry_complete)
    return options.resolve(role)


def _adapter_role(route: routing.ResolvedRoute) -> str:
    """The adapter role ``route``'s role is launched as (h4e2b, D1)."""
    return routing.ADAPTER_ROLE[route.role]


def _launcher_error(entry: routing.ResolvedRoute) -> BaseException | None:
    """The chain probe for "unavailable": the error ``for_harness`` raises
    for an entry whose launcher cannot be resolved for the entry's adapter
    role, else ``None``. It checks no Codex build (h4e2b, D1)."""
    try:
        worker_launch.for_harness(entry.harness, _adapter_role(entry))
    except ControllerError as exc:
        return exc
    return None


def _chain_admit(usage_gate: Callable[..., Any] | None) -> Callable[[routing.ResolvedRoute, str], Any]:
    """The chain probe for "held": the usage gate for the entry's provider;
    no gate admits every entry with no token."""
    def admit(entry: routing.ResolvedRoute, provider: str) -> Any:
        if usage_gate is None:
            return None
        return usage_gate(entry, provider=provider)
    return admit


# ---------------------------------------------------------------------------
# The usage budget (`workflow-controller-usage-budget` CP3, plan D6/D7): the
# gate before the job record exists, the job record's `usage` block, the
# reservation's renewal while the worker runs, and the accounting on every
# completion path, replayable after a crash.
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class UsageHold:
    """:func:`execute_step`'s third outcome (D7): the usage gate refused the
    job before its record existed, so nothing was recorded or launched. The
    fields are :class:`usage.Hold`'s; ``preflight_events`` are the branch
    preflight's events of this attempt, so a hold after a preflight action
    is not silent."""

    provider: str
    window: str
    percent: float
    forecast: float
    resume_at: float | None
    reason: str
    waitable: bool
    resets_at: float | None = None
    outstanding: bool = False
    preflight_events: tuple = ()
    #: The hold is a usage limit reached *mid-job* (usage-limit-mid-job D6): a
    #: worker ran and changed nothing, so the messages must not say "nothing
    #: was started". False for every hold the usage gate produces.
    mid_job: bool = False


def _as_usage_hold(hold: Any, preflight_events: list[str]) -> UsageHold:
    return UsageHold(
        provider=hold.provider, window=hold.window, percent=hold.percent, forecast=hold.forecast,
        resume_at=hold.resume_at, reason=hold.reason, waitable=hold.waitable,
        resets_at=getattr(hold, "resets_at", None), outstanding=getattr(hold, "outstanding", False),
        preflight_events=tuple(preflight_events),
    )


def usage_now() -> float:
    """The usage budget's clock, epoch seconds (the shared record's times).
    Tests replace it; ``cli``'s gate and wait read the same one."""
    return time.time()


#: The renewal ticker's ``wait`` (``usage.RenewalTicker``); ``None`` waits
#: on the ticker's own stop event. Tests replace it to step the ticker.
usage_ticker_wait: Callable[[float], bool] | None = None

#: The `usage` block's accounting figures, copied from the ledger entry
#: when the job is accounted (D6, Deltas).
_USAGE_FIGURES = ("five_hour", "weekly", "five_hour_after_reset", "weekly_after_reset", "charged", "delta")


def never_launched(record: Mapping) -> bool:
    """Whether a terminal record's worker structurally never started (D6,
    What the sweep settles): (i) ``INTERRUPTED`` with no
    ``expected_transition`` -- the record a ``PLANNED`` one becomes under
    :func:`_reconcile_planned`, since every record that was ever ``LAUNCHED``
    carries that key -- or (ii) ``FAILED`` with the
    ``reconciliation_evidence.code`` of :func:`_launch_job`'s
    ``not_started()`` (``WorkerNotStarted`` or ``decision_stale_at_launch``).
    Anything else, a terminal status a future reconciler writes included,
    is not released and falls to the conservative ``unknown`` charge."""
    if record.get("kind") == REVIEW_KIND:
        return _review_never_launched(record)
    if record.get("kind") == FUNCTIONAL_KIND:
        return _functional_never_launched(record)
    status = record.get("status")
    if status == STATUS_INTERRUPTED and "expected_transition" not in record:
        return True
    if status == STATUS_FAILED:
        evidence_block = record.get("reconciliation_evidence")
        code = evidence_block.get("code") if isinstance(evidence_block, Mapping) else None
        return code in (WORKER_NOT_STARTED_CODE, protocol_decision.DECISION_STALE_AT_LAUNCH)
    return False


def _functional_never_launched(record: Mapping) -> bool:
    """:func:`never_launched` for a tester record: launch intent decides, as for a review."""
    block = record.get("functional")
    if not isinstance(block, Mapping):
        return False
    return block.get("launched") is not True or block.get("not_started") is True


def _review_never_launched(record: Mapping) -> bool:
    """:func:`never_launched` for a review record (codex-reviewer D9): launch
    intent decides, not ``expected_transition``. A record flushed ``LAUNCHED``
    with ``review.launched`` is treated as launched whether or not
    ``worker_process`` was flushed, and is charged at the forecast; only a
    record with no intent, or one whose spawn is confirmed never to have
    happened (a refused boundary), is released with a zero charge. A record
    whose review block cannot be read is not released."""
    block = record.get("review")
    if not isinstance(block, Mapping):
        return False
    return block.get("launched") is not True or block.get("not_started") is True


def _usage_reservation_seconds(record: Mapping) -> float:
    """``usage.reservation_seconds`` as the job recorded it in its
    ``controller_settings`` block, else the D4 default."""
    settings_block = record.get("controller_settings")
    values = settings_block.get("values") if isinstance(settings_block, Mapping) else None
    value = values.get("usage.reservation_seconds") if isinstance(values, Mapping) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return value
    return usage.Limits().reservation_seconds


def _usage_start_block(runtime_root: Path, token: str) -> dict:
    """The ``usage`` block written at record creation (D6): the original
    baseline of the reservation ``token`` names, so a recovered job keeps it
    even after the reservation has gone."""
    shared = usage.load_record(runtime_root)
    reservation = shared["reservations"].get(token) or shared["lapsed"].get(token) or {}
    baseline = reservation.get("baseline") or {}
    five = baseline.get(usage.FIVE_HOUR) or {}
    weekly = baseline.get(usage.WEEKLY) or {}
    return {
        "token": token, "provider": reservation.get("provider"), "role": reservation.get("role"),
        "model": reservation.get("model"), "repository": reservation.get("repository"),
        "run_id": reservation.get("run_id"), "started_at": reservation.get("created_at"),
        "window_resets_at": five.get("window_resets_at"), "five_hour_start": five.get("start"),
        "weekly_start": weekly.get("start"),
        "reserved_five_hour": (reservation.get(usage.FIVE_HOUR) or {}).get("amount"),
        "reserved_weekly": (reservation.get(usage.WEEKLY) or {}).get("amount"),
        "accounting": "open",
    }


def _usage_end_block(block: Mapping, stdout_path: str) -> tuple[dict, dict, dict]:
    """``(block, first, last)``: the ``usage`` block with the end figures of
    the worker's stream and ``accounting: "pending"``, for the ``COMPLETED``
    write that reads the stream (D6, Crash-safe replay), and the stream's
    first and last readings by window. Like the telemetry block it never
    raises: a stream that cannot be read has no end reading (an ``unknown``
    delta, charged at the forecast)."""
    first: dict = {}
    last: dict = {}
    try:
        # A path, never text: `read_claude_stream_span` reads a `str` as the stream itself.
        first, last = usage.read_claude_stream_span(Path(stdout_path))
    except Exception:  # noqa: BLE001 -- the completion write never fails on usage
        first, last = {}, {}
    return _usage_end_fields(block, first, last), first, last


def _usage_end_fields(block: Mapping, first: Mapping, last: Mapping) -> dict:
    """``block`` with the end figures of ``last`` (and the baseline-lowering
    ``first``) and ``accounting: "pending"``. A review job passes the readings
    of its own minimal Codex home as ``last``."""
    five, weekly = last.get(usage.FIVE_HOUR), last.get(usage.WEEKLY)
    first_five, first_weekly = first.get(usage.FIVE_HOUR), first.get(usage.WEEKLY)
    return {
        **block,
        "five_hour_end": five["percent"] if five else None,
        "weekly_end": weekly["percent"] if weekly else None,
        "end_window_resets_at": five["resets_at"] if five else None,
        "weekly_end_resets_at": weekly["resets_at"] if weekly else None,
        # The stream's first readings: a replay lowers the baseline with them.
        "five_hour_first": first_five["percent"] if first_five else None,
        "five_hour_first_resets_at": first_five["resets_at"] if first_five else None,
        "weekly_first": first_weekly["percent"] if first_weekly else None,
        "weekly_first_resets_at": first_weekly["resets_at"] if first_weekly else None,
        "end_observed_at": (five or weekly or {}).get("observed_at"),
        "accounting": "pending",
    }


def _usage_ticker(runtime_root: Path, token: str, reservation_seconds: float) -> usage.RenewalTicker:
    """The reservation's renewal timer (D6), owned by this module: it renews
    every ``usage.renewal_interval`` whatever the worker publishes, and a
    renewal that raises is the ``usage_renew_failed`` event, never a failed
    job."""

    def renew() -> None:
        usage.renew(runtime_root, token, reservation_seconds=reservation_seconds, now=usage_now())

    def on_error(exc: BaseException) -> None:
        usage.append_event(runtime_root, "usage_renew_failed", now=usage_now(), token=token,
                           reason=f"{type(exc).__name__}: {exc}")

    return usage.RenewalTicker(renew, usage.renewal_interval(reservation_seconds), usage_ticker_wait,
                               on_error=on_error)


def _job_record_path(runtime_root: Path, job_id: Any) -> Path | None:
    if not runtime.plain_name(job_id):
        return None
    return runtime_root / "jobs" / f"{job_id}.json"


def _mark_usage_done(runtime_root: Path, job_id: str, token: str, *, action: str, entry: Mapping | None = None,
                     statuses: frozenset = TERMINAL_STATUSES) -> JobRecord | None:
    """Set ``accounting: "done"`` (and the ledger entry's figures, when the
    job was charged) on the job record on disk, with the existing record
    write. Idempotent, and made only to a record whose status is in
    ``statuses`` (terminal; ``_reattach`` also passes its own ``COMPLETED``
    record) and whose block carries ``token``. A sweep reaching a record of
    another target writes the same content its owner would."""
    path = _job_record_path(runtime_root, job_id)
    record = _read_job_record(path) if path is not None else None
    block = record.get("usage") if record is not None else None
    if not isinstance(block, Mapping) or block.get("token") != token or record.get("status") not in statuses:
        return None
    if block.get("accounting") == "done":
        return record
    if entry is None and action in ("charged", "unknown"):
        entry = next((e for e in reversed(usage.load_record(runtime_root)["ledger"]) if e.get("id") == token), None)
    updated = {**block, "accounting": "done"}
    if entry is not None:
        updated.update({key: entry.get(key) for key in _USAGE_FIGURES})
    return _persist(runtime_root, job_id, {**record, "usage": updated}, event="usage_accounted",
                    details={"token": token, "action": action})


def _usage_account(runtime_root: Path, record: JobRecord, *, end_readings: Any = None,
                   stream_start: Mapping | None = None, statuses: frozenset = TERMINAL_STATUSES) -> JobRecord:
    """:func:`_usage_account_readable`, for a shared usage record this
    release may not be able to read (corrupt, or a newer ``version``): the
    job's outcome is never lost to it. The warning and the
    ``usage_record_unreadable`` event are the only effect, the record is
    returned as written (``accounting`` stays ``pending``/``open``), and a
    later sweep under a release that can read the record settles it once."""
    try:
        return _usage_account_readable(runtime_root, record, end_readings=end_readings,
                                       stream_start=stream_start, statuses=statuses)
    except UsageRecordError as exc:
        _warn_usage_record_unreadable(runtime_root, exc)
        return record


def _usage_account_readable(runtime_root: Path, record: JobRecord, *, end_readings: Any = None,
                            stream_start: Mapping | None = None,
                            statuses: frozenset = TERMINAL_STATUSES) -> JobRecord:
    """Account one job this process holds (D6): ``usage.complete`` for its
    token, then ``accounting: "done"``. ``pending`` (end figures present)
    is charged from ``end_readings`` (the stream, live) or the block's
    figures; ``open`` and :func:`never_launched` is released with no
    charge; any other ``open`` record is an ``unknown`` delta charged at the
    forecast. Nothing is charged without the reservation: a settled token is
    marked ``done``, and one neither present nor settled is the recorded
    ``usage_accounting_orphan`` no-op. Returns the record as last written."""
    block = record.get("usage")
    if not isinstance(block, Mapping) or not block.get("token") or block.get("accounting") == "done" \
            or record.get("status") not in statuses:
        return record
    token = block["token"]
    now = usage_now()
    if block.get("accounting") == "pending":
        result = usage.complete(runtime_root, token, end_readings, usage.OUTCOME_OK, now=now, usage_block=block,
                                stream_start=stream_start)
    elif never_launched(record):
        result = usage.complete(runtime_root, token, None, usage.OUTCOME_NOT_STARTED, now=now)
    else:
        result = usage.complete(runtime_root, token, {}, usage.OUTCOME_OK, now=now)
    if result.status == usage.COMPLETE_CHARGED:
        action = "charged" if result.entry and result.entry.get("delta") != "unknown" else "unknown"
    elif result.status == usage.COMPLETE_NOT_STARTED:
        action = "not_started"
    elif result.reason == "already_settled":
        action = "already_settled"
    else:
        action = "orphan"
        usage.append_event(runtime_root, "usage_accounting_orphan", now=now, token=token,
                           repository=block.get("repository"), run_id=block.get("run_id"))
    marked = _mark_usage_done(runtime_root, record["job_id"], token, action=action, entry=result.entry,
                              statuses=statuses)
    return marked if marked is not None else record


def _settle_usage(runtime_root: Path, *, quiet: bool = False) -> list:
    """The crash-safe replay sweep (D6): ``usage.settle_pending`` over every
    reservation bound to a job, with :func:`never_launched`, then
    ``accounting: "done"`` on each record it settled. A runtime root with no
    shared usage record has nothing to settle and is left untouched.

    A record this release cannot read (corrupt, or a newer ``version``) never
    aborts the caller: the sweep is skipped with a warning and an event (the
    warning left out under ``quiet``, for a caller that reports the error
    itself or has already warned), every
    job record's ``accounting`` is left as it is, and the block stays
    ``pending``/``open`` for a release that can read the record."""
    if not (runtime_root / usage.USAGE_FILE).exists():
        return []
    try:
        return _settle_usage_readable(runtime_root)
    except UsageRecordError as exc:
        _warn_usage_record_unreadable(runtime_root, exc, quiet=quiet)
        return []


def _warn_usage_record_unreadable(runtime_root: Path, exc: UsageRecordError, *, quiet: bool = False) -> None:
    """The one stderr line and the ``usage_record_unreadable`` event of a
    skipped sweep or dispatch. ``quiet`` keeps the event and drops the line."""
    if not quiet:
        print(f"workflow-controller: the usage record cannot be read, so usage accounting is skipped "
              f"({exc})", file=sys.stderr)
    usage.append_event(runtime_root, "usage_record_unreadable", now=usage_now(), error=str(exc))


def _settle_usage_readable(runtime_root: Path) -> list:
    """:func:`_settle_usage`'s sweep, for a record that may raise."""

    def load_job(job_id: str) -> Mapping | None:
        path = _job_record_path(runtime_root, job_id)
        if path is None or not os.path.lexists(path):
            return None
        # A record that exists but cannot be read is never "no record":
        # it is left alone, like a non-terminal one.
        return _read_job_record(path) or {"status": None}

    settled = usage.settle_pending(runtime_root, load_job, never_launched, now=usage_now(),
                                   is_terminal=lambda record: record.get("status") in TERMINAL_STATUSES)
    for item in settled:
        _mark_usage_done(runtime_root, item.job_id, item.token, action=item.action)
    return settled


def _usage_dispatch(runtime_root: Path, results: list[JobRecord], *, quiet: bool = False) -> list[JobRecord]:
    """``resume``'s dispatch over the terminal records it reports whose
    accounting is not ``done`` (D6): a settled token is marked ``done``
    with no charge, a present reservation is settled, and a token neither
    present nor settled is the recorded ``usage_accounting_orphan`` no-op
    (marked ``done``, never charged from the block). A record ``resume``
    marked invalid is history and never rewritten. The returned records
    carry what was written, with ``resume``'s in-memory markers kept."""
    if not (runtime_root / usage.USAGE_FILE).exists():
        return results
    try:
        return _usage_dispatch_readable(runtime_root, results)
    except UsageRecordError as exc:
        _warn_usage_record_unreadable(runtime_root, exc, quiet=quiet)
        return results


def _usage_dispatch_readable(runtime_root: Path, results: list[JobRecord]) -> list[JobRecord]:
    """:func:`_usage_dispatch`'s loop, for a record that may raise."""
    out: list[JobRecord] = []
    for result in results:
        block = result.get("usage")
        if "resume_marked" in result or result.get("status") not in TERMINAL_STATUSES \
                or not isinstance(block, Mapping) or not block.get("token") or block.get("accounting") == "done":
            out.append(result)
            continue
        token, job_id = block["token"], result.get("job_id")
        state = usage.token_state(runtime_root, token, now=usage_now())
        written: JobRecord | None
        if state == "present":
            path = _job_record_path(runtime_root, job_id)
            current = _read_job_record(path) if path is not None else None
            written = _usage_account(runtime_root, current) if current is not None else None
        elif state == "settled":
            written = _mark_usage_done(runtime_root, job_id, token, action="already_settled")
        else:
            usage.append_event(runtime_root, "usage_accounting_orphan", now=usage_now(), token=token,
                               repository=block.get("repository"), run_id=block.get("run_id"))
            written = _mark_usage_done(runtime_root, job_id, token, action="orphan")
        if written is None:
            out.append(result)
        else:
            markers = {key: result[key] for key in ("reconciled_this_call",) if key in result}
            out.append({**written, **markers})
    return out


# ---------------------------------------------------------------------------
# The review job (`workflow-controller-codex-reviewer` CP3, D2, D5-D9, D14, D15):
# at a configured `external_gate` the Controller runs the review itself, in a
# disposable copy, and hands the verified verdict to the Workflow.
# ---------------------------------------------------------------------------

#: The two external-gate actions the review job couriers (D2), with the review
#: stage and the verdict kind `record_external_result` takes for each. The phase
#: narrows *whether* the Controller couriers it: rows 21, 31a and 35 emit the
#: same action ids in other phases and stay gates.
REVIEW_ACTIONS: Mapping[str, tuple[str, str]] = {
    "plan.review.external": ("plan", "plan_review_verdict"),
    "implementation.review.external": ("implementation", "implementation_review_verdict"),
}

#: Outcome codes of a review record's `reconciliation_evidence.code`.
REVIEW_HEADER_MISMATCH_CODE = "ReviewHeaderMismatch"
REVIEW_STATUS_CHANGED_CODE = "ReviewStatusChangedOnRetry"
REVIEW_CHANGED_CODE = "ReviewRepositoryChanged"
REVIEW_LIMIT_CODE = "ReviewLimit"
REVIEW_TIMEOUT_CODE = "ReviewTimeout"
REVIEW_EMPTY_CODE = "ReviewEmpty"
REVIEW_FAILED_CODE = "ReviewFailed"
REVIEW_INTERRUPTED_CODE = "ReviewInterrupted"
REVIEW_REFUSED_CODE = "ReviewLaunchRefused"
REVIEW_STATE_CHANGED_CODE = "ReviewStateIdentityChanged"
#: A same-provider approval the Workflow refused for the distinct-model rule (review-modes D6).
REVIEW_DISTINCT_MODEL_CODE = "DistinctReviewerModelsRequired"
DISTINCT_MODEL_EXCEPTION = "DistinctReviewerModelsRequiredError"

_REVIEW_MANUAL_COMMANDS = {"plan": "/record-manual-plan-review",
                           "implementation": "/record-manual-implementation-review"}


def _external_review_stage(decision: Decision) -> tuple[str, str] | None:
    """``(stage, verdict kind)`` when ``decision`` is an external gate a
    review job could courier, else ``None``: the Workflow's answer is an
    ``external_gate`` whose action id is row 14's or row 28's **and** whose
    snapshot phase is that row's manual external phase. The phase is read
    from the answer's snapshot, never from ``row`` (section 5.5 lets an
    answer omit it); an answer with no snapshot stays a gate, as does
    everything else."""
    info = decision.protocol
    if info is None or info.disposition != "external_gate" or info.action_id not in REVIEW_ACTIONS:
        return None
    stage, kind = REVIEW_ACTIONS[info.action_id]
    snapshot = info.document.get("snapshot")
    if not isinstance(snapshot, Mapping) or snapshot.get("phase") != review.STAGES[stage].phase:
        return None
    return stage, kind


def _review_mode_signal(managed_repo: Any) -> review_mode.Signal | None:
    """The lowered-policy signal of the Workflow's ``verify`` (review-modes D3),
    or ``None`` when ``verify`` cannot be read or has no ``gate_policy``
    check: no signal, so neither ``auto`` nor ``single-provider`` runs a
    same-provider review on it."""
    try:
        health = protocol.verify(managed_repo.root, expected_digests=_admitted_digests(managed_repo))
    except ControllerError:
        return None
    return review_mode.signal_of_checks(health.checks)


def _choose_review(managed_repo: Any, decision: Decision, reviewer: Mapping | None,
                   mode_options: Mapping | None, *,
                   route_options: routing.RoutingOptions = routing.NO_OVERRIDES) -> tuple[tuple[str, str], review_mode.Choice] | None:
    """The review the step runs at this decision (review-modes D1-D4), or
    ``None`` when the decision is not an external review gate. The signal is
    read from ``verify`` only where :func:`review_mode.needs_signal` says a
    same-provider review could run. The workers' family comes from
    ``route_options`` (reviewer-family D1, D4)."""
    target = _external_review_stage(decision)
    if target is None:
        return None
    mode = review_mode.MODE_AUTO if mode_options is None else mode_options["mode"]
    workers = review_mode.worker_families(route_options)
    signal = _review_mode_signal(managed_repo) if review_mode.needs_signal(mode, reviewer, workers) else None
    choice = review_mode.choose(mode, reviewer, target[0], signal, workers)
    if choice.kind == "refused" and len(workers) > 1:
        # Reviewer-independence D2: the same stop, now naming the colliding pair.
        choice = review_mode.Choice(choice.kind, choice.harness, choice.lowered,
                                    review_mode.mixed_lane_reason(route_options, reviewer, target[0]), choice.signal)
    return target, choice


def _sticky_stop_message(mode: str, stage: str) -> str:
    """The text of the D6 stop, shared by ``step`` and ``explain``."""
    return ("The last same-provider review of this stage was refused by the Workflow for the distinct-model rule "
            "and neither the state nor the policy signal has changed, so no review is paid for twice. "
            + review_mode.remedies(mode, stage))


def review_mode_report(runtime_root: Path, managed_repo: Any, work_item_id: str | None, decision: Decision,
                       reviewer: Mapping | None, mode_options: Mapping | None, *,
                       route_options: routing.RoutingOptions = routing.NO_OVERRIDES) -> dict | None:
    """What the next ``step`` would do at the external review gate ``decision``
    (review-modes D1-D7), for ``explain``: ``None`` when the decision is not an
    external review gate, else ``mode``, ``source``, ``stage``, ``choice``
    (``gate``, ``review`` or ``refused``), the ``harness`` a review would run,
    ``lowered`` and, for a stop, its ``reason`` (the step's own text, with the
    ways out that apply). Read-only: it asks ``verify`` and reads the job files
    exactly as the step does and writes nothing."""
    chosen = _choose_review(managed_repo, decision, reviewer, mode_options, route_options=route_options)
    if chosen is None:
        return None
    (stage, _kind), choice = chosen
    options = mode_options or {}
    mode = options.get("mode", review_mode.MODE_AUTO)
    report: dict = {"mode": mode, "source": options.get("source", "default"), "stage": stage,
                    "choice": choice.kind, "harness": choice.harness, "lowered": choice.lowered}
    if choice.kind == "refused":
        report["reason"] = choice.reason
    elif choice.lowered and _sticky_review_stop(
            runtime_root, managed_repo.root, work_item_id, stage, decision.protocol.state_identity,
            choice.signal.key(stage)):
        report.update(choice="refused", harness=None, lowered=False, reason=_sticky_stop_message(mode, stage))
    return report


def _sticky_review_stop(runtime_root: Path, target_root: Path, work_item_id: str | None, stage: str,
                        state_identity: str | None, signal_key: tuple) -> bool:
    """Whether the most recent review job for ``work_item_id`` (by
    ``created_at``, then ``job_id``) ended on the Workflow's distinct-model
    refusal of a same-provider approval at this ``stage``, this state identity
    and this signal key (review-modes D6). Reads tolerantly, as
    :func:`last_launched_apply_job_view` does, and never raises."""
    if work_item_id is None or state_identity is None:
        return False
    jobs_dir = Path(runtime_root) / "jobs"
    try:
        paths = sorted(jobs_dir.glob("*.json")) if jobs_dir.is_dir() else []
    except OSError:
        return False
    best: tuple[tuple[str, str], dict] | None = None
    for path in paths:
        if not _is_regular_job_file(path):
            continue
        try:
            record = json.loads(path.read_text())
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            continue
        if (not isinstance(record, dict) or record.get("kind") != REVIEW_KIND
                or record.get("target_repo") != str(target_root) or record.get("work_item_id") != work_item_id
                or not isinstance(record.get("job_id"), str) or not isinstance(record.get("created_at"), str)):
            continue
        key = (record["created_at"], record["job_id"])
        if best is None or key > best[0]:
            best = (key, record)
    if best is None:
        return False
    record = best[1]
    block = record.get("review")
    evidence_block = record.get("reconciliation_evidence")
    return (isinstance(block, dict) and isinstance(evidence_block, dict)
            and evidence_block.get("code") == REVIEW_DISTINCT_MODEL_CODE
            and block.get("stage") == stage and block.get("state_identity") == state_identity
            and block.get("signal_key") == list(signal_key))


def _admitted_digests(managed_repo: Any) -> dict | None:
    digests = getattr(managed_repo, "script_digests", None)
    return None if digests is None else dict(digests)


def _codex_end_block(block: Mapping, readings: list, first: list = ()) -> dict:
    """The `usage` block's end figures from the job's own minimal Codex home,
    or a Claude review's stream (``first`` its first readings, which a replay
    lowers the baseline with)."""
    last = {reading["window"]: reading for reading in readings}
    return _usage_end_fields(block, {reading["window"]: reading for reading in first}, last)


def _review_message(record: Mapping) -> str:
    """The `lane_blocked` message of a review that ended `FAILED` or
    `INCOMPLETE` (D14): the gate left open and the manual route."""
    block = record.get("review") if isinstance(record.get("review"), Mapping) else {}
    stage = block.get("stage") if block.get("stage") in _REVIEW_MANUAL_COMMANDS else "plan"
    work_item = record.get("work_item_id") or "<work item>"
    evidence_block = record.get("reconciliation_evidence")
    code = evidence_block.get("code") if isinstance(evidence_block, Mapping) else None
    word = "failed" if record.get("status") == STATUS_FAILED else "stopped without completing"
    if code == REVIEW_DISTINCT_MODEL_CODE:
        detail = evidence_block.get("message") if isinstance(evidence_block, Mapping) else None
        return f"The {_review_display(record)} {stage} review {word} ({code}): {detail}"
    return (f"The {_review_display(record)} {stage} review {word}" + (f" ({code})" if code else "")
            + f"; the {stage} review gate of {work_item} stays open." + review_subagent_note(block)
            + f" Run again to re-run the review, or record a verdict by hand with "
            f"{_REVIEW_MANUAL_COMMANDS[stage]} {work_item}.")


def _review_display(record: Mapping) -> str:
    """The name of the harness that ran a review record (``Codex`` for a record
    written before the Claude harness existed)."""
    if record.get("kind") == FUNCTIONAL_KIND:
        return review.CLAUDE.display
    block = record.get("review") if isinstance(record.get("review"), Mapping) else {}
    registered = review.HARNESSES.get(block.get("harness"))
    return registered.display if registered is not None else "Codex"


def review_subagent_note(block: Mapping) -> str:
    """A sentence naming the sub-agents a review spawned and what they spent
    (a spawn roughly doubles the spend, ``sandbox_probe.txt`` P3), or ``""``."""
    spawned = block.get("subagents") if isinstance(block, Mapping) else None
    if not spawned:
        return ""
    tokens = sum(entry.get("total_tokens") or 0 for entry in spawned if isinstance(entry, Mapping))
    return (f" The reviewer spawned {len(spawned)} sub-agent{'s' if len(spawned) != 1 else ''} "
            f"({tokens:,} tokens), which is why it cost more than expected.")


def _obtained(result: Mapping) -> dict:
    """The review block's evidence of what the harness obtained: every verdict
    with its digest, ``Status:`` and disposition (workflow#28 condition 2: the
    courier records every verdict it obtains, REVISE included), and the
    sub-agent sessions the job's rollouts show with their token usage."""
    obtained = {"verdicts": [dict(entry) for entry in result.get("verdicts") or []],
                "subagents": [dict(entry) for entry in result.get("subagents") or []]}
    if isinstance(result.get("telemetry"), Mapping):  # a Claude review's cost and tokens, summed over its attempts
        obtained["telemetry"] = dict(result["telemetry"])
    return obtained


def _with_disposition(common: Mapping, disposition: str) -> dict:
    """``common`` with the disposition of the verdict handed to the Workflow
    (the entry the harness left as ``returned``) set to what became of it."""
    verdicts = [({**entry, "disposition": disposition} if entry.get("disposition") == "returned" else entry)
                for entry in common.get("verdicts") or []]
    return {**common, "verdicts": verdicts}


def _run_review_job(
    managed_repo: Any, *, runtime_root: Path, identity: Any, run_id: str | None, work_item_id: str | None,
    decision: Decision, pre_state: dict, reviewer: Mapping, stage: str, kind: str,
    usage_gate: Callable[..., Any] | None, preflight_events: list[str], controller_settings: Mapping | None,
    lifecycle_lock: lock.LifecycleLock, config_source: str,
    mode: str = review_mode.MODE_AUTO, mode_source: str = "default", choice: review_mode.Choice | None = None,
) -> "JobRecord | UsageHold":
    """Run the review for the external gate ``decision`` (D2-D9) instead of
    recording it ``GATE_BLOCKED``: admit a Codex job against the usage budget,
    flush launch intent, run the harness, check the verdict's header exactly,
    hand it to the Workflow's `record_external_result`, and map the outcome
    (`FINISHED`, `FAILED`, `INCOMPLETE`). An unregistered or unknown harness
    refuses before anything is recorded. The Codex group holds no descriptor
    of the lifecycle lock: the Controller process alone holds it."""
    harness = review.harness(reviewer["harness"])
    lowered = choice is not None and choice.lowered
    info = decision.protocol
    root = managed_repo.root
    digests = _admitted_digests(managed_repo)
    with contextlib.suppress(Exception):
        review.sweep_retained(runtime_root, now=usage_now())

    # The bundle's values, through the Workflow's own resolver (obligation 8).
    bundle = protocol.resolve_artifact(root, work_item_id, "review_bundle", expected_digests=digests)
    feedback = protocol.resolve_artifact(root, work_item_id, "review_feedback", expected_digests=digests)
    manifest_path = root / bundle.path / "MANIFEST.md" if bundle.path else None
    if manifest_path is None or not manifest_path.is_file():
        raise ReviewLaunchRefusedError(
            f"the review bundle of {work_item_id} has no MANIFEST.md at {bundle.path!r}; nothing was started",
            evidence={"check": "manifest", "entry": bundle.path})
    manifest = review.parse_manifest(manifest_path.read_text("utf-8"))
    review.expected_headers(manifest, stage, reviewer["model"], harness.verdict_family)  # a missing bundle value refuses
    feedback_dir = (root / feedback.path).parent if feedback.path else None
    changes_path = review.changes_file_for(root, bundle.path, manifest, review.STAGES[stage].reviewer_role)
    snapshot = info.document.get("snapshot") if isinstance(info.document, dict) else None
    split = review_rounds.split_rounds(snapshot, stage)
    external_round = split.external + 1 if split is not None else None

    prefix = "reviewer.same_provider_" if harness.name == review_mode.SAME_PROVIDER_HARNESS else "reviewer."
    route = routing.ResolvedRoute(role=review.REVIEW_ROLE, model=reviewer["model"], effort=reviewer["effort"],
                                  single_agent=True, model_source=prefix + "model", effort_source=prefix + "effort",
                                  harness=adapters.get(harness.name).name,
                                  harness_source="review.mode" if prefix != "reviewer." else "reviewer.harness")
    provider = usage.PROVIDER_CLAUDE if harness.verdict_family == review_mode.CLAUDE_FAMILY else usage.PROVIDER_CODEX
    token: str | None = None
    if usage_gate is not None:
        # D8: the budget of the provider that runs the review
        admitted = usage_gate(route, provider=provider)
        if isinstance(admitted, (UsageHold, usage.Hold)):
            return _as_usage_hold(admitted, preflight_events)
        token = admitted

    job_id = _new_job_id()
    now = _now()
    operator_home = Path(reviewer["operator_home"])
    command = f"review.{stage}.external"
    record: JobRecord = {
        **_identity_block(managed_repo, identity, work_item_id, decision.observed_phase, job_id),
        "schema_version": REVIEW_SCHEMA_VERSION,
        "kind": REVIEW_KIND,
        "pre_state": _durable_pre_state(pre_state),
        "selected_action": {
            "kind": "external_review", "command": command, "task_addendum": None, "automatic": False,
            "declined": False, "reason": decision.reason, "evidence": list(decision.evidence),
        },
        "status": STATUS_PLANNED,
        "human_gate_pending": None,
        "handoff_pending": False,
        "lifecycle_lock": {"path": str(lifecycle_lock.path)},
        "worker_route": {**route.to_record(), "config_source": config_source},
        "review": {
            "stage": stage, "kind": kind, "action_id": info.action_id, "row": info.row,
            "state_identity": info.state_identity, "harness": harness.name, "launched": False,
            "timeout_seconds": reviewer["timeout_seconds"], "operator_home": str(operator_home),
            "captured_digest": review._sha256_file(operator_home / harness.credential_file), "bundle": bundle.path,
            "mode": mode, "mode_source": mode_source,
            **({"external_round": external_round} if external_round is not None else {}),
            **({"lowered": True, "signal_key": list(choice.signal.key(stage))} if lowered else {}),
        },
        "created_at": now,
        "updated_at": now,
    }
    if run_id is not None:
        record["run_id"] = run_id
    if controller_settings is not None:
        record["controller_settings"] = dict(controller_settings)
    try:
        if token is not None:
            usage.bind_job(runtime_root, token, job_id, now=usage_now())
            record["usage"] = _usage_start_block(runtime_root, token)
        _run_job_started(run_id, job_id)
        record = _persist(runtime_root, job_id, record, event="planned", details={"command": command})
    except BaseException:
        if token is not None and not os.path.lexists(runtime_root / "jobs" / f"{job_id}.json"):
            with contextlib.suppress(Exception):
                usage.complete(runtime_root, token, None, usage.OUTCOME_NOT_STARTED, now=usage_now())
        raise

    spawned: dict = {}
    out: dict = {}

    def finish(status: str, *, evidence_block: dict | None = None, review_fields: Mapping | None = None,
               readings: list | None = None, first: list | None = None, after: str | None = None, verified: bool = False,
               event: str | None = None) -> JobRecord:
        """The one terminal write: status, evidence, the review block's outcome
        fields and (for a started job) the `usage` end figures; then the usage
        accounting and the run mirror."""
        nonlocal record
        fields: dict = {"status": status, "transition_verified": verified, "observed_phase_after": after,
                        "review": {**record["review"], **(review_fields or {})}, "updated_at": _now()}
        if evidence_block is not None:
            fields["reconciliation_evidence"] = evidence_block
        started = fields["review"].get("launched") is True and fields["review"].get("not_started") is not True
        if started:  # the run was paid for on every terminal status (D9a)
            seconds = telemetry.seconds_between(record["review"].get("launched_at"), fields["updated_at"])
            fields.update(_review_usage_fields(harness, out, model=reviewer["model"],
                                               wall_ms=None if seconds is None else seconds * 1000))
        block = record.get("usage") if isinstance(record.get("usage"), Mapping) else None
        if block is not None and started:
            fields["usage"] = _codex_end_block(block, readings or [], first or [])
        record = _persist(runtime_root, job_id, {**record, **fields}, event=event or _final_event(status), details={
            "review": {key: fields["review"].get(key) for key in ("outcome", "detail", "subagents")}})
        if block is not None:
            last = {r["window"]: r for r in (readings or [])}
            record = _usage_account(runtime_root, record, end_readings=list(last.values()) if started else None,
                                    stream_start=({r["window"]: r for r in first or []}) if started else None)
        _run_job_ended(run_id, job_id, status, record)
        return record

    def stale_before_launch(reason: str, evidence_block: Mapping | None = None) -> JobRecord:
        return finish(STATUS_FAILED, review_fields={"not_started": True, "outcome": "stale"}, evidence_block={
            "code": protocol_decision.DECISION_STALE_AT_LAUNCH, "gate": protocol_decision.DECISION_UNSTABLE,
            "message": f"the gate was no longer the Workflow's answer immediately before the review ({reason}); "
                       "nothing was started, and the next run re-decides", "evidence": dict(evidence_block or {})},
            event="worker_not_started")

    # D6: the last step before the spawn -- the gate must still be the Workflow's answer.
    try:
        currency = protocol_decision.check_currency(managed_repo, decision)
    except ControllerError as exc:
        finish(STATUS_FAILED, review_fields={"not_started": True, "outcome": "stale"}, event="worker_not_started",
               evidence_block={"code": WORKER_NOT_STARTED_CODE, "message": _no_currency(exc)})
        raise
    if not currency.current:
        return stale_before_launch(str(currency.reason), currency.evidence())

    # D9: durable launch intent, flushed before the spawn.
    record = _persist(runtime_root, job_id, {
        **record, "status": STATUS_LAUNCHED, "ownership_tag": job_id, "updated_at": _now(),
        "review": {**record["review"], "launched": True, "launched_at": _now()},
    }, event="launched")

    ticker = (_usage_ticker(runtime_root, token, _usage_reservation_seconds(record)) if token is not None else None)

    def on_spawn(pid: int, pgid: int) -> None:
        nonlocal record
        spawned["pid"] = pid
        record = _persist(runtime_root, job_id, {**record, "worker_process": worker.capture_worker_process(pid).to_dict(),
                                            "updated_at": _now()},
                          event="worker_spawned", details={"pid": pid, "pgid": pgid})
        if ticker is not None:
            ticker.start()

    def identity_now() -> str | None:
        answer = protocol.next_action(root, work_item_id, expected_digests=digests)
        return None if answer.basis is None else answer.basis.state_identity

    try:
        result = review.launch_review(
            worktree=root, runtime_root=runtime_root, job_id=job_id, harness_name=harness.name,
            binary_name=reviewer["binary"], operator_home=operator_home, stage=stage, manifest=manifest,
            bundle_dir=bundle.path, model=reviewer["model"], effort=reviewer["effort"],
            timeout=float(reviewer["timeout_seconds"]), feedback_dir=feedback_dir, state_identity=identity_now,
            brief=reviewer.get("brief"), changes_path=changes_path, external_round=external_round,
            on_spawn=on_spawn, out=out)
    except ReviewLaunchRefusedError as exc:
        # The boundary refused. Before the exec was spawned nothing was started (released, no charge);
        # after it (the retry's re-check), the first run spent allowance and is charged.
        not_started = "pid" not in spawned
        return finish(STATUS_FAILED, readings=out.get("readings"), first=out.get("first_readings"), review_fields={
            "not_started": not_started, "outcome": "refused", "detail": exc.message,
            "credentials": out.get("credentials"), **_obtained(out)}, evidence_block={
                "code": REVIEW_REFUSED_CODE, "message": exc.message, "evidence": exc.evidence})
    except KeyboardInterrupt:
        # Ctrl-C: the group is already killed. The record ends INCOMPLETE, the reservation is completed
        # as `ok` by the measured delta, and the interrupt propagates (run exits 130).
        # an interrupt before the exec was spawned started nothing: released, not charged at the forecast
        finish(STATUS_INCOMPLETE, readings=out.get("readings"), first=out.get("first_readings"), review_fields={
            "outcome": "interrupted", "credentials": out.get("credentials"), **_obtained(out),
            **({"not_started": True} if "pid" not in spawned else {})}, evidence_block={
                "code": REVIEW_INTERRUPTED_CODE, "message": f"the review was interrupted (Ctrl-C); the "
                f"{harness.display} process group was killed"})
        raise
    except Exception as exc:  # noqa: BLE001 -- any other fault ends the record; the first run's spend is kept
        # A fault before the exec was spawned (the state-identity read, the copy) started nothing: released.
        finish(STATUS_FAILED, readings=out.get("readings"), first=out.get("first_readings"), review_fields={
            "not_started": "pid" not in spawned, "outcome": "error", "detail": str(exc),
            "credentials": out.get("credentials"), **_obtained(out)}, evidence_block={
                "code": type(exc).__name__, "message": str(exc)})
        raise
    finally:
        if ticker is not None:
            ticker.stop()

    out.update(result)  # the very dict `launch_review` built in `out`; a double may return a separate one
    outcome = result["outcome"]
    readings = result.get("readings")
    first = result.get("first_readings")
    common = {"outcome": outcome, "credentials": result.get("credentials"), "detail": result.get("detail"),
              "verdict_status": result.get("status"), **_obtained(result)}
    if outcome == "verdict":
        return _ingest_review(managed_repo, runtime_root=runtime_root, job_id=job_id, work_item_id=work_item_id, kind=kind,
                              verdict=result["verdict"], digests=digests, common=common,
                              finish=functools.partial(finish, first=first),
                              readings=readings, state_identity=info.state_identity, run_ref_prefix=harness.name,
                              distinct_message=(lambda detail: review_mode.distinct_refusal_message(mode, stage, detail))
                              if lowered else None)
    if outcome == "mismatch":
        check = result.get("check")
        mismatches = [{"label": m.label, "expected": m.expected, "found": list(m.found)}
                      for m in (check.mismatches if check is not None else ())]
        return finish(STATUS_FAILED, readings=readings, first=first, review_fields={**common, "mismatches": mismatches},
                      evidence_block={"code": REVIEW_HEADER_MISMATCH_CODE, "message": "the verdict's header lines "
                                      "did not equal the bundle's values after the one bounded retry",
                                      "mismatches": mismatches})
    if outcome == "status_changed":
        return finish(STATUS_FAILED, readings=readings, first=first, review_fields=common, evidence_block={
            "code": REVIEW_STATUS_CHANGED_CODE, "message": result.get("detail") or "the retry changed the status"})
    codes = {"changed": REVIEW_CHANGED_CODE, "limit": REVIEW_LIMIT_CODE, "timeout": REVIEW_TIMEOUT_CODE,
             "empty": REVIEW_EMPTY_CODE}
    if outcome in codes:
        return finish(STATUS_INCOMPLETE, readings=readings, first=first, review_fields=common, evidence_block={
            "code": codes[outcome], "message": result.get("detail") or outcome})
    return finish(STATUS_FAILED, readings=readings, first=first, review_fields=common, evidence_block={
        "code": REVIEW_FAILED_CODE, "message": result.get("detail") or "the review failed"})


def _ingest_review(managed_repo: Any, *, runtime_root: Path, job_id: str, work_item_id: str | None, kind: str,
                   verdict: str, digests: Mapping | None, finish: Callable[..., JobRecord], common: dict,
                   readings: list | None, state_identity: str | None, run_ref_prefix: str = "codex",
                   distinct_message: Callable[[str], str] | None = None) -> JobRecord:
    """Hand an exact verdict to the Workflow (D6): the state identity must
    still be the one the review started for, then `record_external_result`
    with `--run-ref <harness>:<job id>`. The Workflow's refusals are the job's
    `FAILED` evidence and leave the gate open; the Controller writes no
    feedback file itself."""
    root = managed_repo.root
    try:
        if state_identity is not None:
            protocol.next_action(root, work_item_id, expect_state_identity=state_identity, expected_digests=digests)
    except ControllerError as exc:
        refusal = getattr(exc, "evidence", {}).get("refusal") or {}
        if refusal.get("code") == "stale_decision":
            return finish(STATUS_INCOMPLETE, readings=readings,
                          review_fields=_with_disposition(common, "void: the Workflow state changed during the review"),
                          evidence_block={
                "code": REVIEW_STATE_CHANGED_CODE,
                "message": "the Workflow state changed while the review ran; the verdict was discarded and the "
                           "next step re-decides"})
        return finish(STATUS_FAILED, readings=readings,
                      review_fields=_with_disposition(common, "not-ingested: the state identity check refused"),
                      evidence_block={"code": type(exc).__name__, "message": exc.message, "evidence": exc.evidence})
    rel = f"reviews/{job_id}-verdict.md"
    try:
        path = runtime.write_bytes(runtime_root, rel, verdict.encode("utf-8"))
        try:
            ingested = protocol.record_external_result(root, work_item_id, kind, path, run_ref=f"{run_ref_prefix}:{job_id}",
                                                       expected_digests=digests)
        finally:
            with contextlib.suppress(Exception):
                runtime.remove_file(runtime_root, rel)
    except ControllerError as exc:
        return finish(STATUS_FAILED, readings=readings,
                      review_fields=_with_disposition(common, f"not-ingested: {type(exc).__name__}"),
                      evidence_block={"code": type(exc).__name__, "message": exc.message, "evidence": exc.evidence})
    if ingested.outcome != "recorded":
        refusal = ingested.refusal
        native = refusal.native if isinstance(refusal.native, Mapping) else {}
        if distinct_message is not None and native.get("exception") == DISTINCT_MODEL_EXCEPTION:
            # D6: a stale signal. The job ends INCOMPLETE and the next step at the same state identity and
            # signal stops without launching (`_sticky_review_stop`).
            return finish(STATUS_INCOMPLETE, readings=readings,
                          review_fields={**_with_disposition(common, f"refused by the Workflow: {DISTINCT_MODEL_EXCEPTION}"),
                                         "ingested": ingested.outcome},
                          evidence_block={"code": REVIEW_DISTINCT_MODEL_CODE,
                                          "message": distinct_message(str(native.get("message") or refusal.message)),
                                          "outcome": ingested.outcome})
        return finish(STATUS_FAILED, readings=readings,
                      review_fields={**_with_disposition(common, f"refused by the Workflow: {refusal.code}"),
                                     "ingested": ingested.outcome},
                      evidence_block={"code": refusal.code, "message": refusal.message, "outcome": ingested.outcome})
    after = None if ingested.basis is None else ingested.basis.phase
    return finish(STATUS_FINISHED, readings=readings, after=after, verified=True, review_fields={
        **_with_disposition(common, "ingested"), "ingested": "recorded", "round": ingested.round,
        "bundle_id": ingested.bundle_id})


# ---------------------------------------------------------------------------
# The pull-request report (`workflow-controller-pr-defect-loop` CP2, D4-D6):
# at an external pull-request gate under an automatic acceptance gate the
# Controller runs the Workflow's fixed query itself and hands the verbatim
# output to the Workflow's external-result recorder (kind `pr_review_result`).
# ---------------------------------------------------------------------------

PR_REPORT_KIND = pr_report.JOB_KIND
#: The ``selected_action.command`` of a report record (a Controller step, not a slash command).
PR_REPORT_COMMAND = "pr.report"


def _pr_report_row(decision: Decision) -> str | None:
    """The row (38f or 38g) when ``decision`` is a pull-request external gate
    the reporter acts at (D4): an ``external_gate`` for ``pr.review.external``
    satisfied by ``pr_review_result`` whose policy object names an
    **automatic** acceptance gate. Row 38g under a human acceptance gate
    stays an ordinary gate with the Workflow's ``/accept-milestone`` remedy."""
    info = decision.protocol
    if info is None or info.disposition != "external_gate" or info.action_id != pr_report.REPORT_ACTION_ID:
        return None
    document = info.document
    policy = document.get("policy")
    if document.get("satisfied_by") != pr_report.REPORT_SATISFIED_BY or info.row not in pr_report.REPORT_ROWS:
        return None
    if not isinstance(policy, Mapping) or policy.get("gate") != "acceptance" or policy.get("mode") != "automatic":
        return None
    return info.row


def pr_report_forecast(runtime_root: Path, managed_repo: Any, work_item: Any, decision: Decision) -> dict | None:
    """What the next ``step`` does at the pull-request external gate ``decision`` (D4-D6), for ``explain``:
    ``None`` unless the reporter acts here (the conditions of :func:`_run_pr_report`: a binding with a pull request
    and an anchor commit under an automatic acceptance gate), else the ``row``, the commit and pull request it
    queries, ``waits`` (whether pending checks may hold the report) and ``last_report`` (the ``raw_sha256`` the last
    report of this item sent, else ``None``). Read-only: no ``gh`` call, no write."""
    row = _pr_report_row(decision)
    work_item_id = getattr(work_item, "work_item_id", None)
    commit = pr_report.anchor_commit(work_item)
    if row is None or work_item_id is None or commit is None:
        return None
    root = managed_repo.root
    binding = milestone_branch.read_record(runtime_root, milestone_branch.repo_key(gitrepo.common_dir(root)),
                                           work_item_id)
    pull_request = None if binding is None else binding.get("pr")
    if not isinstance(pull_request, Mapping) or pull_request.get("number") is None:
        return None
    return {"row": row, "queried_commit": commit, "pull_request": pull_request["number"],
            "waits": row == pr_report.ROW_EVIDENCE_NEEDED,
            "last_report": last_reported_sha(runtime_root, str(root), work_item_id)}


@dataclasses.dataclass(frozen=True)
class _ReportAttempt:
    """One pass of the reporter: its ``outcome`` (:data:`pr_report.OUTCOMES`), the query it made and
    what the Workflow answered."""

    outcome: str
    detail: str = ""
    evidence: Mapping | None = None
    raw_sha256: str | None = None
    wait: pr_report.Wait = pr_report.NO_WAIT
    job_id: str | None = None
    stored: Mapping | None = None
    refusal: Mapping | None = None
    phase_after: str | None = None


def last_reported_sha(runtime_root: Path, target_repo: str, work_item_id: str | None) -> str | None:
    """The ``raw_sha256`` the most recent ``reported`` report job of this
    item sent (D5), else ``None``. Reads tolerantly and never raises."""
    best: tuple[tuple[str, str], str] | None = None
    for record in _stored_job_records(runtime_root):
        block = record.get("pr_report")
        if record.get("kind") != PR_REPORT_KIND or record.get("target_repo") != target_repo \
                or record.get("work_item_id") != work_item_id or not isinstance(block, Mapping) \
                or block.get("outcome") != pr_report.REPORTED or not isinstance(block.get("raw_sha256"), str):
            continue
        key = (str(record.get("created_at")), str(record.get("job_id")))
        if best is None or key > best[0]:
            best = (key, block["raw_sha256"])
    return None if best is None else best[1]


def _report_attempt(managed_repo: Any, *, runtime_root: Path, ctx: Any, identity: Any, work_item_id: str | None,
                    decision: Decision, forge: Any, commit: str, repository: str, digests: Mapping | None
                    ) -> _ReportAttempt:
    """One query and, when D5/D6 allow, one report."""
    info = decision.protocol
    try:
        raw = forge.query_pull_requests(commit)
    except ControllerError as exc:
        return _ReportAttempt(pr_report.FORGE_UNAVAILABLE, exc.message, getattr(exc, "evidence", None))
    sha = pr_report.raw_sha256(raw)
    if pr_report.records_of(raw) == []:
        return _ReportAttempt(pr_report.NO_PULL_REQUEST, f"no pull request carries {commit}", raw_sha256=sha)
    reason = info.document.get("reason")
    wait = pr_report.pending_checks(raw, row=info.row, reason_text=reason.get("text") if isinstance(reason, Mapping) else "")
    if wait.applies:
        return _ReportAttempt(pr_report.PENDING, pr_report.pending_text(wait), raw_sha256=sha, wait=wait)
    if pr_report.is_unchanged(raw, last_reported_sha(runtime_root, str(managed_repo.root), work_item_id)):
        return _ReportAttempt(pr_report.UNCHANGED, "the query output equals what the last report sent", raw_sha256=sha)
    root = managed_repo.root
    try:
        if info.state_identity is not None:
            protocol.next_action(root, work_item_id, expect_state_identity=info.state_identity, expected_digests=digests)
    except ControllerError as exc:
        refusal = getattr(exc, "evidence", {}).get("refusal") or {}
        if refusal.get("code") == "stale_decision":
            return _ReportAttempt(pr_report.STALE, "the Workflow state changed before the report", raw_sha256=sha)
        return _ReportAttempt(pr_report.REFUSED, exc.message, {"code": type(exc).__name__}, raw_sha256=sha,
                              refusal={"code": type(exc).__name__, "message": exc.message})
    job_id = _new_job_id()
    document = pr_report.input_document(
        pr_report.forge_block(repository=repository, queried_commit=commit, raw=raw, fetched_at=ctx.clock(),
                              version=identity.version), f"controller:{job_id}")
    path = runtime.write_bytes(runtime_root, f"jobs/{job_id}/pr-review-result.json",
                               json.dumps(document, sort_keys=True, indent=2).encode("utf-8"))
    try:
        ingested = protocol.record_external_result(root, work_item_id, protocol.PR_REVIEW_RESULT_KIND, path,
                                                   run_ref=f"controller:{job_id}", expected_digests=digests)
    except ControllerError as exc:
        return _ReportAttempt(pr_report.REFUSED, exc.message, getattr(exc, "evidence", None), raw_sha256=sha,
                              job_id=job_id, refusal={"code": type(exc).__name__, "message": exc.message})
    if ingested.outcome != "recorded":
        refusal = ingested.refusal
        return _ReportAttempt(pr_report.REFUSED, refusal.message, raw_sha256=sha, job_id=job_id,
                              refusal={"code": refusal.code, "message": refusal.message})
    return _ReportAttempt(pr_report.REPORTED, "reported", raw_sha256=sha, job_id=job_id,
                          stored={"pr_review": ingested.stage, "slot": ingested.slot, "fact_id": ingested.fact_id},
                          phase_after=None if ingested.basis is None else ingested.basis.phase)


_REPORT_GATES = {
    pr_report.UNCHANGED: pr_report.GATE_UNCHANGED, pr_report.PENDING: pr_report.GATE_CHECKS_PENDING,
    pr_report.NO_PULL_REQUEST: pr_report.GATE_NO_PULL_REQUEST,
    pr_report.FORGE_UNAVAILABLE: pr_report.GATE_FORGE_UNAVAILABLE, pr_report.REFUSED: pr_report.GATE_REFUSED,
    pr_report.STALE: pr_report.GATE_STALE,
}


def _report_stop_text(attempt: _ReportAttempt, decision: Decision) -> str:
    """The words of a stop: what the step did, then the Workflow's own gate."""
    base = {
        pr_report.UNCHANGED: "reported; the report changed nothing -- the pull request's state is as the "
                             "Workflow already holds it",
        pr_report.PENDING: attempt.detail,
        pr_report.NO_PULL_REQUEST: f"nothing was reported: {attempt.detail}",
        pr_report.FORGE_UNAVAILABLE: f"nothing was reported: the query could not be answered ({attempt.detail})",
        pr_report.REFUSED: f"the Workflow refused the report ({(attempt.refusal or {}).get('code')}: "
                           f"{(attempt.refusal or {}).get('message')}); nothing was written",
        pr_report.STALE: "nothing was reported: the Workflow state changed first; the next step re-decides",
    }[attempt.outcome]
    return f"{base}. The Workflow's gate: {decision.gate.what_is_required}"


def _run_pr_report(managed_repo: Any, *, runtime_root: Path, identity: Any, run_id: str | None, work_item: Any,
                   work_item_id: str | None, decision: Decision, pre_state: dict, row: str,
                   ctx: milestone_branch.Context, on_wait: Callable[[str, str], None] | None
                   ) -> "JobRecord | None":
    """Run the report step for the external gate ``decision`` (D4-D6): ``None``
    when nothing applies (no binding with a pull request, no anchor commit),
    else the record of what the step did -- ``FINISHED`` for a report the
    Workflow stored, a ``GATE_BLOCKED`` stop for everything else. Pending
    checks are polled through the shared wait (``ctx.wait_seconds``)."""
    root = managed_repo.root
    key = milestone_branch.repo_key(gitrepo.common_dir(root, runner=ctx.runner))
    binding = milestone_branch.read_record(runtime_root, key, work_item_id) if work_item_id else None
    pull_request = None if binding is None else binding.get("pr")
    commit = pr_report.anchor_commit(work_item)
    if not isinstance(pull_request, Mapping) or pull_request.get("number") is None or commit is None:
        return None
    repository = binding["repository"]["forge_repository"]
    forge = ctx.forge(repository)
    digests = _admitted_digests(managed_repo)

    def attempt() -> _ReportAttempt:
        return _report_attempt(managed_repo, runtime_root=runtime_root, ctx=ctx, identity=identity,
                               work_item_id=work_item_id, decision=decision, forge=forge, commit=commit,
                               repository=repository, digests=digests)

    final = milestone_branch.poll_waitable(
        attempt(), attempt, is_waitable=lambda a: a.outcome == pr_report.PENDING,
        code_of=lambda a: pr_report.GATE_CHECKS_PENDING, wait_seconds=ctx.wait_seconds,
        poll_seconds=ctx.poll_seconds, clock=ctx.clock, on_wait=on_wait)
    block = {"outcome": final.outcome, "row": row, "queried_commit": commit, "repository": repository,
             "pull_request": pull_request.get("number"), "raw_sha256": final.raw_sha256, "detail": final.detail,
             "wait": ({"checks_empty": final.wait.empty, "waited": ctx.wait_seconds > 0,
                       "pending_seconds": _pending_seconds(_binding_events(runtime_root, key, binding), ctx.clock())}
                      if final.outcome == pr_report.PENDING else None),
             "result": None if final.stored is None else dict(final.stored),
             "refusal": None if final.refusal is None else dict(final.refusal)}
    job_id = final.job_id or _new_job_id()
    now = _now()
    stop = None if final.outcome == pr_report.REPORTED else protocol_decision.gate_for(
        managed_repo, work_item, decision, _REPORT_GATES[final.outcome], _report_stop_text(final, decision))
    record: JobRecord = {
        **_identity_block(managed_repo, identity, work_item_id, decision.observed_phase, job_id),
        "kind": PR_REPORT_KIND,
        "pre_state": _durable_pre_state(pre_state),
        "selected_action": {
            "kind": PR_REPORT_KIND, "command": PR_REPORT_COMMAND, "task_addendum": None, "automatic": False,
            "declined": False, "reason": decision.reason, "evidence": list(decision.evidence),
        },
        "status": STATUS_FINISHED if stop is None else STATUS_GATE_BLOCKED,
        "human_gate_pending": None if stop is None else _human_gate_dict(stop.gate),
        "handoff_pending": False,
        "protocol": _protocol_block(decision),
        "pr_report": block,
        "created_at": now,
        "updated_at": now,
    }
    if stop is None:
        record.update(transition_verified=True, observed_phase_after=final.phase_after)
    elif (block_gate := _protocol_gate_block(stop)) is not None:
        record["protocol_gate"] = block_gate
    if run_id is not None:
        record["run_id"] = run_id
    _run_job_started(run_id, job_id)
    record = _persist(runtime_root, job_id, record, event=_final_event(record["status"]),
                      details={"pr_report": {"outcome": final.outcome, "raw_sha256": final.raw_sha256}})
    _run_job_ended(run_id, job_id, record["status"], record)
    return record


# ---------------------------------------------------------------------------
# The functional tester (`workflow-controller-automated-functional-review`
# CP4, D1-D9): at row 38e under an automatic acceptance gate the Controller
# runs the checklist in an isolated sandbox itself, records one
# `functional_evidence` result per flow, and writes the defect flows as
# findings for the applier.
# ---------------------------------------------------------------------------

FUNCTIONAL_KIND = functional_review.JOB_KIND
#: Outcome codes of a tester record's `reconciliation_evidence.code`.
FUNCTIONAL_REFUSED_CODE = "FunctionalLaunchRefused"
FUNCTIONAL_LIMIT_CODE = "FunctionalLimit"
FUNCTIONAL_FAILED_CODE = "FunctionalFailed"
FUNCTIONAL_INTERRUPTED_CODE = "FunctionalInterrupted"
FUNCTIONAL_STATE_CHANGED_CODE = "FunctionalStateIdentityChanged"


def is_functional_record(record: Any) -> bool:
    """Whether ``record`` is a tester job's: kind ``functional_test`` at schema 2 (so a reader that does
    not know the kind refuses it as ``unknown_schema_version``)."""
    return (isinstance(record, Mapping) and record.get("kind") == FUNCTIONAL_KIND
            and record.get("schema_version") == REVIEW_SCHEMA_VERSION)


def _functional_applies(decision: Decision, functional: Mapping | None) -> bool:
    """Whether the tester acts at ``decision`` (D1): the step is on, and the Workflow's answer is row 38e under
    an automatic acceptance gate. With ``functional.automated`` false the ordinary gate stands."""
    info = decision.protocol
    return (functional is not None and bool(functional.get("automated")) and info is not None
            and info.disposition == "external_gate" and info.action_id == functional_review.ACTION_ID
            and info.row == functional_review.ROW and functional_review.step_applies(info.document))


@dataclasses.dataclass(frozen=True)
class _FunctionalPlan:
    """What the step will do at the current head, read without a side effect: the head, the candidate and its
    flows, and the stop (a gate code and its detail) that comes before any tester run."""

    head: str | None
    branch: str | None
    candidate: Any = None
    flows: tuple = ()
    stop: str | None = None
    detail: str = ""
    rounds: int = 0
    previous: Mapping | None = None
    partial: bool = False


def _functional_plan(runtime_root: Path, managed_repo: Any, work_item_id: str | None, decision: Decision) -> _FunctionalPlan:
    root = managed_repo.root
    state = gitrepo.head_state(root)
    head = state.commit
    records = _stored_job_records(runtime_root)
    rounds = review_rounds.functional_rounds(records, str(root), work_item_id)
    previous = review_rounds.last_functional_run(records, str(root), work_item_id)
    base = dict(head=head, branch=state.branch, rounds=rounds, previous=previous)
    try:
        candidate = functional_review.capture_candidate(root, head, branch=state.branch)
        flows = tuple(functional_review.candidate_flows(candidate))
    except functional_review.TesterUnavailable as exc:
        return _FunctionalPlan(**base, stop=functional_review.GATE_TESTER_UNAVAILABLE, detail=exc.message)
    except functional_review.ChecklistUnrecognised as exc:
        return _FunctionalPlan(**base, stop=functional_review.GATE_CHECKLIST_UNRECOGNISED, detail=exc.message,
                               partial=bool((exc.evidence or {}).get("recognised")))
    base.update(candidate=candidate, flows=flows)
    block = previous.get("functional") if previous is not None else None
    if (isinstance(block, Mapping) and block.get("head") == head and block.get("checklist_blob") == candidate.checklist_blob
            and block.get("all_recorded") is True):
        reason = decision.protocol.document.get("reason")
        text = reason.get("text") if isinstance(reason, Mapping) else None
        return _FunctionalPlan(**base, stop=functional_review.GATE_UNCHANGED, detail=str(text or decision.reason))
    if rounds >= functional_review.ROUND_BOUND:
        return _FunctionalPlan(**base, stop=functional_review.GATE_ROUNDS_EXHAUSTED)
    return _FunctionalPlan(**base)


def _plan_gate_text(plan: _FunctionalPlan) -> str:
    return functional_review.gate_text(plan.stop, detail=plan.detail, rounds=plan.rounds, partial=plan.partial)


def functional_forecast(runtime_root: Path, managed_repo: Any, work_item: Any, decision: Decision,
                        functional: Mapping | None) -> dict | None:
    """What the next ``step`` does at row 38e (D9), for ``explain``: ``None`` unless the tester acts here, else
    the head, the checklist blob, the flow ids, the previous tester job, any sandbox kept by an earlier breach,
    and ``next`` -- the stop code the step would return before any run, or ``run``. Read-only: no sandbox, no
    usage reservation, no model call."""
    work_item_id = getattr(work_item, "work_item_id", None)
    if work_item_id is None or not _functional_applies(decision, functional):
        return None
    plan = _functional_plan(runtime_root, managed_repo, work_item_id, decision)
    previous = plan.previous.get("functional") if plan.previous is not None else None
    refused: list[dict] = []
    if plan.candidate is not None:
        _writable, refused_patterns = functional_review.derive_writable_locations(
            plan.candidate.root_gitignore, plan.candidate.manifest)
        refused = [{"pattern": item.pattern, "reason": item.reason} for item in refused_patterns]
    return {
        "row": functional_review.ROW, "head": plan.head, "refused": refused,
        "checklist_blob": None if plan.candidate is None else plan.candidate.checklist_blob,
        "flows": [flow.flow_id for flow in plan.flows],
        "next": plan.stop or "run", "detail": plan.detail or None, "rounds": plan.rounds,
        "previous": None if previous is None else {
            "job_id": plan.previous.get("job_id"), "outcome": previous.get("outcome"), "head": previous.get("head")},
        "kept_sandboxes": functional_review.kept_sandboxes(runtime_root, work_item_id),
    }


_FUNCTIONAL_BLOCKER_GATES = (functional_review.GATE_UNCHANGED, functional_review.GATE_FLOWS_NOT_RUNNABLE,
                             functional_review.GATE_ROUNDS_EXHAUSTED)


def _functional_blocker(record: Mapping) -> bool:
    """Whether a tester gate record is a blocker the Controller itself calls (D7; FT1 D8): ``functional_unchanged``
    asks a person for no decision, it is a requirement the checklist cannot satisfy, and ``flows_not_runnable`` and
    ``functional_rounds_exhausted`` are stops no orchestrator clears by waiting."""
    block = record.get("functional")
    return isinstance(block, Mapping) and block.get("gate") in _FUNCTIONAL_BLOCKER_GATES


def _functional_gate_decision(managed_repo: Any, work_item: Any, decision: Decision, code: str, text: str) -> Decision:
    return protocol_decision.gate_for(managed_repo, work_item, decision, code, text)


def _functional_launch(route_harness: str, functional: Mapping) -> SimpleNamespace:
    """The one place the functional step tells the harnesses apart (D2, D3): the ``ReviewHarness``, usage
    provider, operator home, binary name and launch callable of the route's harness. A caller that built
    ``functional`` without ``harnesses`` gets the Claude entry from the top-level keys; a Codex route without its
    entry is ``functional_tester_unavailable`` (``no_binary``), never a guess."""
    entries = functional.get("harnesses") if isinstance(functional.get("harnesses"), Mapping) else {}
    if route_harness == "codex":
        entry = entries.get("codex")
        if not isinstance(entry, Mapping) or not entry.get("operator_home") or not entry.get("binary"):
            raise functional_review.unavailable(
                functional_review.UNAVAILABLE_NO_BINARY,
                "the functional options carry no `harnesses[\"codex\"]` entry (the Codex home and binary), so the "
                "Codex tester cannot be launched")
        return SimpleNamespace(harness=review.CODEX, provider=usage.PROVIDER_CODEX,
                               operator_home=Path(entry["operator_home"]), binary=str(entry["binary"]),
                               launch=codex_tester.launch_codex_functional)
    if route_harness != "claude-code":  # routing validated the name; a new adapter needs its own branch here
        raise ValueError(f"no functional tester launch for harness {route_harness!r}")
    entry = entries.get("claude-code")
    if not isinstance(entry, Mapping):
        entry = functional
    return SimpleNamespace(harness=review.CLAUDE, provider=usage.PROVIDER_CLAUDE,
                           operator_home=Path(entry["operator_home"]), binary=entry.get("binary") or "claude",
                           launch=review.launch_functional)


def _tester_probe(functional: Mapping, runtime_root: Path) -> Callable[[routing.ResolvedRoute], BaseException | None]:
    """The selection-time causes of a tester entry (C10g-3c2 D2, D3; C10i D2): what the host can decide before
    anything is admitted, recorded or started, for a chain and for a chain of one. Every cause after the spawn
    ends the job at its gate and the next entry is never tried."""
    def probe(entry: routing.ResolvedRoute) -> BaseException | None:
        try:
            launch = _functional_launch(entry.harness, functional)
        except functional_review.TesterUnavailable as exc:
            return exc
        if launch.provider == usage.PROVIDER_CODEX:
            return codex_tester.selection_error(launch.operator_home, launch.binary, runtime_root)
        return review.claude_selection_error(launch.binary, runtime_root)
    return probe


def _run_functional(
    managed_repo: Any, *, runtime_root: Path, identity: Any, run_id: str | None, work_item: Any,
    work_item_id: str | None, decision: Decision, pre_state: dict, usage_gate: Callable[..., Any] | None,
    preflight_events: list[str], controller_settings: Mapping | None, lifecycle_lock: lock.LifecycleLock,
    config_source: str, route_options: routing.RoutingOptions, functional: Mapping,
) -> "JobRecord | UsageHold":
    """Run the tester for the row-38e gate ``decision`` (D1-D7) instead of recording it ``GATE_BLOCKED``:
    the stops that come before a run (the checklist, ``unchanged``, the round bound, the host's availability), the
    usage admission, the sandbox and the tester, then validate, record each flow, and write the findings."""
    info = decision.protocol
    root = managed_repo.root
    digests = _admitted_digests(managed_repo)
    plan = _functional_plan(runtime_root, managed_repo, work_item_id, decision)
    if plan.stop is not None:
        gate = _functional_gate_decision(managed_repo, work_item, decision, plan.stop, _plan_gate_text(plan))
        return _no_launch_record(
            runtime_root, managed_repo, identity, work_item_id, decision.observed_phase, pre_state, gate,
            status=STATUS_GATE_BLOCKED, run_id=run_id, extra={"functional": {"gate": plan.stop, "head": plan.head}})
    candidate, flows, head = plan.candidate, list(plan.flows), plan.head

    chain = route_options.chain(routing.FUNCTIONAL_TESTER)
    selection_block: dict | None = None
    token: str | None = None

    def unavailable_record(exc: functional_review.TesterUnavailable, **more: Any) -> "JobRecord":
        text = functional_review.gate_text(functional_review.GATE_TESTER_UNAVAILABLE, detail=exc.message)
        gate = _functional_gate_decision(managed_repo, work_item, decision, functional_review.GATE_TESTER_UNAVAILABLE, text)
        return _no_launch_record(
            runtime_root, managed_repo, identity, work_item_id, decision.observed_phase, pre_state, gate,
            status=STATUS_GATE_BLOCKED, run_id=run_id, extra={"functional": {
                "gate": functional_review.GATE_TESTER_UNAVAILABLE, "head": head, "detail": exc.message,
                "cause": exc.evidence["cause"], **more}})

    if len(chain) == 1:
        route = route_options.resolve(routing.FUNCTIONAL_TESTER)
        try:
            chosen = _functional_launch(route.harness, functional)
        except functional_review.TesterUnavailable as exc:
            return unavailable_record(exc)
        # C10i: the host's causes are found before a reservation is taken, so the stop holds no headroom.
        unavailable = _tester_probe(functional, runtime_root)(route)
        if isinstance(unavailable, functional_review.TesterUnavailable):
            return unavailable_record(unavailable)
        if usage_gate is not None:
            admitted = usage_gate(route, provider=chosen.provider)
            if isinstance(admitted, (UsageHold, usage.Hold)):
                return _as_usage_hold(admitted, preflight_events)
            token = admitted
    else:
        # C10g-3c2: the chain is walked once, before anything is admitted or recorded; a started tester is never
        # retried on another entry.
        selected = route_select.select(chain, _tester_probe(functional, runtime_root), _chain_admit(usage_gate))
        selection_block = {
            "length": len(chain),
            "skipped": [{"position": p, "harness": h, "cause": c} for p, h, c in selected.skipped],
        }
        if selected.outcome == route_select.HELD:
            return _as_usage_hold(selected.hold, preflight_events)
        if selected.outcome == route_select.UNAVAILABLE:
            return unavailable_record(selected.error, selection=selection_block["skipped"])
        route, token = selected.route, selected.token
        selection_block["position"] = selected.position
        chosen = _functional_launch(route.harness, functional)

    job_id = _new_job_id()
    now = _now()
    operator_home = chosen.operator_home
    timeout_seconds = int(functional["timeout_seconds"])
    record: JobRecord = {
        **_identity_block(managed_repo, identity, work_item_id, decision.observed_phase, job_id),
        "schema_version": REVIEW_SCHEMA_VERSION,
        "kind": FUNCTIONAL_KIND,
        "pre_state": _durable_pre_state(pre_state),
        "selected_action": {
            "kind": FUNCTIONAL_KIND, "command": functional_review.JOB_COMMAND, "task_addendum": None,
            "automatic": False, "declined": False, "reason": decision.reason, "evidence": list(decision.evidence),
        },
        "status": STATUS_PLANNED,
        "human_gate_pending": None,
        "handoff_pending": False,
        "lifecycle_lock": {"path": str(lifecycle_lock.path)},
        "worker_route": {**route.to_record(), "config_source": config_source},
        "protocol": _protocol_block(decision),
        "functional": {
            "row": info.row, "action_id": info.action_id, "state_identity": info.state_identity, "head": head,
            "checklist_blob": candidate.checklist_blob, "flows": [flow.flow_id for flow in flows],
            "harness": chosen.harness.name, "launched": False, "timeout_seconds": timeout_seconds,
            "operator_home": str(operator_home),
            "captured_digest": review._sha256_file(operator_home / chosen.harness.credential_file),
            "outcome": None, "recorded": [], "all_recorded": False,
        },
        "created_at": now,
        "updated_at": now,
    }
    if selection_block is not None:
        record["worker_route"]["selection"] = {key: selection_block[key] for key in ("position", "length", "skipped")}
        record["functional"]["selection"] = selection_block["skipped"]
    if run_id is not None:
        record["run_id"] = run_id
    if controller_settings is not None:
        record["controller_settings"] = dict(controller_settings)
    try:
        if token is not None:
            usage.bind_job(runtime_root, token, job_id, now=usage_now())
            record["usage"] = _usage_start_block(runtime_root, token)
        _run_job_started(run_id, job_id)
        record = _persist(runtime_root, job_id, record, event="planned", details={"command": functional_review.JOB_COMMAND})
    except BaseException:
        if token is not None and not os.path.lexists(runtime_root / "jobs" / f"{job_id}.json"):
            with contextlib.suppress(Exception):
                usage.complete(runtime_root, token, None, usage.OUTCOME_NOT_STARTED, now=usage_now())
        raise

    spawned: dict = {}
    out: dict = {}
    ended: dict = {}  # set once the terminal record is written, so a later fault does not write it again

    def finish(status: str, *, outcome: str, gate: Decision | None = None, evidence_block: dict | None = None,
               fields: Mapping | None = None, after: str | None = None, verified: bool = False,
               event: str | None = None) -> JobRecord:
        """The one terminal write: the status, the tester block's outcome, the gate, the evidence, and (for a
        started job) the `usage` end figures; then the usage accounting and the run mirror."""
        nonlocal record
        block = {**record["functional"], "outcome": outcome, **(fields or {})}
        started = block.get("launched") is True and block.get("not_started") is not True
        updated: dict = {"status": status, "transition_verified": verified, "observed_phase_after": after,
                         "functional": block, "updated_at": _now(),
                         "human_gate_pending": None if gate is None else _human_gate_dict(gate.gate)}
        if evidence_block is not None:
            updated["reconciliation_evidence"] = evidence_block
        if gate is not None and (gate_block := _protocol_gate_block(gate)) is not None:
            updated["protocol_gate"] = gate_block
        if isinstance(out.get("telemetry"), Mapping):
            updated["telemetry"] = dict(out["telemetry"])
            if selection_block is not None:  # a chain's Claude record carries the selection dimensions too (D4)
                dims = telemetry.dimensions(record)
                updated["telemetry"].update(chain_position=dims.get("chain_position"),
                                            chain_skipped=dims.get("chain_skipped"))
        usage_block = record.get("usage") if isinstance(record.get("usage"), Mapping) else None
        if started:  # the run was paid for on every terminal status
            seconds = telemetry.seconds_between(block.get("launched_at"), updated["updated_at"])
            updated.update(_review_usage_fields(chosen.harness, out, model=route.model,
                                                wall_ms=None if seconds is None else seconds * 1000))
            if chosen.harness.keeps_sessions and not isinstance(out.get("telemetry"), Mapping):
                updated["telemetry"] = _codex_tester_telemetry(record, seconds=seconds)
        if usage_block is not None and started:
            updated["usage"] = _codex_end_block(usage_block, out.get("readings") or [], out.get("first_readings") or [])
        record = _persist(runtime_root, job_id, {**record, **updated}, event=event or _final_event(status),
                          details={"functional": {key: block.get(key) for key in ("outcome", "gate", "detail")}})
        ended["status"] = status
        if usage_block is not None:
            last = {r["window"]: r for r in (out.get("readings") or [])}
            record = _usage_account(runtime_root, record, end_readings=list(last.values()) if started else None,
                                    stream_start=({r["window"]: r for r in out.get("first_readings") or []}) if started else None)
        _run_job_ended(run_id, job_id, status, record)
        return record

    def stop(code: str, outcome: str, *, fields: Mapping | None = None, **facts: Any) -> JobRecord:
        text = functional_review.gate_text(code, **facts)
        gate = _functional_gate_decision(managed_repo, work_item, decision, code, text)
        return finish(STATUS_GATE_BLOCKED, outcome=outcome, gate=gate, fields={**(fields or {}), "gate": code,
                                                                              "detail": facts.get("detail")})

    def stale_before_launch(reason: str, evidence_block: Mapping | None = None) -> JobRecord:
        return finish(STATUS_FAILED, outcome=functional_review.OUTCOME_STALE, fields={"not_started": True}, evidence_block={
            "code": protocol_decision.DECISION_STALE_AT_LAUNCH, "gate": protocol_decision.DECISION_UNSTABLE,
            "message": f"the gate was no longer the Workflow's answer immediately before the tester ({reason}); "
                       "nothing was started, and the next run re-decides", "evidence": dict(evidence_block or {})},
            event="worker_not_started")

    try:
        currency = protocol_decision.check_currency(managed_repo, decision)
    except ControllerError as exc:
        finish(STATUS_FAILED, outcome=functional_review.OUTCOME_STALE, fields={"not_started": True}, event="worker_not_started",
               evidence_block={"code": WORKER_NOT_STARTED_CODE, "message": _no_currency(exc)})
        raise
    if not currency.current:
        return stale_before_launch(str(currency.reason), currency.evidence())

    record = _persist(runtime_root, job_id, {
        **record, "status": STATUS_LAUNCHED, "ownership_tag": job_id, "updated_at": _now(),
        "functional": {**record["functional"], "launched": True, "launched_at": _now()},
    }, event="launched")
    ticker = (_usage_ticker(runtime_root, token, _usage_reservation_seconds(record)) if token is not None else None)

    def on_spawn(pid: int, pgid: int) -> None:
        nonlocal record
        spawned["pid"] = pid
        record = _persist(runtime_root, job_id, {**record, "worker_process": worker.capture_worker_process(pid).to_dict(),
                                                 "updated_at": _now()},
                          event="worker_spawned", details={"pid": pid, "pgid": pgid})
        if ticker is not None:
            ticker.start()

    try:
        result = chosen.launch(
            candidate=candidate, flows=flows, runtime_root=runtime_root, job_id=job_id,
            work_item_id=str(work_item_id), operator_home=operator_home, model=route.model, effort=route.effort,
            timeout=float(timeout_seconds), binary_name=chosen.binary, on_spawn=on_spawn,
            out=out)
    except functional_review.TesterUnavailable as exc:
        not_started = "pid" not in spawned
        return stop(functional_review.GATE_TESTER_UNAVAILABLE, functional_review.OUTCOME_UNAVAILABLE,
                    fields={"not_started": not_started, "credentials": out.get("credentials")}, detail=exc.message)
    except ReviewLaunchRefusedError as exc:
        return finish(STATUS_FAILED, outcome=functional_review.OUTCOME_ERROR, fields={
            "not_started": "pid" not in spawned, "detail": exc.message, "credentials": out.get("credentials")},
            evidence_block={"code": FUNCTIONAL_REFUSED_CODE, "message": exc.message, "evidence": exc.evidence})
    except KeyboardInterrupt:
        finish(STATUS_INCOMPLETE, outcome=functional_review.OUTCOME_INTERRUPTED, fields={
            "credentials": out.get("credentials"), **({"not_started": True} if "pid" not in spawned else {})},
            evidence_block={"code": FUNCTIONAL_INTERRUPTED_CODE,
                            "message": "the functional tester was interrupted (Ctrl-C); its process group was killed"})
        raise
    except Exception as exc:  # noqa: BLE001 -- any other fault ends the record; the first run's spend is kept
        finish(STATUS_FAILED, outcome=functional_review.OUTCOME_ERROR, fields={
            "not_started": "pid" not in spawned, "detail": str(exc), "credentials": out.get("credentials")},
            evidence_block={"code": type(exc).__name__, "message": str(exc)})
        raise
    finally:
        if ticker is not None:
            ticker.stop()

    out.update(result)
    try:
        return _conclude_functional(
            managed_repo, runtime_root=runtime_root, identity=identity, work_item_id=work_item_id, decision=decision,
            digests=digests, job_id=job_id, flows=flows, candidate=candidate, result=result, finish=finish, stop=stop,
            timeout_seconds=timeout_seconds, host_rerun=bool(functional.get("host_rerun")))
    except Exception as exc:  # noqa: BLE001 -- a fault after the run (writing a log, the findings) ends the record
        if not ended:
            finish(STATUS_FAILED, outcome=functional_review.OUTCOME_ERROR, fields={
                "detail": str(exc), "credentials": result.get("credentials")},
                evidence_block={"code": type(exc).__name__, "message": str(exc)})
        raise
    finally:
        review.settle_functional(result)


def _conclude_functional(
    managed_repo: Any, *, runtime_root: Path, identity: Any, work_item_id: str | None, decision: Decision,
    digests: Mapping | None, job_id: str, flows: list, candidate: Any, result: Mapping, finish: Callable[..., JobRecord],
    stop: Callable[..., JobRecord], timeout_seconds: int, host_rerun: bool = False,
) -> JobRecord:
    """What a finished tester run means (D4-D7): the breach and binding stops, the usage limit, the validated
    results, one `functional_evidence` record per flow, and the findings. Nothing is recorded for a breach, an
    unbound clone or results the Controller cannot read."""
    root = managed_repo.root
    info = decision.protocol
    outcome = result["outcome"]
    sandbox = str(result["sandbox"]) if result.get("sandbox") is not None else None  # the real launch returns a Path
    common = {"detail": result.get("detail"), "credentials": result.get("credentials"),
              "sandbox": sandbox, "kept": bool(result.get("keep")),
              "fake_calls": {name: len(calls) for name, calls in (result.get("fake_calls") or {}).items()},
              "writable": result.get("writable") or [], "refused": result.get("refused") or [],
              "tester_message": result.get("tester_message")}
    kept = sandbox if result.get("keep") else None
    if result.get("breach"):
        return stop(functional_review.GATE_ISOLATION_BREACH, functional_review.OUTCOME_BREACH, fields=common,
                    job_id=job_id, detail="; ".join(result["breach"][:5]), sandbox=kept)
    if result.get("unbound"):
        return stop(functional_review.GATE_TESTED_BYTES_UNBOUND, functional_review.OUTCOME_UNBOUND, fields=common,
                    head=candidate.head, detail="; ".join(result["unbound"][:5]), sandbox=kept)
    if outcome == "limit":
        return finish(STATUS_INCOMPLETE, outcome=functional_review.OUTCOME_LIMIT, fields=common, evidence_block={
            "code": FUNCTIONAL_LIMIT_CODE, "message": result.get("detail") or "the tester reported a usage limit"})
    if outcome == "failed":  # a tester that ended with an error has given no results, whatever it wrote before
        return finish(STATUS_FAILED, outcome=functional_review.OUTCOME_ERROR, fields=common, evidence_block={
            "code": FUNCTIONAL_FAILED_CODE, "message": result.get("detail") or "the tester ended with an error"})
    output_dir = Path(result["output_dir"])
    try:
        entries = functional_review.validate_results(output_dir, flows)
    except functional_review.ResultsInvalid as exc:
        said = result.get("tester_message")
        return stop(functional_review.GATE_RESULTS_INVALID, functional_review.OUTCOME_INVALID, fields=common,
                    detail=exc.message + (f"; the tester's final message: {said}" if said else ""), sandbox=kept)
    not_run_dir = runtime_root / "jobs" / job_id / "functional-not-run"  # the tester cannot write here
    entries = functional_review.complete_entries(not_run_dir, flows, entries, timed_out=outcome == "timeout",
                                                 job_id=job_id, timeout_seconds=timeout_seconds)
    for entry in entries:
        if entry.log_content is not None:
            runtime.write_bytes(runtime_root, os.path.relpath(entry.log_path, runtime_root), entry.log_content)
    rerun_report: dict | None = None
    if host_rerun and functional_review.environment_entries(entries):
        # FT1 D3-D6: before the state currency check, so nothing is recorded against a state that changed during
        # the rerun. A change to the real repository's files (the tracked Workflow state file included) is the
        # rerun's breach, as for the tester's own run; a change the snapshot does not see ends at the existing
        # stale path, never at a recording refusal.
        entries, rerun_report = functional_review.host_rerun(
            candidate, flows, entries, setup=functional_review.candidate_setup(candidate), runtime_root=runtime_root,
            job_id=job_id, timeout_seconds=timeout_seconds, run=review.run_bounded,
            snapshot=review.snapshot_repository, ownership_var=anchor.OWNERSHIP_VAR, ownership_tag=job_id)
        common["host_rerun"] = {"enabled": True, **rerun_report}
        if rerun_report["breach"]:
            return stop(functional_review.GATE_ISOLATION_BREACH, functional_review.OUTCOME_BREACH, fields=common,
                        job_id=job_id, detail="host rerun changed the real repository: "
                        + "; ".join(rerun_report["breach"][:5]), sandbox=rerun_report.get("kept"))
    else:
        common["host_rerun"] = {"enabled": bool(host_rerun)}
    try:
        if info.state_identity is not None:
            protocol.next_action(root, work_item_id, expect_state_identity=info.state_identity, expected_digests=digests)
    except ControllerError as exc:
        refusal = getattr(exc, "evidence", {}).get("refusal") or {}
        if refusal.get("code") == "stale_decision":
            return finish(STATUS_INCOMPLETE, outcome=functional_review.OUTCOME_STALE, fields=common, evidence_block={
                "code": FUNCTIONAL_STATE_CHANGED_CODE,
                "message": "the Workflow state changed while the tester ran; its results were discarded and the "
                           "next step re-decides"})
        return finish(STATUS_FAILED, outcome=functional_review.OUTCOME_ERROR, fields=common, evidence_block={
            "code": type(exc).__name__, "message": exc.message, "evidence": exc.evidence})
    # The findings go to the Workflow before the results: findings alone are applied, then retested, and results of a
    # defect without findings are a gate that nothing opens.
    defects = {entry.flow_id for entry in functional_review.defect_entries(entries)}
    findings_path: str | None = None
    earlier_findings: bytes | None = None
    if defects:
        text = functional_review.findings_text(entries, flows, head=candidate.head,
                                               checklist_blob=candidate.checklist_blob, job_id=job_id)
        findings_path = protocol.resolve_artifact(root, work_item_id, "functional_review", expected_digests=digests).path
        if findings_path:
            with contextlib.suppress(FileNotFoundError):
                earlier_findings = (Path(root) / findings_path).read_bytes()
            runtime.write_bytes(root, findings_path, text.encode("utf-8"))
            common["findings_path"] = findings_path

    def refused(recorded: list[str], detail: str) -> JobRecord:
        """A result that the Workflow did not take. The findings stay only when a defect was recorded."""
        if findings_path and not defects.intersection(recorded):
            common.pop("findings_path", None)
            if earlier_findings is None:
                runtime.remove_file(root, findings_path)
            else:
                runtime.write_bytes(root, findings_path, earlier_findings)
        return stop(functional_review.GATE_RECORDING_REFUSED, functional_review.OUTCOME_REFUSED,
                    fields={**common, "recorded": recorded}, detail=detail, recorded=", ".join(recorded))

    recorded: list[str] = []
    phase_after = None
    for entry in entries:
        document = functional_review.evidence_input(
            entry, head=candidate.head, ran_at=_now(), job_id=job_id, version=identity.version,
            checklist_blob=candidate.checklist_blob)
        try:
            path = runtime.write_bytes(runtime_root, f"jobs/{job_id}/functional-evidence-{entry.flow_id}.json",
                                       json.dumps(document, sort_keys=True, indent=2).encode("utf-8"))
            ingested = protocol.record_external_result(
                root, work_item_id, protocol.FUNCTIONAL_EVIDENCE_KIND, path,
                run_ref=functional_review.run_ref(job_id), expected_digests=digests)
        except ControllerError as exc:
            return refused(recorded, f"{type(exc).__name__}: {exc.message}")
        if ingested.outcome != "recorded":
            refusal = ingested.refusal
            return refused(recorded, f"{refusal.code}: {refusal.message}")
        recorded.append(entry.flow_id)
        phase_after = None if ingested.basis is None else ingested.basis.phase
    verdict = functional_review.outcome_of(entries)
    fields = {**common, "recorded": recorded, "all_recorded": True}
    if verdict == functional_review.ENVIRONMENT_LIMITED:
        names = [entry.flow_id for entry in functional_review.environment_entries(entries)]
        return stop(functional_review.GATE_FLOWS_NOT_RUNNABLE, functional_review.ENVIRONMENT_LIMITED,
                    fields={**fields, "environment_flows": names}, flows=names, host_rerun=rerun_report,
                    detail="; ".join(f"{entry.flow_id}: {entry.summary}" for entry in
                                     functional_review.environment_entries(entries))[:600],
                    refused=result.get("refused") or [])
    return finish(STATUS_FINISHED, outcome=verdict, fields=fields, after=phase_after, verified=True)


# ---------------------------------------------------------------------------
# execute_step -- CP6 owns steps 1-6, CP6B extends it with steps 7-9.
# ---------------------------------------------------------------------------


def execute_step(
    managed_repo: Any,
    *,
    work_item_id: str | None = None,
    identity: Any,
    runtime: Path,
    permission_mode: str = DEFAULT_PERMISSION_MODE,
    timeout: float | None = None,
    claude_bin: str | None = None,
    routing: routing.RoutingOptions = routing.NO_OVERRIDES,
    run_id: str | None = None,
    drain_detach_seconds: float | None = None,
    controller_settings: Mapping | None = None,
    auto_merge: bool = True,
    wait_seconds: int = 0,
    poll_seconds: int = 30,
    on_wait: Callable[[str, str], None] | None = None,
    usage_gate: Callable[..., Any] | None = None,
    reviewer: Mapping | None = None,
    review_round_caps: review_rounds.RoundCaps = review_rounds.DEFAULT_ROUND_CAPS,
    review_mode_options: Mapping | None = None,
    functional: Mapping | None = None,
) -> JobRecord | Decision | UsageHold:
    """Execute (at most) one Controller job against ``managed_repo``, under
    the target worktree's lifecycle lock (automatic-lifecycle-orchestration
    CP5), which covers the whole call.

    The lock is taken first: held ->
    :class:`~controller.errors.LifecycleWorkerActiveError` (exit 45),
    naming the lock and how to find its holders, and nothing is decided,
    recorded or launched. Then, before deciding,
    :class:`~controller.errors.PendingJobReconciliationError` (exit 20)
    refuses while any job file ``resume`` would reconcile or raise on for
    this target is pending (:func:`pending_reconciliation_jobs`). Only then
    does :func:`_execute_step_locked` run the nine job-execution steps;
    the worker inherits the lock's descriptor, so an orphaned worker keeps
    the lock until it really exits.

    ``routing`` (automatic-lifecycle-orchestration CP6) is the operator's
    routing overrides; the default is the built-in routing alone. The
    launched worker's resolved route is recorded as ``worker_route`` from
    the ``PLANNED`` flush on, and its model, effort and disallowed tools
    reach the worker's command line.

    ``run_id`` (``workflow-controller-release-runtime-observability`` CP5)
    names the ``step``/``run`` invocation this job belongs to. It is
    recorded as the job record's additive ``run_id``, and when that run is
    open in this process (:func:`open_run`) the job's start and end are
    mirrored into its log. Every job-record write also appends its named
    event to ``jobs/<job_id>/events.jsonl`` (:func:`_persist`).

    ``drain_detach_seconds`` (settings-and-telemetry CP2) bounds the
    launched worker's owned-process drain (``None``:
    :data:`worker.DRAIN_DETACH_SECONDS`). ``controller_settings``, when
    given, is recorded as the launched job's optional
    ``controller_settings`` block (the settings file's path and digest, and
    each effective value with its source).

    ``auto_merge``, ``wait_seconds`` and ``poll_seconds`` (auto-merge-
    release-wait A.2) are the ``merge.*`` settings the repository preflight
    reads through its :class:`~controller.milestone_branch.Context`.
    ``wait_seconds`` above 0 (``run`` only, E.2) lets the preflight poll a
    waitable gate (:func:`~controller.milestone_branch.waiting_preflight`)
    under the lock this call holds; ``on_wait(code, deadline)`` is called
    once per gate code it waits on. Only the final outcome is recorded.

    ``usage_gate`` (``workflow-controller-usage-budget`` CP3, D7), a
    callable ``(route) -> UsageHold | usage.Hold | token``, admits the job
    against the usage budget once its route is resolved and before its
    record exists. A hold returns a :class:`UsageHold` and records nothing
    (the lock is released on the way out, and the caller waits, if at all,
    with no lock held); a token is bound to the job and written into the
    record's ``usage`` block, released ``not_started`` if no worker ever
    starts and accounted when the job ends. ``None``: no gate.

    ``reviewer`` (workflow-controller-codex-reviewer D2, D10), the
    ``reviewer.*`` settings as :func:`cli._reviewer_options` builds them, is
    ``None`` while ``reviewer.harness`` is unset -- today's behaviour, byte for
    byte. Set, an ``external_gate`` of row 14 or 28 is not recorded
    ``GATE_BLOCKED`` but run as a review job (:func:`_run_review_job`); every
    other gate is unchanged, and an unknown harness refuses.

    ``functional`` (workflow-controller-automated-functional-review D8) is the
    ``functional.*`` settings as :func:`cli._functional_options` builds them
    (``automated``, ``timeout_seconds``, ``operator_home``, ``binary``);
    ``None`` or ``automated`` false keeps row 38e an ordinary gate. Set, the
    Controller runs the tester itself there (:func:`_run_functional`).

    ``review_mode_options`` (workflow-controller-review-modes D1) is
    ``{"mode", "source", "same_provider"}`` as :func:`cli._review_mode_options`
    builds it; ``None`` is ``auto``, the mode that changes nothing for a
    repository that sets nothing. It picks, at an external gate, the reviewer,
    the ordinary gate or the ``review_mode_unavailable`` stop
    (:mod:`controller.review_mode`); without ``same_provider`` a same-provider
    choice is the ordinary gate."""
    with _acquire_lifecycle_lock(runtime, managed_repo) as lifecycle_lock:
        _refuse_pending_reconciliation(runtime, managed_repo, identity)
        return _execute_step_locked(
            managed_repo, work_item_id=work_item_id, identity=identity, runtime=runtime,
            permission_mode=permission_mode, timeout=timeout, claude_bin=claude_bin,
            lifecycle_lock=lifecycle_lock, routing=routing, run_id=run_id,
            drain_detach_seconds=drain_detach_seconds, controller_settings=controller_settings,
            auto_merge=auto_merge, wait_seconds=wait_seconds, poll_seconds=poll_seconds, on_wait=on_wait,
            usage_gate=usage_gate, reviewer=reviewer,
            review_round_caps=review_round_caps, review_mode_options=review_mode_options, functional=functional,
        )


def closed_out_decision(binding: Mapping[str, Any]) -> Decision:
    """The no-action outcome of a step that closed out ``binding`` (the
    ``CLOSED`` record) after its release wait (auto-merge-release-wait
    D.4): reason :data:`REASON_CLOSED_OUT_RELEASED`, whose only evidence
    line names the release. The next step starts from the trunk and plans
    the next milestone."""
    return Decision(
        observed_phase=milestone_branch.MILESTONE_COMPLETE,
        evidence=(milestone_branch.release_text(binding["release"]),),
        action=None, automatic=False, gate=None, declined=False, reason=REASON_CLOSED_OUT_RELEASED,
    )


def acknowledge_milestone_binding(managed_repo: Any, *, runtime: Path, work_item_id: str,
                                  disposition: str) -> dict:
    """``milestone-binding --new-pr``/``--abandon`` (trunk-branch-pr-release-
    orchestration CP8, TBR-R4-001): under the target's lifecycle lock, like
    ``step``, :func:`controller.milestone_branch.acknowledge`. It writes no
    job record, launches no worker and touches no ref or pull request;
    returns the binding record it wrote."""
    with _acquire_lifecycle_lock(runtime, managed_repo):
        ctx = milestone_branch.Context(repo_root=managed_repo.root, runtime_root=runtime)
        return milestone_branch.acknowledge(ctx, work_item_id, disposition)


def _announce_orphaned_worker(worker_process: worker.WorkerProcess, root: Path, runtime_root: Path, *,
                              drained: bool = False, anchor: worker.WorkerProcess | None = None) -> None:
    """The Ctrl-C line: the Controller does not forward the interrupt to the
    worker, which runs in its own session and keeps running headless,
    holding the worktree. Ending it is the operator's decision.

    ``drained`` (release-runtime-observability CP6) is set once
    ``on_group_drain`` has flushed: pid P has already exited and only its
    process group's other members remain, so the line says that instead.
    Either way it is followed by the ``follow`` command."""
    pid, pgid = worker_process.pid, worker_process.pgid
    if drained:
        line = (f"workflow-controller: interrupted -- worker pid {pid} exited; its process group {pgid} "
                f"still has members running in their own session and holding the worktree {root}; wait "
                f"for them, or end the group (`kill -TERM -- -{pgid}`), then run `{_resume_command(root)}`")
    else:
        line = (f"workflow-controller: interrupted -- the worker (pid {pid}, process group {pgid}) keeps "
                f"running in its own session and holds the worktree {root}; wait for it, or end the group "
                f"(`kill -TERM -- -{pgid}`), then run `{_resume_command(root)}`")
    print(line, file=sys.stderr)
    if anchor is not None:
        # Worker-lifecycle-ownership CP5 (plan C, "Interruption"): nothing
        # was killed; the anchor keeps the worker's stdin and the lifecycle
        # lock, and `resume` re-attaches.
        print(f"workflow-controller: its stdin anchor (pid {anchor.pid}) keeps the session open and holds "
              f"the lifecycle lock; `{_resume_command(root)}` re-attaches to the job and supervises it to "
              f"its end", file=sys.stderr)
    print(f"workflow-controller: follow it: `{follow_command(runtime_root, root)}`", file=sys.stderr)


def _execute_step_locked(
    managed_repo: Any,
    *,
    work_item_id: str | None,
    identity: Any,
    runtime: Path,
    permission_mode: str,
    timeout: float | None,
    claude_bin: str | None,
    lifecycle_lock: lock.LifecycleLock,
    routing: routing.RoutingOptions,
    run_id: str | None = None,
    drain_detach_seconds: float | None = None,
    controller_settings: Mapping | None = None,
    auto_merge: bool = True,
    wait_seconds: int = 0,
    poll_seconds: int = 30,
    on_wait: Callable[[str, str], None] | None = None,
    usage_gate: Callable[..., Any] | None = None,
    reviewer: Mapping | None = None,
    review_round_caps: review_rounds.RoundCaps = review_rounds.DEFAULT_ROUND_CAPS,
    review_mode_options: Mapping | None = None,
    functional: Mapping | None = None,
) -> JobRecord | Decision | UsageHold:
    """:func:`execute_step`'s nine steps, run under ``lifecycle_lock``.

    ``identity`` is an already-resolved
    ``controller.identity.ControllerIdentity`` (typically
    ``controller.identity.current()``, resolved once by the caller);
    ``runtime`` is the resolved runtime-root ``Path``. Both are accepted
    pre-resolved, per the plan's own declared signature, rather than
    re-derived here.

    Returns a :class:`~controller.decision.Decision` for the no-action
    class (``LEGACY_READY``, ``MILESTONE_COMPLETE``, and a close-out after
    a release wait, :func:`closed_out_decision`) -- nothing ran, no gate
    is open, nothing was declined, so no job record is written at all and
    the jobs directory is left unchanged. Every other reachable
    outcome returns a :data:`JobRecord` (a plain, JSON-serialisable
    ``dict`` -- exactly what was persisted): ``GATE_BLOCKED``,
    ``DECLINED`` or ``HANDOFF_PENDING`` for the no-launch class, or --
    once a worker actually launches -- one of ``FINISHED`` (step 8's
    verification rule held), ``FAILED`` (it did not, carrying
    ``reconciliation_evidence``), or ``INCOMPLETE`` (step 9: a legal
    effect of the action that is never its completion -- unreachable for
    every one of Generation 1's own eighteen automatic actions, see
    :data:`_INCOMPLETE_EFFECT_PHASES`). ``COMPLETED`` is never this
    function's own return value; it is an intermediate, durable flush
    step 6 always makes before steps 7-9 run.
    """
    # Step 1: inspect the repository and read Workflow state (already done
    # by the caller producing `managed_repo`); read Workflow state and
    # capture the pre-state. `work_item` is `target_state.NoWorkItemYet`
    # (revision 63's B2, row 7) when zero non-terminal work items exist
    # and none was explicitly named -- there is no `WorkItemView` in that
    # case, so `work_item_id`/`governing_workflow_version` are resolved
    # here, once, rather than re-derived at every later site that would
    # otherwise read them straight off `work_item`.
    snapshot = target_state.read(managed_repo)

    # Usage budget (CP3, D6 "Where it runs"): a charge a crash left owing is
    # settled before the admission below relies on the totals. With the
    # budget off (no gate) the shared record is neither read nor swept.
    if usage_gate is not None:
        _settle_usage(runtime)

    # Step 1b (trunk-branch-pr-release-orchestration CP8): the repository
    # preflight, under the lifecycle lock, after the state read and before
    # `decide`. With no binding record and no policy at HEAD it makes its
    # two probe calls and returns `Proceed()`, and nothing below changes
    # (I1). Otherwise it may have bound, switched or closed out, so the
    # state is read again; a gate is recorded GATE_BLOCKED like any other
    # (exit 10), and a refusal raises (exit 20).
    preflight_events: list[str] = []
    branch_ctx = milestone_branch.Context(repo_root=managed_repo.root, runtime_root=runtime,
                                          events=preflight_events, auto_merge=auto_merge,
                                          wait_seconds=wait_seconds, poll_seconds=poll_seconds)
    # Notifications (D2, D13): a binding already at MERGED/MERGED_SQUASHED is
    # recovered before the preflight moves it, and a merge this preflight
    # observes is sent on every exit, by return or by raise.
    step_started = branch_ctx.clock()
    _recover_merge_notices(managed_repo, runtime, run_id)
    try:
        preflight = milestone_branch.waiting_preflight(branch_ctx, requested_work_item_id=work_item_id,
                                                       on_wait=on_wait)
    finally:
        _notify_merge_events(managed_repo, runtime, step_started, preflight_events, run_id)
    # Step 1c (workflow-controller-workflow-2-6-integration CP3, I3): the
    # installed Workflow release must still be the admitted one -- checked
    # here, after the preflight (close-out switches to the trunk, which may
    # run another release) and before a gate is recorded, the pre-state is
    # captured or `decide` runs, since each can resolve the feedback path
    # under the admitted release's contract. A mismatch or an unreadable
    # manifest refuses (exit 20), naming what the preflight did.
    _refuse_changed_release(managed_repo, preflight, preflight_events)
    if isinstance(preflight, milestone_branch.Gate):
        _notify_branch_gate(managed_repo, runtime, preflight, wait_seconds=wait_seconds, run_id=run_id,
                            now=branch_ctx.clock())
        return _branch_gate_record(runtime, managed_repo, identity, target_state.read(managed_repo), preflight,
                                   run_id=run_id)
    if preflight.stop:
        _notify_release_published(managed_repo, preflight.binding, run_id)
        return closed_out_decision(preflight.binding)
    binding = preflight.binding
    if binding is not None or preflight.action != "none":
        snapshot = target_state.read(managed_repo)
    if preflight.work_item_override is not None:
        work_item_id = preflight.work_item_override

    work_item = target_state.select_work_item(snapshot, work_item_id=work_item_id)
    is_bootstrap = work_item is target_state.NoWorkItemYet
    resolved_work_item_id = None if is_bootstrap else work_item.work_item_id
    governing_workflow_version = None if is_bootstrap else work_item.governing_workflow_version
    pre_state = _capture_pre_state(managed_repo, snapshot, work_item)

    # Step 2: decide. The launch guard is positive and total: a worker is
    # launched only when `decision.automatic` is True -- never inferred
    # from the *absence* of a gate or a decline, which is exactly the hole
    # a negative guard reopens every time a new non-launching outcome is
    # added (round 11's B1). `decide_no_work_item` is the distinct,
    # sibling entry point row 7 needs (CP4's own paragraph): unconditional
    # and version-independent, since there is no work item yet to key a
    # phase-dispatch table on.
    # `last_apply_job` (automatic-lifecycle-orchestration CP4B) is the job
    # history the "2.2" APPLYING_REVIEW_FEEDBACK relaunch bound reads -- the
    # same read `cli`'s `explain` makes, so both reach the same decision.
    # A protocol target never enters `evidence.decide`: the Workflow's own
    # `next-action` decides (orchestration-protocol-v1 C.1).
    if managed_repo.target_protocol is not None:
        decision, work_item, pre_state = _decide_protocol_current(
            managed_repo, runtime=runtime, snapshot=snapshot, work_item=work_item, work_item_id=work_item_id,
            pre_state=pre_state, base=preflight.base, review_round_caps=review_round_caps)
        is_bootstrap = work_item is target_state.NoWorkItemYet
        resolved_work_item_id = None if is_bootstrap else work_item.work_item_id
        governing_workflow_version = None if is_bootstrap else work_item.governing_workflow_version
    elif is_bootstrap:
        decision = decide_no_work_item(managed_repo, base=preflight.base)
    else:
        decision = evidence.decide(
            managed_repo, snapshot, work_item,
            last_apply_job=last_launched_apply_job_view(runtime, managed_repo.root, resolved_work_item_id),
        )

    if decision.gate is not None:
        report_row = _pr_report_row(decision)
        if report_row is not None:
            # Pull-request-defect-loop D4: report the pull request's state to the Workflow
            # instead of stopping at the external gate; `None`: nothing to report, the gate stays.
            reported = _run_pr_report(
                managed_repo, runtime_root=runtime, identity=identity, run_id=run_id, work_item=work_item,
                work_item_id=resolved_work_item_id, decision=decision, pre_state=pre_state, row=report_row,
                ctx=branch_ctx, on_wait=on_wait)
            if reported is not None:
                return reported
        if _functional_applies(decision, functional):
            # Automated-functional-review D1: run the checklist in an isolated sandbox instead of
            # stopping at the external gate.
            return _run_functional(
                managed_repo, runtime_root=runtime, identity=identity, run_id=run_id, work_item=work_item,
                work_item_id=resolved_work_item_id, decision=decision, pre_state=pre_state, usage_gate=usage_gate,
                preflight_events=preflight_events, controller_settings=controller_settings,
                lifecycle_lock=lifecycle_lock, config_source=routing.config_source, route_options=routing,
                functional=functional)
        chosen = _choose_review(managed_repo, decision, reviewer, review_mode_options, route_options=routing)
        review_target = None
        if chosen is not None:
            review_target, choice = chosen
            if choice.kind == "refused":
                refusal = protocol_decision.gate_for(
                    managed_repo, work_item, decision, review_mode.REVIEW_MODE_UNAVAILABLE, choice.reason)
                return _no_launch_record(
                    runtime, managed_repo, identity, resolved_work_item_id, decision.observed_phase,
                    pre_state, refusal, status=STATUS_GATE_BLOCKED, run_id=run_id,
                )
            if choice.kind != "review" or (choice.lowered and "same_provider" not in (review_mode_options or {})):
                # The ordinary gate: `manual`, `auto` with nothing to ask, or a caller
                # that passed no same-provider reviewer options.
                review_target = None
            elif choice.lowered and _sticky_review_stop(
                    runtime, managed_repo.root, resolved_work_item_id, review_target[0],
                    decision.protocol.state_identity, choice.signal.key(review_target[0])):
                # D6: the Workflow refused the last same-provider approval and neither the
                # state nor the signal moved; `choose` still selects a same-family reviewer.
                mode = (review_mode_options or {}).get("mode", review_mode.MODE_AUTO)
                refusal = protocol_decision.gate_for(
                    managed_repo, work_item, decision, review_mode.REVIEW_MODE_UNAVAILABLE,
                    _sticky_stop_message(mode, review_target[0]))
                return _no_launch_record(
                    runtime, managed_repo, identity, resolved_work_item_id, decision.observed_phase,
                    pre_state, refusal, status=STATUS_GATE_BLOCKED, run_id=run_id,
                )
        if review_target is not None:
            # Round-caps D2: the external cap, checked once a review would run.
            capped = external_review_cap_gate(managed_repo, work_item, decision, review_round_caps)
            if capped is not None:
                return _no_launch_record(
                    runtime, managed_repo, identity, resolved_work_item_id, decision.observed_phase,
                    pre_state, capped, status=STATUS_GATE_BLOCKED, run_id=run_id,
                )
            # Codex-reviewer D2: a configured harness couriers the external
            # review of rows 14 and 28 instead of stopping at the gate; a
            # same-provider choice (review-modes D3) runs the Claude harness
            # on the `reviewer.same_provider_*` options.
            options = review_mode_options or {}
            return _run_review_job(
                managed_repo, runtime_root=runtime, identity=identity, run_id=run_id,
                work_item_id=resolved_work_item_id, decision=decision, pre_state=pre_state,
                reviewer=options["same_provider"] if choice.lowered else reviewer,
                stage=review_target[0], kind=review_target[1], usage_gate=usage_gate,
                preflight_events=preflight_events, controller_settings=controller_settings,
                lifecycle_lock=lifecycle_lock, config_source=routing.config_source,
                mode=options.get("mode", review_mode.MODE_AUTO), mode_source=options.get("source", "default"),
                choice=choice,
            )
        return _no_launch_record(
            runtime, managed_repo, identity, resolved_work_item_id, decision.observed_phase, pre_state,
            decision, status=STATUS_GATE_BLOCKED, run_id=run_id,
        )
    if decision.declined:
        return _no_launch_record(
            runtime, managed_repo, identity, resolved_work_item_id, decision.observed_phase, pre_state,
            decision, status=STATUS_DECLINED, run_id=run_id,
        )
    if not decision.automatic:
        # LEGACY_READY / MILESTONE_COMPLETE: action=None, automatic=False,
        # gate=None, declined=False. Nothing ran, nothing is pending,
        # nothing was declined -- there is nothing to record.
        return decision

    # Step 3: pending generation handoff (CP8). `handoff.py` does not
    # exist yet, so this reads the runtime root's own `handoff.json`
    # directly, exactly as `cli._capture_pre_existing_state` already does.
    if _pending_handoff(runtime) is not None:
        return _no_launch_record(
            runtime, managed_repo, identity, resolved_work_item_id, decision.observed_phase, pre_state,
            decision, status=STATUS_HANDOFF_PENDING, run_id=run_id,
        )

    # Defensive: by construction, every branch above that could return
    # already has. Reaching here with a non-automatic decision (or no
    # action) is an invariant violation, never ordinary control flow.
    if not decision.automatic or decision.action is None:
        raise HumanGateError(
            "execute_step reached the launch guard with a non-automatic decision",
            evidence={"observed_phase": decision.observed_phase},
        )

    # CP6: the worker's route, resolved before anything is recorded, so an
    # unroutable action leaves no record behind.
    route = _worker_route(decision, work_item, routing)
    chain = routing.chain(route.role)
    selection_block: dict | None = None
    token: str | None = None
    if len(chain) == 1:
        # H3: the routed harness's launcher, resolved with the route and
        # before anything is recorded, so an unlaunchable harness leaves no
        # record.
        launcher = worker_launch.for_harness(route.harness, _adapter_role(route))

        # Usage budget (CP3, D7): admitted against the budget now, with the
        # route known and before any record exists, so a hold leaves nothing
        # for `resume`. A hold never waits here: the decision and pre-state
        # are this boundary's, and the caller re-enters the whole boundary
        # after a wait.
        # H4d (D1): a Codex launcher is admitted on the Codex provider; a Claude launcher keeps the unchanged call.
        if usage_gate is not None:
            admitted = (usage_gate(route, provider=usage.PROVIDER_CODEX) if _is_codex_launcher(launcher)
                        else usage_gate(route))
            if isinstance(admitted, (UsageHold, usage.Hold)):
                return _as_usage_hold(admitted, preflight_events)
            token = admitted
    else:
        # H9b: a role with a fallback chain chooses its entry here, once,
        # before any record exists; nothing after this re-selects.
        selected = route_select.select(chain, _launcher_error, _chain_admit(usage_gate))
        if selected.outcome == route_select.HELD:
            return _as_usage_hold(selected.hold, preflight_events)
        if selected.outcome == route_select.UNAVAILABLE:
            raise selected.error
        route, token = selected.route, selected.token
        launcher = worker_launch.for_harness(selected.route.harness, _adapter_role(selected.route))
        selection_block = {
            "position": selected.position, "length": len(chain),
            "skipped": [{"position": p, "harness": h, "cause": c} for p, h, c in selected.skipped],
        }

    # Step 4: write the job record in two flushes, PLANNED then LAUNCHED,
    # both before the worker is spawned.
    job_id = _new_job_id()
    now = _now()
    record: JobRecord = {
        **_identity_block(managed_repo, identity, resolved_work_item_id, decision.observed_phase, job_id),
        "pre_state": _durable_pre_state(pre_state),
        "selected_action": _selected_action_dict(decision),
        "status": STATUS_PLANNED,
        "human_gate_pending": None,
        "handoff_pending": False,
        # CP5: written under the lock, so any worker this record spawns
        # inherits its descriptor -- the lock then proves no process from
        # this job still holds it.
        "lifecycle_lock": {"path": str(lifecycle_lock.path)},
        # CP6: the resolved route -- role, model, effort, single-agent, and
        # where each field came from -- which the launch below applies.
        # Settings-and-telemetry CP2: `config_source` says which routing
        # config was in force (the settings file's section, --routing-config,
        # or none).
        "worker_route": {**route.to_record(), "config_source": routing.config_source},
        "created_at": now,
        "updated_at": now,
    }
    if selection_block is not None:
        # H9b: optional, additive (SCHEMA_VERSION stays 1); only a chain role.
        record["worker_route"]["selection"] = selection_block
    if run_id is not None:
        record["run_id"] = run_id
    if decision.protocol is not None:
        # Orchestration-protocol-v1 D.1: optional, additive; absent for a
        # legacy job, whose record stays byte-identical.
        record["protocol"] = _protocol_block(decision)
    if controller_settings is not None:
        # Settings-and-telemetry CP2: optional, additive (SCHEMA_VERSION
        # stays 1); readers tolerate its absence.
        record["controller_settings"] = dict(controller_settings)
    if binding is not None:
        # CP8 (trunk-branch-pr-release-orchestration): the governing
        # binding and the pre-step tip the post-step verification checks
        # against, here and at `resume`. Absent without a binding (I1).
        record["branch_binding"] = _branch_binding_block(binding, pre_state["target_head"])
    try:
        if token is not None:
            # Usage budget (D6, Binding order): the job id is bound into the
            # reservation durably before the record is published, so the
            # sweep can always reach a record that exists; the record's
            # `usage` block carries the original baseline from creation.
            usage.bind_job(runtime, token, job_id, now=usage_now())
            record["usage"] = _usage_start_block(runtime, token)
        _run_job_started(run_id, job_id)
        record = _persist(runtime, job_id, record, event="planned",
                          details={"command": decision.action.command})
    except BaseException:
        # Admitted, but no record was published: nothing will ever account
        # for the reservation, so it is released with no charge.
        if token is not None and not os.path.lexists(runtime / "jobs" / f"{job_id}.json"):
            with contextlib.suppress(Exception):
                usage.complete(runtime, token, None, usage.OUTCOME_NOT_STARTED, now=usage_now())
        raise

    # Worker-lifecycle-ownership CP3: the job's supervisor lock, taken
    # before the pre-spawn LAUNCHED write and held until `_launch_job` has
    # made its last write to this record (the terminal flush, or the exit-45
    # path after a drain detach); an exception releases it as it unwinds.
    usage_end: dict = {}
    try:
        with _supervisor_lock(runtime, job_id) as supervisor_lock_path:
            record = _launch_job(
                managed_repo, runtime=runtime, run_id=run_id, job_id=job_id, record=record,
                decision=decision, route=route, binding=binding, pre_state=pre_state,
                resolved_work_item_id=resolved_work_item_id, governing_workflow_version=governing_workflow_version,
                permission_mode=permission_mode, timeout=timeout, claude_bin=claude_bin,
                lifecycle_lock=lifecycle_lock, supervisor_lock_path=supervisor_lock_path,
                drain_detach_seconds=drain_detach_seconds, usage_end=usage_end, launcher=launcher,
                review_brief=(reviewer or {}).get("brief"),
            )
    except BaseException:
        # A worker that never started left a terminal record: released
        # `not_started`. A record still LAUNCHED (Ctrl-C, a drain detach)
        # keeps its reservation for supervision and `resume` to account.
        if token is not None:
            with contextlib.suppress(Exception):
                current = _read_job_record(runtime / "jobs" / f"{job_id}.json")
                if current is not None:
                    _usage_account(runtime, current)
        raise
    if token is None:
        return record
    # The terminal record exists: account the job, from the stream's own
    # readings, then mark it `done` (D6).
    last = usage_end.get("last")
    return _usage_account(runtime, record, end_readings=None if last is None else list(last.values()),
                          stream_start=usage_end.get("first"))


#: How long a Controller retries a job's supervisor lock before it reports
#: another holder (plan E): the anchor's orphan-lifetime check holds it for
#: an instant, and must never read as an attached Controller.
SUPERVISOR_LOCK_RETRY_SECONDS = 1.0


def supervisor_lock_rel_path(job_id: str) -> str:
    """``jobs/<job_id>/supervisor.lock``, relative to the runtime root."""
    return f"jobs/{job_id}/supervisor.lock"


#: The supervisor-lock probe's three answers (plan E): a Controller holds
#: the job's supervisor lock, none does, or ``/proc/locks`` cannot tell.
SUPERVISOR_ATTACHED = "attached"
SUPERVISOR_UNATTACHED = "unattached"
SUPERVISOR_UNKNOWN = "unknown"


def _is_recorded_anchor(pid: int, record: Mapping) -> bool:
    """Whether ``pid`` is the record's own ``worker_anchor`` (its pid, with
    the start ticks still matching)."""
    anchor = record.get("worker_anchor")
    if not isinstance(anchor, Mapping) or anchor.get("pid") != pid:
        return False
    return worker.identity_alive(pid, anchor.get("start_ticks")) is True


def supervisor_probe(runtime_root: Path, record: Mapping) -> tuple[str, list[int]]:
    """Whether a Controller is attached to ``record``'s job (plan E): the
    read-only ``/proc/locks`` probe of ``jobs/<job_id>/supervisor.lock``
    (``lock.probe_file_lock``), as ``(answer, holder pids)``. A holder that
    is the record's own ``worker_anchor`` -- its momentary orphan-lifetime
    check -- is discounted, so it reads ``unattached``, never as an attached
    Controller. For presentation and for naming a holder only: whether
    ``resume``/``--abandon`` may act is decided by the retried acquisition
    (:func:`_supervisor_lock`), never by this probe."""
    job_id = record.get("job_id")
    if not isinstance(job_id, str) or not job_id or "/" in job_id or job_id in (".", ".."):
        return SUPERVISOR_UNKNOWN, []
    answer, holders = lock.probe_file_lock(Path(runtime_root) / supervisor_lock_rel_path(job_id))
    if answer == lock.UNKNOWN:
        return SUPERVISOR_UNKNOWN, []
    controllers = [pid for pid in holders if not _is_recorded_anchor(pid, record)]
    return (SUPERVISOR_ATTACHED, controllers) if controllers else (SUPERVISOR_UNATTACHED, [])


@contextlib.contextmanager
def _supervisor_lock(runtime_root: Path, job_id: str, *, record: Mapping | None = None,
                     nothing_done: str = "nothing was launched"):
    """Hold the job's supervisor lock (plan E) and yield its path. The
    descriptor is ``O_CLOEXEC`` and never passed on, so the lock dies with
    this Controller. Held by another process for longer than
    :data:`SUPERVISOR_LOCK_RETRY_SECONDS`, it is
    :class:`~controller.errors.LifecycleWorkerActiveError` (exit 45), naming
    the attached Controller's pid from :func:`supervisor_probe` (``record``,
    when given, lets it discount the job's own anchor)."""
    rel_path = supervisor_lock_rel_path(job_id)
    fd = runtime.open_lock_file(runtime_root, rel_path)
    try:
        deadline = time.monotonic() + SUPERVISOR_LOCK_RETRY_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    answer, holders = supervisor_probe(runtime_root, {**(record or {}), "job_id": job_id})
                    named = (f" (pid {', '.join(str(pid) for pid in holders)})" if holders
                             else " (its pid could not be read from /proc/locks)")
                    raise LifecycleWorkerActiveError(
                        f"job {job_id}'s supervisor lock {runtime_root / rel_path} is held by another "
                        f"Controller{named}, which is attached to the job and supervising it -- "
                        f"{nothing_done}",
                        evidence={"job_id": job_id, "supervisor_lock": str(runtime_root / rel_path),
                                  "supervisor": answer, "supervisor_pids": holders},
                    ) from None
                time.sleep(0.05)
        yield runtime_root / rel_path
    finally:
        os.close(fd)


#: The tree a Codex worker runs in (H4c1, D5; H4e, D1): ``(managed_repo, layout, base) -> Prepared``, the layout's
#: worktree prepared as a private clone of the managed branch at ``base``, the commit the Controller captured before the
#: job. ``codex_worker_tree.prepare`` is the default (``workflow-controller-h4f``, D5); ``None`` still refuses before the
#: launch with ``WorkerLaunchError``. The implementer route also passes ``workflow_metadata=True`` (D4b).
CODEX_WORKTREE_PREPARER: Callable[..., codex_worker_tree.Prepared] | None = codex_worker_tree.prepare

#: ``worker_streams.format`` of a Codex job: its stdout is plain text, not stream-json.
CODEX_STREAM_FORMAT = "text"


def _codex_home() -> Path:
    """The operator's Codex home, the directory holding ``auth.json``: ``$CODEX_HOME``, else ``~/.codex`` (the rule
    of ``cli._codex_home``, which this module cannot import)."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


#: The Codex home a Codex worker job takes its credential from and copies it back to (H4c1, D4).
CODEX_HOME_RESOLVER: Callable[[], Path] = _codex_home


def _is_codex_review_route(route: routing.ResolvedRoute) -> bool:
    """Whether ``route`` is a local review role routed to Codex (workflow-controller-h4e2b, D1, D3): keyed on the
    route's role and harness, never on the launcher's type alone. Such a route takes the review branch
    (:func:`_run_codex_review`), never the Codex worker's."""
    return (route.role in routing.LOCAL_REVIEW_ROLES
            and adapters.get(route.harness).name == adapters.CODEX.name)


def _is_codex_implement_route(route: routing.ResolvedRoute) -> bool:
    """Whether ``route`` is the checkpoint role routed to Codex (``workflow-controller-h4f``, D5, D6): keyed on the
    route's role and harness. Such a route takes the plain Codex worker body with the implementer's landing policy."""
    return (route.role in routing.IMPLEMENT_ROLES
            and adapters.get(route.harness).name == adapters.CODEX.name)


def _is_codex_launcher(launcher: Any) -> bool:
    """Whether the route's launcher is the Codex worker's (H4c1, D2): on the launcher object, not a harness name."""
    return isinstance(launcher, codex_worker.CodexLauncher)


#: The landing of a Codex worker's commits (H4e, D3, D6): ``(managed_repo, prepared, runtime_root, job_id, *,
#: worker_breach, on_intent) -> Landing``. ``codex_worker_landing.land`` is the real one; the Codex job tests that
#: build their own clone set it to a ``nothing`` landing.
CODEX_LANDER: Callable[..., codex_worker_landing.Landing] = codex_worker_landing.land

#: ``reconciliation_evidence.code`` of a job ended by a refused landing (H4e, D6).
CODEX_LANDING_REFUSED_CODE = "CodexLandingRefused"


def _settle_codex_worker_dir(runtime_root: Path, job_id: str, *, keep_tree: bool) -> str | None:
    """Remove everything of the Codex worker's job directory ``worker/<job id>/`` except the retained
    ``codex-home/sessions`` (the rollout a later admission reads, as ``review.settle_job_dir``) and, with
    ``keep_tree``, the ``tree`` (the clone whose commits are unlanded and may matter, D7). Every removal is
    contained by ``runtime.remove_tree``; a failure never raises and is returned as the reason the clone was left
    (``None`` when the clone is gone or kept on purpose); a failure to remove anything else is not reported."""
    layout = codex_worker_sandbox.WorkerLayout(runtime_root, job_id)
    try:
        names = sorted(entry.name for entry in os.scandir(layout.base))
    except OSError:
        return None
    left: str | None = None
    for name in names:
        if name == "tree" and keep_tree:
            continue
        try:
            if name == "codex-home" and (layout.codex_home / "sessions").is_dir():
                runtime.remove_tree(runtime_root, layout.rel(name), keep=("sessions",))
            else:
                runtime.remove_tree(runtime_root, layout.rel(name))
        except (RuntimeContainmentError, OSError) as exc:
            if name == "tree":
                left = f"{type(exc).__name__}: {exc}"
    return left


def _codex_clone_of(record: Mapping) -> codex_worker_tree.Prepared | None:
    """The ``Prepared`` the ``clone`` block of a Codex worker record describes, or ``None`` when the block is absent
    or malformed."""
    try:
        clone = record["codex_worker"]["clone"]
        return codex_worker_tree.Prepared(path=Path(clone["path"]), branch=clone["branch"], base=clone["base"],
                                          guard=clone["guard"])
    except (KeyError, TypeError):
        return None


def _land_codex_worker(managed_repo: Any, *, runtime_root: Path, job_id: str, record: JobRecord,
                       result: worker.WorkerResult | None, breach: bool | None = None,
                       ) -> tuple[JobRecord, codex_worker_landing.Landing]:
    """H4e D6, D7: land the clone's commits after the ``COMPLETED`` write. The intent block is persisted by the
    lander's ``on_intent`` callback before the fetch. Returns the record (carrying the intent block when one was
    written) and the :class:`~controller.codex_worker_landing.Landing`; nothing here raises for a Git failure, and an
    exception out of the seam is a ``landing_error`` refusal."""
    prepared = _codex_clone_of(record)
    if prepared is None:
        landing = codex_worker_landing.Landing(
            "refused", "landing_error", "", None, "", message="the record holds no usable clone block")
        return record, landing
    current = {"record": record}

    def on_intent(tip: str) -> None:
        held = current["record"]
        block = {**held["codex_worker"], "landing": {
            "outcome": "started", "base": prepared.base, "tip": tip, "branch": prepared.branch}}
        current["record"] = _persist(runtime_root, job_id, {**held, "codex_worker": block, "updated_at": _now()},
                                     event="codex_landing_started", details={"tip": tip})

    if breach is None:
        breach = result is not None and result.subtype == codex_worker.SUBTYPE_BREACH
    try:
        # The implementer route's landing also judges the content of the range (workflow-controller-h4f, D3, D6): the
        # surface and the state fields a checkpoint may change. No other route passes either argument.
        policy = ({"surface": codex_worker_landing.LandingSurface.IMPLEMENTER,
                   "work_item_id": str(record["work_item_id"]),
                   "state_profile": _landing_state_profile(record)} if _is_implementer_record(record) else {})
        landing = CODEX_LANDER(managed_repo, prepared, runtime_root, job_id, worker_breach=breach,
                               on_intent=on_intent, **policy)
    except Exception as exc:  # noqa: BLE001 -- the seam is the caller's; a refusal like the lander's own
        landing = codex_worker_landing.Landing(
            "refused", "landing_error", prepared.base, None, prepared.branch,
            message=f"the landing failed unexpectedly: {type(exc).__name__}: {exc}")
    return current["record"], landing


def _landing_state_profile(record: Mapping) -> codex_worker_landing.StateProfile:
    """The state profile of an implementer record's landing (``workflow-controller-h4g``, D2, D6): the wrap-up role's
    carry record is judged by the self-review profile, every other implementer record by the checkpoint profile. One
    fact decides it: the carry block's role, which the wrap-up role alone has among the implementer routes."""
    block = record.get("codex_carry")
    if isinstance(block, Mapping) and block.get("role") == routing.MILESTONE_IMPLEMENT_SELF_REVIEW:
        return codex_worker_landing.SELF_REVIEW
    return codex_worker_landing.CHECKPOINT


def _is_implementer_record(record: Mapping) -> bool:
    """Whether a Codex worker record is the implementer route's (``workflow-controller-h4f``): the marker
    ``_run_codex_worker`` writes with the ``codex_worker`` block, which no other route's record carries."""
    block = record.get("codex_worker")
    return isinstance(block, Mapping) and block.get("implementer") is True


def _remove_landed_clone(runtime_root: Path, job_id: str, record: Mapping, block: Mapping,
                         clone: str | None) -> dict:
    """The removal of the clone of a ``landed`` or ``nothing`` landing, the uninterrupted ending's and the recovery's
    twin alike (D6b). For the implementer route a clone that holds work no commit carries (a tracked or staged change,
    an untracked file, or a read that cannot be made; :func:`codex_worker_landing.unfinished_work`) is kept: everything
    of the job directory but the tree goes, and the landing block records ``tree_left = {reason: "unfinished_work",
    path, tracked, untracked}`` (counts, never contents). So is one that holds something that ``git status`` does not
    show (a ref at another commit, a tracked path that the index does not watch or describes wrongly, a file that only
    a rule of the worker ignores; :func:`codex_worker_landing.unseen_work`), with the reason ``unseen_work``. A folder that a tool marked as
    its own does not keep the clone; ``tool_folders`` names each that only a rule of the worker ignores. Nothing is
    carried to the managed tree. Every other clone is removed, and a removal that failed is ``tree_left`` with its
    reason. Returns the block."""
    result = dict(block)
    probe = clone or (_standing_clone_path(record, runtime_root) if _is_implementer_record(record) else None)
    if _is_implementer_record(record) and probe is not None:
        found = codex_worker_landing.unfinished_work(probe, runtime_root, job_id)
        if found is not None:
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=True)
            result["clone_kept"] = True
            result["tree_left"] = {"reason": "unfinished_work", **found}
            return result
        found, tools = codex_worker_landing.unseen_work(probe, runtime_root, job_id, block)
        if tools:
            result["tool_folders"] = tools
        if found is not None:
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=True)
            result["clone_kept"] = True
            result["tree_left"] = {"reason": "unseen_work", **found}
            return result
    left = _settle_codex_worker_dir(runtime_root, job_id, keep_tree=False)
    if left is not None:
        result["clone_kept"] = True
        result["tree_left"] = {"reason": left, "path": clone}
    return result


def _delete_landing_ref(managed_repo: Any, runtime_root: Path, job_id: str) -> bool:
    """Delete ``refs/controller/landing/<job id>`` in the managed repository (the one write ``recover`` makes there);
    ``True`` when it is gone or never existed, ``False`` when the delete failed."""
    try:
        runner = codex_worker_tree.scrubbed_runner(
            codex_worker_sandbox.WorkerLayout(runtime_root, job_id).base, no_optional_locks=True)
        gitrepo.landing_delete_ref(Path(managed_repo.root), job_id, runner=runner)
    except (GitOperationError, OSError, subprocess.TimeoutExpired):
        return False
    return True


def _end_landing_ref(recovery: codex_worker_landing.Recovery, *, managed_repo: Any, runtime_root: Path,
                     job_id: str) -> dict:
    """Delete the landing ref when ``recovery`` says so, and return the recovery's ``landing`` block, which names a
    ref that could not be deleted (``ref_left``, ``ref`` and the ``message``)."""
    block = dict(recovery.landing)
    if recovery.delete_ref and not _delete_landing_ref(managed_repo, runtime_root, job_id):
        block.update(codex_worker_landing.ref_left_fields(block.get("message"), job_id))
    return block


def _apply_codex_landing(record: JobRecord, *, managed_repo: Any, runtime_root: Path,
                         ) -> tuple[JobRecord, codex_worker_landing.Recovery]:
    """The applying part of D7's recovery helper: take ``codex_worker_landing.recover``'s decision for a
    ``COMPLETED`` Codex record and carry it out -- delete the landing ref, remove the tree when the decision says its
    commits landed or there were none -- and return the record with the final ``landing`` block set. It persists
    nothing: every caller's own terminal write carries the block, and each window is idempotent when a kill comes
    first. A failed ref delete is ``ref_left`` and a failed tree removal ``tree_left``; neither changes the ending."""
    recovery = codex_worker_landing.recover(managed_repo, record)
    job_id = str(record["job_id"])
    block = _end_landing_ref(recovery, managed_repo=managed_repo, runtime_root=runtime_root, job_id=job_id)
    if recovery.refused and recovery.clone is None:
        # A malformed `clone` block names no usable path; the guide's `rm -rf` needs one, derived from the job id.
        block["clone"] = _codex_clone_path(record, runtime_root)
        recovery = codex_worker_landing.Recovery(recovery.landing, recovery.cause, recovery.refused, recovery.delete_ref,
                                                 recovery.remove_tree, block["clone"], recovery.message)
    if recovery.remove_tree:
        block = _remove_landed_clone(runtime_root, job_id, record, block, recovery.clone)
    else:
        # A kept clone keeps `tree` and the sessions alone (D7), as the live refusal does; the credentials were
        # settled by the caller before this call, so the copy-back has already run.
        _settle_codex_worker_dir(runtime_root, job_id, keep_tree=True)
        if recovery.refused and _standing_clone_path(record, runtime_root) is None:
            # H4e leftovers, D2: the refusal comes from `recover`'s decision, which cannot know that an earlier
            # `resume` removed the tree; a path check is stateless and cannot tell that from the operator's removal.
            # The record says the clone is not on disk instead of that it is kept, and no stale path is left.
            block.update({"clone_kept": False, "clone_removed": True, "clone": None,
                          "message": "; ".join(filter(None, (block.get("message"), _CLONE_NOT_ON_DISK)))})
            recovery = codex_worker_landing.Recovery(block, recovery.cause, recovery.refused, recovery.delete_ref,
                                                     recovery.remove_tree, None, recovery.message)
    codex_block = record.get("codex_worker") if isinstance(record.get("codex_worker"), Mapping) else {}
    return {**record, "codex_worker": {**codex_block, "landing": block}}, recovery


def _landing_refusal_evidence(block: Mapping, clone: str | None) -> dict:
    """The ``reconciliation_evidence`` of a refused landing: the code, the cause, the message and the clone's path
    (the operator removes it with ``rm -rf`` of exactly that path, ``docs/guide/workers.md``)."""
    return {"code": CODEX_LANDING_REFUSED_CODE, "cause": block.get("cause"), "message": block.get("message") or
            f"the landing of the Codex worker's commits was refused ({block.get('cause')})",
            "clone": clone, "landing": dict(block)}


def _carry_progress(block: Mapping, root: Path) -> dict:
    """The stage of a carry and the members its carry out has not written (D8): what an ending that stopped part-way
    names, so the operator knows what the managed repository holds."""
    with contextlib.suppress(Exception):
        return {"stage": block.get("stage"), "not_written": codex_carry.not_written(block, Path(root))}
    return {"stage": block.get("stage"), "not_written": None}


def _prepare_implementer_tree(preparer: Callable[..., codex_worker_tree.Prepared], managed_repo: Any,
                              layout: codex_worker_sandbox.WorkerLayout, base: str, record: Mapping,
                              runtime_root: Path) -> codex_worker_tree.Prepared:
    """D5: the implementer route's clone. The managed common directory is read first, for a claim or an amendment the
    clone's own empty one cannot show (:func:`checkpoint_claims.check`), then the tree is made with the Workflow's
    checkpoint bookkeeping left unrecorded by the guard (D4b); an uncommitted managed tree, which the preparer refuses
    as ``managed_tree_not_clean``, is refused with that cause named and its remedy. Every refusal is a
    :class:`ControllerError`, so the job ends ``WorkerNotStarted`` with no clone left."""
    checkpoint_claims.check(managed_repo, str(record["work_item_id"]),
                            codex_worker_tree.scrubbed_runner(layout.base, no_optional_locks=True))
    try:
        return preparer(managed_repo, layout, base, workflow_metadata=True)
    except codex_worker_tree.CodexTreeError as exc:
        if exc.cause != "managed_tree_not_clean":
            raise
        raise checkpoint_claims.ManagedStateRefused(
            "managed_tree_not_clean", "the managed repository has uncommitted changes, which a clone cannot receive "
            "and a landing could not return", evidence=dict(exc.evidence)) from exc


def _run_codex_worker(
    managed_repo: Any, *, runtime_root: Path, run_id: str | None, job_id: str, record: JobRecord, decision: Decision,
    route: routing.ResolvedRoute, timeout: float | None, launcher: Any,
    worker_not_started: Callable[..., None], ticker: usage.RenewalTicker | None = None,
    base: str | None = None, carry: tuple[codex_carry.CarrySet, dict] | None = None,
) -> tuple[worker.WorkerResult, JobRecord, dict]:
    """The call-and-wait block of a Codex worker (H4c1, D2, D4, D8): the tree and Codex home from their seams, the
    launch with the eight options of D4, ``worker_process`` flushed on spawn and the two stream files filled after
    the run. Returns ``(result, record, spawned)``. A ``ControllerError`` before the spawn is a terminal
    ``WorkerNotStarted``; ``KeyboardInterrupt`` leaves the record ``LAUNCHED``; any other exception (or any once
    ``worker_process`` is flushed) ends the record ``FAILED`` naming it. Every case re-raises. ``carry`` is a routed
    apply role's ``(CarrySet, block)`` (workflow-controller-h4e3, D8): the carry in (D5) then makes the clone in place
    of the preparer, and the block rides in every write from the clone's on."""
    spawned: dict[str, Any] = {}

    def persist_carry(block: dict) -> None:
        nonlocal record
        record = _persist(runtime_root, job_id, {**record, "codex_carry": dict(block), "updated_at": _now()},
                          event=f"codex_carry_{block.get('stage')}")

    def on_spawn(pid: int, pgid: int) -> None:
        nonlocal record
        spawned["worker_process"] = worker.capture_worker_process(pid)
        record = _persist(runtime_root, job_id, {**record, "worker_process": spawned["worker_process"].to_dict(),
                                                 "updated_at": _now()},
                          event="worker_spawned", details={"pid": pid, "pgid": pgid})
        spawned["flushed"] = True
        spawned["spawned_at"] = record["updated_at"]
        if ticker is not None:
            ticker.start()

    try:
        operator_home = CODEX_HOME_RESOLVER()
        # H4g, D6: the marker is written for every record of an implementer route, carried or not (the landing's
        # surface, item id and state profile and the clone retention are keyed on it); only an uncarried clone is made
        # by the implementer preparer and judged with the checkpoint bookkeeping root unrecorded.
        implementer = _is_codex_implement_route(route)
        uncarried = implementer and carry is None
        record = _persist(runtime_root, job_id, {
            **record, "codex_worker": {
                "operator_home": str(operator_home),
                "captured_digest": review._sha256_file(Path(operator_home) / review.CODEX.credential_file),
                "lock_inherited": False,
                # The implementer route's marker (workflow-controller-h4f, D6b): the recoveries read it from the record.
                **({"implementer": True} if implementer else {})},
            "updated_at": _now()}, event="codex_worker_prepared")
        layout = codex_worker_sandbox.WorkerLayout(runtime_root, job_id)
        if carry is not None:
            prepared = codex_carry.carry_in(managed_repo, layout, carry[0], carry[1], persist=persist_carry)
        else:
            preparer = CODEX_WORKTREE_PREPARER
            if preparer is None:
                raise WorkerLaunchError(
                    "no worktree is prepared for a Codex worker: how the tree is made and how its commits return to "
                    "the managed repository is not decided yet",
                    evidence={"job_id": job_id, "harness": route.harness})
            if uncarried:
                prepared = _prepare_implementer_tree(preparer, managed_repo, layout, base, record, runtime_root)
            else:
                prepared = preparer(managed_repo, layout, base)
        record = _persist(runtime_root, job_id, {
            **record, "codex_worker": {**record["codex_worker"], "clone": prepared.to_dict()},
            "updated_at": _now()}, event="codex_worker_clone")
        cwd = Path(prepared.path)
        options = codex_worker_job.launch_options(
            runtime_root=runtime_root, job_id=job_id, operator_home=operator_home, cwd=cwd, timeout=timeout,
            on_spawn=on_spawn, route=route, workflow_metadata=uncarried)
        result = launcher.launch(worker_task(decision.action), **options)
        stdout_text, stderr_text = codex_worker_job.stream_texts(result)
        runtime.fill_log_file(runtime_root, f"jobs/{job_id}/worker.stdout", stdout_text.encode("utf-8"))
        runtime.fill_log_file(runtime_root, f"jobs/{job_id}/worker.stderr", stderr_text.encode("utf-8"))
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        if "worker_process" not in spawned:
            # The worker never ran (H4e, D7): nothing of it is worth keeping, and no record names the clone. A
            # removal that failed leaves a tree the ending names (H4e leftovers, D1 site 7), whatever `left` says:
            # `_settle_codex_worker_dir` returns `None` when its scandir fails even if the tree stands.
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=False)
        else:
            # It ran: the clone may hold commits, so `tree` alone is kept (credentials first, so the copy-back
            # runs) and the record names it.
            _settle_codex_credentials(record, runtime_root)
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=True)
        if isinstance(exc, ControllerError) and "worker_process" not in spawned:
            worker_not_started(exc, (_with_kept_clone({}, record, runtime_root) or {}).get("clone"))
        else:
            with contextlib.suppress(Exception):
                evidence = {"code": type(exc).__name__, "message": str(exc)}
                if "worker_process" in spawned:
                    if (clone := _codex_clone_path(record, runtime_root)) is not None:
                        evidence["clone"] = clone
                    if carry is not None:
                        evidence["codex_carry"] = _carry_progress(carry[1], managed_repo.root)
                else:
                    evidence = _with_kept_clone(evidence, record, runtime_root) or evidence
                failed = _persist(runtime_root, job_id, {
                    **record,
                    "status": STATUS_FAILED,
                    "transition_verified": False,
                    "reconciliation_evidence": evidence,
                    "updated_at": _now(),
                }, event=_final_event(STATUS_FAILED), details={"error": type(exc).__name__})
                _run_job_ended(run_id, job_id, STATUS_FAILED, failed)
        raise
    finally:
        if ticker is not None:
            ticker.stop()
    return result, record, spawned


#: ``reconciliation_evidence.code`` of a routed apply whose carry (or landing) was refused after the worker ran (D8):
#: the cause of the carry (``codex_carry.CAUSES``) is the evidence's ``cause``, the clone is kept and named.
CODEX_CARRY_REFUSED_CODE = "CodexCarryRefused"


class _CarryLandingRefused(Exception):
    """A routed implementation apply's landing was refused (or recovered as refused): ``block`` is the final
    ``landing`` block. Nothing is carried out and the clone is kept (D8)."""

    def __init__(self, block: Mapping) -> None:
        super().__init__(str(block.get("cause")))
        self.block = dict(block)


def _is_codex_apply_route(route: routing.ResolvedRoute) -> bool:
    """Whether ``route`` is a carried role routed to Codex (workflow-controller-h4e3, D8; the wrap-up role added by
    ``workflow-controller-h4g``, D6): the two apply roles and every other role with a row in
    :data:`codex_carry.ROLES`, keyed on the route's role and harness. ``routing.LOCAL_APPLY_ROLES`` is unchanged: adding
    the wrap-up role to it would make ``routing.ADAPTER_ROLE`` answer ``local-applier`` for it. Such a route takes the
    apply branch (:func:`_run_codex_apply`), before the Codex worker's."""
    return ((route.role in routing.LOCAL_APPLY_ROLES or route.role in codex_carry.ROLES)
            and adapters.get(route.harness).name == adapters.CODEX.name)


#: ``reconciliation_evidence.code`` of a routed apply that stopped after its carry out (D8): the Controller's own gate,
#: defined here and not a member of ``codex_carry.CAUSES`` (it is no refusal).
CARRY_BUNDLE_GATE_CODE = "carry_bundle_regeneration_pending"

#: The reconcile reason a plan role's stale bundle ends with, and the Workflow's status behind it (D8).
_PLAN_NOT_BOUND_CODE = "plan_review_not_bound"
_BUNDLE_UNVERIFIED = "BUNDLE_UNVERIFIED"


def _manifest_plan_revision(root: Path, work_item_id: str) -> int | None:
    """The ``plan_revision:`` line of the managed ``current/MANIFEST.md``, read as data through the carry's bounded
    reader (D8, condition 3); ``None`` for a missing, unreadable or non-regular manifest or a line that is not an
    integer."""
    try:
        rel = f"{codex_carry.ITEM_ROOT}/{work_item_id}/current/MANIFEST.md"
        text = codex_carry.read_member(root, rel, check_name=False)[0].decode("utf-8", "replace")
    except (FileNotFoundError, ControllerError, OSError, ValueError):
        return None
    for line in text.splitlines():
        if line.startswith("plan_revision:"):
            value = line.partition(":")[2].strip()
            return int(value) if value.isdigit() else None
    return None


def _carried_out_entry(root: Path, work_item_id: str) -> Mapping | None:
    """This item's entry of the managed state file, as the carry out left it, read through the carry's bounded
    reader; ``None`` when it cannot be read."""
    try:
        document = json.loads(codex_carry.read_member(root, codex_carry.STATE_PATH, check_name=False)[0])
        entry = document["work_items"][work_item_id]
    except (FileNotFoundError, ControllerError, OSError, ValueError, KeyError, TypeError):
        return None
    return entry if isinstance(entry, Mapping) else None


def _is_expected_stale_bundle(fields: Mapping, record: Mapping, root: Path) -> bool:
    """D8's narrow check: whether a plan role's ``reconcile_invalid`` ending is exactly the expected stale-bundle
    result, never by the class alone. All four hold: (1) the role is the plan role and its carry is ``done`` after a
    carry out that wrote every member; (2) ``invalid_reasons`` holds exactly one entry, ``plan_review_not_bound``, whose
    text is exactly ``<observed phase> with plan_review_publication_status BUNDLE_UNVERIFIED``; (3) the managed
    ``current/MANIFEST.md``'s ``plan_revision`` is an integer lower than the carried-out entry's; (4) no
    ``REJECTED`` marker exists (``lstat`` only) and the entry's ``plan_review_binding`` is ``BOUND`` at the entry's own
    ``plan_revision``. Reads files only: no script of the managed repository runs."""
    block = record.get("codex_carry")
    if not isinstance(block, Mapping) or block.get("role") != routing.APPLY_PLAN_REVIEW or block.get("stage") != "done":
        return False
    if codex_carry.not_written(block, root):
        return False
    found = fields.get("reconciliation_evidence")
    reasons = found.get("invalid_reasons") if isinstance(found, Mapping) else None
    if not (isinstance(found, Mapping) and found.get("reason") == RECONCILE_INVALID_REASON
            and isinstance(reasons, list) and len(reasons) == 1 and isinstance(reasons[0], Mapping)
            and reasons[0].get("code") == _PLAN_NOT_BOUND_CODE):
        return False
    observed = fields.get("observed_phase_after")
    if reasons[0].get("text") != f"{observed} with plan_review_publication_status {_BUNDLE_UNVERIFIED}":
        return False
    work_item_id = str(record["work_item_id"])
    entry = _carried_out_entry(root, work_item_id)
    revision = None if entry is None else entry.get("plan_revision")
    manifest = _manifest_plan_revision(root, work_item_id)
    if type(revision) is not int or manifest is None or manifest >= revision:
        return False
    marker = root / codex_carry.ITEM_ROOT / work_item_id / "REJECTED"
    try:
        os.lstat(marker)
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    binding = entry.get("plan_review_binding")
    bound = binding.get("bound") if isinstance(binding, Mapping) else None
    return (isinstance(binding, Mapping) and binding.get("status") == "BOUND" and isinstance(bound, Mapping)
            and bound.get("plan_revision") == revision)


#: CX1 (D7): the ``regeneration`` cause whose gate text names the extra exposure of a landing that edited the surface.
_LANDING_TOUCHED_CAUSE = "surface_landing_touched"
_LANDING_TOUCHED_EXPOSURE = (
    ". The generator is not the only thing that runs the landed `scripts/`: `explain` and every later Controller "
    "step also run the Workflow's queries over them, checked only against the committed "
    "`.workflow-manager/installation.json`, which the landing can edit together with a script. Restore or verify "
    "`scripts/` and `.workflow-manager/` before running any Controller step, `explain` included")


def _carry_gate_text(role: str, work_item_id: str, base_commit: str | None, resume: str, *,
                     carry_base: str | None, landed_head: str | None,
                     regeneration: Mapping | None = None) -> str:
    """The message of the Controller's regeneration gate (D8, D6 of workflow-controller-h4e3b): the steps to run in the
    managed repository, in order, led by the cause the guarded generator run refused or failed with. The implementation
    role names the landed range to read first, because the generator executes ``scripts/`` and any module the landing
    added to its import path."""
    base = base_commit or "<the item's base_commit>"
    if role == routing.APPLY_PLAN_REVIEW:
        steps = [f"run `scripts/prepare-ai-review.sh {base} plan {work_item_id}`", f"take the next step: `{resume}`"]
        lead = "the carried-out plan, registry and review inputs are in the managed repository"
    else:
        stage = _REGENERATION_STAGE[role]
        steps = [f"read the landed range first: `git log -p {carry_base}..{landed_head}`, because the generator "
                 "executes `scripts/` and any module the landing added to its import path",
                 f"run `scripts/prepare-ai-review.sh {base} {stage} {work_item_id}`", f"take the next step: `{resume}`"]
        lead = "the worker's commits landed and its review inputs are carried out"
    if regeneration is not None:
        lead += (f", but the Controller did not regenerate the bundle ({regeneration.get('cause')}: "
                 f"{regeneration.get('detail')})")
    else:
        lead += ", but the Controller regenerated no bundle"
    numbered = "; ".join(f"({index}) {step}" for index, step in enumerate(steps, 1))
    text = f"{lead}. In the managed repository, in order: {numbered}"
    if regeneration is not None and regeneration.get("cause") == _LANDING_TOUCHED_CAUSE:
        text += _LANDING_TOUCHED_EXPOSURE
    return text


def _stored_decision(record: Mapping) -> Decision | None:
    """A :class:`Decision` standing for the record's stored protocol decision (D9: ``resume`` has no live decision),
    carrying only what a gate over it reads -- the document and the observed phase; ``None`` without a document."""
    block = record.get("protocol")
    document = block.get("decision") if isinstance(block, Mapping) else None
    if not isinstance(document, Mapping):
        return None
    info = protocol_decision.ProtocolInfo(
        document=document, row="", disposition="", action_id=None, arguments={}, state_identity=None, phase=None,
        route=None, alternatives=(), release=None, protocol_version=None, script_digests=None)
    return Decision(observed_phase=str((record.get("pre_state") or {}).get("phase")), evidence=(), action=None,
                    automatic=False, gate=None, declined=False, reason="", protocol=info)


def _carry_gate_fields(fields: Mapping, record: Mapping, *, managed_repo: Any, decision: Decision | None,
                       regeneration: Mapping | None = None) -> dict | None:
    """``fields`` ended at the Controller's regeneration gate (D8): ``GATE_BLOCKED`` with the gate pending at the phase
    the resolution observed, the Workflow's reconcile answer kept in the record's ``protocol`` block and the cause in
    ``reconciliation_evidence.code``. ``None`` when no gate can be made over ``decision`` (the caller then ends the job
    ``FAILED``)."""
    if decision is None:
        decision = _stored_decision(record)
    if decision is None or decision.protocol is None:
        return None
    root = Path(managed_repo.root)
    work_item_id = str(record["work_item_id"])
    block = record["codex_carry"]
    observed = fields.get("observed_phase_after")
    try:
        snapshot = target_state.read(managed_repo)
        work_item = target_state.select_work_item(snapshot, work_item_id=work_item_id)
        landed = _current_head(root) if _carries_landed_commits(block["role"]) else None
        text = _carry_gate_text(block["role"], work_item_id, work_item.base_commit,
                                explain_gate_command(root, work_item_id),
                                carry_base=block.get("base_commit"), landed_head=landed,
                                regeneration=regeneration)
        at_phase = Decision(observed_phase=observed if isinstance(observed, str) else decision.observed_phase,
                            evidence=(), action=None, automatic=False, gate=None, declined=False, reason="",
                            protocol=decision.protocol)
        gate = protocol_decision.gate_for(managed_repo, work_item, at_phase, CARRY_BUNDLE_GATE_CODE, text)
    except ControllerError:
        return None
    reconcile = (fields.get("protocol") or {}).get("reconcile") or {}
    ended = {key: value for key, value in fields.items() if key != "reconciliation_evidence"}
    ended.update(status=STATUS_GATE_BLOCKED, transition_verified=False, human_gate_pending=_human_gate_dict(gate.gate),
                 reconciliation_evidence={"code": CARRY_BUNDLE_GATE_CODE, "reconcile_class": reconcile.get("class"),
                                          "carry_base": block.get("base_commit"), "landed_head": landed,
                                          **({"regeneration": dict(regeneration)} if regeneration else {})})
    if (gate_block := _protocol_gate_block(gate)) is not None:
        ended["protocol_gate"] = gate_block
    return ended


#: The stage argument the generator is run with for each routed apply role (D4): the two invocations the gate names.
_REGENERATION_STAGE: Mapping[str, str] = {routing.APPLY_PLAN_REVIEW: "plan",
                                          routing.APPLY_IMPLEMENTATION_REVIEW: "post-fix",
                                          routing.MILESTONE_IMPLEMENT_SELF_REVIEW: "implementation"}


def _carries_landed_commits(role: str) -> bool:
    """Whether a carried role's worker lands commits (H4g, D6): the one fact every landing-keyed site reads, the carry
    block's stage, so a third role adds a row to :data:`codex_carry.ROLES` and not a name at each site."""
    return codex_carry.ROLES.get(role) == "implementation"


def _guarded_regeneration(fields: Mapping, record: Mapping, *, managed_repo: Any, runtime_root: Path,
                          worker_outcome: str | None, decision: Decision | None) -> dict:
    """D6 and D7 of workflow-controller-h4e3b: the ending of a carried-out apply whose first reconcile asks for a
    regenerated bundle. The guarded generator run (:func:`generator_run.run`) is run first; a run that exits ``0`` and
    passes its second check is followed by a second :func:`_protocol_resolution` and the check of the job's branch,
    whose answer is the ending. Every refusal or failure ends at the Controller's regeneration gate, which names the
    cause, or ``FAILED`` with that cause when no gate can be made; the transition is not verified then. The record's
    ``regeneration`` block is written at each stage (``checked``, ``started``, ``finished``) so ``resume`` finds a
    run that was cut off and runs the guard and the generator again from the start."""
    root, block = Path(managed_repo.root), record["codex_carry"]
    job_id, work_item_id = str(record["job_id"]), str(record["work_item_id"])
    stage = _REGENERATION_STAGE[block["role"]]
    implementation = _carries_landed_commits(block["role"])
    held: dict = dict(record)

    def refused(cause: str, detail: str, **extra: Any) -> dict:
        regeneration = {"cause": cause, "detail": detail}
        ended = _carry_gate_fields(fields, held, managed_repo=managed_repo, decision=decision,
                                   regeneration=regeneration)
        if ended is None:  # no gate can be made: the bundle is still not the landed state's, so the job has failed
            observed = fields.get("observed_phase_after")
            ended = {**fields, "status": STATUS_FAILED, "transition_verified": False,
                     "reconciliation_evidence": _protocol_failure_evidence(
                         cause, observed_phase=observed, worker_outcome=worker_outcome, detail=detail)}
        return {**ended, "regeneration": {"stage": "refused", "argument": stage, **regeneration, **extra},
                "event_seq": held.get("event_seq")}

    try:
        snapshot = target_state.read(managed_repo)
        base_commit = target_state.select_work_item(snapshot, work_item_id=work_item_id).base_commit
    except ControllerError as exc:
        return refused("generator_failed", f"the item's base commit cannot be read ({exc.message})")
    if not base_commit:
        return refused("generator_failed", "the item records no base commit to run the generator against")

    # I2 of the h4e3b review: a tag of this run's own, recorded with the stage that precedes the spawn, so a generator
    # that outlives a killed Controller is found by `resume` (a job id alone is not unique across concurrent runs).
    run_tag = f"{job_id}-regeneration-{secrets.token_hex(8)}"

    def progress(reached: str) -> None:
        nonlocal held
        held = _persist(runtime_root, job_id, {**held, "regeneration": {"stage": reached, "argument": stage,
                                                                        "ownership_tag": run_tag},
                                               "updated_at": _now()}, event=f"regeneration_{reached}")

    try:
        ran = generator_run.run(
            root, stage=stage, base_commit=base_commit, work_item_id=work_item_id,
            carry_base=block.get("base_commit") if implementation else None,
            landed_head=_current_head(root) if implementation else None, progress=progress,
            ownership_tag=run_tag)
    except generator_run.GeneratorRefused as exc:
        evidence_extra = {key: exc.evidence[key] for key in ("returncode", "stdout_tail", "stderr_tail")
                          if key in exc.evidence}
        return refused(exc.cause, exc.detail, **evidence_extra)
    finished = {"stage": "finished", "argument": stage, "ownership_tag": run_tag, "returncode": ran.returncode,
                "stdout_tail": ran.stdout_tail, "stderr_tail": ran.stderr_tail}
    held = _persist(runtime_root, job_id, {**held, "regeneration": finished, "updated_at": _now()},
                    event="regeneration_finished")
    second = _protocol_resolution(held, managed_repo=managed_repo, runtime_root=runtime_root,
                                  worker_outcome=worker_outcome)
    if second["status"] == STATUS_FINISHED:
        violation = _branch_invariant_violation(root, runtime_root, held)
        if violation is not None:
            second = {**second, "status": STATUS_FAILED, "transition_verified": False,
                      "reconciliation_evidence": violation}
    return {**second, "regeneration": finished, "event_seq": held.get("event_seq")}


def _landing_gate_before_queries(record: Mapping, *, managed_repo: Any, decision: Decision | None) -> dict | None:
    """D8 and R4 of workflow-controller-h4e3b: an implementation-role landing that changed the execution surface ends at
    the regeneration gate (``surface_landing_touched``) *before* any Workflow query of the job runs. The Controller's
    queries check ``scripts/`` against ``.workflow-manager/installation.json``, which is a committed file the landing
    may have edited together with a script, so the first post-landing query would otherwise run the landed code. Only a
    carry at ``done`` has landed; ``None`` when the landing is clean, the role is the plan role or nothing landed."""
    block = record.get("codex_carry") or {}
    if block.get("stage") != "done" or not _carries_landed_commits(str(block.get("role"))):
        return None
    root = Path(managed_repo.root)
    try:
        generator_run.check_landing(root, str(block.get("base_commit")), _current_head(root))
    except generator_run.GeneratorRefused as exc:
        stored = (record.get("protocol") or {})
        base = {"status": STATUS_FAILED, "transition_verified": False,
                "observed_phase_after": str((record.get("pre_state") or {}).get("phase")),
                "protocol": {**stored, "reconcile": None}}
        regeneration = {"cause": exc.cause, "detail": exc.detail}
        ended = _carry_gate_fields(base, record, managed_repo=managed_repo, decision=decision,
                                   regeneration=regeneration)
        if ended is None:
            return {**base, "reconciliation_evidence": _protocol_failure_evidence(
                exc.cause, observed_phase=base["observed_phase_after"], worker_outcome=None,
                detail=exc.detail)}
        return {**ended, "regeneration": {"stage": "refused", "argument": _REGENERATION_STAGE[str(block["role"])],
                                 **regeneration},
                "event_seq": record.get("event_seq")}
    return None


#: The ``regeneration`` stages a record holds while a guarded run is in flight (the other, ``refused``, ends the record).
_REGENERATION_IN_FLIGHT = ("checked", "started", "finished")


def _interrupted_publication(fields: Mapping, record: Mapping, root: Path) -> bool:
    """I1 of the h4e3b review: a resumed record whose ``regeneration`` block shows a run in flight and whose first
    reconcile is ``reconcile_invalid``. A kill between the generator's two publications (``current/`` is replaced
    before the archive) leaves a manifest that is missing or already at the carried revision, which the stale-bundle
    check refuses by design; the persisted stage is the evidence the bundle is torn, not stale, so the generator runs
    again under the guard. The second reconcile, after that run, is still the ending.

    CX1 (D4): for the plan role -- the one role whose stale-bundle check reads a carried revision -- only the two
    torn-manifest shapes qualify: a missing ``current/MANIFEST.md``, or one already at the carried-out entry's
    ``plan_revision`` (the same two reads :func:`_is_expected_stale_bundle` makes), and never a ``REJECTED`` bundle.
    Any other ``reconcile_invalid`` reason ends the record without the extra generator run. The two implementation
    roles keep the check unchanged: the implementation stage has no carried plan revision to compare."""
    block = record.get("regeneration")
    found = fields.get("reconciliation_evidence")
    if not (isinstance(block, Mapping) and block.get("stage") in _REGENERATION_IN_FLIGHT
            and isinstance(found, Mapping) and found.get("reason") == RECONCILE_INVALID_REASON):
        return False
    carry = record.get("codex_carry")
    if not (isinstance(carry, Mapping) and carry.get("role") == routing.APPLY_PLAN_REVIEW):
        return True
    work_item_id = str(record["work_item_id"])
    try:
        os.lstat(root / codex_carry.ITEM_ROOT / work_item_id / "REJECTED")
        return False
    except FileNotFoundError:
        pass
    except OSError:
        return False
    manifest = _manifest_plan_revision(root, work_item_id)
    if manifest is None:
        try:
            os.lstat(root / codex_carry.ITEM_ROOT / work_item_id / "current" / "MANIFEST.md")
        except FileNotFoundError:
            return True  # the manifest is missing: the torn shape
        except OSError:
            return False
        return False  # present but unreadable or without an integer revision: not a torn publication
    entry = _carried_out_entry(root, work_item_id)
    revision = None if entry is None else entry.get("plan_revision")
    return type(revision) is int and manifest == revision


#: The phase a wrap-up role's generation record writes, by governing version: the Workflow's
#: ``bundle_generation_target_phase("implementation", version)``, which the Controller never imports (it reads only).
_SELF_REVIEW_TARGET_PHASE: Mapping[str, str] = {"2.2": "AWAITING_LOCAL_IMPLEMENTATION_REVIEW"}
_SELF_REVIEW_DEFAULT_TARGET_PHASE = "AWAITING_EXTERNAL_IMPLEMENTATION_REVIEW"


def _first_parent_commits(root: Path, spec: str, *extra: str) -> list[str] | None:
    """The first-parent commits of ``spec``, newest first; ``None`` when Git cannot say. ``extra`` are options;
    ``spec``, which may come from a record, is never one."""
    result = evidence._run_git(root, ["log", "--first-parent", "--format=%H", *extra, "--end-of-options", spec, "--"])
    return result.stdout.split() if result.returncode == 0 else None


def _generation_record_at(root: Path, work_item_id: str, rev: str) -> str | None:
    """The newest first-parent commit at or before ``rev`` that carries ``work_item_id``'s generation-record trailer
    (the item's current record, as the supersession chain's tip is the newest), read with plain Git. The text is
    searched as it is written, whatever ``grep.patternType`` says."""
    commits = _first_parent_commits(root, rev, "--fixed-strings", "--grep",
                                    f"Workflow-Bundle-Generation-Record: {work_item_id}/")
    for commit in commits or []:
        if evidence.bundle_generation_record_role(evidence.commit_trailers(root, commit), work_item_id) is not None:
            return commit
    return None


#: The fields a generation-record commit may change in the item's own entry, by role: the mirror of the Workflow's
#: ``ORDINARY_BUNDLE_GENERATION_RECORD_FIELDS`` / ``RECOVERED_BUNDLE_GENERATION_RECORD_FIELDS`` (the recovered role
#: never moves ``reviewed_implementation_head`` or ``implementation_revision``).
_RECORD_RESIDUE_FIELDS = frozenset({"phase", "state_revision", "last_transition", "implementation_review_stages",
                                    "gate_evidence", "reopenings", "optional_findings", "review_round_counts"})
_ORDINARY_RECORD_FIELDS = _RECORD_RESIDUE_FIELDS | {"reviewed_implementation_head", "implementation_revision"}
_RECOVERED_RECORD_FIELDS = _RECORD_RESIDUE_FIELDS
#: The mirror of ``RECOVERED_BUNDLE_GENERATION_RECORD_LEGAL_SOURCE_PHASES``: the parent phases a recovered record may follow.
_RECOVERED_RECORD_SOURCE_PHASES = frozenset({
    "SELF_REVIEWING_IMPLEMENTATION", "APPLYING_REVIEW_FEEDBACK", "AWAITING_FUNCTIONAL_REVIEW",
    "AWAITING_EXTERNAL_IMPLEMENTATION_REVIEW", "AWAITING_LOCAL_IMPLEMENTATION_REVIEW",
    "AWAITING_MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW"})


def _record_commit_contract_holds(root: Path, commit: str, work_item_id: str, role: str) -> bool:
    """The per-commit contract of ``workflow_state.validate_bundle_generation_record_commit`` that the plain-Git
    hand-over mirrors: the commit changes nothing outside ``work_items[work_item_id]`` (no top-level field, no other
    item), its own field changes are a non-empty subset of the role's fields, an ordinary record changes ``phase``
    itself (a phase already moved by an earlier commit is not an ordinary record), and a recovered record follows one
    of the legal source phases. Anything Git cannot read is a failure."""
    before_state = evidence._committed_state(root, f"{commit}^")
    after_state = evidence._committed_state(root, commit)
    if before_state is None or after_state is None:
        return False

    def differs(left: Mapping, right: Mapping, key: str) -> bool:
        return (key in left) != (key in right) or left.get(key) != right.get(key)

    top = (set(before_state) | set(after_state)) - {"work_items"}
    if any(differs(before_state, after_state, key) for key in top):
        return False
    before_items, after_items = before_state.get("work_items") or {}, after_state.get("work_items") or {}
    others = (set(before_items) | set(after_items)) - {work_item_id}
    if any(differs(before_items, after_items, key) for key in others):
        return False
    before, after = before_items.get(work_item_id), after_items.get(work_item_id)
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    diff = {key for key in set(before) | set(after) if differs(before, after, key)}
    if role == "ordinary":
        return bool(diff) and diff <= _ORDINARY_RECORD_FIELDS and "phase" in diff
    return (bool(diff) and diff <= _RECOVERED_RECORD_FIELDS
            and before.get("phase") in _RECOVERED_RECORD_SOURCE_PHASES)


def _self_review_handover(fields: Mapping, record: Mapping, root: Path) -> bool:
    """H4g, D5: whether a wrap-up role's first ``reconcile`` answer (``FINISHED`` with progress) may be handed to the
    guarded generator: the observed phase is the version's target phase and the landed range holds the item's
    generation record, one of the Workflow's two legal trailer sets (``evidence.bundle_generation_record_role``, the
    mirror of ``workflow_state._bundle_generation_record_role``) on a commit that touches only the state file and moves
    the item to that target phase. The *ordinary* role must advance ``implementation_revision`` over the carry base;
    the *recovered* role (a plan-only re-approval, ``same_content``) must leave it unchanged and name, in
    ``Workflow-Supersedes``, the item's current record at the carry base. The record is never compared with the landed
    head. Any other answer is the resolution's own ending: a partial self-review is not a regeneration."""
    block = record.get("codex_carry") or {}
    base, work_item_id = block.get("base_commit"), str(record["work_item_id"])
    head = _current_head(root)
    if not base or head is None:
        return False
    after_tip = evidence.committed_work_item(root, work_item_id, head)
    if after_tip is None:
        return False
    target = _SELF_REVIEW_TARGET_PHASE.get(str(after_tip.get("governing_workflow_version")),
                                           _SELF_REVIEW_DEFAULT_TARGET_PHASE)
    if fields.get("observed_phase_after") != target:
        return False
    landed = _first_parent_commits(root, f"{base}..{head}")
    if not landed:
        return False
    at_base = _generation_record_at(root, work_item_id, str(base))
    for commit in landed:
        trailers = evidence.commit_trailers(root, commit)
        role = evidence.bundle_generation_record_role(trailers, work_item_id)
        if role is None:
            continue
        touched = evidence._run_git(root, ["show", "--no-renames", "--name-only", "--format=", commit])
        if touched.returncode != 0 or touched.stdout.split() != [evidence._STATE_REL_PATH]:
            continue
        before = evidence.committed_work_item(root, work_item_id, f"{commit}^")
        after = evidence.committed_work_item(root, work_item_id, commit)
        if before is None or after is None or after.get("phase") != target:
            continue
        if not _record_commit_contract_holds(root, commit, work_item_id, role):
            continue
        revision_before, revision_after = before.get("implementation_revision"), after.get("implementation_revision")
        if role == "ordinary":
            if type(revision_after) is int and revision_after > (revision_before if type(revision_before) is int else 0):
                return True
            continue
        named = (trailers or {}).get("Workflow-Supersedes", "")
        resolved = evidence._run_git(root, ["rev-parse", "--verify", "--quiet", f"{named}^{{commit}}"])
        if (at_base is not None and revision_after == revision_before and resolved.returncode == 0
                and resolved.stdout.strip() == at_base):
            return True
    return False


def _carry_resolution(record: Mapping, *, managed_repo: Any, runtime_root: Path, worker_outcome: str | None,
                      decision: Decision | None = None) -> dict:
    """The record fields a routed apply's ending writes (D8): the Workflow's own ``reconcile`` through
    :func:`_protocol_resolution`, unchanged, then the two carried-out rows -- a resolution that answers ``FINISHED``,
    and a plan role's ``invalid`` answer that is exactly the expected stale-bundle result
    (:func:`_is_expected_stale_bundle`) -- are handed to :func:`_guarded_regeneration`: the generator runs under the
    guard and a second reconcile is the ending, or the Controller's regeneration gate names the cause. Every other
    answer is the resolution's own ending."""
    refused = _landing_gate_before_queries(record, managed_repo=managed_repo, decision=decision)
    if refused is not None:
        return refused
    fields = _protocol_resolution(record, managed_repo=managed_repo, runtime_root=runtime_root,
                                  worker_outcome=worker_outcome)
    if (record.get("codex_carry") or {}).get("stage") != "done":
        return fields
    if fields["status"] == STATUS_FINISHED:
        violation = _branch_invariant_violation(managed_repo.root, runtime_root, record)
        if violation is not None:
            return {**fields, "status": STATUS_FAILED, "transition_verified": False,
                    "reconciliation_evidence": violation}
        if fields.get("protocol", {}).get("progress") == "none":
            return fields  # a worker that changed nothing is the existing `no_progress` judgement
        if ((record.get("codex_carry") or {}).get("role") == routing.MILESTONE_IMPLEMENT_SELF_REVIEW
                and not _self_review_handover(fields, record, Path(managed_repo.root))):
            return fields  # a partial self-review (D5, D6) is the resolution's own ending, not a regeneration
        return _guarded_regeneration(fields, record, managed_repo=managed_repo, runtime_root=runtime_root,
                                     worker_outcome=worker_outcome, decision=decision)
    if fields["status"] == STATUS_FAILED and (
            _is_expected_stale_bundle(fields, record, Path(managed_repo.root))
            or _interrupted_publication(fields, record, Path(managed_repo.root))):
        return _guarded_regeneration(fields, record, managed_repo=managed_repo, runtime_root=runtime_root,
                                     worker_outcome=worker_outcome, decision=decision)
    return fields


def _carry_failure_fields(record: Mapping, runtime_root: Path, root: Path, exc: Exception) -> dict:
    """The ``FAILED`` fields of a carry (or landing) refused after the worker ran (D8); the clone is kept."""
    if isinstance(exc, _CarryLandingRefused):
        found = _landing_refusal_evidence(exc.block, _codex_clone_path(record, runtime_root))
        extra: dict = {"codex_worker": {**record["codex_worker"], "landing": exc.block}}
    else:
        progress = _carry_progress(record["codex_carry"], root)
        refused_paths = (exc.evidence or {}).get("paths") or []
        if codex_carry.STATE_PATH in refused_paths and isinstance(progress.get("not_written"), list):
            # D6a (I1-002): refused at the check, the worker's state entry was never carried out.
            progress["not_written"] = sorted({*progress["not_written"], codex_carry.STATE_PATH})
        found = {"code": CODEX_CARRY_REFUSED_CODE, "cause": exc.cause, "message": exc.message,
                 "evidence": dict(exc.evidence), "codex_carry": progress}
        extra = {}
    return {**extra, "status": STATUS_FAILED, "transition_verified": False, "reconciliation_evidence": found}


def _complete_codex_carry(managed_repo: Any, *, runtime_root: Path, job_id: str, record: JobRecord,
                          carry_set: codex_carry.CarrySet, digests: Mapping[str, str]) -> JobRecord:
    """D6 and D7: carry out of a record whose worker ended, from the kept clone, and return the record with its block
    at ``done``. The implementation role's commits land after every check and before the first write, through the
    landing's own decision when the record already holds a landing block (a recovery). Raises
    :class:`~controller.codex_carry.CarryError` or :class:`_CarryLandingRefused`; the clone is not removed here."""
    layout = codex_worker_sandbox.WorkerLayout(runtime_root, job_id)
    holder = {"record": record}
    block = copy.deepcopy(dict(record["codex_carry"]))

    def persist(updated: dict) -> None:
        holder["record"] = _persist(runtime_root, job_id, {**holder["record"], "codex_carry": dict(updated),
                                                           "updated_at": _now()},
                                    event=f"codex_carry_{updated.get('stage')}")

    def land() -> None:
        if carry_set.stage != "implementation":
            return
        current = holder["record"]
        if (current.get("codex_worker") or {}).get("landing") is None:
            held, landing = _land_codex_worker(managed_repo, runtime_root=runtime_root, job_id=job_id, record=current,
                                               result=None, breach=False)
            holder["record"] = held
            if landing.outcome == "refused":
                raise _CarryLandingRefused(landing.to_block(clone_kept=True))
            final, event = landing.to_block(clone_kept=False), (
                "codex_landed" if landing.outcome == "landed" else "codex_nothing_to_land")
        else:
            recovery = codex_worker_landing.recover(managed_repo, current)
            final, event = _end_landing_ref(recovery, managed_repo=managed_repo, runtime_root=runtime_root,
                                            job_id=job_id), "codex_landed"
            if recovery.refused:
                raise _CarryLandingRefused(final)
        holder["record"] = _persist(runtime_root, job_id, {
            **holder["record"], "codex_worker": {**holder["record"]["codex_worker"], "landing": final},
            "updated_at": _now()}, event=event, details={"commits": len(final.get("commits") or [])})

    try:
        codex_carry.recover(managed_repo, layout, carry_set, block, worker_started=True, persist=persist,
                            digests=dict(digests), before_write=land)
    except (codex_carry.CarryError, _CarryLandingRefused) as exc:
        exc.record = holder["record"]  # the record as the stages and the landing left it, for the failure's write
        raise
    return holder["record"]


def _carry_set_of(managed_repo: Any, record: Mapping) -> codex_carry.CarrySet:
    root = Path(managed_repo.root)
    return codex_carry.compute(root, str(record["work_item_id"]), str(record["codex_carry"]["role"]),
                               sources=codex_carry.verified_sources(root))


def _check_self_review_tree(managed_repo: Any, runtime_root: Path, job_id: str, base: str, work_item_id: str) -> None:
    """The wrap-up role's two reads before its clone (``workflow-controller-h4g``, D4, D6), the implementer's
    (:func:`_prepare_implementer_tree`) without the clone: the managed common directory for a claim or an amendment a
    clone could not show (:func:`checkpoint_claims.check`), then the clean-tree check. A dirty managed tree is refused
    as ``managed_tree_not_clean`` with its remedy, so the job ends ``WorkerNotStarted``; any other refusal of the
    managed branch is the tree preparer's own and is raised as it is."""
    layout = codex_worker_sandbox.WorkerLayout(runtime_root, job_id)
    checkpoint_claims.check(managed_repo, work_item_id, codex_worker_tree.scrubbed_runner(layout.base,
                                                                                         no_optional_locks=True))
    try:
        codex_worker_tree.check_managed(managed_repo, layout, base)
    except codex_worker_tree.CodexTreeError as exc:
        if exc.cause != "managed_tree_not_clean":
            raise
        raise checkpoint_claims.ManagedStateRefused(
            "managed_tree_not_clean", "the managed repository has uncommitted changes, which a clone cannot receive "
            "and a landing could not return", evidence=dict(exc.evidence)) from exc


def _run_codex_apply(
    managed_repo: Any, *, runtime_root: Path, run_id: str | None, job_id: str, record: JobRecord, decision: Decision,
    route: routing.ResolvedRoute, timeout: float | None, launcher: Any, worker_not_started: Callable[..., None],
    pre_state: Mapping, worker_streams: Mapping, usage_block: Mapping | None, usage_end: dict | None,
    ticker: usage.RenewalTicker | None,
) -> JobRecord:
    """A routed apply role (workflow-controller-h4e3, D8): the carry around the existing Codex worker launch, inside
    the job's own record, ending at the status D8's table gives and stopping after the landing. It computes D3's set,
    commits a pending feedback entry for the implementation role (D4) and records the carry base and the re-captured
    baseline before the clone is made, carries in (D5), launches as H4d does, carries out (D6, landing first for the
    implementation role) and asks the Workflow's ``reconcile`` through the existing resolution, which runs the
    guarded generator (workflow-controller-h4e3b, D6) before it builds the regeneration gate. It returns the terminal record; an exception after the spawn
    ends the record ``FAILED`` naming it and is re-raised, a ``KeyboardInterrupt`` leaves it ``LAUNCHED`` at its
    stage for ``resume``."""
    root = Path(managed_repo.root)
    work_item_id = str(record["work_item_id"])
    state: dict[str, Any] = {"record": record}

    def refuse(exc: ControllerError) -> JobRecord:
        failed = _persist(runtime_root, job_id, {
            **state["record"], "status": STATUS_FAILED, "transition_verified": False,
            "reconciliation_evidence": {"code": WORKER_NOT_STARTED_CODE, "error": type(exc).__name__,
                                        "message": exc.message, "evidence": exc.evidence},
            "updated_at": _now()}, event="worker_not_started", details={"error": type(exc).__name__})
        _run_job_ended(run_id, job_id, STATUS_FAILED, failed)
        return failed

    if decision.protocol is None:
        return refuse(WorkerLaunchError(
            f"a routed {route.role} needs the Workflow's protocol decision, which this decision does not carry; "
            "nothing was started", evidence={"role": route.role, "harness": route.harness}))
    digests = dict((record.get("protocol") or {}).get("script_sha256") or {})
    try:
        carry_set = codex_carry.compute(root, work_item_id, route.role, sources=codex_carry.verified_sources(root))
        pre_head = str(pre_state["target_head"])
        if route.role == routing.MILESTONE_IMPLEMENT_SELF_REVIEW:
            # H4g, D4, D6: the wrap-up role has no uncommitted working set to commit (every file it needs is
            # committed), so `commit_pending` is not called; the claim and amendment reads and the clean-tree check
            # run here, before `carry_in`, so a dirty tree is `managed_tree_not_clean` and never `carry_foreign_dirt`.
            _check_self_review_tree(managed_repo, runtime_root, job_id, pre_head, work_item_id)
            base = pre_head
        else:
            base = (codex_carry.commit_pending(root, work_item_id, pre_head, digests=digests)
                    if carry_set.stage == "implementation" else pre_head)
    except ControllerError as exc:
        return refuse(exc)
    # D4a: the carry base, the pre-step head and the re-captured "moved nothing" baseline are on record before the
    # clone is made; every later judgement of a carry record reads this `pre_state`.
    block = codex_carry.start_block(carry_set, pre_step_head=pre_head, base_commit=base)
    baseline = {**pre_state, "target_head": base, "tracked_changes": _tracked_changes_baseline(root)}
    state["record"] = _persist(runtime_root, job_id, {
        **state["record"], "pre_state": _durable_pre_state(baseline), "codex_carry": copy.deepcopy(block),
        "updated_at": _now()}, event="codex_carry_preparing", details={"base": base, "pre_step_head": pre_head})

    def failed_after_spawn(exc: Exception) -> None:
        persisted = _read_job_record(runtime_root / "jobs" / f"{job_id}.json")
        held = state["record"]
        if (persisted or held).get("status") in TERMINAL_STATUSES:
            return  # `_run_codex_worker` or this branch already wrote the ending
        with contextlib.suppress(Exception):
            found = {"code": type(exc).__name__, "message": str(exc),
                     "codex_carry": _carry_progress(held.get("codex_carry") or block, root)}
            if (clone := _codex_clone_path(held, runtime_root)) is not None:
                found["clone"] = clone
            ended = _persist(runtime_root, job_id, {
                **held, "status": STATUS_FAILED, "transition_verified": False, "reconciliation_evidence": found,
                "updated_at": _now()}, event=_final_event(STATUS_FAILED), details={"error": type(exc).__name__})
            state["record"] = ended
            _run_job_ended(run_id, job_id, STATUS_FAILED, ended)

    try:
        try:
            result, held, spawned = _run_codex_worker(
                managed_repo, runtime_root=runtime_root, run_id=run_id, job_id=job_id, record=state["record"],
                decision=decision, route=route, timeout=timeout, launcher=launcher,
                worker_not_started=worker_not_started, ticker=ticker, base=base, carry=(carry_set, block))
        except ControllerError:
            # `_run_codex_worker` ended the record itself (`WorkerNotStarted`, or `FAILED` after a spawn) before it
            # re-raised; the ending is that record.
            persisted = _read_job_record(runtime_root / "jobs" / f"{job_id}.json")
            if persisted is not None and persisted.get("status") == STATUS_FAILED:
                return persisted
            raise
        state["record"] = held
        # Step 6: the worker's end is recorded, the block moves to `worker_ran` (D7), and the usage is read.
        if (held.get("worker_state") or {}).get("state") != worker.ENDED:
            held = _with_worker_state(held, worker.ENDED, {})
        codex_carry.mark_worker_ran(block)
        completed_at = _now()
        telemetry_block = _codex_tester_telemetry(held, seconds=result.duration_ms / 1000)
        held = {
            **held, "status": STATUS_COMPLETED,
            "worker": _worker_dict(result, stdout_path=worker_streams["stdout_path"],
                                   stderr_path=worker_streams["stderr_path"]),
            "worker_outcome": result.outcome, "telemetry": telemetry_block,
            **_usage_fields(codex_worker_job.usage_builder(result, route)),
            "worker_streams": {**worker_streams, "format": CODEX_STREAM_FORMAT},
            "codex_carry": copy.deepcopy(block), "updated_at": completed_at}
        if usage_block is not None:
            readings = (result.stream_diagnosis or {}).get("readings") or []
            held["usage"] = _codex_end_block(usage_block, readings)
            if usage_end is not None:
                usage_end.update(first={}, last={reading["window"]: reading for reading in readings})
        state["record"] = held = _persist(
            runtime_root, job_id, held, event="completed",
            details={"outcome": result.outcome, "exit_code": result.returncode,
                     "telemetry": telemetry.completed_summary(telemetry_block)})
        if result.outcome == "SUCCESS":
            try:
                held = state["record"] = _complete_codex_carry(
                    managed_repo, runtime_root=runtime_root, job_id=job_id, record=held, carry_set=carry_set,
                    digests=digests)
            except (codex_carry.CarryError, _CarryLandingRefused) as exc:
                # D8: nothing more is written, the clone is kept and named; the rest of the worker's directory is
                # settled as a refused landing's is.
                held = getattr(exc, "record", held)
                fields = _carry_failure_fields(held, runtime_root, root, exc)
                _settle_codex_worker_dir(runtime_root, job_id, keep_tree=True)
                ended = _name_kept_clone({**held, **fields, "updated_at": _now()}, runtime_root)
                state["record"] = ended = _persist(runtime_root, job_id, ended, event=_final_event(STATUS_FAILED),
                                                   details={"error": getattr(exc, "cause", None)
                                                            or CODEX_LANDING_REFUSED_CODE})
                _run_job_ended(run_id, job_id, STATUS_FAILED, ended)
                return ended
            # The clone is removed before the terminal write (D8); a removal that failed is named.
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=False)
        else:
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=True)
        fields = _carry_resolution(held, managed_repo=managed_repo, runtime_root=runtime_root,
                                   worker_outcome=result.outcome, decision=decision)
        ended = _name_kept_clone({**held, **fields, "updated_at": _now()}, runtime_root)
        state["record"] = ended = _persist(runtime_root, job_id, ended, event=_final_event(ended["status"]), details={
            "observed_phase_after": ended.get("observed_phase_after"),
            "transition_verified": ended.get("transition_verified", False)})
        _run_job_ended(run_id, job_id, ended["status"], ended)
        return ended
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        failed_after_spawn(exc)
        raise


def _carry_worker_ran(record: Mapping) -> bool:
    """Whether a carry record's worker started (D7): its block is past ``carried_in``, or at it with a
    ``worker_process`` recorded."""
    block = record["codex_carry"]
    return block.get("stage") in ("worker_ran", "out", "done") or (
        block.get("stage") == "carried_in" and isinstance(record.get("worker_process"), Mapping))


def _reconcile_codex_carry(record: JobRecord, *, managed_repo: Any, runtime_root: Path) -> JobRecord:
    """The ``resume`` branch of a non-terminal routed apply record (D9, D7): end its process group and every process
    carrying its tag, settle the credentials, then recover by the block's stage -- a carry that never ran anything
    removes its clone and ends as an unstarted worker does; a worker that ended in failure keeps its clone and ends as
    :func:`_protocol_resolution` says; otherwise the carry out runs from the kept clone (the implementation role's
    landing first, after the checks) and the record ends as D8's table says. A group that cannot be judged or ended
    raises before anything is written."""
    _end_review_group(record, managed_repo.root)
    _settle_codex_credentials(record, runtime_root)
    job_id, root = str(record["job_id"]), Path(managed_repo.root)
    outcome = record.get("worker_outcome") if record.get("status") == STATUS_COMPLETED else None
    held: JobRecord = record
    try:
        carry_set = _carry_set_of(managed_repo, record)
        if not _carry_worker_ran(record):
            codex_carry.recover(managed_repo, codex_worker_sandbox.WorkerLayout(runtime_root, job_id), carry_set,
                                copy.deepcopy(dict(record["codex_carry"])), worker_started=False)
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=False)
        elif outcome not in (None, "SUCCESS"):
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=True)
        else:
            held = _complete_codex_carry(managed_repo, runtime_root=runtime_root, job_id=job_id, record=record,
                                         carry_set=carry_set,
                                         digests=dict((record.get("protocol") or {}).get("script_sha256") or {}))
            _settle_codex_worker_dir(runtime_root, job_id, keep_tree=False)
    except (codex_carry.CarryError, _CarryLandingRefused) as exc:
        held = getattr(exc, "record", held)
        now = _now()
        fields = _carry_failure_fields(held, runtime_root, root, exc)
        _settle_codex_worker_dir(runtime_root, job_id, keep_tree=True)  # the clone stays, as at the end of a run
        failed = _name_kept_clone({**held, **fields, "reconciled_at": now, "updated_at": now}, runtime_root)
        return _persist(runtime_root, job_id, failed, event="reconciled", details=_reconciled_details(failed))
    fields = _carry_resolution(held, managed_repo=managed_repo, runtime_root=runtime_root, worker_outcome=outcome)
    now = _now()
    ended = _name_kept_clone({**held, **fields, "reconciled_at": now, "updated_at": now}, runtime_root)
    return _persist(runtime_root, job_id, ended, event="reconciled", details=_reconciled_details(ended))


def _end_carry_without_carry_out(record: JobRecord, *, managed_repo: Any, runtime_root: Path,
                                 ) -> tuple[JobRecord, codex_worker_landing.Recovery | None]:
    """The ending of an ``abandon`` or a drifted release for a routed apply record (D9): nothing is carried out and
    nothing is written into the managed repository but the landing ref's deletion. For an implementation record whose
    landing was begun, the landing's ``recover`` decides first (its block is the record's); the clone is kept when the
    worker ran (it may hold work) and removed otherwise."""
    ran = _carry_worker_ran(record)
    recovery = None
    block = (record.get("codex_worker") or {}).get("landing")
    if ran and _carries_landed_commits(str(record["codex_carry"].get("role"))) and isinstance(block, Mapping):
        recovery = codex_worker_landing.recover(managed_repo, record)
        landing = _end_landing_ref(recovery, managed_repo=managed_repo, runtime_root=runtime_root,
                                   job_id=str(record["job_id"]))
        record = {**record, "codex_worker": {**record["codex_worker"], "landing": landing}}
    _settle_codex_worker_dir(runtime_root, str(record["job_id"]), keep_tree=ran)
    return record, recovery


#: The review stage a routed local review role runs (workflow-controller-h4e2b, D3): the role names it.
CODEX_REVIEW_STAGE: Mapping[str, str] = {routing.REVIEW_PLAN: "plan", routing.REVIEW_IMPLEMENTATION: "implementation"}

#: ``reconciliation_evidence.code`` of a recorded-but-uncommitted Codex review (D3, ``CodexReviewRecordPending``).
CODEX_REVIEW_COMMIT_PENDING_CODE = "recorder_commit_pending"


def _codex_review_verdict_file(runtime_root: Path, job_id: str) -> dict | None:
    """The composed verdict ``run_review`` left at ``reviews/<job id>-verdict.md`` (mode 0600 from here on), named by
    its path and SHA-256 so the operator can record it by hand; ``None`` when the file is not there. The file is the
    one copy: nothing here writes a second."""
    rel = f"reviews/{job_id}-verdict.md"
    path = Path(runtime_root) / rel
    try:
        data = path.read_bytes()
        runtime.restrict_to_owner(runtime_root, rel)
    except (OSError, ControllerError):
        return None
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "mode": "0600"}


def _codex_review_fields(ending: codex_review_role.Ending, record: Mapping, *, managed_repo: Any,
                         runtime_root: Path) -> dict:
    """The record fields one ending of a routed Codex review writes (D3's table, and D4's rows through the same
    function): ``status`` and what goes with it. The Workflow's own ``reconcile`` judges a recorded ending; every
    other ending is judged by the table. No field holds the ``verdict`` text (the one copy is the 0600 file) or a line
    of an armoured block (the credential check ran before any text was kept)."""
    code = ending.code
    evidence = {k: v for k, v in dict(ending.evidence).items() if k != "verdict"}
    observed = _protocol_observed_phase(managed_repo, record)
    block = dict(record["protocol"])

    def judged(worker_outcome: str | None) -> dict:
        fields = _protocol_resolution(record, managed_repo=managed_repo, runtime_root=runtime_root,
                                      worker_outcome=worker_outcome)
        if fields["status"] == STATUS_FINISHED:
            violation = _branch_invariant_violation(managed_repo.root, runtime_root, record)
            if violation is not None:
                return {**fields, "status": STATUS_FAILED, "transition_verified": False,
                        "reconciliation_evidence": violation}
            if code == codex_review_role.RECORD_PENDING:
                return {**fields, "reconciliation_evidence": {
                    "code": CODEX_REVIEW_COMMIT_PENDING_CODE, "cause": ending.cause,
                    "message": evidence.get("message"), "next": evidence.get("next")}}
        return fields

    def failed(extra: Mapping | None = None, *, reason_evidence: dict | None = None) -> dict:
        body = reason_evidence if reason_evidence is not None else {"code": code, "cause": ending.cause, **evidence}
        return {"status": STATUS_FAILED, "transition_verified": False, "observed_phase_after": observed,
                "protocol": {**block, "reconcile": None}, "reconciliation_evidence": {**body, **(extra or {})}}

    if code in (codex_review_role.RECORDED, codex_review_role.RECORD_PENDING):
        return judged(worker.SUCCESS)
    if code == codex_review_role.RECORD_INTERRUPTED:
        return judged(None)
    if code == codex_review_role.NOT_RECORDED:
        return {"status": STATUS_INTERRUPTED, "observed_phase_after": observed,
                "reconciliation_evidence": {"code": code, "cause": ending.cause, **evidence}}
    if code == codex_review_role.WORKER_FAILED:
        if ending.cause == codex_worker.SUBTYPE_BREACH:
            return failed()
        fields = judged(record.get("worker_outcome"))
        if fields["status"] == STATUS_FAILED:
            fields = {**fields, "reconciliation_evidence": {
                **fields["reconciliation_evidence"], "codex_review": {"code": code, "cause": ending.cause}}}
        return fields
    if code == codex_review_role.RELEASE_CHANGED:
        return failed(reason_evidence=_protocol_failure_evidence(
            WORKFLOW_RELEASE_CHANGED_REASON, observed_phase=observed, worker_outcome=record.get("worker_outcome"),
            codex_review={"code": code, "cause": ending.cause, **evidence}))
    if code == codex_review_role.RECORD_REFUSED:
        kept = _codex_review_verdict_file(runtime_root, str(record["job_id"]))
        return failed({"verdict_file": kept} if kept is not None else None)
    # NOT_STARTED, REFUSED, STATE_IDENTITY_CHANGED: nothing was recorded.
    return failed()


def _codex_review_terminal(record: JobRecord, fields: Mapping, *, runtime_root: Path, job_id: str, event: str,
                           recovered: bool = False) -> JobRecord:
    """The terminal write of a routed Codex review."""
    now = _now()
    ended = {**record, **fields, "updated_at": now, **({"reconciled_at": now} if recovered else {})}
    return _persist(runtime_root, job_id, ended, event=event, details={
        "observed_phase_after": ended.get("observed_phase_after"),
        "transition_verified": ended.get("transition_verified", False)})


def _run_codex_review(
    managed_repo: Any, *, runtime_root: Path, run_id: str | None, job_id: str, record: JobRecord, decision: Decision,
    route: routing.ResolvedRoute, timeout: float | None, pre_state: Mapping, worker_streams: Mapping,
    usage_block: Mapping | None, usage_end: dict | None, ticker: usage.RenewalTicker | None,
    brief: str | None,
) -> JobRecord:
    """The call-and-wait block of a routed Codex review (workflow-controller-h4e2b, D3, D4): the read-only
    ``codex_review_role.run_review`` in place of a launch, inside the job's own record. It runs after the currency
    check, takes the route's model and effort, flushes the ``codex_review`` block through ``on_progress`` and
    ``worker_process`` on the spawn, and writes the terminal record as the ending's row says. It returns the terminal
    record. An exception from the run is recovered as a ``resume`` of the block's stage and re-raised; a
    ``KeyboardInterrupt`` leaves the record ``LAUNCHED`` (``run_review`` removed the clone), for ``resume``."""
    stage = CODEX_REVIEW_STAGE[route.role]
    if decision.protocol is None or decision.protocol.state_identity is None:
        failed = _persist(runtime_root, job_id, {
            **record, "status": STATUS_FAILED, "transition_verified": False,
            "reconciliation_evidence": {
                "code": WORKER_NOT_STARTED_CODE, "error": "CodexReviewNeedsProtocolDecision",
                "message": f"a routed {route.role} review needs the Workflow's protocol decision, which this "
                           "decision does not carry; nothing was started",
                "evidence": {"role": route.role, "harness": route.harness}},
            "updated_at": _now()}, event="worker_not_started", details={"error": "CodexReviewNeedsProtocolDecision"})
        _run_job_ended(run_id, job_id, STATUS_FAILED, failed)
        return failed
    state: dict[str, Any] = {"record": record}

    def on_spawn(pid: int, pgid: int) -> None:
        current = state["record"]
        process = worker.capture_worker_process(pid)
        state["record"] = _persist(runtime_root, job_id, {
            **current, "worker_process": process.to_dict(), "updated_at": _now()},
            event="worker_spawned", details={"pid": pid, "pgid": pgid})
        if ticker is not None:
            ticker.start()

    def on_progress(block: dict) -> None:
        current = state["record"]
        state["record"] = _persist(runtime_root, job_id, {**current, "codex_review": dict(block), "updated_at": _now()},
                                   event=f"codex_review_{block.get('stage')}")

    def recovered(exc_record: JobRecord) -> JobRecord:
        block = exc_record.get("codex_review") if isinstance(exc_record.get("codex_review"), Mapping) else {}
        ending = codex_review_role.recover(runtime_root, job_id, {"stage": "preparing", **block}, "resume")
        fields = _codex_review_fields(ending, exc_record, managed_repo=managed_repo, runtime_root=runtime_root)
        return _codex_review_terminal(exc_record, fields, runtime_root=runtime_root, job_id=job_id,
                                      event=_final_event(fields["status"]), recovered=True)

    def finish(ending: codex_review_role.Ending) -> JobRecord:
        record = state["record"]
        result = ending.worker
        if result is not None:
            # The verdict is kept once, at reviews/<job>-verdict.md: neither stream file keeps it (review round 3, I1).
            stdout_text, stderr_text = codex_review_role.without_message_streams(result)
            runtime.fill_log_file(runtime_root, f"jobs/{job_id}/worker.stdout", stdout_text.encode("utf-8"))
            runtime.fill_log_file(runtime_root, f"jobs/{job_id}/worker.stderr", stderr_text.encode("utf-8"))
            completed_at = _now()
            record = {
                **record,
                # The final message of a routed review is the verdict: its one retained copy is the verdict file
                # (and the Workflow's feedback), so the record's excerpt is emptied (review I1).
                "worker": _worker_dict(codex_review_role.without_message(result), stdout_path=worker_streams["stdout_path"],
                                       stderr_path=worker_streams["stderr_path"]),
                "worker_outcome": result.outcome,
                "telemetry": _codex_tester_telemetry(record, seconds=result.duration_ms / 1000),
                **_usage_fields(codex_worker_job.usage_builder(result, route)),
                "worker_streams": {**worker_streams, "format": CODEX_STREAM_FORMAT},
                "updated_at": completed_at,
            }
            if usage_block is not None:
                readings = (result.stream_diagnosis or {}).get("readings") or []
                record["usage"] = _codex_end_block(usage_block, readings)
                if usage_end is not None:
                    usage_end.update(first={}, last={reading["window"]: reading for reading in readings})
        if ending.code == codex_review_role.NOT_STARTED:
            record = {**record, "worker_state": {"state": worker.ENDED, "since": _now()}}
            failed = _persist(runtime_root, job_id, {
                **record, "status": STATUS_FAILED, "transition_verified": False,
                "reconciliation_evidence": {
                    "code": WORKER_NOT_STARTED_CODE, "error": ending.cause, "message": ending.evidence.get("message"),
                    "evidence": {k: v for k, v in dict(ending.evidence).items() if k != "message"}},
                "updated_at": _now()}, event="worker_not_started", details={"error": ending.cause})
            state["record"] = failed
            _run_job_ended(run_id, job_id, STATUS_FAILED, failed)
            return failed
        if (record.get("worker_state") or {}).get("state") != worker.ENDED:
            record = _with_worker_state(record, worker.ENDED, {})
        if result is not None:
            record = state["record"] = _persist(
                runtime_root, job_id, {**record, "status": STATUS_COMPLETED}, event="completed",
                details={"outcome": result.outcome, "exit_code": result.returncode})
        fields = _codex_review_fields(ending, record, managed_repo=managed_repo, runtime_root=runtime_root)
        ended = state["record"] = _codex_review_terminal(record, fields, runtime_root=runtime_root, job_id=job_id,
                                                         event=_final_event(fields["status"]))
        _run_job_ended(run_id, job_id, ended["status"], ended)
        return ended

    try:
        operator_home = CODEX_HOME_RESOLVER()
        ending = codex_review_role.run_review(
            managed_repo, runtime_root=runtime_root, job_id=job_id, operator_home=operator_home, stage=stage,
            work_item_id=str(record["work_item_id"]), base=str(pre_state["target_head"]), model=route.model,
            effort=route.effort, state_identity=decision.protocol.state_identity, timeout=timeout, brief=brief,
            on_progress=on_progress, launch_options={"on_spawn": on_spawn})
        return finish(ending)
    except KeyboardInterrupt:
        raise
    except Exception:
        # The handler of a run that stopped part-way: the block's stage says what `recover` judges (D4). A record
        # already terminal (something raised after the terminal write) is never recovered and written again.
        if state["record"].get("status") not in TERMINAL_STATUSES:
            with contextlib.suppress(Exception):
                ended = recovered(state["record"])
                _run_job_ended(run_id, job_id, ended["status"], ended)
        raise
    finally:
        if ticker is not None:
            ticker.stop()


def _launch_job(
    managed_repo: Any,
    *,
    runtime: Path,
    run_id: str | None,
    job_id: str,
    record: JobRecord,
    decision: Decision,
    route: routing.ResolvedRoute,
    binding: Mapping | None,
    pre_state: dict,
    resolved_work_item_id: str | None,
    governing_workflow_version: str | None,
    permission_mode: str,
    timeout: float | None,
    claude_bin: str | None,
    lifecycle_lock: lock.LifecycleLock,
    supervisor_lock_path: Path,
    launcher: worker_launch.WorkerLauncher,
    drain_detach_seconds: float | None = None,
    usage_end: dict | None = None,
    review_brief: str | None = None,
) -> JobRecord:
    """Steps 4 (from the LAUNCHED flush) to 9 of :func:`execute_step`,
    under the job's supervisor lock. ``usage_end``, when given, receives
    the worker stream's ``first`` and ``last`` usage readings (usage-budget
    CP3) for the caller's accounting."""
    if decision.protocol is not None:
        # No release contract names a protocol job's phases: the Workflow's
        # own `reconcile` judges the outcome (CP5).
        expected_transition = {"from": phase_to_wire(decision.observed_phase), "to_any_of": []}
    else:
        expected_transition = _expected_transition(decision.observed_phase, governing_workflow_version, decision)
    record = {
        **record,
        "expected_transition": expected_transition,
        "status": STATUS_LAUNCHED,
        # Worker-lifecycle-ownership CP3: a new-shape job from the first
        # LAUNCHED write on (plan A, round 1's O1). The tag is the job id,
        # known before `Popen`, so a Controller lost between spawn and
        # `on_spawn` still leaves a record whose tagged processes can be
        # found.
        "ownership_tag": job_id,
        "worker_state": {"state": worker.STARTING, "since": _now()},
    }

    def not_started(reconciliation_evidence: dict, error: str) -> JobRecord:
        failed = _persist(runtime, job_id, {
            **record,
            "status": STATUS_FAILED,
            "transition_verified": False,
            "reconciliation_evidence": reconciliation_evidence,
            "updated_at": _now(),
        }, event="worker_not_started", details={"error": error})
        _run_job_ended(run_id, job_id, STATUS_FAILED, failed)
        return failed

    def worker_not_started(exc: ControllerError, clone: str | None = None) -> None:
        # CP5: a worker that never started is terminal at once -- the
        # Controller knows for certain no worker exists, so the record is
        # FAILED (`WorkerNotStarted`, which the apply relaunch bound never
        # counts) and needs no `resume`. The exit code is today's. A Codex
        # worker's clone that the removal left on disk is named in `clone`
        # (H4e leftovers, D1 site 7); the code stays `WorkerNotStarted`.
        not_started({
            "code": WORKER_NOT_STARTED_CODE, "error": type(exc).__name__,
            "message": exc.message, "evidence": exc.evidence,
            **({"clone": clone} if clone is not None else {}),
        }, type(exc).__name__)

    # CP4 (release-runtime-observability): the worker writes its own
    # stdout/stderr into these files, created before the LAUNCHED flush so
    # the record names them before the worker produces anything.
    try:
        worker_streams = _create_worker_streams(runtime, job_id)
    except (WorkerLaunchError, RuntimeContainmentError) as exc:
        worker_not_started(exc)
        raise
    record = {**record, "worker_streams": worker_streams, "updated_at": _now()}
    record = _persist(runtime, job_id, record, event="launched")

    # Step 5: launch the worker and wait synchronously -- with no limit
    # unless the operator set one (CP5, "Time is not termination"). The
    # task is the selected command, plus its `task_addendum` when the
    # decision carries one (CP4B; recorded above as
    # `selected_action.task_addendum`). The worker inherits the lifecycle
    # lock's descriptor (CP5), and `on_spawn` flushes its process identity
    # into the still-LAUNCHED record -- a second LAUNCHED write, after
    # `Popen` and before the wait -- so a Controller that dies mid-job
    # leaves the group to wait on or end on disk.
    resolved_timeout = DEFAULT_WORKER_TIMEOUT if timeout is None else timeout
    spawned: dict[str, Any] = {}
    # Usage budget (CP3, D6): the reservation is renewed on this module's
    # own timer from the on_spawn flush to the end of the launch, however
    # few state changes the worker publishes.
    usage_block = record.get("usage") if isinstance(record.get("usage"), Mapping) else None
    ticker = (_usage_ticker(runtime, usage_block["token"], _usage_reservation_seconds(record))
              if usage_block is not None and usage_block.get("token") else None)

    def on_spawn(worker_process: worker.WorkerProcess, *, anchor: worker.WorkerProcess | None = None,
                 ownership_tag: str | None = None) -> None:
        nonlocal record
        spawned["worker_process"] = worker_process
        spawned["anchor"] = anchor
        record = {**record, "worker_process": worker_process.to_dict(), "updated_at": _now()}
        # CP3 (worker-lifecycle-ownership): the stdin anchor, which holds
        # the lifecycle lock for the owned lifetime, is recorded in the same
        # flush (I3). The `None` defaults keep a `launch` double that passes
        # the process alone working.
        if anchor is not None:
            record["worker_anchor"] = anchor.to_dict()
        if ownership_tag is not None:
            record["ownership_tag"] = ownership_tag
        # The record write may raise (`launch` then ends the group); the
        # `worker_spawned` append after it never does -- it is best-effort.
        record = _persist(runtime, job_id, record, event="worker_spawned",
                          details={"pid": worker_process.pid, "pgid": worker_process.pgid})
        spawned["flushed"] = True
        spawned["spawned_at"] = record["updated_at"]
        if ticker is not None:
            ticker.start()

    def on_group_drain(pid: int, remaining_pids: list[int]) -> None:
        # CP4 (release-runtime-observability): the worker exited but its
        # process group has not emptied. Authoritative like the on_spawn
        # flush; the list is captured once, at drain start.
        nonlocal record
        record = {
            **record,
            "worker_group_drain": {"direct_child_exited_at": _now(), "remaining_pids": list(remaining_pids)},
            "updated_at": _now(),
        }
        record = _persist(runtime, job_id, record, event="worker_exited",
                          details={"pid": pid, "remaining_pids": list(remaining_pids)})
        spawned["drained"] = True
        _announce_group_drain(pid, remaining_pids)

    def on_state_change(state: str, details: Mapping) -> None:
        # CP4 (worker-lifecycle-ownership, plan D): every supervisor
        # transition -- and every change in what the worker waits on or
        # owns (at most one per scan) -- is flushed into the still-LAUNCHED
        # record, authoritative like the on_spawn flush, then appended as
        # the state's event. The record raising ends every owned process
        # (`launch`'s contract) and propagates.
        nonlocal record
        state_changed = (record.get("worker_state") or {}).get("state") != state
        record = _with_worker_state(record, state, details)
        record = _persist(runtime, job_id, record, event=_worker_state_event(state),
                          details=_worker_state_event_details(record, details, state_changed=state_changed))

    if decision.protocol is not None:
        # Orchestration-protocol-v1 D.2.2: the last step before the spawn --
        # the same currency check as before the PLANNED write, the stored
        # decision being the one checked (I5). A stale answer leaves a
        # terminal FAILED record, no worker, nothing for `resume`.
        try:
            currency = protocol_decision.check_currency(managed_repo, decision)
        except ControllerError as exc:
            worker_not_started(exc)
            raise
        if not currency.current:
            return not_started({
                "code": protocol_decision.DECISION_STALE_AT_LAUNCH, "gate": protocol_decision.DECISION_UNSTABLE,
                "message": f"the decision was no longer the Workflow's answer immediately before the spawn "
                           f"({currency.reason}); no worker was started, and the next run re-decides",
                "evidence": currency.evidence(),
            }, protocol_decision.DECISION_STALE_AT_LAUNCH)

    if _is_codex_apply_route(route):
        # H4e3 (D8): a routed apply role runs the carry around the Codex worker, before the Codex worker's own and
        # the review branch, keyed on the route's role and harness.
        return _run_codex_apply(
            managed_repo, runtime_root=runtime, run_id=run_id, job_id=job_id, record=record, decision=decision,
            route=route, timeout=resolved_timeout, launcher=launcher, worker_not_started=worker_not_started,
            pre_state=pre_state, worker_streams=worker_streams, usage_block=usage_block, usage_end=usage_end,
            ticker=ticker)

    if _is_codex_review_route(route):
        # H4e2b (D1, D3): a routed review runs `run_review` in place of the launch, before the Codex worker's branch,
        # keyed on the route's role and harness, never on the launcher's type alone.
        return _run_codex_review(
            managed_repo, runtime_root=runtime, run_id=run_id, job_id=job_id, record=record, decision=decision,
            route=route, timeout=resolved_timeout, pre_state=pre_state, worker_streams=worker_streams,
            usage_block=usage_block, usage_end=usage_end, ticker=ticker, brief=review_brief)

    codex = _is_codex_launcher(launcher)
    if codex:
        result, record, spawned = _run_codex_worker(
            managed_repo, runtime_root=runtime, run_id=run_id, job_id=job_id, record=record, decision=decision,
            route=route, timeout=resolved_timeout, launcher=launcher, worker_not_started=worker_not_started,
            ticker=ticker, base=pre_state["target_head"])
    else:
        try:
            result = launcher.launch(
                worker_task(decision.action),
                cwd=managed_repo.root,
                permission_mode=permission_mode,
                timeout=resolved_timeout,
                stdout_path=worker_streams["stdout_path"],
                stderr_path=worker_streams["stderr_path"],
                claude_bin=claude_bin,
                pass_fds=(lifecycle_lock.fd,),
                on_spawn=on_spawn,
                on_group_drain=on_group_drain,
                model=route.model,
                effort=route.effort,
                disallowed_tools=_worker_disallowed_tools(route, binding),
                ownership_tag=job_id,
                supervisor_lock_path=supervisor_lock_path,
                on_state_change=on_state_change,
                drain_detach_seconds=drain_detach_seconds,
            )
        except (UserOnlyCommandError, WorkerLaunchError) as exc:
            if "worker_process" not in spawned:
                worker_not_started(exc)
            raise
        except KeyboardInterrupt:
            # CP5: Ctrl-C ends only the Controller. After the worker_process
            # flush the record stays LAUNCHED with it, so `resume` applies the
            # liveness verdict later; the interrupt propagates unchanged.
            if spawned.get("flushed"):
                _announce_orphaned_worker(spawned["worker_process"], managed_repo.root, runtime,
                                          drained=spawned.get("drained", False), anchor=spawned.get("anchor"))
            raise
        finally:
            if ticker is not None:
                ticker.stop()

    if isinstance(result, worker.DrainDetached):
        # CP4 (worker-lifecycle-ownership, plan D): owned processes outlived
        # the worker past the drain bound, and nothing was ended. The record
        # stays LAUNCHED at DRAINING with `drain_detached_at`, and the
        # `worker_drain_detached` event follows it -- both while this
        # Controller still holds the job's supervisor lock, which the
        # raise releases as it unwinds `_supervisor_lock`. The anchor keeps
        # the lifecycle lock, so the job stays held until `resume`.
        _record_drain_detached(runtime, managed_repo.root, job_id, record, result,
                               worker_pid=spawned["worker_process"].pid)

    # Step 6: record the worker result. The streams are already on disk --
    # the worker wrote them itself.
    # CP4 (worker-lifecycle-ownership, plan D): COMPLETED is written only
    # after `launch` returned a result, which it does only at ENDED. A
    # `launch` double that never called `on_state_change` leaves the
    # pre-spawn STARTING, so the state is completed here (I2).
    if (record.get("worker_state") or {}).get("state") != worker.ENDED:
        record = _with_worker_state(record, worker.ENDED, {})
    # Settings-and-telemetry CP3: the session's telemetry, built through the
    # failure boundary before the one completion write, whose other fields
    # never read it (I6).
    completed_at = _now()
    if codex:
        # H4c1 (D6, D7): the telemetry of a run with no stream, the usage derived from the rollouts, and the stream
        # files' format named for what they hold.
        block = _codex_tester_telemetry(record, seconds=result.duration_ms / 1000)
        usage_fields = _usage_fields(codex_worker_job.usage_builder(result, route))
    else:
        block = _telemetry_block(record, worker_streams, completed_at=completed_at,
                                 spawned_at=spawned.get("spawned_at"))
        usage_fields = _worker_usage_fields(worker_streams)
    record = {
        **record,
        "status": STATUS_COMPLETED,
        "worker": _worker_dict(result, stdout_path=worker_streams["stdout_path"],
                               stderr_path=worker_streams["stderr_path"]),
        "worker_outcome": result.outcome,
        "telemetry": block,
        **usage_fields,
        "updated_at": completed_at,
    }
    if codex:
        record["worker_streams"] = {**worker_streams, "format": CODEX_STREAM_FORMAT}
    if usage_block is not None:
        # Usage budget (CP3, D6): the end figures and `accounting:
        # "pending"` ride in the write that reads the stream; every later
        # write spreads the record, so whichever terminal write follows
        # (here or a `resume` reconciler) carries them.
        if codex:
            # H4d (D2): the end figures from the job's own Codex home, first readings empty as the tester's.
            readings = (result.stream_diagnosis or {}).get("readings") or []
            first, last = {}, {reading["window"]: reading for reading in readings}
            record["usage"] = _codex_end_block(usage_block, readings)
        else:
            record["usage"], first, last = _usage_end_block(usage_block, worker_streams["stdout_path"])
        if usage_end is not None:
            usage_end.update(first=first, last=last)
    record = _persist(runtime, job_id, record, event="completed",
                      details={"outcome": result.outcome, "exit_code": result.returncode,
                               "telemetry": telemetry.completed_summary(block)})

    if codex:
        # H4e (D6, D7): the worker's commits return to the managed branch, or the landing is refused and the job
        # ends here, the clone kept. The removal of the tree precedes every terminal write below.
        record, landing = _land_codex_worker(managed_repo, runtime_root=runtime, job_id=job_id, record=record,
                                             result=result)
        clone_path = (record.get("codex_worker") or {}).get("clone", {}).get("path")
        if landing.outcome == "refused":
            _settle_codex_worker_dir(runtime, job_id, keep_tree=True)
            block = landing.to_block(clone_kept=True)
            record = _persist(runtime, job_id, {
                **record,
                "codex_worker": {**record["codex_worker"], "landing": block},
                "status": STATUS_FAILED,
                "transition_verified": False,
                "reconciliation_evidence": _landing_refusal_evidence(block, clone_path),
                "updated_at": _now(),
            }, event=_final_event(STATUS_FAILED), details={"error": CODEX_LANDING_REFUSED_CODE,
                                                           "cause": landing.cause})
            _run_job_ended(run_id, job_id, STATUS_FAILED, record)
            return record
        block = landing.to_block(clone_kept=False)
        record = _persist(runtime, job_id, {
            **record, "codex_worker": {**record["codex_worker"], "landing": block}, "updated_at": _now()},
            event="codex_landed" if landing.outcome == "landed" else "codex_nothing_to_land",
            details={"commits": len(landing.commits)})
        settled = _remove_landed_clone(runtime, job_id, record, block, clone_path)
        if settled != block:
            record = {**record, "codex_worker": {**record["codex_worker"], "landing": settled}}

    if decision.protocol is not None:
        # Orchestration-protocol-v1 E.1: the Workflow's own `reconcile`
        # judges the outcome, after the release identity is re-checked.
        fields = _protocol_resolution(record, managed_repo=managed_repo, runtime_root=runtime,
                                      worker_outcome=result.outcome)
        if fields["status"] == STATUS_FINISHED:
            violation = _branch_invariant_violation(managed_repo.root, runtime, record)
            if violation is not None:
                fields = {**fields, "status": STATUS_FAILED, "transition_verified": False,
                          "reconciliation_evidence": violation}
        record = {**record, **fields, "updated_at": _now()}
        if codex:
            # H4e leftovers, D1 site 6: a clone this ending left (`tree_left`) is named in the terminal write.
            record = _name_kept_clone(record, runtime)
        record = _persist(runtime, job_id, record, event=_final_event(record["status"]), details={
            "observed_phase_after": record["observed_phase_after"],
            "transition_verified": record.get("transition_verified", False),
        })
        _run_job_ended(run_id, job_id, record["status"], record)
        return record

    # Step 7 (CP6B): re-read the target repository's Workflow state fresh
    # -- never the `snapshot`/`work_item` captured before the worker ran
    # (see this module's own docstring, "CP6B's own scope note on step
    # 7's 'fresh managed_repo.inspect'"). `_observe_post_phase` (this
    # module's shared helper, also `resume`'s own CP7 read) is the
    # bootstrap-aware read: a row-7 (`NoWorkItemYet`) job has no
    # `WorkItemView` to re-select by id -- `resolved_work_item_id` is
    # `None` for it -- so its own post-read is a direct key-set comparison
    # against `pre_state["pre_work_item_keys"]`, never a second
    # `select_work_item(work_item_id=None)` call: that call's own "more
    # than one candidate" branch is `AmbiguousWorkItemError` (CP3), which
    # would crash `execute_step` on exactly the two-key case this
    # checkpoint's own declared row-7 cases require to fail *closed*
    # instead (`observed_phase_after=NO_PHASE`, never a member of any
    # row's `to_any_of`, so verification fails with the ordinary
    # `phase_not_in_to_any_of` reason). Row 7's own predicate
    # (`_predicate_row7_new_work_item_created`) performs the identical
    # key-set comparison independently, at verification time -- the two
    # checks are deliberately redundant (defence in depth), not merged.
    observed_phase_after = _observe_post_phase(managed_repo, resolved_work_item_id, pre_state)

    outcome_row = _expected_outcome_for(decision.observed_phase, governing_workflow_version, decision)

    # Step 9: INCOMPLETE takes precedence over step 8's own "otherwise" --
    # a phase that is a legal *effect* of the action but never a
    # *completion* of it. Empty for every one of Generation 1's eighteen rows
    # (see `_INCOMPLETE_EFFECT_PHASES`'s own docstring); checked first so
    # a future generation's row can populate it without this call site
    # changing.
    incomplete_effect_phases = _INCOMPLETE_EFFECT_PHASES.get(
        (decision.observed_phase, governing_workflow_version, decision.action.command.split()[0]),
        frozenset(),
    )

    # Step 8: the verification rule, stated in full and in one form.
    # CP3 (workflow-2-6-integration): verified under the release the record
    # carries, exactly as `resume` would verify it.
    verified, verification_evidence = _verify_transition(
        root=managed_repo.root, work_item_id=resolved_work_item_id, outcome=outcome_row,
        pre_state=pre_state, observed_phase_after=observed_phase_after,
        worker_outcome=result.outcome, release=record["target_workflow_version"],
    )

    # CP8 (trunk-branch-pr-release-orchestration): the post-step branch
    # verification, before the job can be FINISHED. A violation fails the
    # job whatever the transition did; the Controller never repairs it.
    branch_violation = _branch_invariant_violation(managed_repo.root, runtime, record)

    if branch_violation is not None:
        verified, final_status, verification_evidence = False, STATUS_FAILED, branch_violation
    elif verified:
        final_status = STATUS_FINISHED
    elif observed_phase_after in incomplete_effect_phases:
        final_status = STATUS_INCOMPLETE
    else:
        final_status = STATUS_FAILED

    limit = usage_limit_of(record) if final_status == STATUS_FAILED and branch_violation is None else None
    if limit is not None:
        # A worker that stopped at the usage limit: INTERRUPTED only when it
        # verifiably moved nothing, else FAILED with the limit named.
        if _limit_moved_nothing(managed_repo.root, pre_state, phase_to_wire(observed_phase_after)):
            final_status = STATUS_INTERRUPTED
            record = {**record, **_usage_limit_interrupted(limit, phase_to_wire(observed_phase_after))}
        else:
            verification_evidence = {**verification_evidence, "usage_limit": limit}

    record = {
        **record,
        "status": final_status,
        "observed_phase_after": phase_to_wire(observed_phase_after),
        "transition_verified": verified,
        "updated_at": _now(),
    }
    if final_status == STATUS_FAILED:
        record["reconciliation_evidence"] = verification_evidence
    elif final_status == STATUS_INCOMPLETE:
        # Not verified, not FAILED, not FINISHED: the worker's own stdout
        # is the evidence of what stopped it (CP6B step 9).
        record["reconciliation_evidence"] = {
            "code": "IncompleteEffectPhase",
            "observed_phase": phase_to_wire(observed_phase_after),
            "worker_stdout": result.stdout,
        }
    if codex:
        # H4e leftovers, D1 site 6: the legacy branch's terminal write names a clone the removal left (`tree_left`).
        record = _name_kept_clone(record, runtime)
    record = _persist(runtime, job_id, record, event=_final_event(final_status), details={
        "observed_phase_after": record["observed_phase_after"], "transition_verified": verified,
    })
    _run_job_ended(run_id, job_id, final_status, record)
    return record
