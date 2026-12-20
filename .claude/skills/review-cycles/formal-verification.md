# Property-based and formal checks for a cap-evolve review

A test checks the inputs someone thought of. A property check searches for an input
nobody thought of, and a proof covers all of them. Use these when the change has
pure logic, an invariant, a state machine, or concurrency. Time-box each tier, and
report what you checked and what you did not.

Formal verification proves a model, not the code. "Proved" means the property holds
for the model you wrote; say how the model maps to the code, and what it leaves out
(I/O, floats, threads). Anthropic's
[formal-verification research](https://www.anthropic.com/research/formal-verification)
makes the same point: "formally verified" does not mean "bug-free", and the cheapest
specs come from properties you already test (round trips, no crash, invariants).

Install every tool into your own venv in `.review-evidence/`, never into `core`
(zero runtime deps).

**F1 is not optional for a changed pure function.** A hand-picked counterexample is
good proof for a finding; a property run is what shows how far the problem goes
(which sizes, which inputs) and that a fix closes all of it. Run F1 even when you
already found the bug by hand.

## Pick the tier

| Tier | Tool | Use when | Time box |
|---|---|---|---|
| F1 | [Hypothesis](https://hypothesis.readthedocs.io) | Always, when a changed function is pure or nearly pure | 10 min |
| F2 | [CrossHair](https://crosshair.readthedocs.io) | A pure function with type hints; a refactor that must keep behavior | 10 min |
| F3 | [Z3](https://github.com/Z3Prover/z3) (`z3-solver`) | A claim about arithmetic or logic: a budget never goes negative, a gate rule cannot accept a regression, two ranges never overlap | 20 min |
| F4 | [Lean 4](https://lean-lang.org) | A small, stable, high-value invariant in the loop: splits, gate, seal, selection. Prove it on an abstract model | 30 min |
| F5 | [TLA+](https://lamport.azurewebsites.net/tla/tla.html) (TLC) | Concurrency or a protocol: parallel trials, locks, resume after a crash, two reviewers in one round | 30 min |

Skip a tier that does not fit, and say why in one line. Dafny, Verus, Kani and
Nagini do not fit this repo (Rust only, a full port, or not maintained).

## Invariants worth checking in this repo

Start from these when the change touches the file. Each one is a sentence you can
turn into a property.

| Area | Invariant |
|---|---|
| `core/cap_evolve/splits.py` | `make_splits` is deterministic for a seed; train, val and test are disjoint; their union is the de-duplicated input; the sizes follow `ratios`/`counts` |
| `core/cap_evolve/gate.py` | `decide` never accepts a candidate whose paired delta is not above the bar; accept is monotone in the delta; the SE floor is applied before the verdict |
| `core/cap_evolve/stats.py` | `stderr` ≥ 0; `combined_stderr` of one task equals that task's stderr; `pass_k` is `None` when k < 1 or k > n, else in [0, 1] and not increasing in k; `bootstrap_ci` low ≤ mean ≤ high for a fixed seed |
| seal / `integrity.py` | the test split is read only by finalize; a reopened run cannot read it again |
| budgets / `screen_accounting.py`, `optimizer_cost.py` | spend is never negative and never above the budget the run was given |
| `scripts/offload-review.sh` | a reviewer never posts twice for one round and head; the round count never passes the budget |

## F1 — Hypothesis

```bash
pip install -q hypothesis
hypothesis write cap_evolve.stats.combined_stderr > .review-evidence/test_props.py  # a draft to edit
python -m pytest .review-evidence/test_props.py -q --hypothesis-show-statistics
```

```python
from hypothesis import given, settings, strategies as st
from cap_evolve.splits import make_splits

ids = st.lists(st.text(min_size=1, max_size=8), min_size=3, max_size=60, unique=True)

@settings(max_examples=2000, deadline=None)
@given(ids, st.integers(0, 10**6))
def test_splits_partition(pool, seed):
    s = make_splits(pool, seed=seed)          # check the real signature first
    parts = [set(s.train), set(s.val), set(s.test)]
    assert sum(map(len, parts)) == len(pool)  # disjoint
    assert set().union(*parts) == set(pool)   # complete
```

Run the same property on base and on head. A property that fails only on head is a
finding with a minimal counterexample: Hypothesis prints it.

## F2 — CrossHair

```bash
pip install -q crosshair-tool
crosshair check --analysis_kind=asserts,PEP316 --per_condition_timeout=20 cap_evolve.stats
# Does a refactor change behavior? Compare the old and the new function:
crosshair diffbehavior cap_evolve.stats.combined_stderr base_copy.combined_stderr
```

`crosshair check` only checks `assert`s and contracts the code already has; with none, it prints nothing. `diffbehavior` needs none, and is the strongest cheap check for a refactor: it searches for an input
where the two versions disagree. Copy the base version into `.review-evidence/`
under another module name. CrossHair runs the code, so use it only on code without
side effects.

## F3 — Z3

Model the rule, not the code: write the decision as constraints and ask Z3 for an
input that breaks the claim. `unsat` means no such input exists in the model.

```python
from z3 import Real, Solver, And, sat
delta, se, k = Real("delta"), Real("se"), Real("k")
accept = delta > k * se                  # copy the rule from gate.py exactly
s = Solver()
s.add(se >= 0, k > 0, accept, delta <= 0)  # can it accept a non-improvement?
print("counterexample" if s.check() == sat else "holds", s.model() if s.check() == sat else "")
```

## F4 — Lean 4

Use Lean for a short proof about an abstract model of core logic, for example "a
deterministic partition of a list is disjoint and complete", or "the gate is
monotone in the delta".

```bash
export PATH=$HOME/.elan/bin:$PATH; lean --version   # already installed? then skip the next line
curl -sSf https://raw.githubusercontent.com/leanprover/elan/master/elan-init.sh | sh -s -- -y --default-toolchain stable
mkdir -p .review-evidence/lean && cd .review-evidence/lean && lake new proof && cd proof
# write Proof/Basic.lean, then:
lake build
```

Check `lean --version` first: the user may already have a toolchain. Behind a proxy
with its own CA, elan's own download fails (`SSL certificate problem`); fetch the
release with `curl`, which uses `CURL_CA_BUNDLE`, and link it:

```bash
v=$(curl -s https://api.github.com/repos/leanprover/lean4/releases/latest | python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"][1:])')
curl -sSLo lean.zip "https://github.com/leanprover/lean4/releases/download/v$v/lean-$v-darwin_aarch64.zip"  # or linux / linux_aarch64
unzip -q lean.zip -d ~/.elan/manual && elan toolchain link "lean-$v" ~/.elan/manual/lean-$v-* && elan default "lean-$v"
```

```lean
-- Abstract gate on Int: accept iff delta > k * se. Claim: accept is monotone in delta.
def accept (k se delta : Int) : Bool := decide (delta > k * se)

theorem accept_mono (k se d₁ d₂ : Int) (h : d₁ ≤ d₂) (ha : accept k se d₁ = true) :
    accept k se d₂ = true := by
  simp only [accept, decide_eq_true_eq] at *
  exact Int.lt_of_lt_of_le ha h
```

For a one-file proof, `lean Proof.lean` is enough; use `lake` only when you need
Mathlib or several files.

- Model with `Int`, `Nat`, `Rat`, or `List`, not `Float`: Lean proves little about
  IEEE floats. Say that the float rounding is outside the model.
- Without Mathlib, `omega` (linear arithmetic only — not `k * se` with two
  variables), `simp`, `decide`, and `induction` cover most small proofs. Add Mathlib only when you need it (the download is large).
- If the [lean-lsp-mcp](https://github.com/oOo0oOo/lean-lsp-mcp) server is in your
  tools, use it to read goals and errors.
- Show the theorem statement in the review, and state "proved by `lake build`, no
  `sorry`" only when `grep -rn sorry` finds none.

## F5 — TLA+

For concurrency, write a small spec of the protocol (processes, shared state, the
steps), and let TLC search every interleaving for a bad state.

```bash
curl -sSLo .review-evidence/tla2tools.jar https://github.com/tlaplus/tlaplus/releases/latest/download/tla2tools.jar
java -cp .review-evidence/tla2tools.jar tlc2.TLC -deadlock .review-evidence/Spec.tla
```

Keep the model small (2 processes, 2–3 steps). Report the invariant, the state count
TLC explored, and any trace it found. A trace is a finding: turn it into the steps a
person can follow.

## Report it

Most readers do not read Lean. For each check, write first **one plain sentence**
that says what was checked and what the result means for the code, then the
technical line. For example: "We proved that a bigger improvement can never turn
an accept into a reject (Lean, on whole numbers)."

In "Formal checks", one line per check:

```
- F1 Hypothesis, 2000 examples: make_splits is a disjoint, complete partition — holds on base and head
- F3 Z3: gate.decide can accept delta <= 0 when se_floor = 0 — counterexample delta=0, se=0 (finding 2)
- F4 Lean 4: accept is monotone in delta (Int model; float rounding not modeled) — proved, no sorry
- F5 not run: the change has no concurrency
```

Put the property code and the tool output under the `<details>` of the finding it
supports, or under "What I ran".
