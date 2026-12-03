#!/usr/bin/env python3
"""One-off repair of a Sleeper-platform season's projections (2026).

Two steps, both refused for any season that isn't on the Sleeper platform:

1. **DEF rows.** The Sleeper stat-key map used to drop the bare team-DEF keys
   (``sack``, ``int``, ``fum_rec``, ``pts_allow`` ...), so every DEF projection
   scored about 0.7 points and a DEF with no projected defensive TD was dropped
   as hollow. This re-fetches each projected week and writes new rows for
   DEF-position players only. Other players' rows are left alone, so no real
   pre-game capture of theirs is superseded (readers take the newest
   ``fetched_at`` per player-week). The raw keys were never stored, so the
   re-fetch is the only way back; a played week yields Sleeper's post-game
   snapshot, the same provenance as the season's other retroactive fetches.
2. **Stale preseason rows.** Rows fetched before ``--preseason-cutoff`` (a June
   preseason fetch, unscored) are deleted: for players Sleeper blanked after
   the game, the June row is otherwise what readers show. An empty projection
   is preferred to one that stale. A decision for this season, not a rule.

Usage:
    uv run python scripts/archive/repair_sleeper_season_projections.py --season 2026 --dry-run
    uv run python scripts/archive/repair_sleeper_season_projections.py --season 2026
    uv run python scripts/archive/repair_sleeper_season_projections.py --season 2026 --db sqlite:///copy.db
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def main() -> None:
    parser = argparse.ArgumentParser(description="Repair a Sleeper season's projections.")
    parser.add_argument("--season", type=int, required=True)
    parser.add_argument("--db", type=str, default=None, help="DATABASE_URL override")
    parser.add_argument(
        "--preseason-cutoff",
        type=str,
        default=None,
        help="Delete rows fetched before this UTC date (default: <season>-09-01)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report, but do not write")
    args = parser.parse_args()

    from sqlalchemy import delete, func, select
    from sqlalchemy.orm import Session

    from ff_pipeline.crawlers.sleeper.client import LiveSleeperSource
    from ff_pipeline.crawlers.sleeper.endpoints import SleeperClient
    from ff_pipeline.crawlers.sleeper.runner import (
        _build_sleeper_to_player_id_map,
        _load_scoring_rules,
        _upsert_projections,
        is_sleeper_platform_season,
    )
    from ff_pipeline.repository.database import create_app_engine
    from ff_pipeline.repository.models import Player, Projection
    from ff_pipeline.settings import get_settings

    settings = get_settings()
    league_id = settings.nfl_league_id
    year = args.season
    cutoff = datetime.fromisoformat(args.preseason_cutoff or f"{year}-09-01").replace(tzinfo=UTC)
    engine = create_app_engine(args.db or settings.database_url)

    with Session(engine) as session:
        if not is_sleeper_platform_season(session, league_id=league_id, year=year):
            sys.exit(f"refused: {year} is not a Sleeper-platform season")

        # --- Step 1: DEF rows -------------------------------------------------
        weeks = [
            int(w)
            for (w,) in session.execute(
                select(Projection.week)
                .where(Projection.season_year == year)
                .distinct()
                .order_by(Projection.week)
            )
        ]
        def_ids = set(
            session.execute(select(Player.player_id).where(Player.position == "DEF")).scalars()
        )
        sid_map = _build_sleeper_to_player_id_map(session)
        rules = _load_scoring_rules(session, league_id=league_id, year=year)
        if rules is None or not rules.rules:
            sys.exit(f"refused: no scoring rules for {year}")

        with LiveSleeperSource() as live:
            client = SleeperClient(live)
            for week in weeks:
                rows = [
                    p
                    for p in client.projections(year, week)
                    if sid_map.get(p.sleeper_id) in def_ids
                ]
                if args.dry_run:
                    print(f"W{week}: {len(rows)} DEF projections fetched (dry-run, not written)")
                    continue
                counts, _ = _upsert_projections(
                    session, rows, sleeper_to_player_id=sid_map, scoring_rules=rules
                )
                session.commit()
                print(f"W{week}: {counts.rows_added} DEF rows written")

        # --- Step 2: stale preseason rows ------------------------------------
        stale = delete(Projection).where(
            Projection.season_year == year, Projection.fetched_at < cutoff
        )
        n_stale = int(
            session.execute(
                select(func.count(Projection.projection_id)).where(
                    Projection.season_year == year, Projection.fetched_at < cutoff
                )
            ).scalar_one()
        )
        if args.dry_run:
            print(f"{n_stale} rows fetched before {cutoff:%Y-%m-%d} would be deleted (dry-run)")
        else:
            session.execute(stale)
            session.commit()
            print(f"deleted {n_stale} rows fetched before {cutoff:%Y-%m-%d}")

    engine.dispose()


if __name__ == "__main__":
    main()
