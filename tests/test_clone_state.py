"""Tests for ``controller.clone_state``: what a worker's clone holds beside its commits, read without its settings."""

from __future__ import annotations

import hashlib
import os
import struct
import sys
import unittest
import unittest.mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from controller import clone_state, codex_worker_landing as landing, codex_worker_sandbox, codex_worker_tree  # noqa: E402
from controller.errors import GitOperationError  # noqa: E402
from tests import clone_programs  # noqa: E402
from tests.test_codex_worker_landing import BRANCH, JOB, Fixture, git, out  # noqa: E402

CACHE_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n"


class CloneCase(Fixture):
    def block(self, tip: str | None = None) -> dict:
        return {"base": self.base, "tip": tip, "branch": BRANCH}

    def unfinished(self):
        return landing.unfinished_work(self.clone, self.runtime, JOB)

    def unseen(self, tip: str | None = None):
        return landing.unseen_work(self.clone, self.runtime, JOB, self.block(tip))

    def put(self, name: str, text: str = "x\n") -> None:
        (self.clone / name).parent.mkdir(parents=True, exist_ok=True)
        (self.clone / name).write_text(text, encoding="utf-8")

    def assert_unseen(self, *, refs=(), unwatched: int = 0, changed: int = 0, ignored: int = 0, tools=(), tip: str | None = None) -> None:
        self.assertIsNone(self.unfinished())  # ``git status`` shows nothing of it
        self.assertEqual(self.unseen(tip), ({"path": str(self.clone), "refs": list(refs), "unwatched": unwatched,
                                             "changed": changed, "ignored": ignored}, list(tools)))


class ProgramsOfTheCloneTest(CloneCase):
    def test_no_program_that_the_clone_names_is_started(self) -> None:
        for name, edit in clone_programs.PROGRAMS.items():
            with self.subTest(program=name):
                self.setUp()
                mark = self.tmp / "ran"
                edit(self.clone, mark)
                self.unfinished()
                self.unseen()
                self.assertFalse(mark.exists())

    def test_the_programs_would_run_with_the_settings_of_the_clone(self) -> None:
        """The other test proves something only while this one holds. Which hooks and filters of a kind run depends on
        the version of Git, so it is asked of those that every version runs."""
        for name in ("filter", "filter with an equals sign", "filter that is not UTF-8", "filter in a nested repository",
                     "hook", "remote for a missing object", "ssh for a missing object"):
            with self.subTest(program=name):
                self.setUp()
                mark = self.tmp / "ran"
                clone_programs.PROGRAMS[name](self.clone, mark)
                git(self.clone, "status", "--porcelain", check=False)
                self.assertTrue(mark.exists())

    def test_a_clone_with_another_repository_is_kept(self) -> None:
        clone_programs.PROGRAMS["filter in a nested repository"](self.clone, self.tmp / "ran")
        self.assertIn("inner", self.unfinished()["unreadable"])


class UnseenWorkTest(CloneCase):
    def test_a_clone_with_only_what_landed_holds_none(self) -> None:
        self.assertEqual(self.unseen(), (None, []))
        self.assertEqual(self.unseen(self.commit()), (None, []))

    def test_a_tracked_path_that_the_index_does_not_watch(self) -> None:
        for flag in ("--skip-worktree", "--assume-unchanged"):
            with self.subTest(flag=flag):
                self.setUp()
                git(self.clone, "update-index", flag, "src.txt")
                self.put("src.txt", "changed\n")
                self.assert_unseen(unwatched=1)

    def test_a_change_that_the_index_describes_as_none(self) -> None:
        name = self.clone / "src.txt"
        name.write_text("two\n", encoding="utf-8")  # as long as before
        os.utime(name, (1, 1))
        now = name.stat()
        index = bytearray((self.clone / ".git" / "index").read_bytes()[:-20])
        entry = index.index(b"src.txt") - 62
        struct.pack_into(">10I", index, entry, *(value & 0xffffffff for value in (
            now.st_ctime_ns // 10**9, now.st_ctime_ns % 10**9, now.st_mtime_ns // 10**9, now.st_mtime_ns % 10**9,
            now.st_dev, now.st_ino, 0o100644, now.st_uid, now.st_gid, now.st_size)))
        (self.clone / ".git" / "index").write_bytes(index + hashlib.sha1(index).digest())
        self.assert_unseen(changed=1)

    def test_a_clean_checkout_with_every_kind_of_file_holds_none(self) -> None:
        (self.root / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
        (self.root / "ident.txt").write_bytes(b"$Id$\n")
        (self.root / "utf16.txt").write_bytes("one\n".encode("utf-16"))
        (self.root / "run.sh").write_bytes(b"#!/bin/sh\n")
        (self.root / "run.sh").chmod(0o755)
        (self.root / "link").symlink_to("src.txt")
        (self.root / "caf\u00e9 \t").write_bytes(b"\xff\x00")
        git(self.root, "-c", "core.autocrlf=false", "add", ".")
        git(self.root, "commit", "-q", "-m", "files")
        (self.root / ".gitattributes").write_text(
            "* text=auto\nident.txt ident\nutf16.txt text working-tree-encoding=UTF-16\n", encoding="utf-8")
        git(self.root, "add", ".gitattributes")
        git(self.root, "rm", "-q", "--cached", "utf16.txt")
        git(self.root, "add", "utf16.txt")
        git(self.root, "commit", "-q", "-m", "attributes")
        self.base = out(self.root, "rev-parse", "HEAD")
        clone = self.fresh("job-kinds")
        self.assertIn(b"$Id: ", (clone / "ident.txt").read_bytes())
        self.assertEqual((clone / "crlf.txt").read_bytes(), b"one\r\ntwo\r\n")
        self.assert_holds_none(clone, "job-kinds")

    def fresh(self, job: str) -> Path:
        """A clone of the managed repository as a worker gets it."""
        return codex_worker_tree.prepare(self.managed, codex_worker_sandbox.WorkerLayout(self.runtime, job), self.base).path

    def assert_holds_none(self, clone: Path, job: str) -> None:
        self.assertIsNone(landing.unfinished_work(clone, self.runtime, job))
        self.assertEqual(landing.unseen_work(clone, self.runtime, job, self.block()), (None, []))

    def test_a_clean_clone_of_a_repository_with_pointer_files_holds_none(self) -> None:
        pointer = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 4\n"
        (self.root / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
        (self.root / "a.bin").write_bytes(pointer)
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "pointer")
        self.base = out(self.root, "rev-parse", "HEAD")
        settings = self.tmp / "settings"
        mark = self.tmp / "filtered"
        settings.write_text(f"[filter \"lfs\"]\nclean = \"touch '{mark}'; cat\"\nsmudge = \"touch '{mark}'; echo data\"\n"
                            "required = true\n", encoding="utf-8")
        for job, kept in (("job-plain", {}), ("job-filter", {"GIT_CONFIG_GLOBAL": str(settings)})):
            with self.subTest(job=job), unittest.mock.patch.dict(os.environ, kept):
                clone = self.fresh(job)
                self.assertEqual((clone / "a.bin").read_bytes(), pointer)
                self.assert_holds_none(clone, job)
        # Without the system's settings: Git prefers a `process` of the same filter that they may name.
        with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(settings), "GIT_CONFIG_NOSYSTEM": "1"}):
            git(self.tmp, "clone", "-q", str(self.root), str(self.tmp / "own"))
        self.assertTrue(mark.exists())  # a clone of the person's own does run it

    def test_a_file_that_a_rule_of_the_worker_ignores(self) -> None:
        def exclude(rule: str) -> None:
            (self.clone / ".git" / "info").mkdir(exist_ok=True)
            (self.clone / ".git" / "info" / "exclude").write_text(rule, encoding="utf-8")

        def the_rule_itself() -> None:
            self.put("notes/.gitignore", "*\n")
            self.put("notes/a.txt")

        def committed() -> str:
            self.put("a.log")
            return self.commit(".gitignore", "ign/\n*.log\n")

        for name, edit, count in (("exclude", lambda: (exclude("/a.txt\n"), self.put("a.txt")) and None, 1),
                                  ("a rule that ignores itself", the_rule_itself, 2),
                                  ("a committed rule", committed, 1)):
            with self.subTest(rule=name):
                self.setUp()
                tip = edit()
                self.assert_unseen(ignored=count, tip=tip)

    def test_an_exception_that_was_removed_counts_as_a_rule_of_the_worker(self) -> None:
        (self.root / ".gitignore").write_text("ign/\n*.log\n!keep.log\n", encoding="utf-8")
        git(self.root, "commit", "-q", "-am", "rules")
        self.base = out(self.root, "rev-parse", "HEAD")
        git(self.clone, "fetch", "-q", str(self.root), BRANCH)
        git(self.clone, "reset", "-q", "--hard", self.base)
        git(self.clone, "update-ref", "-d", "ORIG_HEAD")
        self.put("other.log")
        self.assertEqual(self.unseen(), (None, []))
        tip = self.commit(".gitignore", "ign/\n*.log\n")
        self.put("keep.log")
        self.assert_unseen(ignored=1, tip=tip)

    def set_base(self, files: dict[str, str]) -> None:
        """A new commit with ``files`` is the base, and the clone is at it."""
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "rules")
        self.base = out(self.root, "rev-parse", "HEAD")
        git(self.clone, "fetch", "-q", str(self.root), BRANCH)
        git(self.clone, "reset", "-q", "--hard", self.base)
        git(self.clone, "update-ref", "-d", "ORIG_HEAD")

    #: Names that hold what separates the fields of an answer of Git.
    NAMES = ("run.log", "run-12:30:45.log", "d:5:x/run.log", ".gitignore:1:*.log", "a\tb.log", ":1:\tb.log", "a\nb.log",
             "!lead.log", os.fsdecode(b"\xff:3:x.log"), "a\u2028:4:b.log")

    def test_a_name_never_makes_a_file_look_ignored_by_the_base(self) -> None:
        for name in self.NAMES:
            with self.subTest(name=os.fsencode(name)):
                self.setUp()
                tip = self.commit(".gitignore", "ign/\n*.log\n")
                self.put(name)
                self.assert_unseen(ignored=1, tip=tip)

    def test_a_name_never_makes_a_file_that_the_base_ignores_count(self) -> None:
        self.set_base({".gitignore": "ign/\n*.log\n", "p:4:q/.gitignore": "*.tmp\n"})
        for name in (*self.NAMES, "p:4:q/a.tmp", "p:4:q/a:1:!b.tmp"):
            self.put(name)
        self.assertEqual(self.unseen(), (None, []))

    def test_an_exception_of_the_base_with_colons_in_a_name(self) -> None:
        for rules, name, changed, text in (
                ({".gitignore": "ign/\n*.log\n!keep*\n"}, "keep-1:2:3.log", ".gitignore", "ign/\n*.log\n"),
                ({".gitignore": "ign/\n*.log\n!k:3:z.log\n"}, "k:3:z.log", ".gitignore", "ign/\n*.log\n"),
                ({"p:4:q/.gitignore": "*.log\n!keep.log\n"}, "p:4:q/keep.log", "p:4:q/.gitignore", "*.log\n")):
            with self.subTest(name=name):
                self.setUp()
                self.set_base(rules)
                self.assertEqual(self.unseen(), (None, []))
                tip = self.commit(changed, text)
                self.put(name)
                self.assert_unseen(ignored=1, tip=tip)

    def test_an_incomplete_answer_is_refused(self) -> None:
        tip = self.commit(".gitignore", "ign/\n*.log\n")
        self.put("run.log")
        real = clone_state._run

        def short(place, args, *rest, **options):
            code, text = real(place, args, *rest, **options)
            return code, text.replace("run.log", "other") if "check-ignore" in args else text

        with unittest.mock.patch.object(clone_state, "_run", short), self.assertRaises(GitOperationError):
            clone_state.unseen_work(self.clone, self.clone.parent, self.block(tip), landing._runner(self.clone.parent))

    def test_a_ref_with_a_line_separator_in_its_name_is_one_ref(self) -> None:
        git(self.clone, "branch", "a\u2028b")
        self.assertEqual(self.unseen(), (None, []))  # it is at the base
        tip = self.commit()
        git(self.clone, "checkout", "-q", "a\u2028b")
        self.commit("more.txt")
        git(self.clone, "checkout", "-q", BRANCH)
        self.assert_unseen(refs=["refs/heads/a\u2028b"], tip=tip)

    def test_a_commit_that_did_not_land(self) -> None:
        tip = self.commit()
        git(self.clone, "branch", "extra")
        self.assertEqual(self.unseen(tip), (None, []))  # it is at what landed
        git(self.clone, "checkout", "-q", "extra")
        self.commit("more.txt")
        git(self.clone, "checkout", "-q", BRANCH)
        self.assert_unseen(refs=["refs/heads/extra"], tip=tip)

    def test_a_stash_a_replacement_and_a_head_elsewhere(self) -> None:
        def stash() -> None:
            self.put("src.txt", "changed\n")
            git(self.clone, "stash", "-q")

        def replacement() -> None:
            git(self.clone, "replace", out(self.clone, "hash-object", "-w", ".gitignore"),
                out(self.clone, "rev-parse", "HEAD:src.txt"), "-f")

        for name, edit, refs in (("stash", stash, "refs/stash"), ("replace", replacement, "refs/replace/"),
                                 ("detached", lambda: git(self.clone, "checkout", "-q", "--detach"), f"refs/heads/{BRANCH}")):
            with self.subTest(kind=name):
                self.setUp()
                edit()
                found, _ = self.unseen()
                self.assertTrue(found["refs"] and found["refs"][0].startswith(refs), found)

    def test_what_the_rules_of_the_base_ignore_does_not_count(self) -> None:
        (self.root / ".gitignore").write_text("__pycache__/\n.venv/\nnode_modules/\n*.o\n", encoding="utf-8")
        (self.root / "web").mkdir()
        (self.root / "web" / ".gitignore").write_text("dist\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "rules")
        self.base = out(self.root, "rev-parse", "HEAD")
        git(self.clone, "fetch", "-q", str(self.root), BRANCH)
        git(self.clone, "reset", "-q", "--hard", self.base)
        for name in ("__pycache__/a.pyc", "pkg/__pycache__/b.pyc", ".venv/pyvenv.cfg", ".venv/.gitignore",
                     "node_modules/left/index.js", "node_modules/left/.gitignore", "web/dist/a.js", "web/x y.o",
                     "\u00e9\t.o"):
            self.put(name, "*\n")
        self.assertIsNone(self.unfinished())
        self.assertEqual(self.unseen(), (None, []))

    def test_a_folder_that_a_tool_marked_does_not_count_and_is_named(self) -> None:
        self.put("env/pyvenv.cfg")
        self.put("env/.gitignore", "*\n")
        self.put("env/lib/a.py")
        self.put("sub/.cache/CACHEDIR.TAG", CACHE_TAG)
        self.put("sub/.cache/.gitignore", "*\n")
        self.assertIsNone(self.unfinished())
        self.assertEqual(self.unseen(), (None, ["env", "sub/.cache"]))
        self.put("other/CACHEDIR.TAG", "not the tag\n")
        self.put("other/.gitignore", "*\n")
        self.assert_unseen(ignored=2, tools=["env", "sub/.cache"])

    def test_more_paths_than_one_command_gets(self) -> None:
        self.put("many/.gitignore", "*\n")
        for number in range(1500):
            self.put(f"many/{number}")
        self.assert_unseen(ignored=1501)

    def test_a_clone_that_cannot_be_read_is_kept_with_the_reason(self) -> None:
        found, _ = landing.unseen_work(self.clone, self.runtime, JOB, {"base": None, "branch": BRANCH})
        self.assertEqual(found, {"path": str(self.clone), "unreadable": "the landing block is malformed"})
        (self.clone / ".git" / "index").write_bytes(b"garbage")
        self.assertTrue(self.unseen()[0]["unreadable"])
        self.assertEqual(landing.unseen_work(self.tmp / "gone", self.runtime, JOB, self.block()), (None, []))

    def test_nothing_of_the_look_stays(self) -> None:
        self.put("env/pyvenv.cfg")
        self.put("env/.gitignore", "*\n")
        before = sorted(self.layout.base.iterdir()), out(self.root, "status", "--porcelain", "--ignored")
        self.unfinished()
        self.unseen()
        self.assertEqual((sorted(self.layout.base.iterdir()), out(self.root, "status", "--porcelain", "--ignored")), before)


if __name__ == "__main__":
    unittest.main()
