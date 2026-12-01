"""Cumulative objective counts and active neutral-buff indicators."""
from __future__ import annotations

from collections import defaultdict

import polars as pl


OUTPUTS = {
    "tower_diff": pl.Float64,
    "inhibitor_diff": pl.Float64,
    "dragon_diff": pl.Float64,
    "soul_diff": pl.Float64,
    "voidgrub_diff": pl.Float64,
    "herald_diff": pl.Float64,
    "baron_active_diff": pl.Float64,
    "elder_active_diff": pl.Float64,
}


def _rows(df: pl.DataFrame) -> list[dict]:
    state_by_match = {}
    result = []
    for row in df.iter_rows(named=True):
        match_id = row["match_id"]
        players = row.get("players") or []
        team_by_id = {player["participant_id"]: player["team_id"] for player in players}
        state = state_by_match.setdefault(
            match_id,
            {
                "towers": defaultdict(int),
                "inhibitors": defaultdict(int),
                "dragons": defaultdict(int),
                "voidgrubs": defaultdict(int),
                "heralds": defaultdict(int),
                "baron": None,
                "elder": None,
            },
        )
        for event in row.get("events") or []:
            event_type = event.get("type")
            killer_id = event.get("killer_id")
            team = event.get("killer_team_id") or team_by_id.get(killer_id)
            if team not in (100, 200):
                continue
            if event_type == "BUILDING_KILL":
                building_type = str(event.get("building_type") or "").upper()
                if "TOWER" in building_type:
                    state["towers"][team] += 1
                elif "INHIBITOR" in building_type:
                    state["inhibitors"][team] += 1
            elif event_type == "ELITE_MONSTER_KILL":
                monster = str(event.get("monster_type") or "").upper()
                subtype = str(event.get("monster_sub_type") or "").upper()
                time = int(event.get("timestamp") or 0)
                if "DRAGON" in monster or "DRAGON" in subtype:
                    if "ELDER" in monster or "ELDER" in subtype:
                        state["elder"] = (team, time)
                    else:
                        state["dragons"][team] += 1
                if "BARON" in monster or "BARON" in subtype:
                    state["baron"] = (team, time)
                if "HERALD" in monster or "HERALD" in subtype:
                    state["heralds"][team] += 1
                if "HORDE" in monster or "VOIDGRUB" in monster or "VOIDGRUB" in subtype:
                    state["voidgrubs"][team] += 1

        timestamp = int(row.get("timestamp_ms") or 0)
        baron_team = (
            state["baron"][0]
            if state["baron"] and timestamp - state["baron"][1] <= 180_000
            else None
        )
        elder_team = (
            state["elder"][0]
            if state["elder"] and timestamp - state["elder"][1] <= 150_000
            else None
        )
        blue_dragons = state["dragons"][100]
        red_dragons = state["dragons"][200]
        result.append(
            {
                "tower_diff": state["towers"][100] - state["towers"][200],
                "inhibitor_diff": state["inhibitors"][100] - state["inhibitors"][200],
                "dragon_diff": blue_dragons - red_dragons,
                "soul_diff": int(blue_dragons >= 4) - int(red_dragons >= 4),
                "voidgrub_diff": state["voidgrubs"][100] - state["voidgrubs"][200],
                "herald_diff": state["heralds"][100] - state["heralds"][200],
                "baron_active_diff": int(baron_team == 100) - int(baron_team == 200),
                "elder_active_diff": int(elder_team == 100) - int(elder_team == 200),
            }
        )
    return result


def extract(df: pl.DataFrame) -> pl.DataFrame:
    if "events" not in df.columns:
        raise ValueError("objectives requires the standardized 'events' column")
    values = _rows(df)
    features = pl.DataFrame(values, schema=OUTPUTS, strict=False)
    return pl.concat([df, features], how="horizontal")
