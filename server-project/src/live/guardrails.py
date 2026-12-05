"""Observable structure and death pressure, without probability overrides."""
from __future__ import annotations

import re


BUILDING = re.compile(r"^(?:Turret|Inhib)_T(Order|Chaos)_L\d+_P\d+_")
NEXUS_TURRET = re.compile(r"^Turret_T(Order|Chaos)_L\d+_P0_")


def assess(payload: dict, players: list[dict], seconds: float, frame: dict,
           item_details: list[dict], visibility: dict, config: dict) -> dict:
    block = payload.get("events")
    events = block.get("Events") if isinstance(block, dict) else None
    incomplete = not isinstance(events, list)
    if not isinstance(events, list):
        events = []
    structures = {100: {"nexus_turrets_destroyed": {}, "inhibitors_down": {}},
                  200: {"nexus_turrets_destroyed": {}, "inhibitors_down": {}}}
    seen = set()
    for event in events:
        if not isinstance(event, dict):
            continue
        event_id = event.get("EventID")
        if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id in seen:
            continue
        seen.add(event_id)
        kind = event.get("EventName")
        if kind not in ("TurretKilled", "InhibKilled", "InhibRespawned"):
            continue
        name = event.get(kind)
        timestamp = event.get("EventTime")
        if (not isinstance(name, str) or isinstance(timestamp, bool) or
                not isinstance(timestamp, (int, float)) or not 0 <= timestamp <= seconds):
            incomplete = True
            continue
        match = BUILDING.match(name)
        if not match:
            incomplete = True
            continue
        team = 100 if match.group(1) == "Order" else 200
        if kind == "TurretKilled" and NEXUS_TURRET.match(name):
            structures[team]["nexus_turrets_destroyed"][name] = timestamp
        elif kind == "InhibKilled":
            structures[team]["inhibitors_down"][name] = timestamp
        elif kind == "InhibRespawned":
            structures[team]["inhibitors_down"].pop(name, None)
    flags = set()
    teams = {}
    for team in (100, 200):
        state = structures[team]
        inhibitors = sum(seconds - timestamp < config["inhibitor_duration_seconds"]
                         for timestamp in state["inhibitors_down"].values())
        towers = sum(seconds - timestamp < config["nexus_turret_respawn_seconds"]
                     for timestamp in state["nexus_turrets_destroyed"].values())
        defenders = [p for p in players if p["team_id"] == team]
        attackers = [p for p in players if p["team_id"] != team]
        if len(defenders) != 5 or any(p["is_dead"] is None for p in defenders):
            incomplete = True
        dead = sum(p["is_dead"] is True for p in defenders)
        alive = sum(p["is_dead"] is False for p in attackers)
        critical = (towers >= config["critical_nexus_turrets"] and inhibitors >= 1
                    and dead >= config["critical_defenders_dead"] and alive >= config["critical_attackers_alive"])
        if critical:
            flags.add("CRITICAL_BASE_THREAT")
        teams["blue" if team == 100 else "red"] = {
            "nexus_turrets_destroyed": towers, "inhibitors_down": inhibitors,
            "defenders_dead": dead, "attackers_alive": alive,
            "death_timers": [{"champion": p["champion"], "role": p["role"], "respawn_seconds": p["respawn_timer"]}
                             for p in defenders if p["is_dead"] is True],
            "critical": critical,
        }
    if visibility["stale_players"]:
        flags.add("STALE_VISION_WARNING")
    if incomplete:
        flags.add("THREAT_DATA_INCOMPLETE")
    if abs(frame["max_carry_item_gold_diff"]) >= config["carry_item_gold_threshold"]:
        flags.add("CARRY_ITEM_SPIKE")
    if not flags:
        flags.add("NO_CRITICAL_THREAT")
    return {"flags": sorted(flags), "teams": teams,
            "baron_active_diff": frame["baron_active_diff"], "elder_active_diff": frame["elder_active_diff"],
            "item_leaders": sorted(item_details, key=lambda p: p["total_item_gold"], reverse=True)[:3],
            "note": "Structural/death pressure is not proof that attackers are near the nexus; probabilities are not adjusted."}
