#!/usr/bin/env python3
"""The Controller's GitHub Actions workflows, as a model. Stdlib only.

The tests are stdlib-only and cannot parse YAML, so the workflows live
here as Python data and are rendered by a small deterministic emitter.
``ci.yml`` is the one entry point that runs on its own; it calls the
reusable validation (``tests.yml``) and, on ``main`` after a successful
validation, the reusable build and publication (``build-publish.yml``):

- ``tests.yml`` (``workflow_call``, and ``workflow_dispatch`` for a
  manual run) is the single definition of the
  required validation: ``changes`` decides, from the pull request's changed
  paths, whether it touches anything but documentation
  (``tools/ci_changes.py``), ``docs-tests`` runs the documentation test
  modules through the shared ``python-tests.yml`` workflow of
  ``RodrigoFAbreu/action-workflows``, ``docs`` runs ``tools/check_docs.py``
  after it on every event, ``plan`` computes a duration-balanced plan over the
  Controller suite and the frozen conformance suites
  (``tools/run_tests.py``, over ``tools/test_shards.py``), ``tests`` runs
  one matrix job per planned shard, ``tests-result`` aggregates them and
  proves every planned test ran exactly once, and ``package`` builds and
  checks the wheel. A pull request that changes only documentation skips
  ``plan`` and ``tests``; ``tests-result`` then succeeds only when ``changes``
  and ``docs`` did, and fails closed otherwise;
- ``ci.yml`` runs on every pull request, every push to ``main`` and on
  ``workflow_dispatch``. It calls ``tests.yml`` (``reuse`` first, on
  ``main`` under ``CI_MAIN_REUSE=on``), runs the two after-merge checks
  after it except on a pull request, and on ``main`` calls
  ``build-publish.yml`` once ``validate`` succeeded, handing it the results,
  so that the revision is validated once;
- ``build-publish.yml`` (``workflow_call``, and ``workflow_dispatch`` for a
  manual publication) classifies the trunk commit with
  ``tools/release.py classify`` and, when a release is due or resumable,
  builds, verifies and publishes it as one release transaction. Called, it
  trusts its caller's results; dispatched, it has none, so it classifies
  and builds nothing (a manual publication is a ``ci.yml`` dispatch from
  ``main``). ``build``
  receives the classified version as ``RELEASE_VERSION``, and its ``build``
  and ``verify`` command lines are 1.3.0's, so a ``RESUME`` target carrying
  1.3.0's tooling still builds;
- ``pr-title.yml`` checks every pull request's title against the committed
  policy (``tools/release.py check-title``): the title becomes the squash
  commit's subject, and its Conventional Commit type decides the release;
- ``main-reuse-report.yml`` logs the report-only reuse decision on a push
  to ``main``.

A ``v*`` tag push triggers nothing: the release transaction creates the tag,
after validation.

``--write`` renders every file in ``WORKFLOWS`` under ``.github/workflows/`` and
removes the retired ``release.yml`` and ``main.yml``; ``--check`` exits ``1`` naming every committed
file that differs from the render, and a retired file that still exists. The
committed YAML is what GitHub runs, so ``--check`` passing means GitHub runs
exactly the model ``tests.test_ci_workflows`` asserts on.

Emitter rules: mappings keep insertion order, lists become block sequences,
multi-line strings become ``|`` literal blocks, and a string is emitted bare
only when ``SAFE_SCALAR_RE`` accepts it and it is not a YAML 1.1 reserved word.
Every other string is JSON-quoted, which is valid YAML double-quoted style.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_test_shards():
    """``tools/test_shards.py``, whichever way this file was loaded (as a
    script, or by path from a test)."""
    name = "test_shards"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("test_shards.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


test_shards = _load_test_shards()

WORKFLOWS_DIR = Path(".github") / "workflows"

#: A string emitted bare: a leading letter or underscore, then only characters
#: that can never start a YAML indicator, comment or mapping value mid-scalar.
SAFE_SCALAR_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_./@-]*")
#: Plain scalars YAML 1.1 (PyYAML, and GitHub's own ``on`` key history) would
#: read as a boolean or null rather than a string.
RESERVED_SCALARS = frozenset({
    "y", "n", "yes", "no", "on", "off", "true", "false", "null",
})

PYTHON_VERSION = "3.12"
RUNNER = "ubuntu-latest"

#: The most runners one run may hold at once, the managed conformance job, the
#: ``PR title`` check and the main reuse report included (CI3 D4, D5; the owner's
#: CI standard). ``tests/test_ci_workflows.py`` proves it from the generated
#: models, for every event and every ``CI_MAIN_REUSE`` mode.
RUNNER_LIMIT = 6
#: The shard matrix's ``max-parallel``: the owner's option B (CI3 O1) leaves
#: room for the conformance job, ``PR title`` and the one docs/package lane
#: beside the shards. ``tools/test_shards.py``'s ``CI_MAX_SHARDS`` plans no more
#: shards than this; a test ties the two numbers, the model does not import it.
TEST_MAX_PARALLEL = 3

#: Every action outside ``tests.yml`` uses (``ci.yml``'s ``reuse`` and
#: ``after-merge-*`` jobs, ``build-publish.yml``'s jobs, ``pr-title.yml``'s
#: ``title`` job and the report), pinned to the full commit
#: its tag named when the retired ``release.yml`` first read it (``git ls-remote
#: https://github.com/actions/<repo>``; each is a lightweight tag, so the
#: listed object is the commit). ``tests.yml`` keeps the major tag, as
#: the workflows before it did (ADR 0002).
ACTION_PINS = {
    "actions/checkout": ("11d5960a326750d5838078e36cf38b85af677262", "v4"),
    "actions/setup-python": ("a26af69be951a213d495a4c3e4e4022e16d87065", "v5"),
    "actions/upload-artifact": ("ea165f8d65b6e75b540449e92b4886f43607fa02", "v4"),
    "actions/download-artifact": ("d3f86a106a0bac45b974a628896c90dbdf5c8093", "v4"),
}

#: What ``$GITHUB_SHA`` holds for the runs ``build-publish.yml`` classifies.
GITHUB_SHA_NOTE = (
    "GitHub documents GITHUB_SHA for a push event as the \"Tip commit pushed to the ref\" "
    "(https://docs.github.com/en/actions/reference/workflows-and-actions/"
    "events-that-trigger-workflows#push), and for workflow_dispatch as the last commit on "
    "the dispatched ref. release-plan peels it with git rev-parse \"$GITHUB_SHA^{commit}\" "
    "regardless, a no-op for a commit."
)
#: How ``controller/forge.py``'s ``create_release`` (``gh release create``)
#: publishes assets.
GH_RELEASE_CREATE_NOTE = (
    "gh release create with asset arguments creates the release as a draft, uploads "
    "the assets and then publishes it (gh manual: \"separate API calls are made to "
    "create the release as a draft, upload the assets, and then publish the release\"; "
    "https://cli.github.com/manual/gh_release_create, and draftWhileUploading in "
    "https://github.com/cli/cli/blob/trunk/pkg/cmd/release/create/create.go), so the "
    "single-command form is compatible with immutable releases and no gh release edit "
    "is needed. An interrupted upload leaves that draft behind, which the next run resumes."
)

#: The ``tests.*`` modules the ``package`` job runs against the built wheel,
#: read from ``tools/test_shards.py``'s CI placement (which also keeps them,
#: and the one exclusion, out of the ``tests`` matrix).
PACKAGE_TEST_MODULES = tuple(module for module, (where, _) in test_shards.CI_PLACEMENT.items()
                             if where == test_shards.PACKAGE)

#: The ``tests.*`` modules run after the merge, one job each
#: (``after-merge-<check>`` on the pushed commit, ``release-target-<check>`` on
#: the commit a release publishes when that is an ancestor), keyed by the job's
#: check name. The release waits for them; ``tools/test_shards.py``'s CI
#: placement keeps them out of the ``tests`` matrix.
MAIN_TEST_MODULES = {
    "determinism": "tests.test_catalogue_determinism",
    "mutations": "tests.test_scenarios_negative",
}
assert set(MAIN_TEST_MODULES.values()) == {module for module, (where, _) in
                                           test_shards.CI_PLACEMENT.items()
                                           if where == test_shards.MAIN}

#: How many legs each after-merge check runs in (CI2d D4/D5): ``main-check``
#: plans the module into that many shards and each leg runs one, so a matrix of
#: legs is one job id (``needs.<id>.result`` is ``success`` only when every leg
#: succeeded) and the release gate and ``build-publish.yml``'s inputs are
#: unchanged. The mutation check is planned over ``--shard I --of N`` like any
#: module; the determinism check is split by catalogue part instead (CI2h): its
#: two legs are two generated classes, each running both passes of one part, and
#: ``main-check`` places them on different shards (``tests.test_catalogue_determinism``
#: ``LEGS`` equals the count here, and a test proves it). Four runners for the two
#: checks, so the six-runner peak of a push to ``main`` is unchanged.
MAIN_CHECK_LEGS = {"determinism": 2, "mutations": 2}
assert set(MAIN_CHECK_LEGS) == set(MAIN_TEST_MODULES)

#: The ``tests`` jobs' planning inputs. ``plan`` and every shard job pass
#: exactly these, so a digest match proves they computed the same plan.
PLANNING_ARGS = "--profile ci --ci-placement"
PLAN_FILE = "plan.json"
PLAN_ARTIFACT = "test-plan"
RESULTS_DIR = "results"
RESULTS_ARTIFACT_PREFIX = "results-"
RUN_ATTEMPT = "${{ github.run_attempt }}"
#: Each attempt's artifacts get their own names, so a re-run of failed jobs
#: never competes with the attempt it re-ran for one name (download-artifact
#: keeps one artifact per name, the highest id, not the latest upload).
RESULTS_ARTIFACT = RESULTS_ARTIFACT_PREFIX + "${{ matrix.shard }}-attempt-" + RUN_ATTEMPT
TIMINGS_ARTIFACT = "timings-ci-attempt-" + RUN_ATTEMPT
#: ``tests-result`` downloads every results artifact of every attempt, each
#: into its own ``<SHARDS_DIR>/<artifact name>/``, and writes the plan and
#: the records it selected, flat, to ``SELECTED_DIR`` for ``TIMINGS_ARTIFACT``.
SHARDS_DIR = f"{RESULTS_DIR}/shards"
SELECTED_DIR = f"{RESULTS_DIR}/selected"
PLAN_JOB_OUTPUTS = ("shards", "count", "digest")

#: The ``docs`` job's check: the offline link, anchor and command check.
DOCS_GATE = "python3 tools/check_docs.py"

#: The shared workflows this repository calls (``RodrigoFAbreu/action-workflows``,
#: on its ``main`` branch, as the owner's standard asks). A shared test
#: workflow checks out the calling repository itself and is configured
#: through structured inputs only.
SHARED_WORKFLOWS = "RodrigoFAbreu/action-workflows/.github/workflows"
SHARED_PYTHON_TESTS = f"{SHARED_WORKFLOWS}/python-tests.yml@main"
#: The test modules that read the real documentation and backlog files,
#: run by ``docs-tests`` through the shared ``python-tests.yml``. Its generic
#: ``unittest discover`` preserves their semantics: both are plain stdlib
#: modules that need no install (they import ``controller`` from the
#: checkout and forbid every subprocess). The shared workflow takes one file
#: pattern, so ``DOCS_TEST_PATTERN`` must select exactly these files under
#: ``tests/`` (a test checks it against the tree).
DOCS_TEST_MODULES = ("tests.test_backlog", "tests.test_docs")
DOCS_TEST_PATTERN = "test_[bd][ao]c*.py"

#: ``tests.yml``'s only input: the id of a pull request run whose recorded
#: results ``tests-result`` re-verifies instead of the shards running.
#: Empty (the default, and every pull request) runs the shards.
REUSE_INPUT = "tests-from-run"
RUN_SHARDS = f"inputs.{REUSE_INPUT} == ''"
REUSE_RESULTS = f"inputs.{REUSE_INPUT} != ''"
#: The ``changes`` job's one output: ``true`` unless the pull request changes
#: only documentation (``tools/ci_changes.py``). Every job and step the
#: documentation-only mode skips carries this condition.
CODE_OUTPUT = "code"
CHANGES_CODE_OUTPUT = f"needs.changes.outputs.{CODE_OUTPUT}"
IS_CODE = f"{CHANGES_CODE_OUTPUT} == 'true'"
#: The recorded tree, written next to the plan and the shard records.
TREE_FILE = "tree.txt"
#: Where ``tests-result`` puts the reused run's timings artifact.
REUSED_DIR = "reused"
#: ``ci.yml``'s ``reuse`` job: the switch, its work files and its output.
REUSE_VARIABLE = "CI_MAIN_REUSE"
REUSE_WORK_DIR = "reuse"
REUSE_FACTS = f"{REUSE_WORK_DIR}/facts.json"
REUSE_PLAN = f"{REUSE_WORK_DIR}/plan.json"
REUSE_RECORDED_DIR = f"{REUSE_WORK_DIR}/recorded"
REUSE_PERMISSIONS = {"actions": "read", "contents": "read", "pull-requests": "read"}
#: What a job that calls ``tests.yml`` grants it: ``tests-result`` reads
#: another run's artifact when it reuses results (a called workflow can only
#: narrow its caller's permissions, so every caller grants it).
VALIDATE_CALL_PERMISSIONS = {"contents": "read", "actions": "read"}

DIST_DIR = "dist"
ARTIFACT_NAME = "dist"


def _pipx_smoke(version: str) -> str:
    """Install the built wheel with pipx and require ``--version``'s first
    line to be ``workflow-controller <version>`` (``version`` is shell text)."""
    return "\n".join([
        f"pipx install {DIST_DIR}/*.whl",
        f'expected="workflow-controller {version}"',
        'actual="$(workflow-controller --version)"',
        "actual=\"${actual%%$'\\n'*}\"",
        'if [ "$actual" != "$expected" ]; then',
        '  echo "workflow-controller --version line 1 is \'$actual\', expected \'$expected\'" >&2',
        "  exit 1",
        "fi",
    ])


#: ``validate``'s smoke test: the local build's version.
PIPX_SMOKE = _pipx_smoke("$(python3 tools/release.py version)")

#: Lifts the AppArmor restriction on unprivileged user namespaces that
#: ubuntu-latest sets; the existence guard lets an image without it pass.
ALLOW_USERNS = ("if [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]; then "
                "sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0; fi")
#: ``build-publish.yml``'s ``build`` job's smoke test: the version ``release-plan``
#: classified, which the job receives as ``RELEASE_VERSION``. Under
#: ``version_change`` that is the committed version, and a ``RESUME`` target
#: carrying 1.3.0's tooling builds exactly it.
RELEASE_PIPX_SMOKE = _pipx_smoke("$RELEASE_VERSION")


class Pinned:
    """A ``uses:`` value pinned to a commit, rendered with its tag as a
    trailing comment: ``actions/checkout@<sha> # v4``."""

    def __init__(self, action: str) -> None:
        self.action = action
        self.sha, self.tag = ACTION_PINS[action]

    def __str__(self) -> str:
        return f"{self.action}@{self.sha}"


# ---------------------------------------------------------------------------
# Emitter
# ---------------------------------------------------------------------------

def scalar(value: object) -> str:
    """One scalar as YAML text (never a multi-line string)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Pinned):
        return f"{value} # {value.tag}"
    if isinstance(value, str):
        if SAFE_SCALAR_RE.fullmatch(value) and value.lower() not in RESERVED_SCALARS:
            return value
        return json.dumps(value)
    raise TypeError(f"cannot emit {type(value).__name__} {value!r}")


def _literal_block(text: str, indent: str) -> list[str]:
    if text.endswith("\n") or text.startswith((" ", "\t")):
        raise ValueError(f"multi-line string must not start with a blank or end with a newline: {text!r}")
    lines = text.split("\n")
    if any(line != line.rstrip() for line in lines):
        raise ValueError(f"multi-line string has trailing whitespace: {text!r}")
    return [f"{indent}{line}" if line else "" for line in lines]


def _is_block(value: object) -> bool:
    return (isinstance(value, dict) and bool(value)) or (isinstance(value, list) and bool(value))


def _emit_value(key_prefix: str, value: object, indent: str) -> list[str]:
    """``key_prefix`` is ``"<key>:"`` or ``"-"`` already indented."""
    if isinstance(value, str) and "\n" in value:
        return [f"{key_prefix} |", *_literal_block(value, indent + "  ")]
    if isinstance(value, dict) and not value:
        return [f"{key_prefix} {{}}"]
    if isinstance(value, list) and not value:
        return [f"{key_prefix} []"]
    if value is None and key_prefix.endswith(":"):
        return [key_prefix]
    if _is_block(value):
        if key_prefix.endswith("-"):
            return _emit_sequence_item(key_prefix, value, indent)
        return [key_prefix, *_emit_block(value, indent + "  ")]
    return [f"{key_prefix} {scalar(value)}"]


def _emit_sequence_item(dash: str, value: object, indent: str) -> list[str]:
    # A mapping or sequence as a list item starts on the dash line.
    inner = _emit_block(value, indent + "  ")
    first = inner[0][len(indent) + 2:]
    return [f"{dash} {first}", *inner[1:]]


def _emit_block(value: object, indent: str) -> list[str]:
    lines: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"mapping key {key!r} is not a string")
            lines.extend(_emit_value(f"{indent}{scalar(key)}:", item, indent))
    elif isinstance(value, list):
        for item in value:
            lines.extend(_emit_value(f"{indent}-", item, indent))
    else:
        raise TypeError(f"top level must be a mapping or a sequence, not {type(value).__name__}")
    return lines


def emit(value: object, header: str = "") -> str:
    """``value`` (a mapping or a sequence) as a YAML document, preceded by
    ``header`` as ``#`` comment lines."""
    comments = [f"# {line}".rstrip() for line in header.split("\n")] if header else []
    return "\n".join([*comments, *_emit_block(value, "")]) + "\n"


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

def _checkout(pinned: bool, fetch_depth: int | None = None, *, ref: str | None = None,
              fetch_tags: bool = False, persist_credentials: bool = False) -> dict:
    """A checkout step. Only the job that pushes a tag (``publish``) keeps
    the token in the checkout's Git configuration."""
    step: dict = {"uses": Pinned("actions/checkout") if pinned else "actions/checkout@v4"}
    options: dict = {}
    if ref is not None:
        options["ref"] = ref
    if fetch_depth is not None:
        options["fetch-depth"] = fetch_depth
    if fetch_tags:
        options["fetch-tags"] = True
    if not persist_credentials:
        options["persist-credentials"] = False
    if options:
        step["with"] = options
    return step


def _setup_python(pinned: bool) -> dict:
    return {"uses": Pinned("actions/setup-python") if pinned else "actions/setup-python@v5",
            "with": {"python-version": PYTHON_VERSION}}


def _install_editable() -> dict:
    # The shard jobs' import environment; plan discovers the tests in the same one.
    return {"name": "install (editable)", "run": "pip install -e ."}


def tests_workflow() -> dict:
    read = {"contents": "read"}
    packaged = " ".join(PACKAGE_TEST_MODULES)
    exec_shard = (f"python3 tools/run_tests.py exec-shard {PLANNING_ARGS} "
                  "--shard ${{ matrix.shard }} --expect-digest ${{ needs.plan.outputs.digest }} "
                  f"--results-dir {RESULTS_DIR} --run-attempt {RUN_ATTEMPT}")
    return {
        "name": "Tests",
        # workflow_dispatch has no inputs: a manual run never reuses another
        # run's results, and inputs.tests-from-run is then null, which
        # compares equal to '' (GitHub coerces both to 0), so the shards run.
        "on": {"workflow_call": {"inputs": {REUSE_INPUT: {
            "description": "Id of a pull request run to reuse the results of; empty runs the shards.",
            "type": "string", "required": False, "default": ""}},
                         # What ``changes`` decided, for a caller that must know whether
                         # the shards ran (ci.yml hands it to build-publish.yml).
                         "outputs": {CODE_OUTPUT: {
                             "description": "true unless the run was documentation-only: "
                                            "the shards ran (or were reused).",
                             "value": f"${{{{ jobs.changes.outputs.{CODE_OUTPUT} }}}}"}}},
               "workflow_dispatch": None},
        "jobs": {
            # Detection is a job, never a workflow-level paths filter: the
            # required check is tests-result, and a skipped workflow would
            # leave it pending forever. Full history, for HEAD^1 of the merge ref.
            "changes": {
                "runs-on": RUNNER,
                "permissions": read,
                "outputs": {CODE_OUTPUT: f"${{{{ steps.detect.outputs.{CODE_OUTPUT} }}}}"},
                "steps": [
                    _checkout(pinned=False, fetch_depth=0),
                    _setup_python(pinned=False),
                    {"name": "detect", "id": "detect", "run": "python3 tools/ci_changes.py detect"},
                ],
            },
            # The documentation test modules, through the shared generic
            # Python test workflow (it checks out this repository itself).
            "docs-tests": {
                "permissions": read,
                "uses": SHARED_PYTHON_TESTS,
                "with": {"python-version": PYTHON_VERSION, "test-directory": "tests",
                         "top-level-directory": ".", "test-pattern": DOCS_TEST_PATTERN},
            },
            # The documentation gate, on every event: what a skipped shard
            # run must not lose. Separate from changes so a documentation
            # failure never hides the shards' feedback on a code pull request.
            # It needs docs-tests, so a failed or cancelled docs-tests skips
            # it and tests-result's require (which reads docs) fails closed.
            "docs": {
                "needs": ["docs-tests"],
                "runs-on": RUNNER,
                "permissions": read,
                "steps": [
                    _checkout(pinned=False),
                    _setup_python(pinned=False),
                    _install_editable(),
                    {"name": "documentation checks", "run": DOCS_GATE},
                ],
            },
            "plan": {
                "needs": ["changes"],
                "if": IS_CODE,
                "runs-on": RUNNER,
                "permissions": read,
                "outputs": {name: f"${{{{ steps.plan.outputs.{name} }}}}" for name in PLAN_JOB_OUTPUTS},
                "steps": [
                    _checkout(pinned=False),
                    _setup_python(pinned=False),
                    _install_editable(),
                    {"name": "plan", "id": "plan",
                     "run": f"python3 tools/run_tests.py plan {PLANNING_ARGS} "
                            f"--output {PLAN_FILE} --github-output"},
                    {"uses": "actions/upload-artifact@v4",
                     "with": {"name": PLAN_ARTIFACT, "path": PLAN_FILE}},
                ],
            },
            "tests": {
                "name": "tests (${{ matrix.shard }})",
                "needs": ["changes", "plan"],
                "if": f"{RUN_SHARDS} && {IS_CODE}",
                "runs-on": RUNNER,
                "permissions": read,
                "strategy": {"fail-fast": False, "max-parallel": TEST_MAX_PARALLEL,
                             "matrix": {"shard": "${{ fromJSON(needs.plan.outputs.shards) }}"}},
                "steps": [
                    _checkout(pinned=False),
                    _setup_python(pinned=False),
                    _install_editable(),
                    # The scenario atoms need unprivileged user namespaces, which
                    # the runner image restricts through AppArmor. Guarded, so an
                    # image without the sysctl passes unchanged; never
                    # continue-on-error, since an ignored failure is a silent pass.
                    {"name": "allow unprivileged user namespaces", "run": ALLOW_USERNS},
                    # The check that lets a documentation-only change skip the
                    # shards: they run without the documentation set, so a test
                    # that needs a path of it fails here (tools/ci_changes.py hide).
                    {"name": "hide the documentation set", "run": "python3 tools/ci_changes.py hide"},
                    {"name": "shard", "run": exec_shard},
                    {"if": "always()", "uses": "actions/upload-artifact@v4",
                     "with": {"name": RESULTS_ARTIFACT, "path": f"{RESULTS_DIR}/"}},
                ],
            },
            # Never passes vacuously: without the plan, or without a shard's
            # result, aggregate exits 2 and says which. Each shard counts its
            # latest attempt's record, and a plan or tests job of this attempt
            # that did not succeed fails it even when earlier records pass.
            "tests-result": {
                "needs": ["changes", "docs", "plan", "tests"],
                "if": "always()",
                "runs-on": RUNNER,
                # actions: read only for the download of a reused run's artifact.
                "permissions": {"contents": "read", "actions": "read"},
                "steps": [
                    _checkout(pinned=False),
                    _setup_python(pinned=False),
                    {"if": IS_CODE, "uses": "actions/download-artifact@v4", "continue-on-error": True,
                     "with": {"name": PLAN_ARTIFACT, "path": RESULTS_DIR}},
                    {"if": f"{RUN_SHARDS} && {IS_CODE}", "uses": "actions/download-artifact@v4", "continue-on-error": True,
                     "with": {"pattern": RESULTS_ARTIFACT_PREFIX + "*", "path": SHARDS_DIR}},
                    # Reuse (ci.yml on main, CI_MAIN_REUSE=on): the pull request run's
                    # records stand in for the shards, but only when its tree
                    # and plan digest equal this run's (verify fails closed),
                    # and they are re-aggregated: exactly once, all passed.
                    {"if": f"{REUSE_RESULTS} && {IS_CODE}", "uses": "actions/download-artifact@v4", "continue-on-error": True,
                     "with": {"pattern": "timings-ci-attempt-*", "path": REUSED_DIR,
                              "run-id": f"${{{{ inputs.{REUSE_INPUT} }}}}",
                              "github-token": "${{ github.token }}",
                              "repository": "${{ github.repository }}"}},
                    {"name": "verify the reused results", "id": "verify", "if": f"{REUSE_RESULTS} && {IS_CODE}",
                     "run": f"python3 tools/ci_reuse.py verify --reused-dir {REUSED_DIR} "
                            f"--plan {RESULTS_DIR}/{PLAN_FILE}"},
                    {"name": "aggregate", "if": f"{RUN_SHARDS} && {IS_CODE}",
                     "run": f"python3 tools/run_tests.py aggregate --plan {RESULTS_DIR}/{PLAN_FILE} "
                            f"--results-dir {SHARDS_DIR} --run-attempt {RUN_ATTEMPT} "
                            f"--write-selected {SELECTED_DIR} "
                            "--upstream-result plan=${{ needs.plan.result }} "
                            "--upstream-result tests=${{ needs.tests.result }} "
                            f"--plan-artifact {PLAN_ARTIFACT} "
                            f"--results-artifact-prefix {RESULTS_ARTIFACT_PREFIX}"},
                    {"name": "aggregate the reused results", "if": f"{REUSE_RESULTS} && {IS_CODE}",
                     "run": f"python3 tools/run_tests.py aggregate --plan {RESULTS_DIR}/{PLAN_FILE} "
                            "--results-dir ${{ steps.verify.outputs.selected-dir }} "
                            f"--write-selected {SELECTED_DIR} "
                            "--upstream-result plan=${{ needs.plan.result }}"},
                    # The tree these results validate, for a later reuse.
                    {"name": "record the tree", "if": f"always() && {IS_CODE}",
                     "run": f"mkdir -p {SELECTED_DIR} && "
                            f"git rev-parse 'HEAD^{{tree}}' > {SELECTED_DIR}/{TREE_FILE}"},
                    # The run's per-atom durations, for
                    # tools/run_tests.py timings merge --into tools/test_timings.json.
                    {"if": f"always() && {IS_CODE}", "uses": "actions/upload-artifact@v4",
                     "with": {"name": TIMINGS_ARTIFACT, "path": f"{SELECTED_DIR}/"}},
                    # Last, and always(): the gate failing must not skip the
                    # shard report above, and an unknown mode must fail. In the
                    # skipped mode this is the only step that decides.
                    {"name": "require the gate", "if": "always()",
                     "run": "python3 tools/ci_changes.py require "
                            "--changes ${{ needs.changes.result }} --docs ${{ needs.docs.result }} "
                            f'--code "${{{{ {CHANGES_CODE_OUTPUT} }}}}"'},
                ],
            },
            # The third job of the one docs-tests -> docs -> package lane, so
            # the three hold one runner at a time beside the shards (CI3 D4).
            # It is the required validate / package check and GitHub counts a
            # skipped required check as passing, so no predecessor's result may
            # skip it: !cancelled() runs it whatever docs ended as.
            "package": {
                "needs": ["docs"],
                "if": "!cancelled()",
                "runs-on": RUNNER,
                "permissions": read,
                "steps": [
                    _checkout(pinned=False, fetch_depth=0),
                    _setup_python(pinned=False),
                    {"name": "build prerequisite", "run": 'pip install "setuptools>=70.1"'},
                    {"name": "build wheel",
                     "run": f"python -m pip wheel --no-deps -w {DIST_DIR} ."},
                    {"name": "verify wheel",
                     "run": f"python3 tools/release.py verify-wheel {DIST_DIR}/*.whl --local "
                            '--commit "$(git rev-parse "$GITHUB_SHA^{commit}")"'},
                    {"name": "packaged runtime tests",
                     "run": f"CONTROLLER_REQUIRE_PACKAGING_TESTS=1 python -m unittest {packaged} -v"},
                    {"name": "pipx smoke test", "run": PIPX_SMOKE},
                ],
            },
        },
    }


#: The ``release-plan`` states whose target ``build`` and ``publish`` act on.
PUBLISHING_STATES = ("RELEASE_DUE", "RESUME")
#: ``release-plan``'s outputs, written by ``tools/release.py classify``.
PLAN_OUTPUTS = ("state", "version", "tag", "commit")
ON_TRUNK = "github.ref == 'refs/heads/main'"
#: ``classify`` fetches the trunk and the tags and runs ``ls-remote`` against
#: ``origin``. The repository is private and ``release-plan``'s checkout does
#: not persist its token, so that one step lends Git the job's read-only
#: ``GH_TOKEN`` through ``gh`` as a credential helper, in its own environment
#: only: nothing is written to the checkout's Git configuration.
GIT_CREDENTIAL_ENV = {
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
    "GIT_CONFIG_VALUE_0": "!gh auth git-credential",
}


def _after(*jobs: str) -> str:
    """Every job in ``jobs`` must have succeeded, explicitly. ``validate``
    has a skipped ``reuse`` ancestor whenever ``CI_MAIN_REUSE`` is not
    ``on``; the implicit ``success()`` of a job looks at its whole
    ``needs`` ancestry, so without this the release jobs would never run.
    ``!cancelled()`` is not ``always()``: a cancelled run still stops, and
    each prerequisite is still required to be ``success``."""
    return " && ".join(["!cancelled()", *(f"needs.{job}.result == 'success'" for job in jobs)])


#: ``build-publish.yml``'s inputs when ``ci.yml`` calls it: the results of
#: the caller's ``validate`` and ``after-merge-<check>`` jobs on the same
#: ``github.sha``. Empty (the default) means no caller validated anything.
#: ``workflow_dispatch`` declares no inputs, so a manual run cannot claim a
#: result: its ``inputs`` are null, which compares equal to ``''``.
VALIDATE_RESULT_INPUT = "validate-result"
#: The caller validated the revision. Every job that builds or publishes
#: requires exactly this, as a conjunct, so no input combination (null and
#: empty included) reaches them without the caller's result (CI3 D2).
VALIDATE_SUCCEEDED = f"inputs.{VALIDATE_RESULT_INPUT} == 'success'"
#: Whether the caller's validation ran the shards (``tests.yml``'s ``code``
#: output). A documentation-only push passes ``validate`` without them, so it
#: must never build or publish a release range that holds unreleased code
#: (CI2d I1): ``RELEASE_DUE`` and ``RESUME`` wait for a code push or a
#: dispatch of ``CI`` on ``main``, which is always ``code=true``.
CODE_INPUT = "code"
SHARDS_RAN = f"inputs.{CODE_INPUT} == 'true'"
VALIDATED = f"{VALIDATE_SUCCEEDED} && {SHARDS_RAN}"
#: Nothing was handed in: a direct dispatch of ``build-publish.yml``.
NO_RESULTS = f"inputs.{VALIDATE_RESULT_INPUT} != 'success'"
#: ``validate`` succeeded but ran no shard (a documentation-only push).
NO_SHARDS = f"{VALIDATE_SUCCEEDED} && inputs.{CODE_INPUT} != 'true'"


def _after_merge_ok(check: str) -> str:
    """The caller's ``after-merge-<check>`` result for the pushed commit."""
    return f"inputs.after-merge-{check} == 'success'"


def _publishing_condition() -> str:
    states = " || ".join(f"needs.release-plan.outputs.state == '{state}'"
                         for state in PUBLISHING_STATES)
    return f"{ON_TRUNK} && ({states})"


#: ``release-plan`` publishes this commit, not the pushed one: a ``RESUME``
#: targets an ancestor of ``GITHUB_SHA``.
TARGET_IS_PUSHED = "needs.release-plan.outputs.commit == github.sha"
TARGET_IS_ANCESTOR = "needs.release-plan.outputs.commit != github.sha"


#: The jobs ``build`` and ``publish`` read through ``_coverage_condition``.
CHECK_JOBS = tuple(f"release-target-{check}" for check in MAIN_TEST_MODULES)


def _coverage_condition() -> str:
    """The after-merge checks passed on the commit that is published: for each
    check, ``after-merge-<check>`` (the caller's result, or the own job's)
    when the target is the pushed commit and
    ``release-target-<check>`` when it is an ancestor. Used by ``build`` and
    ``publish`` only, because it reads the results of the ``release-target-*``
    jobs, which a job's own ``if`` must never depend on. Each result is
    compared to ``success``, so a missing, pending, failed, cancelled or
    skipped covering job, or a success for another commit, is false."""
    terms = [f"({TARGET_IS_PUSHED} && {_after_merge_ok(check)}) || "
             f"({TARGET_IS_ANCESTOR} && needs.release-target-{check}.result == 'success')"
             for check in MAIN_TEST_MODULES]
    return " && ".join(f"({term})" for term in terms)


def _main_check_job(check: str, *, release_target: bool, condition: str | None = None) -> dict:
    """``after-merge-<check>`` (the pushed commit) or ``release-target-<check>``
    (the commit ``release-plan`` selected, only when that is an ancestor and
    the run publishes). Both run ``run_tests.py main-check``, which fails when
    the module's selection is empty or short, or any test was skipped. The
    steps are the ``tests`` job's, ``ALLOW_USERNS`` included. A check with
    more than one leg (``MAIN_CHECK_LEGS``) is a matrix of ``--shard I --of N``
    runs under the same job id; a leg that fails fails the job."""
    module = MAIN_TEST_MODULES[check]
    legs = MAIN_CHECK_LEGS[check]
    command = f"python3 tools/run_tests.py main-check {module}"
    job: dict = {}
    if condition is not None:
        job["needs"] = ["validate"]
        job["if"] = condition
    if release_target:
        job.update({
            "needs": ["release-plan"],
            "if": f"{_after('release-plan')} && {VALIDATED} && {_publishing_condition()} "
                  f"&& {TARGET_IS_ANCESTOR}",
        })
    if legs > 1:
        prefix = "release-target" if release_target else "after-merge"
        job["name"] = f"{prefix}-{check} (${{{{ matrix.shard }}}})"
        job["strategy"] = {"fail-fast": False,
                           "matrix": {"shard": list(range(legs))}}
        command += f" --shard ${{{{ matrix.shard }}}} --of {legs}"
    job.update({
        "runs-on": RUNNER,
        "permissions": {"contents": "read"},
        "steps": [
            _checkout(pinned=True, fetch_depth=0,
                      ref="${{ needs.release-plan.outputs.commit }}") if release_target
            else _checkout(pinned=True),
            _setup_python(pinned=True),
            _install_editable(),
            {"name": "allow unprivileged user namespaces", "run": ALLOW_USERNS},
            {"name": check, "run": command},
        ],
    })
    return job


#: ``reuse`` (in ``ci.yml``) blocks ``validate`` and runs only for ``on``,
#: and never on a pull request (``tools/ci_reuse.py`` would find nothing).
#: ``reuse-report`` (in ``main-reuse-report.yml``, a workflow of its own so
#: that it can never hold ``ci.yml``'s serialised ``main-release`` slot)
#: runs for unset, ``report`` and unknown values (which its summary names as
#: off), and for no other. ``off`` runs neither. Actions compares strings
#: without regard to case and without trimming; ``tools/ci_reuse.py`` parses
#: the value the same way.
REUSE_ON = f"vars.{REUSE_VARIABLE} == 'on'"
NOT_PULL_REQUEST = "github.event_name != 'pull_request'"
REUSE_REPORT = f"vars.{REUSE_VARIABLE} != 'on' && vars.{REUSE_VARIABLE} != 'off'"


#: ``ci.yml``'s ``after-merge-*`` condition: not a pull request, and the
#: caller's ``validate`` succeeded.
AFTER_VALIDATE = f"{_after('validate')} && {NOT_PULL_REQUEST}"


def _reuse_job(report: bool = False) -> dict:
    """``reuse`` (``CI_MAIN_REUSE=on``): decides whether ``validate`` may
    reuse the merged pull request's CI run. With ``report`` it is
    ``reuse-report``: the same decision logged beside ``CI``, which
    nothing needs and which cannot fail ``CI``. The modes are described in
    ``tools/ci_reuse.py``."""
    have_candidate = "steps.find.outputs.candidate != ''"
    job = {
        "if": REUSE_REPORT if report else f"{REUSE_ON} && {NOT_PULL_REQUEST}",
        "runs-on": RUNNER,
        "permissions": dict(REUSE_PERMISSIONS),
        "env": {"GH_TOKEN": "${{ github.token }}",
                REUSE_VARIABLE: f"${{{{ vars.{REUSE_VARIABLE} }}}}"},
        "steps": [
            _checkout(pinned=True),
            _setup_python(pinned=True),
            {"name": "find the pull request run", "id": "find",
             "run": 'python3 tools/ci_reuse.py find --repo "$GITHUB_REPOSITORY" --sha "$GITHUB_SHA" '
                    f'--event "$GITHUB_EVENT_NAME" --ref "$GITHUB_REF" --mode "${REUSE_VARIABLE}" '
                    f"--facts {REUSE_FACTS}"},
            {"if": have_candidate, "uses": Pinned("actions/download-artifact"),
             "continue-on-error": True,
             "with": {"pattern": "timings-ci-attempt-*", "path": REUSE_RECORDED_DIR,
                      "run-id": "${{ steps.find.outputs.candidate }}",
                      "github-token": "${{ github.token }}",
                      "repository": "${{ github.repository }}"}},
            # The report must never turn a green run red: a failing install or
            # plan leaves no digest, which decide reports as "would not reuse".
            {"if": have_candidate, "continue-on-error": True, **_install_editable()},
            {"if": have_candidate, "continue-on-error": True, "name": "plan (to compare its digest)",
             "run": f"python3 tools/run_tests.py plan {PLANNING_ARGS} --output {REUSE_PLAN}"},
            {"name": "decide", "id": "decide",
             "run": f"python3 tools/ci_reuse.py decide --facts {REUSE_FACTS} "
                    f"--reused-dir {REUSE_RECORDED_DIR} --plan {REUSE_PLAN}"},
        ],
    }
    if report:
        job["continue-on-error"] = True
    else:
        job["outputs"] = {"run-id": "${{ steps.decide.outputs.run-id }}"}
    return job


TESTS_WORKFLOW = "./.github/workflows/tests.yml"
BUILD_PUBLISH_WORKFLOW = "./.github/workflows/build-publish.yml"
#: The serialised release slot: every run that can publish from ``main``
#: holds it, and never cancels another (GitHub keeps one running and one
#: pending run per group).
RELEASE_SLOT = "main-release"


def _validate_call(*, needs: list[str] | None = None, condition: str | None = None,
                   inputs: dict | None = None) -> dict:
    """A job calling ``tests.yml``, granting what its jobs may ask for."""
    job: dict = {}
    if needs is not None:
        job["needs"] = needs
    if condition is not None:
        job["if"] = condition
    job.update({"permissions": dict(VALIDATE_CALL_PERMISSIONS), "uses": TESTS_WORKFLOW})
    if inputs is not None:
        job["with"] = inputs
    return job


def build_publish_workflow() -> dict:
    """``build-publish.yml``: classify the trunk commit and, when a release
    is due or resumable, build, verify and publish it. It only builds and
    publishes: ``ci.yml`` calls it with the results of the revision's
    validation (tests.yml and the after-merge checks), and every job that
    builds or publishes requires them. Dispatched by hand it is handed
    nothing, so it classifies, names the CI dispatch that publishes, and
    runs no test job (CI3 D2, D3)."""
    classify = ('python3 tools/release.py classify '
                '--commit "$(git rev-parse "$GITHUB_SHA^{commit}")"')
    notice = ("echo '::notice::Build and publish was handed no test results, so it builds "
              "nothing. To publish, dispatch the CI workflow on main: it runs the tests and "
              "calls this workflow with their results.'")
    notice_docs = ("echo '::notice::The pushed range touches documentation only, so the shards did "
                   "not run on this commit and nothing is built or published. A release that is "
                   "due or resumable waits for the next push that alters code, or for a "
                   "dispatch of the CI workflow on main.'")
    caller_result = {"type": "string", "required": False, "default": ""}
    read = {"contents": "read"}
    return {
        "name": "Build and publish",
        "on": {
            "workflow_call": {"inputs": {
                VALIDATE_RESULT_INPUT: {
                    "description": "The caller's tests.yml result for github.sha.",
                    **caller_result},
                CODE_INPUT: {
                    "description": "The caller's tests.yml code output: true when the shards ran.",
                    **caller_result},
                **{f"after-merge-{check}": {
                    "description": f"The caller's after-merge-{check} result for github.sha.",
                    **caller_result} for check in MAIN_TEST_MODULES},
            }},
            # No inputs: a manual run cannot hand in a result, so it publishes nothing.
            "workflow_dispatch": None,
        },
        # Called, the caller holds the release slot; a group of its own here
        # cannot deadlock against it, and no self-run test job remains.
        "concurrency": {"group": "build-publish-${{ github.run_id }}",
                        "cancel-in-progress": False},
        "permissions": {"contents": "read"},
        "jobs": {
            "release-plan": {
                "if": f"!cancelled() && {ON_TRUNK}",
                "runs-on": RUNNER,
                "permissions": dict(read),
                "env": {"GH_TOKEN": "${{ github.token }}"},
                "outputs": {name: f"${{{{ steps.classify.outputs.{name} }}}}" for name in PLAN_OUTPUTS},
                "steps": [
                    _checkout(pinned=True, fetch_depth=0, fetch_tags=True),
                    _setup_python(pinned=True),
                    {"name": "classify", "id": "classify", "env": dict(GIT_CREDENTIAL_ENV), "run": classify},
                    {"name": "no test results", "if": NO_RESULTS, "run": notice},
                    {"name": "no shards ran", "if": NO_SHARDS, "run": notice_docs},
                ],
            },
            "release-target-determinism": _main_check_job("determinism", release_target=True),
            "release-target-mutations": _main_check_job("mutations", release_target=True),
            "build": {
                "needs": ["release-plan", *CHECK_JOBS],
                "if": f"!cancelled() && {VALIDATED} && needs.release-plan.result == 'success' "
                      f"&& {_publishing_condition()} && {_coverage_condition()}",
                "runs-on": RUNNER,
                "permissions": dict(read),
                # tools/release.py build and verify read it; their command
                # lines stay 1.3.0's, which a RESUME target's tooling accepts.
                "env": {"RELEASE_VERSION": "${{ needs.release-plan.outputs.version }}"},
                "steps": [
                    _checkout(pinned=True, fetch_depth=0, ref="${{ needs.release-plan.outputs.commit }}"),
                    _setup_python(pinned=True),
                    {"name": "build", "run": "python3 tools/release.py build"},
                    {"name": "verify", "run": "python3 tools/release.py verify"},
                    {"name": "pipx smoke test", "run": RELEASE_PIPX_SMOKE},
                    {"name": "checksums", "run": f"python3 tools/release.py checksums {DIST_DIR}"},
                    {"uses": Pinned("actions/upload-artifact"),
                     "with": {"name": ARTIFACT_NAME, "path": f"{DIST_DIR}/"}},
                ],
            },
            "publish": {
                "needs": ["release-plan", "build", *CHECK_JOBS],
                "if": f"!cancelled() && {VALIDATED} && needs.release-plan.result == 'success' "
                      f"&& needs.build.result == 'success' && {_publishing_condition()} "
                      f"&& {_coverage_condition()}",
                "runs-on": RUNNER,
                "permissions": {"contents": "write"},
                "env": {"GH_TOKEN": "${{ github.token }}",
                        "COMMIT": "${{ needs.release-plan.outputs.commit }}"},
                "steps": [
                    _checkout(pinned=True, fetch_depth=0, fetch_tags=True, persist_credentials=True),
                    _setup_python(pinned=True),
                    {"uses": Pinned("actions/download-artifact"),
                     "with": {"name": ARTIFACT_NAME, "path": DIST_DIR}},
                    {"name": "publish", "run": 'python3 tools/release.py publish --commit "$COMMIT"'},
                ],
            },
        },
    }


#: ``ci.yml``'s concurrency group: a pull request's runs share its ref's
#: group and a newer push cancels the older run; ``main`` (a push or a
#: dispatch) takes the release slot and never cancels; a dispatch on any
#: other ref gets a group of its own.
CI_CONCURRENCY_GROUP = ("${{ github.event_name == 'pull_request' && "
                        "format('{0}-{1}', github.workflow, github.ref) || "
                        f"{ON_TRUNK} && '{RELEASE_SLOT}' || "
                        "format('{0}-{1}', github.workflow, github.run_id) }}")


#: ``ci.yml``'s ``pull_request`` activity types: the three defaults plus
#: ``ready_for_review``, so a person who marks a Draft pull request ready gets
#: the full suite on that head at once (CI2d D3).
PR_CI_TYPES = ("opened", "synchronize", "reopened", "ready_for_review")


def ci_workflow() -> dict:
    return {
        "name": "CI",
        "on": {"pull_request": {"types": list(PR_CI_TYPES)}, "push": {"branches": ["main"]},
               "workflow_dispatch": None},
        "concurrency": {"group": CI_CONCURRENCY_GROUP,
                        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}"},
        "permissions": {"contents": "read"},
        "jobs": {
            "reuse": _reuse_job(),
            # The job id stays validate: the required checks are named
            # "validate / <job>". !cancelled(): a skipped reuse (a pull
            # request, or CI_MAIN_REUSE not on) or one that crashed leaves
            # run-id empty, so the shards run. Nothing is skipped on a doubt.
            # Forwarded only while the variable is still "on": a "Re-run failed
            # jobs" keeps a successful reuse job's old output, and must not
            # reuse again after the owner set the variable off.
            "validate": _validate_call(
                needs=["reuse"], condition="!cancelled()",
                inputs={REUSE_INPUT: f"${{{{ vars.{REUSE_VARIABLE} == 'on' && "
                                     "needs.reuse.outputs.run-id || '' }}"}),
            # The two whole-catalogue checks run on the pushed commit (not on a
            # pull request), after validate so they never share its runners
            # (CI3 D4), and are never reused; build-publish receives their
            # results (_coverage_condition). A validate that did not succeed
            # skips them, and build-publish publishes nothing then anyway.
            "after-merge-determinism": _main_check_job("determinism", release_target=False,
                                                       condition=AFTER_VALIDATE),
            "after-merge-mutations": _main_check_job("mutations", release_target=False,
                                                     condition=AFTER_VALIDATE),
            # Only on main, only after validate succeeded. It also waits for
            # the after-merge checks, whose results it needs, but does not
            # require them here: a RESUME of an ancestor is gated by that
            # ancestor's own checks instead.
            "build-publish": {
                "needs": ["validate", "after-merge-determinism", "after-merge-mutations"],
                "if": f"{_after('validate')} && {NOT_PULL_REQUEST} && {ON_TRUNK}",
                # The most build-publish.yml's jobs ask for: publish writes.
                "permissions": {"contents": "write"},
                "uses": BUILD_PUBLISH_WORKFLOW,
                "with": {VALIDATE_RESULT_INPUT: "${{ needs.validate.result }}",
                         CODE_INPUT: f"${{{{ needs.validate.outputs.{CODE_OUTPUT} }}}}",
                         **{f"after-merge-{check}": f"${{{{ needs.after-merge-{check}.result }}}}"
                            for check in MAIN_TEST_MODULES}},
            },
        },
    }


#: ``pr-title.yml``'s check context, the job's ``name``.
PR_TITLE_CHECK = "PR title"
#: The ``pull_request`` activity types that can change the title or the
#: merge ref's committed policy.
PR_TITLE_TYPES = ("opened", "edited", "reopened", "synchronize")


def pr_title_workflow() -> dict:
    # The title reaches the script only through the environment, never
    # interpolated into it. The default checkout depth is enough: only the
    # merge ref's own committed policy is read.
    return {
        "name": PR_TITLE_CHECK,
        "on": {"pull_request": {"types": list(PR_TITLE_TYPES)}},
        "permissions": {"contents": "read"},
        "jobs": {
            "title": {
                "name": PR_TITLE_CHECK,
                "runs-on": RUNNER,
                "steps": [
                    _checkout(pinned=True),
                    _setup_python(pinned=True),
                    {"name": "check title",
                     "env": {"TITLE": "${{ github.event.pull_request.title }}"},
                     "run": 'python3 tools/release.py check-title "$TITLE"'},
                ],
            },
        },
    }


def reuse_report_workflow() -> dict:
    """A workflow of its own, so that a slow report can never hold
    ``ci.yml``'s ``main-release`` concurrency slot or delay a release."""
    return {
        "name": "Main reuse report",
        "on": {"push": {"branches": ["main"]}},
        "concurrency": {"group": "main-reuse-report-${{ github.sha }}", "cancel-in-progress": False},
        "permissions": {"contents": "read"},
        "jobs": {"reuse-report": _reuse_job(report=True)},
    }


#: The scheduled refresh (CI2d D6): Monday 05:17 UTC, an off-peak minute.
TIMINGS_REFRESH_CRON = "17 5 * * 1"
#: The repository secret the push and the pull request use. A pull request opened with
#: ``github.token`` starts no ``pull_request`` workflow, so the required checks would
#: never run (``tools/timings_refresh.py``).
TIMINGS_REFRESH_SECRET = "TIMINGS_REFRESH_TOKEN"
TIMINGS_REFRESH_DIR = "timings-refresh"
TIMINGS_REFRESH_PERMISSIONS = {"contents": "read", "actions": "read"}


def timings_refresh_workflow() -> dict:
    """A workflow of its own, so that it can never hold ``ci.yml``'s ``main-release``
    slot. Schedule and dispatch only: no ``pull_request`` trigger, so a fork cannot
    reach it. Listing runs and downloading their artifacts use ``github.token`` (which
    holds ``actions: read``); the secret reaches only the step that pushes and opens the
    pull request."""
    tool = "python3 tools/timings_refresh.py"
    changed = "steps.change.outputs.changed == 'true'"
    return {
        "name": "Timings refresh",
        "on": {"schedule": [{"cron": TIMINGS_REFRESH_CRON}], "workflow_dispatch": {}},
        "concurrency": {"group": "timings-refresh", "cancel-in-progress": False},
        "permissions": dict(TIMINGS_REFRESH_PERMISSIONS),
        "jobs": {
            "refresh": {
                "name": "refresh the shard timings",
                "runs-on": RUNNER,
                "steps": [
                    _checkout(pinned=True),
                    _setup_python(pinned=True),
                    _install_editable(),
                    {"name": "collect the shard records of recent pull-request runs",
                     "id": "collect",
                     "env": {"GH_TOKEN": "${{ github.token }}"},
                     "run": f'{tool} collect --repo "$GITHUB_REPOSITORY" --output-dir {TIMINGS_REFRESH_DIR}'},
                    {"name": "merge them into the committed timings",
                     "id": "change",
                     "if": "steps.collect.outputs.count != '0'",
                     "run": f"{tool} plan-change --dirs-file {TIMINGS_REFRESH_DIR}/dirs.txt "
                            "--output tools/test_timings.json"},
                    {"name": "check the merged timings against the staleness ratchet",
                     "if": changed,
                     "run": "python3 tools/run_tests.py tests.test_test_shards"},
                    {"name": "push the branch and open or update the pull request",
                     "if": changed,
                     "env": {TIMINGS_REFRESH_SECRET: "${{ secrets." + TIMINGS_REFRESH_SECRET + " }}"},
                     "run": f'{tool} propose --repo "$GITHUB_REPOSITORY"'},
                ],
            },
        },
    }


_GENERATED = ("Generated by tools/ci_workflows.py -- do not edit by hand.\n"
              "Change the model there and run: python3 tools/ci_workflows.py --write")

WORKFLOWS = {
    "ci.yml": (ci_workflow,
               "The entry point: every pull request, every push to main and workflow_dispatch. It\n"
               "calls the required validation (tests.yml); except on a pull request it runs the\n"
               "two after-merge checks after it; on main, once validate succeeded, it calls\n"
               "build-publish.yml with those results, so the revision is validated once before a\n"
               "release. A pull request's newer push cancels its older run; main's runs never cancel\n"
               "one another (main-release). Milestone branches are validated through their Draft PR.\n\n"
               "Two trigger rules (tools/ci_changes.py): a push to main that changes only documentation\n"
               "skips the plan and the shards (the managed conformance job, the docs gate and the\n"
               "after-merge checks still run); a Draft pull request's shards run from the first\n"
               "review-bound head, so the acceptance gate's ci_green at the anchor commit is a real\n"
               "run, and ready_for_review starts a full run at once.\n\n"
               "reuse (read-only, never on a pull request) is switched by the repository variable\n"
               "CI_MAIN_REUSE. on: reuse runs first and validate skips the shards when the recorded\n"
               "tree and plan digest match. Any other value: reuse does not run and validate starts\n"
               "at once. The report-only mode is the separate workflow main-reuse-report.yml. See\n"
               "docs/guide/ci-and-releases.md.\n\n"
               "after-merge-determinism and after-merge-mutations run the two whole-catalogue scenario\n"
               "checks on the pushed commit (tools/run_tests.py main-check), each in two legs under one\n"
               "job id, once validate succeeded, so they never share its runners; they are never reused.\n"
               "Every action outside validate is pinned to a full commit SHA."),
    "tests.yml": (tests_workflow,
                     "The required validation, called by ci.yml, or dispatched by hand. Its input\n"
                     "tests-from-run is empty except when ci.yml reuses a pull request run on main\n"
                     "(CI_MAIN_REUSE=on); then the shards are skipped and tests-result re-verifies that\n"
                     "run's recorded results. A pull request or a push to main that changes only\n"
                     "documentation, and a Draft pull request before its first review-bound head\n"
                     "(tools/ci_changes.py), skips plan and tests; the docs-tests and docs jobs run on every\n"
                     "event and tests-result requires docs, which needs docs-tests. docs-tests is the\n"
                     "shared python-tests.yml of RodrigoFAbreu/action-workflows. The tests job removes the\n"
                     "documentation set from its checkout (tools/ci_changes.py hide) before it runs a shard,\n"
                     "so a shard that passes proves no test it ran needs those files."),
    "build-publish.yml": (build_publish_workflow,
                          "Build and publication: classify the trunk commit and, when a release is due or\n"
                          "resumable, build, verify and publish it as one release transaction\n"
                          "(tools/release.py over controller/release_txn.py). Called by ci.yml on main after\n"
                          "its validate succeeded, with the validate and after-merge results for the same\n"
                          "commit, so nothing is validated twice. It runs no test of the pushed commit and\n"
                          "orchestrates none: build and publish require the caller's validate result. Dispatched\n"
                          "by hand (no inputs) it classifies, names the CI dispatch that publishes, and builds\n"
                          "nothing. Every action is pinned to a full commit SHA; publish is the only job that\n"
                          "can write.\n\n"
                          "build and publish also need the after-merge checks of the commit being published: the\n"
                          "caller's after-merge results when it is the pushed commit, otherwise release-target-*,\n"
                          "the one test run left here, on the ancestor release-plan picked (only inside a run the\n"
                          "caller validated).\n\n"
                          + GITHUB_SHA_NOTE + "\n\n" + GH_RELEASE_CREATE_NOTE),
    "main-reuse-report.yml": (reuse_report_workflow,
                              "Report-only reuse (CI_MAIN_REUSE unset, report or an unknown value): logs, in\n"
                              "its job summary, whether the merged pull request's CI run could have stood in\n"
                              "for main's shards. A workflow apart from ci.yml: nothing waits for it, it does\n"
                              "not share main-release's concurrency group, and it cannot fail CI. Read-only;\n"
                              "the logic is tools/ci_reuse.py, shared with ci.yml's reuse job."),
    "timings-refresh.yml": (timings_refresh_workflow,
                            "Weekly (and by hand) refresh of tools/test_timings.json from the shard records\n"
                            "of recent pull-request runs (tools/timings_refresh.py): collect, merge, run the\n"
                            "staleness ratchet on the merged file, then push the branch ci/timings-refresh\n"
                            "and open or update the one pull request. A workflow apart from ci.yml, so it\n"
                            "can never hold main-release's slot; schedule and dispatch only, so a fork\n"
                            "cannot reach it. The run listing and artifact download use github.token with\n"
                            "actions: read; the push and the pull request use the repository secret\n"
                            "TIMINGS_REFRESH_TOKEN, because a pull request opened with github.token starts\n"
                            "no pull_request workflow and its required checks would never run. Without the\n"
                            "secret the job fails with a message naming it."),
    "pr-title.yml": (pr_title_workflow,
                     "Checks every pull request's title against the policy committed on its merge ref\n"
                     "(tools/release.py check-title). The title becomes the squash commit's subject,\n"
                     "whose Conventional Commit type decides the release. The title is passed through\n"
                     "the environment only. The job's name is the required check context."),
}
#: Workflow files the model once rendered and no longer does. ``--write``
#: removes them and ``--check`` fails while one exists: the tag-triggered
#: ``release.yml`` would otherwise keep publishing on a hand-pushed ``v*`` tag,
#: and ``main.yml`` (the trunk run before ``ci.yml`` became the one entry
#: point) would validate and release every push to ``main`` a second time;
#: ``validate.yml`` is the reusable workflow's old file name (now ``tests.yml``).
RETIRED_WORKFLOWS = ("release.yml", "main.yml", "validate.yml")


def _wrap(text: str, width: int = 96) -> str:
    out: list[str] = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split(" "):
            if line and len(line) + 1 + len(word) > width:
                out.append(line)
                line = word
            else:
                line = f"{line} {word}" if line else word
        out.append(line)
    return "\n".join(out)


def render() -> dict[str, str]:
    """``{file name: rendered text}`` for every workflow in the model."""
    return {name: emit(build(), _wrap(f"{_GENERATED}\n\n{description}"))
            for name, (build, description) in WORKFLOWS.items()}


def check(root: Path = REPO_ROOT) -> list[str]:
    """The workflow files under ``root`` that differ from the render, then
    every retired workflow file that still exists."""
    mismatched = []
    for name, text in render().items():
        path = root / WORKFLOWS_DIR / name
        try:
            committed = path.read_bytes()
        except OSError:
            committed = None
        if committed != text.encode("utf-8"):
            mismatched.append(str(WORKFLOWS_DIR / name))
    for name in RETIRED_WORKFLOWS:
        if (root / WORKFLOWS_DIR / name).exists():
            mismatched.append(str(WORKFLOWS_DIR / name))
    return mismatched


def write(root: Path = REPO_ROOT) -> None:
    for name, text in render().items():
        path = root / WORKFLOWS_DIR / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    for name in RETIRED_WORKFLOWS:
        (root / WORKFLOWS_DIR / name).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="render the workflow files")
    mode.add_argument("--check", action="store_true", help="fail if a committed file differs")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.write:
        write(args.root)
        return 0
    mismatched = check(args.root)
    for path in mismatched:
        print(f"{path} differs from the model or is retired; run python3 tools/ci_workflows.py --write",
              file=sys.stderr)
    return 1 if mismatched else 0


if __name__ == "__main__":
    sys.exit(main())
