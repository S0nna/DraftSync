"""Single in-memory live session and privacy-minimized JSONL logging."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from . import features, guardrails, predictor, settings, snapshot, visibility


LOG = Path(__file__).resolve().parents[2] / "data" / "interim" / "live_sessions.jsonl"


class LiveSession:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.session_id: str | None = None
        self.history: list[dict] = []
        self.inventories: dict[tuple[int, str], Counter] = {}
        self.visibility = visibility.VisibilityTracker()
        self.last_probability: float | None = None
        self.last_seconds = -1.0
        self.last_digest: str | None = None
        self.status: dict[str, Any] = {"status": "waiting"}
        self.updated = 0.0
        self.stale_after = 65.0

    def snapshot(self) -> dict:
        with self.lock:
            config = settings.settings()
            if not config["live_win_prob_enabled"]:
                return {"status": "disabled"}
            result = dict(self.status)
            if result["status"] == "active" and time.time() - self.updated > self.stale_after:
                result["status"] = "stale"
            return result

    def ingest(self, session_id: str, payload: dict, interval_seconds: float = 20, source: str = "live") -> dict:
        try:
            uuid.UUID(session_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("session_id must be a UUID") from exc
        if source not in ("live", "replay"):
            raise ValueError("source must be live or replay")
        with self.lock:
            config = settings.settings()
            if not config["live_win_prob_enabled"]:
                raise PermissionError("Live win probability is disabled")
            same = session_id == self.session_id
            if same and source != self.status["source"]:
                raise ValueError("A session cannot change its source")
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode("utf-8")).hexdigest()
            seconds, players, events, end, active_team, warnings = snapshot.normalize(payload)
            if same and seconds < self.last_seconds:
                raise ValueError("gameTime moved backwards; start a new session")
            if same and digest == self.last_digest:
                self.updated = time.time()
                self.status["updated_at"] = self.updated
                self.stale_after = max(20.0, 3 * interval_seconds + 5)
                return dict(self.status)
            if same and self.status["status"] == "finished":
                return dict(self.status)
            _, _, catalog = predictor.artifacts()
            warnings.append(f"Item prices use patch {catalog['patch']}; the live game patch is not verified.")
            history = self.history if same else []
            frame, item_details = features.build_frame(players, events, seconds, history, catalog["items"])
            unknown_items = sorted({item_id for detail in item_details for item_id in detail["unknown_item_ids"]})
            if unknown_items:
                warnings.append(f"Unrecognized item IDs were excluded from item gold: {unknown_items}")
            tracker = copy.deepcopy(self.visibility) if same else visibility.VisibilityTracker()
            if config["visibility_enabled"]:
                confidence = tracker.observe(players, active_team, seconds, config["stale_after_seconds"],
                                             config["stale_cs_weight"])
            else:
                confidence = {"badge": "DISABLED", "stale_players": [], "raw_cs_diff": frame["cs_diff"],
                              "confidence_discounted_cs_diff": None, "role_cs_diffs": {},
                              "note": "Visibility tracking is disabled."}
            if config["visibility_enabled"] and (unknown_items or any(
                "missing" in warning.lower() or "unavailable" in warning.lower() or "unknown" in warning.lower()
                for warning in warnings
            )):
                confidence["badge"] = "LOW"
            probability, drivers = predictor.score(frame)
            if config["base_threat_enabled"]:
                threat = guardrails.assess(payload, players, seconds, frame, item_details, confidence, config)
            else:
                threat = {"flags": ["DISABLED"], "teams": {}, "item_leaders": [],
                          "note": "Base threat detection is disabled; probabilities are not adjusted."}
            old_inventories = self.inventories if same else {}
            identity_counts = Counter((p["team_id"], p["identity"]) for p in players if p["identity"])
            new_inventories = {}
            completions = []
            previous = self.last_probability if same else None
            for player in players:
                if not player["identity"] or not player["inventory_observed"]:
                    continue
                key = (player["team_id"], player["identity"])
                if identity_counts[key] != 1:
                    warnings.append("Duplicate player identities prevent item completion tracking.")
                    continue
                current = Counter(i for i in player["items"]
                                  if str(i) in catalog["items"] and catalog["items"][str(i)]["legendary"])
                new_inventories[key] = current
                if previous is not None and key in old_inventories:
                    for item_id, count in (current - old_inventories[key]).items():
                        delta = probability - previous
                        completions.extend({"team": "blue" if key[0] == 100 else "red",
                                            "item_id": item_id, "item_name": catalog["items"][str(item_id)]["name"],
                                            "blue_wpa_delta": delta,
                                            "team_wpa_delta": delta if key[0] == 100 else -delta}
                                           for _ in range(count))
            winner = None
            if end in ("Win", "Lose") and active_team in (100, 200):
                winning_team = active_team if end == "Win" else 300 - active_team
                winner = "blue" if winning_team == 100 else "red"
            elif end is not None:
                warnings.append("Game ended but winner could not be determined.")
            status = {
                "status": "finished" if end is not None else "active", "session_id": session_id,
                "source": source, "model": "live_realtime", "item_catalog_patch": catalog["patch"],
                "game_time_seconds": seconds, "blue_win_prob": probability, "red_win_prob": 1.0 - probability,
                "probability_adjusted": False, "feature_drivers": drivers,
                "drivers_note": "Contributions are raw model log-odds, before isotonic calibration.",
                "key_drivers": {name: frame[name] for name in
                                ("total_item_gold_diff", "component_gold_diff", "legendary_gold_diff",
                                 "max_carry_item_gold_diff", "tower_diff", "inhibitor_diff",
                                 "dragon_diff", "baron_active_diff", "elder_active_diff")},
                "frame": frame, "data_confidence": confidence, "base_threat": threat,
                "item_completions": completions, "winner": winner, "warnings": warnings,
                "wpa_note": "Frame-level association, not a causal item effect.", "updated_at": time.time(),
            }
            LOG.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"session_id": session_id, "status": status},
                                        allow_nan=False, separators=(",", ":")) + "\n")
            self.session_id, self.last_seconds, self.last_digest = session_id, seconds, digest
            self.last_probability, self.inventories, self.visibility = probability, new_inventories, tracker
            history = history + [{"minute": frame["minute"], **{key: frame[key] for key in features.TRACKED}}]
            cutoff = frame["minute"] - 5
            older = [entry for entry in history if entry["minute"] < cutoff]
            self.history = older[-1:] + [entry for entry in history if entry["minute"] >= cutoff]
            self.status, self.updated = status, status["updated_at"]
            self.stale_after = max(20.0, 3 * interval_seconds + 5)
            return dict(status)


live_session = LiveSession()
