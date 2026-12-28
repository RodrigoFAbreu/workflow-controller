"""The Controller-owned runtime root: resolution ladder, atomic JSON I/O,
and the containment guard that makes "the Controller never writes Workflow
state" a checked invariant rather than a promise.

See ``docs/ai-workflow/CONTROLLER_GEN1_PLAN.md``, "Controller-owned runtime
state (the runtime root)".
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import secrets
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

from controller import host_programs
from controller.errors import RuntimeContainmentError, RuntimeRootUnwritableError

#: Precedence ladder rows, named so evidence can report which one fired.
LADDER_RUNTIME_DIR = 1
LADDER_ENV_HOME = 2
LADDER_ORIGIN_CHECKOUT = 3
LADDER_XDG_STATE = 4

_ENV_HOME = "WORKFLOW_CONTROLLER_HOME"

#: ``identity.RUNTIME_KIND_SOURCE``, spelled here because ``identity`` is
#: later in the dependency order.
_RUNTIME_KIND_SOURCE = "source"


def plain_name(name: object) -> bool:
    """Whether an id from a record or a command line may name a file or a folder: one path component and no way out
    of the folder that it is looked for in."""
    return isinstance(name, str) and name not in ("", ".", "..") and "/" not in name and "\0" not in name


def signalable_group(pgid: object) -> bool:
    """Whether ``pgid`` may be handed to ``os.killpg`` with a signal. ``killpg(1, sig)`` is ``kill(-1, sig)``,
    which signals every process the user may signal: it ends the whole desktop session. Group 0 is the caller's
    own group and a negative id is not a group, so only an integer above 1 that is not this process's own group
    is a worker group (``start_new_session=True`` makes the leader's pid, never 1, the group id). A fake record
    (a test's ``{"pid": 1, "pgid": 1}``) or a damaged job record must reach no signal."""
    return (isinstance(pgid, int) and not isinstance(pgid, bool) and pgid > 1 and pgid != os.getpgrp())


def _is_git_repository(path: Path) -> bool:
    """Whether ``path`` is (inside) a Git working tree, checked by asking
    Git rather than by looking for ``.git`` directly -- a worktree's own
    ``.git`` is a file, not a directory, and this must agree with every
    other ``git`` invocation in this package."""
    try:
        result = host_programs.run_git(path, ["rev-parse", "--git-dir"], text=True)
    except OSError:
        return False
    return result.returncode == 0


def resolve_runtime_root(
    *,
    runtime_dir: str | os.PathLike | None,
    origin_source_root: Path,
    runtime_kind: str,
    env: dict | None = None,
) -> tuple[Path, int]:
    """Resolve the runtime root per the stated precedence ladder. Returns
    ``(resolved_path, ladder_row)`` -- both are reported by ``status`` and
    carried in refusal evidence, never silently discarded.

    Row 3 (``<origin checkout>/.controller``) applies only to a ``"source"``
    runtime. A ``"package"`` or ``"unidentified"`` one falls through to row
    4 even when its origin sits inside a Git work tree -- a venv inside a
    checkout would otherwise resolve to ``site-packages/.controller``.

    ``env`` defaults to ``os.environ`` and is overridable only for tests
    (row 4's own ``XDG_STATE_HOME`` case, and row 2's env-var case, both
    need to be exercised without mutating the real process environment).
    """
    env = os.environ if env is None else env

    if runtime_dir is not None:
        return Path(runtime_dir).expanduser().resolve(), LADDER_RUNTIME_DIR

    home = env.get(_ENV_HOME)
    if home:
        return Path(home).expanduser().resolve(), LADDER_ENV_HOME

    if runtime_kind == _RUNTIME_KIND_SOURCE and _is_git_repository(origin_source_root):
        return (origin_source_root / ".controller").resolve(), LADDER_ORIGIN_CHECKOUT

    xdg_state = env.get("XDG_STATE_HOME")
    if xdg_state:
        base = Path(xdg_state).expanduser()
    else:
        base = Path.home() / ".local" / "state"
    return (base / "workflow-controller").resolve(), LADDER_XDG_STATE


def ensure_runtime_root(root: Path, *, ladder_row: int) -> Path:
    """Create ``root`` if it does not exist and confirm it is writable.
    Never a bare ``PermissionError``/``OSError`` -- always a named
    ``RuntimeRootUnwritableError`` carrying the resolved path and the
    ladder row that produced it."""
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / f".write-probe-{secrets.token_hex(8)}"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as exc:
        raise RuntimeRootUnwritableError(
            f"the runtime root at {root} (ladder row {ladder_row}) cannot be created or "
            f"written: {exc}",
            evidence={"path": str(root), "ladder_row": ladder_row, "os_error": str(exc)},
        ) from exc
    return root


def _assert_contained(root: Path, path: Path) -> None:
    root = root.resolve()
    try:
        path.resolve().relative_to(root)
    except ValueError:
        raise RuntimeContainmentError(
            f"refusing to write {path} -- it is outside the permitted root {root}",
            evidence={"path": str(path), "root": str(root)},
        ) from None


def assert_contained(root: Path, path: Path) -> None:
    """Public wrapper over the containment guard, for call sites that
    already own a narrower root than the full ``runtime_root`` (e.g.
    ``identity.py``'s snapshot-materialisation sites, each scoped to its
    own ``source_dir``/``dest``) -- see
    ``docs/ai-workflow/CONTROLLER_GEN1_HARDENING_PLAN.md``'s CP1. Neither
    parameter is runtime-root-specific: ``_assert_contained`` already
    checks any ``(root, path)`` pair."""
    _assert_contained(root, path)


def _atomic_write(runtime_root: Path, rel_path: str | os.PathLike, data: bytes) -> Path:
    """The shared atomic-write mechanics :func:`write_json` and
    :func:`write_bytes` both use: containment-checked, written to a
    ``.tmp`` sibling in the same directory, ``fsync``ed, then
    ``os.replace``d onto the target -- an interruption never leaves a
    half-written record."""
    full_path = (runtime_root / rel_path)
    _assert_contained(runtime_root, full_path)
    full_path = full_path.resolve()
    full_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = full_path.parent / f".{full_path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, full_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return full_path


def write_json(runtime_root: Path, rel_path: str | os.PathLike, obj: dict) -> Path:
    """Atomically write ``obj`` as canonical JSON to
    ``<runtime_root>/<rel_path>``. Raises ``RuntimeContainmentError`` unless
    the resolved destination is inside ``runtime_root`` -- containment is a
    package-wide invariant, enforced everywhere by
    ``assert_contained``/``_assert_contained``; this function reaches it via
    :func:`_atomic_write`, while ``identity.py``'s snapshot-materialisation
    sites call it directly against their own narrower roots.

    Atomic: writes to a ``.tmp`` sibling in the same directory, ``fsync``s
    it, then ``os.replace``s it onto the target -- an interruption never
    leaves a half-written record."""
    data = json.dumps(obj, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    return _atomic_write(runtime_root, rel_path, data)


def write_bytes(runtime_root: Path, rel_path: str | os.PathLike, data: bytes) -> Path:
    """Atomically write raw ``data`` (not JSON) to
    ``<runtime_root>/<rel_path>``, under the same containment guard and
    atomic write/fsync/replace sequence as :func:`write_json` -- the
    sibling write path for content that is not JSON (CP6's own worker
    ``jobs/<job_id>/worker.std{out,err}`` capture)."""
    return _atomic_write(runtime_root, rel_path, data)


def restrict_to_owner(runtime_root: Path, rel_path: str | os.PathLike) -> Path:
    """Set ``<runtime_root>/<rel_path>`` to mode ``0o600`` (a regular file, containment-checked, symlinks
    refused). For a file written by :func:`write_bytes` that holds content only the operator should read (a
    composed review verdict kept for a hand-recording, workflow-controller-h4e2b D3)."""
    full_path = runtime_root / rel_path
    _assert_contained(runtime_root, full_path)
    fd = os.open(full_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    return full_path


def make_executable(runtime_root: Path, rel_path: str | os.PathLike) -> Path:
    """Set ``<runtime_root>/<rel_path>`` to mode ``0o700`` (a regular file, containment-checked, symlinks
    refused). For a file written by :func:`write_bytes` that the owner must be able to execute: the private copy of
    Workflow's native executable (``workflow-controller-nx1``, D4)."""
    full_path = runtime_root / rel_path
    _assert_contained(runtime_root, full_path)
    fd = os.open(full_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(full_path))
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return full_path


def create_json(runtime_root: Path, rel_path: str | os.PathLike, obj: dict) -> Path:
    """Create ``<runtime_root>/<rel_path>`` holding ``obj`` as canonical
    JSON, with ``O_EXCL`` semantics: an existing file is a
    ``FileExistsError`` and is left untouched, so two processes can never
    both create one record (``workflow-controller-trunk-branch-pr-release-
    orchestration`` CP6's binding records). Containment-checked, and as
    atomic as :func:`write_json`: the bytes are written and ``fsync``ed to
    a ``.tmp`` sibling, which is then hard-linked onto the target (a link
    never replaces an existing name)."""
    data = json.dumps(obj, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    full_path = runtime_root / rel_path
    _assert_contained(runtime_root, full_path)
    full_path = full_path.resolve()
    full_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = full_path.parent / f".{full_path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.link(tmp_path, full_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return full_path


def rename_exclusive(runtime_root: Path, src_rel: str | os.PathLike, dst_rel: str | os.PathLike) -> Path:
    """Rename ``<runtime_root>/<src_rel>`` to ``<runtime_root>/<dst_rel>``
    without ever replacing an existing destination (``FileExistsError``,
    nothing changed). Both paths are containment-checked. Implemented as a
    hard link followed by removing the source, so an interruption between
    the two leaves both names holding the same bytes -- never neither."""
    src, dst = runtime_root / src_rel, runtime_root / dst_rel
    _assert_contained(runtime_root, src)
    _assert_contained(runtime_root, dst)
    src, dst = src.resolve(), dst.resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.link(src, dst)
    src.unlink()
    return dst


def remove_file(runtime_root: Path, rel_path: str | os.PathLike) -> None:
    """Remove ``<runtime_root>/<rel_path>`` (containment-checked). Used only
    to finish an interrupted :func:`rename_exclusive`, whose destination
    already holds the same bytes."""
    full_path = runtime_root / rel_path
    _assert_contained(runtime_root, full_path)
    full_path.resolve().unlink()


def create_log_file(runtime_root: Path, rel_path: str | os.PathLike) -> Path:
    """Create ``<runtime_root>/<rel_path>`` empty, with mode ``0o600``,
    and return its resolved path -- the file a worker then writes its own
    stream into (``workflow-controller-release-runtime-observability``
    CP4's ``jobs/<job_id>/worker.std{out,err}``). Containment-checked like
    every runtime write; ``O_CREAT | O_EXCL``, so an existing file is an
    ``OSError`` rather than a log two jobs share. Parent directories are
    created as needed."""
    full_path = runtime_root / rel_path
    _assert_contained(runtime_root, full_path)
    full_path = full_path.resolve()
    full_path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(full_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    return full_path


def fill_log_file(runtime_root: Path, rel_path: str | os.PathLike, data: bytes) -> Path:
    """Write ``data`` into the log file :func:`create_log_file` made at ``<runtime_root>/<rel_path>`` and return its
    resolved path (``workflow-controller-codex-worker-job-record`` CP2: the stream file of a worker that did not write
    it itself). Containment-checked; the file must already exist, is never followed through a symlink and keeps its
    mode, and the bytes are ``fsync``ed."""
    full_path = runtime_root / rel_path
    _assert_contained(runtime_root, full_path)
    fd = os.open(full_path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    return full_path.resolve()


def open_lock_file(root: Path, rel_path: str | os.PathLike) -> int:
    """Open ``<root>/<rel_path>`` for an ``flock``, creating it (mode
    ``0o600``, parent directories as needed) when absent, and return the
    descriptor. Containment-checked like every runtime write. The
    descriptor is ``O_CLOEXEC`` and never passed on, so a lock taken on it
    dies with this process (``workflow-controller-worker-lifecycle-
    ownership`` CP3: a job's supervisor lock, ``jobs/<job_id>/
    supervisor.lock``)."""
    full_path = root / rel_path
    _assert_contained(root, full_path)
    full_path = full_path.resolve()
    full_path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(full_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)


def append_jsonl(runtime_root: Path, rel_path: str | os.PathLike, obj: dict) -> Path:
    """Append ``obj`` as one JSON line to ``<runtime_root>/<rel_path>``
    (``workflow-controller-release-runtime-observability`` CP5's lifecycle
    event logs). Containment-checked like every runtime write; the object
    is serialised before the file is opened, so a non-JSON value is a
    ``TypeError`` that leaves the log untouched. ``O_APPEND | O_CREAT``,
    mode ``0o600``, one ``write()`` per line and no ``fsync``: the log is
    presentation, never an authority. Parent directories are created as
    needed."""
    data = json.dumps(obj, sort_keys=True).encode("utf-8") + b"\n"
    full_path = runtime_root / rel_path
    _assert_contained(runtime_root, full_path)
    full_path = full_path.resolve()
    full_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(full_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return full_path


#: The one-warning-per-process latch :func:`_best_effort` sets.
_best_effort_warned = False


def _best_effort(runtime_root: Path, rel_path: str | os.PathLike, write) -> bool:
    """Run ``write()``; on any ``Exception`` (never a ``BaseException``, so
    ``KeyboardInterrupt``/``SystemExit`` still propagate) report the first
    failure in this process on stderr and return ``False``. Catching
    ``Exception`` rather than ``OSError`` is deliberate: a containment
    refusal is a ``ControllerError`` and a non-JSON detail is a
    ``TypeError``, and neither may reach the lifecycle. The warning itself
    never raises either."""
    global _best_effort_warned
    try:
        write()
    except Exception as exc:  # noqa: BLE001 -- best-effort by contract
        if not _best_effort_warned:
            _best_effort_warned = True
            try:
                print(f"workflow-controller: warning: could not write {Path(runtime_root) / rel_path}: {exc}",
                      file=sys.stderr, flush=True)
            except Exception:  # noqa: BLE001 -- a closed stderr is not a lifecycle failure
                pass
        return False
    return True


def append_jsonl_best_effort(runtime_root: Path, rel_path: str | os.PathLike, obj: dict) -> bool:
    """:func:`append_jsonl`, best-effort: every event-log append goes
    through here. Returns whether the line was written."""
    return _best_effort(runtime_root, rel_path, lambda: append_jsonl(runtime_root, rel_path, obj))


def write_json_best_effort(runtime_root: Path, rel_path: str | os.PathLike, obj: dict) -> bool:
    """:func:`write_json`, best-effort: the run record
    (``runs/<run_id>.json``) goes through here. The job record never
    does -- it stays the only authority."""
    return _best_effort(runtime_root, rel_path, lambda: write_json(runtime_root, rel_path, obj))


def read_json(path: Path) -> dict | None:
    """Read and parse a JSON file, returning ``None`` if it does not exist.
    A malformed file raises ``json.JSONDecodeError`` (or ``OSError``) --
    this function never silently substitutes a default for corrupt content."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    return json.loads(raw)


#: The shared usage record's lock file (``workflow-controller-usage-budget``
#: CP1): ``<runtime_root>/usage.lock`` guards ``usage.json``.
USAGE_LOCK_NAME = "usage.lock"


@contextlib.contextmanager
def usage_lock(runtime_root: Path) -> Iterator[Path]:
    """Hold the exclusive ``flock`` on ``<runtime_root>/usage.lock`` for the
    whole read-modify-write of the shared usage record, creating the lock
    file as needed. Blocks until the lock is free, and is released when the
    block exits or the process dies. Yields the lock file's path."""
    fd = open_lock_file(runtime_root, USAGE_LOCK_NAME)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield Path(runtime_root) / USAGE_LOCK_NAME
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# The user settings file (workflow-controller-settings-and-telemetry CP1).
# It lives outside the runtime root, so its primitives are contained against
# the settings file's own directory.
# ---------------------------------------------------------------------------

#: The sibling lock file's suffix: ``settings.json`` is locked through
#: ``settings.json.lock`` in the same directory.
SETTINGS_LOCK_SUFFIX = ".lock"


def settings_target(path: str | os.PathLike) -> Path:
    """The file a settings path names, with symlinks resolved: the lock,
    the read and the write all act on it, so two spellings of one file
    share one lock and a symlinked file stays a symlink."""
    return Path(path).expanduser().resolve()


@contextlib.contextmanager
def settings_lock(path: str | os.PathLike) -> Iterator[Path]:
    """Hold the exclusive ``flock`` on the settings file's sibling lock
    file for the whole read-modify-write (I4), creating the directory and
    the lock file as needed. Blocks until the lock is free. Yields the
    resolved settings path. An ``OSError`` (an unwritable directory, say)
    propagates to the caller, which decides whether to skip its write."""
    target = settings_target(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = open_lock_file(target.parent, target.name + SETTINGS_LOCK_SUFFIX)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield target
    finally:
        os.close(fd)


def read_settings_bytes(path: str | os.PathLike) -> bytes | None:
    """The settings file's bytes, or ``None`` when it does not exist. Any
    other ``OSError`` propagates."""
    try:
        return settings_target(path).read_bytes()
    except FileNotFoundError:
        return None


def write_settings_atomically(path: str | os.PathLike, obj: dict) -> Path:
    """Write ``obj`` to the settings file as canonical JSON, atomically
    (:func:`write_json`'s temporary file, ``fsync`` and rename), contained
    against the file's own directory. The caller holds
    :func:`settings_lock`."""
    target = settings_target(path)
    return write_json(target.parent, target.name, obj)


# ---------------------------------------------------------------------------
# workflow-controller-codex-reviewer CP2 -- the review harness's tree, home
# and credential primitives. They live here because this module is the one
# the write-containment scan exempts; every one is containment-checked
# against a root the caller names, except :func:`replace_external_file`,
# whose single purpose is the operator-owned credential file.
# ---------------------------------------------------------------------------


def copy_tree(root: Path, src: Path, dst_rel: str | os.PathLike, *, skip) -> Path:
    """Copy the directory ``src`` to ``<root>/<dst_rel>``. ``skip(rel, is_dir)``
    is called with each entry's ``/``-separated path relative to ``src`` and
    drops it (a directory with its whole subtree) when true. Regular files keep
    their permission bits, symbolic links are copied as links (never followed),
    and anything else (a FIFO, a socket, a device) is left out."""
    dst = root / dst_rel
    _assert_contained(root, dst)
    dst = dst.resolve()
    dst.mkdir(parents=True, exist_ok=True)

    def walk(directory: Path, rel: str) -> None:
        with os.scandir(directory) as entries:
            listing = sorted(entries, key=lambda e: e.name)
        for entry in listing:
            child_rel = f"{rel}/{entry.name}" if rel else entry.name
            is_link = entry.is_symlink()
            is_dir = entry.is_dir(follow_symlinks=False)
            if skip(child_rel, is_dir):
                continue
            target = dst / child_rel
            if is_link:
                os.symlink(os.readlink(entry.path), target)
            elif is_dir:
                target.mkdir(mode=0o700)
                walk(Path(entry.path), child_rel)
                os.chmod(target, entry.stat(follow_symlinks=False).st_mode & 0o7777)
            elif entry.is_file(follow_symlinks=False):
                with open(entry.path, "rb") as source:
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as out:
                        while True:
                            block = source.read(1 << 20)
                            if not block:
                                break
                            out.write(block)
                os.chmod(target, entry.stat(follow_symlinks=False).st_mode & 0o7777)

    walk(src, "")
    return dst


def remove_tree(root: Path, rel_path: str | os.PathLike, *, keep: tuple[str, ...] = ()) -> None:
    """Remove ``<root>/<rel_path>`` (a file, a link, or a directory with its
    whole subtree), containment-checked and never following a symbolic link.
    A symbolic link among the components above the last one (below ``root``)
    is refused with ``RuntimeContainmentError`` before anything is removed, as
    is a ``..`` component; the last component may itself be a link, which is
    unlinked and its destination kept, unless the link leads outside ``root``
    (refused by the containment check, the link staying). An absolute
    ``rel_path`` is compared with ``root`` as given. ``keep`` names top-level
    children of a directory that stay (the review job's retained
    ``sessions/``); the directory itself then stays too. A path that is already
    gone is not an error. Directory modes are made writable on the way down, so
    a read-only subtree does not stop the removal."""
    root = Path(root)
    rel = Path(rel_path)
    if rel.is_absolute():
        try:
            rel = rel.relative_to(root)
        except ValueError:
            raise RuntimeContainmentError(
                f"refusing to remove {rel_path} -- it is outside the permitted root {root}",
                evidence={"path": str(rel_path), "root": str(root)},
            ) from None
    parts = [p for p in rel.parts if p not in ("", ".")]
    if ".." in parts:
        raise RuntimeContainmentError(
            f"refusing to remove {root / rel_path} -- it has a '..' component",
            evidence={"path": str(root / rel_path), "root": str(root)},
        )
    resolved_root = root.resolve()
    if not parts:
        target = root.parent.resolve() / root.name
        _assert_contained(root, target)
    else:
        walked = resolved_root
        for part in parts[:-1]:
            walked = walked / part
            try:
                is_link = stat.S_ISLNK(os.lstat(walked).st_mode)
            except FileNotFoundError:
                return
            if is_link:
                raise RuntimeContainmentError(
                    f"refusing to remove {root / rel_path} -- {walked} is a symbolic link",
                    evidence={"path": str(root / rel_path), "root": str(root), "link": str(walked)},
                )
        target = walked / parts[-1]
        _assert_contained(root, target)

    def clear(path: Path, top: bool) -> None:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return
        if not os.path.isdir(path) or os.path.islink(path):
            os.unlink(path)
            return
        os.chmod(path, info.st_mode | 0o700)
        with os.scandir(path) as entries:
            names = [e.name for e in entries]
        for name in names:
            if top and name in keep:
                continue
            clear(path / name, False)
        if not (top and keep):
            os.rmdir(path)

    clear(target, True)


def write_private_bytes(root: Path, rel_path: str | os.PathLike, data: bytes) -> Path:
    """Atomically write ``data`` to ``<root>/<rel_path>`` with mode ``0o600``
    (a credential copy or a Codex configuration file), containment-checked,
    ``fsync``ed, and renamed into place."""
    full_path = root / rel_path
    _assert_contained(root, full_path)
    full_path = full_path.resolve()
    full_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = full_path.parent / f".{full_path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, full_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return full_path


#: The verified-Claude-builds record's lock file: ``<runtime_root>/
#: verified-claude-builds.lock`` guards ``verified-claude-builds.json``.
BUILDS_LOCK_NAME = "verified-claude-builds.lock"


@contextlib.contextmanager
def builds_lock(runtime_root: Path, name: str = BUILDS_LOCK_NAME) -> Iterator[Path]:
    """Hold the exclusive ``flock`` on the verified-builds lock ``name`` (default:
    the Claude record's) for the whole read-merge-write of that record (as
    :func:`usage_lock` does for the usage record), so two concurrent
    verifications cannot lose an entry."""
    fd = open_lock_file(runtime_root, name)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield Path(runtime_root) / name
    finally:
        os.close(fd)


def read_owned_file(path: Path) -> bytes:
    """Read ``path`` through one ``O_NOFOLLOW`` descriptor and return its bytes,
    after checking on that descriptor (``fstat``) that it is a regular file owned
    by the effective user with no group or world write bit. A symlink, a
    replaced or foreign-owned file, or one writable by others raises
    ``OSError``; a swap between the check and the read cannot matter because
    both use the same descriptor."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{path} is not a regular file")
        if info.st_uid != os.geteuid():
            raise OSError(f"{path} is owned by another user")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise OSError(f"{path} is writable by group or others")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)


def write_private_json_nofollow(runtime_root: Path, rel_path: str | os.PathLike, obj: dict) -> Path:
    """Atomically write ``obj`` as canonical JSON to ``<runtime_root>/<rel_path>``
    with mode ``0o600``, never through a symlink: when the final component is a
    symlink the write is refused (``OSError``) and its target is left untouched.
    The parent directory is containment-checked and resolved; the file itself is
    replaced by name, not followed."""
    data = json.dumps(obj, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    full_path = Path(runtime_root) / rel_path
    _assert_contained(runtime_root, full_path.parent)
    parent = full_path.parent.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / full_path.name
    if os.path.islink(target):
        raise OSError(f"refusing to write through the symlink {target}")
    tmp_path = parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)
    return target


def replace_external_file(target: Path, data: bytes, *, mode: int) -> None:
    """Atomically replace one operator-owned file (the Codex credential file)
    with ``data``: a temporary file with ``mode`` in the same directory,
    ``fsync``ed and renamed over ``target``. Not containment-checked, because
    its one caller (``controller.review``'s credential copy-back) owns the
    check that the file is the operator's own and unchanged since the
    capture. The target's directory must already exist."""
    tmp_path = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def write_carried_file(root: Path, rel: str, data: bytes, *, mode: int) -> None:
    """Atomically write the regular file ``<root>/<rel>`` (the carry of ``codex_carry``, H4e3 D5 and D6): every
    directory component under ``root`` is created when missing and refused (``OSError``) when it is a symlink or not a
    directory, the content goes to a temporary file in the target's own directory opened with ``O_NOFOLLOW`` and
    ``O_EXCL``, is ``fsync``ed and renamed over the target, and a target that is a symlink or a directory is refused.
    ``rel`` must be relative with no ``..`` component. A rename of a file in place leaves the Git index as it was."""
    parts = rel.split("/")
    if not rel or rel.startswith("/") or ".." in parts or "" in parts:
        raise OSError(f"{rel!r} is not a relative path inside the root")
    directory = Path(root)
    for part in parts[:-1]:
        directory = directory / part
        if os.path.islink(directory):
            raise OSError(f"refusing to write through the symlink {directory}")
        if not directory.is_dir():
            directory.mkdir()
    target = directory / parts[-1]
    if os.path.islink(target) or target.is_dir():
        raise OSError(f"refusing to replace {target}: a symlink or a directory")
    tmp_path = directory / f".{target.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)
