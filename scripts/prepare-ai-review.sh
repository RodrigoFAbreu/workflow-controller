#!/usr/bin/env bash
# state_writer: false
# This script reads docs/ai-workflow/WORKFLOW_STATE.json (to cross-check
# that record_bundle_generation already advanced reviewed_implementation_head
# before regenerating a bundle) but never writes it -- the declaration
# above is about publication, not about reference.
# Build a review bundle under .ai-review/<work-item-id>/current/ (or the
# flat .ai-review/current/ compatibility path for a non-plan stage with no
# work-item-id given) and archive it. See docs/ai-workflow/REVIEW_PROTOCOL.md.
#
# Usage: scripts/prepare-ai-review.sh <base-sha> <stage> [work-item-id]
#   stage: plan | implementation | post-fix | functional-review
#   work-item-id: REQUIRED for stage "plan" (D-Fingerprint-Generalization,
#     OPUS-R27-003) -- never resolved from the live active_work_item_id for
#     this stage, since MANIFEST.md's identity binding depends on it.
#     Optional for every other stage: omitted -> the flat .ai-review/current/
#     compatibility layout; given -> .ai-review/<work-item-id>/current/
#     (WF5's relayout, D-Bundle-Manifest).
set -euo pipefail
# Which programs and which `GIT_*` variables this script and what it starts use: the
# rule of `run_program` (`workflow_forge.py`), written here in bash alone, because
# `git` and `python3` are looked up by it too. A program comes from an absolute
# folder of PATH outside every checkout of this repository, and the working
# directory decides which repository Git reads.

# The physical path of the folder $1.
physical() { (unset CDPATH; cd -P -- "$1" 2> /dev/null && pwd -P); }

# The path in the small Git file $1 after the prefix $2; a relative one starts at the file's folder.
named_in() {
  local line=""
  [[ -f "$1" ]] || return 1
  IFS= read -r line < "$1" || [[ -n "$line" ]] || return 1
  line=${line%$'\r'}
  [[ "$line" == "$2"?* ]] || return 1
  line=${line#"$2"}
  [[ "$line" == /* ]] || line=${1%/*}/$line
  printf '%s\n' "$line"
}

set +f # the names of the linked worktrees below are a pattern
CHECKOUTS=()
# A repository in the home folder does not take the programs below it away.
add_checkout() {
  [[ "${HOME:-}" == /* && "$1" -ef "$HOME" ]] || CHECKOUTS+=("$1")
}

find_checkouts() {
  local top git_dir common file checkout
  top=$(pwd -P)
  while :; do
    if [[ -e "$top/.git" || -L "$top/.git" ]]; then
      add_checkout "${top:-/}"
      git_dir=$top/.git
      [[ ! -f "$git_dir" ]] || git_dir=$(named_in "$git_dir" "gitdir: ") || git_dir=""
      if [[ -n "$git_dir" ]] && git_dir=$(physical "$git_dir"); then
        common=$(named_in "$git_dir/commondir" "") && common=$(physical "$common") || common=$git_dir
        [[ "${common##*/}" != .git ]] || add_checkout "${common%/.git}/"
        for file in "$common"/worktrees/*/gitdir "$common"/worktrees/.[!.]*/gitdir; do
          checkout=$(named_in "$file" "") && add_checkout "${checkout%/*}"
        done
      fi
    fi
    [[ -n "$top" && "$top" != / ]] || break
    top=${top%/*}
  done
}

# Whether the physical path $1 is a checkout or below one; compared as files.
in_checkout() {
  local folder checkout
  for checkout in ${CHECKOUTS[@]+"${CHECKOUTS[@]}"}; do
    folder=$1
    while :; do
      [[ ! "${folder:-/}" -ef "$checkout" ]] || return 0
      [[ -n "$folder" && "$folder" != / ]] || break
      folder=${folder%/*}
    done
  done
  return 1
}

# Whether the folder $1 of PATH stays: neither it nor a program below leads into a checkout.
folder_stays() {
  local folder name file
  [[ "$1" == /* ]] && folder=$(physical "$1") || return 1
  ! in_checkout "$folder" || return 1
  for name in git python3 cp date diff dirname grep mkdir mktemp mv rm sed tar gzip; do
    # A link that leads nowhere is no program.
    if [[ -L "$1/$name" && -e "$1/$name" ]]; then
      # `command -p` looks in the system's own folders.
      file=$(command -p readlink -f -- "$1/$name") || return 1
      ! in_checkout "$file" || return 1
    fi
  done
}

own_path() {
  local entry kept=""
  local -a entries=()
  IFS=: read -r -d "" -a entries < <(printf '%s:\0' "$PATH") || true
  for entry in ${entries[@]+"${entries[@]}"}; do
    if folder_stays "$entry"; then
      kept=$kept${kept:+:}$entry
    fi
  done
  # An empty PATH would mean the working directory.
  PATH=${kept:-/nonexistent}
}
command -p readlink -f -- / > /dev/null 2>&1 || {
  echo "error: this script needs a readlink that knows -f (GNU coreutils, or macOS 12.3 and later)" >&2
  exit 1
}
find_checkouts
own_path

UNUSED_REPOSITORY=""
for name in "${!GIT_@}"; do
  case "$name" in
    GIT_ASKPASS | GIT_SSH | GIT_SSH_COMMAND | GIT_SSH_VARIANT | GIT_PROXY_COMMAND | GIT_TERMINAL_PROMPT) ;;
    GIT_ALLOW_PROTOCOL | GIT_PROTOCOL_FROM_USER | GIT_ATTR_NOSYSTEM | GIT_CEILING_DIRECTORIES) ;;
    GIT_DISCOVERY_ACROSS_FILESYSTEM | GIT_CONFIG_GLOBAL | GIT_CONFIG_NOSYSTEM | GIT_CONFIG_SYSTEM) ;;
    GIT_CONFIG_COUNT | GIT_CONFIG_PARAMETERS | GIT_NO_REPLACE_OBJECTS | GIT_OPTIONAL_LOCKS) ;;
    GIT_AUTHOR_* | GIT_COMMITTER_* | GIT_HTTP_* | GIT_SSL_* | GIT_PROXY_SSL_* | GIT_LFS_*) ;;
    GIT_CONFIG_KEY_* | GIT_CONFIG_VALUE_*) ;;
    GIT_INDEX_FILE) ;; # looked at below, once the repository is known
    *)
      [[ "$name" != GIT_DIR && "$name" != GIT_WORK_TREE ]] \
        || UNUSED_REPOSITORY=$UNUSED_REPOSITORY${UNUSED_REPOSITORY:+ and }$name
      unset "$name"
      ;;
  esac
done

usage() {
  echo "Usage: $0 <base-sha> <stage> [work-item-id]" >&2
  echo "  stage: plan | implementation | post-fix | functional-review" >&2
  echo "  work-item-id: required for stage 'plan'; optional otherwise" >&2
  exit 1
}

if [[ $# -lt 2 || $# -gt 3 ]]; then
  usage
fi

REQUESTED_BASE_SHA=$1
BASE_SHA=$1
STAGE=$2
WORK_ITEM_ID=${3:-}

case "$STAGE" in
  plan | implementation | post-fix | functional-review) ;;
  *)
    echo "error: unknown stage '$STAGE'" >&2
    usage
    ;;
esac

if [[ "$STAGE" == "plan" && -z "$WORK_ITEM_ID" ]]; then
  echo "error: work-item-id is required for stage 'plan' (D-Fingerprint-Generalization) -- never resolved from the live active_work_item_id" >&2
  usage
fi

if [[ -n "$WORK_ITEM_ID" ]] && ! [[ "$WORK_ITEM_ID" =~ ^[a-z0-9][a-z0-9_-]{0,63}$ ]]; then
  echo "error: work-item-id '$WORK_ITEM_ID' does not match ^[a-z0-9][a-z0-9_-]{0,63}\$" >&2
  exit 1
fi

for name in git python3; do
  command -v "$name" > /dev/null || {
    echo "error: no $name in an absolute folder of PATH outside this repository" >&2
    exit 1
  }
done
REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || {
  if [[ -n "$UNUSED_REPOSITORY" ]]; then
    echo "note: no Git repository at or above $(pwd -P); $UNUSED_REPOSITORY of the environment is not used" >&2
  fi
  echo "error: not inside a git repository" >&2
  exit 1
}
if [[ -n "${GIT_INDEX_FILE+set}" ]] && ! PYTHONPATH="$REPO_ROOT/scripts" python3 -B -c '
import sys; sys.path[:] = [entry for entry in sys.path if entry]
import workflow_forge as forge
sys.exit(0 if forge.index_stays(sys.argv[1]) else 1)' "$REPO_ROOT"; then
  unset GIT_INDEX_FILE
fi
cd "$REPO_ROOT"
# Each Python program below that imports a module of the Workflow gets PYTHONPATH with
# the scripts folder alone, so it finds the module also under PYTHONSAFEPATH, and takes
# none from a PYTHONPATH of the caller. An empty entry would mean the working directory.

if ! BASE_SHA=$(git rev-parse --verify "${BASE_SHA}^{commit}" 2>/dev/null); then
  echo "error: base-sha '$REQUESTED_BASE_SHA' does not resolve to a commit" >&2
  exit 1
fi

# --- plan-stage-only: cross-check the resolved work item's own declared
# base_commit against the resolved BASE_SHA, and its WORKFLOW_STATE.json
# plan_revision mirror against its own registry's plan_revision, before
# generating any bundle content (fail-closed matrix condition 13,
# OPUS-R27-003/OPUS-R28-006; the plan-revision mirror check is
# D-Plan-Revision-Publication/WFR-65's detection half). Routed through
# fingerprint.resolve_plan_stage_metadata -- the same resolver every other
# plan-stage read in this design uses -- never a second, ad hoc metadata
# reader.
if [[ "$STAGE" == "plan" ]]; then
  PLAN_STAGE_BASE_CHECK=$(
    PYTHONPATH="$REPO_ROOT/scripts" python3 - "$WORK_ITEM_ID" "$BASE_SHA" "$REPO_ROOT" <<'PYEOF'
import sys; sys.path[:] = [entry for entry in sys.path if entry]  # no module of the working directory
import json
import sys
from pathlib import Path
import workflow_fingerprint as fingerprint

work_item_id, base_sha, repo_root = sys.argv[1], sys.argv[2], Path(sys.argv[3])
try:
    metadata = fingerprint.resolve_plan_stage_metadata(repo_root, work_item_id)
except Exception as exc:  # noqa: BLE001 -- surfaced verbatim to the operator below
    print(f"error::{type(exc).__name__}: {exc}")
    sys.exit(0)
if metadata.base_commit != base_sha:
    print(f"mismatch_base::{metadata.base_commit}")
    sys.exit(0)
state_path = repo_root / "docs" / "ai-workflow" / "WORKFLOW_STATE.json"
state = json.loads(state_path.read_text())
mirror_plan_revision = state.get("work_items", {}).get(work_item_id, {}).get("plan_revision")
if mirror_plan_revision != metadata.plan_revision:
    print(f"mismatch_revision::{mirror_plan_revision}::{metadata.plan_revision}")
    sys.exit(0)
print("ok")
PYEOF
  )
  case "$PLAN_STAGE_BASE_CHECK" in
    ok) ;;
    mismatch_base::*)
      DECLARED_BASE_COMMIT=${PLAN_STAGE_BASE_CHECK#mismatch_base::}
      echo "error: work item '$WORK_ITEM_ID' declares base_commit '$DECLARED_BASE_COMMIT', but the requested base '$REQUESTED_BASE_SHA' resolves to '$BASE_SHA' -- refusing to generate bundle content for a disagreeing base (D-Fingerprint-Generalization, fail-closed matrix condition 13)" >&2
      exit 1
      ;;
    mismatch_revision::*)
      REVISION_DETAIL=${PLAN_STAGE_BASE_CHECK#mismatch_revision::}
      MIRROR_PLAN_REVISION=${REVISION_DETAIL%%::*}
      REGISTRY_PLAN_REVISION=${REVISION_DETAIL#*::}
      echo "error: work item '$WORK_ITEM_ID' WORKFLOW_STATE.json plan_revision mirror is '$MIRROR_PLAN_REVISION', but its registry declares plan_revision '$REGISTRY_PLAN_REVISION' -- refusing to generate bundle content for a disagreeing plan-revision mirror (D-Plan-Revision-Publication, WFR-65)" >&2
      exit 1
      ;;
    error::*)
      echo "error: could not resolve work item '$WORK_ITEM_ID's plan-stage metadata: ${PLAN_STAGE_BASE_CHECK#error::}" >&2
      exit 1
      ;;
    *)
      echo "error: unexpected plan-stage base-commit/plan-revision check output: $PLAN_STAGE_BASE_CHECK" >&2
      exit 1
      ;;
  esac
fi

HEAD_SHA=$(git rev-parse HEAD)
BRANCH=$(git branch --show-current)
BRANCH=${BRANCH:-"(detached)"}

# Capture real working-tree status before any intent-to-add staging below,
# so the bundle reflects what the user's git state actually looks like.
WORKTREE_STATUS=$(git status --short)

# `git diff <base>` only reports tracked content. Temporarily mark new,
# untracked (but not gitignored) files as intent-to-add so they show up as
# additions in the diff/patch/name-status output below, then restore their
# untracked status on exit so this script has no lasting effect on git state.
# `--literal-pathspecs` on both sides (implementation review round 2, `I1`):
# an untracked file named `*.md` or `:x` is marked, and later reset, as
# exactly itself -- never as a pathspec that reaches other index entries.
mapfile -d '' -t UNTRACKED_FILES < <(git ls-files --others --exclude-standard -z -- .)
if ((${#UNTRACKED_FILES[@]} > 0)); then
  git --literal-pathspecs add -N -- "${UNTRACKED_FILES[@]}"
fi
# Plan-stage staging (workflow-2.6.0, D-Plan-Review-Bundle-Binding item 5):
# set below for STAGE=plan only. Until the closing check promotes the
# staging area into place, any exit removes it and its staging pin, leaving
# the previous current/, archive and .pin byte-identical -- no withdrawal,
# no REJECTED marker (the revised WFR-67).
STAGING_TOKEN=""
STAGING_ROOT=""
STAGING_PIN_DIR=""
STAGING_DONE=0
OUTGOING_DIR=""
cleanup() {
  if [[ -n "$STAGING_ROOT" ]] && (( ! STAGING_DONE )); then
    rm -rf -- "$STAGING_ROOT" "$STAGING_PIN_DIR"
  fi
  if [[ -n "$OUTGOING_DIR" ]]; then
    rm -rf -- "$OUTGOING_DIR"
  fi
  if ((${#UNTRACKED_FILES[@]} > 0)); then
    git --literal-pathspecs reset -- "${UNTRACKED_FILES[@]}" > /dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# --- .ai-review/<work_item_id>/ relayout, with a stated compatibility
# fallback (D-Bundle-Manifest, resolves OPUS-R6-021): a work-item-id
# argument opts into the new per-work-item layout; omitting it keeps
# writing the flat legacy layout, for any caller not yet passing one.
# For stage "plan", WORK_ITEM_ID is always non-empty here (enforced above),
# so ROOT_DIR always resolves scoped -- there is no "else" left to disagree
# with --write-manifest's own resolution below (OPUS-R26-002/OPUS-R27-003).
if [[ -n "$WORK_ITEM_ID" ]]; then
  ROOT_DIR=".ai-review/$WORK_ITEM_ID"
else
  ROOT_DIR=".ai-review"
fi
BUNDLE_DIR="$ROOT_DIR/current"
# The directory the archive is built from (its member root is always the
# literal `current`) and where AMENDMENT_DIFF.patch is written.
ARCHIVE_ROOT="$ROOT_DIR"

# --- plan-stage staging (workflow-2.6.0, D-Plan-Review-Bundle-Binding item
# 5): the plan stage assembles into $ROOT_DIR/current.staging-<token>/current/
# (a `current/` child, so the archive's member root stays the bare literal
# `current`), with its pin in $ROOT_DIR/.pin.staging-<token>/ and its archive
# and AMENDMENT_DIFF.patch inside the staging area. Nothing under the live
# current/ is written until --finalize-bundle has verified the staging
# generation and renamed it into place. Leftovers of an interrupted earlier
# generation are read by nothing and removed here. The implementation and
# post-fix stages keep 2.5.1's in-place generation, byte-for-byte.
if [[ "$STAGE" == "plan" ]]; then
  mkdir -p "$ROOT_DIR"
  for leftover in "$ROOT_DIR"/current.staging-* "$ROOT_DIR"/.pin.staging-* "$ROOT_DIR"/current.old-* "$ROOT_DIR"/.pin.old-*; do
    if [[ -e "$leftover" || -L "$leftover" ]]; then
      rm -rf -- "$leftover"
    fi
  done
  STAGING_TOKEN=$(python3 -I -c 'import secrets; print(secrets.token_hex(16))')
  STAGING_ROOT="$ROOT_DIR/current.staging-$STAGING_TOKEN"
  STAGING_PIN_DIR="$ROOT_DIR/.pin.staging-$STAGING_TOKEN"
  BUNDLE_DIR="$STAGING_ROOT/current"
  ARCHIVE_ROOT="$STAGING_ROOT"
fi
FILES_DIR="$BUNDLE_DIR/files"

# --- workflow-2.12.0 (D-Changes): the implementation stages keep the outgoing
# current/MANIFEST.md in a temporary copy, before current/ is rewritten, so
# CHANGES_SINCE_REVIEW.md can name the previous round's review_content_id. The
# plan stage reads the live current/ and .pin directly (they are untouched until
# promotion).
OUTGOING_DIR=""
if [[ ( "$STAGE" == "implementation" || "$STAGE" == "post-fix" ) && -n "$WORK_ITEM_ID" ]]; then
  OUTGOING_DIR=$(mktemp -d)
  if [[ -f "$BUNDLE_DIR/MANIFEST.md" && ! -L "$BUNDLE_DIR/MANIFEST.md" ]]; then
    cp -- "$BUNDLE_DIR/MANIFEST.md" "$OUTGOING_DIR/MANIFEST.md"
  fi
fi
mkdir -p "$FILES_DIR"

# --- generator-side stage-document binding (WFR-67, WF8c item (h) part 2):
# plan-stage-only, and must run before any other file under $BUNDLE_DIR is
# written (the `mkdir -p` above is the sole, harmless exception) --
# captures a private pinned snapshot of every plan-stage protected path and
# derives $BUNDLE_DIR/PLAN.md unconditionally from it, so PLAN.md, its
# files/ copy below, and review_content_id (computed from the same pin at
# --write-manifest time) can never independently disagree about which
# bytes they describe (OPUS-R89-001 through OPUS-R92-003).
if [[ "$STAGE" == "plan" ]]; then
  PYTHONPATH="$REPO_ROOT/scripts" python3 "$REPO_ROOT/scripts/workflow_fingerprint.py" "$BASE_SHA" \
    --work-item-id "$WORK_ITEM_ID" --derive-plan-stage-document --staging-token "$STAGING_TOKEN"
fi

# --- BEGIN early checkpoint-anchor check (workflow-2.11.0, D-Check/D-Where 2)
# Since workflow-2.13.0 (D-Sweep) the governing-version sweep runs in this same
# block, second, so a plan without anchors is refused for that cause first.
# Checks the PINNED plan and registry bytes just captured -- exactly the bytes
# PLAN.md and review_content_id describe -- so an edit between a worktree
# check and the pin cannot slip a plan without checkpoint anchors into review.
# A refusal exits 1 through `cleanup`: the staging area and staging pin are
# removed, the previous current/, archive and .pin are untouched, nothing is
# marked REJECTED and no state is written. `python3 -B` keeps __pycache__ out
# of the repository (an untracked file would change the next bundle_id). The
# governing version is read inside the function, never named here.
if [[ "$STAGE" == "plan" ]]; then
  PYTHONPATH="$REPO_ROOT/scripts" python3 -B - "$REPO_ROOT" "$WORK_ITEM_ID" "$STAGING_PIN_DIR" <<'PYEOF'
import sys; sys.path[:] = [entry for entry in sys.path if entry]  # no module of the working directory
import sys
from pathlib import Path
import workflow_state as state

repo_root, work_item_id = Path(sys.argv[1]), sys.argv[2]
try:
    state.assert_plan_checkpoint_anchors(
        repo_root, work_item_id, pin_dir=repo_root / sys.argv[3],
        allow_bound_regeneration=True,
    )
    state.assert_plan_governing_version_sweep(
        repo_root, work_item_id, pin_dir=repo_root / sys.argv[3],
        allow_bound_regeneration=True,
    )
    state.assert_plan_artifact_declaration_coverage(
        repo_root, work_item_id, pin_dir=repo_root / sys.argv[3],
        allow_bound_regeneration=True,
    )
except state._PLAN_EARLY_CHECK_ERRORS as exc:
    print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
    sys.exit(1)
PYEOF
fi
# --- END early checkpoint-anchor check

# --- round-identity preflight (GPT-R42-001, GPT-R43-001, GPT-R43-003): run
# before any other write below, never after (GPT-R43-003 -- `current/` is
# "the bundle currently under review" per REVIEW_PROTOCOL.md, not a
# scratch directory a rejected generation may leave mutated; `mkdir -p`
# above is the sole exception, a harmless no-op when the directory already
# exists). Proves two things about WORKFLOW_STATE.json's own
# work_items[work_item_id], both required by record_bundle_generation's
# contract (workflow_state.py, D-Approval-Commits' sole writer of both
# fields) before a bundle may be finalized for this head:
#
# 1. reviewed_implementation_head equals $HEAD_SHA, the exact commit this
#    generation run is for (GPT-R42-001) -- record_bundle_generation must
#    already have been called and persisted to the working tree
#    (committed or not) BEFORE this script runs, never after;
# 2. implementation_revision moved monotonically relative to the
#    PREVIOUS bundle already at $BUNDLE_DIR/MANIFEST.md, read here
#    before anything below can overwrite it (GPT-R43-001, corrected by
#    the salvage audit's ledger rows B1/B2/B3): regenerating for the
#    *same* generation head the previous manifest already named must
#    leave the revision unchanged (idempotent re-generation); at a *new*
#    generation head the revision must be either unchanged or exactly
#    one greater.
#
#    The original rule demanded "exactly one greater" at every new head.
#    That inference -- "a new generation head means a new reviewed
#    round" -- is false for both of this design's non-ordinary
#    generation modes, which exist precisely to move the generation head
#    while pinning the round: record_bundle_generation(...,
#    outcome="same_content") (WF8c (c)) and
#    /recover-implementation-provenance's own S2 commit (WF8c (b)) both
#    leave reviewed_implementation_head/implementation_revision
#    byte-identical by contract. Under the original rule neither could
#    ever publish its bundle, so both commands were unreachable end to
#    end.
#
#    The unchanged-revision case at a new head is admitted *only* when
#    check 1 above actually verified the provenance interval -- a
#    strictly stronger statement of round identity than any revision
#    delta: it proves live HEAD is exactly the current
#    Workflow-Bundle-Generation-Record commit T for the live
#    implementation_revision, that reviewed_implementation_head is
#    first-parent-reachable from T, that every non-record commit between
#    them classifies implementation-stage `excluded`, and that the
#    supersession chain is continuous. A round whose protected content
#    genuinely changed can never satisfy it
#    (ProtectedPathInProvenanceIntervalError), so nothing that the
#    original rule refused becomes reachable here.
#
#    `prev_head` is read from the previous manifest's `generation_head:`
#    line, not its `reviewed_implementation_head:` line: since the
#    salvage audit's ledger row I1 those are different values, and only
#    `generation_head` means "the commit that generation ran at" under
#    both the old and the new manifest semantics. The
#    `reviewed_implementation_head:` fallback below covers a manifest
#    predating `generation_head:` entirely, where the two were the same
#    value anyway.
#
#    A first-ever generation (no prior implementation-stage manifest to
#    compare against) skips this half, same skip condition as below.
#
# Skipped entirely for a work item with no WORKFLOW_STATE.json entry, same
# skip condition as the "record_bundle_generation" step this bundle
# generation precedes (docs/ai-workflow/REVIEW_PROTOCOL.md), and for the
# plan stage / a flat-compatibility (no work-item-id) invocation, which
# this guard does not govern.
if [[ ( "$STAGE" == "implementation" || "$STAGE" == "post-fix" ) && -n "$WORK_ITEM_ID" ]]; then
  PREV_MANIFEST="$BUNDLE_DIR/MANIFEST.md"
  PREV_HEAD=""
  PREV_REVISION=""
  if [[ -f "$PREV_MANIFEST" ]]; then
    PREV_HEAD=$(sed -n 's/^generation_head: //p' "$PREV_MANIFEST")
    if [[ -z "$PREV_HEAD" ]]; then
      # A manifest predating the generation_head: line records the same
      # value under reviewed_implementation_head: -- see the note above.
      PREV_HEAD=$(sed -n 's/^reviewed_implementation_head: //p' "$PREV_MANIFEST")
    fi
    PREV_REVISION=$(sed -n 's/^implementation_revision: //p' "$PREV_MANIFEST")
  fi

  GUARD_CHECK=$(
    PYTHONPATH="$REPO_ROOT/scripts" python3 - "$REPO_ROOT" "$WORK_ITEM_ID" "$HEAD_SHA" "$PREV_HEAD" "$PREV_REVISION" "$BASE_SHA" <<'PYEOF'
import sys; sys.path[:] = [entry for entry in sys.path if entry]  # no module of the working directory
import json
import sys
from pathlib import Path

repo_root, work_item_id, head_sha, prev_head, prev_revision, base_sha = sys.argv[1:7]
state_path = Path(repo_root) / "docs/ai-workflow/WORKFLOW_STATE.json"
state = json.loads(state_path.read_text())
work_item = state.get("work_items", {}).get(work_item_id)
if work_item is None:
    print("status: skip")
    sys.exit(0)

interval_verified = False
recorded_head = work_item.get("reviewed_implementation_head")
if recorded_head != head_sha:
    # Not bare equality -- WF8B-003's remediation (D-Commit-Provenance)
    # allows reviewed_implementation_head to lag head_sha by a bounded,
    # validated provenance interval (the dedicated Workflow-Bundle-
    # Generation-Record commit this generation's own durability write
    # creates, plus any excluded-only commits before it). Reuse the same
    # check /approve-review implementation's own gate uses, never a
    # second, independent notion of "close enough".
    sys.path.insert(0, str(Path(repo_root) / "scripts"))
    import workflow_state as ws
    interval_ok = False
    interval_reason = None
    if recorded_head:
        try:
            interval_ok = ws.implementation_provenance_interval_reachable(
                Path(repo_root), work_item, base_sha, head_sha,
            )
        except Exception:
            interval_ok = False
        if not interval_ok:
            try:
                ws.verify_implementation_provenance_interval(
                    Path(repo_root), work_item, base_sha, head_sha,
                )
            except Exception as exc:
                interval_reason = str(exc)
    if not interval_ok:
        print("status: mismatch")
        print(
            f"reason: reviewed_implementation_head {recorded_head!r} does not "
            f"match this generation's head {head_sha!r} (GPT-R42-001), and no "
            f"valid provenance interval reaches it either"
            + (f": {interval_reason}" if interval_reason else "")
        )
        sys.exit(0)
    interval_verified = True

live_revision = work_item.get("implementation_revision")
if prev_head and prev_revision:
    prev_revision_int = int(prev_revision)
    if prev_head == head_sha:
        if live_revision != prev_revision_int:
            print("status: mismatch")
            print(
                f"reason: regenerating for the same head {head_sha!r} the "
                f"previous bundle already named must leave "
                f"implementation_revision unchanged ({prev_revision_int}), "
                f"got {live_revision} (GPT-R43-001)"
            )
            sys.exit(0)
    elif live_revision == prev_revision_int:
        # A new generation head at an unchanged revision is exactly the
        # same-content republication / provenance-recovery shape (WF8c
        # (c)/(b)) -- legitimate only when check 1 above actually proved
        # the provenance interval for this head. Without that proof this
        # is an unrecorded regeneration and must still be refused.
        if not interval_verified:
            print("status: mismatch")
            print(
                f"reason: new generation head {head_sha!r} (previous bundle was "
                f"{prev_head!r}) left implementation_revision at "
                f"{prev_revision_int}, but no provenance interval was verified "
                f"for this head -- a same-content republication or provenance "
                f"recovery must first record its own "
                f"Workflow-Bundle-Generation-Record commit (GPT-R43-001)"
            )
            sys.exit(0)
    elif live_revision != prev_revision_int + 1:
        print("status: mismatch")
        print(
            f"reason: new generation head {head_sha!r} (previous bundle was "
            f"{prev_head!r}) requires implementation_revision to stay at "
            f"{prev_revision_int} (a same-content republication or provenance "
            f"recovery) or advance by exactly one to {prev_revision_int + 1} "
            f"(a fresh round), got {live_revision} (GPT-R43-001)"
        )
        sys.exit(0)
print("status: ok")
PYEOF
  )
  GUARD_STATUS=$(printf '%s\n' "$GUARD_CHECK" | sed -n 's/^status: //p')
  if [[ "$GUARD_STATUS" != "ok" && "$GUARD_STATUS" != "skip" ]]; then
    echo "error: WORKFLOW_STATE.json work_items['$WORK_ITEM_ID'] round identity does not agree with this generation (GPT-R42-001/GPT-R43-001) -- call workflow_state.record_bundle_generation(..., stage=..., head='$HEAD_SHA') and persist the result to the working tree BEFORE regenerating this bundle. No file under $BUNDLE_DIR was written by this run:" >&2
    printf '%s\n' "$GUARD_CHECK" >&2
    exit 1
  fi
fi

# --- author-written files: create empty stubs only if missing, never
# overwrite -- PLAN.md leaves this list for the plan stage (WFR-67): it was
# already derived, unconditionally, above.
#
# workflow-2.6.0 (D-Plan-Review-Bundle-Binding item 5): the plan stage
# instead copies each author file byte-for-byte into the staging bundle from
# $ROOT_DIR/plan-inputs/ (workflow_fingerprint.resolve_plan_review_inputs_dir),
# seeded read-only from the live current/ copy when plan-inputs/ has none,
# else stubbed empty -- so bundle_id covers exactly the bytes an in-place
# generation would have hashed (INV-8), and nothing writes current/.
if [[ "$STAGE" == "plan" ]]; then
  PYTHONPATH="$REPO_ROOT/scripts" python3 - "$REPO_ROOT" "$WORK_ITEM_ID" "$BUNDLE_DIR" <<'PYEOF'
import sys; sys.path[:] = [entry for entry in sys.path if entry]  # no module of the working directory
import sys
from pathlib import Path
import workflow_fingerprint as fingerprint

repo_root, work_item_id, bundle_dir = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
fingerprint.seed_plan_review_inputs(repo_root, work_item_id, repo_root / bundle_dir)
PYEOF
else
  STUB_FILES=(REVIEW_REQUEST.md IMPLEMENTATION_SUMMARY.md TEST_RESULTS.md CONTEXT_FILES.txt PLAN.md)
  for f in "${STUB_FILES[@]}"; do
    path="$BUNDLE_DIR/$f"
    if [[ ! -f "$path" ]]; then
      : > "$path"
    fi
  done
fi

# --- generated: CHANGED_FILES.txt (metadata + stat + name-status + worktree status) ---
CHANGED_FILES="$BUNDLE_DIR/CHANGED_FILES.txt"
{
  echo "branch: $BRANCH"
  echo "base: $BASE_SHA"
  echo "head: $HEAD_SHA"
  echo "stage: $STAGE"
  echo "work_item_id: ${WORK_ITEM_ID:-(none -- flat compatibility layout)}"
  echo "generated: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo
  echo "## Diff stat (base -> working tree)"
  git diff --stat "$BASE_SHA" -- .
  echo
  echo "## Changed files (name-status, base -> working tree)"
  git diff --name-status "$BASE_SHA" -- .
  echo
  echo "## Working tree status (git status --short)"
  printf '%s\n' "$WORKTREE_STATUS"
} > "$CHANGED_FILES"

# --- generated: COMMITS.txt ---
COMMITS_FILE="$BUNDLE_DIR/COMMITS.txt"
if [[ "$BASE_SHA" == "$HEAD_SHA" ]]; then
  echo "(no commits yet since base $BASE_SHA)" > "$COMMITS_FILE"
else
  git log --oneline --decorate "${BASE_SHA}..HEAD" > "$COMMITS_FILE"
fi

# --- generated: DIFF.patch ---
DIFF_FILE="$BUNDLE_DIR/DIFF.patch"
git diff "$BASE_SHA" -- . > "$DIFF_FILE"

# --- copy containment (workflow-2.29.18): a review bundle is sent to
# reviewers outside this machine, so files/ only ever holds bytes of files
# that live inside this repository, outside its .git directory, and that Git
# tracks. The helpers below are the checks the two copy loops share; a path
# that fails one is skipped with a warning naming the rule, never copied.

# True when $1 (a repository-relative path) or one of its parent
# directories is a symlink in the working tree.
path_has_symlink_component() {
  local rest=$1 prefix=""
  while [[ "$rest" == */* ]]; do
    prefix+="${rest%%/*}"
    rest=${rest#*/}
    [[ -L "$prefix" ]] && return 0
    prefix+="/"
  done
  [[ -L "$prefix$rest" ]]
}

# Prints the repository-relative real path of $1 (every symlink followed,
# from the repository root). Fails, printing the rule it broke instead, when
# that real path lies outside the repository root or inside a .git directory.
resolve_inside_repository() {
  python3 -I -c '
import os
import sys

root = os.path.realpath(sys.argv[1])
rel = os.path.relpath(os.path.realpath(os.path.join(root, sys.argv[2])), root)
if rel in (os.curdir, os.pardir) or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
    sys.stdout.write("its real path lies outside the repository")
    sys.exit(1)
if ".git" in rel.split(os.sep):
    sys.stdout.write("its real path lies inside .git")
    sys.exit(1)
sys.stdout.write(rel)
' "$REPO_ROOT" "$1"
}

# True when Git's index lists exactly the path $1 (a literal pathspec, so a
# glob character names itself). With "tracked-only", one of this run's own
# intent-to-add entries (an untracked file, marked above) does not count.
git_lists_path() {
  local listed untracked
  IFS= read -r -d '' listed < <(git --literal-pathspecs ls-files -z -- "$1" < /dev/null) || return 1
  [[ "$listed" == "$1" ]] || return 1
  if [[ "${2:-}" == "tracked-only" ]] && ((${#UNTRACKED_FILES[@]} > 0)); then
    for untracked in "${UNTRACKED_FILES[@]}"; do
      [[ "$untracked" == "$1" ]] && return 1
    done
  fi
  return 0
}

# --- generated: files/ (final copies of changed files, excluding deletions) ---
rm -rf "$FILES_DIR"
mkdir -p "$FILES_DIR"

# NUL-delimited parsing throughout (resolves OPUS-R6-019): the previous
# `IFS=$'\t' read` loop over `git diff --name-status` (no `-z`) broke on a
# path containing a newline, and mis-split under `core.quotePath` on a
# non-ASCII path. `-z` terminates every record (and, for renames, every
# field within a record) with NUL instead, which is unambiguous regardless
# of what bytes the path itself contains.
while IFS= read -r -d '' status && IFS= read -r -d '' path; do
  [[ -z "$path" ]] && continue
  if [[ "$status" == R* ]]; then
    # Renames report as "R100\0old\0new\0" under -z: consume the second
    # (new) path as an extra NUL-delimited field.
    IFS= read -r -d '' new_path
    path=$new_path
  fi
  [[ "$status" == D* ]] && continue
  # Source-proposal exclusion (WFR-16): .ai-review/source/* is never part
  # of a normal review bundle, even if a diff somehow reported one -- it
  # is gitignored and this branch is defense in depth, not the primary
  # enforcement (CONTEXT_FILES.txt below is the one an author actually
  # populates).
  case "$path" in
    .ai-review/source/*) continue ;;
  esac
  # A tracked symlink (or a path under a symlinked directory) is copied by
  # content, as before, only when it resolves to a file Git lists inside the
  # repository; `[[ -f ]]` and `cp` follow symlinks, so one pointing outside
  # the repository would otherwise copy that outside file into the bundle
  # (workflow-2.29.18). files/ never holds a symlink itself: bundle_id
  # refuses one. A path that resolves to no regular file is skipped below,
  # silently, as before.
  if [[ -f "$path" ]] && path_has_symlink_component "$path"; then
    if ! real_rel=$(resolve_inside_repository "$path"); then
      echo "warning: skipping changed path ($real_rel): $path" >&2
      continue
    fi
    if ! git_lists_path "$real_rel"; then
      echo "warning: skipping changed path (it resolves to a path Git does not track): $path" >&2
      continue
    fi
  fi
  if [[ -f "$path" ]]; then
    mkdir -p "$FILES_DIR/$(dirname -- "$path")"
    cp -- "$path" "$FILES_DIR/$path"
  fi
done < <(git diff --name-status -z "$BASE_SHA" -- .)

# --- generator-side stage-document binding, continued (WFR-67): overwrite
# any protected path's files/ copy just populated above with the pinned
# bytes captured before this run touched anything -- closing the "four of
# the five [protected] inputs stayed in [an independently-timed] window"
# gap (OPUS-R91-001) for the four protected paths PLAN.md's own derivation
# does not otherwise touch. A protected path absent from files/ (not part
# of this round's diff) is left absent.
if [[ "$STAGE" == "plan" ]]; then
  PYTHONPATH="$REPO_ROOT/scripts" python3 - "$REPO_ROOT" "$WORK_ITEM_ID" "$BUNDLE_DIR" "$STAGING_PIN_DIR" <<'PYEOF'
import sys; sys.path[:] = [entry for entry in sys.path if entry]  # no module of the working directory
import sys
from pathlib import Path
import workflow_fingerprint as fingerprint

repo_root, work_item_id, bundle_dir = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
metadata = fingerprint.resolve_plan_stage_metadata(repo_root, work_item_id)
pin_dir = repo_root / sys.argv[4]
fingerprint.refresh_files_copy_from_pin(pin_dir, bundle_dir, metadata)
PYEOF
fi

# --- copy explicitly listed context files, if any ---
CONTEXT_FILES_LIST="$BUNDLE_DIR/CONTEXT_FILES.txt"
if [[ -s "$CONTEXT_FILES_LIST" ]]; then
  while IFS= read -r ctx_path; do
    [[ -z "$ctx_path" ]] && continue
    case "$ctx_path" in
      .ai-review/source/*)
        echo "warning: skipping source-proposal path in CONTEXT_FILES.txt (WFR-16): $ctx_path" >&2
        continue
        ;;
    esac
    # Containment (workflow-2.29.18): CONTEXT_FILES.txt is written by an
    # author or an agent, so a listed path is copied only when it is a
    # normalized repository-relative path outside any .git directory, names a
    # regular file (not a symlink) that Git tracks, and its real path lies
    # inside the repository. Anything else is skipped with a warning naming
    # the rule it broke -- never copied, and never a path that would make the
    # copy write outside files/.
    ctx_refusal=""
    case "$ctx_path" in
      /*) ctx_refusal="an absolute path" ;;
      "~"*) ctx_refusal="a path starting with ~" ;;
    esac
    if [[ -z "$ctx_refusal" ]]; then
      case "/$ctx_path/" in
        */../*) ctx_refusal="a .. path component" ;;
        */.git/*) ctx_refusal="inside .git" ;;
        */./* | *//*) ctx_refusal="not a normalized repository-relative path" ;;
      esac
    fi
    if [[ -n "$ctx_refusal" ]]; then
      echo "warning: skipping context file in CONTEXT_FILES.txt ($ctx_refusal): $ctx_path" >&2
      continue
    fi
    if [[ -L "$ctx_path" ]]; then
      echo "warning: skipping context file in CONTEXT_FILES.txt (a symlink): $ctx_path" >&2
      continue
    fi
    if [[ ! -f "$ctx_path" ]]; then
      echo "warning: context file listed but not found: $ctx_path" >&2
      continue
    fi
    if ! git_lists_path "$ctx_path" tracked-only; then
      echo "warning: skipping context file in CONTEXT_FILES.txt (not a file Git tracks): $ctx_path" >&2
      continue
    fi
    if ! ctx_refusal=$(resolve_inside_repository "$ctx_path"); then
      echo "warning: skipping context file in CONTEXT_FILES.txt ($ctx_refusal): $ctx_path" >&2
      continue
    fi
    mkdir -p "$FILES_DIR/$(dirname -- "$ctx_path")"
    cp -P -- "$ctx_path" "$FILES_DIR/$ctx_path"
  done < "$CONTEXT_FILES_LIST"
fi

# --- write MANIFEST.md as this script's own final content step, before
# archiving, so the archived bundle actually contains it
# (D-Fingerprint-Generalization, OPUS-R25-012, resolves the affected-
# commands audit gap: MANIFEST.md was previously only ever produced by a
# separate, manual CLI invocation nothing forced to carry a matching
# --work-item-id). Same CLI entry point as every other invocation, not a
# reimplementation; REVIEW_REQUEST.md must already state the same
# review_content_id (OPUS-R18-005, unchanged precondition) -- this call
# does not relax it.
#
# Implementation/post-fix stages get their own implementation-stage
# manifest here too (GPT-R30-001/002): a scoped bundle (WORK_ITEM_ID
# given) previously carried no manifest of its own at these stages,
# silently reusing whatever MANIFEST.md the plan stage had already
# written to the same directory -- a stale plan-stage identity with a
# pre-implementation generation_head, bound to the plan-stage
# review_content_id rather than a digest over the reviewed implementation
# diff. --stage implementation anchors review_content_id at $HEAD_SHA
# (the final reviewed implementation HEAD, recorded as
# reviewed_implementation_head), computed fresh every run, exactly like
# the plan stage's own manifest.
#
# `MANIFEST_WRITTEN` is this run's own producer state, set only on the far
# side of a `--write-manifest` call that actually returned 0 (under
# `set -e` a failed call never reaches its assignment). The closing check
# below is gated on it, never on whether a `MANIFEST.md` file happens to
# exist under $BUNDLE_DIR -- see that block's own note for why.
MANIFEST_WRITTEN=0
if [[ "$STAGE" == "plan" ]]; then
  PYTHONPATH="$REPO_ROOT/scripts" python3 "$REPO_ROOT/scripts/workflow_fingerprint.py" "$BASE_SHA" \
    --work-item-id "$WORK_ITEM_ID" --write-manifest --staging-token "$STAGING_TOKEN"
  MANIFEST_WRITTEN=1
elif [[ ( "$STAGE" == "implementation" || "$STAGE" == "post-fix" ) && -n "$WORK_ITEM_ID" ]]; then
  PYTHONPATH="$REPO_ROOT/scripts" python3 "$REPO_ROOT/scripts/workflow_fingerprint.py" "$BASE_SHA" \
    --work-item-id "$WORK_ITEM_ID" --stage implementation --write-manifest
  MANIFEST_WRITTEN=1
fi

# --- generated: AMENDMENT_DIFF.patch (workflow-2.4.0, D-Plan-Amendment-5;
# anchored at the working tree since workflow-2.6.0) ---
# Reviewer-convenience diff of the plan-stage protected design set since the
# current open amendment's own amendment_base_commit, for a work item whose
# amendment_history's last entry is still open (resolved_at_plan_revision is
# still null). Written to $ROOT_DIR/AMENDMENT_DIFF.patch -- a sibling of
# $BUNDLE_DIR ("current"), never a descendant of it -- so it participates in
# neither bundle_id nor review_content_id (both walk only $BUNDLE_DIR).
# Regenerated unconditionally on every plan-stage generation, and deleted
# when no amendment is open, so a bundle regenerated after the amendment
# closes never leaves a stale copy sitting next to a fresh "current/". No
# governing-version awareness -- this applies identically regardless of
# which of the two plan-review protocols the work item follows.
#
# workflow-2.6.0 (v2.4.0-003): the diff is `git diff <amendment_base_commit>
# -- <pathspec>`, anchored at the working tree, never `..HEAD`. The amended
# plan stays uncommitted until /approve-review plan commits it, so the
# `..HEAD` form this block used through 2.5.1 was always empty for the very
# edit it existed to show. New, untracked protected files are visible here
# through the intent-to-add staging above (restored by the EXIT trap).
#
# The pathspec is the sorted union of (a) the plan_stage.protected_paths
# declared in <id>-artifacts.json *at amendment_base_commit* (empty when the
# file, or its plan_stage key, is absent there), (b) the ones declared now,
# and (c) <id>-artifacts.json itself. (a) makes the only reachable deletion
# -- a path dropped from the declaration and removed from the worktree;
# a still-declared protected path cannot be absent, the pin above already
# raised AbsentProtectedPathError for it -- appear as `deleted file`; a
# rename is that deletion plus (b)'s `new file`. (c) shows every
# declaration change, since the declaration is not itself plan-stage
# protected. Git's rename detection is not relied on: `--no-renames`
# keeps a rename that deletion-plus-new-file pair under any user's
# diff.renames setting.
#
# Plan-stage staging (workflow-2.6.0): the patch is written into the staging
# area and archived from there; --finalize-bundle renames it next to the live
# current/ on success, or removes the live copy when this generation wrote
# none (no amendment open).
#
# Written here, after --write-manifest, never before it: the pin above has
# already been byte-checked against the worktree for every currently
# declared path, so for those paths this diff describes exactly the bytes
# review_content_id hashes, and the leading provenance comment block can
# carry this bundle's own review_content_id read back from MANIFEST.md.
# `git apply` ignores text before the first `diff --git`, so the patch
# stays applicable against amendment_base_commit.
#
# The diff is captured as bytes and written as bytes: a protected file that
# is not valid UTF-8 must never abort a gate over an artifact outside
# bundle_id. Every option that user or system git configuration could flip
# is pinned on the command line (--no-ext-diff, --no-textconv, --no-color,
# explicit a/ b/ prefixes, --no-renames, and -U3 over diff.context), and
# GIT_DIFF_OPTS is removed from its environment, so no configured context
# width can produce a zero-context hunk `git apply` rejects (implementation
# review round 2, O1); `--binary` keeps binary protected files applicable,
# and `--literal-pathspecs` treats every declared path as a literal rather
# than a pathspec pattern. A newly declared protected file
# that is gitignored is hashed by review_content_id but never staged
# intent-to-add above (`--exclude-standard`), so it is absent from this
# patch -- reviewer convenience only, never a completeness claim.
#
# Only the state-file read/parse is wrapped (OPUS-R145-004, IMPL4-O1): this
# block runs for every plan-stage generation, including work items that
# will never amend, so a failure there degenerates to "no amendment is
# open" (delete any stale copy, write nothing). Once `is_open` is True,
# nothing is wrapped: an exception propagates, `python3` exits non-zero,
# and `set -euo pipefail` aborts this script before the archive is
# written -- a genuine amendment-diff failure for a work item that *does*
# have an open amendment is exactly what a reviewer needs to see.
if [[ "$STAGE" == "plan" ]]; then
  AMENDMENT_DIFF_FILE="$ARCHIVE_ROOT/AMENDMENT_DIFF.patch"
  PYTHONPATH="$REPO_ROOT/scripts" python3 - \
      "$REPO_ROOT" "$WORK_ITEM_ID" "$AMENDMENT_DIFF_FILE" "$BUNDLE_DIR/MANIFEST.md" <<'PYEOF'
import sys; sys.path[:] = [entry for entry in sys.path if entry]  # no module of the working directory
import json
import os
import sys
from pathlib import Path

import workflow_fingerprint as fingerprint
import workflow_forge

repo_root, work_item_id = Path(sys.argv[1]), sys.argv[2]
out_path, manifest_path = Path(sys.argv[3]), Path(sys.argv[4])
state_path = repo_root / "docs" / "ai-workflow" / "WORKFLOW_STATE.json"
try:
    state = json.loads(state_path.read_text())
    work_item = state.get("work_items", {}).get(work_item_id) or {}
except (OSError, ValueError):
    work_item = {}
history = work_item.get("amendment_history") or []
is_open = bool(history) and history[-1].get("resolved_at_plan_revision") is None
if is_open:
    metadata = fingerprint.resolve_plan_stage_metadata(repo_root, work_item_id)
    base_commit = work_item["amendment_base_commit"]
    artifacts_path = fingerprint.artifacts_path_for_work_item(work_item_id)
    try:
        base_protected, _, _ = fingerprint.load_plan_stage_classification(
            repo_root, artifacts_path, at_commit=base_commit,
        )
    except fingerprint.MissingWorkItemArtifactsDeclarationError:
        base_protected = frozenset()
    pathspec = sorted(base_protected | metadata.protected_paths | {artifacts_path.as_posix()})
    diff = workflow_forge.run_program(
        [
            "git", "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
            "--no-color", "--src-prefix=a/", "--dst-prefix=b/", "--no-renames",
            "--binary", "-U3", base_commit, "--", *pathspec,
        ],
        cwd=repo_root, check=True, capture_output=True,
        env={key: value for key, value in os.environ.items() if key != "GIT_DIFF_OPTS"},
    ).stdout
    identifiers = fingerprint.read_manifest_identifiers(manifest_path)
    preamble = (
        "# AMENDMENT_DIFF.patch -- reviewer convenience only: outside bundle_id and\n"
        "# review_content_id. Plan-stage protected design set, amendment base ->\n"
        "# working tree.\n"
        f"# work_item_id: {work_item_id}\n"
        f"# amendment_id: {history[-1].get('amendment_id')}\n"
        f"# amendment_base_commit: {base_commit}\n"
        f"# plan_revision: {metadata.plan_revision}\n"
        f"# review_content_id: {identifiers['review_content_id']}\n"
        "\n"
    )
    out_path.write_bytes(preamble.encode("utf-8") + diff)
else:
    out_path.unlink(missing_ok=True)
PYEOF
fi

# --- generated: CHANGES_SINCE_REVIEW.md (workflow-2.12.0, D-Changes) ---
# What changed since the last reviewed bundle and what that round found, for a
# reviewer who reviews only the changes. A sibling of current/ like
# AMENDMENT_DIFF.patch, outside bundle_id and review_content_id; written after
# --write-manifest so it can name this bundle's own review_content_id. Plan
# stage: the outgoing current/ and .pin against the staging pin, into the
# staging area (--finalize-bundle renames it next to current/ or removes the
# live copy). Implementation stages: the previous round's reviewed head against
# the working tree, next to current/. A same-content republication (the
# implementation_revision the outgoing manifest recorded is unchanged) leaves
# the file alone. The writer never fails a generation: on any error it deletes
# the file, prints one warning and returns.
if [[ "$STAGE" == "plan" ]]; then
  PYTHONPATH="$REPO_ROOT/scripts" python3 -B - \
      "$REPO_ROOT" "$WORK_ITEM_ID" "$ARCHIVE_ROOT/CHANGES_SINCE_REVIEW.md" "$ROOT_DIR/current" \
      "$ROOT_DIR/.pin" "$STAGING_PIN_DIR" <<'PYEOF'
import sys; sys.path[:] = [entry for entry in sys.path if entry]  # no module of the working directory
import sys
from pathlib import Path

import workflow_fingerprint as fingerprint

repo_root, work_item_id = Path(sys.argv[1]), sys.argv[2]
fingerprint.write_changes_since_review(
    repo_root, work_item_id, "plan", Path(sys.argv[3]),
    outgoing_bundle_dir=Path(sys.argv[4]), outgoing_pin_dir=Path(sys.argv[5]),
    staging_pin_dir=Path(sys.argv[6]),
)
PYEOF
elif [[ ( "$STAGE" == "implementation" || "$STAGE" == "post-fix" ) && -n "$WORK_ITEM_ID" && "$MANIFEST_WRITTEN" == 1 ]]; then
  PYTHONPATH="$REPO_ROOT/scripts" python3 -B - \
      "$REPO_ROOT" "$WORK_ITEM_ID" "$ROOT_DIR/CHANGES_SINCE_REVIEW.md" "$OUTGOING_DIR" "$BUNDLE_DIR/MANIFEST.md" <<'PYEOF'
import sys; sys.path[:] = [entry for entry in sys.path if entry]  # no module of the working directory
import re
import sys
from pathlib import Path

import workflow_fingerprint as fingerprint

repo_root, work_item_id = Path(sys.argv[1]), sys.argv[2]
out_path, outgoing_dir, new_manifest = Path(sys.argv[3]), Path(sys.argv[4]), Path(sys.argv[5])
revision_re = re.compile(r"^implementation_revision: ([0-9]+)$", re.MULTILINE)
stage_re = re.compile(r"^stage: implementation$", re.MULTILINE)
old_manifest = outgoing_dir / "MANIFEST.md"
old_text = old_manifest.read_text(errors="replace") if old_manifest.is_file() else ""
new_text = new_manifest.read_text(errors="replace") if new_manifest.is_file() else ""
old_rev, new_rev = revision_re.search(old_text), revision_re.search(new_text)
if stage_re.search(old_text) and old_rev and new_rev and old_rev.group(1) == new_rev.group(1):
    sys.exit(0)  # same-content republication or idempotent regeneration: leave the file alone
fingerprint.write_changes_since_review(
    repo_root, work_item_id, "implementation", out_path, outgoing_bundle_dir=outgoing_dir,
)
PYEOF
fi

# --- archive ---
# Item 318 (WF8c scope clause (j), OPUS-R102-011): write to a temp file
# first, then rename onto the real archive path -- an interrupted or
# failed tar invocation must never leave the previously valid archive
# corrupted or truncated in place.
ARCHIVE="$ROOT_DIR/review-bundle.tar.gz"
ARCHIVE_TMP="$ARCHIVE.tmp"
if [[ "$STAGE" == "plan" ]]; then
  # workflow-2.6.0: the plan stage archives into its staging area; the
  # staged finalization below renames it onto $ARCHIVE only on success.
  ARCHIVE="$STAGING_ROOT/review-bundle.tar.gz"
  ARCHIVE_TMP="$ARCHIVE.tmp"
fi
# workflow-2.4.0, D-Plan-Amendment-5: bundle AMENDMENT_DIFF.patch into the
# archive too, conditionally, when present -- otherwise the manual external
# reviewer, who works exclusively from review-bundle.tar.gz, never sees it.
# The tarball is a sibling of $BUNDLE_DIR on disk, built by this separate,
# unhashed step, so this changes nothing about what bundle_id/
# review_content_id measure. The conditional member is placed *before* the
# fixed "current" positional argument, and the whole invocation stays on one
# line, so item 341's frozen regression guard (workflow_fingerprint_
# generalization_test.py) keeps seeing exactly the property it checks: the
# archive's positional directory argument is the bare literal "current",
# never a caller-influenced value -- true here regardless of argument order,
# since AMENDMENT_DIFF.patch is always this fixed literal name, gated only
# on its own existence, never on any work-item- or token-derived value.
# workflow-2.6.0: it is also gated on the plan stage. The patch describes a
# plan-stage amendment only; an implementation or post-fix archive built
# after the amendment resolved must never carry the stale plan-stage copy
# still sitting next to current/.
tar -czf "$ARCHIVE_TMP" -C "$ARCHIVE_ROOT" $([[ "$STAGE" == "plan" ]] && cd "$ARCHIVE_ROOT" && [ -f AMENDMENT_DIFF.patch ] && echo AMENDMENT_DIFF.patch) $([[ -f "$ARCHIVE_ROOT/CHANGES_SINCE_REVIEW.md" && ( "$STAGE" == "plan" || -n "$WORK_ITEM_ID" ) ]] && grep -q "^stage: $([[ "$STAGE" == "plan" ]] && echo plan || echo implementation)$" "$ARCHIVE_ROOT/CHANGES_SINCE_REVIEW.md" && echo CHANGES_SINCE_REVIEW.md) current
mv -f "$ARCHIVE_TMP" "$ARCHIVE"

# --- closing check (D-Fingerprint-Generalization, GPT-R30-001/003; WFR-67
# generator-side stage-document binding, parts 3/3b): when a manifest was
# written above, require bundle_id equality across three independent
# computations -- the value MANIFEST.md itself declares, a fresh
# recomputation directly over $BUNDLE_DIR, and a fresh recomputation over
# the archive's own extracted content -- plus, for the plan stage, the
# fourth byte-identity assertion (PLAN.md/files/archive vs. the pinned
# plan_path snapshot) -- so a stale or non-reproducible artifact fails
# closed here instead of being discovered only by an external reviewer's
# own independent recomputation. On failure, for a scoped work item, this
# withdraws the bundle (REJECTED marker, ordered removal, quarantine)
# rather than leaving a stale-but-self-verifying current/ and archive in
# place; on success, it clears any pre-existing REJECTED marker.
#
# Gated on $MANIFEST_WRITTEN -- this invocation's own producer state --
# never on `-f "$BUNDLE_DIR/MANIFEST.md"` (convergence pass 12, ledger
# I20). Two of this script's four stages write no manifest at all
# (`functional-review` at either layout, and `implementation`/`post-fix`
# with the work-item-id omitted), and $BUNDLE_DIR is a directory reused
# across stages by design: a `functional-review` generation over a work
# item whose plan- or implementation-stage round already published there
# found that round's MANIFEST.md still sitting in the directory, ran the
# three-way check against it, and could only ever fail -- CHANGED_FILES.txt
# alone carries a `stage:` line this run has just rewritten, so the
# recomputed bundle_id disagrees with the recorded one by construction.
# The failure path is `withdraw_bundle`, so a *valid, published, already-
# approved* bundle was quarantined and its archive deleted by a generation
# that never claimed the bundle's identity in the first place -- with
# WORKFLOW_STATE.json left untouched (this script is not a state writer),
# so `technical_approval` stayed CURRENT over a bundle that no longer
# existed, and the completed withdrawal removed its own REJECTED marker on
# the way out, leaving `assert_bundle_not_rejected` with nothing to see.
#
# The invariant this restores: finalization is a *producer's* obligation.
# A run that generated an identity must prove that identity reproduces; a
# run that generated none has nothing to prove, and no standing to
# withdraw another round's artifact. Deleting the stale manifest to
# suppress the check would be the same filesystem-state reasoning
# inverted, and would additionally destroy the published round's own
# identity record; the flag is the producer state itself.
#
# workflow-2.6.0 (D-Plan-Review-Bundle-Binding item 5, the revised WFR-67):
# the plan stage finalizes its staging generation instead -- on success the
# staging bundle, pin, archive and AMENDMENT_DIFF.patch are renamed into
# place and any REJECTED marker is cleared; on failure the staging area is
# discarded and the previous current/, archive and .pin stay byte-identical,
# with no withdrawal and no REJECTED marker.
if (( MANIFEST_WRITTEN )); then
  FINALIZE_ARGS=("$BASE_SHA" --finalize-bundle "$BUNDLE_DIR" "$ARCHIVE" --generation-stage "$STAGE")
  if [[ -n "$WORK_ITEM_ID" ]]; then
    FINALIZE_ARGS+=(--work-item-id "$WORK_ITEM_ID")
  fi
  if [[ "$STAGE" == "plan" ]]; then
    FINALIZE_ARGS+=(--staging-token "$STAGING_TOKEN")
  fi
  set +e
  FINALIZE_CHECK=$(PYTHONPATH="$REPO_ROOT/scripts" python3 "$REPO_ROOT/scripts/workflow_fingerprint.py" "${FINALIZE_ARGS[@]}")
  FINALIZE_EXIT=$?
  set -e
  FINALIZE_STATUS=$(printf '%s\n' "$FINALIZE_CHECK" | sed -n 's/^status: //p')
  if [[ "$STAGE" == "plan" && "$FINALIZE_STATUS" == "ok" ]]; then
    STAGING_DONE=1
    BUNDLE_DIR="$ROOT_DIR/current"
    ARCHIVE="$ROOT_DIR/review-bundle.tar.gz"
  fi
  if [[ "$FINALIZE_EXIT" -ne 0 || "$FINALIZE_STATUS" != "ok" ]]; then
    echo "error: bundle generation did not finalize cleanly:" >&2
    printf '%s\n' "$FINALIZE_CHECK" >&2
    exit 1
  fi
fi

# A stage that wrote no manifest of its own does not silently inherit the
# previous round's (convergence pass 12, ledger I20/O30). The file stays --
# it is the published round's identity record, and this run has no standing
# to delete it -- but its bundle_id no longer describes what is now in
# $BUNDLE_DIR or in the archive just written, so say so rather than leaving
# an operator to discover it when a reviewer's own recomputation disagrees.
# Every live consumer recomputes bundle_id fresh (/approve-review step 2,
# /review-plan step 5, /review-implementation step 4), so this is a
# reporting gap, not an approval gap -- but it is still the operator's to
# know before handing the archive over.
if (( ! MANIFEST_WRITTEN )) && [[ -f "$BUNDLE_DIR/MANIFEST.md" ]]; then
  echo "note: stage '$STAGE' writes no MANIFEST.md. The one in $BUNDLE_DIR belongs" >&2
  echo "      to a previous round; its bundle_id no longer describes this directory" >&2
  echo "      or this archive. Regenerate at a manifest-writing stage (plan, or" >&2
  echo "      implementation/post-fix with a work-item-id) before sending either" >&2
  echo "      out for identity-bound review." >&2
fi

echo "Bundle ready:"
echo "  stage:        $STAGE"
echo "  work_item_id: ${WORK_ITEM_ID:-(none -- flat compatibility layout)}"
echo "  branch:       $BRANCH"
echo "  base:         $BASE_SHA"
echo "  head:         $HEAD_SHA"
echo "  bundle:       $BUNDLE_DIR"
echo "  archive:      $ARCHIVE"
