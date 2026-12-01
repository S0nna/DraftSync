"""Legendary inventory features and item-completion extension hooks."""
from __future__ import annotations

import json
from collections import Counter
from functools import lru_cache
from pathlib import Path

import polars as pl


ROOT = Path(__file__).resolve().parents[2]
ITEM_ID_FEATURES: tuple[int, ...] = ()


@lru_cache(maxsize=1)
def _catalog() -> dict[int, dict]:
    path = ROOT / "config" / "legendary_items.json"
    if not path.is_file():
        raise FileNotFoundError(f"Legendary item catalog not found: {path}; run sync_ddragon.py")
    with path.open(encoding="utf-8") as handle:
        return {int(item_id): value for item_id, value in json.load(handle).items()}


def _summary(players: list[dict]) -> dict:
    catalog = _catalog()
    teams = {
        100: {"count": 0, "gold": 0, "players_1_3": 0, "players_4_plus": 0},
        200: {"count": 0, "gold": 0, "players_1_3": 0, "players_4_plus": 0},
    }
    item_counts = {team: Counter() for team in teams}
    for player in players or []:
        team = player.get("team_id")
        if team not in teams:
            continue
        counts = Counter(int(item_id) for item_id in (player.get("items") or []))
        legendary_count = sum(counts[item_id] for item_id in catalog)
        teams[team]["count"] += legendary_count
        teams[team]["gold"] += sum(
            catalog[item_id]["total_gold"] * count
            for item_id, count in counts.items()
            if item_id in catalog
        )
        teams[team]["players_1_3"] += int(1 <= legendary_count <= 3)
        teams[team]["players_4_plus"] += int(legendary_count >= 4)
        item_counts[team].update(
            {item_id: counts[item_id] for item_id in ITEM_ID_FEATURES if counts[item_id]}
        )
    result = {
        "blue_legendary_count": teams[100]["count"],
        "red_legendary_count": teams[200]["count"],
        "legendary_count_diff": teams[100]["count"] - teams[200]["count"],
        "blue_legendary_gold": teams[100]["gold"],
        "red_legendary_gold": teams[200]["gold"],
        "legendary_gold_diff": teams[100]["gold"] - teams[200]["gold"],
        "blue_players_legendary_1_3": teams[100]["players_1_3"],
        "red_players_legendary_1_3": teams[200]["players_1_3"],
        "players_legendary_1_3_diff": teams[100]["players_1_3"] - teams[200]["players_1_3"],
        "blue_players_legendary_4_plus": teams[100]["players_4_plus"],
        "red_players_legendary_4_plus": teams[200]["players_4_plus"],
        "players_legendary_4_plus_diff": teams[100]["players_4_plus"] - teams[200]["players_4_plus"],
    }
    for item_id in ITEM_ID_FEATURES:
        result[f"item_{item_id}_blue_count"] = item_counts[100][item_id]
        result[f"item_{item_id}_red_count"] = item_counts[200][item_id]
        result[f"item_{item_id}_diff"] = item_counts[100][item_id] - item_counts[200][item_id]
    return result


def _completed_items(df: pl.DataFrame) -> list[dict[str, list[int]]]:
    catalog = _catalog()
    previous: dict[tuple[str, int], Counter[int]] = {}
    results = []
    for row in df.iter_rows(named=True):
        match_id = row["match_id"]
        added = {100: [], 200: []}
        for player in row.get("players") or []:
            team = player.get("team_id")
            participant_id = player.get("participant_id")
            if team not in (100, 200) or participant_id is None:
                continue
            key = (match_id, participant_id)
            current = Counter(int(item_id) for item_id in player.get("items") or [])
            earlier = previous.get(key, Counter())
            for item_id in catalog:
                added[team].extend([item_id] * max(0, current[item_id] - earlier[item_id]))
            previous[key] = current
        results.append(
            {
                "new_blue_legendary_item_ids": sorted(added[100]),
                "new_red_legendary_item_ids": sorted(added[200]),
            }
        )
    return results


def extract(df: pl.DataFrame) -> pl.DataFrame:
    if "players" not in df.columns or "match_id" not in df.columns:
        raise ValueError("items requires standardized 'players' and 'match_id' columns")
    result = _summary_frame(df)
    return result


def _summary_frame(df: pl.DataFrame) -> pl.DataFrame:
    catalog = _catalog()
    output_types = {
        "blue_legendary_count": pl.Float64,
        "red_legendary_count": pl.Float64,
        "legendary_count_diff": pl.Float64,
        "blue_legendary_gold": pl.Float64,
        "red_legendary_gold": pl.Float64,
        "legendary_gold_diff": pl.Float64,
        "blue_players_legendary_1_3": pl.Float64,
        "red_players_legendary_1_3": pl.Float64,
        "players_legendary_1_3_diff": pl.Float64,
        "blue_players_legendary_4_plus": pl.Float64,
        "red_players_legendary_4_plus": pl.Float64,
        "players_legendary_4_plus_diff": pl.Float64,
    }
    for item_id in ITEM_ID_FEATURES:
        output_types[f"item_{item_id}_blue_count"] = pl.Float64
        output_types[f"item_{item_id}_red_count"] = pl.Float64
        output_types[f"item_{item_id}_diff"] = pl.Float64
    values = [_summary(row.get("players") or []) for row in df.iter_rows(named=True)]
    stats = pl.DataFrame(values, schema=output_types, strict=False)
    completed = _completed_items(df)
    new_items = pl.DataFrame(
        completed,
        schema={
            "new_blue_legendary_item_ids": pl.List(pl.Int64),
            "new_red_legendary_item_ids": pl.List(pl.Int64),
        },
        strict=False,
    )
    return pl.concat([df, stats, new_items], how="horizontal")
