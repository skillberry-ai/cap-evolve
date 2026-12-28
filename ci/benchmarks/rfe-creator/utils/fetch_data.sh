#!/usr/bin/env bash
# fetch_data.sh — clone and bootstrap the two upstream repos this benchmark drives, at
# CI/run time.
#
# Neither upstream repo is vendored. fullsend-ai/rfe-creator is public but UNLICENSED (no
# grant to copy its code or its eval cases into this repo); fullsend-ai/agent-eval-harness
# is cloned the same way for symmetry. (Both were github.com/opendatahub-io/*, which
# redirect.) Same convention as spreadsheetbench/fetch_data.sh (data fetched, not
# committed) and the parsec local-shadow pattern (ci/benchmarks/parsec/utils/).
#
#   fetch_data.sh [dest_dir]
#
# dest_dir defaults to $CAPEVOLVE_CI_CACHE/rfe-creator-src (or ~/.cache/capevolve-ci/…).
# RFE_CREATOR_REF / AGENT_EVAL_HARNESS_REF pick a branch, tag or commit (default: main).
# RFE_CREATOR_REF tracks main: keeping self_score_calibration out of the quality judge
# depends on fullsend-ai/rfe-creator#314 (calibration isolation), which is still open. Do
# not pin this to an unmerged PR head; once #314 merges to main this comment can go (see
# ci/benchmarks/rfe-creator/README.md).
#
# What benchmarks/rfe_creator/template/adapter.py needs from the clone, done here once:
#   - the RFE and Initiative pipelines bootstrapped (scripts/bootstrap.sh --type rfe and
#     --type initiative): vendors the assess-rfe rubric into .context/assess-rfe/ and its
#     scorer agents into .claude/ (the adapter refuses an unbootstrapped clone);
#   - the architecture context (scripts/fetch-architecture-context.sh), which
#     architecture_context_used checks (diagnostic only: never in the reward).
# Requires git, curl and python3 with pyyaml (ci_setup.sh installs it first).
#
# On success, prints three lines to stdout:
#   RFE_CREATOR_DIR=<path>
#   AGENT_EVAL_HARNESS_DIR=<path>
#   RFE_EVAL_OVERLAY=<path to this bench's eval_overlay.yaml>
set -euo pipefail
LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CACHE="${CAPEVOLVE_CI_CACHE:-$HOME/.cache/capevolve-ci}"
DEST="${1:-$CACHE/rfe-creator-src}"
RFE_CREATOR_REF="${RFE_CREATOR_REF:-main}"
AGENT_EVAL_HARNESS_REF="${AGENT_EVAL_HARNESS_REF:-main}"
mkdir -p "$DEST"

RFE_CREATOR_DIR="$DEST/rfe-creator"
AGENT_EVAL_HARNESS_DIR="$DEST/agent-eval-harness"
OVERLAY="$(cd "$LIB_DIR/.." && pwd)/eval_overlay.yaml"

# Clone (or refresh) $2 at ref $3 into $1, shallow.
_fetch() {
  local dir="$1" url="$2" ref="$3"
  if [ ! -d "$dir/.git" ]; then
    git init -q "$dir"
    git -C "$dir" remote add origin "$url"
  else
    git -C "$dir" remote set-url origin "$url"
  fi
  git -C "$dir" fetch --depth 1 -q origin "$ref"
  git -C "$dir" reset --hard -q FETCH_HEAD
}

_fetch "$RFE_CREATOR_DIR" https://github.com/fullsend-ai/rfe-creator "$RFE_CREATOR_REF"
_fetch "$AGENT_EVAL_HARNESS_DIR" https://github.com/fullsend-ai/agent-eval-harness "$AGENT_EVAL_HARNESS_REF"

# The layout the adapter reads (benchmarks/rfe_creator/template/adapter.py: TYPES, SKILL_NAMES).
for f in eval.yaml eval-initiative.yaml eval/dataset/cases eval/initiative-dataset/cases \
         .claude/skills/rfe-speedrun types/rfe/prompts types/initiative/prompts \
         scripts/bootstrap.sh scripts/fetch-architecture-context.sh; do
  [ -e "$RFE_CREATOR_DIR/$f" ] || { echo "::error:: $RFE_CREATOR_DIR/$f not found — upstream layout changed?" >&2; exit 1; }
done
[ -f "$OVERLAY" ] || { echo "::error:: $OVERLAY not found" >&2; exit 1; }

# Bootstrap both pipelines and fetch the architecture context, once per clone. Both scripts
# are idempotent (clone on first run, fetch and re-pin after). Their output goes to stderr:
# stdout carries only the three KEY=value lines below.
(
  cd "$RFE_CREATOR_DIR"
  bash scripts/bootstrap.sh --type rfe
  bash scripts/bootstrap.sh --type initiative
  bash scripts/fetch-architecture-context.sh
) >&2
[ -d "$RFE_CREATOR_DIR/.context/assess-rfe" ] || { echo "::error:: bootstrap left no .context/assess-rfe" >&2; exit 1; }
[ -d "$RFE_CREATOR_DIR/.context/architecture-context" ] || { echo "::error:: no .context/architecture-context after fetch-architecture-context.sh" >&2; exit 1; }

echo "RFE_CREATOR_DIR=$RFE_CREATOR_DIR"
echo "AGENT_EVAL_HARNESS_DIR=$AGENT_EVAL_HARNESS_DIR"
echo "RFE_EVAL_OVERLAY=$OVERLAY"
