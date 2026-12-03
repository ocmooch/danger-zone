"""Bench churn and mid-week IR moves in weekly Sleeper rosters (fake 9000… ids)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

from ff_pipeline.crawlers.sleeper_league.archive_view import ArchivedLeague
from ff_pipeline.normalizer.sleeper_league import (
    IdentityMaps,
    NormalizeError,
    RosterSnapshot,
    normalize,
    team_key,
)

STARTER, KEPT, CHURN, LATE_DROP, TRADED, WAIVED_IN = (f"900{i}" for i in range(1, 7))
ALL = (STARTER, KEPT, CHURN, LATE_DROP, TRADED, WAIVED_IN)
PID = {sid: 100 + i for i, sid in enumerate(ALL)}
MID_WEEK = datetime(2026, 9, 13, 19, tzinfo=UTC)  # Sunday of week 1
WAIVERS = datetime(2026, 9, 16, 7, 16, tzinfo=UTC)  # the Wednesday after, still leg 1


def _tx(
    when: datetime, adds: dict[str, int] | None = None, drops: dict[str, int] | None = None
) -> dict[str, Any]:
    kind = "trade" if adds and drops and set(adds) & set(drops) else "free_agent"
    return {
        "transaction_id": f"9000{int(when.timestamp())}{sorted(adds or drops or {})}",
        "type": kind,
        "status": "complete",
        "status_updated": int(when.timestamp() * 1000),
        "leg": 1,
        "adds": adds,
        "drops": drops,
    }


def _league(
    rosters: dict[int, tuple[list[str], list[str]]],  # roster_id -> (starters, players)
    transactions: list[dict[str, Any]],
    *,
    drafted: dict[str, int] | None = None,
    positions: list[str] | None = None,
) -> ArchivedLeague:
    matchups = [
        {"roster_id": rid, "matchup_id": 1, "points": 10.0, "starters": s, "players": p}
        for rid, (s, p) in rosters.items()
    ]
    return ArchivedLeague(
        league_id="900000000000000001",
        season=2026,
        weeks=1,
        league={
            "status": "in_season",
            "settings": {"last_scored_leg": 1, "reserve_slots": 1},
            "roster_positions": positions or ["QB", "BN", "BN", "BN", "BN"],
        },
        users=[{"user_id": f"90000{rid}"} for rid in rosters],
        rosters=[{"roster_id": rid, "owner_id": f"90000{rid}"} for rid in rosters],
        transactions=transactions,
        draft_picks=[
            {"player_id": sid, "roster_id": rid, "pick_no": n, "round": 1, "draft_slot": rid}
            for n, (sid, rid) in enumerate((drafted or {}).items(), 1)
        ],
        matchups_by_week={1: matchups},
        season_start=date(2026, 9, 9),
    )


def _ids(**kw: Any) -> IdentityMaps:
    return IdentityMaps(
        owner_by_user={f"90000{r}": r for r in (1, 2)},
        owner_names={1: "Owner 1", 2: "Owner 2"},
        owner_abbrev={},
        player_ids=PID,
        **kw,
    )


def _week1(data: ArchivedLeague, **kw: Any) -> dict[tuple[str, int], tuple[str, str | None]]:
    return {
        (r.team_key, r.player_id): (r.roster_slot, r.extra_data.get("slot_certainty"))
        for r in normalize(data, _ids(**kw)).rosters
        if r.week == 1
    }


def test_added_and_dropped_mid_week_is_excluded_and_counted() -> None:
    data = _league(
        {1: ([STARTER], [STARTER, KEPT, CHURN])},
        [_tx(MID_WEEK, adds={CHURN: 1}), _tx(MID_WEEK.replace(hour=23), drops={CHURN: 1})],
    )
    bundle = normalize(data, _ids())
    assert {r.player_id for r in bundle.rosters if r.week == 1} == {PID[STARTER], PID[KEPT]}
    assert "week 1: 1 mid-week churn rows excluded" in bundle.warnings


def test_dropped_on_the_following_wednesday_waivers_is_kept() -> None:
    data = _league(
        {1: ([STARTER], [STARTER, LATE_DROP])},
        [_tx(WAIVERS, drops={LATE_DROP: 1})],
        drafted={LATE_DROP: 1},
    )
    assert (team_key(1), PID[LATE_DROP]) in _week1(data)


def test_added_by_the_following_wednesday_waivers_is_excluded() -> None:
    data = _league({1: ([STARTER], [STARTER, WAIVED_IN])}, [_tx(WAIVERS, adds={WAIVED_IN: 1})])
    assert (team_key(1), PID[WAIVED_IN]) not in _week1(data)


def test_dropped_after_starting_keeps_the_starting_row() -> None:
    data = _league(
        {1: ([STARTER], [STARTER])}, [_tx(MID_WEEK, drops={STARTER: 1})], drafted={STARTER: 1}
    )
    assert _week1(data)[(team_key(1), PID[STARTER])][0] == "QB"


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_traded_mid_week_appears_only_for_the_team_at_cutoff(order: tuple[int, int]) -> None:
    players = {1: ([], [TRADED]), 2: ([], [TRADED])}
    data = _league(
        {rid: players[rid] for rid in order},
        [_tx(MID_WEEK, adds={TRADED: 2}, drops={TRADED: 1})],
        drafted={TRADED: 1},
    )
    assert list(_week1(data)) == [(team_key(2), PID[TRADED])]


@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_starter_row_wins_over_the_new_teams_bench_row(order: tuple[int, int]) -> None:
    players = {1: ([TRADED], [TRADED]), 2: ([], [TRADED])}
    data = _league(
        {rid: players[rid] for rid in order},
        [_tx(MID_WEEK, adds={TRADED: 2}, drops={TRADED: 1})],
        drafted={TRADED: 1},
    )
    bundle = normalize(data, _ids())
    assert [(r.team_key, r.is_starter) for r in bundle.rosters if r.week == 1] == [
        (team_key(1), True)
    ]
    assert any("started for another team" in w for w in bundle.warnings)


def test_roster_over_the_maximum_fails_loudly() -> None:
    data = _league({1: ([STARTER], [STARTER, KEPT, CHURN])}, [], positions=["QB"])
    with pytest.raises(NormalizeError, match="over the 2-player maximum"):
        normalize(data, _ids())


def _snap(players: list[str], reserve: list[str]) -> dict[int, dict[int, RosterSnapshot]]:
    return {1: {1: RosterSnapshot(frozenset(players), frozenset(reserve))}}


GAP = ("BN", "bench_or_reserve")


@pytest.mark.parametrize(
    ("pre", "post", "expected"),
    [
        (([KEPT], [KEPT]), ([KEPT], [KEPT]), ("RES", None)),
        (([KEPT], [KEPT]), ([KEPT], []), GAP),
        (([], []), ([KEPT], [KEPT]), ("RES", None)),
        (([KEPT], []), ([KEPT], [KEPT]), GAP),
        (([KEPT], []), ([KEPT], []), ("BN", None)),
        (([KEPT], [KEPT]), ([], []), ("BN", None)),  # any other case
        (([KEPT], [KEPT]), None, ("RES", None)),  # no post snapshot: as before
        (([KEPT], []), None, ("BN", None)),
        (None, ([KEPT], [KEPT]), GAP),
    ],
)
def test_bench_slot_from_pre_and_post_snapshots(
    pre: tuple[list[str], list[str]] | None,
    post: tuple[list[str], list[str]] | None,
    expected: tuple[str, str | None],
) -> None:
    data = _league({1: ([STARTER], [STARTER, KEPT])}, [])
    rows = _week1(
        data,
        pre_snapshots=_snap(*pre) if pre else {},
        post_snapshots=_snap(*post) if post else {},
    )
    assert rows[(team_key(1), PID[KEPT])] == expected


def test_unfinalized_week_ignores_the_post_snapshot() -> None:
    data = _league({1: ([STARTER], [STARTER, KEPT])}, [])
    data.league["settings"]["last_scored_leg"] = 0
    rows = _week1(data, pre_snapshots=_snap([KEPT], [KEPT]), post_snapshots=_snap([KEPT], []))
    assert rows[(team_key(1), PID[KEPT])] == ("RES", None)
