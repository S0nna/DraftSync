#!/usr/bin/env python3
"""Stream raw match snapshots into typed, match-preserving Parquet partitions."""
from __future__ import annotations

import argparse
import gzip
import json
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

import orjson
import polars as pl
import yaml
from tqdm import tqdm


ROOT = Path(__file__).resolve().parents[1]
PLAYER_SCHEMA = pl.Struct(
    {
        "participant_id": pl.Int64,
        "team_id": pl.Int64,
        "role": pl.String,
        "total_gold": pl.Int64,
        "current_gold": pl.Int64,
        "level": pl.Int64,
        "xp": pl.Int64,
        "minions_killed": pl.Int64,
        "jungle_minions_killed": pl.Int64,
        "kills": pl.Int64,
        "assists": pl.Int64,
        "deaths": pl.Int64,
        "items": pl.List(pl.Int64),
    }
)
EVENT_SCHEMA = pl.Struct(
    {
        "type": pl.String,
        "timestamp": pl.Int64,
        "participant_id": pl.Int64,
        "item_id": pl.Int64,
        "before_id": pl.Int64,
        "after_id": pl.Int64,
        "killer_id": pl.Int64,
        "victim_id": pl.Int64,
        "team_id": pl.Int64,
        "killer_team_id": pl.Int64,
        "monster_type": pl.String,
        "monster_sub_type": pl.String,
        "building_type": pl.String,
        "lane_type": pl.String,
        "assisting_participant_ids": pl.List(pl.Int64),
        "payload_json": pl.String,
    }
)
FRAME_SCHEMA = {
    "match_id": pl.String,
    "patch": pl.String,
    "timestamp_ms": pl.Int64,
    "minute": pl.Float64,
    "blue_win": pl.Boolean,
    "players": pl.List(PLAYER_SCHEMA),
    "events": pl.List(EVENT_SCHEMA),
}


def _settings() -> dict[str, Any]:
    with (ROOT / "config" / "paths.yaml").open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _integer(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _normalize_event(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": event.get("type"),
        "timestamp": _integer(event.get("timestamp")),
        "participant_id": _integer(event.get("participantId")) or None,
        "item_id": _integer(event.get("itemId")) or None,
        "before_id": _integer(event.get("beforeId")) or None,
        "after_id": _integer(event.get("afterId")) or None,
        "killer_id": _integer(event.get("killerId")) or None,
        "victim_id": _integer(event.get("victimId")) or None,
        "team_id": _integer(event.get("teamId")) or None,
        "killer_team_id": _integer(event.get("killerTeamId")) or None,
        "monster_type": event.get("monsterType"),
        "monster_sub_type": event.get("monsterSubType"),
        "building_type": event.get("buildingType"),
        "lane_type": event.get("laneType"),
        "assisting_participant_ids": [
            _integer(value) for value in (event.get("assistingParticipantIds") or [])
        ],
        "payload_json": orjson.dumps(event).decode("utf-8"),
    }


def _load_frames(path: str) -> list[dict[str, Any]]:
    try:
        with gzip.open(path, "rb") as handle:
            frames = []
            for line in handle:
                if not line.strip():
                    continue
                try:
                    frame = orjson.loads(line)
                except orjson.JSONDecodeError:
                    continue
                if isinstance(frame, dict):
                    frames.append(frame)
            return frames
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
        return []


def _process_file(path: str) -> list[dict[str, Any]]:
    frames = _load_frames(path)
    if len(frames) < 5:
        return []
    match_id = frames[0].get("matchId")
    if not match_id or any(frame.get("matchId") != match_id for frame in frames):
        return []

    participants = frames[0].get("participants") or []
    team_by_id: dict[int, int] = {}
    role_by_id: dict[int, str] = {}
    winners: dict[int, set[bool]] = defaultdict(set)
    for participant in participants:
        participant_id = _integer(participant.get("participantId"))
        team_id = _integer(participant.get("teamId"))
        if participant_id and team_id in (100, 200):
            team_by_id[participant_id] = team_id
            role_by_id[participant_id] = str(participant.get("role") or "UNKNOWN").upper()
            if isinstance(participant.get("win"), bool):
                winners[team_id].add(participant["win"])
    blue_results = winners.get(100, set())
    red_results = winners.get(200, set())
    if len(blue_results) != 1 or len(red_results) != 1 or blue_results == red_results:
        return []
    blue_win = blue_results == {True}
    if not team_by_id or set(team_by_id.values()) != {100, 200}:
        return []

    # A Nexus destruction event is terminal; discard it and any later snapshots.
    terminal_index = next(
        (
            index
            for index, frame in enumerate(frames)
            if any(
                event.get("type") == "BUILDING_KILL"
                and "NEXUS" in str(event.get("buildingType", "")).upper()
                for event in frame.get("events", [])
                if isinstance(event, dict)
            )
        ),
        None,
    )
    if terminal_index is not None:
        frames = frames[:terminal_index]
    if len(frames) < 5:
        return []

    inventory: dict[int, Counter[int]] = defaultdict(Counter)
    kills: Counter[int] = Counter()
    assists: Counter[int] = Counter()
    deaths: Counter[int] = Counter()
    rows = []
    for frame in frames:
        timestamp = _integer(frame.get("timestamp"))
        frame_events = [event for event in (frame.get("events") or []) if isinstance(event, dict)]
        normalized_events = [_normalize_event(event) for event in frame_events]
        for event in frame_events:
            event_type = event.get("type")
            participant_id = _integer(event.get("participantId"))
            item_id = _integer(event.get("itemId"))
            if participant_id in team_by_id:
                if event_type == "ITEM_PURCHASED" and item_id > 0:
                    inventory[participant_id][item_id] += 1
                elif event_type in ("ITEM_DESTROYED", "ITEM_SOLD") and item_id > 0:
                    inventory[participant_id][item_id] = max(
                        0, inventory[participant_id][item_id] - 1
                    )
                elif event_type == "ITEM_UNDO":
                    before_id = _integer(event.get("beforeId"))
                    after_id = _integer(event.get("afterId"))
                    if before_id > 0:
                        inventory[participant_id][before_id] = max(
                            0, inventory[participant_id][before_id] - 1
                        )
                    if after_id > 0:
                        inventory[participant_id][after_id] += 1
            if event_type == "CHAMPION_KILL":
                killer_id = _integer(event.get("killerId"))
                victim_id = _integer(event.get("victimId"))
                if killer_id in team_by_id:
                    kills[killer_id] += 1
                if victim_id in team_by_id:
                    deaths[victim_id] += 1
                for assister in event.get("assistingParticipantIds", []):
                    assister_id = _integer(assister)
                    if assister_id in team_by_id:
                        assists[assister_id] += 1

        players_by_id = {
            _integer(player.get("participantId")): player
            for player in (frame.get("players") or [])
            if isinstance(player, dict)
        }
        player_rows = []
        for participant_id, team_id in team_by_id.items():
            player = players_by_id.get(participant_id, {})
            if "items" in player or "inventory" in player:
                raw_items = player.get("items", player.get("inventory", []))
                inventory[participant_id] = Counter(
                    _integer(value.get("itemId") if isinstance(value, dict) else value)
                    for value in raw_items or []
                    if _integer(value.get("itemId") if isinstance(value, dict) else value) > 0
                )
            player_rows.append(
                {
                    "participant_id": participant_id,
                    "team_id": team_id,
                    "role": role_by_id.get(participant_id, "UNKNOWN"),
                    "total_gold": _integer(player.get("totalGold")),
                    "current_gold": _integer(player.get("currentGold")),
                    "level": _integer(player.get("level")),
                    "xp": _integer(player.get("xp")),
                    "minions_killed": _integer(player.get("minionsKilled")),
                    "jungle_minions_killed": _integer(player.get("jungleMinionsKilled")),
                    "kills": kills[participant_id],
                    "assists": assists[participant_id],
                    "deaths": deaths[participant_id],
                    "items": [
                        item_id
                        for item_id, count in sorted(inventory[participant_id].items())
                        for _ in range(count)
                    ],
                }
            )
        try:
            minute = timestamp / 60_000
            rows.append(
                {
                    "match_id": str(match_id),
                    "patch": str(frame.get("patch") or ""),
                    "timestamp_ms": timestamp,
                    "minute": minute,
                    "blue_win": blue_win,
                    "players": player_rows,
                    "events": normalized_events,
                }
            )
        except (TypeError, ValueError):
            continue
    return rows if len(rows) >= 5 else []


def _write_partition(rows: list[dict[str, Any]], output_dir: Path, index: int) -> None:
    frame = pl.DataFrame(rows, schema=FRAME_SCHEMA, orient="row", strict=False)
    frame.write_parquet(
        output_dir / f"part-{index:06d}.parquet",
        compression="zstd",
        statistics=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, help="Process only the first N snapshot files")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--chunk-rows", type=int, default=10_000)
    parser.add_argument("--output-dir")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.chunk_rows < 1:
        parser.error("--chunk-rows must be positive")
    workers = min(4, max(1, args.workers))
    settings = _settings()
    raw_dir = Path(settings["raw_snapshots_dir"]).expanduser()
    output_dir = Path(args.output_dir or settings["interim_dir"]).expanduser()
    files = sorted(raw_dir.glob("*.ndjson.gz"))
    if args.limit is not None:
        files = files[: args.limit]
    if not files:
        raise FileNotFoundError(f"No .ndjson.gz files found under {raw_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    for stale in output_dir.glob("part-*.parquet"):
        stale.unlink()

    buffer: list[dict[str, Any]] = []
    part = 0
    matches_written = 0
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for rows in tqdm(
            pool.map(_process_file, (str(path) for path in files), chunksize=4),
            total=len(files),
            desc="Ingesting matches",
        ):
            if not rows:
                continue
            buffer.extend(rows)
            matches_written += 1
            if len(buffer) >= args.chunk_rows:
                _write_partition(buffer, output_dir, part)
                part += 1
                buffer = []
    if buffer:
        _write_partition(buffer, output_dir, part)
        part += 1
    print(
        f"Processed {len(files)} files; retained {matches_written} matches in "
        f"{part} Parquet partitions under {output_dir}"
    )


if __name__ == "__main__":
    main()
