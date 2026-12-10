"""Read the newest archived payloads of one Sleeper league season (offline, S4).

Used by the identity commands (``owners map``, ``sleeper-league
resolve-players``) and later by the S5 loader: everything comes from the raw
archive, never from the network.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any

from ff_pipeline.crawlers.sleeper_league.client import (
    ArchiveMissError,
    ArchiveSleeperLeagueSource,
    SleeperLeagueSource,
)
from ff_pipeline.crawlers.sleeper_league.endpoints import (
    Endpoint,
    PayloadRequest,
    draft_ids,
    draft_requests,
    drafts_request,
    league_request,
    league_requests,
    players_request,
    state_request,
    weeks_to_capture,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from ff_pipeline.archive.raw_store import RawStore


@dataclass(slots=True)
class ArchivedLeague:
    league_id: str
    season: int
    weeks: int
    league: dict[str, Any]
    users: list[dict[str, Any]] = field(default_factory=list)
    rosters: list[dict[str, Any]] = field(default_factory=list)
    matchups: list[dict[str, Any]] = field(default_factory=list)  # all weeks, flattened
    transactions: list[dict[str, Any]] = field(default_factory=list)
    draft_picks: list[dict[str, Any]] = field(default_factory=list)
    players: dict[str, dict[str, Any]] = field(default_factory=dict)
    draft: dict[str, Any] = field(default_factory=dict)
    winners_bracket: list[dict[str, Any]] = field(default_factory=list)
    losers_bracket: list[dict[str, Any]] = field(default_factory=list)
    traded_picks: list[dict[str, Any]] = field(default_factory=list)
    matchups_by_week: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    season_start: date | None = None  # /state/nfl, only while it describes this season
    # From the weekly Sleeper stats payloads: the NFL games of each week, used to
    # tell a bye from a did-not-play on the weekly roster rows.
    nfl_games: dict[int, NflWeekGames] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NflWeekGames:
    """One NFL week as Sleeper's stats payload reports it.

    ``opponent_of`` maps every franchise seen in the payload (as a ``team`` or an
    ``opponent``) to its opponent; ``player_team`` is the team each player with a
    stat line played for that week (so a later trade does not rewrite history).
    """

    opponent_of: dict[str, str]
    player_team: dict[str, str]


def nfl_week_games(lines: list[dict[str, Any]]) -> NflWeekGames:
    opponent_of: dict[str, str] = {}
    player_team: dict[str, str] = {}
    for line in lines:
        team = str(line.get("team") or "").strip().upper()
        opp = str(line.get("opponent") or "").strip().upper()
        if team and opp:
            opponent_of.setdefault(team, opp)
            opponent_of.setdefault(opp, team)
        sid = str(line.get("player_id") or "")
        if team and sid:
            player_team[sid] = team
    return NflWeekGames(opponent_of=opponent_of, player_team=player_team)


def load_archived_league(session: Session, store: RawStore, league_id: str) -> ArchivedLeague:
    """Newest revision of every archived payload for ``league_id``.

    Raises ``ArchiveMissError`` when the league itself was never captured.
    """
    return load_league(ArchiveSleeperLeagueSource(session, store), league_id)


def load_league(src: SleeperLeagueSource, league_id: str) -> ArchivedLeague:
    """Every payload of one league season from any source (archive or fixtures)."""

    def j(req: PayloadRequest) -> Any:
        try:
            return src.get(req).json()
        except (ArchiveMissError, FileNotFoundError):
            return None

    league = j(league_request(league_id))
    if not isinstance(league, dict):
        raise ArchiveMissError(f"league {league_id} is not in the archive; run capture first")
    season = int(league["season"])
    state = j(state_request())
    weeks = weeks_to_capture(state if isinstance(state, dict) else {}, league)
    by = {(r.endpoint, r.week): r for r in league_requests(league_id, season, weeks)}

    def lst(req: PayloadRequest) -> list[dict[str, Any]]:
        got = j(req)
        return [x for x in got if isinstance(x, dict)] if isinstance(got, list) else []

    picks: list[dict[str, Any]] = []
    draft: dict[str, Any] = {}
    for did in draft_ids(league, j(drafts_request(league_id, season))):
        detail_req, picks_req = draft_requests(league_id, season, did)
        detail = j(detail_req)
        if isinstance(detail, dict) and not draft:
            draft = detail
        picks.extend(lst(picks_req))
    players = j(players_request())
    by_week = {w: lst(by[(Endpoint.MATCHUPS, w)]) for w in range(1, weeks + 1)}
    start: date | None = None
    if isinstance(state, dict) and str(state.get("season")) == str(season):
        try:
            start = date.fromisoformat(str(state.get("season_start_date")))
        except ValueError:
            start = None
    return ArchivedLeague(
        season_start=start,
        league_id=league_id,
        season=season,
        weeks=weeks,
        league=league,
        users=lst(by[(Endpoint.USERS, None)]),
        rosters=lst(by[(Endpoint.ROSTERS, None)]),
        matchups=[m for w in range(1, weeks + 1) for m in by_week[w]],
        transactions=[t for w in range(1, weeks + 1) for t in lst(by[(Endpoint.TRANSACTIONS, w)])],
        draft_picks=picks,
        players=players if isinstance(players, dict) else {},
        draft=draft,
        winners_bracket=lst(by[(Endpoint.WINNERS_BRACKET, None)]),
        losers_bracket=lst(by[(Endpoint.LOSERS_BRACKET, None)]),
        traded_picks=lst(by[(Endpoint.TRADED_PICKS, None)]),
        matchups_by_week=by_week,
        nfl_games={
            w: nfl_week_games(lst(by[(Endpoint.STATS_WEEK, w)])) for w in range(1, weeks + 1)
        },
    )


__all__ = [
    "ArchivedLeague",
    "NflWeekGames",
    "load_archived_league",
    "load_league",
    "nfl_week_games",
]
