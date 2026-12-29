#!/usr/bin/env bash
# run_suite.sh — optimize ALL of a tier's tasks TOGETHER in ONE optimization run.
#
#   run_suite.sh <bench> [out_dir]
#
# NOT task-by-task. The optimizer sees EVERY failing task each iteration and proposes one
# edit to improve across all of them. Split is a NO-HOLDOUT FIT: train == val == test ==
# all tier tasks — baseline and optimized are both measured on the same tasks, so the
# headline is a TRAIN-FIT number (how well the optimizer fits the tasks), NOT a
# generalization claim. One optimization = ITERATIONS opus passes total (not × #tasks).
#
# Reads ci/benchmarks/<bench>/<TIER>/tasks.json. Writes <out_dir>/{metrics.jsonl, steps.jsonl, report.md,
# optimized/}. Runs on the self-hosted runner (VPC gateway); dogfoods the adapter templates.
set -uo pipefail
LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$LIB_DIR/../../.." && pwd)"
BENCH="${1:?bench (tau2|tau2_harness|swebench|skillsbench|spreadsheetbench|rfe-creator|parsec|tau2_sierra|tau2_sierra_blackbox|appworld)}"
PY="${CAPEVOLVE_PY:-$REPO/.venv-e2e/bin/python}"; [ -x "$PY" ] || PY="python3"
TIER="${TIER:-smoke}"

# Committed per-tier overrides (optional): ci/benchmarks/<bench>/<tier>/overrides.env.
# Env wins; the file only fills in what the dispatch did not set. See load_overrides.sh for
# why this is a committed file rather than a repo variable.
# shellcheck source=ci/benchmarks/lib/load_overrides.sh
. "$LIB_DIR/load_overrides.sh"
BENCH_DIR="$BENCH"
load_overrides "$REPO/ci/benchmarks/$BENCH_DIR/$TIER/overrides.env"

# Remove a directory that may hold files a sandbox container created under ITS uid. Our account
# cannot delete those (their parent dirs are the container's, mode 755), so a plain `rm -rf` stops
# partway — which once left the kept-run slot half-deleted and blocked the swap after it. Renaming
# needs write access only on the parent, which is ours, so the path is freed first and always;
# the delete then falls back to a throwaway root container. Returns non-zero only if the rename fails.
_discard_dir() {
  local p="$1" t
  [ -e "$p" ] || return 0
  t="$p.discard-$$-$RANDOM"
  mv "$p" "$t" || return 1
  rm -rf "$t" 2>/dev/null \
    || docker run --rm -v "$(dirname "$t"):/d" alpine rm -rf "/d/$(basename "$t")" >/dev/null 2>&1 \
    || echo "::warning:: could not fully delete $t (files owned by the container's uid); remove it by hand" >&2
  return 0
}

ITER="${ITERATIONS:-3}"
AGENT_MODEL="${AGENT_MODEL:-gpt-oss-120b}"
NUM_TRIALS="${NUM_TRIALS:-10}"
OPTIMIZER_MODEL="${OPTIMIZER_MODEL:-claude-opus-4-8}"
GATE_K_SE="${GATE_K_SE:-0.2}"
# Raw native trajectories (tau2's own results.json, via adapter._sim_save_path). ON for the
# tau2 legs, whose adapters write them and where a failed rollout is only readable from the
# trajectory; no other adapter produces them. Env wins, so a dispatch can still force either way.
case "$BENCH" in
  tau2|tau2_harness|tau2_sierra|tau2_sierra_blackbox) _NATIVE_SIMS_DEFAULT=1 ;;
  *)                                      _NATIVE_SIMS_DEFAULT=0 ;;
esac
export CAPEVOLVE_NATIVE_SIMS="${CAPEVOLVE_NATIVE_SIMS:-$_NATIVE_SIMS_DEFAULT}"

# ---- algorithm selection ----------------------------------------------------
# ALGORITHM is the workflow's `algorithm` input. It names the algorithm AND, for
# hill-climb, its focus schedule in one token — because workflow_dispatch allows at most 10
# inputs and that list is full, so a separate `algorithm` input is not available (see the
# note in benchmarks.yml).
#
# agent-optimize is not just another value: it has NO deterministic loop and refuses a
# deterministic invocation outright (skills/algorithms/agent-optimize/scripts/run.py), so
# it must come with `orchestration_mode: agent` and a free-text `stop_condition` — the
# stopping rule that replaces max_iterations there. Both are emitted below and consumed by
# the capevolve.yaml heredoc further down.
#
# Back-compat: ALGORITHM_FOCUS was the old input name and may still be exported by hand or
# by a committed overrides.env. It is honoured when ALGORITHM is unset, so an existing
# invocation keeps producing the same run; ALGORITHM wins when both are set, so a stale
# alias can never override a deliberate dispatch choice.
ALGORITHM="${ALGORITHM:-}"
if [ -z "$ALGORITHM" ]; then
  case "${ALGORITHM_FOCUS:-all}" in
    all|cyclic|hardest-first) ALGORITHM="hill-climb-${ALGORITHM_FOCUS:-all}" ;;
    *) echo "::error:: unknown ALGORITHM_FOCUS='${ALGORITHM_FOCUS}'" >&2; exit 2 ;;
  esac
fi
ALGO_FOCUS=""
ORCH_MODE="deterministic"
STOP_CONDITION=""
case "$ALGORITHM" in
  hill-climb-all|hill-climb-cyclic|hill-climb-hardest-first)
    ALGO_SKILL="hill-climb"
    ALGO_FOCUS="${ALGORITHM#hill-climb-}"
    ;;
  agent-optimize)
    ALGO_SKILL="agent-optimize"
    ORCH_MODE="agent"
    # Derived from the SAME dispatch inputs that bound a deterministic run, so the two
    # algorithms are comparable at a given dispatch. The whole loop is ONE agent process
    # (unlike the deterministic path's one optimizer call per iteration), so a
    # per-iteration cap becomes a whole-loop cap by multiplying it by the iteration count.
    # OPTIMIZER_USD_PER_ITER=0 means unlimited everywhere else in this workflow; keep that
    # meaning by omitting the dollar clause entirely rather than writing a $0 ceiling.
    # Self-contained: fall back to the raw dispatch env so this block can be lifted and
    # executed on its own (core/tests/test_benchmarks_agent_optimize.py does exactly that).
    _rounds="${ITER:-${ITERATIONS:-3}}"
    _trials="${NUM_TRIALS:-10}"
    _k_se="${GATE_K_SE:-0.2}"
    _stop_usd=""
    if awk "BEGIN{exit !(${OPTIMIZER_USD_PER_ITER:-0} > 0)}" 2>/dev/null; then
      _stop_usd="$(awk "BEGIN{printf \"%.2f\", ${OPTIMIZER_USD_PER_ITER:-0} * $_rounds}")"
      _stop_usd=" Stop if your own (optimization) spend reaches \$${_stop_usd}."
    fi
    # NB the stopping rule deliberately does NOT stop on consecutive rejections. It used to
    # ("stop when two consecutive rounds are rejected"), and that clause fired exactly where
    # the algorithm prescribes ESCALATION instead: SKILL.md says "after two rejected rounds,
    # read the candidate's TRACE before writing a third", because a reject usually means the
    # edit FORM was wrong, not that the search is done. On smoke run 32701056043 the agent
    # rejected two prose candidates and stopped — never reaching the round where it would have
    # tried a code-level guard, which its own reject note ("require calculate tool for all
    # money") had already identified as the right form. Rejections bound nothing; rounds and
    # spend do.
    #
    # The SIBLINGS clause below exists because gating a wave of candidates in parallel spends
    # the whole round budget just as fast as gating them one at a time. On smoke run
    # 35861572021 (iterations=3), a first wave of three edit-surface variants consumed all
    # three rounds outright, and the clearest finding it produced — one surface beating another
    # by 0.089 — had no round left to act on (the obvious next round, retesting the winning
    # surface alone, was unavailable). That wave was exactly the shape docs/archive/agent-optimize-legacy/algorithm.md's
    # "Gating N Bucket-A siblings does not mean paying full val N times" rule already covers:
    # screen every sibling first, merge_search.py the disjoint survivors, and gate only the
    # merge — a path that costs zero extra rounds. The clause below is for when siblings truly
    # are independent risks that must each be gated alone; it points back at that rule rather
    # than duplicating or replacing it. Numbers specific to run 35861572021 stay in THIS
    # comment, not in the derived text below, which spend.py/constraints.py parse for
    # enforcement — a bare run id or reward delta there reads as an unrecognized constraint and
    # trips the "ask the user before the loop starts" ambiguity check for no enforcement gain.
    STOP_CONDITION="Spend at most ${_rounds} rounds, where a round is one candidate taken to a\
 full-val gate decision (accepted or rejected) and booked with commit.py. Stop when spend.py's\
 recommendation is 'stop', or after ${_rounds} rounds.${_stop_usd} Do NOT stop early merely\
 because rounds were rejected: a rejection is the signal to change the edit FORM or the SURFACE\
 on the next round, not to finish. Use every round the budget allows over the course of the\
 run — not all in one wave. SIBLINGS ARE NOT FREE: candidates gated in the same wave each\
 consume a round. Before gating a wave on full val, confirm this is not a screen-then-merge\
 case (screen every sibling first, merge the disjoint survivors, gate only the merge — see\
 docs/archive/agent-optimize-legacy/algorithm.md, 'Gating N Bucket-A siblings...') — that path costs zero extra rounds.\
 When siblings truly are independent risks that must each be gated alone, keep a narrow first\
 wave and hold rounds in RESERVE for the follow-up the evidence points at. Gate every candidate\
 on FULL val at gate_k_se=${_k_se} over ${_trials} trial(s); never gate on a screen subset. Pass\
 --gate-against control on every round.py call: its default reference is the parent's reward as\
 measured in an EARLIER round, so that reward's drift since then sits inside every candidate\
 delta, while a control is a byte-identical replicate measured in the SAME round. Always\
 finish by sealing test exactly once with measure.py and writing the report — a run with no\
 finalize has no result."
    ;;
  *)
    echo "::error:: unknown ALGORITHM='$ALGORITHM' (expected hill-climb-all |" \
         "hill-climb-cyclic | hill-climb-hardest-first | agent-optimize)" >&2
    exit 2
    ;;
esac
# ---- end algorithm selection ------------------------------------------------

# The algorithm block above chose the skill, the orchestration mode and (agent mode only)
# the free-text stop_condition. Render the mode-specific lines here rather than emitting
# empty keys: `algorithm_focus` is a hill-climb concept, and a `stop_condition` on a
# deterministic run would be inert text that misleads whoever reads the spec back.
ALGO_YAML="algorithm_skill:    $ALGO_SKILL"
[ -n "$ALGO_FOCUS" ] && ALGO_YAML="$ALGO_YAML
algorithm_focus:    $ALGO_FOCUS"
if [ "$ORCH_MODE" = "agent" ]; then
  # json.dumps, not bare interpolation: the derived stop_condition is a paragraph of prose
  # containing ':', '$' and quotes, any of which makes an unquoted YAML scalar invalid or
  # (worse) silently truncated at the colon.
  ALGO_YAML="$ALGO_YAML
orchestration_mode: agent
$(STOP_CONDITION="$STOP_CONDITION" "$PY" -c 'import json,os;print("stop_condition:     " + json.dumps(os.environ["STOP_CONDITION"]))')"
fi

BASE="$REPO/ci/benchmarks/$BENCH_DIR/$TIER"
OUT="${2:-$REPO/ci/benchmarks/.work/suite_${TIER}_${BENCH}}"
mkdir -p "$OUT/optimized"
: > "$OUT/metrics.jsonl"

[ -f "$BASE/tasks.json" ] || { echo "::warning::no tasks.json for $BENCH/$TIER — nothing to run"; echo "## ${TIER^} suite — $BENCH" > "$OUT/report.md"; echo "(no tasks defined for this tier)" >> "$OUT/report.md"; exit 0; }

# Resolve AGENT_MODEL/OPTIMIZER_MODEL to their provider (ibm-ete-int, ibm-ete, or
# ibm-rits — see resolve_provider.sh for the prefix scheme). Each is resolved
# independently: dispatching an ibm-rits agent_model with an ibm-ete-int (or ibm-ete)
# optimizer_model, or any other pairing, is a normal, deliberate combination, not an
# error.
# shellcheck source=ci/benchmarks/lib/resolve_provider.sh
. "$LIB_DIR/resolve_provider.sh"
# A model may be a PLAIN catalog name (ci/benchmarks/model_catalog.txt). ci_setup.sh's preflight
# picks its provider with live probes (RITS, then ibm-ete-int, then ibm-ete) and exports the
# result; use it, so this run talks to exactly the provider that was checked. Without that
# preflight (a laptop run), pin_model takes the first provider in order whose secrets are set.
# Either way AGENT_MODEL/OPTIMIZER_MODEL hold a prefixed id from here on, which is what the
# slot key, the progress lines and run.json record.
AGENT_MODEL="${AGENT_MODEL_RESOLVED:-$AGENT_MODEL}"
OPTIMIZER_MODEL="${OPTIMIZER_MODEL_RESOLVED:-$OPTIMIZER_MODEL}"
AGENT_MODEL="$(pin_model "$AGENT_MODEL")" || exit 1
OPTIMIZER_MODEL="$(pin_model "$OPTIMIZER_MODEL")" || exit 1
resolve_provider "$AGENT_MODEL"
AGENT_MODEL_WIRE="$RESOLVED_MODEL"; AGENT_API_BASE="$RESOLVED_API_BASE"; AGENT_API_KEY="$RESOLVED_API_KEY"
resolve_provider "$OPTIMIZER_MODEL"
OPTIMIZER_MODEL_WIRE="$RESOLVED_MODEL"; OPTIMIZER_API_BASE="$RESOLVED_API_BASE"; OPTIMIZER_API_KEY="$RESOLVED_API_KEY"
# The `claude` CLI (optimizer_skill: claude-code, invoked further down by
# `cap_evolve.cli run` / agent-optimize's host.py) reads ANTHROPIC_BASE_URL/
# ANTHROPIC_AUTH_TOKEN from the process environment — overriding them here, once, before
# either is invoked, is what makes an OPTIMIZER_MODEL on ibm-ete, or ibm-rits, actually
# reach that provider rather than silently keep talking to the ibm-ete-int gateway with a
# model id it doesn't recognise. lite-rits (ibm-rits) does NOT serve the Anthropic Messages
# API the CLI expects; an ibm-rits optimizer is re-pointed at a private proxy just below.
#
# This export is process-wide and OUTLIVES this block, which matters for the skillsbench/
# rfe-creator arms below: their in-sandbox agent also ultimately shells out to `claude`,
# and if it just inherited these same two vars it would silently run under the OPTIMIZER's
# provider/model instead of AGENT_MODEL's. Those two arms instead pass the agent's own
# credentials (AGENT_API_BASE/AGENT_API_KEY) through dedicated, adapter-specific vars
# (SKILLSBENCH_AGENT_*/RFE_AGENT_*) that their adapters check BEFORE falling back to
# ANTHROPIC_BASE_URL/ANTHROPIC_AUTH_TOKEN — see benchmarks/skillsbench/template/adapter.py's
# _gateway_env() and benchmarks/rfe_creator/template/adapter.py's _harness_env().
export ANTHROPIC_BASE_URL="$OPTIMIZER_API_BASE"
export ANTHROPIC_AUTH_TOKEN="$OPTIMIZER_API_KEY"
# An ibm-rits OPTIMIZER cannot use lite-rits for this: the claude CLI needs /v1/messages, and
# lite-rits answers that route with HTTP 500 (see rits_messages_proxy.sh). Start a private
# Anthropic-to-OpenAI proxy for the job, which re-points the two vars above at itself. This
# does not touch the agent's path: an ibm-rits AGENT keeps calling lite-rits's
# /chat/completions, which works.
if [ "$RESOLVED_PROVIDER" = "ibm-rits" ]; then
  # shellcheck source=ci/benchmarks/lib/rits_messages_proxy.sh
  . "$LIB_DIR/rits_messages_proxy.sh"
  start_rits_messages_proxy "$OPTIMIZER_MODEL_WIRE" "$OPTIMIZER_API_KEY" || exit 1
  # Kept for the artifacts; the proxy log holds requests and errors, never the key.
  trap 'cp "$RITS_PROXY_DIR/proxy.log" "$OUT/rits-messages-proxy.log" 2>/dev/null; stop_rits_messages_proxy' EXIT
fi
# NB: OPTIMIZER_MODEL itself is NEVER reassigned to the wire form here — it stays the
# CI-facing "ibm-ete-int/…"/"ibm-ete/…"/"ibm-rits/…"-prefixed alias, used for the
# progress line below and metrics.py's provenance display further down. resolve_provider
# DOES strip that prefix into OPTIMIZER_MODEL_WIRE (unlike this comment used to claim —
# resolve_provider.sh now rewrites the model id on purpose, see its own header comment).
# Every call site below that hands a model id to a provider ON THE WIRE, not just into a
# human-readable report, must use the _WIRE variant: capevolve.yaml's `optimizer_model:`
# key and the agent-mode host.py invocation both pass this straight to the `claude` CLI's
# own --model flag (core/cap_evolve/cli.py:711 and :902), so an un-stripped CI prefix
# there is not provenance text, it's a broken subprocess argument.

export PYTHONPATH="$REPO/core:$REPO"
export CAPEVOLVE_SKILLS_DIR="$REPO/skills"

# All task ids for this tier (this run optimizes them together). Agent is uniform across a
# tier; take the first task's agent and warn if the file mixes agents (this script can't mix).
readarray -t IDS < <("$PY" - "$BASE/tasks.json" <<'PY'
import json,sys
for t in json.load(open(sys.argv[1])):
    print(t["id"])
PY
)
[ "${#IDS[@]}" -gt 0 ] || { echo "::warning::tasks.json empty for $BENCH/$TIER"; echo "## ${TIER^} suite — $BENCH" > "$OUT/report.md"; echo "(no tasks)" >> "$OUT/report.md"; exit 0; }
# AGENT_MODEL (env — the workflow's `agent_model` input, or its default) is
# AUTHORITATIVE: it's what this run actually uses. tasks.json's per-task "agent"
# field is PROVENANCE, not a pin to enforce — it records which model a tier's tasks were
# curated/measured against (e.g. pilot/tasks.json's "agent" names the one model the whole
# tier exists to validate — see make_pilot.py's AGENT). Picking a different agent_model on
# dispatch is a normal, deliberate thing to do (that IS the benchmark), so a mismatch is
# informational, never a "::warning::" — a same-every-time warning trains people to stop
# reading warnings (#420 item 10).
"$PY" - "$BASE/tasks.json" "$AGENT_MODEL_WIRE" "$BENCH/$TIER" <<'PY'
import json,sys
ts=json.load(open(sys.argv[1]))
agents={t.get("agent") for t in ts if t.get("agent")}
env_model, tier = sys.argv[2], sys.argv[3]
if agents and agents != {env_model}:
    sys.stderr.write(f"::notice::tasks.json records {sorted(agents)} as the agent "
                      f"{tier}'s tasks were curated/measured against; this run uses "
                      f"{env_model!r} instead, which is expected when deliberately "
                      f"evaluating a different agent\n")
PY
IDS_CSV="$(IFS=,; echo "${IDS[*]}")"
echo ">>> $BENCH/$TIER — optimizing ${#IDS[@]} tasks together (agent=$AGENT_MODEL, ${ITER} iters)" >&2

# ---- scaffold ONE project over ALL tasks -----------------------------------
WORK="$REPO/ci/benchmarks/.work/suite_${TIER}_${BENCH}_proj"
# "$WORK.sealed" is where a reused run's carried-over seed test result lives (harness.py's
# _reused_seed_test_path, outside $WORK so the optimizer can't read it) — a sibling of $WORK, so
# wiping only $WORK (e.g. a local re-run without a clean checkout) would leave it behind for a
# later run at this same fixed path to stumble onto. harness.reused_seed_test only trusts it when
# the run that finds it reused a baseline itself, but nothing should outlive the job regardless.
rm -rf "$WORK" "$WORK.sealed"; mkdir -p "$WORK/.capevolve/project/adapters" "$WORK/.capevolve/project/inputs"
PROJ="$WORK/.capevolve/project"
TPL="$REPO/benchmarks"
cp "$TPL/_shared/model_config.py" "$PROJ/adapters/" 2>/dev/null || true

case "$BENCH" in
  tau2|tau2_harness)
    cp "$TPL/tau2/template/adapter.py" "$PROJ/adapters/"
    cp -R "$REPO/benchmarks/tau2/examples/airline/seed_capability" "$PROJ/seed_capability"
    # tau2's FULL editable surface, for every tier (smoke/full/integration all reach here):
    # policy/policy.md (the agent's system prompt) AND tools/tools.py + reference/data_model.py
    # (the tool code it calls). Both capability skills are declared so both sets of rules
    # validate the candidate and both guidance docs reach the optimizer.
    #
    # This is the maximum that applies, not a subset. The other two capability skills are
    # deliberately absent: `mcp-tool` is for a toolset served by an EXTERNAL MCP server and
    # forbids editing tool code (its own SKILL.md says to use `tools` when the agent owns its
    # tools, which here it does), and `skill-package` optimizes a SKILL.md package, which this
    # seed is not. Adding either would narrow or invalidate the surface, not widen it.
    #
    # NB `capabilities` selects which capability `validate()` runs and which guidance is
    # surfaced — it does NOT gate writes. Declaring `tools` therefore does not by itself make
    # an optimizer USE it: on smoke run 32649063850 both candidates edited only policy.md
    # while tools.py sat writable and unopened. What closes that gap is naming the actual
    # files to the optimizer — the deterministic path's INSTRUCTIONS.md does, and agent mode's
    # briefing does it in host.py's `_surface_section`.
    CAPS="[system-prompt, tools]"
    if [ "$BENCH" = "tau2_harness" ]; then
      # The agent-harness A/B arm (#1018). EVERYTHING above and below is the plain tau2 leg —
      # same tasks, models, trials, iterations, gate — so dispatching both legs on one commit
      # measures what the agent-harness capability adds and nothing else. Three differences:
      #   1. the harness overlay (harness.json, harness_policy.json, memory/) joins the seed.
      #      Its values are plain tau2's (100 steps, no think tool, no nudge, no lessons), so
      #      the seed agent behaves like llm_agent. Its README stays out: system-prompt reads
      #      any top-level .md as prompt text.
      #   2. agent-harness joins the capability list (validate + guidance + optimizer brief);
      #   3. the default optimizer instructions get one appended section naming the harness
      #      files and the settings this adapter wires.
      HS="$REPO/benchmarks/tau2/examples/airline/harness_seed"
      cp "$HS/harness.json" "$HS/harness_policy.json" "$PROJ/seed_capability/"
      cp -R "$HS/memory" "$PROJ/seed_capability/memory"
      CAPS="[system-prompt, tools, agent-harness]"
      mkdir -p "$PROJ/optimizer"
      cp "$REPO/benchmarks/_scaffold/project/optimizer/INSTRUCTIONS.md" "$PROJ/optimizer/INSTRUCTIONS.md"
      cat "$HS/OPTIMIZER_NOTE.md" >> "$PROJ/optimizer/INSTRUCTIONS.md"
      OPT_INSTRUCTIONS="$PROJ/optimizer/INSTRUCTIONS.md"
    fi
    cat > "$WORK/.env" <<ENV
MODEL=litellm_proxy/$AGENT_MODEL_WIRE
LITELLM_PROXY_API_BASE=$AGENT_API_BASE
LITELLM_PROXY_API_KEY=$AGENT_API_KEY
MAX_TOKENS=8000
TEMPERATURE=0.0
ENV
    export TAU2_MAX_CONCURRENCY=10
    ;;
  appworld)
    # AppWorld (benchmarks/appworld/examples/react_agent): AppWorld's official simplified ReAct code agent, prompt +
    # REPL helpers + API notes optimized. Adapter, seed and optimizer instructions come from the
    # example, like the tau2_sierra arms, so CI runs exactly what a reviewer reads there.
    # ci_setup.sh built $AW_EVAL (AppWorld, root_opt, lint cache, reference) in the runner cache.
    AW_EX="$REPO/benchmarks/appworld/examples/react_agent"
    : "${AW_EVAL:?AW_EVAL unset: run ci/benchmarks/lib/ci_setup.sh appworld first}"
    [ -f "$AW_EVAL/lint_cache.json" ] || { echo "::error:: $AW_EVAL/lint_cache.json missing (ci_setup.sh appworld)"; exit 1; }
    cp "$AW_EX/adapters/adapter.py" "$AW_EX/adapters/aw_agent.py" "$AW_EX/adapters/lints.py" "$PROJ/adapters/"
    cp -R "$AW_EX/seed_capability" "$PROJ/seed_capability"
    # The example's optimizer instructions, rendered the way setup_project.sh renders them,
    # pinned ABSOLUTE (#252).
    mkdir -p "$PROJ/optimizer"
    sed -e "s|{AW_REFERENCE}|$AW_EVAL/reference|g" -e "s|{AW_LINT_CACHE}|$AW_EVAL/lint_cache.json|g" \
        -e "s|{AW_PY}|$PY|g" -e "s|{AW_LINTS}|$AW_EX/adapters/lints.py|g" \
        "$AW_EX/optimizer/INSTRUCTIONS.template.md" > "$PROJ/optimizer/INSTRUCTIONS.md"
    OPT_INSTRUCTIONS="$PROJ/optimizer/INSTRUCTIONS.md"
    CAPS="[system-prompt, tools]"
    EXTRA_YAML="actions: [edit]
capability_sources: [reference/api_index.md, reference/react_agent_notes.md]
runner_repo_path: \"$AW_EVAL/reference\"
orchestration_mode: deterministic
memory_skill: md-files
protected_paths: [default]"
    # The agent reaches AGENT_MODEL through its provider's LiteLLM gateway (lite-rits for an
    # ibm-rits model), OpenAI-compatible, keyed with the gateway's bearer key. The key is never
    # exported: like a local run, each episode worker reads it from AW_SECRETS_FILE and drops it.
    AW_SECRETS="$WORK/aw_secrets.env"
    ( umask 077; printf 'AW_AGENT_KEY=%s\n' "$AGENT_API_KEY" > "$AW_SECRETS" )
    export AW_SECRETS_FILE="$AW_SECRETS" AW_KEY_ENV=AW_AGENT_KEY AW_KEY_HEADER=bearer
    export AW_MODEL_NAME="litellm_proxy/$AGENT_MODEL_WIRE" AW_MODEL_URL="$AGENT_API_BASE"
    export AW_WORKERS="${AW_WORKERS:-8}" AW_SCRATCH="$WORK/aw_scratch"
    # Isolation as in a local run (README: Isolation): every optimizer call goes through the
    # example's claude shim, with the rendered settings. The runner's own sandbox is the default.
    export AW_ISOLATION="${AW_ISOLATION:-sandbox}"
    mkdir -p "$PROJ/sandbox"
    for t in optimizer-sandbox optimizer-permissions; do
      sed -e "s|@AW_EVAL@|$AW_EVAL|g" -e "s|@AW_SECRETS_FILE@|$AW_SECRETS|g" \
          "$AW_EX/sandbox/$t.template.json" > "$PROJ/sandbox/$t.json"
    done
    case "$AW_ISOLATION" in
      sandbox)   export AW_CLAUDE_SETTINGS="$PROJ/sandbox/optimizer-sandbox.json" ;;
      namespace) export AW_CLAUDE_SETTINGS="$PROJ/sandbox/optimizer-permissions.json" ;;
      *) echo "::error:: AW_ISOLATION must be sandbox or namespace" >&2; exit 2 ;;
    esac
    export PATH="$AW_EX/sandbox:$PATH"
    : > "$WORK/.env"
    ;;
  tau2_sierra|tau2_sierra_blackbox)
    # The two DELIVERY ARMS of benchmarks/tau2/examples/sierra_airline, on vanilla sierra-research tau2
    # pinned at the example's TAU2_REFERENCE_SHA. Same 50 airline tasks as the `tau2` leg above,
    # same tier ids, but a different question: `tau2` asks "can the optimizer improve the agent's
    # prompt+tools", these ask "does the candidate still land when it is delivered THIS way" — in
    # the runner's own process (direct) or through the Skillberry Store + Proxy-Agent (blackbox).
    # direct-vs-blackbox is the comparison; neither is comparable to the `tau2` leg, whose
    # capability surface includes policy.md and whose tau2 checkout is unpinned.
    #
    # Everything comes from benchmarks/tau2/examples/sierra_airline/, not benchmarks/tau2/template/:
    # the example is the single source of truth, and a copy under template/ would be free to drift
    # from the code a reviewer reads.
    # tau2 itself is never edited — tau2_tailoring.py supplies what each arm needs from outside.
    case "$BENCH" in
      tau2_sierra)          ARM=direct ;;
      tau2_sierra_blackbox) ARM=blackbox ;;
    esac
    ARM_DIR="$REPO/benchmarks/tau2/examples/sierra_airline/$ARM"
    [ -d "$ARM_DIR" ] || { echo "::error:: no such arm: $ARM_DIR"; exit 2; }
    cp "$ARM_DIR/adapters/adapter.py" "$ARM_DIR/adapters/tau2_tailoring.py" "$PROJ/adapters/"
    rm -rf "$PROJ/seed_capability"; cp -R "$ARM_DIR/seed_capability" "$PROJ/seed_capability"
    # The arm's own optimizer instructions, pinned ABSOLUTE. The generic template speaks of
    # policy.md + tools.py; the direct arm has no policy surface and the blackbox arm's artifact is a
    # skill package, so the shared text would send the optimizer looking for files that are not
    # there. Absolute because a relative value resolves against different cwds in check vs run
    # and can silently fall back to the generic template (#252).
    mkdir -p "$PROJ/optimizer"; cp "$ARM_DIR/optimizer/INSTRUCTIONS.md" "$PROJ/optimizer/"
    OPT_INSTRUCTIONS="$PROJ/optimizer/INSTRUCTIONS.md"
    CAPS="[tools]"          # both arms: the agent's TOOL SURFACE only, exactly as their specs say
    # The pinned tau2 checkout ci_setup.sh installed, as READ-ONLY context for the optimizer
    # (real tool implementations, task definitions, reward checks). ABSOLUTE: the arms' committed
    # specs use a project-relative '../../vendor/tau2-bench', which resolves to nothing from
    # ci/benchmarks/.work/<...>/.capevolve/project.
    _CI_CACHE="${CAPEVOLVE_CI_CACHE:-$HOME/.cache/capevolve-ci}"
    TAU2_DIR="${TAU2_SIERRA_DIR:-$_CI_CACHE/tau2-sierra}"
    # In CI the "Setup runner env" step always precedes "Run suite", so this only fires for a
    # local invocation — name the command rather than asking whether it ran.
    [ -d "$TAU2_DIR/.git" ] || {
      echo "::error:: no tau2-bench checkout at $TAU2_DIR"
      echo "::error:: Run the setup step for this bench first:"
      echo "::error::   bash ci/benchmarks/lib/ci_setup.sh $BENCH"
      echo "::error:: It clones sierra-research/tau2-bench at TAU2_REFERENCE_SHA, installs it into"
      echo "::error:: the cached venv, and (for the blackbox arm) provisions the Skillberry stack."
      exit 1; }
    # The pin again, right before any rollout: a cache moved between setup and run must not run.
    TAU2_REF="$(sed -n 's/^TAU2_REFERENCE_SHA="\([0-9a-f]\{40\}\)"$/\1/p' "$ARM_DIR/setup.sh")"
    [ -n "$TAU2_REF" ] && [ "$(git -C "$TAU2_DIR" rev-parse HEAD)" = "$TAU2_REF" ] || {
      echo "::error:: $TAU2_DIR is at $(git -C "$TAU2_DIR" rev-parse HEAD 2>/dev/null), not the example's"
      echo "::error:: TAU2_REFERENCE_SHA ${TAU2_REF:-<missing>} — re-run ci_setup.sh $BENCH"
      exit 1; }
    # tau2_tailoring names the tau2 commit in its errors from the project's vendor/tau2-bench.COMMIT.
    mkdir -p "$WORK/vendor"; echo "$TAU2_REF" > "$WORK/vendor/tau2-bench.COMMIT"
    # Credentials. The arms' adapters read OPENAI_BASE_URL / OPENAI_API_KEY (litellm's `openai/`
    # route), not the LITELLM_PROXY_* names the tau2 leg uses; the ete-litellm gateway answers
    # both, so the same secret pair serves both. Written to .env AND exported: the adapters walk
    # to the nearest ancestor .env and `setdefault`, so the export wins and the file is what
    # `store: git` can show a reviewer.
    cat > "$WORK/.env" <<ENV
OPENAI_BASE_URL=$ANTHROPIC_BASE_URL
OPENAI_API_BASE=$ANTHROPIC_BASE_URL
OPENAI_API_KEY=$ANTHROPIC_AUTH_TOKEN
ENV
    export OPENAI_BASE_URL="$ANTHROPIC_BASE_URL" OPENAI_API_BASE="$ANTHROPIC_BASE_URL"
    export OPENAI_API_KEY="$ANTHROPIC_AUTH_TOKEN"
    export TAU2_USER_MODEL="$AGENT_MODEL_WIRE"          # the user simulator, both arms
    # The agent under test is the GATEWAY model on both arms. The blackbox adapter routes the
    # agent to the sentinel itself and passes this model to the Proxy-Agent as SPA_MODEL_NAME, so
    # it must never be the sentinel here.
    export TAU2_AGENT_MODEL="$AGENT_MODEL_WIRE"
    export TAU2_LLM_TIMEOUT="${TAU2_LLM_TIMEOUT:-240}"
    export TAU2_LLM_RETRIES="${TAU2_LLM_RETRIES:-2}"
    export TAU2_INFRA_RETRIES="${TAU2_INFRA_RETRIES:-2}"
    if [ "$ARM" = "direct" ]; then
      # In-process delivery: no service to start, so nothing here mirrors the blackbox block below.
      export TAU2_MAX_CONCURRENCY="${TAU2_MAX_CONCURRENCY:-10}"
      EXTRA_YAML="actions: [edit]
capability_sources: [seed_capability/reference/data_model.py]
protected_paths: [\"reference/*\"]
runner_repo_path: \"$TAU2_DIR\""
    else
      # Blackbox delivery via the Skillberry Proxy-Agent. Three services, and the run owns their lifecycle: ci_setup.sh provisioned
      # them but deliberately did not start them (starting on the operator's behalf during
      # provisioning is the anti-pattern the intervention skill calls out).
      #
      # Only ONE candidate is in flight per evaluation, so parallel rollouts all want the same
      # skill the proxy is already bound to.
      export TAU2_MAX_CONCURRENCY="${TAU2_MAX_CONCURRENCY:-4}"
      # What the proxy calls upstream. The adapter passes it to restart_spa() on every deploy; set
      # here too so the first start_spa() below binds the right model. openai/ is the litellm
      # route for a gateway id — adding it twice 404s.
      case "$AGENT_MODEL_WIRE" in
        openai/*) export SPA_MODEL_NAME="${SPA_MODEL_NAME:-$AGENT_MODEL_WIRE}" ;;
        *)        export SPA_MODEL_NAME="${SPA_MODEL_NAME:-openai/$AGENT_MODEL_WIRE}" ;;
      esac
      echo "  Blackbox upstream model: $SPA_MODEL_NAME (agent model: $TAU2_AGENT_MODEL, via the sentinel)"
      # Same vendor dir ci_setup.sh provisioned into. blackbox_env recomputes this from the
      # environment in every process, so setup and run must agree or the run re-clones.
      export SPA_VENDOR_DIR="${SPA_VENDOR_DIR:-${CAPEVOLVE_CI_CACHE:-$HOME/.cache/capevolve-ci}/spa-vendor}"
      # Service logs are not ours to manage: each service rotates its own from inside the process
      # holding the fd. This leg only reads bounded tails on the way out, from paths blackbox_env
      # exports so they cannot drift from what the stack writes.
      SPA_LOGS="$( cd "$REPO" && "$PY" - <<'PYEOF' 2>/dev/null || true
import sys
sys.path.insert(0, "skills/interventions/llm-proxies/blackbox/scripts")
import blackbox_env
print(" ".join((blackbox_env.AGENT_LOG_FILE, blackbox_env.STORE_LOG_FILE,
                blackbox_env.AGENT_TOOLS_LOG_FILE, blackbox_env.STORE_TOOLS_LOG_FILE)))
PYEOF
)"
      ENV_PORT="${ENV_PORT:-8004}"
      export SPA_REMOTE_ENV_URL="${SPA_REMOTE_ENV_URL:-http://127.0.0.1:$ENV_PORT}"
      # Not a Skillberry service, so blackbox_env does not launch it — but its log is ours to bound.
      # /tmp like the stack's other three, rotated by blackbox_env's helper rather than a second one.
      ENV_LOG=/tmp/env_manager.log
      # Per-service "did THIS leg start it" flags (#509): only a service this leg started gets
      # torn down on exit below — one this leg merely adopted is left running for whoever else is
      # using it (a sibling leg on the same serialized runner, finishing first, must not kill the
      # service the other is mid-rollout on).
      ENV_STARTED=0
      ENV_PID=""
      STORE_STARTED=0
      SPA_STARTED=0
      # TEAR DOWN on the way out, unlike the arm's run.sh which deliberately leaves the stack up
      # for a human to poke at. CI has no such operator, and a leftover proxy still bound to the
      # PREVIOUS leg's skill is a silent wrong-candidate hazard for whatever runs next. But ONLY
      # what THIS leg started (#509): an adopted store/SPA/env-manager is a sibling leg's, still
      # in use, and killing it would fail every rollout that leg has left.
      # `|| true` throughout: a failed teardown must not turn a finished run into a failed job.
      # Installed HERE, before anything is started, not after: a later `exit 1` (the domain
      # check, the env manager never healthy, the stack failing to start) must still tear down
      # whatever this leg already started before failing — the flags above are all still 0/""
      # at this point, so the trap is a no-op until one of them flips.
      _blackbox_teardown() {
        if [ "$STORE_STARTED" = "1" ] || [ "$SPA_STARTED" = "1" ]; then
          ( cd "$REPO" && CAPEVOLVE_SKILLS_DIR="$REPO/skills" SPA_STARTED="$SPA_STARTED" \
              STORE_STARTED="$STORE_STARTED" "$PY" - <<'PYEOF' || true
import os, sys
sys.path.insert(0, "skills/interventions/llm-proxies/blackbox/scripts")
import blackbox_env
if os.environ.get("SPA_STARTED") == "1":
    blackbox_env.stop_spa()
if os.environ.get("STORE_STARTED") == "1":
    blackbox_env.stop_store()
print("  Skillberry stack stopped (only what this leg started)")
PYEOF
          ) || true
        else
          echo "  Skillberry stack adopted, not started by this leg — leaving it running"
        fi
        # blackbox_env does not own the tau2 Environment Manager — it is tau2's service. Stop it
        # by the PID captured at start, not a pattern match: once the port is no longer a fixed
        # constant across legs (#509's later step), a pattern kill could still hit a sibling's.
        # kill -0 first: this leg's own process may already be gone (e.g. it crashed on its own
        # between start and teardown), and signalling a PID the kernel has since reused for an
        # unrelated process would be a different, worse bug than the one this guards against.
        if [ "$ENV_STARTED" = "1" ]; then
          if [ -n "$ENV_PID" ]; then
            kill -0 "$ENV_PID" 2>/dev/null && kill "$ENV_PID" 2>/dev/null || true
          else
            pkill -f "EnvironmentManager(host='127.0.0.1', port=$ENV_PORT)" 2>/dev/null || true
          fi
        fi
        # Bounded tails into the artifacts, originals untouched: their owners rotate them, and
        # truncating a file whose fd a live process holds fights that owner.
        for _src in $SPA_LOGS "$ENV_LOG"; do
          [ -f "$_src" ] || continue
          tail -c 2097152 "$_src" > "$OUT/blackbox-$(basename "$_src").tail" 2>/dev/null || true
        done
      }
      trap _blackbox_teardown EXIT
      # Fronts the airline env over HTTP; the store's executor calls it per rollout. Start only if
      # nothing is listening — a leg following another on this serialized runner finds a live one.
      # Probe /status, as the arm's run.sh does: vanilla tau2's EnvironmentManager serves it
      # (not /health), so probing anything else reports a healthy service as dead.
      if curl -sf -o /dev/null --max-time 3 "http://127.0.0.1:$ENV_PORT/status"; then
        echo "  tau2 environment service already up on $ENV_PORT — confirming it serves domain 'airline'"
        # A bare liveness probe only proves something answers on the port, not that it is tau2's
        # EnvironmentManager with the "airline" domain tau2 registers on import (e.g. one started
        # from a venv without tau2 installed would be adopted here and then fail per-rollout at
        # registry.get_env_constructor). environment_manager.py exposes no domain-listing route —
        # only start_environment/{id}/tools/{id}/trajectory/{id}/info/stop_environment — so the
        # cheapest correct check is the real thing: start an "airline" environment, then stop it.
        _env_id="$(curl -sf --max-time 5 -X POST "http://127.0.0.1:$ENV_PORT/start_environment" \
          -H 'Content-Type: application/json' -d '{"domain":"airline"}' 2>/dev/null \
          | "$PY" -c 'import json,sys
try:
    print(json.load(sys.stdin).get("env_id") or "")
except Exception:
    print("")' 2>/dev/null)"
        if [ -z "$_env_id" ]; then
          echo "::error:: adopted tau2 environment service on $ENV_PORT does not serve domain 'airline' — refusing to use it"
          exit 1
        fi
        curl -sf --max-time 5 -X POST "http://127.0.0.1:$ENV_PORT/$_env_id/stop_environment" -o /dev/null 2>/dev/null || true
        echo "  confirmed"
      else
        echo "  starting tau2 environment service -> $ENV_LOG"
        # Rotate ONLY inside this branch, where we are about to launch: rotating a log the
        # running env manager holds open leaves it appending to a deleted inode while the fresh
        # file stays empty (see rotate_if_large in blackbox_env).
        ( cd "$REPO" && "$PY" -c "import sys
sys.path.insert(0, 'skills/interventions/llm-proxies/blackbox/scripts')
import blackbox_env; blackbox_env.rotate_if_large('$ENV_LOG')" ) \
          || echo "::warning:: could not rotate $ENV_LOG (continuing; it may grow unbounded)"
        # LITELLM_LOCAL_MODEL_COST_MAP=True skips litellm's doomed remote cost-map fetch, which
        # otherwise stalls startup until it times out.
        # `exec` inside the subshell so backgrounding IT (not a command inside it) makes $!
        # below the python process's own PID — nohup does not fork, so the PID survives both
        # execs. Needed to kill exactly this process at teardown instead of a pattern match
        # that would also hit a sibling leg's manager once ports are no longer unique (#509).
        ( cd "$REPO" && exec env LITELLM_LOCAL_MODEL_COST_MAP=True nohup "$PY" -c "
import asyncio
from tau2.orchestrator.environment_manager import EnvironmentManager
asyncio.run(EnvironmentManager(host='127.0.0.1', port=$ENV_PORT).run())
" ) > "$ENV_LOG" 2>&1 &
        ENV_PID=$!
        ENV_STARTED=1
        # POLL rather than sleep a fixed amount: importing tau2 pulls in litellm, so a cold
        # start is ~10s and a fixed sleep either wastes time or races the service.
        for _ in $(seq 1 60); do
          curl -sf -o /dev/null --max-time 2 "http://127.0.0.1:$ENV_PORT/status" && break
          sleep 1
        done
        curl -sf -o /dev/null --max-time 3 "http://127.0.0.1:$ENV_PORT/status" \
          || { echo "::error:: tau2 environment service did not come up on $ENV_PORT"
               tail -40 "$ENV_LOG" 2>/dev/null; exit 1; }
        echo "  healthy"
      fi
      # Store, then Proxy-Agent — ORDER MATTERS: the store must be healthy before the Proxy-Agent starts,
      # and the Proxy-Agent binds `my_skill` at start. Both starts are idempotent. Each one's
      # health is checked BEFORE starting it, so STORE_STARTED/SPA_STARTED (#509) record whether
      # THIS leg started it (vs. adopting one already healthy from a prior/sibling leg).
      # `| tee /dev/stderr`: start_store()'s own timeout is up to 90s — without this the CI log
      # goes silent for the whole wait. The pipe still lands in $_STACK_OUT (set -o pipefail
      # makes a python failure fail the pipeline, not tee's own exit status) for the
      # STORE_STARTED/SPA_STARTED markers below.
      _STACK_OUT="$( { cd "$REPO" && CAPEVOLVE_SKILLS_DIR="$REPO/skills" "$PY" - <<'PYEOF'
import json, sys
sys.path.insert(0, "skills/interventions/llm-proxies/blackbox/scripts")
import blackbox_env
blackbox_env.load_env()
store_was_up = blackbox_env.health_ok(blackbox_env.store_port())
blackbox_env.start_store()
spa_was_up = blackbox_env.health_ok(blackbox_env.SPA_PORT)
blackbox_env.start_spa("my_skill")
print("STORE_STARTED=" + ("0" if store_was_up else "1"))
print("SPA_STARTED=" + ("0" if spa_was_up else "1"))
print(json.dumps(blackbox_env.status()))
PYEOF
      } | tee /dev/stderr )" || { echo "::error:: could not start the Skillberry stack (Store + Proxy-Agent)"; exit 1; }
      STORE_STARTED="$(printf '%s\n' "$_STACK_OUT" | sed -n 's/^STORE_STARTED=//p')"
      SPA_STARTED="$(printf '%s\n' "$_STACK_OUT" | sed -n 's/^SPA_STARTED=//p')"
      EXTRA_YAML="actions: [edit]
capability_sources: [seed_capability/reference/data_model.py]
intervention: blackbox
skill_name: my_skill
protected_paths: [\"primitive_tools/*\", \"my_skill/SKILL.md\", \"reference/*\"]
runner_repo_path: \"$TAU2_DIR\""
    fi
    ;;
  swebench)
    # Harbor is the ONLY swebench path. The litellm single-shot adapter was removed: it needs
    # oracle code context to be viable, oracle context exists only for SWE-bench_Lite, and the
    # curated tiers are Verified-only (46 of full's 250 had it). Harbor's agent explores the
    # repo itself, so no oracle is required.
    # Harbor adapter reads os.environ (not .env/dotenv), so we export directly.
    cp "$TPL/generic/harbor/template/adapter.py" "$PROJ/adapters/"
    cp -R "$TPL/generic/harbor/template/seed_capability" "$PROJ/seed_capability"
    CAPS="[skill-package]"
    export HARBOR_DATASET=swe-bench/swe-bench-verified
    export HARBOR_AGENT=claude-code
    export HARBOR_MODEL="$AGENT_MODEL_WIRE"
    # Concurrency. 16 was WRONG and pilot run 31274531220 proved it: 34 of 50 tasks
    # infra-errored, the box sat at load 30 of 32 cores, and the failures were agent-bootstrap
    # (npm exit 126/128, NetworkConnectionError) plus CancelledError from rollouts starved of
    # time. The 16 came from idle-state headroom, which was the wrong measurement — a harbor
    # task is a container running a real test suite, not a spare core.
    # 6 is the retry value: comfortably under 32 cores with room for image builds alongside.
    # Explicit HARBOR_PARALLEL in the environment still wins, so this is a default, not a
    # policy. NB: it cannot be a workflow_dispatch input — that list is at its cap of 10.
    case "${TIER:-smoke}" in
      smoke) _hp_default=4 ;;
      *)     _hp_default=6 ;;
    esac
    export HARBOR_PARALLEL="${HARBOR_PARALLEL:-$_hp_default}"
    echo "harbor parallelism: $HARBOR_PARALLEL (tier=${TIER:-smoke})"
    # 1800s was too tight once containers contend: 8 of the pilot's 34 failures were
    # CancelledError, i.e. the rollout was still waiting when the clock ran out. 3600s.
    export HARBOR_TIMEOUT="${HARBOR_TIMEOUT:-3600}"
    # Harbor applies a SEPARATE 360s budget to agent SETUP (harbor/trial/trial.py:
    # _AGENT_SETUP_TIMEOUT_SEC = 360), independent of HARBOR_TIMEOUT above. Pilot run
    # 31331458168 lost 5 of its 6 infra-errored tasks to it:
    #
    #   AgentSetupTimeoutError: Agent setup timed out after 360.0 seconds
    #
    # Setup is not cheap on these images. Harbor first installs Node itself
    # (`apt-get install curl bash nodejs npm procps`) and then fetches claude-code — and on
    # Debian-based swebench images it takes the non-Alpine branch, `curl -fsSL https://…`,
    # rather than npm. So the pre-warmed npm cache does NOT shorten this path: it only helps
    # the Alpine branch. Both steps are network-bound and 6 containers do them concurrently.
    #
    # x3 -> 1080s. Raising the ceiling is the honest fix here; baking Node and claude-code
    # into the task images would remove the work entirely and is the better long-term answer.
    export HARBOR_EXTRA_FLAGS="${HARBOR_EXTRA_FLAGS:---agent-setup-timeout-multiplier 3}"
    echo "harbor extra flags: $HARBOR_EXTRA_FLAGS"
    export HARBOR_TASK_IDS="$IDS_CSV"
    # Keep harbor OFF the root filesystem. Pilot run 31297290155 failed 50/50 with
    #   #10 importing to docker
    #   #10 ERROR: failed to ingest "blobs/sha256/..."
    # because / was 100% full (250G, 169M free). Harbor writes a job directory per run under
    # /tmp — agent sessions, trajectories, per-task artifacts — and 43 of them had accumulated
    # for 622M, which on a full disk is the difference between building and not. Docker's
    # data-root is already on /vol; these were not.
    # $CAPEVOLVE_CI_CACHE is on /vol on this runner; fall back to /tmp if it is unset so a
    # laptop run behaves as before.
    _hb_jobs_base="${CAPEVOLVE_CI_CACHE:-${HOME}/.cache/capevolve-ci}"
    if mkdir -p "$_hb_jobs_base/harbor-jobs" 2>/dev/null; then
      export HARBOR_JOBS_DIR="${HARBOR_JOBS_DIR:-$_hb_jobs_base/harbor-jobs}"
      # Harbor and docker compose also scratch-write via TMPDIR (the compose override JSONs
      # land in /tmp/tmp*). Point those at the same volume.
      export TMPDIR="${TMPDIR:-$_hb_jobs_base/tmp}"; mkdir -p "$TMPDIR" 2>/dev/null || true
      echo "harbor job dir: $HARBOR_JOBS_DIR   TMPDIR: $TMPDIR"
    else
      echo "::warning:: could not create $_hb_jobs_base/harbor-jobs — harbor will use /tmp"
    fi
    # Point the in-container claude-code agent at the VPC gateway.
    # Without HARBOR_AGENT_BASE_URL the adapter's _build_agent_env() falls through to bare
    # ANTHROPIC_API_KEY mode, which sends the agent to api.anthropic.com — unreachable from
    # this runner and wrong for a LiteLLM key. Setting it makes the adapter export
    # ANTHROPIC_BASE_URL plus the SONNET/HAIKU/OPUS model aliases into the container, so
    # every agent call goes through the same gateway the optimizer uses.
    export HARBOR_AGENT_BASE_URL="${HARBOR_AGENT_BASE_URL:-$AGENT_API_BASE}"
    export HARBOR_AGENT_API_KEY="${HARBOR_AGENT_API_KEY:-$AGENT_API_KEY}"
    export ANTHROPIC_API_KEY="$AGENT_API_KEY"
    : > "$WORK/.env"
    ;;
  parsec)
    # Parsec = Red Hat's LLM-agentic troubleshooting tool. The aap2 sub-agent
    # is the subject. Harbor is the runner (same template as swebench), BUT
    # with HARBOR_LOCAL_ASIS=1 because Parsec's task dirs already ship per-task
    # task.toml + tests/verify.py + expected.json + a ubi9 Dockerfile — the
    # default package_dataset repacking would blow those away.
    #
    # LOCAL-ONLY / INTERNAL-ONLY. Deliberately absent from benchmarks.yml's
    # BENCHES, so nothing dispatches this in CI. Neither the dataset (RH's
    # harbor task tree, not in the public rhpds/parsec repo) nor the kaegis
    # simulators (github.ibm.com/kaegis/simulation-harness) exist outside
    # IBM/RH, so a GitHub-hosted or public run could only ever fail. See
    # ci/benchmarks/parsec/README.md.
    cp "$TPL/generic/harbor/template/adapter.py" "$PROJ/adapters/"
    cp -R "$TPL/generic/harbor/template/seed_capability" "$PROJ/seed_capability"
    CAPS="[system-prompt]"
    # HARBOR_DATASET is a per-TIER shadow of the RH task tree, regenerated
    # locally by the matching utils/patch-harbor-tasks*.sh — never committed
    # (same convention as skillsbench/spreadsheetbench: local dataset shadows
    # live under the gitignored e2e/).
    #
    #   smoke|pilot (v1) — 30 real-trace aap2 tasks, FOUR SHARED kaegis sim
    #     endpoints (aap2 :8086, github :8087, babylon :8088,
    #     provisions_db :8090) across every task. Icinga :8089 is optional
    #     (no aap2 task uses it; blocked on an api.json fix upstream).
    #     Producer: utils/patch-harbor-tasks.sh
    #   v2 — 10 authored bench-aap2-* tasks, ONE ISOLATED kaegis sim per task
    #     (:9086..:9095) seeded from that task's own seed.json. The tier's
    #     basis is harbor-tasks-v2.1, the downstream patch that fixes the
    #     three container-correctness bugs (MCP server name, verify.py prefix
    #     strip, host.containers.internal). Producers, in order:
    #       utils/patch-harbor-tasks-v2.sh   → harbor-tasks-v2
    #       utils/bake-aap2-skill.sh         → the kaegis skill artifacts
    #       utils/start-sims-v2.sh           → the 10 sims + per-task MCP URLs
    #       utils/patch-harbor-tasks-v2.1.sh → harbor-tasks-v2.1  (this default)
    case "${TIER:-smoke}" in
      v2) export HARBOR_DATASET="${PARSEC_HARBOR_TASKS_V2_DST:-$REPO/e2e/parsec/v2/harbor-tasks-v2.1}" ;;
      *)  export HARBOR_DATASET="${PARSEC_HARBOR_TASKS_DST:-$REPO/e2e/parsec/harbor-tasks-patched}" ;;
    esac
    [ -d "$HARBOR_DATASET" ] || { echo "::error:: parsec shadow tasks not found at $HARBOR_DATASET (set PARSEC_HARBOR_TASKS_V2_DST / PARSEC_HARBOR_TASKS_DST, or run the matching ci/benchmarks/parsec/utils/patch-harbor-tasks*.sh first — see ci/benchmarks/parsec/README.md)"; exit 1; }
    export HARBOR_LOCAL_ASIS=1
    export HARBOR_AGENT=claude-code
    export HARBOR_MODEL="$AGENT_MODEL_WIRE"
    case "${TIER:-smoke}" in
      smoke) _hp_default=2 ;;
      *)     _hp_default=4 ;;
    esac
    export HARBOR_PARALLEL="${HARBOR_PARALLEL:-$_hp_default}"
    export HARBOR_TIMEOUT="${HARBOR_TIMEOUT:-900}"
    export HARBOR_TASK_IDS="$IDS_CSV"
    # Job dir + TMPDIR on the shared cache volume, same rationale as swebench.
    _hb_jobs_base="${CAPEVOLVE_CI_CACHE:-${HOME}/.cache/capevolve-ci}"
    if mkdir -p "$_hb_jobs_base/harbor-jobs" 2>/dev/null; then
      export HARBOR_JOBS_DIR="${HARBOR_JOBS_DIR:-$_hb_jobs_base/harbor-jobs}"
      export TMPDIR="${TMPDIR:-$_hb_jobs_base/tmp}"; mkdir -p "$TMPDIR" 2>/dev/null || true
    fi
    # Route the in-container claude-code at the VPC gateway (same rationale as
    # swebench). Without HARBOR_AGENT_BASE_URL the adapter falls back to bare
    # api.anthropic.com which is unreachable from the runner.
    export HARBOR_AGENT_BASE_URL="${HARBOR_AGENT_BASE_URL:-$AGENT_API_BASE}"
    export HARBOR_AGENT_API_KEY="${HARBOR_AGENT_API_KEY:-$AGENT_API_KEY}"
    export ANTHROPIC_API_KEY="$AGENT_API_KEY"
    # BACKEND_MCP_URL retained for compatibility with any lingering ${VAR}
    # placeholder in task.toml (the v1 shadow patcher replaces most). Points at
    # the aap2 sim by default. Inert for v2, whose task.toml files carry a
    # concrete per-task host.containers.internal:908X URL baked in by
    # start-sims-v2.sh.
    export BACKEND_MCP_URL="${BACKEND_MCP_URL:-http://host.containers.internal:8086/mcp/sse}"
    : > "$WORK/.env"
    ;;
  skillsbench)
    cp "$TPL/skillsbench/template/adapter.py" "$PROJ/adapters/"
    SB_SRC="${SKILLSBENCH_SRC:-$REPO/e2e/skillsbench-src}"
    [ -d "$SB_SRC/tasks" ] || { echo "::error:: skillsbench clone not found at $SB_SRC (set SKILLSBENCH_SRC)"; exit 1; }
    SEED="$PROJ/seed_capability"; mkdir -p "$SEED"
    cp -R "$SB_SRC/tasks/offer-letter-generator/environment/skills/docx" "$SEED/docx"
    cp -R "$SB_SRC/tasks/exceltable-in-ppt/environment/skills/pptx"      "$SEED/pptx"
    cp -R "$SB_SRC/tasks/exceltable-in-ppt/environment/skills/xlsx"      "$SEED/xlsx"
    cp -R "$SB_SRC/tasks/pdf-excel-diff/environment/skills/pdf"          "$SEED/pdf"
    CAPS="[skill-package]"
    cat > "$WORK/.env" <<ENV
ANTHROPIC_BASE_URL=$AGENT_API_BASE
ANTHROPIC_AUTH_TOKEN=$AGENT_API_KEY
SKILLSBENCH_MODEL=$AGENT_MODEL_WIRE
SKILLSBENCH_TASKS_DIR=$SB_SRC/tasks
SKILLSBENCH_CONCURRENCY=10
ENV
    export SKILLSBENCH_MODEL="$AGENT_MODEL_WIRE"
    export SKILLSBENCH_TASKS_DIR="$SB_SRC/tasks"
    export SKILLSBENCH_CONCURRENCY=10
    # Dedicated agent-only credentials: the plain ANTHROPIC_BASE_URL/ANTHROPIC_AUTH_TOKEN
    # above (both the .env line and the process env) are already pinned to the OPTIMIZER's
    # provider a few lines up, so the adapter's _gateway_env() reads THESE instead — see
    # the comment on the ANTHROPIC_BASE_URL export above.
    export SKILLSBENCH_AGENT_BASE_URL="$AGENT_API_BASE"
    export SKILLSBENCH_AGENT_API_KEY="$AGENT_API_KEY"
    ;;
  spreadsheetbench)
    cp "$TPL/spreadsheetbench/template/adapter.py" "$PROJ/adapters/"
    cp -R "$TPL/spreadsheetbench/template/seed_capability" "$PROJ/seed_capability"
    # NO-SKILL CONTROL. Comparisons against published skill-optimization results (e.g.
    # SkillOpt, arXiv 2605.23904) report a "no skill" baseline: the same model with no skill
    # document at all. Our committed seed_capability/prompt.md is already a short expert
    # prompt (it states the answer_position restriction, literal-values-over-formulas, the
    # exact output_path and error-recovery), so a run against it measures "refine an existing
    # prompt", NOT "author a skill from nothing" — a materially easier task with far less
    # headroom. Blanking the seed reproduces their control; the adapter treats an EMPTY
    # prompt.md as "send no system message" and the harness's is_empty() path tells the
    # optimizer to author the capability from scratch.
    if [ "${SB_EMPTY_SEED:-0}" = "1" ] && [ "${SB_WARM_SEED:-0}" = "1" ]; then
      echo "::error:: SB_EMPTY_SEED and SB_WARM_SEED are mutually exclusive — 'no skill at all'" \
           "and 'start from an already-optimized skill' cannot both be the baseline." >&2
      exit 1
    fi
    if [ "${SB_EMPTY_SEED:-0}" = "1" ]; then
      # Clear EVERY surface the agent reads, not just the system prompt. The capability has two:
      # prompt.md and task_template.md. This flag was written in #281 when prompt.md was the whole
      # capability; #282 -- the very next PR -- made task_template.md optimizable and the flag was
      # not revisited, so run 36261022325 measured "no system prompt but keep the full tuned task
      # template" (2453 of 3418 bytes, 72% of the capability text) and reported it as no-skill.
      #
      # The two are cleared DIFFERENTLY, and the asymmetry is deliberate:
      #   prompt.md        BLANKED. Empty means no system message at all. A MISSING file falls
      #                    back to the adapter's built-in default prompt, which would measure
      #                    that default while claiming no skill.
      #   task_template.md REMOVED. A shipped file OVERRIDES the built-in _TASK_TEMPLATE, so
      #                    blanking it would hand the agent an empty user message -- no
      #                    instruction, no paths, no answer_position -- and score every task 0.
      #                    Removing it restores the built-in, which is the correct no-skill
      #                    condition and close to the reference paper's own Appendix E.1 prompt
      #                    (same fields, empty {skill_section}).
      : > "$PROJ/seed_capability/prompt.md"
      rm -f "$PROJ/seed_capability/task_template.md"
      echo ">>> spreadsheetbench: EMPTY seed (no-skill control) — prompt.md blanked," \
           "task_template.md removed (built-in _TASK_TEMPLATE applies)" >&2
    fi
    # WARM START. Learning was not cumulative: every run began from the pristine seed, so each
    # explored a different subset of rules and forgot the rest. Across the two pilots' champions,
    # 30799393875 learned "spill/volatile functions do not survive LibreOffice recalc — write the
    # literal" (_xlfn x4, TEXTJOIN x3) and fixed tasks 47741 and 51958; 30890657732 carried NONE
    # of it and both regressed. That is 2 tasks lost to forgetting, not to variance.
    #
    # seed_capability_warm/ is a verbatim optimizer artifact, never hand-edited — see its
    # PROVENANCE.md. A warm-started run's base->opt delta is NOT comparable to a pristine run's:
    # the baseline is already optimized, so the absolute score is higher and the measured gain
    # smaller. Hence opt-in only, and disclosed in runmeta.json as "warm_seed".
    if [ "${SB_WARM_SEED:-0}" = "1" ]; then
      WARM="$TPL/spreadsheetbench/template/seed_capability_warm"
      if [ ! -f "$WARM/prompt.md" ] || [ ! -f "$WARM/task_template.md" ]; then
        echo "::error:: SB_WARM_SEED=1 but $WARM is missing prompt.md/task_template.md" >&2
        exit 1
      fi
      cp "$WARM/prompt.md" "$WARM/task_template.md" "$PROJ/seed_capability/"
      echo ">>> spreadsheetbench: WARM seed — baseline is the champion of run 30890657732" \
           "(cand_0002, val 0.580). base->opt is NOT comparable to a pristine-seed run." >&2
    fi
    # Gate strictness vs scoring mode. Hard scoring makes per-task reward Bernoulli, which widens
    # the gate's SE, so the k_se that is sane under soft scoring rejects almost everything under
    # hard. This bit us twice and silently: pilots 30799393875 and 30890657732 both ran the
    # default k_se=1.0 against SB_SCORING=hard, and 30890657732's cand_0003 scored 0.600 — ABOVE
    # its accepted champion's 0.580 — and was rejected on a delta of 0.020. GATE_K_SE now blank-
    # defaults in the workflow so a tier's overrides.env can correct it (see full/pilot/
    # full_verified's GATE_K_SE=0.2), but a hard-scoring tier that omits that pairing would
    # silently reproduce the same wrongful reject — hard-fail instead of warning.
    if [ "${SB_SCORING:-soft}" = "hard" ]; then
      if awk "BEGIN{exit !(${GATE_K_SE:-0.2} >= 0.5)}"; then
        echo "::error:: SB_SCORING=hard with gate_k_se=${GATE_K_SE:-0.2}. Bernoulli per-task" \
             "reward widens the gate's SE, so real gains are likely to be REJECTED (run" \
             "30890657732 rejected a 0.600 candidate in favour of 0.580). Pair SB_SCORING=hard" \
             "with GATE_K_SE=0.2 in this tier's overrides.env, or dispatch gate_k_se=0.2." >&2
        exit 1
      fi
    fi
    # Prompt-only optimizer instructions. The default template shipped in
    # benchmarks/_scaffold/project/optimizer/INSTRUCTIONS.md is written for a capability that
    # includes TOOL CODE: it tells the optimizer to prefer in-body guards, names
    # `tools.py` and tau2's `get_*_details`, and its self-check demands "edits across BOTH
    # policy.md AND tools.py". This capability is `[system-prompt]` — one prompt.md, no
    # tools — so that guidance sends the optimizer hunting for code to change (in run
    # 30691123806 it went and edited adapter.py). The harness picks up
    # $PROJ/optimizer/INSTRUCTIONS.md automatically, and OPT_INSTRUCTIONS pins it by
    # absolute path so it cannot silently fall back to the generic template (#252). No
    # core change is needed either way.
    mkdir -p "$PROJ/optimizer"
    cp "$REPO/benchmarks/_scaffold/project/optimizer/INSTRUCTIONS.prompt-only.md" \
       "$PROJ/optimizer/INSTRUCTIONS.md"
    # NAME THE ARTIFACTS. The shared template speaks of "the prompt" in the singular and the
    # rendered instructions mention no filename at all, so an optimizer handed TWO editable
    # files reasonably edits only the obvious one: in pilot 30736646559 it reported "all in
    # prompt.md — the system prompt" and never touched task_template.md, leaving the unlocked
    # surface inert. Both files are in its workdir; it just had no reason to know the second
    # one was fair game. This appendix is benchmark-specific, which is why it lives here
    # rather than in the shared template.
    cat >> "$PROJ/optimizer/INSTRUCTIONS.md" <<'OPTNOTE'

## The TWO files you may edit (this benchmark)
Your capability is BOTH of these, and an iteration that only touches the first is leaving
most of the agent's instruction surface untouched:

1. **`prompt.md`** — the agent's SYSTEM message: who it is, how it should work, what to
   check. ~40% of the words the agent reads.

2. **`task_template.md`** — the agent's FIRST USER message: how the job is framed, what each
   field means, and the interaction contract. ~60% of the words the agent reads. It is
   ordinary prose and you may reword, restructure, add to, or DELETE from it — including
   guidance that is actively unhelpful. (Read it critically: a line telling the agent it is
   finished as soon as an output file exists will discourage it from verifying values, which
   is the most common way tasks fail here.)

   The `{placeholders}` in it are filled in per task and are LOAD-BEARING. Keep every one of
   `{instruction}` `{spreadsheet_path}` `{spreadsheet_content}` `{instruction_type}`
   `{answer_position}` `{output_path}`; `{max_turns}` is optional; invent no others; write a
   literal brace as `{{` or `}}`. Break that and EVERY task scores 0 — the agent is never
   told where to write its answer — so the candidate is rejected outright.

Decide per cluster which file is the right place to fix it, and say which you chose in
PROCESS.md.
OPTNOTE
    OPT_INSTRUCTIONS="$PROJ/optimizer/INSTRUCTIONS.md"
    SB_CACHE="${CAPEVOLVE_CI_CACHE:-$HOME/.cache/capevolve-ci}/spreadsheetbench-data"
    SB_DEFAULT="$SB_CACHE/sample_data_200"
    # pilot draws its tasks from full's train split, so it needs the 912-task dataset too.
    case "$TIER" in full|pilot) SB_DEFAULT="$SB_CACHE/all_data_912_v0.1";; esac
    # full_verified is the OTHER dataset variant (see fetch_data.sh) — a different download
    # and layout, not a subset of the 912 archive. Without this arm, a direct
    # `TIER=full_verified` invocation without SPREADSHEETBENCH_DATA_DIR set (e.g. locally,
    # bypassing ci_setup.sh) would silently fall through to the sample_200 fallback above
    # and score the wrong benchmark under the full_verified tier's name.
    case "$TIER" in full_verified) SB_DEFAULT="$SB_CACHE/spreadsheetbench_verified_400";; esac
    # SPREADSHEETBENCH_DATA_DIR is expected to be set (and exported to GITHUB_ENV) by
    # ci_setup.sh, which calls fetch_data.sh and echoes the resolved path. When running
    # locally without ci_setup.sh, the SB_DEFAULT fallback is used instead.
    SB_DATA="${SPREADSHEETBENCH_DATA_DIR:-$SB_DEFAULT}"
    # The agent's sandbox mounts a gold-free COPY of the data (inputs + writable outputs/), not $SB_DATA, whose
    # answer workbooks would otherwise be listable and readable by agent-generated code (#782). Gold is still read
    # from $SB_DATA at scoring time. SB_AGENT_VIEW=0 (with SB_ALLOW_GOLD_IN_MOUNT=1) restores the old shared mount. Per-rollout outputs now live in
    # the view, so the kept-run slot below reads them from there.
    SB_AGENT_VIEW="${SB_AGENT_VIEW:-1}"
    SB_VIEW_DIR="$WORK/sb_agent_view"
    SB_OUT_ROOT="$SB_DATA"; [ "$SB_AGENT_VIEW" = "1" ] && SB_OUT_ROOT="$SB_VIEW_DIR"
    [ -f "$SB_DATA/dataset.json" ] || { echo "::error:: spreadsheetbench dataset not found at $SB_DATA (run ci/benchmarks/spreadsheetbench/fetch_data.sh or set SPREADSHEETBENCH_DATA_DIR)"; exit 1; }
    # full runs 912 tasks in one go — bump container concurrency over smoke's default
    # (still bounded; each container is ~8GB RAM / 2 CPU, see adapter.py's NOTE ON SCORING)
    # unless the caller already pinned SPREADSHEETBENCH_CONCURRENCY explicitly.
    SB_CONCURRENCY_DEFAULT=4
    case "$TIER" in full|pilot|full_verified) SB_CONCURRENCY_DEFAULT=8;; esac
    # Rounds of code-exec interaction the agent gets per task. SkillOpt runs SpreadsheetBench
    # as "multi-round codegen with up to 30 turns" (arXiv 2605.23904), and the adapter's own
    # default is 5 — a real handicap on a multi-round benchmark, so full (the comparison tier)
    # matches 30. Smoke stays at 5 to keep it a cheap, fast signal whose numbers remain
    # comparable to its own history. Override with SPREADSHEETBENCH_MAX_TURNS.
    SB_MAX_TURNS_DEFAULT=5
    # pilot exists to MEASURE the full tier, so it must match full's turn budget. full_verified is
    # the other comparison tier (the verified 400-task release) and matches it for the same
    # reason: the turn budget is part of what is being compared, not an implementation detail.
    case "$TIER" in full|pilot|full_verified) SB_MAX_TURNS_DEFAULT=30;; esac
    CAPS="[system-prompt]"
    cat > "$WORK/.env" <<ENV
MODEL=litellm_proxy/$AGENT_MODEL_WIRE
LITELLM_PROXY_API_BASE=$AGENT_API_BASE
LITELLM_PROXY_API_KEY=$AGENT_API_KEY
MAX_TOKENS=8000
TEMPERATURE=0.0
SPREADSHEETBENCH_HARNESS_DIR=$REPO/benchmarks/spreadsheetbench/harness
SPREADSHEETBENCH_DATA_DIR=$SB_DATA
SPREADSHEETBENCH_AGENT_VIEW=$SB_AGENT_VIEW
SPREADSHEETBENCH_ALLOW_GOLD_IN_MOUNT=${SB_ALLOW_GOLD_IN_MOUNT:-0}
SPREADSHEETBENCH_AGENT_VIEW_DIR=$SB_VIEW_DIR
SPREADSHEETBENCH_TASK_IDS=$IDS_CSV
SPREADSHEETBENCH_CONCURRENCY=${SPREADSHEETBENCH_CONCURRENCY:-$SB_CONCURRENCY_DEFAULT}
SPREADSHEETBENCH_MAX_TURNS=${SPREADSHEETBENCH_MAX_TURNS:-$SB_MAX_TURNS_DEFAULT}
SPREADSHEETBENCH_SCORING=${SB_SCORING:-soft}
SPREADSHEETBENCH_REWARD_RECALC=${SB_REWARD_RECALC:-0}
ENV
    export SPREADSHEETBENCH_HARNESS_DIR="$REPO/benchmarks/spreadsheetbench/harness"
    export SPREADSHEETBENCH_DATA_DIR="$SB_DATA"
    export SPREADSHEETBENCH_AGENT_VIEW="$SB_AGENT_VIEW" SPREADSHEETBENCH_AGENT_VIEW_DIR="$SB_VIEW_DIR"
    export SPREADSHEETBENCH_ALLOW_GOLD_IN_MOUNT="${SB_ALLOW_GOLD_IN_MOUNT:-0}"
    if [ "$SB_AGENT_VIEW" != "1" ] && [ "${SB_ALLOW_GOLD_IN_MOUNT:-0}" != "1" ]; then
      echo "::error:: SB_AGENT_VIEW=0 mounts the gold answers into the agent sandbox (#782); also set SB_ALLOW_GOLD_IN_MOUNT=1 to accept that." >&2
      exit 1
    fi
    if [ "$SB_AGENT_VIEW" != "1" ]; then
      echo "::warning:: spreadsheetbench: gold answers are VISIBLE to the agent sandbox (SB_ALLOW_GOLD_IN_MOUNT=1); results are not comparable to gold-free runs" >&2
      printf 'false' > "$OUT/gold_separate_from_agent_mount"
    else
      printf 'true' > "$OUT/gold_separate_from_agent_mount"
    fi
    export SPREADSHEETBENCH_CONCURRENCY="${SPREADSHEETBENCH_CONCURRENCY:-$SB_CONCURRENCY_DEFAULT}"
    export SPREADSHEETBENCH_MAX_TURNS="${SPREADSHEETBENCH_MAX_TURNS:-$SB_MAX_TURNS_DEFAULT}"
    # soft (default, matches this benchmark's own headline) | hard (all 3 test cases must
    # match — the "native hard score" that published comparisons report). Both are recorded
    # on every rollout either way; this picks the one the GATE optimizes against.
    export SPREADSHEETBENCH_SCORING="${SB_SCORING:-soft}"
    # REWARD: as saved (default, SB_REWARD_RECALC=0) or after LibreOffice formula recalculation
    # (1). As saved is how SkillOpt and WikiSkill score SpreadsheetBench, so it is the reward on
    # every tier; the other is still recorded per rollout. Runs before this default graded with
    # recalculation, so their published numbers are higher and not directly comparable.
    export SPREADSHEETBENCH_REWARD_RECALC="${SB_REWARD_RECALC:-0}"
    if [ "$SPREADSHEETBENCH_REWARD_RECALC" = "1" ]; then SB_REWARD_METRIC="${SPREADSHEETBENCH_SCORING}_restriction"
    else SB_REWARD_METRIC="${SPREADSHEETBENCH_SCORING}_no_recalc"; fi
    echo ">>> spreadsheetbench reward: $SB_REWARD_METRIC" >&2
    printf '%s' "$SB_REWARD_METRIC" > "$OUT/reward_metric"
    # LATEST RUN. One history slot PER (tier, agent model), overwritten by the next spreadsheetbench
    # run with the same tier and model: the whole run dir plus every output workbook (recalculated
    # and as-saved), kept on the runner so a finished run can be re-scored offline and a later run
    # can build on its seed (SB_REUSE_LATEST_BASELINE). Keyed so that, e.g., a GPT baseline never
    # overwrites the Gemma seed another experiment reuses. Outputs are otherwise deleted after
    # scoring, and the runner's work dir is wiped per job.
    SB_KEEP_LATEST_RUN="${SB_KEEP_LATEST_RUN:-1}"
    SB_SLOT_KEY="${TIER}__$(printf '%s' "$AGENT_MODEL" | tr -c 'A-Za-z0-9._-' '_')"
    SB_LATEST_DIR="${SB_LATEST_DIR:-$HOME/.cache/capevolve-latest/spreadsheetbench-slots/$SB_SLOT_KEY}"
    echo ">>> spreadsheetbench kept-run slot: $SB_LATEST_DIR" >&2
    if [ "$SB_KEEP_LATEST_RUN" = "1" ]; then
      export SPREADSHEETBENCH_KEEP_OUTPUTS=1
      echo "SPREADSHEETBENCH_KEEP_OUTPUTS=1" >> "$WORK/.env"
      # Kept outputs accumulate in the shared data dir, so start this run from an empty one.
      _discard_dir "${SB_OUT_ROOT:?}/outputs" || exit 1
    fi
    ;;
  rfe-creator)
    # Optimizes rfe-creator's pipeline skills (rfe-speedrun, rfe-create, rfe-review,
    # rfe-auto-fix, rfe-split, rfe-submit) plus the per-type prompt rules
    # (types/{rfe,initiative}/prompts), scored on BOTH of its eval datasets (RFEs and
    # Initiatives) by its own agent-eval-harness eval configs. Task ids carry the type
    # (rfe-case-NNN-..., initiative-case-NNN-...). fullsend-ai/rfe-creator is public but
    # UNLICENSED, so neither its code nor its eval cases are vendored: ci_setup.sh runs
    # fetch_data.sh, which clones and bootstraps it (and agent-eval-harness) into
    # RFE_CREATOR_SRC; this repo ships only eval_overlay.yaml and the tier task lists.
    RFE_SRC="${RFE_CREATOR_SRC:-$REPO/e2e/rfe-creator-src}"
    if [ ! -d "$RFE_SRC/rfe-creator/.context/assess-rfe" ]; then
      echo "::error:: rfe-creator not fetched and bootstrapped at $RFE_SRC (run ci/benchmarks/rfe-creator/utils/fetch_data.sh first, or set RFE_CREATOR_SRC)"
      exit 1
    fi
    export RFE_CREATOR_DIR="$RFE_SRC/rfe-creator"
    export AGENT_EVAL_HARNESS_DIR="$RFE_SRC/agent-eval-harness"
    export RFE_EVAL_OVERLAY="$REPO/ci/benchmarks/rfe-creator/eval_overlay.yaml"
    cp "$TPL/rfe_creator/template/adapter.py" "$PROJ/adapters/"
    # The seed is the adapter's own layout (skills/<name>/ + types/<type>/prompts/), built by
    # the adapter itself so it always matches what live() overlays onto the checkout.
    SEED="$PROJ/seed_capability"; mkdir -p "$SEED"
    "$PY" "$TPL/rfe_creator/template/adapter.py" --make-seed "$SEED" || {
      echo "::error:: rfe_creator adapter.py --make-seed failed"; exit 1; }
    CAPS="[skill-package]"
    cat > "$WORK/.env" <<ENV
ANTHROPIC_BASE_URL=$AGENT_API_BASE
ANTHROPIC_AUTH_TOKEN=$AGENT_API_KEY
RFE_CREATOR_DIR=$RFE_CREATOR_DIR
AGENT_EVAL_HARNESS_DIR=$AGENT_EVAL_HARNESS_DIR
RFE_EVAL_OVERLAY=$RFE_EVAL_OVERLAY
RFE_RUNNER_MODEL=$AGENT_MODEL_WIRE
RFE_HARNESS_PY=$PY
ENV
    export RFE_RUNNER_MODEL="$AGENT_MODEL_WIRE"
    export RFE_HARNESS_PY="$PY"
    # Dedicated agent-only credentials — same rationale as SKILLSBENCH_AGENT_* above: the
    # adapter's _harness_env() copies the full process env (which already carries the
    # OPTIMIZER's ANTHROPIC_BASE_URL/ANTHROPIC_AUTH_TOKEN), then overrides those two keys
    # from THESE vars before handing the env to the `claude` subprocess tree.
    export RFE_AGENT_BASE_URL="$AGENT_API_BASE"
    export RFE_AGENT_API_KEY="$AGENT_API_KEY"
    ;;
  *) echo "unknown bench: $BENCH" >&2; exit 2;;
esac

# SPLIT. A tier that ships its own split_ids.json gets a genuine HELD-OUT split (disjoint
# train/val/test, so `finalize` produces a real generalization number that can be compared
# against papers reporting held-out test scores). Otherwise: the NO-HOLDOUT FIT split
# (train == val == test == ALL tier tasks), which every tier used before and which the
# report labels as a FIT metric, not a generalization claim.
#
# Opt-in by committing <bench>/<tier>/split_ids.json — no other tier ships one, so this is a
# no-op for them. See ci/benchmarks/spreadsheetbench/utils/make_split.py for a generator.
if [ -f "$BASE/split_ids.json" ]; then
  echo ">>> held-out split: using $BASE/split_ids.json (NOT the no-holdout FIT split)"
  "$PY" - "$BASE/split_ids.json" "$IDS_CSV" > "$PROJ/inputs/split_ids.json" <<'PY'
import json,sys
split = json.load(open(sys.argv[1]))
want = {s for s in sys.argv[2].split(",") if s}
have = set()
for k in ("train", "val", "test"):
    ids = [str(i) for i in split.get(k, [])]
    if not ids and k != "train":
        raise SystemExit(f"::error:: committed split has an empty '{k}' split")
    have |= set(ids)
    split[k] = ids
# The split must describe exactly the tier's task list — a stale split silently evaluating a
# different task set is the kind of error that invalidates a whole comparison run.
if have != want:
    missing, extra = sorted(want - have)[:5], sorted(have - want)[:5]
    raise SystemExit(f"::error:: split_ids.json does not match {len(want)} tier tasks "
                     f"(missing e.g. {missing}, unexpected e.g. {extra})")
for a, b in (("train", "val"), ("train", "test"), ("val", "test")):
    dup = set(split[a]) & set(split[b])
    if dup:
        raise SystemExit(f"::error:: committed split is not held out — {a}/{b} overlap "
                         f"on {len(dup)} task(s), e.g. {sorted(dup)[:5]}")
print(json.dumps({k: split[k] for k in ("train", "val", "test")}))
PY
else
  "$PY" - "$IDS_CSV" > "$PROJ/inputs/split_ids.json" <<'PY'
import json,sys
ids=[s for s in sys.argv[1].split(",") if s]
print(json.dumps({"train":ids,"val":ids,"test":ids}))
PY
fi

# PLAN. Print what this dispatch will actually spend BEFORE it spends it. An over-budget
# `trials` x `iterations` combination is otherwise invisible until the job is killed at
# `timeout-minutes`, hours in and with nothing to show — which is exactly how a blank-trials
# whole-set dispatch used to fail. Advisory only: it reports, it does not refuse — a
# deliberate long run is legitimate, an accidental one is not.
#
# A RANGE, not a number, and neither end is called an "upper bound" (issue #542). The old
# single figure `per_val + iters*per_val + 2*test*trials` was wrong in both directions:
#   * run 36175707483 (`agent-optimize`, val=40 train=80 test=280, trials=1, iterations=8)
#     printed 920 and spent 1,943 — the model is exactly right about what it models (seed +
#     candidate val 360, finalize 560 = 920) and silently omitted 1,023 rollouts of agent-mode
#     overhead: 2 null-control replicates per round (640), train-split diagnostics (240),
#     cheap subset screens (103) and one `grow` replicate (40). That is a FLOOR, not a bound.
#   * run 36261022325 (`hill-climb-all`, same split, iterations=1) printed 640 and spent 440 —
#     over by 280 because it assumed `finalize` always scores test TWICE, when nothing was
#     accepted so `best == seed` and it scored ONE capability; and under by 80 because the
#     baseline also evaluates the TRAIN split, which it modelled nowhere.
# (Both actuals counted off the runs' event logs by (tag, split): `seed` is evaluated on both
# val and train under one tag, so keying by tag alone loses one entry and double-counts the
# other — that error is what produced the 2,023/480 figures first published on #542.)
#
# So: floor = the run every algorithm is guaranteed to pay for — baseline val, the baseline's
# train eval (over the TRAIN split's own id count, which on the split both runs above used is
# twice val's — 80 against 40; skipped entirely when the train ids ARE the val ids, the dedup
# in harness._baseline_train), one val eval per booked iteration, and ONE finalize pass
# over test. Upper = a second finalize pass (champion + baseline on test), and under
# `agent-optimize` a per-round allowance for what the agent buys itself and the deterministic
# path never does: 2 null controls, one more val-sized eval (a `grow` replicate, a re-run
# train diagnostic), and a subset screen. Those coefficients are a judgement call sized off the
# two runs above — the requirement is that the printed range CONTAINS reality (720-2040 against
# 1,943; 440-720 against 440), not that it predicts it exactly.
#
# NUM_TRIALS/ITER are always set by here (lines 32/34) when this script runs top to bottom;
# the ":-10"/":-3" below exist only so this block stays self-contained when a test lifts and
# runs it on its own (test_benchmarks_trials_defaults.py does exactly that) — they match the
# script's own real defaults, not the "${:-1}" this replaced, which was both dead (always
# shadowed by line 32/34) and actively misleading next to those real defaults.
"$PY" - "$PROJ/inputs/split_ids.json" "${NUM_TRIALS:-10}" "${ITER:-3}" "${ALGORITHM:-}" >&2 <<'PLAN'
import json, sys
split = json.load(open(sys.argv[1]))
trials, iters, algorithm = int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
agent = algorithm == "agent-optimize"
val, test = len(split["val"]), len(split["test"])
# The train eval is skipped when train and val hold the SAME ids, and otherwise costs the
# train split's own size — which is NOT val's (80 vs 40 on the split the runs above used).
train_ids = split.get("train") or ()
train = 0 if set(train_ids) == set(split["val"]) else len(train_ids)
why_no_train = (" (no train ids in the split)" if not train_ids else
                " (train ids = val ids, not re-evaluated)")
per_val, per_train, per_test = val * trials, train * trials, test * trials
floor = per_train + per_val + iters * per_val + per_test
extra = [f"a 2nd finalize {per_test}"]
upper = floor + per_test
if agent:
    controls, spare, screen = 2 * per_val, per_val, trials * max(1, val // 4)
    upper += iters * (controls + spare + screen)
    extra.append(f"{iters} x ({controls} null controls + {spare} extra val + {screen} screen)")
note = (" — agent-optimize is asked to respect the iteration budget, not capped to it"
        if agent else "")
print(f">>> plan: {floor}-{upper} rollouts (advisory floor-upper{note}) — "
      f"floor: baseline {per_val} val"
      + (f" + {per_train} train" if per_train else why_no_train)
      + f" + {iters} x {per_val} val + finalize {per_test}; "
      f"upper adds {' + '.join(extra)} "
      f"(val={val} test={test} trials={trials} iterations={iters})")
PLAN

# REUSE THE LATEST RUN'S SEED. SB_REUSE_LATEST_BASELINE=1 builds this run on the seed measured by
# the latest kept spreadsheetbench run (see LATEST RUN above): its val/train rollouts and sealed
# test score are carried over and the seed is not re-evaluated (harness.reuse_baseline), so the
# plan above over-counts by the seed's evals. The prior run's frozen split wins over
# split_ids_file, so it must be THIS tier's split exactly.
REUSE_YAML=""
if [ "${BENCH:-}" = "spreadsheetbench" ] && [ "${SB_REUSE_LATEST_BASELINE:-0}" = "1" ]; then
  PRIOR="$SB_LATEST_DIR/run_suite"
  "$PY" - "$SB_LATEST_DIR/latest.json" "$PRIOR/splits.json" "$PROJ/inputs/split_ids.json" "$TIER" "${SB_EMPTY_SEED:-0}" <<'PY' || exit 1
import json, sys
meta_p, prior_p, want_p, tier, empty_seed = sys.argv[1:6]
try:
    meta, prior = json.load(open(meta_p)), json.load(open(prior_p))
except OSError as e:
    raise SystemExit(f"::error:: SB_REUSE_LATEST_BASELINE=1 but no kept run to reuse: {e}")
want = json.load(open(want_p))
if meta.get("tier") != tier:
    raise SystemExit(f"::error:: the kept run is tier {meta.get('tier')!r}, this run is {tier!r}")
# The kept run's seed snapshot replaces this run's, so the requested seed must be the same one.
if str(meta.get("empty_seed", "0")) != empty_seed:
    raise SystemExit(f"::error:: the kept run has SB_EMPTY_SEED={meta.get('empty_seed')}, this run "
                     f"asks for {empty_seed} — reusing it would silently swap the seed")
for k in ("train", "val", "test"):
    if set(map(str, prior.get(k, []))) != set(map(str, want[k])):
        raise SystemExit(f"::error:: the kept run's {k} split differs from this tier's split_ids.json")
print(f">>> reusing the seed of kept run {meta.get('run_id')} ({meta.get('run_url')})", file=sys.stderr)
PY
  # Reuse a COPY re-scored under THIS run's reward: the kept run may have used another one (runs
  # before the as-saved default graded with recalculation), and a baseline in a different metric
  # would make every gate decision wrong. The kept slot itself is never modified.
  RESCORED="$WORK/reused_seed_run"
  rm -rf "$RESCORED" && mkdir -p "$RESCORED" && cp -a "$PRIOR" "$RESCORED/run_suite" || exit 1
  "$PY" "$REPO/ci/benchmarks/spreadsheetbench/utils/rescore_run.py" "$RESCORED/run_suite" \
        --metric "$SB_REWARD_METRIC" >&2 || { echo "::error:: could not re-score the kept run" >&2; exit 1; }
  # rescore_run.py needs the per-task test rollouts on disk to rebuild final.json's aggregated
  # test score, and the stored per_task it bakes into final.json (test/test_baseline/seed.test/
  # best.test) is what a later CHAINED reuse re-scores from once there are no rollouts to fall
  # back on (rescore_run.py's _split), and what this run's own finalize/metrics need for an
  # honest seed-vs-best test comparison (issue #784's follow-up: stripping it here broke both).
  # So this copy keeps full per-task sealed-test detail — readable by the optimizer were it left
  # on disk (issue #784) — until harness.reuse_baseline (below) has read what it needs from it.
  # reuse_baseline_cleanup makes that read-then-delete happen inside baseline's own step, which
  # always finishes before the optimizer's first iteration starts, so the copy never survives
  # into the part of the run an optimizer can actually see.
  REUSE_YAML="reuse_baseline:     \"$RESCORED/run_suite\"
reuse_baseline_cleanup: true"
fi

cat > "$PROJ/capevolve.yaml" <<YAML
capabilities:       $CAPS
capability_path:    seed_capability
optimizer_skill:    claude-code
optimizer_model:    $OPTIMIZER_MODEL_WIRE
target_model:       $AGENT_MODEL_WIRE
optimizer_max_turns:    ${OPTIMIZER_MAX_TURNS:-80}
optimizer_usd_per_iter: ${OPTIMIZER_USD_PER_ITER:-0}
# Set (to an ABSOLUTE path) only by an arm that ships its own optimizer instructions;
# empty is falsy in core, which then uses its default optimizer/INSTRUCTIONS.md lookup —
# so this line is a no-op for every other benchmark. Absolute on purpose: a RELATIVE value
# resolves against different cwds in check vs run and can silently fall back to the generic
# template (issue #252), which would erase an arm's instructions with no error.
optimizer_instructions_file: "${OPT_INSTRUCTIONS:-}"
$ALGO_YAML
# Per-benchmark spec keys, set by the case block above and EMPTY for every benchmark that does
# not need them (an empty expansion leaves a blank line, which the reader ignores). This is how
# a benchmark whose delivery path is not the in-process default declares it — the skillberry
# tau2 arms use it for intervention, skill_name, protected_paths, capability_sources, actions
# and an absolute runner_repo_path. Putting them here rather than in each case's own heredoc
# keeps ONE spec template, so a key added for every benchmark cannot miss one arm.
# NB a comment in here is still SHELL TEXT, not prose: this heredoc's delimiter is unquoted so
# that variables expand, which means a backtick runs a command and a dollar sign dereferences a
# name even inside a '#' line. Both were introduced here and both misfired — the key names
# written in backticks made bash try to execute them ("intervention: command not found", six
# times), and a literal dollar-VAR tripped 'set -u' as an unbound variable. Keep comment lines
# in this block plain: no backticks, no dollar signs.
${EXTRA_YAML:-}
dataset_source:     adapter
split_ids_file:     "inputs/split_ids.json"
$REUSE_YAML
# With an explicit split_ids_file the partition is fixed, so split_seed only varies the
# per-trial ROLLOUT seeding (harness base_seed reads splits.seed). That is what makes
# ">=3 seeds" possible on one committed split: dispatch the same run with 42/43/44.
split_seed:         ${SPLIT_SEED:-0}
num_trials:         $NUM_TRIALS
gate_mode:          paired
gate_k_se:          $GATE_K_SE
max_iterations:     $ITER
stall:              $ITER
store:              git
YAML

cd "$WORK"
"$PY" -m cap_evolve.cli check .capevolve/project >&2

# ONE optimization: baseline (all tasks) + ITER optimize iterations + finalize (all tasks).
# A non-zero exit is deliberately NOT fatal here: metrics/report/UI below still turn the
# partial run dir into reviewable artifacts. The job is failed afterwards by the workflow's
# "Assert the suite run completed" gate (ci/benchmarks/lib/assert_run.py), so a crashed run
# cannot be mistaken for a clean one.
"$PY" -m cap_evolve.cli run --spec .capevolve/project/capevolve.yaml \
      --project .capevolve/project --run-ts suite --max-iterations "$ITER" </dev/null || \
  echo "::error::suite run exited non-zero for $BENCH — see the algorithm step's returncode/stderr above"
RUN_DIR="$WORK/.capevolve/run_suite"
# Safety net: reuse_baseline_cleanup deletes $RESCORED inside baseline's own step on success, but
# a refused reuse (mismatched split/trials/seed) returns before ever reading it. Either way it has
# no further use once `cap-evolve run` above has returned, so nothing past this line — including
# an agent-mode optimizer loop — should ever find it on disk.
[ -n "${RESCORED:-}" ] && rm -rf "$RESCORED"

# ---- agent mode: drive the handed-off loop ----------------------------------
# In agent mode `cap-evolve run` does check + baseline, prints a handoff and RETURNS — no
# algorithm subprocess and no auto-finalize, because the loop belongs to a conversational
# agent. CI has none, so the algorithm's own headless host drives it: it renders the driver
# briefing from the spec + handoff and delegates the CLI invocation to the existing
# optimizers/run-optimizer runner (registry row, model + budget flags, cost capture,
# CLI-present hard fail). It also guarantees a seal, so a host that runs out of budget
# mid-loop still leaves an honest final.json instead of a run dir that reads as crashed.
#
# Budget: the whole loop is ONE agent process, so the per-iteration caps become whole-loop
# caps (x the round count). 0 stays unlimited, as everywhere else in this workflow.
if [ "$ORCH_MODE" = "agent" ]; then
  # TURN BUDGET. `optimizer_max_turns` (default 80) is a DETERMINISTIC-path unit: there one
  # optimizer invocation means "propose one edit and stop", and the harness does the diagnosis,
  # the evaluation and the gate. In agent mode that same allowance must additionally cover
  # Phase 0 reading, diagnose, the null-control replicates, round.py orchestration, gate_check
  # and commit.py — every round.
  #
  # Measured on smoke run 32733635494 (trials=10): 240 turns (80 x 3) bought 1.9 rounds. The
  # agent stopped on error_max_turns having just evaluated a candidate at val 0.530 — the best
  # of the run — and never reached the commit.py that would have booked it. So the run reported
  # 1 of 3 rounds and discarded its best result.
  #
  # ~126 turns/round were actually consumed there, so the floor is 150/round, and the round
  # count is +1 to pay for the work that is not a round: Phase 0 and the final seal. An
  # operator who raises optimizer_max_turns above the floor still wins — the max() keeps this a
  # floor, not a clamp.
  HOST_TURNS_PER_ROUND=$(( ${OPTIMIZER_MAX_TURNS:-80} > 150 ? ${OPTIMIZER_MAX_TURNS:-80} : 150 ))
  HOST_TURNS="$(( HOST_TURNS_PER_ROUND * (ITER + 1) ))"
  HOST_USD_ARGS=()
  if awk "BEGIN{exit !(${OPTIMIZER_USD_PER_ITER:-0} > 0)}"; then
    HOST_USD_ARGS=(--usd-budget "$(awk "BEGIN{printf \"%.2f\", ${OPTIMIZER_USD_PER_ITER:-0} * $ITER}")")
  fi
  echo ">>> agent mode — handing the loop to the headless host (turns=$HOST_TURNS)" >&2
  "$PY" "$REPO/skills/algorithms/agent-optimize/scripts/host.py" \
        --run-dir "$RUN_DIR" --project "$PROJ" \
        --agent claude-code --model "$OPTIMIZER_MODEL_WIRE" \
        --budget "$HOST_TURNS" "${HOST_USD_ARGS[@]}" </dev/null || \
    echo "::error::agent-optimize host exited non-zero for $BENCH — see its JSON above"
fi

# ---- metrics + report (per-task base→opt from the ONE run) -----------------
"$PY" "$LIB_DIR/metrics.py" suite "$RUN_DIR" --bench "$BENCH" --tier "$TIER" \
      --agent "$AGENT_MODEL" --optimizer-model "$OPTIMIZER_MODEL" --iters "$ITER" \
      --jsonl "$OUT/metrics.jsonl" \
      --steps-jsonl "$OUT/steps.jsonl" > "$OUT/report.md" 2>/dev/null || {
  echo "## ${TIER^} suite — $BENCH" > "$OUT/report.md"; echo "(no metrics — run failed; check logs)" >> "$OUT/report.md"; }

# reviewable optimized capability (diff vs seed). skillsbench skills are Anthropic-licensed
# → stat only, never content.
best="$(sed -n 's/.*"best_id": "\([^"]*\)".*/\1/p' "$RUN_DIR/state.json" 2>/dev/null | head -1)"
seed_dir="$RUN_DIR/candidates/seed"; opt_dir="$RUN_DIR/candidates/${best:-seed}"
dst="$OUT/optimized"; mkdir -p "$dst"
if [ "$BENCH" = "skillsbench" ]; then
  git --no-pager diff --no-index --stat "$seed_dir" "$opt_dir" > "$dst/capability.diffstat.txt" 2>/dev/null || true
  echo "(skillsbench skills are Anthropic-licensed — content not published; stat only)" >> "$dst/capability.diffstat.txt"
else
  git --no-pager diff --no-index "$seed_dir" "$opt_dir" > "$dst/capability.diff" 2>/dev/null || true
  [ -d "$opt_dir" ] && cp -R "$opt_dir"/. "$dst/optimized_capability/" 2>/dev/null || true
fi

# The agent's own record, into the dir that actually gets uploaded. The artifact path is
# $OUT/**, while the run dir lives under suite_<tier>_<bench>_proj/ — run-dir files reach the
# artifact ONLY through the UI export, which caps every file at 256 KiB and keeps the FIRST
# chunk (dashboard/backend/capevolve_dashboard/files.py). A stream-json transcript runs to
# megabytes and the part that shows where a run stalled is the END, so the cap would discard
# exactly the evidence this was added to capture. Gzipped: ~10x on JSON, so full fidelity
# costs the artifact very little.
if [ -d "$RUN_DIR/host" ]; then
  mkdir -p "$OUT/host"
  for f in "$RUN_DIR/host"/*; do
    [ -f "$f" ] || continue
    case "$f" in
      *.jsonl|*.jsonl.stderr) gzip -c "$f" > "$OUT/host/$(basename "$f").gz" 2>/dev/null || true ;;
      *) cp "$f" "$OUT/host/" 2>/dev/null || true ;;
    esac
  done
  echo ">>> host record -> $OUT/host ($(du -sh "$OUT/host" 2>/dev/null | cut -f1))" >&2
fi

# LATEST RUN (spreadsheetbench): replace the one kept slot with this run. Staged next to the slot
# and swapped in only once complete, so a failure here leaves the previous kept run intact. The old
# slot is renamed away before it is deleted (_discard_dir), so files a container left in it can
# never block the swap.
if [ "$BENCH" = "spreadsheetbench" ] && [ "${SB_KEEP_LATEST_RUN:-0}" = "1" ] && [ -d "$RUN_DIR" ]; then
  STAGE="$SB_LATEST_DIR.staging"
  _discard_dir "$STAGE" && mkdir -p "$STAGE" && cp -a "$RUN_DIR" "$STAGE/run_suite" \
    && { [ ! -d "${SB_OUT_ROOT:-$SB_DATA}/outputs" ] || mv "${SB_OUT_ROOT:-$SB_DATA}/outputs" "$STAGE/outputs"; } \
    && cp "$OUT/metrics.jsonl" "$OUT/report.md" "$STAGE/" 2>/dev/null
  if [ -d "$STAGE/run_suite" ]; then
    cat > "$STAGE/latest.json" <<JSON
{"bench": "$BENCH", "tier": "$TIER", "run_id": "${GITHUB_RUN_ID:-local}",
 "run_url": "${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}",
 "sha": "${GITHUB_SHA:-}", "agent_model": "$AGENT_MODEL", "iterations": "$ITER",
 "empty_seed": "${SB_EMPTY_SEED:-0}", "reward_metric": "${SB_REWARD_METRIC:-}", "gold_separate_from_agent_mount": "$(cat "$OUT/gold_separate_from_agent_mount" 2>/dev/null)", "saved_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"}
JSON
    _discard_dir "$SB_LATEST_DIR" && mv "$STAGE" "$SB_LATEST_DIR" \
      && echo ">>> kept as the latest spreadsheetbench run: $SB_LATEST_DIR ($(du -sh "$SB_LATEST_DIR" | cut -f1))" >&2
  else
    echo "::warning:: could not keep this run as the latest spreadsheetbench run (staging failed)" >&2
  fi
fi

cat "$OUT/report.md"
echo "RUN_DIR=$RUN_DIR"
