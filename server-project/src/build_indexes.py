#!/usr/bin/env python3
"""Build match and legendary-item WPA indexes one Parquet partition at a time."""
from __future__ import annotations

import argparse
import gzip
import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import yaml
from tqdm import tqdm

from predict import MODEL_DIR, score_match_wpa
from participant_index import build_participant_index


ROOT = Path(__file__).resolve().parents[1]
PROCESSED = ROOT / "data" / "processed"
FRAMES = PROCESSED / "frames.parquet"
ROLE_NAMES = {"TOP": "top", "JUNGLE": "jungle", "MIDDLE": "mid", "BOTTOM": "bot", "UTILITY": "support"}
ROSTER_TYPE = pa.list_(pa.struct([
    ("participant_id", pa.int64()), ("team_id", pa.int64()), ("role", pa.string()),
    ("champion_id", pa.int64()), ("champion", pa.string()), ("keystone", pa.string()),
    ("primary_tree", pa.string()), ("secondary_tree", pa.string()),
    ("primary_runes", pa.list_(pa.string())), ("secondary_runes", pa.list_(pa.string())),
    ("sub_runes", pa.list_(pa.string())), ("stat_shards", pa.list_(pa.int64())),
]))
MATCH_SCHEMA = pa.schema([
    ("match_id", pa.string()), ("region", pa.string()), ("game_version", pa.string()),
    ("duration_minutes", pa.float64()), ("blue_win", pa.bool_()),
    ("gold_diff_15m", pa.float64()), ("max_wpa_swing", pa.float64()),
    ("frame_count", pa.int32()), ("source_file", pa.string()),
    ("roster", ROSTER_TYPE),
] + [(f"{team}_{role}{suffix}", pa.string())
     for team in ("blue", "red") for role in ROLE_NAMES.values() for suffix in ("", "_keystone")])
EVENT_SCHEMA = pa.schema([
    ("match_id", pa.string()), ("game_version", pa.string()), ("role", pa.string()),
    ("champion", pa.string()), ("minute", pa.float64()), ("timestamp_ms", pa.int64()),
    ("participant_id", pa.int64()), ("team_id", pa.int64()), ("item_id", pa.int64()),
    ("item_name", pa.string()), ("wpa_delta", pa.float64()),
    ("blue_wpa_delta", pa.float64()), ("blue_win", pa.bool_()), ("purchaser_win", pa.bool_()),
    ("team", pa.string()), ("lane_opponent", pa.string()), ("enemy_champions", pa.list_(pa.string())),
    ("keystone", pa.string()), ("primary_tree", pa.string()), ("secondary_tree", pa.string()),
    ("sub_runes", pa.list_(pa.string())), ("item_slot_order", pa.string()), ("won", pa.int8()),
])


def participant_roster(participants: list[dict], champions: dict, runes: dict) -> list[dict]:
    roster = []
    for participant in participants:
        perks = participant.get("perks") or {}
        if not isinstance(perks, dict):
            perks = {}
        styles = perks.get("styles") or []
        primary = next((s for s in styles if s.get("description") == "primaryStyle"), {})
        secondary = next((s for s in styles if s.get("description") == "subStyle"), {})
        def name(value):
            item = runes.get(str(value))
            return item["name"] if item else None
        primary_ids = [s.get("perk") for s in primary.get("selections", [])]
        secondary_ids = [s.get("perk") for s in secondary.get("selections", [])]
        def names(ids):
            return [name(value) or f"Unknown perk ({value})" for value in ids if value is not None]
        keystone_id = next((value for value in primary_ids if runes.get(str(value), {}).get("is_keystone")),
                           primary_ids[0] if primary_ids else None)
        champion_id = participant.get("championId", participant.get("champion_id"))
        team_id = participant.get("teamId", participant.get("team_id"))
        participant_id = participant.get("participantId", participant.get("participant_id"))
        role = str(participant.get("role") or "UNKNOWN").upper()
        role = {"MID": "MIDDLE", "BOT": "BOTTOM", "ADC": "BOTTOM", "SUPPORT": "UTILITY"}.get(role, role)
        primary_runes = names([value for value in primary_ids if value != keystone_id])
        secondary_runes = names(secondary_ids)
        shards = perks.get("statPerks") or {}
        roster.append({
            "participant_id": participant_id, "team_id": team_id, "role": role,
            "champion_id": int(champion_id) if champion_id is not None else None,
            "champion": champions.get(str(champion_id)) or participant.get("championName"),
            "keystone": (name(keystone_id) or f"Unknown perk ({keystone_id})") if keystone_id is not None else None,
            "primary_tree": name(primary.get("style")),
            "secondary_tree": name(secondary.get("style")),
            "primary_runes": primary_runes, "secondary_runes": secondary_runes,
            "sub_runes": primary_runes + secondary_runes,
            "stat_shards": [v for v in shards.values() if isinstance(v, int)],
        })
    return roster


def read_roster(raw_dir: Path, match_id: str, champions: dict, runes: dict) -> list[dict]:
    path = raw_dir / f"{match_id}.ndjson.gz"
    if path.parent != raw_dir or not path.is_file():
        raise FileNotFoundError(f"Raw snapshot header not found for {match_id}: {path}")
    with gzip.open(path, "rb") as handle:
        for line in handle:
            if line.strip():
                try:
                    header = json.loads(line)
                except json.JSONDecodeError:
                    print(f"Skipping malformed JSON in {path}")
                    continue
                if header.get("matchId") != match_id:
                    raise ValueError(f"Snapshot header has incorrect match ID: {path}")
                participants = header.get("participants") or []
                if not participants:
                    raise ValueError(f"Snapshot header has no participants: {path}")
                return participant_roster(participants, champions, runes)
    raise ValueError(f"Snapshot has no header: {path}")


def build_part(frame: pl.DataFrame, source_file: str, catalog: dict[int, dict],
               rosters: dict[str, list[dict]] | None = None) -> tuple[list[dict], list[dict]]:
    scored = score_match_wpa(frame)
    match_rows: dict[str, dict] = {}
    previous: dict[tuple[str, int], Counter[int]] = {}
    completion_counts: Counter[tuple[str, int]] = Counter()
    rosters = rosters or {}
    roster_players = {match_id: {p["participant_id"]: p for p in players} for match_id, players in rosters.items()}
    events = []
    for row in scored.iter_rows(named=True):
        match_id = row["match_id"]
        minute = float(row["minute"])
        blue_win = row["blue_win"]
        blue_delta = float(row["wpa_delta"])
        if match_id not in match_rows:
            match_rows[match_id] = {
                "match_id": match_id,
                "region": match_id.split("_", 1)[0],
                "game_version": row["patch"],
                "duration_minutes": minute,
                "blue_win": blue_win,
                "gold_diff_15m": None,
                "max_wpa_swing": 0.0,
                "frame_count": 0,
                "source_file": source_file,
                "roster": rosters.get(match_id, []),
            }
            roster = match_rows[match_id]["roster"]
            for team_id, team in ((100, "blue"), (200, "red")):
                for role, name in ROLE_NAMES.items():
                    players = [p for p in roster if p["team_id"] == team_id and p["role"] == role]
                    match_rows[match_id][f"{team}_{name}"] = players[0]["champion"] if len(players) == 1 else None
                    match_rows[match_id][f"{team}_{name}_keystone"] = players[0]["keystone"] if len(players) == 1 else None
        match = match_rows[match_id]
        match["duration_minutes"] = max(match["duration_minutes"], minute)
        match["frame_count"] += 1
        match["max_wpa_swing"] = max(match["max_wpa_swing"], abs(blue_delta))
        if match["gold_diff_15m"] is None and 15 <= minute < 16:
            match["gold_diff_15m"] = row["gold_diff"]
        for player in row["players"] or []:
            participant_id = player["participant_id"]
            team_id = player["team_id"]
            if participant_id is None or team_id not in (100, 200):
                continue
            key = (match_id, participant_id)
            current = Counter(player.get("items") or [])
            earlier = previous.get(key, Counter())
            additions = [item_id for item_id, quantity in (current - earlier).items()
                         if item_id in catalog for _ in range(quantity)]
            player_events = [event for event in (row.get("events") or [])
                             if event.get("participant_id") == participant_id]
            player_events.sort(key=lambda event: event.get("timestamp") or 0)
            purchases = []
            for purchase in player_events:
                item_id = purchase.get("item_id")
                if purchase.get("type") == "ITEM_PURCHASED" and item_id in catalog:
                    purchases.append((item_id, purchase.get("timestamp")))
                elif purchase.get("type") == "ITEM_UNDO" and purchase.get("before_id") in catalog:
                    for index in range(len(purchases) - 1, -1, -1):
                        if purchases[index][0] == purchase["before_id"]:
                            purchases.pop(index)
                            break
            inferred = not player_events and bool(additions)
            if inferred:
                purchases = [(item_id, None) for item_id in additions]
            uncertain_order = inferred and len(purchases) > 1 and completion_counts[key] < 3
            for item_id, purchase_timestamp in purchases:
                item = catalog.get(item_id)
                metadata = roster_players.get(match_id, {}).get(participant_id, {})
                roster = rosters.get(match_id, [])
                opponents = [p for p in roster if p["team_id"] != team_id and p["team_id"] in (100, 200)]
                lane_opponents = [p for p in opponents if p["role"] == metadata.get("role")]
                teammates_in_role = [p for p in roster if p["team_id"] == team_id and p["role"] == metadata.get("role")]
                event = {
                    "match_id": match_id, "game_version": row["patch"],
                    "role": metadata.get("role", player.get("role")), "champion": metadata.get("champion"),
                    "minute": purchase_timestamp / 60000 if purchase_timestamp is not None else minute,
                    "timestamp_ms": row["timestamp_ms"],
                    "participant_id": participant_id, "team_id": team_id,
                    "item_id": item_id, "item_name": item["name"],
                    "wpa_delta": blue_delta if team_id == 100 else -blue_delta,
                    "blue_wpa_delta": blue_delta, "blue_win": blue_win,
                    "purchaser_win": blue_win if team_id == 100 else not blue_win,
                    "team": "blue" if team_id == 100 else "red",
                    "lane_opponent": lane_opponents[0]["champion"] if len(lane_opponents) == len(teammates_in_role) == 1 and metadata.get("role") in ROLE_NAMES else None,
                    "enemy_champions": [p["champion"] for p in opponents if p["champion"] is not None],
                    "keystone": metadata.get("keystone"), "primary_tree": metadata.get("primary_tree"),
                    "secondary_tree": metadata.get("secondary_tree"), "sub_runes": metadata.get("sub_runes", []),
                    "won": int(blue_win if team_id == 100 else not blue_win),
                }
                completion_counts[key] += 1
                event["item_slot_order"] = (str(completion_counts[key]) if completion_counts[key] < 4 else "4+") if not uncertain_order else None
                events.append(event)
            previous[key] = current
    return list(match_rows.values()), events


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit-parts", type=int, help="Build a sample of the first N partitions")
    parser.add_argument("--output-dir", type=Path, default=PROCESSED)
    parser.add_argument("--refresh-metadata", action="store_true", help="Re-read raw snapshot headers instead of cached rosters")
    args = parser.parse_args()
    parts = sorted(FRAMES.glob("part-*.parquet"))
    if args.limit_parts is not None:
        if args.limit_parts < 1:
            parser.error("--limit-parts must be positive")
        if args.output_dir.resolve() == PROCESSED.resolve():
            parser.error("--limit-parts requires a separate --output-dir to protect the full indexes")
        parts = parts[:args.limit_parts]
    if not parts:
        raise FileNotFoundError(f"No processed Parquet partitions found in {FRAMES}")
    model_columns = json.loads((MODEL_DIR / "feature_columns.json").read_text(encoding="utf-8"))
    champions = json.loads((ROOT / "config" / "champions.json").read_text(encoding="utf-8"))
    runes = json.loads((ROOT / "config" / "runes.json").read_text(encoding="utf-8"))
    settings = yaml.safe_load((ROOT / "config" / "paths.yaml").read_text(encoding="utf-8"))
    raw_dir = Path(settings["raw_snapshots_dir"]).expanduser().resolve()
    catalog = {
        int(item_id): value
        for item_id, value in json.loads(
            (MODEL_DIR / "legendary_items.json").read_text(encoding="utf-8")
        ).items()
    }
    columns = list(dict.fromkeys([
        "match_id", "patch", "timestamp_ms", "minute", "blue_win", "players", "events",
        "new_blue_legendary_item_ids", "new_red_legendary_item_ids", "gold_diff", *model_columns,
    ]))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    names = ("matches_index.parquet", "item_wpa_events.parquet", "participants_index.parquet")
    temporary = [args.output_dir / (name + ".tmp") for name in names]
    match_count = event_count = 0
    connection = duckdb.connect(config={"threads": 2, "memory_limit": "1GB"})
    try:
        cache = PROCESSED / "matches_index.parquet"
        use_cache = False
        if cache.is_file() and not args.refresh_metadata:
            columns_in_cache = {row[0] for row in connection.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(cache)]).fetchall()}
            use_cache = {"roster", "source_file"} <= columns_in_cache
        print("Participant metadata: " + ("cached rosters (raw headers for missing matches)" if use_cache else "raw snapshot headers"))
        with ThreadPoolExecutor(max_workers=4) as metadata_pool, \
             pq.ParquetWriter(temporary[0], MATCH_SCHEMA, compression="zstd") as matches_writer, \
             pq.ParquetWriter(temporary[1], EVENT_SCHEMA, compression="zstd") as events_writer:
            for path in tqdm(parts, desc="Indexing partitions", mininterval=2):
                escaped_columns = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
                table = connection.execute(
                    f"SELECT {escaped_columns} FROM read_parquet(?)", [str(path)]
                ).to_arrow_table()
                frame = pl.from_arrow(table)
                rosters = dict(connection.execute(
                    "SELECT match_id, roster FROM read_parquet(?) WHERE source_file = ?", [str(cache), path.name]
                ).fetchall()) if use_cache else {}
                missing = [match_id for match_id in frame["match_id"].unique().to_list() if not rosters.get(match_id)]
                rosters.update(zip(missing, metadata_pool.map(
                    lambda match_id: read_roster(raw_dir, match_id, champions, runes), missing)))
                matches, events = build_part(frame, path.name, catalog, rosters)
                matches_writer.write_table(pa.Table.from_pylist(matches, schema=MATCH_SCHEMA))
                events_writer.write_table(pa.Table.from_pylist(events, schema=EVENT_SCHEMA))
                match_count += len(matches)
                event_count += len(events)
        duplicate = connection.execute(
            "SELECT match_id FROM read_parquet(?) GROUP BY match_id HAVING COUNT(*) > 1 LIMIT 1",
            [str(temporary[0])],
        ).fetchone()
        if duplicate:
            raise ValueError(f"Match spans multiple partitions or appears more than once: {duplicate[0]}")
        build_participant_index(connection, temporary[0], temporary[2])
        for temp_path, name in zip(temporary, names):
            os.replace(temp_path, args.output_dir / name)
    finally:
        connection.close()
        for path in temporary:
            path.unlink(missing_ok=True)
    print(f"Indexed {match_count:,} matches and {event_count:,} legendary completions into {args.output_dir}")


if __name__ == "__main__":
    main()
