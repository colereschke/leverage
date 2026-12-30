"""Immutable source data and lineup records for a slate."""

from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

Position = Literal["QB", "RB", "WR", "TE", "DST"]
NonEmptyStr = Annotated[str, Field(min_length=1)]
FieldSize = Literal["small", "large"]
OwnershipPercent = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class DomainModel(BaseModel):
    model_config = ConfigDict(frozen=True)


ApprovalStatus = Literal["proposed", "approved"]


class Source(DomainModel):
    model_config = ConfigDict(extra="forbid")  # a misspelled citation must not be dropped

    kind: Literal["owner", "agent"]
    citation: str | None = None  # an agent proposal's citation


class Slot(DomainModel):
    name: NonEmptyStr
    eligible_positions: frozenset[Position] = Field(min_length=1)

    def accepts(self, position: Position) -> bool:
        return position in self.eligible_positions


class RosterFormat(DomainModel):
    name: NonEmptyStr
    slots: tuple[Slot, ...] = Field(min_length=1)
    salary_cap: int = Field(gt=0)

    @model_validator(mode="after")
    def unique_slots(self) -> "RosterFormat":
        names = [slot.name for slot in self.slots]
        if len(names) != len(set(names)):
            raise ValueError("slot names must be unique")
        return self


DK_CLASSIC = RosterFormat(
    name="DraftKings NFL Classic",
    slots=(
        Slot(name="QB", eligible_positions=frozenset({"QB"})),
        Slot(name="RB1", eligible_positions=frozenset({"RB"})),
        Slot(name="RB2", eligible_positions=frozenset({"RB"})),
        Slot(name="WR1", eligible_positions=frozenset({"WR"})),
        Slot(name="WR2", eligible_positions=frozenset({"WR"})),
        Slot(name="WR3", eligible_positions=frozenset({"WR"})),
        Slot(name="TE", eligible_positions=frozenset({"TE"})),
        Slot(name="FLEX", eligible_positions=frozenset({"RB", "WR", "TE"})),
        Slot(name="DST", eligible_positions=frozenset({"DST"})),
    ),
    salary_cap=50_000,
)


class Game(DomainModel):
    id: NonEmptyStr
    away_team: NonEmptyStr
    home_team: NonEmptyStr
    kickoff: AwareDatetime

    @field_validator("kickoff")
    @classmethod
    def utc_kickoff(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)


class Player(DomainModel):
    dk_id: NonEmptyStr
    name: NonEmptyStr
    positions: frozenset[Position] = Field(min_length=1)
    team: NonEmptyStr
    opponent: NonEmptyStr
    game_id: NonEmptyStr
    salary: int = Field(gt=0)
    injury_status: str = ""


class Slate(DomainModel):
    id: NonEmptyStr
    site: NonEmptyStr
    roster_format: RosterFormat
    week: int = Field(gt=0)
    games: tuple[Game, ...] = Field(min_length=1)
    players: Mapping[str, Player]
    source_files: tuple[NonEmptyStr, ...] = ()

    @field_validator("players")
    @classmethod
    def player_ids_match_keys(cls, value: Mapping[str, Player]) -> Mapping[str, Player]:
        if any(player.dk_id != dk_id for dk_id, player in value.items()):
            raise ValueError("player keys must match DK IDs")
        return MappingProxyType(dict(value))

    @field_serializer("players")
    def serialize_players(self, value: Mapping[str, Player]) -> dict[str, Player]:
        return dict(value)


class Projection(DomainModel):
    player_id: NonEmptyStr
    source: NonEmptyStr
    proj: float = Field(ge=0, allow_inf_nan=False)
    floor: float = Field(allow_inf_nan=False)  # DST floors are legitimately negative
    ceiling: float = Field(ge=0, allow_inf_nan=False)
    imported_at: AwareDatetime
    ownership_by_field_size: tuple[tuple[FieldSize, OwnershipPercent], ...] = ()


class LineupSlot(DomainModel):
    slot: NonEmptyStr
    player_id: NonEmptyStr


class Lineup(DomainModel):
    build_id: NonEmptyStr | None = None  # None for hand edits and DK entries imports
    slots: tuple[LineupSlot, ...] = Field(min_length=1)
    salary: int = Field(gt=0)
    proj: float = Field(ge=0, allow_inf_nan=False)
    ceiling: float = Field(ge=0, allow_inf_nan=False)
    ownership: float | None = Field(default=None, ge=0, allow_inf_nan=False)  # None: no column
    proven_optimal: bool | None = None  # None when no solver made it
    tags: tuple[NonEmptyStr, ...] = ()

    @model_validator(mode="after")
    def unique_assignments(self) -> "Lineup":
        names = [entry.slot for entry in self.slots]
        players = [entry.player_id for entry in self.slots]
        if len(names) != len(set(names)) or len(players) != len(set(players)):
            raise ValueError("lineup slots and players must be unique")
        return self


class PlayerOverride(DomainModel):
    """An edit to one player's data in a build config. Exposure and only-in-stack are rules."""

    model_config = ConfigDict(extra="forbid")  # a misspelled key must not be a dropped edit

    player_id: str = Field(pattern=r"^\d+$")  # the bare DK ID; rules' "dk:" form would match nobody
    proj: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    ownership: OwnershipPercent | None = None  # in the config's ownership column
    injury_status: str | None = None  # "" clears it, e.g. to undo OUT
    lock: bool = False
    ban: bool = False
    source: Source
    status: ApprovalStatus | None = None  # defaults to approved for the owner, else proposed

    @model_validator(mode="after")
    def default_status(self) -> Self:
        if self.status is None:
            status = "approved" if self.source.kind == "owner" else "proposed"
            object.__setattr__(self, "status", status)
        return self

    @model_validator(mode="after")
    def one_clear_edit(self) -> Self:
        if self.lock and self.ban:
            raise ValueError("a player can't be both locked and banned")
        if (self.proj, self.ownership, self.injury_status) == (None,) * 3 and not (
            self.lock or self.ban
        ):
            raise ValueError("override changes nothing")
        return self


Preset = Literal["cash", "gpp_small", "gpp_large"]


class BuildConfig(DomainModel):
    model_config = ConfigDict(extra="forbid")

    name: NonEmptyStr
    rule_document_id: NonEmptyStr
    overrides: tuple[PlayerOverride, ...] = ()
    ceiling_weight: float = Field(default=0, ge=0, le=1, allow_inf_nan=False)  # w
    ownership_penalty: float = Field(default=0, ge=0, allow_inf_nan=False)  # λ, points per 1%
    noise: float = Field(default=0, ge=0, le=1, allow_inf_nan=False)  # ε, relative std dev
    ownership_column: FieldSize | None = None

    @model_validator(mode="after")
    def consistent_overrides(self) -> Self:
        # Only approved overrides count: a proposal must not stop the config from loading.
        approved = [o for o in self.overrides if o.status == "approved"]
        ids = [o.player_id for o in approved]
        if duplicates := sorted({p for p in ids if ids.count(p) > 1}):
            raise ValueError(f"more than one approved override for {', '.join(duplicates)}")
        uses_ownership = self.ownership_penalty > 0 or any(
            o.ownership is not None for o in approved
        )
        if uses_ownership and self.ownership_column is None:
            raise ValueError("an ownership penalty or override needs an ownership_column")
        return self

    def resolve(self) -> Self:
        """The config as a build sees it: approved overrides only."""
        approved = tuple(o for o in self.overrides if o.status == "approved")
        # model_copy skips validation, which is safe only because this just removes overrides.
        return self.model_copy(update={"overrides": approved})

    @classmethod
    def from_preset(cls, preset: Preset, *, name: str, rule_document_id: str) -> Self:
        if preset == "cash":
            return cls(name=name, rule_document_id=rule_document_id)
        return cls(
            name=name,
            rule_document_id=rule_document_id,
            ceiling_weight=0.25,  # provisional, like noise, until FEAT-029 tunes them
            ownership_penalty=0.1,
            noise=0.1,
            ownership_column="small" if preset == "gpp_small" else "large",
        )


class InputFile(DomainModel):
    kind: Literal["salaries", "projections", "resolutions"]
    path: NonEmptyStr
    sha256: Sha256
    imported_at: AwareDatetime


class SolverInfo(DomainModel):
    name: NonEmptyStr
    version: NonEmptyStr
    # Non-finite floats become null in JSON, so a saved build wouldn't load.
    settings: Mapping[str, str | int | bool | Annotated[float, Field(allow_inf_nan=False)]] = Field(
        default={}, validate_default=True
    )

    @field_validator("settings")
    @classmethod
    def read_only_settings(
        cls, value: Mapping[str, str | int | bool | float]
    ) -> Mapping[str, str | int | bool | float]:
        return MappingProxyType(dict(value))

    @field_serializer("settings")
    def serialize_settings(
        self, value: Mapping[str, str | int | bool | float]
    ) -> dict[str, str | int | bool | float]:
        return dict(value)


BuildStatus = Literal["complete", "targets_missed", "partial", "infeasible", "timed_out", "invalid"]


class Build(DomainModel):
    """One optimizer run and the snapshot that lets it be re-verified later."""

    id: NonEmptyStr
    slate_id: NonEmptyStr
    input_files: tuple[InputFile, ...] = Field(min_length=1)
    roster_format: RosterFormat
    config: BuildConfig
    rule_document_json: NonEmptyStr  # the rules as they stood, since the document can change
    size: int = Field(gt=0)
    seed: int = Field(ge=0)
    solver: SolverInfo
    status: BuildStatus
    duration_seconds: float = Field(ge=0, allow_inf_nan=False)
    lineups: tuple[Lineup, ...] = ()
    messages: tuple[NonEmptyStr, ...] = ()  # why it isn't complete: misses, blocking rules, limit

    @model_validator(mode="after")
    def status_matches_results(self) -> Self:
        count = len(self.lineups)
        fits = {
            "complete": count == self.size,
            "targets_missed": count == self.size,
            "partial": 0 < count < self.size,
            "infeasible": count == 0,
            "timed_out": count < self.size,
            "invalid": count <= self.size,
        }
        if not fits[self.status]:
            raise ValueError(f"{self.status} build has {count} of {self.size} lineups")
        if self.status != "complete" and not self.messages:
            raise ValueError(f"{self.status} build needs a message saying why")
        return self

    @model_validator(mode="after")
    def snapshot_is_its_own(self) -> Self:
        if any(o.status != "approved" for o in self.config.overrides):
            raise ValueError("build config must hold only approved overrides; call resolve()")
        if any(lineup.build_id != self.id for lineup in self.lineups):
            raise ValueError("lineup belongs to another build")
        if any(lineup.proven_optimal is None for lineup in self.lineups):
            raise ValueError("every built lineup must record proven_optimal")
        return self


class GroupLineup(DomainModel):
    lineup: Lineup
    entry_ids: tuple[NonEmptyStr, ...] = ()  # DK entries this lineup fills


class Group(DomainModel):
    name: NonEmptyStr
    slate_id: NonEmptyStr
    lineups: tuple[GroupLineup, ...] = ()

    @model_validator(mode="after")
    def one_lineup_per_entry(self) -> Self:
        entries = [entry for item in self.lineups for entry in item.entry_ids]
        if duplicates := sorted({e for e in entries if entries.count(e) > 1}):
            raise ValueError(f"entry assigned more than once: {', '.join(duplicates)}")
        return self
