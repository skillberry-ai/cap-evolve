"""Project adapter — optimize tau2-bench AIRLINE (system-prompt POLICY + TOOLS) via the ETE gateway.

Wires cap-evolve to the tau2 airline domain:

  * ``tasks``      -> all 50 airline tasks (stable, non-empty for every split).
  * ``run_batch``  -> tau2's own batch runner (``run_tasks``) with a gateway-backed
                      ``TextRunConfig``; maps each ``SimulationRun`` to a ``Rollout``.
  * ``run_target`` -> thin wrapper over ``run_batch`` for one task.
  * ``score``      -> tau2's own reward in [0,1] (deterministic given a rollout);
                      gold-AWARE but gold-SAFE, ARGUMENT-LEVEL feedback: for each
                      failing check it names the wrong argument key + the AGENT'S OWN
                      wrong value (never the gold value) and what was available on the
                      user's own profile/state, so the optimizer can localize the fix.
  * ``apply``      -> makes a candidate LIVE by overriding the registry's airline
                      env constructor (candidate policy + candidate tools). Idempotent;
                      always resets to a pristine snapshot before applying.

``cap-evolve check`` does NO live LLM call: ``tasks``/``score``/``materialize`` are
network-free, and gateway credential resolution is lazy (only on a real ``run_batch``).
"""

from __future__ import annotations

import importlib.util
import os
import threading
import uuid
import re
import sys
import time
from pathlib import Path

# Make sibling helper modules (gateway.py) importable regardless of caller cwd.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cap_evolve import CapabilityAdapter, Rollout, Score, Task
from cap_evolve import helpers as _helpers

DOMAIN = "airline"

# docs/TAU2_SUMMARY.md row 7: the tau2-bench user simulator sometimes emits ``###STOP###``
# in the SAME message as reasoning that explicitly plans to continue ("we must wait for
# agent's third message. Continue."), in 15/27 observed task-7 failures — ~4.2% of all
# rollouts lost to a simulator artifact that measures nothing about agent skill. tau2-bench
# is an external package (cloned at setup time, not vendored here), so the fix lives on our
# side of the boundary: detect the leak from the message trace and mark the rollout as
# infra noise, matching the existing ``rollout.error`` path below rather than scoring the
# agent down for a bug that is not the agent's.
_STOP_LEAK_RE = re.compile(
    r"###\s*stop\s*###.{0,400}\b(?:continue|continuing|wait\s+for|must\s+wait|"
    r"keep\s+(?:going|talking)|not\s+(?:done|finished)\s+yet)\b"
    r"|\b(?:continue|continuing|wait\s+for|must\s+wait|"
    r"keep\s+(?:going|talking)|not\s+(?:done|finished)\s+yet)\b.{0,400}###\s*stop\s*###",
    re.I | re.S,
)


#: Markers that tie an error to something the CANDIDATE owns (its edited ``tools.py`` / tool schema /
#: ``policy.md`` template), as opposed to the serving path. Matched against the error text tau2 records.
_CANDIDATE_FAULT_RE = re.compile(
    r"tools\.py|tool[_ ]definition|tool[_ ]schema|invalid\s+tool|unknown\s+tool|"
    r"ValidationError|policy\.md|failed to render|template", re.IGNORECASE)


def classify_error_kind(termination: str, evidence: str = "") -> str:
    """``"candidate"`` | ``"infra"`` for an errored tau2 simulation (the ``error_kind`` hook).

    The harness scores a ``candidate`` error as a measured failure (0.0) under ``errored_trial_policy:
    fail`` and keeps ``infra`` errors as missing data, so an edit that breaks its own tools cannot hide
    behind dropped trials. Only ``UNEXPECTED_ERROR`` whose recorded text points at candidate-owned
    files is attributed to the candidate; timeouts, ``INFRASTRUCTURE_ERROR`` and the user-simulator
    leak stay infra."""
    if "UNEXPECTED_ERROR" in str(termination) and _CANDIDATE_FAULT_RE.search(evidence or ""):
        return "candidate"
    return "infra"


def _leaked_stop_continuation(messages) -> bool:
    """True iff a user-simulator turn emits ``###STOP###`` alongside leaked reasoning that
    explicitly plans to continue the conversation. Only ``user``-role turns are checked —
    that is the simulator's own voice, not the agent's."""
    for m in messages or []:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str) and _STOP_LEAK_RE.search(content):
            return True
    return False


_cost_unpriced_warned = False


def _usersim_meta(messages, model) -> dict:
    """User-simulator tokens whose cost the provider did NOT report (None or 0.0), so the
    harness can list-price exactly those and never double-count a provider-priced message."""
    ut = [getattr(m, "usage", None) or {} for m in messages
          if getattr(m, "role", None) == "user" and not getattr(m, "cost", None)]
    return {"model": model,
            "prompt_tokens": sum(int(u.get("prompt_tokens") or 0) for u in ut),
            "completion_tokens": sum(int(u.get("completion_tokens") or 0) for u in ut)}


def _cost_and_tokens(sim) -> tuple[float, int, dict]:
    """Cost and token usage for one simulation, plus metadata saying how solid the cost is.

    ``sim.agent_cost``/``sim.user_cost`` come from tau2's ``get_cost``, which is
    ALL-OR-NOTHING: it returns ``None`` the moment ANY non-tool message lacks a
    per-message ``cost``. The previous ``sim.agent_cost or 0.0`` therefore collapsed
    "the provider did not price this" into "$0.00" — every RITS/proxy run (the
    ``aws/gpt-oss-120b`` target model included) reported $0.0000 of eval spend despite
    real rollouts, so a genuinely free run was indistinguishable from an unpriced one.

    What this does about it:
      * TOKENS are always recovered via tau2's ``get_token_usage`` (skips messages
        without usage instead of nulling the whole run) rather than hardcoding
        ``tokens=0`` and discarding real usage.
      * COST falls back to summing the per-message ``cost`` values that ARE present,
        which beats zero when only a few messages are unpriced.
      * It deliberately does NOT price tokens from a rate table here — a fabricated
        dollar figure next to measured ones is worse than an absent one; pricing is
        litellm's per-call job (see the last bullet).
      * ``cost_source``/``messages_missing_cost`` record which case happened, so a
        0.0 reads as "unpriced" rather than "free" (``Rollout.cost_usd`` is a
        non-optional float that coerces ``None`` to ``0.0``).
      * Per-token rates live in ``gateway.PRICING_PER_1M`` and are registered with
        litellm, so tau2's per-message costs are real for listed models. A model NOT
        listed is registered at $0, so tau2 "prices" it at 0.0: ``cost_measured`` and
        ``unpriced_models`` say so, and ``cost_source`` becomes ``unpriced`` (no call
        class priced) or ``partial_models`` (cost_usd is a lower bound).
    """
    global _cost_unpriced_warned
    import gateway  # sibling module

    unpriced_models = sorted({m for m in (gateway.agent_model(), gateway.user_model())
                              if not gateway.is_priced(m)})
    agent_cost, user_cost = sim.agent_cost, sim.user_cost
    try:
        messages = list(sim.get_messages())
    except Exception:  # noqa: BLE001
        messages = []

    try:
        from tau2.utils.llm_utils import get_token_usage

        usage = get_token_usage(messages) or {}
        tokens = int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
    except Exception:  # noqa: BLE001
        tokens = 0
    missing_usage = sum(1 for m in messages if getattr(m, "usage", None) is None)

    if agent_cost is not None or user_cost is not None:
        if not unpriced_models:
            source = "tau2"
        elif len(unpriced_models) == len({gateway.agent_model(), gateway.user_model()}):
            source = "unpriced"
        else:
            source = "partial_models"
        return (
            float(agent_cost or 0.0) + float(user_cost or 0.0),
            tokens,
            {"cost_source": source, "cost_measured": not unpriced_models,
             "unpriced_models": unpriced_models,
             "messages_missing_cost": 0, "messages_missing_usage": missing_usage,
             "usersim": _usersim_meta(messages, gateway.user_model())},
        )

    # tau2 gave up on the whole run: salvage whatever the provider did price.
    priced = [m for m in messages if getattr(m, "cost", None) is not None]
    missing = len(messages) - len(priced)
    partial = float(sum(m.cost for m in priced))
    if priced:
        source = "partial_messages"
    else:
        source = "unpriced"
        if not _cost_unpriced_warned:
            _cost_unpriced_warned = True
            print(
                "tau2: the provider returned no per-message cost for this target model, "
                "so eval spend cannot be measured for this run; reporting tokens instead. "
                "Rollout cost_usd will read 0.0 with metadata cost_source='unpriced'.",
                file=sys.stderr,
            )
    return partial, tokens, {
        "cost_source": source,
        "cost_measured": False,
        "unpriced_models": unpriced_models,
        "messages_missing_cost": missing,
        "messages_missing_usage": missing_usage,
        "usersim": _usersim_meta(messages, gateway.user_model()),
    }


def _shown_metrics(reward: float, reward_info: dict, rollout) -> list:
    """Shown-only secondary metrics for display; the GATE still uses reward (primary).

    Always emits the primary ``reward`` (== Score.reward) plus at least one shown-only
    secondary (``cost_usd``), and ``db_match`` when tau2 reports the DB check. These ride
    through the results JSON for the dashboard and never affect accept/reject.
    """
    metrics = [{"name": "reward", "value": float(reward), "primary": True, "direction": "higher"}]
    db_check = (reward_info or {}).get("db_check") or {}
    if "db_match" in db_check:
        metrics.append({"name": "db_match", "value": 1.0 if db_check.get("db_match") else 0.0,
                        "primary": False, "direction": "higher"})
    metrics.append({"name": "cost_usd", "value": float(getattr(rollout, "cost_usd", 0.0) or 0.0),
                    "primary": False, "direction": "lower"})
    return metrics


# ---------------------------------------------------------------------------
# Candidate building helpers (pure; no network)
# ---------------------------------------------------------------------------


def _load_candidate_tools_class(tools_path: Path):
    """Import a candidate ``tools/tools.py`` and return its ``AirlineTools`` class.

    Each call execs the file FRESH (unique module name) so the candidate's live
    code — including any edits the optimizer made — is reloaded and no module
    state leaks between ``apply`` calls. Returns ``(AirlineTools_class, REMOVE_TOOLS)``
    or ``(None, set())`` when the file is absent (pristine fallback).
    """
    if not tools_path.exists():
        return None, set()
    spec = importlib.util.spec_from_file_location(
        f"capevolve_candidate_tools_{abs(hash(str(tools_path)))}_{id(object())}",
        tools_path,
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    cls = getattr(mod, "AirlineTools", None)
    remove = set(getattr(mod, "REMOVE_TOOLS", set()) or set())
    return cls, remove


def _build_candidate_tools(candidate_dir: Path):
    """Instantiate the candidate ``AirlineTools`` from ``tools/tools.py`` on the FlightDB.

    The candidate file IS the implementation: its ``AirlineTools`` class carries the
    real tool bodies (and any optimizer edits / added composite tools). We exec it
    fresh, instantiate it with a freshly-loaded ``FlightDB`` (so state resets each
    apply), and optionally drop tools listed in the module's ``REMOVE_TOOLS`` set.
    Falls back to tau2's pristine ``AirlineTools`` when no candidate file exists.
    """
    from tau2.domains.airline.data_model import FlightDB
    from tau2.domains.airline.tools import AirlineTools as _PristineAirlineTools
    from tau2.domains.airline.utils import AIRLINE_DB_PATH

    db = FlightDB.load(AIRLINE_DB_PATH)

    tools_path = candidate_dir / "tools" / "tools.py"
    cand_cls, remove = _load_candidate_tools_class(tools_path)
    AirlineToolsClass = cand_cls or _PristineAirlineTools

    if not remove:
        return AirlineToolsClass(db)

    # Remove tools from the exposed set by filtering at the get_tools boundary
    # (``_func_tools`` is a metaclass-managed class property with no setter).
    _remove = set(remove)
    _base_get_tools = AirlineToolsClass.get_tools

    def get_tools(self, include=None):
        tools_map = _base_get_tools(self, include=include)
        return {k: v for k, v in tools_map.items() if k not in _remove}

    def has_tool(self, tool_name: str) -> bool:
        return tool_name not in _remove and tool_name in self.tools

    CandidateTools = type(
        "CandidateAirlineTools",
        (AirlineToolsClass,),
        {"get_tools": get_tools, "has_tool": has_tool},
    )
    return CandidateTools(db)


#: Toolkit factory for the built-in pre-gate (#708): `pregate: {toolkit: <this file>:pregate_toolkit}`
#: in capevolve.yaml makes tool smoke + tool-call replay live (callable(candidate_dir) -> toolkit).
pregate_toolkit = _build_candidate_tools


def _read_candidate_policy(candidate_dir: Path) -> str:
    """Read the candidate policy text; fall back to tau2's canonical policy."""
    policy_path = candidate_dir / "policy" / "policy.md"
    if policy_path.exists():
        return policy_path.read_text(encoding="utf-8")
    from tau2.domains.airline.utils import AIRLINE_POLICY_PATH

    return Path(AIRLINE_POLICY_PATH).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


def _native_sims_enabled() -> bool:
    """Whether to keep tau2's OWN results.json for this eval (default: yes).

    These are the traces `tau2 view` reads, and reading them is how you learn WHY a
    candidate scored what it scored. A flag you must set to get the feature is a flag
    nobody sets, so the default is ON.
    """
    return str(os.environ.get("CAPEVOLVE_NATIVE_SIMS", "")).strip().lower() not in {
        "0", "false", "no", "off"}

class Adapter(CapabilityAdapter):
    #: Tags errored rollouts with metadata["error_kind"] ("candidate" | "infra").
    supports_error_kind = True


    # Snapshot of the pristine airline env constructor (set on first apply).
    _original_env_ctor = None

    # ---- tasks -----------------------------------------------------------

    def tasks(self, split: str) -> list[Task]:
        """Return ALL 50 tau2 airline tasks for any split (stable, non-empty).

        The harness filters by frozen split ids; returning the full set keeps
        ``tasks`` deterministic and free of network.
        """
        from tau2.domains.airline.environment import get_tasks as airline_get_tasks

        tau2_tasks = airline_get_tasks(None)  # all tasks, no split filtering
        out: list[Task] = []
        for t in tau2_tasks:
            out.append(
                Task(
                    id=str(t.id),
                    input=str(getattr(t, "id", "")),
                    metadata={"domain": DOMAIN},
                )
            )
        return out

    # ---- running ---------------------------------------------------------

    def _tau2_tasks_by_id(self):
        from tau2.domains.airline.environment import get_tasks as airline_get_tasks

        return {str(t.id): t for t in airline_get_tasks(None)}

    # ---- tau2's OWN simulation records -----------------------------------
    # ONE path format, byte-identical in EVERY tau2 adapter in this repo (this one, the
    # tau2_custom direct + blackbox arms, and benchmarks/tau2/template):
    #
    #     <run_dir>/native_sims/<tag>/<split>/results_<YYYYmmdd_HHMMSS>_<pid>.json
    #
    # Identical on purpose: `tau2 view --dir` takes the same shape whatever arm produced
    # the run, and a trace is attributable without knowing which adapter wrote it. The
    # duplication is deliberate — each adapter ships as ONE self-contained file copied
    # into a project's adapters/, so a shared import would break that.

    def _split_of(self, ctx, task_ids: list[str]) -> str:
        """Which split this batch is, read from the run's own ``splits.json``.

        ``run_batch``/``run_trials`` are not told the split, and the sims of one split
        must not land in another's directory. With a pinned no-holdout split every split
        holds the same ids, so ties resolve in val's favour — val is the split the
        optimizer reads.
        """
        try:
            import json  # noqa: PLC0415

            c = Path(ctx)
            splits = json.loads((c.parent.parent / "splits.json").read_text(encoding="utf-8"))
            want = set(task_ids)
            for name in ("val", "train", "test"):
                ids = {str(i) for i in (splits.get(name) or [])}
                if ids and want <= ids:
                    return name
        except Exception:  # noqa: BLE001 — an unreadable splits.json must not break the eval
            pass
        return "eval"

    def _sim_save_path(self, ctx, split: str):
        """``<run_dir>/native_sims/<tag>/<split>/results_<ts>_<pid>.json``, or ``None``.

        Without a save path tau2 builds ``SimulationResults`` in memory, we convert each
        sim to a ``Rollout``, and the native object is dropped — so `tau2 view` has
        nothing to show even though tau2 closes every run by recommending it.

        The TAG comes free from ``ctx``, the dir the harness passes — under EITHER of the
        two names it uses: ``<run_dir>/candidates/<tag>`` for the baseline and the finalize
        (tag ``seed``, or the winning ``cand_NNNN``), and ``<run_dir>/work/<tag>`` for an
        iteration eval (tag ``cand_0001``). Accepting only ``candidates`` is why candidate
        evals used to write nothing at all — the run dir is ``parent.parent`` either way,
        so one name in the guard is the whole difference. The PHASE ITSELF is not available — no
        argument or env var tells an adapter whether this is the baseline, an iteration or
        the finalize — so ``<split>`` stands in for it: the baseline is the seed on val,
        the finalize is the seed on test.

        WHY the timestamp+pid and not a bare ``results.json``: the same ``<tag>/<split>``
        pair IS written more than once (the seed at baseline and again at finalize), and a
        path tau2 has already written is one it tries to RESUME — it prompts on stdin,
        which an eval does not have. The stamp is unique per (second, process), so there is
        no collision and no suffix walk.

        Returns ``None`` when saving is off or the layout is neither ``candidates/<tag>``
        nor ``work/<tag>`` — native traces are a convenience and must never be the thing
        that breaks a run. tau2 creates the parent dirs itself, so nothing is created here.
        """
        if not _native_sims_enabled():
            return None
        try:
            cand = Path(ctx)
            if cand.parent.name not in ("candidates", "work"):
                return None
            stamp = f"{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}_{threading.get_ident()}_{uuid.uuid4().hex[:6]}"
            return (cand.parent.parent / "native_sims" / cand.name / str(split)
  / f"results_{stamp}.json")
        except Exception:  # noqa: BLE001 — never let an optional artifact break the eval
            return None


    def run_batch(self, tasks: list[Task], ctx, *, seed: int = 0) -> dict:
        """Run a batch of airline tasks through tau2's own batch runner.

        Builds a gateway-backed ``TextRunConfig`` and calls ``run_tasks`` with
        ``num_trials=1`` (cap-evolve owns trials) and ``seed=int(seed)`` so each
        cap-evolve trial is an independent draw. Returns ``{task_id: Rollout}``.
        """
        import os

        import gateway  # sibling module
        from tau2.data_model.simulation import TextRunConfig
        from tau2.runner import run_tasks

        by_id = self._tau2_tasks_by_id()
        tau2_tasks = [by_id[t.id] for t in tasks if t.id in by_id]
        results: dict[str, Rollout] = {}

        # Tasks we couldn't map -> infra error rollouts (shouldn't happen).
        for t in tasks:
            if t.id not in by_id:
                results[t.id] = Rollout(
                    task_id=t.id, error=f"task id {t.id} not found in airline task set"
                )
        if not tau2_tasks:
            return results

        agent_m = gateway.agent_model()
        user_m = gateway.user_model()
        max_concurrency = int(os.environ.get("TAU2_MAX_CONCURRENCY", "100"))

        config = TextRunConfig(
            domain=DOMAIN,
            agent="llm_agent",
            llm_agent=agent_m,
            llm_args_agent=gateway.llm_args_for(agent_m),
            user="user_simulator",
            llm_user=user_m,
            llm_args_user=gateway.llm_args_for(user_m),
            num_trials=1,
            max_steps=100,
            max_errors=10,
            max_concurrency=max_concurrency,
            seed=int(seed),
        )

        # tau2's run_tasks reconfigures loguru to print() and emits progress to
        # STDOUT. The cap-evolve skills' stdout is a pure-JSON contract, so redirect
        # tau2's stdout to stderr for the duration to keep that contract intact.
        import contextlib
        import sys
        with contextlib.redirect_stdout(sys.stderr):
            sim_save = self._sim_save_path(
                ctx, self._split_of(ctx, [t.id for t in tasks]))
            sim_results = run_tasks(
                config,
                tau2_tasks,
                save_path=sim_save,
                console_display=False,
            )
            if sim_save is not None:
                # tau2 closes with a bare "run: tau2 view", which looks in
                # data/simulations and finds nothing — these sims live in the run dir.
                print(f"tau2 view --dir {sim_save.parent}", file=sys.stderr)

        for sim in sim_results.simulations:
            rollout = self._sim_to_rollout(sim)
            results[str(rollout.task_id)] = rollout

        # Any requested task with no simulation -> infra error rollout.
        for t in tasks:
            if t.id not in results:
                results[t.id] = Rollout(
                    task_id=t.id,
                    error="no simulation produced for task (tau2 returned nothing)",
                    metadata={"domain": DOMAIN, "tau2_reward": 0.0},
                )
        return results

    @staticmethod
    def _sim_to_rollout(sim) -> Rollout:
        """Map one tau2 ``SimulationRun`` to a cap-evolve ``Rollout`` (pure).

        Shared by ``run_batch`` and ``run_trials`` so the sim→Rollout contract
        (reward stashed in metadata for ``score``, infra-error detection, message
        trace, agent+user cost) is defined in exactly one place.
        """
        from tau2.data_model.simulation import TerminationReason

        infra_reasons = {
            TerminationReason.INFRASTRUCTURE_ERROR,
            TerminationReason.UNEXPECTED_ERROR,
        }

        task_id = str(sim.task_id)
        reward_info = sim.reward_info
        reward = (
            float(reward_info.reward)
            if reward_info is not None and reward_info.reward is not None
            else 0.0
        )
        cost_usd, tokens, cost_meta = _cost_and_tokens(sim)
        term = sim.termination_reason
        error = None
        if term in infra_reasons:
            error = f"tau2 terminated for infrastructure reason: {term}"

        try:
            messages = [m.model_dump() for m in sim.get_messages()]
        except Exception:
            messages = None

        fault_meta: dict = {}
        if _helpers.enabled() and reward < 1.0 and (hit := _helpers.fault_in_messages(messages)):
            # v2 helpers: a helper method in the candidate's tools.py (decorated ``@candidate_helper``)
            # raised during the sim. A candidate fault scores 0 under errored_trial_policy=fail; it is
            # not missing data, so crashing out of a hard task cannot raise the mean.
            error = f"candidate helper fault: {hit}"
            fault_meta = _helpers.candidate_fault_metadata(hit)

        if error is None and reward < 1.0 and _leaked_stop_continuation(messages):
            error = (
                "tau2 user-simulator emitted ###STOP### alongside leaked reasoning that "
                "explicitly planned to continue the conversation (documented artifact, "
                "docs/TAU2_SUMMARY.md row 7) — treated as uncontrollable noise, not an "
                "agent policy/tool failure."
            )

        reward_info_dump = (
            reward_info.model_dump(mode="json") if reward_info is not None else None
        )

        kind_meta: dict = {}
        if error is not None:
            evidence = " ".join(str(x) for x in (
                getattr(sim, "error", None), getattr(sim, "termination_error", None),
                getattr(reward_info, "info", None) if reward_info is not None else None) if x)
            kind_meta["error_kind"] = classify_error_kind(str(term), evidence)

        return Rollout(
            task_id=task_id,
            output=messages,
            trace=messages,
            cost_usd=cost_usd,
            tokens=tokens,
            error=error,
            metadata={
                "domain": DOMAIN,
                "tau2_reward": reward,
                "tau2_reward_info": reward_info_dump,
                "termination_reason": str(term),
                **cost_meta,
                **kind_meta,
                **fault_meta,
            },
        )

    def run_trials(
        self, tasks: list[Task], ctx, *, n_trials: int, base_seed: int
    ) -> dict[str, list[Rollout]]:
        """Run ALL trials of a task batch in ONE tau2 ``run_tasks`` call.

        Builds a single ``TextRunConfig`` with ``num_trials=n_trials`` and
        ``seed=int(base_seed)``, calls tau2 ``run_tasks`` once, then groups the
        returned ``SimulationRun``s by ``(task_id, trial)``. Returns
        ``{task_id: [rollout_t0, rollout_t1, ...]}`` — a list of length ``n_trials``
        in trial order, None-filling any (task, trial) tau2 didn't produce. This is
        much faster than looping ``run_batch`` per trial because tau2 schedules the
        whole task×trial grid under one concurrency pool.
        """
        import os

        import gateway  # sibling module
        from tau2.data_model.simulation import TextRunConfig
        from tau2.runner import run_tasks

        n_trials = int(n_trials)
        by_id = self._tau2_tasks_by_id()
        tau2_tasks = [by_id[t.id] for t in tasks if t.id in by_id]

        # Pre-seed every requested task with a None-filled trial list so missing
        # (task, trial) pairs surface as None (the harness records them as failures).
        results: dict[str, list[Rollout]] = {t.id: [None] * n_trials for t in tasks}

        # Tasks we couldn't map -> infra error rollout for every trial.
        for t in tasks:
            if t.id not in by_id:
                results[t.id] = [
                    Rollout(task_id=t.id, error=f"task id {t.id} not found in airline task set")
                    for _ in range(n_trials)
                ]
        if not tau2_tasks or n_trials <= 0:
            return results

        agent_m = gateway.agent_model()
        user_m = gateway.user_model()
        max_concurrency = int(os.environ.get("TAU2_MAX_CONCURRENCY", "125"))

        config = TextRunConfig(
            domain=DOMAIN,
            agent="llm_agent",
            llm_agent=agent_m,
            llm_args_agent=gateway.llm_args_for(agent_m),
            user="user_simulator",
            llm_user=user_m,
            llm_args_user=gateway.llm_args_for(user_m),
            num_trials=n_trials,
            max_steps=100,
            max_errors=10,
            max_concurrency=max_concurrency,
            seed=int(base_seed),
        )

        # tau2 prints progress to stdout; the cap-evolve skills' stdout is a pure-JSON
        # contract, so redirect tau2's stdout to stderr for the duration.
        import contextlib
        import sys
        with contextlib.redirect_stdout(sys.stderr):
            sim_save = self._sim_save_path(
                ctx, self._split_of(ctx, [t.id for t in tasks]))
            sim_results = run_tasks(
                config,
                tau2_tasks,
                save_path=sim_save,
                console_display=False,
            )
            if sim_save is not None:
                # tau2 closes with a bare "run: tau2 view", which looks in
                # data/simulations and finds nothing — these sims live in the run dir.
                print(f"tau2 view --dir {sim_save.parent}", file=sys.stderr)

        # Group each SimulationRun into its task's per-trial slot by sim.trial.
        for sim in sim_results.simulations:
            task_id = str(sim.task_id)
            trial = int(getattr(sim, "trial", 0) or 0)
            slot = results.get(task_id)
            if slot is None:
                slot = results[task_id] = [None] * n_trials
            if 0 <= trial < n_trials:
                slot[trial] = self._sim_to_rollout(sim)

        return results

    def run_target(self, task: Task, ctx, *, seed: int = 0) -> Rollout:
        """Run a single task by delegating to ``run_batch`` (base class requires this)."""
        batch = self.run_batch([task], ctx, seed=seed)
        return batch.get(task.id, Rollout(task_id=task.id, error="no rollout produced"))

    # ---- scoring ---------------------------------------------------------

    def score(self, task: Task, rollout: Rollout) -> Score:
        """Score a rollout with tau2's own reward; gold-AWARE, gold-SAFE feedback.

        Deterministic given the rollout: reads the reward/reward_info stashed in
        ``rollout.metadata`` during ``run_batch``. Infra-errored rollouts -> 0.0
        with feedback noting it's uncontrollable.
        """
        meta = rollout.metadata or {}

        if rollout.error:
            return Score(
                task_id=task.id,
                reward=0.0,
                feedback=(
                    "Rollout did not complete for an infrastructure reason "
                    f"({rollout.error}). This is uncontrollable noise, not an agent "
                    "policy/tool failure; do not optimize against it."
                ),
                metrics=_shown_metrics(0.0, {}, rollout),
            )

        reward = float(meta.get("tau2_reward", 0.0) or 0.0)
        reward_info = meta.get("tau2_reward_info") or {}

        # Surface the message trace to the feedback builder so it can localize
        # defects from the agent's OWN tool calls / observed state (gold-safe).
        # Prefer rollout.trace, then rollout.output, then any trace in metadata.
        ctx = dict(meta)
        ctx["trace"] = rollout.trace or rollout.output or meta.get("trace") or []

        feedback = self._build_feedback(reward, reward_info, ctx)
        return Score(
            task_id=task.id, reward=reward, feedback=feedback,
            metrics=_shown_metrics(reward, reward_info, rollout),
        )

    # ---- gold-safe rollout introspection (for argument-level feedback) ----
    #
    # The learning signal must localize the defect: name the wrong ARGUMENT key
    # and the AGENT'S OWN wrong value (never the gold value), the wrong target id,
    # and — for communication misses — the value the agent failed to state when it
    # is derivable from the agent's own observed state. Everything below reads ONLY
    # the agent's own messages/tool-calls/tool-results and the user's own profile
    # (as the agent observed it via get_user_details). It NEVER reads the gold/
    # expected arguments stored in reward_info's action_check.action — those keys
    # are used solely to know WHICH argument matters; the gold VALUES are not read.

    @staticmethod
    def _iter_agent_tool_calls(meta: dict):
        """Yield (tool_name, arguments) for every ASSISTANT tool call in the trace.

        Pure read of the agent's own messages. Deterministic order (trace order).
        """
        for msg in meta.get("trace") or []:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") != "assistant":
                continue
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                name = tc.get("name")
                args = tc.get("arguments") or {}
                if name:
                    yield str(name), (args if isinstance(args, dict) else {})

    @staticmethod
    def _user_profile_facts(meta: dict) -> dict:
        """Derive what the AGENT observed about the user's own profile/state.

        Reads only ``get_user_details``/``get_reservation_details`` TOOL RESULTS in
        the trace (the agent's own observations — gold-safe). Returns:
          {"payment_methods": [...ids...], "reservation_ids": [...ids...]}
        Best-effort and deterministic; returns empty lists when nothing is parseable.
        """
        import json
        import re

        payment_ids: list[str] = []
        reservation_ids: list[str] = []
        seen_p: set[str] = set()
        seen_r: set[str] = set()

        for msg in meta.get("trace") or []:
            if not isinstance(msg, dict) or msg.get("role") != "tool":
                continue
            content = msg.get("content")
            if not isinstance(content, str) or not content:
                continue
            obj = None
            try:
                obj = json.loads(content)
            except Exception:
                obj = None

            if isinstance(obj, dict):
                pm = obj.get("payment_methods")
                if isinstance(pm, dict):
                    for pid in pm.keys():
                        if pid not in seen_p:
                            seen_p.add(pid)
                            payment_ids.append(str(pid))
                elif isinstance(pm, list):
                    for entry in pm:
                        pid = entry.get("id") if isinstance(entry, dict) else None
                        if pid and pid not in seen_p:
                            seen_p.add(pid)
                            payment_ids.append(str(pid))
                res = obj.get("reservations")
                if isinstance(res, list):
                    for rid in res:
                        rid = str(rid)
                        if rid not in seen_r:
                            seen_r.add(rid)
                            reservation_ids.append(rid)
                rid = obj.get("reservation_id")
                if rid and str(rid) not in seen_r:
                    seen_r.add(str(rid))
                    reservation_ids.append(str(rid))
            else:
                # Fall back to regex over the raw text for known id shapes.
                for pid in re.findall(r"\b(?:credit_card|gift_card|certificate)_\d+\b", content):
                    if pid not in seen_p:
                        seen_p.add(pid)
                        payment_ids.append(pid)

        return {"payment_methods": payment_ids, "reservation_ids": reservation_ids}

    @classmethod
    def _localize_action(cls, gold_name: str, gold_keys: list[str], meta: dict, facts: dict) -> str:
        """Argument-level, gold-SAFE detail for one failed action check.

        ``gold_keys`` are the argument KEYS that matter (names only — gold-safe).
        We report the AGENT'S OWN value for those keys from its own call(s) of
        ``gold_name``; we never read or print the gold values. For id-shaped keys
        we surface what was AVAILABLE on the user's own profile/state.
        """
        agent_calls = [args for (n, args) in cls._iter_agent_tool_calls(meta) if n == gold_name]
        if not agent_calls:
            return f"{gold_name}: was never called (or not called correctly)"

        keys = gold_keys or sorted({k for c in agent_calls for k in c.keys()})
        # Use the LAST call of the tool (the state the agent settled on); deterministic.
        used = agent_calls[-1]
        parts: list[str] = []
        for k in keys:
            v = used.get(k, "<missing>")
            detail = f"{k}={v!r}"
            kl = k.lower()
            if "payment" in kl and facts.get("payment_methods"):
                avail = facts["payment_methods"]
                if v not in avail:
                    detail += f" (not on the user's profile; available={avail})"
            elif ("reservation" in kl or kl in {"reservation_id", "target", "res_id"}) and facts.get(
                "reservation_ids"
            ):
                avail = facts["reservation_ids"]
                if v not in avail:
                    detail += f" (not among the user's reservations; held={avail})"
            parts.append(detail)
        return f"{gold_name}: agent used " + ", ".join(parts)

    @classmethod
    def _localize_communicate(cls, check: dict, meta: dict, facts: dict) -> str | None:
        """Name a derivable un-stated value for a missed communicate check (gold-safe).

        We only surface a concrete value the agent could have computed from its OWN
        observed state (e.g. a total cost summed from the user's observed payment/
        reservation data). The check's ``info`` text may embed the gold answer, so we
        DO NOT echo it verbatim — we classify the topic and, when a total is derivable,
        name the computed value. Returns None when nothing is safely derivable.
        """
        info = str(check.get("info") or "").lower()
        if "total" in info and ("cost" in info or "price" in info or "$" in info):
            total = cls._derive_total_cost(meta)
            if total is not None:
                return f"did not state the computed total cost (derivable from your own observed amounts: ${total:.2f})"
            return "did not state the computed total cost (sum the amounts you already observed and state it)"
        return None

    @staticmethod
    def _derive_total_cost(meta: dict):
        """Best-effort, deterministic sum of payment amounts the AGENT itself observed.

        Reads only the agent's own tool-call arguments / tool results in the trace
        (e.g. ``payment``/``amount`` fields). Returns a float total or None.
        """
        import json

        total = 0.0
        found = False
        # From the agent's own write-tool-call payment arguments.
        for _name, args in Adapter._iter_agent_tool_calls(meta):
            pay = args.get("payment") if isinstance(args, dict) else None
            if isinstance(pay, dict) and isinstance(pay.get("amount"), (int, float)):
                total += float(pay["amount"])
                found = True
            elif isinstance(args.get("amount"), (int, float)):
                total += float(args["amount"])
                found = True
        if found:
            return total
        # Otherwise from observed tool results carrying an "amount"/"total".
        for msg in meta.get("trace") or []:
            if not isinstance(msg, dict) or msg.get("role") != "tool":
                continue
            content = msg.get("content")
            if not isinstance(content, str):
                continue
            try:
                obj = json.loads(content)
            except Exception:
                continue
            if isinstance(obj, dict):
                for k in ("total", "total_cost", "amount"):
                    if isinstance(obj.get(k), (int, float)):
                        total += float(obj[k])
                        found = True
        return total if found else None

    @classmethod
    def _build_feedback(cls, reward: float, reward_info: dict, meta: dict) -> str:
        """Argument-level, gold-SAFE learning signal.

        For each failing check we localize the defect: name the wrong ARGUMENT key +
        the AGENT'S OWN wrong value (never the gold value), the wrong target id, and
        — for communicate misses — the un-stated computed value when derivable from
        the agent's own state. A tool-name-only signal is too coarse for the optimizer
        to localize a fix. Falls back to the tool-name message when a piece cannot be
        safely derived. Deterministic on a fixed rollout. The text speaks for this ONE
        trial ("Trial reward: ..."): core shows it under the task's mean reward, next to the
        other trials' text.
        """
        if not reward_info:
            if reward >= 1.0:
                return "This trial fully solved the task (reward 1.0)."
            return (
                f"Trial scored {reward:.3f}. No detailed check breakdown is available "
                "for this rollout."
            )

        facts = cls._user_profile_facts(meta)
        lines: list[str] = [f"Trial reward: {reward:.3f}."]

        # tau2 multiplies only the components in `reward_basis`; at the pinned tau2 every airline
        # task is scored on DB + COMMUNICATE. The ACTION check compares arguments exactly, so it also fails on
        # harmless extra keys, and when ACTION is not in the basis it cannot change the score.
        # Such failures are therefore not defects: skipped on a passing trial, labeled as
        # diagnostic on a failing one. With no basis recorded, actions are treated as counting —
        # unless the reward is already 1.0, which tau2 could not reach by multiplying a failed
        # ACTION component into the product, so a failed action check there is a false lead.
        basis = [str(getattr(b, "value", b)).upper()
                 for b in (reward_info.get("reward_basis")
                           or list((reward_info.get("reward_breakdown") or {}).keys()))]
        actions_count = "ACTION" in basis or (not basis and reward < 1.0)

        # A premature termination (e.g. MAX_STEPS) leaves every check null; tau2 records the
        # reason in reward_info["info"]["note"], and it is the only stated cause of that zero.
        # Keyed on the checks being absent, since some tau2 versions keep the task's
        # reward_basis on these trials.
        note = (reward_info.get("info") or {}).get("note") if isinstance(
            reward_info.get("info"), dict) else None
        graded = any(reward_info.get(k) for k in (
            "db_check", "action_checks", "communicate_checks", "nl_assertions", "env_assertions"))
        if note and not graded and reward < 1.0:
            lines.append(
                f"The rollout was not graded: {str(note).rstrip('.')}. Every graded check is "
                "therefore null, so "
                "this zero says nothing specific about the policy or the tools. If it recurs on "
                "one task, that task needs more steps or a shorter path, not a different edit."
            )
            return " ".join(lines)

        db_check = reward_info.get("db_check")
        db_mismatch = db_check is not None and not db_check.get("db_match", True)

        # Action checks: localize each failed action at the ARGUMENT level. Not reported on a
        # passing trial whose reward does not include ACTION: there is nothing to fix.
        action_checks = reward_info.get("action_checks") or []
        if not actions_count and reward >= 1.0:
            action_checks = []
        details: list[str] = []
        for ac in action_checks:
            if ac.get("action_match", True):
                continue
            action = ac.get("action") or {}
            name = action.get("name") or action.get("func_name") or "an action"
            # KEYS that matter (names only — gold-safe). Prefer compare_args; else the
            # gold arg keys (keys, not values). Values are never read.
            gold_keys = action.get("compare_args")
            if not gold_keys:
                gold_args = action.get("arguments")
                gold_keys = sorted(gold_args.keys()) if isinstance(gold_args, dict) else []
            try:
                details.append(cls._localize_action(str(name), list(gold_keys or []), meta, facts))
            except Exception:
                details.append(f"{name}: not performed correctly (right tool, right arguments)")

        # DB check (final environment state matches expectation). The pointer to per-action
        # detail appears only when such detail follows. With no mismatched gold action the
        # divergence is not a wrong argument, so the agent's own writes are listed instead.
        if db_mismatch:
            if details:
                lines.append(
                    "Database state does NOT match the expected final state — a "
                    "required write (book/update/cancel) was missing, wrong, or extra. "
                    "See the per-action detail below for the specific wrong argument."
                )
            else:
                writes = [
                    f"{n}({', '.join(f'{k}={v!r}' for k, v in sorted(a.items()) if k in ('reservation_id', 'cabin', 'total_baggages', 'nonfree_baggages', 'insurance'))})"
                    for n, a in cls._iter_agent_tool_calls(meta)
                    if n in ("book_reservation", "cancel_reservation", "send_certificate",
                             "update_reservation_flights", "update_reservation_baggages",
                             "update_reservation_passengers")
                ]
                msg = (
                    "Database state does NOT match the expected final state, but NO gold action "
                    "mismatched — so this is not a wrong argument value. The divergence is an "
                    "EXTRA or DUPLICATED write, or a write side effect: every successful update "
                    "appends a charge to `payment_history`, and re-issuing a corrected write "
                    "does not undo the first one. "
                )
                if writes:
                    msg += (f"The {len(writes)} write(s) you performed, in order: "
                            + "; ".join(writes) + ". Check whether one of them should not have "
                            "happened at all, or happened twice.")
                else:
                    msg += "You performed NO writes at all, so a required write is simply missing."
                lines.append(msg)

        if details:
            if actions_count:
                lines.append("Action-level defects (your own wrong values): "
                             + "; ".join(details) + ".")
            elif db_mismatch:
                lines.append("Action-trace detail (DIAGNOSTIC ONLY - this task is scored on "
                             + "/".join(basis) + ", so action checks do NOT affect your reward, "
                             "and they also fail on harmless extra fields; use these only as a "
                             "clue to the wrong write): " + "; ".join(details) + ".")

        # Communicate checks: name the un-stated derivable value when possible.
        communicate_checks = reward_info.get("communicate_checks") or []
        missed_comm = [c for c in communicate_checks if not c.get("met", True)]
        if missed_comm:
            comm_details: list[str] = []
            for c in missed_comm:
                try:
                    d = cls._localize_communicate(c, meta, facts)
                except Exception:
                    d = None
                if d:
                    comm_details.append(d)
            if comm_details:
                lines.append("Communication misses: " + "; ".join(comm_details) + ".")
            else:
                lines.append(
                    f"{len(missed_comm)} required piece(s) of information were not clearly "
                    "communicated to the user. State the confirmations/details (e.g. the "
                    "computed total, the new flight times) the policy requires you to convey."
                )

        # NL assertions.
        nl_assertions = reward_info.get("nl_assertions") or []
        missed_nl = [n for n in nl_assertions if not n.get("met", True)]
        if missed_nl:
            lines.append(
                f"{len(missed_nl)} behavioral expectation(s) were not met. Re-check the "
                "policy steps for this scenario."
            )

        # Env assertions.
        env_assertions = reward_info.get("env_assertions") or []
        missed_env = [e for e in env_assertions if not e.get("met", True)]
        if missed_env:
            lines.append(
                f"{len(missed_env)} environment assertion(s) failed (the resulting "
                "system state was not as required)."
            )

        if reward >= 1.0 and len(lines) == 1:
            lines.append("All reward checks met.")

        return " ".join(lines)

    # ---- making a candidate live ----------------------------------------

    def apply(self, candidate_dir, edits=None) -> None:
        """Make ``candidate_dir`` the live airline capability (policy + tools).

        Overrides the registry's airline env constructor so tau2's ``run_tasks``
        builds an ``Environment(domain_name="airline", policy=<candidate policy>,
        tools=<candidate AirlineTools>)``. Idempotent and safe to call repeatedly:
        the pristine constructor is snapshotted once and always reset before
        installing the new candidate's constructor.
        """
        # Write edits first (pure), if any.
        if edits:
            self.materialize(candidate_dir, edits)

        candidate_dir = Path(candidate_dir)

        from tau2.environment.environment import Environment
        from tau2.registry import registry

        # Snapshot the pristine constructor exactly once (process-global).
        if Adapter._original_env_ctor is None:
            Adapter._original_env_ctor = registry._domains.get(DOMAIN)

        # Reset to pristine before installing the new candidate (idempotency).
        if Adapter._original_env_ctor is not None:
            registry._domains[DOMAIN] = Adapter._original_env_ctor

        policy_text = _read_candidate_policy(candidate_dir)

        def candidate_get_environment(db=None, solo_mode: bool = False):
            if solo_mode:
                raise ValueError("Airline domain does not support solo mode")
            tools = _build_candidate_tools(candidate_dir)
            return Environment(
                domain_name=DOMAIN,
                policy=policy_text,
                tools=tools,
            )

        registry._domains[DOMAIN] = candidate_get_environment
