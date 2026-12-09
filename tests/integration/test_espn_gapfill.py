"""ESPN projection gap-fill against a seeded DB and a trimmed real ESPN response.

Asserts the source precedence (ESPN only where Sleeper has no projection above
0), DST mapping through ``proTeamId``, league-rule scoring, the skip rules,
idempotent reruns, dry-run and the legacy-season refusal.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ff_pipeline.crawlers.espn import gapfill
from ff_pipeline.crawlers.espn.client import EspnProjection, FileEspnSource
from ff_pipeline.crawlers.espn.gapfill import EspnGapFillError, run_espn_gapfill
from ff_pipeline.repository.database import create_app_engine
from ff_pipeline.repository.migrations import upgrade_to_head
from ff_pipeline.repository.models import (
    League,
    Owner,
    Player,
    PlayerStatsRaw,
    PlayerStatsScored,
    Projection,
    ScoringRule,
    Season,
    SourceHealth,
    Team,
    TeamRoster,
)
from ff_pipeline.scoring.rules import ScoringRule as RuleDC
from ff_pipeline.scoring.rules import ScoringRules

if TYPE_CHECKING:
    from collections.abc import Iterator

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "espn" / "kona_player_info_2026_trimmed.json"
)
LEAGUE_ID = "TEST-LEAGUE"
YEAR = 2026

# (category, stat_key, points_per_unit, unit_size, threshold_min, threshold_max, flat)
RULES: list[tuple[str, str, float, float, float | None, float | None, float | None]] = [
    ("rushing", "rushing_yards", 1.0, 10.0, 0.0, None, None),
    ("rushing", "rushing_tds", 6.0, 1.0, 0.0, None, None),
    ("receiving", "receptions", 1.0, 1.0, 0.0, None, None),
    ("receiving", "receiving_yards", 1.0, 10.0, 0.0, None, None),
    ("kicking", "field_goal_made_0_19", 3.0, 1.0, 0.0, None, None),
    ("kicking", "field_goal_made_20_29", 3.0, 1.0, 0.0, None, None),
    ("kicking", "field_goal_made_30_39", 3.0, 1.0, 0.0, None, None),
    ("kicking", "field_goal_made_40_49", 3.0, 1.0, 0.0, None, None),
    ("kicking", "field_goal_made_50_plus", 5.0, 1.0, 0.0, None, None),
    ("kicking", "extra_point_made", 1.0, 1.0, 0.0, None, None),
    ("defense", "sacks", 1.0, 1.0, 0.0, None, None),
    ("defense", "points_allowed", 0.0, 1.0, 14.0, 20.0, 1.0),
    ("defense", "total_yards_allowed", 0.0, 1.0, 300.0, 399.0, 1.0),
]


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    engine = create_app_engine(f"sqlite:///{tmp_path / 'espn.db'}")
    upgrade_to_head(engine=engine)
    with Session(engine) as ss:
        yield ss
    engine.dispose()


def _seed(session: Session, *, platform: str = "sleeper") -> dict[str, int]:
    session.add(League(league_id=LEAGUE_ID, name="Test League", platform="nfl_com"))
    session.flush()
    season = Season(league_id=LEAGUE_ID, year=YEAR, platform=platform)
    session.add(season)
    session.flush()
    for cat, key, ppu, unit, tmin, tmax, flat in RULES:
        session.add(
            ScoringRule(
                season_id=season.season_id,
                category=cat,
                stat_key=key,
                points_per_unit=ppu,
                unit_size=unit,
                threshold_min=tmin,
                threshold_max=tmax,
                flat_points=flat,
            )
        )
    owner = Owner(league_id=LEAGUE_ID, display_name="Tester")
    session.add(owner)
    session.flush()
    team = Team(season_id=season.season_id, owner_id=owner.owner_id, team_name="Team 01")
    session.add(team)

    players = {
        "gibbs": Player(name_full="Jahmyr Gibbs", position="RB", espn_id="4429795"),
        "grupe": Player(name_full="Blake Grupe", position="K", espn_id="4259619"),
        "mendoza": Player(name_full="Fernando Mendoza", position="QB", espn_id="4837248"),
        "den": Player(name_full="Denver Broncos", position="DEF", sleeper_id="DEN"),
        "nobody": Player(name_full="Not In Espn", position="WR"),
    }
    session.add_all(players.values())
    session.flush()
    ids = {k: p.player_id for k, p in players.items()}

    def roster(key: str, week: int, *, scored: bool = True) -> None:
        session.add(
            TeamRoster(
                team_id=team.team_id,
                player_id=ids[key],
                season_year=YEAR,
                week=week,
                is_starter=True,
            )
        )
        if scored:
            raw = PlayerStatsRaw(
                player_id=ids[key],
                season_year=YEAR,
                week=week,
                source="nflverse",
                stats={},
                is_primary=True,
            )
            session.add(raw)
            session.flush()
            session.add(
                PlayerStatsScored(
                    stat_id=raw.stat_id,
                    season_id=season.season_id,
                    player_id=ids[key],
                    week=week,
                    total_points=5.0,
                )
            )

    roster("gibbs", 5)  # no projection -> ESPN fills
    roster("gibbs", 6, scored=False)  # didn't play -> not a gap
    roster("grupe", 6)  # kicker, no projection -> ESPN fills
    roster("mendoza", 5)  # ESPN projects nothing -> hollow, skipped
    roster("den", 5)  # Sleeper row of 0.0 -> still a gap
    roster("den", 6)  # valid Sleeper row -> left alone
    roster("nobody", 5)  # no espn_id -> not_in_espn
    _sleeper(session, ids["den"], 5, 0.0)
    _sleeper(session, ids["den"], 6, 8.0)
    session.flush()
    return ids


def _sleeper(session: Session, player_id: int, week: int, points: float) -> None:
    session.add(
        Projection(
            player_id=player_id,
            season_year=YEAR,
            week=week,
            source="sleeper",
            projected_stats={"x": 1.0},
            projected_points=points,
        )
    )


def _espn_rows(session: Session) -> list[Projection]:
    return list(
        session.execute(
            select(Projection).where(Projection.source == "espn").order_by(Projection.player_id)
        ).scalars()
    )


@pytest.mark.integration
def test_fills_only_gaps_and_scores_with_league_rules(session: Session) -> None:
    ids = _seed(session)
    result = run_espn_gapfill(
        session, league_id=LEAGUE_ID, year=YEAR, source=FileEspnSource(FIXTURE)
    )

    status = {(o.player_id, o.week): o.status for o in result.outcomes}
    assert status == {
        (ids["gibbs"], 5): "written",
        (ids["grupe"], 6): "written",
        (ids["mendoza"], 5): "hollow",
        (ids["den"], 5): "written",
        (ids["nobody"], 5): "not_in_espn",
    }
    rows = {(r.player_id, r.week): r for r in _espn_rows(session)}
    assert set(rows) == {(ids["gibbs"], 5), (ids["grupe"], 6), (ids["den"], 5)}

    # Gibbs W5 from the raw fixture stats: 97.05 rush yds, 1.1475 rush TD,
    # 4.8544 rec, 41.392 rec yds -- not ESPN's appliedTotal (27.0).
    expected = 97.05008003 / 10 + 1.147549159 * 6 + 4.854396586 + 41.39197422 / 10
    assert rows[(ids["gibbs"], 5)].projected_points == pytest.approx(expected, abs=0.01)

    # Grupe W6: 0.3507 50+ FG, 0.4653 40-49, 0.9983 under-40, 3.5666 XP.
    kicker = 0.350744726 * 5 + (0.465305302 + 0.998280529) * 3 + 3.566592361
    assert rows[(ids["grupe"], 6)].projected_points == pytest.approx(kicker, abs=0.01)

    # Broncos W5 mapped via proTeamId 7 -> DEN: 2.74 sacks, PA 19.7 -> 20
    # (14-20 bracket, +1), yards 334.9 -> 335 (300-399, +1).
    den = rows[(ids["den"], 5)]
    assert den.projected_stats is not None
    assert den.projected_stats["points_allowed"] == 20.0
    assert den.projected_points == pytest.approx(2.74058616 + 1 + 1, abs=0.01)

    health = session.execute(select(SourceHealth).where(SourceHealth.source == "espn")).scalar_one()
    assert (health.status, health.rows_added) == ("success", 3)


@pytest.mark.integration
def test_rerun_writes_nothing_new(session: Session) -> None:
    _seed(session)
    run_espn_gapfill(session, league_id=LEAGUE_ID, year=YEAR, source=FileEspnSource(FIXTURE))
    again = run_espn_gapfill(
        session, league_id=LEAGUE_ID, year=YEAR, source=FileEspnSource(FIXTURE)
    )
    assert len(_espn_rows(session)) == 3
    assert again.filled == 0
    assert {o.status for o in again.outcomes} == {"hollow", "not_in_espn"}


@pytest.mark.integration
def test_dry_run_writes_nothing(session: Session) -> None:
    _seed(session)
    result = run_espn_gapfill(
        session, league_id=LEAGUE_ID, year=YEAR, source=FileEspnSource(FIXTURE), dry_run=True
    )
    assert result.filled == 3
    assert {o.status for o in result.outcomes if o.projected_points} == {"would_write"}
    assert _espn_rows(session) == []
    assert session.execute(select(SourceHealth)).first() is None


@pytest.mark.integration
def test_refuses_legacy_season(session: Session) -> None:
    _seed(session, platform="nfl_com")
    with pytest.raises(EspnGapFillError, match="not a stored Sleeper-platform season"):
        run_espn_gapfill(session, league_id=LEAGUE_ID, year=YEAR, source=FileEspnSource(FIXTURE))


@pytest.mark.integration
def test_refuses_year_without_season_row(session: Session) -> None:
    _seed(session)
    with pytest.raises(EspnGapFillError):
        run_espn_gapfill(
            session, league_id=LEAGUE_ID, year=YEAR + 1, source=FileEspnSource(FIXTURE)
        )


@pytest.mark.integration
def test_kicker_skipped_when_under_40_buckets_score_differently(session: Session) -> None:
    ids = _seed(session)
    rule = session.execute(
        select(ScoringRule).where(ScoringRule.stat_key == "field_goal_made_0_19")
    ).scalar_one()
    rule.points_per_unit = 4.0
    session.flush()
    result = run_espn_gapfill(
        session, league_id=LEAGUE_ID, year=YEAR, source=FileEspnSource(FIXTURE)
    )
    status = {(o.player_id, o.week): o.status for o in result.outcomes}
    assert status[(ids["grupe"], 6)] == "fg_buckets_differ"
    assert status[(ids["gibbs"], 5)] == "written"


def _rules() -> ScoringRules:
    return ScoringRules(
        season_id=1,
        rules=tuple(
            RuleDC(
                category=c,
                stat_key=k,
                points_per_unit=p,
                unit_size=u,
                threshold_min=lo,
                threshold_max=hi,
                flat_points=f,
            )
            for c, k, p, u, lo, hi, f in RULES
        ),
    )


def _proj(stats: dict[str, float]) -> EspnProjection:
    return EspnProjection(
        espn_id="1", pro_team_id=1, is_dst=False, name="X", season_year=YEAR, week=1, stats=stats
    )


@pytest.mark.parametrize(
    ("stats", "status"),
    [
        ({"24": 80.0}, "written"),  # 8.0 pts
        ({"24": -20.0}, "out_of_range"),  # -2.0 pts
        ({"24": 1000.0}, "out_of_range"),  # exactly 100.0 pts
        ({"24": 990.0}, "written"),  # 99.0 pts
    ],
)
def test_points_range_guard(stats: dict[str, float], status: str) -> None:
    got, _, _ = gapfill._evaluate(_proj(stats), _rules(), fg_uniform=True)
    assert got == status
