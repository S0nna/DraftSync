"""Heuristic observation freshness; unchanged values do not prove fog of war."""
from __future__ import annotations

from collections import Counter


class VisibilityTracker:
    def __init__(self) -> None:
        self.observations: dict[tuple[int, str], dict] = {}

    def observe(self, players: list[dict], active_team: int | None, seconds: float,
                stale_seconds: float, stale_weight: float) -> dict:
        identities = Counter((p["team_id"], p["identity"]) for p in players if p.get("identity"))
        result = []
        stale_keys = set()
        unknown = active_team is None
        current_keys = set()
        for player in players:
            identity = player.get("identity")
            if identity is None or identities[(player["team_id"], identity)] != 1:
                unknown = True
                continue
            key = (player["team_id"], identity)
            current_keys.add(key)
            signature = (player["minions_killed"], tuple(sorted(player["items"])), player["level"],
                         player["kills"], player["deaths"], player["assists"], player["is_dead"])
            prior = self.observations.get(key)
            if not player["observation_complete"] or player["is_dead"] is None:
                self.observations.pop(key, None)
                unknown = True
                continue
            updated = seconds if prior is None or prior["signature"] != signature else prior["last_updated_game_time"]
            self.observations[key] = {"signature": signature, "last_updated_game_time": updated}
            age = seconds - updated
            enemy = active_team is not None and player["team_id"] != active_team
            stale = enemy and not player["is_dead"] and age >= stale_seconds
            if stale:
                stale_keys.add(key)
                result.append({"team": "blue" if player["team_id"] == 100 else "red",
                               "champion": player["champion"], "role": player["role"],
                               "last_updated_game_time": updated, "unchanged_seconds": age,
                               "is_dead": player["is_dead"], "respawn_timer": player["respawn_timer"]})
        self.observations = {key: value for key, value in self.observations.items() if key in current_keys}
        raw = sum((1 if p["team_id"] == 100 else -1) * p["minions_killed"] for p in players)
        discounted = raw
        role_diffs = {}
        for role in ("top", "jungle", "mid", "bot", "support"):
            blue = [p for p in players if p["team_id"] == 100 and p["role"] == role]
            red = [p for p in players if p["team_id"] == 200 and p["role"] == role]
            if len(blue) != 1 or len(red) != 1:
                continue
            diff = blue[0]["minions_killed"] - red[0]["minions_killed"]
            adjusted = diff
            for player in (blue[0], red[0]):
                key = (player["team_id"], player["identity"])
                if key in stale_keys and ((player["team_id"] == 100 and diff > 0) or
                                          (player["team_id"] == 200 and diff < 0)):
                    adjusted = diff * stale_weight
            role_diffs[role] = {"raw": diff, "confidence_discounted": adjusted}
            discounted += adjusted - diff
        return {
            "badge": "LOW" if unknown or result else "LIMITED",
            "stale_players": result,
            "raw_cs_diff": raw,
            "confidence_discounted_cs_diff": discounted,
            "role_cs_diffs": role_diffs,
            "note": "Unchanged scoreboard data is not proof of fog; discounted CS is diagnostic, not model input.",
        }
