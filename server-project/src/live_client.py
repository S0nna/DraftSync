"""Adapt Riot Live Client Data frames to the trained offline feature schema."""
from __future__ import annotations

import json
import hashlib
import math
import os
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import polars as pl
import yaml

from . import explorer_data
from .predict import _artifacts

from features import base_stats, items, objectives, temporal


ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "live.yaml"
LOG = ROOT / "data" / "interim" / "live_sessions.jsonl"
ROLES = {"TOP": "top", "JUNGLE": "jungle", "MIDDLE": "mid", "MID": "mid",
         "BOTTOM": "bot", "BOT": "bot", "UTILITY": "support", "SUPPORT": "support"}
TEAMS = {"ORDER": 100, "CHAOS": 200}


def enabled() -> bool:
    with CONFIG.open(encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict) or not isinstance(config.get("live_win_prob_enabled"), bool):
        raise ValueError("config/live.yaml must contain boolean live_win_prob_enabled")
    return config["live_win_prob_enabled"]


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{label} must be a non-negative finite number")
    return float(value)


def _players(payload: dict, warnings: set[str]) -> tuple[list[dict], dict[str, int], int | None]:
    raw = payload.get("allPlayers")
    if not isinstance(raw, list) or not raw or len(raw) > 20:
        raise ValueError("allPlayers must contain the match players")
    players = []
    names: dict[str, set[int]] = {}
    active = payload.get("activePlayer") or {}
    if not isinstance(active, dict):
        raise ValueError("activePlayer must be an object")
    active_name = active.get("riotId") or active.get("summonerName")
    active_team = None
    for index, player in enumerate(raw):
        if not isinstance(player, dict) or player.get("team") not in TEAMS:
            raise ValueError("each player must have a recognized team")
        team = TEAMS[player["team"]]
        identity = player.get("riotId") or player.get("summonerName")
        if not isinstance(identity, str) or not identity:
            identity = None
            warnings.add("Some player identities are missing; item completions cannot be tracked for them.")
        for key in ("riotId", "summonerName", "riotIdGameName"):
            name = player.get(key)
            if isinstance(name, str) and name:
                names.setdefault(name, set()).add(team)
                if active_name == name:
                    active_team = team
        scores = player.get("scores")
        if not isinstance(scores, dict):
            scores = {}
            warnings.add("Missing scoreboard data was replaced with zero.")
        values = {}
        for field in ("kills", "assists", "creepScore"):
            if scores.get(field) is None:
                warnings.add(f"Missing {field} was replaced with zero.")
            values[field] = _number(scores[field] if scores.get(field) is not None else 0, field)
        if player.get("level") is None:
            warnings.add("Missing levels were replaced with zero.")
        inventory = player.get("items")
        observed_inventory = isinstance(inventory, list)
        if not observed_inventory:
            inventory = []
            warnings.add("Missing inventories were replaced with empty inventories.")
        ids = []
        for item in inventory:
            if not isinstance(item, dict) or isinstance(item.get("itemID"), bool) or not isinstance(item.get("itemID"), int):
                raise ValueError("inventory items must contain integer itemID")
            count = item.get("count", 1)
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 100:
                raise ValueError("item count must be an integer between 1 and 100")
            ids.extend([item["itemID"]] * count)
        players.append({
            "participant_id": index + 1, "team_id": team,
            "identity": identity, "inventory_observed": observed_inventory,
            "role": ROLES.get(str(player.get("position", "")).upper(), "unknown"),
            "total_gold": 0, "xp": 0,
            "level": _number(player["level"] if player.get("level") is not None else 0, "level"),
            "kills": values["kills"], "assists": values["assists"],
            "minions_killed": values["creepScore"], "jungle_minions_killed": 0,
            "items": ids,
        })
    if {p["team_id"] for p in players} != {100, 200}:
        raise ValueError("both Blue and Red teams are required")
    if any(sum(p["team_id"] == team for p in players) != 5 for team in (100, 200)):
        warnings.add("Team sizes differ from the model's five-player training data.")
    for role in set(ROLES.values()):
        counts = [sum(p["team_id"] == team and p["role"] == role for p in players) for team in (100, 200)]
        if counts != [1, 1]:
            warnings.add(f"Role {role} is missing or ambiguous; role differences are neutral.")
            for player in players:
                if player["role"] == role:
                    player["role"] = "unknown"
    return players, {name: next(iter(teams)) for name, teams in names.items() if len(teams) == 1}, active_team


def _events(payload: dict, names: dict[str, int], warnings: set[str], timestamp: float) -> tuple[list[dict], str | None]:
    block = payload.get("events")
    raw = block.get("Events") if isinstance(block, dict) else None
    if not isinstance(raw, list):
        warnings.add("Missing events were replaced with no objectives.")
        return [], None
    if len(raw) > 20000:
        raise ValueError("too many live events")
    result = []
    end = None
    seen = set()
    types = {"DragonKill": "DRAGON", "HeraldKill": "RIFTHERALD",
             "HordeKill": "VOIDGRUB", "BaronKill": "BARON_NASHOR"}
    for event in raw:
        if not isinstance(event, dict):
            raise ValueError("live events must be objects")
        event_id = event.get("EventID")
        if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id in seen:
            warnings.add("Missing or duplicate event IDs were ignored.")
            continue
        seen.add(event_id)
        kind = event.get("EventName")
        if kind == "GameEnd":
            end = event.get("Result")
            continue
        if kind not in types and kind not in ("TurretKilled", "InhibKilled"):
            continue
        event_time = _number(event.get("EventTime"), "EventTime")
        if event_time > timestamp:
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
            monster = types[kind]
            subtype = str(event.get("DragonType") or "")
            if kind == "DragonKill" and not subtype:
                warnings.add("A dragon event has no type; elder status may be inaccurate.")
            normalized.update(type="ELITE_MONSTER_KILL", monster_type=monster,
                              monster_sub_type="ELDER_DRAGON" if subtype.lower() == "elder" else subtype)
        result.append(normalized)
    return result, end


def adapt(payload: dict, history: list[dict]) -> tuple[dict, list[dict], str | None, int | None, list[dict]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("gameData"), dict):
        raise ValueError("gameData is required")
    seconds = _number(payload["gameData"].get("gameTime"), "gameTime")
    warnings = {
        "Total earned gold and XP are unavailable; their differences are zero.",
        "Combined creepScore is used as lane CS; jungle CS is zero.",
        "Live visibility, event coverage and item catalog patch may differ from training.",
        "Offline calibration is not validated for live fallback inputs.",
    }
    players, names, active_team = _players(payload, warnings)
    events, end = _events(payload, names, warnings, seconds)
    row = {"match_id": "live", "timestamp_ms": int(seconds * 1000), "minute": seconds / 60,
           "players": players, "events": events}
    stats = base_stats._summary(players)
    item_stats = items._summary(players)
    objective_stats = objectives._rows(pl.DataFrame([row], strict=False))[0]
    current = {"match_id": "live", "minute": row["minute"], **stats, **item_stats, **objective_stats}
    temporal_rows = history + [current]
    delta = temporal._deltas(pl.DataFrame(temporal_rows, strict=False)).row(-1, named=True)
    _, _, columns, _ = _artifacts()
    all_features = {**current, **delta}
    missing = set(columns) - set(all_features)
    if missing:
        raise ValueError(f"Live adapter does not provide model features: {sorted(missing)}")
    frame = {column: all_features[column] for column in columns}
    return frame, players, end, active_team, sorted(warnings)


class LiveSession:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.session_id: str | None = None
        self.history: list[dict] = []
        self.inventories: dict[tuple[int, str], Counter] = {}
        self.last_frame: dict | None = None
        self.last_seconds = -1.0
        self.last_digest: str | None = None
        self.status: dict[str, Any] = {"status": "waiting"}
        self.updated = 0.0
        self.stale_after = 20.0

    def snapshot(self) -> dict:
        with self.lock:
            if not enabled():
                return {"status": "disabled"}
            result = dict(self.status)
            if result["status"] == "active" and time.time() - self.updated > self.stale_after:
                result["status"] = "stale"
            return result

    def ingest(self, session_id: str, payload: dict, interval_seconds: float = 5, source: str = "live") -> dict:
        try:
            uuid.UUID(session_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("session_id must be a UUID") from exc
        with self.lock:
            if not enabled():
                raise PermissionError("Live win probability is disabled")
            same = session_id == self.session_id
            if same and source != self.status["source"]:
                raise ValueError("A session cannot change its source")
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()
            history = self.history if same else []
            frame, players, end, active_team, warnings = adapt(payload, history)
            seconds = frame["minute"] * 60
            if same and seconds < self.last_seconds:
                raise ValueError("gameTime moved backwards; start a new session")
            if same and digest == self.last_digest:
                self.updated = time.time()
                self.status["updated_at"] = self.updated
                self.stale_after = max(20.0, 3 * interval_seconds + 5)
                return dict(self.status)
            if same and self.status["status"] == "finished":
                return dict(self.status)
            probability = explorer_data.predict(frame)
            drivers = explorer_data.drivers(frame)
            previous = self.last_frame if same else None
            inventories = self.inventories if same else {}
            catalog = items._catalog()
            completions = []
            new_inventories = {}
            identity_counts = Counter((p["team_id"], p["identity"]) for p in players if p["identity"])
            for player in players:
                if not player["identity"] or not player["inventory_observed"]:
                    continue
                key = (player["team_id"], player["identity"])
                if identity_counts[key] != 1:
                    warnings.append("Duplicate player identities prevent item completion tracking.")
                    continue
                current = Counter(i for i in player["items"] if i in catalog)
                new_inventories[key] = current
                if previous is not None and key in inventories:
                    for item_id, count in (current - inventories[key]).items():
                        completions.extend({"team": "blue" if key[0] == 100 else "red",
                                            "item_id": item_id, "item_name": catalog[item_id]["name"]}
                                           for _ in range(count))
            delta = explorer_data.wpa_delta(previous, frame) if previous is not None and completions else None
            for completion in completions:
                completion["blue_wpa_delta"] = delta
                completion["team_wpa_delta"] = delta if completion["team"] == "blue" else -delta
            winner = None
            if end in ("Win", "Lose") and active_team in (100, 200):
                winning_team = active_team if end == "Win" else 300 - active_team
                winner = "blue" if winning_team == 100 else "red"
            elif end is not None:
                warnings.append("Game ended but winner could not be determined.")
            status = {"status": "finished" if end is not None else "active", "session_id": session_id,
                      "source": source,
                      "game_time_seconds": seconds, "blue_win_prob": probability,
                      "red_win_prob": 1.0 - probability, "feature_drivers": drivers,
                      "drivers_note": "Contributions are raw model log-odds, before calibration.",
                      "frame": frame,
                      "item_completions": completions, "winner": winner, "warnings": warnings,
                      "wpa_note": "Frame-level association, not a causal item effect.",
                      "updated_at": time.time()}
            LOG.parent.mkdir(parents=True, exist_ok=True)
            record = {"session_id": session_id, "status": status}
            fd = os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n")
            self.session_id = session_id
            self.last_seconds = seconds
            self.last_digest = digest
            self.last_frame = frame
            self.inventories = new_inventories
            history = history + [{"match_id": "live", "minute": frame["minute"],
                                  "gold_diff": frame["gold_diff"],
                                  "legendary_count_diff": frame["legendary_count_diff"]}]
            cutoff = frame["minute"] - 5
            older = [entry for entry in history if entry["minute"] < cutoff]
            self.history = older[-1:] + [entry for entry in history if entry["minute"] >= cutoff]
            self.status = status
            self.updated = status["updated_at"]
            self.stale_after = max(20.0, 3 * interval_seconds + 5)
            return dict(status)


live_session = LiveSession()
