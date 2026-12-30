# FEAT-010 • Single-lineup optimization with HiGHS

Design for [FEAT-010](../../tickets.md#feat-010---single-lineup-model-on-highs), covering
[the optimizer engine](../../spec.md#optimizer-engine), F2, F2a, F5, F24, R13 and R15.
The first acceptance target is **155.97 projected points** on the synthetic Week 8 slate.
FEAT-007 and FEAT-008 are on main in commits `8e55642` and `8f11f28`.

## Call and result

Expose a single-lineup function from `leverage.model` with these inputs.

| Input | Contract |
| --- | --- |
| `slate` | Immutable DK Classic slate. Use its salaries, teams, opponents, game IDs and roster format. |
| `projections` | Active source's imported projections, one per bare DK ID. Reject duplicate IDs. |
| `config` | Existing `BuildConfig`. Call `resolve()` before inspecting overrides. |
| `seed` | Explicit nonnegative integer for this lineup. |
| `max_players_per_team` | Optional positive integer, default `None`. Count offensive players, including QB. |
| `solver` | Injectable implementation of `Solver`. Use HiGHS for the normal entry point. |

The spec gives no numeric team cap and the existing config has no field for it. Pass the
same optional keyword to the model and validator. Omitting it reproduces the FEAT-007
constraint set. Keep the existing saved config format.

Return a domain `Lineup` on success. Distinguish malformed input (a value error with the
offending ID), proven infeasibility, a solver stop without proof, and an invalid candidate
(retain the candidate and violations for diagnosis). Use typed failures so FEAT-014 can
map them to build outcomes. Only set `proven_optimal=True` after an optimal solver status.
An empty pool or a lock with no eligible variable is infeasible. Never drop a lock.

## Resolve inputs once

1. Check every approved override ID against the slate before filtering. A proposal cannot
   affect a solve, even if its ID is stale. Index approved edits by DK ID.
2. Use the injury override when it is present. An empty string clears OUT. Normalize case
   and whitespace for the OUT comparison. Exclude effective OUTs and explicit bans. A
   lock alone cannot clear OUT. Other injury labels do not trigger this ban.
3. Include a player with an imported projection or an explicit projection override.
   Zero is a valid value. A lock or ownership edit alone supplies no projection.
4. Derive effective values in a separate record per eligible player. Keep the immutable
   inputs available for validation. Use the same effective values for scoring and totals.

For imported projection `p`, ceiling `c` and replacement `q`, use the following cases.

| Case | Projection | Ceiling | Example |
| --- | --- | --- | --- |
| No change | p | c | 10 and 18 stay 10 and 18 |
| q < p | q | c × (q / p) | 10 → 5 halves 18 to 9. A cut to zero yields zero. |
| q > p | q | c + (q − p) | 0.5 → 14 moves 8 to 21.5. This works from p = 0 too. |
| No import | q | q | 14 supplies both values |

With an ownership column, take the approved ownership override first, including zero,
then the selected small- or large-field percentage. A player added by projection override
alone defaults to 0% ownership. For an imported player missing the requested column,
raise an input error naming the ID and column unless an override supplies it. This proposed
policy avoids silently rewarding missing ownership. Without a column, use zero penalty
and return `ownership=None`.

## Formulation

Create one binary variable per eligible DK ID, in sorted ID order. Use a local
`random.Random(seed)` and one Gaussian draw per player with mean zero and standard
deviation `config.noise`, or zero when noise is disabled. Stable order makes results
independent of import order. Maximize the sum of selected coefficients.

```text
blend_i = (1 - ceiling_weight) * proj_i + ceiling_weight * ceiling_i
coefficient_i = blend_i * (1 + epsilon_i) - ownership_penalty * ownership_i
```

Ownership is in percentage points. At λ = 0.1, 20% costs 2 points. Noise applies only
to the blend. Recompute salary, projection, ceiling and total ownership from selected
records. Neither the penalty nor noise enters reported point totals.

Let N be the number of roster slots (9). Each count below sums selected variables.

| Constraint | Linear row or bound |
| --- | --- |
| Roster | Total = N. Each locked player's lower bound is 1. |
| Salary | Sum of DK salaries × selection ≤ format cap ($50,000). |
| Positions | For each position, count ≥ slots requiring only that position and ≤ slots accepting it. |
| Two games | For every game, count ≤ N − 1. Include DST. |
| DST conflict | For each defense d, opposing offensive count + N × x_d ≤ N. |
| Team cap | For each team with a configured limit, offensive count ≤ limit. Exclude DST. |

Classic has single-position players, one QB, one DST and seven RB/WR/TE slots. The
minimum counts of 2 RB, 3 WR and 1 TE leave exactly one FLEX. Reject unsupported
multi-position inputs before building these rows. Keep required-position rows even
when their player set is empty. A positive minimum on an empty row is infeasible.
The game rows rule out every one-game lineup without auxiliary variables. The DST row
becomes inactive when that defense is unselected and permits its own offense.

## Solver and validation boundaries

- `model/` constructs a sparse binary maximization problem with objective coefficients,
  variable bounds and linear rows with lower and upper bounds. Keep the index-to-ID
  mapping here. The model owns football semantics and seed handling.
- `solvers/` defines the typed problem, result and `Solver.solve(problem)` protocol.
  The HiGHS adapter alone imports `highspy`. Move the dependency from the bench group
  into runtime dependencies and refresh `uv.lock`. Use one thread and zero relative
  and absolute MIP gaps. Check API errors and model status before reading values.
  Return selected indices using the 0.5 binary threshold only for an optimal solution.
  Preserve the solver's reason for any other stop. A time limit cannot prove infeasibility.
- Map selected IDs to mandatory slots first, in stable order, then put the remaining
  eligible player in FLEX. Emit slots in roster order. FEAT-011 owns kickoff preference.
- Check selected IDs against eligibility and locks. Call `validate_lineup` on every
  candidate before returning it. Extend its existing two-argument API with the optional
  keyword above. Independently count known non-DST players by slate team and report
  a `max_players_per_team` violation per excess with team, actual count and limit.
  Keep collecting other violations. The validator imports no model or solver code.

FEAT-013 owns rule compilation, including salary floors and minimum projection.
This entry point solves core constraints and overrides only. Document that boundary
on the function so callers can distinguish a core solve from a full configured build.

## Implementation and review checks

1. Start with a failing synthetic agreement test. Use the import setup in
   `tests/test_reference.py` and call `reference.best_lineup` with an independently
   prepared mapping excluding OUT players. Set w, λ and noise to zero and omit the
   team cap. Compare scores with `pytest.approx` because tied optima may use different
   players. On main at `487c853`, all 562 synthetic projections and the 520 eligible
   projections each yielded 155.97. Keep the live reference as the oracle.
2. Test R13 with approved and proposed edits, unknown IDs, explicit zeros, each ceiling
   case above, a missing import, an OUT reversal, a ban, a forced lock and incompatible
   locks. Demonstrate that a projection edit changes the winner.
3. In `test_r15_objective_blends_projection_and_ceiling`, fix eight slots and offer
   equal-salary alternatives with (projection, ceiling) of (12, 13) and (11, 20).
   At w = 0 the first wins. At w = 0.25 the second wins 13.25 to 12.25.
   Separately vary the ownership column, penalty and override. Check seeded replay
   after reversing input order, and independently sum noise-free totals.
4. Force a one-game roster, an opposing offense/DST pair and an over-cap team in
   separate small pools. Verify each fails for its intended reason. Show that a QB
   counts toward the team cap and its own DST can still fit. Test the validator
   directly on an over-limit lineup. Validate every successful solve.
5. Exercise solver failure handling and a deliberately invalid candidate through the
   protocol. Run `make check`. Locally time the complete single-lineup call on the
   loaded synthetic slate, excluding import and reference computation. Record the
   duration against the two-second target outside CI.
6. Give the fresh reviewer the ticket, diff, check output and timing. Fill in the
   ticket outcome with measured results and follow the repository's working-document
   cleanup convention at merge.
