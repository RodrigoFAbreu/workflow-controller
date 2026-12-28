"""Tests for ``controller.host_programs`` and the places of the Controller that start a program by its name.

A stand-in for each program lies in the repository and writes a mark when it runs; ``PATH`` names it in four ways.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from controller import (
    cli, codex_verify, codex_worker_landing, codex_worker_tree, evidence, forge, functional_review, gitrepo, handoff, host_programs, identity, job, lock,
    managed_repo, programs, release_txn, repo_policy, review, runtime, version, worker, workflow_contract,
)
from controller.errors import ControllerError

ROOT = Path(__file__).resolve().parent.parent
NAMES = ("git", "gh", "claude", "codex", "tar", "bwrap", "unshare", "workflow-manager")


def write_program(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class HostCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.top = Path(temporary.name).resolve()
        (self.top / "home").mkdir()
        base = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        base.update(HOME=str(self.top / "home"), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="a", GIT_COMMITTER_NAME="a",
                    GIT_AUTHOR_EMAIL="a@example.invalid", GIT_COMMITTER_EMAIL="a@example.invalid")
        self.enterContext(unittest.mock.patch.dict(os.environ, base, clear=True))
        self.addCleanup(host_programs.set_target, None)
        self.addCleanup(os.chdir, os.getcwd())
        self.path = os.environ["PATH"]
        self.repo = self.repository("repo")
        self.other = self.repository("other")
        host_programs.set_target(self.repo)

    def git(self, place: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(place), *args], capture_output=True, text=True, check=True).stdout.strip()

    def repository(self, name: str) -> Path:
        place = self.top / name
        place.mkdir()
        self.git(place, "init", "-q", "-b", "main")
        (place / "file").write_text(f"{name}\n", encoding="utf-8")
        self.git(place, "add", ".")
        self.git(place, "commit", "-q", "-m", f"{name}\n\nWorkflow-Work-Item: {name}")
        return place


class ProgramsOutsideTest(HostCase):
    def setUp(self) -> None:
        super().setUp()
        self.marks = self.top / "marks"
        self.marks.mkdir()
        # Next on every PATH: stand-ins that do nothing, never a real client of this computer.
        for name in ("gh", "claude", "codex", "workflow-manager"):
            write_program(self.top / "tools" / name, "#!/bin/sh\n")
        self.path = f"{self.top}/tools:{self.path}"
        for name in NAMES:
            write_program(self.repo / "bin" / name, f"#!/bin/sh\n: > '{self.marks}/{name}'\nexit 1\n")
        (self.top / "links").mkdir()
        for name in NAMES:
            (self.top / "links" / name).symlink_to(self.repo / "bin" / name)
        os.chdir(self.repo)

    def calls(self) -> dict:
        root = self.repo

        def quietly(call, *args, **options):
            def run() -> None:
                with contextlib.suppress(ControllerError, OSError, subprocess.SubprocessError, ValueError):
                    call(*args, **options)
            return run

        return {
            "evidence": quietly(evidence._current_head, root),
            "evidence trailers": quietly(evidence.commit_trailers, root, "HEAD"),
            "forge": quietly(forge.GhForge("owner/name").view_pr, 1),
            "forge check": quietly(forge.vet_gh, "gh", root),
            "git runner": quietly(gitrepo.tracked_changes, root),
            "git runner, quiet": quietly(gitrepo.tracked_changes, root, no_optional_locks=True),
            "trailers": quietly(gitrepo.parse_trailers, "A: b"),
            "handoff": quietly(handoff._run_git, ["rev-parse", "HEAD"], cwd=root),
            "identity": quietly(identity._run_git, ["rev-parse", "HEAD"], cwd=root),
            "identity, bytes": quietly(identity._run_git_binary, ["rev-parse", "HEAD"], cwd=root),
            "identity, archive": quietly(self.archive),
            "job": quietly(job._current_head, root),
            "lock": quietly(lock.resolve_git_dir, root),
            "repository root": quietly(managed_repo._resolve_repository_root, root),
            "manager": quietly(self.manager),
            "policy names": quietly(repo_policy._valid_branch, "main"),
            "policy": quietly(repo_policy._git, root, ["ls-tree", "HEAD"]),
            "runtime": quietly(runtime._is_git_repository, root),
            "version": quietly(version._is_work_tree_top, root),
            "query": quietly(self.query),
            "verify-codex": quietly(codex_verify._git, ["init", "-q"], self.top / "home"),
            "sandbox probe": quietly(functional_review.host_probe),
            "worker": quietly(self.launch, "claude"),
        }

    def archive(self) -> None:
        with unittest.mock.patch.multiple(identity, _SNAPSHOT_DIRS=("file",), _SNAPSHOT_FILES=()):
            identity._extract_clean(self.repo, self.top / "extracted")

    def manager(self) -> None:
        managed_repo._run_manager(managed_repo._resolve_manager_bin(None), "verify", self.repo)

    def query(self) -> None:
        run = workflow_contract._PreflightGit(self.repo, context={}, timeout=30, deadline=time.monotonic() + 30)
        run.completed(["rev-parse", "HEAD"], {**os.environ})

    def launch(self, claude: str):
        for name in ("out", "err"):
            (self.top / name).touch()
        return worker.launch("/status", cwd=self.repo, stdout_path=self.top / "out", stderr_path=self.top / "err",
                             claude_bin=claude, permission_mode="auto", timeout=30)

    def paths(self) -> dict[str, str]:
        return {"folder": f"{self.repo}/bin:{self.path}", "relative": f"bin:{self.path}", "dot": f"./bin:{self.path}",
                "link": f"{self.top}/links:{self.path}"}

    def test_only_programs_outside_the_repository_are_started(self) -> None:
        for how, path in self.paths().items():
            for name, call in self.calls().items():
                with self.subTest(how=how, call=name):
                    os.environ["PATH"] = path
                    call()
                    self.assertEqual([mark.name for mark in self.marks.iterdir()], [])
                for mark in self.marks.iterdir():
                    mark.unlink()

    def test_the_answers_are_those_of_the_program_outside(self) -> None:
        os.environ["PATH"] = f"{self.repo}/bin:{self.path}"
        head = evidence._current_head(self.repo)
        self.assertRegex(head or "", "^[0-9a-f]{40}$")
        self.assertEqual(job._current_head(self.repo), head)
        self.assertEqual(lock.resolve_git_dir(self.repo), self.repo / ".git")
        self.assertEqual(evidence.commit_trailers(self.repo, "HEAD"), {"Workflow-Work-Item": "repo"})
        self.assertTrue(version._is_work_tree_top(self.repo))
        self.archive()
        self.assertEqual((self.top / "extracted" / "file").read_text(), "repo\n")

    def test_a_linked_worktree_belongs_to_the_repository(self) -> None:
        linked = self.top / "linked"
        self.git(self.repo, "worktree", "add", "-q", "--detach", str(linked))
        write_program(linked / "tools" / "git", f"#!/bin/sh\n: > '{self.marks}/git'\nexit 1\n")
        os.environ["PATH"] = f"{linked}/tools:{self.path}"
        self.assertIsNotNone(evidence._current_head(self.repo))
        self.assertEqual(list(self.marks.iterdir()), [])

    def test_a_folder_that_was_made_for_the_target_keeps_the_target_out(self) -> None:
        # The folder has a repository of its own, so its own look-up would not name the target.
        clone = self.top / "runtime" / "clone"
        self.git(self.repo, "clone", "-q", "--no-local", str(self.repo), str(clone))
        head = self.git(self.repo, "rev-parse", "HEAD")
        ask = ["rev-parse", "HEAD"]
        kinds = {
            "clone of a worker, default runner": lambda: gitrepo._git(clone, ask, None),
            "clone of a worker, tree": lambda: gitrepo._git(clone, ask, codex_worker_tree.scrubbed_runner(clone.parent)),
            "clone of a worker, landing": lambda: gitrepo._git(clone, ask, codex_worker_landing._runner(clone.parent)),
            "candidate of a functional test": lambda: functional_review._git(clone, ask),
            "copy for a review": lambda: gitrepo.subprocess_runner(review._git_env(clone.parent))(
                ["git", "-C", str(clone), *ask]).stdout,
            "copy of a source": lambda: identity._run_git(ask, cwd=clone).stdout,
            "private copy of the scripts": lambda: subprocess.run(
                ["git", *ask], cwd=clone, env=host_programs.query_environment(self.repo), capture_output=True).stdout,
        }
        for how, path in self.paths().items():
            for kind, call in kinds.items():
                with self.subTest(how=how, kind=kind), unittest.mock.patch.dict(os.environ, {"PATH": path}):
                    said = call()
                    self.assertEqual((said if isinstance(said, str) else said.decode()).strip(), head)
                    self.assertEqual(list(self.marks.iterdir()), [])

    def test_the_path_that_the_reviewer_and_the_launcher_use(self) -> None:
        os.environ["PATH"] = f"{self.repo}/bin:{self.path}"
        self.assertEqual(review.resolve_binary("codex"), self.top / "tools" / "codex")
        launcher = functional_review.host_launcher()[0]
        self.assertTrue(launcher.startswith("/"))
        self.assertFalse(launcher.startswith(str(self.repo)))

    def test_the_message_names_the_file_that_is_not_used(self) -> None:
        os.environ["PATH"] = f"{self.repo}/bin"
        for call in (lambda: managed_repo._resolve_manager_bin(None), lambda: review.resolve_binary("codex"),
                     lambda: self.launch("claude"), lambda: forge.vet_gh("gh", self.repo)):
            with self.assertRaises(ControllerError) as raised:
                call()
            self.assertIn(f"({self.repo}/bin/", raised.exception.message)
            self.assertIn("is not used", raised.exception.message)

    def test_a_path_that_the_person_names_is_used(self) -> None:
        manager = str(self.repo / "bin" / "workflow-manager")
        self.assertEqual(managed_repo._resolve_manager_bin(manager), manager)
        self.assertEqual(review.resolve_binary("bin/codex"), self.repo / "bin" / "codex")

    def test_the_worker_keeps_the_whole_path_and_the_persons_programs(self) -> None:
        write_program(self.top / "tools" / "claude",
                      "#!/bin/sh\nenv | grep -E '^(PATH|GIT_)' | sort\n")
        os.environ.update(PATH=f"{self.repo}/bin:{self.path}", GIT_EDITOR="true", GIT_PAGER="cat",
                          GIT_DIR=str(self.other / ".git"), GIT_TRACE="0", GIT_SSH_COMMAND="ssh -q")
        self.launch("claude")
        said = (self.top / "out").read_text().splitlines()
        self.assertIn(f"PATH={os.environ['PATH']}", said)
        for kept in ("GIT_EDITOR=true", "GIT_PAGER=cat", "GIT_SSH_COMMAND=ssh -q"):
            self.assertIn(kept, said)
        self.assertFalse([line for line in said if line.startswith(("GIT_DIR", "GIT_TRACE"))])


class CallersVariablesTest(HostCase):
    def test_the_folder_decides_which_repository_is_read(self) -> None:
        head, policy = self.git(self.repo, "rev-parse", "HEAD"), ["ls-tree", "-r", "HEAD"]
        listed = repo_policy._git(self.repo, policy).stdout
        for name, value in (("GIT_DIR", ".git"), ("GIT_COMMON_DIR", ".git"), ("GIT_WORK_TREE", ""),
                            ("GIT_INDEX_FILE", ".git/index"), ("GIT_OBJECT_DIRECTORY", ".git/objects")):
            with self.subTest(name), unittest.mock.patch.dict(os.environ, {name: str(self.other / value)}):
                self.assertEqual(lock.resolve_git_dir(self.repo), self.repo / ".git")
                self.assertEqual(managed_repo._resolve_repository_root(self.repo), self.repo)
                for module in (evidence, job):
                    self.assertEqual(module._current_head(self.repo), head)
                self.assertEqual(identity._run_git(["rev-parse", "HEAD"], cwd=self.repo).stdout.strip(), head)
                self.assertEqual(repo_policy._git(self.repo, policy).stdout, listed)
                self.assertEqual(gitrepo._git(self.repo, ["rev-parse", "HEAD"], None).strip(), head)
                self.assertEqual(list(gitrepo.tracked_changes(self.repo)), [])

    def test_the_variables_are_read_when_a_command_runs(self) -> None:
        argv = ["git", "-C", str(self.repo), "config", "login.name"]
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "login.name",
                                                   "GIT_CONFIG_VALUE_0": "kept"}):
            self.assertEqual(gitrepo._DEFAULT_RUNNER(argv).stdout, b"kept\n")
        self.assertEqual(gitrepo._DEFAULT_RUNNER(argv).returncode, 1)

    def test_an_object_is_read_as_itself(self) -> None:
        blob = self.git(self.repo, "rev-parse", "HEAD:file")
        (self.top / "text").write_text("another\n", encoding="utf-8")
        self.git(self.repo, "replace", blob, self.git(self.repo, "hash-object", "-w", str(self.top / "text")))
        self.assertEqual(repo_policy._git(self.repo, ["cat-file", "blob", blob]).stdout, b"repo\n")
        self.assertEqual(gitrepo._git(self.repo, ["cat-file", "blob", blob], None), "repo\n")
        self.assertEqual(subprocess.run(["git", "-C", str(self.repo), "cat-file", "blob", blob], capture_output=True,
                                        env=review._git_env(self.top)).stdout, b"repo\n")

    def test_a_reading_command_starts_no_program_of_the_settings(self) -> None:
        mark = self.top / "mark"
        write_program(self.top / "watch", f"#!/bin/sh\n: > '{mark}'\n")
        self.git(self.repo, "config", "core.fsmonitor", str(self.top / "watch"))
        for call in (lambda: gitrepo.tracked_changes(self.repo), lambda: gitrepo.untracked_files(self.repo),
                     lambda: evidence._run_git(self.repo, ["status"])):
            call()
            self.assertFalse(mark.exists())

    def test_which_commands_get_the_options_of_a_reading_one(self) -> None:
        self.assertEqual(host_programs.with_read_options(["git", "-C", "x", "-c", "a=b", "status"]),
                         ["git", *programs.GIT_READ_OPTIONS, "-C", "x", "-c", "a=b", "status"])
        for argv in (["git", "-C", "x", "push", "origin"], ["git", "merge", "log"], ["gh", "status"], ["git"]):
            self.assertEqual(host_programs.with_read_options(argv), argv)

    def test_a_command_of_a_policy(self) -> None:
        os.environ.update(GIT_DIR="x", GIT_CONFIG_COUNT="0", SOME_TOKEN="t", PATH=f"{self.repo}/bin:{self.path}")
        done = release_txn.run_command([sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
                                       {"RELEASE": "1"}, self.repo)
        seen = json.loads(done.stdout)
        self.assertEqual((seen["SOME_TOKEN"], seen["RELEASE"], seen["PATH"]), ("t", "1", os.environ["PATH"]))
        self.assertNotIn("GIT_DIR", seen)

    def test_the_line_about_a_repository_of_the_environment(self) -> None:
        plain = self.top / "plain"
        plain.mkdir()
        os.environ.update(GIT_DIR=str(self.other / ".git"), GIT_CEILING_DIRECTORIES=str(self.top))
        said = io.StringIO()
        with unittest.mock.patch.object(cli, "_dispatch", side_effect=managed_repo.NotARepositoryError("no", evidence={})), \
                contextlib.redirect_stderr(said):
            code = cli.main(["inspect", str(plain)])
        self.assertEqual(code, cli.EXIT_FAIL_CLOSED)
        self.assertIn(f"note: no Git repository at or above {plain}; GIT_DIR of the environment is not used\n",
                      said.getvalue())

    def test_the_line_about_a_repository_of_the_environment_needs_no_git_of_the_target(self) -> None:
        plain, mark = self.top / "plain", self.top / "started"
        (plain / "bin").mkdir(parents=True)
        write_program(plain / "bin/git", f"#!/bin/sh\n: > '{mark}'\nexit 1\n")
        links = self.top / "links"
        links.mkdir()
        (links / "git").symlink_to(plain / "bin/git")
        os.chdir(plain)
        for variable, value in (("GIT_DIR", str(self.other / ".git")), ("GIT_WORK_TREE", str(self.other))):
            for first in (plain / "bin", links):
                for place in (".", str(plain)):
                    env = {"PATH": f"{first}:{self.path}", "GIT_CEILING_DIRECTORIES": str(self.top), variable: value}
                    said = io.StringIO()
                    with self.subTest(variable=variable, first=first.name, place=place), \
                            unittest.mock.patch.dict(os.environ, env), contextlib.redirect_stderr(said):
                        self.assertEqual(cli.main(["inspect", place]), cli.EXIT_FAIL_CLOSED)
                        self.assertIn(f"note: no Git repository at or above {plain}; {variable} of the environment is "
                                      "not used\n", said.getvalue())
                        self.assertFalse(mark.exists())
                    mark.unlink(missing_ok=True)

    def test_there_is_no_line_when_the_target_is_not_known(self) -> None:
        os.environ["GIT_DIR"] = str(self.other / ".git")
        with unittest.mock.patch.object(host_programs, "_target", host_programs.UNKNOWN):
            self.assertIsNone(host_programs.unused_repository("."))


class ExitCodeTest(HostCase):
    """``env --ignore-signal=CHLD`` starts the program as a parent does that ignores the signal."""

    ASK = ("import sys, subprocess\n"
           "from pathlib import Path\n"
           "sys.path[:0] = {path!r}\n"
           "{setup}\n"
           "print(subprocess.run(['/bin/sh', '-c', 'exit 7']).returncode)\n")

    def ask(self, setup: str) -> str:
        code = self.ASK.format(path=[str(ROOT), str(ROOT / "tools")], setup=setup)
        done = subprocess.run(["env", "--ignore-signal=CHLD", sys.executable, "-B", "-c", code], cwd=self.repo,
                              capture_output=True, text=True, check=True)
        return done.stdout.splitlines()[-1]

    def test_the_commands_read_the_exit_code_of_a_program(self) -> None:
        self.assertEqual(self.ask(""), "0")  # what the surroundings do by themselves
        self.assertEqual(self.ask("from unittest import mock\n"
                                  "from controller import cli\n"
                                  "with mock.patch.object(cli, '_dispatch', return_value=0): cli.main(['status'])"), "7")
        self.assertEqual(self.ask("import release\n"
                                  "from unittest import mock\n"
                                  "with mock.patch.object(release, 'checked_out_version', return_value='1'):\n"
                                  "    release.main(['version'])"), "7")

    def test_another_action_stays(self) -> None:
        seen = []
        before = signal.signal(signal.SIGCHLD, lambda *_: seen.append(1))
        try:
            handler = signal.getsignal(signal.SIGCHLD)
            host_programs.keep_exit_codes()
            self.assertIs(signal.getsignal(signal.SIGCHLD), handler)
        finally:
            signal.signal(signal.SIGCHLD, before)


class TargetTest(HostCase):
    def test_the_target_is_the_named_repository_or_that_of_the_working_folder(self) -> None:
        os.chdir(self.other)
        self.assertEqual(host_programs.folders(), [str(self.repo)])
        self.assertEqual(host_programs.folders(self.other), [str(self.repo), str(self.other)])
        host_programs.set_target(None)
        self.assertEqual(host_programs.folders(), [str(self.other)])

    def test_a_named_target_without_a_repository_counts_unless_it_is_the_home_folder(self) -> None:
        plain = self.top / "plain"
        write_program(plain / "bin" / "git", "#!/bin/sh\nexit 9\n")
        path = f"{plain / 'bin'}:{self.path}"
        os.chdir(self.top)
        host_programs.set_target(plain)
        with unittest.mock.patch.dict(os.environ, {"PATH": path}):
            self.assertEqual(host_programs.folders(), [str(plain)])
            self.assertEqual(host_programs.which("git"), shutil.which("git", path=self.path))
            self.assertIn("not a git repository", host_programs.run_git(plain, ["rev-parse"], text=True).stderr)
        host_programs.set_target(self.top / "home")
        self.assertEqual(host_programs.folders(), [])
        inner = self.top / "home" / "inner"
        inner.mkdir()
        self.git(self.top / "home", "init", "-q")
        host_programs.set_target(inner)
        self.assertEqual(host_programs.folders(), [str(inner)])

    def test_a_working_folder_that_is_gone(self) -> None:
        gone = self.top / "gone"
        gone.mkdir()
        os.chdir(gone)
        gone.rmdir()
        host_programs.set_target(None)
        self.assertEqual(host_programs.folders(self.repo), [str(self.repo)])
        with self.assertRaises(FileNotFoundError):
            host_programs.set_target("..")
        for look_up in (host_programs.folders, lambda: host_programs.which("git"),
                        lambda: host_programs.run_git(self.repo, ["rev-parse"])):
            with self.assertRaises(FileNotFoundError):
                look_up()
        host_programs.set_target(self.repo)
        self.assertEqual(host_programs.folders(), [str(self.repo)])


class NoRepositoryFoundTest(unittest.TestCase):
    """A command whose repository cannot be looked up says why and exits 20."""

    COMMANDS = (("inspect",), ("explain",), ("step",), ("run",), ("resume",), ("follow",), ("telemetry",),
                ("--work-item", "w", "milestone-binding", "--abandon"))

    def said(self, command: tuple[str, ...], place: str, before: str = "") -> str:
        with tempfile.TemporaryDirectory() as home:
            env = {**os.environ, "HOME": home, "PYTHONPATH": str(ROOT)}
            env.pop("GIT_DIR", None)
            code = f"{before}\nimport sys\nfrom controller import cli, identity\n" \
                   "identity.require_pinned_execution = cli.require_pinned_execution = lambda *a, **k: None\n" \
                   "sys.exit(cli.main(sys.argv[1:]))"
            done = subprocess.run([sys.executable, "-B", "-c", code, "--runtime-dir", f"{home}/rt",
                                   "--allow-dirty-source", *command, place],
                                  cwd="/", env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 20, f"{command} {place}: {done.stderr}")
        self.assertNotIn("Traceback", done.stderr)
        return done.stderr

    def test_git_is_not_taken_from_the_folder_that_the_command_names(self) -> None:
        for command in self.COMMANDS:
            with self.subTest(command=" ".join(command)):
                said = self.said(command, "/")
                if "cannot run from" not in said:
                    self.assertIn("error: cannot tell whether / is in a Git repository: git was not found on PATH "
                                  "outside that folder (", said)
                self.assertIn("is not used: it lies in the repository", said)

    def test_a_working_folder_that_is_gone(self) -> None:
        gone = "import os, tempfile\nd = tempfile.mkdtemp()\nos.chdir(d)\nos.rmdir(d)"
        for command in self.COMMANDS:
            with self.subTest(command=" ".join(command)):
                said = self.said(command, ".", before=gone)
                self.assertIn("error: . is not a Git repository: the working folder does not exist any more", said)


class SourceCheckoutTest(HostCase):
    """The Controller runs from a source checkout whose version comes from its tags, and ``PATH`` begins with the
    ``bin`` of the repository that the command names."""

    def setUp(self) -> None:
        super().setUp()
        self.mark = self.top / "started"
        write_program(self.repo / "bin" / "git", f"#!/bin/sh\necho \"$@\" >> '{self.mark}'\nexec git-is-not-here\n")
        self.checkout = self.top / "checkout"
        self.checkout.mkdir()
        self.git(self.checkout, "init", "-q")
        shutil.copytree(ROOT / "controller", self.checkout / "controller", ignore=shutil.ignore_patterns("__pycache__"))
        (self.checkout / "controller" / "BUILD_INFO.json").unlink(missing_ok=True)
        (self.checkout / "pyproject.toml").write_text('[project]\nname = "workflow-controller"\ndynamic = ["version"]\n')
        self.git(self.checkout, "add", "-A")
        self.git(self.checkout, "commit", "-q", "-m", "one")

    def said(self, script: str, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "HOME": str(self.top / "home"), "PATH": f"{self.repo / 'bin'}:{self.path}",
               "PYTHONPATH": str(self.checkout), "PYTHONDONTWRITEBYTECODE": "1"}
        command = f"{script} && exec '{sys.executable}' -B -m controller --runtime-dir '{self.top / 'rt'}' \"$@\""
        return subprocess.run(["/bin/sh", "-c", command, "sh", *args], cwd=self.repo, env=env, capture_output=True,
                              text=True)

    def test_no_program_starts_when_the_working_folder_is_gone(self) -> None:
        for place in (".", ".."):
            for command in ("inspect", "explain", "step", "run", "resume", "follow", "telemetry"):
                with self.subTest(command=command, place=place):
                    done = self.said("mkdir sub && cd sub && rmdir ../sub", command, place)
                    self.assertFalse(self.mark.exists(), self.mark.exists() and self.mark.read_text())
                    self.assertEqual((done.returncode, done.stderr), (
                        20, f"error: {place} is not a Git repository: the working folder does not exist any more\n"))

    def test_the_version_of_the_checkout_is_read_with_a_git_outside_the_target(self) -> None:
        done = self.said("true", "inspect", ".")
        self.assertFalse(self.mark.exists(), self.mark.exists() and self.mark.read_text())
        self.assertNotIn("no readable version", done.stdout + done.stderr)


class EveryStartTest(unittest.TestCase):
    """Each start and each look-up of a program in the Controller takes its options from ``host_programs``."""

    #: File and function -> why it takes them from somewhere else.
    EXCEPTIONS = {
        ("claude_build.py", "verify_build"): "starts the file that its caller names, by its path",
        ("cli.py", "_reexec"): "starts the Python that runs now, by its path",
        ("functional_review.py", "_git"): "a fixed PATH of the system",
        ("functional_review.py", "_ignored_paths"): "a fixed PATH of the system",
        ("functional_review.py", "host_probe"): "``run`` is a parameter; each call of it follows the rule",
        ("functional_review.py", "static_probe"): "``run`` is a parameter; each call of it follows the rule",
        ("review.py", "run_bounded"): "starts the command and the environment that its caller made",
        ("version.py", "_git"): "runs during a build, without the package; has the rule for itself",
        ("worker.py", "_spawn_anchor"): "starts the Python that runs now, by its path, with an empty environment",
        ("workflow_contract.py", "_execute_query"): "starts the Python that runs now with the environment of its caller",
        ("workflow_contract.py", "_execute_in_place"): "starts the Python that runs now with the environment of its caller",
    }
    MODULES = {
        "subprocess": {"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"},
        "shutil": {"which"},
        "os": {"system", "popen", "posix_spawn", "posix_spawnp", "execv", "execve", "execvp", "execvpe", "execl", "execle",
               "execlp", "execlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe", "spawnl", "spawnle", "spawnlp", "spawnlpe"},
        "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
        "pty": {"spawn"},
    }

    def by_the_rule(self, node: ast.expr, around: ast.AST) -> bool:
        """Whether ``node`` is a call of ``host_programs`` or ``programs``, or a name that ``around`` sets to one."""
        if isinstance(node, ast.Name):
            values = [found.value for found in ast.walk(around) if isinstance(found, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == node.id for target in found.targets)]
            return bool(values) and all(self.by_the_rule(value, around) for value in values
                                        if not isinstance(value, ast.Name))
        if not isinstance(node, ast.Call):
            return False
        if isinstance(node.func, ast.Name):
            return node.func.id == "start_options"  # in host_programs.py itself
        return (isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("host_programs", "programs"))

    def starts(self, source: str) -> list[tuple[str, int, bool]]:
        """The innermost function, the line and whether the rule holds, of each start in ``source``."""
        tree = ast.parse(source)
        functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        types = {id(part) for node in ast.walk(tree) for name in ("annotation", "returns")
                 if isinstance(getattr(node, name, None), ast.AST) for part in ast.walk(getattr(node, name))}
        found = []
        for node in ast.walk(tree):
            if id(node) in types:
                continue
            if isinstance(node, ast.ImportFrom):
                hidden = self.MODULES.get(node.module or "", set()) & {alias.name for alias in node.names}
                if hidden:  # a start by such a name would not be seen below
                    found.append(("import", node.lineno, False))
            if isinstance(node, ast.Import):
                if any(alias.name in self.MODULES and alias.asname for alias in node.names):
                    found.append(("import", node.lineno, False))
            if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                    and node.attr in self.MODULES.get(node.value.id, ())):
                continue
            around = [f for f in functions if f.lineno <= node.lineno <= f.end_lineno]
            inner = max(around, key=lambda f: f.lineno, default=None)
            call = next((c for c in ast.walk(tree) if isinstance(c, ast.Call) and c.func is node), None)
            holds = call is not None and any(
                keyword.arg in (None, "env") and self.by_the_rule(keyword.value, inner or tree) for keyword in call.keywords)
            found.append((inner.name if inner else "", node.lineno, holds))
        return found

    def test_each_start_follows_the_rule_or_is_a_named_exception(self) -> None:
        used = set()
        files = [path for path in sorted((ROOT / "controller").rglob("*.py")) if path.name != "programs.py"]
        self.assertGreater(len(files), 40)
        for path in [*files, ROOT / "tools" / "release.py"]:
            for function, line, holds in self.starts(path.read_text(encoding="utf-8")):
                if holds:
                    continue
                with self.subTest(file=path.name, line=line, function=function):
                    self.assertIn((path.name, function), self.EXCEPTIONS)
                used.add((path.name, function))
        self.assertEqual(used, set(self.EXCEPTIONS))  # no exception without its start

    def test_a_start_without_the_rule_is_seen(self) -> None:
        for source, holds in (
                ("def f():\n    subprocess.run(['git'])", False),
                ("def f(env):\n    subprocess.run(['git'], env=env)", False),
                ("def f(o):\n    subprocess.Popen(['git'], **o)", False),
                ("def f():\n    return shutil.which('git')", False),
                ("run = subprocess.run", False),
                ("from subprocess import run", False),
                ("import subprocess as s", False),
                ("def f():\n    subprocess.run(['git'], **host_programs.start_options('git'))", True),
                ("def f():\n    o = host_programs.start_options('git')\n    subprocess.run(['git'], **o)", True)):
            with self.subTest(source=source):
                self.assertEqual([found[2] for found in self.starts(source)], [holds])


if __name__ == "__main__":
    unittest.main()
