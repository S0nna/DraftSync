"""Heuristic, reconciled player attribution in blue-win-probability units."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

import polars as pl


ROLE = {"MIDDLE": "mid", "MID": "mid", "BOTTOM": "bot", "BOT": "bot",
        "UTILITY": "support", "SUPPORT": "support", "TOP": "top", "JUNGLE": "jungle"}
STATS = (("total_gold", 500.0), ("xp", 600.0), ("minions_killed", 15.0),
         ("jungle_minions_killed", 15.0), ("level", 1.0))


def indexed_items(match_id: str, processed) -> list[dict]:
    path = processed / "item_wpa_events.parquet"
    if not path.exists():
        return []
    import duckdb

    with duckdb.connect(config={"threads": 2, "memory_limit": "1GB"}) as connection:
        rows = connection.execute(
            "SELECT timestamp_ms, minute, participant_id, item_id, item_name FROM read_parquet(?) WHERE match_id = ?",
            [str(path), match_id],
        )
        return [dict(zip((column[0] for column in rows.description), row)) for row in rows.fetchall()]


def build_player_wpa(scored: pl.DataFrame, roster: list[dict], *, match_id: str,
                     items: list[dict] | None = None, item_names: dict[int, str] | None = None) -> dict:
    """Allocate each observed model swing; all returned player deltas sum to Blue's swing.

    Event and relative role-economy scores are heuristics, not model explanations.
    """
    rows = scored.sort("timestamp_ms").to_dicts()
    if not rows:
        raise ValueError("No scored frames available")
    players = {p["participant_id"]: dict(p) for p in roster if p.get("participant_id") is not None}
    for row in rows:
        for player in row.get("players") or []:
            pid = player.get("participant_id")
            if pid is not None:
                meta = players.setdefault(pid, {"participant_id": pid})
                for key in ("team_id", "role"):
                    if not meta.get(key):
                        meta[key] = player.get(key)
    if len(players) != 10 or any(p.get("team_id") not in (100, 200) for p in players.values()):
        raise ValueError("Player attribution requires ten identified participants with known teams")
    if sum(p["team_id"] == 100 for p in players.values()) != 5:
        raise ValueError("Player attribution requires five participants per team")
    result = {pid: {**meta, "summoner_name": meta.get("summoner_name"), "series": []}
              for pid, meta in sorted(players.items())}
    item_by_frame: dict[int, list[dict]] = defaultdict(list)
    for item in items or []:
        item_by_frame[item["timestamp_ms"]].append(item)
    cumulative = dict.fromkeys(players, 0.0)
    previous: dict[int, dict] = {}
    item_names = item_names or {}

    for index, row in enumerate(rows):
        current = {p["participant_id"]: p for p in row.get("players") or [] if p.get("participant_id") in players}
        event_score = dict.fromkeys(players, 0.0)
        economy_score = dict.fromkeys(players, 0.0)
        involved: dict[int, list[dict]] = {pid: [] for pid in players}
        events = row.get("events") or []
        gold_swing = index > 0 and abs(float(row.get("gold_diff") or 0) -
                                       float(rows[index - 1].get("gold_diff") or 0)) >= 1500

        def credit(pid: Any, weight: float, description: dict) -> None:
            if pid in players:
                sign = 1 if players[pid]["team_id"] == 100 else -1
                event_score[pid] += sign * weight
                involved[pid].append(description)

        for event in events:
            kind = event.get("type")
            if kind not in ("CHAMPION_KILL", "ELITE_MONSTER_KILL", "BUILDING_KILL"):
                continue
            label = (event.get("monster_sub_type") or event.get("monster_type") or
                     event.get("building_type") or kind).replace("_", " ").title()
            description = {"type": kind, "label": label}
            killer, victim = event.get("killer_id"), event.get("victim_id")
            credit(killer, 2.0 if kind == "CHAMPION_KILL" else 3.0, description)
            if kind == "CHAMPION_KILL":
                credit(victim, -2.0, {**description, "label": "Death"})
            for pid in event.get("assisting_participant_ids") or []:
                if pid != killer:
                    credit(pid, 1.0, {**description, "label": f"Assist: {label}"})
            if kind == "BUILDING_KILL":
                lane = str(event.get("lane_type") or "").upper()
                role = {"TOP_LANE": "top", "MID_LANE": "mid", "BOT_LANE": "bot"}.get(lane)
                lost_team = event.get("team_id")
                for pid, meta in players.items():
                    if role and meta["team_id"] == lost_team and ROLE.get(str(meta.get("role") or "").upper()) == role:
                        credit(pid, -1.5, {**description, "label": f"Lost lane structure: {label}"})

        if index:
            for role in set(ROLE.values()):
                blue = [pid for pid, p in players.items() if p["team_id"] == 100 and ROLE.get(str(p.get("role") or "").upper()) == role]
                red = [pid for pid, p in players.items() if p["team_id"] == 200 and ROLE.get(str(p.get("role") or "").upper()) == role]
                if len(blue) != 1 or len(red) != 1:
                    continue
                b, r = blue[0], red[0]
                if not all(pid in current and pid in previous for pid in (b, r)):
                    continue
                for stat, scale in STATS:
                    if any(current[pid].get(stat) is None or previous[pid].get(stat) is None for pid in (b, r)):
                        continue
                    difference = ((current[b][stat] - previous[b][stat]) -
                                  (current[r][stat] - previous[r][stat])) / scale
                    economy_score[b] += difference / 2
                    economy_score[r] += difference / 2

        frame_items = list(item_by_frame.get(row["timestamp_ms"], []))
        existing = {(i["participant_id"], i["item_id"]) for i in frame_items}
        for event in events:
            pid, item_id = event.get("participant_id"), event.get("item_id")
            if event.get("type") == "ITEM_PURCHASED" and item_id in item_names and (pid, item_id) not in existing:
                undone = any(e.get("type") == "ITEM_UNDO" and e.get("participant_id") == pid and
                             e.get("before_id") == item_id for e in events)
                if not undone:
                    frame_items.append({"participant_id": pid, "item_id": item_id, "item_name": item_names[item_id],
                                        "minute": (event.get("timestamp") or row["timestamp_ms"]) / 60000})
        for item in frame_items:
            if item["participant_id"] in involved:
                minute = int(item.get("minute") if item.get("minute") is not None else row["minute"])
                same_minute = [e for e in events
                               if int((e.get("timestamp") or row["timestamp_ms"]) / 60000) == minute]
                kills = sum(e.get("type") == "CHAMPION_KILL" for e in same_minute)
                objective = any(e.get("type") in ("ELITE_MONSTER_KILL", "BUILDING_KILL") for e in same_minute)
                flags = (["fight"] if kills >= 2 else []) + (["objective"] if objective else []) + \
                        (["large_gold_swing"] if gold_swing else [])
                involved[item["participant_id"]].append({
                    "type": "item", "item_id": item["item_id"], "label": item.get("item_name") or f"Item {item['item_id']}",
                    "cooccurrence_flags": flags, "caveat": "Association only; item completion is not causal proof."})

        delta = float(row["wpa_delta"]) if index else 0.0
        scores = {pid: event_score[pid] + economy_score[pid] for pid in players}
        total = sum(abs(v) for v in scores.values())
        fallback = False
        if delta and total == 0:
            # Time/model effects may move probability without observed events or role changes.
            weights = {pid: float(current.get(pid, {}).get("total_gold") or 0) for pid in players}
            total = sum(weights.values())
            if not total:
                raise ValueError(f"No attribution evidence or player gold at minute {row['minute']}")
            fallback = True
        else:
            weights = {pid: abs(score) for pid, score in scores.items()}
        scale = abs(delta) / total if total else 0.0
        residual = delta - sum(scores.values()) * scale
        for pid, meta in players.items():
            event_part = event_score[pid] * scale
            economy_part = economy_score[pid] * scale
            reconciliation = residual * weights[pid] / total if total else 0.0
            value = event_part + economy_part + reconciliation
            cumulative[pid] += value
            result[pid]["series"].append({
                "minute": float(row["minute"]), "timestamp_ms": row["timestamp_ms"],
                "player_wpa_delta": value, "cumulative_player_wpa": cumulative[pid],
                "team_blue_win_prob": float(row["win_prob"]), "team_wpa_delta": delta,
                "breakdown": {"event": event_part, "economy": economy_part,
                              "reconciliation": reconciliation, "fallback_gold_weighting": fallback,
                              "item_context": [e for e in involved[pid] if e["type"] == "item"]},
                "events": involved[pid],
            })
        previous = current

    for pid, player in result.items():
        values = [point["cumulative_player_wpa"] for point in player["series"]]
        player.update(final_cumulative_wpa=cumulative[pid], peak_wpa=max(values), trough_wpa=min(values))
    return {"match_id": match_id, "players": list(result.values()),
            "note": "Blue-probability units: player deltas sum to the Blue swing. Heuristic, not causal; "
                    "reconciliation and gold-weight fallback are not evidence of individual impact."}
