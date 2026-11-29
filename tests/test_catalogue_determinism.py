"""The whole-catalogue determinism check, in two legs (``workflow-controller-ci-time`` D2, CI2h).

Two complete runs of every registered scenario against one HEAD agree on every normalised summary, and every record
passes the Workflow's real ingestion. The catalogue is split into ``LEGS`` disjoint parts (``partition``), and each
leg class runs both passes of its own part at the same time, each in a clone of its own
(``workflow-controller-determinism-parallel`` D1), and compares them. The comparison is per scenario, so the parts
together check exactly what one whole-catalogue comparison checked, and the two legs run on two runners
(``tools/ci_workflows.py``'s ``MAIN_CHECK_LEGS``). The module sits apart so that CI can place it by module: it runs
after the merge and gates the release, not on every pull request (``tools/test_shards.py``'s ``CI_PLACEMENT``). A pull
request keeps the three-flow subset in ``tests/test_run_scenarios.py``. A local ``unittest discover`` still runs this
module, and so every leg.

Every class of this module has a hand-kept entry in ``tools/test_timings.json`` (the weekly refresh never replaces
them: it collects only pull-request runs), so the planner separates the two legs by weight. A class added here needs
its entry in the same change.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Mapping, Sequence
from unittest import mock

from tests import process_fixtures as pf
from tests import test_run_scenarios as base
from tests.scenarios import kit

#: How many legs the check runs in; equals ``ci_workflows.MAIN_CHECK_LEGS["determinism"]`` (a test proves it).
LEGS = 2

def _load_test_shards():
    """``tools/test_shards.py``, loaded once under its own name whichever test loaded it first."""
    name = "test_shards"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, base.REPO_ROOT / "tools" / "test_shards.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


_SHARDS = _load_test_shards()


def partition(names: Sequence[str], seconds: Mapping[str, float], parts: int) -> list[list[str]]:
    """``names`` in ``parts`` disjoint lists, a pure function of the names and their seconds: largest first (ties by
    name), each to the part with the smallest total so far (ties to the lower part number). A name without seconds
    counts as the mean of the timed ones (1 s when none is). Each part is returned sorted by name."""
    timed = [seconds[n] for n in names if n in seconds]
    mean = sum(timed) / len(timed) if timed else 1.0
    weight = {n: seconds.get(n, mean) for n in names}
    totals, result = [0.0] * parts, [[] for _ in range(parts)]
    for name in sorted(set(names), key=lambda n: (-weight[n], n)):
        index = min(range(parts), key=lambda i: (totals[i], i))
        totals[index] += weight[name]
        result[index].append(name)
    return [sorted(part) for part in result]


def committed_seconds(names: Sequence[str]) -> dict[str, float]:
    """The committed CI-profile seconds of each scenario's generated atom in ``tools/test_timings.json``, by flow id."""
    from tests import test_scenarios
    profile = _SHARDS.load_timings(base.REPO_ROOT / _SHARDS.CI_TIMINGS)
    found = {}
    for name in names:
        entry = profile.atoms.get(f"tests.test_scenarios.{test_scenarios.class_name(name)}")
        if entry is not None:
            found[name] = float(entry["seconds"])
    return found


def part_of(names: Sequence[str], leg: int) -> list[str]:
    """The scenarios leg ``leg`` of ``LEGS`` checks."""
    return partition(names, committed_seconds(names), LEGS)[leg]


def _isolation_decision() -> None:
    # The base class skips whenever the sandbox is unavailable, and a run that only skips exits 0. Under CI an
    # unavailable sandbox must fail the run instead (as the scenario atoms do), locally it still skips.
    decision, reason = kit.isolation_gate(kit.probe_isolation(), os.environ)
    if decision == "skip":
        raise unittest.SkipTest(reason)
    if decision == "fail":
        raise AssertionError(reason)


class _LegCase(base.CloneCase):
    """One leg: both passes of one part of the catalogue agree on every summary. Holds no test of its own."""

    LEG = 0

    @classmethod
    def setUpClass(cls) -> None:
        _isolation_decision()
        super().setUpClass()
        # Pass B runs in a second clone with the same HEAD, so the two runs never contend for one checkout's index.
        # Neither clone's path contains the other's, because the bounded runner's backstop sweep tags by path.
        cls.second = cls.base / "pass-b"
        base._git(cls.base, "clone", "-q", "--no-hardlinks", str(cls.clone), str(cls.second))

    def complete_run(self, clone: Path, names: Sequence[str]) -> dict:
        folder = Path(tempfile.mkdtemp(prefix="run-scenarios-cat-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        done = self.runner("run", *names, output=folder, module=False, clone=clone, timeout=base.PASS_DEADLINE)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return self.records(folder)

    def check_leg(self) -> None:
        listed = self.runner("list")
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        names = part_of(listed.stdout.split(), self.LEG)
        self.assertTrue(names, f"leg {self.LEG} has no scenario to check")
        base._git(self.second, "reset", "-q", "--hard", self.head)
        records, other = base.run_concurrently([lambda: self.complete_run(self.clone, names),
                                                lambda: self.complete_run(self.second, names)])
        self.check_passes(names, records, other)

    def check_passes(self, names: Sequence[str], records: dict, other: dict) -> None:
        """The two passes' records: both ingested, both the leg's part, equal on every summary."""
        # D4: every record of every flow of the part passes the Workflow's real ingestion in both passes (the head is
        # not part of the summary, so comparing summaries alone would let invalid pass-B metadata through), not only
        # the selftest records IngestionTest feeds it.
        self.assert_ingested(records)
        self.assert_ingested(other)
        self.assertEqual(sorted(records), sorted(names), "the records of pass A are not the leg's part")
        self.assertEqual(sorted(other), sorted(names), "the records of pass B are not the leg's part")
        first = {k: v["summary"] for k, v in records.items()}
        second = {k: v["summary"] for k, v in other.items()}
        self.assertEqual(first, second)


class CatalogueDeterminismLeg0Test(_LegCase):
    """D9, first part of the catalogue: two complete runs against one HEAD agree on every summary."""

    LEG = 0

    def test_two_complete_runs_of_the_part_agree_on_every_normalised_summary(self) -> None:
        self.check_leg()


class CatalogueDeterminismLeg1Test(_LegCase):
    """D9, second part of the catalogue: two complete runs against one HEAD agree on every summary."""

    LEG = 1

    def test_two_complete_runs_of_the_part_agree_on_every_normalised_summary(self) -> None:
        self.check_leg()


class _PassCheck(_LegCase):
    """``check_passes`` run on given records, for ``PassCheckTest``. Holds no test of its own."""

    def run_check(self) -> None:
        self.check_passes(self.names, self.first, self.second_records)


class PassCheckTest(base.CloneCase):
    """D4: the checks of the two passes' records apply to both passes."""

    def outcome(self, first: dict, second: dict) -> unittest.TestResult:
        probe = _PassCheck("run_check")
        probe.clone, probe.head, probe.base = self.clone, self.head, self.base
        probe.names, probe.first, probe.second_records = sorted(first), first, second
        return probe.run(unittest.TestResult())

    def test_ingestion_invalid_metadata_in_pass_b_fails_though_the_summaries_agree(self) -> None:
        self.assertEqual(self.runner("run", "selftest-basic").returncode, 0)
        records = self.records()
        self.assertTrue(self.outcome(records, dict(records)).wasSuccessful())
        bad = {k: {**v, "head": "0" * 40} for k, v in records.items()}
        self.assertEqual({k: v["summary"] for k, v in bad.items()}, {k: v["summary"] for k, v in records.items()})
        result = self.outcome(records, bad)
        self.assertFalse(result.wasSuccessful())
        self.assertTrue(result.failures or result.errors)


class PartitionTest(unittest.TestCase):
    """D2/D4: the partition is pure, disjoint, complete and balanced."""

    SECONDS = {"a": 160.0, "b": 150.0, "c": 170.0, "d": 160.0, "e": 5.0, "f": 4.0, "g": 3.0}
    NAMES = list(SECONDS)

    def test_the_parts_are_disjoint_and_their_union_is_the_input(self) -> None:
        for parts in (1, 2, 3):
            result = partition(self.NAMES, self.SECONDS, parts)
            flat = [n for part in result for n in part]
            self.assertEqual(sorted(flat), sorted(self.NAMES))
            self.assertEqual(len(flat), len(set(flat)))
            self.assertEqual(len(result), parts)

    def test_the_result_does_not_depend_on_the_input_order(self) -> None:
        expected = partition(self.NAMES, self.SECONDS, 2)
        self.assertEqual(partition(list(reversed(self.NAMES)), self.SECONDS, 2), expected)
        self.assertEqual(partition(sorted(self.NAMES), self.SECONDS, 2), expected)

    def test_the_totals_differ_by_less_than_the_largest_scenario(self) -> None:
        totals = [sum(self.SECONDS[n] for n in part) for part in partition(self.NAMES, self.SECONDS, 2)]
        self.assertLess(abs(totals[0] - totals[1]), max(self.SECONDS.values()))

    def test_a_new_or_untimed_name_is_placed(self) -> None:
        names = self.NAMES + ["new"]
        result = partition(names, self.SECONDS, 2)
        self.assertEqual(sorted(n for part in result for n in part), sorted(names))
        self.assertEqual(partition(["x", "y"], {}, 2), [["x"], ["y"]])  # no timing at all: 1 s each, ties by name

    def test_ties_go_by_name_and_to_the_lower_part(self) -> None:
        self.assertEqual(partition(["b", "a", "c"], {"a": 1, "b": 1, "c": 1}, 2), [["a", "c"], ["b"]])


class CatalogueCoverageTest(unittest.TestCase):
    """D4: the legs together check the registered catalogue."""

    @classmethod
    def setUpClass(cls) -> None:
        _isolation_decision()

    def test_the_legs_together_cover_the_registered_scenarios(self) -> None:
        # The listing ``run_scenarios.py list`` prints (the default module, no selftest), discovered in the sandbox by
        # the scenario kit itself, so this test starts no process of its own.
        names = [s.flow_id for s in kit.list_scenarios("", include_selftest=False)]
        parts = [part_of(names, leg) for leg in range(LEGS)]
        flat = [n for part in parts for n in part]
        self.assertEqual(sorted(flat), sorted(names))
        self.assertEqual(len(flat), len(set(flat)))
        self.assertGreaterEqual(len(flat), 15)
        self.assertFalse([n for n in flat if n.startswith("selftest")])
        self.assertTrue(all(parts))


class RunConcurrentlyTest(unittest.TestCase):
    """D4: the passes really overlap, results keep job order, and a failure is raised only after every job finished."""

    def test_two_jobs_overlap_in_time(self) -> None:
        barrier = threading.Barrier(2, timeout=10)

        def job(value):
            barrier.wait()  # both must be running at once to pass
            return value

        self.assertEqual(base.run_concurrently([lambda: job("a"), lambda: job("b")]), ["a", "b"])

    def test_results_come_back_in_job_order(self) -> None:
        slow_first = [lambda: (time.sleep(0.3), "first")[1], lambda: "second"]
        self.assertEqual(base.run_concurrently(slow_first), ["first", "second"])

    def test_a_failure_of_either_or_both_jobs_is_raised_after_both_finished(self) -> None:
        for fails in ((True, False), (False, True), (True, True)):
            finished = []

            def job(index, fail=fails):
                time.sleep(0.2 if index else 0)
                finished.append(index)
                if fail[index]:
                    raise RuntimeError(f"job {index}")
                return index

            with self.subTest(fails=fails):
                with self.assertRaises(RuntimeError) as caught:
                    base.run_concurrently([lambda: job(0), lambda: job(1)])
                self.assertEqual(str(caught.exception), f"job {fails.index(True)}")
                self.assertEqual(sorted(finished), [0, 1])  # nothing was still running when it was raised


STALLED = r"""
import os, shutil, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tests.scenarios import kit

sleep, timeout = shutil.which("sleep"), shutil.which("timeout")
scratch = Path(tempfile.mkdtemp(prefix="scn-stalled-"))  # under the pass-owned TMPDIR, like kit.run_scenario's
env = kit.build_env(scratch)
same = subprocess.Popen([sleep, "600"], env=env)
other = subprocess.Popen([timeout, "-s", "KILL", "900", sleep, "601"], env=env, start_new_session=True)
Path(sys.argv[2]).write_text(f"{same.pid} {other.pid} {scratch}")
subprocess.Popen([sleep, "602"], env=env).wait()
"""


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:  # a zombie that an outside parent has yet to reap is dead too
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True


class RunBoundedTest(unittest.TestCase):
    """D2/D4: a stalled pass fails within its bound and leaves no descendant behind, in any session."""

    DEADLINE, GRACE = 3, 2
    BOUND = DEADLINE + GRACE + base.SWEEP_BOUND

    def stalled(self, reaper: str = base.REAPER_SOURCE):
        folder = Path(tempfile.mkdtemp(prefix="bounded-test-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        record = folder / "pids"
        argv = [sys.executable, "-c", STALLED, str(base.REPO_ROOT), str(record)]
        return argv, record

    def new_zombies(self, before: "set[int]") -> "set[int]":
        """Zombie children of the test process now that were not there before the call (a set comparison: a zombie an
        earlier test left is not this call's, and an older one reaped during the call must not hide a new one)."""
        return pf.zombie_children() - before

    def assert_nothing_left(self, record: Path) -> None:
        same, other, scratch = record.read_text().split(" ", 2)
        self.assertTrue(_gone(int(same)), "the descendant in the child's group survived")
        self.assertTrue(_gone(int(other)), "the descendant in a session of its own survived")
        self.assertEqual(kit.tagged_pids(scratch), [], "a process carrying the scenario scratch path survived")

    def test_a_stalled_child_and_both_descendants_are_gone_when_it_fails(self) -> None:
        argv, record = self.stalled()
        before = pf.zombie_children()
        started = time.monotonic()
        with self.assertRaises(base.PassFailure) as caught:
            base.run_bounded(argv, cwd=base.REPO_ROOT, env=dict(os.environ), deadline=self.DEADLINE,
                             grace=self.GRACE, name="stalled")
        self.assertLess(time.monotonic() - started, self.BOUND)
        self.assertIn("stalled did not finish within its 3-second deadline", str(caught.exception))
        self.assert_nothing_left(record)
        self.assertEqual(self.new_zombies(before), set(), "a descendant of the stalled pass was left a zombie")

    def test_an_unresponsive_reaper_is_swept_by_the_pass_root_alone(self) -> None:
        patched = base.REAPER_SOURCE.replace("signal.signal(signal.SIGTERM, on_term)",
                                             "signal.signal(signal.SIGTERM, signal.SIG_IGN)")
        self.assertNotEqual(patched, base.REAPER_SOURCE)
        argv, record = self.stalled()
        before = pf.zombie_children()
        started = time.monotonic()
        with self.assertRaises(base.PassFailure) as caught:
            # no clone or output tag: only the pass-owned temporary root can find the other-session descendant
            base.run_bounded(argv, cwd=base.REPO_ROOT, env=dict(os.environ), deadline=self.DEADLINE,
                             grace=self.GRACE, name="stalled", reaper=patched)
        self.assertLess(time.monotonic() - started, self.BOUND)
        self.assert_nothing_left(record)
        self.assertEqual(self.new_zombies(before), set(), "a descendant of the dead reaper was left a zombie")
        # 137 when the descendants are killed first: the reaper's wait on the real command returns -9 and it ends itself
        # with 128 + 9 before ``proc.kill()`` runs; -9 when the reaper is killed first. Any non-zero value passes; a 0
        # means a sweep reaped the reaper behind ``Popen``'s back (``Popen`` then gets ECHILD and records 0).
        self.assertIn(caught.exception.reaper_returncode, {137, -9})

    def test_a_child_that_exits_leaves_nothing_behind(self) -> None:
        argv, record = self.stalled()
        argv[2] = STALLED.replace("subprocess.Popen([sleep, \"602\"], env=env).wait()", "")
        before = pf.zombie_children()
        done = base.run_bounded(argv, cwd=base.REPO_ROOT, env=dict(os.environ), deadline=self.DEADLINE,
                                grace=self.GRACE)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_nothing_left(record)
        self.assertEqual(self.new_zombies(before), set(), "a descendant of the clean pass was left a zombie")

    def test_the_subreaper_scope_is_counted_and_restores_the_previous_value(self) -> None:
        previous = base._subreaper_value()
        entered, release = threading.Event(), threading.Event()
        seen = []

        def other() -> None:
            with base.child_subreaper():
                entered.set()
                release.wait(10)

        thread = threading.Thread(target=other)
        thread.start()
        try:
            self.assertTrue(entered.wait(10))
            with base.child_subreaper():
                seen.append(base._subreaper_value())
            seen.append(base._subreaper_value())  # the first scope is still open
        finally:
            release.set()
            thread.join()
        self.assertEqual(seen, [1, 1])
        self.assertEqual(base._subreaper_value(), previous)

    def test_a_stalled_pass_beside_a_terminating_one_fails_the_helper_after_it_is_reaped(self) -> None:
        argv, record = self.stalled()
        folders = [Path(tempfile.mkdtemp(prefix="bounded-folder-")) for _ in range(2)]
        for folder in folders:
            self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        sibling = []

        def stall():
            return base.run_bounded(argv, cwd=base.REPO_ROOT, env=dict(os.environ), deadline=self.DEADLINE,
                                    grace=self.GRACE, tags=tuple(map(str, folders)), name="stalled")

        def finish():
            done = base.run_bounded([sys.executable, "-c", "print('done')"], cwd=base.REPO_ROOT,
                                    env=dict(os.environ), deadline=self.DEADLINE, grace=self.GRACE)
            sibling.append(done.stdout.strip())

        with self.assertRaises(base.PassFailure):
            base.run_concurrently([stall, finish])
        self.assertEqual(sibling, ["done"])
        self.assert_nothing_left(record)  # reaped before the helper raised
        self.assertTrue(all(folder.exists() for folder in folders))  # still there until the cleanups run
        self.doCleanups()
        self.assertFalse(any(folder.exists() for folder in folders))


class IsolationGateTest(unittest.TestCase):
    """The class cannot pass by skipping on CI: an unavailable sandbox fails there and skips only locally."""

    UNAVAILABLE = kit.Probe(False, "unshare", "no user namespaces")

    def set_up_class(self, env: dict) -> None:
        with mock.patch.object(kit, "probe_isolation", return_value=self.UNAVAILABLE), \
                mock.patch.dict(os.environ, env, clear=True):
            CatalogueDeterminismLeg0Test.setUpClass()

    def test_an_unavailable_sandbox_fails_under_ci(self) -> None:
        with self.assertRaises(AssertionError) as caught:
            self.set_up_class({"CI": "true"})
        self.assertIn("unshare", str(caught.exception))

    def test_an_unavailable_sandbox_skips_outside_ci(self) -> None:
        with self.assertRaises(unittest.SkipTest):
            self.set_up_class({})


if __name__ == "__main__":
    unittest.main()
