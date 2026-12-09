"""ESPN stat-id mapping and payload parsing (fixture: a trimmed real 2026 response)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ff_pipeline.crawlers.espn.client import FileEspnSource, parse_projections
from ff_pipeline.crawlers.espn.stat_keys import fg_under_40_scores_uniformly, project_stats

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "espn" / "kona_player_info_2026_trimmed.json"
)

DST_KEYS = {
    "sacks",
    "interceptions",
    "fumbles_recovered",
    "safeties",
    "defensive_tds",
    "blocked_kicks",
    "points_allowed",
    "total_yards_allowed",
}


def test_player_stats_map_offense_ids() -> None:
    out = project_stats(
        {"3": 250.0, "4": 2.0, "20": 1.0, "24": 30.0, "25": 1.0, "42": 80.0, "43": 1.0, "53": 6.0},
        is_dst=False,
    )
    assert out["passing_yards"] == 250.0
    assert out["passing_tds"] == 2.0
    assert out["passing_interceptions"] == 1.0
    assert out["rushing_yards"] == 30.0
    assert out["rushing_tds"] == 1.0
    assert out["receiving_yards"] == 80.0
    assert out["receiving_tds"] == 1.0
    assert out["receptions"] == 6.0
    assert out["fumbles_lost"] == 0.0  # missing counting key -> 0
    assert not DST_KEYS & out.keys()  # a player dict must not look like team DEF


def test_kicker_under_40_bucket_goes_to_30_39() -> None:
    out = project_stats({"74": 1.0, "77": 2.0, "80": 3.0, "83": 6.0, "86": 4.0}, is_dst=False)
    assert out["field_goal_made_50_plus"] == 1.0
    assert out["field_goal_made_40_49"] == 2.0
    assert out["field_goal_made_30_39"] == 3.0
    assert out["field_goal_made_0_19"] == out["field_goal_made_20_29"] == 0.0
    assert out["extra_point_made"] == 4.0


def test_return_tds_sum_kick_and_punt() -> None:
    assert (
        project_stats({"101": 1.0, "102": 1.0, "105": 5.0}, is_dst=False)["special_teams_tds"]
        == 2.0
    )
    assert project_stats({"101": 0.25, "102": 0.5}, is_dst=True)["special_teams_tds"] == 0.75


def test_dst_stats_and_bracket_rounding() -> None:
    out = project_stats(
        {
            "94": 0.2,
            "95": 1.1,
            "96": 0.6,
            "97": 0.1,
            "98": 0.05,
            "99": 2.7,
            "120": 20.5,
            "127": 334.4,
        },
        is_dst=True,
    )
    assert out["sacks"] == 2.7
    assert out["interceptions"] == 1.1
    assert out["defensive_tds"] == 0.2
    assert out["points_allowed"] == 21.0  # half-up: lands in the 21-27 bracket, not the gap
    assert out["total_yards_allowed"] == 334.0
    assert "passing_yards" not in out


def test_dst_brackets_absent_when_not_reported() -> None:
    out = project_stats({"99": 2.0}, is_dst=True)
    assert "points_allowed" not in out
    assert "total_yards_allowed" not in out


@pytest.mark.parametrize(
    ("points", "expected"),
    [
        ({"field_goal_made_0_19": 3, "field_goal_made_20_29": 3, "field_goal_made_30_39": 3}, True),
        (
            {"field_goal_made_0_19": 4, "field_goal_made_20_29": 3, "field_goal_made_30_39": 3},
            False,
        ),
        ({"field_goal_made_20_29": 3, "field_goal_made_30_39": 3}, False),
    ],
)
def test_fg_under_40_scores_uniformly(points: dict[str, float], expected: bool) -> None:
    assert fg_under_40_scores_uniformly(points) is expected


def test_parse_keeps_only_this_seasons_weekly_projections() -> None:
    body = FileEspnSource(FIXTURE).players(2026, 14)
    projections = parse_projections(body, season=2026)
    keys = {(p.name, p.week) for p in projections}
    # Weeks 5 and 6 only: season totals (period 0) and 2025 rows are dropped.
    assert {w for _, w in keys} == {5, 6}
    assert ("Jahmyr Gibbs", 5) in keys
    assert all(p.season_year == 2026 for p in projections)

    gibbs = next(p for p in projections if p.name == "Jahmyr Gibbs" and p.week == 5)
    raw = json.loads(FIXTURE.read_text())
    expected = next(
        s["stats"]
        for e in raw["players"]
        if e["player"]["fullName"] == "Jahmyr Gibbs"
        for s in e["player"]["stats"]
        if (s["seasonId"], s["scoringPeriodId"], s["statSourceId"], s["statSplitTypeId"])
        == (2026, 5, 1, 1)
    )
    assert gibbs.stats == expected
    assert gibbs.is_dst is False

    broncos = next(p for p in projections if p.name == "Broncos D/ST")
    assert broncos.is_dst is True
    assert broncos.pro_team_id == 7


def test_file_source_rejects_a_body_without_players(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    with pytest.raises(ValueError, match="players"):
        FileEspnSource(bad).players(2026, 1)
