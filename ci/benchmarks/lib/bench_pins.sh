#!/usr/bin/env bash
# bench_pins.sh — the pinned ref/checksum for every external benchmark source that was
# previously fetched from a moving target (a default branch or a `main` URL), generalizing
# the pattern the tau2_sierra arms already use (BENCH_REF-style pin, re-checked-out every
# job, SHA logged). See issue #513.
#
# Each pin is overridable by env, exactly like TAU2_REFERENCE_SHA/BENCH_REF elsewhere in this
# tree — set the var before calling ci_setup.sh/fetch_data.sh to deliberately test a newer ref.
#
# Pins were chosen as the commit the cached clone would get TODAY (git ls-remote <repo> HEAD,
# 2026-12-29), so behaviour is unchanged now and frozen from here on:
#   git ls-remote https://github.com/sierra-research/tau2-bench HEAD
#     -> 9daa383b5fe51615248e320759c86a9e100ba5fa
#   git ls-remote https://github.com/benchflow-ai/skillsbench HEAD
#     -> c4fd665ad7221c9071263668fd77adf6ad3703d7
#   git ls-remote https://github.com/fullsend-ai/rfe-creator HEAD
#     -> 9877615534eca72025fbaf6783f44b7968c6e36d
#   git ls-remote https://github.com/fullsend-ai/agent-eval-harness HEAD
#     -> d6964828460a482dd07df3716f72a767966ad4f0
#   git ls-remote https://github.com/RUCKBReasoning/SpreadsheetBench HEAD
#     -> 49b73a94775fb489063f60ca1865e3a650079a79
# and the tarballs fetched from that SpreadsheetBench commit, sha256'd:
#   sample_data_200.tar.gz              -> d5f97936a348aa84bbd4db818fc261adee1aa0429e21080b3157f98737da50d4
#   spreadsheetbench_912_v0.1.tar.gz    -> 9cf7228b54f1edcdd4b372eb736774adf29cb4f804c9920229bac6c154833399
#   spreadsheetbench_verified_400.tar.gz -> 10ef893dd29cb13ab97143ea787e68cdc9574a13873ab9a54e50b31dc03fc949

# `tau2` / `tau2_harness` leg: vanilla sierra-research/tau2-bench (DIFFERENT checkout from the
# tau2_sierra arms' own TAU2_REFERENCE_SHA pin, which lives in the sierra_airline example).
# Each pin also keeps its own *_DEFAULT constant so a caller can tell an override apart from
# the shipped pin (bench_source_verified — see run_suite.sh/record.py, #513 review).
TAU2_BENCH_REF_DEFAULT="9daa383b5fe51615248e320759c86a9e100ba5fa"
TAU2_BENCH_REF="${TAU2_BENCH_REF:-$TAU2_BENCH_REF_DEFAULT}"

# `skillsbench` leg.
SKILLSBENCH_REF_DEFAULT="c4fd665ad7221c9071263668fd77adf6ad3703d7"
SKILLSBENCH_REF="${SKILLSBENCH_REF:-$SKILLSBENCH_REF_DEFAULT}"

# `rfe-creator` leg (two repos).
RFE_CREATOR_REF_DEFAULT="9877615534eca72025fbaf6783f44b7968c6e36d"
RFE_CREATOR_REF="${RFE_CREATOR_REF:-$RFE_CREATOR_REF_DEFAULT}"
AGENT_EVAL_HARNESS_REF_DEFAULT="d6964828460a482dd07df3716f72a767966ad4f0"
AGENT_EVAL_HARNESS_REF="${AGENT_EVAL_HARNESS_REF:-$AGENT_EVAL_HARNESS_REF_DEFAULT}"

# `spreadsheetbench` leg: the repo commit its dataset tarballs are fetched from (a
# commit-SHA raw URL, not a `main` URL), plus the sha256 of each variant fetched from it.
SPREADSHEETBENCH_REPO_REF_DEFAULT="49b73a94775fb489063f60ca1865e3a650079a79"
SPREADSHEETBENCH_REPO_REF="${SPREADSHEETBENCH_REPO_REF:-$SPREADSHEETBENCH_REPO_REF_DEFAULT}"
SPREADSHEETBENCH_SHA256_SAMPLE_200="${SPREADSHEETBENCH_SHA256_SAMPLE_200:-d5f97936a348aa84bbd4db818fc261adee1aa0429e21080b3157f98737da50d4}"
SPREADSHEETBENCH_SHA256_FULL_912="${SPREADSHEETBENCH_SHA256_FULL_912:-9cf7228b54f1edcdd4b372eb736774adf29cb4f804c9920229bac6c154833399}"
SPREADSHEETBENCH_SHA256_VERIFIED_400="${SPREADSHEETBENCH_SHA256_VERIFIED_400:-10ef893dd29cb13ab97143ea787e68cdc9574a13873ab9a54e50b31dc03fc949}"

# pin_checkout <dir> <url> <ref> <label>
#
# Idempotently make the git checkout at <dir> be exactly commit <ref> of <url>, fetching (not
# `reset --hard origin/<branch>`) only when needed, and echo the resolved SHA. Generalizes the
# tau2_sierra arms' own checkout block (ci_setup.sh's `tau2_sierra|tau2_sierra_blackbox)` case):
# a cached clone at the wrong commit is moved to the pin instead of either freezing silently
# (the old tau2/skillsbench clones) or always resetting to whatever upstream has now (the old
# rfe-creator fetch). A shallow clone's single commit may not be <ref>, so fetching that exact
# sha (not a branch) is what makes a fresh clone AND a stale cache converge on the same pin.
#
# <ref> and <url> are validated before anything runs a git command: <ref> is attacker-reachable
# through a *_REF override env var, and `git fetch origin <ref>` treats an argument starting
# with "-" as an option of its own — `--upload-pack=<cmd>` makes git exec <cmd> as the remote
# helper. Rejecting any ref/url that looks like a flag closes that off; the `--` added before
# <ref> in the fetch call is defense in depth, not the only guard.
pin_checkout() {
  local dir="$1" url="$2" ref="$3" label="$4"
  if [[ ! "$ref" =~ ^[A-Za-z0-9._/-]+$ ]] || [[ "$ref" == -* ]]; then
    echo "::error:: $label: refusing '$ref' as a git ref (must match ^[A-Za-z0-9._/-]+\$, and not start with '-')"
    return 1
  fi
  if [[ "$url" == -* ]]; then
    echo "::error:: $label: refusing '$url' as a git url (looks like an option, not a url)"
    return 1
  fi
  if [ ! -d "$dir/.git" ]; then
    git init -q "$dir"
    git -C "$dir" remote add origin "$url"
  else
    git -C "$dir" remote set-url origin "$url"
  fi
  if [ "$(git -C "$dir" rev-parse HEAD 2>/dev/null)" != "$ref" ]; then
    git -C "$dir" cat-file -e "${ref}^{commit}" 2>/dev/null \
      || git -C "$dir" fetch --depth 1 -q origin -- "$ref" \
      || { echo "::error:: could not fetch $label pin $ref from $url"; return 1; }
    git -C "$dir" checkout -q --detach "$ref" \
      || { echo "::error:: cannot check out $label pin $ref in $dir"; return 1; }
  fi
  [ "$(git -C "$dir" rev-parse HEAD 2>/dev/null)" = "$ref" ] \
    || { echo "::error:: $dir is not at $label pin $ref"; return 1; }
  echo "$label @ $(git -C "$dir" rev-parse HEAD) (pinned)"
}
