"""Shared live-observable feature definitions for training and inference."""
from __future__ import annotations

from collections import Counter
from typing import Any

import polars as pl

from ..features import base_stats, objectives


ROLES = ("top", "jungle", "mid", "bot", "support")
WINDOWS = (1, 3, 5)
ITEM_FEATURES = (
    "blue_legendary_count", "red_legendary_count", "legendary_count_diff",
    "blue_legendary_gold", "red_legendary_gold", "legendary_gold_diff",
    "blue_players_legendary_1_3", "red_players_legendary_1_3", "players_legendary_1_3_diff",
    "blue_players_legendary_4_plus", "red_players_legendary_4_plus", "players_legendary_4_plus_diff",
    "component_gold_diff", "total_item_gold_diff", "max_carry_item_gold_diff",
)
OBJECTIVES = tuple(objectives.OUTPUTS)
TRACKED = {"legendary_count_diff": "legendary_diff", "kills_diff": "kills_diff", "tower_diff": "tower_diff"}
FEATURE_COLUMNS = (
    ["minute"]
    + [f"{role}_{stat}_diff" for role in ROLES for stat in ("level", "kills", "assists")]
    + ["level_diff", "kills_diff", "assists_diff"]
    + [f"{role}_cs_diff" for role in ROLES] + ["cs_diff"]
    + list(OBJECTIVES) + list(ITEM_FEATURES)
    + [f"{name}_delta_{window}m" for name in TRACKED.values() for window in WINDOWS]
)


def item_summary(players: list[dict], catalog: dict[str, dict]) -> tuple[dict[str, float], list[dict]]:
    teams = {team: {"legendary_count": 0, "legendary_gold": 0, "component_gold": 0,
                    "players_1_3": 0, "players_4_plus": 0, "max_item_gold": 0} for team in (100, 200)}
    details = []
    for player in players:
        team = player.get("team_id")
        if team not in teams:
            continue
        counts = Counter(int(item_id) for item_id in (player.get("items") or []))
        legendary_count = legendary_gold = component_gold = 0
        unknown = []
        for item_id, count in counts.items():
            item = catalog.get(str(item_id))
            if item is None:
                unknown.append(item_id)
                continue
            if item["legendary"]:
                legendary_count += count
                legendary_gold += item["total_gold"] * count
            else:
                component_gold += item["total_gold"] * count
        total = legendary_gold + component_gold
        team_data = teams[team]
        team_data["legendary_count"] += legendary_count
        team_data["legendary_gold"] += legendary_gold
        team_data["component_gold"] += component_gold
        team_data["players_1_3"] += int(1 <= legendary_count <= 3)
        team_data["players_4_plus"] += int(legendary_count >= 4)
        team_data["max_item_gold"] = max(team_data["max_item_gold"], total)
        details.append({"team_id": team, "role": player.get("role"), "champion": player.get("champion"),
                        "legendary_count": legendary_count, "legendary_gold": legendary_gold,
                        "component_gold": component_gold, "total_item_gold": total, "unknown_item_ids": unknown})
    blue, red = teams[100], teams[200]
    result = {
        "blue_legendary_count": blue["legendary_count"], "red_legendary_count": red["legendary_count"],
        "legendary_count_diff": blue["legendary_count"] - red["legendary_count"],
        "blue_legendary_gold": blue["legendary_gold"], "red_legendary_gold": red["legendary_gold"],
        "legendary_gold_diff": blue["legendary_gold"] - red["legendary_gold"],
        "blue_players_legendary_1_3": blue["players_1_3"], "red_players_legendary_1_3": red["players_1_3"],
        "players_legendary_1_3_diff": blue["players_1_3"] - red["players_1_3"],
        "blue_players_legendary_4_plus": blue["players_4_plus"], "red_players_legendary_4_plus": red["players_4_plus"],
        "players_legendary_4_plus_diff": blue["players_4_plus"] - red["players_4_plus"],
        "component_gold_diff": blue["component_gold"] - red["component_gold"],
        "total_item_gold_diff": (blue["legendary_gold"] + blue["component_gold"]
                                 - red["legendary_gold"] - red["component_gold"]),
        "max_carry_item_gold_diff": blue["max_item_gold"] - red["max_item_gold"],
    }
    return result, details


def rolling_deltas(current: dict, history: list[dict]) -> dict[str, float]:
    result = {}
    for column, output_name in TRACKED.items():
        for window in WINDOWS:
            cutoff = current["minute"] - window + 0.25
            prior = next((row[column] for row in reversed(history) if row["minute"] <= cutoff), None)
            result[f"{output_name}_delta_{window}m"] = (
                float(current[column] - prior) if prior is not None else 0.0
            )
    return result


def build_frame(players: list[dict], events: list[dict], seconds: float,
                history: list[dict], catalog: dict[str, dict]) -> tuple[dict, list[dict]]:
    row = {"match_id": "live", "timestamp_ms": int(seconds * 1000), "minute": seconds / 60,
           "players": players, "events": events}
    stats = base_stats._summary(players)
    items, details = item_summary(players, catalog)
    objectives_row = objectives._rows(pl.DataFrame([row], strict=False))[0]
    current = {"minute": seconds / 60, **stats, **items, **objectives_row}
    values = {**current, **rolling_deltas(current, history)}
    return {name: values[name] for name in FEATURE_COLUMNS}, details
