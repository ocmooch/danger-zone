"""Sleeper season load: archived payloads → identity maps → DTOs → canonical tables (S5).

``load_league_season`` is what ``ff-pipeline sleeper-league load`` runs. It
reads only the archive (or a fixture source in tests), never the network.
"""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from ff_pipeline.canonical.loader import LoadResult, load_season
from ff_pipeline.crawlers.sleeper_league.archive_view import ArchivedLeague, load_league
from ff_pipeline.crawlers.sleeper_league.endpoints import NFL_MAX_WEEK, SOURCE, Endpoint
from ff_pipeline.normalizer.sleeper_league import (
    IdentityMaps,
    RosterSnapshot,
    WeekSnapshots,
    normalize,
)
from ff_pipeline.normalizer.sleeper_players import league_referenced_ids, resolve
from ff_pipeline.normalizer.sleeper_status import store_status_snapshots
from ff_pipeline.repository.models import (
    Owner,
    OwnerPlatformIdentity,
    Player,
    Season,
    SourcePayload,
    Team,
)

if TYPE_CHECKING:
    from datetime import date

    from sqlalchemy.orm import Session

    from ff_pipeline.archive.raw_store import RawStore
    from ff_pipeline.crawlers.sleeper_league.client import SleeperLeagueSource

FRANCHISE_LEAGUE_ID = "36271"  # D-4: the permanent league key
STAMPABLE_METHODS = frozenset({"def_franchise", "def_name"})


@dataclass(slots=True)
class PlayerPrep:
    stamped: list[str] = field(default_factory=list)  # sleeper ids stamped on DEF rows
    stubbed: list[str] = field(default_factory=list)  # sleeper ids given a new player row


def build_identity_maps(
    session: Session,
    data: ArchivedLeague,
    *,
    league_id: str = FRANCHISE_LEAGUE_ID,
    snapshots: RosterSnapshots | None = None,
) -> tuple[IdentityMaps, PlayerPrep]:
    """Owners from the S4 crosswalk; players resolved, DEF rows stamped, stubs created."""
    owner_by_user = {
        i.external_user_id: i.owner_id
        for i in session.scalars(
            select(OwnerPlatformIdentity).where(OwnerPlatformIdentity.platform == "sleeper")
        )
    }
    owner_names: dict[int, str] = {}
    owner_abbrev: dict[int, str | None] = {}
    rows = session.execute(
        select(Team.owner_id, Team.team_abbrev, Season.year)
        .join(Season, Season.season_id == Team.season_id)
        .where(Season.league_id == league_id, Season.year < data.season)
        .order_by(Season.year)
    ).all()
    for owner_id, abbrev, _year in rows:
        owner_abbrev[int(owner_id)] = abbrev  # ordered by year: latest wins
    for o in session.scalars(select(Owner)):
        if o.display_name:
            owner_names[o.owner_id] = o.display_name

    prep = PlayerPrep()
    referenced = league_referenced_ids(
        data.rosters, data.matchups, data.transactions, data.draft_picks
    )
    res = resolve(session, referenced, data.players, season=data.season)
    player_ids = dict(res.resolved)
    taken = set(session.scalars(select(Player.sleeper_id).where(Player.sleeper_id.is_not(None))))
    for sid, method in res.methods.items():
        if method in STAMPABLE_METHODS and sid not in taken:
            player = session.get(Player, player_ids[sid])
            if player is not None and player.sleeper_id is None:
                player.sleeper_id = sid
                taken.add(sid)
                prep.stamped.append(sid)
    for cand in res.stub_needed:  # league-referenced only (resolve() guarantees it)
        info = data.players.get(cand.sleeper_id) or {}
        player = Player(
            name_full=cand.name,
            name_first=info.get("first_name"),
            name_last=info.get("last_name"),
            position=cand.position,
            nfl_team=cand.nfl_team,
            sleeper_id=cand.sleeper_id,
            gsis_id=(info.get("gsis_id") or "").strip() or None,
            is_active=True,
        )
        session.add(player)
        session.flush()
        player_ids[cand.sleeper_id] = player.player_id
        prep.stubbed.append(cand.sleeper_id)
    return (
        IdentityMaps(
            owner_by_user=owner_by_user,
            owner_names=owner_names,
            owner_abbrev=owner_abbrev,
            player_ids=player_ids,
            pre_snapshots=snapshots.pre if snapshots else {},
            post_snapshots=snapshots.post if snapshots else {},
        ),
        prep,
    )


@dataclass(slots=True)
class RosterSnapshots:
    pre: WeekSnapshots = field(default_factory=dict)
    post: WeekSnapshots = field(default_factory=dict)


def roster_snapshots_from_archive(
    session: Session, store: RawStore, league_id: str, season: int
) -> RosterSnapshots:
    """Rosters known around each week (S5-D3): each archived ``rosters`` revision
    is assigned to the NFL week Sleeper reported (``/state/nfl``) when it was
    last seen. The newest revision of week N is its pre-games snapshot; the first
    revision of week N+1 is its post-games one."""
    states = session.execute(
        select(SourcePayload.first_fetched_at, SourcePayload.sha256)
        .where(SourcePayload.source == SOURCE, SourcePayload.endpoint == Endpoint.STATE.value)
        .order_by(SourcePayload.first_fetched_at)
    ).all()
    state_weeks: list[tuple[Any, int]] = []
    for first, sha in states:
        body = _json(store, sha)
        if isinstance(body, dict) and str(body.get("season")) == str(season):
            try:
                state_weeks.append((first, int(body["week"])))
            except (KeyError, TypeError, ValueError):
                continue
    revisions = session.execute(
        select(SourcePayload.last_fetched_at, SourcePayload.sha256)
        .where(
            SourcePayload.endpoint == Endpoint.ROSTERS.value,
            SourcePayload.platform_league_id == league_id,
            SourcePayload.http_status == 200,
        )
        .order_by(SourcePayload.last_fetched_at)
    ).all()
    out = RosterSnapshots()
    for seen_at, sha in revisions:
        weeks = [w for at, w in state_weeks if at <= seen_at]
        if not weeks:
            continue
        body = _json(store, sha)
        if not isinstance(body, list):
            continue
        week = weeks[-1]
        teams = {
            int(r["roster_id"]): RosterSnapshot(
                players=frozenset(str(p) for p in (r.get("players") or [])),
                reserve=frozenset(str(p) for p in (r.get("reserve") or [])),
            )
            for r in body
            if isinstance(r, dict) and r.get("roster_id") is not None
        }
        out.pre[week] = teams
        out.post.setdefault(week - 1, teams)
    return out


def nfl_week_from_archive(session: Session, store: RawStore, season: int) -> int | None:
    """The NFL week of the newest archived ``/state/nfl``: the upcoming week in
    the regular season, ``NFL_MAX_WEEK + 1`` once it is over, ``None`` when the
    state is missing, in the preseason or about another season."""
    sha = session.scalar(
        select(SourcePayload.sha256)
        .where(SourcePayload.source == SOURCE, SourcePayload.endpoint == Endpoint.STATE.value)
        .order_by(SourcePayload.last_fetched_at.desc())
        .limit(1)
    )
    body = _json(store, sha) if sha is not None else None
    if not isinstance(body, dict) or str(body.get("season")) != str(season):
        return None
    if body.get("season_type") == "post":
        return NFL_MAX_WEEK + 1
    if body.get("season_type") != "regular":
        return None
    try:
        return int(body["week"]) or None
    except (KeyError, TypeError, ValueError):
        return None


def _json(store: RawStore, sha: str) -> Any:
    try:
        return json.loads(store.get(sha))
    except (ValueError, OSError, gzip.BadGzipFile):
        return None


@dataclass(slots=True)
class SeasonLoad:
    season: int
    result: LoadResult
    prep: PlayerPrep
    status_snapshots: int = 0  # rows written to player_status_snapshots (S7)


def load_league_season(
    session: Session,
    source: SleeperLeagueSource,
    league_id: str,
    *,
    franchise_league_id: str = FRANCHISE_LEAGUE_ID,
    snapshots: RosterSnapshots | None = None,
    directory_revisions: list[tuple[date, dict[str, Any]]] | None = None,
) -> SeasonLoad:
    """Normalize + load one Sleeper league season. The caller commits.

    ``directory_revisions`` (capture date, players directory) feed the status
    snapshots for the league's players (S7)."""
    data = load_league(source, league_id)
    ids, prep = build_identity_maps(
        session, data, league_id=franchise_league_id, snapshots=snapshots
    )
    bundle = normalize(data, ids)
    result = load_season(session, bundle, league_id=franchise_league_id)
    snaps = 0
    if directory_revisions:
        c = store_status_snapshots(session, directory_revisions, player_ids=ids.player_ids)
        snaps = c.rows_added + c.rows_updated
    return SeasonLoad(season=data.season, result=result, prep=prep, status_snapshots=snaps)


__all__ = [
    "FRANCHISE_LEAGUE_ID",
    "PlayerPrep",
    "RosterSnapshots",
    "SeasonLoad",
    "build_identity_maps",
    "load_league_season",
    "nfl_week_from_archive",
    "roster_snapshots_from_archive",
]
