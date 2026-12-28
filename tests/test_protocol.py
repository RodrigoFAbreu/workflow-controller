"""Tests for ``controller.protocol``
(``docs/ai-workflow/CONTROLLER_ORCHESTRATION_PROTOCOL_V1_PLAN.md``, Design A,
CP1).

Most tests replace only the execution step (``workflow_contract._execute_query``)
so the managed-set read, the private copy and the Git preparation still run
first; the round-trip tests run the real vendored Workflow 2.7.0 scripts.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from controller import protocol, workflow_contract  # noqa: E402
from controller.errors import (  # noqa: E402
    WorkflowProtocolFailedError,
    WorkflowProtocolRefusedError,
    WorkflowProtocolUnsupportedError,
    WorkflowReleaseChangedError,
)
from tests import fixtures  # noqa: E402
from tests.test_protocol_schema import BASIS as BASIS_FOR_RECORD  # noqa: E402
from tests.test_protocol_schema import DECISION, envelope, refusal  # noqa: E402


def managed_of(*keys: str) -> dict:
    return {key: {"sha256": "0" * 64, "executable": False} for key in keys}


DESCRIBE = {"workflow_release": "2.7.0", "protocol_version": "1.0", "supported_protocol_majors": [1],
            "supported_governing_versions": ["2.2"],
            "capabilities": {name: [] for name in ("operations", "dispositions", "action_ids", "artifact_kinds",
                                                   "external_result_kinds", "reserved_result_kinds", "error_codes")}}


def completed(stdout: object, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess:
    text = stdout if isinstance(stdout, str) else json.dumps(stdout) + "\n"
    return subprocess.CompletedProcess([], returncode, text.encode(), stderr.encode())


class QualifyingKeysTest(unittest.TestCase):
    def test_only_one_segment_scripts_py_files_qualify(self) -> None:
        managed = managed_of(
            "scripts/workflow_protocol.py", "scripts/workflow_state.py", "scripts/workflow_state_test.py",
            "scripts/workflow_protocol_test.py", "scripts/prepare-ai-review.sh", "scripts/pkg/mod.py",
            "scripts/../x.py", "/scripts/a.py", "scripts/", "scripts/.py", "scripts/a/../b.py", "other/a.py",
            ".claude/commands/x.md", "scripts/nul\x00.py", "scripts/a.pyc",
        )
        self.assertEqual(protocol.qualifying_script_keys(managed),
                         ["scripts/workflow_protocol.py", "scripts/workflow_state.py"])

    def test_the_native_executable_qualifies_by_its_exact_name_only(self) -> None:
        near = ("scripts/workflow.sh", "scripts/workflow_x", "scripts/Workflow", "scripts/pkg/workflow",
                "scripts/workflow/", "scripts/workflow.py.bak", "workflow", "other/scripts/workflow",
                "scripts/workflow\x00", "scripts/../workflow")
        self.assertEqual(protocol.qualifying_script_keys(managed_of(*near)), [])
        self.assertEqual(protocol.NATIVE_EXECUTABLE_KEY, "scripts/workflow")
        keys = protocol.qualifying_script_keys(
            managed_of("scripts/workflow_state.py", "scripts/workflow", "scripts/a.py", *near))
        self.assertEqual(keys, ["scripts/a.py", "scripts/workflow", "scripts/workflow_state.py"])
        self.assertEqual(keys, sorted(keys))

    def test_an_absent_or_non_object_managed_lists_nothing(self) -> None:
        for managed in (None, [], "scripts/workflow_protocol.py", 3, ["scripts/workflow_protocol.py"]):
            with self.subTest(managed=managed):
                self.assertEqual(protocol.qualifying_script_keys(managed), [])
                self.assertFalse(protocol.protocol_script_listed(managed))
        self.assertFalse(protocol.protocol_script_listed(managed_of("scripts/workflow_state.py")))
        self.assertTrue(protocol.protocol_script_listed(managed_of("scripts/workflow_protocol.py")))


class _TargetCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "target"
        self.root.mkdir()
        fixtures.git_init(self.root)
        fixtures.install_workflow_release(self.root, "2.7.0")
        fixtures.commit_all(self.root, "install")

    def record(self) -> dict:
        return json.loads((self.root / ".workflow-manager" / "installation.json").read_text())

    def write_record(self, record: dict) -> None:
        (self.root / ".workflow-manager" / "installation.json").write_text(json.dumps(record))

    def fake(self, result: subprocess.CompletedProcess, seen: list | None = None):
        def execute(argv, *, cwd, env, timeout):
            if seen is not None:
                seen.append({"argv": argv, "cwd": cwd, "copied": sorted(p.name for p in Path(argv[4]).parent.iterdir())})
            return result
        return mock.patch.object(workflow_contract, "_execute_query", execute)


class NoGlobalGitIdentityTest(unittest.TestCase):
    def test_scratch_repositories_commit_without_a_global_or_system_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}):
            for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
                         "EMAIL"):
                os.environ.pop(name, None)
            root = Path(td) / "plain"
            fixtures.git_init(root)
            (root / "a").write_text("a")
            self.assertEqual(len(fixtures.commit_all(root, "plain")), 40)
            fixtures.seed_workflow_item(Path(td) / "item", "2.7.0", "publish", work_item_id="demo")


class ScriptSetTest(_TargetCase):
    def test_every_managed_script_is_digested_and_tests_are_not(self) -> None:
        scripts = protocol.script_set(self.root, self.record()["managed"])
        self.assertEqual(sorted(scripts.digests), [
            "scripts/workflow_fingerprint.py", "scripts/workflow_protocol.py",
            "scripts/workflow_state.py", "scripts/workflow_test_harness.py"])
        for key, digest in scripts.digests.items():
            self.assertEqual(digest, fixtures.workflow_release_files("2.7.0")[key]["sha256"])

    def test_a_file_the_record_does_not_list_is_neither_copied_nor_digested_nor_refused(self) -> None:
        (self.root / "scripts" / "extra.py").write_text("print('product')\n")
        (self.root / "scripts" / "link.py").symlink_to("extra.py")
        (self.root / "scripts" / "pkg").mkdir()
        (self.root / "scripts" / "pkg" / "mod.py").write_text("x = 1\n")
        seen: list = []
        with self.fake(completed(envelope("describe", DESCRIBE), 0), seen):
            result = protocol.run(self.root, "describe")
        self.assertEqual(sorted(result.digests), sorted(protocol.script_set(self.root, self.record()["managed"]).digests))
        self.assertEqual(seen[0]["copied"], ["workflow_fingerprint.py", "workflow_protocol.py",
                                             "workflow_state.py", "workflow_test_harness.py"])

    def test_a_managed_symlink_is_refused_naming_it(self) -> None:
        path = self.root / "scripts" / "workflow_state.py"
        path.unlink()
        (self.root / "scripts" / "real.txt").write_text("x")
        path.symlink_to("real.txt")
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.run(self.root, "describe")
        self.assertEqual(raised.exception.evidence["reason"], "protocol_script_modified")
        self.assertEqual(raised.exception.evidence["path"], "scripts/workflow_state.py")
        self.assertIn("scripts/workflow_state.py", raised.exception.message)

    def test_a_missing_managed_file_and_a_directory_are_refused_naming_it(self) -> None:
        (self.root / "scripts" / "workflow_test_harness.py").unlink()
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.script_set(self.root, self.record()["managed"])
        self.assertEqual(raised.exception.evidence["path"], "scripts/workflow_test_harness.py")
        (self.root / "scripts" / "workflow_test_harness.py").mkdir()
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.script_set(self.root, self.record()["managed"])
        self.assertIn("regular file", raised.exception.message)

    def test_a_nested_or_traversal_key_is_never_copied_or_written_outside(self) -> None:
        record = self.record()
        record["managed"]["scripts/pkg/mod.py"] = {"sha256": "0" * 64, "executable": False}
        record["managed"]["scripts/../escape.py"] = {"sha256": "0" * 64, "executable": False}
        self.write_record(record)
        (self.root / "escape.py").write_text("print('x')\n")
        seen: list = []
        before = set(Path(tempfile.gettempdir()).iterdir())
        with self.fake(completed(envelope("describe", DESCRIBE)), seen):
            result = protocol.run(self.root, "describe")
        self.assertNotIn("scripts/pkg/mod.py", result.digests)
        self.assertNotIn("scripts/../escape.py", result.digests)
        self.assertNotIn("mod.py", seen[0]["copied"])
        self.assertNotIn("escape.py", seen[0]["copied"])
        leftovers = [p for p in set(Path(tempfile.gettempdir()).iterdir()) - before
                     if p.name.startswith(workflow_contract._PRIVATE_DIR_PREFIX)]
        self.assertEqual(leftovers, [])

    def test_an_absent_or_non_object_managed_field_is_no_protocol(self) -> None:
        for managed in (None, ["scripts/workflow_protocol.py"], "x"):
            with self.subTest(managed=managed):
                record = self.record()
                if managed is None:
                    del record["managed"]
                else:
                    record["managed"] = managed
                self.write_record(record)
                self.assertIsNone(protocol.read_managed(self.root))
                with self.assertRaises(WorkflowProtocolFailedError) as raised:
                    protocol.run(self.root, "describe")
                self.assertEqual(raised.exception.evidence["reason"], "no_protocol")

    def test_a_release_without_the_protocol_script_is_no_protocol(self) -> None:
        record = self.record()
        del record["managed"]["scripts/workflow_protocol.py"]
        self.write_record(record)
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.run(self.root, "describe")
        self.assertEqual(raised.exception.evidence["reason"], "no_protocol")

    def test_an_unreadable_record_is_refused_not_read_as_absent(self) -> None:
        (self.root / ".workflow-manager" / "installation.json").write_text("{not json")
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.read_managed(self.root)
        self.assertEqual(raised.exception.evidence["reason"], "protocol_installation_unreadable")

    def test_the_identity_is_derived_afresh_for_every_operation(self) -> None:
        describe = envelope("describe", DESCRIBE)
        with self.fake(completed(describe)):
            first = protocol.run(self.root, "describe")
            (self.root / "scripts" / "workflow_state.py").write_bytes(b"# edited\n")
            fixtures.record_scripts(self.root)
            second = protocol.run(self.root, "describe")
        self.assertNotEqual(first.digests["scripts/workflow_state.py"], second.digests["scripts/workflow_state.py"])
        self.assertEqual(first.digests["scripts/workflow_protocol.py"], second.digests["scripts/workflow_protocol.py"])

    def test_expected_digests_are_compared_with_the_bytes_copied_for_execution(self) -> None:
        describe = envelope("describe", DESCRIBE)
        with self.fake(completed(describe)):
            expected = dict(protocol.run(self.root, "describe").digests)
        seen: list = []
        with self.fake(completed(describe), seen):
            protocol.run(self.root, "describe", expected_digests=expected)
            self.assertEqual(len(seen), 1)
            (self.root / "scripts" / "workflow_state.py").write_bytes(b"# replaced after the identity check\n")
            with self.assertRaises(WorkflowReleaseChangedError) as raised:
                protocol.run(self.root, "describe", expected_digests=expected)
        self.assertEqual(len(seen), 1, "nothing ran under bytes other than the expected ones")
        self.assertEqual(raised.exception.evidence["changed_scripts"], ["scripts/workflow_state.py"])

    def test_the_command_line_names_the_major_and_the_repository(self) -> None:
        seen: list = []
        with self.fake(completed(refusal(), 3), seen):
            protocol.run(self.root, "next-action", ["--work-item", "wi"])
        argv = seen[-1]["argv"]
        self.assertEqual(argv[:4], [sys.executable, "-B", "-E", "-s"])
        self.assertEqual(argv[5:], ["--protocol-major", "1", "--repo-root", str(self.root), "next-action",
                                    "--work-item", "wi"])
        self.assertEqual(seen[-1]["cwd"], self.root)


class NativeExecutableScriptSetTest(_TargetCase):
    """NX1 D1-D3: the native executable is read once, held to the record, and
    part of the identity; a release without it is unchanged."""

    BODY = b"#!/bin/sh\necho native\n"

    def install_executable(self, body: bytes | None = None, record_sha: object = ...) -> None:
        data = self.BODY if body is None else body
        (self.root / "scripts" / "workflow").write_bytes(data)
        record = self.record()
        entry: dict = {"executable": True}
        if record_sha is ...:
            import hashlib
            entry["sha256"] = hashlib.sha256(self.BODY).hexdigest()
        elif record_sha is not None:
            entry["sha256"] = record_sha
        record["managed"]["scripts/workflow"] = entry
        self.write_record(record)

    def digest(self, data: bytes) -> str:
        import hashlib
        return hashlib.sha256(data).hexdigest()

    def test_a_matching_executable_is_in_sources_and_digests(self) -> None:
        self.install_executable()
        scripts = protocol.script_set(self.root, self.record()["managed"])
        self.assertEqual(scripts.sources["scripts/workflow"], self.BODY)
        self.assertEqual(scripts.digests["scripts/workflow"], self.digest(self.BODY))
        self.assertIn("scripts/workflow_protocol.py", scripts.sources)

    def test_a_record_digest_that_differs_is_refused_naming_key_and_both_digests(self) -> None:
        self.install_executable(b"#!/bin/sh\necho edited\n", record_sha=self.digest(self.BODY))
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.script_set(self.root, self.record()["managed"])
        evidence = raised.exception.evidence
        self.assertEqual(evidence["reason"], "protocol_script_modified")
        self.assertEqual(evidence["path"], "scripts/workflow")
        self.assertTrue(raised.exception.message.endswith(
            "nothing was run. If the file is the release's own, the record is wrong: `workflow-manager --release-version "
            "VERSION update TARGET` with the installed release writes it again, and refuses when a file was edited"))
        self.assertEqual(evidence["recorded_sha256"], self.digest(self.BODY))
        self.assertEqual(evidence["observed_sha256"], self.digest(b"#!/bin/sh\necho edited\n"))
        self.assertIn(evidence["recorded_sha256"], raised.exception.message)
        self.assertIn(evidence["observed_sha256"], raised.exception.message)

    def test_a_missing_malformed_or_non_hex_record_digest_is_invalid(self) -> None:
        for bad in (None, "", "abc", "G" * 64, "A" * 64, 5, ["0" * 64], "0" * 63, "0" * 65):
            with self.subTest(sha256=bad):
                self.install_executable(record_sha=bad)
                with self.assertRaises(WorkflowProtocolFailedError) as raised:
                    protocol.script_set(self.root, self.record()["managed"])
                self.assertEqual(raised.exception.evidence["reason"], "protocol_executable_record_invalid")
                self.assertEqual(raised.exception.evidence["path"], "scripts/workflow")

    def test_an_entry_that_is_not_an_object_is_invalid(self) -> None:
        self.install_executable()
        for entry in ("0" * 64, None, ["x"], 3):
            with self.subTest(entry=entry):
                managed = self.record()["managed"]
                managed["scripts/workflow"] = entry
                with self.assertRaises(WorkflowProtocolFailedError) as raised:
                    protocol.script_set(self.root, managed)
                self.assertEqual(raised.exception.evidence["reason"], "protocol_executable_record_invalid")

    def test_a_missing_file_symlink_directory_and_unreadable_file_keep_the_modified_refusal(self) -> None:
        path = self.root / "scripts" / "workflow"
        self.install_executable()
        for name, prepare in (
                ("missing", lambda: None),
                ("symlink", lambda: ((self.root / "scripts" / "real.bin").write_bytes(self.BODY),
                                     path.symlink_to("real.bin"))),
                ("directory", lambda: path.mkdir()),
        ):
            with self.subTest(case=name):
                if path.is_symlink() or path.is_file():
                    path.unlink()
                elif path.is_dir():
                    path.rmdir()
                prepare()
                with self.assertRaises(WorkflowProtocolFailedError) as raised:
                    protocol.script_set(self.root, self.record()["managed"])
                self.assertEqual(raised.exception.evidence["reason"], "protocol_script_modified")
                self.assertEqual(raised.exception.evidence["path"], "scripts/workflow")
                self.assertNotIn("recorded_sha256", raised.exception.evidence)

    def test_an_unreadable_file_and_a_read_error_keep_the_modified_refusal(self) -> None:
        self.install_executable()
        path = self.root / "scripts" / "workflow"
        path.chmod(0)
        try:
            if os.access(path, os.R_OK):
                self.skipTest("running as a user that ignores file modes")
            with self.assertRaises(WorkflowProtocolFailedError) as raised:
                protocol.script_set(self.root, self.record()["managed"])
            self.assertEqual(raised.exception.evidence["reason"], "protocol_script_modified")
            self.assertEqual(raised.exception.evidence["path"], "scripts/workflow")
        finally:
            path.chmod(0o644)
        real_fdopen = os.fdopen

        def failing(fd, *args, **kwargs):
            raise OSError(5, "Input/output error")

        with mock.patch.object(protocol.os, "fdopen", failing), self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.script_set(self.root, self.record()["managed"])
        self.assertEqual(raised.exception.evidence["reason"], "protocol_script_modified")
        self.assertEqual(real_fdopen, os.fdopen)

    def test_a_python_file_that_differs_from_the_record_does_not_run(self) -> None:
        marker = self.root / "ran"
        path = self.root / "scripts" / "workflow_state.py"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\nopen({str(marker)!r}, 'w').close()\n")
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.next_action(self.root, "demo")
        evidence = raised.exception.evidence
        self.assertEqual((evidence["reason"], evidence["path"]), ("protocol_script_modified", "scripts/workflow_state.py"))
        self.assertFalse(marker.exists())
        observed = self.digest(path.read_bytes())
        self.assertEqual(evidence["observed_sha256"], observed)
        digests = protocol.script_set(self.root, self.record()["managed"], verify_record=False).digests
        self.assertEqual(digests["scripts/workflow_state.py"], observed)  # the readers of the map run nothing

    def test_a_release_without_the_executable_is_unchanged(self) -> None:
        managed = self.record()["managed"]
        scripts = protocol.script_set(self.root, managed)
        self.assertNotIn("scripts/workflow", scripts.sources)
        self.assertNotIn("scripts/workflow", scripts.digests)
        self.assertEqual(sorted(scripts.sources), sorted(scripts.digests))
        self.assertEqual(protocol.script_set(self.root, managed, verify_record=False).digests, scripts.digests)
        self.assertEqual(sorted(scripts.digests), [
            "scripts/workflow_fingerprint.py", "scripts/workflow_protocol.py",
            "scripts/workflow_state.py", "scripts/workflow_test_harness.py"])

    def test_run_refuses_a_coherent_change_of_record_and_bytes_and_a_removed_executable(self) -> None:
        describe = envelope("describe", DESCRIBE)
        self.install_executable()
        with self.fake(completed(describe)):
            expected = dict(protocol.run(self.root, "describe").digests)
        self.assertEqual(expected["scripts/workflow"], self.digest(self.BODY))
        seen: list = []
        with self.fake(completed(describe), seen):
            protocol.run(self.root, "describe", expected_digests=expected)
            self.install_executable(b"#!/bin/sh\necho swapped\n", record_sha=self.digest(b"#!/bin/sh\necho swapped\n"))
            with self.assertRaises(WorkflowReleaseChangedError) as raised:
                protocol.run(self.root, "describe", expected_digests=expected)
            self.assertEqual(raised.exception.evidence["changed_scripts"], ["scripts/workflow"])
            record = self.record()
            del record["managed"]["scripts/workflow"]
            self.write_record(record)
            (self.root / "scripts" / "workflow").unlink()
            with self.assertRaises(WorkflowReleaseChangedError) as raised:
                protocol.run(self.root, "describe", expected_digests=expected)
            self.assertEqual(raised.exception.evidence["changed_scripts"], ["scripts/workflow"])
        self.assertEqual(len(seen), 1, "nothing ran under bytes other than the expected ones")

    def test_a_child_run_by_protocol_run_sees_the_handoff_only_for_a_native_release(self) -> None:
        describe = envelope("describe", DESCRIBE)
        seen: list = []

        def execute(argv, *, cwd, env, timeout):
            private = Path(argv[4]).parent
            seen.append({"var": env.get("WORKFLOW_PRIVATE_EXECUTABLE"), "private": private,
                         "mode": (private / "workflow").stat().st_mode & 0o777 if (private / "workflow").exists() else None})
            return completed(describe)

        with mock.patch.dict(os.environ, {"WORKFLOW_PRIVATE_EXECUTABLE": "/inherited"}), \
                mock.patch.object(workflow_contract, "_execute_query", execute):
            protocol.run(self.root, "describe")
            self.install_executable()
            protocol.run(self.root, "describe")
        python_only, native = seen
        self.assertIsNone(python_only["var"], "an inherited value is removed for a Python-only release")
        self.assertEqual(native["var"], str(native["private"] / "workflow"))
        self.assertTrue(native["var"].endswith("/scripts/workflow"))
        self.assertNotEqual(native["var"], "/inherited")
        self.assertEqual(native["mode"], 0o700)

    def test_a_noexec_private_directory_is_a_protocol_refusal_before_anything_runs(self) -> None:
        self.install_executable()

        class Stat:
            f_flag = os.ST_NOEXEC

        ran: list = []
        with mock.patch.object(workflow_contract.os, "statvfs", return_value=Stat()), \
                mock.patch.object(workflow_contract, "_execute_query", lambda *a, **k: ran.append(1)), \
                self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.run(self.root, "describe")
        self.assertEqual(raised.exception.evidence["reason"], "protocol_private_dir_noexec")
        self.assertEqual(ran, [])

    def test_run_and_identity_refuse_an_in_place_edit_with_the_record_unchanged(self) -> None:
        self.install_executable()
        (self.root / "scripts" / "workflow").write_bytes(b"#!/bin/sh\necho edited\n")
        with self.fake(completed(envelope("describe", DESCRIBE))):
            with self.assertRaises(WorkflowProtocolFailedError) as raised:
                protocol.run(self.root, "describe")
            self.assertEqual(raised.exception.evidence["reason"], "protocol_script_modified")
            with self.assertRaises(WorkflowProtocolFailedError) as raised:
                protocol.identity(self.root)
            self.assertEqual(raised.exception.evidence["reason"], "protocol_script_modified")

    def test_the_read_only_readers_report_the_observed_digest(self) -> None:
        self.install_executable()
        admitted = protocol.managed_digests(self.root)
        edited = b"#!/bin/sh\necho edited\n"
        (self.root / "scripts" / "workflow").write_bytes(edited)
        observed = protocol.managed_digests(self.root)
        self.assertIsNotNone(observed)
        self.assertEqual(observed["scripts/workflow"], self.digest(edited))
        self.assertNotEqual(observed, admitted)
        scripts = protocol.script_set(self.root, self.record()["managed"], verify_record=False)
        self.assertEqual(scripts.digests["scripts/workflow"], self.digest(edited))
        self.assertEqual(scripts.sources["scripts/workflow"], edited)

    def test_the_read_only_readers_still_return_none_for_read_errors(self) -> None:
        self.install_executable()
        path = self.root / "scripts" / "workflow"
        path.unlink()
        self.assertIsNone(protocol.managed_digests(self.root))
        (self.root / "scripts" / "real.bin").write_bytes(self.BODY)
        path.symlink_to("real.bin")
        self.assertIsNone(protocol.managed_digests(self.root))
        path.unlink()
        path.mkdir()
        self.assertIsNone(protocol.managed_digests(self.root))
        path.rmdir()
        path.write_bytes(self.BODY)
        with mock.patch.object(protocol.os, "fdopen", side_effect=OSError(5, "Input/output error")):
            self.assertIsNone(protocol.managed_digests(self.root))

    def test_an_invalid_record_entry_does_not_stop_the_read_only_readers(self) -> None:
        self.install_executable(record_sha=None)
        digests = protocol.managed_digests(self.root)
        self.assertEqual(digests["scripts/workflow"], self.digest(self.BODY))


class EnvelopeHandlingTest(_TargetCase):
    def run_with(self, result: subprocess.CompletedProcess, operation: str = "next-action"):
        with self.fake(result):
            return protocol.run(self.root, operation)

    def test_an_ok_answer_and_a_refusal_are_both_envelopes(self) -> None:
        ok = self.run_with(completed(envelope()))
        self.assertTrue(ok.ok)
        self.assertEqual((ok.operation, ok.workflow_release, ok.protocol_version), ("next-action", "2.7.0", "1.0"))
        refused = self.run_with(completed(refusal("stale_decision"), 3))
        self.assertFalse(refused.ok)
        self.assertEqual((refused.error.code, refused.error.retryable), ("stale_decision", True))

    def test_exit_status_and_ok_must_agree(self) -> None:
        for result in (completed(envelope(), 3), completed(refusal(), 0), completed(envelope(), 1)):
            with self.subTest(returncode=result.returncode):
                with self.assertRaises(WorkflowProtocolFailedError) as raised:
                    self.run_with(result)
                self.assertEqual(raised.exception.evidence["reason"], "protocol_envelope_invalid")

    def test_each_error_code_has_its_own_exit_status(self) -> None:
        self.assertEqual(self.run_with(completed(refusal("invalid_request"), 2)).error.code, "invalid_request")
        self.assertEqual(self.run_with(completed(refusal("internal_error"), 1)).error.code, "internal_error")
        for code, status in (("invalid_request", 3), ("internal_error", 3), ("stale_decision", 2), ("refused", 0)):
            with self.subTest(code=code, status=status):
                with self.assertRaises(WorkflowProtocolFailedError):
                    self.run_with(completed(refusal(code), status))

    def test_an_unknown_error_code_is_a_refusal_carrying_it(self) -> None:
        self.assertEqual(self.run_with(completed(refusal("a_future_code"), 3)).error.code, "a_future_code")

    def test_two_documents_or_none_or_garbage_are_no_document(self) -> None:
        two = json.dumps(envelope()) + "\n" + json.dumps(envelope()) + "\n"
        for stdout in (two, "", "not json", "[1]\n"):
            with self.subTest(stdout=stdout[:12]):
                with self.assertRaises(WorkflowProtocolFailedError) as raised:
                    self.run_with(completed(stdout))
                self.assertIn(raised.exception.evidence["reason"], ("protocol_no_document", "protocol_envelope_invalid"))

    def test_verify_warnings_are_the_warn_checks_in_order_and_healthy_is_the_workflows(self) -> None:
        checks = [{"id": "a", "status": "pass", "detail": "ok"}, {"id": "gate_policy", "status": "warn", "detail": "w1"},
                  {"id": "b", "status": "skip", "detail": "s"}, {"id": "other", "status": "warn", "detail": "w2"}]
        with self.fake(completed(envelope("verify", {"healthy": True, "checks": checks}))):
            verified = protocol.verify(self.root)
        self.assertTrue(verified.healthy)
        self.assertEqual([(c.id, c.detail) for c in verified.warnings], [("gate_policy", "w1"), ("other", "w2")])

    def test_an_unknown_check_status_is_an_advisory(self) -> None:
        checks = [{"id": "gate_policy", "status": "error", "detail": "x"}]
        with self.fake(completed(envelope("verify", {"healthy": True, "checks": checks}))):
            got = protocol.verify(self.root)
        self.assertEqual([c.status for c in got.advisories], ["error"])
        self.assertEqual(got.warnings, ())

    def test_the_operation_must_be_the_one_asked(self) -> None:
        with self.assertRaisesRegex(WorkflowProtocolFailedError, "answers 'verify'"):
            self.run_with(completed(envelope("verify", {"healthy": True, "checks": []})))

    def test_a_result_that_fails_the_schema_is_invalid(self) -> None:
        bad = dict(DECISION, disposition=5)
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            self.run_with(completed(envelope(result=bad)))
        self.assertEqual(raised.exception.evidence["reason"], "protocol_envelope_invalid")
        no_result = envelope()
        del no_result["result"]
        with self.assertRaises(WorkflowProtocolFailedError):
            self.run_with(completed(no_result))

    def test_a_refusal_without_error_is_invalid(self) -> None:
        body = refusal()
        del body["error"]
        with self.assertRaises(WorkflowProtocolFailedError):
            self.run_with(completed(body, 3))

    def test_protocol_major_two_is_unsupported(self) -> None:
        body = envelope()
        body["protocol"]["version"] = "2.0"
        with self.assertRaises(WorkflowProtocolUnsupportedError) as raised:
            self.run_with(completed(body))
        self.assertEqual(raised.exception.code, "WORKFLOW_PROTOCOL_UNSUPPORTED")

    def test_an_unsupported_protocol_answer_is_unsupported(self) -> None:
        with self.assertRaises(WorkflowProtocolUnsupportedError):
            self.run_with(completed(refusal("unsupported_protocol"), 3))

    def test_a_minor_extension_is_accepted_end_to_end(self) -> None:
        body = envelope()
        body["protocol"]["version"] = "1.1"
        body["extra"] = 1
        body["result"]["action"]["id"] = "plan.future"
        decision = protocol.parse_decision(self.run_with(completed(body)).result)
        self.assertEqual(decision.action.id, "plan.future")

    def test_a_missing_imported_module_is_named_from_the_last_stderr_line(self) -> None:
        stderr = ("Traceback (most recent call last):\n  File \"x.py\", line 41, in <module>\n"
                  "    import workflow_gate_policy\nModuleNotFoundError: No module named 'workflow_gate_policy'\n")
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            self.run_with(completed("", 1, stderr))
        self.assertEqual(raised.exception.evidence["reason"], "protocol_no_document")
        self.assertEqual(raised.exception.evidence["missing_module"], "workflow_gate_policy")
        self.assertIn("workflow_gate_policy", raised.exception.message)

    def test_any_other_start_failure_is_the_bare_failure_plus_the_stderr_tail(self) -> None:
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            self.run_with(completed("", 1, "Traceback (most recent call last):\nSyntaxError: invalid syntax\n"))
        self.assertNotIn("missing_module", raised.exception.evidence)
        self.assertIn("exited 1", raised.exception.message)
        self.assertIn("SyntaxError: invalid syntax", raised.exception.message)

    def test_a_missing_sibling_is_named_when_the_real_script_runs_without_it(self) -> None:
        record = self.record()
        del record["managed"]["scripts/workflow_fingerprint.py"]
        self.write_record(record)
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.describe(self.root)
        self.assertEqual(raised.exception.evidence["missing_module"], "workflow_fingerprint")


class TypedOperationsTest(_TargetCase):
    def test_a_refusal_raises_a_refused_error_carrying_the_code(self) -> None:
        with self.fake(completed(refusal("stale_decision"), 3)):
            with self.assertRaises(WorkflowProtocolRefusedError) as raised:
                protocol.next_action(self.root, "wi", expect_state_identity="f" * 64)
        self.assertEqual(raised.exception.refusal["code"], "stale_decision")
        self.assertEqual(raised.exception.code, "WORKFLOW_PROTOCOL_FAILED")

    def test_next_action_passes_its_arguments(self) -> None:
        seen: list = []
        with self.fake(completed(envelope()), seen):
            decision = protocol.next_action(self.root, "wi", expect_state_identity="f" * 64)
        self.assertEqual(seen[0]["argv"][-4:], ["--work-item", "wi", "--expect-state-identity", "f" * 64])
        self.assertEqual((decision.row, decision.disposition, decision.action.id), ("7", "automatic", "plan.author"))
        self.assertEqual(decision.basis.state_identity, "a" * 64)
        self.assertEqual(decision.action.worker.role, "planner")

    def test_next_action_without_a_work_item_asks_for_none(self) -> None:
        seen: list = []
        with self.fake(completed(envelope()), seen):
            protocol.next_action(self.root)
        self.assertEqual(seen[0]["argv"][-1], "next-action")

    def test_reconcile_hands_over_the_decision_file(self) -> None:
        result = {"class": "progress", "from": {"phase": "PLANNING", "state_identity": "a"},
                  "to": None, "evidence": {"completed_checkpoints": [], "started_checkpoints": [],
                                           "recorded_stage": None},
                  "invalid_reasons": [{"code": "illegal_edge", "text": "t"}], "basis": None, "next": None}
        seen: list = []
        with self.fake(completed(envelope("reconcile", result)), seen):
            outcome = protocol.reconcile(self.root, Path("/x/decision.json"), "wi")
        self.assertEqual(seen[0]["argv"][-4:], ["--decision", "/x/decision.json", "--work-item", "wi"])
        self.assertEqual((outcome.outcome, outcome.from_.phase, outcome.to), ("progress", "PLANNING", None))
        self.assertEqual(outcome.invalid_reasons, (("illegal_edge", "t"),))


class RecordExternalResultTest(_TargetCase):
    """The typed ``record-external-result`` wrapper (codex-reviewer CP1, R9),
    over recorded envelopes."""

    RECORDED = {"stage": "plan", "verdict": "APPROVE", "review_content_id": "c" * 64, "round": 3,
                "bundle_id": "b" * 64, "advisory": None, "basis": BASIS_FOR_RECORD}

    def answer(self, body: dict, returncode: int = 0, seen: list | None = None):
        with self.fake(completed(body, returncode), seen):
            return protocol.record_external_result(self.root, "wi", "plan_review_verdict",
                                                   Path("/x/verdict.md"), run_ref="codex:job-1")

    def test_an_ingested_verdict_is_a_typed_result_and_the_argv_is_exact(self) -> None:
        seen: list = []
        got = self.answer(envelope("record-external-result", self.RECORDED), seen=seen)
        self.assertEqual(seen[0]["argv"][-9:], [
            "record-external-result", "--work-item", "wi", "--kind", "plan_review_verdict",
            "--input", "/x/verdict.md", "--run-ref", "codex:job-1"])
        self.assertEqual((got.outcome, got.stage, got.verdict, got.round), ("recorded", "plan", "APPROVE", 3))
        self.assertEqual((got.review_content_id, got.bundle_id, got.advisory), ("c" * 64, "b" * 64, None))
        self.assertEqual(got.basis.phase, "PLANNING")
        self.assertIsNone(got.refusal)

    def test_a_feedback_only_row_has_null_round_and_bundle(self) -> None:
        result = dict(self.RECORDED, round=None, bundle_id=None, advisory="Reviewed bundle ID: absent")
        got = self.answer(envelope("record-external-result", result))
        self.assertEqual((got.outcome, got.round, got.bundle_id, got.advisory),
                         ("recorded", None, None, "Reviewed bundle ID: absent"))

    def test_no_run_ref_is_not_passed(self) -> None:
        seen: list = []
        with self.fake(completed(envelope("record-external-result", self.RECORDED)), seen):
            protocol.record_external_result(self.root, "wi", "implementation_review_verdict", Path("/x/v.md"))
        self.assertNotIn("--run-ref", seen[0]["argv"])

    def test_not_applicable_and_refused_are_answers_not_faults(self) -> None:
        for code in ("not_applicable", "refused"):
            with self.subTest(code=code):
                body = refusal(code)
                body["operation"] = "record-external-result"
                got = self.answer(body, 3)
                self.assertEqual((got.outcome, got.refusal.code, got.stage, got.basis), (code, code, None, None))

    def test_every_other_refusal_raises(self) -> None:
        for code, exit_code in (("stale_decision", 3), ("invalid_request", 2), ("state_unreadable", 3)):
            with self.subTest(code=code):
                body = refusal(code)
                body["operation"] = "record-external-result"
                with self.assertRaises(WorkflowProtocolRefusedError) as raised:
                    self.answer(body, exit_code)
                self.assertEqual(raised.exception.refusal["code"], code)

    def test_a_malformed_result_is_a_protocol_failure(self) -> None:
        bad_results = (
            {k: v for k, v in self.RECORDED.items() if k != "basis"},
            dict(self.RECORDED, round="3"),
        )
        for result in bad_results:
            with self.subTest(result=result):
                with self.assertRaises(WorkflowProtocolFailedError) as raised:
                    self.answer(envelope("record-external-result", result))
                self.assertEqual(raised.exception.evidence["reason"], "protocol_envelope_invalid")

    def test_an_unlisted_verdict_is_shown_and_an_unlisted_stage_ends_naming_it(self) -> None:
        got = self.answer(envelope("record-external-result", dict(self.RECORDED, verdict="DEFER")))
        self.assertEqual((got.outcome, got.verdict), ("recorded", "DEFER"))
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            self.answer(envelope("record-external-result", dict(self.RECORDED, stage="deployment")))
        self.assertEqual(raised.exception.evidence["reason"], protocol.UNKNOWN_VALUE)
        self.assertEqual(raised.exception.evidence["value"], "deployment")

    def test_a_result_of_another_kind_is_refused_as_malformed(self) -> None:
        functional = {"stage": "functional", "flow_id": "f", "identity": "i", "basis": BASIS_FOR_RECORD}
        with self.assertRaises(WorkflowProtocolFailedError):
            self.answer(envelope("record-external-result", functional))

    def test_only_the_known_kinds_are_accepted(self) -> None:
        for kind in ("anything", "functional"):
            with self.subTest(kind=kind):
                with self.assertRaises(ValueError):
                    protocol.record_external_result(self.root, "wi", kind, Path("/x/v"))

    def test_a_functional_result_is_a_typed_result_and_the_argv_is_exact(self) -> None:
        functional = {"stage": "functional", "flow_id": "flow-2", "identity": "i" * 64, "basis": BASIS_FOR_RECORD}
        seen: list = []
        with self.fake(completed(envelope("record-external-result", functional)), seen):
            got = protocol.record_external_result(self.root, "wi", protocol.FUNCTIONAL_EVIDENCE_KIND,
                                                  Path("/x/e.json"), run_ref="controller:job-1")
        self.assertEqual(seen[0]["argv"][-9:], [
            "record-external-result", "--work-item", "wi", "--kind", "functional_evidence",
            "--input", "/x/e.json", "--run-ref", "controller:job-1"])
        self.assertEqual((got.outcome, got.stage, got.flow_id, got.identity), ("recorded", "functional", "flow-2", "i" * 64))
        self.assertEqual(got.basis.phase, "PLANNING")

    def test_a_functional_kind_answered_with_another_stage_is_a_protocol_failure(self) -> None:
        with self.fake(completed(envelope("record-external-result", self.RECORDED))):
            with self.assertRaises(WorkflowProtocolFailedError) as raised:
                protocol.record_external_result(self.root, "wi", protocol.FUNCTIONAL_EVIDENCE_KIND, Path("/x/e.json"))
        self.assertEqual(raised.exception.evidence["reason"], protocol.UNKNOWN_VALUE)


class RealScriptsTest(unittest.TestCase):
    """The vendored Workflow 2.7.0 scripts, run through the client."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "target"
        fixtures.seed_workflow_item(cls.root, "2.7.0", "route", work_item_id="demo")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_describe(self) -> None:
        described = protocol.describe(self.root)
        self.assertEqual((described.workflow_release, described.protocol_version), ("2.7.0", "1.0"))
        self.assertEqual(described.supported_protocol_majors, (1,))
        self.assertIn("plan.author", described.capabilities["action_ids"])

    def test_verify_reports_its_checks(self) -> None:
        verified = protocol.verify(self.root)
        self.assertEqual({c.id for c in verified.checks}, {
            "state_readable", "state_valid", "config_valid", "active_item_resolvable",
            "checkpoint_completions_provable", "installation_release_matches", "protocol_ready"})
        self.assertEqual(next(c for c in verified.checks if c.id == "installation_release_matches").status, "pass")

    def test_next_action_and_the_stale_check(self) -> None:
        decision = protocol.next_action(self.root, "demo")
        self.assertEqual((decision.disposition, decision.action.id), ("automatic", "plan.author"))
        again = protocol.next_action(self.root, "demo", expect_state_identity=decision.basis.state_identity)
        self.assertEqual(again.raw, decision.raw)
        with self.assertRaises(WorkflowProtocolRefusedError) as raised:
            protocol.next_action(self.root, "demo", expect_state_identity="0" * 64)
        self.assertEqual(raised.exception.refusal["code"], "stale_decision")

    def test_an_unknown_work_item_is_a_refusal(self) -> None:
        with self.assertRaises(WorkflowProtocolRefusedError) as raised:
            protocol.next_action(self.root, "nope")
        self.assertEqual(raised.exception.refusal["code"], "unknown_work_item")

    def test_the_target_is_not_written(self) -> None:
        before = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=self.root,
                                capture_output=True, text=True).stdout
        protocol.next_action(self.root, "demo")
        protocol.verify(self.root)
        after = subprocess.run(["git", "status", "--porcelain", "--ignored"], cwd=self.root,
                               capture_output=True, text=True).stdout
        self.assertEqual(before, after)
        self.assertEqual(sorted(self.root.rglob("__pycache__")), [])


class IsolationTest(_TargetCase):
    """The ADR 0006 isolation, now for the protocol script."""

    def test_a_hook_the_runs_git_would_fire_is_refused_before_anything_runs(self) -> None:
        hook = self.root / ".git" / "hooks" / "post-index-change"
        hook.write_text("#!/bin/sh\ntouch hook-ran\n")
        hook.chmod(0o755)
        with self.assertRaises(WorkflowProtocolFailedError) as raised:
            protocol.describe(self.root)
        self.assertEqual(raised.exception.evidence["reason"], "protocol_git_not_isolated")
        self.assertFalse((self.root / "hook-ran").exists())

    def test_a_planted_module_in_the_targets_scripts_is_never_imported(self) -> None:
        (self.root / "scripts" / "uuid.py").write_text("raise SystemExit('planted')\n")
        self.assertEqual(protocol.describe(self.root).workflow_release, "2.7.0")

    def test_an_environment_python_path_is_ignored(self) -> None:
        planted = self.root / "plant"
        planted.mkdir()
        (planted / "json.py").write_text("raise SystemExit('planted')\n")
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(planted)}):
            self.assertEqual(protocol.describe(self.root).workflow_release, "2.7.0")

    def test_a_timeout_is_a_failure(self) -> None:
        def slow(argv, *, cwd, env, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)
        with mock.patch.object(workflow_contract, "_execute_query", slow):
            with self.assertRaises(WorkflowProtocolFailedError) as raised:
                protocol.describe(self.root, timeout=5)
        self.assertEqual(raised.exception.evidence["reason"], "protocol_timeout")


if __name__ == "__main__":
    unittest.main()
