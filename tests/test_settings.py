"""Tests for the user settings file (``controller.settings``,
``workflow-controller-settings-and-telemetry`` CP1, Design A).

Covers the pinned table and its compatibility rule, the location order,
the validation refusals (I2), the additive, forward-only fill (A.4) and its
lock (I4), unknown keys and ``settings clean`` (A.5), two releases sharing
one file, the routing section's lenient parse beside ``--routing-config``'s
strict one, the ``settings`` subcommand (A.6), ``--settings`` across the
re-exec, and the I5 guard: no test reads or writes the operator's file.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import tests  # noqa: E402
from tests import fixtures  # noqa: E402
from controller import cli, notify, routing, runtime, settings  # noqa: E402
from controller.errors import RoutingConfigError, SettingsError  # noqa: E402

S = settings.Setting

#: The v1 table, pinned (I3): key, type, default, minimum, maximum,
#: generation.
V1_TABLE = (
    ("worker.drain_detach_seconds", "int", 10800, 60, 604800, 1),
    ("worker.timeout_seconds", "optional-int", None, 60, 172800, 1),
    ("run.max_steps", "int", 20, 1, 1000, 1),
    ("follow.heartbeat_seconds", "int", 30, 1, 3600, 1),
    ("follow.replay_events", "int", 20, 0, 10000, 1),
    ("timeouts.git_seconds", "int", 600, 30, 7200, 1),
    ("timeouts.release_command_seconds", "int", 1800, 60, 21600, 1),
    ("timeouts.workflow_query_seconds", "int", 120, 10, 3600, 1),
    ("forge.pr_list_limit", "int", 200, 50, 1000, 1),
    ("routing", "routing", {"default": {}, "roles": {}}, None, None, 1),
)

#: The rows generation 2 added (auto-merge-release-wait A.2), before
#: ``routing``.
V2_ROWS = (
    ("merge.auto", "bool", True, None, None, 2),
    ("merge.wait_seconds", "int", 3600, 0, 86400, 2),
    ("merge.poll_seconds", "int", 30, 10, 600, 2),
)

#: The rows generation 4 added (workflow-controller-usage-budget D4), before
#: ``routing``. Generation 3 added routing roles, not rows.
V4_ROWS = (
    ("usage.enabled", "bool", True, None, None, 4),
    ("usage.pause_at_percent", "int", 85, 1, 100, 4),
    ("usage.weekly_pause_at_percent", "int", 95, 1, 100, 4),
    ("usage.codex_pause_at_percent", "int", 85, 1, 100, 4),
    ("usage.codex_weekly_pause_at_percent", "int", 95, 1, 100, 4),
    ("usage.resume_grace_seconds", "int", 180, 0, 3600, 4),
    ("usage.max_wait_seconds", "int", 21600, 0, 604800, 4),
    ("usage.reservation_seconds", "int", 7200, 60, 86400, 4),
    ("usage.default_job_percent", "int", 8, 0, 100, 4),
    ("usage.default_job_weekly_percent", "int", 1, 0, 100, 4),
    ("usage.codex_default_job_percent", "int", 8, 0, 100, 4),
    ("usage.codex_default_job_weekly_percent", "int", 1, 0, 100, 4),
    ("usage.run_cap_percent", "optional-int", None, 1, 100, 4),
    ("usage.repository_cap_percent", "optional-int", None, 1, 100, 4),
    ("usage.codex_run_cap_percent", "optional-int", None, 1, 100, 4),
    ("usage.codex_repository_cap_percent", "optional-int", None, 1, 100, 4),
)

#: The rows generation 5 added (workflow-controller-signalhub-notifications
#: D3), before ``routing``. The string rows' bounds are lengths.
V5_ROWS = (
    ("notifications.enabled", "bool", True, None, None, 5),
    ("notifications.url", "optional-string", None, 1, 2048, 5),
    ("notifications.api_key_file", "optional-string", None, 1, 1024, 5),
    ("notifications.timeout_seconds", "int", 5, 1, 60, 5),
    ("notifications.attempts", "int", 3, 1, 10, 5),
    ("notifications.retry_seconds", "int", 2, 1, 60, 5),
    ("notifications.events", "notifications", {"kinds": {}, "events": {}}, None, None, 5),
)

#: The rows generation 6 added (workflow-controller-codex-reviewer D10),
#: before ``routing``. The string rows' bounds are lengths.
V6_ROWS = (
    ("reviewer.harness", "optional-string", None, 1, 64, 6),
    ("reviewer.model", "optional-string", None, 1, 128, 6),
    ("reviewer.effort", "optional-string", None, 1, 32, 6),
    ("reviewer.timeout_seconds", "int", 3600, 60, 86400, 6),
    ("reviewer.binary", "optional-string", None, 1, 1024, 6),
)

#: The row generation 7 added (workflow-controller-review-convergence D4),
#: before ``routing``.
V7_ROWS = (
    ("review.round_cap", "int", 4, 1, 100, 7),
)

#: The rows generation 8 added (workflow-controller-review-modes D1), before
#: ``routing``.
V8_ROWS = (
    ("review.mode", "choice", "auto", None, None, 8),
    ("reviewer.same_provider_model", "optional-string", None, 1, 128, 8),
    ("reviewer.same_provider_effort", "optional-string", None, 1, 32, 8),
)

#: The rows generation 12 added (workflow-controller-round-caps D3/D4),
#: before ``routing``.
V12_ROWS = (
    ("review.local_round_cap", "optional-int", None, 1, 100, 12),
    ("review.external_round_cap", "optional-int", None, 1, 100, 12),
)

#: The rows generation 13 added (workflow-controller-automated-functional-
#: review D8), before ``routing``.
V13_ROWS = (
    ("functional.automated", "bool", True, None, None, 13),
    ("functional.timeout_seconds", "int", 3600, 60, 86400, 13),
)

#: The row generation 14 added (workflow-controller-reviewer-brief D1),
#: before ``routing``.
V14_ROWS = (
    ("reviewer.brief", "optional-string", None, 0, 2000, 14),
)

#: The row generation 16 added (workflow-controller-harness-models D4),
#: before ``routing``.
V16_ROWS = (
    ("harness.models", "harness-models", {}, None, None, 16),
)

#: The row generation 18 added (workflow-controller-ft1 D7), before
#: ``routing``.
V18_ROWS = (
    ("functional.host_rerun", "bool", True, None, None, 18),
)

#: This release's table, pinned.
TABLE_ROWS = (V1_TABLE[:-1] + V2_ROWS + V4_ROWS + V5_ROWS + V6_ROWS + V7_ROWS + V8_ROWS + V12_ROWS + V13_ROWS
              + V14_ROWS + V16_ROWS + V18_ROWS + V1_TABLE[-1:])

#: Every generation's type and bounds of each key, oldest first. A release
#: that changes a default appends nothing here (the rule forbids changing
#: type or range); a release that adds a key adds a row.
KEY_HISTORY = {
    key: [(kind, minimum, maximum)] for key, kind, _default, minimum, maximum, _gen in TABLE_ROWS
}

#: The routing names the table pins with it (A.5).
V1_ROLES = frozenset({
    "milestone-implement", "milestone-implement-self-review", "apply-plan-review",
    "apply-implementation-review", "review-plan", "review-implementation", "milestone-plan",
    "record-manual-plan-review", "record-manual-implementation-review",
    # orchestration-protocol-v1 C.3: the two roles a protocol target adds.
    "prepare-functional-review", "apply-functional-review",
    # workflow-controller-gate-policy D4: the validator role.
    "satisfy-gate",
    # workflow-controller-pr-defect-loop D3: the pull-request defect role.
    "apply-pr-review",
    # workflow-controller-cleanup-2 D4: the acceptance validator role.
    "satisfy-gate-acceptance",
    # workflow-controller-automated-functional-review D8: the tester role.
    "functional-tester",
})


def _defaults_file(rows: tuple = TABLE_ROWS, table_generation: int = 18) -> dict:
    """The file this release's fill writes over a missing one (``rows``
    and ``table_generation``: another release's)."""
    data: dict = {"schema_version": 1, "_table_generation": table_generation, "_defaults_written": {}}
    for key, _kind, default, _minimum, _maximum, generation in rows:
        section, _, name = key.partition(".")
        if name:
            data.setdefault(section, {})[name] = copy.deepcopy(default)
        else:
            data[key] = copy.deepcopy(default)
        data["_defaults_written"][key] = {"value": copy.deepcopy(default), "generation": generation}
    return data


def _write(path: Path, data: dict | str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, dict):
        data = json.dumps(data, indent=2, sort_keys=True) + "\n"
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _main(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def _release(table: tuple, generation: int, roles: frozenset | None = None):
    """Stand in for another Controller release: its settings table, its
    ``TABLE_GENERATION`` and its routing roles."""
    roles = routing.ROLES if roles is None else roles
    route_table = dict(routing.ROLE_ROUTES)
    for role in roles - set(route_table):
        route_table[role] = routing.Route(model=None, effort=None, single_agent=False)
    with mock.patch.object(settings, "TABLE", table), \
            mock.patch.object(settings, "TABLE_GENERATION", generation), \
            mock.patch.object(routing, "ROLES", roles), \
            mock.patch.object(routing, "ROLE_ROUTES", route_table):
        settings._warned.clear()
        yield


#: Release N+1 for the two-release tests: ``run.max_steps``' default moves
#: to 25 (generation N+1, inside v1's bounds), a new key and a new role.
_NEXT_GENERATION = settings.TABLE_GENERATION + 1
_NEXT_TABLE = tuple(
    S("run.max_steps", "int", 25, 1, 1000, "run --max-steps", _NEXT_GENERATION) if row.key == "run.max_steps"
    else row
    for row in settings.TABLE
) + (S("worker.new_knob", "int", 5, 1, 10, None, _NEXT_GENERATION),)
_NEXT_ROLES = routing.ROLES | {"new-role"}


class _TempSettings(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "cfg" / "settings.json"
        settings._warned.clear()
        self.addCleanup(settings._warned.clear)

    def stderr_of(self, fn, *args):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            result = fn(*args)
        return result, err.getvalue()


class TableTest(unittest.TestCase):
    def test_the_table_is_pinned(self) -> None:
        rows = tuple((s.key, s.type, s.default, s.minimum, s.maximum, s.generation) for s in settings.TABLE)
        self.assertEqual(rows, TABLE_ROWS)
        # 5: the notifications rows (workflow-controller-signalhub-notifications
        # D3) were added at generation 5, so the table's generation equals its
        # highest row's (generation 3 only added routing roles, which raise it
        # alone; generation 4 added the usage rows).
        self.assertEqual(settings.TABLE_GENERATION, 18)
        self.assertGreaterEqual(settings.TABLE_GENERATION, max(s.generation for s in settings.TABLE))
        self.assertEqual(routing.ROLES, V1_ROLES)
        self.assertEqual(routing.FIELDS, ("model", "effort", "harness"))
        self.assertEqual(routing.SECTION_KEYS, ("default", "roles"))

    def test_every_default_fits_every_generation_of_its_key(self) -> None:
        """The compatibility rule (A.3): a release never moves a default
        outside the bounds any earlier generation gave the key and never
        changes a key's type -- otherwise an older release sharing the file
        would refuse a value the operator never touched. A change of type
        or range retires the key and adds a new one."""
        for setting in settings.TABLE:
            history = KEY_HISTORY[setting.key]
            for kind, minimum, maximum in history:
                with self.subTest(key=setting.key, generation_bounds=(kind, minimum, maximum)):
                    self.assertEqual(setting.type, kind)
                    if kind == "routing":
                        routing.validate_routing_mapping(
                            setting.default, path="<table>", where="routing.", require_schema_version=False,
                            unknown="refuse")
                    elif kind == "bool":
                        self.assertIs(type(setting.default), bool)
                        self.assertEqual((minimum, maximum), (None, None))
                    elif kind == "notifications":
                        self.assertEqual(notify.validate_events_mapping(setting.default),
                                         (setting.default, []))
                    elif kind == "harness-models":
                        self.assertEqual(setting.default, {})
                    elif kind == "optional-string":
                        self.assertIsNone(setting.default)
                    elif kind == "choice":
                        self.assertIn(setting.default, setting.choices)
                    elif setting.default is not None:
                        self.assertIs(type(setting.default), int)
                        self.assertTrue(minimum <= setting.default <= maximum)
                    else:
                        self.assertEqual(kind, "optional-int")

    def test_the_cli_flags_are_named(self) -> None:
        flags = {s.key: s.cli_flag for s in settings.TABLE}
        self.assertEqual(flags["worker.drain_detach_seconds"], "resume --drain-timeout")
        self.assertEqual(flags["worker.timeout_seconds"], "--timeout")
        self.assertEqual(flags["run.max_steps"], "run --max-steps")
        self.assertEqual(flags["follow.replay_events"], "follow --from-start")
        self.assertIsNone(flags["timeouts.git_seconds"])


class LocationTest(unittest.TestCase):
    def test_the_location_order(self) -> None:
        home = Path("/home/someone")
        env = {"WORKFLOW_CONTROLLER_SETTINGS": "/env/s.json", "XDG_CONFIG_HOME": "/xdg"}
        self.assertEqual(settings.resolve_path("/cli/s.json", env=env, home=home), Path("/cli/s.json"))
        self.assertEqual(settings.resolve_path(None, env=env, home=home), Path("/env/s.json"))
        self.assertEqual(settings.resolve_path(None, env={"XDG_CONFIG_HOME": "/xdg"}, home=home),
                         Path("/xdg/workflow-controller/settings.json"))
        self.assertEqual(settings.resolve_path(None, env={}, home=home),
                         home / ".config" / "workflow-controller" / "settings.json")
        # Empty values are unset.
        self.assertEqual(settings.resolve_path(None, env={"WORKFLOW_CONTROLLER_SETTINGS": "", "XDG_CONFIG_HOME": ""},
                                               home=home),
                         home / ".config" / "workflow-controller" / "settings.json")

    def test_a_relative_path_is_made_absolute(self) -> None:
        self.assertEqual(settings.resolve_path("rel/s.json", env={}), Path(os.getcwd()) / "rel" / "s.json")
        self.assertEqual(settings.resolve_path(None, env={"WORKFLOW_CONTROLLER_SETTINGS": "e.json"}),
                         Path(os.getcwd()) / "e.json")

    def test_settings_is_passed_on_absolute_across_the_re_exec(self) -> None:
        with mock.patch.object(cli.os, "execve") as execve:
            cli._reexec(snapshot_dir=Path("/snap"), runtime_root=Path("/rt"),
                        argv=["--settings", "rel/s.json", "--settings=other.json", "step", "/repo"],
                        exec_depth_seen=0, source_kind="worktree", source_commit=None,
                        settings_path="rel/s.json")
        child_argv = execve.call_args.args[1]
        self.assertEqual(child_argv[child_argv.index("--settings") + 1], str(Path(os.getcwd()) / "rel" / "s.json"))
        self.assertEqual(child_argv.count("--settings"), 1)
        self.assertFalse(any(token.startswith("--settings=") for token in child_argv))
        self.assertEqual(child_argv[-2:], ["step", "/repo"])
        with mock.patch.object(cli.os, "execve") as execve:
            cli._reexec(snapshot_dir=Path("/snap"), runtime_root=Path("/rt"), argv=["step", "/repo"],
                        exec_depth_seen=0, source_kind="worktree", source_commit=None)
        self.assertNotIn("--settings", execve.call_args.args[1])


class ValidationTest(_TempSettings):
    """I2: every malformed file is ``SettingsError`` (exit 20), naming the
    path and the dotted key, and is never rewritten."""

    CASES = {
        "not JSON": ("{", ""),
        "not UTF-8": (b"\xff\xfe", ""),
        "not an object": ("[]", ""),
        "duplicate key": ('{"run": {"max_steps": 3, "max_steps": 4}}', "max_steps"),
        "schema_version 2": ({"schema_version": 2}, "schema_version"),
        "schema_version a string": ({"schema_version": "1"}, "schema_version"),
        "section not an object": ({"run": 5}, "run"),
        "wrong type": ({"run": {"max_steps": "20"}}, "run.max_steps"),
        "boolean for an integer": ({"run": {"max_steps": True}}, "run.max_steps"),
        "below the minimum": ({"run": {"max_steps": 0}}, "run.max_steps"),
        "above the maximum": ({"forge": {"pr_list_limit": 1001}}, "forge.pr_list_limit"),
        "float": ({"follow": {"heartbeat_seconds": 1.5}}, "follow.heartbeat_seconds"),
        "optional int out of bounds": ({"worker": {"timeout_seconds": 59}}, "worker.timeout_seconds"),
        "integer for a boolean": ({"merge": {"auto": 1}}, "merge.auto"),
        "string for a boolean": ({"merge": {"auto": "true"}}, "merge.auto"),
        "null for a boolean": ({"merge": {"auto": None}}, "merge.auto"),
        "boolean for the wait": ({"merge": {"wait_seconds": False}}, "merge.wait_seconds"),
        "wait above the maximum": ({"merge": {"wait_seconds": 86401}}, "merge.wait_seconds"),
        "wait negative": ({"merge": {"wait_seconds": -1}}, "merge.wait_seconds"),
        "poll below the minimum": ({"merge": {"poll_seconds": 9}}, "merge.poll_seconds"),
        "poll above the maximum": ({"merge": {"poll_seconds": 601}}, "merge.poll_seconds"),
        "_table_generation zero": ({"_table_generation": 0}, "_table_generation"),
        "_table_generation boolean": ({"_table_generation": True}, "_table_generation"),
        "_table_generation string": ({"_table_generation": "1"}, "_table_generation"),
        "_defaults_written not an object": ({"_defaults_written": []}, "_defaults_written"),
        "entry not an object": ({"run": {"max_steps": 20}, "_defaults_written": {"run.max_steps": 20}},
                                "_defaults_written.run.max_steps"),
        "entry without generation": ({"run": {"max_steps": 20}, "_defaults_written": {"run.max_steps": {"value": 20}}},
                                     "_defaults_written.run.max_steps"),
        "entry with an extra field": (
            {"run": {"max_steps": 20},
             "_defaults_written": {"run.max_steps": {"value": 20, "generation": 1, "x": 1}}},
            "_defaults_written.run.max_steps"),
        "entry generation zero": ({"run": {"max_steps": 20},
                                   "_defaults_written": {"run.max_steps": {"value": 20, "generation": 0}}},
                                  "_defaults_written.run.max_steps"),
        "entry generation boolean": ({"run": {"max_steps": 20},
                                      "_defaults_written": {"run.max_steps": {"value": 20, "generation": True}}},
                                     "_defaults_written.run.max_steps"),
        "entry for an absent key": ({"_defaults_written": {"run.max_steps": {"value": 20, "generation": 1}}},
                                    "_defaults_written.run.max_steps"),
        "routing not an object": ({"routing": []}, "routing"),
        "routing roles not an object": ({"routing": {"roles": []}}, "routing.roles"),
        "routing value refused": ({"routing": {"roles": {"review-plan": {"model": "-x"}}}},
                                  "routing.roles.review-plan.model"),
        "routing default value refused": ({"routing": {"default": {"effort": ""}}}, "routing.default.effort"),
        "routing schema_version reserved": ({"routing": {"schema_version": 1, "default": {}}},
                                            "routing.schema_version"),
    }

    def test_every_malformed_file_is_refused_and_left_alone(self) -> None:
        for name, (content, key) in self.CASES.items():
            for action in ("load", "fill", "clean"):
                with self.subTest(case=name, action=action):
                    _write(self.path, content)
                    before = self.path.read_bytes()
                    with self.assertRaises(SettingsError) as ctx:
                        getattr(settings, action)(self.path)
                    self.assertEqual(ctx.exception.evidence["path"], str(self.path))
                    self.assertEqual(ctx.exception.evidence["key"], key)
                    self.assertIn(str(self.path), ctx.exception.message)
                    self.assertEqual(self.path.read_bytes(), before)

    def test_a_routing_refusal_is_a_settings_error_naming_the_dotted_key(self) -> None:
        _write(self.path, {"routing": {"roles": {"review-plan": {"model": "-x"}}}})
        with self.assertRaises(SettingsError) as ctx:
            settings.load(self.path)
        self.assertNotIsInstance(ctx.exception, RoutingConfigError)
        self.assertIn("routing.roles.review-plan.model", ctx.exception.message)
        self.assertNotIn("routing config", ctx.exception.message)
        self.assertEqual(ctx.exception.evidence["routing_evidence"]["where"], "routing.roles.review-plan.model")

    def test_the_cli_refuses_a_bad_file_with_exit_20(self) -> None:
        _write(self.path, {"run": {"max_steps": 0}})
        for action in ("show", "clean"):
            with self.subTest(action=action):
                code, _out, err = _main(["--settings", str(self.path), "settings", action])
                self.assertEqual(code, cli.EXIT_FAIL_CLOSED)
                self.assertIn("run.max_steps must be an integer from 1 to 1000, got 0", err)
        self.assertEqual(_read(self.path), {"run": {"max_steps": 0}})

    def test_a_missing_file_is_never_an_error(self) -> None:
        loaded = settings.load(self.path)
        self.assertFalse(loaded.exists)
        self.assertIsNone(loaded.sha256)
        self.assertEqual(dict(loaded.values), {})
        self.assertFalse(self.path.exists())
        self.assertFalse(self.path.parent.exists())


class MergeRowsTest(_TempSettings):
    """auto-merge-release-wait A.2: the ``bool`` type and the three
    ``merge.*`` rows of table generation 2."""

    def test_the_bool_type_takes_only_true_and_false(self) -> None:
        for value in (True, False):
            with self.subTest(value=value):
                _write(self.path, {"merge": {"auto": value}})
                loaded = settings.load(self.path)
                self.assertIs(loaded.values["merge.auto"], value)
                effective = settings.resolve(loaded)
                self.assertIs(effective["merge.auto"], value)
                self.assertEqual(effective.sources["merge.auto"], "file")
        _write(self.path, {"merge": {"auto": 0}})
        with self.assertRaises(SettingsError) as ctx:
            settings.load(self.path)
        self.assertIn("merge.auto must be true or false, got 0", ctx.exception.message)

    def test_the_defaults_are_on_an_hour_and_thirty_seconds(self) -> None:
        effective = settings.resolve(settings.load(self.path))
        self.assertEqual((effective["merge.auto"], effective["merge.wait_seconds"], effective["merge.poll_seconds"]),
                         (True, 3600, 30))
        self.assertEqual({effective.sources[key] for key in ("merge.auto", "merge.wait_seconds",
                                                            "merge.poll_seconds")}, {"default"})
        # A wait of 0 is admitted: `run` then never waits.
        _write(self.path, {"merge": {"wait_seconds": 0}})
        self.assertEqual(settings.resolve(settings.load(self.path))["merge.wait_seconds"], 0)

    def test_the_fill_of_a_generation_1_file_adds_the_three_rows_and_moves_nothing(self) -> None:
        old = _defaults_file(V1_TABLE, 1)
        old["run"]["max_steps"] = 7
        del old["_defaults_written"]["run.max_steps"]
        _write(self.path, old)
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["merge"], {"auto": True, "wait_seconds": 3600, "poll_seconds": 30})
        for key, value in (("merge.auto", True), ("merge.wait_seconds", 3600), ("merge.poll_seconds", 30)):
            self.assertEqual(data["_defaults_written"][key], {"value": value, "generation": 2})
        self.assertEqual(data["_table_generation"], 18)
        for key in [key for key in data
                    if key not in ("merge", "usage", "notifications", "reviewer", "review", "functional", "harness", "_defaults_written",
                                  "_table_generation")]:
            self.assertEqual(data[key], old[key], key)
        self.assertEqual({key: value for key, value in data["_defaults_written"].items()
                          if not key.startswith(("merge.", "usage.", "notifications.", "reviewer.", "review.", "functional.", "harness."))},
                         old["_defaults_written"])

    def test_clean_of_a_generation_1_file_fills_the_rows_and_removes_nothing_known(self) -> None:
        _write(self.path, _defaults_file(V1_TABLE, 1))
        _loaded, removed = settings.clean(self.path)
        self.assertEqual(removed, [])
        self.assertEqual(_read(self.path), _defaults_file())

    def test_a_generation_1_release_ignores_the_rows_and_its_clean_refuses(self) -> None:
        settings.fill(self.path)
        before = self.path.read_bytes()
        v1 = tuple(row for row in settings.TABLE if not row.key.startswith("merge."))
        with _release(v1, 1):
            loaded, err = self.stderr_of(settings.fill, self.path)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertIn("unknown key(s) merge;", err)
            self.assertNotIn("merge.auto", settings.resolve(loaded).values)
            with self.assertRaises(SettingsError):
                settings.clean(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_show_lists_the_rows(self) -> None:
        _write(self.path, {"merge": {"auto": False}})
        code, out, _err = _main(["--settings", str(self.path), "settings", "show"])
        self.assertEqual(code, 0)
        self.assertIn("merge.auto = false (file)\n", out)
        self.assertIn("merge.wait_seconds = 3600 (default)\n", out)
        self.assertIn("merge.poll_seconds = 30 (default)\n", out)


class FillTest(_TempSettings):
    def test_the_fill_creates_a_missing_file_with_the_defaults(self) -> None:
        loaded = settings.fill(self.path)
        self.assertEqual(_read(self.path), _defaults_file())
        self.assertTrue(loaded.exists)
        self.assertEqual(loaded.unknown, ())
        self.assertEqual(loaded.sha256, hashlib.sha256(self.path.read_bytes()).hexdigest())
        # The canonical form: sorted keys, two-space indent, trailing newline.
        self.assertEqual(self.path.read_text(), json.dumps(_defaults_file(), indent=2, sort_keys=True) + "\n")

    def test_the_fill_is_additive_and_keeps_operator_values(self) -> None:
        _write(self.path, {"run": {"max_steps": 7}, "worker": {"timeout_seconds": 600}})
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["run"]["max_steps"], 7)
        self.assertEqual(data["worker"]["timeout_seconds"], 600)
        self.assertEqual(data["worker"]["drain_detach_seconds"], 10800)
        # A value the operator set has no `_defaults_written` entry.
        self.assertNotIn("run.max_steps", data["_defaults_written"])
        self.assertEqual(data["_defaults_written"]["follow.heartbeat_seconds"], {"value": 30, "generation": 1})

    def test_the_fill_writes_only_when_something_changes(self) -> None:
        settings.fill(self.path)
        inode = self.path.stat().st_ino
        settings.fill(self.path)
        self.assertEqual(self.path.stat().st_ino, inode)
        # A complete file in another layout is not rewritten either.
        compact = json.dumps(_defaults_file()).encode()
        _write(self.path, compact)
        inode = self.path.stat().st_ino
        settings.fill(self.path)
        self.assertEqual(self.path.read_bytes(), compact)
        self.assertEqual(self.path.stat().st_ino, inode)

    def test_the_fill_never_lowers_the_table_generation(self) -> None:
        data = _defaults_file()
        data["_table_generation"] = 18
        _write(self.path, data)
        before = self.path.read_bytes()
        settings.fill(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_an_unwritable_directory_warns_and_still_applies_the_file(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        _write(self.path, {"run": {"max_steps": 7}})
        before = self.path.read_bytes()
        os.chmod(self.path.parent, 0o500)
        self.addCleanup(os.chmod, self.path.parent, 0o700)
        loaded, err = self.stderr_of(settings.fill, self.path)
        self.assertEqual(err.count("warning: could not fill the settings file"), 1)
        self.assertEqual(loaded.values["run.max_steps"], 7)
        effective = settings.resolve(loaded)
        self.assertEqual(effective["run.max_steps"], 7)
        self.assertEqual(effective.sources["run.max_steps"], "file")
        self.assertEqual(effective["follow.heartbeat_seconds"], 30)
        self.assertEqual(effective.sources["follow.heartbeat_seconds"], "default")
        self.assertEqual(self.path.read_bytes(), before)

    def test_an_unwritable_missing_directory_uses_the_defaults(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        os.chmod(self.dir, 0o500)
        self.addCleanup(os.chmod, self.dir, 0o700)
        loaded, err = self.stderr_of(settings.fill, self.path)
        self.assertIn("could not fill the settings file", err)
        self.assertFalse(loaded.exists)
        self.assertEqual(settings.resolve(loaded)["run.max_steps"], 20)


class UnknownKeyTest(_TempSettings):
    def test_unknown_keys_are_ignored_with_one_warning_per_invocation(self) -> None:
        data = _defaults_file()
        data["mystery"] = 1
        data["run"]["speed"] = "fast"
        _write(self.path, data)
        loaded, err = self.stderr_of(settings.load, self.path)
        self.assertEqual(loaded.unknown, ("mystery", "run.speed"))
        self.assertEqual(err.count("warning:"), 1)
        self.assertIn("unknown key(s) mystery, run.speed", err)
        self.assertIn("settings clean", err)
        _loaded, err = self.stderr_of(settings.fill, self.path)
        self.assertEqual(err, "")
        self.assertEqual(settings.resolve(loaded)["run.max_steps"], 20)

    def test_a_newer_release_s_file_says_so(self) -> None:
        data = _defaults_file()
        data["_table_generation"] = 19
        data["forge"]["new_thing"] = 1
        _write(self.path, data)
        _loaded, err = self.stderr_of(settings.load, self.path)
        self.assertIn("forge.new_thing", err)
        self.assertIn("last filled by a newer Controller release (table generation 19", err)


class UsageRowsTest(_TempSettings):
    """workflow-controller-usage-budget D4: the sixteen ``usage.*`` rows of
    table generation 4."""

    def test_the_caps_are_the_only_rows_with_a_flag_and_default_to_none(self) -> None:
        flags = {s.key: s.cli_flag for s in settings.TABLE if s.key.startswith("usage.")}
        self.assertEqual({key: flag for key, flag in flags.items() if flag is not None},
                         {"usage.run_cap_percent": "--usage-cap",
                          "usage.codex_run_cap_percent": "usage --usage-codex-cap"})
        effective = settings.resolve(settings.load(self.path))
        for key, _kind, default, *_rest in V4_ROWS:
            with self.subTest(key=key):
                self.assertEqual(effective[key], default)
                self.assertEqual(effective.sources[key], "default")

    def test_each_row_refuses_a_value_outside_its_bounds_with_exit_20(self) -> None:
        for key, kind, _default, minimum, maximum, _generation in V4_ROWS:
            section, _, name = key.partition(".")
            if kind == "bool":
                bad = [0, "yes", None]
            else:
                bad = [minimum - 1, maximum + 1, "5", True, 1.5]
            for value in bad:
                with self.subTest(key=key, value=value):
                    _write(self.path, {section: {name: value}})
                    with self.assertRaises(SettingsError) as ctx:
                        settings.load(self.path)
                    self.assertEqual(ctx.exception.evidence["key"], key)
                    code, _out, _err = _main(["--settings", str(self.path), "settings", "show"])
                    self.assertEqual(code, cli.EXIT_FAIL_CLOSED)
            for value in ([minimum, maximum] if kind != "bool" else [True, False]):
                with self.subTest(key=key, accepted=value):
                    _write(self.path, {section: {name: value}})
                    self.assertEqual(settings.load(self.path).values[key], value)
        _write(self.path, {"usage": {"run_cap_percent": None}})
        self.assertIsNone(settings.load(self.path).values["usage.run_cap_percent"])

    def test_the_fill_of_a_generation_3_file_adds_the_rows_and_moves_nothing(self) -> None:
        old = _defaults_file(V1_TABLE[:-1] + V2_ROWS + V1_TABLE[-1:], 3)
        old["run"]["max_steps"] = 7
        del old["_defaults_written"]["run.max_steps"]
        old["merge"]["wait_seconds"] = 100
        _write(self.path, old)
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["_table_generation"], 18)
        self.assertEqual(data["usage"], {name: default for (key, _k, default, *_r) in V4_ROWS
                                         for name in [key.partition(".")[2]]})
        for key, _kind, default, _minimum, _maximum, generation in V4_ROWS:
            self.assertEqual(data["_defaults_written"][key], {"value": default, "generation": generation})
        for key in [key for key in data
                    if key not in ("usage", "notifications", "reviewer", "review", "functional", "harness", "_defaults_written",
                                   "_table_generation")]:
            self.assertEqual(data[key], old[key], key)
        self.assertEqual({key: value for key, value in data["_defaults_written"].items()
                          if not key.startswith(("usage.", "notifications.", "reviewer.", "review.", "functional.", "harness."))}, old["_defaults_written"])

    def test_a_fill_does_not_move_a_set_usage_value(self) -> None:
        old = _defaults_file(V1_TABLE[:-1] + V2_ROWS + V1_TABLE[-1:], 3)
        old["usage"] = {"pause_at_percent": 70, "run_cap_percent": 40}
        _write(self.path, old)
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual((data["usage"]["pause_at_percent"], data["usage"]["run_cap_percent"]), (70, 40))
        self.assertEqual(data["usage"]["weekly_pause_at_percent"], 95)
        self.assertNotIn("usage.pause_at_percent", data["_defaults_written"])

    def test_an_older_release_ignores_the_rows_with_one_warning(self) -> None:
        settings.fill(self.path)
        before = self.path.read_bytes()
        old_table = tuple(row for row in settings.TABLE
                          if not row.key.startswith(("usage.", "notifications.", "reviewer.", "review.", "functional.", "harness.")))
        with _release(old_table, 3):
            loaded, err = self.stderr_of(settings.load, self.path)
            self.assertEqual(err.count("warning:"), 1)
            self.assertIn("unknown key(s) functional, harness, notifications, review, reviewer, usage;", err)  # the whole sections are new to it
            self.assertIn("last filled by a newer Controller release (table generation 18", err)
            self.assertEqual(settings.resolve(loaded)["run.max_steps"], 20)
            with self.assertRaises(SettingsError):
                settings.clean(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_show_lists_the_rows_and_the_flag_overrides_the_setting(self) -> None:
        _write(self.path, {"usage": {"run_cap_percent": 30}})
        code, out, _err = _main(["--settings", str(self.path), "settings", "show"])
        self.assertEqual(code, 0)
        self.assertIn("usage.run_cap_percent", out)
        self.assertIn("usage.codex_repository_cap_percent", out)
        code, out, _err = _main(["--settings", str(self.path), "--json", "settings", "show"])
        shown = json.loads(out)
        self.assertEqual(shown["values"]["usage.run_cap_percent"], 30)
        self.assertEqual(shown["sources"]["usage.run_cap_percent"], "file")
        args = cli.build_parser().parse_args(["run", "--usage-cap", "55", "x"])
        overrides, _routing = cli._settings_cli_overrides(args)
        self.assertEqual(overrides["usage.run_cap_percent"], 55)
        self.assertIsNone(overrides["usage.codex_run_cap_percent"])
        for bad in ("0", "101", "x"):
            with self.subTest(cap=bad), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    cli.build_parser().parse_args(["step", "--usage-cap", bad, "x"])
                self.assertEqual(ctx.exception.code, 2)


class CleanTest(_TempSettings):
    def test_clean_removes_unknown_keys_and_their_bookkeeping(self) -> None:
        data = _defaults_file()
        data["mystery"] = {"a": 1}
        data["_defaults_written"]["mystery.a"] = {"value": 1, "generation": 1}
        data["run"]["speed"] = "fast"
        data["_defaults_written"]["run.speed"] = {"value": "fast", "generation": 1}
        data["routing"]["roles"]["gone-role"] = {"model": "m"}
        data["routing"]["roles"]["review-plan"] = {"model": "x", "temperature": "hot"}
        data["routing"]["extra"] = {}
        _write(self.path, data)
        code, out, _err = _main(["--settings", str(self.path), "settings", "clean"])
        self.assertEqual(code, 0)
        self.assertIn("mystery", out)
        expected = _defaults_file()
        expected["routing"]["roles"]["review-plan"] = {"model": "x"}
        self.assertEqual(_read(self.path), expected)

    def test_clean_removes_an_unknown_dotted_role_named_after_a_known_one(self) -> None:
        # ``routing.roles.review-plan.future`` reads as the unknown role
        # ``review-plan.future`` or as ``review-plan``'s field ``future``.
        for roles in ({"review-plan.future": {"model": "m"}},
                      {"review-plan.future": {"model": "m"}, "review-plan": {"model": "x", "future": 1}}):
            with self.subTest(roles=sorted(roles)):
                data = _defaults_file()
                data["routing"]["roles"] = roles
                _write(self.path, data)
                _loaded, removed = settings.clean(self.path)
                self.assertEqual(removed, ["routing.roles.review-plan.future"])
                expected = _defaults_file()
                expected["routing"]["roles"] = {"review-plan": {"model": "x"}} if "review-plan" in roles else {}
                self.assertEqual(_read(self.path), expected)
                self.assertEqual(settings.load(self.path).unknown, ())

    def test_clean_keeps_a_known_value_whose_path_an_unknown_dotted_key_shares(self) -> None:
        # The unknown role ``review-plan.model`` and the unknown routing key
        # ``default.effort`` share a dotted path with a known, valid value.
        cases = (
            ("routing.roles.review-plan.model",
             {"default": {}, "roles": {"review-plan": {"model": "opus"}, "review-plan.model": {"model": "x"}}},
             {"default": {}, "roles": {"review-plan": {"model": "opus"}}}),
            ("routing.default.effort",
             {"default": {"effort": "high"}, "default.effort": 1, "roles": {}},
             {"default": {"effort": "high"}, "roles": {}}),
        )
        for dotted, section, kept in cases:
            with self.subTest(dotted=dotted):
                data = _defaults_file()
                data["routing"] = section
                _write(self.path, data)
                _loaded, removed = settings.clean(self.path)
                self.assertEqual(removed, [dotted])
                expected = _defaults_file()
                expected["routing"] = kept
                self.assertEqual(_read(self.path), expected)
                self.assertEqual(settings.load(self.path).unknown, ())

    def test_clean_keeps_the_record_of_a_known_key_an_unknown_dotted_key_names(self) -> None:
        # A top-level key named ``worker.timeout_seconds`` is unknown; the
        # known setting's ``_defaults_written`` record must survive it.
        data = _defaults_file()
        data["worker.timeout_seconds"] = 5
        _write(self.path, data)
        _loaded, removed = settings.clean(self.path)
        self.assertEqual(removed, ["worker.timeout_seconds"])
        self.assertEqual(_read(self.path), _defaults_file())
        self.assertEqual(settings.load(self.path).unknown, ())

    def test_clean_fills_a_missing_file(self) -> None:
        loaded, removed = settings.clean(self.path)
        self.assertEqual(removed, [])
        self.assertEqual(_read(self.path), _defaults_file())
        self.assertTrue(loaded.exists)

    def test_clean_refuses_a_file_filled_by_a_newer_release(self) -> None:
        data = _defaults_file()
        data["_table_generation"] = 19
        data["run"]["speed"] = "fast"
        _write(self.path, data)
        before = self.path.read_bytes()
        with self.assertRaises(SettingsError) as ctx:
            settings.clean(self.path)
        self.assertIn("table generation 19", ctx.exception.message)
        self.assertIn("newest installed release", ctx.exception.message)
        self.assertEqual(ctx.exception.evidence["key"], "_table_generation")
        self.assertEqual(self.path.read_bytes(), before)
        code, _out, err = _main(["--settings", str(self.path), "settings", "clean"])
        self.assertEqual(code, cli.EXIT_FAIL_CLOSED)
        self.assertEqual(self.path.read_bytes(), before)


class SplitRoundCapRowsTest(_TempSettings):
    """workflow-controller-round-caps D3/D4: the optional local and external
    caps of table generation 13."""

    KEYS = ("review.local_round_cap", "review.external_round_cap")

    def test_unset_by_default_and_bounded_when_set(self) -> None:
        effective = settings.resolve(settings.load(self.path))
        for key in self.KEYS:
            section, name = key.split(".")
            with self.subTest(key=key):
                self.assertIsNone(effective[key])
                self.assertEqual(effective.sources[key], "default")
                for value in (0, 101, "4", True, 1.5):
                    _write(self.path, {section: {name: value}})
                    with self.assertRaises(SettingsError) as ctx:
                        settings.load(self.path)
                    self.assertEqual(ctx.exception.evidence["key"], key)
                for value in (1, 6, 100):
                    _write(self.path, {section: {name: value}})
                    self.assertEqual(settings.resolve(settings.load(self.path))[key], value)

    def test_the_fill_of_a_generation_11_file_adds_exactly_the_two_rows(self) -> None:
        old = _defaults_file(tuple(row for row in TABLE_ROWS if row[0] not in self.KEYS), 11)
        old["run"]["max_steps"] = 7
        del old["_defaults_written"]["run.max_steps"]
        _write(self.path, old)
        settings.fill(self.path)
        data = _read(self.path)
        expected = _defaults_file(TABLE_ROWS, 18)
        expected["run"]["max_steps"] = 7
        del expected["_defaults_written"]["run.max_steps"]
        self.assertEqual(data, expected)
        for key in self.KEYS:
            self.assertEqual(data["_defaults_written"][key], {"value": None, "generation": 12})

    def test_settings_show_prints_both_and_the_deprecation(self) -> None:
        _write(self.path, {"review": {"local_round_cap": 8}})
        code, out, _err = _main(["--settings", str(self.path), "settings", "show"])
        self.assertEqual(code, 0)
        self.assertIn("review.local_round_cap = 8 (file)\n", out)
        self.assertIn("review.external_round_cap = null (default)\n", out)
        self.assertIn("review.round_cap = 4 (default) (deprecated: use the local and external caps)\n", out)
        deprecated = settings._table()["review.round_cap"]
        self.assertEqual(deprecated.cli_flag, "run/step --review-round-cap")


class RoundCapsInForceTest(_TempSettings):
    """workflow-controller-cleanup-3c D8 (#108): ``settings show`` prints the
    round caps a run uses and where each comes from."""

    def show(self, data: dict | None) -> tuple[str, dict]:
        if data is not None:
            _write(self.path, data)
        code, out, _err = _main(["--settings", str(self.path), "settings", "show"])
        self.assertEqual(code, 0)
        code, jout, _err = _main(["--settings", str(self.path), "--json", "settings", "show"])
        self.assertEqual(code, 0)
        return out, json.loads(jout)

    def test_no_file_shows_the_built_in_caps(self) -> None:
        out, shown = self.show(None)
        self.assertIn("review.local_round_cap in force = 6 (built-in)\n", out)
        self.assertIn("review.external_round_cap in force = 4 (built-in)\n", out)
        self.assertEqual(shown["round_caps_in_force"], {"local": {"cap": 6, "origin": "built-in"},
                                                        "external": {"cap": 4, "origin": "built-in"}})

    def test_the_in_force_lines_follow_the_three_stored_rows(self) -> None:
        out, _shown = self.show({"review": {"round_cap": 7}})
        lines = out.splitlines()
        rows = [i for i, line in enumerate(lines) if line.startswith("review.") and "round_cap =" in line]
        forced = [i for i, line in enumerate(lines) if " in force = " in line]
        self.assertEqual(len(rows), 3)
        self.assertTrue(min(forced) > max(rows), out)

    def test_the_deprecated_cap_sets_both_with_its_origin(self) -> None:
        out, shown = self.show({"review": {"round_cap": 7}})
        self.assertIn("review.local_round_cap in force = 7 (deprecated review.round_cap)\n", out)
        self.assertIn("review.external_round_cap in force = 7 (deprecated review.round_cap)\n", out)
        self.assertIn("(file) (deprecated: use the local and external caps)\n", out)
        self.assertEqual(shown["round_caps_in_force"]["local"], {"cap": 7, "origin": "deprecated review.round_cap"})

    def test_one_own_cap_changes_only_that_cap(self) -> None:
        out, _shown = self.show({"review": {"local_round_cap": 3}})
        self.assertIn("review.local_round_cap in force = 3 (its own setting or option)\n", out)
        self.assertIn("review.external_round_cap in force = 4 (built-in)\n", out)

    def test_a_file_cap_of_the_default_four_counts_as_not_given(self) -> None:
        out, _shown = self.show({"review": {"round_cap": 4}})
        self.assertIn("review.local_round_cap in force = 6 (built-in)\n", out)
        self.assertIn("review.external_round_cap in force = 4 (built-in)\n", out)

    def test_json_keeps_values_and_sources_and_adds_the_key(self) -> None:
        _out, shown = self.show({"review": {"local_round_cap": 3}})
        effective = settings.resolve(settings.load(self.path))
        self.assertEqual(shown["values"], dict(effective.values))
        self.assertEqual(shown["sources"], dict(effective.sources))
        self.assertIn("round_caps_in_force", shown)

    def test_a_cli_source_reports_its_origin(self) -> None:
        loaded = settings.load(self.path)
        own = settings.resolve(loaded, cli={"review.external_round_cap": 9})
        self.assertEqual(cli._round_caps_in_force(own)["external"], {"cap": 9, "origin": "its own setting or option"})
        self.assertEqual(cli._round_caps_in_force(own)["local"], {"cap": 6, "origin": "built-in"})
        deprecated = settings.resolve(loaded, cli={"review.round_cap": 4})
        self.assertEqual(cli._round_caps_in_force(deprecated)["local"],
                         {"cap": 4, "origin": "deprecated review.round_cap"})

    def test_the_caps_a_run_uses_equal_the_lines_shown(self) -> None:
        for data in (None, {"review": {"round_cap": 7}}, {"review": {"round_cap": 4}},
                     {"review": {"local_round_cap": 3, "external_round_cap": 2}}):
            with self.subTest(data=data):
                if data is not None:
                    _write(self.path, data)
                elif self.path.exists():
                    self.path.unlink()
                effective = settings.resolve(settings.load(self.path))
                in_force = cli._round_caps_in_force(effective)
                caps = cli._round_caps(effective)
                self.assertEqual((caps.local, caps.external), (in_force["local"]["cap"], in_force["external"]["cap"]))


class FunctionalRowsTest(_TempSettings):
    """workflow-controller-automated-functional-review D8: the tester's two
    rows of table generation 13."""

    def test_defaults_and_bounds(self) -> None:
        effective = settings.resolve(settings.load(self.path))
        self.assertIs(effective["functional.automated"], True)
        self.assertEqual(effective["functional.timeout_seconds"], 3600)
        for key in ("functional.automated", "functional.timeout_seconds"):
            self.assertEqual(effective.sources[key], "default")
            self.assertIsNone(settings._table()[key].cli_flag)
        for value in (1, 0, "true", None, 1.0):
            _write(self.path, {"functional": {"automated": value}})
            with self.assertRaises(SettingsError) as ctx:
                settings.load(self.path)
            self.assertEqual(ctx.exception.evidence["key"], "functional.automated")
        for value in (59, 86401, "60", True, 1.5, None):
            _write(self.path, {"functional": {"timeout_seconds": value}})
            with self.assertRaises(SettingsError) as ctx:
                settings.load(self.path)
            self.assertEqual(ctx.exception.evidence["key"], "functional.timeout_seconds")
        _write(self.path, {"functional": {"automated": False, "timeout_seconds": 60}})
        loaded = settings.resolve(settings.load(self.path))
        self.assertEqual((loaded["functional.automated"], loaded["functional.timeout_seconds"]), (False, 60))
        _write(self.path, {"functional": {"timeout_seconds": 86400}})
        self.assertEqual(settings.resolve(settings.load(self.path))["functional.timeout_seconds"], 86400)

    def test_the_fill_of_a_generation_12_file_adds_exactly_the_two_rows_and_moves_nothing(self) -> None:
        old = _defaults_file(tuple(row for row in TABLE_ROWS if not row[0].startswith("functional.")), 12)
        old["run"]["max_steps"] = 7
        del old["_defaults_written"]["run.max_steps"]
        _write(self.path, old)
        settings.fill(self.path)
        data = _read(self.path)
        expected = _defaults_file(TABLE_ROWS, 18)
        expected["run"]["max_steps"] = 7
        del expected["_defaults_written"]["run.max_steps"]
        self.assertEqual(data, expected)
        self.assertEqual(data["functional"], {"automated": True, "timeout_seconds": 3600, "host_rerun": True})
        self.assertEqual(data["_defaults_written"]["functional.automated"], {"value": True, "generation": 13})
        self.assertEqual(data["_defaults_written"]["functional.timeout_seconds"], {"value": 3600, "generation": 13})

    def test_an_older_release_warns_about_the_section_and_ignores_it(self) -> None:
        old_table = tuple(row for row in settings.TABLE if not row.key.startswith("functional."))
        settings.fill(self.path)
        with _release(old_table, 12, routing.ROLES - {"functional-tester"}):
            loaded, err = self.stderr_of(settings.load, self.path)
            self.assertIn("unknown key(s) functional;", err)
            self.assertIn("table generation 18", err)
            self.assertEqual(settings.resolve(loaded)["run.max_steps"], 20)


class ReviewerBriefRowTest(_TempSettings):
    """workflow-controller-reviewer-brief D1: the ``reviewer.brief`` row of
    table generation 14."""

    KEY = "reviewer.brief"

    def test_default_source_and_the_bounds(self) -> None:
        effective = settings.resolve(settings.load(self.path))
        self.assertIsNone(effective[self.KEY])
        self.assertEqual(effective.sources[self.KEY], "default")
        self.assertIsNone(settings._table()[self.KEY].cli_flag)
        for value in ("x" * 2001, 5, True, ["a"]):
            _write(self.path, {"reviewer": {"brief": value}})
            with self.assertRaises(SettingsError) as ctx:
                settings.load(self.path)
            self.assertEqual(ctx.exception.evidence["key"], self.KEY)
        for value in ("", " ", "x" * 2000, "a\nb\tc", None):
            _write(self.path, {"reviewer": {"brief": value}})
            self.assertEqual(settings.resolve(settings.load(self.path))[self.KEY], value)

    def test_a_control_character_is_refused_but_newline_and_tab_are_not(self) -> None:
        for char in ("\x00", "\x1b", "\r", "\x7f", "\x0b", "\x85", "\x9b"):
            _write(self.path, {"reviewer": {"brief": f"a{char}b"}})
            with self.assertRaises(SettingsError) as ctx:
                settings.load(self.path)
            self.assertEqual(ctx.exception.evidence["key"], self.KEY)

    def test_settings_show_lists_it_with_its_source(self) -> None:
        code, out, _err = _main(["--settings", str(self.path), "settings", "show"])
        self.assertEqual((code, "reviewer.brief = null (default)\n" in out), (0, True))
        _write(self.path, {"reviewer": {"brief": "Be brief."}})
        code, out, _err = _main(["--settings", str(self.path), "settings", "show"])
        self.assertIn('reviewer.brief = "Be brief." (file)\n', out)

    def test_the_fill_of_a_generation_13_file_adds_exactly_the_row(self) -> None:
        old = _defaults_file(tuple(row for row in TABLE_ROWS if row[0] != self.KEY), 13)
        _write(self.path, old)
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data, _defaults_file(TABLE_ROWS, 18))
        self.assertEqual(data["_defaults_written"][self.KEY], {"value": None, "generation": 14})


class HarnessModelsRowTest(_TempSettings):
    """workflow-controller-harness-models D4: the ``harness.models`` row of
    table generation 16."""

    KEY = "harness.models"

    def test_default_source_and_no_flag(self) -> None:
        effective = settings.resolve(settings.load(self.path))
        self.assertEqual(effective[self.KEY], {})
        self.assertEqual(effective.sources[self.KEY], "default")
        self.assertIsNone(settings._table()[self.KEY].cli_flag)

    def test_a_valid_row_loads_and_fills_nothing_else(self) -> None:
        _write(self.path, {"harness": {"models": {"claude-code": ["claude-opus-5-6"], "codex": []}}})
        loaded = settings.load(self.path)
        self.assertEqual(loaded.values[self.KEY], {"claude-code": ["claude-opus-5-6"], "codex": []})
        self.assertEqual(settings.resolve(loaded).sources[self.KEY], "file")

    def test_a_bad_shape_is_refused_naming_the_key(self) -> None:
        cases = {
            "not an object": ["claude-code"],
            "entry not a list": {"claude-code": "claude-opus-5-6"},
            "item not a string": {"claude-code": [5]},
            "empty string": {"claude-code": [""]},
            "option-like": {"claude-code": ["--x"]},
        }
        for name, value in cases.items():
            with self.subTest(name):
                _write(self.path, {"harness": {"models": value}})
                with self.assertRaises(SettingsError) as ctx:
                    settings.load(self.path)
                self.assertTrue(ctx.exception.evidence["key"].startswith(self.KEY))

    def test_an_unknown_harness_is_left_out_reported_and_cleaned(self) -> None:
        _write(self.path, {"harness": {"models": {"claude-code": ["opus"], "future-cli": ["m"]}}})
        loaded, err = self.stderr_of(settings.load, self.path)
        self.assertEqual(loaded.values[self.KEY], {"claude-code": ["opus"]})
        self.assertIn("harness.models.future-cli", err)
        _loaded, removed = settings.clean(self.path)
        self.assertEqual(removed, ["harness.models.future-cli"])
        self.assertEqual(_read(self.path)["harness"]["models"], {"claude-code": ["opus"]})

    def test_the_fill_of_a_generation_15_file_adds_exactly_the_row(self) -> None:
        old = _defaults_file(tuple(row for row in TABLE_ROWS if row[0] != self.KEY), 15)
        old["run"]["max_steps"] = 7
        _write(self.path, old)
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["harness"], {"models": {}})
        self.assertEqual(data["_defaults_written"][self.KEY], {"value": {}, "generation": 16})
        self.assertEqual(data["run"]["max_steps"], 7)
        self.assertEqual(data["_table_generation"], 18)

    def test_settings_show_prints_it(self) -> None:
        code, out, _err = _main(["--settings", str(self.path), "settings", "show"])
        self.assertEqual(code, 0)
        self.assertIn("harness.models = {} (default)\n", out)


class RoutingHarnessTest(_TempSettings):
    """workflow-controller-routing-harness D4 and D6: the ``harness`` routing
    field of table generation 15."""

    def test_a_generation_14_release_warns_once_and_ignores_the_entry(self) -> None:
        settings.fill(self.path)
        data = _read(self.path)
        data["routing"] = {"roles": {"review-plan": {"model": "m", "harness": "claude-code"}}}
        _write(self.path, data)
        before = self.path.read_bytes()
        with _release(settings.TABLE, 14), mock.patch.object(routing, "FIELDS", ("model", "effort")):
            loaded, err = self.stderr_of(settings.load, self.path)
            self.assertEqual(err.count("warning:"), 1)
            self.assertIn("routing.roles.review-plan.harness", err)
            route = routing.resolve_route("review-plan", config=loaded.routing_config)
            self.assertEqual((route.model, route.model_source), ("m", "config-role"))
            settings.fill(self.path)
            self.assertEqual(self.path.read_bytes(), before)
            with self.assertRaises(SettingsError):
                settings.clean(self.path)
            self.assertEqual(self.path.read_bytes(), before)

    def test_this_release_writes_no_harness_default_into_the_file(self) -> None:
        settings.fill(self.path)
        self.assertEqual(_read(self.path)["routing"], {"default": {}, "roles": {}})

    def test_an_unsupported_pair_in_the_file_is_exit_20_through_load_fill_and_the_cli(self) -> None:
        for section in ({"roles": {"milestone-plan": {"model": "m", "harness": "codex"}}},
                        {"default": {"harness": "codex"}}):
            with self.subTest(section=section):
                self.path.unlink(missing_ok=True)
                settings.fill(self.path)
                data = _read(self.path)
                data["routing"] = section
                _write(self.path, data)
                before = self.path.read_bytes()
                with self.assertRaises(SettingsError) as ctx:
                    settings.load(self.path)
                self.assertTrue(ctx.exception.evidence["key"].endswith(".harness"), ctx.exception.evidence)
                self.assertIn("codex", ctx.exception.message)
                with self.assertRaises(SettingsError):
                    settings.fill(self.path)
                self.assertEqual(self.path.read_bytes(), before)
                code, _out, err = _main(["--settings", str(self.path), "settings", "show"])
                self.assertEqual(code, 20, err)
                self.assertIn("codex", err)

    def test_the_same_value_in_a_routing_config_file_is_exit_20(self) -> None:
        path = self.dir / "routing.json"
        _write(path, {"schema_version": 1, "roles": {"milestone-plan": {"harness": "codex"}}})
        with self.assertRaises(RoutingConfigError):
            routing.load_routing_config(path)

    def test_the_codex_tester_is_accepted_in_the_file_and_in_a_routing_config_file(self) -> None:
        section = {"roles": {"functional-tester": {"harness": "codex", "model": "gpt-6.1-sol", "effort": "high"}}}
        self.path.unlink(missing_ok=True)
        settings.fill(self.path)
        data = _read(self.path)
        data["routing"] = section
        _write(self.path, data)
        loaded = settings.load(self.path)
        route = routing.resolve_route("functional-tester", config=loaded.routing_config)
        self.assertEqual((route.harness, route.model, route.effort), ("codex", "gpt-6.1-sol", "high"))
        path = self.dir / "routing.json"
        _write(path, {"schema_version": 1, **section})
        routing.load_routing_config(path)


class ReviewRoundCapRowTest(_TempSettings):
    """workflow-controller-review-convergence D4: the ``review.round_cap``
    row of table generation 7."""

    def test_the_default_the_fill_and_the_bounds(self) -> None:
        effective = settings.resolve(settings.load(self.path))
        self.assertEqual(effective["review.round_cap"], 4)
        self.assertEqual(effective.sources["review.round_cap"], "default")
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["review"], {"mode": "auto", "round_cap": 4,
                                          "local_round_cap": None, "external_round_cap": None})
        self.assertEqual(data["_defaults_written"]["review.round_cap"], {"value": 4, "generation": 7})
        for value in (0, 101, "4", True, 1.5, None):
            with self.subTest(bad=value):
                _write(self.path, {"review": {"round_cap": value}})
                with self.assertRaises(SettingsError) as ctx:
                    settings.load(self.path)
                self.assertEqual(ctx.exception.evidence["key"], "review.round_cap")
        for value in (1, 4, 100):
            with self.subTest(good=value):
                _write(self.path, {"review": {"round_cap": value}})
                self.assertEqual(settings.resolve(settings.load(self.path))["review.round_cap"], value)

    def test_the_fill_of_a_generation_6_file_adds_the_row_and_moves_nothing(self) -> None:
        old = _defaults_file(V1_TABLE[:-1] + V2_ROWS + V4_ROWS + V5_ROWS + V6_ROWS + V1_TABLE[-1:], 6)
        old["run"]["max_steps"] = 7
        del old["_defaults_written"]["run.max_steps"]
        _write(self.path, old)
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["review"], {"mode": "auto", "round_cap": 4,
                                          "local_round_cap": None, "external_round_cap": None})
        self.assertEqual(data["run"]["max_steps"], 7)
        self.assertEqual(data["_table_generation"], 18)


class ReviewerRowsTest(_TempSettings):
    """workflow-controller-codex-reviewer D10: the five ``reviewer.*`` rows
    of table generation 6. They change no run: nothing reads them yet."""

    def test_the_defaults_and_the_fill(self) -> None:
        effective = settings.resolve(settings.load(self.path))
        self.assertIsNone(effective["reviewer.harness"])
        self.assertEqual(effective["reviewer.timeout_seconds"], 3600)
        for key, _kind, default, *_rest in V6_ROWS:
            self.assertEqual(effective[key], default, key)
            self.assertEqual(effective.sources[key], "default", key)
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["reviewer"], {"harness": None, "model": None, "effort": None,
                                            "timeout_seconds": 3600, "binary": None,
                                            "same_provider_model": None, "same_provider_effort": None,
                                        "brief": None})
        self.assertEqual(data["_defaults_written"]["reviewer.timeout_seconds"],
                         {"value": 3600, "generation": 6})

    def test_each_row_refuses_a_bad_value_and_keeps_a_good_one(self) -> None:
        bad = {
            "reviewer.harness": ["", "x" * 65, 5, True],
            "reviewer.model": ["", "x" * 129, 5],
            "reviewer.effort": ["", "x" * 33, 5],
            "reviewer.timeout_seconds": [59, 86401, "3600", True, 1.5, None],
            "reviewer.binary": ["", "x" * 1025, 5],
        }
        for key, values in bad.items():
            section, _, name = key.partition(".")
            for value in values:
                with self.subTest(key=key, value=value):
                    _write(self.path, {section: {name: value}})
                    with self.assertRaises(SettingsError) as ctx:
                        settings.load(self.path)
                    self.assertEqual(ctx.exception.evidence["key"], key)
        for key, value in (("harness", "codex"), ("model", "m"), ("effort", "high"),
                           ("timeout_seconds", 60), ("binary", "/opt/codex")):
            with self.subTest(good=key):
                _write(self.path, {"reviewer": {key: value}})
                self.assertEqual(settings.load(self.path).values[f"reviewer.{key}"], value)


class NotificationsRowsTest(_TempSettings):
    """workflow-controller-signalhub-notifications D3: the seven
    ``notifications.*`` rows of table generation 5."""

    def test_each_row_refuses_a_bad_value_with_exit_20_and_leaves_the_file(self) -> None:
        bad = {
            "notifications.enabled": [0, "yes", None],
            "notifications.url": ["", "ftp://hub", "hub.example", "http://", 5, "https://h/" + "x" * 2048, True],
            "notifications.api_key_file": ["", "x" * 1025, 5, True],
            "notifications.timeout_seconds": [0, 61, "5", True, 1.5],
            "notifications.attempts": [0, 11, "3", True, 1.5],
            "notifications.retry_seconds": [0, 61, "2", True, 1.5],
        }
        for key, values in bad.items():
            section, _, name = key.partition(".")
            for value in values:
                with self.subTest(key=key, value=value):
                    _write(self.path, {section: {name: value}})
                    before = self.path.read_bytes()
                    with self.assertRaises(SettingsError) as ctx:
                        settings.load(self.path)
                    self.assertEqual(ctx.exception.evidence["key"], key)
                    code, _out, _err = _main(["--settings", str(self.path), "settings", "show"])
                    self.assertEqual(code, cli.EXIT_FAIL_CLOSED)
                    self.assertEqual(self.path.read_bytes(), before)

    def test_each_row_accepts_its_bounds(self) -> None:
        good = {
            "notifications.enabled": [True, False],
            "notifications.url": [None, "http://h", "https://hub.example:8443/base"],
            "notifications.api_key_file": [None, "k", "~/.config/signalhub/api-key"],
            "notifications.timeout_seconds": [1, 60],
            "notifications.attempts": [1, 10],
            "notifications.retry_seconds": [1, 60],
        }
        for key, values in good.items():
            section, _, name = key.partition(".")
            for value in values:
                with self.subTest(key=key, value=value):
                    _write(self.path, {section: {name: value}})
                    self.assertEqual(settings.load(self.path).values[key], value)

    def test_the_defaults_and_the_fill(self) -> None:
        effective = settings.resolve(settings.load(self.path))
        for key, _kind, default, *_rest in V5_ROWS:
            self.assertEqual(effective[key], default, key)
            self.assertEqual(effective.sources[key], "default", key)
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["notifications"], {
            "enabled": True, "url": None, "api_key_file": None, "timeout_seconds": 5, "attempts": 3,
            "retry_seconds": 2, "events": {"kinds": {}, "events": {}}})
        self.assertEqual(data["_table_generation"], 18)
        self.assertEqual(data["_defaults_written"]["notifications.events"]["generation"], 5)
        before = self.path.read_bytes()
        settings.fill(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_an_unconfigured_event_resolves_to_the_lanes_mapping(self) -> None:
        events = settings.resolve(settings.load(self.path))["notifications.events"]
        table = {row.event_type: row for row in notify.effective_table(events)}
        self.assertEqual((table["user_gate"].category, table["user_gate"].severity),
                         ("ACTION_REQUIRED", "HIGH"))
        self.assertEqual((table["lane_blocked"].category, table["lane_blocked"].severity),
                         ("BLOCKED", "CRITICAL"))
        self.assertFalse(table["usage_released"].enabled)
        self.assertFalse(table["usage_reservation_expired"].enabled)
        self.assertTrue(table["step_done"].enabled)

    def test_the_events_mapping_is_validated_and_stored_clean(self) -> None:
        _write(self.path, {"notifications": {"events": {
            "kinds": {"state": {"enabled": False, "severity": "high", "_what": "x"}},
            "events": {"user_gate": {"category": "blocked"}},
            "_help": "ignored silently"}}})
        loaded, err = self.stderr_of(settings.load, self.path)
        self.assertEqual(err, "")
        self.assertEqual(loaded.values["notifications.events"], {
            "kinds": {"state": {"enabled": False, "severity": "HIGH"}},
            "events": {"user_gate": {"category": "BLOCKED"}}})

    def test_orchestrator_wait_validates_in_a_settings_file(self) -> None:
        _write(self.path, {"notifications": {"events": {"events": {"orchestrator_wait": {"enabled": False}}}}})
        loaded, err = self.stderr_of(settings.load, self.path)
        self.assertEqual(err, "")
        self.assertEqual(loaded.values["notifications.events"]["events"], {"orchestrator_wait": {"enabled": False}})

    def test_a_bad_category_severity_or_enabled_refuses_and_leaves_the_file(self) -> None:
        for events, path in (
            ({"events": {"user_gate": {"category": "LOUD"}}}, "events.user_gate.category"),
            ({"kinds": {"gate": {"severity": "URGENT"}}}, "kinds.gate.severity"),
            ({"kinds": {"gate": {"enabled": "yes"}}}, "kinds.gate.enabled"),
            ({"events": {"user_gate": 5}}, "events.user_gate"),
            ({"kinds": []}, "kinds"),
        ):
            with self.subTest(path=path):
                _write(self.path, {"notifications": {"events": events}})
                before = self.path.read_bytes()
                with self.assertRaises(SettingsError) as ctx:
                    settings.fill(self.path)
                self.assertEqual(ctx.exception.evidence["key"], f"notifications.events.{path}")
                code, _out, _err = _main(["--settings", str(self.path), "settings", "show"])
                self.assertEqual(code, cli.EXIT_FAIL_CLOSED)
                self.assertEqual(self.path.read_bytes(), before)
        _write(self.path, {"notifications": {"events": 5}})
        with self.assertRaises(SettingsError) as ctx:
            settings.load(self.path)
        self.assertEqual(ctx.exception.evidence["key"], "notifications.events")

    def test_an_unknown_name_is_ignored_with_one_warning_and_clean_removes_it(self) -> None:
        _write(self.path, {"notifications": {"events": {
            "kinds": {"loud": {"enabled": False}, "gate": {"enabled": False, "volume": 3}},
            "events": {"nonsense": {"enabled": False}, "user.gate": {}},
            "extra": 1}}})
        loaded, err = self.stderr_of(settings.load, self.path)
        self.assertEqual(err.count("warning:"), 1)
        for name in ("kinds.loud", "kinds.gate.volume", "events.nonsense", "events.user.gate", "extra"):
            self.assertIn(f"notifications.events.{name}", err)
        self.assertEqual(loaded.values["notifications.events"]["kinds"], {"gate": {"enabled": False}})
        _loaded, err = self.stderr_of(settings.load, self.path)
        self.assertEqual(err, "")
        settings._warned.clear()
        _loaded, removed = settings.clean(self.path)
        self.assertEqual(len(removed), 5)
        data = _read(self.path)
        self.assertEqual(data["notifications"]["events"], {"kinds": {"gate": {"enabled": False}}, "events": {}})
        settings._warned.clear()
        _loaded, err = self.stderr_of(settings.load, self.path)
        self.assertEqual(err, "")

    def test_a_generation_4_file_is_filled_and_an_older_release_leaves_it_alone(self) -> None:
        old = _defaults_file(V1_TABLE[:-1] + V2_ROWS + V4_ROWS + V1_TABLE[-1:], 4)
        old["run"]["max_steps"] = 7
        del old["_defaults_written"]["run.max_steps"]
        _write(self.path, old)
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["_table_generation"], 18)
        self.assertEqual(data["run"]["max_steps"], 7)
        self.assertEqual(data["notifications"]["timeout_seconds"], 5)
        before = self.path.read_bytes()
        old_table = tuple(row for row in settings.TABLE if not row.key.startswith(("notifications.", "reviewer.", "review.")))
        with _release(old_table, 4):
            loaded, err = self.stderr_of(settings.load, self.path)
            self.assertIn("unknown key(s) notifications, review, reviewer;", err)
            self.assertIn("table generation 18", err)
            self.assertEqual(settings.resolve(loaded)["run.max_steps"], 7)
            with self.assertRaises(SettingsError):
                settings.clean(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_show_lists_the_rows(self) -> None:
        _write(self.path, {"notifications": {"timeout_seconds": 9}})
        code, out, _err = _main(["--settings", str(self.path), "--json", "settings", "show"])
        self.assertEqual(code, 0)
        shown = json.loads(out)
        self.assertEqual(shown["values"]["notifications.timeout_seconds"], 9)
        self.assertEqual(shown["sources"]["notifications.timeout_seconds"], "file")
        self.assertEqual(shown["values"]["notifications.events"], {"kinds": {}, "events": {}})


class TwoReleasesTest(_TempSettings):
    """Two patched tables standing in for releases N and N+1 share one
    file in alternation (A.4, A.5)."""

    def test_n_plus_1_moves_the_untouched_value_and_n_never_moves_it_back(self) -> None:
        with _release(settings.TABLE, settings.TABLE_GENERATION):
            settings.fill(self.path)
        self.assertEqual(_read(self.path)["run"]["max_steps"], 20)
        with _release(_NEXT_TABLE, _NEXT_GENERATION):
            settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["run"]["max_steps"], 25)
        self.assertEqual(data["_defaults_written"]["run.max_steps"], {"value": 25, "generation": _NEXT_GENERATION})
        self.assertEqual(data["worker"]["new_knob"], 5)
        self.assertEqual(data["_table_generation"], _NEXT_GENERATION)
        after_next = self.path.read_bytes()
        with _release(settings.TABLE, settings.TABLE_GENERATION):
            loaded, err = self.stderr_of(settings.fill, self.path)
            self.assertEqual(self.path.read_bytes(), after_next)
            self.assertEqual(settings.resolve(loaded)["run.max_steps"], 25)
            self.assertIn("worker.new_knob", err)
            self.assertIn("newer Controller release", err)
            with self.assertRaises(SettingsError):
                settings.clean(self.path)
        self.assertEqual(self.path.read_bytes(), after_next)
        with _release(_NEXT_TABLE, _NEXT_GENERATION):
            loaded, err = self.stderr_of(settings.fill, self.path)
            self.assertEqual(err, "")
            self.assertEqual(settings.resolve(loaded)["worker.new_knob"], 5)

    def test_a_value_the_operator_set_is_never_moved(self) -> None:
        with _release(settings.TABLE, settings.TABLE_GENERATION):
            settings.fill(self.path)
        data = _read(self.path)
        data["run"]["max_steps"] = 50
        _write(self.path, data)
        with _release(_NEXT_TABLE, _NEXT_GENERATION):
            settings.fill(self.path)
        self.assertEqual(_read(self.path)["run"]["max_steps"], 50)

    def test_a_value_reset_to_the_old_default_by_hand_is_untouched_only_by_its_record(self) -> None:
        """An operator who sets the value back to the recorded default is
        indistinguishable from one who never touched it: the record decides
        (A.4's first condition)."""
        with _release(settings.TABLE, settings.TABLE_GENERATION):
            settings.fill(self.path)
        data = _read(self.path)
        del data["_defaults_written"]["run.max_steps"]
        _write(self.path, data)
        with _release(_NEXT_TABLE, _NEXT_GENERATION):
            settings.fill(self.path)
        self.assertEqual(_read(self.path)["run"]["max_steps"], 20)


class SharedRoutingTest(_TempSettings):
    """Release N+1 adds a role; the shared file's routing section carries
    it, a known role's extra field and a new key under ``routing``
    (R4-003, MPR6-O1)."""

    def _shared_file(self) -> None:
        with _release(_NEXT_TABLE, _NEXT_GENERATION, _NEXT_ROLES):
            settings.fill(self.path)
        data = _read(self.path)
        data["routing"] = {
            "default": {"effort": "high"},
            "roles": {"new-role": {"model": "m-new"}, "review-plan": {"model": "m-review", "temperature": "hot"}},
            "budgets": {"daily": 3},
        }
        _write(self.path, data)

    def test_release_n_ignores_what_it_does_not_know_and_routes_the_rest(self) -> None:
        self._shared_file()
        before = self.path.read_bytes()
        with _release(settings.TABLE, settings.TABLE_GENERATION):
            code, out, err = _main(["--settings", str(self.path), "settings", "show"])
            self.assertEqual(code, 0)
            self.assertEqual(err.count("warning:"), 1)
            for dotted in ("routing.roles.new-role", "routing.roles.review-plan.temperature", "routing.budgets",
                           "worker.new_knob"):
                self.assertIn(dotted, err)
            self.assertIn('routing = {"default": {"effort": "high"}, "roles": {"review-plan": {"model": "m-review"}}} '
                          '(file)', out)
            loaded = settings.load(self.path)
            route = routing.resolve_route("review-plan", config=loaded.routing_config)
            self.assertEqual((route.model, route.model_source), ("m-review", "config-role"))
            self.assertEqual((route.effort, route.effort_source), ("high", "config-default"))
            # N's fill leaves the section alone; N's clean refuses and keeps it.
            settings.fill(self.path)
            self.assertEqual(self.path.read_bytes(), before)
            with self.assertRaises(SettingsError):
                settings.clean(self.path)
            self.assertEqual(self.path.read_bytes(), before)
        with _release(_NEXT_TABLE, _NEXT_GENERATION, _NEXT_ROLES):
            loaded, _err = self.stderr_of(settings.load, self.path)
            route = routing.resolve_route("new-role", config=loaded.routing_config)
            self.assertEqual((route.model, route.model_source), ("m-new", "config-role"))

    def test_a_file_filled_by_this_release_is_readable_by_a_1_6_0_shaped_release(self) -> None:
        """orchestration-protocol-v1 C.3: this release's table generation
        (3) and its two protocol roles, read by a release that has neither
        (generation 2, the nine roles of ``V1_ROLES`` before the change)."""
        old_roles = routing.ROLES - {"prepare-functional-review", "apply-functional-review"}
        settings.fill(self.path)
        data = _read(self.path)
        self.assertEqual(data["_table_generation"], 18)
        data["routing"]["roles"] = {"apply-functional-review": {"model": "m-fix"}, "review-plan": {"model": "m-rp"}}
        _write(self.path, data)
        before = self.path.read_bytes()
        with _release(settings.TABLE, 2, old_roles):
            loaded, err = self.stderr_of(settings.load, self.path)
            self.assertIn("routing.roles.apply-functional-review", err)
            self.assertIn("table generation 18", err)
            route = routing.resolve_route("review-plan", config=loaded.routing_config)
            self.assertEqual((route.model, route.model_source), ("m-rp", "config-role"))
            settings.fill(self.path)
            self.assertEqual(self.path.read_bytes(), before)
            with self.assertRaises(SettingsError):
                settings.clean(self.path)
            self.assertEqual(self.path.read_bytes(), before)
        loaded, _err = self.stderr_of(settings.load, self.path)
        route = routing.resolve_route("apply-functional-review", config=loaded.routing_config)
        self.assertEqual((route.model, route.model_source), ("m-fix", "config-role"))

    def test_release_n_still_refuses_what_is_malformed(self) -> None:
        for routing_section, key in (
            ({"roles": {"review-plan": {"model": "-bad"}}}, "routing.roles.review-plan.model"),
            ({"roles": "all"}, "routing.roles"),
        ):
            with self.subTest(key=key):
                _write(self.path, {"routing": routing_section})
                code, _out, err = _main(["--settings", str(self.path), "settings", "show"])
                self.assertEqual(code, cli.EXIT_FAIL_CLOSED)
                self.assertIn(key, err)

    def test_routing_config_with_the_same_unknown_role_still_refuses(self) -> None:
        config = self.dir / "routing.json"
        _write(config, {"schema_version": 1, "roles": {"new-role": {"model": "m"}}})
        with self.assertRaises(RoutingConfigError) as ctx:
            routing.load_routing_config(config)
        self.assertIn("unknown role(s) ['new-role']", ctx.exception.message)
        code, _out, err = _main(["--settings", str(self.path), "--routing-config", str(config), "settings", "show"])
        self.assertEqual(code, cli.EXIT_FAIL_CLOSED)
        self.assertIn("the routing config", err)


class RoutingSectionTest(_TempSettings):
    def test_a_default_filled_file_loads_with_no_warning_and_routes_as_none(self) -> None:
        settings.fill(self.path)
        settings._warned.clear()
        loaded, err = self.stderr_of(settings.load, self.path)
        self.assertEqual(err, "")
        for role in routing.ROLES:
            with self.subTest(role=role):
                self.assertEqual(routing.resolve_route(role, config=loaded.routing_config),
                                 routing.resolve_route(role))

    def test_a_known_role_resolves_the_same_through_either_source(self) -> None:
        section = {"default": {"model": "m-default"}, "roles": {"review-plan": {"effort": "low"}}}
        _write(self.path, {"routing": section})
        from_settings = settings.load(self.path).routing_config
        from_file = routing.parse_routing_config(json.dumps({"schema_version": 1, **section}), path="<cfg>")
        for role in routing.ROLES:
            with self.subTest(role=role):
                self.assertEqual(routing.resolve_route(role, config=from_settings),
                                 routing.resolve_route(role, config=from_file))

    def test_routing_config_replaces_the_section_whole(self) -> None:
        _write(self.path, {"routing": {"default": {"model": "from-settings"}}})
        config = self.dir / "routing.json"
        _write(config, {"schema_version": 1, "roles": {"review-plan": {"effort": "low"}}})
        code, out, _err = _main(["--json", "--settings", str(self.path), "--routing-config", str(config),
                                 "settings", "show"])
        self.assertEqual(code, 0)
        shown = json.loads(out)
        self.assertEqual(shown["values"]["routing"], {"default": {}, "roles": {"review-plan": {"effort": "low"}}})
        self.assertEqual(shown["sources"]["routing"], "cli")

    def test_the_validator_s_two_modes(self) -> None:
        data = {"default": {"model": "m", "x": 1}, "roles": {"nope": {}}, "extra": 1}
        config, ignored = routing.validate_routing_mapping(
            data, path="p", where="routing.", require_schema_version=False, unknown="ignore")
        self.assertEqual(ignored, ["routing.extra", "routing.default.x", "routing.roles.nope"])
        self.assertEqual(dict(config.default), {"model": "m"})
        self.assertEqual(dict(config.roles), {})
        with self.assertRaises(RoutingConfigError):
            routing.validate_routing_mapping({"schema_version": 1, **data}, path="p")


class ShowAndPathTest(_TempSettings):
    def test_path(self) -> None:
        code, out, _err = _main(["--settings", str(self.path), "settings", "path"])
        self.assertEqual((code, out), (0, f"{self.path}\n"))
        code, out, _err = _main(["--json", "--settings", str(self.path), "settings", "path"])
        self.assertEqual(json.loads(out), {"path": str(self.path)})
        with mock.patch.dict(os.environ, {"WORKFLOW_CONTROLLER_SETTINGS": str(self.path)}):
            code, out, _err = _main(["settings", "path"])
        self.assertEqual(out, f"{self.path}\n")
        self.assertFalse(self.path.exists())

    def test_show_names_each_source_and_writes_nothing(self) -> None:
        _write(self.path, {"run": {"max_steps": 7}})
        before = self.path.read_bytes()
        code, out, _err = _main(["--timeout", "120", "--settings", str(self.path), "settings", "show"])
        self.assertEqual(code, 0)
        self.assertIn(f"settings file: {self.path}\n", out)
        self.assertIn("run.max_steps = 7 (file)", out)
        self.assertIn("worker.timeout_seconds = 120 (cli)", out)
        self.assertIn("follow.heartbeat_seconds = 30 (default)", out)
        self.assertIn('routing = {"default": {}, "roles": {}} (default)', out)
        self.assertEqual(self.path.read_bytes(), before)
        code, out, _err = _main(["--json", "--settings", str(self.path), "settings", "show"])
        shown = json.loads(out)
        self.assertEqual(shown["values"]["run.max_steps"], 7)
        self.assertEqual(shown["sources"]["run.max_steps"], "file")
        self.assertEqual(shown["sha256"], hashlib.sha256(before).hexdigest())
        self.assertTrue(shown["exists"])

    def test_show_of_a_missing_file_does_not_create_it(self) -> None:
        code, out, _err = _main(["--settings", str(self.path), "settings", "show"])
        self.assertEqual(code, 0)
        self.assertIn("(not created yet)", out)
        self.assertFalse(self.path.parent.exists())


def _python(code: str, *, env: dict | None = None) -> subprocess.Popen:
    prelude = f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); from pathlib import Path\n"
    return subprocess.Popen([sys.executable, "-c", prelude + code], cwd=REPO_ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _finish(test: unittest.TestCase, proc: subprocess.Popen) -> str:
    out, err = proc.communicate(timeout=60)
    test.assertEqual(proc.returncode, 0, err)
    return out


#: How long a test holds the lock so a child process reaches it first.
_LOCK_HOLD_SECONDS = 0.5


class LockTest(_TempSettings):
    """I4: the whole read-modify-write runs under the lock, re-reading
    the file's bytes there."""

    def test_concurrent_fills_leave_one_valid_file(self) -> None:
        procs = [_python(f"from controller import settings; settings.fill(Path({str(self.path)!r}))")
                 for _ in range(4)]
        for proc in procs:
            _finish(self, proc)
        self.assertEqual(_read(self.path), _defaults_file())
        self.assertEqual([p.name for p in self.path.parent.iterdir() if p.name.endswith(".tmp")], [])

    def _under_held_lock(self, child_code: str, edit) -> None:
        settings.fill(self.path)
        with runtime.settings_lock(self.path):
            proc = _python(child_code)
            time.sleep(_LOCK_HOLD_SECONDS)
            data = _read(self.path)
            edit(data)
            runtime.write_settings_atomically(self.path, data)
        _finish(self, proc)

    def test_the_fill_re_reads_under_the_lock(self) -> None:
        def edit(data: dict) -> None:
            data["run"]["max_steps"] = 7
            del data["follow"]["replay_events"]
            del data["_defaults_written"]["follow.replay_events"]

        self._under_held_lock(f"from controller import settings; settings.fill(Path({str(self.path)!r}))", edit)
        data = _read(self.path)
        self.assertEqual(data["run"]["max_steps"], 7)
        self.assertEqual(data["follow"]["replay_events"], 20)

    def test_clean_re_reads_under_the_lock(self) -> None:
        def edit(data: dict) -> None:
            data["run"]["max_steps"] = 7
            data["late"] = 1

        self._under_held_lock(f"from controller import settings; settings.clean(Path({str(self.path)!r}))", edit)
        data = _read(self.path)
        self.assertEqual(data["run"]["max_steps"], 7)
        self.assertNotIn("late", data)

    def test_clean_racing_a_fill_keeps_both_changes(self) -> None:
        data = _defaults_file()
        del data["follow"]["replay_events"]
        del data["_defaults_written"]["follow.replay_events"]
        data["bogus"] = 1
        _write(self.path, data)
        with runtime.settings_lock(self.path):
            fill = _python(f"from controller import settings; settings.fill(Path({str(self.path)!r}))")
            clean = _python(f"from controller import settings; settings.clean(Path({str(self.path)!r}))")
            time.sleep(_LOCK_HOLD_SECONDS)
        _finish(self, fill)
        _finish(self, clean)
        self.assertEqual(_read(self.path), _defaults_file())


class IsolationTest(unittest.TestCase):
    """I5: every test process runs with ``XDG_CONFIG_HOME`` redirected and
    ``WORKFLOW_CONTROLLER_SETTINGS`` removed (``tests/__init__.py``)."""

    def test_this_process_is_isolated(self) -> None:
        self.assertEqual(os.environ.get("XDG_CONFIG_HOME"), tests.ISOLATED_XDG_CONFIG_HOME)
        self.assertNotIn("WORKFLOW_CONTROLLER_SETTINGS", os.environ)
        resolved = settings.resolve_path()
        self.assertTrue(resolved.is_relative_to(tests.ISOLATED_XDG_CONFIG_HOME))
        self.assertNotEqual(resolved, settings.resolve_path(None, env={}, home=Path.home()))

    def _child_env(self, sentinel: Path, parent_xdg: Path) -> dict:
        env = dict(os.environ)
        env["WORKFLOW_CONTROLLER_SETTINGS"] = str(sentinel)
        env["XDG_CONFIG_HOME"] = str(parent_xdg)
        return env

    def test_the_operator_s_file_and_a_sentinel_are_never_touched(self) -> None:
        """A child test process started with ``WORKFLOW_CONTROLLER_SETTINGS``
        naming a sentinel and ``XDG_CONFIG_HOME`` naming a parent directory
        fills, shows and cleans its settings with an audit hook that fails
        on any open of the operator's file, its directory's files or the
        sentinel. The sentinel holds invalid JSON, so reading it would
        refuse, and its bytes stay the same; a missing sentinel stays
        missing."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            real_dir = Path.home() / ".config" / "workflow-controller"
            for index, sentinel_bytes in enumerate((b"{not json", None)):
                sentinel = tmp_path / f"sentinel-{index}" / "settings.json"
                if sentinel_bytes is not None:
                    _write(sentinel, sentinel_bytes)
                parent_xdg = tmp_path / "parent-xdg"
                parent_xdg.mkdir(exist_ok=True)
                code = (
                    "import os, tests\n"
                    f"watched = ({str(real_dir)!r}, {str(sentinel.parent)!r}, {str(parent_xdg)!r})\n"
                    "def hook(event, args):\n"
                    "    if event == 'open' and isinstance(args[0], (str, bytes, os.PathLike)):\n"
                    "        name = os.fsdecode(args[0])\n"
                    "        if any(name == w or name.startswith(w + os.sep) for w in watched):\n"
                    "            os.write(2, ('touched ' + name).encode()); os._exit(3)\n"
                    "sys.addaudithook(hook)\n"
                    "from controller import cli, settings\n"
                    "assert cli.main(['settings', 'clean']) == 0\n"
                    "assert cli.main(['settings', 'show']) == 0\n"
                    "settings.fill(settings.resolve_path())\n"
                    "print(settings.resolve_path())\n"
                )
                with self.subTest(sentinel_exists=sentinel_bytes is not None):
                    out = _finish(self, _python(code, env=self._child_env(sentinel, parent_xdg)))
                    printed = Path(out.strip().splitlines()[-1])
                    self.assertTrue(printed.name == "settings.json" and
                                    "workflow-controller-tests-config-" in str(printed), printed)
                    self.assertFalse(printed.exists())  # the child's own temporary directory is gone
                    if sentinel_bytes is None:
                        self.assertFalse(sentinel.exists())
                    else:
                        self.assertEqual(sentinel.read_bytes(), sentinel_bytes)
                    self.assertEqual(list(parent_xdg.iterdir()), [])

    def test_a_direct_unittest_run_is_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "sentinel.json"
            parent_xdg = Path(tmp) / "xdg"
            parent_xdg.mkdir()
            proc = subprocess.run(
                [sys.executable, "-m", "unittest", "tests.test_settings.IsolationTest.test_this_process_is_isolated"],
                cwd=REPO_ROOT, env=self._child_env(sentinel, parent_xdg), capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(sentinel.exists())
            self.assertEqual(list(parent_xdg.iterdir()), [])


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# CP2 (Design B): the process-wide leaf values.
# ---------------------------------------------------------------------------


def _completed(argv, *, stdout=b"", returncode=0):
    return subprocess.CompletedProcess(list(argv), returncode, stdout=stdout, stderr=b"")


class ProcessDefaultsTest(unittest.TestCase):
    """The four leaf settings with no options path are process-wide values
    each leaf module reads at call time (LPR5-002): a runner or forge built
    before :func:`settings.apply_process_defaults` still applies the value
    set later, and the module constant stays the built-in default."""

    def setUp(self) -> None:
        self.enterContext(settings.process_defaults({}))

    def _run_timeouts(self, module, call) -> list:
        seen = []

        def run(argv, **kwargs):
            seen.append(kwargs.get("timeout"))
            return _completed(argv)

        with mock.patch.object(module.subprocess, "run", run):
            call()
        return seen

    def test_git_seconds_reaches_the_runner_built_at_import_and_a_forge_built_before(self) -> None:
        from controller import forge, gitrepo
        built_before = forge.GhForge("owner/name")
        calls = (lambda: gitrepo._DEFAULT_RUNNER(["git", "--version"]),
                 lambda: built_before._runner(["gh", "--version"]))
        self.assertEqual(self._run_timeouts(gitrepo, lambda: [call() for call in calls]), [600, 600])
        with settings.process_defaults({"timeouts.git_seconds": 75}):
            self.assertEqual(self._run_timeouts(gitrepo, lambda: [call() for call in calls]), [75, 75])
        # An explicit `timeout=` keeps its meaning.
        explicit = gitrepo.subprocess_runner(timeout=5)
        with settings.process_defaults({"timeouts.git_seconds": 75}):
            self.assertEqual(self._run_timeouts(gitrepo, lambda: explicit(["git", "--version"])), [5])

    def test_pr_list_limit_reaches_gh_pr_list(self) -> None:
        from controller import forge
        argvs = []

        def runner(argv):
            argvs.append(list(argv))
            return _completed(argv, stdout=b"[]")

        built_before = forge.GhForge("owner/name", runner=runner)
        with settings.process_defaults({"forge.pr_list_limit": 123}):
            self.assertEqual(built_before.list_prs("feature"), [])
        built_before.list_prs("feature")
        limits = [argv[argv.index("--limit") + 1] for argv in argvs]
        self.assertEqual(limits, ["123", "200"])

    def test_release_command_seconds_reaches_the_policy_commands(self) -> None:
        from controller import release_txn
        call = lambda: release_txn.run_command(["true"], {}, Path("."))  # noqa: E731
        with settings.process_defaults({"timeouts.release_command_seconds": 90}):
            self.assertEqual(self._run_timeouts(release_txn, call), [90])
        self.assertEqual(self._run_timeouts(release_txn, call), [1800])

    def test_workflow_query_seconds_reaches_the_query(self) -> None:
        from types import SimpleNamespace

        from controller import workflow_contract
        seen = []

        def execute(private_dir, sources, script, args, *, root, timeout, context, real_index,
                    executable_handoff=False):
            seen.append(timeout)
            self.assertFalse(real_index)
            return _completed(["query"])

        contract = SimpleNamespace(release="2.6.0", query_script_sha256="0" * 64)
        query = lambda: workflow_contract._run_query(  # noqa: E731
            Path("."), contract, workflow_contract.STATE_SCRIPT, [], query="q", work_item_id="w")
        with mock.patch.object(workflow_contract, "_verified_sources", return_value={}), \
                mock.patch.object(workflow_contract, "_copy_and_execute", execute):
            with settings.process_defaults({"timeouts.workflow_query_seconds": 45}):
                query()
            query()
        self.assertEqual(seen, [45, 120.0])

    def test_process_defaults_restores_what_was_there(self) -> None:
        from controller import gitrepo
        with settings.process_defaults({"timeouts.git_seconds": 31}):
            with settings.process_defaults({"timeouts.git_seconds": 32}):
                self.assertEqual(gitrepo.timeout_seconds(), 32)
            self.assertEqual(gitrepo.timeout_seconds(), 31)
        self.assertEqual(gitrepo.timeout_seconds(), gitrepo.DEFAULT_TIMEOUT_SECONDS)

    def test_apply_process_defaults_has_one_production_caller(self) -> None:
        """``cli._apply_settings`` is the only production call, and ``cli``'s
        ``main`` path (``_dispatch``) its only caller -- once per invocation,
        before any thread starts (the ``--follow`` renderer starts in
        dispatch)."""
        import ast
        calls: dict[str, list[tuple[str, str]]] = {"apply_process_defaults": [], "_apply_settings": []}
        for path in sorted((REPO_ROOT / "controller").glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for function in ast.walk(tree):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(function):
                    if isinstance(node, ast.Call):
                        func = node.func
                        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                        if name in calls:
                            calls[name].append((path.name, function.name))
        self.assertEqual(calls["apply_process_defaults"], [("cli.py", "_apply_settings")])
        self.assertEqual({site for site in calls["_apply_settings"]}, {("cli.py", "_dispatch")})

    def test_main_applies_the_files_values(self) -> None:
        from controller import forge, gitrepo, release_txn, workflow_contract
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(tmp) / "settings.json"
        _write(path, {"timeouts": {"git_seconds": 61, "release_command_seconds": 62,
                                   "workflow_query_seconds": 63}, "forge": {"pr_list_limit": 64}})
        repo = fixtures.build_target_git_repo(Path(tmp) / "repo")
        code, out, err = _main(["--runtime-dir", str(Path(tmp) / "runtime"), "--settings", str(path),
                                "follow", str(repo)])
        self.assertEqual(code, 0, err)
        self.assertEqual((gitrepo.timeout_seconds(), release_txn.command_timeout_seconds(),
                          workflow_contract.query_timeout_seconds(), forge.pr_list_limit()), (61, 62, 63, 64))
        # `follow` is read-only: the file was loaded, never filled.
        self.assertNotIn("_defaults_written", _read(path))
