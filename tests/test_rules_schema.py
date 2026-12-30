"""FEAT-012: the rule document loads, rejects bad input naming the rule, and filters to approved."""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from leverage.domain import Slate
from leverage.io.dk_salaries import read_dk_salaries
from leverage.rules import CASH_RULES, GPP_RULES, RuleDocument, load_rule_document
from leverage.rules.schema import StackDefault, Uniqueness

ROOT = Path(__file__).parents[1]
GOFF, LAPORTA, ST_BROWN, LIONS = "dk:44664393", "dk:44665131", "dk:44664721", "dk:44665390"
GIBBS = "dk:44664465"

EVERY_RULE_TYPE: dict[str, Any] = {
    "version": 1,
    "stackDefault": {"minPass": 1, "bbMin": 1},
    "maxExposure": 50,
    "rules": [
        {"type": "stack_qb", "qb": GOFF, "minPass": 1, "maxPass": 1, "bbMax": 0},
        {
            "type": "group",
            "when": "ifAny",
            "triggers": [GOFF],
            "targets": [LAPORTA, LIONS],
            "op": "atMost",
            "n": 0,
            "label": "Goff: no LaPorta or Lions D",
        },
        {
            "type": "team_group",
            "team": "DET",
            "positions": ["WR", "TE"],
            "op": "atMost",
            "n": 1,
            "unlessQb": [GOFF],
            "allowViolations": 1,
        },
        {"type": "exposure", "player": ST_BROWN, "minCount": 1, "maxPct": 50},
        {"type": "pair_limit", "position": "TE", "max": 1},
        {"type": "avoid_own_dst", "positions": ["QB", "WR", "TE"]},
        {"type": "only_in_stack", "player": ST_BROWN},
        {"type": "game_presence", "games": ["MIN@DET"], "minLineups": 15, "maxLineups": 20},
        {
            "type": "dst_pool",
            "allowed": [LIONS],
            "minPerDst": 1,
            "salaryFloor": 3300,
            "floorLineups": 5,
        },
        {"type": "salary", "min": 49000},
        {"type": "uniqueness", "minUnique": 3},
        {"type": "player_pool", "position": "QB", "players": [GOFF]},
        {"type": "min_projection", "points": 2},
        {"type": "chalk_coverage", "threshold": 20},
    ],
}


@pytest.fixture(scope="module")
def slate() -> Slate:
    return read_dk_salaries(ROOT / "fixtures/2026-w08-main/DKSalaries.csv", "2026-w08-main", 8)


def with_rule(rule: dict[str, Any]) -> dict[str, Any]:
    return {"version": 1, "rules": [rule]}


def test_spec_example_document_loads() -> None:
    spec = (ROOT / "docs/spec.md").read_text()
    block = re.search(r"\*\*Example document\*\*\s*```json\n(.*?)```", spec, re.S)
    assert block is not None
    document = RuleDocument.model_validate(json.loads(block.group(1)))
    assert document.stack_default is not None and document.stack_default.bb_min == 1
    assert [rule.type for rule in document.rules] == ["stack_qb", "group", "team_group"]


def test_every_rule_type_loads_and_round_trips(slate: Slate) -> None:
    document = load_rule_document(EVERY_RULE_TYPE, slate)
    assert len(document.rules) == len(EVERY_RULE_TYPE["rules"])
    assert load_rule_document(document.model_dump(), slate) == document


def test_rejects_unknown_rule_type() -> None:
    with pytest.raises(ValidationError, match="rules.0[\\s\\S]*'bogus'"):
        RuleDocument.model_validate(with_rule({"type": "bogus"}))


def test_rejects_missing_rule_type() -> None:
    with pytest.raises(ValidationError, match="rules.0"):
        RuleDocument.model_validate(with_rule({"player": ST_BROWN, "maxCount": 1}))


def test_rejects_unknown_dk_id_naming_the_rule(slate: Slate) -> None:
    rule = {"type": "only_in_stack", "player": "dk:1", "label": "Savion with Love"}
    with pytest.raises(ValueError, match=r"rules\[0\] \(only_in_stack: Savion with Love\).*dk:1"):
        load_rule_document(with_rule(rule), slate)


def test_rejects_player_at_wrong_position(slate: Slate) -> None:
    rule = {"type": "stack_qb", "qb": ST_BROWN, "minPass": 1}
    with pytest.raises(ValueError, match=r"rules\[0\] \(stack_qb\).*is not a QB"):
        load_rule_document(with_rule(rule), slate)


@pytest.mark.parametrize(
    "rule",
    [
        {"type": "only_in_stack", "player": LIONS},
        {"type": "avoid_own_dst", "player": LIONS},
        {"type": "only_in_stack", "player": GOFF},
        {"type": "avoid_own_dst", "player": GIBBS, "positions": ["QB", "WR", "TE"]},
    ],
)
def test_rejects_rule_targeting_a_meaningless_position(slate: Slate, rule: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="is not a"):
        load_rule_document(with_rule(rule), slate)


def test_rejects_unknown_team_and_game(slate: Slate) -> None:
    document = {
        "version": 1,
        "rules": [
            {"type": "team_group", "team": "TBB", "positions": ["WR"], "op": "atMost", "n": 1},
            {"type": "game_presence", "games": ["GB@DET"], "minLineups": 1},
        ],
    }
    with pytest.raises(ValueError, match=r"(?s)unknown team TBB.*unknown game GB@DET"):
        load_rule_document(document, slate)


def test_rejects_bad_version() -> None:
    with pytest.raises(ValidationError, match="version"):
        RuleDocument.model_validate({"version": 2})


def test_rejects_allow_violations_on_cross_lineup_rule() -> None:
    rule = {"type": "exposure", "player": ST_BROWN, "maxCount": 2, "allowViolations": 1}
    with pytest.raises(ValidationError, match=r"rules\.0\.exposure\.allowViolations"):
        RuleDocument.model_validate(with_rule(rule))


def test_rejects_misspelled_key() -> None:
    with pytest.raises(ValidationError, match="minPas"):
        RuleDocument.model_validate({"version": 1, "stackDefault": {"minPas": 1}})


def test_rejects_two_stack_qb_rules_for_one_qb() -> None:
    rule = {"type": "stack_qb", "qb": GOFF, "minPass": 1}
    with pytest.raises(ValidationError, match="more than one active stack_qb"):
        RuleDocument.model_validate({"version": 1, "rules": [rule, rule]})


@pytest.mark.parametrize("inactive", [{"source": {"kind": "agent"}}, {"enabled": False}])
def test_inactive_stack_qb_loads_beside_the_active_one(inactive: dict[str, Any]) -> None:
    rule = {"type": "stack_qb", "qb": GOFF, "minPass": 1}
    alternate = {**rule, "minPass": 2, **inactive}
    document = RuleDocument.model_validate({"version": 1, "rules": [rule, alternate]})
    assert document.active_rules() == document.rules[:1]


@pytest.mark.parametrize(
    "rule",
    [
        {"type": "group", "targets": [LAPORTA, LAPORTA], "op": "atLeast", "n": 2},
        {"type": "player_pool", "position": "QB", "players": [GOFF, GOFF]},
        {"type": "dst_pool", "allowed": [LIONS, LIONS]},
        {"type": "game_presence", "games": ["MIN@DET", "MIN@DET"], "minLineups": 1},
        {"type": "pair_limit", "players": [LAPORTA, LAPORTA], "max": 1},
    ],
)
def test_r3_rejects_a_player_or_game_listed_twice(rule: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="listed more than once"):
        RuleDocument.model_validate(with_rule(rule))


def test_rejects_proposed_stack_default() -> None:
    stack = {"minPass": 1, "source": {"kind": "agent"}}
    with pytest.raises(ValidationError, match="stackDefault can't be a proposal"):
        RuleDocument.model_validate({"version": 1, "stackDefault": stack})


@pytest.mark.parametrize(
    "rule",
    [
        {"type": "group", "triggers": [GOFF], "targets": [LAPORTA], "op": "atMost", "n": 0},
        {"type": "group", "when": "ifNone", "targets": [LAPORTA], "op": "atMost", "n": 0},
        {"type": "salary", "min": 50000, "max": 49000},
        {"type": "salary"},
        {"type": "exposure", "player": ST_BROWN, "minCount": 1, "minPct": 10},
        {"type": "exposure", "player": ST_BROWN},
        {"type": "pair_limit", "players": [LAPORTA], "max": 1},
        {"type": "pair_limit", "players": [LAPORTA, GIBBS], "position": "TE", "max": 1},
        {"type": "avoid_own_dst", "player": GIBBS, "team": "DET"},
        {"type": "dst_pool", "salaryFloor": 3300},
        {"type": "dst_pool"},
        {"type": "pair_limit", "position": "QB", "max": 0},
        {"type": "pair_limit", "position": "DST", "max": 0},
        {"type": "group", "targets": [LAPORTA, GIBBS], "op": "atMost", "n": 2},
        {"type": "group", "targets": [LAPORTA, GIBBS], "op": "atLeast", "n": 3},
        {"type": "group", "targets": [LAPORTA, GIBBS], "op": "exactly", "n": 3},
        {"type": "group", "targets": [LAPORTA, GIBBS], "op": "atLeast", "n": 0},
        {"type": "dst_pool", "minPerDst": 1},
        {"type": "stack_qb", "qb": GOFF, "minPass": 2, "maxPass": 1},
        {"type": "uniqueness", "minUnique": 3, "source": {"kind": "agent", "citaton": "x"}},
    ],
)
def test_rejects_inconsistent_parameters(rule: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RuleDocument.model_validate(with_rule(rule))


def test_only_enabled_approved_rules_reach_a_build() -> None:
    document = RuleDocument.model_validate(
        {
            "version": 1,
            "stackDefault": {"minPass": 1, "enabled": False},
            "rules": [
                {"type": "uniqueness", "minUnique": 3},
                {"type": "uniqueness", "minUnique": 4, "enabled": False},
                {"type": "uniqueness", "minUnique": 5, "status": "proposed"},
                {
                    "type": "uniqueness",
                    "minUnique": 6,
                    "source": {"kind": "agent", "citation": "x"},
                },
                {
                    "type": "uniqueness",
                    "minUnique": 7,
                    "source": {"kind": "agent"},
                    "status": "approved",
                },
            ],
        }
    )
    active = document.active_rules()
    assert [rule.min_unique for rule in active if isinstance(rule, Uniqueness)] == [3, 7]
    assert len(active) == 2


def test_agent_proposal_without_status_is_proposed() -> None:
    rule = {"type": "uniqueness", "minUnique": 3, "source": {"kind": "agent"}}
    assert RuleDocument.model_validate(with_rule(rule)).rules[0].status == "proposed"


def test_presets_have_default_rule_documents() -> None:
    assert CASH_RULES.active_rules() == ()
    assert GPP_RULES.max_exposure == 50
    stack, uniqueness = GPP_RULES.active_rules()
    assert isinstance(stack, StackDefault) and stack.min_pass == 1
    assert isinstance(uniqueness, Uniqueness) and uniqueness.min_unique == 3


@pytest.mark.parametrize(("lineup_count", "expected"), [(1, None), (2, 50), (3, 50)])
def test_r1_gpp_global_exposure_cap_applies_to_multi_lineup_builds(
    lineup_count: int, expected: float | None
) -> None:
    assert GPP_RULES.effective_max_exposure(lineup_count) == expected


def test_r1_effective_global_exposure_preserves_custom_and_unset_caps() -> None:
    custom = RuleDocument(version=1, max_exposure=25)
    assert custom.effective_max_exposure(1) is None
    assert custom.effective_max_exposure(4) == 25
    assert CASH_RULES.effective_max_exposure(4) is None
