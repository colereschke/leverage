import operator
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from pydantic import ValidationError

from leverage.domain import (
    DK_CLASSIC,
    Build,
    BuildConfig,
    Group,
    GroupLineup,
    InputFile,
    Lineup,
    LineupSlot,
    PlayerOverride,
    Preset,
    SolverInfo,
    Source,
)

OWNER = Source(kind="owner")
AGENT = Source(kind="agent", citation="podcast 12:30")


def make_lineup(**changes: Any) -> Lineup:
    values: dict[str, Any] = {
        "build_id": "b1",
        "slots": (LineupSlot(slot="QB", player_id="1"),),
        "salary": 7000,
        "proj": 20,
        "ceiling": 30,
        "ownership": 10,
        "proven_optimal": True,
    }
    return Lineup.model_validate(values | changes)


def make_config(**changes: Any) -> BuildConfig:
    return BuildConfig.model_validate({"name": "GPP", "rule_document_id": "gpp-rules"} | changes)


def make_build(**changes: Any) -> Build:
    values: dict[str, Any] = {
        "id": "b1",
        "slate_id": "2026-w08-main",
        "input_files": (
            InputFile(
                kind="salaries",
                path="DKSalaries.csv",
                sha256="a" * 64,
                imported_at=datetime(2026, 11, 1, tzinfo=UTC),
            ),
        ),
        "roster_format": DK_CLASSIC,
        "config": make_config(),
        "rule_document_json": '{"version": 1}',
        "size": 2,
        "seed": 7,
        "solver": SolverInfo(name="HiGHS", version="1.15.1", settings={"threads": 1}),
        "status": "complete",
        "duration_seconds": 1.5,
        "lineups": (make_lineup(), make_lineup()),
    }
    return Build.model_validate(values | changes)


def test_lineup_without_build_or_ownership_column() -> None:
    lineup = Lineup(slots=(LineupSlot(slot="QB", player_id="1"),), salary=7000, proj=20, ceiling=30)
    assert (lineup.build_id, lineup.ownership, lineup.proven_optimal) == (None, None, None)


# PlayerOverride


@pytest.mark.parametrize(("source", "status"), [(OWNER, "approved"), (AGENT, "proposed")])
def test_r13_projection_override_status_defaults_by_source(source: Source, status: str) -> None:
    override = PlayerOverride(player_id="1", proj=0.0, source=source)
    assert (override.proj, override.status) == (0.0, status)


def test_override_keeps_an_explicit_status() -> None:
    override = PlayerOverride(player_id="1", ban=True, source=AGENT, status="approved")
    assert override.status == "approved"


@pytest.mark.parametrize(
    "changes",
    [
        {"proj": -1},
        {"proj": float("nan")},
        {"ownership": 101},
        {"ownership": -0.5},
        {"ban": True, "player_id": "dk:44556892"},  # the rule document's form, not a slate key
        {"lock": True, "ban": True},
        {},  # changes nothing
        {"ban": True, "projj": 12},
        {"ban": True, "source": {"kind": "agent", "citaton": "podcast"}},
        {"ban": True, "source": {"kind": "someone"}},
    ],
)
def test_override_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        PlayerOverride.model_validate({"player_id": "1", "source": {"kind": "owner"}} | changes)


def test_override_can_clear_an_out_status() -> None:
    override = PlayerOverride(player_id="1", injury_status="", source=OWNER)
    assert override.injury_status == ""


# BuildConfig


@pytest.mark.parametrize(
    ("preset", "expected"),
    [
        ("cash", (0, 0, 0, None)),
        ("gpp_small", (0.25, 0.1, 0.1, "small")),
        ("gpp_large", (0.25, 0.1, 0.1, "large")),
    ],
)
def test_presets_match_spec(preset: Preset, expected: tuple[object, ...]) -> None:
    config = BuildConfig.from_preset(preset, name="Main", rule_document_id="rules-1")
    assert (config.name, config.rule_document_id) == ("Main", "rules-1")
    assert (
        config.ceiling_weight,
        config.ownership_penalty,
        config.noise,
        config.ownership_column,
    ) == expected


def test_resolve_keeps_only_approved_overrides() -> None:
    approved = PlayerOverride(player_id="1", proj=12, source=OWNER)
    proposed = PlayerOverride(player_id="1", proj=15, source=AGENT)
    config = make_config(overrides=(approved, proposed), ceiling_weight=0.3)

    assert config.resolve() == make_config(overrides=(approved,), ceiling_weight=0.3)
    assert config.overrides == (approved, proposed)


@pytest.mark.parametrize(
    "changes",
    [
        {"ceiling_weight": 1.5},
        {"ceiling_weight": -0.1},
        {"ownership_penalty": -1, "ownership_column": "small"},
        {"ownership_penalty": float("inf"), "ownership_column": "small"},
        {"noise": -0.1},
        {"noise": float("nan")},
        {"ownership_column": "medium"},
        {"ownership_penalty": 0.1},  # no column to penalize
        {"cieling_weight": 0.2},
    ],
)
def test_config_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_config(**changes)


def test_config_rejects_two_approved_overrides_for_one_player() -> None:
    override = PlayerOverride(player_id="1", proj=12, source=OWNER)
    with pytest.raises(ValidationError, match="more than one approved override"):
        make_config(overrides=(override, override))


def test_config_ownership_override_needs_a_column() -> None:
    override = PlayerOverride(player_id="1", ownership=15, source=OWNER)
    with pytest.raises(ValidationError, match="ownership_column"):
        make_config(overrides=(override,))
    assert make_config(overrides=(override,), ownership_column="large").overrides == (override,)


def test_proposed_ownership_override_does_not_block_a_config_without_a_column() -> None:
    proposed = PlayerOverride(player_id="1", ownership=15, source=AGENT)
    assert make_config(overrides=(proposed,)).resolve().overrides == ()


# Build


@pytest.mark.parametrize(
    ("status", "count", "valid"),
    [
        ("complete", 2, True),
        ("complete", 1, False),
        ("targets_missed", 2, True),
        ("targets_missed", 1, False),
        ("partial", 1, True),
        ("partial", 0, False),
        ("partial", 2, False),
        ("infeasible", 0, True),
        ("infeasible", 1, False),
        ("timed_out", 0, True),
        ("timed_out", 1, True),
        ("timed_out", 2, False),
        ("invalid", 1, True),
        ("invalid", 3, False),
    ],
)
def test_build_lineup_count_matches_status(status: str, count: int, valid: bool) -> None:
    changes = {"status": status, "lineups": (make_lineup(),) * count, "messages": ("why",)}
    if valid:
        assert make_build(**changes).status == status
    else:
        with pytest.raises(ValidationError, match="lineups"):
            make_build(**changes)


@pytest.mark.parametrize(
    ("status", "count"),
    [("targets_missed", 2), ("partial", 1), ("infeasible", 0), ("timed_out", 1), ("invalid", 1)],
)
def test_build_that_is_not_complete_says_why(status: str, count: int) -> None:
    with pytest.raises(ValidationError, match="message"):
        make_build(status=status, lineups=(make_lineup(),) * count)


@pytest.mark.parametrize("changes", [{"build_id": "other"}, {"build_id": None}])
def test_build_rejects_lineups_it_did_not_make(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="another build"):
        make_build(lineups=(make_lineup(), make_lineup(**changes)))


def test_build_lineups_record_whether_they_are_proven_optimal() -> None:
    with pytest.raises(ValidationError, match="proven_optimal"):
        make_build(lineups=(make_lineup(), make_lineup(proven_optimal=None)))


def test_build_rejects_unresolved_config() -> None:
    config = make_config(overrides=(PlayerOverride(player_id="1", ban=True, source=AGENT),))
    with pytest.raises(ValidationError, match="approved"):
        make_build(config=config)
    assert make_build(config=config.resolve()).config.overrides == ()


@pytest.mark.parametrize(
    "changes",
    [
        {"input_files": ()},
        {"rule_document_json": ""},
        {"size": 0},
        {"seed": -1},
        {"duration_seconds": float("inf")},
        {"status": "done"},
    ],
)
def test_build_rejects(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        make_build(**changes)


@pytest.mark.parametrize("sha256", ["A" * 64, "a" * 63])
def test_input_file_rejects_bad_hash(sha256: str) -> None:
    with pytest.raises(ValidationError):
        InputFile(kind="salaries", path="x.csv", sha256=sha256, imported_at=datetime.now(UTC))


def test_solver_settings_reject_non_finite_values() -> None:
    with pytest.raises(ValidationError):
        SolverInfo(name="HiGHS", version="1", settings={"time_limit": float("inf")})


@pytest.mark.parametrize("settings", [{}, {"threads": 1}])
def test_solver_settings_are_read_only(settings: Mapping[str, int]) -> None:
    solver = SolverInfo.model_validate(
        {"name": "HiGHS", "version": "1"} | ({"settings": settings} if settings else {})
    )
    with pytest.raises(TypeError):
        operator.setitem(cast(MutableMapping[str, object], solver.settings), "threads", 8)


# Group


def test_group_mixes_builds_and_hand_lineups() -> None:
    lineups = tuple(GroupLineup(lineup=make_lineup(build_id=b)) for b in ("b1", "b2", None))
    group = Group(name="Final", slate_id="main", lineups=lineups)
    assert [entry.lineup.build_id for entry in group.lineups] == ["b1", "b2", None]


def test_group_rejects_one_entry_on_two_lineups() -> None:
    first = GroupLineup(lineup=make_lineup(), entry_ids=("E1", "E2"))  # F31: several entries
    second = GroupLineup(lineup=make_lineup(build_id="b2"), entry_ids=("E2",))
    assert Group(name="Final", slate_id="main", lineups=(first,)).lineups == (first,)
    with pytest.raises(ValidationError, match="E2"):
        Group(name="Final", slate_id="main", lineups=(first, second))


# Storage (FEAT-009) needs save then load to return equal objects.


def test_models_round_trip_through_json() -> None:
    config = make_config(
        overrides=(PlayerOverride(player_id="1", lock=True, source=OWNER),),
        ownership_column="small",
    )
    build = make_build(
        config=config,
        solver=SolverInfo(
            name="HiGHS", version="1", settings={"threads": 1, "gap": 0.5, "presolve": True}
        ),
    )
    group = Group(
        name="Final",
        slate_id="main",
        lineups=(GroupLineup(lineup=make_lineup(), entry_ids=("E1",)),),
    )
    assert BuildConfig.model_validate_json(config.model_dump_json()) == config
    assert Build.model_validate_json(build.model_dump_json()) == build
    assert Group.model_validate_json(group.model_dump_json()) == group
