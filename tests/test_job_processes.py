"""The one rule for what is a job's (``job._job_processes``), as a table: the kind of the record, the state of its
recorded leader, of its anchor and of its other processes, and what ``resume``, ``resume --abandon`` and the same with
``--acknowledge-unverifiable-worker`` do then.

Offline, with real test-owned processes. The ones that are not the job's carry no mark and stand for another program of
the same user: each cell asserts that they get no signal.
"""

from __future__ import annotations

import dataclasses
import os
import signal
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from controller import job, worker  # noqa: E402
from controller.errors import (  # noqa: E402
    LifecycleWorkerActiveError, LifecycleWorkerUnverifiableError, OwnedWorkDetachedError, PendingJobReconciliationError,
)
from tests import process_fixtures  # noqa: E402
from tests.test_job_codex_worker_resume import OrphanFixture  # noqa: E402

KINDS = ("review", "tester", "codex", "claude")
#: A command's result: it closed the record, or it refused with exit 45.
OK, R = "closes", "refuses"
OTHER_BOOT = {"boot_id": "00000000-0000-0000-0000-000000000000"}
#: A number that no process has.
FREE = 4_194_400
#: A command that waits for what does not end is stopped after this time.
COMMAND_SECONDS = 20


@dataclasses.dataclass(frozen=True)
class Cell:
    """``worker`` and ``anchor`` name a state of :class:`TableTest`; ``others`` the job's other processes. ``results``
    are those of ``resume``, ``--abandon`` and ``--abandon`` with the flag. ``ends`` are the commands that end the
    job's own processes, ``by_hand`` marks a cell that is closed after the command that the refusal names."""

    kinds: tuple[str, ...]
    worker: str
    others: str
    results: tuple[str, str, str]
    anchor: str = "none"
    ends: tuple[int, ...] = ()
    by_hand: bool = False


ENDED = ("review", "tester", "codex")  # `resume` ends what is the job's; a Claude worker is followed
BY_HAND = ("review", "tester")  # and there the plain `--abandon` does what `resume` does
#: The recorded leader is there. It leads its own group, whatever the record says.
LED = tuple(state + number for state in ("runs", "a zombie")
            for number in ("", " and no pgid", ", with another pgid in the record"))
CELLS = [
    # The recorded number is another program's, or nobody's.
    *(Cell(KINDS, state, "none", (OK, OK, OK)) for state in (
        "gone", "its number is free and no start time", "gone, with a zombie in its group", "its number is used again",
        "its number is used again, with a group", "its number is used again, with an unreadable group",
        "another boot", "another boot, with a group", "another boot, with an unreadable group",
        "another boot and the same start time", "its number is used again and no pgid")),
    # The leader has ended, and a member of its group has no mark that can be read.
    *(Cell(KINDS, state, "none", (R, R, OK)) for state in (
        "gone, with a group", "gone, with an unreadable group", "gone, with a group and no start time",
        "gone, with a group and no pgid")),
    # It cannot be decided.
    *(Cell(KINDS, state, "none", (R, R, OK)) for state in (
        "no start time", "another pid namespace", "another host", "no boot id and the same start time", "a string",
        "no number", "a foreign /proc", "gone, with a group and no boot id")),
    # It is the job's.
    *(Cell(BY_HAND, state, "none", (OK, OK, R), ends=(0, 1)) for state in LED),
    *(Cell(("codex",), state, "none", (OK, R, R), ends=(0,)) for state in LED),
    Cell(BY_HAND, "gone", "marked", (OK, OK, R), ends=(0, 1)),
    Cell(("codex",), "gone", "marked", (OK, R, R), ends=(0,)),
    Cell(BY_HAND, "gone, with a marked group", "none", (OK, OK, R), ends=(0, 1)),
    Cell(("codex",), "gone, with a marked group", "none", (OK, R, R), ends=(0,)),
    # What is the job's is ended, and then what cannot be decided is refused.
    *(Cell(BY_HAND, state, "marked", (R, R, R), ends=(0, 1)) for state in (
        "no start time", "gone, with a group", "gone, with an unreadable group")),
    *(Cell(("codex",), state, "marked", (R, R, R), ends=(0,)) for state in (
        "gone, with a group", "gone, with an unreadable group")),
    Cell(("codex",), "no start time", "marked", (R, R, R), ends=(0,)),
    # The recorded other processes.
    Cell(("codex",), "gone", "named", (OK, R, R), ends=(0,)),
    Cell(("codex", "claude"), "gone", "named without a start time", (R, R, OK)),
    Cell(("codex", "claude"), "another boot", "named", (OK, OK, OK)),
    Cell(("codex", "claude"), "another pid namespace", "named", (R, R, OK)),
    # A Claude worker's processes end by themselves or by hand, never by `resume`.
    *(Cell(("claude",), state, "marked", (R, R, R), by_hand=True) for state in (
        "gone", "gone, with a group", "gone, with an unreadable group")),
    Cell(("claude",), "gone, with a marked group", "none", (R, R, R), by_hand=True),
    Cell(("claude",), "gone", "named", (R, R, R), by_hand=True),
    *(Cell(("claude",), state, "none", (R, R, R), by_hand=True) for state in LED if "zombie" in state),
    Cell(("claude",), "no start time", "marked", (R, R, R), by_hand=True),
    # The stdin anchor.
    Cell(("claude",), "gone", "none", (OK, OK, OK), anchor="runs"),
    *(Cell(("claude",), state, "none", (OK, OK, OK), anchor="runs") for state in (
        "its number is used again, with a group", "another boot, with a group", "gone, with a zombie in its group")),
    *(Cell(("claude",), state, "none", (R, R, OK), anchor="runs") for state in (
        "gone, with a group", "gone, with an unreadable group")),
    Cell(("claude",), "another boot and the same start time", "none", (OK, OK, OK), anchor="its number is used again"),
    *(Cell(("claude",), "gone", "none", (R, R, OK), anchor=anchor) for anchor in (
        "no start time", "no number", "a string")),
    Cell(("claude",), "a foreign /proc", "none", (R, R, OK), anchor="runs"),
    Cell(("claude",), "another pid namespace", "none", (R, R, OK), anchor="its number is used again"),
    # The Controller was lost before it recorded the worker.
    *(Cell(("claude",), "none", "none", (OK, OK, OK), anchor=anchor) for anchor in (
        "none", "gone", "its number is used again")),
    *(Cell(("claude",), "none", "none", (R, R, OK), anchor=anchor) for anchor in (
        "no start time", "no number", "a string")),
    # A worker that surely is the job's, and that cannot be followed.
    *(Cell(("claude",), "runs", "none", (R, R, R), anchor=anchor, by_hand=True) for anchor in (
        "none", "gone", "its number is used again", "no start time", "no number", "a string")),
    *(Cell(("claude",), state, "none", (R, R, R), by_hand=True) for state in (
        "runs and no pgid", "runs, with another pgid in the record")),
]
#: The child of a group: it makes its ``environ`` unreadable, or not, and says that it is ready.
MEMBER = """
import ctypes, sys, time
if sys.argv[1] == "unreadable":
    ctypes.CDLL(None).prctl(4, 0)  # PR_SET_DUMPABLE
print("ready", flush=True)
time.sleep(float(sys.argv[2]))
"""


#: A leader and a member of its group, both children of a tracer, which holds the member back at its exit.
SLOW_GROUP = """
import ctypes, os, sys, time
libc = ctypes.CDLL(None, use_errno=True)
libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
leader = os.fork()
if not leader:
    os.setpgid(0, 0)
    time.sleep(float(sys.argv[1]))
    os._exit(0)
os.setpgid(leader, leader)
member = os.fork()
if not member:
    time.sleep(float(sys.argv[1]))
    os._exit(0)
os.setpgid(member, leader)
if libc.ptrace(0x4206, member, None, 0x40):  # PTRACE_SEIZE, PTRACE_O_TRACEEXIT
    sys.exit(f"ptrace: {os.strerror(ctypes.get_errno())}")
print(leader, member, flush=True)
os.waitpid(leader, 0)
os.waitpid(member, 0)
time.sleep(0.4)
libc.ptrace(7, member, None, None)  # PTRACE_CONT
os.waitpid(member, 0)
"""


class TableTest(OrphanFixture):
    spawn = False

    def setUp(self) -> None:
        super().setUp()
        self.record = self.orphan()
        self.tag = self.record["job_id"]
        self.started: list[subprocess.Popen] = []
        self.members: list[int] = []
        limit = signal.signal(signal.SIGALRM, self.out_of_time)
        self.addCleanup(signal.signal, signal.SIGALRM, limit)
        self.addCleanup(self.end_all)
        self.enterContext(mock.patch.object(worker, "DRAIN_DETACH_SECONDS", 0.3))

    def out_of_time(self, *_args) -> None:
        raise AssertionError(f"a command did not end within {COMMAND_SECONDS} s")

    # -- processes ---------------------------------------------------------

    def start(self, *, marked: bool, script: str = "exec sleep {0}") -> subprocess.Popen:
        env = {name: value for name, value in os.environ.items() if name != worker.OWNERSHIP_VAR}
        if marked:
            env[worker.OWNERSHIP_VAR] = self.tag
        proc = subprocess.Popen(["sh", "-c", script.format(process_fixtures.LEFTOVER_LIFETIME_SECONDS)],
                                start_new_session=True, env=env, stdout=subprocess.DEVNULL,
                                # a runner that ignores SIGTERM would hand that on
                                preexec_fn=lambda: signal.signal(signal.SIGTERM, signal.SIG_DFL))

        self.started.append(proc)
        return proc

    def start_group(self, state: str) -> tuple[int, int]:
        """A process group as ``state`` names it, its leader ended when the state says ``gone``: ``(pgid, member)``.
        An unreadable member carries the mark, which nobody can read."""
        kind = "unreadable" if "unreadable" in state else "readable"
        is_marked = "marked" in state or kind == "unreadable"
        mark = f"{worker.OWNERSHIP_VAR}={self.tag} " if is_marked else ""
        child = f'{mark}"$0" -c "$1" {kind} {process_fixtures.LEFTOVER_LIFETIME_SECONDS} & echo $!'
        script = child if state.startswith("gone") else f"{child}; exec sleep {process_fixtures.LEFTOVER_LIFETIME_SECONDS}"
        env = {name: value for name, value in os.environ.items() if name != worker.OWNERSHIP_VAR}
        leader = subprocess.Popen(["sh", "-c", script, sys.executable, MEMBER], start_new_session=True, env=env,
                                  stdout=subprocess.PIPE, text=True,
                                  preexec_fn=lambda: signal.signal(signal.SIGTERM, signal.SIG_DFL))
        with leader.stdout as said:
            member = int(next(line for line in (said.readline(), said.readline()) if line != "ready\n"))
            self.members.append(member)
            self.started.append(leader)
            if state.startswith("gone"):
                leader.wait(timeout=10)
            self.assertTrue(process_fixtures.wait_until(lambda: self.is_readable(member) == (kind == "readable")))
        return leader.pid, member

    def is_readable(self, pid: int) -> bool:
        return os.access(f"/proc/{pid}/environ", os.R_OK) and bool(Path(f"/proc/{pid}/environ").read_bytes())

    def end_all(self) -> None:
        while self.members:
            process_fixtures.end_pid(self.members.pop())
        while self.started:
            proc = self.started.pop()
            process_fixtures.kill_group(proc.pid)
            proc.wait(timeout=10)

    def is_running(self, pid: int) -> bool:
        stat = process_fixtures.read_stat(pid)
        return stat is not None and stat[0] not in ("Z", "X", "x")

    def block(self, number: int, /, **changes) -> dict:
        return {**worker.capture_worker_process(number).to_dict(), **changes}

    def recorded_block(self, state: str, *, is_anchor: bool = False):
        """The block of a recorded process in ``state``; what runs goes to ``self.own`` or ``self.foreign``."""
        if state == "none":
            return None
        if state == "a string":
            return "damaged"
        here = self.block(os.getpid())
        if state == "gone":
            return {**here, "pid": FREE, "pgid": FREE, "start_ticks": 1}
        if state == "its number is free and no start time":
            return {**here, "pid": FREE, "pgid": FREE, "start_ticks": None}
        if state == "gone, with a zombie in its group":
            leader = subprocess.Popen(["sleep", str(process_fixtures.LEFTOVER_LIFETIME_SECONDS)], process_group=0)
            self.started.append(leader)
            zombie = subprocess.Popen(["true"], process_group=leader.pid)
            self.started.append(zombie)
            self.assertTrue(process_fixtures.wait_until(
                lambda: (process_fixtures.read_stat(zombie.pid) or "?")[0] == "Z"))
            block = self.block(leader.pid)
            leader.kill()
            leader.wait(timeout=10)
            return block
        if "group" in state:
            pgid, member = self.start_group(state)
            (self.own if "marked" in state else self.foreign).append(member)
            block = {**here, "pid": pgid, "pgid": pgid, "start_ticks": 1}
            if not state.startswith("gone"):
                self.foreign.append(pgid)
            if "boot" in state:
                block.update(OTHER_BOOT)
            block.update({"start_ticks": None} if "no start time" in state else {})
            block.update({"pgid": None} if "no pgid" in state else {})
            block.update({"boot_id": None} if "no boot id" in state else {})
            return block
        if state.startswith("runs") or state == "a foreign /proc":
            proc = self.start(marked=False)
            (self.anchors if is_anchor else self.own if state != "a foreign /proc" else self.foreign).append(proc.pid)
            return self.block(proc.pid, **self.other_number(state))
        if state.startswith("a zombie"):
            proc = self.start(marked=False, script="sleep {0} & exec sleep 0.2")
            block = self.block(proc.pid)
            assert process_fixtures.wait_until(lambda: (process_fixtures.read_stat(proc.pid) or "Z")[0] == "Z")
            members = [int(name) for name in os.listdir("/proc") if name.isdigit() and int(name) != proc.pid
                       and (process_fixtures.read_stat(int(name)) or (None, None))[1] == proc.pid]
            self.assertEqual(len(members), 1)
            self.own += members
            self.leaders.append(proc.pid)
            return {**block, **self.other_number(state)}
        foreign = self.start(marked=False)
        self.foreign.append(foreign.pid)
        changes = {
            "no start time": {"start_ticks": None},
            "its number is used again": {"start_ticks": 1},
            "its number is used again and no pgid": {"start_ticks": 1, "pgid": None},
            "another boot": {**OTHER_BOOT, "start_ticks": 1},
            "another boot and the same start time": OTHER_BOOT,
            "another pid namespace": {"pid_namespace": "pid:[4026539999]"},
            "another host": {**OTHER_BOOT, "hostname": "elsewhere"},
            "no boot id and the same start time": {"boot_id": None},
            "no number": {"pid": "x"},
        }[state]
        return self.block(foreign.pid, **changes)

    def other_number(self, state: str) -> dict:
        """What the record says of the group of a leader that is there."""
        if "another pgid" in state:
            other = self.start(marked=False)
            self.foreign.append(other.pid)
            return {"pgid": other.pid}
        return {"pgid": None} if "no pgid" in state else {}

    def write(self, kind: str, cell: Cell) -> None:
        self.end_all()
        self.own, self.foreign, self.anchors, self.leaders = [], [], [], []
        record = {**self.record, "worker_process": self.recorded_block(cell.worker)}
        named = []
        if cell.others != "none":
            other = self.start(marked=cell.others == "marked")
            if "boot" in cell.worker or "namespace" in cell.worker or "without a start" in cell.others:
                self.foreign.append(other.pid)
            else:
                self.own.append(other.pid)
            block = self.block(other.pid)
            named = [{"pid": other.pid, "start_ticks": block["start_ticks"], "source": "adopted", "cmdline": "sleep"}]
            if cell.others == "marked":
                named = []
            elif cell.others == "named without a start time":
                named[0]["start_ticks"] = None
        if kind in ("review", "tester"):
            for key in ("codex_worker", "worker_state", "worker_streams"):
                record.pop(key, None)
            record.update(schema_version=job.REVIEW_SCHEMA_VERSION, worker_route={"harness": "codex"})
            if kind == "review":
                record.update(kind=job.REVIEW_KIND, review={"stage": "plan", "harness": "codex"})
            else:
                record.update(kind=job.FUNCTIONAL_KIND, functional={"launched": True, "harness": "codex"})
        else:
            record["ownership_tag"] = self.tag
            record["worker_state"] = {**(record.get("worker_state") or {}), "state": "RUNNING",
                                      "owned_processes": named}
        if kind == "claude":
            record.pop("codex_worker", None)
            record["worker_anchor"] = self.recorded_block(cell.anchor, is_anchor=True)
            streams = {name: self.runtime / "jobs" / self.tag / name for name in ("stdout", "stderr")}
            for path in streams.values():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")
            record["worker_streams"] = {f"{name}_path": str(path) for name, path in streams.items()}
        self.replace(record)

    # -- commands ----------------------------------------------------------

    def command(self, number: int) -> tuple[str, str]:
        """The command's result and the text of its refusal."""
        try:
            if number == 0:
                (record,) = self.resume()
                if "resume_marked" in record:
                    return R, record["resume_marked"]["reason"]
            else:
                job.abandon(self.managed, identity=self.identity, runtime=self.runtime, job_id=self.tag,
                            acknowledge_unverifiable_worker=number == 2)
        except (LifecycleWorkerActiveError, LifecycleWorkerUnverifiableError, OwnedWorkDetachedError) as exc:
            return R, exc.message
        return OK, ""

    @property
    def identity(self):
        from tests.test_job import FAKE_IDENTITY
        return FAKE_IDENTITY

    def check(self, kind: str, cell: Cell) -> None:
        is_foreign_proc = "a foreign /proc" in (cell.worker, cell.anchor)
        for number, expected in enumerate(cell.results):
            self.write(kind, cell)
            began = worker.time.monotonic()
            with mock.patch.object(worker, "_proc_numbers_own_namespace", lambda root: not is_foreign_proc):
                signal.alarm(COMMAND_SECONDS)
                try:
                    result, text = self.command(number)
                finally:
                    signal.alarm(0)
            name = f"command {number}: {text}"
            self.assertEqual(result, expected, name)
            self.assertLess(worker.time.monotonic() - began, 5, name)
            self.assertEqual([pid for pid in self.foreign if not self.is_running(pid)], [], name)
            if result == R:
                self.assertTrue(all(self.is_running(pid) for pid in self.anchors), name)
            is_ended = [not self.is_running(pid) for pid in self.own]
            self.assertEqual(is_ended, [number in cell.ends] * len(self.own), name)
            closed = self.only_record()["status"] in job.TERMINAL_STATUSES
            self.assertEqual(closed, result == OK)
            if kind in BY_HAND and number == 2 and cell.results == (R, R, OK):
                self.assertIn("its processes are gone or that what still runs is not the job's", str(self.only_record()))
            named = [line.split()[1:] for line in text.split("`") if line.startswith("kill ")]
            numbers = {word for words in named for word in words if word not in ("-TERM", "--")}
            self.assertLessEqual(numbers, {str(pid) for pid in self.own} | {f"-{pid}" for pid in self.own + self.leaders},
                                 name)
            if self.foreign and "They get no signal" in text:
                self.assertIn(f"process(es) {', '.join(map(str, sorted(self.members)))} ",
                              text.partition("They get no signal")[0], name)
            if result == R and OK in cell.results:
                command = "--acknowledge-unverifiable-worker" if cell.results[2] == OK else "resume "
                self.assertIn(command, text)
            if result == R and kind == "claude" and cell.anchor in ("no start time", "no number", "a string"):
                self.assertIn("ends itself within 60 s" if cell.worker != "runs" else "in which the anchor ends itself", text)
            if kind == "claude" and cell.worker.startswith("a zombie") and number:
                self.assertIn(f"running process(es) {self.own[0]} are in its process group", text)
                self.assertIn("itself waits for them, for at most the drain bound", text)
                self.assertNotIn("good work", text)
            if result == R and cell.by_hand and number:
                (by_hand,) = [line for line in text.split("`") if line.startswith("kill ")]
                self.assertEqual(subprocess.run(["bash", "-c", by_hand], check=False).returncode, 0)
                self.assertTrue(process_fixtures.wait_until(lambda: not any(self.is_running(pid) for pid in self.own)))
                self.assert_can_be_closed()
            elif result == R and number == 2 and 0 in cell.ends:
                self.assert_can_be_closed()
            elif result == R and self.foreign and cell.others == "none" and cell.worker.startswith("gone, with"):
                self.assertIn(f"running process(es) {self.members[0]} have the number of its process group", text)
                self.end_all()
                self.assertEqual(self.command(0)[0], OK)

    def assert_can_be_closed(self) -> None:
        """``resume`` closes the record, or the flag does after it."""
        if self.command(0)[0] != OK:
            self.assertEqual(self.command(2)[0], OK)

    def run_kind(self, kind: str) -> None:
        for cell in CELLS:
            if kind in cell.kinds:
                with self.subTest(worker=cell.worker, others=cell.others, anchor=cell.anchor):
                    self.check(kind, cell)

    def test_review(self) -> None:
        self.run_kind("review")

    def test_tester(self) -> None:
        self.run_kind("tester")

    def test_codex_worker(self) -> None:
        self.run_kind("codex")

    def test_claude_worker(self) -> None:
        self.run_kind("claude")

    def test_no_step_starts_a_second_worker_beside_a_member_of_the_first_ones_group(self) -> None:
        self.write("codex", Cell(("codex",), "gone, with an unreadable group", "none", (R, R, OK)))
        result, text = self.command(0)
        self.assertEqual(result, R, text)
        with self.assertRaises(PendingJobReconciliationError):
            self.run_step()
        self.only_record()
        self.assertTrue(self.is_running(self.members[0]))

    def test_a_number_that_got_a_signal_is_forgotten_with_its_process(self) -> None:
        group = self.start(marked=False)
        ticks = self.block(group.pid)["start_ticks"]
        signalled = worker.SignalledProcesses()
        signalled.group = group.pid
        signalled.entries = {(group.pid, ticks)}
        self.assertEqual(signalled.running(), [group.pid])
        # Another process has the number of a remembered one now.
        signalled.group, signalled.entries = None, {(group.pid, ticks - 1)}
        self.assertEqual((signalled.running(), signalled.entries), ([], set()))
        # A group that was seen empty is over: what has its number later is another one.
        signalled.group = group.pid
        with mock.patch.object(worker, "_proc_form", return_value=worker.ProcessAnswer(worker.NOT_LIVE,
                                                                                         "no_running_member")):
            self.assertEqual(signalled.running(), [])
        self.assertEqual((signalled.group, signalled.running()), (None, []))
        # Without an answer nothing is taken for gone.
        signalled.group = group.pid
        with mock.patch.object(worker, "_proc_form", return_value=None):
            self.assertEqual(signalled.running(), [])
        self.assertEqual(signalled.group, group.pid)

    def start_slow_group(self, *, marked: bool) -> tuple[int, int]:
        """A group whose member needs 0.4 s to go away after its SIGKILL, when the leader is long gone."""
        env = {**os.environ, worker.OWNERSHIP_VAR: self.tag if marked else "another"}
        tracer = subprocess.Popen([sys.executable, "-c", SLOW_GROUP, str(process_fixtures.LEFTOVER_LIFETIME_SECONDS)],
                                  start_new_session=True, env=env, stdout=subprocess.PIPE, text=True)
        self.started.append(tracer)
        with tracer.stdout as said:
            pgid, member = map(int, said.readline().split())
        self.members += [member, pgid]
        return pgid, member

    def test_what_got_a_signal_is_the_jobs_until_it_has_gone(self) -> None:
        for kind in ENDED:
            with self.subTest(kind=kind):
                self.write(kind, Cell((kind,), "none", "none", (OK, OK, OK)))
                pgid, member = self.start_slow_group(marked=False)
                self.replace({**self.only_record(), "worker_process": self.block(pgid)})
                self.assertEqual(self.command(0), (OK, ""))
                self.assertFalse(self.is_running(member))

    def test_a_marked_process_that_exits_is_the_jobs_although_its_mark_is_gone(self) -> None:
        carries, signalled = worker._carries_tag, set()

        def kill(pid: int, sig: int, end=os.kill) -> None:
            if sig == signal.SIGKILL and pid not in signalled:
                signalled.add(pid)
                threading.Timer(0.4, end, (pid, sig)).start()

        for kind in ENDED:
            with self.subTest(kind=kind):
                self.write(kind, Cell((kind,), "gone, with a marked group", "none", (OK, OK, OK)))
                with mock.patch.object(job.os, "kill", kill), mock.patch.object(
                        worker, "_carries_tag", lambda root, pid, tag: pid not in signalled and carries(root, pid, tag)):
                    self.assertEqual(self.command(0), (OK, ""))
                self.assertFalse(self.is_running(self.own[0]))

    def test_without_the_folder_the_plain_abandon_is_named(self) -> None:
        for kind in BY_HAND:
            with self.subTest(kind=kind):
                self.write(kind, Cell((kind,), "runs", "none", (R, R, R)))
                root = self.managed.root
                root.rename(root.with_name("moved"))
                try:
                    result, text = self.command(2)
                    self.assertEqual(result, R)
                    self.assertIn(f"`workflow-controller resume --abandon {self.tag} {root}` ends them", text)
                    self.assertEqual(self.command(1)[0], OK)
                finally:
                    root.with_name("moved").rename(root)

    def test_a_process_that_no_signal_ends_is_refused_with_what_a_person_can_do(self) -> None:
        states = [("gone", "marked"), ("runs", "none")]
        for kind, state, others in [(kind, *state) for kind in ENDED for state in states]:
            with self.subTest(kind=kind, worker=state):
                self.write(kind, Cell((kind,), state, others, (R, R, R)))
                with mock.patch.object(job, "_REVIEW_KILL_SETTLE_SECONDS", 0.2), \
                        mock.patch.object(job.os, "killpg", side_effect=PermissionError), \
                        mock.patch.object(job.os, "kill", side_effect=PermissionError):
                    result, text = self.command(0)
                self.assertEqual(result, R)
                self.assertIn(f"could not be ended (pids {self.own[0]}); nothing was reconciled. End them by hand with "
                              f"the account that may, wait until they have ended, or restart the computer; then run "
                              f"`workflow-controller resume {self.managed.root}`", text)
                self.assertEqual(self.command(2)[0], R)
                os.kill(self.own[0], signal.SIGKILL)
                self.assertEqual(self.command(0)[0], OK)


if __name__ == "__main__":
    unittest.main()
