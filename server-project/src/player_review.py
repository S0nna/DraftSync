"""Observational review of reconciled player WPA intervals."""
from __future__ import annotations

import polars as pl

from . import player_wpa


CAVEAT = ("Heuristic attribution and frame context are observational, not proof of cause or player fault. "
          "Reconciliation and gold-weight fallback are not evidence of individual impact; items are context only.")
ECONOMY = ("total_gold", "xp", "minions_killed", "jungle_minions_killed")


def build_review(scored: pl.DataFrame, attribution: dict, participant_id: int,
                 threshold_pp: float = 1.0) -> dict:
    player = next((p for p in attribution["players"] if p["participant_id"] == participant_id), None)
    if player is None:
        raise LookupError("Player is not present in this match")
    rows = scored.sort("timestamp_ms").to_dicts()
    series = player["series"]
    if len(rows) != len(series) or any(row["timestamp_ms"] != point["timestamp_ms"]
                                       for row, point in zip(rows, series)):
        raise ValueError("Player attribution does not align with match frames")
    roster = {p["participant_id"]: p for p in attribution["players"]}
    role = player_wpa.ROLE.get(str(player.get("role") or "").upper())
    opponents = [p for p in roster.values() if p["team_id"] != player["team_id"] and role
                 and player_wpa.ROLE.get(str(p.get("role") or "").upper()) == role]
    allies = [p for p in roster.values() if p["team_id"] == player["team_id"] and role
              and player_wpa.ROLE.get(str(p.get("role") or "").upper()) == role]
    opponent_id = opponents[0]["participant_id"] if len(opponents) == len(allies) == 1 else None
    sign = 1 if player["team_id"] == 100 else -1
    swings = []
    for i in range(1, len(series)):
        point = series[i]
        delta = sign * point["player_wpa_delta"]
        if delta >= 0 or -delta * 100 < threshold_pp:
            continue
        current = {p["participant_id"]: p for p in rows[i].get("players") or []}
        previous = {p["participant_id"]: p for p in rows[i - 1].get("players") or []}
        relative = {}
        if opponent_id is not None and all(pid in frame for frame in (current, previous)
                                           for pid in (participant_id, opponent_id)):
            for stat in ECONOMY:
                values = [frame[pid].get(stat) for frame in (current, previous)
                          for pid in (participant_id, opponent_id)]
                if all(value is not None for value in values):
                    relative[stat] = (values[0] - values[2]) - (values[1] - values[3])

        events = []
        for event in rows[i].get("events") or []:
            kind = event.get("type")
            if kind not in ("CHAMPION_KILL", "ELITE_MONSTER_KILL", "BUILDING_KILL"):
                continue
            killer, victim = event.get("killer_id"), event.get("victim_id")
            assists = event.get("assisting_participant_ids") or []
            team = event.get("killer_team_id") or roster.get(killer, {}).get("team_id")
            if kind == "BUILDING_KILL" and team not in (100, 200):
                team = {100: 200, 200: 100}.get(event.get("team_id"))
            involved = participant_id in [killer, victim, *assists]
            if kind != "CHAMPION_KILL" and not involved and team != (300 - player["team_id"]):
                continue
            label = (event.get("monster_sub_type") or event.get("monster_type") or
                     event.get("building_type") or kind).replace("_", " ").title()
            events.append({"type": kind, "label": label, "timestamp_ms": event.get("timestamp"),
                           "killer_id": killer, "victim_id": victim, "assister_ids": assists,
                           "killer_team_id": team, "player_involved": involved})

        drivers = []
        if any(e["type"] == "CHAMPION_KILL" and e["victim_id"] == participant_id for e in events):
            drivers.append("Player death recorded")
        if any(e["type"] in ("ELITE_MONSTER_KILL", "BUILDING_KILL") and
               e["killer_team_id"] == 300 - player["team_id"] for e in events):
            drivers.append("Enemy objective or structure recorded")
        if any(value < 0 for value in relative.values()):
            drivers.append("Relative role economy fell in at least one tracked stat")
        if any(e["type"] == "CHAMPION_KILL" and e["victim_id"] != participant_id for e in events):
            drivers.append("Other combat recorded in the frame")
        if not drivers:
            drivers.append("No specific adverse event or role-economy change identified")
        before = sign * series[i - 1]["cumulative_player_wpa"]
        after = sign * point["cumulative_player_wpa"]
        breakdown = point["breakdown"]
        swings.append({
            "timestamp_ms": point["timestamp_ms"], "minute": point["minute"],
            "start_timestamp_ms": series[i - 1]["timestamp_ms"],
            "drop": delta, "before": before, "after": after,
            "drivers": drivers, "summary": "; ".join(drivers) + ".",
            "events": events, "role_opponent_id": opponent_id, "relative_economy_delta": relative,
            "attribution": {"event": sign * breakdown["event"], "economy": sign * breakdown["economy"],
                            "reconciliation": sign * breakdown["reconciliation"],
                            "fallback_gold_weighting": breakdown["fallback_gold_weighting"]},
            "item_context": breakdown["item_context"], "caveat": CAVEAT,
        })
    swings.sort(key=lambda swing: (swing["drop"], swing["timestamp_ms"]))
    return {"match_id": attribution["match_id"], "participant_id": participant_id,
            "threshold_pp": threshold_pp, "swings": swings, "caveat": CAVEAT}
