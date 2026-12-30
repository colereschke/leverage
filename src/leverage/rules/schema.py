"""The rule document: typed, versioned JSON per build config. Schema only, no compiler."""

from collections.abc import Iterator, Mapping
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import AfterValidator, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from leverage.domain import ApprovalStatus, DomainModel, Position, Slate, Source


def _distinct(items: tuple[str, ...]) -> tuple[str, ...]:
    if repeated := sorted({item for item in items if items.count(item) > 1}):
        raise ValueError(f"listed more than once: {', '.join(repeated)}")
    return items


PlayerRef = Annotated[str, Field(pattern=r"^dk:\d+$")]
PlayerRefs = Annotated[tuple[PlayerRef, ...], AfterValidator(_distinct)]
GameRefs = Annotated[tuple[str, ...], AfterValidator(_distinct)]
Count = Annotated[int, Field(ge=0)]
Percent = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]
Op = Literal["atLeast", "atMost", "exactly"]
OffensePosition = Literal["QB", "RB", "WR", "TE"]


def _check_range(name: str, low: float | None, high: float | None) -> None:
    if low is not None and high is not None and low > high:
        raise ValueError(f"{name}: min {low} is above max {high}")


class RuleModel(DomainModel):
    # extra="forbid": a misspelled key must fail loudly, never be a rule silently not applied.
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        alias_generator=to_camel,
        validate_by_alias=True,
        validate_by_name=True,
        serialize_by_alias=True,
    )


class RuleSource(Source):
    """Source as the rules see it: a misspelled key (citaton) must fail, not drop the citation."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class Rule(RuleModel):
    """Fields every rule carries. Owner rules default to approved, agent proposals to proposed."""

    # Field name -> positions the referenced player may have (None = any).
    player_fields: ClassVar[Mapping[str, tuple[Position, ...] | None]] = {}
    team_fields: ClassVar[tuple[str, ...]] = ()

    type: str
    enabled: bool = True
    source: RuleSource = RuleSource(kind="owner")
    status: ApprovalStatus | None = None
    label: str | None = None

    @model_validator(mode="after")
    def default_status(self) -> Self:
        if self.status is None:
            status = "approved" if self.source.kind == "owner" else "proposed"
            object.__setattr__(self, "status", status)
        return self

    @property
    def active(self) -> bool:
        return self.enabled and self.status == "approved"

    def player_refs(self) -> Iterator[tuple[str, tuple[Position, ...] | None]]:
        for field, positions in self.player_fields.items():
            value = getattr(self, field)
            for ref in (value,) if isinstance(value, str) else value or ():
                yield ref, positions

    def teams(self) -> Iterator[str]:
        return (team for field in self.team_fields if (team := getattr(self, field)) is not None)

    def game_refs(self) -> Iterator[str]:
        return iter(())


class PerLineupRule(Rule):
    """A rule checked lineup by lineup; it may be broken in at most allowViolations lineups."""

    allow_violations: Count = 0


class StackParams(PerLineupRule):
    """Pass catchers from the QB's team and bring-backs from the opponent; None = no limit."""

    min_pass: Count | None = None
    max_pass: Count | None = None
    bb_min: Count | None = None
    bb_max: Count | None = None
    positions: tuple[Literal["RB", "WR", "TE"], ...] = Field(("WR", "TE"), min_length=1)

    @model_validator(mode="after")
    def ranges(self) -> Self:
        _check_range("pass catchers", self.min_pass, self.max_pass)
        _check_range("bring-backs", self.bb_min, self.bb_max)
        return self


class StackDefault(StackParams):
    """Applies to every QB without a stack_qb rule. Lives only at the document's top level."""

    type: Literal["stack_default"] = "stack_default"

    @model_validator(mode="after")
    def not_a_proposal(self) -> Self:
        # The document has one slot, so a proposal here would displace the approved default.
        if self.status == "proposed":
            raise ValueError("stackDefault can't be a proposal")
        return self


class StackQb(StackParams):
    """Replaces stack_default wholesale for this QB: unset fields mean no limit, not inherit."""

    player_fields = {"qb": ("QB",)}
    type: Literal["stack_qb"] = "stack_qb"
    qb: PlayerRef


class Group(PerLineupRule):
    player_fields = {"triggers": None, "targets": None}
    type: Literal["group"] = "group"
    when: Literal["always", "ifAny", "ifNone"] = "always"
    triggers: PlayerRefs = ()
    targets: PlayerRefs = Field(min_length=1)
    op: Op
    n: Count

    @model_validator(mode="after")
    def triggers_match_when(self) -> Self:
        if (self.when == "always") != (not self.triggers):
            raise ValueError("triggers are required for ifAny/ifNone and not allowed for always")
        return self

    @model_validator(mode="after")
    def n_fits_targets(self) -> Self:
        count = len(self.targets)
        if self.n > count:
            raise ValueError(f"n is {self.n} but there are only {count} targets")
        if (self.op, self.n) in (("atMost", count), ("atLeast", 0)):
            raise ValueError(f"{self.op} {self.n} of {count} targets is always true")
        return self


class TeamGroup(PerLineupRule):
    player_fields = {"unless_qb": ("QB",)}
    team_fields = ("team",)
    type: Literal["team_group"] = "team_group"
    team: str
    positions: tuple[Position, ...] = Field(min_length=1)
    op: Op
    n: Count
    unless_qb: PlayerRefs = ()


class AvoidOwnDst(PerLineupRule):
    """Scope: one player, one team, or (neither set) every team."""

    team_fields = ("team",)
    type: Literal["avoid_own_dst"] = "avoid_own_dst"
    player: PlayerRef | None = None
    team: str | None = None
    positions: tuple[OffensePosition, ...] = Field(("QB", "RB", "WR", "TE"), min_length=1)

    @model_validator(mode="after")
    def one_scope(self) -> Self:
        if self.player is not None and self.team is not None:
            raise ValueError("set player or team, not both")
        return self

    def player_refs(self) -> Iterator[tuple[str, tuple[Position, ...] | None]]:
        if self.player is not None:
            yield self.player, self.positions


class OnlyInStack(PerLineupRule):
    player_fields = {"player": ("RB", "WR", "TE")}
    type: Literal["only_in_stack"] = "only_in_stack"
    player: PlayerRef


class PlayerPool(PerLineupRule):
    type: Literal["player_pool"] = "player_pool"
    position: Position
    players: PlayerRefs = Field(min_length=1)

    def player_refs(self) -> Iterator[tuple[str, tuple[Position, ...] | None]]:
        return ((ref, (self.position,)) for ref in self.players)


class Salary(PerLineupRule):
    type: Literal["salary"] = "salary"
    min: Count | None = None
    max: Count | None = None

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.min is None and self.max is None:
            raise ValueError("set min, max or both")
        _check_range("salary", self.min, self.max)
        return self


class MinProjection(PerLineupRule):
    type: Literal["min_projection"] = "min_projection"
    points: float = Field(ge=0, allow_inf_nan=False)


class Exposure(Rule):
    """Each bound is a count of lineups or a percentage of the build, not both."""

    player_fields = {"player": None}
    type: Literal["exposure"] = "exposure"
    player: PlayerRef
    min_count: Count | None = None
    max_count: Count | None = None
    min_pct: Percent | None = None
    max_pct: Percent | None = None

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.min_count is not None and self.min_pct is not None:
            raise ValueError("set minCount or minPct, not both")
        if self.max_count is not None and self.max_pct is not None:
            raise ValueError("set maxCount or maxPct, not both")
        if (self.min_count, self.max_count, self.min_pct, self.max_pct) == (None,) * 4:
            raise ValueError("set at least one bound")
        _check_range("exposure count", self.min_count, self.max_count)
        _check_range("exposure %", self.min_pct, self.max_pct)
        return self


class PairLimit(Rule):
    """A named set of players, or any two players at a position, together in at most max lineups."""

    player_fields = {"players": None}
    type: Literal["pair_limit"] = "pair_limit"
    players: PlayerRefs = ()
    # One QB and one DST per lineup, so a pair limit there would never apply.
    position: Literal["RB", "WR", "TE"] | None = None
    max: Count

    @model_validator(mode="after")
    def one_form(self) -> Self:
        count = len(self.players)
        if (count >= 2) == (self.position is not None) or count == 1:
            raise ValueError("set two or more players, or a position, not both")
        return self


class GamePresence(Rule):
    type: Literal["game_presence"] = "game_presence"
    games: GameRefs = Field(min_length=1)
    min_lineups: Count | None = None
    max_lineups: Count | None = None
    min_players: int = Field(1, ge=1)  # offensive players from the game; DST doesn't count

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.min_lineups is None and self.max_lineups is None:
            raise ValueError("set minLineups, maxLineups or both")
        _check_range("game lineups", self.min_lineups, self.max_lineups)
        return self

    def game_refs(self) -> Iterator[str]:
        return iter(self.games)


class DstPool(Rule):
    """Allowed DSTs (empty = any), a minimum lineup count per allowed DST, and a salary floor."""

    player_fields = {"allowed": ("DST",)}
    type: Literal["dst_pool"] = "dst_pool"
    allowed: PlayerRefs = ()
    min_per_dst: Count | None = None
    salary_floor: int | None = Field(None, gt=0)
    floor_lineups: Count | None = None

    @model_validator(mode="after")
    def parameters(self) -> Self:
        if not self.allowed and self.min_per_dst is not None:
            raise ValueError("minPerDst needs allowed")
        if not self.allowed and self.salary_floor is None and self.floor_lineups is None:
            raise ValueError("set allowed, or salaryFloor and floorLineups")
        if (self.salary_floor is None) != (self.floor_lineups is None):
            raise ValueError("salaryFloor and floorLineups go together")
        return self


class Uniqueness(Rule):
    type: Literal["uniqueness"] = "uniqueness"
    min_unique: int = Field(ge=1)


class ChalkCoverage(Rule):
    """Soft: every player at or above threshold % owned appears in at least one lineup."""

    type: Literal["chalk_coverage"] = "chalk_coverage"
    threshold: Percent


AnyRule = Annotated[
    StackQb
    | Group
    | TeamGroup
    | AvoidOwnDst
    | OnlyInStack
    | PlayerPool
    | Salary
    | MinProjection
    | Exposure
    | PairLimit
    | GamePresence
    | DstPool
    | Uniqueness
    | ChalkCoverage,
    Field(discriminator="type"),
]


class RuleDocument(RuleModel):
    version: Literal[1]
    stack_default: StackDefault | None = None
    max_exposure: Percent | None = None  # F22 global max; locks ignore it
    rules: tuple[AnyRule, ...] = ()

    @model_validator(mode="after")
    def one_stack_per_qb(self) -> Self:
        qbs = [rule.qb for rule in self.rules if isinstance(rule, StackQb) and rule.active]
        if duplicates := sorted({qb for qb in qbs if qbs.count(qb) > 1}):
            raise ValueError(f"more than one active stack_qb rule for {', '.join(duplicates)}")
        return self

    def all_rules(self) -> tuple[Rule, ...]:
        return ((self.stack_default,) if self.stack_default else ()) + self.rules

    def active_rules(self) -> tuple[Rule, ...]:
        """The rules that reach a build: enabled and approved."""
        return tuple(rule for rule in self.all_rules() if rule.active)

    def effective_max_exposure(self, lineup_count: int) -> float | None:
        """Return the global exposure cap percentage for a multi-lineup build."""
        return self.max_exposure if lineup_count > 1 else None


def rule_name(index: int, rule: Rule) -> str:
    where = "stackDefault" if isinstance(rule, StackDefault) else f"rules[{index}]"
    return f"{where} ({rule.type}{f': {rule.label}' if rule.label else ''})"


def load_rule_document(data: Any, slate: Slate) -> RuleDocument:
    """Validate a rule document, then check every player, team and game it names is on the slate."""
    document = RuleDocument.model_validate(data)
    teams = {player.team for player in slate.players.values()}
    games = {game.id for game in slate.games}
    errors: list[str] = []
    for index, rule in enumerate(document.rules):
        errors += _slate_errors(rule_name(index, rule), rule, slate, teams, games)
    if document.stack_default:
        errors += _slate_errors(
            rule_name(0, document.stack_default), document.stack_default, slate, teams, games
        )
    if errors:
        raise ValueError("rule document doesn't match the slate:\n" + "\n".join(errors))
    return document


def _slate_errors(
    name: str, rule: Rule, slate: Slate, teams: set[str], games: set[str]
) -> Iterator[str]:
    for ref, positions in rule.player_refs():
        player = slate.players.get(ref.removeprefix("dk:"))
        if player is None:
            yield f"{name}: unknown DK ID {ref}"
        elif positions is not None and not player.positions & set(positions):
            yield f"{name}: {ref} ({player.name}) is not a {'/'.join(positions)}"
    for team in rule.teams():
        if team not in teams:
            yield f"{name}: unknown team {team}"
    for game in rule.game_refs():
        if game not in games:
            yield f"{name}: unknown game {game}"
