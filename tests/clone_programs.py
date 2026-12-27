"""Ways in which a clone can name a program that a Git command there would start, for the tests of the clones.

Each function of :data:`PROGRAMS` takes a clone with a tracked file and the path of a mark; the program makes the mark.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path


def git(place: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    return subprocess.run(["git", "-C", str(place), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          capture_output=True, check=True, env=env).stdout.decode("utf-8", "surrogateescape")


def _settings(clone: Path, text: bytes) -> None:
    with open(clone / ".git" / "config", "ab") as config:
        config.write(b"\n" + text)


def _touch(clone: Path) -> str:
    """The first tracked file, with a stat that is not the index's, so that Git looks at the content."""
    name = git(clone, "ls-files", "-z").split("\0")[0]
    (clone / name).write_bytes((clone / name).read_bytes())
    os.utime(clone / name, (1, 1))
    return name


def _filter(name: bytes, variable: bytes = b"clean") -> Callable[[Path, Path], None]:
    def edit(clone: Path, mark: Path) -> None:
        _settings(clone, b'[filter "%b"]\n\t%b = "touch %b; cat"\n' % (name, variable, os.fsencode(mark)))
        info = clone / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_bytes(b"* filter=" + name + b"\n")
        _touch(clone)
    return edit


def _nested(clone: Path, mark: Path) -> None:
    inner = clone / "inner"
    inner.mkdir()
    git(inner, "init", "-q")
    (inner / "file").write_text("one\n", encoding="utf-8")
    git(inner, "add", "file")
    git(inner, "commit", "-q", "-m", "inner")
    git(clone, "update-index", "--add", "--cacheinfo", f"160000,{git(inner, 'rev-parse', 'HEAD').strip()},inner")
    _filter(b"plain")(inner, mark)


def _fsmonitor(clone: Path, mark: Path) -> None:
    program = mark.with_name(mark.name + "-program")
    program.write_text(f"#!/bin/sh\ntouch {mark}\n", encoding="utf-8")
    program.chmod(0o755)
    _settings(clone, f"[core]\n\tfsmonitor = {program}\n".encode())


def _hook(clone: Path, mark: Path) -> None:
    hook = clone / ".git" / "hooks" / "post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch {mark}\n", encoding="utf-8")
    hook.chmod(0o755)
    _settings(clone, f"[core]\n\thooksPath = {hook.parent}\n".encode())
    _touch(clone)


def _hook_of_the_settings(clone: Path, mark: Path) -> None:
    _settings(clone, f'[hook "mine"]\n\tevent = post-index-change\n\tcommand = touch {mark}\n'.encode())
    _touch(clone)


def _missing_object(settings: str) -> Callable[[Path, Path], None]:
    """The tree of ``HEAD`` is missing, and a remote of the settings says that it has it."""
    def edit(clone: Path, mark: Path) -> None:
        tree = git(clone, "rev-parse", "HEAD^{tree}").strip()
        objects = clone / ".git" / "objects"
        for pack in (objects / "pack").glob("*.pack"):
            data = pack.read_bytes()
            for part in (objects / "pack").glob(f"{pack.stem}.*"):
                part.unlink()
            env = {**os.environ, "GIT_DIR": str(clone / ".git")}
            subprocess.run(["git", "unpack-objects", "-q"], input=data, env=env, check=True, capture_output=True)
        loose = objects / tree[:2] / tree[2:]
        loose.chmod(0o644)
        loose.unlink()
        _settings(clone, (f'[core]\n\trepositoryformatversion = 1\n[extensions]\n\tpartialClone = o\n[remote "o"]\n'
                          f"\tpromisor = true\n{settings.format(mark=mark)}").encode())
    return edit


PROGRAMS: dict[str, Callable[[Path, Path], None]] = {
    "filter": _filter(b"plain"),
    "filter process": _filter(b"plain", b"process"),
    "filter with an equals sign": _filter(b"x=y"),
    "filter that is not UTF-8": _filter(b"x\xff"),
    "filter with a dot": _filter(b"x.y"),
    "filter in a nested repository": _nested,
    "file watcher": _fsmonitor,
    "hook": _hook,
    "hook of the settings": _hook_of_the_settings,
    "remote for a missing object": _missing_object('\turl = ext::sh -c "touch% {mark}"\n[protocol "ext"]\n\tallow = always\n'),
    "ssh for a missing object": _missing_object('\turl = ssh://host/x\n[core]\n\tsshCommand = "touch {mark}; false"\n'),
}
