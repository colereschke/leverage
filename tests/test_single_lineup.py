"""FEAT-010: the core lineup optimizer agrees with the independent reference."""

from collections.abc import Sequence
from dataclasses import dataclass

import pytest
from reference import best_lineup
from test_reference import NOW, SALARIES, SYNTHETIC

from leverage import model
from leverage.domain import (
    DK_CLASSIC,
    BuildConfig,
    FieldSize,
    Game,
    Lineup,
    Player,
    PlayerOverride,
    Position,
    Projection,
    Slate,
    Source,
)
from leverage.io.dk_salaries import read_dk_salaries
from leverage.io.projections import ETR_COLUMNS, import_projections
from leverage.solvers import BinaryProblem, Optimal, Solver, SolveResult, Stopped
from leverage.validate import validate_lineup


def test_feat_010_matches_live_reference_on_synthetic_slate() -> None:
    slate = read_dk_salaries(SALARIES, slate_id="2026-w08-main", week=8)
    projections = import_projections(SYNTHETIC, slate, ETR_COLUMNS, imported_at=NOW).projections
    eligible = {
        p.player_id: p.proj
        for p in projections
        if slate.players[p.player_id].injury_status.strip().upper() != "OUT"
    }
    expected, _ = best_lineup(slate, eligible)
    config = BuildConfig.from_preset("cash", name="Synthetic", rule_document_id="cash")

    lineup = solve_checked(slate, projections, config)

    assert expected == pytest.approx(155.97)
    assert lineup.proj == pytest.approx(expected)
    assert lineup.proven_optimal is True
    assert validate_lineup(lineup, slate) == []


OWNER = Source(kind="owner")
AGENT = Source(kind="agent")
CONFIG = BuildConfig(name="Test", rule_document_id="cash")
TE, ALTERNATE = "08", "10"
ROSTER: tuple[tuple[str, Position], ...] = (
    ("A", "QB"),
    ("A", "RB"),
    ("C", "RB"),
    ("C", "RB"),
    ("A", "WR"),
    ("A", "WR"),
    ("C", "WR"),
    ("D", "TE"),
    ("A", "DST"),
    ("D", "TE"),
)


@dataclass(frozen=True)
class Pool:
    slate: Slate
    projections: tuple[Projection, ...]


def small_pool(
    *,
    alternate: bool = False,
    teams: dict[str, str] | None = None,
    positions: dict[str, Position] | None = None,
    salaries: dict[str, int] | None = None,
    injuries: dict[str, str] | None = None,
) -> Pool:
    games = (
        Game(id="A@B", away_team="A", home_team="B", kickoff=NOW),
        Game(id="C@D", away_team="C", home_team="D", kickoff=NOW),
    )
    opponents = {"A": "B", "B": "A", "C": "D", "D": "C"}
    players = {}
    projections = []
    for index, (team, position) in enumerate(ROSTER if alternate else ROSTER[:-1], start=1):
        player_id = f"{index:02}"
        team = (teams or {}).get(player_id, team)
        players[player_id] = Player(
            dk_id=player_id,
            name=player_id,
            positions=frozenset({(positions or {}).get(player_id, position)}),
            team=team,
            opponent=opponents[team],
            game_id="A@B" if team in {"A", "B"} else "C@D",
            salary=(salaries or {}).get(player_id, 5000),
            injury_status=(injuries or {}).get(player_id, ""),
        )
        projection, ceiling = {TE: (12, 13), ALTERNATE: (11, 20)}.get(player_id, (10, 10))
        small, large = {TE: (20, 1), ALTERNATE: (1, 20)}.get(player_id, (2, 3))
        projections.append(
            Projection(
                player_id=player_id,
                source="synthetic",
                proj=projection,
                floor=0,
                ceiling=ceiling,
                imported_at=NOW,
                ownership_by_field_size=(("small", small), ("large", large)),
            )
        )
    return Pool(
        Slate(id="test", site="DK", roster_format=DK_CLASSIC, week=1, games=games, players=players),
        tuple(projections),
    )


FIXED = tuple(
    PlayerOverride(player_id=f"{i:02}", lock=True, source=OWNER) for i in (1, 2, 3, 4, 5, 6, 7, 9)
)


def solve_checked(
    slate: Slate,
    projections: Sequence[Projection],
    config: BuildConfig = CONFIG,
    *,
    seed: int = 0,
    max_players_per_team: int | None = None,
    solver: Solver | None = None,
) -> Lineup:
    lineup = model.solve_lineup(
        slate,
        projections,
        config,
        seed=seed,
        max_players_per_team=max_players_per_team,
        solver=solver,
    )
    assert validate_lineup(lineup, slate, max_players_per_team=max_players_per_team) == []
    return lineup


def te_id(lineup: Lineup) -> str:
    return next(slot.player_id for slot in lineup.slots if slot.slot == "TE")


def test_r15_objective_blends_projection_and_ceiling() -> None:
    pool = small_pool(alternate=True)
    cash = BuildConfig(name="Cash", rule_document_id="cash", overrides=FIXED)
    gpp = BuildConfig(name="GPP", rule_document_id="gpp", overrides=FIXED, ceiling_weight=0.25)

    projected = solve_checked(pool.slate, pool.projections, cash)
    blended = solve_checked(pool.slate, pool.projections, gpp)

    assert (te_id(projected), projected.proj, projected.ceiling) == (TE, 92, 93)
    assert (te_id(blended), blended.proj, blended.ceiling) == (ALTERNATE, 91, 100)
    assert projected.ownership is None


@pytest.mark.parametrize(
    ("column", "penalty", "override", "winner", "ownership"),
    [
        ("small", 0, None, TE, 36),
        ("small", 0.1, None, ALTERNATE, 17),
        ("large", 0.1, None, TE, 25),
        ("small", 0.1, 0, TE, 16),
    ],
)
def test_r15_ownership_column_penalty_and_zero_override(
    column: FieldSize, penalty: float, override: float | None, winner: str, ownership: int
) -> None:
    pool = small_pool(alternate=True)
    edits = (
        ()
        if override is None
        else (PlayerOverride(player_id=TE, ownership=override, source=OWNER),)
    )
    config = BuildConfig(
        name="Ownership",
        rule_document_id="cash",
        ownership_column=column,
        ownership_penalty=penalty,
        overrides=FIXED + edits,
    )

    lineup = solve_checked(pool.slate, pool.projections, config)

    assert te_id(lineup) == winner
    assert lineup.ownership == ownership
    assert lineup.proj == (92 if winner == TE else 91)


def test_r15_missing_requested_ownership_names_id_and_column_unless_overridden() -> None:
    pool = small_pool()
    projections = tuple(
        p.model_copy(update={"ownership_by_field_size": (("large", 1.0),)})
        if p.player_id == TE
        else p
        for p in pool.projections
    )
    config = BuildConfig(name="Small", rule_document_id="cash", ownership_column="small")
    with pytest.raises(ValueError, match=r"08.*small"):
        model.solve_lineup(pool.slate, projections, config, seed=0)

    edited = BuildConfig(
        name="Small",
        rule_document_id="cash",
        ownership_column="small",
        overrides=(PlayerOverride(player_id=TE, ownership=0, source=OWNER),),
    )
    assert solve_checked(pool.slate, projections, edited).ownership == 16


def test_r15_seeded_noise_is_order_independent_and_reported_totals_are_clean() -> None:
    pool = small_pool(alternate=True)
    config = BuildConfig(
        name="Noise",
        rule_document_id="cash",
        overrides=FIXED,
        ceiling_weight=0.25,
        ownership_column="small",
        ownership_penalty=0.1,
        noise=0.5,
    )
    by_id = {p.player_id: p for p in pool.projections}
    # Seed 29 selects the other TE if the ownership penalty is multiplied by noise.
    for seed, expected in [(0, ALTERNATE), (5, TE), (29, TE)]:
        lineup = solve_checked(pool.slate, pool.projections, config, seed=seed)
        reversed_input = solve_checked(pool.slate, pool.projections[::-1], config, seed=seed)
        assert lineup == reversed_input
        ids = [slot.player_id for slot in lineup.slots]
        assert lineup.proj == sum(by_id[dk_id].proj for dk_id in ids)
        assert lineup.ceiling == sum(by_id[dk_id].ceiling for dk_id in ids)
        assert lineup.ownership == sum(
            dict(by_id[dk_id].ownership_by_field_size)["small"] for dk_id in ids
        )
        assert lineup.salary == sum(pool.slate.players[dk_id].salary for dk_id in ids)
        assert te_id(lineup) == expected


@pytest.mark.parametrize(
    ("before", "ceiling", "replacement", "expected"),
    [
        (10, 18, 10, (90, 98)),
        (10, 18, 5, (85, 89)),
        (10, 18, 0, (80, 80)),
        (0.5, 8, 14, (94, 101.5)),
        (0, 8, 14, (94, 102)),
    ],
)
def test_r13_projection_override_moves_ceiling(
    before: float, ceiling: float, replacement: float, expected: tuple[float, float]
) -> None:
    pool = small_pool()
    projections = tuple(
        p.model_copy(update={"proj": before, "ceiling": ceiling}) if p.player_id == TE else p
        for p in pool.projections
    )
    config = BuildConfig(
        name="Edited",
        rule_document_id="cash",
        ceiling_weight=1,
        overrides=(PlayerOverride(player_id=TE, proj=replacement, source=OWNER),),
    )

    lineup = solve_checked(pool.slate, projections, config)

    assert (lineup.proj, lineup.ceiling) == expected


@pytest.mark.parametrize(
    ("weight", "dk_id", "replacement", "winner"),
    [
        (0, ALTERNATE, 14, ALTERNATE),
        (1, ALTERNATE, 0, TE),
        (1, TE, 21, TE),
    ],
)
def test_r13_projection_edit_changes_winner(
    weight: float, dk_id: str, replacement: float, winner: str
) -> None:
    pool = small_pool(alternate=True)
    baseline = BuildConfig(
        name="Baseline",
        rule_document_id="cash",
        ceiling_weight=weight,
        overrides=FIXED,
    )
    edited = BuildConfig(
        name="Edited",
        rule_document_id="cash",
        ceiling_weight=weight,
        overrides=(*FIXED, PlayerOverride(player_id=dk_id, proj=replacement, source=OWNER)),
    )

    assert te_id(solve_checked(pool.slate, pool.projections, baseline)) != winner
    assert te_id(solve_checked(pool.slate, pool.projections, edited)) == winner


@pytest.mark.parametrize(("points", "override", "ownership"), [(14, None, 16), (0, 7, 23)])
def test_r13_projection_override_adds_missing_import(
    points: float, override: float | None, ownership: int
) -> None:
    pool = small_pool()
    projections = tuple(p for p in pool.projections if p.player_id != TE)
    config = BuildConfig(
        name="Restored",
        rule_document_id="cash",
        ownership_column="small",
        overrides=(PlayerOverride(player_id=TE, proj=points, ownership=override, source=OWNER),),
    )

    lineup = solve_checked(pool.slate, projections, config)

    assert te_id(lineup) == TE
    assert (lineup.proj, lineup.ceiling, lineup.ownership) == (80 + points, 80 + points, ownership)


@pytest.mark.parametrize(
    ("injury", "edits", "winner"),
    [
        (" oUt ", (), ALTERNATE),
        ("Q", (), TE),
        ("OUT", (PlayerOverride(player_id=TE, injury_status="", source=OWNER),), TE),
        ("OUT", (PlayerOverride(player_id=TE, injury_status="", source=AGENT),), ALTERNATE),
        ("", (PlayerOverride(player_id=TE, injury_status=" OUT ", source=OWNER),), ALTERNATE),
        ("", (PlayerOverride(player_id=TE, ban=True, source=OWNER),), ALTERNATE),
        ("", (PlayerOverride(player_id=ALTERNATE, lock=True, source=OWNER),), ALTERNATE),
        ("", (PlayerOverride(player_id=ALTERNATE, proj=100, lock=True, source=AGENT),), TE),
        ("", (PlayerOverride(player_id="999", lock=True, source=AGENT),), TE),
    ],
)
def test_r13_approved_injury_ban_and_lock_edits(
    injury: str, edits: tuple[PlayerOverride, ...], winner: str
) -> None:
    pool = small_pool(alternate=True, injuries={TE: injury})
    config = BuildConfig(name="Edits", rule_document_id="cash", overrides=FIXED + edits)

    assert te_id(solve_checked(pool.slate, pool.projections, config)) == winner


@pytest.mark.parametrize(
    ("injury", "missing", "ownership"),
    [
        ("OUT", False, None),
        ("", True, None),
        ("", True, 50),
    ],
)
def test_r13_lock_without_eligible_variable_is_infeasible(
    injury: str, missing: bool, ownership: float | None
) -> None:
    pool = small_pool(alternate=True, injuries={TE: injury})
    projections = tuple(p for p in pool.projections if not missing or p.player_id != TE)
    config = BuildConfig(
        name="Lock",
        rule_document_id="cash",
        ownership_column="small",
        overrides=(PlayerOverride(player_id=TE, lock=True, ownership=ownership, source=OWNER),),
    )

    with pytest.raises(model.LineupInfeasibleError, match=TE):
        model.solve_lineup(pool.slate, projections, config, seed=0)


def test_r13_incompatible_locks_are_infeasible() -> None:
    pool = small_pool(alternate=True)
    config = BuildConfig(
        name="Locks",
        rule_document_id="cash",
        overrides=(
            *FIXED,
            *(PlayerOverride(player_id=i, lock=True, source=OWNER) for i in (TE, ALTERNATE)),
        ),
    )

    with pytest.raises(model.LineupInfeasibleError):
        model.solve_lineup(pool.slate, pool.projections, config, seed=0)


def test_r13_rejects_unknown_approved_override_even_with_empty_pool() -> None:
    pool = small_pool()
    config = BuildConfig(
        name="Stale",
        rule_document_id="cash",
        overrides=(PlayerOverride(player_id="999", ban=True, source=OWNER),),
    )
    with pytest.raises(ValueError, match="999"):
        model.solve_lineup(pool.slate, (), config, seed=0)


def test_duplicate_projection_is_rejected_by_dk_id() -> None:
    pool = small_pool()
    with pytest.raises(ValueError, match="01"):
        model.solve_lineup(pool.slate, (*pool.projections, pool.projections[0]), CONFIG, seed=0)


def test_unknown_projection_is_rejected_by_dk_id() -> None:
    pool = small_pool()
    unknown = pool.projections[0].model_copy(update={"player_id": "999"})

    with pytest.raises(ValueError, match="999"):
        model.solve_lineup(pool.slate, (*pool.projections, unknown), CONFIG, seed=0)


def test_multi_position_player_is_rejected_by_dk_id() -> None:
    pool = small_pool()
    multi = pool.slate.players["01"].model_copy(update={"positions": frozenset({"QB", "RB"})})
    slate = pool.slate.model_copy(update={"players": dict(pool.slate.players) | {"01": multi}})

    with pytest.raises(ValueError, match="01"):
        model.solve_lineup(slate, pool.projections, CONFIG, seed=0)


def test_empty_pool_is_infeasible() -> None:
    with pytest.raises(model.LineupInfeasibleError, match="eligible"):
        model.solve_lineup(small_pool().slate, (), CONFIG, seed=0)


@pytest.mark.parametrize(
    ("teams", "positions", "salary", "limit"),
    [
        pytest.param({f"{i:02}": "A" for i in range(1, 10)}, {}, {}, None, id="one-game"),
        pytest.param({"09": "B"}, {}, {}, None, id="offense-facing-dst"),
        pytest.param({}, {}, {"01": 10100}, None, id="salary-over-cap"),
        pytest.param({}, {"01": "WR"}, {}, None, id="missing-qb"),
        pytest.param({}, {}, {}, 3, id="offense-over-team-cap-including-qb"),
    ],
)
def test_core_constraint_makes_forced_pool_infeasible(
    teams: dict[str, str], positions: dict[str, Position], salary: dict[str, int], limit: int | None
) -> None:
    pool = small_pool(teams=teams, positions=positions, salaries=salary)

    with pytest.raises(model.LineupInfeasibleError):
        model.solve_lineup(pool.slate, pool.projections, CONFIG, seed=0, max_players_per_team=limit)


def test_unselected_dst_does_not_ban_its_opposing_offense() -> None:
    pool = small_pool(alternate=True, teams={ALTERNATE: "B"}, positions={ALTERNATE: "DST"})
    # The alternate DST projects for 11 points against team A, whose DST projects for 10.
    lineup = solve_checked(pool.slate, pool.projections)

    assert next(slot.player_id for slot in lineup.slots if slot.slot == "DST") == "09"
    assert {"01", "02", "05", "06"} <= {slot.player_id for slot in lineup.slots}


@pytest.mark.parametrize("flex", ["RB", "WR", "TE"])
def test_core_constraints_allow_own_dst_and_a_second_game_in_any_flex(
    flex: Position,
) -> None:
    pool = small_pool(positions={"04": flex}, salaries={"01": 10000})

    lineup = solve_checked(pool.slate, pool.projections, max_players_per_team=4)

    assert [slot.slot for slot in lineup.slots] == [slot.name for slot in DK_CLASSIC.slots]
    assert flex in pool.slate.players[lineup.slots[-2].player_id].positions
    assert lineup.salary == 50000


@dataclass(frozen=True)
class FixedSolver:
    result: SolveResult

    def solve(self, problem: BinaryProblem) -> SolveResult:
        return self.result


def test_unproven_solver_stop_is_propagated_with_reason() -> None:
    pool = small_pool()
    with pytest.raises(model.LineupSolverStoppedError, match="time limit"):
        model.solve_lineup(
            pool.slate, pool.projections, CONFIG, seed=0, solver=FixedSolver(Stopped("time limit"))
        )


def test_invalid_candidate_keeps_lineup_and_independent_violations() -> None:
    pool = small_pool(salaries={"01": 10100})
    indices = tuple(range(9))
    with pytest.raises(model.InvalidLineupError) as error:
        model.solve_lineup(
            pool.slate, pool.projections, CONFIG, seed=0, solver=FixedSolver(Optimal(indices))
        )

    assert error.value.selected_indices == indices
    assert error.value.lineup is not None
    assert error.value.lineup.salary == 50100
    assert [v.check for v in error.value.violations] == ["salary_cap"]


def test_invalid_candidate_totals_describe_assigned_players_and_name_excess() -> None:
    pool = small_pool(alternate=True)
    config = BuildConfig(name="Small", rule_document_id="cash", ownership_column="small")
    indices = tuple(range(10))

    with pytest.raises(model.InvalidLineupError) as error:
        model.solve_lineup(
            pool.slate, pool.projections, config, seed=0, solver=FixedSolver(Optimal(indices))
        )

    assert error.value.selected_indices == indices
    lineup = error.value.lineup
    assert lineup is not None
    assigned_ids = {slot.player_id for slot in lineup.slots}
    assigned_projections = [p for p in pool.projections if p.player_id in assigned_ids]
    assert len(assigned_ids) == 9
    assert ALTERNATE not in assigned_ids
    assert lineup.salary == sum(pool.slate.players[dk_id].salary for dk_id in assigned_ids)
    assert lineup.proj == sum(p.proj for p in assigned_projections)
    assert lineup.ceiling == sum(p.ceiling for p in assigned_projections)
    assert lineup.ownership == sum(
        dict(p.ownership_by_field_size)["small"] for p in assigned_projections
    )
    assert error.value.violations == ()
    assert ALTERNATE in str(error.value)


def test_solver_cannot_omit_lock_even_if_candidate_passes_core_validation() -> None:
    pool = small_pool(alternate=True)
    config = BuildConfig(
        name="Lock",
        rule_document_id="cash",
        overrides=(PlayerOverride(player_id=ALTERNATE, lock=True, source=OWNER),),
    )
    with pytest.raises(model.InvalidLineupError, match=ALTERNATE) as error:
        model.solve_lineup(
            pool.slate,
            pool.projections,
            config,
            seed=0,
            solver=FixedSolver(Optimal(tuple(range(9)))),
        )

    assert error.value.lineup is not None
    assert te_id(error.value.lineup) == TE


@pytest.mark.parametrize("invalid", [-1, 8])
def test_solver_cannot_reuse_or_select_out_of_range_indices(invalid: int) -> None:
    pool = small_pool()
    indices = (*range(1, 9), invalid)
    with pytest.raises(model.InvalidLineupError) as error:
        model.solve_lineup(
            pool.slate, pool.projections, CONFIG, seed=0, solver=FixedSolver(Optimal(indices))
        )
    assert error.value.selected_indices == indices
