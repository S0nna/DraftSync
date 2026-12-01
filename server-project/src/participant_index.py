"""Build a narrow, disk-backed participant index from match rosters."""
from pathlib import Path

import duckdb


def build_participant_index(connection: duckdb.DuckDBPyConnection, matches: Path, output: Path) -> None:
    connection.execute("""
        COPY (
            SELECT m.match_id, m.game_version, p.participant_id, p.team_id, p.role,
                   p.champion, p.keystone, p.primary_tree, p.secondary_tree, p.sub_runes,
                   p.stat_shards,
                   count(*) OVER (PARTITION BY m.match_id, p.team_id, p.role) = 1 AS role_unique,
                   CASE WHEN p.team_id = 100 THEN m.blue_win ELSE NOT m.blue_win END AS won,
                   CASE WHEN p.team_id = 100 THEN m.gold_diff_15m ELSE -m.gold_diff_15m END AS gold15
            FROM read_parquet(?) m, UNNEST(m.roster) AS players(p)
        ) TO ? (FORMAT PARQUET, COMPRESSION ZSTD)
    """, [str(matches), str(output)])
