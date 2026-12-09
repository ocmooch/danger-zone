"""ESPN fantasy projections: HTTP fetch, saved-file source and payload parser.

One unauthenticated call to ESPN's public ``kona_player_info`` view returns,
for each player, a ``stats`` list covering every week of the season: actuals
(``statSourceId == 0``) and projections (``statSourceId == 1``), per week
(``statSplitTypeId == 1``), and the previous season's rows under the same
``scoringPeriodId`` (hence the ``seasonId`` filter). So one fetch serves every
past week, and the request's ``scoringPeriodId`` only picks the default view.

ESPN's past-week projections are frozen pre-game values: the daily baselines
showed W1-W12 unchanged between captures a week apart, and they correlate
with ESPN's own actuals at ~0.7, not ~1 as a hindsight-revised value would
(docs/RUNBOOK.md "Projection baselines").

The URL and filter match ``scripts/sleeper/capture_projection_baselines.py``,
so a saved baseline file is a valid input too (``FileEspnSource``).
"""

from __future__ import annotations

import gzip
import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from ff_pipeline.crawlers.espn.stat_keys import ESPN_DST_POSITION_ID

if TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType

ESPN_URL = (
    "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}"
    "/segments/0/leaguedefaults/3?view=kona_player_info&scoringPeriodId={week}"
)
# ESPN ignores ``limit`` unless a sort is given. 1500 by ownership covers
# every rostered player; a player outside it is reported as not found.
ESPN_FILTER = {"players": {"limit": 1500, "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}}
DEFAULT_USER_AGENT = "ff-pipeline/0.1 (+personal use)"
_ATTEMPTS = 3

_STAT_SOURCE_PROJECTED = 1
_STAT_SPLIT_WEEK = 1


class EspnSource(Protocol):
    """Returns the decoded ``kona_player_info`` body for one season."""

    def players(self, season: int, week: int) -> dict[str, Any]: ...


class LiveEspnSource:
    """Production source backed by ``httpx``, with a short retry."""

    def __init__(self, *, timeout: float = 60.0) -> None:
        self._client = httpx.Client(
            headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "application/json"},
            timeout=timeout,
        )

    def __enter__(self) -> LiveEspnSource:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._client.close()

    def players(self, season: int, week: int) -> dict[str, Any]:
        url = ESPN_URL.format(season=season, week=week)
        headers = {"X-Fantasy-Filter": json.dumps(ESPN_FILTER)}
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                resp = self._client.get(url, headers=headers)
                resp.raise_for_status()
                return _as_body(resp.json())
            except httpx.HTTPError:
                if attempt == _ATTEMPTS:
                    raise
                time.sleep(5 * attempt)
        raise AssertionError("unreachable")


@dataclass(frozen=True, slots=True)
class FileEspnSource:
    """Reads a saved response (``.json`` or ``.json.gz``), e.g. a daily baseline."""

    path: Path

    def players(self, season: int, week: int) -> dict[str, Any]:
        _ = (season, week)  # the file is whatever was saved
        raw = self.path.read_bytes()
        if self.path.suffix == ".gz":
            raw = gzip.decompress(raw)
        return _as_body(json.loads(raw))


@dataclass(frozen=True, slots=True)
class EspnProjection:
    """One ESPN weekly projection for one player or team DST."""

    espn_id: str
    pro_team_id: int
    is_dst: bool
    name: str
    season_year: int
    week: int
    stats: dict[str, float]


def parse_projections(body: dict[str, Any], *, season: int) -> list[EspnProjection]:
    """Every weekly projection for ``season`` in a ``kona_player_info`` body."""

    out: list[EspnProjection] = []
    for entry in body.get("players") or []:
        player = entry.get("player") if isinstance(entry, dict) else None
        if not isinstance(player, dict) or player.get("id") is None:
            continue
        for split in player.get("stats") or []:
            if not (
                split.get("seasonId") == season
                and split.get("statSplitTypeId") == _STAT_SPLIT_WEEK
                and split.get("statSourceId") == _STAT_SOURCE_PROJECTED
                and int(split.get("scoringPeriodId") or 0) >= 1
            ):
                continue
            out.append(
                EspnProjection(
                    espn_id=str(player["id"]),
                    pro_team_id=int(player.get("proTeamId") or 0),
                    is_dst=player.get("defaultPositionId") == ESPN_DST_POSITION_ID,
                    name=str(player.get("fullName") or player["id"]),
                    season_year=season,
                    week=int(split["scoringPeriodId"]),
                    stats={str(k): v for k, v in (split.get("stats") or {}).items()},
                )
            )
    return out


def _as_body(data: object) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("players"), list):
        raise ValueError("ESPN projections: expected an object with a 'players' list")
    return data


__all__ = [
    "EspnProjection",
    "EspnSource",
    "FileEspnSource",
    "LiveEspnSource",
    "parse_projections",
]
