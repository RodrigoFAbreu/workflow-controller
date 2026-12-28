"""Where a program of the computer is looked up, and which ``GIT_*`` variables it gets.

A command works on one repository. The programs that it starts by name (``git``, ``gh``, ...) are those of the
computer: they are looked up outside that repository, by its folders and by what links lead to. The next one on
``PATH`` is taken; when none is left, the program is missing. A path with a ``/`` that the caller names stays as it is.

The folder that a command works on decides which repository, index, objects and settings Git uses. Of the caller's
``GIT_*`` variables those stay that say who commits, how the network and a login work, which settings the person has,
and where the search for a repository ends.

The block from ``NOWHERE`` to the end of the file is the same in the Workflow, the Workflow Manager and the Workflow
Controller. It stays in one piece, uses the standard library only and runs with Python 3.10, although the Controller
itself needs a newer one. ``tests/program_cases.json`` holds its cases as data.

    folders = programs.repository_folders(root)
    subprocess.run(["git", "status"], cwd=root, **programs.start_options("git", folders))
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from collections.abc import Iterable, Mapping, Sequence

#: The ``PATH`` that finds nothing. With an empty one a program is taken from the working folder.
NOWHERE = "/nonexistent"

#: More than any file of Git that names one folder.
_LONGEST = 64 * 1024

GIT_KEPT = frozenset({
    "GIT_ASKPASS", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT", "GIT_PROXY_COMMAND", "GIT_TERMINAL_PROMPT",
    "GIT_ALLOW_PROTOCOL", "GIT_PROTOCOL_FROM_USER", "GIT_ATTR_NOSYSTEM", "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_NO_REPLACE_OBJECTS", "GIT_OPTIONAL_LOCKS",
})
#: ``GIT_LFS_*`` are the settings of a filter program, not Git's own.
GIT_KEPT_PREFIXES = (
    "GIT_AUTHOR_", "GIT_COMMITTER_", "GIT_HTTP_", "GIT_SSL_", "GIT_PROXY_SSL_", "GIT_LFS_",
    "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_",
)

#: The options of a Git command that only reads: no optional lock, no program that watches the files, no hook, and no
#: look at a signature. An option wins over every setting of the environment. The value of ``core.fsmonitor`` is empty
#: because Git before 2.36 takes ``false`` for the name of a program.
GIT_READ_OPTIONS = (
    "--no-optional-locks", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null", "-c", "log.showSignature=false",
)


def _same(one: str, other: str) -> bool:
    """Whether both paths name one file; compared as files, because some file systems ignore case."""
    try:
        return one == other or os.path.samestat(os.stat(one), os.stat(other))
    except (OSError, ValueError):
        return False


def _above(place: str) -> list[str]:
    """``place`` and every folder above it."""
    folders = [place]
    while os.path.dirname(place) != place:
        place = os.path.dirname(place)
        folders.append(place)
    return folders


def home_folder() -> str | None:
    """The folder that ``HOME`` names by an absolute path, else ``None``."""
    home = os.environ.get("HOME", "")
    return os.path.realpath(home) if os.path.isabs(home) else None


def _named_in(path: str, prefix: str = "") -> str | None:
    """The path in a small file of Git, after ``prefix``. A relative one starts at the file's folder."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):  # opening a pipe would wait
            return None
        with open(path, "rb") as handle:
            text = os.fsdecode(handle.read(_LONGEST).rstrip(b" \t\r\n"))
    except (OSError, ValueError):
        return None
    name = text[len(prefix):]
    if not text.startswith(prefix) or not name or "\0" in name:
        return None
    return os.path.realpath(os.path.join(os.path.dirname(path), name))


def repository_folders(*places: str | os.PathLike, home: str | None = None) -> list[str]:
    """The checkouts of every repository that holds one of the ``places``: each folder at or above it with a ``.git``,
    and the main checkout and the linked worktrees of that one.

    The home folder (``home``, else :func:`home_folder`) is never one of them: of a repository whose top folder is
    exactly the home folder only the linked worktrees count. Git is not asked, because it is itself looked up by this
    rule. A file that cannot be read names no folder.
    """
    home = home_folder() if home is None else os.path.realpath(home)
    found: list[str] = []

    def add(folder: str) -> None:
        if folder not in found and (home is None or not _same(folder, home)):
            found.append(folder)

    for place in places:
        for top in _above(os.path.realpath(place)):
            dot_git = os.path.join(top, ".git")
            if not os.path.lexists(dot_git):
                continue
            add(top)
            own = _named_in(dot_git, "gitdir: ") if os.path.isfile(dot_git) else os.path.realpath(dot_git)
            if own is None:
                continue
            common = _named_in(os.path.join(own, "commondir")) or own
            if os.path.basename(common) == ".git":
                add(os.path.dirname(common))
            worktrees = os.path.join(common, "worktrees")
            try:
                names = sorted(os.listdir(worktrees))
            except OSError:
                continue
            for name in names:
                checkout = _named_in(os.path.join(worktrees, name, "gitdir"))
                if checkout is not None:
                    add(os.path.dirname(checkout))
    return found


def _marks(folders: Sequence[str]) -> set:
    """What :func:`_is_below` compares with: the resolved path and the file number of each of the ``folders``."""
    marks: set = set()
    for folder in folders:
        try:
            folder = os.path.realpath(folder)
            marks.add(folder)
            info = os.stat(folder)
            marks.add((info.st_dev, info.st_ino))
        except OSError:
            continue
        except ValueError:
            marks.add("/")  # nothing can be compared with it
    return marks


def _is_below(path: str, marks: set) -> bool:
    if not marks:
        return False
    try:
        above = _above(os.path.realpath(path))
    except (OSError, ValueError):
        return True
    for folder in above:
        if folder in marks:
            return True
        try:
            info = os.stat(folder)
        except OSError:
            continue
        if (info.st_dev, info.st_ino) in marks:
            return True
    return False


def leads_into(path: str, folders: Sequence[str]) -> bool:
    """Whether ``path``, once links and ``..`` are resolved, is one of the ``folders`` or below it; compared as files
    too, because some file systems ignore case. What cannot be resolved counts as inside."""
    return _is_below(path, _marks(folders))


def _trusted(path: str, marks: set, name: str | None = None) -> str:
    def stays(entry: str) -> bool:
        if not entry.startswith("/") or _is_below(entry, marks):
            return False
        file = os.path.join(entry, name) if name else None
        return file is None or not os.path.lexists(file) or not _is_below(file, marks)
    return os.pathsep.join(entry for entry in path.split(os.pathsep) if stays(entry)) or NOWHERE


def trusted_path(path: str | None, folders: Sequence[str]) -> str | None:
    """The entries of ``path`` that are absolute and do not lead into one of the ``folders``. A missing ``PATH``
    (``None``) stays missing; when no entry is left, the result finds no program."""
    return None if path is None else _trusted(path, _marks(folders))


def path_for(name: str, path: str | None, folders: Sequence[str]) -> str | None:
    """:func:`trusted_path` without the entries whose file ``name`` is a link that leads into the ``folders``."""
    return None if path is None else _trusted(path, _marks(folders), name)


def which(name: str, folders: Sequence[str], path: str | None = None) -> str | None:
    """``shutil.which(name)`` outside the ``folders``, on ``path`` or else the ``PATH`` of this process. A ``name``
    with a ``/`` is not looked up on ``PATH`` and stays as it is."""
    if os.path.dirname(name):
        return shutil.which(name)
    path = os.environ.get("PATH", os.defpath) if path is None else path
    return shutil.which(name, path=path_for(name, path, folders))


def left_out(name: str, folders: Sequence[str], path: str | None = None) -> str | None:
    """The file that ``PATH`` names for ``name`` when :func:`which` finds nothing because of the ``folders`` or because
    the entry is not absolute; for the message that says so. ``None`` when there is no such file."""
    if os.path.dirname(name) or which(name, folders, path) is not None:
        return None
    return shutil.which(name, path=os.environ.get("PATH", os.defpath) if path is None else path)


def is_kept(variable: str) -> bool:
    """Whether a variable of the caller reaches Git and the programs that may start Git."""
    return not variable.startswith("GIT_") or variable in GIT_KEPT or variable.startswith(GIT_KEPT_PREFIXES)


def kept_environment(env: Mapping[str, str] | None = None, *, also: Iterable[str] = ()) -> dict[str, str]:
    """``env``, or else the environment of this process, without the variables that :func:`is_kept` leaves out.
    ``also`` names more variables that stay. ``PATH`` stays whole."""
    also = frozenset(also)
    source = os.environ if env is None else env
    return {name: value for name, value in source.items() if is_kept(name) or name in also}


def start_options(name: str, folders: Sequence[str], env: Mapping[str, str] | None = None, *,
                  also: Iterable[str] = ()) -> dict:
    """The keyword arguments with which :mod:`subprocess` starts the program ``name`` outside the ``folders``.

    ``env`` is :func:`kept_environment` with the ``PATH`` that remains. ``executable`` is there only when ``PATH``
    would first find a link that leads into the ``folders``. The arguments of the command stay as they are.
    """
    child = kept_environment(env, also=also)
    options: dict = {"env": child}
    if "PATH" not in child:
        return options
    marks = _marks(folders)
    path = child["PATH"] = _trusted(child["PATH"], marks)
    own = path if os.path.dirname(name) else _trusted(path, marks, name)
    if own != path:
        options["executable"] = shutil.which(name, path=own) or os.path.join(NOWHERE, name)
    return options


def unused_repository(place: str | os.PathLike, env: Mapping[str, str] | None = None) -> str | None:
    """One line for a command that failed in ``place``, when no repository is there and the environment names one."""
    source = os.environ if env is None else env
    names = " and ".join(name for name in ("GIT_DIR", "GIT_WORK_TREE") if name in source)
    if not names or not os.path.isdir(place):
        return None
    try:
        found = subprocess.run(["git", "rev-parse", "--absolute-git-dir"], cwd=place, stdin=subprocess.DEVNULL,
                               capture_output=True, check=False,
                               **start_options("git", repository_folders(place), source)).returncode == 0
    except OSError:
        return None
    if found:
        return None
    return f"note: no Git repository at or above {os.path.realpath(place)}; {names} of the environment is not used"
