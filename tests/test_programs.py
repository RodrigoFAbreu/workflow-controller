"""Tests for ``controller.programs``: where a program is looked up and which ``GIT_*`` variables it gets.

The table is ``program_cases.json``. The layout there is made of plain files, so that it needs no Git; one class
compares it with what Git itself writes.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from controller import programs

CASES = json.loads((Path(__file__).parent / "program_cases.json").read_text(encoding="utf-8"))
SCRIPT = "#!/bin/sh\necho \"$0\"\n"


def write_program(path: Path, text: str = SCRIPT) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class ProgramsCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.top = Path(temporary.name).resolve()


class TableTest(ProgramsCase):
    def setUp(self) -> None:
        super().setUp()
        layout = CASES["layout"]
        for name in layout["folders"]:
            (self.top / name).mkdir(parents=True, exist_ok=True)
        for name, text in layout["files"].items():
            (self.top / name).write_text(self.filled(text), encoding="utf-8")
        for name in layout["programs"]:
            write_program(self.top / name)
        for name, target in layout["links"]:
            (self.top / name).symlink_to(target)

    def filled(self, text: str | None) -> str | None:
        return None if text is None else text.replace("{top}", str(self.top))

    def folders(self, case: dict) -> list[str]:
        # The folder of the test can lie in the home folder, so a case always has one.
        return programs.repository_folders(self.top / case["place"], home=str(self.top / case.get("home", "plain")))

    def test_the_folders_of_a_repository(self) -> None:
        for case in CASES["folders"]:
            with self.subTest(case["name"]):
                own = [folder for folder in self.folders(case) if folder.startswith(str(self.top))]
                self.assertEqual(sorted(own), sorted(str(self.top / name) for name in case["is"]))

    def test_the_path_of_a_program(self) -> None:
        for case in CASES["path"]:
            with self.subTest(case["name"]):
                self.assertEqual(programs.trusted_path(self.filled(case["path"]), self.folders(case)),
                                 self.filled(case["is"]))

    def test_the_program_that_is_found(self) -> None:
        for case in CASES["program"]:
            with self.subTest(case["name"]):
                folders, path = self.folders(case), self.filled(case["path"])
                found = None if case["is"] is None else str(self.top / case["is"])
                self.assertEqual(programs.which("tool", folders, path), found)
                self.assertEqual(programs.left_out("tool", folders, path), self.filled(case.get("left_out")))
                options = programs.start_options("tool", folders, {"PATH": path})
                self.assertEqual("executable" in options, case["options"])
                if found is None:
                    with self.assertRaises(FileNotFoundError):
                        subprocess.run(["tool"], capture_output=True, **options)
                else:
                    ran = subprocess.run(["tool"], capture_output=True, text=True, check=True, **options)
                    self.assertEqual(ran.stdout, f"{found}\n")

    def test_the_variables(self) -> None:
        names = CASES["kept"] + CASES["not_kept"]
        self.assertEqual(sorted(programs.kept_environment(dict.fromkeys(names, "x"))), sorted(CASES["kept"]))

    def test_a_link_that_ends_nowhere(self) -> None:
        folders = [str(self.top / "repo")]
        self.assertEqual(programs.trusted_path(f"{self.top}/loop:{self.top}/more", folders),
                         f"{self.top}/loop:{self.top}/more")
        self.assertTrue(programs.leads_into("a\0b", folders))


class StartTest(ProgramsCase):
    def test_no_program_of_the_working_folder_when_no_entry_is_left(self) -> None:
        write_program(self.top / "tool")
        for path in ("", ":", ".", "bin", str(self.top)):
            with self.subTest(path), self.assertRaises(FileNotFoundError):
                options = programs.start_options("tool", [str(self.top)], {"PATH": path})
                self.assertEqual(options["env"]["PATH"], "/nonexistent")
                subprocess.run(["tool"], cwd=self.top, capture_output=True, **options)

    def test_a_name_with_a_slash_stays(self) -> None:
        write_program(self.top / "tool")
        name = str(self.top / "tool")
        self.assertEqual(programs.which(name, [str(self.top)]), name)
        self.assertIsNone(programs.left_out(name, [str(self.top)]))
        options = programs.start_options(name, [str(self.top)], {"PATH": "/usr/bin"})
        self.assertEqual(options, {"env": {"PATH": "/usr/bin"}})

    def test_an_environment_without_path(self) -> None:
        self.assertEqual(programs.start_options("tool", [str(self.top)], {"A": "1"}), {"env": {"A": "1"}})
        with unittest.mock.patch.dict(os.environ, clear=True):
            self.assertIsNotNone(programs.which("sh", [str(self.top)]))

    def test_the_environment_of_this_process_is_read_at_the_call_and_stays(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"GIT_DIR": "/x", "GIT_EDITOR": "ed", "PATH": "bin:/usr/bin"}):
            env = programs.start_options("git", [], also=("GIT_EDITOR",))["env"]
            self.assertEqual(os.environ["GIT_DIR"], "/x")
        self.assertEqual((env["PATH"], env["GIT_EDITOR"]), ("/usr/bin", "ed"))
        self.assertNotIn("GIT_DIR", env)

    def test_the_home_folder_of_the_environment(self) -> None:
        for home, is_known in ((str(self.top), True), ("", False), ("here", False)):
            with self.subTest(home), unittest.mock.patch.dict(os.environ, {"HOME": home}):
                self.assertEqual(programs.home_folder(), str(self.top) if is_known else None)
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop("HOME", None)
            self.assertIsNone(programs.home_folder())

    def test_a_pipe_in_place_of_a_file_of_git(self) -> None:
        os.mkfifo(self.top / ".git")
        self.assertIn(str(self.top), programs.repository_folders(self.top, home="/nonexistent"))


class GitTest(ProgramsCase):
    """With the Git of the computer."""

    def git(self, place: Path, *args: str, **env: str) -> subprocess.CompletedProcess:
        base = {"PATH": os.environ["PATH"], "HOME": str(self.top), "GIT_CONFIG_NOSYSTEM": "1", **env}
        return subprocess.run(
            ["git", "-c", "user.name=a", "-c", "user.email=a@example.invalid", *args], cwd=place, text=True,
            capture_output=True, check=True, **programs.start_options("git", [], base))

    def repository(self, name: str) -> Path:
        place = self.top / name
        place.mkdir()
        self.git(place, "init", "-q", "-b", "main")
        (place / "file").write_text(name, encoding="utf-8")
        self.git(place, "add", ".")
        self.git(place, "commit", "-q", "-m", name)
        return place

    def test_the_worktrees_that_git_makes(self) -> None:
        main, linked = self.repository("main"), self.top / "linked"
        self.git(main, "worktree", "add", "-q", "--detach", str(linked))
        for place in (main, linked):
            with self.subTest(place.name):
                found = programs.repository_folders(place, home="/nonexistent")
                self.assertLessEqual({str(main), str(linked)}, set(found))

    def test_the_folder_decides_which_repository_is_read(self) -> None:
        one, two = self.repository("one"), self.repository("two")
        ask = ("rev-parse", "--absolute-git-dir")
        for name, value in (("GIT_DIR", two / ".git"), ("GIT_WORK_TREE", two), ("GIT_COMMON_DIR", two / ".git"),
                            ("GIT_OBJECT_DIRECTORY", two / ".git/objects"), ("GIT_INDEX_FILE", two / ".git/index")):
            with self.subTest(name):
                self.assertEqual(self.git(one, *ask, **{name: str(value)}).stdout, f"{one}/.git\n")
                self.assertEqual(self.git(one, "status", "--porcelain", **{name: str(value)}).stdout, "")

    def test_a_setting_of_the_environment_reaches_git(self) -> None:
        one = self.repository("one")
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}
        self.assertEqual(self.git(one, "config", "a.b", **env).stdout, "c\n")

    def test_the_options_of_a_reading_command_win(self) -> None:
        one, mark = self.repository("one"), self.top / "mark"
        write_program(self.top / "watch", f"#!/bin/sh\n: > '{mark}'\n")
        self.git(one, "config", "core.fsmonitor", str(self.top / "watch"))
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor",
               "GIT_CONFIG_VALUE_0": str(self.top / "watch"),
               "GIT_CONFIG_PARAMETERS": f"'core.fsmonitor={self.top / 'watch'}'"}
        self.git(one, *programs.GIT_READ_OPTIONS, "status", **env)
        self.assertFalse(mark.exists())
        self.git(one, "status")
        self.assertTrue(mark.exists())

    def test_the_line_about_a_repository_of_the_environment(self) -> None:
        one, plain = self.repository("one"), self.top / "plain"
        plain.mkdir()
        base = {"PATH": os.environ["PATH"], "HOME": str(self.top), "GIT_CEILING_DIRECTORIES": str(self.top)}
        named = {**base, "GIT_DIR": str(one / ".git")}
        line = "note: no Git repository at or above {}; {} of the environment is not used"
        self.assertEqual(programs.unused_repository(plain, named), line.format(plain, "GIT_DIR"))
        self.assertEqual(programs.unused_repository(plain, {**named, "GIT_WORK_TREE": "x"}),
                         line.format(plain, "GIT_DIR and GIT_WORK_TREE"))
        self.assertIsNone(programs.unused_repository(plain, base))
        self.assertIsNone(programs.unused_repository(one, named))
        self.assertIsNone(programs.unused_repository(self.top / "missing", named))


class SourceTest(unittest.TestCase):
    def test_only_the_standard_library_is_imported(self) -> None:
        tree = ast.parse(Path(programs.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            for name in names:
                self.assertIn(name.split(".")[0], sys.stdlib_module_names)

    def test_the_syntax_is_that_of_python_3_10(self) -> None:
        ast.parse(Path(programs.__file__).read_text(encoding="utf-8"), feature_version=(3, 10))


if __name__ == "__main__":
    unittest.main()
