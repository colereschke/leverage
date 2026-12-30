"""Build and solve the core DraftKings Classic single-lineup model."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from math import fsum
from random import Random
from typing import get_args

from leverage.domain import (
    DK_CLASSIC,
    BuildConfig,
    FieldSize,
    Lineup,
    LineupSlot,
    Player,
    PlayerOverride,
    Position,
    Projection,
    RosterFormat,
    Slate,
)
from leverage.solvers import BinaryProblem, BinaryVariable, Infeasible, LinearRow, Solver, Stopped
from leverage.validate import Violation, validate_lineup


class LineupInfeasibleError(Exception):
    """The core constraints or input eligibility prove no lineup exists."""


class LineupSolverStoppedError(Exception):
    """The solver stopped without a proof of optimality or infeasibility."""


class InvalidLineupError(Exception):
    """The solver's reported selection failed the model or independent lineup checks."""

    def __init__(
        self,
        reason: str,
        selected_indices: tuple[int, ...],
        *,
        lineup: Lineup | None = None,
        violations: Sequence[Violation] = (),
    ) -> None:
        super().__init__(reason)
        self.selected_indices = selected_indices
        self.lineup = lineup
        self.violations = tuple(violations)


@dataclass(frozen=True, slots=True)
class _EligiblePlayer:
    player: Player
    position: Position
    proj: float
    ceiling: float
    ownership: float
    locked: bool


def solve_lineup(
    slate: Slate,
    projections: Sequence[Projection],
    config: BuildConfig,
    *,
    seed: int,
    max_players_per_team: int | None = None,
    solver: Solver | None = None,
) -> Lineup:
    """Optimize one lineup with core constraints and approved overrides.

    The rule document and cross-lineup rules are outside this core solve.
    """
    if type(seed) is not int or seed < 0:
        raise ValueError("seed must be a nonnegative integer")
    if max_players_per_team is not None and (
        type(max_players_per_team) is not int or max_players_per_team < 1
    ):
        raise ValueError("max_players_per_team must be a positive integer")
    roster = slate.roster_format
    if {slot.name: slot.eligible_positions for slot in roster.slots} != {
        slot.name: slot.eligible_positions for slot in DK_CLASSIC.slots
    }:
        raise ValueError(f"unsupported roster format: {roster.name}")

    config = config.resolve()
    pool = _eligible_players(slate, projections, config)
    problem = _build_problem(pool, roster, config, seed, max_players_per_team)
    if solver is None:
        from leverage.solvers.highs import HighsSolver

        solver = HighsSolver()
    result = solver.solve(problem)
    if isinstance(result, Infeasible):
        raise LineupInfeasibleError(result.reason)
    if isinstance(result, Stopped):
        raise LineupSolverStoppedError(result.reason)

    return _validated_lineup(result.selected, pool, slate, config, max_players_per_team)


def _eligible_players(
    slate: Slate, projections: Sequence[Projection], config: BuildConfig
) -> tuple[_EligiblePlayer, ...]:
    overrides = {edit.player_id: edit for edit in config.overrides}
    for dk_id in overrides:
        if dk_id not in slate.players:
            raise ValueError(f"approved override names unknown DK ID {dk_id}")

    imported: dict[str, Projection] = {}
    for entry in projections:
        dk_id = entry.player_id
        if dk_id in imported:
            raise ValueError(f"duplicate projection for DK ID {dk_id}")
        if dk_id not in slate.players:
            raise ValueError(f"projection names unknown DK ID {dk_id}")
        imported[dk_id] = entry

    eligible = []
    for dk_id, player in sorted(slate.players.items()):
        if len(player.positions) != 1:
            raise ValueError(f"multiple positions for DK ID {dk_id}")

        projection = imported.get(dk_id)
        edit = overrides.get(dk_id)
        replacement = edit.proj if edit else None
        injury = (
            edit.injury_status if edit and edit.injury_status is not None else player.injury_status
        )
        banned = injury.strip().upper() == "OUT" or (edit is not None and edit.ban)
        if banned or (projection is None and replacement is None):
            if edit and edit.lock:
                raise LineupInfeasibleError(f"locked DK ID {dk_id} is not eligible")
            continue

        if projection is None:
            assert replacement is not None
            proj = ceiling = replacement
        else:
            proj, ceiling = _effective_points(projection, replacement)
        eligible.append(
            _EligiblePlayer(
                player=player,
                position=next(iter(player.positions)),
                proj=proj,
                ceiling=ceiling,
                ownership=_effective_ownership(dk_id, projection, edit, config.ownership_column),
                locked=edit is not None and edit.lock,
            )
        )

    if not eligible:
        raise LineupInfeasibleError("no eligible players")
    return tuple(eligible)


def _effective_points(projection: Projection, replacement: float | None) -> tuple[float, float]:
    proj, ceiling = projection.proj, projection.ceiling
    if replacement is None:
        return proj, ceiling
    if replacement < proj:
        return replacement, ceiling * (replacement / proj)
    return replacement, ceiling + (replacement - proj)


def _effective_ownership(
    dk_id: str, projection: Projection | None, edit: PlayerOverride | None, column: FieldSize | None
) -> float:
    if column is None:
        return 0.0
    if edit and edit.ownership is not None:
        return edit.ownership
    if projection is None:
        return 0.0
    ownership = dict(projection.ownership_by_field_size).get(column)
    if ownership is None:
        raise ValueError(f"projection for DK ID {dk_id} is missing {column} field ownership")
    return ownership


def _build_problem(
    pool: tuple[_EligiblePlayer, ...],
    roster: RosterFormat,
    config: BuildConfig,
    seed: int,
    team_limit: int | None,
) -> BinaryProblem:
    rng = Random(seed)
    variables = []
    positions: dict[Position, list[int]] = defaultdict(list)
    games: dict[str, list[int]] = defaultdict(list)
    offense: dict[str, list[int]] = defaultdict(list)
    for index, record in enumerate(pool):
        blend = (1 - config.ceiling_weight) * record.proj + config.ceiling_weight * record.ceiling
        noise = rng.gauss(0, config.noise) if config.noise else 0.0
        score = blend * (1 + noise) - config.ownership_penalty * record.ownership
        variables.append(BinaryVariable(score, lower=int(record.locked)))
        positions[record.position].append(index)
        games[record.player.game_id].append(index)
        if record.position != "DST":
            offense[record.player.team].append(index)

    size = len(roster.slots)
    rows = [
        LinearRow(_count_terms(range(len(pool))), lower=size, upper=size),
        LinearRow(
            tuple((i, record.player.salary) for i, record in enumerate(pool)),
            upper=roster.salary_cap,
        ),
    ]
    for position in get_args(Position):
        rows.append(
            LinearRow(
                _count_terms(positions[position]),
                lower=sum(slot.eligible_positions == {position} for slot in roster.slots),
                upper=sum(slot.accepts(position) for slot in roster.slots),
            )
        )
    rows.extend(LinearRow(_count_terms(indices), upper=size - 1) for indices in games.values())
    for index in positions["DST"]:
        opponent = pool[index].player.opponent
        rows.append(
            LinearRow((*_count_terms(offense.get(opponent, ())), (index, size)), upper=size)
        )
    if team_limit is not None:
        rows.extend(
            LinearRow(_count_terms(indices), upper=team_limit) for indices in offense.values()
        )

    return BinaryProblem(tuple(variables), tuple(rows))


def _count_terms(indices: Sequence[int]) -> tuple[tuple[int, float], ...]:
    return tuple((index, 1.0) for index in indices)


def _assign_slots(
    selected: Sequence[_EligiblePlayer], roster: RosterFormat
) -> tuple[LineupSlot, ...]:
    available = list(selected)
    assignments: dict[str, LineupSlot] = {}
    for slot in sorted(roster.slots, key=lambda slot: len(slot.eligible_positions)):
        for record in available:
            if slot.accepts(record.position):
                assignments[slot.name] = LineupSlot(slot=slot.name, player_id=record.player.dk_id)
                available.remove(record)
                break
    return tuple(assignments[slot.name] for slot in roster.slots if slot.name in assignments)


def _validated_lineup(
    indices: tuple[int, ...],
    pool: tuple[_EligiblePlayer, ...],
    slate: Slate,
    config: BuildConfig,
    team_limit: int | None,
) -> Lineup:
    if any(index < 0 or index >= len(pool) for index in indices):
        raise InvalidLineupError("solver selected a column outside the eligible pool", indices)
    if len(indices) != len(set(indices)):
        raise InvalidLineupError("solver selected a column more than once", indices)
    if not indices:
        raise InvalidLineupError("solver selected no players", indices)

    selected = {pool[index].player.dk_id: pool[index] for index in sorted(indices)}
    slots = _assign_slots(tuple(selected.values()), slate.roster_format)
    assigned = [selected[slot.player_id] for slot in slots]
    lineup = Lineup(
        slots=slots,
        salary=sum(record.player.salary for record in assigned),
        proj=fsum(record.proj for record in assigned),
        ceiling=fsum(record.ceiling for record in assigned),
        ownership=(
            fsum(record.ownership for record in assigned) if config.ownership_column else None
        ),
        proven_optimal=True,
    )

    omitted = [
        record.player.dk_id
        for record in pool
        if record.locked and record.player.dk_id not in selected
    ]
    violations = validate_lineup(lineup, slate, max_players_per_team=team_limit)
    issues = [violation.message for violation in violations]
    if omitted:
        issues.append(f"solver omitted locked DK IDs: {', '.join(omitted)}")
    unassigned = selected.keys() - {slot.player_id for slot in slots}
    if unassigned:
        issues.append(f"solver selected unassigned DK IDs: {', '.join(sorted(unassigned))}")
    if issues:
        raise InvalidLineupError(". ".join(issues), indices, lineup=lineup, violations=violations)

    return lineup
