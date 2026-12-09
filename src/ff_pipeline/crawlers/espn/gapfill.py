"""Fill 2026+ projection gaps with ESPN projections (``source='espn'``).

Sleeper is the projection source of truth. Some rostered player-weeks still
end up with no usable Sleeper projection (Sleeper blanks a player who was
ruled out or hurt before the fetch). ESPN's past-week projections are frozen
pre-game values (see ``client``), so they can stand in where Sleeper has
nothing.

A *gap* is a rostered player-week of a Sleeper-platform season that has a
scored stat line (the player played) and:

* no Sleeper projection with ``projected_points > 0``: none, null, zero or
  negative all count as missing; and
* no ESPN projection yet, so a rerun writes nothing twice.

Only gaps are written. ESPN never adds a row beside a valid Sleeper one: the
dashboard shows the newest ``fetched_at`` across sources, so any extra ESPN
row would mask Sleeper.

ESPN's raw projected stats are scored with the season's league rules (ESPN's
``appliedTotal`` uses ESPN default scoring, so it is ignored). A projection is
skipped and reported when it is hollow, when it scores below 0 or at 100+,
or when it has under-40 field goals and the season scores the 0-19 / 20-29 /
30-39 buckets differently (ESPN has one bucket for all three).

Legacy (NFL.com) seasons and years without a season row are refused, as for
Sleeper projections.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import and_, exists, func, select

from ff_pipeline.crawlers.espn.client import EspnProjection, parse_projections
from ff_pipeline.crawlers.espn.stat_keys import (
    FG_UNDER_40_KEYS,
    fg_under_40_scores_uniformly,
    project_stats,
)
from ff_pipeline.crawlers.sleeper.runner import (
    _is_hollow_projection,
    _load_scoring_rules,
    is_sleeper_platform_season,
)
from ff_pipeline.logging_config import get_logger
from ff_pipeline.repository.models import (
    PipelineRun,
    Player,
    PlayerIdentityLink,
    PlayerStatsScored,
    Projection,
    SourceHealth,
    TeamRoster,
)
from ff_pipeline.repository.upsert import upsert
from ff_pipeline.scoring.engine import apply_rules

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from ff_pipeline.crawlers.espn.client import EspnSource
    from ff_pipeline.scoring.rules import ScoringRules

log = get_logger(__name__)

SOURCE_NAME = "espn"
SLEEPER_SOURCE = "sleeper"
GAPFILL_MODE = "espn_gapfill"
# Points range a projection must fall in to be written: [0, 100).
MAX_PROJECTED_POINTS = 100.0

# ESPN ``proTeamId`` -> team abbreviation as our DEF players carry it in
# ``players.sleeper_id``. Checked against all 32 ESPN "<Team> D/ST" entries.
ESPN_PRO_TEAM_ABBREV: dict[int, str] = {
    1: "ATL", 2: "BUF", 3: "CHI", 4: "CIN", 5: "CLE", 6: "DAL", 7: "DEN", 8: "DET",
    9: "GB", 10: "TEN", 11: "IND", 12: "KC", 13: "LV", 14: "LAR", 15: "MIA", 16: "MIN",
    17: "NE", 18: "NO", 19: "NYG", 20: "NYJ", 21: "PHI", 22: "ARI", 23: "PIT", 24: "LAC",
    25: "SF", 26: "SEA", 27: "TB", 28: "WAS", 29: "CAR", 30: "JAX", 33: "BAL", 34: "HOU",
}  # fmt: skip

# Outcome statuses, one per gap.
WRITTEN = "written"
WOULD_WRITE = "would_write"
NOT_IN_ESPN = "not_in_espn"
HOLLOW = "hollow"
OUT_OF_RANGE = "out_of_range"
FG_BUCKETS_DIFFER = "fg_buckets_differ"


class EspnGapFillError(RuntimeError):
    """The season can't be gap-filled (legacy season, no season row or no rules)."""


@dataclass(frozen=True, slots=True)
class GapOutcome:
    player_id: int
    name: str
    position: str | None
    week: int
    is_starter: bool
    status: str
    projected_points: float | None = None


@dataclass(slots=True)
class EspnGapFillResult:
    year: int
    dry_run: bool
    outcomes: list[GapOutcome] = field(default_factory=list)
    duration_ms: int = 0

    @property
    def filled(self) -> int:
        return sum(o.status in (WRITTEN, WOULD_WRITE) for o in self.outcomes)

    @property
    def skipped(self) -> int:
        return len(self.outcomes) - self.filled


@dataclass(frozen=True, slots=True)
class _Gap:
    player_id: int
    week: int
    is_starter: bool


def run_espn_gapfill(
    session: Session,
    *,
    league_id: str,
    year: int,
    source: EspnSource,
    dry_run: bool = False,
) -> EspnGapFillResult:
    """Write an ESPN projection for every gap in ``year``. Caller commits.

    With ``dry_run`` nothing is written (no projections, no run bookkeeping)
    and each fillable gap is reported as ``would_write``.
    """

    start = time.perf_counter()
    if not is_sleeper_platform_season(session, league_id=league_id, year=year):
        raise EspnGapFillError(f"{year} is not a stored Sleeper-platform season; refusing")
    rules = _load_scoring_rules(session, league_id=league_id, year=year)
    if rules is None or not rules.rules:
        raise EspnGapFillError(f"{year} has no scoring rules; refusing")

    result = EspnGapFillResult(year=year, dry_run=dry_run)
    gaps = find_gaps(session, year=year, season_id=rules.season_id)
    if not gaps:
        result.duration_ms = int((time.perf_counter() - start) * 1000)
        return result

    run: PipelineRun | None = None
    if not dry_run:
        run = PipelineRun(status="running", mode=GAPFILL_MODE)
        session.add(run)
        session.flush()

    try:
        body = source.players(year, max(g.week for g in gaps))
        by_player_week = _index_projections(session, parse_projections(body, season=year))
        fg_uniform = fg_under_40_scores_uniformly(_fg_points(rules))
        players = _player_labels(session, {g.player_id for g in gaps})

        now = datetime.now(tz=UTC)
        rows: list[dict[str, object]] = []
        for gap in gaps:
            name, position = players.get(gap.player_id, (str(gap.player_id), None))
            espn = by_player_week.get((gap.player_id, gap.week))
            status, stats, points = _evaluate(espn, rules, fg_uniform=fg_uniform)
            if status == WRITTEN:
                status = WOULD_WRITE if dry_run else WRITTEN
                rows.append(
                    {
                        "player_id": gap.player_id,
                        "season_year": year,
                        "week": gap.week,
                        "source": SOURCE_NAME,
                        "projected_stats": stats,
                        "projected_points": points,
                        "fetched_at": now,
                    }
                )
            else:
                log.info(
                    "ESPN gap-fill skipped a gap",
                    player_id=gap.player_id,
                    name=name,
                    week=gap.week,
                    status=status,
                    projected_points=points,
                )
            result.outcomes.append(
                GapOutcome(
                    player_id=gap.player_id,
                    name=name,
                    position=position,
                    week=gap.week,
                    is_starter=gap.is_starter,
                    status=status,
                    projected_points=points,
                )
            )

        added = 0
        if run is not None:
            added = upsert(
                session,
                Projection,
                rows,
                conflict_cols=("player_id", "season_year", "week", "source", "fetched_at"),
            ).rows_added
    except Exception as exc:
        if run is not None:
            run.status = "failed"
            run.finished_at = datetime.now(tz=UTC)
            run.error_summary = f"{type(exc).__name__}: {exc}"
            session.add(
                SourceHealth(
                    run_id=run.run_id,
                    source=SOURCE_NAME,
                    status="failed",
                    error_message=str(exc),
                    duration_ms=int((time.perf_counter() - start) * 1000),
                )
            )
        raise

    result.duration_ms = int((time.perf_counter() - start) * 1000)
    if run is not None:
        run.status = "success"
        run.finished_at = datetime.now(tz=UTC)
        run.sources_summary = {
            SOURCE_NAME: {
                "year": year,
                "gaps": len(gaps),
                "projections_added": added,
                "skipped": {
                    s: sum(o.status == s for o in result.outcomes)
                    for s in (NOT_IN_ESPN, HOLLOW, OUT_OF_RANGE, FG_BUCKETS_DIFFER)
                },
            }
        }
        session.add(
            SourceHealth(
                run_id=run.run_id,
                source=SOURCE_NAME,
                status="success",
                rows_added=added,
                rows_updated=0,
                duration_ms=result.duration_ms,
            )
        )
    log.info(
        "ESPN gap-fill complete",
        year=year,
        dry_run=dry_run,
        gaps=len(gaps),
        filled=result.filled,
        skipped=result.skipped,
    )
    return result


def find_gaps(session: Session, *, year: int, season_id: int) -> list[_Gap]:
    """Rostered, scored player-weeks with no valid Sleeper and no ESPN projection."""

    scored = exists().where(
        PlayerStatsScored.season_id == season_id,
        PlayerStatsScored.player_id == TeamRoster.player_id,
        PlayerStatsScored.week == TeamRoster.week,
    )
    same_player_week = and_(
        Projection.player_id == TeamRoster.player_id,
        Projection.season_year == year,
        Projection.week == TeamRoster.week,
    )
    valid_sleeper = exists().where(
        same_player_week,
        Projection.source == SLEEPER_SOURCE,
        Projection.projected_points > 0,
    )
    any_espn = exists().where(same_player_week, Projection.source == SOURCE_NAME)
    stmt = (
        select(TeamRoster.player_id, TeamRoster.week, TeamRoster.is_starter)
        .where(TeamRoster.season_year == year, scored, ~valid_sleeper, ~any_espn)
        .order_by(TeamRoster.week, TeamRoster.player_id)
    )
    return [
        _Gap(player_id=pid, week=week, is_starter=bool(starter))
        for pid, week, starter in session.execute(stmt).all()
    ]


def _evaluate(
    espn: EspnProjection | None, rules: ScoringRules, *, fg_uniform: bool
) -> tuple[str, dict[str, float] | None, float | None]:
    """``(status, engine_stats, points)`` for one gap; ``WRITTEN`` = fillable."""

    if espn is None:
        return NOT_IN_ESPN, None, None
    stats = project_stats(espn.stats, is_dst=espn.is_dst)
    points = apply_rules(stats, rules).total_points
    if _is_hollow_projection(stats, points):
        return HOLLOW, stats, points
    if not fg_uniform and stats.get(FG_UNDER_40_KEYS[-1], 0.0):
        return FG_BUCKETS_DIFFER, stats, points
    if not 0.0 <= points < MAX_PROJECTED_POINTS:
        return OUT_OF_RANGE, stats, points
    return WRITTEN, stats, points


def _index_projections(
    session: Session, projections: list[EspnProjection]
) -> dict[tuple[int, int], EspnProjection]:
    """Key ESPN projections by our canonical ``(player_id, week)``."""

    canonical = func.coalesce(PlayerIdentityLink.canonical_player_id, Player.player_id)
    linked = select(Player.espn_id, Player.sleeper_id, Player.position, canonical).outerjoin(
        PlayerIdentityLink, PlayerIdentityLink.member_player_id == Player.player_id
    )
    by_espn: dict[str, int] = {}
    by_def: dict[str, int] = {}
    for espn_id, sleeper_id, position, pid in session.execute(linked).all():
        if espn_id:
            by_espn[str(espn_id)] = pid
        if position == "DEF" and sleeper_id:
            by_def[str(sleeper_id)] = pid

    out: dict[tuple[int, int], EspnProjection] = {}
    for proj in projections:
        if proj.is_dst:
            abbrev = ESPN_PRO_TEAM_ABBREV.get(proj.pro_team_id)
            pid = by_def.get(abbrev) if abbrev else None
        else:
            pid = by_espn.get(proj.espn_id)
        if pid is not None:
            out[(pid, proj.week)] = proj
    return out


def _fg_points(rules: ScoringRules) -> dict[str, float]:
    return {
        r.stat_key: r.points_per_unit
        for r in rules.rules
        if r.stat_key in FG_UNDER_40_KEYS and r.flat_points is None
    }


def _player_labels(session: Session, player_ids: set[int]) -> dict[int, tuple[str, str | None]]:
    rows = session.execute(
        select(Player.player_id, Player.name_full, Player.position).where(
            Player.player_id.in_(player_ids)
        )
    ).all()
    return {pid: (str(name), position) for pid, name, position in rows}


__all__ = [
    "ESPN_PRO_TEAM_ABBREV",
    "SOURCE_NAME",
    "EspnGapFillError",
    "EspnGapFillResult",
    "GapOutcome",
    "find_gaps",
    "run_espn_gapfill",
]
