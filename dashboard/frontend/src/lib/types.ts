/** Mirrors the Plan 1 backend payloads (see core/cap_evolve/dashboard.py schemas). */

/** Run outcome, derived by the reducer from the event log's own evidence.
 *  `interrupted` and `budget_exhausted` used to both masquerade as "live". */
export type RunStatus =
  | 'running'
  | 'awaiting_agent'
  | 'completed'
  | 'budget_exhausted'
  | 'stalled'
  | 'interrupted'
  | 'failed'
  // A run whose artifacts predate status derivation (e.g. an older static export).
  // Absence of evidence is NOT evidence of failure, so it gets its own state.
  | 'unknown'

/** For a `budget_exhausted` status: which condition fired. `'plan'` (`max_iterations` /
 *  `stall` / `stop_at_reward`) means the run finished or stopped early as configured —
 *  not a ceiling. `'cap'` is a real money/metric-call ceiling. `''`/absent for every
 *  other status (#413). */
export type StatusKind = 'plan' | 'cap' | ''

export type Verdict = 'accept' | 'reject' | 'indecisive' | 'no measurement'

/** One row of summary.gate_decisions, as `reduce_run()` emits it. A value the gate did
 *  not record is `null`/absent — never a stand-in 0. */
export interface GateDecision {
  iteration: number | null
  candidate: string
  verdict: Verdict
  val: number | null
  parent: string | null
  parent_val: number | null
  delta: number | null
  stderr: number | null
  n: number | null
  k_se: number | null
  threshold: number | null
  /** 2·SE — the smallest Δ̄ this measurement could resolve. Absent on older run dirs. */
  resolvable_effect_size?: number | null
  reason: string
  /** Which reference the gate actually used ("parent" vs a drift-controlled reference). */
  gate_mode?: string | null
  /** The RAW gate verdict before any override — present only when the driver overrode
   *  it (see `overrode_gate`). A raw accept can still end in a final `verdict` of
   *  reject: this is the number that disagreement is measured against. */
  gate_verdict?: Verdict | null
  /** A second, drift-controlled verdict against same-round null-control replicates —
   *  absent when the round measured no controls. */
  control_relative_verdict?: Verdict | null
  control_relative_delta?: number | null
  /** Whether `control_relative_verdict` agrees across EVERY control replicate, not
   *  just on their pooled average — read from the round's own gate table. */
  verdict_stable?: boolean | null
  /** The smallest delta this round could resolve as real signal (vs measurement
   *  noise) — a candidate's delta below this is not evidence either way. */
  evidence_bar?: number | null
  /** True when the driver's final `verdict` disagrees with the raw `gate_verdict` —
   *  e.g. a raw accept overridden to reject on the control-relative comparison. */
  overrode_gate?: boolean | null
  /** Why the driver overrode the raw gate, when it did (e.g. "driver_judgement"). */
  reject_basis?: string | null
}

/** One spend row. `usd: null` means the cost was never recorded (show "—", not $0). */
export interface CostRow {
  phase: 'intake' | 'baseline' | 'optimize' | 'finalize'
  kind: 'intake' | 'baseline_eval' | 'candidate_eval' | 'test_eval' | 'optimizer_call'
  label: string
  candidate: string | null
  split: string | null
  usd: number | null
  seconds: number
  tokens: number
  note?: string
}

export interface CostLedger {
  rows: CostRow[]
  attributed_usd: number
  total_usd: number
  /** Recorded spend the event rows cannot account for. Shown, never hidden. */
  unattributed_usd: number
  rows_missing_cost: number
  /** See RunSummary.cost.metered — $0 after real calls is missing data, not free. */
  metered?: boolean
}

/** One event from the run's append-only log, phase-tagged and sanitized. */
export interface LogRow {
  seq: number
  t: number | null
  kind: string
  phase: 'intake' | 'baseline' | 'optimize' | 'finalize'
  candidate: string | null
  detail: Record<string, unknown>
  /** Optimizer stderr / diagnosis prose, control-characters stripped. */
  text: string
}

/** Which panels this run has real data for. Absent signal ⇒ panel omitted, never faked. */
export interface RunCapabilities {
  per_task: boolean
  /** Sealed test (and seed-on-test) per-task rewards, when finalize() persisted them. */
  test_per_task?: boolean
  lineage: boolean
  gate: boolean
  cost: boolean
  log: boolean
  trajectories: boolean
  diffs: boolean
  minibatch: boolean
  gepa: boolean
  skillopt: boolean
  epochs: boolean
  focus: boolean
  evograph: boolean
  parallel: boolean
  freeform: boolean
  /** agent-optimize recorded tiered cheap screens (`screen` events + `screens/*.json`). */
  screens: boolean
  /** The optimizer wrote its own `dashboard.html` snapshot mid-run (via `cap-evolve
   *  dashboard --export`) -- shows the "Process" tab. */
  process_html: boolean
  /** At least one round's driver reported an empty/malformed handover
   *  (`optimizer_context_warning`) — that round's note is reconstructed, not live. */
  context_warnings?: boolean
}

export interface SplitsInfo {
  train: number | null
  val: number | null
  test: number | null
  seed: number | null
  /** train==val==test — the "test" number is NOT a generalization estimate. */
  no_holdout: boolean
  warning: string
}

export interface EvographRound {
  round: number | string | null
  split: string | null
  started_at: string | null
  completed_at: string | null
  num_tasks: number | null
  primary_metric: string | null
  metrics: Record<string, number | null>
  cost_usd: number | null
}

export interface EvographWeakness {
  slug: string
  status?: string
  tags?: string[]
  discovered_in_round?: string | number
  solved_in_round?: string | number
  affected_tasks?: string[]
  related?: string[]
  num_solutions?: number
  [k: string]: unknown
}

export interface AlgoExtra {
  minibatch?: { candidate: string | null; reward: number | null; n_tasks: number | null; tasks: string[]; t: number | null }[]
  gepa?: { kind: string; t: number | null; candidate: string | null; detail: Record<string, unknown> }[]
  skillopt?: { kind: string; t: number | null; epoch?: number | null; lr?: number | null; candidate: string | null; detail: Record<string, unknown> }[]
  epochs?: number[]
  focus?: string[]
  evograph?: { rounds: EvographRound[]; weaknesses: EvographWeakness[] }
  parallel?: Record<string, unknown>[]
  screens?: ScreenRow[]
}

/** One agent-optimize cheap screen: a paired subset eval that decides whether a
 *  candidate is worth a full val run. `mean_delta` is a SUBSET statistic — never a val
 *  score — and `inconclusive` means the subset could not separate the two. */
export interface ScreenRow {
  candidate: string
  screen_tag: string
  tier: number | null
  decision: string | null
  inconclusive: boolean
  mean_delta: number | null
  se: number | null
  n: number | null
  threshold: number | null
  net_rollouts: number | null
  ids: string[]
  holdout: string[]
  informative: string[]
  fixed: string[]
  regressed: string[]
  pool_n: number | null
  t: number | null
  rationale?: string | null
  /** The candidate this screen compared against (usually the current best/parent). */
  reference?: string | null
  /** Per-task reward on the subset, rebuilt from this screen's own persisted rollouts —
   *  the same shape a full-val node's `per_task` uses, so a screen renders identically
   *  in the Tasks matrix. Empty when no rollouts were persisted for this screen. */
  per_task?: Record<string, number>
  feedback?: Record<string, string>
  /** Per-task delta vs `reference`, straight from this screen's own `paired.deltas` —
   *  the number the screen actually decided on (never re-derived from `per_task`). */
  delta_by_task?: Record<string, number>
}

/** One row from GET /api/runs (light hub summary). */
export interface RunSummary {
  run_id: string
  path: string
  algorithm: string | null
  status: RunStatus
  status_reason?: string
  status_kind?: StatusKind
  best_val: number | null
  baseline_val: number | null
  delta_pct: number | null
  delta_abs?: number | null
  test_reward?: number | null
  iterations: number
  total_usd: number | null
  /** False => the runner reports no cost; total_usd is missing data, not $0. */
  cost_metered?: boolean
  last_event_t?: number | null
  mtime: number
}

export type NodeStatus = 'seed' | 'accepted' | 'rejected' | 'indecisive' | 'failed' | 'screened'

/** One row of reduced["summary"].per_iteration — optimizer vs runner cost/time per step.
 * Cost fields are nullable (runner cost is often $0/null on RITS); time is always set. */
export interface PerIterationCost {
  iteration: number
  candidate: string
  status: NodeStatus
  optimizer_usd: number | null
  optimizer_seconds: number
  optimizer_tokens: number
  /** Cache-read/-creation tokens the optimizer CLI reported for this step (#575 D.3).
   *  Null (not 0) on any run recorded before that capture existed. */
  optimizer_cache_read_tokens?: number | null
  optimizer_cache_creation_tokens?: number | null
  runner_usd: number | null
  runner_seconds: number
  runner_tokens: number
}

/** One row of reduced["summary"].evaluations — a single scoring of a candidate on a
 * split. Distinct from PerIterationCost (which is optimizer-step oriented): this is
 * the eval-centric view (baseline seed-on-val, every full val eval, the sealed test).
 * cost_usd/tokens/seconds are the RUNNER spend that produced the eval. */
export interface Evaluation {
  id: string
  kind: 'baseline' | 'candidate' | 'test'
  candidate: string
  split: string
  reward: number | null
  stderr: number | null
  n_tasks: number
  trials: number
  cost_usd: number
  seconds: number
  tokens: number
  /** {cost_source: count} from Rollout.metadata, e.g. {"unpriced": 12} — present only
   * when some rollout's adapter tagged it (an unmetered target model). */
  cost_source?: Record<string, number>
}

/** A candidate in reduced["graph"].nodes. */
export interface GraphNode {
  id: string
  parent: string | null
  children: string[]
  status: NodeStatus
  val: number | null
  stderr?: number | null
  per_task?: Record<string, number>
  /** Secondary objectives' per-task values for a multi-objective run (e.g. {t1: {cost:
   *  0.02}}) — currently just "cost" (mean cost_usd over the task's trials). Empty/absent
   *  on every single-objective run, or when nothing was priced per task (#676). */
  per_task_metrics?: Record<string, Record<string, number>>
  feedback?: Record<string, string>
  /** Tasks this candidate fixed / broke vs its parent, when the run recorded the
   *  movement. Empty (not absent-as-zero) when nothing was recorded. */
  fixed?: string[]
  broke?: string[]
  cost_usd?: number | null
  tokens?: number | null
  opt_cost_usd?: number | null
  opt_tokens?: number | null
  seconds?: number | null
  optimizer_seconds?: number | null
  runner_seconds?: number | null
  iteration?: number | null
  reason?: string | null
  /** The parent's val at the time this candidate was gated (null when not recorded). */
  parent_val?: number | null
  epoch?: number
  merge_of?: string[]
  /** Optimizer's self-reported classification of this edit (e.g. PROMPT_EDIT,
   *  TOOL_CODE_EDIT, VALIDATOR_ADD, MIXED). Optional/nullable — absent on runs that
   *  predate this field or never set it. */
  change_type?: string | null
  best_so_far?: boolean
  /** Which diagnose() failure cluster(s) this edit targeted (graph.jsonl, #446). */
  cluster_ids?: string[]
  /** The task subset a cheap screen ran this candidate on before full val (graph.jsonl). */
  subset?: { task_ids: string[]; tier: number | null } | null
  micro_tests?: string[]
  /** 'screen' marks a synthetic, non-graph entry the Tasks matrix builds from a cheap
   *  screen's own rollouts (see `ScreenRow.per_task`) — never emitted by the reducer
   *  itself, so absent means "a real candidate". */
  kind?: 'candidate' | 'screen'
  /** Structured gate numbers the reducer copies onto the node when the algorithm
   *  recorded them (see dashboard.py `_gk` loop). All optional: older run dirs lack them. */
  gate_delta?: number | null
  gate_stderr?: number | null
  gate_n?: number | null
  gate_k_se?: number | null
  gate_threshold?: number | null
  gate_resolvable_effect_size?: number | null
  gate_mode?: string | null
  gate_verdict?: Verdict | null
  control_relative_verdict?: Verdict | null
  control_relative_delta?: number | null
  evidence_bar?: number | null
  overrode_gate?: boolean | null
  reject_basis?: string | null
  verdict_stable?: boolean | null
  /** Set when the driver's own handover file came back empty/malformed for this
   *  round: the `reason`/`note` shown is reconstructed after the fact, not the
   *  optimizer's live reasoning. */
  context_warning?: { what: string | null; error: string | null } | null
  /** commit.py's compliance check (#684 item 10): set when real wall-clock time passed
   *  since the previous decision but this one still carries optimizer_seconds=0/
   *  optimizer_usd=0 — nothing counted the proposer's own thinking time for it. */
  optimizer_cost_warning?: string | null
  /** gate_mode: pareto's own objective values (reward is already `val`), and whether/why
   *  this candidate joined the persistent cross-round ParetoArchive (#684 item 9, read
   *  from round.py's own gate table — see dashboard.py's `gate_table` lookup). Absent on
   *  every paired/epsilon_constraint round. */
  objective_values?: Record<string, number> | null
  pareto_archive?: {
    inserted?: boolean
    reason?: string
    values?: Record<string, number>
    size_after?: number
  } | null
  /** Which round.py invocation gated this candidate, when one did (agent-optimize).
   *  Nodes sharing this id were evaluated and gated TOGETHER, not sequentially —
   *  absent for candidates not gated via round.py. */
  round_id?: string | null
  /** Optimizer diagnosis for this candidate (from DIAGNOSIS.json). */
  diagnosis?: Diagnosis | null
  /** Per-task outcome classification vs parent. */
  outcomes?: Outcomes | null
  /** Prompt map metadata for capability files. */
  prompt_map?: PromptMap | null
  /** Run schema v2 (docs/RUN_SCHEMA_V2.md), filled by dashboard_views.enrich — all
   *  optional: an old run still gets eval_state/coverage derived from its events. */
  eval_state?: EvalState
  coverage?: Coverage | null
  /** Every parent (merge results have 2+); `parent` stays parents[0]. */
  parents?: string[]
  merge_base?: string | null
  base_for_eval?: string | null
  edit?: NodeEdit | null
  vs_parent?: VsParent | null
  matched_task_ids?: string[]
  decisions?: OptimizerDecision[]
}

export type EvalState = 'unevaluated' | 'screened' | 'partial' | 'full'

export interface Coverage {
  split?: string
  task_ids?: string[]
  n_tasks: number
  n_val_tasks: number
  full?: boolean
  stage?: string
}

export interface NodeEdit {
  change_type?: string
  cluster_ids?: string[]
  target_tasks?: string[]
  hypothesis?: string
  files_changed?: string[]
}

export interface VsParent {
  reward?: { d: number | null; se: number | null; z: number | null; n: number | null }
  cost_matched?: {
    d: number | null; rel: number | null; se: number | null; z: number | null
    n_matched?: number; coverage?: number | null; matched_task_ids?: string[]
  }
  ecps?: { d: number | null; rel: number | null }
  latency?: { d: number | null; rel: number | null }
}

/** One optimizer decision (summary.decisions / node.decisions). */
export interface OptimizerDecision {
  t: number | null
  id: string
  decision: string
  evidence: Record<string, unknown>
  rationale?: string | null
  optimizer_usd?: number | null
}

/** GET /api/runs/{id}/objectives -- per-candidate arm stats from per-trial rollouts. */
export interface ObjectivesRow {
  parent: string | null
  eval_state?: EvalState
  optimizer_usd: number | null
  reward?: number | null
  cost_overall?: number | null
  cost_matched_success?: number | null
  cost_per_success?: number | null
  latency_s?: number | null
  n_tasks?: number
  n_trials?: number
  vs_parent?: VsParent | null
}
export interface RunObjectives {
  theta: number
  candidates: Record<string, ObjectivesRow>
}

/** Merge-hunk class from /capdiff: inherited:<parent>[,<parent>] | inherited:both | reverted | new. */
export type MergeClass = string
export interface CapDiffRow { t: 'add' | 'del' | 'ctx' | 'hunk'; l: string; c?: MergeClass }
export interface CapDiffFile { path: string; added: number; removed: number; rows: CapDiffRow[] }
export interface CapDiffEdge {
  from?: string; to?: string; base: string; parents: string[]; merge: boolean; files: CapDiffFile[]
}
export interface CapDiffResult {
  target: string
  mode: string
  base?: string
  parents?: string[]
  merge?: boolean
  files?: CapDiffFile[]
  /** ancestry mode only */
  edges?: CapDiffEdge[]
  blame?: Record<string, { start: number; end: number; by: string }[]>
}

export interface RunGraph {
  nodes: GraphNode[]
  root: string
  best_id: string | null
}

export interface RunSummaryDetail {
  run_id?: string
  algorithm?: string | null
  algorithm_source?: string | null
  status?: RunStatus
  status_reason?: string
  status_kind?: StatusKind
  started_t?: number | null
  last_event_t?: number | null
  /** Real wall time: first event → last event when the run is over, first event → now
   *  while it is still running (see elapsed_open). Includes idle gaps, unlike
   *  wall_clock_seconds. */
  elapsed_seconds?: number | null
  /** True ⇒ elapsed_seconds has no end yet and is still growing; label it "so far". */
  elapsed_open?: boolean
  event_count?: number
  capabilities?: RunCapabilities
  splits?: SplitsInfo | null
  gate_decisions?: GateDecision[]
  /** Optimizer decisions in event order (Run schema v2). */
  decisions?: OptimizerDecision[]
  cost_ledger?: CostLedger
  log?: LogRow[]
  algo_extra?: AlgoExtra
  baseline_val: number | null
  baseline_stderr?: number | null
  best_val: number | null
  best_id?: string | null
  delta_abs?: number | null
  delta_pct: number | null
  test_reward: number | null
  test_stderr?: number | null
  test_sealed?: boolean
  test_rescore_override?: { used: boolean; count: number }
  /** Number of OTHER runs that already scored this same test split; present only when > 0. */
  test_reuse_count?: number
  /** The SEED's score on the same sealed test split, and best − seed on test. A sealed
   *  test number means nothing without it: `test_delta === 0` is the normal reading for
   *  a run whose best candidate is the seed. */
  test_baseline_reward?: number | null
  test_delta?: number | null
  /** {k: pass^k}. A k is ABSENT when k > num_trials (undefined ⇒ show "N/A", never 0). */
  test_pass_k?: Record<string, number> | null
  /** The full bookend `finalize` writes into final.json (seed/best × train/val/test),
   *  flattened to scalars the same way test_reward/test_baseline_reward already are.
   *  Absent/null when train was skipped (empty split, or identical to val — see
   *  train_equals_val) rather than genuinely 0. */
  train_reward?: number | null
  train_baseline_reward?: number | null
  train_delta?: number | null
  train_equals_val?: boolean | null
  counts?: {
    accepted: number
    rejected: number
    /** ABSENT in older/static exports — never interpolate it unguarded. */
    indecisive?: number
    failed: number
    seed: number
    total: number
  }
  frontier?: number
  tasks?: string[]
  /** Declared multi-objective config (pareto gate_mode), read from capevolve.yaml.
   *  Absent/null on an ordinary single-objective run — the Tasks tab renders exactly
   *  as before whenever this is unset or has one entry (#676). */
  objectives?: { name: string; direction: 'maximize' | 'minimize' | string }[] | null
  wall_clock_seconds?: number | null
  optimizer_seconds?: number | null
  runner_seconds?: number | null
  intake_seconds?: number | null
  cost?: {
    optimizer_usd: number | null
    runner_usd: number | null
    intake_usd?: number | null
    total_usd: number | null
    /** False when the run made real calls yet reports exactly $0 — the runner does
     *  not report cost (self-hosted vLLM, an internal endpoint, a proxy that returns
     *  no usage). Render "not metered", never "$0.000": nobody measured that. */
    metered?: boolean
  }
  tokens?: number | null
  tokens_by_role?: { runner: number; optimizer: number; intake: number }
  /** Cache-read/-creation token totals (#575 D.3), summed across iterations that
   *  reported them. Null ("not recorded"), never 0, when nothing did. */
  cache_read_tokens?: number | null
  cache_creation_tokens?: number | null
  per_iteration?: PerIterationCost[]
  /** Sealed-test per-task rewards for the best candidate / for the seed, when
   *  finalize() persisted them — shown the same way val's per-task scores are. */
  test_per_task?: Record<string, number> | null
  test_baseline_per_task?: Record<string, number> | null
  evaluations?: Evaluation[]
  /** Timeline activities for visualization (optimizer calls, evaluations, gates). */
  activities?: Activity[]
  intake?: {
    usd: number
    seconds: number
    tokens: number
    output_summary?: string
    implemented?: string[]
    /** True only when an "intake" event was actually logged (intake.json was
     * written) — false means intake's cost was never metered, not that it was $0. */
    recorded?: boolean
  }
  budget?: {
    max_iterations?: number
    max_metric_calls?: number
    max_usd?: number
    max_optimizer_usd?: number
    stall?: number
  } | null
  spent?: {
    iterations?: number
    metric_calls?: number
    usd?: number
    optimizer_usd?: number
    intake_usd?: number
  } | null
  budget_warnings?: { metric: string; pct: number; spent: number; limit: number }[]
  gate_warnings?: unknown[]
  /** Run-level annotations ({kind, candidate, text}): diagnose/optimizer_error events and
   *  diagnosis_parse_warning. NOT per-candidate diagnoses — read graph.nodes[i].diagnosis. */
  diagnoses?: unknown[]
  git_log?: { hash: string; subject: string }[]
  /** The intake-authored project config — capevolve.yaml (grouped), PROJECT.md, and
   *  every other file under the project dir (adapters/, seed_capability/, splits). */
  config?: {
    project_dir: string
    spec_missing: boolean
    /** The spec file exists but could not be read or parsed (e.g. a YAML syntax error):
     *  the message names the file and line. `null` (or absent, older runs) when it read fine. */
    spec_error?: string | null
    spec_groups: { group: string; items: { key: string; value: unknown }[] }[]
    project_md: string | null
    files: { path: string; size: number; preview: string | null; truncated: boolean; binary: boolean }[]
  } | null
  /** Run-level optimizer narrative — JOURNAL/INSIGHTS/META_INSIGHTS/FRAMEWORK_IMPROVEMENTS
   *  plus the best candidate's PROCESS.md, in that order. */
  narrative?: {
    files: { name: string; title: string; text: string; template_only: boolean }[]
  } | null
}

/** GET /api/runs/{id}. */
export interface RunDetail {
  run_id: string
  path: string
  graph: RunGraph
  summary: RunSummaryDetail
}

/** GET /api/runs/{id}/rollouts. */
export interface RolloutRow {
  task_id: string
  candidate: string
  trial: number
  split: string
  reward: number | null
  feedback: string
  file: string
}

/** One file in GET /api/runs/{id}/diff/{candidate}. */
export interface DiffFile {
  path: string
  added: number
  removed: number
  rows: { t: 'add' | 'del' | 'ctx' | 'hunk'; l: string }[]
}

export interface CandidateDiff {
  candidate: string
  parent: string | null
  files: DiffFile[]
}

/** GET /api/compare. */
export interface CompareRow {
  run_id: string
  algorithm: string | null
  baseline_val: number | null
  baseline_stderr?: number | null
  best_val: number | null
  delta_pct: number | null
  test_reward: number | null
  total_usd: number | null
  cost_metered?: boolean
  tokens: number | null
  iterations: number
  status?: RunStatus
  splits?: SplitsInfo | null
  /** The val task ids this run's means are over. Runs with different task sets are NOT
   *  comparable — the view says so rather than putting them in one chart silently. */
  tasks?: string[]
  series: { iteration: number; best_so_far: number }[]
}

export interface CompareResult {
  runs: CompareRow[]
  tasks: string[]
}

/** GET /api/runs/{id}/memory. */
export interface HistoryEntry {
  candidate_id: string
  summary: string
  val: number | null
}
export interface RejectedEntry {
  candidate_id: string
  summary: string
  reason: string
  val: number | null
}
export interface MemoryResult {
  history: HistoryEntry[]
  rejected: RejectedEntry[]
}

/** GET /api/runs/{id}/candidate/{cid}/files. */
export interface CandidateFile {
  name: string
  text: string
}

/** GET /api/runs/{id}/tree — a generic, format-agnostic directory listing. */
export interface TreeEntry {
  name: string
  path: string
  type: 'dir' | 'file'
  size?: number | null
  children?: TreeEntry[]
}
export interface TreeResult {
  path: string
  entries: TreeEntry[]
  truncated?: boolean
}

/** GET /api/runs/{id}/file — one text file (size-capped, binary-detected). */
export interface FileResult {
  path: string
  binary: boolean
  size: number
  truncated?: boolean
  text: string | null
}

/** GET /api/runs/{id}/git/log + /git/diff. */
export interface GitCommit {
  hash: string
  subject: string
  iter: number
}
export interface GitDiffResult {
  from: string
  to: string
  available?: boolean
  error?: string
  files: DiffFile[]
}

/** GET /api/runs/{id}/rollout/{file}. */
export interface RolloutDetail {
  input?: unknown
  rollout?: {
    output?: unknown
    trace?: string
    tool_calls?: Array<{ name?: string; [k: string]: unknown }>
    error?: string | null
    [k: string]: unknown
  }
  score?: { reward?: number | null; feedback?: string; [k: string]: unknown }
}

/** SSE frames from GET /api/runs/{id}/stream. */
export type StreamEvent =
  | { type: 'snapshot'; data: RunDetail }
  | { type: 'event'; data: Record<string, unknown> }
  | { type: 'done'; data: { run_id: string } }
  | { type: 'idle'; data: { run_id: string } }

/** Activity on the run timeline (from summary.activities). */
export interface Activity {
  id: string
  /** `grow` = a provisional candidate's extra val trials (tag `<cid>__grow<N>`). */
  type: 'seed' | 'optimize' | 'evaluate' | 'grow' | 'gate' | 'final_eval' | 'finalize'
  lane: 'phase' | 'iteration' | 'optimizer' | 'evaluator' | 'milestone' | 'gate' | 'finalize' | 'chart'
  iteration: number | null
  candidate: string | null
  start: number
  end: number
  error: boolean
  split?: string
  growth_round?: number
  reward?: number | null
}

/** Prompt map metadata for a capability file (from graph.nodes[].prompt_map). */
export interface PromptMapFile {
  lines: number
  bytes: number
  headings: Array<[number, number, string]>  // [line, level, text]
  add: number[]  // line numbers added vs parent
  rem: number[]  // line numbers where content was removed
  touched: Array<[string, number]>  // [heading text, line number]
}

export type PromptMap = Record<string, PromptMapFile>

/** Optimizer diagnosis cluster (from graph.nodes[].diagnosis.clusters). */
export interface Cluster {
  id: string
  name: string
  detail?: string
  tasks: string[]
  scope?: string
  latent?: boolean
  tag?: string
  /** Compact schema (#625): the edit shipped for this cluster, inline, as a string. */
  edit?: string
  evidence?: string
}

/** Optimizer edit (from graph.nodes[].diagnosis.edits). */
export interface Edit {
  id: string
  title: string
  files?: string[]
  lever?: string
  clusters: string[]
  blast_radius?: string
  verified?: string
}

/** Skipped edit (from graph.nodes[].diagnosis.skipped). */
export interface SkippedEdit {
  title: string
  reason: string
}

/** Optimizer diagnosis (from graph.nodes[].diagnosis) — the raw DIAGNOSIS.json.
 *  Two shapes occur in real runs (#625): the documented one with a top-level `edits[]`,
 *  and the compact one optimizers actually write — `clusters[].edit` as a string, no
 *  `edits`, `skipped` as a `{task: reason}` map. Read edits/skipped via lib/diagnosis.ts. */
export interface Diagnosis {
  candidate?: string
  headline: string
  clusters: Cluster[]
  edits?: Edit[]
  skipped?: SkippedEdit[] | Record<string, string>
  techniques?: string[]
  note?: string
  /** Validation warnings from the harness (advisory only). */
  warnings?: string[]
}

/** Per-task outcome vs the parent (from graph.nodes[].outcomes — dashboard.py's
 *  `_compute_outcomes`): a `{task_id: status}` map. */
export type OutcomeStatus = 'fixed' | 'broke' | 'still_failing' | 'still_passing'
export type Outcomes = Record<string, OutcomeStatus>

