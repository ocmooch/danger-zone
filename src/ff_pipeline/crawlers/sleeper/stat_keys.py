"""Mapping from Sleeper projection keys to the scoring engine's vocabulary.

Sleeper's projection / stats payloads use short codes (``pass_yd``,
``rush_td``) that differ from both nflverse and our engine. This module
projects a Sleeper ``stats`` dict onto the engine's stat keys (documented
in ``docs/05_SCORING_ENGINE.md``) so the scoring engine can score
projections under our league's rules.

Scope: we map every Sleeper key the scoring engine knows how to consume.
Sleeper-specific keys with no engine mapping (e.g. their pre-baked bonus
flags ``bonus_pass_yd_300``) are dropped — the engine derives those
bonuses itself from the underlying ``passing_yards`` value, so we'd be
double-counting if we kept them.
"""

from __future__ import annotations

import math

# Direct 1-to-1 renames: sleeper key → engine stat key.
_RENAMES: dict[str, str] = {
    # Passing
    "pass_yd": "passing_yards",
    "pass_td": "passing_tds",
    "pass_int": "passing_interceptions",
    "pass_2pt": "passing_2pt_conversions",
    # Rushing
    "rush_yd": "rushing_yards",
    "rush_td": "rushing_tds",
    "rush_2pt": "rushing_2pt_conversions",
    # Receiving
    "rec": "receptions",
    "rec_yd": "receiving_yards",
    "rec_td": "receiving_tds",
    "rec_2pt": "receiving_2pt_conversions",
    # Misc offense
    "fum_lost": "fumbles_lost",
    # Kicking
    "xpm": "extra_point_made",
    "xpmiss": "extra_point_missed",
    "fgm_0_19": "field_goal_made_0_19",
    "fgm_20_29": "field_goal_made_20_29",
    "fgm_30_39": "field_goal_made_30_39",
    "fgm_40_49": "field_goal_made_40_49",
}

# First-present: engine key on the left, candidate Sleeper keys right, in
# preference order; the first key present in the payload wins. Sleeper's team
# DEF projections carry the bare keys (``sack``, ``int``, ``fum_rec``,
# ``safe``, ``blk_kick``, ``st_td``); the ``def_``-prefixed spellings are kept
# as fallbacks only. ``def_td`` is Sleeper's total defensive TDs (fumble +
# interception returns), so its parts (``def_fum_td``, ``pass_int_td``) are not
# added on top. ``st_td`` is also the offense return-TD column for players, so
# it and ``def_st_td`` share one engine key without being summed.
_FIRST_OF: dict[str, tuple[str, ...]] = {
    "special_teams_tds": ("st_td", "def_st_td"),
    "sacks": ("sack", "def_sack"),
    "interceptions": ("int", "def_int"),
    "fumbles_recovered": ("fum_rec", "def_fr"),
    "safeties": ("safe", "def_safe"),
    "defensive_tds": ("def_td",),
    "blocked_kicks": ("blk_kick",),
}

# Bracket-gated keys: engine key on the left, Sleeper key right. A single
# value selects one flat-points bracket, so these are emitted only when the
# payload carries them: a defaulted ``0`` would award the shutout /
# under-100-yards bracket to every non-DEF player. Sleeper projects them as
# fractional expectations (``pts_allow: 23.25``) while the league's brackets
# have whole-number bounds with gaps between them (20 / 21, 399 / 400), so the
# value is rounded half-up to a whole number before scoring.
_BRACKETS: dict[str, str] = {
    "points_allowed": "pts_allow",
    "total_yards_allowed": "yds_allow",
}

# Sum-of-columns: engine key on the left, contributing Sleeper keys right.
# Sleeper splits the 50+ field-goal bracket into 50-59 / 60+; the engine
# carries a single combined bucket.
_SUMS: dict[str, tuple[str, ...]] = {
    "field_goal_made_50_plus": ("fgm_50_59", "fgm_60p"),
}


def project_stats(stats: dict[str, object]) -> dict[str, float]:
    """Return ``{engine_stat_key: numeric_value}`` for one Sleeper stats dict.

    Behaves like ``nflverse.stat_keys.project_stats``: missing counting keys
    become zeros (so the JSON payload is shape-stable across players), and any
    unrecognized Sleeper keys are dropped silently — they're either pre-
    baked bonuses we recompute ourselves or stats outside the engine's
    scope (e.g. punter / return-yards depth). Bracket-gated keys are the
    exception: absent unless the payload carries them (see ``_BRACKETS``).
    """

    out: dict[str, float] = {}
    for src, dest in _RENAMES.items():
        out[dest] = _as_float(stats.get(src))
    for dest, srcs in _SUMS.items():
        out[dest] = sum(_as_float(stats.get(s)) for s in srcs)
    for dest, candidates in _FIRST_OF.items():
        present = next((c for c in candidates if stats.get(c) is not None), None)
        out[dest] = _as_float(stats.get(present)) if present is not None else 0.0
    for dest, src in _BRACKETS.items():
        if stats.get(src) is not None:
            out[dest] = float(math.floor(_as_float(stats.get(src)) + 0.5))
    return out


def expected_sleeper_keys() -> frozenset[str]:
    """Every Sleeper key the projection consumes."""

    cols: set[str] = set(_RENAMES)
    for srcs in (*_SUMS.values(), *_FIRST_OF.values()):
        cols.update(srcs)
    cols.update(_BRACKETS.values())
    return frozenset(cols)


def _as_float(value: object) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool):  # bool is an int subclass; treat as 0/1
        return float(value)
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


__all__ = ["expected_sleeper_keys", "project_stats"]
