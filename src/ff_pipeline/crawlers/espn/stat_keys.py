"""Mapping from ESPN fantasy stat ids to the scoring engine's vocabulary.

ESPN's ``kona_player_info`` view keys each stat by a numeric id. These maps
were verified against our own stored stats, not taken from memory: ESPN's
2026 *actuals* (``statSourceId == 0``) were compared with nflverse
``player_stats_raw`` (players and kickers, 4,491 player-weeks) and with the
team-DEF rows (386 team-weeks) for the same player-weeks. Every offense and
kicking id below matched exactly; the DST ids matched in 99%+ of team-weeks,
with the few misses being real source disagreements (e.g. a sack credited
differently), not a wrong id.

Two ESPN facts worth knowing:

* ESPN carries one bucket for field goals made under 40 yards (id ``80``),
  where the engine has three (0-19 / 20-29 / 30-39). It is placed in the
  30-39 key, which is only correct when the season scores all three buckets
  the same; ``fg_under_40_scores_uniformly`` checks that before a kicker row
  is scored (see the gap-fill runner).
* Return TDs are kick-return (``101``) plus punt-return (``102``) TDs, for
  players and team DSTs alike. ESPN's ``105`` is a broader total that, for a
  DST, includes defensive return TDs, so it is not used.

Players and DSTs get disjoint key sets on purpose: the engine treats a stats
dict that carries any DST key as team-defense stats, which changes how
``special_teams_tds`` is scored.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

# ESPN ``defaultPositionId`` of a team defense / special teams entry.
ESPN_DST_POSITION_ID = 16

# Player (offense + kicking) direct renames: ESPN id -> engine key.
_PLAYER_RENAMES: dict[str, str] = {
    "3": "passing_yards",
    "4": "passing_tds",
    "15": "passing_yards_bonus_long_td_40",
    "16": "passing_yards_bonus_long_td_50",
    "19": "passing_2pt_conversions",
    "20": "passing_interceptions",
    "24": "rushing_yards",
    "25": "rushing_tds",
    "26": "rushing_2pt_conversions",
    "35": "rushing_yards_bonus_long_td_40",
    "36": "rushing_yards_bonus_long_td_50",
    "42": "receiving_yards",
    "43": "receiving_tds",
    "44": "receiving_2pt_conversions",
    "45": "receiving_yards_bonus_long_td_40",
    "46": "receiving_yards_bonus_long_td_50",
    "53": "receptions",
    "72": "fumbles_lost",
    "74": "field_goal_made_50_plus",
    "77": "field_goal_made_40_49",
    "80": "field_goal_made_30_39",  # ESPN's single under-40 bucket; see module doc
    "86": "extra_point_made",
}

# DST direct renames.
_DST_RENAMES: dict[str, str] = {
    "94": "defensive_tds",
    "95": "interceptions",
    "96": "fumbles_recovered",
    "97": "blocked_kicks",
    "98": "safeties",
    "99": "sacks",
}

# Bracket-gated DST keys. ESPN projects them as fractional expectations, the
# league's brackets have whole-number bounds with gaps (20 / 21), so the value
# is rounded half-up, as the Sleeper mapping does.
_DST_BRACKETS: dict[str, str] = {
    "points_allowed": "120",
    "total_yards_allowed": "127",
}

# Return TDs: summed (see module doc). Shared by players and DSTs.
_RETURN_TD_IDS: tuple[str, ...] = ("101", "102")

# The engine keys ESPN's under-40 bucket stands in for.
FG_UNDER_40_KEYS: tuple[str, ...] = (
    "field_goal_made_0_19",
    "field_goal_made_20_29",
    "field_goal_made_30_39",
)


def project_stats(stats: Mapping[str, object], *, is_dst: bool) -> dict[str, float]:
    """Return ``{engine_stat_key: value}`` for one ESPN ``stats`` dict.

    Mapped counting keys missing from the payload become zeros (a stable
    shape), unknown ESPN ids are dropped. A DST's bracket keys are emitted only
    when the payload carries them, so a missing value never awards the
    shutout bracket.
    """

    out: dict[str, float] = {}
    if is_dst:
        for src, dest in _DST_RENAMES.items():
            out[dest] = _as_float(stats.get(src))
        for dest, src in _DST_BRACKETS.items():
            if stats.get(src) is not None:
                out[dest] = float(math.floor(_as_float(stats.get(src)) + 0.5))
    else:
        for src, dest in _PLAYER_RENAMES.items():
            out[dest] = _as_float(stats.get(src))
        out["field_goal_made_0_19"] = 0.0
        out["field_goal_made_20_29"] = 0.0
    out["special_teams_tds"] = sum(_as_float(stats.get(i)) for i in _RETURN_TD_IDS)
    return out


def fg_under_40_scores_uniformly(points_by_key: Mapping[str, float]) -> bool:
    """True when the 0-19, 20-29 and 30-39 FG buckets score the same.

    ``points_by_key`` maps each FG-made engine key to its points per kick.
    ESPN's single under-40 count can only be scored correctly then.
    """

    values = {points_by_key.get(k) for k in FG_UNDER_40_KEYS}
    return len(values) == 1 and None not in values


def _as_float(value: object) -> float:
    if value is None:
        return 0.0
    if isinstance(value, int | float):  # bool included: an int subclass
        return float(value)
    try:
        return float(str(value))
    except ValueError:
        return 0.0


__all__ = [
    "ESPN_DST_POSITION_ID",
    "FG_UNDER_40_KEYS",
    "fg_under_40_scores_uniformly",
    "project_stats",
]
