"""Build local Parquet tables from SportsDataverse's NBA Stats releases."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import duckdb


RELEASE = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download"
DATASETS = {
    "games": ("schedules", "nba_schedule", "game_id"),
    "team_games": ("team_boxscores", "team_boxscores", "game_id, team_id"),
    "player_games": ("player_boxscores", "player_boxscores", "game_id, team_id, person_id"),
    "lineups": ("game_lineups", "nba_lineups", "game_id, order_index"),
}
GAME_TYPES = {
    "all": "'2', '4', '5', '6'",
    "regular-season": "'2'",
    "playoffs": "'4'",
}
PLAYER_SLOTS = ", ".join(f"{side}_player_{i}" for side in ("home", "away") for i in range(1, 6))


def sha256(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def download(url, path):
    if path.exists():
        return
    print(f"Downloading {path.name}", flush=True)
    with TemporaryDirectory(dir=path.parent) as work:
        partial = Path(work) / path.name
        subprocess.run(
            ["curl", "--fail", "--silent", "--show-error", "--location", "--retry", "2",
             "--max-time", "60", "--output", str(partial), url],
            check=True,
        )
        partial.replace(path)


def export(seasons, source_dir, output_dir, season_type="all"):
    if output_dir.exists():
        raise FileExistsError(f"Choose a new output directory: {output_dir}")
    source_dir.mkdir(parents=True, exist_ok=True)
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    game_filter = f"substr(game_id, 3, 1) IN ({GAME_TYPES[season_type]})"
    manifest = {"season_end_years": seasons, "season_type": season_type, "sources": [], "tables": {}}
    with TemporaryDirectory(dir=output_dir.parent) as work, duckdb.connect() as db:
        staging = Path(work) / "export"
        staging.mkdir()
        for table, (tag, stem, key) in DATASETS.items():
            paths = []
            for year in seasons:
                path = source_dir / f"{stem}_{year}.parquet"
                url = f"{RELEASE}/nba_stats_{tag}/{path.name}"
                download(url, path)
                source = db.read_parquet(str(path))
                invalid = source.filter(
                    f"season IS DISTINCT FROM {year} OR game_id IS NULL "
                    "OR NOT regexp_full_match(game_id, '00[0-9]{8}')"
                )
                if source.limit(1).fetchone() is None or invalid.limit(1).fetchone():
                    raise ValueError(f"Invalid season or NBA game IDs in {path}")
                paths.append(str(path))
                manifest["sources"].append({"url": url, "sha256": sha256(path)})

            source = db.read_parquet(paths, union_by_name=True).filter(game_filter)
            source.create_view("eligible_source", replace=True)
            coverage = {}
            if table == "games":
                rows = source.filter("home_pts IS NOT NULL AND away_pts IS NOT NULL")
            else:
                coverage["game_ids_without_completed_schedule_row"] = [row[0] for row in db.sql(
                    "SELECT DISTINCT game_id FROM eligible_source "
                    "ANTI JOIN games USING (game_id, season) ORDER BY game_id"
                ).fetchall()]
                rows = db.sql("SELECT * FROM eligible_source SEMI JOIN games USING (game_id, season)")

            missing_key = " OR ".join(f"{column} IS NULL" for column in key.split(", "))
            duplicates = rows.aggregate(f"{key}, count(*) AS n").filter("n > 1")
            if rows.filter(missing_key).limit(1).fetchone() or duplicates.limit(1).fetchone():
                raise ValueError(f"Null or duplicate key in {table}: {key}")
            destination = staging / f"{table}.parquet"
            rows.order(key).write_parquet(str(destination), compression="zstd")
            saved = db.read_parquet(str(destination))
            saved.create_view(table)
            if table != "games":
                coverage["completed_games_without_rows"] = [row[0] for row in db.sql(
                    f"SELECT game_id FROM games ANTI JOIN {table} USING (game_id, season) ORDER BY game_id"
                ).fetchall()]
            if table == "lineups":
                invalid_slots = saved.filter(
                    f"list_unique([{PLAYER_SLOTS}]) <> 10 OR list_min([{PLAYER_SLOTS}]) <= 0"
                ).project("game_id, order_index").order(key)
                coverage["rows_with_invalid_player_slots"] = [
                    {"game_id": game_id, "order_index": index}
                    for game_id, index in invalid_slots.fetchall()
                ]
            manifest["tables"][table] = {
                "key": key.split(", "),
                "sha256": sha256(destination),
                "coverage_by_season": [
                    {"season": season, "rows": total, "games": games}
                    for season, total, games in saved.aggregate(
                        "season, count(*), count(DISTINCT game_id)", "season"
                    ).order("season").fetchall()
                ],
                **coverage,
            }

        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        staging.rename(output_dir)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seasons", type=int, nargs="+", default=list(range(2022, 2027)),
                        help="season ending years (2026 means 2025–26)")
    parser.add_argument("--season-type", choices=GAME_TYPES, default="all",
                        help="all includes regular season, playoffs, play-in and NBA Cup finals")
    parser.add_argument("--source-dir", type=Path, default=Path("data/nba/source"))
    parser.add_argument("--output-dir", type=Path, help="new directory for the four exports")
    args = parser.parse_args()
    seasons = sorted(set(args.seasons))
    if any(not 1997 <= year <= 9999 for year in seasons):
        parser.error("use four-digit season ending years from 1997 onward")
    output_name = f"nba-{seasons[0]}-{seasons[-1]}"
    if args.season_type != "all":
        output_name = f"{output_name}-{args.season_type}"
    output_dir = args.output_dir or Path("data") / output_name
    try:
        export(seasons, args.source_dir, output_dir, args.season_type)
    except (OSError, ValueError, subprocess.CalledProcessError, duckdb.Error) as exc:
        parser.exit(1, f"NBA export failed: {exc}\n")
    print(f"Wrote four Parquet files and manifest.json to {output_dir}")


if __name__ == "__main__":
    main()
