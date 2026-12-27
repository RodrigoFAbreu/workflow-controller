"""What the clone of a Codex worker holds beside its commits, read without the settings that the clone names.

The worker can write everything in its clone, the ``.git`` folder too. So Git reads the clone through a :class:`View`:
a Git folder of the Controller's own with settings of its own, and links to the objects, the index and the ``info``
folder of the clone, which are data. A filter, a hook or a remote that the clone's settings define is none there,
whatever its name is.

``git status`` shows neither a tracked path that the index marks as not to be watched or describes wrongly, nor a file
that a rule of the worker ignores, nor a commit at another ref; :func:`unseen_work` looks for these.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from controller import codex_worker_sandbox, gitrepo, runtime
from controller.errors import GitOperationError

#: The settings that ``git clone`` makes from what the file system can do. They have a say in what is a change.
_OF_THE_FILE_SYSTEM = r"^core\.(filemode|ignorecase|precomposeunicode|symlinks)$"
_FULL_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
#: No rule but those of the project and of ``.git/info/exclude``.
_NO_EXCLUDES_FILE = ("-c", "core.excludesFile=/dev/null")
_IGNORE_FILE = ".gitignore"
#: The start of a ``CACHEDIR.TAG``, with which a tool marks a folder that it can make again.
_CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"


def _run(place: Path, args: Sequence[str], runner: gitrepo.Runner, *, accept: Sequence[int] = (0,), **given
         ) -> tuple[int, str]:
    """The exit code, one of ``accept``, and the output as text that gives the bytes of every path back."""
    argv = ["git", "-C", str(place), *args]
    result = runner(argv, **given)
    if result.returncode not in accept:
        said = result.stderr.decode("utf-8", "replace").strip()
        raise GitOperationError(f"git failed in the clone (exit {result.returncode}): {said}",
                                evidence={"argv": argv, "exit_code": result.returncode, "stderr": said})
    return result.returncode, result.stdout.decode("utf-8", "surrogateescape")


def _read(place: Path, args: Sequence[str], runner: gitrepo.Runner) -> str:
    return _run(place, args, runner)[1]


def in_clone(runner: gitrepo.Runner) -> gitrepo.Runner:
    """``runner`` for ``git -C <clone> ...``: a ``git status`` compares a repository in the index by its commit and
    starts no Git in it, because that one would read the settings there."""
    def run(argv: Sequence[str], **given):
        argv = list(argv)
        at = 3
        while at < len(argv) and argv[at].startswith("-"):
            at += 2 if argv[at] == "-c" else 1
        if argv[at:at + 1] == ["status"]:
            argv.insert(at + 1, "--ignore-submodules=dirty")
        return runner(argv, **given)
    return run


class View:
    """The Git folder; made in ``folder``, which exists, is empty and lies where no worker writes. With ``own_index``
    neither the index nor the ``info`` folder of the clone is linked, and the first ``read-tree`` makes an index."""

    def __init__(self, folder: Path, clone: Path, head: str | None, core: Sequence[str] = (), *,
                 own_index: bool = False) -> None:
        self.folder, self.head, self.core = Path(os.path.abspath(folder)), head, tuple(core)
        git = Path(os.path.abspath(clone)) / ".git"
        (self.folder / "refs").mkdir()
        for data in ("objects",) if own_index else ("objects", "index", "info"):
            (self.folder / data).symlink_to(git / data)
        for name in ("HEAD", "config"):
            runtime.assert_contained(self.folder, self.folder / name)
        (self.folder / "HEAD").write_text("ref: refs/heads/none\n" if head is None else f"{head}\n", encoding="ascii")
        is_sha256 = head is not None and len(head) == 64
        lines = ["[core]", f"repositoryFormatVersion = {int(is_sha256)}", "bare = false", "untrackedCache = false", *core]
        if is_sha256:
            lines += ["[extensions]", "objectFormat = sha256"]
        (self.folder / "config").write_text("\n".join(lines) + "\n", encoding="utf-8")

    @classmethod
    def of(cls, folder: Path, clone: Path, runner: gitrepo.Runner) -> View:
        """The view at the commit of the clone's ``HEAD``. Neither command starts a program or opens an object."""
        found = gitrepo.config_probe(clone, ["--includes", "--type=bool", "-z", "--get-regexp", _OF_THE_FILE_SYSTEM],
                                     runner=runner) or ""
        core = [f"{key.removeprefix('core.')} = {value}"
                for key, _, value in (entry.partition("\n") for entry in found.split("\0") if entry)]
        status, out = _run(clone, [*gitrepo.LANDING_CONFIG, "rev-parse", "-q", "--verify", "HEAD"], runner, accept=(0, 1))
        head = out.strip() if status == 0 else None
        if head is not None:
            if not _FULL_ID.fullmatch(head):
                raise GitOperationError(f"HEAD of the clone is {head!r}, not a full commit id", evidence={"commit": head})
        return cls(folder, clone, head, core)

    def runner(self, runner: gitrepo.Runner) -> gitrepo.Runner:
        """``runner`` for ``git -C <clone> ...`` on this folder."""
        def run(argv: Sequence[str], **given):
            return in_clone(runner)([*argv[:3], f"--git-dir={self.folder}", "--work-tree=.", *argv[3:]], **given)
        return run


def unfinished_work(clone: Path, scratch: Path, runner: gitrepo.Runner) -> tuple[int, int]:
    """How many tracked paths differ from ``HEAD`` and how many are untracked, not ignored. A clone with another
    repository in it is refused: what is in that one would not be told. ``scratch`` is a folder of the Controller's."""
    codex_worker_sandbox.check_nested(clone)
    with tempfile.TemporaryDirectory(prefix="clone-view-", dir=scratch) as folder:
        view = View.of(Path(folder), clone, runner)
        return gitrepo.status_counts(clone, config=gitrepo.LANDING_CONFIG, runner=view.runner(runner))


def unwatched_paths(clone: Path, runner: gitrepo.Runner) -> list[str]:
    """The tracked paths that the index marks as ``assume-unchanged`` or ``skip-worktree``, so that no change of theirs
    is shown."""
    out = _read(clone, ["ls-files", "-v", "-z"], runner)
    return [entry[2:] for entry in out.split("\0") if entry and (entry[0] == "S" or entry[0].islower())]


def changed_paths(clone: Path, view: View, scratch: Path, runner: gitrepo.Runner) -> list[str]:
    """The tracked paths whose content is not that of ``HEAD``. The index of the clone has no say: its entries hold file
    times and sizes, by which ``git status`` takes a file for unchanged, and the worker can write them. A file that
    differs from its blob only in line ends is not changed: a fresh index shows it so after a clean checkout too."""
    if view.head is None:
        return []
    with tempfile.TemporaryDirectory(prefix="clone-index-", dir=scratch) as folder:
        git = View(Path(folder), clone, view.head, view.core, own_index=True).runner(runner)
        _read(clone, [*gitrepo.LANDING_CONFIG, "read-tree", view.head], git)
        out = _read(clone, [*gitrepo.LANDING_CONFIG, "status", "--porcelain=v1", "-z", "--untracked-files=no",
                            "--no-renames"], git)

        def same_lines(path: str) -> bool:
            file = clone / path
            if file.is_symlink() or not file.is_file():
                return False
            blob = _read(clone, ["cat-file", "blob", f"{view.head}:{path}"], git).encode("utf-8", "surrogateescape")
            return b"\n".join(file.read_bytes().split(b"\r\n")) == b"\n".join(blob.split(b"\r\n"))

        return [entry[3:] for entry in out.split("\0") if entry and not (entry[:2] == " M" and same_lines(entry[3:]))]


def other_refs(clone: Path, branch: str, base: str, tip: str, runner: gitrepo.Runner) -> list[str]:
    """The refs that hold something other than what landed from ``base`` to ``tip``, sorted: those at another object,
    every replacement of an object, and ``branch`` when it is not at ``tip`` with ``HEAD`` on it."""
    out = _read(clone, [*gitrepo.LANDING_CONFIG, "for-each-ref", "--format=%(objectname) %(HEAD)%(refname)"], runner)
    own, has_own, others = f"refs/heads/{branch}", False, []
    for line in out.split("\n")[:-1]:
        at, _, rest = line.partition(" ")
        name = rest[1:]
        if name == own:
            has_own = rest[0] == "*" and at == tip
        elif at not in (base, tip) or name.startswith("refs/replace/"):
            others.append(name)
    return sorted(others if has_own else [*others, own])


def newly_ignored_paths(clone: Path, base: str, scratch: Path, view: gitrepo.Runner, runner: gitrepo.Runner) -> list[str]:
    """The ignored paths of the clone that the rules of the commit ``base`` do not ignore. A folder that is ignored as a
    whole is one path, with a slash at its end. ``view`` runs Git on the :class:`View` of the clone.

    The rules of ``base`` are laid out in a folder of their own with an empty file or folder for each of the paths, and
    Git is asked there, so a rule that was added, changed, moved or removed counts as Git takes it."""
    out = _read(clone, [*gitrepo.LANDING_CONFIG, *_NO_EXCLUDES_FILE, "status", "--porcelain=v1", "-z",
                        "--untracked-files=all", "--ignored=matching", "--no-renames"], view)
    ignored = [entry[3:] for entry in out.split("\0") if entry.startswith("!! ")]
    if not ignored:
        return []
    with tempfile.TemporaryDirectory(prefix="clone-rules-", dir=scratch) as top:
        rules, git = Path(top) / "tree", Path(top) / "git"
        git.mkdir()
        (rules / ".git" / "objects").mkdir(parents=True)  # empty; a view needs one
        for entry in _read(clone, ["ls-tree", "-r", "-z", "--full-tree", base], view).split("\0"):
            head, _, path = entry.partition("\t")
            if path.rpartition("/")[2] == _IGNORE_FILE and head.startswith("100"):
                runtime.assert_contained(rules, rules / path)
                (rules / path).parent.mkdir(parents=True, exist_ok=True)
                blob = _read(clone, ["cat-file", "blob", head.split()[2]], view)
                (rules / path).write_bytes(blob.encode("utf-8", "surrogateescape"))
        for path in ignored:
            if path.endswith("/"):
                (rules / path).mkdir(parents=True, exist_ok=True)
            else:
                (rules / path).parent.mkdir(parents=True, exist_ok=True)
                (rules / path).touch()
        asked = [f"./{path}" for path in ignored]
        _, out = _run(rules, [*_NO_EXCLUDES_FILE, "check-ignore", "--no-index", "--verbose", "--non-matching", "-z",
                              "--stdin"], View(git, rules, None).runner(runner), accept=(0, 1),  # 1: no rule for any
                      given=b"".join(os.fsencode(path) + b"\0" for path in asked))
    fields = out.split("\0")[:-1]  # four for each path: the file of the rule, its line, the rule, the path
    if len(fields) != 4 * len(asked) or fields[3::4] != asked:
        raise GitOperationError("git check-ignore did not answer for each path",
                                evidence={"paths": len(asked), "fields": len(fields)})
    return [path for path, source, rule in zip(ignored, fields[::4], fields[2::4]) if not source or rule.startswith("!")]


def tool_folder(clone: Path, path: str) -> str | None:
    """The outermost folder at or above ``path`` that a tool marked as its own, with a ``CACHEDIR.TAG`` or a
    ``pyvenv.cfg``; never the clone itself."""
    parts = Path(path).parts
    for count in range(1, len(parts) + 1):
        folder = clone.joinpath(*parts[:count])
        if folder.is_symlink() or not folder.is_dir():
            return None
        tag, settings = folder / "CACHEDIR.TAG", folder / "pyvenv.cfg"
        if settings.is_file() and not settings.is_symlink():
            return "/".join(parts[:count])
        if tag.is_file() and not tag.is_symlink():
            with open(tag, "rb") as handle:
                if handle.read(len(_CACHE_TAG)) == _CACHE_TAG:
                    return "/".join(parts[:count])
    return None


def unseen_work(clone: Path, scratch: Path, landing: Mapping, runner: gitrepo.Runner) -> tuple[dict | None, list[str]]:
    """What neither the commits of the ``landing`` block nor :func:`unfinished_work` show: ``refs`` at something other
    than what landed, how many tracked paths are ``unwatched``, how many others are ``changed`` although the index says
    that they are not, and how many are ``ignored`` by a rule that the base does not have; ``None`` without any. And the
    folders that a tool marked as its own and only such a rule ignores: they do not count, and the record names each of
    them."""
    base, branch = landing.get("base"), landing.get("branch")
    tip = landing.get("tip") or base  # without a tip there was nothing to land
    if not (isinstance(branch, str) and branch and all(isinstance(at, str) and _FULL_ID.fullmatch(at) for at in (base, tip))):
        raise ValueError("the landing block is malformed")
    codex_worker_sandbox.check_nested(clone)
    with tempfile.TemporaryDirectory(prefix="clone-view-", dir=scratch) as folder:
        look = View.of(Path(folder), clone, runner)
        view = look.runner(runner)
        refs = other_refs(clone, branch, base, tip, runner)
        unwatched = unwatched_paths(clone, view)
        changed = set(changed_paths(clone, look, scratch, runner)) - set(unwatched)
        ignored, tools = 0, set()
        for path in newly_ignored_paths(clone, base, scratch, view, runner):
            tool = tool_folder(clone, path)
            if tool is None:
                ignored += 1
            else:
                tools.add(tool)
    named = [os.fsencode(tool).decode("utf-8", "replace") for tool in sorted(tools)]
    if not refs and not unwatched and not changed and not ignored:
        return None, named
    return {"refs": refs, "unwatched": len(unwatched), "changed": len(changed), "ignored": ignored}, named
