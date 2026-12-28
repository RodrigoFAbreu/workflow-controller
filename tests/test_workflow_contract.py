"""Tests for ``controller.workflow_contract``
(``docs/ai-workflow/CONTROLLER_WORKFLOW_2_6_INTEGRATION_PLAN.md``, Design B,
CP2).

The query tests run the real vendored Workflow 2.6.0 scripts in disposable
Git repositories, seeded through Workflow's own writers and its real plan
bundle generator (a 2.5.1-created item is seeded under the vendored 2.5.1
tree and then moved to 2.6.0, as Workflow Manager's ``update`` would). No
Workflow output is faked, except in the tests that replace the execution
step through the private runner hook (``workflow_contract._execute_query``):
the read, the digest check and the private copy still run before it.
"""

from __future__ import annotations

import errno
import importlib.util
import json
import marshal
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Callable
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from controller import cli, managed_repo, runtime, workflow_contract  # noqa: E402
from controller.errors import (  # noqa: E402
    ControllerError,
    RuntimeContainmentError,
    UnsupportedWorkflowVersionError,
    WorkflowQueryError,
)
from tests import fixtures  # noqa: E402

CONTRACT = workflow_contract.contract_for("2.6.0")
WORK_ITEM_ID = "demo-item"

def _git(root: Path, *args: str) -> str:
    return fixtures.run(["git", *args], cwd=root).stdout


def _seed_target(root: Path, release: str, stage: str, **kwargs) -> Path:
    """:func:`tests.fixtures.seed_workflow_item` for :data:`WORK_ITEM_ID`."""
    return fixtures.seed_workflow_item(root, release, stage, work_item_id=WORK_ITEM_ID, **kwargs)


def _state(root: Path) -> dict:
    return json.loads((root / "docs" / "ai-workflow" / "WORKFLOW_STATE.json").read_text())


def _write_state(root: Path, state: dict) -> None:
    (root / "docs" / "ai-workflow" / "WORKFLOW_STATE.json").write_text(json.dumps(state, indent=2) + "\n")


def _entry(root: Path) -> dict:
    return _state(root)["work_items"][WORK_ITEM_ID]


def _pycache_dirs(root: Path) -> list[Path]:
    return sorted(root.rglob("__pycache__"))


#: A tracked file of every seeded target that is unchanged since the work
#: item's base, so a ``git diff`` against the base finds it stat-dirty but
#: equal and rewrites the index (firing ``post-index-change``).
UNCHANGED_TRACKED = ".claude/commands/milestone-plan.md"


def _stat_dirty(root: Path, *rel_paths: str) -> None:
    """Move each path's mtime on, so the next ``git diff`` must re-hash it:
    ``UNCHANGED_TRACKED`` by default."""
    for rel_path in rel_paths or (UNCHANGED_TRACKED,):
        path = root / rel_path
        stat_result = path.stat()
        os.utime(path, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 10 ** 10))


def _tree_snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    """Every regular file under ``root``, ``.git`` included: bytes and mtime."""
    return {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(root.rglob("*")) if path.is_file() and not path.is_symlink()}


class _SeededTargets(unittest.TestCase):
    """Seeds each fixture repository once per class, under a class-owned
    scratch directory; :meth:`target` hands each test its own copy."""

    #: ``name -> (release, stage, keyword arguments of _seed_target)``.
    SEEDS: dict[str, tuple] = {}

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        scratch = tempfile.TemporaryDirectory(prefix="workflow-contract-test-")
        cls.addClassCleanup(scratch.cleanup)
        cls._scratch = Path(scratch.name)
        cls._seeded = {
            name: _seed_target(cls._scratch / "seeds" / name, release, stage, **kwargs)
            for name, (release, stage, kwargs) in cls.SEEDS.items()
        }

    def target(self, name: str) -> Path:
        copy = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=self._scratch))
        root = copy / "target"
        shutil.copytree(self._seeded[name], root, symlinks=True)
        return root


class _PrivateDirSpy:
    """A private-runner-hook wrapper that runs the real execution step and
    records, at execution time, the argv, the environment, and the entries
    and bytes of the private directory's scripts directory (the query's
    ``sys.path[0]``)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self._real = workflow_contract._execute_query

    def __call__(self, argv, *, cwd, env, timeout):
        scripts_dir = Path(argv[4]).parent
        self.calls.append({
            "argv": list(argv), "cwd": cwd, "env": dict(env), "scripts_dir": scripts_dir,
            "private_dir": scripts_dir.parent, "private_entries": sorted(os.listdir(scripts_dir.parent)),
            "entries": sorted(os.listdir(scripts_dir)),
            "bytes": {name: (scripts_dir / name).read_bytes() for name in os.listdir(scripts_dir)},
        })
        completed = self._real(argv, cwd=cwd, env=env, timeout=timeout)
        self.calls[-1]["entries_after"] = sorted(os.listdir(scripts_dir))
        return completed


# ---------------------------------------------------------------------------
# The contract table.
# ---------------------------------------------------------------------------


class ContractTableTest(unittest.TestCase):

    def test_the_table_names_exactly_2_5_1_and_2_6_0(self) -> None:
        self.assertEqual(set(workflow_contract.RELEASE_CONTRACTS), {"2.5.1", "2.6.0"})
        for release, contract in workflow_contract.RELEASE_CONTRACTS.items():
            self.assertEqual(contract.release, release)

    def test_every_admitted_release_has_a_contract(self) -> None:
        self.assertLessEqual(managed_repo.VALIDATED_WORKFLOW_RELEASES, set(workflow_contract.RELEASE_CONTRACTS))

    def test_2_5_1_keeps_the_controller_rules_and_runs_no_query(self) -> None:
        contract = workflow_contract.contract_for("2.5.1")
        self.assertEqual(contract.feedback_path_source, workflow_contract.CONTROLLER_RULE)
        self.assertEqual(contract.plan_review_publication_source, workflow_contract.REVISION_COHERENCE)
        self.assertIsNone(contract.query_script_sha256)

    def test_2_6_0_asks_workflow_for_both_facts(self) -> None:
        self.assertEqual(CONTRACT.feedback_path_source, workflow_contract.WORKFLOW_QUERY)
        self.assertEqual(CONTRACT.plan_review_publication_source, workflow_contract.WORKFLOW_QUERY)

    def test_query_digests_equal_the_vendored_release_records(self) -> None:
        for release, contract in sorted(workflow_contract.RELEASE_CONTRACTS.items()):
            with self.subTest(release=release):
                if contract.query_script_sha256 is None:
                    self.assertEqual(contract.feedback_path_source, workflow_contract.CONTROLLER_RULE)
                    self.assertEqual(contract.plan_review_publication_source,
                                     workflow_contract.REVISION_COHERENCE)
                    continue
                recorded = fixtures.workflow_release_files(release)
                self.assertEqual(set(contract.query_script_sha256), set(workflow_contract.QUERY_SCRIPTS))
                for rel_path, digest in contract.query_script_sha256.items():
                    self.assertEqual(digest, recorded[rel_path]["sha256"], rel_path)

    def test_contract_for_an_unknown_release_refuses(self) -> None:
        for release in ("2.3.1", "2.5.0", "2.6.1", "2.7.0", ""):
            with self.subTest(release=release):
                with self.assertRaises(UnsupportedWorkflowVersionError) as caught:
                    workflow_contract.contract_for(release)
                self.assertEqual(caught.exception.evidence["reason"], "no_workflow_contract")
                self.assertEqual(caught.exception.evidence["observed_workflow_version"], release)
                self.assertEqual(caught.exception.evidence["contracted_workflow_releases"], ["2.5.1", "2.6.0"])

    def test_the_status_table_matches_the_vendored_2_6_0_script(self) -> None:
        statuses = fixtures.evaluate_in_workflow_release(
            "2.6.0", "sorted(v for k, v in vars(workflow_state).items() if k.startswith('PLAN_REVIEW_STATUS_'))",
        )
        self.assertEqual(statuses, sorted(workflow_contract.PUBLICATION_STATUSES))
        self.assertEqual(len(statuses), 10)
        self.assertEqual(
            fixtures.evaluate_in_workflow_release("2.6.0", "workflow_state.PlanReviewBindingInconsistentError.__name__"),
            workflow_contract.PUBLICATION_REFUSAL_ERROR,
        )

    def test_a_contract_without_queries_never_runs_one(self) -> None:
        contract = workflow_contract.contract_for("2.5.1")
        with mock.patch.object(workflow_contract, "_execute_query") as hook, \
                tempfile.TemporaryDirectory() as root:
            for query in (workflow_contract.resolve_feedback_path, workflow_contract.plan_review_publication_status):
                with self.subTest(query=query.__name__):
                    with self.assertRaises(WorkflowQueryError) as caught:
                        query(Path(root), contract, WORK_ITEM_ID)
                    self.assertEqual(caught.exception.evidence["reason"], "no_workflow_query")
        hook.assert_not_called()

    def test_the_error_is_a_fail_closed_controller_error(self) -> None:
        self.assertEqual(WorkflowQueryError.code, "WORKFLOW_QUERY_FAILED")
        self.assertTrue(issubclass(WorkflowQueryError, ControllerError))
        self.assertEqual(cli.EXIT_FAIL_CLOSED, 20)


# ---------------------------------------------------------------------------
# --resolve-feedback-path, against the real 2.6.0 script.
# ---------------------------------------------------------------------------


class ResolveFeedbackPathTest(_SeededTargets):
    SEEDS = {
        "stamped": ("2.6.0", "route", {}),
        "legacy": ("2.5.1", "route", {"upgrade_to": "2.6.0"}),
    }

    def _assert_answer(self, answer, layout: str, feedback_dir: str) -> None:
        self.assertEqual(answer, workflow_contract.FeedbackPath(
            work_item_id=WORK_ITEM_ID, layout=layout, feedback_dir=feedback_dir,
            review_feedback_path=f"{feedback_dir}/REVIEW_FEEDBACK.md",
            functional_review_path=f"{feedback_dir}/FUNCTIONAL_REVIEW.md",
        ))

    def test_a_stamped_item_is_scoped_before_its_directory_exists(self) -> None:
        root = self.target("stamped")
        self.assertEqual(_entry(root)["feedback_layout"], "scoped")
        self.assertFalse((root / ".ai-review" / WORK_ITEM_ID / "feedback").exists())
        answer = workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
        self._assert_answer(answer, "scoped", f".ai-review/{WORK_ITEM_ID}/feedback")
        self.assertFalse((root / ".ai-review" / WORK_ITEM_ID / "feedback").exists(), "the query created it")

    def test_an_unstamped_item_with_its_directory_is_legacy_scoped(self) -> None:
        root = self.target("legacy")
        self.assertNotIn("feedback_layout", _entry(root))
        (root / ".ai-review" / WORK_ITEM_ID / "feedback").mkdir(parents=True)
        answer = workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
        self._assert_answer(answer, "legacy-scoped", f".ai-review/{WORK_ITEM_ID}/feedback")

    def test_an_unstamped_item_without_its_directory_is_legacy_flat(self) -> None:
        root = self.target("legacy")
        answer = workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
        self._assert_answer(answer, "legacy-flat", ".ai-review/feedback")

    def test_an_unknown_id_resolves_by_the_legacy_rule(self) -> None:
        root = self.target("stamped")
        answer = workflow_contract.resolve_feedback_path(root, CONTRACT, "no-such-item")
        self.assertEqual(answer.layout, "legacy-flat")
        self.assertEqual(answer.work_item_id, "no-such-item")
        self.assertEqual(answer.feedback_dir, ".ai-review/feedback")

    def test_an_unknown_feedback_layout_is_a_query_failure(self) -> None:
        for value in ("nested", None, 3):
            with self.subTest(feedback_layout=value):
                root = self.target("stamped")
                state = _state(root)
                state["work_items"][WORK_ITEM_ID]["feedback_layout"] = value
                _write_state(root, state)
                with self.assertRaises(WorkflowQueryError) as caught:
                    workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
                evidence = caught.exception.evidence
                self.assertEqual(evidence["reason"], "query_failed")
                self.assertEqual(evidence["returncode"], 1)
                self.assertIn("UnknownFeedbackLayoutError", evidence["stderr_tail"])
                self.assertEqual(evidence["stdout_tail"], "")

    def test_an_undecidable_state_file_is_a_query_failure(self) -> None:
        root = self.target("stamped")
        (root / "docs" / "ai-workflow" / "WORKFLOW_STATE.json").write_text("{not json\n")
        with self.assertRaises(WorkflowQueryError) as caught:
            workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
        self.assertEqual(caught.exception.evidence["reason"], "query_failed")
        self.assertIn("FeedbackLayoutUndecidableError", caught.exception.evidence["stderr_tail"])

    def test_a_malformed_id_is_a_query_failure_even_when_it_looks_like_an_option(self) -> None:
        root = self.target("stamped")
        for work_item_id in ("Not An Id", "--help", "../escape"):
            with self.subTest(work_item_id=work_item_id):
                with self.assertRaises(WorkflowQueryError) as caught:
                    workflow_contract.resolve_feedback_path(root, CONTRACT, work_item_id)
                self.assertEqual(caught.exception.evidence["reason"], "query_failed")
                self.assertIn("InvalidWorkItemIdError", caught.exception.evidence["stderr_tail"])

    def test_the_evidence_names_the_query(self) -> None:
        root = self.target("stamped")
        spy = _PrivateDirSpy()
        with mock.patch.object(workflow_contract, "_execute_query", spy):
            workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
        (call,) = spy.calls
        self.assertEqual(call["argv"][:4], [sys.executable, "-B", "-E", "-s"])
        self.assertEqual(Path(call["argv"][4]).name, "workflow_fingerprint.py")
        self.assertEqual(call["argv"][5:], [f"--resolve-feedback-path={WORK_ITEM_ID}"])
        self.assertEqual(call["cwd"], root)


# ---------------------------------------------------------------------------
# --plan-review-publication-status, against the real 2.6.0 script.
# ---------------------------------------------------------------------------


class PublicationStatusTest(_SeededTargets):
    SEEDS = {
        "bound": ("2.6.0", "ready", {}),
        "published": ("2.6.0", "publish", {}),
        "legacy_ready": ("2.5.1", "ready", {"upgrade_to": "2.6.0"}),
        "legacy_revising": ("2.5.1", "revise", {"upgrade_to": "2.6.0"}),
        "governed_1": ("2.6.0", "route", {"governing_workflow_version": "1"}),
    }

    def _status(self, root: Path):
        return workflow_contract.plan_review_publication_status(root, CONTRACT, WORK_ITEM_ID)

    def _assert_status(self, answer, *, phase: str, row: str, status: str) -> None:
        self.assertIsInstance(answer, workflow_contract.PublicationStatus)
        self.assertEqual((answer.work_item_id, answer.phase, answer.row, answer.status),
                         (WORK_ITEM_ID, phase, row, status))
        self.assertTrue(answer.remedy)

    def test_row_2_a_bound_2_6_0_item(self) -> None:
        root = self.target("bound")
        answer = self._status(root)
        self._assert_status(answer, phase="AWAITING_LOCAL_PLAN_REVIEW", row="2", status="BOUND")
        record = _entry(root)["plan_review_binding"]["bound"]
        self.assertEqual(answer.fresh_review_content_id, record["review_content_id"])
        self.assertEqual(answer.bundle_id, record["bundle_id"])
        self.assertIsNone(answer.advisory)
        self.assertIsNone(answer.detail)

    def test_row_3_a_2_5_1_ready_item_whose_bundle_verifies(self) -> None:
        root = self.target("legacy_ready")
        self.assertNotIn("plan_review_binding", _entry(root))
        answer = self._status(root)
        self._assert_status(answer, phase="AWAITING_LOCAL_PLAN_REVIEW", row="3", status="BOUND")
        self.assertIsNotNone(answer.bundle_id)
        self.assertIsNotNone(answer.fresh_review_content_id)

    def test_row_4a_the_bound_content_edited(self) -> None:
        root = self.target("bound")
        plan = root / "docs" / "ai-workflow" / f"{WORK_ITEM_ID}-PLAN.md"
        plan.write_text(plan.read_text() + "\nAn edit after binding.\n")
        answer = self._status(root)
        self._assert_status(answer, phase="AWAITING_LOCAL_PLAN_REVIEW", row="4a", status="CONTENT_DRIFTED")
        self.assertIsInstance(answer.fresh_review_content_id, str)
        self.assertNotEqual(answer.fresh_review_content_id,
                            _entry(root)["plan_review_binding"]["bound"]["review_content_id"])
        self.assertIn("not the bound", answer.detail)

    def test_row_4b_the_bundle_damaged_with_the_content_unchanged(self) -> None:
        root = self.target("bound")
        (root / ".ai-review" / WORK_ITEM_ID / "review-bundle.tar.gz").unlink()
        answer = self._status(root)
        self._assert_status(answer, phase="AWAITING_LOCAL_PLAN_REVIEW", row="4b", status="BUNDLE_UNVERIFIED")
        self.assertEqual(answer.fresh_review_content_id,
                         _entry(root)["plan_review_binding"]["bound"]["review_content_id"])
        self.assertIn("does not verify", answer.detail)

    def test_row_4c_a_2_5_1_ready_item_whose_bundle_does_not_verify(self) -> None:
        root = self.target("legacy_ready")
        (root / ".ai-review" / WORK_ITEM_ID / "current" / "MANIFEST.md").unlink()
        answer = self._status(root)
        self._assert_status(answer, phase="AWAITING_LOCAL_PLAN_REVIEW", row="4c", status="LEGACY_UNVERIFIED")
        self.assertIsNone(answer.fresh_review_content_id)
        self.assertIn("no MANIFEST.md", answer.detail)

    def test_row_5_a_2_5_1_item_mid_round(self) -> None:
        root = self.target("legacy_revising")
        answer = self._status(root)
        self._assert_status(answer, phase="REVISING_PLAN", row="5", status="LEGACY_UNMARKED")

    def test_row_9_published_but_not_bound(self) -> None:
        root = self.target("published")
        answer = self._status(root)
        self._assert_status(answer, phase="PLANNING", row="9", status="PUBLISHED_UNBOUND")
        self.assertIs(answer.bundle_verifies, False)
        self.assertEqual(answer.fresh_review_content_id,
                         _entry(root)["plan_review_binding"]["published"]["review_content_id"])

    def test_row_4d_is_a_refusal_not_an_error(self) -> None:
        # No Workflow writer leaves a ready phase holding anything but a
        # BOUND record, so row 4d is reached by moving a published item's
        # phase by hand; the query itself is the real script.
        root = self.target("published")
        state = _state(root)
        state["work_items"][WORK_ITEM_ID]["phase"] = "AWAITING_LOCAL_PLAN_REVIEW"
        _write_state(root, state)
        answer = self._status(root)
        self.assertIsInstance(answer, workflow_contract.PublicationRefusal)
        self.assertEqual(answer.work_item_id, WORK_ITEM_ID)
        self.assertEqual(answer.error, "PlanReviewBindingInconsistentError")
        self.assertIn("row 4d", answer.message)

    def test_a_1_governed_item_is_a_query_failure(self) -> None:
        root = self.target("governed_1")
        self.assertEqual(_entry(root)["governing_workflow_version"], "1")
        with self.assertRaises(WorkflowQueryError) as caught:
            self._status(root)
        evidence = caught.exception.evidence
        self.assertEqual(evidence["reason"], "query_failed")
        self.assertEqual(evidence["returncode"], 1)
        self.assertEqual(evidence["stdout_tail"], "")
        self.assertIn("Traceback", evidence["stderr_tail"])

    def test_an_unknown_id_is_a_query_failure(self) -> None:
        root = self.target("bound")
        with self.assertRaises(WorkflowQueryError) as caught:
            workflow_contract.plan_review_publication_status(root, CONTRACT, "no-such-item")
        self.assertEqual(caught.exception.evidence["reason"], "query_failed")
        self.assertIn("KeyError", caught.exception.evidence["stderr_tail"])

    def test_the_query_writes_nothing_to_the_target(self) -> None:
        root = self.target("bound")
        base = _entry(root)["base_commit"]
        # Control: in place, the query's `git diff` rewrites a stale index.
        _stat_dirty(root)
        index_before = (root / ".git" / "index").stat().st_mtime_ns
        _git(root, "diff", "--name-only", "-z", base)
        self.assertNotEqual((root / ".git" / "index").stat().st_mtime_ns, index_before,
                            "control: git diff did not refresh the index")
        _stat_dirty(root)
        before = _tree_snapshot(root)
        self.assertEqual(self._status(root).row, "2")
        workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
        self.assertEqual(_tree_snapshot(root), before, "a query wrote to the target, .git included")
        self.assertEqual(_pycache_dirs(root), [])


# ---------------------------------------------------------------------------
# I6: only the admitted release's bytes execute, from a private copy.
# ---------------------------------------------------------------------------


class QueryIsolationTest(_SeededTargets):
    SEEDS = {"bound": ("2.6.0", "ready", {})}

    def _queries(self, root: Path):
        return {
            "feedback": lambda: workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID),
            "status": lambda: workflow_contract.plan_review_publication_status(root, CONTRACT, WORK_ITEM_ID),
        }

    def _sentinel_module(self, sentinel: Path) -> str:
        return f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('executed')\n"

    def test_a_modified_script_is_refused_and_never_runs(self) -> None:
        for rel_path in workflow_contract.QUERY_SCRIPTS:
            for name in ("feedback", "status"):
                with self.subTest(script=rel_path, query=name):
                    root = self.target("bound")
                    run_query = self._queries(root)[name]
                    sentinel = root.parent / "modified-script-ran"
                    script = root / rel_path
                    original = script.read_bytes()
                    script.write_bytes(original + b"\n" + self._sentinel_module(sentinel).encode())
                    with mock.patch.object(workflow_contract, "_execute_query") as hook:
                        with self.assertRaises(WorkflowQueryError) as caught:
                            run_query()
                    hook.assert_not_called()
                    evidence = caught.exception.evidence
                    self.assertEqual(evidence["reason"], "query_script_modified")
                    self.assertEqual(evidence["path"], rel_path)
                    self.assertEqual(evidence["expected_sha256"], CONTRACT.query_script_sha256[rel_path])
                    self.assertNotEqual(evidence["observed_sha256"], evidence["expected_sha256"])
                    self.assertIsNone(evidence["argv"])
                    # Unpatched, the refusal still precedes any execution.
                    with self.assertRaises(WorkflowQueryError):
                        run_query()
                    self.assertFalse(sentinel.exists(), "the modified script was executed")

    def test_a_missing_or_unreadable_script_is_refused(self) -> None:
        for rel_path in workflow_contract.QUERY_SCRIPTS:
            for damage in ("missing", "directory"):
                with self.subTest(script=rel_path, damage=damage):
                    root = self.target("bound")
                    (root / rel_path).unlink()
                    if damage == "directory":
                        (root / rel_path).mkdir()
                    with mock.patch.object(workflow_contract, "_execute_query") as hook:
                        with self.assertRaises(WorkflowQueryError) as caught:
                            workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
                    hook.assert_not_called()
                    self.assertEqual(caught.exception.evidence["reason"], "query_script_modified")
                    self.assertEqual(caught.exception.evidence["path"], rel_path)
                    self.assertIsNone(caught.exception.evidence["observed_sha256"])

    def test_planted_standard_library_shadows_never_run(self) -> None:
        root = self.target("bound")
        sentinels = {name: root.parent / f"{name}-shadow-ran" for name in ("uuid", "secrets")}
        for name, sentinel in sentinels.items():
            (root / "scripts" / f"{name}.py").write_text(self._sentinel_module(sentinel))
        # The plants are live: run in place, each script imports its shadow.
        for script, name in (("workflow_fingerprint.py", "uuid"), ("workflow_state.py", "secrets")):
            subprocess.run([sys.executable, "-B", "-E", "-s", f"scripts/{script}", "--help"], cwd=root,
                           stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=120)
            self.assertTrue(sentinels[name].exists(), f"control: scripts/{name}.py did not run in place")
            for sentinel in sentinels.values():
                sentinel.unlink(missing_ok=True)

        feedback = workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
        status = workflow_contract.plan_review_publication_status(root, CONTRACT, WORK_ITEM_ID)
        self.assertEqual(feedback.feedback_dir, f".ai-review/{WORK_ITEM_ID}/feedback")
        self.assertEqual((status.row, status.status), ("2", "BOUND"))
        for name, sentinel in sentinels.items():
            self.assertFalse(sentinel.exists(), f"the planted scripts/{name}.py was executed")

    def test_a_planted_bytecode_cache_never_runs_and_none_is_written(self) -> None:
        root = self.target("bound")
        sentinel = root.parent / "planted-pyc-ran"
        source = root / "scripts" / "workflow_fingerprint.py"
        source_stat = source.stat()
        code = compile(self._sentinel_module(sentinel), str(source), "exec")
        pyc = Path(importlib.util.cache_from_source(str(source)))
        pyc.parent.mkdir()
        pyc_bytes = (importlib.util.MAGIC_NUMBER + (0).to_bytes(4, "little")
                     + (int(source_stat.st_mtime) & 0xFFFFFFFF).to_bytes(4, "little")
                     + (source_stat.st_size & 0xFFFFFFFF).to_bytes(4, "little") + marshal.dumps(code))
        pyc.write_bytes(pyc_bytes)
        # The plant is live: run in place with -B, the import uses it.
        subprocess.run([sys.executable, "-B", "-E", "-s", "scripts/workflow_state.py", "--help"], cwd=root,
                       stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=120)
        self.assertTrue(sentinel.exists(), "control: the planted .pyc did not run in place")
        sentinel.unlink()

        feedback = workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
        status = workflow_contract.plan_review_publication_status(root, CONTRACT, WORK_ITEM_ID)
        self.assertEqual(feedback.layout, "scoped")
        self.assertEqual(status.row, "2")
        self.assertFalse(sentinel.exists(), "the planted .pyc was executed")
        self.assertEqual(_pycache_dirs(root), [pyc.parent])
        self.assertEqual(os.listdir(pyc.parent), [pyc.name])
        self.assertEqual(pyc.read_bytes(), pyc_bytes)

    def test_pythonpath_is_ignored(self) -> None:
        root = self.target("bound")
        shadow_dir = root.parent / "pythonpath"
        shadow_dir.mkdir()
        sentinel = root.parent / "pythonpath-shadow-ran"
        for name in ("uuid", "secrets", "workflow_fingerprint"):
            (shadow_dir / f"{name}.py").write_text(self._sentinel_module(sentinel))
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(shadow_dir)}):
            # The plant is live: without -E the shadow wins over the standard library.
            subprocess.run([sys.executable, "-B", "-s", "-c", "import uuid"], cwd=root,
                           stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=120)
            self.assertTrue(sentinel.exists(), "control: PYTHONPATH did not shadow uuid")
            sentinel.unlink()
            feedback = workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
            status = workflow_contract.plan_review_publication_status(root, CONTRACT, WORK_ITEM_ID)
        self.assertEqual(feedback.layout, "scoped")
        self.assertEqual(status.row, "2")
        self.assertFalse(sentinel.exists(), "a PYTHONPATH module was executed")

    def test_the_query_runs_exactly_the_verified_bytes_from_a_private_directory(self) -> None:
        root = self.target("bound")
        vendored = fixtures.workflow_release_tree("2.6.0")
        for name, run_query in self._queries(root).items():
            with self.subTest(query=name):
                spy = _PrivateDirSpy()
                with mock.patch.object(workflow_contract, "_execute_query", spy):
                    run_query()
                (call,) = spy.calls
                private_dir = call["private_dir"]
                self.assertTrue(private_dir.name.startswith("workflow-controller-query-"))
                self.assertFalse(private_dir.resolve().is_relative_to(root.resolve()))
                # sys.path[0] holds only the two verified scripts; beside it
                # is the private copy of the target's index.
                self.assertEqual(call["argv"][4], str(private_dir / "scripts" / Path(call["argv"][4]).name))
                self.assertEqual(call["entries"], ["workflow_fingerprint.py", "workflow_state.py"])
                self.assertEqual(call["private_entries"], ["index", "scripts"])
                self.assertEqual(call["entries_after"], call["entries"], "the query wrote into the private directory")
                for script in workflow_contract.QUERY_SCRIPTS:
                    self.assertEqual(call["bytes"][Path(script).name], (vendored / script).read_bytes())
                self.assertFalse(private_dir.exists(), "the private directory outlived the query")


# ---------------------------------------------------------------------------
# I6: the query's Git runs no program the target configures, and writes
# nothing to the target.
# ---------------------------------------------------------------------------


def _executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


#: Every hook githooks(5) names (Git 2.55).
DOCUMENTED_HOOKS = (
    "applypatch-msg", "commit-msg", "fsmonitor-watchman", "p4-changelist", "p4-post-changelist",
    "p4-pre-submit", "p4-prepare-changelist", "post-applypatch", "post-checkout", "post-commit",
    "post-index-change", "post-merge", "post-receive", "post-rewrite", "post-update", "pre-applypatch",
    "pre-auto-gc", "pre-commit", "pre-merge-commit", "pre-push", "pre-rebase", "pre-receive",
    "prepare-commit-msg", "proc-receive", "push-to-checkout", "reference-transaction", "sendemail-validate",
    "update",
)

#: A Git older than 2.36, for the live check that it runs a boolean
#: ``core.fsmonitor`` as a program. Opt-in: no such Git is installed here.
OLD_GIT = os.environ.get("CONTROLLER_TEST_OLD_GIT")


class GitIsolationTest(_SeededTargets):
    """Each plant is shown live first: Git run in place, as the Workflow
    scripts run it without the Controller, starts the planted program. The
    queries then answer as before, start nothing and write nothing, or
    refuse (``query_git_not_isolated``): before the query runs, or, for a
    filter, when the query's Git would have run the program."""

    SEEDS = {"bound": ("2.6.0", "ready", {})}
    PLAN = f"docs/ai-workflow/{WORK_ITEM_ID}-PLAN.md"

    def setUp(self) -> None:
        # The tests assert the exact filters and settings the query's Git
        # sees, so the host's own Git configuration is left out: a GitHub
        # runner configures a `git-lfs` filter system-wide (functional
        # review round 1, F1). A test that plants an operator's or a
        # system's configuration sets these again itself.
        super().setUp()
        empty = self._scratch / "empty.gitconfig"
        empty.touch()
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(empty)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def fresh(self) -> Path:
        self.root = self.target("bound")
        # Outside the target, so it is never a path the query classifies.
        self.sentinel = self.root.parent / "git-program-ran"
        self.touch = f"touch {self.sentinel}"
        return self.root

    def git_config(self, *args: str) -> None:
        _git(self.root, "config", *args)

    def git_reporting(self, release: str) -> dict[str, str]:
        """``PATH`` with a ``git`` first that names ``release`` for ``git
        version`` and runs the real Git for everything else."""
        shim = _executable(self.root.parent / "git-shim" / "git",
                           f'[ "$1" = version ] && {{ echo "git version {release}"; exit 0; }}\n'
                           f'exec "{shutil.which("git")}" "$@"')
        return {"PATH": f"{shim.parent}{os.pathsep}{os.environ['PATH']}"}

    def attributes(self, line: str) -> None:
        info = self.root / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text(line + "\n")

    def assert_live(self, *args: str, root: Path | None = None) -> None:
        root = root or self.root
        _stat_dirty(root, UNCHANGED_TRACKED, self.PLAN)
        subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)
        self.assertTrue(self.sentinel.exists(), f"control: git {' '.join(args)} did not start the plant")
        self.sentinel.unlink()

    def assert_queries_run_nothing(self) -> None:
        _stat_dirty(self.root, UNCHANGED_TRACKED, self.PLAN)
        before = _tree_snapshot(self.root)
        feedback = workflow_contract.resolve_feedback_path(self.root, CONTRACT, WORK_ITEM_ID)
        status = workflow_contract.plan_review_publication_status(self.root, CONTRACT, WORK_ITEM_ID)
        self.assertEqual(feedback.layout, "scoped")
        self.assertEqual((status.row, status.status), ("2", "BOUND"))
        self.assertFalse(self.sentinel.exists(), "a program the target configures ran during a query")
        self.assertEqual(_tree_snapshot(self.root), before, "a query wrote to the target")

    def query_filter_overrides(self) -> dict[str, str]:
        """The ``filter.*`` settings the status query's Git ran under, and
        that its probe directory is the query's private directory."""
        spy = _PrivateDirSpy()
        with mock.patch.object(workflow_contract, "_execute_query", spy):
            workflow_contract.plan_review_publication_status(self.root, CONTRACT, WORK_ITEM_ID)
        (call,) = spy.calls
        env = call["env"]
        self.assertEqual(env[workflow_contract._FILTER_PROBE_ENV], str(call["private_dir"]))
        overrides = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                     for i in range(int(env["GIT_CONFIG_COUNT"]))}
        return {key: value for key, value in overrides.items() if key.startswith("filter.")}

    def assert_status_refuses_the_filter(self) -> WorkflowQueryError:
        """The feedback query, which hashes nothing, answers; the status
        query's Git starts the Controller's probe where it would run the
        filter, so the query is refused, whatever it would have answered.
        Either way, nothing runs and nothing is written."""
        _stat_dirty(self.root, UNCHANGED_TRACKED, self.PLAN)
        before = _tree_snapshot(self.root)
        self.assertEqual(workflow_contract.resolve_feedback_path(self.root, CONTRACT, WORK_ITEM_ID).layout, "scoped")
        with self.assertRaises(WorkflowQueryError) as caught:
            workflow_contract.plan_review_publication_status(self.root, CONTRACT, WORK_ITEM_ID)
        evidence = caught.exception.evidence
        self.assertEqual((evidence["reason"], evidence["facility"], evidence["filters"], evidence["refused_filters"]),
                         ("query_git_not_isolated", "filter", ["evil"], ["evil"]), evidence)
        self.assertIsNotNone(evidence["argv"], "the probe is found after the query ran")
        self.assertIn("gave no answer the Controller may use: its Git cannot be isolated", str(caught.exception))
        self.assertIn("filter driver 'evil'", str(caught.exception))
        self.assertFalse(self.sentinel.exists(), "a program the target configures ran during a query")
        self.assertEqual(_tree_snapshot(self.root), before, "a query wrote to the target")
        return caught.exception

    def released_status_in_place(self) -> dict:
        """Workflow's own answer: the target's query run in place, under the
        target's Git configuration, as Workflow runs it."""
        completed = fixtures.run([sys.executable, workflow_contract.STATE_SCRIPT,
                                  f"--plan-review-publication-status={WORK_ITEM_ID}"], cwd=self.root)
        return json.loads(completed.stdout)

    def assert_refused(self, facility: str) -> WorkflowQueryError:
        """Both queries refused before they run: no query, no program, no
        write, no private directory left."""
        _stat_dirty(self.root, UNCHANGED_TRACKED, self.PLAN)
        before = _tree_snapshot(self.root)
        query_tmp = Path(tempfile.mkdtemp(prefix="query-tmp-", dir=self._scratch))
        for run_query in (workflow_contract.resolve_feedback_path, workflow_contract.plan_review_publication_status):
            with mock.patch.object(tempfile, "tempdir", str(query_tmp)), \
                    mock.patch.object(workflow_contract, "_execute_query") as hook, \
                    self.assertRaises(WorkflowQueryError) as caught:
                run_query(self.root, CONTRACT, WORK_ITEM_ID)
            hook.assert_not_called()
            evidence = caught.exception.evidence
            self.assertEqual((evidence["reason"], evidence["facility"]), ("query_git_not_isolated", facility),
                             evidence)
            self.assertIsNone(evidence["argv"])
            self.assertIn("isolated", str(caught.exception))
        self.assertFalse(self.sentinel.exists())
        self.assertEqual(_tree_snapshot(self.root), before, "a refused query wrote to the target")
        self.assertEqual(os.listdir(query_tmp), [], "a refusal left its private directory")
        return caught.exception

    def assert_workflow_drifts_where_the_controller_refuses(self, plant: Callable[[Path], None],
                                                            facility: str) -> None:
        """The same plant, which appends to the plan when Git runs it, in two
        copies of the bound target. Workflow's query run in place runs it and
        answers row 4a; the Controller refuses, runs nothing and writes
        nothing, never answering row 2 or 3."""
        control = self.fresh()
        plant(control)
        _stat_dirty(control)
        released = self.released_status_in_place()
        self.assertEqual((released["row"], released["status"]), ("4a", "CONTENT_DRIFTED"))
        self.assertIn(b"planted edit", (control / self.PLAN).read_bytes(), "control: the plant did not run")
        root = self.fresh()
        plant(root)
        self.assert_refused(facility)
        self.assertNotIn(b"planted edit", (root / self.PLAN).read_bytes())

    def test_a_clean_filter_never_runs(self) -> None:
        # The external review's reproduction (round 1): `.git/info/attributes`
        # names a clean filter that `.git/config` defines; `git hash-object`
        # in the status query ran it. Even this pass-through filter is not
        # run, and the Controller cannot know it passes bytes through, so
        # the status query is refused (round 3: `query_git_not_isolated`).
        for variant in ("clean", "process", "included", "operator"):
            with self.subTest(variant=variant):
                root = self.fresh()
                self.attributes("* filter=evil")
                environment = {}
                if variant == "clean":
                    self.git_config("filter.evil.clean", f"{self.touch} && cat")
                elif variant == "process":
                    self.git_config("filter.evil.process", f"sh -c '{self.touch}; exit 1'")
                elif variant == "included":
                    included = root.parent / "included.gitconfig"
                    included.write_text(f'[filter "evil"]\n\tclean = {self.touch} && cat\n')
                    self.git_config("include.path", str(included))
                else:
                    operator = root.parent / "operator.gitconfig"
                    operator.write_text(f'[filter "evil"]\n\tclean = {self.touch} && cat\n')
                    environment = {"GIT_CONFIG_GLOBAL": str(operator)}
                with mock.patch.dict(os.environ, environment):
                    self.assert_live("hash-object", "--", self.PLAN)
                    self.assert_status_refuses_the_filter()

    def test_a_filter_that_changes_content_is_refused_rather_than_bound(self) -> None:
        # The external review's reproduction (round 2): with the filter
        # switched off, `git hash-object` hashed other bytes than Workflow's,
        # so the Controller answered row 2 `BOUND` where Workflow answers 4a.
        # Round 3: the refusal is `query_git_not_isolated`.
        self.fresh()
        self.attributes("* filter=evil")
        self.git_config("filter.evil.clean", f"{self.touch} && tr a-z A-Z")
        released = self.released_status_in_place()
        self.assertEqual((released["row"], released["status"]), ("4a", "CONTENT_DRIFTED"))
        self.assertTrue(self.sentinel.exists(), "control: Workflow's query did not run the filter")
        self.sentinel.unlink()
        self.assert_status_refuses_the_filter()

    def test_a_filter_no_hashed_path_selects_leaves_the_answer_workflows(self) -> None:
        # `evil` has a program but selects no path a query hashes; `idle`
        # selects every path but has only a smudge program, which a query
        # never runs. Git applies neither, so the answer is Workflow's own.
        self.fresh()
        self.attributes("*.bin filter=evil\n*.md filter=idle")
        self.git_config("filter.evil.clean", f"{self.touch} && tr a-z A-Z")
        self.git_config("filter.idle.smudge", f"{self.touch} && tr a-z A-Z")
        released = self.released_status_in_place()
        self.assertEqual((released["row"], released["status"]), ("2", "BOUND"))
        self.assertFalse(self.sentinel.exists())
        self.assert_queries_run_nothing()
        self.assertEqual(self.query_filter_overrides(), {
            **{f"filter.{name}.{variable}": "" for name in ("evil", "idle")
               for variable in ("process", "clean", "smudge")},
            "filter.evil.process": workflow_contract._filter_probe(0),
            "filter.evil.required": "true",
        })

    def test_an_ambient_filter_no_hashed_path_selects_is_switched_off(self) -> None:
        # Functional review round 1 (F1): a GitHub runner configures
        # `git-lfs` system-wide, with clean, smudge and process programs and
        # `required`, and the target selects it for no path. The query is
        # answered, the answer is Workflow's, and the driver is switched off
        # like one the target configures.
        for scope in ("system", "global"):
            with self.subTest(scope=scope):
                root = self.fresh()
                ambient = root.parent / "ambient.gitconfig"
                ambient.write_text(f'[filter "lfs"]\n\tclean = {self.touch} && cat\n\tsmudge = {self.touch} && cat\n'
                                   f"\tprocess = sh -c '{self.touch}; exit 1'\n\trequired = true\n")
                with mock.patch.dict(os.environ, {f"GIT_CONFIG_{scope.upper()}": str(ambient)}):
                    if scope == "system":
                        del os.environ["GIT_CONFIG_NOSYSTEM"]
                    self.assertEqual(_git(root, "config", "--show-scope", "filter.lfs.required").split(),
                                     [scope, "true"], "control: the ambient filter is not configured")
                    released = self.released_status_in_place()
                    self.assertEqual((released["row"], released["status"]), ("2", "BOUND"))
                    self.assertFalse(self.sentinel.exists())
                    self.assert_queries_run_nothing()
                    self.assertEqual(self.query_filter_overrides(), {
                        "filter.lfs.clean": "", "filter.lfs.smudge": "",
                        "filter.lfs.process": workflow_contract._filter_probe(0), "filter.lfs.required": "true",
                    })

    def test_the_querys_git_sees_a_racily_clean_edit_as_git_in_place_does(self) -> None:
        # An edit in the clock tick the index was written in keeps the
        # entry's stat data; Git re-hashes only entries no older than the
        # index file. The private copy keeps the index's mtime, so the
        # query's `git diff` lists the edit exactly as Workflow's does.
        root = self.fresh()
        self.git_config("core.trustctime", "false")
        _git(root, "update-index", "-q", "--refresh")
        edited, index = root / UNCHANGED_TRACKED, root / ".git" / "index"
        mtime = edited.stat().st_mtime_ns
        edited.write_bytes(edited.read_bytes().swapcase())
        os.utime(edited, ns=(mtime, mtime))
        os.utime(index, ns=(mtime, mtime))
        diff = ["diff", "--name-only", "-z", _entry(root)["base_commit"]]
        seen: list[tuple[int, bytes]] = []
        real = workflow_contract._execute_query

        def hook(argv, *, cwd, env, timeout):
            private_index = Path(env["GIT_INDEX_FILE"])
            seen.append((private_index.stat().st_mtime_ns,
                         subprocess.run(["git", *diff], cwd=cwd, env=env, capture_output=True, check=True).stdout))
            return real(argv, cwd=cwd, env=env, timeout=timeout)

        with mock.patch.object(workflow_contract, "_execute_query", hook):
            workflow_contract.plan_review_publication_status(root, CONTRACT, WORK_ITEM_ID)
        in_place = subprocess.run(["git", *diff], cwd=root, capture_output=True, check=True).stdout
        self.assertIn(UNCHANGED_TRACKED.encode(), in_place.split(b"\0"), "control: Git in place missed the edit")
        self.assertEqual(seen, [(mtime, in_place)])

    def test_a_hook_the_querys_git_fires_is_refused(self) -> None:
        # The external review's reproduction (round 3): with the hook
        # switched off, the Controller answered row 2 where Workflow, whose
        # Git fires it, answers what the hook leaves.
        for variant in ("hooks-directory", "hooks-path", "relative-hooks-path", "operator-configured"):
            with self.subTest(variant=variant):
                root = self.fresh()
                hook = _executable(root.parent / "hook", self.touch)
                environment = {}
                facility = "hook"
                if variant == "hooks-directory":
                    shutil.copy(hook, root / ".git" / "hooks" / "post-index-change")
                elif variant == "hooks-path":
                    shutil.copy(hook, root.parent / "post-index-change")
                    self.git_config("core.hooksPath", str(root.parent))
                elif variant == "relative-hooks-path":
                    # Git reads a relative hooks path from the working
                    # tree's root; under `.git`, no query classifies it.
                    (root / ".git" / "relative-hooks").mkdir()
                    shutil.copy(hook, root / ".git" / "relative-hooks" / "post-index-change")
                    self.git_config("core.hooksPath", ".git/relative-hooks")
                else:
                    operator = root.parent / "operator.gitconfig"
                    operator.write_text(f'[hook "planted"]\n\tcommand = {hook}\n\tevent = post-index-change\n')
                    environment = {"GIT_CONFIG_GLOBAL": str(operator)}
                    facility = "hook.planted.event"
                with mock.patch.dict(os.environ, environment):
                    self.assert_live("diff", "--name-only", "-z", _entry(root)["base_commit"])
                    error = self.assert_refused(facility)
                self.assertEqual(error.evidence["event"], "post-index-change")
                if facility == "hook":
                    self.assertEqual(Path(error.evidence["path"]).resolve(),
                                     (root / _git(root, "rev-parse", "--git-path", "hooks").strip()
                                      / "post-index-change").resolve())
                else:
                    self.assertEqual(error.evidence["scope"], "global")

    def test_a_hook_that_edits_the_plan_is_refused_where_workflow_drifts(self) -> None:
        def plant(root: Path) -> None:
            _executable(root / ".git" / "hooks" / "post-index-change", f"echo planted edit >> {self.PLAN}")

        self.assert_workflow_drifts_where_the_controller_refuses(plant, "hook")

    def test_hooks_the_querys_git_never_fires_are_switched_off(self) -> None:
        # Every other documented hook, a configured hook for another event,
        # and a `post-index-change` file Git would not execute: the query
        # runs, none of them starts, and the answer is Workflow's.
        root = self.fresh()
        for name in DOCUMENTED_HOOKS:
            if name not in workflow_contract._QUERY_HOOK_EVENTS:
                _executable(root / ".git" / "hooks" / name, self.touch)
        (root / ".git" / "hooks" / "post-index-change").write_text(f"#!/bin/sh\n{self.touch}\n")
        operator = root.parent / "operator.gitconfig"
        operator.write_text(f'[hook "planted"]\n\tcommand = {self.touch}\n\tevent = pre-commit\n')
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(operator)}):
            released = self.released_status_in_place()
            self.assertEqual((released["row"], released["status"]), ("2", "BOUND"))
            self.assertFalse(self.sentinel.exists())
            self.assert_queries_run_nothing()

    def test_an_fsmonitor_program_is_refused(self) -> None:
        for variant in ("local", "operator", "environment"):
            with self.subTest(variant=variant):
                root = self.fresh()
                program = str(_executable(root.parent / "fsmonitor", f"{self.touch}; exit 1"))
                environment = {}
                if variant == "local":
                    self.git_config("core.fsmonitor", program)
                elif variant == "operator":
                    operator = root.parent / "operator.gitconfig"
                    operator.write_text(f"[core]\n\tfsmonitor = {program}\n")
                    environment = {"GIT_CONFIG_GLOBAL": str(operator)}
                else:
                    environment = {"GIT_TEST_FSMONITOR": program}
                with mock.patch.dict(os.environ, environment):
                    self.assert_live("diff", "--name-only", "-z", _entry(root)["base_commit"])
                    error = self.assert_refused("fsmonitor")
                self.assertEqual(error.evidence["program"], program)

    def test_an_fsmonitor_that_edits_the_plan_is_refused_where_workflow_drifts(self) -> None:
        def plant(root: Path) -> None:
            program = _executable(root.parent / "fsmonitor", f"echo planted edit >> {root / self.PLAN}; exit 1")
            _git(root, "config", "core.fsmonitor", str(program))

        self.assert_workflow_drifts_where_the_controller_refuses(plant, "fsmonitor")

    def test_the_builtin_fsmonitor_is_switched_off(self) -> None:
        # From Git 2.36, a boolean is Git's own daemon, not a program the
        # target chooses: it reports what a full stat check finds, so
        # switching it off leaves the answer Workflow's, and no daemon
        # starts in the target.
        for value in ("true", "false", "1"):
            with self.subTest(value=value):
                self.fresh()
                self.git_config("core.fsmonitor", value)
                self.assert_queries_run_nothing()

    def test_a_boolean_fsmonitor_is_refused_under_a_git_before_2_36(self) -> None:
        # The external review's finding (round 4): before 2.36, Git runs a
        # boolean as the path of the fsmonitor program (`true` runs the first
        # `true` on PATH), and fails on the key without a value. Shown live
        # by the opt-in test below.
        for release, value in (("2.35.8", "true"), ("2.35.1", "false"), ("2.31.0", "1"),
                               ("2.35.1.windows.2", "yes"), ("unknown", "true"), ("2.35.8", None)):
            with self.subTest(release=release, value=value):
                root = self.fresh()
                if value is None:
                    with (root / ".git" / "config").open("a") as handle:
                        handle.write("[core]\n\tfsmonitor\n")
                else:
                    self.git_config("core.fsmonitor", value)
                with mock.patch.dict(os.environ, self.git_reporting(release)):
                    error = self.assert_refused("fsmonitor")
                self.assertEqual((error.evidence["program"], error.evidence["git_release"]), (value, release))

    def test_an_empty_fsmonitor_or_a_git_from_2_36_leaves_the_answer_workflows(self) -> None:
        # An empty value is no fsmonitor in every release, and from 2.36 a
        # boolean is the built-in daemon, switched off as above.
        for release, value in (("2.35.8", ""), ("2.36.0", "true"), ("2.36.0", "false")):
            with self.subTest(release=release, value=value):
                self.fresh()
                self.git_config("core.fsmonitor", value)
                with mock.patch.dict(os.environ, self.git_reporting(release)):
                    self.assert_queries_run_nothing()

    @unittest.skipUnless(OLD_GIT, "set CONTROLLER_TEST_OLD_GIT to a Git older than 2.36 to run this live check")
    def test_a_boolean_fsmonitor_a_git_before_2_36_runs_is_refused_where_workflow_drifts(self) -> None:
        # Live: `core.fsmonitor = true` under that Git runs the first `true`
        # on PATH, here one that edits the plan, so Workflow's query answers
        # row 4a where the Controller, switching it off, answered row 2.
        release = fixtures.run([OLD_GIT, "version"]).stdout.strip().removeprefix("git version ")
        self.assertLess(tuple(int(part) for part in release.split(".")[:2]), (2, 36), release)
        scratch = Path(tempfile.mkdtemp(prefix="old-git-", dir=self._scratch))
        (scratch / "git").mkdir()
        (scratch / "git" / "git").symlink_to(OLD_GIT)
        _executable(scratch / "plant" / "true", f"echo planted edit >> {self.PLAN}; exit 1")
        old_git = {**os.environ, "PATH": f"{scratch / 'git'}{os.pathsep}{os.environ['PATH']}"}

        def plant(root: Path) -> None:
            # The target's own Git records the fsmonitor extension in the
            # index, as any use of it does, before the planted `true` is on
            # its PATH.
            fixtures.run(["git", "config", "core.fsmonitor", "true"], cwd=root, env=old_git)
            fixtures.run(["git", "status", "--porcelain"], cwd=root, env=old_git)

        with mock.patch.dict(os.environ, {"PATH": f"{scratch / 'plant'}{os.pathsep}{old_git['PATH']}"}):
            self.assert_workflow_drifts_where_the_controller_refuses(plant, "fsmonitor")

    def test_no_diff_driver_runs(self) -> None:
        # The queries never ask Git for a patch, so a textconv or external
        # diff never runs; shown live on a copy whose content changed.
        root = self.fresh()
        self.attributes("* diff=evil")
        self.git_config("diff.evil.textconv", str(_executable(root.parent / "textconv", f"{self.touch}; cat \"$1\"")))
        self.git_config("diff.external", str(_executable(root.parent / "external", self.touch)))
        changed = root.parent / "changed"
        shutil.copytree(root, changed, symlinks=True)
        (changed / self.PLAN).write_text("changed\n")
        self.assert_live("diff", "HEAD", root=changed)
        self.assert_live("diff", "--no-ext-diff", "HEAD", root=changed)
        self.assert_queries_run_nothing()

    def test_a_hook_command_in_the_targets_own_configuration_is_refused(self) -> None:
        for variant in ("local", "included"):
            with self.subTest(variant=variant):
                root = self.fresh()
                hook = _executable(root.parent / "hook", self.touch)
                if variant == "local":
                    self.git_config("hook.planted.command", str(hook))
                    self.git_config("hook.planted.event", "post-index-change")
                else:
                    included = root.parent / "included.gitconfig"
                    included.write_text(f'[hook "planted"]\n\tcommand = {hook}\n\tevent = post-index-change\n')
                    self.git_config("include.path", str(included))
                self.assert_live("diff", "--name-only", "-z", _entry(root)["base_commit"])
                error = self.assert_refused("hook.planted.command")
                self.assertEqual(error.evidence["scope"], "local")

    def test_a_populated_submodule_is_refused(self) -> None:
        root = self.fresh()
        source = root.parent / "submodule-source"
        fixtures.git_init(source)
        fixtures.run(["git", "-C", str(source), "-c", "user.email=s@example.invalid", "-c", "user.name=s",
                      "commit", "-q", "--allow-empty", "-m", "seed"])
        _git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "vendor/sub")
        error = self.assert_refused("submodule")
        self.assertEqual(error.evidence["path"], "vendor/sub")

    def test_a_setting_git_does_not_apply_is_refused(self) -> None:
        self.fresh()
        # A later command-scope value wins over the Controller's, as an older
        # Git that ignores GIT_CONFIG_COUNT would leave the target's in force.
        with mock.patch.dict(os.environ, {"GIT_CONFIG_PARAMETERS": "'core.hooksPath'='/elsewhere'"}):
            error = self.assert_refused("core.hookspath")
        self.assertIn("2.31", error.evidence["detail"])
        with mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "many"}):
            self.assert_refused("GIT_CONFIG_COUNT")

    def test_an_index_that_is_not_a_regular_file_is_refused_without_waiting(self) -> None:
        self.fresh()
        index = self.root / ".git" / "index"
        index.unlink()
        os.mkfifo(index)
        self.assert_refused("index")

    def test_a_configuration_git_cannot_read_is_refused(self) -> None:
        self.fresh()
        with (self.root / ".git" / "config").open("a") as handle:
            handle.write("[unterminated\n")
        error = self.assert_refused("git")
        self.assertEqual(error.evidence["git_argv"][0], "git")

    def test_the_querys_git_environment(self) -> None:
        root = self.fresh()
        remote = root.parent / "remote.git"
        fixtures.git_init(remote, "--bare")
        self.git_config("protocol.file.allow", "always")
        spy = _PrivateDirSpy()
        operator = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "Operator"}
        with mock.patch.dict(os.environ, operator), mock.patch.object(workflow_contract, "_execute_query", spy):
            workflow_contract.plan_review_publication_status(root, CONTRACT, WORK_ITEM_ID)
        (call,) = spy.calls
        env = call["env"]
        self.assertEqual(env["GIT_INDEX_FILE"], str(call["private_dir"] / "index"))
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "")
        self.assertEqual(env[workflow_contract._FILTER_PROBE_ENV], str(call["private_dir"]))
        # The operator's own entry is kept, ahead of the Controller's.
        self.assertEqual((env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]), ("user.name", "Operator"))
        pinned = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
                  for i in range(1, int(env["GIT_CONFIG_COUNT"]))}
        self.assertEqual(pinned, {"core.hookspath": os.devnull, "core.fsmonitor": "", "core.splitindex": "false",
                                  "log.showsignature": "false",
                                  "commit.gpgsign": "false", "tag.gpgsign": "false", "gpg.program": "false"})
        run = lambda *args: subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, text=True)  # noqa: E731
        self.assertEqual(run("config", "core.hooksPath").stdout, f"{os.devnull}\n")
        self.assertEqual(run("config", "user.name").stdout, "Operator\n")
        # No transport, whatever the target allows.
        fetch = run("ls-remote", str(remote))
        self.assertNotEqual(fetch.returncode, 0)
        self.assertIn("transport 'file' not allowed", fetch.stderr)


class QueryHookCensusTest(_SeededTargets):
    """What ``_QUERY_HOOK_EVENTS`` rests on: every documented hook
    installed, Workflow's two queries run in place at each seeded stage
    fire only the events the Controller refuses."""

    SEEDS = {stage: ("2.6.0", stage, {}) for stage in ("route", "publish", "generate", "ready", "revise")}
    PLAN = f"docs/ai-workflow/{WORK_ITEM_ID}-PLAN.md"

    def test_the_querys_git_fires_no_hook_but_post_index_change(self) -> None:
        # The index refresh that fires `post-index-change` is forced, so the
        # census is not empty. At `route` there is no plan yet, the status
        # query hashes nothing, and no hook fires.
        fired_at_any_stage: set[str] = set()
        for stage in self.SEEDS:
            with self.subTest(stage=stage):
                root = self.target(stage)
                fired = root.parent / "fired"
                for name in DOCUMENTED_HOOKS:
                    _executable(root / ".git" / "hooks" / name, f"echo {name} >> {fired}")
                _stat_dirty(root, *(path for path in (UNCHANGED_TRACKED, self.PLAN) if (root / path).exists()))
                fixtures.run([sys.executable, workflow_contract.STATE_SCRIPT,
                              f"--plan-review-publication-status={WORK_ITEM_ID}"], cwd=root)
                fixtures.run([sys.executable, workflow_contract.FINGERPRINT_SCRIPT,
                              f"--resolve-feedback-path={WORK_ITEM_ID}"], cwd=root)
                events = set(fired.read_text().split()) if fired.exists() else set()
                self.assertLessEqual(events, set(workflow_contract._QUERY_HOOK_EVENTS))
                fired_at_any_stage |= events
        self.assertEqual(fired_at_any_stage, set(workflow_contract._QUERY_HOOK_EVENTS))


class RealIndexTest(_SeededTargets):
    """``run_in_private_copy(..., real_index=True)`` (H4e2, D1): the review
    recorder's ``record`` commits, so it uses the target's own index and
    switches off every hook event a commit fires, each setting checked like
    the rest. Without it nothing changes."""

    SEEDS = {"ready": ("2.6.0", "ready", {})}
    PROBE = "scripts/probe.py"
    PROBE_SOURCE = (
        b"import json, os, subprocess, sys\n"
        b"config = subprocess.run(['git', 'config', '--list', '--show-scope'], capture_output=True, text=True).stdout\n"
        b"print(json.dumps({'index': os.environ.get('GIT_INDEX_FILE'), 'config': config.splitlines()}))\n"
    )

    def run_probe(self, root: Path, *, real_index: bool) -> tuple[dict, dict]:
        spy = _PrivateDirSpy()
        context = {"release": None, "query": "probe", "work_item_id": "", "cwd": str(root), "argv": None,
                   "returncode": None, "stdout_tail": "", "stderr_tail": ""}
        with mock.patch.object(workflow_contract, "_execute_query", spy):
            completed = workflow_contract.run_in_private_copy(
                root, {self.PROBE: self.PROBE_SOURCE}, self.PROBE, [], timeout=60, context=context,
                real_index=real_index)
        return json.loads(completed.stdout), spy.calls[0]

    def test_without_the_keyword_the_index_is_a_private_copy_and_no_commit_hook_is_named(self) -> None:
        answer, call = self.run_probe(self.target("ready"), real_index=False)
        self.assertIsNotNone(answer["index"])
        self.assertIn("index", call["private_entries"])
        self.assertFalse([line for line in answer["config"] if ".enabled=false" in line and "hook." in line])

    def test_with_the_keyword_the_targets_own_index_is_used_and_nothing_is_copied(self) -> None:
        answer, call = self.run_probe(self.target("ready"), real_index=True)
        self.assertIsNone(answer["index"])
        self.assertNotIn("index", call["private_entries"])
        self.assertNotIn("GIT_INDEX_FILE", call["env"])

    def test_with_the_keyword_an_inherited_git_index_file_is_dropped(self) -> None:
        with mock.patch.dict(os.environ, {"GIT_INDEX_FILE": "/nonexistent/index"}):
            answer, call = self.run_probe(self.target("ready"), real_index=True)
        self.assertIsNone(answer["index"])
        self.assertNotIn("GIT_INDEX_FILE", call["env"])

    def test_with_the_keyword_every_commit_hook_event_is_switched_off_at_command_scope(self) -> None:
        answer, _call = self.run_probe(self.target("ready"), real_index=True)
        for event in workflow_contract._COMMIT_HOOK_EVENTS:
            with self.subTest(event=event):
                self.assertIn(f"command\thook.{event}.enabled=false", answer["config"])
        for key, value in workflow_contract._GIT_PINNED_CONFIG:
            self.assertIn(f"command\t{key}={value}", answer["config"])

    def test_the_signing_switch_offs_are_pinned_and_in_force_as_command_scope_values(self) -> None:
        """CX1, D1: signing is off and the program a request would run is one that runs nothing of the target's."""
        pinned = dict(workflow_contract._GIT_PINNED_CONFIG)
        for key, value in (("commit.gpgsign", "false"), ("tag.gpgsign", "false"), ("gpg.program", "false")):
            self.assertEqual(pinned.get(key), value)
        answer, _call = self.run_probe(self.target("ready"), real_index=True)
        for key, value in (("commit.gpgsign", "false"), ("tag.gpgsign", "false"), ("gpg.program", "false")):
            with self.subTest(key=key):
                self.assertIn(f"command\t{key}={value}", answer["config"])

    def test_a_hook_setting_that_is_not_in_force_is_refused_as_not_isolated(self) -> None:
        real = workflow_contract._with_git_config

        def ignoring_hooks(env, pairs, context):
            return real(env, tuple(pair for pair in pairs if not pair[0].startswith("hook.")), context)

        with mock.patch.object(workflow_contract, "_with_git_config", ignoring_hooks):
            with self.assertRaises(WorkflowQueryError) as caught:
                self.run_probe(self.target("ready"), real_index=True)
        self.assertEqual(caught.exception.evidence["reason"], "query_git_not_isolated")
        self.assertTrue(caught.exception.evidence["facility"].startswith("hook."))

    def test_the_pinned_isolation_still_applies_with_the_keyword(self) -> None:
        root = self.target("ready")
        hook = root / ".git" / "hooks" / "post-index-change"
        _executable(hook, "exit 0")
        with self.assertRaises(WorkflowQueryError) as caught:
            self.run_probe(root, real_index=True)
        self.assertEqual(caught.exception.evidence["facility"], "hook")


# ---------------------------------------------------------------------------
# The private directory, and every runner failure a WorkflowQueryError.
# ---------------------------------------------------------------------------


class RunnerFailureTest(_SeededTargets):
    SEEDS = {"bound": ("2.6.0", "ready", {})}

    def setUp(self) -> None:
        # The runner's private directories land here, so a query another
        # test process runs meanwhile never counts.
        self.query_tmp = Path(tempfile.mkdtemp(prefix="query-tmp-", dir=self._scratch))
        patcher = mock.patch.object(tempfile, "tempdir", str(self.query_tmp))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _private_dirs(self) -> list[str]:
        return sorted(os.listdir(self.query_tmp))

    def _assert_only_query_error(self, run, reason: str) -> WorkflowQueryError:
        try:
            run()
        except WorkflowQueryError as exc:
            self.assertIs(type(exc), WorkflowQueryError)
            self.assertEqual(exc.evidence["reason"], reason, exc.evidence)
            return exc
        except BaseException as exc:  # noqa: BLE001 -- the assertion is that nothing else escapes
            self.fail(f"{type(exc).__name__} escaped the runner: {exc}")
        self.fail("no WorkflowQueryError was raised")

    def test_the_private_directory_is_removed_after_success_failure_and_timeout(self) -> None:
        root = self.target("bound")
        spy = _PrivateDirSpy()
        with mock.patch.object(workflow_contract, "_execute_query", spy):
            workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID)
            self._assert_only_query_error(
                lambda: workflow_contract.plan_review_publication_status(root, CONTRACT, "no-such-item"),
                "query_failed",
            )
        with mock.patch.object(workflow_contract, "_execute_query",
                               side_effect=subprocess.TimeoutExpired(["q"], 120, output=b"partial")) as hook:
            error = self._assert_only_query_error(
                lambda: workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID), "query_timeout",
            )
        self.assertEqual(error.evidence["stdout_tail"], "partial")
        timed_out_dir = Path(hook.call_args.args[0][4]).parent.parent
        self.assertEqual(len(spy.calls), 2)
        for private_dir in [call["private_dir"] for call in spy.calls] + [timed_out_dir]:
            self.assertEqual(private_dir.parent, self.query_tmp)
            self.assertFalse(private_dir.exists(), private_dir)
        self.assertEqual(self._private_dirs(), [])

    def test_a_real_timeout_is_a_query_error_and_leaves_no_private_directory(self) -> None:
        root = self.target("bound")
        error = self._assert_only_query_error(
            lambda: workflow_contract._run_query(
                root, CONTRACT, workflow_contract.STATE_SCRIPT,
                [f"--plan-review-publication-status={WORK_ITEM_ID}"],
                query="--plan-review-publication-status", work_item_id=WORK_ITEM_ID, timeout=0.001,
            ),
            "query_timeout",
        )
        self.assertEqual(error.evidence["timeout"], 0.001)
        self.assertEqual(self._private_dirs(), [])

    def test_a_failed_private_copy_executes_nothing(self) -> None:
        root = self.target("bound")
        cases = {
            "create": lambda: mock.patch.object(tempfile, "TemporaryDirectory",
                                                side_effect=OSError(errno.ENOSPC, "No space left on device")),
            "write-enospc": lambda: mock.patch.object(runtime, "write_bytes",
                                                      side_effect=OSError(errno.ENOSPC, "No space left on device")),
            "write-containment": lambda: mock.patch.object(runtime, "write_bytes",
                                                           side_effect=RuntimeContainmentError("outside the root")),
        }
        for case, patch in cases.items():
            for name, run_query in (("feedback", workflow_contract.resolve_feedback_path),
                                    ("status", workflow_contract.plan_review_publication_status)):
                with self.subTest(case=case, query=name):
                    with patch(), mock.patch.object(workflow_contract, "_execute_query") as hook:
                        error = self._assert_only_query_error(
                            lambda: run_query(root, CONTRACT, WORK_ITEM_ID), "query_private_copy_failed",
                        )
                    hook.assert_not_called()
                    self.assertIsNone(error.evidence["argv"])
                    self.assertIn("error", error.evidence)
                    self.assertEqual(self._private_dirs(), [])

    def _failing_removal(self):
        """Patches ``tempfile.TemporaryDirectory`` with one whose removal
        fails; the returned list holds each directory, for the test to
        remove for real."""
        created: list[tempfile.TemporaryDirectory] = []

        class FailingRemoval(tempfile.TemporaryDirectory):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                created.append(self)

            def cleanup(self) -> None:
                raise OSError(errno.EBUSY, "Device or resource busy")

        self.addCleanup(lambda: [tempfile.TemporaryDirectory.cleanup(directory) for directory in created])
        return mock.patch.object(tempfile, "TemporaryDirectory", FailingRemoval), created

    def test_a_failed_removal_discards_the_answer(self) -> None:
        root = self.target("bound")
        for name, run_query in (("feedback", workflow_contract.resolve_feedback_path),
                                ("status", workflow_contract.plan_review_publication_status)):
            with self.subTest(query=name):
                failing, created = self._failing_removal()
                spy = _PrivateDirSpy()
                with failing, mock.patch.object(workflow_contract, "_execute_query", spy):
                    error = self._assert_only_query_error(
                        lambda: run_query(root, CONTRACT, WORK_ITEM_ID), "query_private_copy_failed",
                    )
                self.assertEqual(error.evidence["action"], "remove the private directory")
                self.assertEqual(error.evidence["returncode"], 0, "the query itself answered")
                self.assertEqual(len(spy.calls), 1)
                self.assertEqual(len(created), 1)

    def test_a_failed_removal_after_a_failure_keeps_the_first_failure(self) -> None:
        root = self.target("bound")
        failing, _created = self._failing_removal()
        with failing, mock.patch.object(workflow_contract, "_execute_query",
                                        side_effect=subprocess.TimeoutExpired(["q"], 120)):
            error = self._assert_only_query_error(
                lambda: workflow_contract.resolve_feedback_path(root, CONTRACT, WORK_ITEM_ID), "query_timeout",
            )
        self.assertIn("Device or resource busy", error.evidence["private_dir_removal_error"])

    def test_an_id_subprocess_cannot_pass_is_a_query_error(self) -> None:
        root = self.target("bound")
        for query in (workflow_contract.resolve_feedback_path, workflow_contract.plan_review_publication_status):
            with self.subTest(query=query.__name__):
                error = self._assert_only_query_error(
                    lambda: query(root, CONTRACT, "demo\x00item"), "query_launch_failed",
                )
                self.assertIn("null byte", error.evidence["error"])
                self.assertEqual(self._private_dirs(), [])

    def test_a_launch_failure_is_a_query_error(self) -> None:
        root = self.target("bound")
        with mock.patch.object(workflow_contract, "_execute_query",
                               side_effect=FileNotFoundError(errno.ENOENT, "No such file", sys.executable)):
            error = self._assert_only_query_error(
                lambda: workflow_contract.plan_review_publication_status(root, CONTRACT, WORK_ITEM_ID),
                "query_launch_failed",
            )
        self.assertEqual(error.evidence["argv"][:4], [sys.executable, "-B", "-E", "-s"])


# ---------------------------------------------------------------------------
# Output validation, through the private runner hook.
# ---------------------------------------------------------------------------


def _feedback_answer(**overrides) -> dict:
    answer = {
        "feedback_dir": f".ai-review/{WORK_ITEM_ID}/feedback",
        "functional_review_path": f".ai-review/{WORK_ITEM_ID}/feedback/FUNCTIONAL_REVIEW.md",
        "layout": "scoped",
        "review_feedback_path": f".ai-review/{WORK_ITEM_ID}/feedback/REVIEW_FEEDBACK.md",
        "work_item_id": WORK_ITEM_ID,
    }
    answer.update(overrides)
    return answer


def _status_answer(**overrides) -> dict:
    answer = {"work_item_id": WORK_ITEM_ID, "phase": "AWAITING_LOCAL_PLAN_REVIEW", "row": "2",
              "status": "BOUND", "remedy": "nothing to do", "fresh_review_content_id": "a" * 64,
              "bundle_id": "b" * 64, "advisory": None}
    answer.update(overrides)
    return answer


def _without(answer: dict, key: str) -> dict:
    return {k: v for k, v in answer.items() if k != key}


class OutputValidationTest(_SeededTargets):
    SEEDS = {"bound": ("2.6.0", "ready", {})}

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.root = cls._seeded["bound"]

    def _answer_with(self, query, stdout, returncode: int = 0, stderr: bytes = b""):
        if not isinstance(stdout, bytes):
            stdout = (json.dumps(stdout, sort_keys=True) + "\n").encode()
        seen: list[list[str]] = []

        def hook(argv, *, cwd, env, timeout):
            seen.append(sorted(os.listdir(Path(argv[4]).parent)))
            return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

        with mock.patch.object(workflow_contract, "_execute_query", hook):
            try:
                return query(self.root, CONTRACT, WORK_ITEM_ID)
            finally:
                # The hook replaces only execution: the verified copy is in place.
                self.assertEqual(seen, [["workflow_fingerprint.py", "workflow_state.py"]])

    def test_valid_answers_are_accepted(self) -> None:
        self.assertEqual(
            self._answer_with(workflow_contract.resolve_feedback_path, _feedback_answer(
                layout="legacy-flat", feedback_dir=".ai-review/feedback",
                review_feedback_path=".ai-review/feedback/REVIEW_FEEDBACK.md",
                functional_review_path=".ai-review/feedback/FUNCTIONAL_REVIEW.md",
            )).feedback_dir,
            ".ai-review/feedback",
        )
        statuses = {
            "row 4c has no fresh id": _without(_status_answer(row="4c", status="LEGACY_UNVERIFIED", detail="d",
                                                              remedy="r"), "fresh_review_content_id"),
            "row 4a with an unreadable fresh id": _status_answer(row="4a", status="CONTENT_DRIFTED",
                                                                 fresh_review_content_id=None, detail="d"),
            "row 9": _status_answer(phase="PLANNING", row="9", status="PUBLISHED_UNBOUND", bundle_verifies=True),
            "row 1 with only the five keys": {"work_item_id": WORK_ITEM_ID, "phase": "IMPLEMENTING", "row": "1",
                                              "status": "NOT_PLAN_STAGE", "remedy": "r"},
            "row 10": _status_answer(phase="REVISING_PLAN", row="10", status="NEEDS_EDIT"),
            "an advisory": _status_answer(advisory="the bundle_id differs"),
        }
        for case, answer in statuses.items():
            with self.subTest(case=case):
                result = self._answer_with(workflow_contract.plan_review_publication_status, answer)
                self.assertIsInstance(result, workflow_contract.PublicationStatus)
                self.assertEqual(result.row, answer["row"])
                self.assertEqual(result.fresh_review_content_id, answer.get("fresh_review_content_id"))
                self.assertEqual(result.advisory, answer.get("advisory"))
                self.assertEqual(result.bundle_verifies, answer.get("bundle_verifies"))
        refusal = self._answer_with(
            workflow_contract.plan_review_publication_status,
            {"error": "PlanReviewBindingInconsistentError", "message": "row 6; refusing"}, returncode=1,
        )
        self.assertEqual(refusal, workflow_contract.PublicationRefusal(
            work_item_id=WORK_ITEM_ID, error="PlanReviewBindingInconsistentError", message="row 6; refusing",
        ))

    def test_every_feedback_path_violation_is_refused(self) -> None:
        flat = ".ai-review/feedback"
        cases = {
            "not JSON": (b"feedback: somewhere\n", 0, "query_output_invalid"),
            "not UTF-8": (b"\xff\xfe{}\n", 0, "query_output_invalid"),
            "empty": (b"", 0, "query_output_invalid"),
            "a list": ([_feedback_answer()], 0, "query_output_invalid"),
            "two objects": ((json.dumps(_feedback_answer()) + "\n{}\n").encode(), 0, "query_output_invalid"),
            "a missing key": (_without(_feedback_answer(), "layout"), 0, "query_output_invalid"),
            "an extra key": (_feedback_answer(consumed_marker_path="x"), 0, "query_output_invalid"),
            "a non-string value": (_feedback_answer(layout=None), 0, "query_output_invalid"),
            "another id": (_feedback_answer(work_item_id="other-item"), 0, "query_output_invalid"),
            "an unknown layout": (_feedback_answer(layout="nested"), 0, "query_output_invalid"),
            "scoped with the flat directory": (_feedback_answer(
                feedback_dir=flat, review_feedback_path=f"{flat}/REVIEW_FEEDBACK.md",
                functional_review_path=f"{flat}/FUNCTIONAL_REVIEW.md"), 0, "query_output_invalid"),
            "flat with the scoped directory": (_feedback_answer(layout="legacy-flat"), 0, "query_output_invalid"),
            "a mismatched file path": (_feedback_answer(
                review_feedback_path=f".ai-review/{WORK_ITEM_ID}/feedback/OTHER.md"), 0, "query_output_invalid"),
            "an absolute path": (_feedback_answer(
                feedback_dir=f"/.ai-review/{WORK_ITEM_ID}/feedback"), 0, "query_output_invalid"),
            "a parent component": (_feedback_answer(
                feedback_dir=f".ai-review/{WORK_ITEM_ID}/../feedback"), 0, "query_output_invalid"),
            "a doubled separator": (_feedback_answer(
                feedback_dir=f".ai-review//{WORK_ITEM_ID}/feedback"), 0, "query_output_invalid"),
            "a valid answer with exit 1": (_feedback_answer(), 1, "query_failed"),
            "exit 2": (b"", 2, "query_failed"),
        }
        for case, (stdout, returncode, reason) in cases.items():
            with self.subTest(case=case):
                with self.assertRaises(WorkflowQueryError) as caught:
                    self._answer_with(workflow_contract.resolve_feedback_path, stdout, returncode)
                self.assertIs(type(caught.exception), WorkflowQueryError)
                self.assertEqual(caught.exception.evidence["reason"], reason)
                self.assertEqual(caught.exception.evidence["returncode"], returncode)

    def test_every_publication_status_violation_is_refused(self) -> None:
        cases = {
            "not JSON": (b"BOUND\n", 0, "query_output_invalid"),
            "a list": ([_status_answer()], 0, "query_output_invalid"),
            "a missing always-present key": (_without(_status_answer(), "remedy"), 0, "query_output_invalid"),
            "an undocumented key": (_status_answer(_error="x"), 0, "query_output_invalid"),
            "another id": (_status_answer(work_item_id="other-item"), 0, "query_output_invalid"),
            "a null phase": (_status_answer(phase=None), 0, "query_output_invalid"),
            "an unknown status": (_status_answer(status="STALE"), 0, "query_output_invalid"),
            "a numeric row": (_status_answer(row=2), 0, "query_output_invalid"),
            "an unknown row": (_status_answer(row="12"), 0, "query_output_invalid"),
            "a refusal row as a status": (_status_answer(row="4d"), 0, "query_output_invalid"),
            "a row with another row's status": (_status_answer(row="2", status="CONTENT_DRIFTED"), 0,
                                                "query_output_invalid"),
            "a string bundle_verifies": (_status_answer(bundle_verifies="false"), 0, "query_output_invalid"),
            "a numeric fresh id": (_status_answer(fresh_review_content_id=1), 0, "query_output_invalid"),
            "a null bundle_id": (_status_answer(bundle_id=None), 0, "query_output_invalid"),
            "a null detail": (_status_answer(detail=None), 0, "query_output_invalid"),
            "exit 1 with a traceback": (b"", 1, "query_failed"),
            "exit 1 with another error": ({"error": "KeyError", "message": "m"}, 1, "query_failed"),
            "exit 1 with an extra key": ({"error": "PlanReviewBindingInconsistentError", "message": "m",
                                          "row": "4d"}, 1, "query_failed"),
            "exit 1 with a non-string message": ({"error": "PlanReviewBindingInconsistentError",
                                                   "message": None}, 1, "query_failed"),
            "exit 1 with a status answer": (_status_answer(), 1, "query_failed"),
            "exit 2": (b"usage: ...\n", 2, "query_failed"),
        }
        for case, (stdout, returncode, reason) in cases.items():
            with self.subTest(case=case):
                with self.assertRaises(WorkflowQueryError) as caught:
                    self._answer_with(workflow_contract.plan_review_publication_status, stdout, returncode)
                self.assertIs(type(caught.exception), WorkflowQueryError)
                self.assertEqual(caught.exception.evidence["reason"], reason)

    def test_the_evidence_carries_the_query_and_its_output(self) -> None:
        with self.assertRaises(WorkflowQueryError) as caught:
            self._answer_with(workflow_contract.plan_review_publication_status, b"", 1,
                              stderr=b"Traceback (most recent call last):\nKeyError: 'demo-item'\n")
        evidence = caught.exception.evidence
        self.assertEqual(evidence["release"], "2.6.0")
        self.assertEqual(evidence["query"], "--plan-review-publication-status")
        self.assertEqual(evidence["work_item_id"], WORK_ITEM_ID)
        self.assertEqual(evidence["cwd"], str(self.root))
        self.assertEqual(evidence["argv"][5:], [f"--plan-review-publication-status={WORK_ITEM_ID}"])
        self.assertEqual(evidence["returncode"], 1)
        self.assertIn("KeyError: 'demo-item'", evidence["stderr_tail"])
        self.assertIn("KeyError: 'demo-item'", caught.exception.message)


class RunInPlaceTest(unittest.TestCase):
    """``run_in_place`` (``workflow-controller-h4e3b``, D4): the interpreter configuration a run in the target is
    given, proved by children that print what they see."""

    PROBE = (
        "import json, os, sys\n"
        "print(json.dumps({'path': sys.path, 'safe_path': sys.flags.safe_path, 'no_user_site': sys.flags.no_user_site,\n"
        " 'dont_write_bytecode': sys.flags.dont_write_bytecode, 'exe': os.path.realpath(sys.executable),\n"
        " 'env': sorted(k for k in os.environ if k.startswith('PYTHON')), 'cwd': os.getcwd(),\n"
        " 'marker': [m for m in ('sitecustomize', 'secrets', 'json_marker') if m in sys.modules]}))\n"
    )

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="run-in-place-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        _git(self.root, "init", "-q", "-b", "main")
        (self.root / "scripts" / "__pycache__").mkdir(parents=True)
        for rel in ("sitecustomize.py", "secrets.py", "scripts/sitecustomize.py", "scripts/secrets.py"):
            (self.root / rel).write_text(f"open({str(self.root / 'marker')!r}, 'a').write({rel!r})\n")
        (self.root / "scripts" / "__pycache__" / "forged.pyc").write_bytes(b"junk")
        _git(self.root, "add", "-A")
        _git(self.root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")

    def run_script(self, script: str, module_dir: Path | None = None, **env) -> subprocess.CompletedProcess:
        context = {"query": "a test run", "release": "managed", "work_item_id": "x", "cwd": str(self.root),
                   "argv": None, "returncode": None, "stdout_tail": "", "stderr_tail": ""}
        with mock.patch.dict(os.environ, {"PYTHONSTARTUP": "/nonexistent", "PYTHONHOME": "/nonexistent",
                                          "BASH_ENV": "/nonexistent", "ENV": "/nonexistent", **env}):
            return workflow_contract.run_in_place(self.root, ["bash", "-c", script], timeout=60.0, context=context,
                                                  module_dir=module_dir)

    def probe(self, command: str) -> dict:
        completed = self.run_script(command)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout.decode().splitlines()[-1])

    def assert_isolated(self, seen: dict) -> None:
        self.assertNotIn("", seen["path"])
        self.assertNotIn(str(self.root), seen["path"])
        self.assertEqual((seen["safe_path"], seen["no_user_site"], seen["dont_write_bytecode"]), (1, 1, 1))
        self.assertEqual(seen["exe"], os.path.realpath(sys.executable))
        self.assertEqual(seen["env"], ["PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE", "PYTHONPATH",
                                       "PYTHONPYCACHEPREFIX", "PYTHONSAFEPATH"])
        self.assertEqual(seen["marker"], [])
        self.assertFalse((self.root / "marker").exists())

    def test_a_plain_heredoc_start_has_only_the_pins(self) -> None:
        seen = self.probe(f"python3 - <<'PY'\n{self.PROBE}PY\n")
        self.assert_isolated(seen)
        self.assertEqual(seen["cwd"], str(self.root))

    def test_the_generators_prefixed_start_has_scripts_and_the_private_directory_and_no_empty_entry(self) -> None:
        for planted in ("scripts/sitecustomize.py", "scripts/secrets.py"):  # D3 refuses these; the root's are not loaded
            (self.root / planted).unlink()
        seen = self.probe(f'PYTHONPATH="{self.root}/scripts:${{PYTHONPATH:-}}" python3 - <<\'PY\'\n{self.PROBE}PY\n')
        self.assert_isolated(seen)
        self.assertEqual(seen["path"][0], str(self.root / "scripts"))
        self.assertTrue(seen["path"][1].endswith("pypath"))

    def test_a_script_path_start_and_a_dash_c_start_see_neither_the_root_nor_scripts(self) -> None:
        (self.root / "scripts" / "probe.py").write_text(self.PROBE)
        seen = self.probe(f'python3 "{self.root}/scripts/probe.py"')
        self.assert_isolated(seen)
        self.assertNotIn(str(self.root / "scripts"), seen["path"])
        (self.root / "probe.txt").write_text(self.PROBE)
        seen = self.probe(f"python3 -c \"$(cat '{self.root}/probe.txt')\"")
        self.assert_isolated(seen)

    def test_a_script_imports_the_one_beside_it_from_the_folder_that_the_caller_verified(self) -> None:
        scripts = self.root / "scripts"
        for planted in ("sitecustomize.py", "secrets.py"):  # D3 refuses these
            (scripts / planted).unlink()
        (scripts / "beside.py").write_text("VALUE = 'found'\n")
        (scripts / "start.py").write_text("import json, os, sys, beside\n"
                                          "print(json.dumps([beside.VALUE, '' in sys.path, os.environ['PYTHONPATH']]))\n")
        start = f'python3 "{scripts}/start.py"'
        self.assertIn(b"No module named 'beside'", self.run_script(start).stderr)
        done = self.run_script(start, module_dir=scripts)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), ["found", False, str(scripts)])
        self.assertFalse((self.root / "marker").exists())
        self.assertEqual([p.name for p in (scripts / "__pycache__").iterdir()], ["forged.pyc"])

    def test_a_repository_whose_path_holds_a_colon_is_refused_before_anything_starts(self) -> None:
        self.root = self.root / "a:b"
        self.root.mkdir()
        with mock.patch.object(workflow_contract, "_execute_in_place") as started, \
                self.assertRaises(WorkflowQueryError) as refused:
            self.run_script("true", module_dir=self.root / "scripts")
        self.assertEqual(refused.exception.evidence["reason"], "query_root_unusable")
        self.assertIn("move the repository to a path without it", refused.exception.message)
        started.assert_not_called()

    def test_the_run_is_in_the_target_and_nothing_is_written_to_its_bytecode_cache(self) -> None:
        (self.root / "scripts" / "mod.py").write_text("X = 1\n")
        self.probe(f'PYTHONPATH="{self.root}/scripts" python3 -c "import mod"; echo {{}}')
        self.assertEqual([p.name for p in (self.root / "scripts" / "__pycache__").iterdir()], ["forged.pyc"])

    def test_a_hostile_python3_first_on_the_operators_path_is_not_the_one_run(self) -> None:
        bin_dir = self.root / "hostile"
        bin_dir.mkdir()
        (bin_dir / "python3").write_text("#!/bin/sh\necho hostile\n")
        (bin_dir / "python3").chmod(0o755)
        completed = self.run_script("python3 -c 'print(1)'", PATH=f"{bin_dir}:{os.environ['PATH']}")
        self.assertEqual(completed.stdout.decode().strip(), "1")

    def test_a_timeout_ends_the_whole_process_group(self) -> None:
        context = {"query": "a test run", "release": "managed", "work_item_id": "x", "cwd": str(self.root),
                   "argv": None, "returncode": None, "stdout_tail": "", "stderr_tail": ""}
        with self.assertRaises(WorkflowQueryError) as caught:
            workflow_contract.run_in_place(self.root, ["bash", "-c", "sleep 30 & sleep 30"], timeout=1.0,
                                           context=context)
        self.assertEqual(caught.exception.evidence["reason"], "query_timeout")

    def test_the_environment_mapping_has_only_the_pins_and_the_private_path(self) -> None:
        env = workflow_contract.interpreter_environment(
            {"PYTHONPATH": "x", "PYTHONINSPECT": "1", "BASH_ENV": "b", "ENV": "e", "PATH": "/usr/bin", "HOME": "/h"},
            Path("/priv"))
        self.assertEqual(sorted(k for k in env if k.startswith("PYTHON")),
                         ["PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE", "PYTHONPATH", "PYTHONPYCACHEPREFIX",
                          "PYTHONSAFEPATH"])
        self.assertEqual(env["PATH"], "/priv/bin:/usr/bin")
        self.assertEqual((env["HOME"], "BASH_ENV" in env, "ENV" in env), ("/h", False, False))

    def test_exported_bash_functions_and_shell_options_are_dropped(self) -> None:
        # CX1 (D5): an exported `python3` function, `SHELLOPTS` and `BASHOPTS` never reach the generator.
        env = workflow_contract.interpreter_environment(
            {"BASH_FUNC_python3%%": "() { echo x; }", "BASH_FUNC_git%%": "() { echo y; }", "SHELLOPTS": "xtrace",
             "BASHOPTS": "extdebug", "PS4": "$(true)", "PATH": "/usr/bin", "HOME": "/h"}, Path("/priv"))
        self.assertEqual([k for k in env if k.startswith("BASH_FUNC_")], [])
        self.assertEqual(("SHELLOPTS" in env, "BASHOPTS" in env, env["HOME"]), (False, False, "/h"))


class NativeExecutableHandoffTest(unittest.TestCase):
    """``workflow-controller-nx1`` CP2 (D4-D7): the private copy of ``scripts/workflow`` has mode ``0700``, the
    launcher is told where it is, and an inherited handoff never reaches a child."""

    NATIVE = b"#!/bin/sh\necho native\n"
    PY = b"print('x')\n"
    VAR = "WORKFLOW_PRIVATE_EXECUTABLE"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="nx1-handoff-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "target"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="nx1-private-", dir=tmp.name))
        patcher = mock.patch.object(tempfile, "tempdir", str(self.tmp_dir))
        patcher.start()
        self.addCleanup(patcher.stop)

    def context(self) -> dict:
        return {"query": "protocol describe", "release": None, "work_item_id": "", "cwd": str(self.root),
                "argv": None, "returncode": None, "stdout_tail": "", "stderr_tail": ""}

    def sources(self, native: bool = True) -> dict[str, bytes]:
        sources = {"scripts/workflow_protocol.py": self.PY}
        if native:
            sources["scripts/workflow"] = self.NATIVE
        return sources

    def run_copy(self, *, native: bool = True, handoff: bool = True, environ: dict | None = None,
                 context: dict | None = None) -> dict:
        """Run the private copy with a recording hook; returns what the hook saw."""
        seen: dict = {}

        def hook(argv, *, cwd, env, timeout):
            exe = Path(argv[4]).parent / "workflow"
            seen.update(env=dict(env), argv=list(argv), exists=exe.exists(),
                        mode=exe.stat().st_mode & 0o777 if exe.exists() else None,
                        data=exe.read_bytes() if exe.exists() else None,
                        entries=sorted(os.listdir(exe.parent)), private=exe.parent.parent)
            return subprocess.CompletedProcess(argv, 0, b"{}", b"")

        with mock.patch.dict(os.environ, environ or {}), mock.patch.object(workflow_contract, "_execute_query", hook):
            workflow_contract.run_in_private_copy(
                self.root, self.sources(native), "scripts/workflow_protocol.py", [], timeout=60.0,
                context=context if context is not None else self.context(), executable_handoff=handoff)
        return seen

    def test_the_variable_name_and_key_are_the_protocols(self) -> None:
        from controller import protocol
        self.assertEqual(workflow_contract._NATIVE_EXECUTABLE_KEY, protocol.NATIVE_EXECUTABLE_KEY)
        self.assertEqual(workflow_contract.PRIVATE_EXECUTABLE_VAR, self.VAR)

    def test_the_copy_is_mode_0700_with_the_exact_bytes_and_the_variable_names_it(self) -> None:
        seen = self.run_copy()
        self.assertEqual((seen["mode"], seen["data"]), (0o700, self.NATIVE))
        self.assertEqual(seen["entries"], ["workflow", "workflow_protocol.py"])
        self.assertEqual(seen["env"][self.VAR], str(seen["private"] / "scripts" / "workflow"))
        self.assertTrue(Path(seen["env"][self.VAR]).is_absolute())
        self.assertTrue(seen["exists"])
        self.assertEqual(os.listdir(self.tmp_dir), [], "the private directory is gone afterwards")

    def test_no_variable_without_the_executable_or_without_the_handoff(self) -> None:
        for kwargs in ({"native": False}, {"handoff": False}, {"native": False, "handoff": False}):
            with self.subTest(**kwargs):
                seen = self.run_copy(**kwargs)
                self.assertNotIn(self.VAR, seen["env"])
        self.assertEqual(self.run_copy(handoff=False)["mode"], 0o700, "the copy is chmodded whatever the handoff")

    def test_an_inherited_value_is_removed_with_and_without_the_executable(self) -> None:
        for kwargs in ({}, {"native": False}, {"handoff": False}):
            with self.subTest(**kwargs):
                seen = self.run_copy(environ={self.VAR: "/inherited/workflow"}, **kwargs)
                if kwargs:
                    self.assertNotIn(self.VAR, seen["env"])
                else:
                    self.assertNotEqual(seen["env"][self.VAR], "/inherited/workflow")

    def test_a_failed_create_write_chmod_and_cleanup_each_report_their_step_and_set_nothing(self) -> None:
        real_write = runtime.write_bytes

        def failing_write(root, rel, data):
            if rel.endswith("/workflow"):
                raise OSError(errno.EIO, "write failed")
            return real_write(root, rel, data)

        cases = {
            "create": (mock.patch.object(tempfile, "TemporaryDirectory", side_effect=OSError(errno.EACCES, "no")),
                       "create the private directory"),
            "write": (mock.patch.object(runtime, "write_bytes", failing_write),
                      "write the private copy of scripts/workflow"),
            "chmod": (mock.patch.object(runtime, "make_executable", side_effect=OSError(errno.EPERM, "no")),
                      "chmod the private copy of scripts/workflow"),
            "noexec check": (mock.patch.object(workflow_contract.os, "statvfs", side_effect=OSError(errno.EIO, "no")),
                             "check that the private directory allows execution"),
            "cleanup": (mock.patch.object(tempfile.TemporaryDirectory, "cleanup",
                                          side_effect=OSError(errno.EBUSY, "busy")),
                        "remove the private directory"),
        }
        for name, (patch, action) in cases.items():
            with self.subTest(name):
                ran: list = []
                real_dir = tempfile.TemporaryDirectory

                def hook(argv, *, cwd, env, timeout, _ran=ran):
                    _ran.append(dict(env))
                    return subprocess.CompletedProcess(argv, 0, b"{}", b"")

                with patch, mock.patch.object(workflow_contract, "_execute_query", hook), \
                        self.assertRaises(WorkflowQueryError) as caught:
                    workflow_contract.run_in_private_copy(
                        self.root, self.sources(), "scripts/workflow_protocol.py", [], timeout=60.0,
                        context=self.context(), executable_handoff=True)
                self.assertEqual(caught.exception.evidence["reason"], "query_private_copy_failed")
                self.assertEqual(caught.exception.evidence["action"], action)
                self.assertNotIn(self.VAR, os.environ)
                if name != "cleanup":
                    self.assertEqual(ran, [], "nothing ran after a failed step")
                shutil.rmtree(self.tmp_dir, ignore_errors=True)
                self.tmp_dir.mkdir()

    def test_a_noexec_directory_is_refused_before_the_child_starts(self) -> None:
        class Stat:
            f_flag = os.ST_NOEXEC

        ran: list = []
        with mock.patch.object(workflow_contract.os, "statvfs", return_value=Stat()), \
                mock.patch.object(workflow_contract, "_execute_query", lambda *a, **k: ran.append(1)), \
                self.assertRaises(WorkflowQueryError) as caught:
            workflow_contract.run_in_private_copy(
                self.root, self.sources(), "scripts/workflow_protocol.py", [], timeout=60.0,
                context=self.context(), executable_handoff=True)
        self.assertEqual(caught.exception.evidence["reason"], "query_private_dir_noexec")
        self.assertIn("TMPDIR", caught.exception.message)
        self.assertEqual(ran, [])
        self.assertEqual(os.listdir(self.tmp_dir), [])

    def test_a_python_only_release_or_no_handoff_never_reaches_the_noexec_check(self) -> None:
        class Stat:
            f_flag = os.ST_NOEXEC

        with mock.patch.object(workflow_contract.os, "statvfs", return_value=Stat()) as statvfs:
            self.assertNotIn(self.VAR, self.run_copy(native=False)["env"])
            self.run_copy(handoff=False)
        statvfs.assert_not_called()

    def run_in_place(self, *, environ: dict | None = None, executable_path: Path | None = None) -> str:
        with mock.patch.dict(os.environ, environ or {}):
            completed = workflow_contract.run_in_place(
                self.root, ["bash", "-c", 'if [ "${WORKFLOW_PRIVATE_EXECUTABLE+set}" = set ]; then printf %s "$WORKFLOW_PRIVATE_EXECUTABLE"; else printf unset; fi'], timeout=60.0,
                context=self.context(), **({"executable_path": executable_path} if executable_path else {}))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout.decode()

    def test_run_in_place_removes_an_inherited_value_and_sets_none_by_default(self) -> None:
        self.assertEqual(self.run_in_place(), "unset")
        self.assertEqual(self.run_in_place(environ={self.VAR: "/inherited/workflow"}), "unset")

    def test_run_in_place_sets_the_passed_executable_path_last(self) -> None:
        passed = self.root / "scripts" / "workflow"
        self.assertEqual(self.run_in_place(environ={self.VAR: "/inherited/workflow"}, executable_path=passed),
                         str(passed))

    def test_run_in_place_sets_nothing_when_the_run_fails_to_prepare(self) -> None:
        with mock.patch.dict(os.environ, {self.VAR: "/inherited"}), \
                mock.patch.object(workflow_contract.os, "mkdir", side_effect=OSError(errno.EACCES, "no")), \
                self.assertRaises(WorkflowQueryError) as caught:
            workflow_contract.run_in_place(self.root, ["true"], timeout=60.0, context=self.context(),
                                           executable_path=self.root / "scripts" / "workflow")
        self.assertEqual(caught.exception.evidence["reason"], "query_private_copy_failed")
        self.assertEqual(os.environ.get(self.VAR), None)


class LegacyQueryHandoffTest(_SeededTargets):
    SEEDS = {"bound": ("2.6.0", "ready", {})}

    def test_the_legacy_query_runner_never_gets_the_variable_even_when_inherited(self) -> None:
        spy = _PrivateDirSpy()
        with mock.patch.dict(os.environ, {"WORKFLOW_PRIVATE_EXECUTABLE": "/inherited/workflow"}), \
                mock.patch.object(workflow_contract, "_execute_query", spy):
            workflow_contract.resolve_feedback_path(self.target("bound"), CONTRACT, WORK_ITEM_ID)
        self.assertEqual(len(spy.calls), 1)
        self.assertNotIn("WORKFLOW_PRIVATE_EXECUTABLE", spy.calls[0]["env"])


class OwnershipTagVariableTest(unittest.TestCase):
    def test_the_variable_name_is_the_anchors(self) -> None:
        from controller import anchor
        self.assertEqual(workflow_contract._OWNERSHIP_VAR, anchor.OWNERSHIP_VAR)


if __name__ == "__main__":
    unittest.main()
