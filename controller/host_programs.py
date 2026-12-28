"""How the Controller starts the programs of the computer: :mod:`controller.programs` for the target of a command.

The *target* is the repository that a command works on. ``cli.main`` names it once; without one it is the repository
that holds the working folder. A program is looked up outside the target and outside the repository that the call names:
a worker's clone, a candidate or a copy is made for the target, and only the target says which folders are left out.
"""

from __future__ import annotations

import errno
import os
import signal
import subprocess
from collections.abc import Mapping, Sequence

from . import programs

#: The programs that show a text to the person. They choose no repository, and one who has set them for a run without
#: a terminal must not wait for an editor.
PERSONS_PROGRAMS = ("GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER")

#: For each Git that the Controller starts.
NO_REPLACED_OBJECTS = {"GIT_NO_REPLACE_OBJECTS": "1"}

#: The Git commands that only read; they get :data:`controller.programs.GIT_READ_OPTIONS`.
READING = frozenset({
    "cat-file", "check-ref-format", "diff", "diff-files", "diff-index", "diff-tree", "for-each-ref", "log", "ls-files",
    "ls-tree", "merge-base", "rev-list", "rev-parse", "show", "show-ref", "status",
})
_OPTIONS_WITH_A_VALUE = frozenset({"-C", "-c"})

#: Is the target while the working folder is gone and the target was named by a relative path: no folder can be left out.
UNKNOWN = object()

_target: "str | object | None" = None


def keep_exit_codes() -> None:
    """Give SIGCHLD its default action when it is ignored. A parent can leave it ignored, and then the exit code of
    every program reads 0. To be called in the main thread, before a program is started."""
    if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)


def set_target(repo: str | os.PathLike | None) -> None:
    """The repository that the command works on; ``None`` for the one that holds the working folder. A relative path
    in a working folder that is gone raises ``FileNotFoundError``, and then no program is started until a target is set."""
    global _target
    _target = UNKNOWN
    _target = None if repo is None else os.path.abspath(repo)


def folders(*places: str | os.PathLike) -> list[str]:
    """The checkouts of the target and of the repositories that hold ``places``. A target that was named counts also
    when it is no repository, unless it is the home folder. ``FileNotFoundError`` while the target is unknown."""
    if _target is UNKNOWN:
        raise FileNotFoundError(errno.ENOENT, "the working folder does not exist any more")
    if _target is None:
        try:
            return programs.repository_folders(os.getcwd(), *places)
        except OSError:  # the working folder is gone
            return programs.repository_folders(*places)
    found = programs.repository_folders(_target, *places)
    own = os.path.realpath(_target)
    if own not in found and own != programs.home_folder():
        found.insert(0, own)
    return found


def start_options(name: str, *places: str | os.PathLike, env: Mapping[str, str] | None = None) -> dict:
    """:func:`controller.programs.start_options` outside the target and ``places``. The variables of an ``env`` that
    the caller made all stay. Git reads each object as itself, never as one that replaces it."""
    options = programs.start_options(name, folders(*places), env, also=() if env is None else env)
    if name == "git":
        options["env"].update(NO_REPLACED_OBJECTS)
    return options


def which(name: str, *places: str | os.PathLike) -> str | None:
    """``shutil.which(name)`` outside the target and ``places``."""
    return programs.which(name, folders(*places))


def where_left_out(name: str, *places: str | os.PathLike) -> str:
    """The end of a message that ``name`` was not found: which file of ``PATH`` is not taken, or nothing."""
    found = programs.left_out(name, folders(*places))
    return "" if found is None else f" ({found} is not used: it lies in the repository, or its PATH entry is not absolute)"


def unused_repository(place: str | os.PathLike) -> str | None:
    """:func:`controller.programs.unused_repository` with a Git from outside the target and ``place``. Nothing while
    the target is unknown."""
    env = dict(os.environ)
    try:
        path = programs.path_for("git", env.get("PATH"), folders(place))
    except FileNotFoundError:
        return None
    if path is not None:
        env["PATH"] = path
    return programs.unused_repository(place, env)


def with_read_options(argv: Sequence[str]) -> list[str]:
    """``argv`` with the options of a reading command, when it is one of :data:`READING`."""
    argv = list(argv)
    if argv[:1] != ["git"]:
        return argv
    at = 1
    while at < len(argv) and argv[at].startswith("-"):
        at += 2 if argv[at] in _OPTIONS_WITH_A_VALUE else 1
    if at < len(argv) and argv[at] in READING:
        return ["git", *programs.GIT_READ_OPTIONS, *argv[1:]]
    return argv


def run_git(root: str | os.PathLike, args: Sequence[str], **options) -> subprocess.CompletedProcess:
    """``git -C <root> <args>`` with captured output; ``options`` go to :func:`subprocess.run`."""
    return subprocess.run(with_read_options(["git", "-C", str(root), *args]), capture_output=True, check=False,
                          **start_options("git", root), **options)


def query_environment(root: str | os.PathLike) -> dict[str, str]:
    """The environment that a script of the target's Workflow starts from. The script starts Git and ``gh`` itself, by
    name, so ``PATH`` has no folder whose ``git`` or ``gh`` is a link into the repository."""
    outside = folders(root)
    env = {**programs.start_options("git", outside, also=("GIT_TEST_FSMONITOR",))["env"], **NO_REPLACED_OBJECTS}
    for name in ("git", "gh"):
        path = programs.path_for(name, env.get("PATH"), outside)
        if path is not None:
            env["PATH"] = path
    return env


def policy_environment(env: Mapping[str, str]) -> dict[str, str]:
    """The environment of a command of the repository's policy: ``env`` over what is kept, with the whole ``PATH``."""
    return {**programs.kept_environment(), **env}


def worker_environment() -> dict[str, str]:
    """The environment that a worker inherits, with the whole ``PATH``: it works with the tools of the repository."""
    return programs.kept_environment(also=PERSONS_PROGRAMS)


def named_folders(argv: Sequence[str]) -> list[str]:
    """The folder that ``git -C <folder> ...`` names, if there is one."""
    return [argv[2]] if len(argv) > 2 and argv[1] == "-C" else []
