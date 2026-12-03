"""Sleeper team-DEF projections map onto the engine's defense stat keys.

Sleeper's DEF projection rows carry bare keys (``sack``, ``int``, ``fum_rec``,
``safe``, ``blk_kick``, ``st_td``, ``pts_allow``, ``yds_allow``). The map used
to expect ``def_``-prefixed spellings Sleeper never sends, so every DEF
projection kept only ``def_td`` and scored about 0.7 points, and a DEF without
a projected defensive TD was dropped as hollow. Fixture: real 2026 W4 rows
(two DEFs and one WR), trimmed to the fields the parser reads.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from ff_pipeline.crawlers.sleeper.runner import _is_hollow_projection
from ff_pipeline.crawlers.sleeper.stat_keys import expected_sleeper_keys, project_stats
from ff_pipeline.scoring.engine import apply_rules
from ff_pipeline.scoring.rules import ScoringRule, ScoringRules

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "sleeper" / "projections_2026_w4_def.json"
)


def _row(player_id: str) -> dict[str, Any]:
    rows: list[dict[str, Any]] = json.loads(FIXTURE.read_text())
    return next(r for r in rows if r["player_id"] == player_id)


def _defense_rules() -> ScoringRules:
    rules = [
        ScoringRule("defense", "sacks", points_per_unit=1.0),
        ScoringRule("defense", "interceptions", points_per_unit=2.0),
        ScoringRule("defense", "fumbles_recovered", points_per_unit=2.0),
        ScoringRule("defense", "safeties", points_per_unit=2.0),
        ScoringRule("defense", "defensive_tds", points_per_unit=6.0),
        ScoringRule("defense", "special_teams_tds", points_per_unit=6.0),
        ScoringRule("defense", "blocked_kicks", points_per_unit=2.0),
    ]
    for lo, hi, pts in ((0, 0, 10), (1, 6, 7), (7, 13, 4), (14, 20, 1), (21, 27, 0)):
        rules.append(
            ScoringRule(
                "defense", "points_allowed", threshold_min=lo, threshold_max=hi, flat_points=pts
            )
        )
    for lo, hi, pts in ((300, 399, 1), (400, 449, 0)):
        rules.append(
            ScoringRule(
                "defense",
                "total_yards_allowed",
                threshold_min=lo,
                threshold_max=hi,
                flat_points=pts,
            )
        )
    return ScoringRules(season_id=1, rules=tuple(rules))


def test_def_projection_maps_bare_sleeper_keys() -> None:
    out = project_stats(_row("NO")["stats"])

    assert out["sacks"] == pytest.approx(2.78)
    assert out["interceptions"] == pytest.approx(0.71)
    assert out["fumbles_recovered"] == pytest.approx(0.57)
    assert out["blocked_kicks"] == pytest.approx(0.07)
    assert out["special_teams_tds"] == pytest.approx(0.07)
    assert out["points_allowed"] == 23.0
    assert out["total_yards_allowed"] == 336.0


def test_def_without_projected_defensive_td_is_not_hollow() -> None:
    # The Saints row has no ``def_td``; it used to map to all zeros and be dropped.
    stats = project_stats(_row("NO")["stats"])
    assert not _is_hollow_projection(stats, None)


def test_def_td_total_is_not_double_counted_with_its_parts() -> None:
    raw = _row("CHI")["stats"]
    out = project_stats(raw)
    assert out["defensive_tds"] == pytest.approx(raw["def_td"])


def test_def_projection_scores_near_sleeper_total() -> None:
    raw = _row("NO")["stats"]
    scored = apply_rules(project_stats(raw), _defense_rules()).total_points
    # Same scoring shape as Sleeper's standard DEF scoring, so the totals agree
    # closely; before the fix this was 0.
    assert scored == pytest.approx(raw["pts_std"], abs=0.75)


def test_non_def_projection_gets_no_bracket_keys() -> None:
    out = project_stats(_row("2133")["stats"])
    assert "points_allowed" not in out
    assert "total_yards_allowed" not in out
    # A defaulted 0 would have awarded the shutout bracket to a WR.
    assert apply_rules(out, _defense_rules()).total_points == 0.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(20.5, 21.0), (20.49, 20.0), (399.5, 400.0), (0.4, 0.0)],
)
def test_bracket_values_round_half_up_to_whole_numbers(raw: float, expected: float) -> None:
    out = project_stats({"pts_allow": raw, "yds_allow": raw})
    assert out["points_allowed"] == expected
    assert out["total_yards_allowed"] == expected


def test_player_return_td_is_not_overwritten_by_missing_def_st_td() -> None:
    assert project_stats({"st_td": 1})["special_teams_tds"] == 1.0


def test_bare_key_wins_over_def_prefixed_fallback() -> None:
    assert project_stats({"sack": 3, "def_sack": 9})["sacks"] == 3.0
    assert project_stats({"def_sack": 2})["sacks"] == 2.0


def test_expected_keys_cover_def_vocabulary() -> None:
    keys = expected_sleeper_keys()
    for key in ("sack", "int", "fum_rec", "safe", "blk_kick", "st_td", "pts_allow", "yds_allow"):
        assert key in keys
