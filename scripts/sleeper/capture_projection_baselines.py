#!/usr/bin/env python3
"""Save the current week's raw Sleeper and ESPN projections as a dated baseline.

Evidence for the pre-kickoff check (docs/RUNBOOK.md "Projection baselines"): a
projection fetched after a game is only usable if the provider doesn't revise it
with hindsight, and the only way to tell is to compare it with a copy saved before
kickoff. The weekly job fetches projections once, on Wednesday; this is run daily
(Windows task ``dz-projection-baselines``, through ``daily_baselines.sh``) so every
game day of the week has a pre-game copy, including Thursday, Saturday and the odd
Wednesday game.

Each run writes ``<provider>_<season>_w<week>_<UTC stamp>.json.gz`` into
``data/projection_baselines/``: the response body exactly as served, gzipped. It
writes nothing to the DB. The week is Sleeper's ``/state/nfl`` week (it rolls over
at midnight UTC on Wednesday, so a daily run targets the week whose games are
still to come). Outside the regular season it does nothing.

Each provider is fetched on its own, so one outage doesn't lose the other copy.
Exit 0 = every provider saved (or off-season), 1 = at least one failed.

Usage:
    uv run python scripts/sleeper/capture_projection_baselines.py
    uv run python scripts/sleeper/capture_projection_baselines.py --season 2026 --week 13
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT_DIR = ROOT / "data" / "projection_baselines"
STATE_URL = "https://api.sleeper.app/v1/state/nfl"
SLEEPER_URL = "https://api.sleeper.com/projections/nfl/{season}/{week}?season_type=regular"
ESPN_URL = (
    "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}"
    "/segments/0/leaguedefaults/3?view=kona_player_info&scoringPeriodId={week}"
)
# The same filter as the first (2026 W13) baselines, so every file is comparable.
# ESPN ignores `limit` unless a sort is given.
ESPN_FILTER = {"players": {"limit": 1500, "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}}
USER_AGENT = "ff-pipeline/0.1 (+personal use)"
ATTEMPTS = 3


@dataclass(frozen=True)
class Target:
    season: int
    week: int


def target_from_state(state: dict[str, Any]) -> Target | None:
    """The week to capture, from Sleeper's ``/state/nfl``; None outside the regular season."""
    if state.get("season_type") != "regular":
        return None
    week = int(state.get("week") or 0)
    if week < 1:
        return None
    return Target(season=int(state["season"]), week=week)


def baseline_path(out_dir: Path, provider: str, target: Target, now: datetime) -> Path:
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%MZ")
    return out_dir / f"{provider}_{target.season}_w{target.week}_{stamp}.json.gz"


def check_sleeper(body: bytes) -> int:
    rows = json.loads(body)
    if not isinstance(rows, list) or not rows:
        raise ValueError("Sleeper projections: expected a non-empty list")
    return len(rows)


def check_espn(body: bytes) -> int:
    data = json.loads(body)
    players = data.get("players") if isinstance(data, dict) else None
    if not isinstance(players, list) or not players:
        raise ValueError("ESPN projections: expected a non-empty 'players' list")
    return len(players)


def write_gz(path: Path, body: bytes) -> None:
    """Write atomically, so a killed run never leaves a truncated baseline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with gzip.open(tmp, "wb") as fh:
        fh.write(body)
    tmp.replace(path)


def fetch(client: httpx.Client, url: str, headers: dict[str, str] | None = None) -> bytes:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            resp = client.get(url, headers=headers)
            resp.raise_for_status()
            return resp.content
        except httpx.HTTPError:
            if attempt == ATTEMPTS:
                raise
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--season", type=int, help="override the season (needs --week)")
    parser.add_argument("--week", type=int, help="override the week (needs --season)")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args(argv)
    if (args.season is None) != (args.week is None):
        parser.error("--season and --week go together")

    with httpx.Client(
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout=60.0
    ) as client:
        if args.season is not None:
            target: Target | None = Target(args.season, args.week)
        else:
            target = target_from_state(json.loads(fetch(client, STATE_URL)))
        if target is None:
            print("not in the NFL regular season: nothing to capture")
            return 0
        print(f"capturing {target.season} week {target.week} projections")
        jobs = [
            ("sleeper", SLEEPER_URL, None, check_sleeper),
            ("espn", ESPN_URL, {"X-Fantasy-Filter": json.dumps(ESPN_FILTER)}, check_espn),
        ]
        failed = 0
        for provider, url, headers, check in jobs:
            try:
                body = fetch(client, url.format(season=target.season, week=target.week), headers)
                count = check(body)
                path = baseline_path(args.out_dir, provider, target, datetime.now(UTC))
                write_gz(path, body)
                print(f"{provider}: {count} players -> {path.name} ({path.stat().st_size} bytes)")
            except (httpx.HTTPError, ValueError) as exc:
                failed += 1
                print(f"{provider}: FAILED ({type(exc).__name__}: {exc})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
