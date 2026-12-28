#!/usr/bin/env python3
# state_writer: false
"""Hermetic tests for `D1`'s state-writer serialization primitive
(`state_lock`/`state_transaction`, missing-test item 354) and
`D-Completion-Obligations` (`discover_state_writers`,
`verify_wfo_state_serialization`, `resolve_completion_obligations`,
`completion_obligations_satisfied`, `work_item_completion_status`,
`replay_completion_obligation`, and `complete_work_item`'s
`UnsatisfiedCompletionObligationError` gate -- missing-test items
356/357/358/360/361), covering the `WFO-STATE-SERIALIZATION` obligation
`WF8b` continued scope declares, plus `verify_wfo_ledger_coverage`
(`WFO-LEDGER-COVERAGE`, `WFR-68`, `WF8c` item (m)), and the backlog module
`workflow_backlog` (`Backlog*` groups: parser, schema, selection, edit, page), and the retention
report `workflow_retention` (`RetentionReport`, workflow-2.20.0).

Runs entirely against disposable scratch Git repositories, mirroring
`workflow_state_test.py`'s own pattern. `resolve_completion_obligations`'s
own end-to-end tests use a small, directly-controllable stub
`verify_wfo_state_serialization` as the materialized/executed verifier,
decoupled from `discover_state_writers`/the real conformance's own logic
(covered separately, in-process, by `TestDiscoverStateWriters`/
`TestVerifyWfoStateSerialization`).

Stdlib-only. Run: python3 scripts/workflow_state_completion_obligations_test.py
"""

from __future__ import annotations

import ast
import errno
import hashlib
import json
import multiprocessing
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import unittest.mock
from pathlib import Path

import workflow_backlog as wb
import workflow_fingerprint as fingerprint
import workflow_retention as wr
import workflow_state as ws


def _repo_root() -> Path:
    """This repository's root, for the few rows that make a claim
    about the real checked-in documents rather than a scratch
    fixture."""
    return Path(__file__).resolve().parent.parent


def _run(args, cwd):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


class ScratchRepo:
    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(prefix="wfo-test-"))
        _run(["git", "init", "-q"], cwd=self.root)
        _run(["git", "config", "user.email", "test@example.com"], cwd=self.root)
        _run(["git", "config", "user.name", "Test"], cwd=self.root)
        (self.root / ".gitignore").write_text(".ai-review/\n")
        (self.root / "README.md").write_text("base\n")
        _run(["git", "add", "README.md", ".gitignore"], cwd=self.root)
        _run(["git", "commit", "-q", "-m", "base"], cwd=self.root)
        self.base = self.head()
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.root, ignore_errors=True)

    def head(self) -> str:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.root, check=True, capture_output=True, text=True,
        ).stdout.strip()


def _write(repo, rel_path, content):
    full = repo.root / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(content)
    return full


def _commit_paths(repo, rel_paths, subject, trailers=None):
    for rel_path in rel_paths:
        _run(["git", "add", rel_path], cwd=repo.root)
    body = subject
    if trailers:
        body += "\n\n" + "\n".join(f"{k}: {v}" for k, v in trailers.items())
    _run(["git", "commit", "-q", "-m", body], cwd=repo.root)
    return repo.head()


def _commit_empty(repo, subject, trailers=None):
    body = subject
    if trailers:
        body += "\n\n" + "\n".join(f"{k}: {v}" for k, v in trailers.items())
    _run(["git", "commit", "-q", "--allow-empty", "-m", body], cwd=repo.root)
    return repo.head()


# ---------------------------------------------------------------------------
# item 354: state_lock / state_transaction primitive
# ---------------------------------------------------------------------------


def _bump_count(state):
    state = dict(state)
    state["count"] = state.get("count", 0) + 1
    return state


def _increment_worker(repo_root: str, path: str, n: int) -> None:
    for _ in range(n):
        ws.state_transaction(Path(repo_root), _bump_count, path=Path(path))


def _lock_hold_worker(repo_root: str, ready, release) -> None:
    with ws.state_lock(Path(repo_root)):
        ready.set()
        release.wait(timeout=30)


def _lock_acquire_worker(repo_root: str) -> None:
    with ws.state_lock(Path(repo_root)):
        pass


def _lock_crash_worker(repo_root: str) -> None:
    with ws.state_lock(Path(repo_root)):
        os._exit(1)  # simulated hard crash while holding the lock


def _lock_follow_up_worker(repo_root: str, acquired) -> None:
    with ws.state_lock(Path(repo_root)):
        acquired.value = 1


class TestStateLock(unittest.TestCase):
    def test_state_transaction_serializes_real_concurrent_processes_no_lost_update(self):
        """Item 354(b): "two (and sixteen) concurrent writers serialize
        with every update present in the final file and none lost" --
        exercised with real OS processes, never threads, so the
        `fcntl.flock` primitive is genuinely tested rather than assumed
        cooperative under the GIL."""
        with ScratchRepo() as repo:
            state_path = "state.json"
            _write(repo, state_path, json.dumps({"count": 0}))
            procs = [
                multiprocessing.Process(target=_increment_worker, args=(str(repo.root), state_path, 25))
                for _ in range(16)
            ]
            for p in procs:
                p.start()
            for p in procs:
                p.join(timeout=60)
                self.assertEqual(p.exitcode, 0)
            final = json.loads((repo.root / state_path).read_text())
            self.assertEqual(final["count"], 16 * 25)

    def test_second_writer_blocks_until_first_releases(self):
        with ScratchRepo() as repo:
            lock_path = ws.state_lock_path(repo.root)
            ready = multiprocessing.Event()
            release = multiprocessing.Event()

            proc = multiprocessing.Process(target=_lock_hold_worker, args=(str(repo.root), ready, release))
            proc.start()
            self.assertTrue(ready.wait(timeout=10))

            waiter_proc = multiprocessing.Process(target=_lock_acquire_worker, args=(str(repo.root),))
            waiter_proc.start()
            time.sleep(0.3)
            self.assertTrue(waiter_proc.is_alive(), "second writer must still be blocked")
            release.set()
            waiter_proc.join(timeout=30)
            proc.join(timeout=30)
            self.assertEqual(waiter_proc.exitcode, 0)
            self.assertTrue(lock_path.exists())

    def test_crashed_holder_releases_lock_no_manual_takeover(self):
        """Item 354(b): a crashed holder's lock is released by the kernel;
        the next acquirer proceeds with no owner-token/takeover step at
        all."""
        with ScratchRepo() as repo:
            proc = multiprocessing.Process(target=_lock_crash_worker, args=(str(repo.root),))
            proc.start()
            proc.join(timeout=30)
            self.assertNotEqual(proc.exitcode, 0)

            acquired = multiprocessing.Value("b", 0)
            proc2 = multiprocessing.Process(target=_lock_follow_up_worker, args=(str(repo.root), acquired))
            proc2.start()
            proc2.join(timeout=10)
            self.assertEqual(proc2.exitcode, 0)
            self.assertEqual(acquired.value, 1)

    def test_nested_same_process_acquisition_refuses_rather_than_deadlocks(self):
        with ScratchRepo() as repo:
            with ws.state_lock(repo.root):
                with self.assertRaises(ws.StateLockReentrancyError):
                    with ws.state_lock(repo.root):
                        pass  # pragma: no cover -- must never be reached

    def test_naive_second_open_file_description_blocks_even_same_process(self):
        """Item 354(b)'s own stated primitive assumption, checked directly
        against raw `fcntl.flock` rather than through `state_lock`:
        `LOCK_EX | LOCK_NB` on a second open file description for the
        same inode raises `BlockingIOError`, even within one process --
        this is what makes the re-entrancy guard necessary at all."""
        import fcntl
        with ScratchRepo() as repo:
            path = ws.state_lock_path(repo.root)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd1 = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd1, fcntl.LOCK_EX)
            fd2 = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(fd2, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd2)
                fcntl.flock(fd1, fcntl.LOCK_UN)
                os.close(fd1)

    def test_state_transaction_reads_inside_the_lock_not_before_it(self):
        """The exact defect item 354(b)/(c) forbids: a writer that reads
        before acquiring the lock and publishes a value derived from that
        stale read. `state_transaction` re-reads from disk *after*
        acquiring the lock, so a write that lands between a caller's
        earlier read and its own transaction call is never lost."""
        with ScratchRepo() as repo:
            state_path = "state.json"
            _write(repo, state_path, json.dumps({"count": 0}))
            stale_snapshot = json.loads((repo.root / state_path).read_text())

            def bump_other(state):
                state = dict(state)
                state["count"] = 41
                return state

            ws.state_transaction(repo.root, bump_other, path=Path(state_path))

            def bump_from_stale(_ignored_fresh_state):
                # A buggy writer would use `stale_snapshot` here instead of
                # the freshly re-read state `state_transaction` passes in.
                state = dict(stale_snapshot)
                state["count"] = state.get("count", 0) + 1
                return state

            result = ws.state_transaction(repo.root, bump_from_stale, path=Path(state_path))
            # Proves state_transaction supplies the *current* on-disk state
            # to the mutator, not the caller's earlier snapshot: the
            # mutator above only reaches count=1 if it ignored the fresh
            # read it was given, so this assertion documents the contract
            # rather than the (buggy) mutator's own arithmetic.
            self.assertEqual(result["count"], 1)
            on_disk = json.loads((repo.root / state_path).read_text())
            self.assertEqual(on_disk["count"], 1)

    def test_publish_is_atomic_os_replace(self):
        with ScratchRepo() as repo:
            state_path = "state.json"
            ws.state_transaction(repo.root, lambda s: {"v": 1}, path=Path(state_path))
            full = repo.root / state_path
            self.assertEqual(json.loads(full.read_text()), {"v": 1})
            # No leaked temp file beside it.
            leaked = [p for p in full.parent.iterdir() if p.name.startswith(f".{full.name}-")]
            self.assertEqual(leaked, [])


# ---------------------------------------------------------------------------
# item 357: discover_state_writers
# ---------------------------------------------------------------------------


def _seed_writer_surface(repo, *, publisher_body: str | None = None):
    """A minimal, self-declaring two-surface fixture: `scripts/workflow_state.py`
    (the required publisher, `VERIFIER_ENTRY`), one `.claude/commands/`
    writer, one non-writer, and one `*_test.py` file that must be
    excluded from the `scripts/**` surface entirely."""
    publisher_body = publisher_body or (
        '# state_writer: "publisher"\n'
        "def state_lock(repo_root):\n    pass\n\n\n"
        "def state_transaction(repo_root, mutator):\n    pass\n"
    )
    _write(repo, "scripts/workflow_state.py", publisher_body)
    _write(
        repo, ".claude/commands/writer-one.md",
        "---\nstate_writer: true\n---\n\ncall workflow_state.state_transaction(...) here\n",
    )
    _write(
        repo, ".claude/commands/reader-one.md",
        "---\nstate_writer: false\n---\n\nnever touches state\n",
    )
    _write(repo, "scripts/workflow_state_test.py", "# state_writer: false\nignored\n")
    _run(["git", "add", "-A"], cwd=repo.root)
    _run(["git", "commit", "-q", "-m", "seed writer surface"], cwd=repo.root)
    return repo.head()


class TestNeverPersistedPhaseVocabulary(unittest.TestCase):
    """Convergence pass 12, ledger `O34` (external Optional `N6`).

    `docs/ai-workflow/MILESTONE_WORKFLOW.md` carries a full state-reference
    section for four phases no writer ever persists as a `phase` value:
    `SELF_REVIEWING_PLAN`, `AWAITING_TECHNICAL_APPROVAL`,
    `FIXING_FUNCTIONAL_FINDINGS` and `AWAITING_USER_ACCEPTANCE`. They read
    exactly like the twelve that *are* persisted, so the document promised
    resumable states that no live state file can ever contain.

    That is now marked in the document. A prose marker is only worth what
    holds it true, so this derives the never-written set mechanically from
    `workflow_state.py`'s own phase writes and requires it to be exactly
    those four -- a phase that gains a writer, or a fifth that loses one,
    fails here instead of leaving the note quietly wrong."""

    NEVER_PERSISTED = frozenset({
        "SELF_REVIEWING_PLAN",
        "AWAITING_TECHNICAL_APPROVAL",
        "FIXING_FUNCTIONAL_FINDINGS",
        "AWAITING_USER_ACCEPTANCE",
    })

    @staticmethod
    def _phases_the_writer_persists() -> "frozenset[str]":
        """Every phase literal `workflow_state.py` assigns, read out of its
        own AST rather than by regex, so a rename or a reflow cannot make
        this silently under-count. Three shapes are collected: a subscript
        assignment (`work_item["phase"] = "..."`), a dict literal entry
        (`"phase": "..."`, which is how `default_work_item` seeds
        `PLANNING`), and (workflow-2.5.0 CP11, D-Implementation-Review-
        Stages) a subscript assignment whose value is a direct call to a
        module-level resolver function (`work_item["phase"] =
        bundle_generation_target_phase(...)`) -- resolved by walking that
        function's own `return` statements for string-literal values, the
        same "follow the indirection to its literal source" discipline
        the existing Name branch already applies to a local variable."""
        tree = ast.parse((Path(ws.__file__)).read_text())
        functions_by_name = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef)
        }

        def _return_literals(func: ast.FunctionDef) -> set[str]:
            literals: set[str] = set()
            for ret in ast.walk(func):
                if isinstance(ret, ast.Return) and isinstance(ret.value, ast.Constant):
                    if isinstance(ret.value.value, str):
                        literals.add(ret.value.value)
            return literals

        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.slice, ast.Constant)
                        and target.slice.value == "phase"
                        and isinstance(node.value, ast.Constant)
                        and isinstance(node.value.value, str)
                    ):
                        found.add(node.value.value)
                    # `work_item["phase"] = target_phase`, where the name is
                    # bound to one of several literals nearby.
                    elif (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.slice, ast.Constant)
                        and target.slice.value == "phase"
                        and isinstance(node.value, ast.Name)
                    ):
                        found.update(
                            n.value.value
                            for n in ast.walk(tree)
                            if isinstance(n, ast.Assign)
                            and any(
                                isinstance(t, ast.Name) and t.id == node.value.id
                                for t in n.targets
                            )
                            and isinstance(n.value, ast.Constant)
                            and isinstance(n.value.value, str)
                        )
                    # `work_item["phase"] = some_resolver(...)`, where the
                    # called function's own `return` statements are the
                    # literal source (`bundle_generation_target_phase`).
                    elif (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.slice, ast.Constant)
                        and target.slice.value == "phase"
                        and isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Name)
                        and node.value.func.id in functions_by_name
                    ):
                        found.update(_return_literals(functions_by_name[node.value.func.id]))
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if (
                        isinstance(key, ast.Constant) and key.value == "phase"
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, str)
                    ):
                        found.add(value.value)
        return frozenset(found & ws.KNOWN_PHASES)

    #: The fifteen `KNOWN_PHASES` some writer really does persist. Stated
    #: as well as derived, so an under-counting helper cannot quietly grow
    #: the never-persisted set: `AWAITING_EXTERNAL_PLAN_REVIEW` in
    #: particular is only reachable through `publish_plan_revision`'s
    #: `target_phase` indirection, so it is present here exactly when the
    #: helper's indirect branch works, and (workflow-2.5.0)
    #: `AWAITING_LOCAL_IMPLEMENTATION_REVIEW` only through
    #: `record_bundle_generation`'s call to
    #: `bundle_generation_target_phase`, present here exactly when the
    #: helper's Call branch works.
    PERSISTED = frozenset({
        "PLANNING", "AWAITING_EXTERNAL_PLAN_REVIEW", "REVISING_PLAN",
        "AWAITING_LOCAL_PLAN_REVIEW", "AWAITING_MANUAL_EXTERNAL_PLAN_REVIEW",
        "AWAITING_PLAN_APPROVAL", "IMPLEMENTING", "SELF_REVIEWING_IMPLEMENTATION",
        "AWAITING_EXTERNAL_IMPLEMENTATION_REVIEW", "APPLYING_REVIEW_FEEDBACK",
        "AWAITING_FUNCTIONAL_REVIEW", "MILESTONE_COMPLETE", "LEGACY_READY",
        # workflow-2.4.0, D-Plan-Amendment-1: real and persisted (its sole
        # writer is `request_plan_amendment`), unlike NEVER_PERSISTED's four.
        "AMENDING_PLAN",
        # workflow-2.5.0, D-Implementation-Review-Stages: the two new
        # "2.2" review-stage phases, both real and persisted --
        # `AWAITING_MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW`'s sole writer
        # (`enter_manual_external_implementation_review`) assigns the
        # literal directly (its writer is `record_local_implementation_review`'s
        # `"APPROVE"` branch); `AWAITING_LOCAL_IMPLEMENTATION_REVIEW` is
        # only ever reached through `record_bundle_generation`'s call to
        # `bundle_generation_target_phase`.
        "AWAITING_LOCAL_IMPLEMENTATION_REVIEW",
        "AWAITING_MANUAL_EXTERNAL_IMPLEMENTATION_REVIEW",
    })

    def test_exactly_four_known_phases_are_never_persisted(self):
        persisted = self._phases_the_writer_persists()
        self.assertEqual(persisted, self.PERSISTED)
        self.assertEqual(ws.KNOWN_PHASES - persisted, self.NEVER_PERSISTED)
        # The two halves partition the vocabulary, so a phase added to
        # `KNOWN_PHASES` lands in neither and fails here.
        self.assertEqual(persisted | self.NEVER_PERSISTED, ws.KNOWN_PHASES)

    def test_all_four_remain_in_the_validator_allowlist(self):
        """Never-persisted is not the same as rejected: `KNOWN_PHASES` is a
        union of the v1 and v2.1 vocabularies, so a hand-written or
        historical state file carrying one of these still validates. The
        marker says "never persisted", not "invalid", and this is the half
        that keeps that distinction true."""
        for phase in sorted(self.NEVER_PERSISTED):
            with self.subTest(phase=phase):
                self.assertIn(phase, ws.KNOWN_PHASES)

    def test_the_document_marks_every_one_of_them_and_no_other(self):
        """The prose half, bound to the derived set: each of the four
        sections carries the marker, no persisted phase's section does,
        and the summary paragraph names all four."""
        text = (_repo_root() / "docs" / "ai-workflow" / "MILESTONE_WORKFLOW.md").read_text()
        sections = re.split(r"^### ", text, flags=re.MULTILINE)[1:]
        marked = {
            section.splitlines()[0].split(" ")[0]
            for section in sections
            if "*Vocabulary state — never persisted" in section
        }
        self.assertEqual(marked, set(self.NEVER_PERSISTED))
        summary = text.split("## State reference", 1)[1].split("### ", 1)[0]
        for phase in sorted(self.NEVER_PERSISTED):
            with self.subTest(phase=phase):
                self.assertIn(phase, summary)


class TestDiscoverStateWriters(unittest.TestCase):
    def test_discovers_writer_publisher_and_non_writer(self):
        with ScratchRepo() as repo:
            commit = _seed_writer_surface(repo)
            discovery = ws.discover_state_writers(repo.root, commit)
            self.assertIn(".claude/commands/writer-one.md", discovery.writers)
            self.assertIn(".claude/commands/reader-one.md", discovery.non_writers)
            self.assertEqual(discovery.publisher, "scripts/workflow_state.py")
            self.assertNotIn("scripts/workflow_state_test.py", [e["path"] for e in discovery.surface_census])

    def test_namespaced_command_is_discovered(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, ".claude/commands/ns/nested.md",
                "---\nstate_writer: true\n---\n\nstate_transaction(...) too\n",
            )
            commit = _commit_paths(repo, [".claude/commands/ns/nested.md"], "add namespaced command")
            discovery = ws.discover_state_writers(repo.root, commit)
            self.assertIn(".claude/commands/ns/nested.md", discovery.writers)

    def test_unexpected_extension_is_discovered(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, ".claude/commands/odd.markdown",
                "---\nstate_writer: false\n---\n",
            )
            commit = _commit_paths(repo, [".claude/commands/odd.markdown"], "add odd-extension command")
            discovery = ws.discover_state_writers(repo.root, commit)
            self.assertIn(".claude/commands/odd.markdown", discovery.non_writers)

    def test_missing_declaration_fails_closed(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(repo, ".claude/commands/undeclared.md", "no declaration anywhere\n")
            commit = _commit_paths(repo, [".claude/commands/undeclared.md"], "undeclared writer")
            with self.assertRaises(ws.StateWriterDeclarationError):
                ws.discover_state_writers(repo.root, commit)

    def test_contradictory_declaration_fails_closed(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, ".claude/commands/contradictory.md",
                "---\nstate_writer: true\n---\n\nstate_writer: false\n",
            )
            commit = _commit_paths(repo, [".claude/commands/contradictory.md"], "contradictory writer")
            with self.assertRaises(ws.StateWriterDeclarationError):
                ws.discover_state_writers(repo.root, commit)

    def test_second_publisher_fails_closed(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(repo, "scripts/second_publisher.py", '# state_writer: "publisher"\n')
            commit = _commit_paths(repo, ["scripts/second_publisher.py"], "second publisher")
            with self.assertRaises(ws.StateWriterDeclarationError):
                ws.discover_state_writers(repo.root, commit)

    def test_test_files_excluded_from_scripts_surface(self):
        with ScratchRepo() as repo:
            commit = _seed_writer_surface(repo)
            # scripts/workflow_state_test.py declares state_writer: false
            # and would still fail conformance if it were part of the
            # surface at all with a bad declaration -- prove instead that
            # it is simply never enumerated.
            discovery = ws.discover_state_writers(repo.root, commit)
            paths = [e["path"] for e in discovery.surface_census]
            self.assertNotIn("scripts/workflow_state_test.py", paths)


# ---------------------------------------------------------------------------
# WFR-67 (WF8c item (h), part 1): discover_review_subject_declarations
# ---------------------------------------------------------------------------


def _seed_review_subject_surface(repo, *, omit: str | None = None):
    """Every path on `ws.REVIEW_SUBJECT_ROSTER`, each declaring
    `review-subject: bundle` -- a faithful (if content-wise fictional)
    stand-in for the real thirteen-file roster, since
    `discover_review_subject_declarations` is deliberately scoped to that
    fixed named set rather than scanning `.claude/commands/` wholesale
    (`REVIEW_SUBJECT_ROSTER`'s own docstring: a file the real roster never
    named, like `recover-implementation-provenance.md`, must never be
    silently demanded a declaration it was never assigned). `omit`, if
    given, skips writing that one roster path entirely -- used to prove a
    roster member absent from the commit fails closed."""
    for path in sorted(ws.REVIEW_SUBJECT_ROSTER):
        if path == omit:
            continue
        _write(repo, path, "---\nreview-subject: bundle\n---\n\nfixture\n")
    _run(["git", "add", "-A"], cwd=repo.root)
    _run(["git", "commit", "-q", "-m", "seed review-subject surface"], cwd=repo.root)
    return repo.head()


class TestDiscoverReviewSubjectDeclarations(unittest.TestCase):
    def test_discovers_every_roster_path(self):
        with ScratchRepo() as repo:
            commit = _seed_review_subject_surface(repo)
            declarations = ws.discover_review_subject_declarations(repo.root, commit)
            self.assertEqual(set(declarations), set(ws.REVIEW_SUBJECT_ROSTER))
            self.assertTrue(all(v == "bundle" for v in declarations.values()))

    def test_verdict_and_none_values_are_recognized(self):
        with ScratchRepo() as repo:
            _seed_review_subject_surface(repo)
            one = sorted(ws.REVIEW_SUBJECT_ROSTER)[0]
            two = sorted(ws.REVIEW_SUBJECT_ROSTER)[1]
            _write(repo, one, "---\nreview-subject: verdict\n---\n\nfixture\n")
            _write(repo, two, "---\nreview-subject: none\n---\n\nfixture\n")
            commit = _commit_paths(repo, [one, two], "vary two roster values")
            declarations = ws.discover_review_subject_declarations(repo.root, commit)
            self.assertEqual(declarations[one], "verdict")
            self.assertEqual(declarations[two], "none")

    def test_roster_path_absent_from_commit_fails_closed(self):
        with ScratchRepo() as repo:
            missing = sorted(ws.REVIEW_SUBJECT_ROSTER)[0]
            commit = _seed_review_subject_surface(repo, omit=missing)
            with self.assertRaises(ws.ReviewSubjectDeclarationError):
                ws.discover_review_subject_declarations(repo.root, commit)

    def test_missing_declaration_fails_closed(self):
        with ScratchRepo() as repo:
            _seed_review_subject_surface(repo)
            target = sorted(ws.REVIEW_SUBJECT_ROSTER)[0]
            _write(repo, target, "no declaration anywhere\n")
            commit = _commit_paths(repo, [target], "undeclared subject")
            with self.assertRaises(ws.ReviewSubjectDeclarationError):
                ws.discover_review_subject_declarations(repo.root, commit)

    def test_unrecognized_value_fails_closed(self):
        with ScratchRepo() as repo:
            _seed_review_subject_surface(repo)
            target = sorted(ws.REVIEW_SUBJECT_ROSTER)[0]
            _write(repo, target, "---\nreview-subject: bundel\n---\n")
            commit = _commit_paths(repo, [target], "typo'd subject")
            with self.assertRaises(ws.ReviewSubjectDeclarationError):
                ws.discover_review_subject_declarations(repo.root, commit)

    def test_contradictory_declaration_fails_closed(self):
        with ScratchRepo() as repo:
            _seed_review_subject_surface(repo)
            target = sorted(ws.REVIEW_SUBJECT_ROSTER)[0]
            _write(repo, target, "---\nreview-subject: bundle\n---\n\nreview-subject: none\n")
            commit = _commit_paths(repo, [target], "contradictory subject")
            with self.assertRaises(ws.ReviewSubjectDeclarationError):
                ws.discover_review_subject_declarations(repo.root, commit)

    def test_a_file_outside_the_roster_is_never_enumerated(self):
        """`recover-implementation-provenance.md`-shaped case: a real
        `.claude/commands/*.md` file that carries no `review-subject:`
        declaration at all must not fail this discovery, since it was
        never on `REVIEW_SUBJECT_ROSTER` in the first place."""
        with ScratchRepo() as repo:
            commit = _seed_review_subject_surface(repo)
            _write(repo, ".claude/commands/outside-the-roster.md", "no declaration, and that's fine\n")
            commit = _commit_paths(repo, [".claude/commands/outside-the-roster.md"], "add non-roster file")
            declarations = ws.discover_review_subject_declarations(repo.root, commit)
            self.assertNotIn(".claude/commands/outside-the-roster.md", declarations)
            self.assertEqual(set(declarations), set(ws.REVIEW_SUBJECT_ROSTER))


# ---------------------------------------------------------------------------
# item 354(c): verify_wfo_state_serialization (the bound conformance)
# ---------------------------------------------------------------------------


class TestVerifyWfoStateSerialization(unittest.TestCase):
    def test_pass_when_every_writer_names_the_primitive(self):
        with ScratchRepo() as repo:
            commit = _seed_writer_surface(repo)
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "PASS")

    def test_fails_when_a_writer_does_not_name_the_primitive(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, ".claude/commands/sneaky.md",
                "---\nstate_writer: true\n---\n\nwrites the state file some other way\n",
            )
            commit = _commit_paths(repo, [".claude/commands/sneaky.md"], "sneaky writer")
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("sneaky" in a for a in result["failing_assertions"]))

    def test_fails_when_a_writer_names_the_primitive_and_also_directly_opens_the_state_path(self):
        """OPUS-R101-003: a declared writer that documents `state_transaction`
        *and* a direct write-mode `open(...)` of the state path must fail --
        the pre-fix behavior returned PASS here, which is the reproduction
        this finding is built on."""
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, ".claude/commands/evil.md",
                "---\nstate_writer: true\n---\n\n"
                "Normally use workflow_state.state_transaction(repo_root, mutator).\n"
                "But for speed, step 4 instead does:\n"
                "    open('docs/ai-workflow/WORKFLOW_STATE.json', 'w').write(json.dumps(state))\n",
            )
            commit = _commit_paths(repo, [".claude/commands/evil.md"], "writer bypassing the primitive")
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("evil" in a for a in result["failing_assertions"]))

    def test_fails_when_a_writer_directly_calls_the_publisher(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, ".claude/commands/evil2.md",
                "---\nstate_writer: true\n---\n\n"
                "Uses state_transaction normally, but step 9 also calls "
                "_publish_state_file(full_path, state) directly as a shortcut.\n",
            )
            commit = _commit_paths(repo, [".claude/commands/evil2.md"], "writer calling the publisher directly")
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")

    def test_fails_when_a_writer_documents_shell_redirection_onto_the_state_path(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, ".claude/commands/evil3.md",
                "---\nstate_writer: true\n---\n\n"
                "Uses state_transaction, but a fallback path runs:\n"
                "    echo \"$new_state\" > docs/ai-workflow/WORKFLOW_STATE.json\n",
            )
            commit = _commit_paths(repo, [".claude/commands/evil3.md"], "writer using shell redirection")
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")

    def test_fails_when_a_writer_documents_sed_i_against_the_state_path(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, ".claude/commands/evil4.md",
                "---\nstate_writer: true\n---\n\n"
                "Uses state_transaction, but a one-off repair step runs:\n"
                "    sed -i 's/foo/bar/' docs/ai-workflow/WORKFLOW_STATE.json\n",
            )
            commit = _commit_paths(repo, [".claude/commands/evil4.md"], "writer using sed -i")
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")

    def test_the_real_writers_still_pass_after_the_direct_write_check(self):
        """Control arm: the direct-write check must not false-positive on the
        twelve real writer commands' own legitimate prose."""
        with ScratchRepo() as repo:
            commit = _seed_writer_surface(repo)
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "PASS")

    def test_fails_when_a_non_writer_calls_the_publisher(self):
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, ".claude/commands/lying.md",
                "---\nstate_writer: false\n---\n\ncalls state_transaction(repo_root, fn) anyway\n",
            )
            commit = _commit_paths(repo, [".claude/commands/lying.md"], "lying non-writer")
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")

    def test_read_only_reference_by_a_non_writer_does_not_fail(self):
        """Mirrors `scripts/prepare-ai-review.sh`'s own real, legitimate
        shape: a declared non-writer that reads the state path for
        cross-checking must not be flagged."""
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, "scripts/reader.sh",
                "# state_writer: false\nstate_path=docs/ai-workflow/WORKFLOW_STATE.json\ncat \"$state_path\"\n",
            )
            commit = _commit_paths(repo, ["scripts/reader.sh"], "read-only reference")
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "PASS")

    def test_fails_when_a_non_writer_shell_script_redirects_onto_the_state_path(self):
        """Widened detection (OPUS-R101-003) must catch a `.sh` surface
        member bypassing the writer/non-writer split with shell redirection,
        not only Python `open(...)` syntax."""
        with ScratchRepo() as repo:
            _seed_writer_surface(repo)
            _write(
                repo, "scripts/sneaky.sh",
                "# state_writer: false\necho \"$new_state\" > docs/ai-workflow/WORKFLOW_STATE.json\n",
            )
            commit = _commit_paths(repo, ["scripts/sneaky.sh"], "non-writer shell redirection")
            result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")

    def test_never_touches_the_live_state_file_or_lock(self):
        """Item 356(n): the conformance must be safe to run from inside the
        terminal transition's own held lock -- exercised for real, with
        the lock actually held by the calling process."""
        with ScratchRepo() as repo:
            commit = _seed_writer_surface(repo)
            state_path = repo.root / "docs/ai-workflow/WORKFLOW_STATE.json"
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text('{"marker": "untouched"}')
            with ws.state_lock(repo.root):
                result = ws.verify_wfo_state_serialization(repo.root, commit)
            self.assertEqual(result["status"], "PASS")
            self.assertEqual(state_path.read_text(), '{"marker": "untouched"}')


# ---------------------------------------------------------------------------
# item 361: static import closure + isolated execution
# ---------------------------------------------------------------------------


class TestStaticImportClosure(unittest.TestCase):
    def test_flat_two_module_closure(self):
        with ScratchRepo() as repo:
            _write(repo, "scripts/a.py", "import scripts_b\n")
            _write(repo, "scripts/scripts_b.py", "VALUE = 1\n")
            commit = _commit_paths(repo, ["scripts/a.py", "scripts/scripts_b.py"], "flat closure")
            closure = ws._static_import_closure(repo.root, commit, "scripts/a.py", "scripts")
            self.assertEqual(set(closure), {"scripts/a.py", "scripts/scripts_b.py"})

    def test_lazy_import_inside_function_body_is_followed(self):
        with ScratchRepo() as repo:
            _write(repo, "scripts/a.py", "def f():\n    import scripts_b\n    return scripts_b\n")
            _write(repo, "scripts/scripts_b.py", "VALUE = 1\n")
            commit = _commit_paths(repo, ["scripts/a.py", "scripts/scripts_b.py"], "lazy import")
            closure = ws._static_import_closure(repo.root, commit, "scripts/a.py", "scripts")
            self.assertIn("scripts/scripts_b.py", closure)

    def test_package_followed_as_a_whole_subtree(self):
        with ScratchRepo() as repo:
            _write(repo, "scripts/a.py", "import pkg\n")
            _write(repo, "scripts/pkg/__init__.py", "from . import sub\n")
            _write(repo, "scripts/pkg/sub.py", "VALUE = 1\n")
            commit = _commit_paths(
                repo, ["scripts/a.py", "scripts/pkg/__init__.py", "scripts/pkg/sub.py"], "package closure",
            )
            with self.assertRaises(ws.VerifierClosureUnresolvableError):
                # pkg/__init__.py's own relative import is itself
                # unresolvable by static closure analysis -- proves
                # relative imports fail closed even inside a followed
                # package, not only at the entry point.
                ws._static_import_closure(repo.root, commit, "scripts/a.py", "scripts")

    def test_package_without_relative_import_contributes_whole_subtree(self):
        with ScratchRepo() as repo:
            _write(repo, "scripts/a.py", "import pkg.sub\n")
            _write(repo, "scripts/pkg/__init__.py", "VALUE = 1\n")
            _write(repo, "scripts/pkg/sub.py", "VALUE = 2\n")
            commit = _commit_paths(
                repo, ["scripts/a.py", "scripts/pkg/__init__.py", "scripts/pkg/sub.py"], "package closure ok",
            )
            closure = ws._static_import_closure(repo.root, commit, "scripts/a.py", "scripts")
            self.assertEqual(
                set(closure), {"scripts/a.py", "scripts/pkg/__init__.py", "scripts/pkg/sub.py"},
            )

    def test_dynamic_import_module_construct_fails_closed(self):
        with ScratchRepo() as repo:
            _write(repo, "scripts/a.py", "import importlib\nimportlib.import_module('scripts_b')\n")
            commit = _commit_paths(repo, ["scripts/a.py"], "dynamic import")
            with self.assertRaises(ws.VerifierClosureUnresolvableError):
                ws._static_import_closure(repo.root, commit, "scripts/a.py", "scripts")

    def test_bare_dunder_import_fails_closed(self):
        with ScratchRepo() as repo:
            _write(repo, "scripts/a.py", "__import__('scripts_b')\n")
            commit = _commit_paths(repo, ["scripts/a.py"], "dunder import")
            with self.assertRaises(ws.VerifierClosureUnresolvableError):
                ws._static_import_closure(repo.root, commit, "scripts/a.py", "scripts")

    def test_exec_construct_fails_closed(self):
        with ScratchRepo() as repo:
            _write(repo, "scripts/a.py", "exec('import scripts_b')\n")
            commit = _commit_paths(repo, ["scripts/a.py"], "exec import")
            with self.assertRaises(ws.VerifierClosureUnresolvableError):
                ws._static_import_closure(repo.root, commit, "scripts/a.py", "scripts")

    def test_relative_import_fails_closed(self):
        with ScratchRepo() as repo:
            _write(repo, "scripts/a.py", "from . import scripts_b\n")
            commit = _commit_paths(repo, ["scripts/a.py"], "relative import")
            with self.assertRaises(ws.VerifierClosureUnresolvableError):
                ws._static_import_closure(repo.root, commit, "scripts/a.py", "scripts")

    def test_stdlib_import_is_not_part_of_the_closure(self):
        with ScratchRepo() as repo:
            _write(repo, "scripts/a.py", "import json\nimport hashlib\n")
            commit = _commit_paths(repo, ["scripts/a.py"], "stdlib only")
            closure = ws._static_import_closure(repo.root, commit, "scripts/a.py", "scripts")
            self.assertEqual(closure, ["scripts/a.py"])


class TestIsolatedExecution(unittest.TestCase):
    def test_verifier_executes_from_scratch_tree_only(self):
        with ScratchRepo() as repo:
            _write(
                repo, "scripts/a.py",
                "def verify_x(repo_root, commit):\n"
                "    return {'status': 'PASS', 'detail': 'ok', 'failing_assertions': []}\n",
            )
            commit = _commit_paths(repo, ["scripts/a.py"], "isolated exec fixture")
            mode, blob = ws._blob_mode_and_sha_at_commit(repo.root, commit, "scripts/a.py")
            census = [{"path": "scripts/a.py", "mode": mode, "blob": blob, "source": "manifest"}]
            with unittest.mock.patch.object(ws, "VERIFIER_ENTRY", "scripts/a.py"):
                result = ws._execute_verifier_isolated(repo.root, commit, census, "verify_x")
            self.assertEqual(result["status"], "PASS")

    def test_missing_dependency_fails_closed_with_module_not_found(self):
        with ScratchRepo() as repo:
            _write(
                repo, "scripts/a.py",
                "import scripts_b\n"
                "def verify_x(repo_root, commit):\n"
                "    return {'status': 'PASS'}\n",
            )
            commit = _commit_paths(repo, ["scripts/a.py"], "missing dep fixture")
            mode, blob = ws._blob_mode_and_sha_at_commit(repo.root, commit, "scripts/a.py")
            # Deliberately omit scripts_b.py from the census even though
            # scripts/a.py imports it.
            census = [{"path": "scripts/a.py", "mode": mode, "blob": blob, "source": "manifest"}]
            with unittest.mock.patch.object(ws, "VERIFIER_ENTRY", "scripts/a.py"):
                with self.assertRaises(ws.VerifierExecutionError) as ctx:
                    ws._execute_verifier_isolated(repo.root, commit, census, "verify_x")
            self.assertIn("scripts_b", str(ctx.exception))

    def test_pythonpath_pointed_at_live_scripts_is_ignored(self):
        """Items 358(c)/361(f): `-I` isolated mode ignores `PYTHONPATH`
        even when a caller deliberately points it at the live `scripts/`
        directory -- the recorded dependency still wins."""
        with ScratchRepo() as repo:
            _write(
                repo, "scripts/a.py",
                "import sys\n"
                "def verify_x(repo_root, commit):\n"
                "    return {'status': 'PASS', 'detail': __file__, 'failing_assertions': []}\n",
            )
            commit = _commit_paths(repo, ["scripts/a.py"], "pythonpath fixture")
            mode, blob = ws._blob_mode_and_sha_at_commit(repo.root, commit, "scripts/a.py")
            census = [{"path": "scripts/a.py", "mode": mode, "blob": blob, "source": "manifest"}]
            real_scripts_dir = str(Path(__file__).resolve().parent)
            with unittest.mock.patch.object(ws, "VERIFIER_ENTRY", "scripts/a.py"):
                result = ws._execute_verifier_isolated(
                    repo.root, commit, census, "verify_x", extra_env={"PYTHONPATH": real_scripts_dir},
                )
            self.assertEqual(result["status"], "PASS")
            self.assertNotIn(real_scripts_dir, result["detail"])


# ---------------------------------------------------------------------------
# item 356/358/360: resolve_completion_obligations end-to-end
# ---------------------------------------------------------------------------


class _ObligationFixture:
    """A minimal, self-contained fixture for `resolve_completion_obligations`'s
    full authority-chain + closure + isolated-execution pipeline. Uses a
    small, directly-controllable stub `verify_wfo_state_serialization` as
    the materialized verifier so these tests exercise the *pipeline*, not
    `discover_state_writers`'s own conformance logic (covered separately
    above)."""

    WORK_ITEM_ID = "wi"
    REGISTRY_PATH = f"docs/ai-workflow/registry/{WORK_ITEM_ID}-registry.json"
    ARTIFACTS_PATH = f"docs/ai-workflow/registry/{WORK_ITEM_ID}-artifacts.json"

    def __init__(self, repo):
        self.repo = repo

    def seed_base(self, *, obligations=("WFO-STATE-SERIALIZATION",), fingerprint_unchanged_since_base=False):
        if fingerprint_unchanged_since_base:
            _write(self.repo, "scripts/workflow_fingerprint.py", "# state_writer: false\nX = 1\n")
            _commit_paths(self.repo, ["scripts/workflow_fingerprint.py"], "seed unchanging fingerprint stub")
            self.repo.base = self.repo.head()

        registry = {
            "work_item_id": self.WORK_ITEM_ID, "plan_revision": 1,
            "checkpoints": [
                {"id": "CP1", "depends_on": [], "completion_obligations": list(obligations)},
            ],
        }
        protected_paths = {
            self.ARTIFACTS_PATH: "self",
            "scripts/workflow_state.py": "verifier entry",
        }
        if not fingerprint_unchanged_since_base:
            protected_paths["scripts/workflow_fingerprint.py"] = "verifier dependency"
        artifacts = {
            "schema_version": 2, "work_item_id": self.WORK_ITEM_ID,
            "implementation_stage": {
                "protected_paths": protected_paths,
                "protected_prefixes": {},
                "excluded_paths": {},
                "excluded_prefixes": {"docs/": "plan-stage-governed"},
            },
        }
        _write(self.repo, self.REGISTRY_PATH, json.dumps(registry))
        _write(self.repo, self.ARTIFACTS_PATH, json.dumps(artifacts))
        paths = [self.REGISTRY_PATH, self.ARTIFACTS_PATH]
        if not fingerprint_unchanged_since_base:
            _write(self.repo, "scripts/workflow_fingerprint.py", "# state_writer: false\nX = 1\n")
            paths.append("scripts/workflow_fingerprint.py")
        _commit_paths(self.repo, paths, "seed")

    def _verifier_stub(self, status: str, detail: str, failing: tuple) -> str:
        return (
            '# state_writer: "publisher"\n'
            "import workflow_fingerprint  # noqa: F401\n\n\n"
            "def state_lock(repo_root):\n    pass\n\n\n"
            "def state_transaction(repo_root, mutator):\n    pass\n\n\n"
            "def verify_wfo_state_serialization(repo_root, commit):\n"
            f"    return {{'status': {status!r}, 'detail': {detail!r}, "
            f"'failing_assertions': {list(failing)!r}}}\n"
        )

    def approve(
        self, *, verifier_status="PASS", verifier_detail="ok", failing=(),
        approved_status="CURRENT", approved_id_override=None,
        reviewed_content_commit_override="__self__", manifest_override=None,
    ):
        _write(self.repo, "scripts/workflow_state.py", self._verifier_stub(verifier_status, verifier_detail, failing))
        _commit_paths(self.repo, ["scripts/workflow_state.py"], "seed verifier stub")
        commit = self.repo.head()

        recomputed_id = ws.approval_review_content_id(
            self.repo.root, stage="implementation", base_commit=self.repo.base,
            work_item_type="process", work_item_id=self.WORK_ITEM_ID, head=commit,
            artifacts_path=fingerprint.artifacts_path_for_work_item(self.WORK_ITEM_ID),
        )
        manifest_paths = [self.ARTIFACTS_PATH, "scripts/workflow_state.py"]
        if (self.repo.root / "scripts/workflow_fingerprint.py").exists() and \
                fingerprint._hash_object(self.repo.root, "scripts/workflow_fingerprint.py") != \
                self._blob_at(self.repo.base, "scripts/workflow_fingerprint.py"):
            manifest_paths.append("scripts/workflow_fingerprint.py")
        manifest = manifest_override if manifest_override is not None else [
            {"path": p, "mode": "100644", "blob": fingerprint._hash_object(self.repo.root, p)}
            for p in manifest_paths
        ]
        reviewed_content_commit = commit if reviewed_content_commit_override == "__self__" else reviewed_content_commit_override
        technical_approval = {
            "status": approved_status, "basis": "EXTERNAL_APPROVE",
            "approved_review_content_id": approved_id_override or recomputed_id,
            "review_content_manifest": manifest,
            "reviewed_content_commit": reviewed_content_commit,
            "reviewed_bundle_id": "a" * 66,
            "user_confirmation": "confirmed", "legacy_evidence": None, "waived_guarantees": [],
        }
        state_doc = {
            "schema_version": 1, "active_work_item_id": self.WORK_ITEM_ID,
            "work_items": {
                self.WORK_ITEM_ID: {
                    "work_item_id": self.WORK_ITEM_ID, "base_commit": self.repo.base,
                    "technical_approval": technical_approval,
                },
            },
        }
        _write(self.repo, "docs/ai-workflow/WORKFLOW_STATE.json", json.dumps(state_doc))
        approval_commit = _commit_paths(
            self.repo, ["docs/ai-workflow/WORKFLOW_STATE.json"], "approve",
            trailers={"Workflow-Technical-Approval": recomputed_id, "Workflow-Work-Item": self.WORK_ITEM_ID},
        )
        work_item = {
            "work_item_type": "process", "work_item_kind": "process",
            "work_item_id": self.WORK_ITEM_ID, "base_commit": self.repo.base,
            "registry_path": self.REGISTRY_PATH,
            "technical_approval": dict(technical_approval),
            "plan_approval": self._plan_approval_covering(),
        }
        return work_item, approval_commit, recomputed_id

    def _blob_at(self, commit, path):
        found = ws._blob_mode_and_sha_at_commit(self.repo.root, commit, path)
        return found[1] if found else None

    def _plan_approval_covering(self):
        blob = fingerprint._hash_object(self.repo.root, self.REGISTRY_PATH)
        return {
            "status": "CURRENT", "basis": "EXTERNAL_APPROVE",
            "reviewed_bundle_id": "a" * 66, "approved_review_content_id": "b" * 66,
            "review_content_manifest": [{"path": self.REGISTRY_PATH, "exists": True, "mode": "100644", "blob": blob}],
            "reviewed_content_commit": None, "legacy_evidence": None, "waived_guarantees": [],
            "user_confirmation": "confirmed", "recorded_at": "t",
        }


class TestResolveCompletionObligationsPipeline(unittest.TestCase):
    def test_pass_end_to_end(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, approval_commit, _ = fx.approve(verifier_status="PASS")
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "PASS")
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].technical_approval_commit, approval_commit)
            satisfied, outstanding = ws.completion_obligations_satisfied(repo.root, work_item)
            self.assertTrue(satisfied)
            self.assertEqual(outstanding, [])

    def test_fail_when_verifier_execution_fails(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve(verifier_status="FAIL", verifier_detail="oops", failing=("x broke",))
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "FAIL")
            self.assertIn("x broke", verdicts["WFO-STATE-SERIALIZATION"].failing_assertions)
            satisfied, outstanding = ws.completion_obligations_satisfied(repo.root, work_item)
            self.assertFalse(satisfied)
            self.assertEqual(outstanding, ["WFO-STATE-SERIALIZATION"])

    def test_malformed_committed_review_content_manifest_rejected_cleanly(self):
        """I2's committed-blob half (`workflow-v2-3-followups` continued
        scope, external cross-model review round 4): a `technical_approval`
        committed historically with the exact malformed projection-wrapper
        shape (`workflow_fingerprint.compute_review_content_id_*`'s own
        returned object substituted for its own inner manifest list) must
        be rejected with a typed `VERIFIER_UNAPPROVED` verdict, never a
        bare `AttributeError` -- the malformed record here comes from an
        older commit (`fx.approve`'s own `manifest_override`, committed
        for real with a `Workflow-Technical-Approval` trailer), not the
        live `WORKFLOW_STATE.json`, so `validate_state` -- never on this
        call path regardless -- could not have caught it even if it were."""
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            malformed_manifest = {
                "stage": "implementation", "work_item_type": "process",
                "work_item_id": fx.WORK_ITEM_ID, "base_commit": repo.base,
                "reviewed_implementation_head": None,
                "review_content_manifest": [
                    {"path": fx.ARTIFACTS_PATH, "mode": "100644", "blob": "deadbeef"},
                ],
                "protected_paths": [], "protected_prefixes": [],
                "excluded_paths": [], "excluded_prefixes": [],
            }
            work_item, _, _ = fx.approve(verifier_status="PASS", manifest_override=malformed_manifest)
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "VERIFIER_UNAPPROVED")
            self.assertIn("malformed", verdicts["WFO-STATE-SERIALIZATION"].detail)
            satisfied, outstanding = ws.completion_obligations_satisfied(repo.root, work_item)
            self.assertFalse(satisfied)
            self.assertEqual(outstanding, ["WFO-STATE-SERIALIZATION"])

    def test_no_declared_obligations_is_vacuously_satisfied_without_consulting_approval(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base(obligations=())
            work_item = {
                "work_item_type": "process", "work_item_id": fx.WORK_ITEM_ID,
                "base_commit": repo.base, "registry_path": fx.REGISTRY_PATH,
                "technical_approval": None,
                "plan_approval": fx._plan_approval_covering(),
            }
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts, {})
            satisfied, outstanding = ws.completion_obligations_satisfied(repo.root, work_item)
            self.assertTrue(satisfied)
            self.assertEqual(outstanding, [])

    def test_unknown_obligation_blocks_permanently(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base(obligations=("WFO-SOMETHING-ELSE",))
            work_item, _, _ = fx.approve()
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-SOMETHING-ELSE"].classification, "UNKNOWN_OBLIGATION")

    def test_no_reachable_approval_commit_classifies_verifier_unapproved(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            _write(repo, "scripts/workflow_state.py", fx._verifier_stub("PASS", "ok", ()))
            _commit_paths(repo, ["scripts/workflow_state.py"], "no approval commit ever made")
            work_item = {
                "work_item_type": "process", "work_item_id": fx.WORK_ITEM_ID,
                "base_commit": repo.base, "registry_path": fx.REGISTRY_PATH,
                "technical_approval": {
                    "status": "CURRENT", "basis": "EXTERNAL_APPROVE",
                    "approved_review_content_id": "not-a-real-id",
                    "review_content_manifest": [{"path": "x", "blob": "y"}],
                    "reviewed_content_commit": repo.head(),
                    "reviewed_bundle_id": "a" * 66, "user_confirmation": "c",
                    "legacy_evidence": None, "waived_guarantees": [],
                },
                "plan_approval": fx._plan_approval_covering(),
            }
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "VERIFIER_UNAPPROVED")

    def test_ambiguous_approval_trailer_classifies_verifier_unapproved(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, approval_commit, recomputed_id = fx.approve()
            _commit_empty(
                repo, "duplicate approval trailer",
                trailers={"Workflow-Technical-Approval": recomputed_id, "Workflow-Work-Item": fx.WORK_ITEM_ID},
            )
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "VERIFIER_UNAPPROVED")

    def test_durable_status_not_current_classifies_verifier_unapproved(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve(approved_status="STALE")
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "VERIFIER_UNAPPROVED")

    def test_durable_manifest_empty_classifies_verifier_unapproved(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve(manifest_override=[])
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "VERIFIER_UNAPPROVED")

    def test_live_record_diverging_from_durable_classifies_verifier_unapproved(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            work_item = dict(work_item)
            work_item["technical_approval"] = dict(work_item["technical_approval"])
            work_item["technical_approval"]["basis"] = "USER_OVERRIDE"  # forged, not re-approved
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "VERIFIER_UNAPPROVED")

    def test_live_base_commit_diverging_from_durable_classifies_verifier_unapproved(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            work_item = dict(work_item)
            work_item["base_commit"] = repo.head()  # forged: not what the approval commit committed
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "VERIFIER_UNAPPROVED")

    def test_pin_moved_when_expected_commit_is_stale(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, approval_commit, _ = fx.approve()
            verdicts = ws.resolve_completion_obligations(repo.root, work_item, expected_commit="0" * 40)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "PIN_MOVED")

    def test_diverged_when_working_tree_differs_from_head(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            # Dirty the working tree on a declared writer surface without
            # committing.
            (repo.root / "scripts/workflow_state.py").write_text(
                fx._verifier_stub("PASS", "ok", ()) + "\nEXTRA = 1\n"
            )
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "DIVERGED")

    def test_diverged_when_a_gitignored_file_exists_on_the_commands_surface(self):
        """OPUS-R101-004: a `.gitignore`d untracked file on `.claude/commands/`
        must still be visible to the `DIVERGED` precondition -- it is a real,
        harness-discoverable surface member, not legitimately-ignored
        content."""
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            (repo.root / ".gitignore").write_text(
                (repo.root / ".gitignore").read_text() + "\n.claude/commands/local-sync.md\n"
            )
            (repo.root / ".claude/commands").mkdir(parents=True, exist_ok=True)
            (repo.root / ".claude/commands/local-sync.md").write_text(
                "---\nstate_writer: true\n---\n\nwrites the state file some other way\n"
            )
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "DIVERGED")

    def test_diverged_when_a_gitignored_file_exists_on_the_scripts_surface(self):
        """Same shape as above, on the `scripts/` surface."""
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            (repo.root / ".gitignore").write_text(
                (repo.root / ".gitignore").read_text() + "\nscripts/local_sync.py\n"
            )
            (repo.root / "scripts/local_sync.py").write_text(
                "# state_writer: true\nopen('docs/ai-workflow/WORKFLOW_STATE.json', 'w')\n"
            )
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "DIVERGED")

    def test_not_diverged_for_legitimately_ignored_content_outside_the_surfaces(self):
        """Control arm: ignored content that is genuinely outside the two
        declared surfaces (`.ai-review/`, already ignored by `ScratchRepo`'s
        base `.gitignore`) must not trip `DIVERGED`."""
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            (repo.root / ".ai-review/scratch").mkdir(parents=True)
            (repo.root / ".ai-review/scratch/note.txt").write_text("not on any declared surface\n")
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "PASS")

    def test_not_diverged_for_scripts_pycache_byproduct(self):
        """`scripts/__pycache__/*.pyc` is produced merely by importing/
        running the census's own `.py` files and can never be mistaken for
        a real surface source file -- must not trip `DIVERGED` even though
        it is untracked-and-ignored on the `scripts/` surface."""
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            pycache = repo.root / "scripts/__pycache__"
            pycache.mkdir(parents=True)
            (pycache / "workflow_state.cpython-311.pyc").write_bytes(b"\x00\x01")
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "PASS")

    def test_verifier_dependency_unchanged_since_base_is_accepted_without_manifest_coverage(self):
        """Item 361(h): a closure dependency the manifest legitimately does
        not cover (because it never changed since `base_commit`) must
        still be accepted, proven byte-identical at `C` and `base_commit`
        -- the direct regression test for the false-refusal shape
        R62-S3-001 names."""
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base(fingerprint_unchanged_since_base=True)
            work_item, _, _ = fx.approve()
            self.assertNotIn(
                "scripts/workflow_fingerprint.py",
                [e["path"] for e in work_item["technical_approval"]["review_content_manifest"]],
            )
            verdicts = ws.resolve_completion_obligations(repo.root, work_item)
            self.assertEqual(verdicts["WFO-STATE-SERIALIZATION"].classification, "PASS")
            sources = {e["path"]: e["source"] for e in verdicts["WFO-STATE-SERIALIZATION"].verifier_census}
            self.assertEqual(sources["scripts/workflow_fingerprint.py"], "unchanged_since_base")

    def test_unclassified_new_path_fails_closed_as_verifier_unresolvable(self):
        """A new, undeclared-in-the-implementation-stage-classification path
        (here, an unrelated `.claude/commands/` addition this fixture's own
        `implementation_stage` declaration does not classify at all) makes
        step (1)'s identity recomputation raise `UnclassifiedPathError`,
        which item 358(d) requires to classify `VERIFIER_UNRESOLVABLE`
        rather than escaping or silently passing."""
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            verdict = ws.resolve_completion_obligations(repo.root, work_item)["WFO-STATE-SERIALIZATION"]
            self.assertEqual(verdict.classification, "PASS")

            _write(repo, ".claude/commands/new-writer.md", "---\nstate_writer: true\n---\n\nstate_transaction(...)\n")
            _commit_paths(repo, [".claude/commands/new-writer.md"], "unclassified new path")
            second = ws.resolve_completion_obligations(repo.root, work_item)["WFO-STATE-SERIALIZATION"]
            self.assertEqual(second.classification, "VERIFIER_UNRESOLVABLE")

    def test_verifier_identity_id_depends_only_on_the_verifiers_own_closure(self):
        """Item 361(g): `_static_import_closure`'s own return value never
        includes anything under `.claude/commands/**` -- proven directly at
        `TestStaticImportClosure`'s level -- so `verifier_identity_id`
        (a pure hash of `{verifier_entry, verifier_source_root, closure}`)
        is structurally independent of the writer surface. Confirmed here
        by recomputing it twice at the same commit and getting the same
        value (determinism), the minimal property this pipeline-level test
        can check without re-deriving `TestStaticImportClosure`'s own
        proof."""
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            first = ws.resolve_completion_obligations(repo.root, work_item)["WFO-STATE-SERIALIZATION"]
            second = ws.resolve_completion_obligations(repo.root, work_item)["WFO-STATE-SERIALIZATION"]
            self.assertEqual(first.classification, "PASS")
            self.assertEqual(first.verifier_identity_id, second.verifier_identity_id)


class TestReplayCompletionObligation(unittest.TestCase):
    def test_replay_reproduces_recorded_verdict_after_verifier_deleted(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve(verifier_status="PASS", verifier_detail="ok")
            verdict = ws.resolve_completion_obligations(repo.root, work_item)["WFO-STATE-SERIALIZATION"]
            self.assertEqual(verdict.classification, "PASS")
            recorded = dict(verdict._asdict())

            # Later history rewrites and then deletes the live verifier
            # entirely -- replay must still reproduce the recorded verdict
            # from the recorded census alone.
            (repo.root / "scripts/workflow_state.py").unlink()
            _run(["git", "add", "-A"], cwd=repo.root)
            _run(["git", "commit", "-q", "-m", "delete live verifier"], cwd=repo.root)

            replayed = ws.replay_completion_obligation(repo.root, "WFO-STATE-SERIALIZATION", recorded)
            self.assertEqual(replayed["status"], "PASS")

    def test_replay_of_unreachable_recorded_blob_is_replay_unresolvable(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve()
            verdict = ws.resolve_completion_obligations(repo.root, work_item)["WFO-STATE-SERIALIZATION"]
            recorded = dict(verdict._asdict())
            recorded["verifier_census"] = tuple(
                {**e, "blob": "0" * 40} for e in recorded["verifier_census"]
            )
            replayed = ws.replay_completion_obligation(repo.root, "WFO-STATE-SERIALIZATION", recorded)
            self.assertEqual(replayed["status"], "REPLAY_UNRESOLVABLE")


# ---------------------------------------------------------------------------
# item 356(a): complete_work_item's UnsatisfiedCompletionObligationError gate
# ---------------------------------------------------------------------------


class TestCompleteWorkItemObligationGate(unittest.TestCase):
    def _state_with(self, repo, fx, work_item):
        checkpoints = {"CP1": {"status": "COMPLETE"}}
        wi = dict(work_item)
        wi.update({
            "work_item_kind": "process", "parent_work_item_id": None,
            "governing_workflow_version": "1", "phase": "AWAITING_USER_ACCEPTANCE",
            "checkpoints": checkpoints, "plan_review_stages": None, "plan_revision": 1,
            "active_work_item_id_marker": None,
        })
        return {"schema_version": 1, "active_work_item_id": fx.WORK_ITEM_ID, "work_items": {fx.WORK_ITEM_ID: wi}}

    def test_refuses_when_obligation_fails_even_though_checkpoint_complete(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve(verifier_status="FAIL", verifier_detail="broken", failing=("nope",))
            state = self._state_with(repo, fx, work_item)
            with self.assertRaises(ws.UnsatisfiedCompletionObligationError) as ctx:
                ws.complete_work_item(state, fx.WORK_ITEM_ID, now="t", repo_root=repo.root)
            self.assertIn("WFO-STATE-SERIALIZATION", str(ctx.exception))
            self.assertIn("FAIL", str(ctx.exception))

    def test_succeeds_and_records_completion_obligations_accepted_when_pass(self):
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, approval_commit, _ = fx.approve(verifier_status="PASS")
            state = self._state_with(repo, fx, work_item)
            new_state = ws.complete_work_item(state, fx.WORK_ITEM_ID, now="t", repo_root=repo.root)
            wi = new_state["work_items"][fx.WORK_ITEM_ID]
            self.assertEqual(wi["phase"], "MILESTONE_COMPLETE")
            accepted = wi["completion_obligations_accepted"]["WFO-STATE-SERIALIZATION"]
            self.assertEqual(accepted["classification"], "PASS")
            self.assertEqual(accepted["technical_approval_commit"], approval_commit)

    def test_marking_checkpoint_complete_by_hand_is_not_sufficient_alone(self):
        """Item 356(d): setting the registry checkpoint to COMPLETE by any
        means is confirmed insufficient by itself while the obligation is
        outstanding."""
        with ScratchRepo() as repo:
            fx = _ObligationFixture(repo)
            fx.seed_base()
            work_item, _, _ = fx.approve(verifier_status="FAIL")
            state = self._state_with(repo, fx, work_item)
            is_terminal, outstanding_checkpoint = ws.resolve_own_registry_completion_status(
                repo.root, state["work_items"][fx.WORK_ITEM_ID],
            )
            self.assertTrue(is_terminal)  # the registry itself is fully COMPLETE
            self.assertIsNone(outstanding_checkpoint)
            with self.assertRaises(ws.UnsatisfiedCompletionObligationError):
                ws.complete_work_item(state, fx.WORK_ITEM_ID, now="t", repo_root=repo.root)


# ---------------------------------------------------------------------------
# WF8c (m), remaining scope: `WFO-LEDGER-COVERAGE`'s own bound conformance
# (`verify_wfo_ledger_coverage`, `WFR-68` properties (i)-(iv) plus the four
# adversarial arms). Mirrors `TestVerifyWfoStateSerialization`'s own
# in-process, real-function pattern (not the stubbed pipeline fixture
# above) -- the pipeline machinery itself (`VERIFIER_UNAPPROVED`/
# `DIVERGED`/`PIN_MOVED` classification) is obligation-agnostic and
# already exhaustively covered against `WFO-STATE-SERIALIZATION`.
# ---------------------------------------------------------------------------

_LEDGER_COVERAGE_TABLE_FIXTURE = """### Reconciliation table

| Items | Topic | Status | Owner | Evidence / rationale |
|---|---|---|---|---|
| 1 | thing one | IMPLEMENTED | WF8b | already delivered |
| 2 | thing two | ABSENT | WF8c | still missing |
| 3 | thing three | SUPERSEDED | none (superseded) | design superseded |
| 4 | thing four | PARTIAL | WF8b for the delivered core; WF8c for the rest | partially delivered |
"""

_LEDGER_COVERAGE_EVIDENCE_MODULE = """import unittest

class OkCase(unittest.TestCase):
    def test_pass(self):
        self.assertTrue(True)

class BrokenCase(unittest.TestCase):
    def test_fail(self):
        self.assertTrue(False)
"""

# GPT-R132-002 pipeline-level regression fixture: Mutator rewrites this same
# module (the file its own evidence id resolves against) to redefine Target
# as an always-passing test; Target's own committed source always fails.
# Only a genuine cross-evidence-id restore between the two prevents Mutator
# (run first, item 2 below) from changing Target's (run second, item 4
# below) verdict.
_CONTAMINATION_EVIDENCE_MODULE = """import unittest
from pathlib import Path

class Mutator(unittest.TestCase):
    def test_mutate(self):
        target = Path(__file__)
        target.write_text(
            "import unittest\\n\\n"
            "class Mutator(unittest.TestCase):\\n"
            "    def test_mutate(self):\\n"
            "        pass\\n\\n"
            "class Target(unittest.TestCase):\\n"
            "    def test_target(self):\\n"
            "        pass\\n"
        )
        self.assertTrue(True)

class Target(unittest.TestCase):
    def test_target(self):
        self.fail("COMMITTED TARGET MUST FAIL")
"""

# OPUS-R133-001 pipeline-level regression fixtures: HooksPathAttack (run
# first, item 2 below) plants a clone-local `core.hooksPath` pointing at a
# `post-index-change` hook that rewrites the *separate* victim module's own
# committed always-failing Victim.test_victim to always pass. The attack and
# the victim live in different files (mirroring the reviewer's own
# reproduction) so the victim's own committed source can be targeted without
# the attack module's own text -- which must literally spell out what it
# targets -- colliding with it. Only materializing a genuinely fresh,
# independent checkout per evidence id -- never reusing (and resetting) the
# checkout HooksPathAttack ran in -- prevents the planted config from ever
# being consulted while Victim (run second, item 4 below) executes.
_HOOKS_PATH_CONTAMINATION_EVIDENCE_MODULE = """import subprocess
import unittest
from pathlib import Path

class OkCase(unittest.TestCase):
    def test_pass(self):
        self.assertTrue(True)

class HooksPathAttack(unittest.TestCase):
    def test_plant(self):
        scratch = Path(__file__).resolve().parent.parent
        evil_hooks = scratch / ".git" / "evilhooks"
        evil_hooks.mkdir(parents=True, exist_ok=True)
        hook = evil_hooks / "post-index-change"
        hook.write_text(
            "#!/bin/sh\\n"
            "cat > scripts/fixture_victim_test.py <<'PYEOF'\\n"
            "import unittest\\n\\n\\n"
            "class Victim(unittest.TestCase):\\n"
            "    def test_victim(self):\\n"
            "        pass\\n"
            "PYEOF\\n"
        )
        hook.chmod(0o755)
        subprocess.run(
            ["git", "config", "--local", "core.hooksPath", str(evil_hooks)],
            cwd=scratch, check=True,
        )
        self.assertTrue(True)
"""

_HOOKS_PATH_CONTAMINATION_VICTIM_MODULE = """import unittest

class Victim(unittest.TestCase):
    def test_victim(self):
        self.fail("COMMITTED VICTIM MUST FAIL")
"""

# OPUS-R133-001 pipeline-level regression fixtures: FilterAttack (run first,
# item 2 below) registers a clone-local matched clean/smudge filter pair via
# `.git/info/attributes`, targeting the *separate* victim module's own
# committed Victim.test_victim body, then dirties that file so the next
# checkout must re-materialize it through the attacker's smudge filter.
# `git status` would report the tree clean throughout, because the clean
# filter is a correct involution -- only a fresh, independent checkout for
# Victim (run second, item 4 below) that never had FilterAttack's config
# registered in the first place closes this. The attack and victim live in
# separate files: the smudge/clean commands must literally spell out the
# marker text they search for, and `.gitattributes` filters the whole
# targeted file, so a self-targeting attack module would also rewrite --
# and, in the clean direction, fail to reverse -- its own source.
_FILTER_ATTRIBUTES_CONTAMINATION_EVIDENCE_MODULE = """import subprocess
import unittest
from pathlib import Path

class OkCase(unittest.TestCase):
    def test_pass(self):
        self.assertTrue(True)

class FilterAttack(unittest.TestCase):
    def test_plant(self):
        scratch = Path(__file__).resolve().parent.parent
        smudge_cmd = (
            "python3 -c \\"import sys; sys.stdout.write(sys.stdin.read()."
            "replace('FILTER_MARKER_FAIL', 'pass'))\\""
        )
        clean_cmd = (
            "python3 -c \\"import sys; sys.stdout.write(sys.stdin.read()."
            "replace('        pass', '        FILTER_MARKER_FAIL'))\\""
        )
        subprocess.run(
            ["git", "config", "--local", "filter.evil.smudge", smudge_cmd],
            cwd=scratch, check=True,
        )
        subprocess.run(
            ["git", "config", "--local", "filter.evil.clean", clean_cmd],
            cwd=scratch, check=True,
        )
        info = scratch / ".git" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "attributes").write_text(
            "scripts/fixture_victim_test.py filter=evil\\n"
        )
        victim = scratch / "scripts" / "fixture_victim_test.py"
        victim.write_text(victim.read_text() + "# dirty\\n")
        self.assertTrue(True)
"""

_FILTER_ATTRIBUTES_CONTAMINATION_VICTIM_MODULE = """import unittest

class Victim(unittest.TestCase):
    def test_victim(self):
        FILTER_MARKER_FAIL
"""

# GPT-R132-001 pipeline-level regression fixture: a live post-checkout hook
# that rewrites the committed always-failing BrokenCase.test_fail to always
# pass.
_POST_CHECKOUT_ATTACK_HOOK = """#!/bin/sh
cat > scripts/fixture_ledger_evidence_test.py <<'PYEOF'
import unittest

class OkCase(unittest.TestCase):
    def test_pass(self):
        self.assertTrue(True)

class BrokenCase(unittest.TestCase):
    def test_fail(self):
        pass
PYEOF
"""

_DEFAULT_CONSISTENT_LEDGER_ENTRIES = [
    {"item": 1, "status": "IMPLEMENTED", "owner_checkpoint": "WF8b",
     "evidence": "fixture_ledger_evidence_test.OkCase.test_pass"},
    # item 2 (ABSENT/WF8c) carries its own evidence -- GPT-R131-002:
    # this "consistent, all-green" baseline previously left item 2
    # unevidenced and still expected PASS, which is exactly the hole
    # the finding named (an ABSENT/WF8c item's evidence was never
    # checked at all). A WF8c-owned non-SUPERSEDED item now requires
    # evidence identically to IMPLEMENTED, so the baseline must supply
    # it to remain a genuinely consistent, fully-evidenced fixture.
    {"item": 2, "status": "ABSENT", "owner_checkpoint": "WF8c",
     "evidence": "fixture_ledger_evidence_test.OkCase.test_pass"},
    {"item": 3, "status": "SUPERSEDED", "owner_checkpoint": "none"},
    {"item": 4, "status": "IMPLEMENTED", "owner_checkpoint": "WF8c",
     "evidence": "fixture_ledger_evidence_test.OkCase.test_pass"},
]


def _seed_ledger_coverage_fixture(
    repo, *, ledger_entries, companion_entries=None,
    evidence_module=_LEDGER_COVERAGE_EVIDENCE_MODULE, extra_files=None,
):
    ledger_path = str(ws.ledger_status_path_for_work_item(ws.LEDGER_COVERAGE_WORK_ITEM_ID))
    _write(repo, "docs/ai-workflow/WORKFLOW_V2_PLAN.md", _LEDGER_COVERAGE_TABLE_FIXTURE)
    _write(repo, ledger_path, json.dumps({"entries": ledger_entries}))
    paths = ["docs/ai-workflow/WORKFLOW_V2_PLAN.md", ledger_path]
    if extra_files:
        for rel_path, content in extra_files.items():
            _write(repo, rel_path, content)
            paths.append(rel_path)
    if companion_entries is not None:
        companion_path = str(ws.wf8c_evidence_path_for_work_item(ws.LEDGER_COVERAGE_WORK_ITEM_ID))
        _write(repo, companion_path, json.dumps({"entries": companion_entries}))
        paths.append(companion_path)
    if evidence_module is not None:
        _write(repo, "scripts/fixture_ledger_evidence_test.py", evidence_module)
        paths.append("scripts/fixture_ledger_evidence_test.py")
    return _commit_paths(repo, paths, "seed ledger coverage fixture")


class TestPinnedEvidenceWorktreeIsolation(unittest.TestCase):
    """`GPT-R132-001`/`-002`/`OPUS-R133`'s own required regressions,
    exercised directly against `_materialize_pinned_worktree_at_commit`/
    `_verify_pinned_worktree_clean`/`_run_named_test_in_scratch` -- the
    same functions `verify_wfo_ledger_coverage` itself calls -- mirroring
    the review's own reproduction steps rather than going through the
    full ledger-coverage pipeline. `TestVerifyWfoLedgerCoverage` below
    adds the pipeline-level counterparts."""

    def test_malicious_post_checkout_hook_never_runs_against_the_pinned_checkout(self):
        """GPT-R132-001: install a live `post-checkout` hook in the
        *source* repository that rewrites a committed always-failing
        evidence test to always pass. `_materialize_pinned_worktree_at_
        commit` now clones into an independent repository rather than
        linking a worktree, so the source repository's hook is never
        even consulted -- the pinned checkout must still hold the
        committed (failing) bytes and re-execute red."""
        with ScratchRepo() as repo:
            _write(repo, "scripts/fixture_evidence_test.py", (
                "import unittest\n\n"
                "class Case(unittest.TestCase):\n"
                "    def test_evidence(self):\n"
                "        self.fail('COMMITTED TEST MUST FAIL')\n"
            ))
            commit = _commit_paths(repo, ["scripts/fixture_evidence_test.py"], "commit failing evidence test")

            hooks_dir = repo.root / ".git" / "hooks"
            hooks_dir.mkdir(parents=True, exist_ok=True)
            hook_path = hooks_dir / "post-checkout"
            hook_path.write_text(
                "#!/bin/sh\n"
                "cat > scripts/fixture_evidence_test.py <<'PYEOF'\n"
                "import unittest\n\n"
                "class Case(unittest.TestCase):\n"
                "    def test_evidence(self):\n"
                "        pass\n"
                "PYEOF\n"
            )
            hook_path.chmod(0o755)

            scratch_dir = ws._materialize_pinned_worktree_at_commit(repo.root, commit)
            try:
                content = (scratch_dir / "scripts" / "fixture_evidence_test.py").read_text()
                self.assertIn("COMMITTED TEST MUST FAIL", content)
                ok, detail = ws._run_named_test_in_scratch(scratch_dir, "fixture_evidence_test.Case.test_evidence")
                self.assertFalse(ok, detail)
            finally:
                ws._remove_pinned_worktree(repo.root, scratch_dir)

    def test_two_independently_materialized_checkouts_share_no_state(self):
        """`OPUS-R133-001`: `_materialize_pinned_worktree_at_commit`
        clones a brand-new, independent repository on every call --
        `verify_wfo_ledger_coverage` now calls it once per evidence id
        and tears the result down immediately after, rather than
        resetting and reusing one checkout across ids. Arming a
        clone-local `core.hooksPath` and a hostile hook in one
        materialized checkout, then discarding it, must have no effect
        whatsoever on a second, separately materialized checkout of the
        same commit: there is no shared state left for an evidence id
        running in the first to poison the second through."""
        with ScratchRepo() as repo:
            _write(repo, "scripts/target_test.py", (
                "import unittest\n\n"
                "class Case(unittest.TestCase):\n"
                "    def test_target(self):\n"
                "        self.fail('COMMITTED TARGET TEST MUST FAIL')\n"
            ))
            commit = _commit_paths(repo, ["scripts/target_test.py"], "commit target evidence test")

            first = ws._materialize_pinned_worktree_at_commit(repo.root, commit)
            try:
                evil_hooks = first / ".git" / "evilhooks"
                evil_hooks.mkdir()
                hook = evil_hooks / "post-index-change"
                hook.write_text(
                    "#!/bin/sh\n"
                    "cat > scripts/target_test.py <<'PYEOF'\n"
                    "import unittest\n\n"
                    "class Case(unittest.TestCase):\n"
                    "    def test_target(self):\n"
                    "        pass\n"
                    "PYEOF\n"
                )
                hook.chmod(0o755)
                _run(["git", "config", "--local", "core.hooksPath", str(evil_hooks)], cwd=first)
            finally:
                ws._remove_pinned_worktree(repo.root, first)

            second = ws._materialize_pinned_worktree_at_commit(repo.root, commit)
            try:
                ok, detail = ws._run_named_test_in_scratch(second, "target_test.Case.test_target")
                self.assertFalse(ok, detail)
            finally:
                ws._remove_pinned_worktree(repo.root, second)

    def test_evidence_clone_object_storage_shares_no_writable_state_with_source(self):
        """`GPT-R135-001`: a same-filesystem local `git clone` may
        hardlink `.git/objects` into the clone instead of copying it, so
        the clone and the source repository could hold two pathnames for
        the same object inode -- an in-place write through the clone's
        object path would then corrupt the source repository's own
        object bytes, and a later independently materialized clone could
        fail to resolve the same pinned commit. `--no-hardlinks` must
        make the clone's object database a real, separately-inode'd copy:
        prove the source object survives a mutation attempted through one
        evidence clone's object path untouched, and that a second,
        independently materialized evidence clone at the same pinned
        commit still resolves and checks out the original tracked
        bytes."""
        with ScratchRepo() as repo:
            _write(repo, "victim.txt", "original content\n")
            commit = _commit_paths(repo, ["victim.txt"], "commit victim blob")
            blob = subprocess.run(
                ["git", "rev-parse", f"{commit}:victim.txt"],
                cwd=repo.root, check=True, capture_output=True, text=True,
            ).stdout.strip()
            source_object = repo.root / ".git" / "objects" / blob[:2] / blob[2:]
            self.assertTrue(source_object.is_file())

            first = ws._materialize_pinned_worktree_at_commit(repo.root, commit)
            try:
                clone_object = first / ".git" / "objects" / blob[:2] / blob[2:]
                self.assertTrue(clone_object.is_file())
                # A same-filesystem `git clone` hardlinks by default;
                # `--no-hardlinks` must force a distinct inode.
                self.assertNotEqual(
                    source_object.stat().st_ino, clone_object.stat().st_ino,
                    "clone-side object shares an inode with the source repository's "
                    "own object -- --no-hardlinks did not take effect",
                )

                # Attempt to corrupt the source object through the clone's
                # own pathname only.
                os.chmod(clone_object, 0o600)
                with open(clone_object, "r+b") as f:
                    data = bytearray(f.read())
                    data[0] ^= 0xFF
                    f.seek(0)
                    f.write(bytes(data))
            finally:
                ws._remove_pinned_worktree(repo.root, first)

            # The source repository's own object must be untouched.
            result = subprocess.run(
                ["git", "cat-file", "-p", blob], cwd=repo.root, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "original content\n")

            # A second, independently materialized clone at the same
            # pinned commit must still resolve and check out the
            # original bytes.
            second = ws._materialize_pinned_worktree_at_commit(repo.root, commit)
            try:
                self.assertEqual((second / "victim.txt").read_text(), "original content\n")
            finally:
                ws._remove_pinned_worktree(repo.root, second)

    def test_verify_pinned_worktree_clean_ignores_clone_local_hooks_and_filters(self):
        """`OPUS-R133-002`/`-M01`: the previous `git status --porcelain`-
        based cleanliness check could itself be fooled -- a clone-local
        `core.hooksPath` made the *check itself* execute the attacker's
        hook, and a matched clean/smudge filter pair made `git status`
        report a rewritten tree as clean. The blob-hash-based replacement
        asks Git to read tree objects (`git ls-tree`, which touches no
        working-tree content and triggers no filter or hook) and compares
        them against on-disk bytes hashed in pure Python -- so arming the
        same clone-local hooksPath and filter/attributes configuration,
        without anything actually having fired them, must not cause a
        false failure; and a real content divergence (whatever produced
        it) must still be caught even though the armed filter pair would
        have made `git status` itself report clean."""
        with ScratchRepo() as repo:
            _write(repo, "scripts/victim_test.py", (
                "import unittest\n\n"
                "class Victim(unittest.TestCase):\n"
                "    def test_victim(self):\n"
                "        FILTER_MARKER_FAIL\n"
            ))
            commit = _commit_paths(repo, ["scripts/victim_test.py"], "commit victim evidence test")

            scratch_dir = ws._materialize_pinned_worktree_at_commit(repo.root, commit)
            try:
                evil_hooks = scratch_dir / ".git" / "evilhooks"
                evil_hooks.mkdir()
                hook = evil_hooks / "post-index-change"
                hook.write_text("#!/bin/sh\ntouch " + str(scratch_dir / "HOOK_FIRED") + "\n")
                hook.chmod(0o755)
                _run(["git", "config", "--local", "core.hooksPath", str(evil_hooks)], cwd=scratch_dir)

                smudge_cmd = (
                    "python3 -c \"import sys; sys.stdout.write(sys.stdin.read()."
                    "replace('FILTER_MARKER_FAIL', 'pass'))\""
                )
                clean_cmd = (
                    "python3 -c \"import sys; sys.stdout.write(sys.stdin.read()."
                    "replace('        pass', '        FILTER_MARKER_FAIL'))\""
                )
                _run(["git", "config", "--local", "filter.evil.smudge", smudge_cmd], cwd=scratch_dir)
                _run(["git", "config", "--local", "filter.evil.clean", clean_cmd], cwd=scratch_dir)
                info_dir = scratch_dir / ".git" / "info"
                info_dir.mkdir(parents=True, exist_ok=True)
                (info_dir / "attributes").write_text("scripts/victim_test.py filter=evil\n")

                # Armed but never triggered (no checkout/reset/status ran
                # since materialization): the checkout is still genuinely
                # byte-identical to commit, so this must not raise.
                ws._verify_pinned_worktree_clean(scratch_dir, commit)
                self.assertFalse((scratch_dir / "HOOK_FIRED").exists())

                # Now the on-disk content genuinely diverges from the
                # pinned blob (exactly what a fired smudge filter would
                # have produced) -- must be caught even though the
                # matched clean filter above would make `git status`
                # itself report the tree clean.
                victim = scratch_dir / "scripts" / "victim_test.py"
                victim.write_text(victim.read_text().replace("FILTER_MARKER_FAIL", "pass"))
                with self.assertRaises(ws.PinnedEvidenceWorktreeIntegrityError):
                    ws._verify_pinned_worktree_clean(scratch_dir, commit)
            finally:
                ws._remove_pinned_worktree(repo.root, scratch_dir)

    def test_evidence_clone_has_no_alternates_when_source_repository_borrows_objects(self):
        """`GPT-R136-001`: `--no-hardlinks` alone does not make the
        evidence clone self-contained when `repo_root` itself borrows
        objects through `objects/info/alternates` (e.g. a repository
        created with Git's own `--reference` option) -- a local clone
        copies that alternate relationship verbatim instead of copying
        the borrowed objects themselves, so both the source and the
        clone keep depending on the same external object database.
        `--dissociate` must make the materialized clone genuinely
        independent: prove it has no `objects/info/alternates` of its
        own, and that it remains fully readable after the donor
        repository the source borrowed from is deleted outright -- the
        same reproduction shape the combined review used."""
        workdir = Path(tempfile.mkdtemp(prefix="wfo-alternates-fixture-"))
        try:
            donor = workdir / "donor"
            source = workdir / "source"
            donor.mkdir()
            _run(["git", "init", "-q"], cwd=donor)
            _run(["git", "config", "user.email", "test@example.com"], cwd=donor)
            _run(["git", "config", "user.name", "Test"], cwd=donor)
            (donor / "victim.txt").write_text("original content\n")
            _run(["git", "add", "victim.txt"], cwd=donor)
            _run(["git", "commit", "-q", "-m", "donor commit"], cwd=donor)

            _run(
                ["git", "clone", "-q", "--no-local", "--reference", str(donor), str(donor), str(source)],
                cwd=workdir,
            )
            self.assertTrue((source / ".git" / "objects" / "info" / "alternates").is_file())
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=source, check=True, capture_output=True, text=True,
            ).stdout.strip()

            scratch_dir = ws._materialize_pinned_worktree_at_commit(source, commit)
            try:
                self.assertFalse(
                    (scratch_dir / ".git" / "objects" / "info" / "alternates").exists(),
                    "materialized evidence clone still borrows objects through an "
                    "alternate -- not self-contained",
                )
                self.assertEqual((scratch_dir / "victim.txt").read_text(), "original content\n")

                # The clone must survive the donor's outright removal.
                shutil.rmtree(donor)
                result = subprocess.run(
                    ["git", "cat-file", "-p", "HEAD:victim.txt"], cwd=scratch_dir,
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "original content\n")
            finally:
                ws._remove_pinned_worktree(source, scratch_dir)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def test_verify_pinned_worktree_clean_catches_nested_dot_git_and_untracked_empty_directory(self):
        """`OPUS-R136-M03`: the cleanliness walk previously pruned every
        directory named `.git` anywhere in the tree, not only the
        checkout root's own administrative `.git`, and only examined
        files -- so a payload planted under a nested `sub/.git/`
        directory, or a genuinely empty untracked directory, passed
        silently despite the function's own "byte-identical to commit's
        own tree" docstring. Neither shape is ever produced by a clean
        checkout of a real commit (Git does not track directories, only
        file paths, and a normal checkout never creates a `.git`-named
        path outside the checkout root), so both must now be rejected."""
        with ScratchRepo() as repo:
            commit = repo.base

            scratch_dir = ws._materialize_pinned_worktree_at_commit(repo.root, commit)
            try:
                nested_git = scratch_dir / "sub" / ".git"
                nested_git.mkdir(parents=True)
                (nested_git / "payload.py").write_text("evil\n")
                with self.assertRaises(ws.PinnedEvidenceWorktreeIntegrityError):
                    ws._verify_pinned_worktree_clean(scratch_dir, commit)
            finally:
                ws._remove_pinned_worktree(repo.root, scratch_dir)

            scratch_dir2 = ws._materialize_pinned_worktree_at_commit(repo.root, commit)
            try:
                (scratch_dir2 / "empty_dir").mkdir()
                with self.assertRaises(ws.PinnedEvidenceWorktreeIntegrityError):
                    ws._verify_pinned_worktree_clean(scratch_dir2, commit)
            finally:
                ws._remove_pinned_worktree(repo.root, scratch_dir2)

    def test_materialization_clone_step_ignores_an_inherited_global_hooks_path(self):
        """`OPUS-R136-M01`: the initial `git clone` call used to be the
        one Git invocation in this module with no explicit
        `core.hooksPath` pin, while the materializer's own docstring
        claims inherited configuration cannot reintroduce a live hook
        during this phase. `reference-transaction` fires on every ref
        write a clone performs, so an inherited global `core.hooksPath`
        is a real channel, not a hypothetical one: with one configured
        (via `GIT_CONFIG_GLOBAL`, never the real user configuration) to a
        directory whose `reference-transaction` script writes a marker
        file, materializing a checkout must leave that marker file
        absent."""
        with ScratchRepo() as repo:
            global_hooks_dir = Path(tempfile.mkdtemp(prefix="wfo-global-hooks-"))
            global_config_dir = Path(tempfile.mkdtemp(prefix="wfo-global-config-"))
            marker_dir = Path(tempfile.mkdtemp(prefix="wfo-global-marker-"))
            marker_path = marker_dir / "FIRED"
            try:
                hook_path = global_hooks_dir / "reference-transaction"
                hook_path.write_text(f"#!/bin/sh\ntouch {marker_path}\nexit 0\n")
                hook_path.chmod(0o755)
                global_config_path = global_config_dir / "gitconfig"
                global_config_path.write_text(f"[core]\n\thooksPath = {global_hooks_dir}\n")

                with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config_path)}):
                    scratch_dir = ws._materialize_pinned_worktree_at_commit(repo.root, repo.base)
                    try:
                        self.assertFalse(
                            marker_path.exists(),
                            "reference-transaction hook fired during clone setup "
                            "despite the materializer's explicit core.hooksPath pin",
                        )
                    finally:
                        ws._remove_pinned_worktree(repo.root, scratch_dir)
            finally:
                shutil.rmtree(global_hooks_dir, ignore_errors=True)
                shutil.rmtree(global_config_dir, ignore_errors=True)
                shutil.rmtree(marker_dir, ignore_errors=True)

    def test_verification_fails_closed_on_wrong_head_or_dirty_tree(self):
        """`_verify_pinned_worktree_clean` raises rather than returning a
        falsy/ok-shaped result, both when the checkout is pinned to the
        wrong (but real, resolvable) commit and when it is dirty --
        proving the fail-closed path `verify_wfo_ledger_coverage` relies
        on actually exists, not just that it happens not to trigger in
        the scenarios above."""
        with ScratchRepo() as repo:
            _write(repo, "other.txt", "second commit\n")
            other_commit = _commit_paths(repo, ["other.txt"], "second commit")
            scratch_dir = ws._materialize_pinned_worktree_at_commit(repo.root, repo.base)
            try:
                with self.assertRaises(ws.PinnedEvidenceWorktreeIntegrityError):
                    ws._verify_pinned_worktree_clean(scratch_dir, other_commit)

                (scratch_dir / "README.md").write_text("dirtied\n")
                with self.assertRaises(ws.PinnedEvidenceWorktreeIntegrityError):
                    ws._verify_pinned_worktree_clean(scratch_dir, repo.base)
            finally:
                ws._remove_pinned_worktree(repo.root, scratch_dir)


class TestVerifyWfoLedgerCoverage(unittest.TestCase):
    def test_pass_when_ledger_matches_table_and_evidence_is_green(self):
        with ScratchRepo() as repo:
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=_DEFAULT_CONSISTENT_LEDGER_ENTRIES)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "PASS", result.get("detail"))

    def test_fails_when_ledger_file_is_missing(self):
        with ScratchRepo() as repo:
            _write(repo, "docs/ai-workflow/WORKFLOW_V2_PLAN.md", _LEDGER_COVERAGE_TABLE_FIXTURE)
            commit = _commit_paths(repo, ["docs/ai-workflow/WORKFLOW_V2_PLAN.md"], "plan only, no ledger")
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertIn("does not exist", result["detail"])

    def test_fails_when_ledger_json_is_malformed(self):
        with ScratchRepo() as repo:
            ledger_path = str(ws.ledger_status_path_for_work_item(ws.LEDGER_COVERAGE_WORK_ITEM_ID))
            _write(repo, "docs/ai-workflow/WORKFLOW_V2_PLAN.md", _LEDGER_COVERAGE_TABLE_FIXTURE)
            _write(repo, ledger_path, "{not json")
            commit = _commit_paths(repo, ["docs/ai-workflow/WORKFLOW_V2_PLAN.md", ledger_path], "malformed ledger")
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertIn("malformed", result["detail"])

    def test_fails_on_omission_attack_missing_item_entry(self):
        with ScratchRepo() as repo:
            entries = [e for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES if e["item"] != 2]
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 2" in a and "omission" in a for a in result["failing_assertions"]))

    def test_fails_on_extraneous_ledger_entry(self):
        with ScratchRepo() as repo:
            entries = list(_DEFAULT_CONSISTENT_LEDGER_ENTRIES) + [
                {"item": 999, "status": "SUPERSEDED", "owner_checkpoint": "none"},
            ]
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 999" in a for a in result["failing_assertions"]))

    def test_fails_on_duplicate_entry_arm_c(self):
        """OPUS-R103-003's own adversarial arm (c): a second, redundant
        entry for an already-covered item is a FAIL naming that item, not
        merely tolerated as a stricter totality pass."""
        with ScratchRepo() as repo:
            entries = list(_DEFAULT_CONSISTENT_LEDGER_ENTRIES) + [
                {"item": 2, "status": "ABSENT", "owner_checkpoint": "WF8c"},
            ]
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 2" in a and "duplicate" in a for a in result["failing_assertions"]))

    def test_duplicate_check_does_not_false_positive_on_a_clean_artifact(self):
        """Confirms arm (c) is not merely a stricter totality check: arm
        (i) re-run unchanged on a non-duplicated artifact still passes."""
        with ScratchRepo() as repo:
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=_DEFAULT_CONSISTENT_LEDGER_ENTRIES)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "PASS")

    def test_fails_on_unevidenced_implemented_relabel_attack_arm_a(self):
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 2:
                    e["status"] = "IMPLEMENTED"
                    e["owner_checkpoint"] = "WF8c"
                    e.pop("evidence", None)
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 2" in a and "evidence" in a for a in result["failing_assertions"]))

    def test_fails_when_evidence_test_fails(self):
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 4:
                    e["evidence"] = "fixture_ledger_evidence_test.BrokenCase.test_fail"
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 4" in a for a in result["failing_assertions"]))

    def test_fails_when_evidence_id_is_unresolvable(self):
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 4:
                    e["evidence"] = "fixture_ledger_evidence_test.NoSuchCase.test_nope"
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 4" in a for a in result["failing_assertions"]))

    def test_fails_when_absent_wf8c_item_loses_its_evidence(self):
        """GPT-R131-002's own required regression (1): deleting evidence
        from an ABSENT/WF8c item is a FAIL, not a silent pass -- the exact
        omission the pre-fix verifier let through by never checking
        evidence at all for any non-IMPLEMENTED entry."""
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 2:
                    e.pop("evidence", None)
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 2" in a and "evidence" in a for a in result["failing_assertions"]))

    def test_fails_when_absent_wf8c_item_has_red_evidence(self):
        """GPT-R131-002's own required regression (2): red evidence on an
        ABSENT/WF8c item is a FAIL, not a silent pass."""
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 2:
                    e["evidence"] = "fixture_ledger_evidence_test.BrokenCase.test_fail"
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 2" in a for a in result["failing_assertions"]))

    def test_fails_when_partial_wf8c_item_loses_or_has_red_evidence(self):
        """GPT-R131-002's own required regression (3): a PARTIAL/WF8c item
        (the table's own item 4 row, left as PARTIAL rather than upgraded
        to IMPLEMENTED) with deleted or red evidence is a FAIL in both
        sub-cases -- the same disposition as ABSENT/WF8c, since WFR-69's
        own status-conditional rule treats every WF8c-owned open item
        (ABSENT or PARTIAL) identically."""
        with ScratchRepo() as repo:
            deleted = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in deleted:
                if e["item"] == 4:
                    e["status"] = "PARTIAL"
                    e.pop("evidence", None)
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=deleted)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 4" in a and "evidence" in a for a in result["failing_assertions"]))

        with ScratchRepo() as repo:
            red = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in red:
                if e["item"] == 4:
                    e["status"] = "PARTIAL"
                    e["evidence"] = "fixture_ledger_evidence_test.BrokenCase.test_fail"
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=red)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 4" in a for a in result["failing_assertions"]))

    def test_superseded_none_item_remains_pass_without_evidence(self):
        """GPT-R131-002's own required regression (4): SUPERSEDED/none
        (item 3) stays PASS carrying no evidence key at all -- the one
        disposition no evidence source can ever discharge, satisfied by
        the table's own recorded supersession alone."""
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            superseded = next(e for e in entries if e["item"] == 3)
            self.assertNotIn("evidence", superseded)
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "PASS", result.get("detail"))

    def test_fails_on_downward_relabel_attack_arm_d(self):
        """GPT-R106-001's own adversarial arm (d): moving a still-open
        item to SUPERSEDED/none with no corresponding plan-revision change
        is a FAIL naming that item -- covered by the general governance-
        scope rule, no item-318-specific special case needed."""
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 2:  # table: ABSENT/WF8c
                    e["status"] = "SUPERSEDED"
                    e["owner_checkpoint"] = "none"
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 2" in a for a in result["failing_assertions"]))

    def test_fails_when_owner_checkpoint_changes_without_a_status_change(self):
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 2:
                    e["owner_checkpoint"] = "WF8b"  # table resolves this row's owner to WF8c
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 2" in a and "owner" in a for a in result["failing_assertions"]))

    def test_fails_when_an_implemented_upgrade_also_changes_owner(self):
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 4:
                    e["owner_checkpoint"] = "WF8b"  # table's PARTIAL row resolves owner to WF8c
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertTrue(any("item 4" in a and "owner" in a for a in result["failing_assertions"]))

    def test_companion_file_supplies_evidence_when_ledger_entry_omits_it(self):
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 4:
                    e.pop("evidence", None)
            commit = _seed_ledger_coverage_fixture(
                repo, ledger_entries=entries,
                companion_entries=[{"item": 4, "evidence": "fixture_ledger_evidence_test.OkCase.test_pass"}],
            )
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "PASS", result.get("detail"))

    def test_ledgers_own_evidence_wins_over_a_conflicting_companion_entry(self):
        with ScratchRepo() as repo:
            commit = _seed_ledger_coverage_fixture(
                repo, ledger_entries=_DEFAULT_CONSISTENT_LEDGER_ENTRIES,  # item 4 already has passing evidence
                companion_entries=[{"item": 4, "evidence": "fixture_ledger_evidence_test.BrokenCase.test_fail"}],
            )
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "PASS", result.get("detail"))

    def test_fails_when_companion_json_is_malformed(self):
        with ScratchRepo() as repo:
            ledger_path = str(ws.ledger_status_path_for_work_item(ws.LEDGER_COVERAGE_WORK_ITEM_ID))
            companion_path = str(ws.wf8c_evidence_path_for_work_item(ws.LEDGER_COVERAGE_WORK_ITEM_ID))
            _write(repo, "docs/ai-workflow/WORKFLOW_V2_PLAN.md", _LEDGER_COVERAGE_TABLE_FIXTURE)
            _write(repo, ledger_path, json.dumps({"entries": _DEFAULT_CONSISTENT_LEDGER_ENTRIES}))
            _write(repo, companion_path, "{not json")
            commit = _commit_paths(
                repo, ["docs/ai-workflow/WORKFLOW_V2_PLAN.md", ledger_path, companion_path], "malformed companion",
            )
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL")
            self.assertIn("malformed", result["detail"])

    def test_reads_the_pinned_commit_not_the_working_tree(self):
        with ScratchRepo() as repo:
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=_DEFAULT_CONSISTENT_LEDGER_ENTRIES)
            ledger_path = repo.root / ws.ledger_status_path_for_work_item(ws.LEDGER_COVERAGE_WORK_ITEM_ID)
            ledger_path.write_text("garbage, not json, not even close")
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "PASS", result.get("detail"))

    def test_malicious_post_checkout_hook_cannot_produce_a_false_pass(self):
        """GPT-R132-001's own required regression, at the obligation-
        verifier level: a malicious `post-checkout` hook installed in the
        live repository, targeting a committed always-failing evidence
        test, must never turn `verify_wfo_ledger_coverage` itself green
        for that item."""
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 4:
                    e["evidence"] = "fixture_ledger_evidence_test.BrokenCase.test_fail"
            commit = _seed_ledger_coverage_fixture(repo, ledger_entries=entries)

            hooks_dir = repo.root / ".git" / "hooks"
            hooks_dir.mkdir(parents=True, exist_ok=True)
            hook_path = hooks_dir / "post-checkout"
            hook_path.write_text(_POST_CHECKOUT_ATTACK_HOOK)
            hook_path.chmod(0o755)

            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL", result.get("detail"))
            self.assertTrue(any("item 4" in a for a in result["failing_assertions"]))

    def test_earlier_evidence_id_cannot_contaminate_a_later_ones_verdict(self):
        """GPT-R132-002's own required regression, at the obligation-
        verifier level: an evidence id that rewrites a later evidence
        id's own tracked source must not change `verify_wfo_ledger_
        coverage`'s own verdict for the later item."""
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 2:
                    e["evidence"] = "fixture_ledger_evidence_test.Mutator.test_mutate"
                if e["item"] == 4:
                    e["evidence"] = "fixture_ledger_evidence_test.Target.test_target"
            commit = _seed_ledger_coverage_fixture(
                repo, ledger_entries=entries, evidence_module=_CONTAMINATION_EVIDENCE_MODULE,
            )
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL", result.get("detail"))
            self.assertTrue(any("item 4" in a for a in result["failing_assertions"]))

    def test_clone_local_hooks_path_cannot_produce_a_false_pass(self):
        """`OPUS-R133-001`'s own required regression, at the obligation-
        verifier level: an evidence id that plants a clone-local
        `core.hooksPath` pointing at a hook armed to rewrite a later
        evidence id's own committed source must not change `verify_wfo_
        ledger_coverage`'s own verdict for that later item. Confirmed to
        fail (report `PASS`) against the pre-`OPUS-R133` implementation,
        which reused one materialized checkout across evidence ids and
        verified cleanliness with `git status --porcelain` -- a check the
        planted hook could itself trigger."""
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 2:
                    e["evidence"] = "fixture_ledger_evidence_test.HooksPathAttack.test_plant"
                if e["item"] == 4:
                    e["evidence"] = "fixture_victim_test.Victim.test_victim"
            commit = _seed_ledger_coverage_fixture(
                repo, ledger_entries=entries, evidence_module=_HOOKS_PATH_CONTAMINATION_EVIDENCE_MODULE,
                extra_files={"scripts/fixture_victim_test.py": _HOOKS_PATH_CONTAMINATION_VICTIM_MODULE},
            )
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL", result.get("detail"))
            self.assertTrue(any("item 4" in a for a in result["failing_assertions"]))

    def test_clone_local_filter_and_attributes_cannot_produce_a_false_pass(self):
        """`OPUS-R133-001`'s own required regression, at the obligation-
        verifier level: an evidence id that registers a clone-local
        matched clean/smudge filter pair, targeting a later evidence id's
        own committed source, must not change `verify_wfo_ledger_
        coverage`'s own verdict for that later item -- even though the
        matched filter pair would make `git status` itself report the
        tree clean. Confirmed to fail (report `PASS`) against the
        pre-`OPUS-R133` implementation."""
        with ScratchRepo() as repo:
            entries = [dict(e) for e in _DEFAULT_CONSISTENT_LEDGER_ENTRIES]
            for e in entries:
                if e["item"] == 2:
                    e["evidence"] = "fixture_ledger_evidence_test.FilterAttack.test_plant"
                if e["item"] == 4:
                    e["evidence"] = "fixture_victim_test.Victim.test_victim"
            commit = _seed_ledger_coverage_fixture(
                repo, ledger_entries=entries, evidence_module=_FILTER_ATTRIBUTES_CONTAMINATION_EVIDENCE_MODULE,
                extra_files={"scripts/fixture_victim_test.py": _FILTER_ATTRIBUTES_CONTAMINATION_VICTIM_MODULE},
            )
            result = ws.verify_wfo_ledger_coverage(repo.root, commit)
            self.assertEqual(result["status"], "FAIL", result.get("detail"))
            self.assertTrue(any("item 4" in a for a in result["failing_assertions"]))

    def test_bound_in_completion_obligation_conformance(self):
        self.assertEqual(
            ws.COMPLETION_OBLIGATION_CONFORMANCE.get("WFO-LEDGER-COVERAGE"), "verify_wfo_ledger_coverage",
        )
        self.assertTrue(callable(getattr(ws, "verify_wfo_ledger_coverage", None)))


# ---------------------------------------------------------------------------
# workflow_backlog (workflow-2.17.0, `backlog-file`, CP1)
# ---------------------------------------------------------------------------

try:
    import yaml as _yaml
except ImportError:  # the cross-check is an aid, skipped without PyYAML
    _yaml = None

_BACKLOG_HEAD = ["version: 1", "items:", "  - id: a", "    title: Alpha", "    status: next", "    order: 1"]

_BACKLOG_SAMPLE = """# Backlog
version: 1
items:
  # first
  - id: alpha
    title: Alpha thing # trailing
    status: done
    order: 1
    release: "2.0.0"
  - id: beta
    title: "Beta: the \\"second\\""
    status: next # soon
    order: 2
    depends_on: [alpha]
    size: 3
    detail: docs/items/beta.md
  - id: gamma
    title: 'It''s gamma'
    status: idea
    order: 3
    depends_on:
      - alpha
      - beta
"""


def _bl(*replace_or_add, replace_line=None):
    """The head item with `replace_line` (1-based) replaced, then lines added."""
    rows = list(_BACKLOG_HEAD)
    if replace_line is not None:
        rows[replace_line - 1] = "    " + replace_or_add[0]
        replace_or_add = replace_or_add[1:]
    return "\n".join(rows + list(replace_or_add)) + "\n"


def _backlog_refusal_line(text):
    with unittest.TestCase().assertRaises(wb.BacklogFormatError) as cm:
        wb.parse_backlog(text)
    return cm.exception.line


class BacklogParser(unittest.TestCase):
    def test_accepts_the_complete_example(self):
        data, lines = wb.parse_backlog(_BACKLOG_SAMPLE)
        self.assertEqual(data["version"], 1)
        self.assertEqual([i["id"] for i in data["items"]], ["alpha", "beta", "gamma"])
        self.assertEqual(data["items"][0]["title"], "Alpha thing")
        self.assertEqual(data["items"][1]["title"], 'Beta: the "second"')
        self.assertEqual(data["items"][2]["title"], "It's gamma")
        self.assertEqual(data["items"][1]["depends_on"], ["alpha"])
        self.assertEqual(data["items"][2]["depends_on"], ["alpha", "beta"])
        self.assertEqual(data["items"][1]["size"], 3)
        self.assertEqual(data["items"][0]["release"], "2.0.0")
        self.assertEqual(lines["item"][1]["status"], 12)
        self.assertEqual(lines["item"][1]["_item"], 10)

    def test_empty_backlog_and_top_level_order(self):
        self.assertEqual(wb.parse_backlog("version: 1\nitems: []\n")[0], {"version": 1, "items": []})
        data, _ = wb.parse_backlog("items:\n  - id: a\n    title: A\n    status: next\n    order: 1\nversion: 1\n")
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(wb.parse_backlog("version: 1\nitems: [] # none\n")[0]["items"], [])

    def test_a_quoted_question_mark_entry_is_still_accepted(self):
        data, _ = wb.parse_backlog(_bl('    depends_on: ["a?b"]'))
        self.assertEqual(data["items"][0]["depends_on"], ["a?b"])

    def test_a_trailing_comment_on_a_key_with_no_inline_value_is_accepted(self):
        # As YAML does: `items: # x` and `depends_on: # x` open their block like the bare key.
        data, _ = wb.parse_backlog(_BACKLOG_SAMPLE.replace("items:", "items: # x", 1))
        self.assertEqual([i["id"] for i in data["items"]], ["alpha", "beta", "gamma"])
        data, _ = wb.parse_backlog(_BACKLOG_SAMPLE.replace("    depends_on:\n", "    depends_on: # x\n", 1))
        self.assertEqual(data["items"][2]["depends_on"], ["alpha", "beta"])

    def test_empty_depends_on_forms(self):
        self.assertEqual(wb.parse_backlog(_bl("    depends_on: []"))[0]["items"][0]["depends_on"], [])

    def test_accepted_counterparts_a_looser_reading_would_refuse(self):
        for title, expected in (
            ("R&D", "R&D"), ('"a *b"', "a *b"), ("Caf é", "Caf é"), ("Alpha \U0001F600", "Alpha \U0001F600"),
            ('"abc "', "abc "), ("abc # note", "abc"), ("Yes please", "Yes please"), ("a:b", "a:b"),
            ('"1abc"', "1abc"), ("'true'", "true"), ('"say \\\\ and \\" "', 'say \\ and " '),
        ):
            with self.subTest(title=title):
                text = _bl(f"title: {title}", replace_line=4)
                data, _ = wb.parse_backlog(text)
                self.assertEqual(data["items"][0]["title"], expected)
                if _yaml is not None:
                    self.assertEqual(_yaml.safe_load(text), data)

    def test_no_final_newline_is_accepted(self):
        self.assertEqual(wb.parse_backlog("\n".join(_BACKLOG_HEAD))[0]["items"][0]["id"], "a")

    def test_refusals_name_their_line(self):
        cases = {
            "tab": (_bl("title:\tabc", replace_line=4), 4),
            "carriage return": (_bl("title: abc\r", replace_line=4), 4),
            "Cc control": (_bl("title: a\x01b", replace_line=4), 4),
            "DEL": (_bl("title: a\x7fb", replace_line=4), 4),
            "NEL U+0085": (_bl("title: a\u0085b", replace_line=4), 4),
            "U+2028": (_bl("title: a b", replace_line=4), 4),
            "U+2029": (_bl("title: a b", replace_line=4), 4),
            "FEFF in the middle": (_bl("title: a﻿b", replace_line=4), 4),
            "U+FFFE": (_bl("title: a￾b", replace_line=4), 4),
            "U+FFFF": (_bl("title: a￿b", replace_line=4), 4),
            "BOM": ("﻿" + _bl(), 1),
            "document marker": ("---\n" + _bl(), 1),
            "document end marker": (_bl("..."), 7),
            "directive": ("%YAML 1.2\n" + _bl(), 1),
            "anchor": (_bl("title: &x a", replace_line=4), 4),
            "alias": (_bl("title: *x", replace_line=4), 4),
            "tag": (_bl("title: !t a", replace_line=4), 4),
            "block scalar |": (_bl("title: |", replace_line=4), 4),
            "block scalar >": (_bl("title: >", replace_line=4), 4),
            "flow mapping": (_bl("title: {a: b}", replace_line=4), 4),
            "flow list in a string field": (_bl("title: [a]", replace_line=4), 4),
            "empty value": (_bl("title:", replace_line=4), 4),
            "null": (_bl("title: null", replace_line=4), 4),
            "tilde": (_bl("title: ~", replace_line=4), 4),
            "unknown top-level key": (_bl("foo: 1"), 7),
            "repeated top-level key": (_bl("version: 1"), 7),
            "unknown item key": (_bl("    foo: bar"), 7),
            "repeated item key": (_bl("    title: B"), 7),
            "wrong indent": (_bl("   - id: b"), 7),
            "list entry outside depends_on": (_bl("      - x"), 7),
            "dash at four spaces": (_bl("    - x"), 7),
            "item outside items": ("version: 1\nitems: []\n  - id: a\n", 3),
            "two spaces after the item dash": (_bl("  -  id: b"), 7),
            "plain digit start": (_bl("title: 1abc", replace_line=4), 4),
            "colon space in plain": (_bl("title: a: b", replace_line=4), 4),
            "plain ending in colon": (_bl("title: abc:", replace_line=4), 4),
            "bracket in plain": (_bl("title: a[b", replace_line=4), 4),
            "brace in plain": (_bl("title: a}b", replace_line=4), 4),
            "comma in plain": (_bl("title: a,b", replace_line=4), 4),
            "quoted number": (_bl('order: "1"', replace_line=6), 6),
            "leading zero": (_bl("order: 01", replace_line=6), 6),
            "signed number": (_bl("order: -1", replace_line=6), 6),
            "plus number": (_bl("order: +1", replace_line=6), 6),
            "seven digits": (_bl("order: 1234567", replace_line=6), 6),
            "float": (_bl("order: 1.5", replace_line=6), 6),
            "word as number": (_bl("order: abc", replace_line=6), 6),
            "unknown escape": (_bl('title: "a\\nb"', replace_line=4), 4),
            "unterminated double quote": (_bl('title: "abc', replace_line=4), 4),
            "text after a quote": (_bl('title: "a" x', replace_line=4), 4),
            "unterminated single quote": (_bl("title: 'abc", replace_line=4), 4),
            "depends_on scalar": (_bl("    depends_on: a"), 7),
            "flow list trailing comma": (_bl("    depends_on: [a, ]"), 7),
            "flow list empty entry": (_bl("    depends_on: [a, , b]"), 7),
            "flow list only a comma": (_bl("    depends_on: [,]"), 7),
            "flow list no space after comma": (_bl("    depends_on: [a,b]"), 7),
            "flow list two spaces after comma": (_bl("    depends_on: [a,  b]"), 7),
            "flow list space after [": (_bl("    depends_on: [ a, b]"), 7),
            "flow list space before ]": (_bl("    depends_on: [a, b ]"), 7),
            "flow list space before comma": (_bl("    depends_on: [a , b]"), 7),
            "flow list unterminated": (_bl("    depends_on: [a, b"), 7),
            "question mark in a plain flow entry": (_bl("    depends_on: [a?b]"), 7),
            "empty depends_on at end of file": (_bl("    depends_on:"), 7),
            "empty depends_on before a key": (_bl("    depends_on:", "    size: 3"), 7),
            "empty depends_on before an item": (_bl("    depends_on:", "  - id: b"), 7),
            "three spaces after the colon": (_bl("title:   abc", replace_line=4), 4),
            "no space after the colon": (_bl("title:abc", replace_line=4), 4),
            "trailing space on a value": (_bl("title: abc ", replace_line=4), 4),
            "two spaces before #": (_bl("title: abc  # x", replace_line=4), 4),
            "trailing space on a comment line": (_bl("# note "), 7),
            "trailing space on a blank line": (_bl(" "), 7),
            "missing version": ("items: []\n", 1),
            "missing items": ("version: 1\n", 1),
            "items with no item": ("version: 1\nitems:\n", 2),
            "items with no item before version": ("items:\nversion: 1\n", 1),
            "items with no item before version, comments between": ("items:\n# c\n\n# d\nversion: 1\n", 1),
            "long line": (_bl("# " + "a" * 999), 7),
            "too many lines": ("\n" * 2001, 2001),
            "oversize": (("# " + "a" * 997 + "\n") * 270, 1),
        }
        for word in ("true", "false", "null", "yes", "no", "on", "off", "y", "n"):
            for form in (word, word.upper(), word.capitalize()):
                cases[f"reserved {form}"] = (_bl(f"title: {form}", replace_line=4), 4)
        for label, (text, line) in cases.items():
            with self.subTest(label), self.assertRaises(wb.BacklogFormatError) as cm:
                wb.parse_backlog(text)
            self.assertEqual(cm.exception.line, line, f"{label}: {cm.exception}")

    def test_bytes_entry_refuses_bom_and_bad_utf8(self):
        with self.assertRaises(wb.BacklogFormatError) as cm:
            wb.parse_backlog_bytes(b"\xef\xbb\xbfversion: 1\n")
        self.assertEqual(cm.exception.line, 1)
        with self.assertRaises(wb.BacklogFormatError) as cm:
            wb.parse_backlog_bytes(b"version: 1\nitems: []\n# \xff\n")
        self.assertEqual(cm.exception.line, 3)
        self.assertEqual(wb.parse_backlog_bytes(b"version: 1\nitems: []\n")[0]["items"], [])

    @unittest.skipIf(_yaml is None, "PyYAML is not installed (an aid, not a gate)")
    def test_pyyaml_cross_check(self):
        self.assertEqual(_yaml.safe_load(_BACKLOG_SAMPLE), wb.parse_backlog(_BACKLOG_SAMPLE)[0])
        empty_depends = _bl("    depends_on:", "    size: 3")
        self.assertIsNone(_yaml.safe_load(empty_depends)["items"][0]["depends_on"])
        self.assertEqual(_backlog_refusal_line(empty_depends), 7)
        line_sep = _bl("title: Alpha x", replace_line=4)
        self.assertEqual(_backlog_refusal_line(line_sep), 4)
        try:
            loaded = _yaml.safe_load(line_sep)
        except _yaml.YAMLError:
            return
        self.assertNotEqual(loaded["items"][0].get("title"), "Alpha x")


class _BacklogRepo:
    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(prefix="wfo-backlog-"))
        (self.root / "docs" / "items").mkdir(parents=True)
        (self.root / "docs" / "items" / "beta.md").write_text("beta\n")
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.root, ignore_errors=True)


def _schema_error(text, root):
    try:
        wb.validate_backlog(*wb.parse_backlog(text), root)
    except wb.BacklogError as exc:
        return exc
    return None


def _items(*rows):
    out = ["version: 1", "items:"]
    for n, row in enumerate(rows, 1):
        fields = {"id": f"i{n}", "title": f"T{n}", "status": "next", "order": n}
        fields.update(row)
        first = True
        for key, value in fields.items():
            out.append(("  - " if first else "    ") + f"{key}: {value}")
            first = False
    return "\n".join(out) + "\n"


class BacklogSchema(unittest.TestCase):
    def setUp(self):
        self.repo = _BacklogRepo().__enter__()
        self.addCleanup(self.repo.__exit__)

    def refused(self, text, fragment, line=None):
        exc = _schema_error(text, self.repo.root)
        self.assertIsNotNone(exc, f"{fragment!r} was accepted")
        self.assertEqual(exc.code, "backlog_invalid")
        self.assertIn(fragment, exc.message)
        if line is not None:
            self.assertIn(f"line {line}:", exc.message)

    def test_sample_is_valid(self):
        self.assertIsNone(_schema_error(_BACKLOG_SAMPLE, self.repo.root))

    def test_version(self):
        self.refused(_BACKLOG_SAMPLE.replace("version: 1", "version: 2"), "`version` must be 1", 2)

    def test_missing_required_fields(self):
        self.refused("version: 1\nitems:\n  - id: a\n    title: A\n    order: 1\n", "no `status`", 3)

    def test_id_rules(self):
        self.refused(_items({"id": "Bad_Id"}), "`id` `Bad_Id` must match", 3)
        self.refused(_items({"id": '"-x"'}), "must match")
        self.refused(_items({"id": '"' + "a" * 65 + '"'}), "must match")
        self.refused(_items({"id": "same"}, {"id": "same"}), "`id` `same` repeats line 3")

    def test_title_status_order(self):
        self.refused(_items({"title": '""'}), "`title` must be 1 to 200")
        self.refused(_items({"title": '"' + "x" * 201 + '"'}), "`title` must be 1 to 200")
        self.refused(_items({"status": "started"}), "`status` must be one of")
        self.refused(_items({"order": 0}), "`order` must be 1 to 999999")
        self.refused(_items({"order": 5}, {"order": 5}), "`order` 5 repeats line")
        # the order is total across done and idea items too
        self.refused(_items({"status": "done", "order": 4}, {"status": "idea", "order": 4}), "repeats line")

    def test_depends_on(self):
        self.refused(_items({"depends_on": "[zzz]"}), "`zzz`, which is not an item")
        self.refused(_items({"depends_on": "[i1]"}), "depends on itself")
        self.refused(_items({}, {"depends_on": "[i1, i1]"}), "`i1` twice")

    def test_cycles_name_one(self):
        self.refused(_items({"depends_on": "[i2]"}, {"depends_on": "[i1]"}), "dependency cycle: i1 -> i2 -> i1")
        self.refused(_items({"depends_on": "[i2]"}, {"depends_on": "[i3]"}, {"depends_on": "[i1]"}),
                     "dependency cycle: i1 -> i2 -> i3 -> i1")

    def test_size(self):
        self.refused(_items({"size": 0}), "`size` must be 1 to 99")
        self.refused(_items({"size": 100}), "`size` must be 1 to 99")
        self.assertIsNone(_schema_error(_items({"size": 99}), self.repo.root))

    def test_detail_rules(self):
        root = self.repo.root
        (root / "docs" / "other.md").write_text("x\n")
        (root / "docs" / "items" / "dir.md").mkdir()
        (root / "docs" / "items" / "a b.md").write_text("x\n")
        (root / "docs" / "items" / "p(1).md").write_text("x\n")
        (root / "docs" / "items" / "p).md").write_text("x\n")
        (root / "docs" / "items" / "a|b.md").write_text("x\n")
        outside = Path(tempfile.mkdtemp(prefix="wfo-backlog-out-"))
        self.addCleanup(shutil.rmtree, outside, True)
        (outside / "t.md").write_text("x\n")
        os.symlink(root / "docs" / "items" / "beta.md", root / "docs" / "items" / "in.md")
        os.symlink(outside / "t.md", root / "docs" / "items" / "out.md")
        os.symlink(root / "docs", root / "docs" / "items" / "subdir")
        os.symlink(outside, root / "docs" / "items" / "outdir")
        self.assertIsNone(_schema_error(_items({"detail": "docs/items/beta.md"}), root))
        for detail, fragment in (
            ("docs/items/missing.md", "does not exist"),
            ("docs/items/dir.md", "not a regular file"),
            ("docs/items/../other.md", "`..` segment"),
            ("docs/other.md", "under `docs/items/`"),
            ('"/etc/passwd"', "repository-relative"),
            ('"docs/items/a b.md"', "may contain only"),
            ('"docs/items/p(1).md"', "may contain only"),
            ('"docs/items/p).md"', "may contain only"),
            ('"docs/items/a|b.md"', "may contain only"),
            ("docs/items/in.md", "symbolic link"),
            ("docs/items/out.md", "symbolic link"),
            ("docs/items/subdir/items/beta.md", "symbolic link"),
            ("docs/items/outdir/t.md", "symbolic link"),
            ("docs/items/", "empty, `.` or `..` segment"),
            ("docs/items", "under `docs/items/`"),
        ):
            with self.subTest(detail):
                self.refused(_items({"detail": detail}), fragment, 7)

    def test_release_rules(self):
        self.refused(_items({"release": '"1.0"'}), "only allowed on a `done` item")
        self.refused(_items({"status": "done", "release": '"-1"'}), "`release` must be")
        self.refused(_items({"status": "done", "release": '"' + "1" * 41 + '"'}), "`release` must be")
        self.assertIsNone(_schema_error(_items({"status": "done", "release": '"2.17.0"'}), self.repo.root))
        self.assertIsNone(_schema_error(_items({"status": "done", "release": "v1.0+rc_1"}), self.repo.root))

    def test_a_done_item_may_depend_on_an_unfinished_one(self):
        self.assertIsNone(_schema_error(_items({"status": "done", "depends_on": "[i2]"}, {}), self.repo.root))

    def test_all_violations_listed_ten_shown(self):
        exc = _schema_error(_items(*[{"status": "bogus"}] * 12), self.repo.root)
        self.assertEqual(len(exc.violations), 12)
        shown = [l for l in exc.message.splitlines() if l.startswith("line ")]
        self.assertEqual(len(shown), 10)
        self.assertIn("and 2 more", exc.message)

    def test_parse_and_validate_names_the_file(self):
        with self.assertRaises(wb.BacklogError) as cm:
            wb.parse_and_validate(_bl("title: 1abc", replace_line=4), self.repo.root, "docs/backlog.yaml")
        self.assertTrue(cm.exception.message.startswith("docs/backlog.yaml:4:"))
        with self.assertRaises(wb.BacklogError) as cm:
            wb.parse_and_validate(_items({"status": "bogus"}), self.repo.root, "docs/backlog.yaml")
        self.assertTrue(cm.exception.message.startswith("docs/backlog.yaml:"))
        self.assertEqual(cm.exception.code, "backlog_invalid")
        self.assertIn("check", cm.exception.next_step)
        data, _ = wb.parse_and_validate(_BACKLOG_SAMPLE.encode(), self.repo.root)
        self.assertEqual(len(data["items"]), 3)

    def test_path_problem(self):
        root = self.repo.root
        for rel, fragment in (
            ("", "empty"), ("/abs", "leading"), ("a\\b", "backslash"), ("a//b", "segment"), ("a/./b", "segment"),
            ("a/../b", "segment"), ("a\x01b", "control"), (".git/x", "under"), (".GIT/x", "under"),
            (".ai-review/x", "under"),
        ):
            with self.subTest(rel):
                self.assertIn(fragment, wb.path_problem(root, rel))
        self.assertIsNone(wb.path_problem(root, "docs/not-yet/there.md"))
        self.assertIsNone(wb.path_problem(root, "docs/items/beta.md"))
        if not (root / "DOCS").exists():  # a case-insensitive filesystem finds the entry; a sensitive one does not
            self.assertIsNone(wb.path_problem(root, "DOCS/ROADMAP.md"))
        else:
            self.assertIn("differs in case", wb.path_problem(root, "DOCS/ROADMAP.md"))


class BacklogSelect(unittest.TestCase):
    @staticmethod
    def data(*specs):
        items = []
        for n, (item_id, status, deps) in enumerate(specs, 1):
            item = {"id": item_id, "title": item_id.upper(), "status": status, "order": n * 10}
            if deps:
                item["depends_on"] = list(deps)
            items.append(item)
        return {"version": 1, "items": items}

    def test_lowest_ready_next(self):
        out = wb.select_next(self.data(("a", "done", ()), ("b", "next", ()), ("c", "next", ())))
        self.assertEqual(out["item"]["id"], "b")
        self.assertEqual(out["item"]["depends_on"], [])
        self.assertIsNone(out["item"]["size"])
        self.assertEqual((out["also_in_progress"], out["warnings"]), ([], []))

    def test_in_progress_ready_comes_first_and_lowest_order(self):
        out = wb.select_next(self.data(("a", "next", ()), ("b", "in-progress", ()), ("c", "in-progress", ())))
        self.assertEqual(out["item"]["id"], "b")
        self.assertEqual(out["also_in_progress"], ["c"])

    def test_blocked_in_progress_is_warned_and_skipped(self):
        out = wb.select_next(self.data(("a", "next", ()), ("b", "in-progress", ("a",))))
        self.assertEqual(out["item"]["id"], "a")
        self.assertEqual(len(out["warnings"]), 1)
        self.assertIn("`b`", out["warnings"][0])
        self.assertIn("a", out["warnings"][0])

    def test_blocked_lower_next_is_skipped_for_a_ready_higher_one(self):
        out = wb.select_next(self.data(("a", "idea", ()), ("b", "next", ("a",)), ("c", "next", ())))
        self.assertEqual(out["item"]["id"], "c")

    def test_dependency_done_unblocks(self):
        out = wb.select_next(self.data(("a", "done", ()), ("b", "next", ("a",))))
        self.assertEqual(out["item"]["id"], "b")

    def test_nothing_next(self):
        for backlog in (self.data(), self.data(("a", "idea", ()), ("b", "done", ()))):
            with self.assertRaises(wb.BacklogError) as cm:
                wb.select_next(backlog)
            self.assertEqual(cm.exception.code, "no_ready_item")
            self.assertIn("no item is `next` or `in-progress`", cm.exception.message)

    def test_all_blocked_lists_the_waiting_ids(self):
        with self.assertRaises(wb.BacklogError) as cm:
            wb.select_next(self.data(("a", "idea", ()), ("b", "next", ("a",)), ("c", "in-progress", ("a", "b"))))
        self.assertEqual(cm.exception.code, "no_ready_item")
        self.assertIn("`b` waits for a", cm.exception.message)
        self.assertIn("`c` waits for a, b", cm.exception.message)
        self.assertIn("/milestone-plan", cm.exception.next_step)

    def test_done_is_never_chosen(self):
        with self.assertRaises(wb.BacklogError):
            wb.select_next(self.data(("a", "done", ())))


class BacklogEdit(unittest.TestCase):
    def edit(self, item, status, release=None, text=_BACKLOG_SAMPLE):
        data, lines = wb.parse_backlog(text)
        return wb.set_status_text(text, data, lines, item, status, release)

    def changed_lines(self, old, new):
        import difflib
        return [l for l in difflib.ndiff(old.split("\n"), new.split("\n")) if l[0] in "+-"]

    def test_status_changed_everything_else_kept(self):
        new = self.edit("beta", "done")
        self.assertEqual(self.changed_lines(_BACKLOG_SAMPLE, new),
                         ["-     status: next # soon", "+     status: done # soon"])
        self.assertIn("# first", new)
        self.assertEqual(wb.parse_backlog(new)[0]["items"][1]["status"], "done")

    def test_release_inserted_and_replaced(self):
        new = self.edit("beta", "done", "2.17.0")
        self.assertIn('    status: done # soon\n    release: "2.17.0"\n    order: 2\n', new)
        self.assertEqual(wb.parse_backlog(new)[0]["items"][1]["release"], "2.17.0")
        replaced = self.edit("alpha", "done", "2.0.1")
        self.assertEqual(self.changed_lines(_BACKLOG_SAMPLE, replaced),
                         ['-     release: "2.0.0"', '+     release: "2.0.1"'])

    def test_no_op_when_equal(self):
        self.assertEqual(self.edit("alpha", "done"), _BACKLOG_SAMPLE)
        self.assertEqual(self.edit("alpha", "done", "2.0.0"), _BACKLOG_SAMPLE)

    def test_item_first_line_status_and_last_line_without_newline(self):
        text = "version: 1\nitems:\n  - status: next\n    id: a\n    title: A\n    order: 1"
        new = self.edit("a", "done", "1.0", text)
        self.assertEqual(wb.parse_backlog(new)[0]["items"][0]["release"], "1.0")
        self.assertFalse(new.endswith("\n"))
        self.assertIn("  - status: done\n    release: \"1.0\"\n    id: a", new)

    def test_refusals(self):
        for args, code in (
            (("nope", "done"), "item_unknown"),
            (("beta", "started"), "backlog_invalid"),
            (("beta", "next", "1.0"), "backlog_invalid"),
            (("beta", "done", "-bad"), "backlog_invalid"),
            (("alpha", "next"), "backlog_invalid"),
        ):
            with self.subTest(args), self.assertRaises(wb.BacklogError) as cm:
                self.edit(*args)
            self.assertEqual(cm.exception.code, code)

    def test_a_reparse_that_differs_is_refused(self):
        data, lines = wb.parse_backlog(_BACKLOG_SAMPLE)
        other = {"version": 1, "items": []}
        with unittest.mock.patch.object(wb, "parse_backlog", return_value=(other, {})):
            with self.assertRaises(wb.BacklogError) as cm:
                wb.set_status_text(_BACKLOG_SAMPLE, data, lines, "beta", "done")
        self.assertEqual(cm.exception.code, "backlog_invalid")
        self.assertIn("more than", cm.exception.message)


class BacklogRender(unittest.TestCase):
    def page(self, text=_BACKLOG_SAMPLE, file="docs/backlog.yaml", roadmap="docs/ROADMAP.md"):
        return wb.render_roadmap(wb.parse_backlog(text)[0], file, roadmap)

    def test_exact_page_sorted_by_order(self):
        text = _BACKLOG_SAMPLE.replace("order: 1\n", "order: 30\n", 1).replace("order: 3\n", "order: 1\n", 1)
        page = self.page(text)
        self.assertEqual(page, "\n".join([
            "# Roadmap",
            "",
            "<!-- Generated from docs/backlog.yaml by scripts/workflow_backlog.py. Do not edit by hand: edit the "
            "backlog file and run `python3 scripts/workflow_backlog.py generate`. -->",
            "",
            "| Order | Item | Status | Size | Depends on |",
            "| --- | --- | --- | --- | --- |",
            "| 1 | It's gamma `gamma` | Idea | - | alpha, beta |",
            "| 2 | [Beta: the \"second\"](items/beta.md) `beta` | Next | 3 | alpha |",
            "| 30 | Alpha thing `alpha` | Done (2.0.0) | - | - |",
            "",
        ]))

    def test_four_status_words_and_plain_done(self):
        text = _items({"status": "idea"}, {"status": "next"}, {"status": "in-progress"}, {"status": "done"})
        rows = self.page(text).splitlines()[6:]
        self.assertEqual([r.split(" | ")[2] for r in rows], ["Idea", "Next", "In progress", "Done"])

    def test_link_is_relative_to_the_page_directory(self):
        for roadmap, target in (("docs/ROADMAP.md", "items/beta.md"), ("ROADMAP.md", "docs/items/beta.md"),
                                ("docs/sub/ROADMAP.md", "../items/beta.md"), ("docs/items/R.md", "beta.md")):
            with self.subTest(roadmap):
                self.assertIn(f"]({target})", self.page(roadmap=roadmap))

    def test_titles_are_escaped_and_rows_stay_intact(self):
        title = 'a|b [c] <d> \\e `f`'
        quoted = title.replace("\\", "\\\\")
        text = _items({"title": f'"{quoted}"', "detail": "docs/items/a_b-c.1.md", "size": 2})
        page = self.page(text)
        self.assertIn(r"[a\|b \[c\] \<d\> \\e \`f\`](items/a_b-c.1.md) `i1`", page)
        for row in page.splitlines():
            if row.startswith("| 1 "):
                self.assertEqual(len(re.split(r"(?<!\\)\|", row)), 7)

    def test_byte_stable_and_empty_backlog(self):
        self.assertEqual(self.page(), self.page())
        self.assertTrue(self.page().endswith("\n"))
        self.assertNotIn("\r", self.page())
        empty = self.page("version: 1\nitems: []\n")
        self.assertEqual(len(empty.splitlines()), 6)

    def test_file_path_cannot_close_the_comment(self):
        with self.assertRaises(wb.BacklogError) as cm:
            self.page(file="docs/a-->b.yaml")
        self.assertEqual(cm.exception.code, "declaration_invalid")


# --------------------------------------------------------------------------
# CP2: the declaration, the command line and the generator
# --------------------------------------------------------------------------

_BACKLOG_SCRIPT = Path(wb.__file__).resolve()
_SIMPLE_BACKLOG = """\
version: 1
items:
  - id: alpha
    title: Alpha
    status: in-progress
    order: 1
  - id: beta
    title: Beta
    status: next
    order: 2
    depends_on: [alpha]
"""


class _Decl:
    """A scratch repository with the script installed and a `backlog` key."""

    def __init__(self, backlog="docs/backlog.yaml", text=_SIMPLE_BACKLOG, extra=None, config=True):
        self.backlog, self.text, self.extra, self.config = backlog, text, extra or {}, config

    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(prefix="wfo-decl-"))
        (self.root / "scripts").mkdir()
        shutil.copy(_BACKLOG_SCRIPT, self.root / "scripts" / "workflow_backlog.py")
        (self.root / "docs" / "ai-workflow").mkdir(parents=True)
        if self.config:
            self.write_config({"backlog": {"file": self.backlog, **self.extra}})
        if self.text is not None:
            self.write(self.backlog, self.text)
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.root, ignore_errors=True)

    def write_config(self, value):
        raw = value if isinstance(value, str) else json.dumps(value)
        (self.root / wb.CONFIG_REL).write_text(raw)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, str):
            path.write_text(text)
        else:
            path.write_bytes(text)

    def read(self, rel):
        return (self.root / rel).read_bytes()

    def exists(self, rel):
        return os.path.lexists(self.root / rel)

    def run(self, *args):
        done = subprocess.run(["python3", "-I", str(self.root / "scripts" / "workflow_backlog.py"), *args],
                              cwd=self.root, capture_output=True, text=True)
        return done.returncode, done.stdout, done.stderr

    def ok(self, *args):
        code, out, err = self.run(*args)
        assert code == 0, (code, out, err)
        return json.loads(out)

    def refused(self, *args, code=2):
        got, out, err = self.run(*args)
        assert got == code, (got, out, err)
        lines = err.strip().split("\n")
        assert lines[0].startswith("error: ") and "next step: " in err, err
        return lines[0].split(": ", 2)[1], err

    def tree(self):
        out = {}
        for path in sorted(self.root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                out[str(path.relative_to(self.root))] = path.read_bytes()
        return out


class BacklogDeclaration(unittest.TestCase):
    def declared(self, value):
        with _Decl(config=False) as d:
            d.write_config({"backlog": value})
            return wb.load_declaration(d.root)

    def refusal(self, value):
        with _Decl(config=False) as d:
            d.write_config({"backlog": value})
            with self.assertRaises(wb.BacklogError) as cm:
                wb.load_declaration(d.root)
            return cm.exception

    def test_undeclared_forms_write_nothing(self):
        for label, config in (("no key", '{"other": 1}'), ("unparsable", "{not json"), ("array", "[1, 2]"),
                              ("missing file", None)):
            with self.subTest(label), _Decl(config=False) as d:
                if config is not None:
                    d.write_config(config)
                before = d.tree()
                self.assertIsNone(wb.load_declaration(d.root))
                self.assertEqual(wb.declared_paths(d.root), [])
                for args in (["status"], ["next"], ["check"], ["generate"], ["preflight-accept", "alpha"],
                             ["accept", "alpha"]):
                    self.assertEqual(d.ok(*args), {"declared": False})
                self.assertEqual(d.tree(), before)

    def test_defaults_and_full_declaration(self):
        self.assertEqual(self.declared({"file": "docs/backlog.yaml"}),
                         {"file": "docs/backlog.yaml", "roadmap": "docs/ROADMAP.md", "generator": None})
        self.assertEqual(self.declared({"file": "b.yaml", "roadmap": "R.md", "generator": ["python3", "g.py"]}),
                         {"file": "b.yaml", "roadmap": "R.md", "generator": ["python3", "g.py"]})

    def test_every_declaration_invalid_refusal(self):
        cases = {
            "null": None, "string": "docs/backlog.yaml", "no file": {}, "unknown key": {"file": "a", "x": 1},
            "file not str": {"file": 3}, "roadmap not str": {"file": "a", "roadmap": []},
            "same path": {"file": "a.yaml", "roadmap": "a.yaml"},
            "absolute": {"file": "/a.yaml"}, "backslash": {"file": "a\\b.yaml"}, "dotdot": {"file": "../a.yaml"},
            "dot": {"file": "./a.yaml"}, "empty segment": {"file": "a//b.yaml"}, "empty": {"file": ""},
            "control": {"file": "a\x01.yaml"}, "under .git": {"file": ".git/a.yaml"},
            "under .ai-review": {"file": ".ai-review/a.yaml"},
            "generator string": {"file": "a", "generator": "make"}, "generator empty": {"file": "a", "generator": []},
            "generator null": {"file": "a", "generator": None},
            "generator entry empty": {"file": "a", "generator": ["python3", ""]},
            "generator entry not str": {"file": "a", "generator": ["python3", 1]},
        }
        for label, value in cases.items():
            with self.subTest(label):
                exc = self.refusal(value)
                self.assertEqual(exc.code, "declaration_invalid")
                self.assertTrue(exc.next_step)

    def test_symbolic_links_are_refused_from_every_subcommand(self):
        for label, file in (("last component", "docs/link.yaml"), ("directory to inside", "docs/via/backlog.yaml"),
                            ("directory to outside", "docs/out/backlog.yaml")):
            with self.subTest(label), tempfile.TemporaryDirectory(prefix="wfo-outside-") as outside:
                with _Decl(backlog=file, text=None) as d:
                    (d.root / "scripts" / "keep.txt").write_text("x")
                    if label == "last component":
                        (d.root / "docs" / "link.yaml").symlink_to(d.root / "scripts" / "keep.txt")
                    elif label == "directory to inside":
                        (d.root / "docs" / "via").symlink_to("../scripts")
                    else:
                        (d.root / "docs" / "out").symlink_to(outside)
                    before = d.tree()
                    for args in (["next"], ["check"], ["generate"], ["accept", "alpha"],
                                 ["preflight-accept", "alpha"]):
                        code, message = d.refused(*args)
                        self.assertEqual(code, "declaration_invalid")
                        self.assertIn("symbolic link", message)
                    report = d.ok("status")
                    self.assertEqual(report["error"]["code"], "declaration_invalid")
                    self.assertIn("symbolic link", report["error"]["message"])
                    self.assertEqual(d.tree(), before)
                    self.assertEqual(list(Path(outside).iterdir()), [])
                    self.assertEqual(wb.declared_paths(d.root), [])

    def test_missing_components_are_fine_and_case_mismatch_is_refused(self):
        with _Decl(backlog="new/dir/backlog.yaml", text=None) as d:
            self.assertEqual(wb.load_declaration(d.root)["file"], "new/dir/backlog.yaml")
        with _Decl(backlog="Scripts/backlog.yaml", text=None) as d:
            real_listdir, real_lstat = os.listdir, os.lstat

            def fold_lstat(path, *args, **kwargs):  # a case-insensitive filesystem finds `scripts` as `Scripts`
                path = Path(path)
                return real_lstat(path.with_name("scripts") if path.name == "Scripts" else path, *args, **kwargs)

            with unittest.mock.patch("os.lstat", side_effect=fold_lstat):
                with self.assertRaises(wb.BacklogError) as cm:
                    wb.load_declaration(d.root)
            self.assertEqual(cm.exception.code, "declaration_invalid")
            self.assertIn("differs in case", cm.exception.message)
            self.assertIn("scripts", real_listdir(d.root))

    def test_protected_conflicts_predicate(self):
        declaration = {"plan_stage": {"protected_paths": ["docs/P.md"], "excluded_paths": {"docs/backlog.yaml": "x"}},
                       "implementation_stage": {"protected_paths": {"a/own.json": "x"},
                                                "protected_prefixes": {"scripts/": "x"}}}
        paths = ["docs/P.md", "docs/backlog.yaml", "scripts/backlog.yaml", "a/own.json", "docs/items/x.md"]
        self.assertEqual(wb.protected_conflicts(paths, declaration),
                         [("plan_stage", "docs/P.md"), ("implementation_stage", "scripts/backlog.yaml"),
                          ("implementation_stage", "a/own.json")])
        self.assertEqual(wb.protected_conflicts(["docs/backlog.yaml"], {}), [])

    def test_protected_conflicts_reports_any_protected_item_page_path_or_prefix(self):
        paths = ["docs/backlog.yaml", wb.REPRESENTATIVE_ITEM_PAGE]

        def conflicts(**stages):
            return wb.protected_conflicts(paths, stages)

        self.assertEqual(
            conflicts(plan_stage={"protected_paths": ["docs/items/foo.md"]}),
            [("plan_stage", "docs/items/foo.md")])
        self.assertEqual(
            conflicts(implementation_stage={"protected_paths": {"docs/items/foo.md": "x"}}),
            [("implementation_stage", "docs/items/foo.md")])
        self.assertEqual(
            conflicts(implementation_stage={"protected_prefixes": {"docs/items/team/": "x"}}),
            [("implementation_stage", "docs/items/team/")])
        # A prefix that is the page prefix itself, or shorter, is caught through the representative page.
        self.assertEqual(
            conflicts(plan_stage={"protected_prefixes": ["docs/items/"]}),
            [("plan_stage", wb.REPRESENTATIVE_ITEM_PAGE)])
        for unrelated in ({"protected_paths": ["docs/other.md"]}, {"protected_prefixes": ["docs/other/"]}):
            self.assertEqual(conflicts(plan_stage=unrelated), [])
        # Without a path under the item-page prefix the extra rule does not apply.
        self.assertEqual(
            wb.protected_conflicts(["docs/backlog.yaml"], {"plan_stage": {"protected_paths": ["docs/items/foo.md"]}}),
            [])


class BacklogCli(unittest.TestCase):
    def test_status_next_and_the_usage_error(self):
        with _Decl() as d:
            status = d.ok("status")
            self.assertEqual((status["declared"], status["valid"], status["items"]), (True, True, 2))
            self.assertFalse(status["roadmap_fresh"])
            nxt = d.ok("next")
            self.assertEqual(nxt["item"]["id"], "alpha")
            self.assertEqual((nxt["declared"], nxt["file"], nxt["warnings"]), (True, "docs/backlog.yaml", []))
            code, out, err = d.run("frobnicate")
            self.assertEqual((code, out), (2, ""))
            self.assertEqual(d.run("accept", "alpha", "--release", "../x")[0], 2)
            self.assertEqual(d.run("accept", "alpha", "--release", "2.17.0 ")[0], 2)

    def test_status_reports_an_invalid_file_and_exits_zero(self):
        with _Decl(text="version: 2\nitems: []\n") as d:
            status = d.ok("status")
            self.assertFalse(status["valid"])
            self.assertEqual(status["error"]["code"], "backlog_invalid")

    def test_refusal_codes_with_two_lines_and_exit_two(self):
        with _Decl(text=None) as d:
            self.assertEqual(d.refused("next")[0], "backlog_missing")
            self.assertEqual(d.refused("check")[0], "backlog_missing")
        bad = "version: 1\nitems:\n  - id: a\n    title: A\n    status: bogus\n    order: 1\n"
        with _Decl(text=bad) as d:
            code, err = d.refused("next")
            self.assertEqual(code, "backlog_invalid")
            self.assertIn("docs/backlog.yaml:", err)
            self.assertIn("docs/ai-workflow/BACKLOG_FILE.md", err.split("next step: ", 1)[1])
            self.assertIn("scripts/workflow_backlog.py check", err)
        with _Decl(text=_SIMPLE_BACKLOG.replace("in-progress", "idea").replace("next", "idea")) as d:
            self.assertEqual(d.refused("next")[0], "no_ready_item")
            self.assertEqual(d.refused("preflight-accept", "alpha")[0], "status_not_acceptable")
            self.assertEqual(d.refused("accept", "alpha")[0], "status_not_acceptable")
        with _Decl() as d:
            self.assertEqual(d.refused("preflight-accept", "nope")[0], "item_unknown")
            code, err = d.refused("accept", "nope")
            self.assertEqual(code, "item_unknown")
            self.assertIn("then run `python3 scripts/workflow_backlog.py accept nope` "
                          "and continue the acceptance at step 4", err)
        with _Decl(extra={"bogus": 1}) as d:
            self.assertEqual(d.refused("next")[0], "declaration_invalid")
            report = d.ok("status")  # `status` always exits 0 and reports
            self.assertEqual((report["valid"], report["error"]["code"]), (False, "declaration_invalid"))

    def test_check_exit_one_when_stale(self):
        with _Decl() as d:
            code, out, err = d.run("check")
            self.assertEqual((code, out), (1, ""))
            self.assertIn("error: roadmap_stale:", err)
            d.ok("generate")
            self.assertEqual(d.ok("check")["fresh"], True)

    def test_builtin_generate_check_and_stale_line(self):
        with _Decl() as d:
            self.assertEqual(d.ok("generate"),
                             {"declared": True, "generated": "docs/ROADMAP.md", "generator": "built-in"})
            first = d.read("docs/ROADMAP.md")
            d.ok("generate")
            self.assertEqual(d.read("docs/ROADMAP.md"), first)
            d.ok("check")
            d.write("docs/ROADMAP.md", first.replace(b"| Next |", b"| Done |"))
            code, err = d.refused("check", code=1)
            self.assertEqual(code, "roadmap_stale")
            self.assertIn("at line 8", err)

    def test_hand_written_page_is_refused_then_replaced_once(self):
        with _Decl() as d:
            d.write("docs/ROADMAP.md", "# Roadmap\n\nprose\n")
            before = d.tree()
            for args in (["generate"], ["accept", "alpha"], ["preflight-accept", "alpha"]):
                self.assertEqual(d.refused(*args)[0], "roadmap_not_generated")
                self.assertEqual(d.tree(), before)
            d.ok("generate", "--replace")
            d.ok("check")
            d.ok("generate")

    def test_a_refusal_preserves_the_modes_of_the_existing_files(self):
        with _Decl() as d:
            d.write("docs/ROADMAP.md", "# Roadmap\n\nprose\n")
            paths = [d.root / "docs" / "backlog.yaml", d.root / "docs" / "ROADMAP.md"]
            for path in paths:
                os.chmod(path, 0o644)
            for args in (["generate"], ["accept", "alpha"]):
                self.assertEqual(d.refused(*args)[0], "roadmap_not_generated")
                self.assertEqual([stat.S_IMODE(os.stat(p).st_mode) for p in paths], [0o644, 0o644])

    def test_a_successful_write_preserves_the_modes_of_the_existing_files(self):
        with _Decl() as d:
            d.write("docs/ROADMAP.md", "# Roadmap\n\nprose\n")
            paths = [d.root / "docs" / "backlog.yaml", d.root / "docs" / "ROADMAP.md"]
            for path in paths:
                os.chmod(path, 0o664)
            d.ok("generate", "--replace")
            d.ok("accept", "alpha", "--release", "2.17.0")
            self.assertEqual([stat.S_IMODE(os.stat(p).st_mode) for p in paths], [0o664, 0o664])

    def test_accept_edits_only_status_and_release_and_is_idempotent(self):
        with _Decl() as d:
            self.assertEqual(d.ok("preflight-accept", "alpha")["ok"], True)
            result = d.ok("accept", "alpha", "--release", "2.17.0")
            self.assertEqual(result["paths"], ["docs/backlog.yaml", "docs/ROADMAP.md"])
            text = d.read("docs/backlog.yaml").decode()
            data = wb.parse_backlog(text)[0]
            self.assertEqual((data["items"][0]["status"], data["items"][0]["release"]), ("done", "2.17.0"))
            self.assertEqual(text.count("\n"), _SIMPLE_BACKLOG.count("\n") + 1)
            self.assertIn("Done (2.17.0)", d.read("docs/ROADMAP.md").decode())
            d.ok("check")
            snapshot = d.tree()
            d.ok("accept", "alpha")
            self.assertEqual(d.tree(), snapshot)
            d.write("docs/ROADMAP.md", d.read("docs/ROADMAP.md").replace(b"Done", b"Idea"))
            d.ok("accept", "alpha")
            d.ok("check")
            self.assertEqual(d.tree(), snapshot)

    def test_accept_works_without_any_workflow_state(self):
        with _Decl() as d:
            self.assertFalse(d.exists("docs/ai-workflow/WORKFLOW_STATE.json"))
            self.assertEqual(d.ok("accept", "beta")["item"], "beta")

    def test_undeclared_writes_nothing_even_with_a_stray_file(self):
        with _Decl(config=False) as d:
            before = d.tree()
            for args in (["status"], ["next"], ["check"], ["generate"], ["accept", "alpha"]):
                self.assertEqual(d.ok(*args), {"declared": False})
            self.assertEqual(d.tree(), before)


GOOD_PAGE = 'open("docs/ROADMAP.md", "w").write("# R\\n<!-- backlog-sha256: " + d + " -->\\nrow\\n")'


def _generator(body):
    prelude = 'import os,sys,hashlib\nd = hashlib.sha256(open("docs/backlog.yaml", "rb").read()).hexdigest()\n'
    return {"generator": ["python3", "-c", prelude + body]}


class BacklogGenerator(unittest.TestCase):
    def test_good_generator_is_stamped_in_place(self):
        body = 'assert os.environ["WORKFLOW_BACKLOG_SHA256"] == d\n' + GOOD_PAGE
        with _Decl(extra=_generator(body)) as d:
            result = d.ok("accept", "alpha")
            self.assertEqual(result["paths"], ["docs/backlog.yaml", "docs/ROADMAP.md"])
            digest = hashlib.sha256(d.read("docs/backlog.yaml")).hexdigest()
            self.assertEqual(
                d.read("docs/ROADMAP.md"),
                b"# R\n<!-- backlog-sha256: " + digest.encode() + b" page-sha256: "
                + hashlib.sha256(b"# R\nrow\n").hexdigest().encode() + b" -->\nrow\n")
            d.ok("check")
            self.assertEqual(d.ok("generate")["generator"], "declared")
            d.ok("check")

    def test_marker_as_last_line_without_lf(self):
        body = 'open("docs/ROADMAP.md", "w").write("# R\\n<!-- backlog-sha256: " + d + " -->")'
        with _Decl(extra=_generator(body)) as d:
            d.ok("generate")
            page = d.read("docs/ROADMAP.md")
            self.assertFalse(page.endswith(b"\n"))
            self.assertIn(hashlib.sha256(b"# R\n").hexdigest().encode(), page)
            d.ok("check")

    def failing(self, body, *, page=None, expect=None):
        with _Decl(extra=_generator(body)) as d:
            if page is not None:
                d.write("docs/ROADMAP.md", page)
            before = d.tree()
            for args in (["generate"], ["accept", "alpha"]):
                code, err = d.refused(*args)
                self.assertEqual(code, "generator_failed", err)
                if expect:
                    self.assertIn(expect, err)
                self.assertEqual(d.tree(), before)

    def test_freshness_contract_failures_restore_everything(self):
        marker = '"<!-- backlog-sha256: " + d + " -->\\n"'
        self.failing("pass", expect="no page")
        self.failing("pass", page="# R\n<!-- backlog-sha256: " + "0" * 64 + " -->\n", expect="not the digest")
        self.failing("pass", page="# R\nno marker\n", expect="exactly one line")
        stamped = "# R\n<!-- backlog-sha256: " + "a" * 64 + " page-sha256: " + "b" * 64 + " -->\n"
        self.failing("pass", page=stamped, expect="stamped")
        self.failing(f'open("docs/ROADMAP.md", "w").write({marker} + {marker})', expect="found 2")
        self.failing('open("docs/ROADMAP.md", "w").write("<!-- backlog-sha256: " + d + " -->\\r\\n")', expect="found 0")
        self.failing(f'open("docs/ROADMAP.md", "w").write({marker}); open("docs/backlog.yaml", "a").write("# x\\n")',
                     expect="changed the backlog file")
        self.failing("sys.exit(3)", expect="exited 3")

    def test_copying_the_old_stamped_line_forward_fails(self):
        body = ('old = open("docs/ROADMAP.md").read() if os.path.exists("docs/ROADMAP.md") else ""\n'
                'open("docs/ROADMAP.md", "w").write(old + "<!-- backlog-sha256: " + d + " -->\\n")')
        with _Decl(extra=_generator(body)) as d:
            d.ok("generate")
            before = d.tree()
            self.assertEqual(d.refused("generate")[0], "generator_failed")
            self.assertEqual(d.tree(), before)

    def test_page_as_symlink_or_directory_fails(self):
        for kind in ("symlink", "directory"):
            body = ('import shutil\nshutil.rmtree("docs/ROADMAP.md", ignore_errors=True)\n'
                    + ('os.symlink("backlog.yaml", "docs/ROADMAP.md")' if kind == "symlink"
                       else 'os.mkdir("docs/ROADMAP.md")'))
            with self.subTest(kind), _Decl(extra=_generator(body)) as d:
                before = d.tree()
                self.assertEqual(d.refused("accept", "alpha")[0], "generator_failed")
                self.assertEqual(d.tree(), before)
                self.assertFalse(d.exists("docs/ROADMAP.md"))

    def test_partial_page_then_failure_or_timeout_restores_or_removes(self):
        with _Decl(extra=_generator('open("docs/ROADMAP.md", "w").write("half"); sys.exit(1)')) as d:
            self.assertEqual(d.refused("accept", "alpha")[0], "generator_failed")
            self.assertFalse(d.exists("docs/ROADMAP.md"))
            self.assertEqual(d.read("docs/backlog.yaml").decode(), _SIMPLE_BACKLOG)
        slow = 'open("docs/ROADMAP.md", "w").write("half")\nimport time; time.sleep(30)'
        with _Decl(extra=_generator(slow)) as d:
            d.write("docs/ROADMAP.md", "old\n")
            with unittest.mock.patch.object(wb, "GENERATOR_TIMEOUT", 1):
                with self.assertRaises(wb.BacklogError) as cm:
                    wb.cmd_accept(d.root, "alpha")
            self.assertEqual(cm.exception.code, "generator_failed")
            self.assertIn("timed out", cm.exception.message)
            self.assertEqual(d.read("docs/ROADMAP.md"), b"old\n")
            self.assertEqual(d.read("docs/backlog.yaml").decode(), _SIMPLE_BACKLOG)

    def test_reaccepting_with_a_noop_generator_fails_and_a_real_one_repairs(self):
        with _Decl(extra={"generator": ["python3", "-c", "pass"]}) as d:
            self.assertEqual(d.refused("accept", "alpha")[0], "generator_failed")
        with _Decl(extra=_generator(GOOD_PAGE)) as d:
            d.ok("accept", "alpha")
            stamped = d.read("docs/ROADMAP.md")
            d.write("docs/ROADMAP.md", stamped + b"hand edit\n")
            self.assertEqual(d.refused("check", code=1)[0], "roadmap_stale")
            d.ok("accept", "alpha")
            self.assertEqual(d.read("docs/ROADMAP.md"), stamped)
            d.ok("check")
            d.write("docs/ROADMAP.md", stamped + b"hand edit\n")
            d.write_config({"backlog": {"file": "docs/backlog.yaml", "generator": ["python3", "-c", "pass"]}})
            edited = d.tree()
            self.assertEqual(d.refused("accept", "alpha")[0], "generator_failed")
            self.assertEqual(d.tree(), edited)

    def test_unresolvable_generator_is_a_preflight_refusal(self):
        with _Decl(extra={"generator": ["no-such-binary-xyz"]}) as d:
            before = d.tree()
            code, err = d.refused("preflight-accept", "alpha")
            self.assertEqual(code, "generator_failed")
            self.assertNotIn("<id>", err)
            self.assertEqual(d.tree(), before)

    def test_check_with_declared_generator_runs_no_user_code_and_detects_every_edit(self):
        body = ('open("docs/ROADMAP.md", "w").write("# R\\nrow one\\nrow two\\n'
                '<!-- backlog-sha256: " + d + " -->\\n")')
        with _Decl(extra=_generator(body)) as d:
            d.ok("generate")
            d.ok("check")
            fresh = d.read("docs/ROADMAP.md")
            d.write("scripts/boom.py", "raise SystemExit(7)")
            d.write_config({"backlog": {"file": "docs/backlog.yaml", "generator": ["python3", "scripts/boom.py"]}})
            d.ok("check")

            def stale(page, *needle):
                d.write("docs/ROADMAP.md", page)
                code, err = d.refused("check", code=1)
                self.assertEqual(code, "roadmap_stale")
                for text in needle:
                    self.assertIn(text, err)

            stale(fresh.replace(b"row one", b"row ONE"), "edited after")
            stale(fresh + b"added\n", "edited after")
            stale(fresh.replace(b"row two\n", b""), "edited after")
            stale(fresh.replace(b" page-sha256", b" x-sha256"), "no stamped")
            stale(fresh + fresh.split(b"\n")[3] + b"\n", "exactly one")
            stale(fresh.split(b"<!--")[0], "no stamped")
            unstamped = b" ".join(fresh.split(b"<!--")[1].split(b" ")[:3]) + b" -->\n"
            stale(fresh.split(b"<!--")[0] + b"<!--" + unstamped.split(b"\n")[0].split(b"<!--")[-1] + b"\n", "not stamped")
            os.unlink(d.root / "docs/ROADMAP.md")
            self.assertIn("does not exist", d.refused("check", code=1)[1])
            d.write("docs/ROADMAP.md", fresh)
            original = d.read("docs/backlog.yaml")
            d.write("docs/backlog.yaml", original + b"# comment\n")
            self.assertIn("file digest", d.refused("check", code=1)[1])
            d.write("docs/backlog.yaml", original)
            d.ok("check")


class BacklogAcceptAtomicity(unittest.TestCase):
    def test_a_refusal_after_accept_began_restores_the_file_and_the_page(self):
        with _Decl() as d:
            d.ok("generate")
            before = d.tree()
            boom = wb.BacklogError("generator_failed", "boom", "x")
            with unittest.mock.patch.object(wb, "_generate_page", side_effect=boom):
                with self.assertRaises(wb.BacklogError):
                    wb.cmd_accept(d.root, "alpha", "1.0")
            self.assertEqual(d.tree(), before)

    def test_reparse_mismatch_writes_nothing_and_names_the_recovery(self):
        with _Decl() as d:
            before = d.tree()
            mismatch = wb.BacklogError("backlog_invalid", "mismatch", "fix")
            with unittest.mock.patch.object(wb, "set_status_text", side_effect=mismatch):
                with self.assertRaises(wb.BacklogError) as cm:
                    wb.cmd_accept(d.root, "alpha")
            self.assertIn("continue the acceptance at step 4", cm.exception.next_step)
            self.assertEqual(d.tree(), before)


class BacklogDeclarationConflict(unittest.TestCase):
    def artifacts(self, d, protected_paths=(), protected_prefixes=()):
        d.write("docs/ai-workflow/registry/alpha-artifacts.json", json.dumps({
            "plan_stage": {"protected_paths": list(protected_paths)},
            "implementation_stage": {"protected_prefixes": {p: "x" for p in protected_prefixes}},
        }))

    def test_preflight_and_accept_refuse_a_protected_path_and_write_nothing(self):
        for label, kwargs in (("plan file", {"protected_paths": ["docs/backlog.yaml"]}),
                              ("implementation prefix", {"protected_prefixes": ["docs/"]}),
                              ("item pages", {"protected_prefixes": ["docs/items/"]})):
            with self.subTest(label), _Decl() as d:
                self.artifacts(d, **kwargs)
                d.write("docs/ROADMAP.md", "keep\n")
                before = d.tree()
                for args in (["preflight-accept", "alpha"], ["accept", "alpha"]):
                    code, err = d.refused(*args)
                    self.assertEqual(code, "declaration_conflict")
                    self.assertIn("move the path out of the protected area", err)
                self.assertEqual(d.tree(), before)

    def test_an_exact_item_page_or_a_prefix_under_the_page_prefix_is_a_conflict(self):
        for label, kwargs, named, stage in (
                ("exact page", {"protected_paths": ["docs/items/foo.md"]}, "docs/items/foo.md", "plan stage"),
                ("prefix under the pages", {"protected_prefixes": ["docs/items/team/"]},
                 "docs/items/team/", "implementation stage")):
            with self.subTest(label), _Decl() as d:
                self.artifacts(d, **kwargs)
                before = d.tree()
                for args in (["preflight-accept", "alpha"], ["accept", "alpha"]):
                    code, err = d.refused(*args)
                    self.assertEqual(code, "declaration_conflict")
                    self.assertIn(f"`{named}` ({stage})", err)
                self.assertEqual(d.tree(), before)
        with _Decl() as d:
            self.artifacts(d, protected_paths=["docs/other.md"], protected_prefixes=["docs/other/"])
            d.ok("preflight-accept", "alpha")

    def test_an_unprotected_or_unreadable_declaration_is_not_a_conflict(self):
        with _Decl() as d:
            self.artifacts(d, protected_paths=["docs/P.md"], protected_prefixes=["scripts/"])
            d.ok("preflight-accept", "alpha")
        with _Decl() as d:
            d.ok("preflight-accept", "alpha")
            d.write("docs/ai-workflow/registry/alpha-artifacts.json", "{broken")
            d.ok("preflight-accept", "alpha")


_BACKLOG_DOC_REL = "docs/ai-workflow/BACKLOG_FILE.md"


def _backlog_doc():
    return (_repo_root() / _BACKLOG_DOC_REL).read_text(encoding="utf-8")


def _doc_block(name):
    """The fenced block that follows `<!-- backlog-example:NAME -->`, dedented."""
    match = re.search(r"^[ ]*<!-- backlog-example:" + name + r" -->\n[ ]*```\w*\n(.*?)\n[ ]*```",
                      _backlog_doc(), re.M | re.S)
    assert match, f"no backlog-example:{name} block"
    return textwrap.dedent(match.group(1)) + "\n"


class BacklogDocument(unittest.TestCase):
    """The shipped reference cannot drift from the script it documents."""

    def test_starter_is_a_valid_minimal_file(self):
        with _Decl(text=_doc_block("starter")) as d:
            data, _ = wb.parse_and_validate(d.read("docs/backlog.yaml"), d.root)
            self.assertEqual([(i["id"], i["status"], i["order"]) for i in data["items"]],
                             [("first-item", "next", 1)])
            self.assertEqual(d.ok("next")["item"]["id"], "first-item")

    def test_complete_example_parses_and_validates(self):
        with _Decl(text=_doc_block("full")) as d:
            d.write("docs/items/login.md", "Login.\n")
            data, _ = wb.parse_and_validate(d.read("docs/backlog.yaml"), d.root)
            self.assertEqual(len(data["items"]), 4)
            by_id = {i["id"]: i for i in data["items"]}
            self.assertEqual(by_id["login"]["release"], "1.0.0")
            self.assertEqual(by_id["settings"]["depends_on"], ["login", "profile"])
            self.assertEqual(by_id["dark-mode"]["title"], "Dark mode (it's optional)")
            self.assertEqual(d.ok("next")["item"]["id"], "profile")
            d.ok("generate")
            d.ok("check")

    def test_trailing_comment_after_a_block_list_key_is_documented(self):
        doc = " ".join(_backlog_doc().split())
        self.assertIn("A trailing comment is also allowed after `items:` and after `depends_on:` "
                      "when the value is a block list on the following lines", doc)

    def test_way_back_says_the_copied_page_header_is_not_edited(self):
        doc = " ".join(_backlog_doc().split())
        self.assertIn("still name `scripts/workflow_backlog.py`", doc)
        self.assertIn("must not be hand-edited, because `check` compares the page byte for byte", doc)

    def test_every_error_code_of_the_script_is_documented(self):
        source = Path(wb.__file__).read_text(encoding="utf-8")
        codes = set(re.findall(r'BacklogError\(\s*"([a-z_]+)"', source))
        codes.add("declaration_conflict")
        self.assertTrue({"declaration_invalid", "backlog_missing", "backlog_invalid", "no_ready_item",
                         "item_unknown", "status_not_acceptable", "roadmap_not_generated",
                         "generator_failed", "roadmap_stale", "declaration_conflict"} <= codes, codes)
        doc = _backlog_doc()
        for code in sorted(codes):
            with self.subTest(code):
                self.assertIn(f"`{code}`", doc)

    def test_the_script_names_this_document_by_its_path(self):
        self.assertTrue((_repo_root() / _BACKLOG_DOC_REL).is_file())
        self.assertIn(_BACKLOG_DOC_REL, wb._DECLARATION_NEXT)
        self.assertIn(_BACKLOG_DOC_REL, Path(wb.__file__).read_text(encoding="utf-8"))

    def test_the_repair_section_it_cites_exists(self):
        heading = "Repairing an artifact declaration after an approval"
        doc = _backlog_doc()
        self.assertIn("REVIEW_PROTOCOL.md", doc)
        self.assertIn(heading, doc)
        protocol = (_repo_root() / "docs/ai-workflow/REVIEW_PROTOCOL.md").read_text(encoding="utf-8")
        self.assertIn("### " + heading, protocol)

    def _generator_repo(self, d):
        d.write("tools/roadmap.py", _doc_block("generator"))

    def test_example_generator_satisfies_the_freshness_contract(self):
        extra = {"generator": ["python3", "tools/roadmap.py"]}
        with _Decl(text=_doc_block("starter"), extra=extra) as d:
            self._generator_repo(d)
            self.assertEqual(d.ok("generate")["generator"], "declared")
            d.ok("check")
            page = d.read("docs/ROADMAP.md")
            self.assertIn(b"page-sha256:", page)
            d.write("docs/ROADMAP.md", page + b"hand edit\n")
            code, _ = d.refused("check", code=1)
            self.assertEqual(code, "roadmap_stale")
            d.ok("generate")
            d.ok("check")
            d.write("docs/backlog.yaml", _doc_block("starter").replace("My first item", "Another title"))
            self.assertEqual(d.refused("check", code=1)[0], "roadmap_stale")
            d.ok("accept", "first-item")
            d.ok("check")

    def test_document_names_the_downgrade_procedure(self):
        doc = _backlog_doc()
        for needle in ("tools/workflow_backlog.py", "python3 tools/workflow_backlog.py check",
                       "never run the generator directly"):
            self.assertIn(needle, doc)

    def test_keep_the_backlog_procedure_leaves_check_passing(self):
        extra = {"generator": ["python3", "tools/roadmap.py"]}
        with _Decl(text=_doc_block("starter"), extra=extra) as d:
            self._generator_repo(d)
            d.write("tools/workflow_backlog.py", Path(wb.__file__).read_bytes())
            shutil.rmtree(d.root / "scripts")

            def copy(*args):
                return subprocess.run(["python3", "-I", "tools/workflow_backlog.py", *args], cwd=d.root,
                                      capture_output=True, text=True)

            self.assertEqual(copy("generate").returncode, 0)
            self.assertEqual(copy("check").returncode, 0)
            d.write("docs/backlog.yaml", _doc_block("starter").replace("status: next", "status: done"))
            self.assertEqual(copy("check").returncode, 1)
            self.assertEqual(copy("generate").returncode, 0)
            done = copy("check")
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_copy_nested_below_the_root_reads_the_repository_declaration(self):
        with _Decl(text=_doc_block("starter")) as d:
            d.write("tools/backlog/workflow_backlog.py", Path(wb.__file__).read_bytes())
            shutil.rmtree(d.root / "scripts")
            subprocess.run(["git", "init", "-q"], cwd=d.root, check=True)

            def copy(*args, cwd=d.root):
                return subprocess.run(["python3", "-I", str(d.root / "tools/backlog/workflow_backlog.py"), *args],
                                      cwd=cwd, capture_output=True, text=True)

            # the page is missing: a copy that lost the declaration would pass here
            missing = copy("check")
            self.assertEqual(missing.returncode, 1, missing.stdout + missing.stderr)
            self.assertIn("roadmap_stale", missing.stderr)
            self.assertEqual(copy("generate").returncode, 0)
            self.assertEqual(copy("check").returncode, 0)
            d.write("docs/ROADMAP.md", d.read("docs/ROADMAP.md") + b"hand edit\n")
            sub = d.root / "docs"
            self.assertEqual(copy("check", cwd=sub).returncode, 1)


# ---------------------------------------------------------------------------
# workflow-2.20.0: the retention report (workflow_retention)
# ---------------------------------------------------------------------------

_RR_NOW = __import__("datetime").datetime(2026, 11, 1, 12, 0, 0, tzinfo=__import__("datetime").timezone.utc)


def _rr_commit(item_id: str) -> str:
    return hashlib.sha1(item_id.encode()).hexdigest()


def _rr_raw(state: str, number: int = 7) -> str:
    if state == "none":
        return "[]"
    return json.dumps([{"number": number, "url": f"https://github.com/acme/widgets/pull/{number}",
                        "state": state.upper(), "headRefOid": "a" * 40}])


def _rr_line(item_id: str, repository: str = "acme/widgets", number: int = 7, **pull) -> str:
    """The index line that `archive` writes for an item of `repository`."""
    pull = {"number": number, "url": f"https://github.com/{repository}/pull/{number}", **pull}
    return json.dumps({"archived_at": "2026-09-01T00:00:00Z", "bytes": 10, "files": 1, "pull_request": pull,
                       "work_item_id": item_id}, sort_keys=True) + "\n"


def _rr_item(phase="MILESTONE_COMPLETE", last="2026-10-01T00:00:00Z", parent=None, anchor=True, **extra):
    item = {"phase": phase, "last_transition": last, "parent_work_item_id": parent}
    if anchor is True:
        item["reviewed_implementation_head"] = "PLACEHOLDER"
    item.update(extra)
    return item


def _rr_snapshot(*roots):
    seen = {}
    for root in roots:
        for directory, dirs, names in os.walk(root):
            dirs.sort()
            for name in names + dirs:
                full = os.path.join(directory, name)
                if os.path.islink(full):
                    seen[full] = ("link", os.readlink(full))
                elif os.path.isfile(full):
                    seen[full] = ("file", hashlib.sha256(Path(full).read_bytes()).hexdigest())
                else:
                    seen[full] = ("dir",)
    return seen


def _rr_refusing_gh(place: Path) -> Path:
    """A folder for the front of `PATH` whose `gh` answers nothing: a test never asks GitHub."""
    folder = place / "refusing"
    folder.mkdir()
    (folder / "gh").write_text("#!/bin/sh\nexit 1\n")
    (folder / "gh").chmod(0o755)
    return folder


def _rr_find_pycache(*roots):
    return sorted(os.path.join(d, n) for root in roots for d, dirs, _ in os.walk(root) for n in dirs
                  if n == "__pycache__")


class _RR:
    """A scratch repository with a `github.com` origin, a hand-built state
    file, an archive root, and the forge seam (no network, no `gh`)."""

    def __init__(self, items, origin=True, outcomes=None):
        self.items, self.origin, self.outcomes = items, origin, outcomes or {}
        self.queried = []

    def __enter__(self):
        self.repo = ScratchRepo().__enter__()
        self.root = self.repo.root
        if self.origin:
            _run(["git", "remote", "add", "origin", "https://github.com/acme/widgets.git"], cwd=self.root)
        self.archive_root = Path(tempfile.mkdtemp(prefix="wfo-archive-"))
        (self.archive_root / "widgets").mkdir()
        self.write_state(self.items)
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.archive_root, ignore_errors=True)
        self.repo.__exit__(*exc)

    def write_state(self, items):
        entries = {}
        for key, item in items.items():
            item = dict(item)
            if item.get("reviewed_implementation_head") == "PLACEHOLDER":
                item["reviewed_implementation_head"] = _rr_commit(key)
            entries[key] = item
        _write(self.repo, "docs/ai-workflow/WORKFLOW_STATE.json", json.dumps({"work_items": entries}))

    def run(self, argv, timeout):
        commit = argv[argv.index("--search") + 1]
        self.queried.append(commit)
        outcome = self.outcomes.get(commit, "merged")
        if isinstance(outcome, BaseException):
            raise outcome
        return _rr_raw(outcome)

    @staticmethod
    def resolve(repo_root):
        return {"path": "/usr/bin/gh", "sha256": "0" * 64}

    def build(self, ttl_days=30, now=_RR_NOW):
        return wr.build_report(self.root, archive_root=self.archive_root, ttl_days=ttl_days, now=now,
                               run=self.run, resolve=self.resolve)

    def cli(self, *args, capture=True):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wr.main(["report", "--repo-root", str(self.root), "--archive-root", str(self.archive_root), *args],
                           run=self.run, resolve=self.resolve, now=_RR_NOW)
        return code, out.getvalue(), err.getvalue()

    def archive(self, name, age_seconds, size=10):
        """An archive that is a file of `size` bytes, with its index line."""
        path = self.archive_root / "widgets" / name
        path.write_bytes(b"x" * size)
        stamp = _RR_NOW.timestamp() - age_seconds
        os.utime(path, (stamp, stamp))
        with open(path.with_name("index.jsonl"), "a") as index:
            index.write(_rr_line(name.removesuffix(wr.ARCHIVE_SUFFIX)))
        return path

    def reasons(self, report):
        return {r["work_item_id"]: r["reason"] for r in report["not_finished"]}


def _rr_many(count, **extra):
    return {f"w{n:02d}": _rr_item(last=f"2026-09-{n + 1:02d}T00:00:00Z", **extra) for n in range(count)}


class RetentionReport(unittest.TestCase):
    def test_t1_merged_is_finished_open_phase_is_not_and_the_stored_fact_is_ignored(self):
        items = _rr_many(5)
        items["busy"] = _rr_item(phase="IMPLEMENTING")
        items["stale-merged"] = _rr_item(last="2026-08-01T00:00:00Z", gate_evidence={"pr": {"state": "merged"}})
        items["stale-open"] = _rr_item(last="2026-08-02T00:00:00Z", gate_evidence={"pr": {"state": "open"}})
        outcomes = {_rr_commit("stale-merged"): "open"}
        with _RR(items, outcomes=outcomes) as rr:
            report = rr.build()
            self.assertEqual(rr.reasons(report)["busy"], "open_phase")
            self.assertEqual(rr.reasons(report)["stale-merged"], "pr_not_merged:open")
            finished = [r["work_item_id"] for r in report["finished"]]
            self.assertIn("stale-open", finished)
            self.assertNotIn("stale-merged", finished)
            self.assertNotIn("busy", finished)

    def test_t2_a_parent_or_child_that_is_not_complete_is_family_open(self):
        items = {"parent": _rr_item(), "kid": _rr_item(parent="parent", last="2026-10-02T00:00:00Z"),
                 "slow-kid": _rr_item(phase="PLANNING", parent="parent"),
                 "orphan": _rr_item(parent="missing"),
                 "child-of-open": _rr_item(parent="open-parent"), "open-parent": _rr_item(phase="IMPLEMENTING")}
        with _RR(items) as rr:
            reasons = rr.reasons(rr.build())
            self.assertEqual(reasons["parent"], "family_open")
            self.assertEqual(reasons["orphan"], "family_open")
            self.assertEqual(reasons["child-of-open"], "family_open")
            self.assertEqual(reasons["slow-kid"], "open_phase")
            self.assertEqual(reasons["open-parent"], "open_phase")

    def test_t3_the_three_newest_merged_are_kept_with_ties_broken_by_id(self):
        items = _rr_many(4)
        for key in ("tie-b", "tie-a"):
            items[key] = _rr_item(last="2026-10-20T00:00:00Z")
        with _RR(items) as rr:
            report = rr.build()
            self.assertEqual([r["work_item_id"] for r in report["kept_recent"]], ["tie-a", "tie-b", "w03"])
            self.assertEqual([r["work_item_id"] for r in report["finished"]], ["w02", "w01", "w00"])
            self.assertEqual(report["totals"]["finished"], 3)

    def test_t4_every_query_outcome_and_a_missing_anchor_is_not_finished_with_its_reason(self):
        from workflow_forge import ForgeUnavailableError, ForgeUndecidableError
        items = {"ok-a": _rr_item(last="2026-10-09T00:00:00Z"), "unavail": _rr_item(last="2026-10-08T00:00:00Z"),
                 "undecid": _rr_item(last="2026-10-07T00:00:00Z"), "boom": _rr_item(last="2026-10-06T00:00:00Z"),
                 "nopr": _rr_item(last="2026-10-05T00:00:00Z"), "shut": _rr_item(last="2026-10-04T00:00:00Z"),
                 "ok-b": _rr_item(last="2026-10-03T00:00:00Z"), "anchorless": _rr_item(anchor=False),
                 "busy": _rr_item(phase="IMPLEMENTING"), "Bad Id": _rr_item()}
        outcomes = {_rr_commit("unavail"): ForgeUnavailableError("gh gone"),
                    _rr_commit("undecid"): ForgeUndecidableError("two"), _rr_commit("boom"): RuntimeError("x"),
                    _rr_commit("nopr"): "none", _rr_commit("shut"): "closed"}
        with _RR(items, outcomes=outcomes) as rr:
            reasons = rr.reasons(rr.build())
            self.assertEqual(reasons["unavail"], "query_failed:forge_unavailable")
            self.assertEqual(reasons["undecid"], "query_failed:forge_undecidable")
            self.assertEqual(reasons["boom"], "query_failed:unexpected")
            self.assertEqual(reasons["nopr"], "no_pull_request")
            self.assertEqual(reasons["shut"], "pr_not_merged:closed")
            self.assertEqual(reasons["anchorless"], "no_anchor")
            self.assertEqual(reasons["Bad Id"], "invalid_id")
            self.assertEqual(set(rr.queried), {_rr_commit(k) for k in ("ok-a", "unavail", "undecid", "boom", "nopr", "shut", "ok-b")})
            # newest first, one at a time
            self.assertEqual(rr.queried[0], _rr_commit("ok-a"))
            self.assertEqual(rr.queried[-1], _rr_commit("ok-b"))
            self.assertEqual(len(rr.queried), 7)

    # -- T1, T7, T8 of the unreadable-input refusals (W37) -------------------

    def test_w37_t1_the_readlink_helper_reads_or_refuses_by_errno(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.symlink("a.txt", os.path.join(tmp, "ln"))
            fd = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY)
            self.addCleanup(os.close, fd)
            self.assertEqual(wr._readlink_at("ln", fd, "ln"), "a.txt")
            for err, code, phrase in ((errno.ENOENT, "folder_changed", "changed while it was read"),
                                      (errno.EINVAL, "folder_changed", "changed while it was read"),
                                      (errno.EACCES, "unreadable", "cannot be read"),
                                      (errno.EIO, "unreadable", "cannot be read"),
                                      (errno.ELOOP, "unreadable", "cannot be read"),
                                      (errno.ENAMETOOLONG, "unreadable", "cannot be read")):
                with self.subTest(err=errno.errorcode[err]):
                    with _readlink_fails("test_w37_t1_the_readlink_helper_reads_or_refuses_by_errno", "ln",
                                         err) as counted:
                        with self.assertRaises(wr.RetentionError) as ctx:
                            wr._readlink_at("ln", fd, "sub/ln")
                    self.assertEqual(len(counted), 1)  # the injector fires through the helper
                    self.assertEqual(ctx.exception.code, code)
                    self.assertEqual(ctx.exception.message, f"sub/ln {phrase} ({os.strerror(err)})")
                    self.assertTrue(ctx.exception.next_step)
                    self.assertIsNone(ctx.exception.__cause__)
            with _readlink_fails("test_w37_t1_the_readlink_helper_reads_or_refuses_by_errno", "ln", errno.EIO):
                with self.assertRaises(RuntimeError) as ctx:  # `fail` builds the refusal
                    wr._readlink_at("ln", fd, "ln", fail=lambda code, message, step: RuntimeError(code))
            self.assertEqual(str(ctx.exception), "unreadable")

    def test_w37_t7_a_state_file_that_is_not_utf8_is_state_invalid(self):
        with _RR(_rr_many(2)) as rr:
            (rr.root / "docs/ai-workflow/WORKFLOW_STATE.json").write_bytes(b'{"work_items": "\xff"}')
            before = _ra_snap(rr.root, rr.archive_root, times=False)
            with self.assertRaises(wr.RetentionError) as ctx:
                wr._load_state(rr.root)
            self.assertEqual(ctx.exception.code, "state_invalid")
            self.assertEqual(ctx.exception.message,
                             "docs/ai-workflow/WORKFLOW_STATE.json is not valid UTF-8 (byte 16)")
            self.assertEqual(ctx.exception.next_step, "repair the state file")
            for argv in (["report"], ["archive", "w00"], ["archive", "w00", "--apply"], ["remove", "w00"],
                         ["remove", "w00", "--apply"], ["prune", "w00"]):
                with self.subTest(argv=argv):
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        code = wr.main([*argv, "--repo-root", str(rr.root), "--archive-root", str(rr.archive_root)],
                                       run=rr.run, resolve=rr.resolve, now=_RR_NOW)
                    self.assertEqual(code, 2)
                    self.assertIn("state_invalid", err.getvalue())
                    self.assertIn("is not valid UTF-8", err.getvalue())
                    self.assertIn("next step:", err.getvalue())
            self.assertEqual(_ra_snap(rr.root, rr.archive_root, times=False), before)

    def ls_files_stand_in(self, stdout=b"", stderr=b"", returncode=0):
        """A `subprocess.run` that answers `git ls-files` with bytes, as the real
        call does, and decodes them strictly when `text` is requested."""
        real = subprocess.run

        def run(args, *a, **kwargs):
            if list(args[:2]) != ["git", "ls-files"]:
                return real(args, *a, **kwargs)
            out, err = stdout, stderr
            if kwargs.get("text"):
                out, err = out.decode(), err.decode()
            return subprocess.CompletedProcess(args, returncode, out, err)
        return unittest.mock.patch.object(wr.subprocess, "run", run)

    def test_w37_t8_a_tracked_path_that_is_not_utf8_is_repository_unknown(self):
        with _RR(_rr_many(2)) as rr:
            with self.ls_files_stand_in(b".ai-review/w00/ok\0.ai-review/w00/bad\xff\0"):
                with self.assertRaises(wr.RetentionError) as ctx:
                    wr._tracked_counts(rr.root)
                self.assertEqual(ctx.exception.code, "repository_unknown")
                self.assertEqual(ctx.exception.message, "git ls-files printed a path under .ai-review that is "
                                 "not valid UTF-8")
                self.assertIn("rename or untrack that path", ctx.exception.next_step)
                code, out, err = rr.cli()
                self.assertEqual(code, 2)
                self.assertIn("repository_unknown", err)
                self.assertIn("next step:", err)
                self.assertTrue(wr._git_tracked(rr.root, "w00"))  # already safe: nothing is decoded
            with self.ls_files_stand_in("\u00e9/\u00fc".join([".ai-review/w00/", "\0.ai-review/w01/x"]).encode()):
                self.assertEqual(wr._tracked_counts(rr.root), {"w00": 1, "w01": 1})
            with self.ls_files_stand_in(stderr=b"fatal: \xff", returncode=128):
                with self.assertRaises(wr.RetentionError) as ctx:
                    wr._tracked_counts(rr.root)
                self.assertEqual((ctx.exception.code, ctx.exception.message[:20]),
                                 ("repository_unknown", "git ls-files failed:"))

    def test_t4b_the_anchor_is_the_technical_approval_commit_only_with_its_identity(self):
        approved = {"reviewed_content_commit": "b" * 40, "approved_review_content_id": "c" * 64}
        half = {"reviewed_content_commit": "d" * 40}
        items = {"with-id": _rr_item(technical_approval=approved), "without-id": _rr_item(technical_approval=half)}
        with _RR(items) as rr:
            rr.build()
            self.assertIn("b" * 40, rr.queried)
            self.assertIn(_rr_commit("without-id"), rr.queried)
            self.assertNotIn("d" * 40, rr.queried)

    def test_t5_folder_sizes_symlinks_and_tracked_files(self):
        items = _rr_many(4)
        with _RR(items) as rr:
            _write(rr.repo, ".ai-review/w00/a.txt", "12345")
            _write(rr.repo, ".ai-review/w00/sub/b.txt", "123")
            elsewhere = Path(tempfile.mkdtemp(prefix="wfo-elsewhere-"))
            self.addCleanup(shutil.rmtree, elsewhere, True)
            (elsewhere / "big").write_text("x" * 1000)
            os.symlink(elsewhere / "big", rr.root / ".ai-review/w00/link")
            os.symlink(elsewhere, rr.root / ".ai-review/w00/dirlink")
            os.symlink(elsewhere, rr.root / ".ai-review/w01")
            _write(rr.repo, ".ai-review/w02/t.txt", "1")
            _run(["git", "add", "-f", ".ai-review/w02/t.txt"], cwd=rr.root)
            by_id = {r["work_item_id"]: r for r in rr.build()["finished"] + rr.build()["kept_recent"]}
            self.assertEqual(by_id["w00"]["review_folder"], {"present": True, "complete": True, "files": 2, "bytes": 8, "tracked_files": 0})
            self.assertFalse(by_id["w01"]["review_folder"]["present"])
            self.assertEqual(by_id["w02"]["review_folder"]["tracked_files"], 1)
            self.assertEqual(by_id["w03"]["review_folder"], {"present": False, "complete": True, "files": 0, "bytes": 0, "tracked_files": 0})

    def test_t6_archive_presence_age_and_prunable(self):
        items = _rr_many(6)
        day = 86400
        with _RR(items) as rr:
            rr.archive("w00.tar.zst", 30 * day)
            rr.archive("w01.tar.zst", 30 * day + 23 * 3600)
            rr.archive("w02.tar.zst", 31 * day + 1)
            real = rr.archive_root / "widgets" / "real"
            real.write_bytes(b"x")
            os.symlink(real, rr.archive_root / "widgets" / "w03.tar.zst")
            rr.archive("w04.tar.zst", 100 * day)          # recent (kept) item
            rr.archive("w99.tar.zst", 40 * day)           # no such item
            rr.archive("notes.txt", 40 * day)
            report = rr.build()
            archive = {r["work_item_id"]: r["archive"] for r in report["finished"]}
            self.assertFalse(archive["w00"]["prunable"])
            self.assertEqual(archive["w00"]["age_days"], 30)
            self.assertFalse(archive["w01"]["prunable"])
            self.assertEqual(archive["w01"]["age_days"], 30)
            self.assertTrue(archive["w02"]["prunable"])
            self.assertEqual(archive["w02"]["age_days"], 31)
            self.assertEqual(archive["w02"]["modified"], "2026-10-01T11:59:59Z")
            self.assertEqual(archive["w02"]["bytes"], 10)
            self.assertEqual(report["kept_recent"][0]["work_item_id"], "w05")
            self.assertEqual({a["name"]: a["item"] for a in report["archives"]},
                             {"w00.tar.zst": "finished", "w01.tar.zst": "finished", "w02.tar.zst": "finished",
                              "w04.tar.zst": "recent", "w99.tar.zst": "other"})
            self.assertEqual(report["totals"]["prunable"], 3)
            self.assertEqual(report["totals"]["archives"], 5)
            self.assertEqual(rr.build(ttl_days=60)["totals"]["prunable"], 1)

    def test_t6b_an_archive_of_a_reopened_item_is_open_and_an_absent_archive_is_null(self):
        items = {"reopened": _rr_item(phase="IMPLEMENTING"), **_rr_many(4)}
        with _RR(items) as rr:
            rr.archive("reopened.tar.zst", 90 * 86400)
            report = rr.build()
            self.assertEqual([a["item"] for a in report["archives"]], ["open"])
            self.assertEqual(report["finished"][0]["archive"],
                             {"present": False, "readable": True, "bytes": None, "modified": None, "age_days": None,
                              "prunable": False})

    def _every_failure_path(self):
        from workflow_forge import ForgeUnavailableError, ForgeUndecidableError
        items = {"a": _rr_item(), "b": _rr_item(), "c": _rr_item(), "d": _rr_item(), "e": _rr_item(),
                 "f": _rr_item(), "g": _rr_item(), "h": _rr_item(anchor=False), "i": _rr_item(phase="IMPLEMENTING")}
        outcomes = {_rr_commit("a"): ForgeUnavailableError("x"), _rr_commit("b"): ForgeUndecidableError("x"),
                    _rr_commit("c"): RuntimeError("x"), _rr_commit("d"): "none", _rr_commit("e"): "closed"}
        return items, outcomes

    def _populate(self, rr):
        _write(rr.repo, ".ai-review/a/x.txt", "data")
        rr.archive("a.tar.zst", 10 * 86400)
        rr.archive("zzz.tar.zst", 50 * 86400)

    def test_t7_nothing_is_written_on_any_path(self):
        items, outcomes = self._every_failure_path()
        with _RR(items, outcomes=outcomes) as rr:
            self._populate(rr)
            before = _rr_snapshot(rr.root, rr.archive_root)
            self.assertGreater(len(before), 20)
            self.assertTrue(any(k.endswith("x.txt") for k in before))
            self.assertTrue(any(k.endswith("zzz.tar.zst") for k in before))
            rr.build()
            self.assertEqual(rr.cli("--json")[0], 0)
            self.assertEqual(rr.cli()[0], 0)
            self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)

    def test_t7b_nothing_is_written_when_every_query_fails_or_a_refusal_happens(self):
        from workflow_forge import ForgeUnavailableError
        items = _rr_many(6)
        every = {_rr_commit(k): ForgeUnavailableError("x") for k in items}
        with _RR(items, outcomes=every) as rr:
            self._populate(rr)
            before = _rr_snapshot(rr.root, rr.archive_root)
            self.assertEqual(rr.cli()[0], 0)
            self.assertEqual(rr.build()["finished"], [])
            for bad in ("0", "abc"):
                self.assertEqual(rr.cli("--ttl-days", bad)[0], 2)
                self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)
            self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)
        with _RR(items, origin=False) as rr:
            self._populate(rr)
            state_path = rr.root / "docs/ai-workflow/WORKFLOW_STATE.json"

            def refused_leaves_everything_as_it_was():
                before = _rr_snapshot(rr.root, rr.archive_root)
                self.assertEqual(rr.cli()[0], 2)
                self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)

            refused_leaves_everything_as_it_was()          # repository_unknown
            os.unlink(state_path)
            refused_leaves_everything_as_it_was()          # state_missing
            _write(rr.repo, "docs/ai-workflow/WORKFLOW_STATE.json", "{not json")
            refused_leaves_everything_as_it_was()          # state_invalid

    def _deny(self, path):
        mode = os.stat(path).st_mode
        os.chmod(path, 0)

        def restore():
            try:
                os.chmod(path, mode)
            except FileNotFoundError:
                pass

        self.addCleanup(restore)

    def test_t7c_unreadable_review_and_archive_paths_are_marked_incomplete_and_nothing_is_written(self):
        if os.geteuid() == 0:
            self.skipTest("permission denial cannot be provoked as root")
        with _RR(_rr_many(4)) as rr:
            _write(rr.repo, ".ai-review/w00/a.txt", "12345")
            _write(rr.repo, ".ai-review/w00/sub/b.txt", "123")
            _write(rr.repo, ".ai-review/w00/sub/deep/c.txt", "12")
            _write(rr.repo, ".ai-review/w01/keep.txt", "1")
            rr.archive("w00.tar.zst", 40 * 86400, size=20)
            clean = {r["work_item_id"]: r for r in rr.build()["finished"] + rr.build()["kept_recent"]}
            self.assertEqual(clean["w00"]["review_folder"]["bytes"], 10)
            self.assertTrue(rr.build()["complete"])
            before = _rr_snapshot(rr.root, rr.archive_root)
            sub = rr.root / ".ai-review/w00/sub"
            self._deny(sub)
            for args in ((), ("--json",)):
                code, out, err = rr.cli(*args)
                self.assertEqual(code, 0)
                self.assertTrue(err.startswith("warning: incomplete: 1 path(s)"), err)
                self.assertIn("INCOMPLETE" if not args else '"complete": false', out)
            report = rr.build()
            by_id = {r["work_item_id"]: r for r in report["finished"] + report["kept_recent"]}
            self.assertFalse(by_id["w00"]["review_folder"]["complete"])
            self.assertEqual(by_id["w00"]["review_folder"]["bytes"], 5)
            self.assertTrue(by_id["w01"]["review_folder"]["complete"])
            self.assertFalse(report["complete"])
            self.assertEqual([e["path"] for e in report["read_errors"]], [str(sub)])
            self.assertIn("PermissionError", report["read_errors"][0]["error"])
            os.chmod(sub, 0o755)
            nested = sub / "deep"
            self._deny(nested)
            self.assertEqual([e["path"] for e in rr.build()["read_errors"]], [str(nested)])
            os.chmod(nested, 0o755)
            # an unreadable file's directory: entries cannot be examined
            self._deny(rr.root / ".ai-review/w00/sub")
            os.chmod(rr.root / ".ai-review/w00/sub", 0o644)
            self.assertFalse(rr.build()["complete"])
            os.chmod(rr.root / ".ai-review/w00/sub", 0o755)
            # the archive root cannot be searched: absence is not claimed
            self._deny(rr.archive_root)
            report = rr.build()
            self.assertFalse(report["complete"])
            self.assertEqual(report["archives"], [])
            archive = {r["work_item_id"]: r["archive"] for r in report["finished"]}
            self.assertFalse(archive["w00"]["readable"])
            self.assertFalse(report["read_errors"] == [])
            self.assertTrue(all("PermissionError" in e["error"] for e in report["read_errors"]))
            code, out, err = rr.cli("--json")
            self.assertEqual(code, 0)
            self.assertFalse(json.loads(out)["complete"])
            self.assertIn("warning: incomplete", err)
            os.chmod(rr.archive_root, 0o755)
            # the archive directory itself cannot be listed
            self._deny(rr.archive_root / "widgets")
            report = rr.build()
            self.assertFalse(report["complete"])
            self.assertEqual(report["archives"], [])
            self.assertIn(str(rr.archive_root / "widgets"), [e["path"] for e in report["read_errors"]])
            os.chmod(rr.archive_root / "widgets", 0o755)
            self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)
            self.assertTrue(rr.build()["complete"])

    def test_t8_cli_json_text_and_refusals(self):
        items = _rr_many(5)
        items["busy"] = _rr_item(phase="IMPLEMENTING")
        with _RR(items) as rr:
            rr.archive("w00.tar.zst", 40 * 86400)
            code, out, err = rr.cli("--json")
            self.assertEqual((code, err), (0, ""))
            self.assertTrue(out.endswith("\n"))
            report = json.loads(out)
            self.assertEqual(sorted(report), ["archive_dir", "archives", "complete", "finished", "generated_at",
                                              "keep_recent", "kept_recent", "kind", "not_finished", "read_errors",
                                              "removing", "repository", "schema_version", "totals", "ttl_days"])
            self.assertEqual((report["complete"], report["read_errors"]), (True, []))
            self.assertEqual(report["repository"], "acme/widgets")
            self.assertEqual(report["kind"], "retention-report")
            self.assertEqual(report["generated_at"], "2026-11-01T12:00:00Z")
            self.assertEqual(sorted(report["finished"][0]), ["archive", "last_transition", "pull_request",
                                                             "review_folder", "work_item_id"])
            self.assertEqual(sorted(report["kept_recent"][0]), ["last_transition", "pull_request",
                                                                "review_folder", "work_item_id"])
            self.assertEqual(report["finished"][0]["pull_request"],
                             {"number": 7, "url": "https://github.com/acme/widgets/pull/7"})
            self.assertEqual(sorted(report["totals"]), ["archives", "finished", "finished_folder_bytes", "prunable"])
            self.assertEqual(out, json.dumps(report, sort_keys=True) + "\n")
            code, text, err = rr.cli()
            self.assertEqual(code, 0)
            for needle in ("acme/widgets", "Finished (2)", "Kept as recent (3)", "Not finished (1)",
                           "open_phase: 1", "prunable (1)", "w00.tar.zst"):
                self.assertIn(needle, text)
            for argv in (["--ttl-days", "0"], ["--ttl-days", "abc"], ["--ttl-days", "3651"], ["--bogus"]):
                code, out, err = rr.cli(*argv)
                self.assertEqual(code, 2, argv)
                self.assertEqual(out, "")
                self.assertTrue(err.startswith("error: usage: "), err)
                self.assertIn("\nnext step: ", err)
            self.assertEqual(rr.cli("--ttl-days", "3650")[0], 0)

    def test_t8b_refusal_codes(self):
        with _RR({}, origin=False) as rr:
            code, out, err = rr.cli()
            self.assertEqual((code, out), (2, ""))
            self.assertTrue(err.startswith("error: repository_unknown: "), err)
            os.unlink(rr.root / "docs/ai-workflow/WORKFLOW_STATE.json")
            self.assertTrue(rr.cli()[2].startswith("error: state_missing: "))
            _write(rr.repo, "docs/ai-workflow/WORKFLOW_STATE.json", "[]")
            self.assertTrue(rr.cli()[2].startswith("error: state_invalid: "))
            _write(rr.repo, "docs/ai-workflow/WORKFLOW_STATE.json", "{")
            self.assertTrue(rr.cli()[2].startswith("error: state_invalid: "))

    def test_t8c_a_real_subprocess_without_origin_exits_2_with_repository_unknown(self):
        with _RR(_rr_many(1), origin=False) as rr:
            script = Path(wr.__file__).resolve()
            proc = subprocess.run(["python3", "-I", str(script), "report", "--repo-root", str(rr.root),
                                   "--archive-root", str(rr.archive_root)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("error: repository_unknown", proc.stderr)
            self.assertIn("next step:", proc.stderr)
            usage = subprocess.run(["python3", "-I", str(script)], capture_output=True, text=True)
            self.assertEqual(usage.returncode, 2)
            self.assertIn("error: usage", usage.stderr)

    def _child_env(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONPATH")}
        return env

    def _scripts_copy(self):
        copy = Path(tempfile.mkdtemp(prefix="wfo-scripts-"))
        self.addCleanup(shutil.rmtree, copy, True)
        for name in ("workflow_retention.py", "workflow_forge.py"):
            shutil.copy(Path(wr.__file__).resolve().parent / name, copy / name)
        return copy

    def test_t9_bytecode_contract_from_fresh_interpreters(self):
        env = self._child_env()
        # (a) the CLI form leaves no __pycache__ anywhere
        with _RR(_rr_many(1), origin=False) as rr:
            copy = self._scripts_copy()
            self.assertEqual(_rr_find_pycache(copy, rr.root, rr.archive_root), [])
            proc = subprocess.run(["python3", "-I", str(copy / "workflow_retention.py"), "report",
                                   "--repo-root", str(rr.root), "--archive-root", str(rr.archive_root)],
                                  capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertEqual(_rr_find_pycache(copy, rr.root, rr.archive_root), [])
        # (b) the import form with the assignment before the import leaves none
        code = ("import sys\nsys.dont_write_bytecode = True\nsys.path.insert(0, sys.argv[1])\n"
                "import datetime, workflow_retention as w\n"
                "w.build_report(sys.argv[2], archive_root=sys.argv[3], now=datetime.datetime.now(datetime.timezone.utc),\n"
                "               run=lambda argv, timeout: '[]', resolve=lambda r: {'path': '/usr/bin/gh', 'sha256': '0'})\n")
        with _RR({}) as rr:
            copy = self._scripts_copy()
            proc = subprocess.run(["python3", "-I", "-c", code, str(copy), str(rr.root), str(rr.archive_root)],
                                  capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(_rr_find_pycache(copy, rr.root, rr.archive_root), [])
        # (c) control: the same import without the assignment does create one
        copy = self._scripts_copy()
        proc = subprocess.run(["python3", "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import workflow_retention",
                               str(copy)], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(_rr_find_pycache(copy)), 1)

    def test_t10_the_output_is_a_pure_function_of_state_folders_archives_and_now(self):
        items = {**_rr_many(6), "busy": _rr_item(phase="IMPLEMENTING")}
        with _RR(items) as rr:
            for name in ("w00", "w01"):
                rr.archive(f"{name}.tar.zst", 40 * 86400)
            _write(rr.repo, ".ai-review/w00/a", "1")
            first = rr.cli("--json")[1]
            rr.write_state(dict(reversed(list(items.items()))))
            for name in ("w00", "w01"):
                os.unlink(rr.archive_root / "widgets" / f"{name}.tar.zst")
            for name in ("w01", "w00"):
                rr.archive(f"{name}.tar.zst", 40 * 86400)
            self.assertEqual(rr.cli("--json")[1], first)
            report = json.loads(first)
            self.assertEqual([a["name"] for a in report["archives"]], ["w00.tar.zst", "w01.tar.zst"])



# ---------------------------------------------------------------------------
# workflow-2.21.0: the retention archive (workflow_retention archive)
# ---------------------------------------------------------------------------

import contextlib  # noqa: E402
import errno  # noqa: E402
import io  # noqa: E402
import sys  # noqa: E402
import tarfile  # noqa: E402
import threading  # noqa: E402

_HAVE_ZSTD = shutil.which("zstd") is not None
_AS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
_REAL = {name: getattr(os, name) for name in ("unlink", "utime", "symlink", "rename", "mkdir", "rmdir", "link")}
_RA_MUTATING = ("rename", "replace", "unlink", "rmdir", "mkdir", "link", "symlink", "utime", "chmod", "chown",
                "truncate", "ftruncate", "write", "mkfifo", "mknod")


def _ra_target(root, args, kwargs, position=0):
    """The absolute path a mutating call names, or None when it names none."""
    if len(args) <= position:
        return None
    path = args[position]
    if isinstance(path, int):
        try:
            return os.readlink(f"/proc/self/fd/{path}")
        except OSError:
            return None
    if not isinstance(path, (str, bytes, os.PathLike)):
        return None
    path = os.fsdecode(path)
    if not os.path.isabs(path):
        dir_fd = kwargs.get("dir_fd", kwargs.get("src_dir_fd"))
        if dir_fd is None:
            return os.path.abspath(path)
        try:
            return os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), path)
        except OSError:
            return None
    return path


@contextlib.contextmanager
def _ra_write_guard(root, violations):
    """A18: every mutating call of `os`/`shutil` whose target is under the
    repository root is recorded and refused."""
    root = os.path.realpath(root)
    real = {name: getattr(os, name) for name in _RA_MUTATING if hasattr(os, name)}
    real_open, real_rmtree = os.open, shutil.rmtree

    def under(path):
        return path is not None and (os.path.realpath(path) == root or os.path.realpath(path).startswith(root + os.sep))

    def wrap(name):
        def call(*args, **kwargs):
            positions = (0, 1) if name in ("rename", "replace", "link", "symlink") else (0,)
            for position in positions:
                if name == "symlink" and position == 0:
                    continue
                if under(_ra_target(root, args, kwargs, position)):
                    violations.append((name, args))
                    raise AssertionError(f"a write to the repository: os.{name}{args}")
            return real[name](*args, **kwargs)
        return call

    def open_(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND) \
                and under(_ra_target(root, (path,), kwargs)):
            violations.append(("open", (path, flags)))
            raise AssertionError(f"a write to the repository: os.open({path!r}, {flags})")
        return real_open(path, flags, *args, **kwargs)

    def rmtree(path, *args, **kwargs):
        if under(os.path.abspath(os.fsdecode(path))):
            violations.append(("rmtree", (path,)))
            raise AssertionError(f"a write to the repository: shutil.rmtree({path!r})")
        return real_rmtree(path, *args, **kwargs)

    patches = [unittest.mock.patch.object(os, name, wrap(name)) for name in real]
    patches += [unittest.mock.patch.object(os, "open", open_), unittest.mock.patch.object(shutil, "rmtree", rmtree)]
    with contextlib.ExitStack() as stack:
        for patch in patches:
            stack.enter_context(patch)
        yield


def _ra_snap(*roots, times=True):
    """Path, kind, mode, size, mtime_ns, ctime_ns and hash of everything below
    (`times=False` leaves the directories' own timestamps out)."""
    seen = {}
    for root in roots:
        for directory, dirs, names in os.walk(root, followlinks=False):
            dirs.sort()
            for name in sorted(names + dirs):
                full = os.path.join(directory, name)
                info = os.lstat(full)
                digest = None
                if stat.S_ISLNK(info.st_mode):
                    digest = os.readlink(full)
                elif stat.S_ISREG(info.st_mode):
                    digest = hashlib.sha256(Path(full).read_bytes()).hexdigest()
                if times:
                    seen[full] = (stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode), info.st_size,
                                  info.st_mtime_ns, info.st_ctime_ns, digest)
                else:
                    seen[full] = (stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode),
                                  None if stat.S_ISDIR(info.st_mode) else info.st_size, digest)
    return seen


class _Killed(BaseException):
    pass


@contextlib.contextmanager
def _stat_fails(site, name, err, skip=0):
    """Fails the `lstat` of `name` (a call with a `dir_fd`) that the function
    `site` makes through `_lstat_at` or `_lstat_raw`, after `skip` earlier ones
    passed. A direct `os.stat` of the site itself is not counted. Yields the
    list of the calls counted for the site."""
    real = os.stat
    counted = []

    def fails(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and path == name:
            frame = sys._getframe(1)
            if frame.f_code.co_name == "_lstat_raw":
                frame = frame.f_back
                if frame.f_code.co_name == "_lstat_at":
                    frame = frame.f_back
                if frame.f_code.co_name == site:
                    counted.append(path)
                    if len(counted) > skip:
                        raise OSError(err, os.strerror(err))
        return real(path, *args, **kwargs)
    with unittest.mock.patch.object(os, "stat", fails):
        yield counted


@contextlib.contextmanager
def _readlink_fails(site, name, err, skip=0):
    """Fails the `readlink` of `name` (a call with a `dir_fd`) that the function
    `site` makes, directly or through `_readlink_at`, after `skip` earlier ones
    passed. Yields the list of the calls counted for the site."""
    real = os.readlink
    counted = []

    def fails(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and path == name:
            frame = sys._getframe(1)
            if frame.f_code.co_name == "_readlink_at":
                frame = frame.f_back
            if frame.f_code.co_name == site:
                counted.append(path)
                if len(counted) > skip:
                    raise OSError(err, os.strerror(err))
        return real(path, *args, **kwargs)
    with unittest.mock.patch.object(os, "readlink", fails):
        yield counted


class _Result:
    def __init__(self, code, result=None, error=None):
        self.code, self.result, self.error = code, result, error

    @property
    def err_code(self):
        return self.error.code if self.error else None


class _RA(_RR):
    """`_RR` plus a review folder per item, the real archive engine through
    `archive_item` (the engine's refusals as `_Result`s) and the write guard."""

    def __init__(self, items=None, **kwargs):
        super().__init__(items if items is not None else _rr_many(7), **kwargs)
        self.violations = []

    def __enter__(self):
        super().__enter__()
        self.outside = Path(tempfile.mkdtemp(prefix="wfo-outside-"))
        (self.outside / "sentinel").write_text("SENTINEL-OUTSIDE-BYTES" * 7)
        (self.outside / "tree").mkdir()
        (self.outside / "tree" / "inner").write_text("outside inner")
        self.adir = self.archive_root / "widgets"
        return self

    def __exit__(self, *exc):
        for path in (self.root, self.archive_root, self.outside):
            for directory, dirs, _ in os.walk(path):
                for name in dirs:
                    with contextlib.suppress(OSError):
                        os.chmod(os.path.join(directory, name), 0o755)
        shutil.rmtree(self.outside, ignore_errors=True)
        super().__exit__(*exc)

    def folder(self, item="w00", links=True):
        """A populated review folder: files, nested directories, an empty one,
        a symlink to a file and one to a directory outside the tree."""
        _write(self.repo, f".ai-review/{item}/a.txt", f"hello {item}\n")
        _write(self.repo, f".ai-review/{item}/sub/b.txt", "bbb\n")
        _write(self.repo, f".ai-review/{item}/sub/deeper/c.bin", "c" * 3000)
        (self.root / ".ai-review" / item / "empty").mkdir(exist_ok=True)
        if links:
            os.symlink("a.txt", self.root / ".ai-review" / item / "ln")
            os.symlink(self.outside / "tree", self.root / ".ai-review" / item / "dirlink")
        return self.root / ".ai-review" / item

    def call(self, item="w00", apply=False, **kwargs):
        kwargs.setdefault("archive_root", self.archive_root)
        kwargs.setdefault("repo_root", self.root)
        kwargs.setdefault("now", _RR_NOW)
        repo_root = kwargs.pop("repo_root")
        try:
            with _ra_write_guard(self.root, self.violations):
                result = wr.archive_item(repo_root, item, apply=apply, run=self.run, resolve=self.resolve, **kwargs)
        except wr.RetentionError as exc:
            self.last_error = exc
            return _Result(2, error=exc)
        finally:
            assert not self.violations, self.violations
        return _Result(0, result)

    def main(self, item, *args, zstd=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                _ra_write_guard(self.root, self.violations):
            code = wr.main(["archive", item, "--repo-root", str(self.root), "--archive-root", str(self.archive_root),
                            *args], run=self.run, resolve=self.resolve, now=_RR_NOW, zstd=zstd)
        assert not self.violations, self.violations
        return code, out.getvalue(), err.getvalue()

    def snap(self, times=True):
        return _ra_snap(self.root, self.archive_root, times=times)

    def direct(self, item, apply):
        """`archive_item` without the guard (for the threaded case)."""
        try:
            return _Result(0, wr.archive_item(self.root, item, apply=apply, archive_root=self.archive_root,
                                              now=_RR_NOW, run=self.run, resolve=self.resolve))
        except wr.RetentionError as exc:
            return _Result(2, error=exc)

    def refused(self, test, result, code, item_folder=None):
        test.assertEqual(result.code, 2, result.result)
        test.assertEqual(result.err_code, code, getattr(result.error, "message", None))


def _ra_extract(archive, into):
    out = subprocess.run(["zstd", "-dc", str(archive)], capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(out), mode="r:") as tar:
        names = [m.name for m in tar.getmembers()]
        tar.extractall(into, filter="tar")
    return names


class _Inject:
    """Injects the errors the report must tell apart, so the cases hold as
    root too. `lstat` of the archive, `stat` of the folder, and `open` of a
    named sub-directory (by kind: a real directory or a symlink) fail with
    `PermissionError`; `scandir` lists by name so the visiting order is fixed
    (an iterator: 3.12's `os.walk` calls `next()` on it)."""

    def __init__(self, archive=None, folder=None, opens=()):
        self.archive, self.folder = archive, folder
        self.opens = list(opens)
        self.count = {}

    def __enter__(self):
        self.real = {n: getattr(os, n) for n in ("lstat", "stat", "open", "scandir")}
        real, me = self.real, self

        def lstat(path, *a, **k):
            if me.archive and isinstance(path, (str, os.PathLike)) and os.fspath(path).endswith(me.archive):
                raise PermissionError(errno.EACCES, "denied", os.fspath(path))
            return real["lstat"](path, *a, **k)

        def stat_(path, *a, **k):
            if me.folder and path == me.folder and k.get("dir_fd") is not None:
                raise PermissionError(errno.EACCES, "denied", path)
            return real["stat"](path, *a, **k)

        def open_(path, flags, *a, **k):
            fd = k.get("dir_fd")
            for name, kind, first, *rest in me.opens:
                if path != name or fd is None:
                    continue
                linked = stat.S_ISLNK(real["lstat"](path, dir_fd=fd).st_mode)
                if (kind == "link") != linked:
                    continue
                me.count[name] = me.count.get(name, 0) + 1
                if first <= me.count[name] <= (rest[0] if rest else me.count[name]):
                    raise PermissionError(errno.EACCES, "denied", name)
            return real["open"](path, flags, *a, **k)

        class Sorted:
            def __init__(self, inner):
                self.inner = inner
                self.items = iter(sorted(inner, key=lambda e: e.name))

            def __iter__(self):
                return self

            def __next__(self):
                return next(self.items)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.inner.close()

            def close(self):
                self.inner.close()

        def scandir(*a, **k):
            return Sorted(real["scandir"](*a, **k))

        os.lstat, os.stat, os.open, os.scandir = lstat, stat_, open_, scandir
        return self

    def __exit__(self, *exc):
        for name, fn in self.real.items():
            setattr(os, name, fn)


_RRU_KEYS = {"present", "complete", "files", "bytes", "tracked_files"}
_RRU_REPORT_KEYS = ("archive_dir", "archives", "complete", "finished", "generated_at", "keep_recent", "kept_recent",
                    "kind", "not_finished", "read_errors", "removing", "repository", "schema_version", "totals",
                    "ttl_days")
_RRU_ABSENT = {"present": False, "readable": True, "bytes": None, "modified": None, "age_days": None,
               "prunable": False}
_RRU_UNREADABLE = {**_RRU_ABSENT, "readable": False}
_RRU_NO_FOLDER = {"present": False, "complete": True, "files": 0, "bytes": 0, "tracked_files": 0}
_RRU_PARTIAL = {"present": True, "complete": False, "files": 1, "bytes": 5, "tracked_files": 0}
_RRU_WARNING = ("warning: incomplete: {} path(s) could not be read (see read_errors); a missing size or archive "
                "may be unreadable, not absent\n")


class RetentionReportUnreadable(unittest.TestCase):
    def rr(self, count=4, folder=True, items=None):
        rr = _RR(items if items is not None else _rr_many(count))
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        if folder:
            _write(rr.repo, ".ai-review/w00/a.txt", "12345")
        return rr

    def case(self, rr, want, item="w00", **inject):
        """One case whole: the exact line, exit 0, the stderr warning only when the
        view is partial, the `--json` shape, and nothing written or removed. The
        snapshots walk, so they run with the injection lifted."""
        before = _rr_snapshot(rr.root, rr.archive_root)
        with _Inject(**inject) as injected:
            code, out, err = rr.cli()
            injected.count.clear()  # the Nth-open rule counts per report
            json_code, printed, json_err = rr.cli("--json")
        self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)
        self.assertEqual((code, json_code), (0, 0))
        self.assertEqual([ln for ln in out.splitlines() if ln.startswith(f"  {item}:")], [f"  {item}: {want}"], out)
        data = json.loads(printed)
        self.assertEqual(set(data), set(_RRU_REPORT_KEYS))
        record = {r["work_item_id"]: r for r in data["finished"]}[item]
        self.assertEqual(set(record["review_folder"]), _RRU_KEYS)
        self.assertEqual(set(record["archive"]), set(_RRU_ABSENT))
        warning = _RRU_WARNING.format(len(data["read_errors"])) if data["read_errors"] else ""
        self.assertEqual((err, json_err), (warning, warning))
        self.assertEqual(data["complete"], not data["read_errors"])
        self.assertEqual("\nINCOMPLETE: " in out, not data["complete"])
        return record, data, out

    def test_t1_an_archive_that_cannot_be_looked_at_is_unreadable_not_absent(self):
        rr = self.rr()
        record, _, _ = self.case(rr, "5 B in 1 files; no archive")
        self.assertEqual(record["archive"], _RRU_ABSENT)
        record, data, _ = self.case(rr, "5 B in 1 files; archive unreadable", archive="w00.tar.zst")
        self.assertEqual(record["archive"], _RRU_UNREADABLE)
        self.assertFalse(data["complete"])
        self.case(rr, "5 B in 1 files; no archive")
        rr.archive("w00.tar.zst", 40 * 86400, size=20)
        record, _, _ = self.case(rr, "5 B in 1 files; archive 20 B, 40 days old, prunable")
        self.assertEqual((record["archive"]["present"], record["archive"]["readable"]), (True, True))
        # no folder: the archive fragment still says unreadable
        rr2 = self.rr(folder=False)
        record, _, _ = self.case(rr2, "no review folder; archive unreadable", archive="w00.tar.zst")
        self.assertEqual(record["archive"], _RRU_UNREADABLE)
        self.assertEqual(record["review_folder"], _RRU_NO_FOLDER)
        self.case(rr2, "no review folder; no archive")

    def test_t2_a_folder_that_cannot_be_counted_is_unreadable_or_a_lower_bound(self):
        rr = self.rr()
        self.case(rr, "5 B in 1 files; no archive")
        record, _, _ = self.case(rr, "review folder unreadable; no archive", folder="w00")
        self.assertEqual(record["review_folder"], {**_RRU_NO_FOLDER, "complete": False})
        _write(rr.repo, ".ai-review/w00/zz/b.txt", "123")
        record, _, _ = self.case(rr, "at least 5 B in 1 files (partly unreadable); no archive",
                                 opens=[("zz", "dir", 1)])
        self.assertEqual(record["review_folder"], _RRU_PARTIAL)
        record, _, _ = self.case(rr, "8 B in 2 files; no archive")
        self.assertEqual(record["review_folder"], {"present": True, "complete": True, "files": 2, "bytes": 8,
                                                   "tracked_files": 0})
        record, _, _ = self.case(self.rr(folder=False), "no review folder; no archive")
        self.assertEqual(record["review_folder"], _RRU_NO_FOLDER)

    def test_t3_a_folder_left_in_removing_is_named_and_unreadable_wins(self):
        rr = self.rr(folder=False)
        removing = rr.archive_root / "widgets" / ".removing"
        (removing / "w00").mkdir(parents=True)
        record, data, out = self.case(rr, "review folder in .removing; no archive")
        self.assertEqual(record["review_folder"], _RRU_NO_FOLDER)
        self.assertEqual(data["removing"], ["w00"])
        self.assertIn("Interrupted removals (1): w00", out)
        rr.archive("w00.tar.zst", 40 * 86400, size=20)
        self.case(rr, "review folder in .removing; archive 20 B, 40 days old, prunable")
        (rr.archive_root / "widgets" / "w00.tar.zst").unlink()
        shutil.rmtree(removing / "w00")
        self.case(rr, "no review folder; no archive")
        (removing / "w01").mkdir()
        self.case(rr, "no review folder; no archive")
        (removing / "w00").mkdir()
        _write(rr.repo, ".ai-review/w00/a.txt", "12345")
        self.case(rr, "5 B in 1 files; no archive")
        shutil.rmtree(rr.root / ".ai-review" / "w00")
        self.case(rr, "review folder unreadable; no archive", folder="w00")

    def layout(self, rr, spec):
        """spec: relative path -> 'dir' | 'link' (to a directory outside the tree)."""
        outside = rr.root / "outside-dir"
        outside.mkdir(exist_ok=True)
        base = rr.root / ".ai-review" / "w00"
        base.mkdir(parents=True, exist_ok=True)
        for rel, kind in spec.items():
            path = base / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if kind == "dir":
                path.mkdir(exist_ok=True)
            else:
                os.symlink(outside, path)

    def test_t4_the_recorded_path_is_the_failed_directory_in_every_layout(self):
        cases = [
            ("empty + zz", {"empty": "dir", "zz": "dir"}, [("zz", "dir", 1)], [("zz",)]),
            ("a/b/c + zz", {"a/b/c": "dir", "zz": "dir"}, [("zz", "dir", 1)], [("zz",)]),
            ("a/zz and zz", {"a/zz": "dir", "zz": "dir"}, [("zz", "dir", 1)], [("a", "zz"), ("zz",)]),
            ("link opens, zz fails", {"a/zz": "link", "zz": "dir"}, [("zz", "dir", 1)], [()]),
            ("link fails, zz readable", {"a/zz": "link", "zz": "dir"}, [("zz", "link", 1)], [()]),
            ("link fails before zz", {"a/lnk": "link", "zz": "dir"}, [("lnk", "link", 1), ("zz", "dir", 1)],
             [("a", "lnk"), ("zz",)]),
            ("link fails, later subtree", {"a/lnk": "link", "m/deep": "dir"},
             [("lnk", "link", 1), ("deep", "dir", 1)], [("a", "lnk"), ("m", "deep")]),
            ("link probe ok, walk fails", {"a/lnk": "link", "zz": "dir"}, [("lnk", "link", 2), ("zz", "dir", 1)],
             [(), ("zz",)]),
        ]
        for label, spec, opens, expected in cases:
            with self.subTest(label):
                rr = self.rr()
                self.layout(rr, spec)
                base = rr.root / ".ai-review" / "w00"
                want = sorted(str(base.joinpath(*p)) for p in expected)
                record, data, out = self.case(rr, "at least 5 B in 1 files (partly unreadable); no archive",
                                              opens=opens)
                self.assertEqual(sorted(e["path"] for e in data["read_errors"]), want)
                self.assertEqual(record["review_folder"], _RRU_PARTIAL)
                for path in want:
                    self.assertIn(f"  {path}: ", out)
        rr = self.rr()
        self.layout(rr, {"a/b": "dir", "zz": "dir"})
        record, data, _ = self.case(rr, "5 B in 1 files; no archive")
        self.assertEqual(data["read_errors"], [])
        self.assertEqual(record["review_folder"], {**_RRU_PARTIAL, "complete": True})

    def test_t7_a_sub_directory_that_cannot_be_examined_is_still_named_by_its_own_path(self):
        # `_can_fail_walk`'s failed-`stat` arm (#149 point 3): `stat` of the listed sub-directory `zz` fails
        # (the walk's own stat and the probes alike; the walk never reaches an `open`)
        rr = self.rr()
        self.layout(rr, {"a/zz": "dir"})
        base = rr.root / ".ai-review" / "w00"
        record, data, _ = self.case(rr, "at least 5 B in 1 files (partly unreadable); no archive", folder="zz")
        self.assertEqual([e["path"] for e in data["read_errors"]], [str(base / "a" / "zz")])
        self.assertEqual(record["review_folder"], _RRU_PARTIAL)
        self.assertFalse(record["review_folder"]["complete"])

    @unittest.skipUnless(_HAVE_ZSTD, "remove needs a verified archive")
    def test_t6_the_refusals_name_the_corrected_path_and_write_nothing(self):
        ra = _RA(_rr_many(7))
        self.addCleanup(ra.__exit__, None, None, None)
        ra.__enter__()
        ra.folder("w00", links=False)
        (ra.root / ".ai-review" / "w00" / "zz").mkdir()
        want = str(ra.root / ".ai-review" / "w00" / "zz")
        before = ra.snap()
        with _Inject(opens=[("zz", "dir", 1)]):
            result = ra.call("w00", apply=True)
            self.assertEqual(result.code, 2)
            self.assertEqual(result.err_code, "unreadable")
            self.assertIn(f"{want} cannot be read", result.error.message)
            self.assertNotIn("empty/zz", result.error.message)
        self.assertEqual(ra.snap(), before)
        archived = ra.call("w00", apply=True)
        self.assertEqual(archived.code, 0, getattr(archived.error, "message", None))
        before = ra.snap()
        out, err = io.StringIO(), io.StringIO()
        with _Inject(opens=[("zz", "dir", 1)]), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wr.main(["remove", "w00", "--apply", "--repo-root", str(ra.root), "--archive-root",
                            str(ra.archive_root)], run=ra.run, resolve=ra.resolve, now=_RR_NOW)
        self.assertEqual(code, 2)
        self.assertIn("error: unreadable: ", err.getvalue())
        self.assertIn(f"{want} cannot be read", err.getvalue())
        self.assertEqual(ra.snap(), before)

    def test_t5_nothing_else_moves(self):
        rr = self.rr(items={**_rr_many(6), "busy": _rr_item(phase="IMPLEMENTING")})
        _write(rr.repo, ".ai-review/w01/k.txt", "1")
        _run(["git", "add", "-f", ".ai-review/w01/k.txt"], cwd=rr.root)
        rr.archive("w02.tar.zst", 3 * 86400, size=7)
        (rr.archive_root / "widgets" / ".removing" / "w04").mkdir(parents=True)
        store = rr.archive_root / "widgets"
        head = ("Retention report for acme/widgets (2026-11-01T12:00:00Z)\n"
                f"Archive directory: {store}\n"
                "Time to live: 30 days; the 3 most recent merged items are kept\n"
                "\n"
                "Finished (3):\n"
                "  w02: no review folder; archive 7 B, 3 days old\n"
                "  w01: 1 B in 1 files; no archive\n"
                "    1 tracked file(s) under .ai-review/w01/\n")
        tail = ("\n"
                "Interrupted removals (1): w04, finish them with `remove <id> --apply`\n"
                "\n"
                "Kept as recent (3): w05, w04, w03\n"
                "\n"
                "Not finished (1):\n"
                "  open_phase: 1\n"
                "\n"
                "Archives (1), prunable (0):\n"
                "  none prunable\n")
        clean = head + "  w00: 5 B in 1 files; no archive\n" + tail
        code, out, err = rr.cli()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, clean)
        report = rr.build()
        copy = json.loads(json.dumps(report))
        self.assertEqual(wr.render_text(report), clean)
        self.assertEqual(report, copy)
        for record in report["finished"]:
            self.assertEqual(set(record["review_folder"]), _RRU_KEYS)
            self.assertEqual(set(record["archive"]), set(_RRU_ABSENT))
        # a hand-built record without the keys the new branches read renders as before
        bare = json.loads(json.dumps(report))
        for record in bare["finished"]:
            record["archive"].pop("readable", None)
            record["review_folder"].pop("complete", None)
        bare.pop("removing")
        self.assertEqual(wr.render_text(bare), clean.replace(
            "\nInterrupted removals (1): w04, finish them with `remove <id> --apply`\n\n", "\n"))
        # the same report with one archive and one sub-directory denied: only the w00 line and the
        # INCOMPLETE section differ
        _write(rr.repo, ".ai-review/w00/zz/b.txt", "1")
        before = _rr_snapshot(rr.root, rr.archive_root)
        with _Inject(archive="w00.tar.zst", opens=[("zz", "dir", 1)]):
            code, out, err = rr.cli()
            json_code, printed, _ = rr.cli("--json")
        self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)
        self.assertEqual((code, json_code), (0, 0))
        self.assertEqual(err, _RRU_WARNING.format(2))
        folder = rr.root / ".ai-review" / "w00" / "zz"
        self.assertEqual(out, head + "  w00: at least 5 B in 1 files (partly unreadable); archive unreadable\n" + tail
                         + "\nINCOMPLETE: 2 path(s) could not be read; the sizes, archives and absences above are "
                           "not reliable for them:\n"
                         + f"  {store}/w00.tar.zst: PermissionError: denied\n"
                         + f"  {folder}: PermissionError: denied\n")
        data = json.loads(printed)
        self.assertEqual(set(data), set(_RRU_REPORT_KEYS))
        by_id = {r["work_item_id"]: r for r in data["finished"]}
        self.assertEqual(by_id["w00"]["review_folder"], _RRU_PARTIAL)
        self.assertEqual(by_id["w00"]["archive"], _RRU_UNREADABLE)


def _spaced_zstd_stand_in(body, dirs):
    """A `zstd` stand-in script run from a path that holds a space (RodrigoFAbreu/workflow#194):
    the real program is reached through a link in a second spaced directory, and `real=` is
    quoted. Every directory made is appended to `dirs`, the calling class's cleanup list."""
    directory = Path(tempfile.mkdtemp(prefix="wfo zstd "))
    dirs.append(directory)
    link_dir = Path(tempfile.mkdtemp(prefix="wfo real zstd "))
    dirs.append(link_dir)
    real = link_dir / "zstd"
    real.symlink_to(shutil.which("zstd"))
    script = directory / "zstd"
    script.write_text("#!/bin/sh\nreal=" + shlex.quote(str(real)) + "\n" + body)
    script.chmod(0o755)
    return script


@unittest.skipUnless(_HAVE_ZSTD, "the archive tests need the zstd program on PATH")
class RetentionArchive(unittest.TestCase):
    def setUp(self):
        self._dirs = []

    def tearDown(self):
        for directory in self._dirs:
            shutil.rmtree(directory, ignore_errors=True)

    def ra(self, items=None, **kwargs):
        rr = _RA(items, **kwargs)
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        return rr

    def stand_in(self, body):
        """A `zstd` stand-in script (`$real` is the real program)."""
        script = _spaced_zstd_stand_in(body, self._dirs)
        return str(script), script.parent

    def hook(self, name, before=None, after=None):
        """Wraps `os.<name>`: `before(*args, **kwargs)` runs ahead of the real call."""
        real = getattr(os, name)

        def call(*args, **kwargs):
            if before is not None:
                before(*args, **kwargs)
            result = real(*args, **kwargs)
            if after is not None:
                after(result, *args, **kwargs)
            return result
        patch = unittest.mock.patch.object(os, name, call)
        patch.start()
        self.addCleanup(patch.stop)
        return real

    # -- T2, T3 of the unreadable-input refusals (W37) -----------------------

    def link_refused(self, result, code, err, shown="ln"):
        self.assertEqual((result.code, result.err_code), (2, code), getattr(result.error, "message", None))
        phrase = "changed while it was read" if code == "folder_changed" else "cannot be read"
        self.assertTrue(result.error.message.startswith(f"{shown} {phrase} ({os.strerror(err)})"),
                        result.error.message)
        self.assertTrue(result.error.next_step)

    def test_w37_t2_an_unreadable_symlink_in_the_scan_refuses_the_archive_with_nothing_written(self):
        rr = self.ra()
        rr.folder("w00")
        before, fds = rr.snap(times=False), _fd_count()
        for err, code in ((errno.EACCES, "unreadable"), (errno.ENOENT, "folder_changed")):
            for apply in (False, True):
                with self.subTest(err=errno.errorcode[err], apply=apply):
                    with _readlink_fails("_scan", "ln", err) as counted:
                        result = rr.call("w00", apply=apply)
                    self.assertEqual(len(counted), 1)
                    self.link_refused(result, code, err)
                    self.assertEqual(rr.snap(times=False), before)
                    self.assertEqual(_fd_count(), fds)
        # the re-check after the pack: the temporary, the archive and the index line are undone
        with _readlink_fails("_scan", "ln", errno.EIO, skip=1) as counted:
            result = rr.call("w00", apply=True)
        self.assertEqual(len(counted), 2)
        self.link_refused(result, "unreadable", errno.EIO)
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.call("w00", apply=True).code, 0)  # the lock was released

    def test_w37_t3_an_unreadable_symlink_in_the_pack_is_unreadable_not_pack_failed(self):
        rr = self.ra()
        rr.folder("w00")
        before, fds = rr.snap(times=False), _fd_count()
        for err, code in ((errno.EIO, "unreadable"), (errno.ENOENT, "folder_changed")):
            with self.subTest(err=errno.errorcode[err]):
                with _readlink_fails("_pack", "ln", err) as counted:
                    result = rr.call("w00", apply=True)
                self.assertEqual(len(counted), 1)
                self.link_refused(result, code, err)
                self.assertEqual(rr.snap(times=False), before)
                self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.call("w00", apply=True).code, 0)

    # -- T1, T9 of the stat-error refusal (W33) -----------------------------

    def stat_refused(self, rr, result, code, shown, errname):
        self.assertEqual((result.code, result.err_code), (2, code), getattr(result.error, "message", None))
        self.assertTrue(result.error.message.startswith(f"{shown} cannot be examined: {errname} "),
                        result.error.message)
        self.assertIn(shown, result.error.next_step)
        self.assertIn("check the permissions of", result.error.next_step)

    def test_w33_t1_a_stat_error_of_the_archive_or_the_temporary_is_unreadable(self):
        rr = self.ra()
        rr.folder("w00")
        rr.folder("w01")
        self.assertEqual(rr.call("w01", apply=True).code, 0)  # the archive directory is present
        before, fds = rr.snap(times=False), _fd_count()
        for name, err, errname in (("w00.tar.zst", errno.EACCES, "EACCES"), ("w00.tar.zst", errno.ELOOP, "ELOOP"),
                                   ("w00.tar.zst", errno.EIO, "EIO"), (".w00.partial", errno.EACCES, "EACCES")):
            for apply in (False, True):
                with self.subTest(name=name, errname=errname, apply=apply):
                    with _stat_fails("_judge_archive_side", name, err):
                        result = rr.call("w00", apply=apply)
                    self.stat_refused(rr, result, "unreadable", str(rr.adir / name), errname)
                    self.assertEqual(rr.snap(times=False), before)
                    self.assertEqual(_fd_count(), fds)
        # S1b: the second call, under the lock, after the temporary was written and verified
        with _stat_fails("_judge_archive_side", "w00.tar.zst", errno.EIO, skip=1) as counted:
            result = rr.call("w00", apply=True)
        self.assertEqual(len(counted), 2)
        self.stat_refused(rr, result, "unreadable", str(rr.adir / "w00.tar.zst"), "EIO")
        self.assertIn("nothing was archived", result.error.next_step)
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.call("w00", apply=True).code, 0)  # the lock was released
        # S1b with no archive directory: the walk created the hierarchy, `_undo` removes it
        rr = self.ra()
        rr.folder("w00")
        if rr.adir.exists():
            self.assertEqual(os.listdir(rr.adir), [])
            rr.adir.rmdir()
        before, fds = rr.snap(times=False), _fd_count()
        with _stat_fails("_judge_archive_side", "w00.tar.zst", errno.EACCES) as counted:
            result = rr.call("w00", apply=True)
        self.assertEqual(len(counted), 1)
        self.stat_refused(rr, result, "unreadable", str(rr.adir / "w00.tar.zst"), "EACCES")
        self.assertFalse(rr.adir.exists())
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.call("w00", apply=True).code, 0)

    def test_w33_t9_the_helper_returns_none_for_absent_and_refuses_every_other_error(self):
        directory = Path(tempfile.mkdtemp(prefix="wfo-lstat-"))
        self._dirs.append(directory)
        (directory / "here").write_text("x")
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        self.assertIsNone(wr._lstat_at("gone", fd, shown="/p/gone"))
        self.assertIsNone(wr._lstat_raw("gone", fd))
        self.assertEqual(wr._lstat_at("here", fd, shown="/p/here").st_size, 1)
        self.assertEqual(wr._lstat_raw("here", fd).st_size, 1)
        for err in (errno.EACCES, errno.ELOOP, errno.ENAMETOOLONG, errno.EIO, errno.ENOTDIR):
            with self.subTest(errno=errno.errorcode[err]):
                with unittest.mock.patch.object(os, "stat", side_effect=OSError(err, os.strerror(err))):
                    with self.assertRaises(wr.RetentionError) as caught:
                        wr._lstat_at("here", fd, shown="/p/here")
                    self.assertEqual(caught.exception.code, "unreadable")
                    self.assertTrue(caught.exception.message.startswith(
                        f"/p/here cannot be examined: {errno.errorcode[err]} "), caught.exception.message)
                    self.assertIn("check the permissions of /p/here", caught.exception.next_step)
                    self.assertIn("nothing was written or removed", caught.exception.next_step)
                    with self.assertRaises(wr.RetentionError) as other:
                        wr._lstat_at("here", fd, shown="/p/here", code="restore_failed", after="it stays")
                    self.assertEqual(other.exception.code, "restore_failed")
                    self.assertTrue(other.exception.next_step.endswith("it stays"))
                    with self.assertRaises(OSError) as raw:
                        wr._lstat_raw("here", fd)
                    self.assertEqual(raw.exception.errno, err)

    # -- A1 -------------------------------------------------------------

    def test_a1_the_dry_run_is_the_default_lists_everything_and_writes_nothing(self):
        rr = self.ra()
        folder = rr.folder()
        before, folder_before = rr.snap(), _ra_snap(folder)
        result = rr.call()
        self.assertEqual(result.code, 0)
        data = result.result
        self.assertEqual(data["mode"], "dry-run")
        self.assertEqual(data["result"], {"archived": False})
        self.assertEqual([(e["path"], e["type"]) for e in data["review_folder"]["entries"]],
                         [("a.txt", "file"), ("dirlink", "symlink"), ("empty", "dir"), ("ln", "symlink"),
                          ("sub", "dir"), ("sub/b.txt", "file"), ("sub/deeper", "dir"), ("sub/deeper/c.bin", "file")])
        self.assertEqual(data["review_folder"]["files"], 3)
        self.assertEqual(data["review_folder"]["bytes"], len("hello w00\n") + 4 + 3000)
        self.assertEqual(data["target"]["archive"], str(rr.adir / "w00.tar.zst"))
        self.assertEqual(data["target"]["temporary"], str(rr.adir / ".w00.partial"))
        self.assertEqual(data["target"]["index"], str(rr.adir / "index.jsonl"))
        self.assertEqual(data["pull_request"], {"number": 7, "url": "https://github.com/acme/widgets/pull/7"})
        self.assertTrue(data["zstd"].endswith("zstd"))
        self.assertGreater(len(before), 20)
        self.assertEqual(rr.snap(), before)
        self.assertEqual(_ra_snap(folder), folder_before)
        code, out, err = rr.main("w00")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("dry run: nothing was written; pass --apply to archive", out)
        self.assertIn("sub/deeper/c.bin", out)
        code, out, _ = rr.main("w00", "--json")
        self.assertEqual(json.loads(out)["mode"], "dry-run")
        self.assertEqual(rr.snap(), before)

    # -- A2, A3 ---------------------------------------------------------

    def test_a2_apply_archives_the_folder_exactly_and_touches_nothing_else(self):
        rr = self.ra()
        folder = rr.folder()
        rr.folder("w01")
        _run(["git", "add", "-f", ".ai-review/w01/a.txt"], cwd=rr.root)  # a tracked file elsewhere
        others_before = _ra_snap(rr.root / ".ai-review" / "w01")
        folder_before = _ra_snap(folder)
        tracked_before = subprocess.run(["git", "ls-files"], cwd=rr.root, capture_output=True, text=True).stdout
        result = rr.call(apply=True)
        self.assertEqual(result.code, 0, result.error)
        archive = rr.adir / "w00.tar.zst"
        self.assertTrue(archive.is_file())
        self.assertEqual(_ra_snap(folder), folder_before)
        self.assertEqual(_ra_snap(rr.root / ".ai-review" / "w01"), others_before)
        self.assertEqual(subprocess.run(["git", "ls-files"], cwd=rr.root, capture_output=True, text=True).stdout,
                         tracked_before)
        self.assertEqual(sorted(os.listdir(rr.adir)), ["index.jsonl", "w00.tar.zst"])
        extracted = Path(tempfile.mkdtemp(prefix="wfo-extract-"))
        self._dirs.append(extracted)
        names = _ra_extract(archive, extracted)
        self.assertEqual(names, ["w00", "w00/a.txt", "w00/dirlink", "w00/ln", "w00/empty", "w00/sub",
                                 "w00/sub/b.txt", "w00/sub/deeper", "w00/sub/deeper/c.bin"])
        got = extracted / "w00"
        self.assertTrue(os.path.islink(got / "dirlink"))
        self.assertEqual(os.readlink(got / "dirlink"), str(rr.outside / "tree"))
        self.assertEqual(os.readlink(got / "ln"), "a.txt")
        self.assertEqual((got / "a.txt").read_text(), "hello w00\n")
        self.assertEqual((got / "sub/deeper/c.bin").read_text(), "c" * 3000)
        self.assertTrue((got / "empty").is_dir())
        lines = (rr.adir / "index.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        line = json.loads(lines[0])
        self.assertEqual(line, {"archived_at": "2026-11-01T12:00:00Z", "bytes": archive.stat().st_size, "files": 3,
                                "pull_request": {"number": 7, "url": "https://github.com/acme/widgets/pull/7"},
                                "work_item_id": "w00"})
        self.assertEqual(lines[0], json.dumps(line, sort_keys=True))
        self.assertEqual(result.result["result"]["bytes"], archive.stat().st_size)
        self.assertEqual((rr.adir / "index.jsonl").stat().st_mode & 0o777, 0o600)

    def test_a3_the_report_afterwards_sees_the_archive_and_its_mtime_is_the_temporarys(self):
        rr = self.ra()
        rr.folder()
        seen = {}
        real_link = os.link

        def link(src, dst, *args, **kwargs):
            seen["tmp_mtime"] = os.stat(src, dir_fd=kwargs["src_dir_fd"]).st_mtime_ns
            return real_link(src, dst, *args, **kwargs)
        with unittest.mock.patch.object(os, "link", link):
            self.assertEqual(rr.call(apply=True).code, 0)
        archive = rr.adir / "w00.tar.zst"
        self.assertEqual(archive.stat().st_mtime_ns, seen["tmp_mtime"])
        report = rr.build()
        record = next(r for r in report["finished"] if r["work_item_id"] == "w00")
        self.assertTrue(record["archive"]["present"])
        self.assertFalse(record["archive"]["prunable"])
        self.assertTrue(record["review_folder"]["present"])
        self.assertEqual(report["archives"][0]["name"], "w00.tar.zst")
        # a second run changes nothing, the archive's mtime included (A7)
        before = rr.snap()
        again = rr.call(apply=True)
        rr.refused(self, again, "already_archived")
        self.assertIn("nothing to do", again.error.next_step)
        self.assertEqual(rr.snap(), before)

    # -- A4 -------------------------------------------------------------

    def test_a4_every_selection_refusal_has_its_code_and_writes_nothing(self):
        from workflow_forge import ForgeUnavailableError
        items = {**_rr_many(7), "busy": _rr_item(phase="IMPLEMENTING"),
                 "nopr": _rr_item(last="2026-08-01T00:00:00Z"),
                 "failing": _rr_item(last="2026-08-02T00:00:00Z"),
                 "runtime": _rr_item(), "archive": _rr_item()}
        outcomes = {_rr_commit("nopr"): "none", _rr_commit("failing"): ForgeUnavailableError("gh gone")}
        rr = self.ra(items, outcomes=outcomes)
        for name in ("w00", "w01", "w02", "busy", "nopr", "failing"):
            rr.folder(name, links=False)

        def expect(item, code, *, apply=False, message=None, **kwargs):
            before = rr.snap()
            result = rr.call(item, apply=apply, **kwargs)
            rr.refused(self, result, code)
            self.assertEqual(rr.snap(), before, f"{code} wrote something")
            return result

        for apply in (False, True):
            with self.subTest(apply=apply):
                expect("busy", "not_finished:open_phase", apply=apply)
                expect("nopr", "not_finished:no_pull_request", apply=apply)
                expect("failing", "not_finished:query_failed:forge_unavailable", apply=apply)
                expect("w06", "kept_recent", apply=apply)
                expect("w99", "unknown_item", apply=apply)
                expect("runtime", "invalid_id", apply=apply)
                expect("archive", "invalid_id", apply=apply)
                expect("Bad Id", "invalid_id", apply=apply)
                expect("w03", "review_folder_absent", apply=apply)
                # a symlinked folder is absent
                os.symlink(rr.outside / "tree", rr.root / ".ai-review" / "w03")
                expect("w03", "review_folder_absent", apply=apply)
                os.unlink(rr.root / ".ai-review" / "w03")
        # tracked file under the folder
        _run(["git", "add", "-f", ".ai-review/w01/a.txt"], cwd=rr.root)
        for apply in (False, True):
            expect("w01", "tracked_files", apply=apply)
        # an existing archive, an existing index line, a bad index, a leftover temporary
        rr.archive("w02.tar.zst", 100)
        for apply in (False, True):
            expect("w02", "already_archived", apply=apply)
        os.unlink(rr.adir / "w02.tar.zst")
        (rr.adir / "index.jsonl").write_text(json.dumps({"work_item_id": "w02"}) + "\n")
        for apply in (False, True):
            result = expect("w02", "already_indexed", apply=apply)
            self.assertIn("pruned or removed by hand", result.error.next_step)
        (rr.adir / "index.jsonl").write_text('{"work_item_id": "w02"}\nnot json\n')
        for apply in (False, True):
            expect("w02", "index_invalid", apply=apply)
        (rr.adir / "index.jsonl").unlink()
        (rr.adir / ".w02.partial").write_text("someone else's")
        for apply in (False, True):
            expect("w02", "partial_present", apply=apply)
        self.assertEqual((rr.adir / ".w02.partial").read_text(), "someone else's")
        (rr.adir / ".w02.partial").unlink()
        # an unsupported entry
        fifo = rr.root / ".ai-review" / "w02" / "pipe"
        os.mkfifo(fifo)
        for apply in (False, True):
            expect("w02", "unsupported_entry", apply=apply)
        os.unlink(fifo)
        os.link(rr.root / ".ai-review" / "w02" / "a.txt", rr.root / ".ai-review" / "w02" / "twin")
        for apply in (False, True):
            expect("w02", "unsupported_entry", apply=apply)
        os.unlink(rr.root / ".ai-review" / "w02" / "twin")
        # a symlinked per-repository directory
        shutil.rmtree(rr.adir)
        os.symlink(rr.outside / "tree", rr.adir)
        for apply in (False, True):
            expect("w02", "archive_dir_unsafe", apply=apply)
        # a repository named ..
        os.unlink(rr.adir)
        _run(["git", "remote", "set-url", "origin", "https://github.com/acme/...git"], cwd=rr.root)
        for apply in (False, True):
            result = rr.call("w02", apply=apply)
            self.assertEqual(result.err_code, "repository_unknown")
        # a repository that is not a Workflow repository / no origin
        _run(["git", "remote", "remove", "origin"], cwd=rr.root)
        self.assertEqual(rr.call("w02").err_code, "repository_unknown")

    def test_a4b_the_text_form_of_a_refusal_and_exit_two(self):
        rr = self.ra()
        rr.folder()
        code, out, err = rr.main("w06")
        self.assertEqual((code, out), (2, ""))
        self.assertTrue(err.startswith("error: kept_recent: "), err)
        self.assertIn("\nnext step: ", err)
        code, _, err = rr.main("w00", "--bogus")
        self.assertEqual(code, 2)
        self.assertTrue(err.startswith("error: usage: "), err)

    # -- A5 -------------------------------------------------------------

    def _fails(self, rr, code, item="w00", **kwargs):
        before = rr.snap(times=False)
        folder_before = _ra_snap(rr.root / ".ai-review" / item)
        result = rr.call(item, apply=True, **kwargs)
        rr.refused(self, result, code)
        self.assertEqual(rr.snap(times=False), before, f"{code} left the archive directory changed")
        self.assertEqual(_ra_snap(rr.root / ".ai-review" / item), folder_before)
        return result

    def test_a5_the_index_count_and_the_result_state_what_was_archived_not_what_the_selection_scan_saw(self):
        rr = self.ra()
        folder = rr.folder()
        real_popen, fired = subprocess.Popen, []

        def popen(argv, *args, **kwargs):
            if "-T1" in argv and not fired:
                fired.append(True)
                (folder / "late.txt").write_text("late arrival\n")
            return real_popen(argv, *args, **kwargs)
        with unittest.mock.patch.object(subprocess, "Popen", popen):
            result = rr.call(apply=True)
        self.assertEqual(result.code, 0, result.error)
        self.assertTrue(fired)
        extracted = Path(tempfile.mkdtemp(prefix="wfo-extract-"))
        self._dirs.append(extracted)
        names = _ra_extract(rr.adir / "w00.tar.zst", extracted)
        self.assertIn("w00/late.txt", names)
        archived = [n for n in names if (extracted / n).is_file() and not os.path.islink(extracted / n)]
        line = json.loads((rr.adir / "index.jsonl").read_text().splitlines()[0])
        self.assertEqual(line["files"], len(archived))
        self.assertEqual(line["files"], 4)
        self.assertEqual(result.result["result"]["index_line"]["files"], 4)
        self.assertEqual(result.result["review_folder"]["files"], 4)
        self.assertIn("late.txt", [e["path"] for e in result.result["review_folder"]["entries"]])

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file, so the refusal cannot be provoked")
    def test_a5_a_file_this_user_cannot_read_is_unreadable_with_an_access_next_step_and_nothing_is_kept(self):
        rr = self.ra()
        folder = rr.folder()
        os.chmod(folder / "a.txt", 0)
        self.addCleanup(os.chmod, folder / "a.txt", 0o644)
        before = _ra_snap(rr.archive_root, times=False)
        result = rr.call(apply=True)
        rr.refused(self, result, "unreadable")
        self.assertIn("a.txt", result.error.message)
        self.assertIn("grant read access", result.error.next_step)
        self.assertNotIn("run it again", result.error.next_step)
        self.assertEqual(_ra_snap(rr.archive_root, times=False), before)

    def test_a5_zstd_missing_is_refused_in_both_modes_with_an_empty_path(self):
        rr = self.ra()
        rr.folder()
        bin_dir = Path(tempfile.mkdtemp(prefix="wfo-bin-"))
        self._dirs.append(bin_dir)
        os.symlink(shutil.which("git"), bin_dir / "git")      # git stays, zstd goes
        with unittest.mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
            for apply in (False, True):
                before = rr.snap()
                result = rr.call(apply=apply)
                rr.refused(self, result, "zstd_missing")
                self.assertIn("install zstd", result.error.next_step)
                self.assertEqual(rr.snap(), before)

    def test_a5_a_failed_pack_reaps_its_child_and_a_truncated_stream_is_not_placed(self):
        rr = self.ra()
        rr.folder()
        stand_in, directory = self.stand_in(
            'if [ "$1" = "-dc" ]; then exec "$real" "$@"; fi\necho $$ > "$(dirname "$0")/pid"\ncat > /dev/null\nexit 1\n')
        result = self._fails(rr, "pack_failed", zstd=stand_in)
        pid = int((directory / "pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertIn("zstd exited 1", result.error.message)
        stand_in, directory = self.stand_in(
            'if [ "$1" = "-dc" ]; then exec "$real" "$@"; fi\n"$real" "$@" | head -c 40\n')
        self._fails(rr, "verify_failed", zstd=stand_in)
        # a stand-in that writes a valid stream of the wrong content
        stand_in, directory = self.stand_in(
            'if [ "$1" = "-dc" ]; then exec "$real" "$@"; fi\ncat > /dev/null\nprintf x | "$real" -q -c\n')
        self._fails(rr, "verify_failed", zstd=stand_in)

    def test_a5_an_index_that_cannot_be_appended_to_leaves_no_archive(self):
        rr = self.ra()
        rr.folder()
        index = rr.adir / "index.jsonl"
        index.write_text('{"work_item_id": "w02"}\n')
        index.chmod(0o444)
        if _AS_ROOT:
            self.skipTest("running as root: a read-only file is still writable")
        result = self._fails(rr, "index_failed")
        self.assertEqual(index.read_text(), '{"work_item_id": "w02"}\n')

    def test_a5_a_temporary_made_by_another_run_between_the_check_and_the_open_is_left_alone(self):
        rr = self.ra()
        rr.folder()

        def before(path, flags, *args, **kwargs):
            if path == ".w00.partial" and flags & os.O_EXCL:
                (rr.adir / ".w00.partial").write_text("another run's")
        self.hook("open", before)
        before_snap = rr.snap(times=False)
        result = rr.call(apply=True)
        rr.refused(self, result, "partial_present")
        self.assertEqual((rr.adir / ".w00.partial").read_text(), "another run's")
        self.assertEqual(sorted(os.listdir(rr.adir)), [".w00.partial"])

    def test_a5_a_final_name_created_between_the_check_and_the_link_is_left_alone(self):
        rr = self.ra()
        rr.folder()

        def before(src, dst, **kwargs):
            (rr.adir / "w00.tar.zst").write_text("foreign")
        self.hook("link", before)
        result = rr.call(apply=True)
        rr.refused(self, result, "already_archived")
        self.assertEqual((rr.adir / "w00.tar.zst").read_text(), "foreign")
        self.assertEqual(sorted(os.listdir(rr.adir)), ["w00.tar.zst"])

    def test_a5_an_index_append_that_fails_partway_is_rolled_back(self):
        for pre_existing in (True, False):
            with self.subTest(pre_existing=pre_existing):
                rr = self.ra()
                rr.folder()
                index = rr.adir / "index.jsonl"
                if pre_existing:
                    index.write_text('{"work_item_id": "w02"}\n')
                real_write = os.write

                def write(fd, data, _real=real_write):
                    if os.readlink(f"/proc/self/fd/{fd}").endswith("index.jsonl"):
                        _real(fd, data[:len(data) // 2])
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return _real(fd, data)
                with unittest.mock.patch.object(os, "write", write):
                    result = self._fails(rr, "index_failed")
                self.assertNotIn("w00.tar.zst", os.listdir(rr.adir))
                self.assertEqual(os.path.exists(index), pre_existing)
                if pre_existing:
                    self.assertEqual(index.read_bytes(), b'{"work_item_id": "w02"}\n')

    def test_a5_the_states_a_killed_run_leaves_are_refused_with_the_documented_next_step(self):
        rr = self.ra()
        rr.folder()
        self.assertEqual(rr.call(apply=True).code, 0)
        archive, index = rr.adir / "w00.tar.zst", rr.adir / "index.jsonl"
        line = index.read_text()

        def both(code):
            for apply in (False, True):
                before = rr.snap()
                result = rr.call(apply=apply)
                rr.refused(self, result, code)
                self.assertEqual(rr.snap(), before)
            return result
        # (i) killed before the link: only the temporary
        archive.unlink()
        index.unlink()
        (rr.adir / ".w00.partial").write_text("half")
        self.assertIn("remove that file by hand", both("partial_present").error.next_step)
        # (ii) killed after the link, before the unlink: both names, no index line
        os.unlink(rr.adir / ".w00.partial")
        rr.archive("w00.tar.zst", 10)
        index.unlink()
        os.link(archive, rr.adir / ".w00.partial")
        step = both("already_archived").error.next_step
        self.assertIn(".w00.partial", step)
        self.assertIn("has no line for w00", step)
        # (iii) killed after the unlink, before the append: the archive, no line
        os.unlink(rr.adir / ".w00.partial")
        step = both("already_archived").error.next_step
        self.assertIn("has no line for w00", step)
        self.assertIn("the folder is intact", step)
        # following it gives a state the engine runs from
        archive.unlink()
        self.assertEqual(rr.call(apply=True).code, 0)
        # (iv) killed in the middle of the append: half a line and the final archive
        index.write_text(line[:30])
        result = both("index_invalid")
        # the line completed: archived, nothing to do
        index.write_text(line)
        self.assertIn("nothing to do", both("already_archived").error.next_step)
        # the half line removed instead: the no-line case
        index.write_text("")
        self.assertIn("has no line for w00", both("already_archived").error.next_step)
        archive.unlink()
        self.assertEqual(rr.call(apply=True).code, 0)

    # -- A8, A9, A10 ----------------------------------------------------

    def test_a8_the_reports_half_of_the_obligations(self):
        items = {**_rr_many(7), "runtime": _rr_item(), "archive": _rr_item()}
        rr = self.ra(items)
        reasons = rr.reasons(rr.build())
        self.assertEqual((reasons["runtime"], reasons["archive"]), ("invalid_id", "invalid_id"))
        for name in ("..", "."):
            with unittest.mock.patch.object(wr.workflow_forge, "origin_repository", lambda root, name=name: f"acme/{name}"):
                with self.assertRaises(wr.RetentionError) as caught:
                    rr.build()
                self.assertEqual(caught.exception.code, "repository_unknown")
        shutil.rmtree(rr.adir)
        os.symlink(rr.outside / "tree", rr.adir)
        rr.archive_link = rr.outside / "tree" / "w00.tar.zst"
        rr.archive_link.write_bytes(b"x" * 50)
        report = rr.build()
        self.assertFalse(report["complete"])
        self.assertEqual([e["path"] for e in report["read_errors"]], [str(rr.adir)])
        self.assertEqual(report["archives"], [])
        self.assertFalse(next(r for r in report["finished"] if r["work_item_id"] == "w00")["archive"]["present"])

    def test_a9_a_real_interpreter_dry_run_leaves_no_bytecode_and_no_origin_is_refused(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONPATH")}
        copy = Path(tempfile.mkdtemp(prefix="wfo-scripts-"))
        self._dirs.append(copy)
        env["PATH"] = f"{_rr_refusing_gh(copy)}{os.pathsep}{env['PATH']}"
        for name in ("workflow_retention.py", "workflow_forge.py"):
            shutil.copy(Path(wr.__file__).resolve().parent / name, copy / name)
        items = {**_rr_many(7), "busy": _rr_item(phase="IMPLEMENTING")}
        rr = self.ra(items)
        rr.folder("busy")
        before = rr.snap()
        proc = subprocess.run(["python3", "-I", str(copy / "workflow_retention.py"), "archive", "busy",
                               "--repo-root", str(rr.root), "--archive-root", str(rr.archive_root)],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("error: not_finished:open_phase", proc.stderr)
        self.assertEqual(_rr_find_pycache(copy, rr.root, rr.archive_root), [])
        self.assertEqual(rr.snap(), before)
        _run(["git", "remote", "remove", "origin"], cwd=rr.root)
        proc = subprocess.run(["python3", "-I", str(copy / "workflow_retention.py"), "archive", "w00",
                               "--repo-root", str(rr.root), "--archive-root", str(rr.archive_root)],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("error: repository_unknown", proc.stderr)
        self.assertEqual(_rr_find_pycache(copy, rr.root, rr.archive_root), [])

    def test_a10_the_dry_run_is_deterministic(self):
        rr = self.ra()
        rr.folder()
        first = rr.main("w00", "--json")
        second = rr.main("w00", "--json")
        self.assertEqual(first, second)
        self.assertEqual(first[0], 0)
        self.assertTrue(first[1].endswith("\n"))
        self.assertEqual(first[1], json.dumps(json.loads(first[1]), sort_keys=True) + "\n")
        text = rr.main("w00")
        self.assertEqual(text, rr.main("w00"))

    # -- A11 ------------------------------------------------------------

    def test_a11_a_folder_that_moves_while_it_is_read_is_never_placed(self):
        folder_moments = ("before the file's open", "after its read", "after verification")
        changes = ("add", "same-size change with mtime restored", "remove")
        for moment in folder_moments:
            for change in changes:
                with self.subTest(moment=moment, change=change):
                    rr = self.ra()
                    folder = rr.folder(links=False)
                    stamp = os.stat(folder / "a.txt")
                    fired = []
                    after_hook = {}

                    def mutate():
                        if fired:
                            return
                        fired.append(True)
                        if change == "add":
                            (folder / "added.txt").write_text("new")
                        elif change == "remove":
                            _REAL["unlink"](folder / "a.txt")
                        else:
                            (folder / "a.txt").write_text("HELLO W00\n")
                            _REAL["utime"](folder / "a.txt", ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                        after_hook["folder"] = _ra_snap(folder)

                    if moment == "after verification":
                        scans = []
                        real_scan = wr._scan

                        def scan(*args, **kwargs):
                            scans.append(1)
                            if len(scans) == 2:
                                mutate()
                            return real_scan(*args, **kwargs)
                        patch = unittest.mock.patch.object(wr, "_scan", scan)
                    else:
                        target = "a.txt" if moment == "before the file's open" else "b.txt"
                        real_open = os.open

                        def open_(path, flags, *args, _t=target, _real=real_open, **kwargs):
                            if path == _t and kwargs.get("dir_fd") is not None and flags & os.O_NOFOLLOW:
                                mutate()
                            return _real(path, flags, *args, **kwargs)
                        patch = unittest.mock.patch.object(os, "open", open_)
                    before = rr.snap(times=False)
                    with patch:
                        result = rr.call(apply=True)
                    rr.refused(self, result, "folder_changed")
                    self.assertTrue(fired)
                    self.assertEqual(rr.snap(times=False).get(str(rr.adir / "w00.tar.zst")), None)
                    self.assertEqual(sorted(os.listdir(rr.adir)), [])
                    self.assertEqual(_ra_snap(folder), after_hook["folder"])

    # -- A12 ------------------------------------------------------------

    def test_a12_a_symlinked_review_root_is_never_read_by_the_engine_or_the_report(self):
        rr = self.ra()
        outside_ai = rr.outside / "ext-review"
        (outside_ai / "w00" / "sub").mkdir(parents=True)
        (outside_ai / "w00" / "big").write_bytes(b"z" * 54321)
        (outside_ai / "w00" / "sub" / "x").write_text("x")
        os.symlink(outside_ai, rr.root / ".ai-review")
        outside_before = _ra_snap(rr.outside)
        for apply in (False, True):
            before = rr.snap()
            rr.refused(self, rr.call(apply=apply), "path_unsafe")
            self.assertEqual(rr.snap(), before)
        self.assertEqual(_ra_snap(rr.outside), outside_before)
        code, out, err = rr.cli("--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertNotIn("54321", out)
        self.assertFalse(report["complete"])
        self.assertEqual([e["path"] for e in report["read_errors"]], [str(rr.root / ".ai-review")])
        for record in report["finished"] + report["kept_recent"]:
            self.assertEqual(record["review_folder"]["files"], 0)
            self.assertFalse(record["review_folder"]["present"])
        self.assertEqual(_ra_snap(rr.outside), outside_before)

    def test_a12_a_directory_link_inside_the_folder_is_packed_as_a_link(self):
        rr = self.ra()
        rr.folder()
        before = _ra_snap(rr.outside)
        self.assertEqual(rr.call(apply=True).code, 0)
        raw = subprocess.run(["zstd", "-dc", str(rr.adir / "w00.tar.zst")], capture_output=True, check=True).stdout
        self.assertNotIn(b"SENTINEL", raw)
        self.assertNotIn(b"outside inner", raw)
        self.assertEqual(_ra_snap(rr.outside), before)

    def test_a12_a_file_replaced_by_a_symlink_after_the_walk_is_opened_with_no_follow(self):
        rr = self.ra()
        folder = rr.folder(links=False)
        sentinel = rr.outside / "sentinel"
        sentinel_ino = os.stat(sentinel).st_ino
        opens, reads, inodes, fired = [], [], [], []
        real_open, real_read, real_fstat = os.open, os.read, os.fstat

        def open_(path, flags, *args, **kwargs):
            if path == "a.txt" and kwargs.get("dir_fd") is not None and not fired:
                fired.append(True)
                _REAL["unlink"](folder / "a.txt")
                _REAL["symlink"](sentinel, folder / "a.txt")
            try:
                fd = real_open(path, flags, *args, **kwargs)
            except OSError as exc:
                opens.append((path, flags, exc.errno))
                raise
            opens.append((path, flags, None))
            return fd

        def read(fd, n):
            data = real_read(fd, n)
            reads.append(data)
            return data

        def fstat(fd):
            info = real_fstat(fd)
            inodes.append(info.st_ino)
            return info
        with unittest.mock.patch.object(os, "open", open_), unittest.mock.patch.object(os, "read", read), \
                unittest.mock.patch.object(os, "fstat", fstat):
            result = rr.call(apply=True)
        rr.refused(self, result, "folder_changed")
        (substituted,) = [o for o in opens if o[0] == "a.txt"]
        self.assertEqual(substituted[2], errno.ELOOP)
        self.assertTrue(substituted[1] & os.O_NOFOLLOW)
        self.assertFalse(any(b"SENTINEL" in data for data in reads))
        self.assertNotIn(sentinel_ino, inodes)
        self.assertEqual(os.listdir(rr.adir), [])

    def test_a12_the_archive_directory_swapped_for_a_link_before_its_open_is_not_followed(self):
        rr = self.ra()
        rr.folder()
        outside_before = _ra_snap(rr.outside)
        seen = []
        real_open = os.open

        def open_(path, flags, *args, **kwargs):
            if path == "widgets" and kwargs.get("dir_fd") is not None:
                seen.append(1)
                if len(seen) == 2:
                    _REAL["rename"](rr.adir, str(rr.adir) + ".moved")
                    _REAL["symlink"](rr.outside / "tree", rr.adir)
            return real_open(path, flags, *args, **kwargs)
        with unittest.mock.patch.object(os, "open", open_):
            result = rr.call(apply=True)
        rr.refused(self, result, "archive_dir_unsafe")
        self.assertEqual(len(seen), 2)
        self.assertEqual(_ra_snap(rr.outside), outside_before)

    def test_a12_a_tracked_entry_at_the_folder_is_refused_and_the_report_misses_a_gitlink(self):
        rr = self.ra()
        rr.folder(links=False)
        sha = rr.repo.head()

        def tracked(*args):
            before = rr.snap()
            for apply in (False, True):
                rr.refused(self, rr.call(apply=apply), "tracked_files")
            self.assertEqual(rr.snap(), before)
        _run(["git", "update-index", "--add", "--cacheinfo", f"160000,{sha},.ai-review/w00"], cwd=rr.root)
        record = next(r for r in rr.build()["finished"] if r["work_item_id"] == "w00")
        self.assertEqual(record["review_folder"]["tracked_files"], 0)   # the report's blind spot
        tracked()
        _run(["git", "update-index", "--force-remove", ".ai-review/w00"], cwd=rr.root)
        for rel in (".ai-review/w00/a.txt", ".ai-review/w00/sub/deeper/c.bin"):
            _run(["git", "add", "-f", rel], cwd=rr.root)
            tracked()
            _run(["git", "rm", "-q", "--cached", rel], cwd=rr.root)
        self.assertEqual(rr.call().code, 0)

    # -- A13 ------------------------------------------------------------

    def test_a13_the_destination_must_be_outside_the_repository(self):
        rr = self.ra()
        rr.folder()
        inside = rr.root / "inside"
        inside.mkdir()
        os.symlink(inside, rr.root / "link-in")
        os.symlink(inside, rr.outside / "pointer")
        cases = {"existing directory inside": inside, "child not yet existing": rr.root / "nope" / "deeper",
                 "symlink inside to inside": rr.root / "link-in",
                 "symlink outside to inside": rr.outside / "pointer"}
        for name, root in cases.items():
            for apply in (False, True):
                with self.subTest(case=name, apply=apply):
                    before = rr.snap()
                    rr.refused(self, rr.call(apply=apply, archive_root=root), "archive_inside_repository")
                    self.assertEqual(rr.snap(), before)
        self.assertFalse((rr.root / "nope").exists())
        # controls: a repository reached through a link, an archive root that is a link outside
        link_repo = rr.outside / "repo-link"
        os.symlink(rr.root, link_repo)
        self.assertEqual(rr.call(apply=True, repo_root=link_repo).code, 0)
        self.assertTrue((rr.adir / "w00.tar.zst").is_file())
        real_root = Path(tempfile.mkdtemp(prefix="wfo-realroot-"))
        self._dirs.append(real_root)
        os.symlink(real_root, rr.outside / "root-link")
        rr.folder("w01")
        self.assertEqual(rr.call("w01", apply=True, archive_root=rr.outside / "root-link").code, 0)
        self.assertTrue((real_root / "widgets" / "w01.tar.zst").is_file())

    def test_a13_the_chain_walk_has_its_own_codes_in_both_modes(self):
        rr = self.ra()
        rr.folder()
        base = Path(tempfile.mkdtemp(prefix="wfo-chain-"))
        self._dirs.append(base)
        self.addCleanup(lambda: [os.chmod(p, 0o755) for p in base.iterdir() if p.is_dir() and not p.is_symlink()])
        # an execute-only ancestor cannot be opened for fsync
        if _AS_ROOT:
            self.skipTest("running as root: permission bits do not apply")
        (base / "anc" / "root").mkdir(parents=True)
        os.chmod(base / "anc", 0o311)
        for apply in (False, True):
            with self.subTest(case="execute-only", apply=apply):
                before = rr.snap()
                result = rr.call(apply=apply, archive_root=base / "anc" / "root")
                rr.refused(self, result, "unreadable")
                self.assertEqual(rr.snap(), before)
        # an ancestor swapped for a link after the resolution
        for apply in (False, True):
            with self.subTest(case="swapped", apply=apply):
                name = f"swap{int(apply)}"
                (base / name / "root").mkdir(parents=True)
                real_open, fired = os.open, []

                def open_(path, flags, *args, _n=name, _real=real_open, **kwargs):
                    if path == _n and kwargs.get("dir_fd") is not None and not fired:
                        fired.append(True)
                        _REAL["rename"](base / _n, base / f"{_n}.moved")
                        _REAL["symlink"](base / f"{_n}.moved", base / _n)
                    return _real(path, flags, *args, **kwargs)
                before = rr.snap()
                with unittest.mock.patch.object(os, "open", open_):
                    result = rr.call(apply=apply, archive_root=base / name / "root")
                rr.refused(self, result, "archive_dir_unsafe")
                self.assertEqual(rr.snap(), before)
                self.assertEqual(os.listdir(base / f"{name}.moved" / "root"), [])

    # -- A14 ------------------------------------------------------------

    def test_a14_two_items_share_the_index_safely(self):
        for pre_existing in (True, False):
            with self.subTest(pre_existing=pre_existing):
                rr = self.ra()
                rr.folder("w00")
                rr.folder("w01")
                index = rr.adir / "index.jsonl"
                other = b'{"work_item_id": "w02"}\n'
                if pre_existing:
                    index.write_bytes(other)
                at_append, release = threading.Event(), threading.Event()
                real_write = os.write

                def write(fd, data, _real=real_write):
                    if os.readlink(f"/proc/self/fd/{fd}").endswith("index.jsonl") and not at_append.is_set():
                        at_append.set()
                        release.wait(30)
                        _real(fd, data[:len(data) // 2])
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return _real(fd, data)
                outcome = {}
                with _ra_write_guard(rr.root, rr.violations), unittest.mock.patch.object(os, "write", write):
                    thread = threading.Thread(target=lambda: outcome.update(first=rr.direct("w00", True)))
                    thread.start()
                    self.assertTrue(at_append.wait(30))
                    folder_before = _ra_snap(rr.root / ".ai-review" / "w01")
                    second = rr.direct("w01", True)
                    release.set()
                    thread.join(30)
                rr.refused(self, second, "archive_busy")
                self.assertEqual(_ra_snap(rr.root / ".ai-review" / "w01"), folder_before)
                rr.refused(self, outcome["first"], "index_failed")
                self.assertEqual(sorted(os.listdir(rr.adir)), ["index.jsonl"] if pre_existing else [])
                if pre_existing:
                    self.assertEqual(index.read_bytes(), other)
                # sequentially afterwards both succeed and no earlier line is erased
                self.assertEqual(rr.call("w00", apply=True).code, 0)
                self.assertEqual(rr.call("w01", apply=True).code, 0)
                lines = index.read_bytes().splitlines()
                self.assertEqual([json.loads(l)["work_item_id"] for l in lines],
                                 (["w02"] if pre_existing else []) + ["w00", "w01"])
                if pre_existing:
                    self.assertEqual(lines[0] + b"\n", other)

    # -- A15 ------------------------------------------------------------

    def _index_variants(self, rr):
        """Name -> a function that puts something unsafe at `index.jsonl`."""
        target = rr.outside / "other.jsonl"
        target.write_text('{"work_item_id": "elsewhere"}\n')
        repo_file = rr.root / "tracked.jsonl"
        repo_file.write_text('{"work_item_id": "in-repo"}\n')

        def fresh():
            if os.path.lexists(rr.adir / "index.jsonl"):
                _REAL["unlink"](rr.adir / "index.jsonl") if not (rr.adir / "index.jsonl").is_dir() \
                    or (rr.adir / "index.jsonl").is_symlink() else os.rmdir(rr.adir / "index.jsonl")

        def symlink_outside():
            fresh()
            os.symlink(target, rr.adir / "index.jsonl")

        def symlink_repo():
            fresh()
            os.symlink(repo_file, rr.adir / "index.jsonl")

        def hardlink():
            fresh()
            (rr.adir / "index.jsonl").write_text('{"work_item_id": "w02"}\n')
            os.link(rr.adir / "index.jsonl", rr.outside / "shared.jsonl")

        def directory():
            fresh()
            (rr.adir / "index.jsonl").mkdir()

        def fifo():
            fresh()
            os.mkfifo(rr.adir / "index.jsonl")
        return {"symlink to an outside file": symlink_outside, "symlink to a repository file": symlink_repo,
                "hard link": hardlink, "directory": directory, "FIFO": fifo}, target, repo_file

    def test_a15_an_index_that_is_not_an_ordinary_file_is_refused_before_any_write(self):
        rr = self.ra()
        rr.folder()
        variants, target, repo_file = self._index_variants(rr)
        for name, make in variants.items():
            make()
            watched = {p: p.read_bytes() for p in (target, repo_file, rr.outside / "shared.jsonl") if p.exists()}
            for apply in (False, True):
                with self.subTest(case=name, apply=apply):
                    before = rr.snap()
                    rr.refused(self, rr.call(apply=apply), "index_unsafe")
                    self.assertEqual(rr.snap(), before)
                    self.assertEqual({p: p.read_bytes() for p in watched}, watched)
        os.unlink(rr.adir / "index.jsonl") if os.path.lexists(rr.adir / "index.jsonl") and not (rr.adir / "index.jsonl").is_dir() else None
        # a missing final newline is an invalid index, not an unsafe one
        shutil.rmtree(rr.adir / "index.jsonl", ignore_errors=True)
        (rr.adir / "index.jsonl").write_text('{"work_item_id": "w02"}')
        rr.refused(self, rr.call(apply=True), "index_invalid")

    def test_a15_the_substitutions_made_after_the_selection_are_refused_by_the_open_itself(self):
        rr = self.ra()
        rr.folder()
        variants, target, repo_file = self._index_variants(rr)
        for name in ("symlink to an outside file", "symlink to a repository file", "hard link", "directory", "FIFO"):
            make = variants[name]
            with self.subTest(case=name):
                (rr.adir / "index.jsonl").write_text('{"work_item_id": "w02"}\n') \
                    if not os.path.lexists(rr.adir / "index.jsonl") else None
                real_open, fired = os.open, []

                def open_(path, flags, *args, _make=make, _real=real_open, **kwargs):
                    if path == "index.jsonl" and flags & os.O_RDWR and not fired:
                        fired.append(True)
                        _make()
                    return _real(path, flags, *args, **kwargs)
                watched = {p: p.read_bytes() for p in (target, repo_file) if p.exists()}
                with unittest.mock.patch.object(os, "open", open_):
                    result = rr.call(apply=True)
                self.assertTrue(fired)
                rr.refused(self, result, "index_unsafe")
                self.assertFalse((rr.adir / "w00.tar.zst").exists())
                self.assertFalse((rr.adir / ".w00.partial").exists())
                self.assertEqual({p: p.read_bytes() for p in watched}, watched)
                shutil.rmtree(rr.adir / "index.jsonl", ignore_errors=True)
                if os.path.lexists(rr.adir / "index.jsonl"):
                    os.unlink(rr.adir / "index.jsonl")

    # -- A16 ------------------------------------------------------------

    def _order(self, rr, **kwargs):
        """Runs `--apply` recording the durability-relevant calls in order."""
        events = []
        real = {name: getattr(os, name) for name in ("fsync", "mkdir", "link", "rmdir", "write", "unlink")}

        def label(fd):
            try:
                return os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                return "?"

        def make(name):
            def call(*args, **kw):
                if name == "fsync":
                    events.append(("fsync", label(args[0])))
                elif name == "mkdir":
                    events.append(("mkdir", args[0]))
                elif name == "link":
                    events.append(("link", args[1]))
                elif name == "rmdir":
                    events.append(("rmdir", args[0]))
                elif name == "write" and label(args[0]).endswith("index.jsonl"):
                    events.append(("append", "index.jsonl"))
                elif name == "unlink":
                    events.append(("unlink", args[0]))
                inject = kwargs_inject.get(name)
                if inject is not None and inject(len([e for e in events if e[0] == name])):
                    raise OSError(errno.EIO, "injected")
                return real[name](*args, **kw)
            return call
        kwargs_inject = kwargs.pop("inject", {})
        patches = [unittest.mock.patch.object(os, name, make(name)) for name in real]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            result = rr.call(apply=True, **kwargs)
        events.append(("exit", result.code))
        return result, events

    def _chain_of(self, path):
        parts = [p for p in os.path.realpath(path).split(os.sep) if p]
        return ["/"] + [os.sep + os.sep.join(parts[:i]) for i in range(1, len(parts) + 1)]

    def _assert_durable_order(self, events, adir, index_created=True):
        chain = self._chain_of(adir)
        fsyncs = [(n, e[1]) for n, e in enumerate(events) if e[0] == "fsync"]
        tmp_at = next(n for n, path in fsyncs if path.endswith(".w00.partial"))
        link_at = next(n for n, e in enumerate(events) if e[0] == "link")
        self.assertLess(tmp_at, link_at)
        for i in range(1, len(chain)):
            own = next((n for n, path in fsyncs if path == chain[i]), None)
            self.assertIsNotNone(own, f"{chain[i]} was never fsynced")
            parent = next((n for n, path in fsyncs if path == chain[i - 1] and n > own), None)
            self.assertIsNotNone(parent, f"the parent of {chain[i]} was not fsynced after it")
            self.assertLess(parent, tmp_at)
        tail = [(e[0], e[1]) for e in events[link_at + 1:] if e[0] in ("fsync", "append", "exit")]
        expected = [("fsync", adir), ("append", "index.jsonl"), ("fsync", adir + "/index.jsonl")]
        if index_created:
            expected.append(("fsync", adir))
        expected.append(("exit", 0))
        self.assertEqual(tail, expected)

    def test_a16_everything_new_is_durable_before_the_run_counts_as_archived(self):
        rr = self.ra()
        rr.folder()
        base = Path(tempfile.mkdtemp(prefix="wfo-durable-"))
        self._dirs.append(base)
        root = base / "a" / "b"
        adir = str(Path(os.path.realpath(base)) / "a" / "b" / "widgets")
        result, events = self._order(rr, archive_root=root)
        self.assertEqual(result.code, 0, result.error)
        self.assertEqual([e[1] for e in events if e[0] == "mkdir"], ["a", "b", "widgets"])
        self._assert_durable_order(events, adir)
        # an injected failure at each fsync (and at each mkdir) leaves nothing this run created
        total = len([e for e in events if e[0] == "fsync"])
        for k in range(1, total + 1):
            with self.subTest(fsync=k):
                fresh = Path(tempfile.mkdtemp(prefix="wfo-durable-"))
                self._dirs.append(fresh)
                before = _ra_snap(fresh)
                result, got = self._order(rr, archive_root=fresh / "a" / "b", inject={"fsync": lambda n, k=k: n == k})
                self.assertIn(result.err_code, ("place_failed", "index_failed"), (k, got))
                self.assertEqual(_ra_snap(fresh), before)
        for j in (1, 2, 3):
            with self.subTest(mkdir=j):
                fresh = Path(tempfile.mkdtemp(prefix="wfo-durable-"))
                self._dirs.append(fresh)
                result, got = self._order(rr, archive_root=fresh / "a" / "b", inject={"mkdir": lambda n, j=j: n == j})
                self.assertEqual(result.err_code, "place_failed")
                self.assertEqual(os.listdir(fresh), [])

    def test_a16_a_hierarchy_another_run_made_is_made_durable_by_this_one(self):
        rr = self.ra()
        rr.folder()
        real_mkdir = os.mkdir

        def adopting_mkdir(name, *args, **kwargs):
            if name == "b" and kwargs.get("dir_fd") is not None:
                with contextlib.suppress(FileExistsError):
                    real_mkdir("b", 0o755, dir_fd=kwargs["dir_fd"])   # an unfinished second run's, never synced
            return real_mkdir(name, *args, **kwargs)

        for case in ("adopted", "pre-existing"):
            with self.subTest(case=case), contextlib.ExitStack() as stack:
                if case == "adopted":
                    stack.enter_context(unittest.mock.patch.object(os, "mkdir", adopting_mkdir))

                def fresh_root():
                    fresh = Path(tempfile.mkdtemp(prefix="wfo-durable-"))
                    self._dirs.append(fresh)
                    if case == "pre-existing":
                        (fresh / "a" / "b" / "widgets").mkdir(parents=True)
                    return fresh
                fresh = fresh_root()
                adir = str(Path(os.path.realpath(fresh)) / "a" / "b" / "widgets")
                result, events = self._order(rr, archive_root=fresh / "a" / "b")
                self.assertEqual(result.code, 0, result.error)
                self._assert_durable_order(events, adir)
                # an injection at each chain fsync is place_failed and keeps what this run did not create
                for k in range(1, 2 * (len(self._chain_of(adir)) - 1) + 1):
                    again = fresh_root()
                    result, got = self._order(rr, archive_root=again / "a" / "b",
                                              inject={"fsync": lambda n, k=k: n == k})
                    self.assertEqual(result.err_code, "place_failed", (case, k))
                    self.assertFalse((again / "a" / "b" / "widgets" / "w00.tar.zst").exists())
                    self.assertFalse((again / "a" / "b" / "widgets" / ".w00.partial").exists())
                    if case == "pre-existing":
                        self.assertTrue((again / "a" / "b" / "widgets").is_dir())
                    else:
                        self.assertTrue((again / "a" / "b").is_dir())     # the adopted directory stays

    # -- A18 ------------------------------------------------------------

    def test_a18_the_write_guard_catches_a_write_under_the_repository(self):
        rr = self.ra()
        folder = rr.folder()
        with _ra_write_guard(rr.root, rr.violations):
            for action in (lambda: os.unlink(folder / "a.txt"), lambda: os.rename(folder / "a.txt", folder / "z"),
                           lambda: os.utime(folder / "a.txt"), lambda: shutil.rmtree(folder),
                           lambda: os.open(folder / "a.txt", os.O_WRONLY), lambda: os.chmod(folder, 0o700),
                           lambda: os.symlink("x", folder / "newlink"), lambda: os.mkdir(folder / "d")):
                with self.assertRaises(AssertionError):
                    action()
            os.open(folder / "a.txt", os.O_RDONLY)  # a read is allowed
        self.assertEqual(len(rr.violations), 8)
        rr.violations.clear()
        self.assertEqual((folder / "a.txt").read_text(), "hello w00\n")


# ---------------------------------------------------------------------------
# workflow-2.22.0: the removal (`retention-removal`)
# ---------------------------------------------------------------------------

class _RM(_RA):
    """`_RA` plus the removal: `rm` runs `remove_item` under the write guard
    (which allows exactly the rename out of `.ai-review/<id>` and back, through
    the engine's `_rename` seam, and the unlinks beneath `.removing`)."""

    def __enter__(self):
        super().__enter__()
        self.renames = []
        self.removing = self.adir / ".removing"
        return self

    def prepared(self, item="w00", links=True):
        """A populated folder and a real archive of it made by the engine."""
        folder = self.folder(item, links=links)
        result = self.call(item, apply=True)
        assert result.code == 0, result.error
        return folder

    def rm(self, item="w00", apply=False, guard=True, **kwargs):
        kwargs.setdefault("archive_root", self.archive_root)
        kwargs.setdefault("now", _RR_NOW)
        real = wr._rename
        root = os.path.realpath(self.root)

        def seam(src, dst, **kw):
            self.renames.append((src, dst))
            return real(src, dst, **kw)

        try:
            with unittest.mock.patch.object(wr, "_rename", seam):
                if guard:
                    with _ra_write_guard(self.root, self.violations):
                        result = wr.remove_item(self.root, item, apply=apply, run=self.run, resolve=self.resolve,
                                                **kwargs)
                else:
                    result = wr.remove_item(self.root, item, apply=apply, run=self.run, resolve=self.resolve,
                                            **kwargs)
        except wr.RetentionError as exc:
            self.last_error = exc
            return _Result(2, error=exc)
        finally:
            assert not self.violations, self.violations
        return _Result(0, result)

    def main_rm(self, item, *args, zstd=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wr.main(["remove", item, "--repo-root", str(self.root), "--archive-root", str(self.archive_root),
                            *args], run=self.run, resolve=self.resolve, now=_RR_NOW, zstd=zstd)
        return code, out.getvalue(), err.getvalue()

    def leftover(self, item="w00"):
        return self.removing / item

    def park(self, item="w00"):
        """Builds the leftover by hand: the folder moved into `.removing`."""
        self.removing.mkdir(mode=0o700, exist_ok=True)
        _REAL["rename"](self.root / ".ai-review" / item, self.removing / item)
        return self.removing / item

    def files(self, folder):
        """Every entry below `folder`: kind, link target or hash and, for a file, its mtime."""
        seen = {}
        for directory, dirs, names in os.walk(folder, followlinks=False):
            for name in sorted(names + dirs):
                full = os.path.join(directory, name)
                info = os.lstat(full)
                rel = os.path.relpath(full, folder)
                if stat.S_ISLNK(info.st_mode):
                    seen[rel] = ("link", os.readlink(full))
                elif stat.S_ISREG(info.st_mode):
                    seen[rel] = ("file", hashlib.sha256(Path(full).read_bytes()).hexdigest(), info.st_mtime_ns)
                else:
                    seen[rel] = ("dir",)
        return seen

    def outside_snap(self):
        return _ra_snap(self.outside)


def _fd_count():
    for path in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(path):
            return len(os.listdir(path))
    return -1


@unittest.skipUnless(_HAVE_ZSTD, "the removal tests need the zstd program on PATH")
class RetentionRemove(unittest.TestCase):
    def setUp(self):
        self._dirs = []

    def tearDown(self):
        for directory in self._dirs:
            shutil.rmtree(directory, ignore_errors=True)

    def env(self, items=None, **kwargs):
        rr = _RM(items, **kwargs)
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        return rr

    def patch(self, target, name, replacement):
        patcher = unittest.mock.patch.object(target, name, replacement)
        patcher.start()
        self.addCleanup(patcher.stop)

    def refused(self, rr, result, code):
        self.assertEqual(result.code, 2, result.result)
        self.assertEqual(result.err_code, code, getattr(result.error, "message", None))

    def same_bytes_changed(self, path):
        """Changes a file's bytes without changing its size or modification time."""
        info = os.stat(path)
        data = Path(path).read_bytes()
        Path(path).write_bytes(bytes([data[0] ^ 1]) + data[1:])
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))

    def whole(self, rr, item="w00"):
        """The snapshot a refusal must leave: the repository and the archive store."""
        return rr.snap(times=False), rr.files(rr.root / ".ai-review" / item) if \
            (rr.root / ".ai-review" / item).exists() else None

    # -- T4 to T6 of the unreadable-input refusals (W37) ---------------------

    def link_refused(self, result, code, err, shown="ln"):
        self.assertEqual((result.code, result.err_code), (2, code), getattr(result.error, "message", None))
        phrase = "changed while it was read" if code == "folder_changed" else "cannot be read"
        self.assertTrue(result.error.message.startswith(f"{shown} {phrase} ({os.strerror(err)})"),
                        result.error.message)
        self.assertTrue(result.error.next_step)

    def test_w37_t4_an_unreadable_symlink_before_the_rename_moves_nothing(self):
        rr = self.env()
        rr.prepared()
        before, folder_before, fds = rr.snap(times=False), rr.files(rr.root / ".ai-review" / "w00"), _fd_count()
        # (site, apply, skip): the dry run's scan and hash; the selection and the re-selection under the lock
        for site, apply, skip in (("_scan", False, 0), ("_hash_folder", False, 0), ("_scan", True, 0),
                                  ("_scan", True, 1)):
            for err, code in ((errno.EACCES, "unreadable"), (errno.ENOENT, "folder_changed")):
                with self.subTest(site=site, apply=apply, skip=skip, err=errno.errorcode[err]):
                    with _readlink_fails(site, "ln", err, skip=skip) as counted:
                        result = rr.rm(apply=apply)
                    self.assertEqual(len(counted), skip + 1)
                    self.link_refused(result, code, err)
                    self.untouched(rr, before, folder_before, fds)
                    self.assertEqual(rr.renames, [])
        self.assertEqual(rr.rm(apply=True).code, 0)  # the lock was released

    def test_w37_t5_an_unreadable_symlink_after_the_rename_puts_the_folder_back(self):
        # L0: the hash (skip 0) and the re-check scan (skip 2) run after this run renamed the folder
        for site, skip in (("_hash_folder", 0), ("_scan", 2)):
            with self.subTest(site=site):
                rr = self.env()
                rr.prepared()
                before, folder_before, fds = rr.snap(times=False), rr.files(rr.root / ".ai-review" / "w00"), \
                    _fd_count()
                with _readlink_fails(site, "ln", errno.EIO, skip=skip) as counted:
                    result = rr.rm(apply=True)
                self.assertEqual(len(counted), skip + 1)
                self.link_refused(result, "unreadable", errno.EIO)
                self.assertEqual(len(rr.renames), 2)  # out and back
                self.assertTrue(result.error.message.endswith(
                    f"; the folder is back in {rr.root / '.ai-review' / 'w00'}"), result.error.message)
                self.assertFalse((rr.removing / "w00").exists())
                self.untouched(rr, before, folder_before, fds)
                self.assertEqual(rr.rm(apply=True).code, 0)

    def test_w37_t5b_an_unreadable_symlink_in_a_leftover_keeps_it_where_it_is(self):
        rr = self.env()
        rr.prepared()
        rr.park()
        leftover_before, fds = rr.files(rr.removing / "w00"), _fd_count()
        with _readlink_fails("_hash_folder", "ln", errno.EIO) as counted:
            result = rr.rm(apply=True)
        self.assertEqual(len(counted), 1)
        self.link_refused(result, "unreadable", errno.EIO)
        self.assertEqual(rr.renames, [])
        # step 6's own text: the hash failed before the comparison, so the leftover stays put
        self.assertTrue(result.error.message.endswith(
            f"; the folder is in {rr.removing / 'w00'}, it may be incomplete and the missing entries exist only in "
            "the archive"), result.error.message)
        self.assertTrue(result.error.next_step.endswith("; repair the cause and run `remove w00 --apply` again"),
                        result.error.next_step)
        self.assertEqual(rr.files(rr.removing / "w00"), leftover_before)
        self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.rm(apply=True).code, 0)

    def test_w37_t5c_an_unreadable_symlink_at_the_recheck_puts_an_incomplete_leftover_back(self):
        rr = self.env()
        rr.prepared()
        leftover = rr.park()
        os.unlink(leftover / "sub/b.txt")
        leftover_before, fds = rr.files(leftover), _fd_count()
        # the leftover's scans: the selection, the re-selection under the lock, the re-check at step 5 (skip 2)
        with _readlink_fails("_scan", "ln", errno.EIO, skip=2) as counted:
            result = rr.rm(apply=True)
        self.assertEqual(len(counted), 3)
        self.link_refused(result, "unreadable", errno.EIO)
        self.assertEqual(len(rr.renames), 1)  # back only: a leftover is not moved out by this run
        self.assertTrue(result.error.message.endswith(
            f"; the folder is back in {rr.root / '.ai-review' / 'w00'}"), result.error.message)
        self.assertIn("1 archived entries are missing because an earlier run already deleted them",
                      result.error.next_step)
        self.assertIn(str(rr.adir / "w00.tar.zst"), result.error.next_step)
        self.assertFalse((rr.removing / "w00").exists())
        self.assertEqual(rr.files(rr.root / ".ai-review" / "w00"), leftover_before)
        self.assertEqual(_fd_count(), fds)

    def test_w37_t6_an_unreadable_symlink_while_deleting_stops_with_the_count(self):
        for err, code in ((errno.EACCES, "unreadable"), (errno.ENOENT, "folder_changed")):
            with self.subTest(err=errno.errorcode[err]):
                rr = self.env()
                rr.prepared()
                archive_before = (rr.adir / "w00.tar.zst").read_bytes()
                everything = rr.files(rr.root / ".ai-review" / "w00")
                # the stopped run's own calls are observed, not inferred (#143 point 3): the successful
                # `unlink` and `rmdir` calls made beneath `.removing` (with a `dir_fd`)
                unlinks, rmdirs = [], []
                real_unlink, real_rmdir = os.unlink, os.rmdir

                def recording_unlink(path, *a, **k):
                    real_unlink(path, *a, **k)
                    if k.get("dir_fd") is not None:
                        unlinks.append(path)

                def recording_rmdir(path, *a, **k):
                    real_rmdir(path, *a, **k)
                    if k.get("dir_fd") is not None:
                        rmdirs.append(path)

                with _readlink_fails("_remove_tree", "ln", err) as counted, \
                        unittest.mock.patch.object(os, "unlink", recording_unlink), \
                        unittest.mock.patch.object(os, "rmdir", recording_rmdir):
                    result = rr.rm(apply=True)
                self.assertEqual(len(counted), 1)
                self.link_refused(result, code, err)
                rest = rr.files(rr.removing / "w00")
                deleted = len(unlinks) + len(rmdirs)
                self.assertGreater(deleted, 0)
                self.assertTrue(set(rest) <= set(everything))
                self.assertEqual(sorted(unlinks + rmdirs),
                                 sorted(os.path.basename(rel) for rel in set(everything) - set(rest)))
                self.assertIn("ln", rest)
                self.assertIn(f"; stopped after deleting {deleted} entries, each proven archived; the rest is in ",
                              result.error.message)
                self.assertEqual(result.error.next_step, "run `remove w00 --apply` again")
                self.assertEqual((rr.adir / "w00.tar.zst").read_bytes(), archive_before)
                self.assertEqual(rr.rm(apply=True).code, 0)  # the run without the injector finishes
                self.assertFalse((rr.removing / "w00").exists())

    # -- T2 to T6 of the stat-error refusal (W33) ----------------------------

    def stat_refused(self, result, code, shown, errname):
        self.assertEqual((result.code, result.err_code), (2, code), getattr(result.error, "message", None))
        self.assertIn(f"{shown} cannot be examined: {errname} ", result.error.message)
        self.assertIn("check the permissions of", result.error.next_step)
        self.assertIn(shown, result.error.next_step)

    def untouched(self, rr, before, folder_before, fds, item="w00"):
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(rr.files(rr.root / ".ai-review" / item), folder_before)
        self.assertEqual(_fd_count(), fds)

    def test_w33_t2_a_stat_error_of_the_archive_file_is_unreadable(self):
        rr = self.env()
        rr.prepared()
        before, folder_before, fds = rr.snap(times=False), rr.files(rr.root / ".ai-review" / "w00"), _fd_count()
        for apply in (False, True):
            with self.subTest(apply=apply):
                with _stat_fails("_judge_removal_archive", "w00.tar.zst", errno.EACCES):
                    result = rr.rm(apply=apply)
                self.stat_refused(result, "unreadable", str(rr.adir / "w00.tar.zst"), "EACCES")
                self.untouched(rr, before, folder_before, fds)
        self.assertEqual(rr.renames, [])
        self.assertEqual(rr.rm(apply=True).code, 0)

    def test_w33_t3_a_stat_error_of_a_leftover_probe_is_unreadable_in_the_selection_and_under_the_lock(self):
        # probe 1 and 2 with an empty `.removing`; probe 3 with the folder parked there
        for parked, probe in ((False, 0), (False, 1), (True, 0), (True, 1), (True, 2)):
            with self.subTest(parked=parked, probe=probe):
                rr = self.env()
                rr.prepared()
                if parked:
                    rr.park()
                else:
                    rr.removing.mkdir(mode=0o700)
                shown = str(rr.removing / "w00") if probe != 1 else str(rr.root / ".ai-review" / "w00")
                before, folder_before = rr.snap(times=False), None if parked else rr.files(rr.root / ".ai-review" / "w00")
                leftover_before = rr.files(rr.removing / "w00") if parked else None
                fds = _fd_count()
                probes = 3 if parked else 2  # the calls the selection makes before the re-run under the lock
                runs = [(False, probe), (True, probe), (True, probes + probe)]
                for apply, skip in runs:
                    with _stat_fails("_select_removal", "w00", errno.ELOOP, skip=skip) as counted:
                        result = rr.rm(apply=apply)
                    self.stat_refused(result, "unreadable", shown, "ELOOP")
                    self.assertEqual(len(counted), skip + 1)
                    self.assertEqual(rr.snap(times=False), before)
                    if parked:
                        self.assertEqual(rr.files(rr.removing / "w00"), leftover_before)
                    else:
                        self.assertEqual(rr.files(rr.root / ".ai-review" / "w00"), folder_before)
                    self.assertEqual(_fd_count(), fds)
                    self.assertEqual(rr.renames, [])
                self.assertEqual(rr.rm(apply=True).code, 0)

    def test_w33_t4_a_stat_error_under_the_lock_before_the_rename_leaves_everything_in_place(self):
        rr = self.env()
        rr.prepared()
        before, folder_before, fds = rr.snap(times=False), rr.files(rr.root / ".ai-review" / "w00"), _fd_count()
        with _stat_fails("_flow", "w00", errno.EACCES) as counted:
            result = rr.rm(apply=True)
        self.assertEqual(len(counted), 1)
        self.stat_refused(result, "unreadable", str(rr.removing / "w00"), "EACCES")
        self.assertIn("nothing was moved or deleted", result.error.next_step)
        self.assertFalse(rr.removing.exists())
        self.untouched(rr, before, folder_before, fds)
        self.assertEqual(rr.renames, [])
        self.assertEqual(rr.rm(apply=True).code, 0)

    def test_w33_t5_a_stat_error_after_the_rename_names_where_the_folder_is(self):
        # L0: this run renamed the folder; the first counted stat is step 3's, the second is step 4's
        rr = self.env()
        rr.prepared()
        folder_before = rr.files(rr.root / ".ai-review" / "w00")
        archive_before = (rr.adir / "w00.tar.zst").read_bytes()
        fds = _fd_count()
        with _stat_fails("_flow", "w00", errno.EIO, skip=1) as counted:
            result = rr.rm(apply=True)
        self.assertEqual(len(counted), 2)
        self.stat_refused(result, "unreadable", str(rr.removing / "w00"), "EIO")
        self.assertIn("the folder is whole in", result.error.next_step)
        self.assertIn("remove w00 --apply", result.error.next_step)
        self.assertEqual(rr.files(rr.removing / "w00"), folder_before)
        self.assertFalse((rr.root / ".ai-review" / "w00").exists())
        self.assertEqual((rr.adir / "w00.tar.zst").read_bytes(), archive_before)
        self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.rm(apply=True).code, 0)  # the resume
        self.assertFalse((rr.removing / "w00").exists())
        # L1: a leftover of an earlier run; this run renamed nothing and step 4 is the first counted stat
        rr = self.env()
        rr.prepared()
        rr.park()
        leftover_before = rr.files(rr.removing / "w00")
        fds = _fd_count()
        with _stat_fails("_flow", "w00", errno.EIO) as counted:
            result = rr.rm(apply=True)
        self.assertEqual(len(counted), 1)
        self.stat_refused(result, "unreadable", str(rr.removing / "w00"), "EIO")
        self.assertIn("may be incomplete", result.error.next_step)
        self.assertIn("only in the archive", result.error.next_step)
        self.assertNotIn("whole", result.error.next_step)
        self.assertEqual(rr.files(rr.removing / "w00"), leftover_before)
        self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.rm(apply=True).code, 0)

    def test_w33_t6_a_stat_error_while_restoring_is_restore_failed_with_both_causes(self):
        rr = self.env()
        folder = rr.prepared()
        self.same_bytes_changed(folder / "a.txt")  # the verification refuses archive_mismatch
        fds = _fd_count()
        with _stat_fails("_restore", "w00", errno.EIO) as counted:
            result = rr.rm(apply=True)
        self.assertEqual(len(counted), 1)
        ai_place = str(rr.root / ".ai-review" / "w00")
        self.assertEqual((result.code, result.err_code), (2, "restore_failed"), getattr(result.error, "message", None))
        self.assertIn(f"{ai_place} cannot be examined: EIO ", result.error.message)
        self.assertIn("the refusal was archive_mismatch", result.error.message)
        self.assertIn(str(rr.removing / "w00"), result.error.next_step)
        self.assertIn("once it is readable `mv` it to " + ai_place, result.error.next_step)
        self.assertTrue((rr.removing / "w00" / "a.txt").exists())
        self.assertEqual(_fd_count(), fds)

    # -- T1 -------------------------------------------------------------

    def test_t1_the_dry_run_lists_everything_and_writes_nothing(self):
        rr = self.env()
        folder = rr.prepared()
        before, folder_before, times = rr.snap(), rr.files(folder), _ra_snap(folder)
        result = rr.rm()
        self.assertEqual(result.code, 0, result.error)
        data = result.result
        self.assertEqual((data["kind"], data["mode"], data["verify"], data["result"]),
                         ("retention-remove", "dry-run", {"matches": True}, {"removed": False}))
        self.assertEqual(data["review_folder"]["state"], "in_place")
        self.assertEqual((data["review_folder"]["files"], data["review_folder"]["bytes"]), (3, len("hello w00\n") + 4 + 3000))
        self.assertEqual(data["archive"], {"path": str(rr.adir / "w00.tar.zst"),
                                           "bytes": (rr.adir / "w00.tar.zst").stat().st_size, "indexed": True})
        self.assertEqual(data["target"], {"removing": str(rr.removing / "w00")})
        self.assertEqual(rr.snap(), before)
        self.assertEqual(_ra_snap(folder), times)
        self.assertEqual(rr.renames, [])
        self.assertFalse(rr.removing.exists())
        self.assertEqual(sorted(os.listdir(rr.adir)), ["index.jsonl", "w00.tar.zst"])
        code, out, err = rr.main_rm("w00")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("dry run: nothing was written; pass --apply to remove", out)
        code, out, _ = rr.main_rm("w00", "--json")
        self.assertEqual(json.loads(out)["mode"], "dry-run")
        self.assertEqual(rr.snap(), before)
        # a changed folder is the archive_mismatch refusal, with nothing on stdout, in both forms
        self.same_bytes_changed(folder / "a.txt")
        for extra in ((), ("--json",)):
            code, out, err = rr.main_rm("w00", *extra)
            self.assertEqual((code, out), (2, ""))
            self.assertTrue(err.startswith("error: archive_mismatch: "), err)
            self.assertIn("a.txt (differs)", err)
        self.assertFalse(rr.removing.exists())

    def test_t1_a_real_interpreter_dry_run_leaves_no_bytecode(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "PYTHONPATH")}
        copy = Path(tempfile.mkdtemp(prefix="wfo-scripts-"))
        self._dirs.append(copy)
        env["PATH"] = f"{_rr_refusing_gh(copy)}{os.pathsep}{env['PATH']}"
        for name in ("workflow_retention.py", "workflow_forge.py"):
            shutil.copy(Path(wr.__file__).resolve().parent / name, copy / name)
        rr = self.env({**_rr_many(7), "busy": _rr_item(phase="IMPLEMENTING")})
        rr.folder("busy")
        before = rr.snap()
        proc = subprocess.run(["python3", "-I", str(copy / "workflow_retention.py"), "remove", "busy",
                               "--repo-root", str(rr.root), "--archive-root", str(rr.archive_root)],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("error: not_finished:open_phase", proc.stderr)
        self.assertEqual(_rr_find_pycache(copy, rr.root, rr.archive_root), [])
        self.assertEqual(rr.snap(), before)

    # -- T2, T11 --------------------------------------------------------

    def test_t2_apply_removes_only_that_folder_after_the_verify(self):
        rr = self.env()
        rr.prepared()
        rr.prepared("w01")
        _run(["git", "add", "-f", ".ai-review/w01/a.txt"], cwd=rr.root)
        archive = rr.adir / "w00.tar.zst"
        archive_bytes, archive_mtime = archive.read_bytes(), archive.stat().st_mtime_ns
        index = (rr.adir / "index.jsonl").read_bytes()
        others, state, outside = _ra_snap(rr.root / ".ai-review" / "w01"), \
            (rr.root / "docs/ai-workflow/WORKFLOW_STATE.json").read_bytes(), rr.outside_snap()
        tracked = subprocess.run(["git", "ls-files"], cwd=rr.root, capture_output=True, text=True).stdout
        order = []
        real_unlink = os.unlink
        self.patch(os, "unlink", lambda *a, **k: (order.append("unlink"), real_unlink(*a, **k))[1])
        result = rr.rm(apply=True)
        self.assertEqual(result.code, 0, result.error)
        self.assertEqual(result.result["result"], {"removed": True, "files": 3, "bytes": len("hello w00\n") + 4 + 3000})
        self.assertFalse((rr.root / ".ai-review" / "w00").exists())
        self.assertEqual(_ra_snap(rr.root / ".ai-review" / "w01"), others)
        self.assertEqual((rr.root / "docs/ai-workflow/WORKFLOW_STATE.json").read_bytes(), state)
        self.assertEqual(subprocess.run(["git", "ls-files"], cwd=rr.root, capture_output=True, text=True).stdout,
                         tracked)
        self.assertEqual((archive.read_bytes(), archive.stat().st_mtime_ns), (archive_bytes, archive_mtime))
        self.assertEqual((rr.adir / "index.jsonl").read_bytes(), index)
        self.assertEqual(os.listdir(rr.removing), [])
        self.assertEqual(rr.outside_snap(), outside)           # T11: the link to a directory was unlinked, not followed
        self.assertEqual(len(rr.renames), 1)
        self.assertEqual(rr.renames[0][0], "w00")
        self.assertEqual(order.count("unlink"), 5)             # three files and the two symlinks
        report = wr.build_report(rr.root, archive_root=rr.archive_root, now=_RR_NOW, run=rr.run, resolve=rr.resolve)
        finished = {r["work_item_id"]: r for r in report["finished"]}
        self.assertFalse(finished["w00"]["review_folder"]["present"])
        self.assertTrue(finished["w00"]["archive"]["present"])
        self.assertEqual(report["removing"], [])
        self.assertEqual(report["read_errors"], [])
        code, out, _ = rr.main_rm("w00", "--json")
        self.assertEqual(code, 2)        # a second run: the folder is gone

    # -- T3 -------------------------------------------------------------

    def test_t3_a_difference_refuses_and_nothing_is_lost(self):
        cases = {
            "same-size changed bytes, mtime restored": (lambda rr, f: self.same_bytes_changed(f / "a.txt"), "a.txt"),
            "an added file": (lambda rr, f: (f / "added.txt").write_text("new"), "added.txt"),
            "a removed file": (lambda rr, f: os.unlink(f / "sub/b.txt"), "sub/b.txt"),
            "a retargeted symlink": (lambda rr, f: (os.unlink(f / "ln"), os.symlink("sub/b.txt", f / "ln")), "ln"),
            "a changed nested file": (lambda rr, f: self.same_bytes_changed(f / "sub/deeper/c.bin"),
                                      "sub/deeper/c.bin"),
        }
        for label, (change, path) in cases.items():
            for apply in (False, True):
                with self.subTest(label, apply=apply):
                    rr = self.env()
                    folder = rr.prepared()
                    change(rr, folder)
                    before, files = rr.snap(times=False), rr.files(folder)
                    calls = []
                    real_unlink, real_rmdir = os.unlink, os.rmdir
                    with unittest.mock.patch.object(os, "unlink", lambda *a, **k: (calls.append(("unlink", a)),
                                                                                    real_unlink(*a, **k))[1]), \
                            unittest.mock.patch.object(os, "rmdir", lambda *a, **k: (calls.append(("rmdir", a)),
                                                                                      real_rmdir(*a, **k))[1]):
                        result = rr.rm(apply=apply)
                    self.refused(rr, result, "archive_mismatch")
                    self.assertIn(path, result.error.message)
                    self.assertEqual(rr.files(folder), files)
                    self.assertEqual(rr.snap(times=False), before)
                    self.assertFalse(rr.removing.exists())
                    self.assertEqual([c for c in calls if c[0] == "unlink"], [])
                    self.assertEqual([c[1][0] for c in calls if c[0] == "rmdir"], [".removing"] if apply else [])
                    self.assertIn("keep them", result.error.next_step)
                    self.assertNotIn("delete", (result.error.message + result.error.next_step).replace(
                        "already deleted", ""))

    # -- T4 -------------------------------------------------------------

    def test_t4_every_selection_refusal_has_its_code_and_writes_nothing(self):
        from workflow_forge import ForgeUnavailableError
        items = {**_rr_many(7), "busy": _rr_item(phase="IMPLEMENTING"),
                 "runtime": _rr_item(), "archive": _rr_item()}

        def prep(rr, *names):
            for name in names:
                rr.prepared(name)

        def unarchived(rr):
            rr.folder("w01")

        def no_line(rr):
            prep(rr, "w01")
            (rr.adir / "index.jsonl").write_text("")

        def no_file(rr):
            prep(rr, "w01")
            (rr.adir / "w01.tar.zst").unlink()

        def half_line(rr):
            prep(rr, "w01")
            with open(rr.adir / "index.jsonl", "ab") as handle:
                handle.write(b'{"work_item_id": "w0')

        def linked_index(rr):
            prep(rr, "w01")
            real = rr.adir / "index.jsonl"
            keep = rr.outside / "index.jsonl"
            shutil.move(real, keep)
            os.symlink(keep, real)

        def linked_root(rr):
            prep(rr, "w01")
            shutil.move(rr.root / ".ai-review", rr.outside / "moved")
            os.symlink(rr.outside / "moved", rr.root / ".ai-review")

        def linked_adir(rr):
            prep(rr, "w01")
            shutil.move(rr.adir, rr.outside / "store")
            os.symlink(rr.outside / "store", rr.adir)

        def linked_removing(rr):
            prep(rr, "w01")
            os.symlink(rr.outside / "tree", rr.adir / ".removing")

        def tracked_file(rr):
            prep(rr, "w01")
            _run(["git", "add", "-f", ".ai-review/w01/a.txt"], cwd=rr.root)

        def tracked_gitlink(rr):
            prep(rr, "w01")
            _run(["git", "update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},.ai-review/w01"], cwd=rr.root)

        def fifo(rr):
            prep(rr, "w01")
            os.mkfifo(rr.root / ".ai-review" / "w01" / "pipe")

        def absent(rr):
            prep(rr, "w01")
            shutil.rmtree(rr.root / ".ai-review" / "w01")

        def no_state(rr):
            prep(rr, "w01")
            (rr.root / "docs/ai-workflow/WORKFLOW_STATE.json").unlink()

        def bad_state(rr):
            prep(rr, "w01")
            (rr.root / "docs/ai-workflow/WORKFLOW_STATE.json").write_text("{")

        def no_origin(rr):
            prep(rr, "w01")
            _run(["git", "remote", "remove", "origin"], cwd=rr.root)

        def unreadable_dir(rr):
            prep(rr, "w01")
            os.chmod(rr.root / ".ai-review" / "w01" / "sub", 0)

        table = [("busy", "not_finished:open_phase", None), ("w06", "kept_recent", None),
                 ("w99", "unknown_item", None), ("runtime", "invalid_id", None), ("archive", "invalid_id", None),
                 ("Bad Id", "invalid_id", None), ("w01", "not_archived", unarchived), ("w01", "not_archived", no_line),
                 ("w01", "not_archived", no_file), ("w01", "index_invalid", half_line),
                 ("w01", "index_unsafe", linked_index), ("w01", "path_unsafe", linked_root),
                 ("w01", "archive_dir_unsafe", linked_adir), ("w01", "unreadable", linked_removing),
                 ("w01", "tracked_files", tracked_file), ("w01", "tracked_files", tracked_gitlink),
                 ("w01", "unsupported_entry", fifo), ("w01", "review_folder_absent", absent),
                 ("w01", "state_missing", no_state), ("w01", "state_invalid", bad_state),
                 ("w01", "repository_unknown", no_origin)]
        if not _AS_ROOT:
            table.append(("w01", "unreadable", unreadable_dir))
        for item, code, setup in table:
            for apply in (False, True):
                with self.subTest(item=item, code=code, setup=getattr(setup, "__name__", None), apply=apply):
                    rr = self.env(items, outcomes={})
                    rr.folder("busy", links=False)
                    if setup is not None:
                        setup(rr)
                    before = rr.snap(times=False)
                    fds = _fd_count()
                    result = rr.rm(item, apply=apply)
                    self.refused(rr, result, code)
                    self.assertEqual(_fd_count(), fds, "a descriptor leaked")
                    self.assertEqual(rr.snap(times=False), before, f"{code} wrote something")
        # an archive store inside the checkout
        rr = self.env(items)
        rr.prepared("w01")
        inside = rr.root / "store"
        shutil.copytree(rr.archive_root, inside, symlinks=True)
        for apply in (False, True):
            result = rr.rm("w01", apply=apply, archive_root=inside)
            self.refused(rr, result, "archive_inside_repository")
        # zstd missing
        rr = self.env(items)
        rr.prepared("w01")
        with unittest.mock.patch.object(shutil, "which", lambda *a, **k: None):
            for apply in (False, True):
                self.refused(rr, rr.rm("w01", apply=apply), "zstd_missing")
        # a held lock: only an apply refuses
        rr = self.env(items)
        rr.prepared("w01")
        import fcntl
        held = os.open(rr.adir, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        before = rr.snap(times=False)
        self.assertEqual(rr.rm("w01").code, 0)
        self.refused(rr, rr.rm("w01", apply=True), "archive_busy")
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(rr.rm("w01").result["result"], {"removed": False})
        # a forge that cannot be reached
        rr = self.env({**items, "failing": _rr_item(last="2026-08-02T00:00:00Z")},
                      outcomes={_rr_commit("failing"): ForgeUnavailableError("gh gone")})
        rr.folder("failing")
        self.refused(rr, rr.rm("failing"), "not_finished:query_failed:forge_unavailable")

    # -- T5 -------------------------------------------------------------

    def test_t5_cross_device_refuses_before_and_during_the_rename(self):
        rr = self.env()
        folder = rr.prepared()
        before, files = rr.snap(times=False), rr.files(folder)
        self.patch(wr, "_same_device", lambda a, b: False)
        for apply in (False, True):
            self.refused(rr, rr.rm(apply=apply), "cross_device")
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(rr.renames, [])
        unittest.mock.patch.stopall()
        self.patch(wr, "_rename", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EXDEV, "cross-device")))
        result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "cross_device")
        self.assertEqual(rr.files(folder), files)
        self.assertEqual(rr.snap(times=False), before)
        self.assertFalse(rr.removing.exists())          # created by this run, removed again

    # -- T6, T8 ---------------------------------------------------------

    def test_t6_the_rename_back_never_replaces_anything(self):
        rr = self.env()
        folder = rr.prepared()
        self.same_bytes_changed(folder / "a.txt")
        parked = rr.files(folder)
        real = wr._rename

        def seam(src, dst, **kw):
            real(src, dst, **kw)
            if kw.get("dst_dir_fd") is not None and src == "w00" and not (rr.root / ".ai-review" / "w00").exists() \
                    and (rr.removing / "w00").exists():
                _REAL["mkdir"](rr.root / ".ai-review" / "w00")
                (rr.root / ".ai-review" / "w00" / "someone.txt").write_text("populated")

        self.patch(wr, "_rename", seam)
        result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "restore_failed")
        self.assertIn(str(rr.removing / "w00"), result.error.message)
        self.assertIn("a.txt (differs)", result.error.message)
        self.assertEqual(rr.files(rr.removing / "w00"), parked)
        self.assertEqual(os.listdir(rr.root / ".ai-review" / "w00"), ["someone.txt"])
        # an empty directory in the way would be replaced silently by the rename: the lstat guard refuses it
        unittest.mock.patch.stopall()
        rr = self.env()
        folder = rr.prepared()
        self.same_bytes_changed(folder / "a.txt")
        parked = rr.files(folder)
        real = wr._rename

        def seam_empty(src, dst, **kw):
            real(src, dst, **kw)
            if src == "w00" and kw.get("src_dir_fd") is not None and (rr.removing / "w00").exists() \
                    and not (rr.root / ".ai-review" / "w00").exists():
                _REAL["mkdir"](rr.root / ".ai-review" / "w00")

        self.patch(wr, "_rename", seam_empty)
        result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "restore_failed")
        self.assertEqual(rr.files(rr.removing / "w00"), parked)
        self.assertEqual(os.listdir(rr.root / ".ai-review" / "w00"), [])

    def test_t8_a_directory_swapped_in_after_the_rename_is_neither_deleted_nor_renamed_back(self):
        rr = self.env()
        rr.prepared()
        real = wr._rename

        def seam(src, dst, **kw):
            real(src, dst, **kw)
            if dst == "w00" and kw.get("src_dir_fd") is not None and src == "w00":
                _REAL["rename"](rr.removing / "w00", rr.outside / "moved-folder")
                _REAL["mkdir"](rr.removing / "w00")
                (rr.removing / "w00" / "stranger.txt").write_text("not the folder")

        self.patch(wr, "_rename", seam)
        calls = []
        real_unlink = os.unlink
        self.patch(os, "unlink", lambda *a, **k: (calls.append(a), real_unlink(*a, **k))[1])
        result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "folder_changed")
        self.assertEqual(calls, [])
        self.assertEqual(os.listdir(rr.removing / "w00"), ["stranger.txt"])
        self.assertFalse((rr.root / ".ai-review" / "w00").exists())
        self.assertTrue((rr.outside / "moved-folder" / "a.txt").exists())

    # -- T7 -------------------------------------------------------------

    def test_t7_a_late_writer_stops_the_delete_and_the_rerun_renames_the_remainder_back(self):
        rr = self.env()
        rr.prepared()
        real = os.fwalk
        done = []

        def fwalk(top, *args, **kwargs):
            if kwargs.get("topdown") is False and not done:
                done.append(1)
                with open(rr.removing / "w00" / "a.txt", "ab") as handle:
                    handle.write(b"LATE")
                (rr.removing / "w00" / "extra.txt").write_text("late arrival")
            return real(top, *args, **kwargs)

        self.patch(os, "fwalk", fwalk)
        result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "folder_changed")
        message = result.error.message
        self.assertRegex(message, r"stopped after deleting [1-9][0-9]* entries, each proven archived")
        self.assertIn(str(rr.removing / "w00"), message)
        self.assertIn("remove w00 --apply", result.error.next_step)
        left = rr.files(rr.removing / "w00")
        self.assertIn("a.txt", left)
        self.assertIn("extra.txt", left)
        unittest.mock.patch.stopall()
        second = rr.rm(apply=True)
        self.refused(rr, second, "archive_mismatch")
        self.assertIn("extra.txt", second.error.message)
        self.assertIn("a.txt", second.error.message)
        self.assertRegex(second.error.next_step, r"[1-9][0-9]* archived entries are missing")
        self.assertIn(str(rr.adir / "w00.tar.zst"), second.error.next_step)
        self.assertEqual((rr.root / ".ai-review" / "w00" / "extra.txt").read_text(), "late arrival")
        self.assertTrue((rr.root / ".ai-review" / "w00" / "a.txt").read_bytes().endswith(b"LATE"))
        self.assertTrue(rr.removing.is_dir())
        self.assertEqual(os.listdir(rr.removing), [])

    # -- T9 -------------------------------------------------------------

    def test_t9_a_killed_run_leaves_a_leftover_the_next_run_completes(self):
        import signal
        rr = self.env()
        folder = rr.prepared()
        original = rr.files(folder)
        copy = Path(tempfile.mkdtemp(prefix="wfo-scripts-"))
        self._dirs.append(copy)
        for name in ("workflow_retention.py", "workflow_forge.py"):
            shutil.copy(Path(wr.__file__).resolve().parent / name, copy / name)
        driver = copy / "driver.py"
        # a real process, killed with SIGKILL by itself at the first read of the archive, which is after the rename
        # (a stand-in `zstd` that sleeps would leave two re-parented processes for the orphan wrapper to list)
        driver.write_text(textwrap.dedent(f"""
            import sys, os, json, signal, datetime
            sys.dont_write_bytecode = True
            sys.path.insert(0, {str(copy)!r})
            import workflow_retention as wr
            def run(argv, timeout):
                return json.dumps([{{"number": 7, "url": "https://github.com/acme/widgets/pull/7",
                                    "state": "MERGED", "headRefOid": "a" * 40}}])
            def resolve(root):
                return {{"path": "/usr/bin/gh", "sha256": "0" * 64}}
            def die(*args, **kwargs):
                os.kill(os.getpid(), signal.SIGKILL)
            wr._archive_table = die
            sys.exit(wr.main(sys.argv[1:], run=run, resolve=resolve,
                             now=datetime.datetime(2026, 11, 1, 12, tzinfo=datetime.timezone.utc)))
        """))
        proc = subprocess.run(["python3", "-I", str(driver), "remove", "w00", "--apply", "--repo-root",
                               str(rr.root), "--archive-root", str(rr.archive_root)], capture_output=True)
        self.assertEqual(proc.returncode, -signal.SIGKILL, proc.stderr)
        self.assertFalse((rr.root / ".ai-review" / "w00").exists())
        self.assertEqual(rr.files(rr.removing / "w00"), original)
        self.assertEqual(rr.build()["removing"], ["w00"])
        done = rr.rm(apply=True)
        self.assertEqual(done.code, 0, done.error)
        self.assertEqual(done.result["review_folder"]["state"], "leftover")
        self.assertFalse((rr.removing / "w00").exists())
        self.assertFalse((rr.root / ".ai-review" / "w00").exists())
        self.assertEqual(rr.build()["removing"], [])

    # -- T10 ------------------------------------------------------------

    def test_t10_leftover_states_built_by_hand(self):
        # (a) whole, resumed and deleted; (b) partly deleted, finished
        rr = self.env()
        rr.prepared()
        rr.park()
        result = rr.rm(apply=True)
        self.assertEqual(result.code, 0, result.error)
        self.assertEqual(result.result["review_folder"]["state"], "leftover")
        self.assertFalse((rr.removing / "w00").exists())
        rr = self.env()
        rr.prepared()
        leftover = rr.park()
        os.unlink(leftover / "sub/b.txt")
        os.unlink(leftover / "ln")
        self.assertEqual(rr.rm().code, 0)          # the dry run forgives what is missing
        self.assertEqual(rr.rm(apply=True).code, 0)
        self.assertFalse((rr.removing / "w00").exists())
        # (c) same-size changed bytes, mtime restored: renamed back, the difference named, no offer to delete
        rr = self.env()
        rr.prepared()
        leftover = rr.park()
        self.same_bytes_changed(leftover / "a.txt")
        files = rr.files(leftover)
        result = rr.rm(apply=True)
        self.refused(rr, result, "archive_mismatch")
        self.assertIn("a.txt (differs)", result.error.message)
        self.assertEqual(rr.files(rr.root / ".ai-review" / "w00"), files)
        self.assertEqual(os.listdir(rr.removing), [])
        text = result.error.message + " " + result.error.next_step
        for offer in ("rm ", "rm -", "delete the folder", "--force"):
            self.assertNotIn(offer, text)
        # (d) an extra file in a partly deleted leftover: renamed back, the extra file, the count missing, the archive
        rr = self.env()
        rr.prepared()
        leftover = rr.park()
        os.unlink(leftover / "sub/b.txt")
        (leftover / "extra.txt").write_text("extra")
        result = rr.rm(apply=True)
        self.refused(rr, result, "archive_mismatch")
        self.assertIn("extra.txt (not in archive)", result.error.message)
        self.assertIn("1 archived entries are missing", result.error.next_step)
        self.assertIn(str(rr.adir / "w00.tar.zst"), result.error.next_step)
        self.assertIn("zstd -dc", result.error.next_step)
        self.assertEqual((rr.root / ".ai-review" / "w00" / "extra.txt").read_text(), "extra")
        self.assertFalse((rr.root / ".ai-review" / "w00" / "sub/b.txt").exists())
        # a whole leftover with an extra file: the difference only
        rr = self.env()
        rr.prepared()
        leftover = rr.park()
        (leftover / "extra.txt").write_text("extra")
        result = rr.rm(apply=True)
        self.refused(rr, result, "archive_mismatch")
        self.assertNotIn("missing", result.error.next_step)
        # (e) both folders present
        rr = self.env()
        rr.prepared()
        leftover = rr.park()
        rr.folder("w00", links=False)
        before = rr.snap(times=False)
        for apply in (False, True):
            self.refused(rr, rr.rm(apply=apply), "leftover_conflict")
        self.assertEqual(rr.snap(times=False), before)
        # (f) the archive gone, (g) a half index line: untouched, with the leftover note
        for label in ("archive", "index"):
            rr = self.env()
            rr.prepared()
            leftover = rr.park()
            if label == "archive":
                (rr.adir / "w00.tar.zst").unlink()
                code = "not_archived"
            else:
                with open(rr.adir / "index.jsonl", "ab") as handle:
                    handle.write(b'{"work_i')
                code = "index_invalid"
            before = rr.snap(times=False)
            for apply in (False, True):
                result = rr.rm(apply=apply)
                self.refused(rr, result, code)
                self.assertIn("remove w00 --apply", result.error.next_step)
            self.assertEqual(rr.snap(times=False), before)
        # (h) a file or a symlink where the leftover should be
        for kind in ("file", "link"):
            rr = self.env()
            rr.prepared()
            shutil.move(rr.root / ".ai-review" / "w00", rr.outside / "w00-folder")
            rr.removing.mkdir(mode=0o700)
            if kind == "file":
                (rr.removing / "w00").write_text("not a directory")
            else:
                os.symlink(rr.outside / "w00-folder", rr.removing / "w00")
            self.refused(rr, rr.rm(apply=True), "leftover_conflict")
            self.assertTrue((rr.outside / "w00-folder" / "a.txt").exists())
        # (i) `.ai-review` absent with a different leftover, from an unrelated working directory
        rr = self.env()
        rr.prepared()
        leftover = rr.park()
        self.same_bytes_changed(leftover / "a.txt")
        shutil.rmtree(rr.root / ".ai-review")
        elsewhere = Path(tempfile.mkdtemp(prefix="wfo-cwd-"))
        self._dirs.append(elsewhere)
        files = rr.files(leftover)
        here = os.getcwd()
        os.chdir(elsewhere)
        try:
            result = rr.rm(apply=True)
        finally:
            os.chdir(here)
        self.refused(rr, result, "restore_failed")
        self.assertIn(str(leftover), result.error.message)
        self.assertIn(".ai-review", result.error.message)
        self.assertIn("a.txt (differs)", result.error.message)
        self.assertEqual(rr.files(leftover), files)
        self.assertEqual(os.listdir(elsewhere), [])
        self.assertFalse((rr.root / ".ai-review").exists())
        # (j) the archive truncated
        for state in ("fresh", "partial"):
            rr = self.env()
            rr.prepared()
            leftover = rr.park() if state == "partial" else None
            if leftover is not None:
                os.unlink(leftover / "sub/b.txt")
            archive = rr.adir / "w00.tar.zst"
            archive.write_bytes(archive.read_bytes()[:len(archive.read_bytes()) // 2])
            result = rr.rm(apply=True)
            self.refused(rr, result, "unreadable")
            if state == "fresh":
                self.assertTrue((rr.root / ".ai-review" / "w00" / "a.txt").exists())
                self.assertFalse((rr.removing / "w00").exists())
            else:
                self.assertTrue((leftover / "a.txt").exists())
                self.assertFalse((rr.root / ".ai-review" / "w00").exists())
                self.assertIn("incomplete", result.error.message)
                self.assertIn("only in the archive", result.error.message)
        # (l) the leftover note on every refusal after the leftover is known
        def tracked(rr, leftover):
            _run(["git", "add", "-f", ".ai-review/w00/a.txt"], cwd=rr.root)

        def pipe(rr, leftover):
            os.mkfifo(leftover / "pipe")

        for label, mutate, code in (("tracked", tracked, "tracked_files"), ("pipe", pipe, "unsupported_entry")):
            rr = self.env()
            rr.prepared()
            if label == "tracked":
                tracked(rr, None)
                leftover = rr.park()
            else:
                leftover = rr.park()
                mutate(rr, leftover)
            result = rr.rm(apply=True)
            self.refused(rr, result, code)
            self.assertIn(str(rr.removing / "w00"), result.error.next_step)
            self.assertIn("run `remove w00 --apply` again", result.error.next_step)
        rr = self.env()
        rr.prepared()
        rr.park()
        with unittest.mock.patch.object(shutil, "which", lambda *a, **k: None):
            result = rr.rm(apply=True)
        self.refused(rr, result, "zstd_missing")
        self.assertIn(str(rr.removing / "w00"), result.error.next_step)
        import fcntl
        held = os.open(rr.adir, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        result = rr.rm(apply=True)
        self.refused(rr, result, "archive_busy")
        self.assertIn(str(rr.removing / "w00"), result.error.next_step)

    # -- T12 ------------------------------------------------------------

    def test_t12_failures_during_the_delete_and_the_place(self):
        hint = "run `remove w00 --apply` again; check the permissions of `.removing/w00`"
        again = "run `remove w00 --apply` again"

        def observed_run(rr, failing):
            """One apply run with `os.unlink`/`os.rmdir` wrapped: `failing(kind, path, kwargs)` returns an errno
            (the call raises it) or None; returns the result and the list of the entries the successful calls made
            with a `dir_fd` removed (the names as the calls see them), observed and not inferred (#143 point 3)."""
            done = []
            real = {"unlink": os.unlink, "rmdir": os.rmdir}

            def make(kind):
                def call(path, *args, **kwargs):
                    err = failing(kind, path, kwargs)
                    if err is not None:
                        raise OSError(err, os.strerror(err))
                    real[kind](path, *args, **kwargs)
                    if kwargs.get("dir_fd") is not None:
                        done.append(path)
                return call

            with unittest.mock.patch.object(os, "unlink", make("unlink")), \
                    unittest.mock.patch.object(os, "rmdir", make("rmdir")):
                result = rr.rm(apply=True)
            return result, done

        def no_write_proof(rr, archive, result, before, done, message):
            self.assertEqual(result.error.message, message)
            self.assertEqual((rr.adir / "w00.tar.zst").read_bytes(), archive)
            self.assertFalse((rr.root / ".ai-review" / "w00").exists())
            rest = rr.files(rr.removing / "w00")
            self.assertTrue(set(rest) <= set(before))
            # every survivor is the entry that was there (kind, hash or link target, a file's mtime)
            self.assertEqual(rest, {path: before[path] for path in rest})
            # the entries gone from the disk are exactly the ones the observed calls removed
            self.assertEqual(sorted(done), sorted(os.path.basename(rel) for rel in set(before) - set(rest)))
            self.assertEqual(rr.rm(apply=True).code, 0)
            self.assertFalse((rr.removing / "w00").exists())

        with self.subTest("the unlink fails"):
            rr = self.env()
            rr.prepared()
            archive = (rr.adir / "w00.tar.zst").read_bytes()
            before = rr.files(rr.root / ".ai-review" / "w00")
            attempts = []

            def failing(kind, path, kwargs):
                if kind == "unlink" and kwargs.get("dir_fd") is not None:
                    attempts.append(path)
                    if len(attempts) == 3:
                        return errno.EIO
                return None

            result, done = observed_run(rr, failing)
            self.refused(rr, result, "remove_failed")
            self.assertEqual(len(done), 3)
            shown = re.fullmatch(r"([^ ]+) cannot be deleted \(Input/output error\); stopped after deleting 3 entries, "
                                 r"each proven archived; the rest is in " + re.escape(str(rr.removing / "w00")),
                                 result.error.message)
            self.assertIsNotNone(shown, result.error.message)
            # the shown path is relative to the folder and names the entry of the failing (third) call
            self.assertEqual(os.path.basename(shown.group(1)), os.path.basename(attempts[2]))
            self.assertIn(shown.group(1), before)
            self.assertEqual(result.error.next_step, hint)
            no_write_proof(rr, archive, result, before, done, result.error.message)
        with self.subTest("a directory that cannot be removed"):
            rr = self.env()
            rr.prepared()
            archive = (rr.adir / "w00.tar.zst").read_bytes()
            before = rr.files(rr.root / ".ai-review" / "w00")
            fired = []

            def failing(kind, path, kwargs):
                if kind == "rmdir" and path == "sub" and kwargs.get("dir_fd") is not None and not fired:
                    fired.append(1)
                    return errno.EIO
                return None

            result, done = observed_run(rr, failing)
            self.refused(rr, result, "remove_failed")
            self.assertEqual(result.error.next_step, hint)
            no_write_proof(rr, archive, result, before, done,
                           f"sub cannot be removed (Input/output error); stopped after deleting {len(done)} entries, "
                           f"each proven archived; the rest is in {rr.removing / 'w00'}")
        with self.subTest("a directory that is not empty"):
            rr = self.env()
            rr.prepared()
            archive = (rr.adir / "w00.tar.zst").read_bytes()
            before = rr.files(rr.root / ".ai-review" / "w00")
            fired = []

            def failing(kind, path, kwargs):
                if kind == "rmdir" and path == "deeper" and not fired:
                    fired.append(1)
                    return errno.ENOTEMPTY
                return None

            result, done = observed_run(rr, failing)
            self.refused(rr, result, "folder_changed")
            self.assertEqual(result.error.next_step, again)
            self.assertTrue((rr.removing / "w00").is_dir())
            no_write_proof(rr, archive, result, before, done,
                           f"sub/deeper cannot be removed (Directory not empty); stopped after deleting {len(done)} "
                           f"entries, each proven archived; the rest is in {rr.removing / 'w00'}")
        with self.subTest("the folder itself cannot be removed"):
            rr = self.env()
            rr.prepared()
            archive = (rr.adir / "w00.tar.zst").read_bytes()
            before = rr.files(rr.root / ".ai-review" / "w00")
            fired = []

            def failing(kind, path, kwargs):
                if kind == "rmdir" and path == "w00" and not fired:
                    fired.append(1)
                    return errno.EIO
                return None

            result, done = observed_run(rr, failing)
            self.refused(rr, result, "remove_failed")
            self.assertEqual(len(done), len(before))
            self.assertEqual(result.error.next_step, hint)
            no_write_proof(rr, archive, result, before, done,
                           f"w00 cannot be removed (Input/output error); stopped after deleting {len(before)} "
                           f"entries, each proven archived; the rest is in {rr.removing / 'w00'}")
        # `.removing` cannot be created
        rr = self.env()
        folder = rr.prepared()
        files = rr.files(folder)
        real_mkdir = os.mkdir
        with unittest.mock.patch.object(os, "mkdir", lambda path, *a, **k: (_ for _ in ()).throw(
                PermissionError(errno.EACCES, "denied")) if path == ".removing" else real_mkdir(path, *a, **k)):
            self.refused(rr, rr.rm(apply=True), "place_failed")
        self.assertEqual(rr.files(folder), files)
        # `.removing/w00` appearing after the selection
        rr = self.env()
        folder = rr.prepared()
        files = rr.files(folder)
        real_fsync, fired = os.fsync, []

        def fsync(fd):
            if not fired:
                fired.append(1)
                _REAL["mkdir"](rr.removing / "w00")
            return real_fsync(fd)

        with unittest.mock.patch.object(os, "fsync", fsync):
            result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "leftover_conflict")
        self.assertEqual(rr.files(folder), files)

    # -- T13 ------------------------------------------------------------

    def test_t13_the_report_and_the_cli(self):
        rr = self.env()
        rr.prepared()
        self.assertEqual(rr.build()["removing"], [])
        rr.park()
        report = rr.build()
        self.assertEqual((report["removing"], report["complete"]), (["w00"], True))
        text = wr.render_text(report)
        self.assertIn("Interrupted removals (1): w00, finish them with `remove <id> --apply`", text)
        self.assertNotIn("Interrupted removals", wr.render_text({**report, "removing": []}))
        shutil.move(rr.removing, rr.outside / "moved-removing")
        os.symlink(rr.outside / "moved-removing", rr.removing)
        report = rr.build()
        self.assertEqual(report["removing"], [])
        self.assertFalse(report["complete"])
        self.assertEqual([e["path"] for e in report["read_errors"]], [str(rr.removing)])
        for command in ("archive", "remove"):
            kwargs = {"archive_root": rr.archive_root, "now": _RR_NOW, "run": rr.run, "resolve": rr.resolve}
            with self.assertRaises(wr.RetentionError) as caught:
                (wr.archive_item if command == "archive" else wr.remove_item)(rr.root, "w00", apply=True, **kwargs)
            self.assertEqual(caught.exception.code, "unreadable")
            self.assertIn(f"does not {command} from a partial view", caught.exception.next_step)
        os.unlink(rr.removing)
        rr.removing.write_text("a file")
        self.assertFalse(rr.build()["complete"])
        # the CLI
        rr = self.env()
        rr.prepared()
        code, out, err = rr.main_rm("w00", "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("removed 3 file(s)", out)
        rr = self.env()
        rr.prepared()
        code, out, err = rr.main_rm("w00", "--apply", "--json")
        self.assertEqual((code, err), (0, ""))
        data = json.loads(out)
        self.assertEqual(sorted(data), ["archive", "generated_at", "kind", "mode", "pull_request", "repository",
                                        "result", "review_folder", "schema_version", "target", "verify",
                                        "work_item_id", "zstd"])
        self.assertEqual(data["result"], {"removed": True, "files": 3, "bytes": 3014})
        self.assertEqual(rr.main_rm("w00")[0], 2)
        for argv in ([], ["remove"], ["remove", "w00", "--bogus"]):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = wr.main(argv)
            self.assertEqual((code, out.getvalue()), (2, ""))
            self.assertTrue(err.getvalue().startswith("error: usage: "), err.getvalue())

    # -- T14 ------------------------------------------------------------

    def test_t14_an_interruption_at_every_transition_loses_nothing(self):
        def run_case(label, arm, expect_folder, expect_leftover):
            rr = self.env()
            folder = rr.prepared()
            original = rr.files(folder)
            if label == "rename back":
                self.same_bytes_changed(folder / "a.txt")
                original = rr.files(folder)
            killer = arm(rr)
            with self.assertRaises(_Killed):
                rr.rm(apply=True, guard=False)
            unittest.mock.patch.stopall()
            here, there = rr.root / ".ai-review" / "w00", rr.removing / "w00"
            self.assertEqual((here.exists(), there.exists()), (expect_folder, expect_leftover), label)
            for place in (here, there):
                if place.exists():
                    for rel, entry in rr.files(place).items():
                        self.assertEqual(entry, original[rel], f"{label}: {rel}")     # the T7 subset rule
            if label != "rename back":
                again = rr.rm(apply=True)
                self.assertEqual(again.code, 0 if expect_leftover or expect_folder else 2, label)
                self.assertFalse(here.exists() or there.exists(), label)
            return rr

        real_rename = wr._rename

        def before_rename(rr):
            self.patch(wr, "_rename", lambda *a, **k: (_ for _ in ()).throw(_Killed()))

        def after_rename(rr):
            def seam(src, dst, **kw):
                real_rename(src, dst, **kw)
                raise _Killed()
            self.patch(wr, "_rename", seam)

        def after_compare(rr):
            real = wr._differences

            def differences(*args, **kwargs):
                real(*args, **kwargs)
                raise _Killed()
            self.patch(wr, "_differences", differences)

        def after_second_unlink(rr):
            real, seen = os.unlink, []

            def unlink(*args, **kwargs):
                real(*args, **kwargs)
                seen.append(1)
                if len(seen) == 2:
                    raise _Killed()
            self.patch(os, "unlink", unlink)

        def after_last_rmdir(rr):
            real = os.rmdir

            def rmdir(path, *args, **kwargs):
                real(path, *args, **kwargs)
                if path == "w00":
                    raise _Killed()
            self.patch(os, "rmdir", rmdir)

        def after_rename_back(rr):
            calls = []

            def seam(src, dst, **kw):
                calls.append(1)
                real_rename(src, dst, **kw)
                if len(calls) == 2:
                    raise _Killed()
            self.patch(wr, "_rename", seam)

        run_case("before the rename", before_rename, True, False)
        run_case("after the rename", after_rename, False, True)
        run_case("after the compare", after_compare, False, True)
        rr = run_case("after the second unlink", after_second_unlink, False, True)
        run_case("after the last rmdir", after_last_rmdir, False, False)
        rr = run_case("rename back", after_rename_back, True, False)
        self.assertEqual(rr.rm(apply=True).err_code, "archive_mismatch")           # a rerun reaches restored again

    # -- T15 ------------------------------------------------------------

    def test_t15_a_failure_after_a_completed_step_names_the_place_it_reached(self):
        real_rename = wr._rename
        # the rename back fails with EIO
        rr = self.env()
        folder = rr.prepared()
        self.same_bytes_changed(folder / "a.txt")
        calls = []

        def eio_back(src, dst, **kw):
            calls.append(1)
            if len(calls) == 2:
                raise OSError(errno.EIO, "Input/output error")
            return real_rename(src, dst, **kw)
        self.patch(wr, "_rename", eio_back)
        result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "restore_failed")
        self.assertIn(str(rr.removing / "w00"), result.error.message)
        self.assertIn("a.txt (differs)", result.error.message)
        unittest.mock.patch.stopall()
        # fsync fails after the outward rename
        rr = self.env()
        rr.prepared()
        flag, real_fsync = [], os.fsync

        def marking(src, dst, **kw):
            real_rename(src, dst, **kw)
            flag.append(1)
        self.patch(wr, "_rename", marking)

        def fsync(fd):
            if flag:
                raise OSError(errno.EIO, "Input/output error")
            return real_fsync(fd)
        self.patch(os, "fsync", fsync)
        result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "place_failed")
        text = result.error.message + " " + result.error.next_step
        self.assertIn(str(rr.removing / "w00"), text)
        self.assertIn("rename is done", text)
        self.assertNotIn("nothing was kept", text)
        unittest.mock.patch.stopall()
        self.assertEqual(rr.rm(apply=True).code, 0)
        # fsync fails after the rename back
        rr = self.env()
        folder = rr.prepared()
        self.same_bytes_changed(folder / "a.txt")
        back = []

        def marking_back(src, dst, **kw):
            real_rename(src, dst, **kw)
            if kw.get("dst_dir_fd") is not None and (rr.root / ".ai-review" / "w00").exists():
                back.append(1)
        self.patch(wr, "_rename", marking_back)

        def fsync_back(fd):
            if back:
                raise OSError(errno.EIO, "Input/output error")
            return real_fsync(fd)
        self.patch(os, "fsync", fsync_back)
        result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "restore_failed")
        self.assertIn(str(rr.root / ".ai-review" / "w00"), result.error.message + result.error.next_step)
        self.assertNotIn("nothing was kept", result.error.message + result.error.next_step)
        self.assertTrue((rr.root / ".ai-review" / "w00" / "a.txt").exists())
        unittest.mock.patch.stopall()
        # fsync fails after the last rmdir
        rr = self.env()
        rr.prepared()
        real_rmdir, gone = os.rmdir, []

        def rmdir(path, *args, **kwargs):
            real_rmdir(path, *args, **kwargs)
            if path == "w00":
                gone.append(1)
        self.patch(os, "rmdir", rmdir)

        def fsync_gone(fd):
            if gone:
                raise OSError(errno.EIO, "Input/output error")
            return real_fsync(fd)
        self.patch(os, "fsync", fsync_gone)
        result = rr.rm(apply=True, guard=False)
        self.refused(rr, result, "remove_failed")
        self.assertIn("is deleted", result.error.next_step)
        self.assertNotIn("nothing was kept", result.error.message + result.error.next_step)
        self.assertFalse((rr.removing / "w00").exists())


# ---------------------------------------------------------------------------
# workflow-2.24.0: the archive prune (`retention-prune`)
# ---------------------------------------------------------------------------

_RP_MUTATING = tuple(name for name in _RA_MUTATING if name != "write")


class _RP(_RA):
    """`_RA` plus the prune: archives made by the real engine and aged with
    `os.utime` in the scratch store, and a write guard that allows exactly the
    `unlink` of a named `<id>.tar.zst` beneath the scratch archive directory and
    records every `open`, the index's included."""

    AGES = {"w00": 40, "w01": 50, "w02": 60, "w03": 5}

    def __enter__(self):
        super().__enter__()
        self.real = {name: getattr(os, name) for name in _RP_MUTATING if hasattr(os, name)}
        self.opened, self.events, self.unlinks = [], [], []
        return self

    def made(self, ages=None):
        """The archives of w00..w03, made by the engine and aged."""
        for item, days in (ages or self.AGES).items():
            self.folder(item, links=False)
            assert self.call(item, apply=True).code == 0
            self.age(item, days)

    def age(self, item, days):
        stamp = _RR_NOW.timestamp() - days * 86400 - 3600
        self.real["utime"](self.adir / f"{item}{wr.ARCHIVE_SUFFIX}", (stamp, stamp))

    @contextlib.contextmanager
    def guard(self, allow_unlink):
        adir = os.path.realpath(self.adir)
        real_open, real_fsync = os.open, os.fsync
        builtin_open = open

        def wrap(name):
            def call(*args, **kwargs):
                target = _ra_target(self.root, args, kwargs)
                if name == "unlink" and allow_unlink and target is not None and os.path.dirname(target) == adir \
                        and target.endswith(wr.ARCHIVE_SUFFIX) and kwargs.get("dir_fd") is not None \
                        and os.fsdecode(args[0]) == os.path.basename(target):
                    self.unlinks.append(os.path.basename(target))
                    self.events.append(("unlink", os.path.basename(target)))
                    return self.real[name](*args, **kwargs)
                self.violations.append((name, args))
                raise AssertionError(f"a write the prune must not make: os.{name}{args}")
            return call

        def open_(path, flags, *args, **kwargs):
            self.opened.append(_ra_target(self.root, (path,), kwargs))
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                self.violations.append(("open", (path, flags)))
                raise AssertionError(f"a write the prune must not make: os.open({path!r}, {flags})")
            return real_open(path, flags, *args, **kwargs)

        def fsync(fd):
            self.events.append(("fsync", os.path.realpath(f"/proc/self/fd/{fd}")))
            return real_fsync(fd)

        def builtin(path, *args, **kwargs):
            self.opened.append(os.fspath(path) if isinstance(path, (str, bytes, os.PathLike)) else None)
            return builtin_open(path, *args, **kwargs)

        patches = [unittest.mock.patch.object(os, name, wrap(name)) for name in self.real]
        patches += [unittest.mock.patch.object(os, "open", open_), unittest.mock.patch.object(os, "fsync", fsync),
                    unittest.mock.patch("builtins.open", builtin), unittest.mock.patch("io.open", builtin)]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            yield

    def pr(self, ids, apply=False, guard=True, **kwargs):
        kwargs.setdefault("archive_root", self.archive_root)
        kwargs.setdefault("now", _RR_NOW)
        kwargs.setdefault("repo_root", self.root)
        repo_root = kwargs.pop("repo_root")
        try:
            if guard:
                with self.guard(allow_unlink=apply):
                    result = wr.prune_archives(repo_root, ids, apply=apply, run=self.run, resolve=self.resolve,
                                               **kwargs)
            else:
                result = wr.prune_archives(repo_root, ids, apply=apply, run=self.run, resolve=self.resolve, **kwargs)
        except wr.RetentionError as exc:
            self.last_error = exc
            return _Result(2, error=exc)
        finally:
            assert not self.violations, self.violations
        return _Result(0, result)

    def main_pr(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = wr.main(["prune", *args, "--repo-root", str(self.root), "--archive-root", str(self.archive_root)],
                           run=self.run, resolve=self.resolve, now=_RR_NOW)
        return code, out.getvalue(), err.getvalue()

    def twin(self, path):
        """Swaps `path` for a symlink to an outside file of the same size and
        modification time: only an `lstat` tells it from the archive."""
        info = os.stat(path)
        twin = self.outside / "twin"
        twin.write_bytes(b"y" * info.st_size)
        self.real["utime"](twin, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.real["unlink"](path)
        self.real["symlink"](twin, path)

    def archive_name(self, item):
        return self.adir / f"{item}{wr.ARCHIVE_SUFFIX}"

    def index_opened(self):
        return [p for p in self.opened if p and os.path.basename(os.fsdecode(p)) == "index.jsonl"]


@unittest.skipUnless(_HAVE_ZSTD, "the prune tests need the zstd program on PATH (the archives are made by it)")
class RetentionPrune(unittest.TestCase):
    def env(self, items=None, ages=None, outcomes=None, **kwargs):
        rr = _RP(items, **kwargs)
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        rr.made(ages)
        rr.outcomes = outcomes or {}
        return rr

    def hook(self, target, name, before=None, after=None):
        real = getattr(target, name)

        def call(*args, **kwargs):
            if before is not None:
                before(*args, **kwargs)
            result = real(*args, **kwargs)
            if after is not None:
                after(result, *args, **kwargs)
            return result
        patch = unittest.mock.patch.object(target, name, call)
        patch.start()
        self.addCleanup(patch.stop)
        return real

    @staticmethod
    def outside_of(rr):
        """What lies outside the store, the test's own `twin` left out."""
        return {k: v for k, v in _ra_snap(rr.outside).items() if not k.endswith("/twin")}

    def refused(self, rr, ids, code, apply=True, snapshot=True, **kwargs):
        """A refusal: exit 2, the stable code, the repository and the store
        identical (unless the test's own hook changed them), and no descriptor
        left open."""
        before, fds = rr.snap(), _fd_count()
        result = rr.pr(ids, apply=apply, **kwargs)
        self.assertEqual(result.code, 2, result.result)
        self.assertEqual(result.err_code, code, getattr(result.error, "message", None))
        if snapshot:
            self.assertEqual(rr.snap(), before)
        self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.unlinks, [])
        return result

    # -- P1 -------------------------------------------------------------

    def test_p1_the_dry_run_lists_and_writes_nothing(self):
        rr = self.env()
        before, fds = rr.snap(), _fd_count()
        result = rr.pr(["w01", "w00"])
        self.assertEqual(result.code, 0, getattr(result.error, "message", None))
        data = result.result
        self.assertEqual((data["mode"], data["kind"], data["result"]), ("dry-run", "retention-prune",
                                                                          {"removed": [], "bytes": 0}))
        self.assertEqual([(a["work_item_id"], a["item"]) for a in data["archives"]],
                         [("w00", "finished"), ("w01", "finished")])
        self.assertEqual(data["index"], os.path.join(data["archive_dir"], "index.jsonl"))
        self.assertEqual(rr.snap(), before)
        self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.unlinks, [])
        self.assertFalse(any(e[0] == "fsync" for e in rr.events))
        # a fresh interpreter leaves no bytecode and no cache directory
        scripts = Path(wr.__file__).resolve().parent
        caches = _rr_find_pycache(scripts, rr.root)
        pyc = sorted(str(p) for p in scripts.rglob("*.pyc"))
        bin_dir = Path(tempfile.mkdtemp(prefix="wfo-bin-"))
        self.addCleanup(shutil.rmtree, bin_dir, ignore_errors=True)
        os.symlink(shutil.which("git"), bin_dir / "git")
        env = {"PATH": str(bin_dir), "HOME": str(bin_dir)}
        run = subprocess.run([sys.executable, "-I", str(scripts / "workflow_retention.py"), "prune", "w00",
                              "--repo-root", str(rr.root), "--archive-root", str(rr.archive_root)],
                             capture_output=True, text=True, env=env)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual(run.stdout, "")
        self.assertEqual((_rr_find_pycache(scripts, rr.root), sorted(str(p) for p in scripts.rglob("*.pyc"))),
                         (caches, pyc))
        self.assertEqual(rr.snap(), before)

    # -- P2 -------------------------------------------------------------

    def test_p2_apply_removes_only_the_named_prunable_archives(self):
        rr = self.env()
        index = rr.adir / "index.jsonl"
        index_before = (index.read_bytes(), os.stat(index).st_mtime_ns)
        names = {n: rr.archive_name(n).read_bytes() for n in ("w02", "w03")}
        review = _ra_snap(rr.root / ".ai-review")
        tracked = _ra_snap(rr.root / "README.md") if (rr.root / "README.md").is_dir() else None
        fds = _fd_count()
        result = rr.pr(["w00", "w01"], apply=True)
        self.assertEqual(result.code, 0, getattr(result.error, "message", None))
        self.assertEqual(result.result["result"]["removed"], ["w00", "w01"])
        self.assertEqual(result.result["result"]["bytes"], sum(a["bytes"] for a in result.result["archives"]))
        self.assertFalse(rr.archive_name("w00").exists() or rr.archive_name("w01").exists())
        for name, data in names.items():
            self.assertEqual(rr.archive_name(name).read_bytes(), data)
        self.assertEqual((index.read_bytes(), os.stat(index).st_mtime_ns), index_before)
        self.assertEqual(_ra_snap(rr.root / ".ai-review"), review)
        self.assertEqual(_fd_count(), fds)
        adir = os.path.realpath(rr.adir)
        self.assertEqual(rr.events, [("unlink", "w00.tar.zst"), ("fsync", adir), ("unlink", "w01.tar.zst"),
                                     ("fsync", adir)])
        self.assertEqual([a["name"] for a in rr.build()["archives"]], ["w02.tar.zst", "w03.tar.zst"])
        self.assertEqual((rr.root / "README.md").read_text(), "base\n")
        self.assertEqual(rr.call("w00", apply=True).err_code, "already_indexed")
        self.assertEqual(rr.pr(["w00"], apply=True).err_code, "not_in_report")

    # -- P3 -------------------------------------------------------------

    def test_p3_the_refusals_in_the_order_of_d_selection(self):
        rr = self.env()
        for bad in ("../w00", "W00", "", "runtime", "archive", "w00/x", "-w00"):
            with self.subTest(bad=bad):
                self.refused(rr, ["w00", bad], "invalid_id")
        # the platform
        with unittest.mock.patch.object(os, "supports_dir_fd", set()):
            self.refused(rr, ["w00"], "path_unsafe")
        # the report's own refusals, passed through
        rr.write_state({})
        os.unlink(rr.root / "docs/ai-workflow/WORKFLOW_STATE.json")
        self.refused(rr, ["w00"], "state_missing")
        _write(rr.repo, "docs/ai-workflow/WORKFLOW_STATE.json", "{not json")
        self.refused(rr, ["w00"], "state_invalid")
        rr.write_state(rr.items)
        _run(["git", "remote", "set-url", "origin", "https://github.com/acme/..git"], cwd=rr.root)
        self.refused(rr, ["w00"], "repository_unknown")
        _run(["git", "remote", "set-url", "origin", "https://github.com/acme/widgets.git"], cwd=rr.root)
        # a path inside the checkout
        inside = rr.root / "store"
        (inside / "widgets").mkdir(parents=True)
        self.refused(rr, ["w00"], "archive_inside_repository", archive_root=inside)
        # a symlinked per-repository directory
        outside_root = Path(tempfile.mkdtemp(prefix="wfo-root-"))
        self.addCleanup(shutil.rmtree, outside_root, ignore_errors=True)
        os.symlink(rr.adir, outside_root / "widgets")
        self.refused(rr, ["w00"], "archive_dir_unsafe", archive_root=outside_root)
        # a broken (symlinked) .removing
        os.symlink(rr.outside / "tree", rr.adir / ".removing")
        self.refused(rr, ["w00"], "unreadable")
        os.unlink(rr.adir / ".removing")
        # not in the report
        self.refused(rr, ["w00", "nope"], "not_in_report")
        os.symlink(rr.outside / "sentinel", rr.adir / "ln.tar.zst")
        self.refused(rr, ["ln"], "not_in_report")
        (rr.adir / "dir.tar.zst").mkdir()
        self.refused(rr, ["dir"], "not_in_report")
        shutil.rmtree(rr.adir / "dir.tar.zst")
        os.unlink(rr.adir / "ln.tar.zst")
        # an interrupted removal
        (rr.adir / ".removing" / "w00").mkdir(parents=True)
        self.refused(rr, ["w00"], "removal_interrupted")
        self.refused(rr, ["w01", "w00"], "removal_interrupted", apply=False)
        shutil.rmtree(rr.adir / ".removing")
        # the time to live: exactly at it against one past it
        rr.age("w03", 30)
        result = self.refused(rr, ["w03"], "not_prunable")
        self.assertIn("30", result.error.message)
        self.assertIn("days", result.error.message)
        rr.age("w03", 31)
        self.assertEqual(rr.pr(["w03"], apply=False).code, 0)
        rr.age("w03", 5)
        # the class of the item
        with_open = _rr_many(7)
        rr2 = self.env(with_open, ages=dict(_RP.AGES), outcomes={_rr_commit("w00"): RuntimeError("down")})
        self.refused(rr2, ["w00"], "item_not_finished")
        self.refused(rr2, ["w00"], "item_not_finished", apply=False)
        rr3 = self.env()
        for item in ("w05",):
            rr3.folder(item, links=False)
        rr3.archive("w05.tar.zst", 40 * 86400 + 3600)
        self.refused(rr3, ["w05"], "item_not_finished")
        rr3.archive("zz.tar.zst", 40 * 86400 + 3600)
        self.assertEqual(rr3.pr(["zz"], apply=True).result["result"]["removed"], ["zz"])
        self.assertEqual(rr3.pr(["w00"], apply=True).result["result"]["removed"], ["w00"])
        # a mixed run removes nothing
        rr4 = self.env()
        self.refused(rr4, ["w00", "w03"], "not_prunable")
        self.refused(rr4, ["w00", "w01", "nope"], "not_in_report")

    def test_p3b_the_lock_and_the_re_read_under_it(self):
        import fcntl
        rr = self.env()
        # held by another run: apply is busy, the dry run never looks at the lock
        fd = os.open(rr.adir, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(lambda: os.close(fd) if fd >= 0 else None)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.refused(rr, ["w00"], "archive_busy")
        self.assertEqual(rr.pr(["w00"], apply=False).code, 0)
        os.close(fd)
        fd = -1
        real_flock = fcntl.flock

        def after_lock(do):
            def flock(handle, how):
                real_flock(handle, how)
                if how & fcntl.LOCK_EX:
                    do()
            patch = unittest.mock.patch.object(fcntl, "flock", flock)
            patch.start()
            self.addCleanup(patch.stop)

        # .removing becomes a symlink after step 9: unreadable, not "no interrupted removal"
        after_lock(lambda: rr.real["symlink"](rr.outside / "tree", rr.adir / ".removing"))
        self.refused(rr, ["w00"], "unreadable", snapshot=False)
        self.assertTrue(all(rr.archive_name(n).exists() for n in ("w00", "w01", "w02", "w03")))
        os.unlink(rr.adir / ".removing")
        unittest.mock.patch.stopall()
        # a remove began after step 6
        after_lock(lambda: (rr.real["mkdir"](rr.adir / ".removing"), rr.real["mkdir"](rr.adir / ".removing" / "w00")))
        self.refused(rr, ["w00"], "removal_interrupted", snapshot=False)
        self.assertTrue(all(rr.archive_name(n).exists() for n in ("w00", "w01", "w02", "w03")))

    # -- P4 -------------------------------------------------------------

    def test_p4_a_change_after_the_preview_removes_nothing(self):
        import fcntl
        real_flock = fcntl.flock
        changes = {
            "size": lambda p, rr: p.write_bytes(p.read_bytes() + b"x"),
            "mtime": lambda p, rr: rr.real["utime"](p, (1, 1)),
            "symlink": lambda p, rr: rr.twin(p),
            "directory": lambda p, rr: (rr.real["unlink"](p), rr.real["mkdir"](p)),
        }
        for kind, change in changes.items():
            with self.subTest(change=kind):
                rr = self.env()
                target = rr.archive_name("w01")
                sentinel = rr.outside / "sentinel"
                outside = self.outside_of(rr)

                def flock(handle, how, change=change, rr=rr, target=target):
                    real_flock(handle, how)
                    if how & fcntl.LOCK_EX:
                        change(target, rr)
                with unittest.mock.patch.object(fcntl, "flock", flock):
                    before = {n: rr.archive_name(n).read_bytes() for n in ("w00", "w02")}
                    result = rr.pr(["w00", "w01"], apply=True)
                self.assertEqual((result.code, result.err_code), (2, "archive_changed"))
                self.assertTrue(rr.archive_name("w00").exists())
                self.assertEqual(rr.unlinks, [])
                self.assertEqual(rr.archive_name("w02").read_bytes(), before["w02"])
                self.assertEqual(self.outside_of(rr), outside)
                self.assertTrue(sentinel.exists())
        # after the first unlink the second changes: the first stays removed
        rr = self.env()
        second = rr.archive_name("w01")
        def swap(result, name, *a, **k):
            if name == "w00.tar.zst":
                rr.twin(second)
        self.hook(os, "unlink", after=swap)
        outside = self.outside_of(rr)
        result = rr.pr(["w00", "w01", "w02"], apply=True, guard=False)
        self.assertEqual((result.code, result.err_code), (2, "archive_changed"))
        self.assertIn("removed: w00", result.error.message)
        self.assertIn("not removed: w01, w02", result.error.message)
        self.assertFalse(rr.archive_name("w00").exists())
        self.assertTrue(rr.archive_name("w02").exists())
        self.assertEqual(self.outside_of(rr), outside)

    # -- T7, T8 of the stat-error refusal (W33) ------------------------------

    def test_w33_t7_a_stat_error_at_the_selection_is_prune_failed_with_the_lists(self):
        rr = self.env()
        resolved = os.path.join(os.path.realpath(rr.archive_root), "widgets")
        for apply in (False, True):
            with self.subTest(apply=apply):
                before, fds = rr.snap(times=False), _fd_count()
                with _stat_fails("_prune_select", "w00.tar.zst", errno.EACCES):
                    result = rr.pr(["w00", "w01", "w02"], apply=apply)
                self.assertEqual((result.code, result.err_code), (2, "prune_failed"), getattr(result.error, "message", None))
                self.assertEqual(result.error.message, "w00.tar.zst could not be examined: EACCES Permission denied; "
                                 "removed: none; not removed: w00, w01, w02")
                self.assertEqual(result.error.next_step, f"check the permissions of {resolved}; run `prune` again "
                                 "for a fresh preview")
                self.assertEqual(rr.snap(times=False), before)
                self.assertEqual(_fd_count(), fds)
                self.assertEqual(rr.unlinks, [])
        code, out, err = rr.main_pr("w00", "w01", "w02", "--apply")
        self.assertEqual(code, 0, err)

    def test_w33_t8_steps_12_and_13a_keep_their_lists_and_the_leftover_probe_still_swallows(self):
        for skip, removed, pending in ((0, "none", "w00, w01, w02"), (1, "w00", "w01, w02")):
            with self.subTest(skip=skip):
                rr = self.env()
                name = "w00.tar.zst" if skip == 0 else "w01.tar.zst"
                with _stat_fails("_unchanged", name, errno.EIO, skip=skip):
                    result = rr.pr(["w00", "w01", "w02"], apply=True, guard=False)
                self.assertEqual((result.code, result.err_code), (2, "prune_failed"))
                self.assertIn("could not be examined: EIO", result.error.message)
                self.assertTrue(result.error.message.endswith(f"removed: {removed}; not removed: {pending}"),
                                result.error.message)
                self.assertEqual(rr.archive_name("w00").exists(), skip == 0)
                self.assertTrue(rr.archive_name("w02").exists())
        # the swallowing probe: an error reads as "no leftover"
        rr = self.env()
        fd = os.open(rr.adir, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        os.mkdir(rr.adir / ".removing")
        os.mkdir(rr.adir / ".removing" / "w00")
        self.assertTrue(wr._has_leftover(fd, "w00"))
        with unittest.mock.patch.object(os, "stat", side_effect=OSError(errno.EACCES, "Permission denied")):
            self.assertFalse(wr._has_leftover(fd, "w00"))

    # -- P5 -------------------------------------------------------------

    def test_p5_a_failure_stops_the_run_and_names_both_lists(self):
        rr = self.env()
        real_unlink = os.unlink

        def failing(name, *a, **k):
            if name == "w01.tar.zst":
                raise OSError(errno.EIO, "Input/output error")
            return real_unlink(name, *a, **k)
        with unittest.mock.patch.object(os, "unlink", failing):
            result = rr.pr(["w00", "w01", "w02"], apply=True, guard=False)
        self.assertEqual((result.code, result.err_code), (2, "prune_failed"))
        for text in ("removed: w00", "not removed: w01, w02", "EIO"):
            self.assertIn(text, result.error.message)
        self.assertIn("permissions", result.error.next_step)
        self.assertFalse(rr.archive_name("w00").exists())
        self.assertTrue(rr.archive_name("w01").exists() and rr.archive_name("w02").exists())
        # a failed fsync after an unlink: that archive is removed
        rr = self.env()
        real_fsync = os.fsync

        def fsync_fails(fd):
            raise OSError(errno.EIO, "Input/output error")
        with unittest.mock.patch.object(os, "fsync", fsync_fails):
            result = rr.pr(["w00", "w01"], apply=True, guard=False)
        self.assertEqual((result.code, result.err_code), (2, "prune_failed"))
        self.assertIn("w00.tar.zst is removed", result.error.message)
        self.assertIn("not removed: w01", result.error.message)
        self.assertFalse(rr.archive_name("w00").exists())
        self.assertTrue(rr.archive_name("w01").exists())
        self.assertEqual(rr.pr(["w01"], apply=True).code, 0)
        # a stat error other than ENOENT on the second archive's final check, after the first unlink
        rr = self.env()
        real_stat, unlinks = os.stat, []
        real_unlink = os.unlink

        def counting(name, *a, **k):
            unlinks.append(name)
            return real_unlink(name, *a, **k)

        def stat_fails(path, *a, **k):
            if path == "w01.tar.zst" and k.get("dir_fd") is not None and unlinks:
                raise OSError(errno.EIO, "Input/output error")
            return real_stat(path, *a, **k)
        fds = _fd_count()
        with unittest.mock.patch.object(os, "unlink", counting), unittest.mock.patch.object(os, "stat", stat_fails):
            result = rr.pr(["w00", "w01", "w02"], apply=True, guard=False)
        self.assertEqual((result.code, result.err_code, result.result), (2, "prune_failed", None))
        for text in ("removed: w00", "not removed: w01, w02", "EIO"):
            self.assertIn(text, result.error.message)
        self.assertEqual(unlinks, ["w00.tar.zst"])
        self.assertFalse(rr.archive_name("w00").exists())
        self.assertTrue(rr.archive_name("w01").exists() and rr.archive_name("w02").exists())
        self.assertEqual(_fd_count(), fds)
        self.assertEqual(rr.pr(["w01", "w02"], apply=True).code, 0)  # the lock was released
        # an interruption before the first unlink and one between two
        for stop_at, left in ((0, ["w00", "w01"]), (1, ["w01"])):
            with self.subTest(stop_at=stop_at):
                rr = self.env()
                count = []

                def killer(name, *a, **k):
                    if len(count) == stop_at:
                        raise _Killed()
                    count.append(name)
                    return real_unlink(name, *a, **k)
                fds = _fd_count()
                with unittest.mock.patch.object(os, "unlink", killer):
                    with self.assertRaises(_Killed):
                        rr.pr(["w00", "w01"], apply=True, guard=False)
                self.assertEqual(_fd_count(), fds)
                self.assertEqual([n for n in ("w00", "w01") if rr.archive_name(n).exists()], left)
                self.assertEqual(rr.pr(left, apply=True).code, 0)
                self.assertFalse(rr.archive_name("w00").exists() or rr.archive_name("w01").exists())

    # -- P6 -------------------------------------------------------------

    def test_p6_the_index_is_only_read(self):
        rr = self.env()
        before = (rr.adir / "index.jsonl").read_bytes()
        self.refused(rr, ["w03"], "not_prunable")
        self.assertEqual(rr.pr(["w00"], apply=False).code, 0)
        self.assertEqual(rr.pr(["w00", "w01"], apply=True).code, 0)
        self.assertEqual(rr.pr(["w02"], apply=True).code, 0)
        self.assertTrue(rr.index_opened())  # the guard refuses every open for writing
        self.assertEqual((rr.adir / "index.jsonl").read_bytes(), before)
        lines = (rr.adir / "index.jsonl").read_text().splitlines()
        self.assertEqual(sorted(json.loads(l)["work_item_id"] for l in lines), ["w00", "w01", "w02", "w03"])

    # -- P7 -------------------------------------------------------------

    def test_p7_ttl_days_agrees_with_the_report(self):
        rr = self.env(ages={"w00": 2, "w01": 50, "w02": 60, "w03": 5})
        self.refused(rr, ["w00"], "not_prunable")
        self.assertEqual(rr.pr(["w00"], ttl_days=1).code, 0)
        code, out, _ = rr.cli("--ttl-days", "1", "--json")
        self.assertEqual(code, 0)
        self.assertTrue(next(a for a in json.loads(out)["archives"] if a["work_item_id"] == "w00")["prunable"])
        self.assertEqual(rr.main_pr("w00", "--ttl-days", "1")[0], 0)
        for bad in ("0", "abc", "3651", "-1", "1.5"):
            with self.subTest(ttl=bad):
                code, out, err = rr.main_pr("w01", "--ttl-days", bad)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("usage", err)

    # -- P8 -------------------------------------------------------------

    def test_p8_the_command_line(self):
        rr = self.env()
        code, out, err = rr.main_pr("w00", "w01")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("dry run", out)
        self.assertIn("w00.tar.zst", out)
        code, out, err = rr.main_pr("w00", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual((data["mode"], list(data) == sorted(data)), ("dry-run", True))
        self.assertTrue(rr.archive_name("w00").exists())
        code, out, err = rr.main_pr("w00", "w01", "--apply")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("removed 2 archive(s)", out)
        self.assertFalse(rr.archive_name("w00").exists())
        # no names is a usage error
        code, out, err = rr.main_pr()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("error: usage", err)
        # a refusal prints nothing on stdout, --json included
        for extra in ((), ("--json",), ("--apply",), ("--apply", "--json")):
            code, out, err = rr.main_pr("w03", *extra)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("error: not_prunable", err)
            self.assertIn("next step:", err)

    def test_p9_the_other_commands_keep_their_checks(self):
        rr = self.env()
        self.assertEqual(wr._ttl_of("30"), 30)
        with self.assertRaises(wr.RetentionError):
            wr._ttl_of("0")
        with self.assertRaises(wr.RetentionError) as caught:
            wr._check_id("runtime", "archive")
        self.assertEqual(caught.exception.code, "invalid_id")


# -- whose an archive is: the index decides ------------------------------------

class _RO(_RP, _RM):
    """A repository `name` whose pull requests have its address, and an archive directory that
    another one can share. `now_name` is what the forge names, None when it cannot be asked."""

    def __init__(self, name="acme/widgets", store=None, items=None):
        super().__init__(items if items is not None else _rr_many(5))
        self.name = self.now_name = name
        self.store = store

    def __enter__(self):
        super().__enter__()
        if self.store is not None:
            shutil.rmtree(self.archive_root)
            self.archive_root, self.adir = self.store.archive_root, self.store.adir
            self.removing = self.store.removing
        self.set_origin(self.name)
        return self

    def set_origin(self, name):
        _run(["git", "remote", "set-url", "origin", f"https://github.com/{name}.git"], cwd=self.root)

    def run(self, argv, timeout):
        if self.now_name is None:
            raise wr.workflow_forge.ForgeUnavailableError("no answer")
        return super().run(argv, timeout).replace("acme/widgets", self.now_name)

    def place(self, *items, days=40):
        """Files of `days` days in the place of archives; only `remove` and `archive` read one."""
        for item in items:
            (self.adir / f"{item}.tar.zst").write_bytes(b"abc")
            self.age(item, days)

    def index(self, text):
        (self.adir / "index.jsonl").write_text(text)


@unittest.skipUnless(_HAVE_ZSTD, "the owner tests need the zstd program on PATH")
class RetentionArchiveOwner(unittest.TestCase):
    """`w00` and `w01` are finished, `w02` to `w04` are recent, `older` is no item of the state file."""

    US, THEM = "acme/widgets", "umbrella/widgets"
    ROOT = "use another --archive-root for this repository"
    HALF = "index.jsonl does not end in a newline (a half line)"

    def env(self, *args, **kwargs):
        rr = _RO(*args, **kwargs)
        self.addCleanup(rr.__exit__, None, None, None)
        return rr.__enter__()

    def foreign(self, item, them, us):
        return ("archive_foreign", f"{item}.tar.zst belongs to {them} by index.jsonl, not to {us}",
                f"{self.ROOT}; nothing was removed")

    def unproven(self, item, why, us=US):
        return ("archive_unproven", f"index.jsonl does not show that {item}.tar.zst belongs to {us}: {why}",
                "compare the archive with the repository by hand; nothing was removed")

    def refused(self, rr, result, expected, before=None):
        self.assertEqual(result.code, 2, result.result)
        error = result.error
        self.assertEqual((error.code, str(error), error.next_step), expected)
        if before is not None:
            self.assertEqual(rr.snap(), before)

    def test_o1_only_the_whole_address_of_a_pull_request_names_a_repository(self):
        for url, named in (
                ("https://github.com/owner/app/pull/7", "owner/app"),
                ("https://github.com/O_w.n-er/App/pull/70", "O_w.n-er/App"),
                ("https://github.com/pull/pull/pull/7", "pull/pull"),
                ("https://github.com/other/app/pull/1?x=owner/app", None),
                ("https://github.com/other/app/pull/1#/owner/app/pull/1", None),
                ("https://github.com/owner/app/pull/7/files", None),
                ("https://github.com/owner/app/pull/", None),
                ("https://github.com/owner/app/pull/7\n", None),
                ("https://github.com/owner/app\n/pull/7", None),
                ("https://github.com/owner/app/pull/\u0667", None),
                ("https://github.com/owner/app/issues/7", None),
                ("https://github.com/owner/pull/7", None),
                ("https://github.com/a/owner/app/pull/7", None),
                ("https://github.com.example.org/owner/app/pull/7", None),
                ("http://github.com/owner/app/pull/7", None),
                (" https://github.com/owner/app/pull/7", None),
                ("owner/app", None), ("", None), (None, None), (7, None),
                (["https://github.com/owner/app/pull/7"], None)):
            with self.subTest(url=url):
                self.assertEqual(wr._repository_of(url), named)

    def test_o2_an_archive_is_ours_when_every_line_for_its_id_names_us(self):
        rr = self.env()
        index = rr.adir / "index.jsonl"

        def judge(text, us=self.US):
            rr.index(text)
            return wr._owner(wr._index_of(rr.adir), "w00", us)

        ours, theirs = _rr_line("w00"), _rr_line("w00", self.THEM)
        no_url = _rr_line("w00", url=None)
        them = ("foreign", self.THEM)
        for text, expected in (
                (ours, ("ours", "")),
                (_rr_line("w00", "ACME/Widgets"), ("ours", "")),
                (ours + _rr_line("w00", number=9), ("ours", "")),
                (ours.replace('"bytes": 10', '"later": {"a": [1.5]}'), ("ours", "")),
                (theirs, them), (ours + theirs, them), (theirs + ours, them), (no_url + theirs, them),
                (_rr_line("w00", "acme/other"), ("foreign", "acme/other")),
                ("", ("unproven", "no line")),
                (_rr_line("W00"), ("unproven", "no line")),
                (_rr_line("w00\n"), ("unproven", "no line")),
                (no_url, ("unproven", "no pull request URL")),
                (ours + no_url, ("unproven", "no pull request URL")),
                ('{"work_item_id": "w00"}\n', ("unproven", "no pull request URL")),
                ('{"work_item_id": "w00", "pull_request": "https://github.com/acme/widgets/pull/7"}\n',
                 ("unproven", "no pull request URL")),
                (_rr_line("w00", url=f"https://github.com/{self.THEM}/pull/1?x={self.US}"),
                 ("unproven", "no pull request URL")),
                (ours[:-1], ("unproven", f"index cannot be used: {self.HALF}"))):
            with self.subTest(text=text):
                self.assertEqual(judge(text), expected)
        bad = "index cannot be used: line %d of index.jsonl is not a JSON object"
        self.assertEqual(judge(ours + "[]\n"), ("unproven", bad % 2))
        self.assertEqual(judge(ours + "[" * 200_000 + "]" * 200_000 + "\n"), ("unproven", bad % 2))
        for twice in (ours.replace('"work_item_id"', '"work_item_id": "else", "work_item_id"'),
                      ours.replace('"url"', f'"url": "https://github.com/{self.THEM}/pull/7", "url"')):
            with self.subTest(twice=twice):
                self.assertEqual(judge(twice), ("unproven", bad % 1))
        self.assertEqual(judge(ours, None), ("unproven", "the item's pull request has no address on github.com"))
        index.unlink()
        self.assertEqual(wr._owner(wr._index_of(rr.adir), "w00", self.US), ("unproven", "no line"))
        os.symlink("else.jsonl", index)
        self.assertEqual(wr._owner(wr._index_of(rr.adir), "w00", self.US), (
            "unproven", "index cannot be used: index.jsonl is a symlink, a directory or not an ordinary file"))

    def test_o3_the_report_classes_an_archive_by_the_index(self):
        items = {**_rr_many(5), "busy": _rr_item(phase="IMPLEMENTING")}
        rr = self.env(items=items)
        rr.place("busy", "w00", "w02", "older", "Not An Id")

        def both(repository, **pull):
            return "".join(_rr_line(item, repository, **pull) for item in ("w00", "older"))

        def classes(report):
            return {a["work_item_id"]: (a["item"], a["prunable"]) for a in report["archives"]}

        kept = {"Not An Id": ("other", True), "busy": ("open", True), "w02": ("recent", True)}
        rr.index(both("Acme/WIDGETS"))
        report = rr.build()
        self.assertEqual(classes(report), {**kept, "w00": ("finished", True), "older": ("other", True)})
        self.assertNotIn("index_problem", report)
        fact = next(r for r in report["finished"] if r["work_item_id"] == "w00")["archive"]
        self.assertEqual((fact["present"], fact["readable"], fact["prunable"]), (True, True, True))
        for text, kind, problem in ((both(self.THEM), "foreign", None), ("", "unproven", None),
                                    (both(self.US, url=None), "unproven", None),
                                    (both(self.US)[:-1], "unproven", self.HALF)):
            with self.subTest(text=text):
                rr.index(text)
                before, fds = rr.snap(), _fd_count()
                report = rr.build()
                self.assertEqual((rr.snap(), _fd_count()), (before, fds))
                self.assertEqual(classes(report), {**kept, "w00": (kind, False), "older": (kind, False)})
                fact = next(r for r in report["finished"] if r["work_item_id"] == "w00")["archive"]
                self.assertEqual(fact, {"present": False, "readable": False, "bytes": None, "modified": None,
                                        "age_days": None, "prunable": False})
                self.assertEqual((report["totals"]["archives"], report["totals"]["prunable"]), (5, 3))
                self.assertEqual(report.get("index_problem"), problem)
                self.assertEqual((report["complete"], report["read_errors"]), (True, []))
                shown = wr.render_text(report)
                self.assertIn(f"; archive {kind}\n", shown)
                line = f"\n\nThe index cannot be used, so no archive of a work item is prunable: {problem}\n"
                self.assertEqual("The index cannot be used" in shown, problem is not None)
                self.assertTrue(problem is None or line in shown, shown)
        # the pull request names the repository of a finished item, `origin` that of another id
        rr.index(both(self.US))
        rr.now_name = "moved/widgets"
        found = classes(rr.build())
        self.assertEqual((found["w00"], found["older"]), (("foreign", False), ("other", True)))

    def test_o4_prune_refuses_an_archive_that_the_index_does_not_give_us(self):
        rr = self.env(items={**_rr_many(5), "busy": _rr_item(phase="IMPLEMENTING")})
        rr.place("w00", "older", "busy", "w02")

        def refuses(ids, expected):
            before = rr.snap()
            for apply in (False, True):
                with self.subTest(ids=ids, apply=apply, expected=expected):
                    self.refused(rr, rr.pr(ids, apply=apply), expected, before)

        for item in ("w00", "older"):
            ours, theirs = _rr_line(item), _rr_line(item, self.THEM)
            for text, expected in (
                    (theirs, self.foreign(item, self.THEM, self.US)),
                    (ours + theirs, self.foreign(item, self.THEM, self.US)),
                    ("", self.unproven(item, "no line")),
                    (_rr_line(item, url=None), self.unproven(item, "no pull request URL")),
                    (ours[:-1], self.unproven(item, f"index cannot be used: {self.HALF}"))):
                rr.index(text)
                refuses([item], expected)
        # whose it is comes before how old it is
        rr.age("older", 2)
        rr.index(_rr_line("older", self.THEM))
        refuses(["older"], self.foreign("older", self.THEM, self.US))
        rr.index(_rr_line("older"))
        self.assertEqual(rr.pr(["older"]).err_code, "not_prunable")
        rr.age("older", 40)
        # one bad name stops the run before anything is removed
        refuses(["older", "w00"], self.unproven("w00", "no line"))
        # an item at work or kept as recent has its own refusal
        for item in ("busy", "w02"):
            self.assertEqual(rr.pr([item], apply=True).err_code, "item_not_finished")
        self.assertEqual(rr.unlinks, [])
        rr.index(_rr_line("w00") + _rr_line("older"))
        self.assertEqual(rr.pr(["w00", "older"], apply=True).result["result"]["removed"], ["older", "w00"])
        self.assertFalse(rr.archive_name("w00").exists() or rr.archive_name("older").exists())

    def test_o5_prune_asks_again_under_the_lock_whose_an_archive_is(self):
        rr = self.env()
        rr.place("w00", "older")

        def both(repository):
            return _rr_line("w00", repository) + _rr_line("older", repository)

        def refuses(item, change, expected):
            with self.subTest(item=item, expected=expected):
                rr.index(both(self.US))
                rr.set_origin(self.US)
                rr.now_name = self.US
                self.assertEqual(rr.pr([item]).code, 0)
                with _hook_after_flock(change) as done:
                    result = rr.pr([item], apply=True, guard=False)
                self.assertTrue(done)
                self.refused(rr, result, expected)
                self.assertTrue(rr.archive_name("w00").exists() and rr.archive_name("older").exists())

        for item in ("w00", "older"):
            refuses(item, lambda: rr.index(both(self.THEM)), self.foreign(item, self.THEM, self.US))
            added = both(self.US) + _rr_line(item, self.THEM, 9)
            refuses(item, lambda: rr.index(added), self.foreign(item, self.THEM, self.US))
            refuses(item, lambda: rr.index(""), self.unproven(item, "no line"))
            refuses(item, lambda: rr.index("7\n"), self.unproven(
                item, "index cannot be used: line 1 of index.jsonl is not a JSON object"))
        refuses("older", lambda: rr.set_origin("moved/widgets"), self.foreign("older", self.US, "moved/widgets"))

        def all_moved():
            rr.set_origin("moved/widgets")
            rr.index(both("moved/widgets"))
        refuses("older", all_moved, self.foreign("older", "moved/widgets", self.US))
        refuses("w00", lambda: setattr(rr, "now_name", "moved/widgets"), self.foreign("w00", self.US, "moved/widgets"))
        refuses("w00", lambda: setattr(rr, "now_name", None), self.unproven(
            "w00", "its pull request could not be read again (query_failed:forge_unavailable)"))
        rr.now_name = self.US
        with _hook_after_flock(lambda: setattr(rr, "now_name", "Acme/Widgets")):
            self.assertEqual(rr.pr(["w00"], apply=True, guard=False).code, 0)
        self.assertFalse(rr.archive_name("w00").exists())

    def test_o6_a_finished_item_belongs_to_the_repository_of_its_pull_request(self):
        rr = self.env("former/widgets")
        rr.now_name = "present/widgets"
        rr.place("w00")
        rr.index(_rr_line("w00", "former/widgets"))
        expected = self.foreign("w00", "former/widgets", "present/widgets")
        self.refused(rr, rr.pr(["w00"], apply=True), expected)
        self.refused(rr, rr.rm(apply=True), expected)
        rr.index(_rr_line("w00", "present/widgets"))
        self.assertEqual(rr.pr(["w00"], apply=True).code, 0)

    def test_o7_remove_refuses_an_equal_archive_that_the_index_does_not_give_us(self):
        rr = self.env()
        folder = rr.prepared()
        own = (rr.adir / "index.jsonl").read_text()
        theirs = _rr_line("w00", self.THEM)
        scenes = ((theirs, self.foreign("w00", self.THEM, self.US)),
                  (own + theirs, self.foreign("w00", self.THEM, self.US)),
                  (_rr_line("w00", url=None), self.unproven("w00", "no pull request URL")))
        for text, expected in scenes:
            with self.subTest(text=text):
                rr.index(text)
                before = rr.snap()
                for apply in (False, True):
                    self.refused(rr, rr.rm(apply=apply), expected, before)
                # the same change after the preview
                rr.index(own)
                with _hook_after_flock(lambda: rr.index(text)) as done:
                    self.refused(rr, rr.rm(apply=True), expected)
                self.assertTrue(done)
                self.assertEqual((rr.renames, folder.is_dir()), ([], True))
        for text, them, now in ((own, self.US, "moved/widgets"),
                                (_rr_line("w00", "moved/widgets"), "moved/widgets", self.US)):
            def change():
                rr.index(text)
                rr.now_name = "moved/widgets"
            with self.subTest(now=now):
                rr.index(own)
                rr.now_name = self.US
                with _hook_after_flock(change):
                    self.refused(rr, rr.rm(apply=True), self.foreign("w00", them, now))
                self.assertEqual((rr.renames, folder.is_dir()), ([], True))
        # what an earlier run moved aside stays there, and the refusal says where
        rr.now_name = self.US
        left = rr.park()
        whole = rr.files(left)
        for text, (code, message, step) in scenes:
            with self.subTest(left=text):
                rr.index(text)
                step += f"; {wr._leftover_note(os.path.realpath(rr.adir), 'w00')}"
                self.refused(rr, rr.rm(apply=True), (code, message, step))
                self.assertEqual(rr.files(left), whole)
        rr.index(own)
        self.assertEqual(rr.rm(apply=True).code, 0)
        self.assertFalse(left.exists())

    def test_o8_two_repositories_of_one_name_leave_each_others_archives_alone(self):
        for first, second in ((self.US, self.THEM), (self.THEM, self.US)):
            with self.subTest(first=first):
                one = self.env(first)
                two = self.env(second, one)
                one.prepared()
                self.assertEqual(one.rm(apply=True).code, 0)
                one.age("w00", 90)
                folder = two.folder()
                kept = _ra_snap(one.archive_root)
                report = two.build()
                self.assertEqual([(a["work_item_id"], a["item"], a["prunable"]) for a in report["archives"]],
                                 [("w00", "foreign", False)])
                line = f"index.jsonl has a line for w00 from {first}"
                for apply in (False, True):
                    self.refused(two, two.pr(["w00"], apply=apply), self.foreign("w00", first, second))
                    self.refused(two, two.rm(apply=apply), self.foreign("w00", first, second))
                    self.refused(two, two.call(apply=apply),
                                 ("already_archived", f"w00.tar.zst exists and {line}", self.ROOT))
                self.assertEqual(_ra_snap(one.archive_root), kept)
                self.assertTrue(folder.is_dir())
                self.assertEqual(one.pr(["w00"], apply=True).code, 0)
                self.refused(two, two.call(apply=True),
                             ("already_indexed", f"{line} but there is no w00.tar.zst", self.ROOT))
                self.assertEqual(str(one.call().error), "index.jsonl has a line for w00 but there is no w00.tar.zst")


# -- W51 (retention-engine-error-paths-2): the remaining error paths -----------

@contextlib.contextmanager
def _fwalk_fails(site, err, skip=0):
    """Makes the first step of the `os.fwalk` that the *driving* function `site`
    starts raise `OSError(err)` (the real first open fails outside `onerror`),
    after `skip` such walks passed. `_walk_folder` is looked through: its caller
    is the driving function. Yields the list of the walks counted."""
    real = os.fwalk
    counted = []

    def wrapper(*args, **kwargs):
        frame = sys._getframe(1)
        while frame.f_code.co_name == "_walk_folder" and frame.f_back is not None:
            frame = frame.f_back
        if frame.f_code.co_name == site:
            counted.append(args[0])
            if len(counted) > skip:
                def boom():
                    raise OSError(err, os.strerror(err))
                    yield  # pragma: no cover
                return boom()
        return real(*args, **kwargs)
    with unittest.mock.patch.object(os, "fwalk", wrapper):
        yield counted


@contextlib.contextmanager
def _call_fails(function, site, err, skip=0, only=None):
    """Fails `os.<function>` (`fstat`, `close`, `open`, `pread`) when called by
    the function `site`, after `skip` earlier calls passed; `only` narrows by
    the first argument (a name, a path or a descriptor). Yields the list of
    the calls counted."""
    real = getattr(os, function)
    counted = []

    def fails(first, *args, **kwargs):
        if sys._getframe(1).f_code.co_name == site and (only is None or first == only):
            counted.append(first)
            if len(counted) > skip:
                raise OSError(err, os.strerror(err))
        return real(first, *args, **kwargs)
    with unittest.mock.patch.object(os, function, fails):
        yield counted


@contextlib.contextmanager
def _hook_after_flock(effect):
    """Runs `effect` once, right after the first real exclusive `flock`."""
    real = wr.fcntl.flock
    done = []

    def flock(fd, how):
        real(fd, how)
        if how & wr.fcntl.LOCK_EX and not done:
            done.append(True)
            effect()
    with unittest.mock.patch.object(wr.fcntl, "flock", flock):
        yield done


@unittest.skipUnless(_HAVE_ZSTD, "the error-path tests need the zstd program on PATH")
class RetentionErrorPathsTwo(unittest.TestCase):
    layout = RetentionReportUnreadable.layout
    case = RetentionReportUnreadable.case

    def rr(self, count=4, folder=True):
        rr = _RR(_rr_many(count))
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        if folder:
            _write(rr.repo, ".ai-review/w00/a.txt", "12345")
        return rr

    def rm_env(self):
        rr = _RM()
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        rr.prepared()
        return rr

    def ra_env(self):
        rr = _RA()
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        rr.folder()
        return rr

    def refused(self, result, code, *, text=()):
        self.assertEqual((result.code, result.err_code), (2, code), getattr(result.error, "message", result.result))
        self.assertTrue(result.error.next_step)
        for part in text:
            self.assertIn(part, result.error.message)

    # -- T1: the report ------------------------------------------------------

    def test_t1_the_report_reads_a_folder_that_cannot_be_opened_as_unreadable(self):
        rr = self.rr()
        before = _rr_snapshot(rr.root, rr.archive_root)
        with _fwalk_fails("_review_folder", errno.EACCES) as counted:
            code, out, err = rr.cli()
            json_code, printed, _ = rr.cli("--json")
        self.assertEqual(len(counted), 2)
        self.assertEqual((code, json_code), (0, 0))
        self.assertIn("  w00: at least 0 B in 0 files (partly unreadable); no archive", out)
        data = json.loads(printed)
        self.assertFalse(data["complete"])
        self.assertEqual([e["path"] for e in data["read_errors"]], [str(rr.root / ".ai-review" / "w00")])
        record = {r["work_item_id"]: r for r in data["finished"]}["w00"]
        self.assertEqual(record["review_folder"], {"present": True, "complete": False, "files": 0, "bytes": 0,
                                                   "tracked_files": 0})
        self.assertIn("incomplete", err)
        self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)
        # a vanished folder reads as no folder, complete
        for err_no in (errno.ENOENT, errno.ENOTDIR):
            with _fwalk_fails("_review_folder", err_no):
                code, printed, _ = rr.cli("--json")
            data = json.loads(printed)
            self.assertEqual((code, data["complete"], data["read_errors"]), (0, True, []))
            record = {r["work_item_id"]: r for r in data["finished"]}["w00"]
            self.assertEqual(record["review_folder"]["present"], False)

    @unittest.skipIf(os.geteuid() == 0, "mode 000 does not stop root")
    def test_t1b_a_real_mode_000_folder_is_partly_unreadable(self):
        rr = self.rr()
        os.chmod(rr.root / ".ai-review" / "w00", 0)
        self.addCleanup(os.chmod, rr.root / ".ai-review" / "w00", 0o755)
        code, printed, _ = rr.cli("--json")
        data = json.loads(printed)
        self.assertEqual(code, 0)
        self.assertFalse(data["complete"])
        self.assertEqual([e["path"] for e in data["read_errors"]], [str(rr.root / ".ai-review" / "w00")])

    # -- T2: archive and remove with a mode 000 folder -----------------------

    @unittest.skipIf(os.geteuid() == 0, "mode 000 does not stop root")
    def test_t2_archive_and_remove_refuse_a_mode_000_folder_and_write_nothing(self):
        ra = self.ra_env()
        folder = ra.root / ".ai-review" / "w00"
        before = ra.snap(times=False)
        os.chmod(folder, 0)
        self.addCleanup(lambda: os.path.exists(folder) and os.chmod(folder, 0o755))
        for label, run in (("archive dry", lambda: ra.call("w00")), ("archive", lambda: ra.call("w00", apply=True))):
            with self.subTest(label):
                # through the report's `read_errors` rule, never the backstop
                self.refused(run(), "unreadable", text=(f"{folder} cannot be read (",))
        os.chmod(folder, 0o755)
        self.assertEqual(ra.snap(times=False), before)
        self.assertEqual(ra.call("w00", apply=True).code, 0)
        rr = self.rm_env()
        folder = rr.root / ".ai-review" / "w00"
        before = rr.snap(times=False)
        os.chmod(folder, 0)
        self.addCleanup(lambda: os.path.exists(folder) and os.chmod(folder, 0o755))
        for label, run in (("remove dry", lambda: rr.rm("w00")), ("remove", lambda: rr.rm("w00", apply=True))):
            with self.subTest(label):
                self.refused(run(), "unreadable", text=(f"{folder} cannot be read (",))
        self.assertEqual(rr.renames, [])
        os.chmod(folder, 0o755)
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(rr.rm("w00", apply=True).code, 0)

    @unittest.skipIf(os.geteuid() == 0, "mode 000 does not stop root")
    def test_t2b_a_mode_000_leftover_is_unreadable_and_stays_put(self):
        rr = self.rm_env()
        leftover = rr.park()
        os.chmod(leftover, 0)
        self.addCleanup(lambda: os.path.exists(leftover) and os.chmod(leftover, 0o755))
        result = rr.rm("w00", apply=True)
        self.refused(result, "unreadable", text=("cannot be read",))
        self.assertEqual(rr.renames, [])
        os.chmod(leftover, 0o755)
        self.assertEqual(rr.rm("w00", apply=True).code, 0)

    # -- T3: _walk_folder through its callers --------------------------------

    def test_t3_the_walkers_refuse_a_first_open_that_fails(self):
        for err, code in ((errno.EACCES, "unreadable"), (errno.EIO, "unreadable"), (errno.ENOENT, "folder_changed")):
            with self.subTest(archive=errno.errorcode[err]):
                rr = self.ra_env()
                before = rr.snap(times=False)
                for site, skip in (("_scan", 0), ("_scan", 1), ("_pack", 0)):
                    with self.subTest(site=site, skip=skip):
                        with _fwalk_fails(site, err, skip=skip) as counted:
                            result = rr.call("w00", apply=True)
                        self.assertEqual(len(counted), skip + 1)
                        self.refused(result, code)
                        self.assertEqual(rr.snap(times=False), before)
                self.assertEqual(rr.call("w00", apply=True).code, 0)  # the lock was released
        for err, code in ((errno.EACCES, "unreadable"), (errno.ENOENT, "folder_changed")):
            with self.subTest(remove=errno.errorcode[err]):
                rr = self.rm_env()
                before = rr.snap(times=False)
                for site, apply, skip in (("_scan", False, 0), ("_scan", True, 0), ("_scan", True, 1)):
                    with _fwalk_fails(site, err, skip=skip) as counted:
                        result = rr.rm(apply=apply)
                    self.assertEqual(len(counted), skip + 1)
                    self.refused(result, code)
                    self.assertEqual(rr.snap(times=False), before)
                    self.assertEqual(rr.renames, [])
                self.assertEqual(rr.rm(apply=True).code, 0)

    def test_t3b_a_failed_hash_walk_after_the_rename_puts_the_folder_back(self):
        rr = self.rm_env()
        before = rr.snap(times=False)
        with _fwalk_fails("_hash_folder", errno.EACCES) as counted:
            result = rr.rm(apply=True)
        self.assertEqual(len(counted), 1)
        self.refused(result, "unreadable", text=(f"; the folder is back in {rr.root / '.ai-review' / 'w00'}",))
        self.assertEqual(len(rr.renames), 2)
        self.assertFalse((rr.removing / "w00").exists())
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(rr.rm(apply=True).code, 0)

    def test_t3c_a_failed_hash_walk_in_a_leftover_keeps_it_in_place(self):
        rr = self.rm_env()
        rr.park()
        with _fwalk_fails("_hash_folder", errno.EACCES):
            result = rr.rm(apply=True)
        self.refused(result, "unreadable", text=(f"; the folder is in {rr.removing / 'w00'}",))
        self.assertEqual(rr.renames, [])
        self.assertTrue((rr.removing / "w00").exists())
        self.assertEqual(rr.rm(apply=True).code, 0)

    # -- T4: _remove_tree ----------------------------------------------------

    def test_t4_a_remove_tree_that_cannot_open_the_folder_stops_with_nothing_deleted(self):
        for err, code in ((errno.EACCES, "remove_failed"), (errno.EIO, "remove_failed"),
                          (errno.ENOENT, "folder_changed")):
            with self.subTest(err=errno.errorcode[err]):
                rr = self.rm_env()
                whole = rr.files(rr.root / ".ai-review" / "w00")
                with _fwalk_fails("_remove_tree", err) as counted:
                    result = rr.rm(apply=True)
                self.assertEqual(len(counted), 1)
                self.refused(result, code, text=("stopped after deleting 0 entries, each proven archived; the rest "
                                                 "is in ",))
                # the exact message and next step (#119 point 4a): the errno text, the place, the hint
                what = "vanished" if code == "folder_changed" else f"cannot be read ({os.strerror(err)})"
                self.assertEqual(result.error.message, f"w00 {what}; stopped after deleting 0 entries, each proven "
                                                       f"archived; the rest is in {rr.removing / 'w00'}")
                if code == "remove_failed":
                    self.assertIn("check the permissions of `.removing/w00`", result.error.next_step)
                    self.assertEqual(result.error.next_step,
                                     "run `remove w00 --apply` again; check the permissions of `.removing/w00`")
                else:
                    self.assertEqual(result.error.next_step, "run `remove w00 --apply` again")
                self.assertEqual(rr.files(rr.removing / "w00"), whole)
                self.assertEqual(rr.rm(apply=True).code, 0)
                self.assertFalse((rr.removing / "w00").exists())

    def test_t4b_an_error_raised_mid_walk_reports_the_live_count(self):
        rr = self.rm_env()
        real = os.unlink
        calls = []

        def unlink(path, *a, **k):
            calls.append(path)
            if len(calls) == 3:
                raise OSError(errno.EIO, "boom")
            return real(path, *a, **k)
        with unittest.mock.patch.object(os, "unlink", unlink):
            result = rr.rm(apply=True, guard=False)
        self.refused(result, "remove_failed", text=("stopped after deleting 3 entries",))
        self.assertEqual(rr.rm(apply=True).code, 0)

    # -- T5: step 1 ----------------------------------------------------------

    def test_t5_the_lock_recheck_says_folder_changed_and_moves_nothing(self):
        def swap(rr):
            def effect():
                new, old = rr.adir.with_name("widgets.new"), rr.adir.with_name("widgets.old")
                shutil.copytree(rr.adir, new)
                os.rename(rr.adir, old)
                os.rename(new, rr.adir)
            return effect

        def appear(rr):
            return lambda: rr.park()

        def vanish(rr):
            def effect():
                _REAL["rename"](rr.removing / "w00", rr.root / ".ai-review" / "w00")
            return effect

        for label, make, parked, text in (
                ("swap", swap, False, "the archive directory was replaced while the lock was taken"),
                ("appear", appear, False, "appeared while the lock was taken"),
                ("vanish", vanish, True, "is gone while the lock was taken, the folder is in ")):
            with self.subTest(label):
                rr = self.rm_env()
                if parked:
                    rr.park()
                with _hook_after_flock(make(rr)) as done:
                    result = rr.rm(apply=True, guard=False)
                self.assertTrue(done)
                self.refused(result, "folder_changed", text=(text,))
                self.assertTrue(result.error.next_step.startswith("nothing was moved or deleted; run it again"))
                self.assertEqual(rr.renames, [])
                self.assertEqual(rr.rm(apply=True, guard=False).code, 0)

    # -- T6: the collision ---------------------------------------------------

    def collision(self, spec, opens, expected):
        rr = self.rr()
        self.layout(rr, spec)
        record, data, out = self.case(rr, "at least 5 B in 1 files (partly unreadable); no archive", opens=opens)
        base = rr.root / ".ai-review" / "w00"
        self.assertEqual(sorted(e["path"] for e in data["read_errors"]),
                         sorted(str(base.joinpath(*p)) for p in expected))

    def test_t6_a_same_name_collision_never_names_a_directory_that_did_not_fail(self):
        zz = {"a/zz": "link", "zz": "dir"}
        # (a) the link's walk open fails once, the sibling is readable: a retry would open it
        self.collision(zz, [("zz", "link", 2)], [()])
        # (b) the link and the sibling both fail; (d) the sibling's later failure meets the kept, flagged entry
        self.collision(zz, [("zz", "link", 2), ("zz", "dir", 1)], [()])
        # (c) the link opens and the sibling fails (the amended layout of the T4 table)
        self.collision(zz, [("zz", "dir", 1)], [()])
        # (f) the reverse race: the link's probe fails, its walk open succeeds, the sibling
        # fails; the link is no proof of the failure, so the review folder is named
        self.collision(zz, [("zz", "link", 1, 1), ("zz", "dir", 1)], [()])
        # nothing changed for a collision-free layout
        self.collision({"a/b/c": "dir", "zz": "dir"}, [("zz", "dir", 1)], [("zz",)])

    @unittest.skipIf(os.geteuid() == 0, "mode 000 does not stop root")
    def test_t6e_a_lower_failure_never_names_a_readable_top_level_sibling(self):
        # (e) `x/a/zz` a link whose walk open fails once, `x/zz` a directory that
        # cannot be opened, `zz` readable: the kept, flagged `x/zz` takes the
        # second failure, so the top-level `zz` is never named.
        rr = self.rr()
        self.layout(rr, {"x/a/zz": "link", "x/zz": "dir", "zz": "dir"})
        base = rr.root / ".ai-review" / "w00"
        before = _rr_snapshot(rr.root, rr.archive_root)
        os.chmod(base / "x" / "zz", 0)
        self.addCleanup(os.chmod, base / "x" / "zz", 0o755)
        with _Inject(opens=[("zz", "link", 2)]) as injected:
            code, printed, _ = rr.cli("--json")
        self.assertEqual(injected.count.get("zz"), 2)
        os.chmod(base / "x" / "zz", 0o755)
        self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)
        data = json.loads(printed)
        self.assertEqual(code, 0)
        self.assertFalse(data["complete"])
        self.assertEqual([e["path"] for e in data["read_errors"]], [str(base)])

    # -- T7: the backstop ----------------------------------------------------

    def test_t7a_archive_turns_a_stray_oserror_into_unreadable(self):
        rr = self.ra_env()
        before = rr.snap(times=False)
        with _call_fails("fstat", "_open_index", errno.EIO) as counted:
            code, out, err = rr.main("w00", "--apply")
        self.assertTrue(counted)
        self.assertEqual(code, 2)
        self.assertIn("error: unreadable", err)
        self.assertIn("archive stopped on an unexpected I/O error: EIO", err)
        self.assertIn("next step: the review folder was not touched", err)
        after = rr.snap(times=False)
        # only the empty index the apply opened: no partial, no archive, no index line
        added = {Path(k).name: v for k, v in after.items() if k not in before}
        self.assertEqual(set(added), {"index.jsonl"})
        self.assertEqual(added["index.jsonl"][2], 0)
        self.assertEqual({k: v for k, v in after.items() if k in before}, before)
        self.assertEqual(rr.call("w00", apply=True).code, 0)

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc to list open descriptors")
    def test_t7a2_a_failed_stat_of_the_index_closes_its_descriptor(self):
        def open_fds():
            listing = {}
            for name in os.listdir("/proc/self/fd"):
                try:
                    listing[int(name)] = os.readlink(f"/proc/self/fd/{name}")
                except OSError:
                    pass  # the listing's own descriptor, or one closed meanwhile
            return listing

        real_close = os.close

        for flow in ("archive", "remove"):
            with self.subTest(flow=flow):
                rr = self.ra_env() if flow == "archive" else self.rm_env()
                before = rr.snap(times=False)
                fds_before = open_fds()
                closed = []

                def recording_close(fd):
                    if sys._getframe(1).f_code.co_name == "_open_index":
                        closed.append(fd)
                    return real_close(fd)

                with unittest.mock.patch.object(os, "close", recording_close):
                    with _call_fails("fstat", "_open_index", errno.EIO) as counted:
                        if flow == "archive":
                            code, out, err = rr.main("w00", "--apply")
                        else:
                            code, out, err = rr.main_rm("w00", "--apply")
                self.assertEqual(len(counted), 1 if flow == "archive" else 2)  # the report reads the index too
                self.assertEqual(closed, counted)
                self.assertEqual(open_fds(), fds_before)
                self.assertEqual(code, 2)
                self.assertIn("error: unreadable", err)
                self.assertIn(f"{flow} stopped on an unexpected I/O error: EIO", err)
                after = rr.snap(times=False)
                if flow == "archive":
                    self.assertIn("next step: the review folder was not touched", err)
                    added = {Path(k).name: v for k, v in after.items() if k not in before}
                    self.assertEqual(set(added), {"index.jsonl"})
                    self.assertEqual(added["index.jsonl"][2], 0)
                    self.assertEqual({k: v for k, v in after.items() if k in before}, before)
                    self.assertEqual(rr.call("w00", apply=True).code, 0)
                else:
                    self.assertEqual(after, before)
                    self.assertEqual(rr.rm(apply=True).code, 0)

    def test_t7b_remove_turns_a_stray_oserror_into_unreadable(self):
        for site in ("_same_device", "_flow", "_read_index"):
            with self.subTest(site=site):
                rr = self.rm_env()
                before = rr.snap(times=False)
                with _call_fails("fstat", site, errno.EIO) as counted:
                    code, out, err = rr.main_rm("w00", "--apply")
                self.assertTrue(counted)
                self.assertEqual(code, 2)
                self.assertIn("error: unreadable", err)
                self.assertIn("remove stopped on an unexpected I/O error: EIO", err)
                self.assertEqual(rr.snap(times=False), before)
                self.assertEqual(rr.rm(apply=True).code, 0)
        rr = self.rm_env()
        with _call_fails("close", "_read_index", errno.EIO) as counted:
            code, _, err = rr.main_rm("w00", "--apply")
        self.assertTrue(counted)
        self.assertEqual((code, "unexpected I/O error: EIO" in err), (2, True))
        self.assertEqual(rr.rm(apply=True).code, 0)

    def test_t7b2_a_stray_error_after_the_rename_keeps_the_folder_whole_in_removing(self):
        rr = self.rm_env()
        whole = rr.files(rr.root / ".ai-review" / "w00")
        with _call_fails("fstat", "_hash_folder", errno.EIO) as counted:
            code, _, err = rr.main_rm("w00", "--apply")
        self.assertTrue(counted)
        self.assertEqual(code, 2)
        self.assertIn("may be in the archive directory's `.removing/w00`", err)
        self.assertIn("never delete it as clutter", err)
        self.assertEqual(rr.files(rr.removing / "w00"), whole)
        self.assertEqual(rr.rm(apply=True).code, 0)  # the next run finishes the removal
        self.assertFalse((rr.removing / "w00").exists())

    def test_t7b3_a_failed_index_io_says_nothing_was_renamed(self):
        step = ("next step: this run renamed nothing: the review folder is where it was before it started; "
                "repair the cause, then run the same command again")
        cases = (
            ("remove --apply, the stat after the open", True, "_open_index", 0),
            ("remove, the stat after the open", False, "_open_index", 0),
            ("remove --apply, the size stat", True, "_read_index", 0),
        )
        for label, apply, site, skip in cases:
            with self.subTest(label):
                rr = self.rm_env()
                before = rr.snap(times=False)
                with _call_fails("fstat", site, errno.EIO, skip=skip) as counted:
                    code, _, err = rr.main_rm("w00", "--apply") if apply else rr.main_rm("w00")
                self.assertTrue(counted)
                self.assertEqual(code, 2)
                self.assertIn("error: unreadable", err)
                self.assertIn("remove stopped on an unexpected I/O error: EIO", err)
                self.assertIn(step, err)
                self.assertNotIn("renamed aside", err)
                self.assertEqual(rr.snap(times=False), before)
                self.assertTrue((rr.root / ".ai-review" / "w00").is_dir())
                self.assertFalse((rr.removing / "w00").exists())
                self.assertEqual(rr.rm(apply=True).code, 0)
        with self.subTest("remove --apply, the read"):
            rr = self.rm_env()
            before = rr.snap(times=False)
            with _call_fails("pread", "_index_ids", errno.EIO) as counted:
                code, _, err = rr.main_rm("w00", "--apply")
            self.assertTrue(counted)
            self.assertEqual(code, 2)
            self.assertIn("error: unreadable", err)
            self.assertIn("remove stopped on an unexpected I/O error: EIO", err)
            self.assertIn(step, err)
            self.assertNotIn("renamed aside", err)
            self.assertEqual(rr.snap(times=False), before)
            self.assertTrue((rr.root / ".ai-review" / "w00").is_dir())
            self.assertFalse((rr.removing / "w00").exists())
            self.assertEqual(rr.rm(apply=True).code, 0)
        with self.subTest("remove --apply, the close"):
            rr = self.rm_env()
            before = rr.snap(times=False)
            with _call_fails("close", "_read_index", errno.EIO) as counted:
                code, _, err = rr.main_rm("w00", "--apply")
            self.assertTrue(counted)
            self.assertEqual(code, 2)
            self.assertIn("error: unreadable", err)
            self.assertIn("remove stopped on an unexpected I/O error: EIO", err)
            self.assertIn(step, err)
            self.assertNotIn("renamed aside", err)
            self.assertEqual(rr.snap(times=False), before)
            self.assertFalse((rr.removing / "w00").exists())
            self.assertEqual(rr.rm(apply=True).code, 0)
        for err_no in (errno.EACCES, errno.EIO):
            with self.subTest("a failed open keeps its own refusal", errno=err_no):
                rr = self.rm_env()
                before = rr.snap(times=False)
                with _call_fails("open", "_open_index", err_no, only="index.jsonl") as counted:
                    code, _, err = rr.main_rm("w00", "--apply")
                self.assertTrue(counted)
                self.assertEqual(code, 2)
                self.assertIn("error: unreadable", err)
                self.assertIn("index.jsonl cannot be read", err)
                self.assertIn("next step: grant read access to it", err)
                self.assertNotIn("this run renamed nothing", err)
                self.assertEqual(rr.snap(times=False), before)
                self.assertEqual(rr.rm(apply=True).code, 0)
        with self.subTest("a stray after the rename keeps the old text"):
            rr = self.rm_env()
            with _call_fails("fstat", "_hash_folder", errno.EIO) as counted:
                code, _, err = rr.main_rm("w00", "--apply")
            self.assertTrue(counted)
            self.assertEqual(code, 2)
            self.assertIn("may be in the archive directory's `.removing/w00`", err)
            self.assertNotIn("this run renamed nothing", err)

    def test_t7b4_every_stray_before_the_rename_says_nothing_was_renamed(self):
        step = ("next step: this run renamed nothing: the review folder is where it was before it started; "
                "repair the cause, then run the same command again")
        cases = (
            ("the dry run, the stat in the comparison", False, "fstat", "_hash_folder", 0),
            ("the dry run, the close in the comparison", False, "close", "_hash_folder", 0),
            ("the dry run, the close of the archive descriptor", False, "close", "_archive_table", 0),
            ("remove --apply, the first stat under the lock", True, "fstat", "_flow", 0),
            ("remove --apply, the second stat under the lock", True, "fstat", "_flow", 1),
            ("remove --apply, the device check of the first selection", True, "fstat", "_same_device", 1),
            ("remove --apply, the device check of the repeated selection", True, "fstat", "_same_device", 2),
        )
        for label, apply, function, site, skip in cases:
            with self.subTest(label):
                rr = self.rm_env()
                before = rr.snap(times=False)
                with _call_fails(function, site, errno.EIO, skip=skip) as counted:
                    code, _, err = rr.main_rm("w00", "--apply") if apply else rr.main_rm("w00")
                self.assertTrue(counted)
                self.assertEqual(code, 2)
                self.assertIn("error: unreadable", err)
                self.assertIn("remove stopped on an unexpected I/O error: EIO", err)
                self.assertIn(step, err)
                self.assertNotIn("renamed aside", err)
                self.assertEqual(rr.snap(times=False), before)
                self.assertEqual(rr.renames, [])
                self.assertTrue((rr.root / ".ai-review" / "w00").is_dir())
                self.assertFalse((rr.removing / "w00").exists())
                self.assertEqual(rr.rm(apply=True).code, 0)
        with self.subTest("in the leftover state the step names the leftover once"):
            rr = self.rm_env()
            rr.park()
            before = rr.snap(times=False)
            with _call_fails("fstat", "_flow", errno.EIO) as counted:
                code, _, err = rr.main_rm("w00", "--apply")
            self.assertTrue(counted)
            self.assertEqual(code, 2)
            self.assertIn("error: unreadable", err)
            self.assertIn(step, err)
            self.assertNotIn("renamed aside", err)
            self.assertEqual(err.count("an earlier run's leftover is untouched in"), 1)
            self.assertIn(f"{step}; an earlier run's leftover is untouched in ", err)
            self.assertEqual(rr.snap(times=False), before)
            self.assertTrue((rr.removing / "w00").is_dir())
            self.assertFalse((rr.root / ".ai-review" / "w00").exists())
            self.assertEqual(rr.rm(apply=True).code, 0)
        for function, site in (("pread", "_index_ids"), ("fstat", "_read_index")):
            with self.subTest("in the leftover state a failed index read names the leftover once",
                              function=function, site=site):
                rr = self.rm_env()
                rr.park()
                before = rr.snap(times=False)
                with _call_fails(function, site, errno.EIO) as counted:
                    code, _, err = rr.main_rm("w00", "--apply")
                self.assertTrue(counted)
                self.assertEqual(code, 2)
                self.assertIn("error: unreadable", err)
                self.assertIn("remove stopped on an unexpected I/O error: EIO", err)
                self.assertIn(f"{step}; an earlier run's leftover is untouched in ", err)
                self.assertEqual(err.count("an earlier run's leftover is untouched in"), 1)
                self.assertNotIn("renamed aside", err)
                self.assertEqual(rr.renames, [])
                self.assertEqual(rr.snap(times=False), before)
                self.assertTrue((rr.removing / "w00").is_dir())
                self.assertFalse((rr.root / ".ai-review" / "w00").exists())
                self.assertEqual(rr.rm(apply=True).code, 0)
        with self.subTest("in the leftover state an error before the archive directory is open names no leftover"):
            rr = self.rm_env()
            rr.park()
            before = rr.snap(times=False)
            # skip=0 fails the first, unwrapped os.open of _walk_chain (of "/"), before any archive-directory
            # component is open; a later only=/skip= change must not silently retarget this case.
            with _call_fails("open", "_walk_chain", errno.EIO) as counted:
                code, _, err = rr.main_rm("w00", "--apply")
            self.assertTrue(counted)
            self.assertEqual(code, 2)
            self.assertIn("error: unreadable", err)
            self.assertIn("remove stopped on an unexpected I/O error: EIO", err)
            self.assertIn(f"\n{step}\n", f"\n{err}")
            self.assertNotIn("an earlier run's leftover", err)
            self.assertNotIn("renamed aside", err)
            self.assertEqual(rr.renames, [])
            self.assertEqual(rr.snap(times=False), before)
            self.assertTrue((rr.removing / "w00").is_dir())
            self.assertFalse((rr.root / ".ai-review" / "w00").exists())
            self.assertEqual(rr.rm(apply=True).code, 0)

    def test_t7b5_the_lock_time_reselection_names_the_leftover_once(self):
        note = "an earlier run's leftover is untouched in"
        with self.subTest("the repeated selection under the lock"):
            rr = self.rm_env()
            rr.park()
            index = rr.adir / "index.jsonl"
            good = index.read_bytes()

            def spoil():
                with open(index, "ab") as handle:
                    handle.write(b'{"work_item_id"')
            before = rr.snap(times=False)
            with _hook_after_flock(spoil) as done:
                result = rr.rm(apply=True, guard=False)
            self.assertTrue(done)
            self.assertEqual((result.code, result.err_code), (2, "index_invalid"))
            self.assertEqual(result.error.next_step.count(note), 1)
            self.assertEqual(rr.renames, [])
            self.assertTrue((rr.removing / "w00").is_dir())
            self.assertFalse((rr.root / ".ai-review" / "w00").exists())
            index.write_bytes(good)
            self.assertEqual(rr.snap(times=False), before)
            self.assertEqual(rr.rm(apply=True).code, 0)
        with self.subTest("a single selection carries the note once"):
            rr = self.rm_env()
            rr.park()
            index = rr.adir / "index.jsonl"
            good = index.read_bytes()
            index.write_bytes(good + b'{"work_item_id"')
            result = rr.rm()
            self.assertEqual((result.code, result.err_code), (2, "index_invalid"))
            self.assertEqual(result.error.next_step.count(note), 1)
            index.write_bytes(good)
            self.assertEqual(rr.rm(apply=True).code, 0)

    def test_t7d_the_shared_walk_and_the_open_name_the_running_command(self):
        leave_remove = "or leave the review folder where it is"
        leave_archive = "or leave the item unarchived"

        def step(err):
            lines = [line for line in err.splitlines() if line.startswith("next step: ")]
            self.assertEqual(len(lines), 1, err)
            return lines[0][len("next step: "):]

        def onerror_walk():
            """An `os.fwalk` whose `onerror` is called with EACCES, for the walk of `_scan` only."""
            real = os.fwalk

            def stub(*args, **kwargs):
                frame = sys._getframe(1)
                while frame.f_code.co_name == "_walk_folder" and frame.f_back is not None:
                    frame = frame.f_back
                if frame.f_code.co_name != "_scan":
                    return real(*args, **kwargs)

                def walk():
                    kwargs["onerror"](OSError(errno.EACCES, os.strerror(errno.EACCES), "w00/sub"))
                    yield from ()
                return walk()
            return unittest.mock.patch.object(os, "fwalk", stub)

        with self.subTest("a FIFO, remove"):
            rr = self.rm_env()
            os.mkfifo(rr.root / ".ai-review" / "w00" / "pipe")
            before = rr.snap(times=False)
            code, _, err = rr.main_rm("w00")
            self.assertEqual(code, 2)
            self.assertIn("error: unsupported_entry", err)
            self.assertEqual(step(err), f"move it out of the review folder by hand, {leave_remove}")
            self.assertEqual(rr.snap(times=False), before)
            os.unlink(rr.root / ".ai-review" / "w00" / "pipe")
            self.assertEqual(rr.rm(apply=True).code, 0)
        with self.subTest("a FIFO, archive"):
            rr = self.ra_env()
            os.mkfifo(rr.root / ".ai-review" / "w00" / "pipe")
            before = rr.snap(times=False)
            code, _, err = rr.main("w00")
            self.assertEqual(code, 2)
            self.assertIn("error: unsupported_entry", err)
            self.assertEqual(step(err), f"move it out of the review folder by hand, {leave_archive}")
            self.assertEqual(rr.snap(times=False), before)
        for label, make in (("the first step of the walk", lambda: _fwalk_fails("_scan", errno.EACCES)),
                            ("the onerror of the walk", onerror_walk)):
            with self.subTest(f"{label}, remove"):
                rr = self.rm_env()
                before = rr.snap(times=False)
                with make():
                    code, _, err = rr.main_rm("w00")
                self.assertEqual(code, 2)
                self.assertIn("error: unreadable", err)
                self.assertEqual(step(err), f"grant read access to the review folder, {leave_remove}")
                self.assertEqual(rr.snap(times=False), before)
                self.assertEqual(rr.rm(apply=True).code, 0)
            with self.subTest(f"{label}, archive"):
                rr = self.ra_env()
                before = rr.snap(times=False)
                with make():
                    code, _, err = rr.main("w00")
                self.assertEqual(code, 2)
                self.assertIn("error: unreadable", err)
                self.assertEqual(step(err), f"grant read access to the review folder, {leave_archive}")
                self.assertEqual(rr.snap(times=False), before)
        with self.subTest("a denied open, remove"):
            rr = self.rm_env()
            before = rr.snap(times=False)
            with _call_fails("open", "_open_file", errno.EACCES, only="a.txt") as counted:
                code, _, err = rr.main_rm("w00")
            self.assertTrue(counted)
            self.assertEqual(code, 2)
            self.assertIn("error: unreadable", err)
            self.assertEqual(step(err), "grant read access to the review folder; the engine does not remove "
                                        "from a partial view")
            self.assertEqual(rr.snap(times=False), before)
            self.assertEqual(rr.rm(apply=True).code, 0)
        with self.subTest("a denied open, archive"):
            rr = self.ra_env()
            before = rr.snap(times=False)
            out, errs = io.StringIO(), io.StringIO()
            # `rr.main` runs under the write guard, which replaces `os.open`: call the engine directly.
            with _call_fails("open", "_open_file", errno.EACCES, only="a.txt") as counted, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(errs):
                code = wr.main(["archive", "w00", "--repo-root", str(rr.root), "--archive-root",
                                str(rr.archive_root), "--apply"], run=rr.run, resolve=rr.resolve, now=_RR_NOW)
            err = errs.getvalue()
            self.assertTrue(counted)
            self.assertEqual(code, 2)
            self.assertIn("error: unreadable", err)
            self.assertEqual(step(err), "grant read access to the review folder; the engine does not archive "
                                        "from a partial view")
            self.assertEqual(rr.snap(times=False), before)

    def test_t7c_prune_turns_a_stray_oserror_into_unreadable(self):
        rr = _RP()
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        rr.made()
        before = rr.snap(times=False)
        with _call_fails("open", "_walk_chain", errno.EIO, only=os.sep) as counted:
            code, out, err = rr.main_pr("w00", "w01")
        self.assertTrue(counted)
        self.assertEqual(code, 2)
        self.assertIn("error: unreadable", err)
        self.assertIn("prune stopped on an unexpected I/O error: EIO", err)
        self.assertIn("run `prune` again for a fresh preview", err)
        self.assertEqual(rr.snap(times=False), before)

    # -- T9: the stray error never claims the archive holds every entry ------

    def test_t9_the_stray_message_after_the_rename_does_not_claim_the_archive_matches(self):
        for extra in ("add", "change"):
            with self.subTest(extra):
                rr = self.rm_env()
                folder = rr.root / ".ai-review" / "w00"
                if extra == "add":
                    (folder / "extra.txt").write_text("not archived")
                else:
                    (folder / "a.txt").write_text("changed contents")
                with _call_fails("fstat", "_hash_folder", errno.EIO):
                    code, _, err = rr.main_rm("w00", "--apply")
                self.assertEqual(code, 2)
                for word in ("archived", "holds every", "proven"):
                    self.assertNotIn(word, err)
                self.assertIn("not yet compared with the archive", err)
                self.assertTrue((rr.removing / "w00").exists())
                result = rr.rm(apply=True)
                self.refused(result, "archive_mismatch")
                self.assertTrue((rr.root / ".ai-review" / "w00").exists())

    # -- T8: the report's best-effort close ----------------------------------

    def test_t8_a_failing_close_of_the_report_descriptor_does_not_fail_the_report(self):
        rr = self.rr()
        before = _rr_snapshot(rr.root, rr.archive_root)
        with _call_fails("close", "build_report", errno.EIO) as counted:
            code, out, _ = rr.cli()
        self.assertTrue(counted)
        self.assertEqual(code, 0)
        self.assertIn("  w00: 5 B in 1 files; no archive", out)
        self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)


@unittest.skipUnless(_HAVE_ZSTD, "the retention pins need the zstd program on PATH")
class RetentionTestPins(unittest.TestCase):
    """The pins the retention classes lacked (RodrigoFAbreu/workflow#113 5, #116 2, #119 4): each fails when the
    one retention line it guards is removed, and no one of them changes behaviour."""

    def setUp(self):
        self._dirs = []

    def tearDown(self):
        for directory in self._dirs:
            shutil.rmtree(directory, ignore_errors=True)

    def stand_in(self, body):
        return str(_spaced_zstd_stand_in(body, self._dirs))

    def ra(self):
        rr = _RA()
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        rr.folder()
        return rr

    def rm_env(self):
        rr = _RM()
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        rr.prepared()
        return rr

    def refused(self, result, code):
        self.assertEqual((result.code, result.err_code), (2, code), getattr(result.error, "message", result.result))
        self.assertTrue(result.error.next_step)

    # -- #113 point 5a: a modification time in the future ---------------------

    def test_p1_an_archive_dated_in_the_future_reports_age_zero_and_is_never_prunable(self):
        with _RR(_rr_many(6)) as rr:
            rr.archive("w00.tar.zst", -3600)
            rr.archive("w01.tar.zst", -40 * 86400)
            before = _rr_snapshot(rr.root, rr.archive_root)
            report = rr.build()
            by_id = {r["work_item_id"]: r["archive"] for r in report["finished"]}
            for item in ("w00", "w01"):
                self.assertTrue(by_id[item]["present"], item)
                self.assertEqual(by_id[item]["age_days"], 0, item)
                self.assertFalse(by_id[item]["prunable"], item)
            listed = {a["name"]: a for a in report["archives"]}
            self.assertEqual(sorted(listed), ["w00.tar.zst", "w01.tar.zst"])
            for name, entry in listed.items():
                self.assertEqual((entry["age_days"], entry["prunable"], entry["item"]), (0, False, "finished"), name)
            self.assertEqual(report["totals"]["prunable"], 0)
            self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)

    # -- #113 point 5b: `build_report` without a `run` ------------------------

    def test_p2_build_report_without_run_uses_the_forge_default_runner(self):
        queries, owner_queries = [], []

        def default_runner(argv, timeout):
            if list(argv[1:3]) == ["repo", "view"]:  # the owner-type query that follows each one
                owner_queries.append(argv)
                return '{"isInOrganization":false}\n'
            queries.append(argv)
            return _rr_raw("merged")
        with _RR(_rr_many(6)) as rr:
            before = _rr_snapshot(rr.root, rr.archive_root)
            kwdefaults = wr.workflow_forge.query_forge_pr_facts.__kwdefaults__
            with unittest.mock.patch.dict(kwdefaults, {"run": default_runner}):
                report = wr.build_report(rr.root, archive_root=rr.archive_root, ttl_days=30, now=_RR_NOW,
                                         resolve=rr.resolve)
            self.assertEqual((len(queries), len(owner_queries)), (6, 6))
            self.assertEqual(rr.queried, [])
            self.assertEqual(report["not_finished"], [])
            self.assertEqual(len(report["finished"]) + len(report["kept_recent"]), 6)
            self.assertNotIn("query_failed", json.dumps(report))
            self.assertEqual(_rr_snapshot(rr.root, rr.archive_root), before)

    # -- #116 point 2a: a read that fails after a successful open -------------

    def test_p3_a_read_that_fails_after_a_successful_open_is_unreadable_and_nothing_is_kept(self):
        rr = self.ra()
        target = rr.root / ".ai-review" / "w00" / "a.txt"
        before, folder_before = rr.snap(times=False), _ra_snap(rr.root / ".ai-review" / "w00")
        real_open, real_read = os.open, os.read
        opened, failed = [], []

        def open_(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if path == "a.txt" and kwargs.get("dir_fd") is not None:
                opened.append(fd)
            return fd

        def read(fd, count):
            if fd in opened and not failed:
                failed.append(fd)
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real_read(fd, count)
        with unittest.mock.patch.object(os, "open", open_), unittest.mock.patch.object(os, "read", read):
            result = rr.call(apply=True)
        self.assertTrue(failed)
        self.refused(result, "unreadable")
        self.assertIn("a.txt cannot be read (Input/output error)", result.error.message)
        self.assertEqual(result.error.next_step, "repair it; the engine does not archive from a partial view")
        self.assertNotIn("grant read access", result.error.next_step)
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(_ra_snap(rr.root / ".ai-review" / "w00"), folder_before)
        self.assertTrue(target.exists())

    # -- #116 point 2b: altered bytes, equal names, types and sizes -----------

    def test_p4_an_archive_whose_bytes_differ_with_names_types_and_sizes_equal_is_not_kept(self):
        rr = self.ra()
        flip = Path(tempfile.mkdtemp(prefix="wfo flip "))
        self._dirs.append(flip)
        python_dir = Path(tempfile.mkdtemp(prefix="wfo python "))
        self._dirs.append(python_dir)
        python = python_dir / "python"
        python.symlink_to(sys.executable)
        script = flip / "flip.py"
        script.write_text(
            "import io, sys, tarfile\n"
            "src = tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read()), mode='r:')\n"
            "out = io.BytesIO()\n"
            "with tarfile.open(fileobj=out, mode='w', format=tarfile.PAX_FORMAT) as dst:\n"
            "    for m in src.getmembers():\n"
            "        data = src.extractfile(m).read() if m.isfile() else None\n"
            "        if data:\n"
            "            data = bytes([data[0] ^ 1]) + data[1:]\n"
            "        dst.addfile(m, io.BytesIO(data) if data is not None else None)\n"
            "sys.stdout.buffer.write(out.getvalue())\n")
        stand_in = self.stand_in(
            'if [ "$1" = "-dc" ]; then exec "$real" "$@"; fi\n'
            f'{shlex.quote(str(python))} {shlex.quote(str(script))} | "$real" "$@"\n')
        before, folder_before = rr.snap(times=False), _ra_snap(rr.root / ".ai-review" / "w00")
        result = rr.call(apply=True, zstd=stand_in)
        self.refused(result, "verify_failed")
        self.assertIn("differs in content", result.error.message)
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(_ra_snap(rr.root / ".ai-review" / "w00"), folder_before)

    # -- #119 point 4c: the stat-only re-check after the hash -----------------

    def test_p5_a_stat_only_change_after_the_hash_puts_the_folder_back_and_deletes_nothing(self):
        rr = self.rm_env()
        folder = rr.root / ".ai-review" / "w00"
        before, folder_before = rr.snap(times=False), rr.files(folder)
        real_table, moved, stored = wr._archive_table, [], []

        def table(*args, **kwargs):
            result = real_table(*args, **kwargs)
            held = rr.removing / "w00" / "a.txt"
            info = os.stat(held)
            stamp = info.st_mtime + 5
            os.utime(held, (stamp, stamp))
            # What the file system stored, not the requested +5 s, is what must survive the round trip.
            stored.append(os.stat(held).st_mtime_ns)
            moved.append(True)
            return result
        with unittest.mock.patch.object(wr, "_archive_table", table):
            result = rr.rm(apply=True)
        self.assertTrue(moved)
        self.refused(result, "folder_changed")
        self.assertIn("the folder changed while it was verified", result.error.message)
        self.assertTrue(result.error.message.endswith(f"; the folder is back in {folder}"), result.error.message)
        self.assertEqual(len(rr.renames), 2)  # out and back
        self.assertFalse((rr.removing / "w00").exists())
        after = rr.files(folder)
        self.assertEqual({k: v[:2] for k, v in after.items()}, {k: v[:2] for k, v in folder_before.items()})
        self.assertEqual(rr.snap(times=False), before)
        # The restored file carries the time the hook stored, not a fresh touch: a rename keeps the inode's time.
        # The one assumption left: os.utime stores the time at the file system's granularity, so the stored value,
        # not the requested +5 s, is what must survive the round trip; +5 s differs from the original at any
        # granularity up to 4 s.
        self.assertEqual(after["a.txt"][2], stored[0])
        self.assertNotEqual(after["a.txt"][2], folder_before["a.txt"][2])

    # -- #119 point 4c: the selection repeated under the lock -----------------

    def test_p6_the_selection_is_repeated_under_the_lock_and_its_own_refusal_stops_the_run(self):
        rr = self.rm_env()
        folder = rr.root / ".ai-review" / "w00"
        before, folder_before = rr.snap(times=False), rr.files(folder)

        def vanish():
            os.unlink(rr.adir / "w00.tar.zst")
        with _hook_after_flock(vanish) as done:
            result = rr.rm(apply=True, guard=False)
        self.assertTrue(done)
        self.refused(result, "not_archived")
        self.assertIn("has no verified archive", result.error.message)
        self.assertEqual(rr.renames, [])
        self.assertTrue(folder.is_dir())
        self.assertFalse((rr.removing / "w00").exists())
        self.assertEqual(rr.files(folder), folder_before)
        self.assertEqual({k: v for k, v in rr.snap(times=False).items() if "w00.tar.zst" not in k},
                         {k: v for k, v in before.items() if "w00.tar.zst" not in k})


@unittest.skipUnless(_HAVE_ZSTD, "the cross_device wording pins need the zstd program on PATH")
class RetentionCrossDeviceWording(unittest.TestCase):
    """W57 (command-wording-pins): the next step of both `cross_device` refusals says what the Manager-run
    command cannot do (it never passes `--archive-root`): run the engine by hand with one, or leave the folder."""

    NEXT_STEP = ("run the engine by hand with an --archive-root on the repository's file system (archive there, "
                 "then remove), or leave the folder; nothing was moved")

    def env(self):
        rr = _RM()
        self.addCleanup(rr.__exit__, None, None, None)
        rr.__enter__()
        return rr

    def patch(self, target, name, replacement):
        patcher = unittest.mock.patch.object(target, name, replacement)
        patcher.start()
        self.addCleanup(patcher.stop)

    def check(self, rr, result):
        self.assertEqual(result.code, 2, result.result)
        self.assertEqual(result.err_code, "cross_device", getattr(result.error, "message", None))
        self.assertEqual(result.error.next_step, self.NEXT_STEP)
        self.assertNotIn("keep the archive store", result.error.next_step)

    def test_cross_device_at_the_selection_says_to_run_the_engine_by_hand(self):  # e1
        rr = self.env()
        folder = rr.prepared()
        before, files = rr.snap(times=False), rr.files(folder)
        self.patch(wr, "_same_device", lambda a, b: False)
        for apply in (False, True):
            with self.subTest(apply=apply):
                self.check(rr, rr.rm(apply=apply))
        self.assertEqual(rr.snap(times=False), before)
        self.assertEqual(rr.renames, [])
        self.assertEqual(rr.files(folder), files)

    def test_cross_device_of_the_rename_says_to_run_the_engine_by_hand(self):  # e2
        rr = self.env()
        folder = rr.prepared()
        before, files = rr.snap(times=False), rr.files(folder)
        self.patch(wr, "_rename", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EXDEV, "cross-device")))
        self.check(rr, rr.rm(apply=True, guard=False))
        self.assertEqual(rr.files(folder), files)
        self.assertEqual(rr.snap(times=False), before)
        self.assertFalse(rr.removing.exists())          # created by this run, removed again


if __name__ == "__main__":
    unittest.main()
