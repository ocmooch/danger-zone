"""Sleeper league payloads → canonical DTOs (S5). Pure: no DB access, no writes.

Inputs are the archived payloads of one season (``ArchivedLeague``) plus the
identity maps S4 established (Sleeper user → owner, Sleeper player → player).
Mapping rules: ``docs/sleeper/04_SLEEPER_FIELD_MAPPING.md`` §2-§6 and
``docs/plans/S5-canonical-loader.md`` §2 (decisions S5-D2..D7).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from ff_pipeline.canonical.dto import (
    MatchupDTO,
    RosterRowDTO,
    SeasonBundle,
    SeasonDTO,
    TeamDTO,
    TradedPickDTO,
    TxLegDTO,
)
from ff_pipeline.normalizer.sleeper_brackets import derive_postseason
from ff_pipeline.normalizer.slots import reserve_slot, starter_slots

if TYPE_CHECKING:
    from collections.abc import Callable

    from ff_pipeline.crawlers.sleeper_league.archive_view import ArchivedLeague

STATUS = {
    "pre_draft": "pre_draft",
    "drafting": "pre_draft",
    "in_season": "in_progress",
    "complete": "completed",
}
ADD_TYPE = {
    "free_agent": "free_agent_add",
    "waiver": "waiver_add",
    "commissioner": "free_agent_add",
}
LOADED_TX_STATUS = frozenset({"complete", "failed"})
AVATAR_BASE = "https://sleepercdn.com/avatars"
BYE = "Bye"  # the NFL.com roster ``opponent`` value for a bye week
# A week's stats payload names at least this many franchises once its slate is
# played (32 teams, at most 6 on bye); fewer means it is partial or empty.
MIN_FRANCHISES_FOR_BYES = 24


class NormalizeError(ValueError):
    """The payloads cannot be mapped (e.g. a user or player with no identity)."""


@dataclass(frozen=True, slots=True)
class RosterSnapshot:
    """One team in one archived ``rosters`` revision (Sleeper player ids)."""

    players: frozenset[str]
    reserve: frozenset[str]


# week -> roster_id -> snapshot
WeekSnapshots = dict[int, dict[int, RosterSnapshot]]


@dataclass(frozen=True, slots=True)
class IdentityMaps:
    owner_by_user: dict[str, int]  # Sleeper user_id -> owners.owner_id
    owner_names: dict[int, str]  # owner_id -> canonical display name (team-name fallback)
    owner_abbrev: dict[int, str | None]  # owner_id -> latest legacy team_abbrev
    player_ids: dict[str, int]  # Sleeper player id -> players.player_id
    # Archived rosters revisions by the NFL week they were captured in (S5-D3).
    # ``pre`` is the newest of week N (before its games); ``post[N]`` is the first
    # of week N+1. Weeks without a ``pre`` get the bench_or_reserve flag.
    pre_snapshots: WeekSnapshots = field(default_factory=dict)
    post_snapshots: WeekSnapshots = field(default_factory=dict)


def team_key(roster_id: Any) -> str:
    return f"sleeper:roster:{int(roster_id)}"


def normalize(data: ArchivedLeague, ids: IdentityMaps) -> SeasonBundle:
    league = data.league
    settings = league.get("settings") or {}
    season = _season(data, settings)
    bundle = SeasonBundle(season=season)
    rosters = {int(r["roster_id"]): r for r in data.rosters}
    bundle.teams = _teams(data, rosters, ids, season.last_finalized_week)
    bundle.matchups, week_rosters = _matchups(data, season, ids, bundle.warnings)
    _assert_roster_maximum(data, week_rosters)
    bundle.rosters = _draft_rosters(data, ids, bundle.warnings) + week_rosters
    bundle.transactions = _draft_legs(data, ids, bundle.warnings) + _transactions(
        data, ids, bundle.warnings
    )
    _apply_postseason(data, settings, bundle)
    bundle.traded_picks = _traded_picks(data)
    return bundle


def avatar_urls(data: ArchivedLeague) -> list[tuple[str, str]]:
    """``(kind, url)`` for every league / user / team avatar (S7-D8)."""
    out: list[tuple[str, str]] = []
    if data.league.get("avatar"):
        out.append(("league_avatar", f"{AVATAR_BASE}/{data.league['avatar']}"))
    for u in data.users:
        if u.get("avatar"):
            out.append(("owner_avatar", f"{AVATAR_BASE}/{u['avatar']}"))
        team_avatar = str((u.get("metadata") or {}).get("avatar") or "").strip()
        if team_avatar.startswith("http"):
            out.append(("team_avatar", team_avatar))
    return out


# ── postseason (S7) ──────────────────────────────────────────────────────────


def _apply_postseason(data: ArchivedLeague, settings: dict[str, Any], bundle: SeasonBundle) -> None:
    scores = {(m.week, m.team_key): m.team_score for m in bundle.matchups if m.finalized}
    post = derive_postseason(
        winners=data.winners_bracket,
        losers=data.losers_bracket,
        team_key=team_key,
        playoff_week_start=_int(settings.get("playoff_week_start")),
        playoff_round_type=_int(settings.get("playoff_round_type")),
        last_finalized_week=bundle.season.last_finalized_week,
        scores=scores,
    )
    bundle.brackets = post.matches
    bundle.results = post.results
    bundle.warnings.extend(post.warnings)
    flagged: list[MatchupDTO] = []
    for m in bundle.matchups:
        tw = post.team_weeks.get((m.week, m.team_key))
        if tw is None:
            flagged.append(m)
            continue
        extra = dict(m.extra_data)
        if tw["role"] != "game":
            extra["postseason_role"] = tw["role"]
        flagged.append(
            replace(
                m,
                is_playoff=tw["is_playoff"],
                is_consolation=tw["is_consolation"],
                extra_data=extra,
            )
        )
    bundle.matchups = flagged
    bundle.teams = [
        replace(
            t,
            final_rank=post.places.get(t.team_key),
            playoff_finish=post.places.get(t.team_key),
            made_playoffs=post.made_playoffs.get(t.team_key),
        )
        for t in bundle.teams
    ]


def _traded_picks(data: ArchivedLeague) -> list[TradedPickDTO]:
    """Current owners of traded future picks; the latest completed trade that
    moved each pick to its current owner is its source (S7-D6)."""
    PickKey = tuple[int, int, int, int]  # season, round, original roster, new owner
    source: dict[PickKey, tuple[int, str]] = {}
    for t in data.transactions:
        if t.get("type") != "trade" or t.get("status") != "complete":
            continue
        when = _int(t.get("status_updated")) or _int(t.get("created")) or 0
        for p in t.get("draft_picks") or []:
            key = _pick_key(p)
            if key is not None and (key not in source or when >= source[key][0]):
                source[key] = (when, str(t.get("transaction_id")))
    out: list[TradedPickDTO] = []
    for p in data.traded_picks:
        key = _pick_key(p)
        if key is None or key[2] == key[3]:
            continue  # back with its original owner: not a traded pick
        prev = _int(p.get("previous_owner_id"))
        src = source.get(key)
        out.append(
            TradedPickDTO(
                pick_season=key[0],
                round=key[1],
                original_key=team_key(key[2]),
                current_key=team_key(key[3]),
                previous_key=team_key(prev) if prev is not None else None,
                source_transaction_id=src[1] if src else None,
            )
        )
    return out


def _pick_key(p: dict[str, Any]) -> tuple[int, int, int, int] | None:
    vals = [_int(p.get(k)) for k in ("season", "round", "roster_id", "owner_id")]
    if any(v is None for v in vals):
        return None
    season, rnd, orig, owner = (int(v) for v in vals)  # type: ignore[arg-type]
    return (season, rnd, orig, owner)


def _season(data: ArchivedLeague, settings: dict[str, Any]) -> SeasonDTO:
    start = _int(settings.get("start_week")) or 1
    playoff_start = _int(settings.get("playoff_week_start"))
    rounds = {_int(m.get("r")) for m in data.winners_bracket} - {None}
    status = str(data.league.get("status") or "")
    last_scored = _int(settings.get("last_scored_leg")) or 0
    if status == "complete":
        last_scored = max(last_scored, data.weeks)
    return SeasonDTO(
        year=data.season,
        status=STATUS.get(status, "in_progress"),
        regular_season_weeks=(playoff_start - start) if playoff_start else None,
        playoff_weeks=len(rounds) or None,
        platform_league_id=data.league_id,
        platform_draft_id=_str(data.league.get("draft_id")),
        last_finalized_week=last_scored,
        settings_snapshot=_settings_snapshot(data),
    )


def _settings_snapshot(data: ArchivedLeague) -> dict[str, Any]:
    """League settings without the name, avatar or metadata (imported-history ids)."""
    draft = data.draft or {}
    return {
        "settings": data.league.get("settings") or {},
        "roster_positions": data.league.get("roster_positions") or [],
        "scoring_settings": data.league.get("scoring_settings") or {},
        "draft": {
            "type": draft.get("type"),
            "rounds": (draft.get("settings") or {}).get("rounds"),
            "draft_order": draft.get("draft_order"),
            "slot_to_roster_id": draft.get("slot_to_roster_id"),
        },
    }


def _teams(
    data: ArchivedLeague, rosters: dict[int, dict[str, Any]], ids: IdentityMaps, last_scored: int
) -> list[TeamDTO]:
    users = {str(u.get("user_id")): u for u in data.users}
    slot_of_roster = {
        int(rid): int(slot)
        for slot, rid in ((data.draft or {}).get("slot_to_roster_id") or {}).items()
        if rid is not None
    }
    if not slot_of_roster:  # fall back to the round-1 picks: draft_slot -> roster_id
        slot_of_roster = {
            int(p["roster_id"]): int(p["draft_slot"])
            for p in data.draft_picks
            if p.get("round") == 1 and p.get("roster_id") is not None and p.get("draft_slot")
        }
    teams: list[TeamDTO] = []
    used_names: set[str] = set()
    for rid in sorted(rosters):
        r = rosters[rid]
        user_id = _str(r.get("owner_id"))
        if user_id is None or user_id not in ids.owner_by_user:
            raise NormalizeError(
                f"roster {rid}: Sleeper user {user_id} has no owner identity; run `owners map`"
            )
        owner_id = ids.owner_by_user[user_id]
        user = users.get(user_id) or {}
        meta = user.get("metadata") or {}
        # What Sleeper itself shows: the custom team name, else the username
        # (S5-D5 revised 2026-12-09); the canonical owner name only if both are blank.
        name = (meta.get("team_name") or "").strip() or str(user.get("display_name") or "").strip()
        if not name:
            name = f"{ids.owner_names.get(owner_id, f'Owner {owner_id}')}'s Team"
        base, n = name, 2
        while name in used_names:  # keep UNIQUE(season_id, team_name) satisfiable
            name, n = f"{base} ({n})", n + 1
        used_names.add(name)
        s = r.get("settings") or {}
        owner_avatar = f"{AVATAR_BASE}/{user['avatar']}" if user.get("avatar") else None
        team_avatar = str(meta.get("avatar") or "").strip()
        extras: dict[str, Any] = {
            "ppts": _points(s.get("ppts"), s.get("ppts_decimal")),
            "streak": (r.get("metadata") or {}).get("streak"),
            "record_string": (r.get("metadata") or {}).get("record"),
            "waiver_position": _int(s.get("waiver_position")),
            "waiver_budget_used": _int(s.get("waiver_budget_used")),
            "total_moves": _int(s.get("total_moves")),
            "as_of_week": last_scored,
        }
        if r.get("co_owners"):
            extras["co_owner_user_ids"] = [str(x) for x in r["co_owners"]]
        teams.append(
            TeamDTO(
                team_key=team_key(rid),
                owner_id=owner_id,
                team_name=name,
                team_abbrev=ids.owner_abbrev.get(owner_id),
                draft_position=slot_of_roster.get(rid),
                platform_record=(
                    _int(s.get("wins")) or 0,
                    _int(s.get("losses")) or 0,
                    _int(s.get("ties")) or 0,
                    _points(s.get("fpts"), s.get("fpts_decimal")),
                    _points(s.get("fpts_against"), s.get("fpts_against_decimal")),
                ),
                division=_str(s.get("division")),
                extra_data=extras,
                # Sleeper shows the user avatar for a team with none of its own.
                team_avatar_url=team_avatar if team_avatar.startswith("http") else owner_avatar,
                owner_avatar_url=owner_avatar,
            )
        )
    return teams


# ── matchups + weekly rosters ────────────────────────────────────────────────


def _matchups(
    data: ArchivedLeague, season: SeasonDTO, ids: IdentityMaps, warnings: list[str]
) -> tuple[list[MatchupDTO], list[RosterRowDTO]]:
    positions = data.league.get("roster_positions") or []
    slots = starter_slots(positions)
    by_week = data.matchups_by_week
    matchups: list[MatchupDTO] = []
    rows: list[RosterRowDTO] = []
    for week, entries in sorted(by_week.items()):
        finalized = week <= season.last_finalized_week
        pairs: dict[int, list[dict[str, Any]]] = {}
        for m in entries:
            if m.get("matchup_id") is not None:
                pairs.setdefault(int(m["matchup_id"]), []).append(m)
        departed = _departed(data, _week_cutoff(data, week))
        opponent_for = _opponent_resolver(data, week) if finalized else _no_opponent
        churned = 0
        week_rows: list[RosterRowDTO] = []
        for m in entries:
            rid = int(m["roster_id"])
            opp = None
            if m.get("matchup_id") is not None:
                others = [o for o in pairs[int(m["matchup_id"])] if int(o["roster_id"]) != rid]
                opp = others[0] if others else None
            score = _score(m)
            opp_score = _score(opp) if opp else None
            extra: dict[str, Any] = {
                "points_official": _float(m.get("points")),
                "finalized": finalized,
                "sleeper_matchup_id": m.get("matchup_id"),
            }
            if m.get("custom_points") is not None:
                extra["custom_points"] = _float(m["custom_points"])
            matchups.append(
                MatchupDTO(
                    week=week,
                    team_key=team_key(rid),
                    opponent_key=team_key(opp["roster_id"]) if opp else None,
                    team_score=score,
                    opponent_score=opp_score,
                    finalized=finalized,
                    platform_matchup_key=(
                        f"sleeper:{data.league_id}:{week}:{m['matchup_id']}"
                        if m.get("matchup_id") is not None
                        else None
                    ),
                    extra_data=extra,
                )
            )
            gone = departed.get(rid, frozenset())
            starters = {str(s) for s in (m.get("starters") or [])}
            churned += len({str(p) for p in (m.get("players") or [])} & gone - starters)
            week_rows.extend(
                _week_rows(m, week, rid, slots, finalized, gone, ids, warnings, opponent_for)
            )
        # A player started for one team and benched by another (moved after the
        # game) keeps the starting row: team_rosters holds one row per player-week.
        started = {r.player_id for r in week_rows if r.is_starter}
        kept = [r for r in week_rows if r.is_starter or r.player_id not in started]
        rows.extend(kept)
        if churned:
            warnings.append(f"week {week}: {churned} mid-week churn rows excluded")
        if len(kept) < len(week_rows):
            warnings.append(
                f"week {week}: {len(week_rows) - len(kept)} bench rows excluded "
                "(player started for another team)"
            )
    return matchups, rows


def _no_opponent(_sid: str) -> str | None:
    return None


def _opponent_resolver(data: ArchivedLeague, week: int) -> Callable[[str], str | None]:
    """Sleeper player id -> the week's NFL opponent, ``"Bye"``, or ``None`` (unknown).

    Mirrors the NFL.com roster ``opponent`` field so consumers can tell a bye
    from a did-not-play. The player's team is the one on their stat line that
    week, else their current Sleeper team (a DEF id is its team code). A bye is
    only inferred when the week's stats payload covers a full slate: an empty or
    partial payload (not captured yet, games still to play) says nothing.
    """
    games = data.nfl_games.get(week)
    if games is None or len(games.opponent_of) < MIN_FRANCHISES_FOR_BYES:
        return _no_opponent

    def resolve(sid: str) -> str | None:
        team = games.player_team.get(sid)
        if team is None:
            team = str((data.players.get(sid) or {}).get("team") or "").strip().upper() or None
        if team is None:
            return None  # free agent / unknown team: no claim either way
        return games.opponent_of.get(team, BYE)

    return resolve


def _week_cutoff(data: ArchivedLeague, week: int) -> datetime:
    """When week ``week``'s rosters are final: 04:00 UTC on the Wednesday after
    it, ahead of the waiver run Sleeper still tags with that leg."""
    if data.season_start is not None:
        start = data.season_start
    else:  # the Wednesday after Labor Day (first Monday of September)
        sep1 = date(data.season, 9, 1)
        start = sep1 + timedelta(days=(7 - sep1.weekday()) % 7 + 2)
    return datetime.combine(start + timedelta(weeks=week), time(4), tzinfo=UTC)


def _departed(data: ArchivedLeague, cutoff: datetime) -> dict[int, frozenset[str]]:
    """roster_id -> players the transaction log shows were not on the team at
    ``cutoff``: the latest move up to then took them off, or their first move is
    a later add. A player with no moves for a team is never listed."""
    moves: list[tuple[datetime, int, str, bool]] = []  # when, roster, player, is_add
    for p in data.draft_picks:
        if p.get("roster_id") is not None and p.get("player_id"):
            moves.append(
                (datetime.min.replace(tzinfo=UTC), int(p["roster_id"]), str(p["player_id"]), True)
            )
    for t in data.transactions:
        when = _ms(t.get("status_updated")) or _ms(t.get("created"))
        if t.get("status") != "complete" or when is None:
            continue
        for key, is_add in (("drops", False), ("adds", True)):
            for sid, rid in (t.get(key) or {}).items():
                moves.append((when, int(rid), str(sid), is_add))
    held: dict[tuple[int, str], bool] = {}
    for when, rid, sid, is_add in sorted(moves, key=lambda m: m[0]):
        if when <= cutoff:
            held[(rid, sid)] = is_add
        else:
            held.setdefault((rid, sid), not is_add)
    out: dict[int, set[str]] = {}
    for (rid, sid), on_team in held.items():
        if not on_team:
            out.setdefault(rid, set()).add(sid)
    return {rid: frozenset(s) for rid, s in out.items()}


def _assert_roster_maximum(data: ArchivedLeague, rows: list[RosterRowDTO]) -> None:
    positions = data.league.get("roster_positions") or []
    if not positions:
        return
    settings = data.league.get("settings") or {}
    maximum = (
        len(positions)
        + (_int(settings.get("reserve_slots")) or 0)
        + (_int(settings.get("taxi_slots")) or 0)
    )
    counts = Counter((r.week, r.team_key) for r in rows)
    over = [f"week {w} {k}: {n}" for (w, k), n in sorted(counts.items()) if n > maximum]
    if over:
        raise NormalizeError(f"rosters over the {maximum}-player maximum: {'; '.join(over)}")


def _week_rows(
    m: dict[str, Any],
    week: int,
    rid: int,
    slots: list[Any],
    finalized: bool,
    departed: frozenset[str],
    ids: IdentityMaps,
    warnings: list[str],
    opponent_for: Callable[[str], str | None],
) -> list[RosterRowDTO]:
    points = m.get("players_points") or {}
    starters = [str(s) for s in (m.get("starters") or [])]
    rows: list[RosterRowDTO] = []
    seen: set[int] = set()

    def add(sid: str, slot: str, starter: bool, platform_slot: str, **extra: Any) -> None:
        pid = ids.player_ids.get(sid)
        if pid is None:
            warnings.append(f"week {week}: Sleeper player {sid} unresolved; row skipped")
            return
        if pid in seen:
            return
        seen.add(pid)
        if (opponent := opponent_for(sid)) is not None:
            extra.setdefault("opponent", opponent)
        rows.append(
            RosterRowDTO(
                week=week,
                team_key=team_key(rid),
                player_id=pid,
                roster_slot=slot,
                is_starter=starter,
                was_locked_at_kickoff=finalized,
                extra_data={
                    "snapshot_kind": "sleeper_matchup",
                    "platform_slot": platform_slot,
                    "platform_points": _float(points.get(sid)),
                    **extra,
                },
            )
        )

    for slot, sid in zip(slots, starters, strict=False):
        if sid in ("0", ""):
            continue  # empty starting slot (NFL.com skips them too)
        add(sid, slot.roster_slot, True, slot.platform_slot)
    pre_week = ids.pre_snapshots.get(week)
    post_week = ids.post_snapshots.get(week) if finalized else None
    pre = pre_week.get(rid) if pre_week is not None else None
    post = post_week.get(rid) if post_week is not None else None
    for sid in (str(p) for p in (m.get("players") or [])):
        if sid in starters or sid in departed:
            continue
        slot_kind = _bench_kind(sid, pre, post)
        if slot_kind == "RES":
            r = reserve_slot()
            add(sid, r.roster_slot, False, r.platform_slot)
        elif slot_kind == "BN":
            add(sid, "BN", False, "BN")
        else:  # S5-D3: the snapshots can't tell -> honest gap flag
            add(sid, "BN", False, "BN", slot_certainty="bench_or_reserve")
    return rows


def _bench_kind(sid: str, pre: RosterSnapshot | None, post: RosterSnapshot | None) -> str | None:
    """``RES``, ``BN`` or ``None`` (either) for a non-starter, from the roster
    snapshots before and after the week's games."""
    if pre is None:
        return None
    if post is None:
        return "RES" if sid in pre.reserve else "BN"
    if sid in pre.reserve:
        if sid in post.reserve:
            return "RES"
        return None if sid in post.players else "BN"
    if sid in post.reserve:
        return None if sid in pre.players else "RES"
    return "BN"


# ── draft ────────────────────────────────────────────────────────────────────


def _draft_legs(data: ArchivedLeague, ids: IdentityMaps, warnings: list[str]) -> list[TxLegDTO]:
    draft_id = _str((data.draft or {}).get("draft_id")) or _str(data.league.get("draft_id"))
    start = _ms((data.draft or {}).get("start_time"))
    teams = max(1, len(data.rosters))
    legs: list[TxLegDTO] = []
    for p in sorted(data.draft_picks, key=lambda p: int(p.get("pick_no") or 0)):
        pick_no = int(p.get("pick_no") or 0)
        sid = _str(p.get("player_id"))
        pid = ids.player_ids.get(sid) if sid else None
        if pid is None:
            warnings.append(f"draft pick {pick_no}: Sleeper player {sid} unresolved")
            continue
        rnd = int(p.get("round") or 0)
        in_round = pick_no - (rnd - 1) * teams
        legs.append(
            TxLegDTO(
                platform_transaction_id=f"draft:{draft_id}:{pick_no}",
                transaction_type="draft",
                direction="add",
                team_key=team_key(p["roster_id"]),
                player_id=pid,
                executed_at=(start + timedelta(seconds=pick_no)) if start else None,
                effective_week=0,
                status="complete",
                notes=f"Round {rnd}, Pick {in_round} (overall {pick_no})",
                extra_data={"is_keeper": True} if p.get("is_keeper") else None,
            )
        )
    return legs


def _draft_rosters(
    data: ArchivedLeague, ids: IdentityMaps, warnings: list[str]
) -> list[RosterRowDTO]:
    _ = warnings
    rows: list[RosterRowDTO] = []
    for p in data.draft_picks:
        pid = ids.player_ids.get(str(p.get("player_id")))
        if pid is None:
            continue
        rows.append(
            RosterRowDTO(
                week=0,
                team_key=team_key(p["roster_id"]),
                player_id=pid,
                roster_slot="BN",
                is_starter=False,
                was_locked_at_kickoff=False,
                extra_data={"snapshot_kind": "draft", "pick_no": p.get("pick_no")},
            )
        )
    return rows


# ── transactions ─────────────────────────────────────────────────────────────


def _transactions(data: ArchivedLeague, ids: IdentityMaps, warnings: list[str]) -> list[TxLegDTO]:
    legs: list[TxLegDTO] = []
    for t in data.transactions:
        status = str(t.get("status") or "")
        if status not in LOADED_TX_STATUS:
            continue  # pending claims are not facts yet
        tid = str(t["transaction_id"])
        kind = str(t.get("type") or "")
        when = _ms(t.get("status_updated")) or _ms(t.get("created"))
        week = _int(t.get("leg"))
        adds = {str(k): int(v) for k, v in (t.get("adds") or {}).items()}
        drops = {str(k): int(v) for k, v in (t.get("drops") or {}).items()}
        settings = t.get("settings") or {}

        def pid(sid: str, _tid: str = tid) -> int | None:
            p = ids.player_ids.get(sid)
            if p is None:
                warnings.append(f"transaction {_tid}: Sleeper player {sid} unresolved")
            return p

        if kind == "trade":
            legs.extend(_trade_asset_legs(t, tid, when, week, status))
            for sid, to_rid in adds.items():
                from_rid = drops.get(sid)
                p = pid(sid)
                if p is None:
                    continue
                legs.append(
                    TxLegDTO(
                        tid,
                        "trade",
                        "in",
                        team_key(to_rid),
                        p,
                        when,
                        week,
                        status,
                        counterpart_key=team_key(from_rid) if from_rid else None,
                    )
                )
                if from_rid is not None:
                    legs.append(
                        TxLegDTO(
                            tid,
                            "trade",
                            "out",
                            team_key(from_rid),
                            p,
                            when,
                            week,
                            status,
                            counterpart_key=team_key(to_rid),
                        )
                    )
            continue
        add_type = ADD_TYPE.get(kind)
        if add_type is None:
            warnings.append(f"transaction {tid}: unknown type {kind!r}; skipped")
            continue
        extra: dict[str, Any] = {}
        if kind == "waiver" and settings.get("waiver_bid") is not None:
            extra["faab_bid"] = int(settings["waiver_bid"])
        if kind == "commissioner":
            extra["by_commissioner"] = True
        if status == "failed":  # S5-D7: the claim, not its drop, which never happened
            notes = ((t.get("metadata") or {}).get("notes") or "").strip() or None
            if notes:
                extra["failure_reason"] = notes
            if drops:
                extra["intended_drops"] = sorted(drops)
            for sid, rid in adds.items():
                p = pid(sid)
                if p is not None:
                    legs.append(
                        TxLegDTO(
                            tid,
                            add_type,
                            "in",
                            team_key(rid),
                            p,
                            when,
                            week,
                            status,
                            notes=notes,
                            extra_data=dict(extra) or None,
                        )
                    )
            continue
        for sid, rid in adds.items():
            p = pid(sid)
            if p is not None:
                legs.append(
                    TxLegDTO(
                        tid,
                        add_type,
                        "in",
                        team_key(rid),
                        p,
                        when,
                        week,
                        status,
                        extra_data=dict(extra) or None,
                    )
                )
        drop_extra = {"by_commissioner": True} if kind == "commissioner" else None
        for sid, rid in drops.items():
            p = pid(sid)
            if p is not None:
                legs.append(
                    TxLegDTO(
                        tid,
                        "drop",
                        "out",
                        team_key(rid),
                        p,
                        when,
                        week,
                        status,
                        extra_data=drop_extra,
                    )
                )
    return legs


def _trade_asset_legs(
    t: dict[str, Any], tid: str, when: datetime | None, week: int | None, status: str
) -> list[TxLegDTO]:
    """One player-less ``trade`` leg per team that moved picks or FAAB (S7-D5)."""
    picks = t.get("draft_picks") or []
    budget = t.get("waiver_budget") or []
    rids = {int(r) for r in (t.get("roster_ids") or [])}
    rids |= {
        int(p[k]) for p in picks for k in ("owner_id", "previous_owner_id") if p.get(k) is not None
    }
    rids |= {int(b[k]) for b in budget for k in ("sender", "receiver") if b.get(k) is not None}

    def pick(p: dict[str, Any]) -> dict[str, Any]:
        return {
            "season": _int(p.get("season")),
            "round": _int(p.get("round")),
            "original_team_key": team_key(p["roster_id"])
            if p.get("roster_id") is not None
            else None,
        }

    legs: list[TxLegDTO] = []
    for rid in sorted(rids):
        assets = {
            "picks_in": [pick(p) for p in picks if _int(p.get("owner_id")) == rid],
            "picks_out": [pick(p) for p in picks if _int(p.get("previous_owner_id")) == rid],
            "faab_in": sum(
                _int(b.get("amount")) or 0 for b in budget if _int(b.get("receiver")) == rid
            ),
            "faab_out": sum(
                _int(b.get("amount")) or 0 for b in budget if _int(b.get("sender")) == rid
            ),
        }
        if not (
            assets["picks_in"] or assets["picks_out"] or assets["faab_in"] or assets["faab_out"]
        ):
            continue
        others = sorted(rids - {rid})
        legs.append(
            TxLegDTO(
                tid,
                "trade",
                "in",
                team_key(rid),
                None,
                when,
                week,
                status,
                counterpart_key=team_key(others[0]) if len(others) == 1 else None,
                notes="draft picks / FAAB",
                extra_data=assets,
            )
        )
    return legs


# ── helpers ──────────────────────────────────────────────────────────────────


def _score(m: dict[str, Any] | None) -> float | None:
    if m is None:
        return None
    if m.get("custom_points") is not None:
        return _float(m["custom_points"])
    return _float(m.get("points"))


def _points(whole: Any, decimal: Any) -> float:
    return round((_int(whole) or 0) + (_int(decimal) or 0) / 100, 2)


def _ms(v: Any) -> datetime | None:
    n = _int(v)
    return datetime.fromtimestamp(n / 1000, tz=UTC) if n else None


def _int(v: Any) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _float(v: Any) -> float | None:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def _str(v: Any) -> str | None:
    return None if v in (None, "") else str(v)


__all__ = [
    "IdentityMaps",
    "NormalizeError",
    "RosterSnapshot",
    "WeekSnapshots",
    "normalize",
    "team_key",
]
