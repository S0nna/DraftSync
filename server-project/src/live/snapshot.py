"""Normalize Live Client Data without depending on the historical model."""
from __future__ import annotations

import math
from typing import Any


TEAMS = {"ORDER": 100, "CHAOS": 200}
ROLES = {"TOP": "top", "JUNGLE": "jungle", "MIDDLE": "mid", "MID": "mid",
         "BOTTOM": "bot", "BOT": "bot", "UTILITY": "support", "SUPPORT": "support"}


def number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be a non-negative finite number")
    return float(value)


def normalize(payload: dict) -> tuple[float, list[dict], list[dict], str | None, int | None, list[str]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("gameData"), dict):
        raise ValueError("gameData is required")
    seconds = number(payload["gameData"].get("gameTime"), "gameTime")
    raw_players = payload.get("allPlayers")
    if not isinstance(raw_players, list) or not raw_players or len(raw_players) > 20:
        raise ValueError("allPlayers must contain the match players")
    active = payload.get("activePlayer") or {}
    if not isinstance(active, dict):
        raise ValueError("activePlayer must be an object")
    active_name = active.get("riotId") or active.get("summonerName")
    warnings = {
        "The model was calibrated on complete historical frames, not fog-limited live observations.",
        "Live visibility and objective event coverage can be incomplete.",
    }
    players = []
    team_names: dict[str, set[int]] = {}
    active_teams: set[int] = set()
    for index, raw in enumerate(raw_players):
        if not isinstance(raw, dict) or raw.get("team") not in TEAMS:
            raise ValueError("each player must have a recognized team")
        team = TEAMS[raw["team"]]
        identity = raw.get("riotId") or raw.get("summonerName")
        if not isinstance(identity, str) or not identity:
            identity = None
            warnings.add("Some player identities are missing; visibility and item tracking are limited.")
        for key in ("riotId", "summonerName", "riotIdGameName"):
            name = raw.get(key)
            if isinstance(name, str) and name:
                team_names.setdefault(name, set()).add(team)
                if name == active_name:
                    active_teams.add(team)
        scores = raw.get("scores")
        if not isinstance(scores, dict):
            scores = {}
        values = {}
        observed = True
        for field in ("kills", "deaths", "assists", "creepScore"):
            value = scores.get(field)
            if value is None:
                observed = False
                warnings.add(f"Missing scoreboard {field} was replaced with zero.")
                value = 0
            values[field] = number(value, field)
        level = raw.get("level")
        if level is None:
            observed = False
            warnings.add("Missing level was replaced with zero.")
            level = 0
        inventory = raw.get("items")
        inventory_observed = isinstance(inventory, list)
        if not inventory_observed:
            observed = False
            inventory = []
            warnings.add("Missing inventory was replaced with an empty inventory.")
        item_ids = []
        for item in inventory:
            if not isinstance(item, dict) or isinstance(item.get("itemID"), bool) or not isinstance(item.get("itemID"), int):
                raise ValueError("inventory items must contain integer itemID")
            count = item.get("count", 1)
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100:
                raise ValueError("item count must be an integer between 1 and 100")
            item_ids.extend([item["itemID"]] * count)
        dead = raw.get("isDead")
        if not isinstance(dead, bool):
            dead = None
            warnings.add("Some death states are unavailable; base pressure may be incomplete.")
        timer = raw.get("respawnTimer")
        timer = number(timer, "respawnTimer") if timer is not None else None
        players.append({
            "participant_id": index + 1, "team_id": team, "identity": identity,
            "champion": raw.get("championName"), "role": ROLES.get(str(raw.get("position", "")).upper(), "unknown"),
            "inventory_observed": inventory_observed, "observation_complete": observed,
            "level": number(level, "level"), "kills": values["kills"], "deaths": values["deaths"],
            "assists": values["assists"], "minions_killed": values["creepScore"],
            "jungle_minions_killed": 0, "items": item_ids, "is_dead": dead, "respawn_timer": timer,
        })
    if {player["team_id"] for player in players} != {100, 200}:
        raise ValueError("both Blue and Red teams are required")
    if any(sum(player["team_id"] == team for player in players) != 5 for team in (100, 200)):
        warnings.add("Team sizes differ from the model's five-player training data.")
    for role in set(ROLES.values()):
        if [sum(p["team_id"] == team and p["role"] == role for p in players) for team in (100, 200)] != [1, 1]:
            warnings.add(f"Role {role} is missing or ambiguous; role differences are neutral.")
            for player in players:
                if player["role"] == role:
                    player["role"] = "unknown"
    active_team = next(iter(active_teams)) if len(active_teams) == 1 else None
    if active_team is None:
        warnings.add("The active player's team is unknown; enemy visibility cannot be identified.")
    names = {name: next(iter(teams)) for name, teams in team_names.items() if len(teams) == 1}
    block = payload.get("events")
    raw_events = block.get("Events") if isinstance(block, dict) else None
    if not isinstance(raw_events, list):
        raw_events = []
        warnings.add("Missing events were replaced with no objectives.")
    if len(raw_events) > 20000:
        raise ValueError("too many live events")
    events = []
    seen = set()
    result = None
    monsters = {"DragonKill": "DRAGON", "HeraldKill": "RIFTHERALD",
                "HordeKill": "VOIDGRUB", "BaronKill": "BARON_NASHOR"}
    for event in raw_events:
        if not isinstance(event, dict):
            raise ValueError("live events must be objects")
        event_id = event.get("EventID")
        if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id in seen:
            warnings.add("Missing or duplicate event IDs were ignored.")
            continue
        seen.add(event_id)
        kind = event.get("EventName")
        if kind == "GameEnd":
            result = event.get("Result")
            continue
        if kind not in monsters and kind not in ("TurretKilled", "InhibKilled"):
            continue
        event_time = number(event.get("EventTime"), "EventTime")
        if event_time > seconds:
            warnings.add("Future objective events were ignored.")
            continue
        team = names.get(event.get("KillerName"))
        if kind in ("TurretKilled", "InhibKilled"):
            building = str(event.get(kind, ""))
            if "_TOrder_" in building:
                team = 200
            elif "_TChaos_" in building:
                team = 100
        if team is None:
            warnings.add("Some objective events could not be attributed to a team.")
            continue
        normalized = {"killer_team_id": team, "timestamp": int(event_time * 1000)}
        if kind in ("TurretKilled", "InhibKilled"):
            normalized.update(type="BUILDING_KILL", building_type="TOWER" if kind == "TurretKilled" else "INHIBITOR")
        else:
            subtype = str(event.get("DragonType") or "")
            if kind == "DragonKill" and not subtype:
                warnings.add("A dragon event has no type; elder status may be inaccurate.")
            normalized.update(type="ELITE_MONSTER_KILL", monster_type=monsters[kind],
                              monster_sub_type="ELDER_DRAGON" if subtype.lower() == "elder" else subtype)
        events.append(normalized)
    return seconds, players, events, result, active_team, sorted(warnings)
