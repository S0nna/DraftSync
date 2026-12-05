"""Build a read-only rune analytics database from backfill and match indexes."""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from pathlib import Path

import duckdb
import requests

ROOT = Path(__file__).resolve().parents[1]
VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
CDN = "https://ddragon.leagueoflegends.com/cdn"


def build(perks: Path, matches: Path, output: Path, session: requests.Session) -> None:
    for path in (perks, matches):
        if not path.is_file():
            raise FileNotFoundError(f"Required rune input missing: {path}")
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".rune-index-", suffix=".duckdb", dir=output.parent)
    os.close(fd)
    os.unlink(temporary)
    try:
        db = duckdb.connect(temporary, config={"threads": 2, "memory_limit": "1GB"})
        try:
            db.execute("""
                CREATE TABLE players AS
                WITH roster AS (
                    SELECT m.match_id, m.game_version AS patch, m.blue_win, p.*
                    FROM read_parquet(?) m, UNNEST(m.roster) AS r(p)
                ), joined AS (
                    SELECT r.match_id, r.patch, k.participant_id, k.champion_id, k.team_id,
                           k.role, k.primary_style, k.sub_style, k.keystone_id, k.perk_ids,
                           k.stat_perks, (r.blue_win = (k.team_id = 100)) AS won
                    FROM roster r JOIN read_parquet(?) k USING (match_id, participant_id)
                    WHERE r.champion_id = k.champion_id AND r.team_id = k.team_id
                      AND k.role IN ('TOP','JUNGLE','MIDDLE','BOTTOM','UTILITY')
                      AND k.team_id IN (100, 200) AND r.blue_win IS NOT NULL
                      AND regexp_full_match(r.patch, '[0-9]+\\.[0-9]+')
                ), unique_roles AS (
                    SELECT *, count(*) OVER (PARTITION BY match_id, team_id, role) AS role_count
                    FROM joined
                )
                SELECT p.*, CASE WHEN p.role_count = 1 AND e.role_count = 1
                                 THEN e.champion_id END AS enemy_id
                FROM unique_roles p LEFT JOIN unique_roles e
                  ON p.match_id = e.match_id AND p.team_id <> e.team_id AND p.role = e.role
                  AND e.role_count = 1
                ORDER BY p.patch, p.champion_id, p.role
            """, [str(matches), str(perks)])
            db.execute("CREATE INDEX player_cohort ON players(patch, champion_id, role)")
            patches = [row[0] for row in db.execute("SELECT DISTINCT patch FROM players").fetchall()]
            if not patches:
                raise ValueError("No matching indexed participants with valid patch and role")
            response = session.get(VERSIONS_URL, timeout=30)
            response.raise_for_status()
            versions = response.json()
            db.execute("CREATE TABLE metadata (patch VARCHAR PRIMARY KEY, version VARCHAR, champions JSON, runes JSON)")
            for patch in patches:
                version = next((v for v in versions if re.match(r"^" + re.escape(patch) + r"\.", v)), None)
                if version is None:
                    raise ValueError(f"No Data Dragon version for patch {patch}")
                def fetch(name: str):
                    result = session.get(f"{CDN}/{version}/data/en_US/{name}.json", timeout=30)
                    result.raise_for_status()
                    return result.json()
                champions = {item["key"]: {"name": item["name"], "image": item["id"], "tags": item["tags"]}
                             for item in fetch("champion")["data"].values()}
                runes = {}
                for tree in fetch("runesReforged"):
                    runes[str(tree["id"])] = {"name": tree["name"], "icon": tree["icon"], "tree_id": tree["id"]}
                    for slot, data in enumerate(tree["slots"]):
                        for rune in data["runes"]:
                            runes[str(rune["id"])] = {"name": rune["name"], "icon": rune["icon"],
                                                      "slot": slot, "tree_id": tree["id"]}
                if not champions or not runes:
                    raise ValueError(f"Empty Data Dragon metadata for {version}")
                db.execute("INSERT INTO metadata VALUES (?, ?, ?, ?)",
                           [patch, version, json.dumps(champions), json.dumps(runes)])
            db.execute("CHECKPOINT")
        finally:
            db.close()
        os.replace(temporary, output)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--perks", type=Path, default=ROOT / "data/interim/match_perks.parquet")
    parser.add_argument("--matches", type=Path, default=ROOT / "data/processed/matches_index.parquet")
    parser.add_argument("--output", type=Path, default=ROOT / "data/processed/rune_analytics.duckdb")
    args = parser.parse_args()
    build(args.perks, args.matches, args.output, requests.Session())
    print(f"Built {args.output}")


if __name__ == "__main__":
    main()
