# NBA game data in Parquet

From the project root after `make setup`, install the optional DuckDB extra and
run the exporter. It downloads public NBA Stats files published by SportsDataverse
using `curl` and caches the original files under `data/nba/source/`. The second
command can run offline once those files are cached.

```bash
.venv/bin/python -m pip install -e '.[nba]'
.venv/bin/python studies/nba/export.py
```

The default export covers the five seasons ending in 2022 through 2026
(2021–22 through 2025–26). It includes completed regular-season, play-in,
and playoff games plus the NBA Cup finals. `--seasons` accepts season ending
years. For example, `--seasons 2027 --output-dir data/nba-2026-27-snapshot`
exports the published 2026–27 season to date. Use `--output-dir` to choose a
fresh destination for another export. Use `--source-dir` to choose a fresh
cache when you want to fetch updated releases.

To create separate bundles for model training, export the regular season and
playoffs individually.

```bash
.venv/bin/python studies/nba/export.py --season-type regular-season
.venv/bin/python studies/nba/export.py --season-type playoffs
```

Each command writes all four tables and a manifest. The verified 2022–2026
exports cover 6,150 games in `data/nba-2022-2026-regular-season/` and 422 games in
`data/nba-2022-2026-playoffs/`. The combined export also contains the 30 play-in
games and three NBA Cup finals.

Share the four Parquet files and `manifest.json` from `data/nba-2022-2026/`.
The manifest records the source URLs, file hashes, coverage by season, games
missing from any table, and lineup rows with missing, duplicate, or nonpositive
player IDs.

| File | Row | Key |
| --- | --- | --- |
| `games.parquet` | Game date, home and away teams, and final score | `game_id` |
| `team_games.parquet` | Team box score | `game_id`, `team_id` |
| `player_games.parquet` | Player box-score entry, including any DNP entries supplied by the source | `game_id`, `team_id`, `person_id` |
| `lineups.parquet` | Five home and five away player slots for each reconstructed play-by-play row | `game_id`, `order_index` |

Keep `game_id` as text to retain its leading zeros. Lineup player IDs use the
same identifier as `person_id` in the player box score. Order plays within a
game by `order_index`. `action_number` can repeat within a game. The lineup
file carries the period and event order. An analysis that requires the game
clock can use the separately published play-by-play dataset. A pregame model
should build features from games completed before its prediction time.

The 2026-12-22 download produced 6,605 games, 13,210 team rows, 172,615 player
rows, and 3,253,495 lineup rows. All four files cover the same game IDs. Each
game has two team box scores whose points match the schedule. In game
`0022201040`, lineup rows 516 and 517 have an empty fifth away player slot.
Both rows retain the source values.

Sources are the SportsDataverse [NBA Stats pipeline](https://github.com/sportsdataverse/hoopR-nba-stats-data)
and the [schedules](https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/nba_stats_schedules),
[team box scores](https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/nba_stats_team_boxscores),
[player box scores](https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/nba_stats_player_boxscores),
[game lineups](https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/nba_stats_game_lineups),
and [play-by-play](https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/nba_stats_pbp) releases.
