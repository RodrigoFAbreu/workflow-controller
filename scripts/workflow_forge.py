# state_writer: false
"""The Workflow's one fixed GitHub query and the single parser of its output
(workflow-2.8.0, `gate-policy-and-reopening`, D-GP-Trust and D-GP-Invalidation).

CI results and pull-request facts that satisfy a gate come only from GitHub,
queried by the Workflow itself with the one argv below. Nothing in a
repository file, a policy or the environment can alter that argv, and the `gh`
that runs is resolved to an absolute path that is refused inside the
repository, a worktree, the temporary directory or a world-writable
directory. An orchestrator's reported fact goes through the same parser
(`parse_forge_raw`) but is only ever tighten-only (it can trigger this query,
never decide).

Stdlib-only; it never imports another Workflow module and writes nothing. It also
holds `run_program`, by which every module of the Workflow starts a program.
"""
from __future__ import annotations

import atexit
import functools
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

#: A full page of results is undecidable: `gh pr list` truncates at `--limit`,
#: so a green match could be taken as unique while a red one is omitted.
FORGE_PR_LIST_LIMIT = 200
#: `gh pr list` returns at most the first 100 reviews of a pull request (one
#: page, oldest first), so a record holding 100 or more may omit the newest.
FORGE_REVIEW_PAGE_LIMIT = 100
FORGE_QUERY_NAME = "pr-list-v1"
FORGE_TIMEOUT_SECONDS = 30
_JSON_FIELDS = "number,url,state,headRefOid,reviewDecision,reviews,statusCheckRollup"
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_REMOTE_RE = re.compile(r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)(?P<repo>[^/]+/[^/]+?)(?:\.git)?/?$")
_PR_STATES = {"OPEN": "open", "CLOSED": "closed", "MERGED": "merged"}
_DECISIONS = {"APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"}
#: The review authors whose reviews count, by the repository owner's type:
#: the owner always; on a user-owned repository its collaborators too, who
#: have write access there. On an organization-owned repository, or when the
#: owner's type is unknown, a collaborator or member may hold read access
#: only, so only the owner's reviews count.
_COUNTED_ASSOCIATIONS = {"User": {"OWNER", "COLLABORATOR", "MEMBER"}}
_OWNER_ONLY = {"OWNER"}
_FAILED_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
_PENDING_STATUSES = {"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"}


class ForgeError(Exception):
    """A refusal that names a stable `code`; nothing is stored when one is raised."""
    code = "forge_error"


class ForgeUnavailableError(ForgeError):
    """`gh` is missing, unauthenticated, failed, timed out or printed non-JSON."""
    code = "forge_unavailable"


class ForgeUndecidableError(ForgeError):
    """The answer cannot decide: two open pull requests, a full page, or an
    unsafe `gh` location."""
    code = "forge_undecidable"


class ForgeProvenanceRequiredError(ForgeError):
    code = "forge_provenance_required"


class ForgeDigestMismatchError(ForgeError):
    code = "forge_digest_mismatch"


class ForgeRepositoryMismatchError(ForgeError):
    code = "forge_repository_mismatch"


class ForgeUnparseableError(ForgeError):
    code = "forge_unparseable"


def gh_argv(repository: str, queried_commit: str, gh_path: str = "gh") -> list[str]:
    """The one fixed query, as an argv (`--limit` explicit, no shell)."""
    return [gh_path, "pr", "list", "--repo", repository, "--state", "all", "--search", queried_commit,
            "--limit", str(FORGE_PR_LIST_LIMIT), "--json", _JSON_FIELDS]


def owner_argv(repository: str, gh_path: str = "gh") -> list[str]:
    """The fixed query for the repository owner's type (no shell)."""
    return [gh_path, "repo", "view", repository, "--json", "isInOrganization"]


def parse_owner_raw(raw) -> str | None:
    """`User` or `Organization` from the verbatim stdout of `owner_argv`: a
    JSON object with exactly the one key `isInOrganization` holding a bool.
    Anything else is None (unknown)."""
    try:
        document = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(document, dict) or list(document) != ["isInOrganization"]:
        return None
    value = document["isInOrganization"]
    if value is True:
        return "Organization"
    if value is False:
        return "User"
    return None


# ---- the shared look-up: the same text in workflow_forge.py and workflow_backlog.py
# Where a program of the computer is looked up, and which `GIT_*` variables it gets. A command works on one
# repository. The programs that it starts by name are those of the computer: they are looked up outside that
# repository, by its folders and by what links lead to. The folder that a command works on decides which
# repository, index, objects and settings Git uses.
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


#: What the look-ups of this process found: a command starts Git many times with one `PATH`.
_FOUND: dict = {}


def index_stays(place: str | os.PathLike) -> bool:
    """Whether the caller's `GIT_INDEX_FILE` is an index of the checkout that holds `place`: it lies in no
    Git folder, or in the one of this checkout. A commit hook has such an index. A temporary folder that
    :func:`belongs_to` names has an index of its own."""
    index = os.environ.get("GIT_INDEX_FILE")
    if index is None or any(folder in _FOR for folder in _above(os.path.realpath(place))):
        return False
    folders = repository_folders(place)

    def asked(question: str) -> str | None:
        try:
            done = subprocess.run(["git", "rev-parse", question], cwd=place, stdin=subprocess.DEVNULL,
                                  capture_output=True, check=False, **start_options("git", folders))
        except OSError:
            return None
        return os.fsdecode(done.stdout.removesuffix(b"\n")) if done.returncode == 0 else None

    # Git reads a relative name from the top of the working tree.
    index = os.path.realpath(os.path.join(asked("--show-toplevel") or place, index))
    above = _above(index)[1:]
    if any(os.path.exists(folder) and not os.path.isdir(folder) for folder in above):
        return False  # `.git/index` of the main checkout, read in a linked worktree, whose `.git` is a file
    for folder in above:
        if os.path.lexists(os.path.join(folder, "HEAD")) and any(
                os.path.lexists(os.path.join(folder, name)) for name in ("objects", "commondir")):
            own = asked("--absolute-git-dir")
            return own is not None and _same(own, folder)
    return True


#: The temporary folders of this process, each with the folder for whose repository it was made.
_FOR: dict[str, str] = {}


def belongs_to(folder: str | os.PathLike, place: str | os.PathLike) -> None:
    """A program that works in the temporary `folder` is looked up outside the checkouts of `place` too."""
    _FOR[os.path.realpath(folder)] = os.path.realpath(place)


def program_options(name: str, place: str | os.PathLike, env: Mapping[str, str] | None = None) -> dict:
    """:func:`start_options` for a command that works in the folder `place`. The checkouts are read at every
    call, because a command can add one; what they and `PATH` lead to is remembered.

    `GIT_INDEX_FILE` stays or goes by what :func:`index_stays` says of the caller's. An index that the Workflow
    itself puts into `env` would go too; nothing does that today."""
    folders = repository_folders(place, *[_FOR[folder] for folder in _above(os.path.realpath(place)) if folder in _FOR])
    child = kept_environment(env, also=("GIT_INDEX_FILE",) if index_stays(place) else ())
    if "PATH" not in child:
        return {"env": child}
    look = (tuple(folders), child["PATH"], name)
    if look not in _FOUND:
        _FOUND[look] = start_options(name, folders, {"PATH": child["PATH"]})
    options = dict(_FOUND[look])
    options["env"] = {**child, "PATH": options["env"]["PATH"]}
    return options


def keep_exit_codes() -> None:
    """Set `SIGCHLD` back to its default if it is ignored, because the exit code of a child is then lost.

    This holds for the whole process, also for a program that imports this module. Only the main thread can
    change it; a start from another thread is refused, so that a failure is never read as success."""
    if signal.getsignal(signal.SIGCHLD) is signal.SIG_IGN:
        try:
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        except ValueError:
            raise ChildProcessError("SIGCHLD is ignored, so no exit code can be read; the main thread has to set it "
                                    "to its default first") from None


#: The first folder in which Git failed while a variable that names a repository was left out.
_FAILED: list[str] = []


def _say_unused() -> None:
    line = unused_repository(_FAILED[0])
    if line is not None:
        print(line, file=sys.stderr)


def _git_failed(place: str | os.PathLike) -> None:
    if not _FAILED and ("GIT_DIR" in os.environ or "GIT_WORK_TREE" in os.environ):
        _FAILED.append(os.path.realpath(place))
        atexit.register(_say_unused)


def run_program(args: Sequence[str], *, cwd: str | os.PathLike | None = None, place: str | os.PathLike | None = None,
                env: Mapping[str, str] | None = None, **options) -> subprocess.CompletedProcess:
    """`subprocess.run` with :func:`program_options` for the folder `place`, else `cwd`, else the current one.
    Every program that the Workflow starts by a name is started here."""
    keep_exit_codes()
    place = place or cwd or os.curdir
    check = options.pop("check", False)
    done = subprocess.run(args, cwd=cwd, **program_options(args[0], place, env), **options)
    if done.returncode and args[0] == "git":
        _git_failed(place)
    if check:
        done.check_returncode()
    return done
# ---- end of the shared look-up


def _git(repo_root: Path, *args: str) -> str:
    try:
        result = run_program(["git", *args], cwd=repo_root, capture_output=True, text=True)
    except OSError as exc:
        raise ForgeUnavailableError(f"git could not run: {exc}") from exc
    if result.returncode != 0:
        raise ForgeUnavailableError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def origin_repository(repo_root: Path) -> str:
    """`<owner>/<name>` of `origin`; it must be a `github.com` repository."""
    url = _git(repo_root, "remote", "get-url", "origin").strip()
    match = _REMOTE_RE.match(url)
    if not match or not _REPOSITORY_RE.match(match.group("repo")):
        raise ForgeUnavailableError(f"origin {url!r} is not a github.com repository")
    return match.group("repo")


def _under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _world_writable(path: Path) -> bool:
    try:
        return bool(path.stat().st_mode & 0o002)
    except OSError:
        return True


def _temp_roots() -> list[Path]:
    roots = {tempfile.gettempdir(), os.environ.get("TMPDIR") or "/tmp", "/tmp", "/var/tmp", "/dev/shm"}
    return [Path(os.path.realpath(root)) for root in roots if root]


def _worktree_roots(repo_root: Path) -> list[Path]:
    roots = [Path(os.path.realpath(repo_root))]
    roots.extend(Path(folder) for folder in repository_folders(repo_root) if Path(folder) not in roots)
    try:
        listing = _git(repo_root, "worktree", "list", "--porcelain")
    except ForgeError:
        return roots
    for line in listing.splitlines():
        if line.startswith("worktree "):
            roots.append(Path(os.path.realpath(line[len("worktree "):])))
    return roots


def resolve_gh(repo_root: Path) -> dict:
    """`{path, sha256}` of the first `gh` in an absolute folder of `PATH`, symlinks resolved. A `gh`
    that is not found is `forge_unavailable`; one whose resolved executable or
    directory is inside the repository, any worktree, the temporary directory
    or a world-writable directory (or is itself world-writable) is
    `forge_undecidable`, naming the path. The executable is never run here."""
    # A `gh` inside the repository is refused below, with its path, and not passed over.
    found = shutil.which("gh", path=trusted_path(os.environ.get("PATH", os.defpath), []))
    if found is None:
        raise ForgeUnavailableError("gh is not installed (not found on PATH)")
    resolved = Path(os.path.realpath(found))
    directory = resolved.parent
    for label, roots in (("the repository or a worktree", _worktree_roots(Path(repo_root))),
                         ("the temporary directory", _temp_roots())):
        if any(_under(resolved, root) for root in roots):
            raise ForgeUndecidableError(f"the resolved gh {str(resolved)!r} is inside {label}")
    if _world_writable(directory) or _world_writable(resolved):
        raise ForgeUndecidableError(
            f"the resolved gh {str(resolved)!r} is world-writable or in a world-writable directory")
    return {"path": str(resolved), "sha256": hashlib.sha256(resolved.read_bytes()).hexdigest()}


def _default_run(argv: list[str], timeout: int, repo_root: Path | None = None) -> str:
    try:
        result = run_program(argv, place=repo_root, capture_output=True, text=True, timeout=timeout, shell=False)
    except subprocess.TimeoutExpired as exc:
        raise ForgeUnavailableError(f"gh timed out after {timeout}s") from exc
    except OSError as exc:
        raise ForgeUnavailableError(f"gh could not run: {exc}") from exc
    if result.returncode != 0:
        raise ForgeUnavailableError(f"gh exited {result.returncode}: {result.stderr.strip()[:300]}")
    return result.stdout


def _check_state(entry: dict) -> str:
    """`failure`, `pending` or `success` for one rollup entry."""
    conclusion = str(entry.get("conclusion") or entry.get("state") or "").upper()
    status = str(entry.get("status") or "").upper()
    if conclusion in _FAILED_CONCLUSIONS or conclusion in {"FAILURE", "ERROR"}:
        return "failure"
    if status in _PENDING_STATUSES or conclusion in _PENDING_STATUSES or conclusion == "EXPECTED":
        return "pending"
    if not conclusion or status not in {"", "COMPLETED"}:
        return "pending"  # an entry with no conclusion, or an unfinished status, is not a pass
    return "success"


_STATE_RANK = {"success": 0, "pending": 1, "failure": 2}
_FIRST_INSTANT = datetime(1, 1, 1, tzinfo=timezone.utc)  # what GitHub emits for an unset time
_LAST_INSTANT = datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc)


def _check_time(value):
    """A usable timezone-aware instant, or None (missing, not text, unparseable, naive, or out of range by value)."""
    if not isinstance(value, str):
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    # compared as aware values, never converted: year 1 with a positive offset overflows in UTC
    return moment if _FIRST_INSTANT < moment <= _LAST_INSTANT else None


def _check_identity(entry: dict) -> tuple:
    if entry.get("name") or not entry.get("context"):
        return ("check", str(entry.get("workflowName") or ""), str(entry.get("name") or "unnamed"))
    return ("context", str(entry["context"]))


def _standing_state(group: list[dict]) -> str:
    """The state one check identity stands at: that of its latest run when every
    other run had completed before it started (a re-run); otherwise the worst."""
    states = [_check_state(entry) for entry in group]
    if len(group) == 1:
        return states[0]
    starts = [_check_time(entry.get("startedAt")) for entry in group]
    worst = max(states, key=_STATE_RANK.__getitem__)
    if any(start is None for start in starts):
        return worst
    latest = max(starts)
    if starts.count(latest) != 1:
        return worst
    index = starts.index(latest)
    for position, entry in enumerate(group):
        if position == index:
            continue
        done = _check_time(entry.get("completedAt"))
        if done is None or done > latest:
            return worst  # concurrent with the latest run: the order cannot be established
    return states[index]


def _checks(rollup) -> dict:
    """`{state, failing}` over the latest run of each check: `failure` when any
    check stands failed, else `pending` when any is unfinished or none reported
    (fail closed), else `success`."""
    groups: dict[tuple, list[dict]] = {}
    entries = rollup if isinstance(rollup, list) else []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ForgeUnparseableError("a statusCheckRollup entry is not an object")
        groups.setdefault(_check_identity(entry), []).append(entry)
    failing: list[str] = []
    pending = False
    for identity, group in groups.items():
        standing = _standing_state(group)
        if standing == "failure":
            failing.append(identity[-1])
        elif standing == "pending":
            pending = True
    if failing:
        state = "failure"
    elif pending or not entries:
        state = "pending"
    else:
        state = "success"
    return {"state": state, "failing": sorted(set(failing))}


def _counted_reviews(reviews: list, owner_type) -> list[dict]:
    """The reviews that count: a pull-request review counts only when its
    author has write access, the same reviewers GitHub's review decision
    counts. That is established for the repository owner, and for a
    collaborator of a user-owned repository; a review whose author or
    association is missing or of another kind does not count. A record that
    may have omitted reviews (a full review page) has none that count."""
    if len(reviews) >= FORGE_REVIEW_PAGE_LIMIT:
        return []
    allowed = _COUNTED_ASSOCIATIONS.get(owner_type, _OWNER_ONLY) if isinstance(owner_type, str) else _OWNER_ONLY
    counted = []
    for review in reviews:
        if not isinstance(review, dict):
            continue
        author = review.get("author")
        login = author.get("login") if isinstance(author, dict) else None
        association = review.get("authorAssociation")
        if not isinstance(login, str) or not login or not isinstance(association, str) or association not in allowed:
            continue
        counted.append(review)
    return counted


def _derive(record: dict, owner_type=None) -> dict:
    state = _PR_STATES.get(str(record.get("state")))
    head = record.get("headRefOid")
    if state is None or not isinstance(head, str) or not _COMMIT_RE.match(head):
        raise ForgeUnparseableError("a pull request record has no usable state or headRefOid")
    number, url = record.get("number"), record.get("url")
    if not isinstance(number, int) or isinstance(number, bool) or not isinstance(url, str):
        raise ForgeUnparseableError("a pull request record has no number or url")
    reviews = record.get("reviews") or []
    if not isinstance(reviews, list):
        raise ForgeUnparseableError("reviews is not a list")
    counted = _counted_reviews(reviews, owner_type)
    requested = [r for r in counted if r.get("state") == "CHANGES_REQUESTED"]
    findings = requested[-1].get("body") if requested else None
    decision = record.get("reviewDecision") or None
    if decision is not None and decision not in _DECISIONS:
        raise ForgeUnparseableError(f"unknown reviewDecision {decision!r}")
    # Only the latest counted review whose state is the decision sets
    # review_id and reviewed_head, so a later COMMENTED review neither makes an
    # approval of an earlier head current nor re-keys a changes request. With
    # no such review (no decision, REVIEW_REQUIRED, or a decision no counted
    # review carries) both stay null, and the pull request is neither approved
    # nor objected to at any head. A review that does not count never sets
    # review_id, reviewed_head or findings.
    carrying = [r for r in counted if r.get("state") == decision] if decision is not None else []
    latest = carrying[-1] if carrying else None
    reviewed_head = review_id = None
    if isinstance(latest, dict):
        commit = latest.get("commit") or {}
        reviewed_head = commit.get("oid") if isinstance(commit, dict) else None
        review_id = latest.get("id")
    # `review_decision` stays as GitHub reports it: a decision on an earlier head is
    # not softened here (D-GP-Acceptance requirement 5); the consumers that need a
    # current decision compare `reviewed_head` with `head` themselves.
    return {
        "pr": {"number": number, "url": url}, "state": state, "head": head, "review_decision": decision,
        "reviewed_head": reviewed_head, "checks": _checks(record.get("statusCheckRollup")),
        "review_id": review_id, "findings": findings if decision == "CHANGES_REQUESTED" else None,
    }


NO_PULL_REQUEST = {"pr": None, "state": "none", "head": None, "review_decision": None, "reviewed_head": None,
                   "checks": {"state": "pending", "failing": []}, "review_id": None, "findings": None}


def parse_forge_raw(raw: str, repository: str, queried_commit: str, owner_type=None) -> dict:
    """The single parser both sources use: derives the fact from the verbatim
    stdout of the fixed query. A full page (200 or more records) and more than
    one open pull request are `forge_undecidable`; unparseable input is
    `forge_unparseable`. With no open record the newest closed or merged one
    stands; with none at all the fact is `state: none`. Nothing the reporter
    derived is read. `owner_type` (`User`, `Organization` or None for
    unknown) decides whose reviews count (`_counted_reviews`)."""
    if not _REPOSITORY_RE.match(repository or ""):
        raise ForgeRepositoryMismatchError(f"repository {repository!r} is not <owner>/<name>")
    if not _COMMIT_RE.match(queried_commit or ""):
        raise ForgeUnparseableError(f"queried_commit {queried_commit!r} is not 40 hex")
    try:
        records = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ForgeUnparseableError(f"the query output is not JSON: {exc}") from exc
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise ForgeUnparseableError("the query output is not a list of objects")
    if len(records) >= FORGE_PR_LIST_LIMIT:
        raise ForgeUndecidableError(
            f"the answer is a full page ({len(records)} >= {FORGE_PR_LIST_LIMIT}); more pull requests may match")
    opened = [r for r in records if r.get("state") == "OPEN"]
    if len(opened) > 1:
        raise ForgeUndecidableError(
            f"{len(opened)} open pull requests carry {queried_commit}: {sorted(r.get('number') for r in opened)}")
    if opened:
        return _derive(opened[0], owner_type)
    if not records:
        return json.loads(json.dumps(NO_PULL_REQUEST))
    numbered = [r for r in records if isinstance(r.get("number"), int)]
    if len(numbered) != len(records):
        raise ForgeUnparseableError("a pull request record has no number")
    return _derive(max(numbered, key=lambda r: r["number"]), owner_type)


def query_forge_pr_facts(repo_root: Path, queried_commit: str, *, run=_default_run, resolve=None) -> dict:
    """Runs the fixed query for `queried_commit`, then the owner-type query,
    and returns `{facts, raw, raw_sha256, repository, queried_commit, gh_path,
    gh_sha256, owner_argv, owner_type, owner_raw_sha256}`. `run(argv,
    timeout) -> stdout` is the test seam (the module's own default runs the
    absolute path, no shell, 30 seconds); `resolve` defaults to `resolve_gh`.
    A failed or unparseable owner-type query never fails the query: the owner
    type is then None (unknown) and only the owner's reviews count; its
    `owner_raw_sha256` is None when it printed nothing usable to digest.
    Writes nothing and raises a `ForgeError` that names its code."""
    repository = origin_repository(Path(repo_root))
    gh = (resolve or resolve_gh)(Path(repo_root))
    if run is _default_run:
        run = functools.partial(_default_run, repo_root=repo_root)
    raw = run(gh_argv(repository, queried_commit, gh["path"]), FORGE_TIMEOUT_SECONDS)
    owner_query = owner_argv(repository, gh["path"])
    try:
        owner_raw = run(owner_query, FORGE_TIMEOUT_SECONDS)
    except (ForgeError, ValueError):  # a refusal, a timeout, or stdout that is not UTF-8
        owner_raw = None
    owner_type = parse_owner_raw(owner_raw) if isinstance(owner_raw, str) else None
    owner_raw_sha256 = hashlib.sha256(owner_raw.encode("utf-8")).hexdigest() if isinstance(owner_raw, str) else None
    facts = parse_forge_raw(raw, repository, queried_commit, owner_type)
    return {"facts": facts, "raw": raw, "raw_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "repository": repository, "queried_commit": queried_commit,
            "gh_path": gh["path"], "gh_sha256": gh["sha256"],
            "owner_argv": owner_query, "owner_type": owner_type, "owner_raw_sha256": owner_raw_sha256}
