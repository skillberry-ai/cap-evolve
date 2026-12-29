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
# RFE_CREATOR_REF / AGENT_EVAL_HARNESS_REF pin a commit (default: bench_pins.sh's pins — the
# commit each was at when #513 pinned this; override to deliberately test a newer ref).
# Re-checked-out every run (pin_checkout), not `reset --hard origin/main`, so the benchmark
# can't silently drift on an upstream push (see #513) or freeze at an unrecorded commit.
#
# What benchmarks/rfe_creator/template/adapter.py needs from the clone, done here once:
#   - the RFE and Initiative pipelines bootstrapped (scripts/bootstrap.sh --type rfe and
#     --type initiative): vendors the assess-rfe rubric into .context/assess-rfe/ and its
#     scorer agents into .claude/ (the adapter refuses an unbootstrapped clone);
#   - the architecture context (scripts/fetch-architecture-context.sh), which
#     architecture_context_used checks (diagnostic only: never in the reward).
# Requires git, curl and python3 with pyyaml (ci_setup.sh installs it first).
#
# On success, prints four lines to stdout:
#   RFE_CREATOR_DIR=<path>
#   AGENT_EVAL_HARNESS_DIR=<path>
#   RFE_EVAL_OVERLAY=<path to this bench's eval_overlay.yaml>
#   BENCH_SOURCE_SHA=<rfe-creator sha>+<agent-eval-harness sha> (read by ci_setup.sh)
set -euo pipefail
LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CI_LIB_DIR="$(cd "$LIB_DIR/../../lib" && pwd)"
# shellcheck source=ci/benchmarks/lib/bench_pins.sh
. "$CI_LIB_DIR/bench_pins.sh"
CACHE="${CAPEVOLVE_CI_CACHE:-$HOME/.cache/capevolve-ci}"
DEST="${1:-$CACHE/rfe-creator-src}"
mkdir -p "$DEST"

RFE_CREATOR_DIR="$DEST/rfe-creator"
AGENT_EVAL_HARNESS_DIR="$DEST/agent-eval-harness"
OVERLAY="$(cd "$LIB_DIR/.." && pwd)/eval_overlay.yaml"

pin_checkout "$RFE_CREATOR_DIR" https://github.com/fullsend-ai/rfe-creator "$RFE_CREATOR_REF" rfe-creator >&2 \
  || { echo "::error:: rfe-creator checkout failed" >&2; exit 1; }
pin_checkout "$AGENT_EVAL_HARNESS_DIR" https://github.com/fullsend-ai/agent-eval-harness "$AGENT_EVAL_HARNESS_REF" agent-eval-harness >&2 \
  || { echo "::error:: agent-eval-harness checkout failed" >&2; exit 1; }

# The layout the adapter reads (benchmarks/rfe_creator/template/adapter.py: TYPES, SKILL_NAMES).
for f in eval.yaml eval-initiative.yaml eval/dataset/cases eval/initiative-dataset/cases \
         .claude/skills/rfe-speedrun types/rfe/prompts types/initiative/prompts \
         scripts/bootstrap.sh scripts/fetch-architecture-context.sh; do
  [ -e "$RFE_CREATOR_DIR/$f" ] || { echo "::error:: $RFE_CREATOR_DIR/$f not found — upstream layout changed?" >&2; exit 1; }
done
[ -f "$OVERLAY" ] || { echo "::error:: $OVERLAY not found" >&2; exit 1; }

# Bootstrap both pipelines and fetch the architecture context, once per clone. Both scripts
# are idempotent (clone on first run, fetch and re-pin after). Their output goes to stderr:
# stdout carries only the KEY=value lines below.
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
echo "BENCH_SOURCE_SHA=rfe-creator@$(git -C "$RFE_CREATOR_DIR" rev-parse HEAD)+agent-eval-harness@$(git -C "$AGENT_EVAL_HARNESS_DIR" rev-parse HEAD)"
# "verified" only when NEITHER ref was overridden from bench_pins.sh's shipped pin — pin_checkout
# always lands on the given ref exactly, overridden or not, so the ref match against the
# default (not the checkout) is what distinguishes a pinned run from a deliberately-tested one.
if [ "$RFE_CREATOR_REF" = "$RFE_CREATOR_REF_DEFAULT" ] && [ "$AGENT_EVAL_HARNESS_REF" = "$AGENT_EVAL_HARNESS_REF_DEFAULT" ]; then
  echo "BENCH_SOURCE_VERIFIED=true"
else
  echo "BENCH_SOURCE_VERIFIED=false"
fi
