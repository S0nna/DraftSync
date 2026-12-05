"""Tests for observable features, staleness and non-causal base pressure."""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import polars as pl


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from src.live import features, guardrails, poller, session, snapshot, visibility
from src.live.train_live_model import sampled_part

CATALOG = {
    "1": {"name": "Legendary", "total_gold": 3000, "legendary": True},
    "2": {"name": "Component", "total_gold": 1000, "legendary": False},
    "3": {"name": "Consumable", "total_gold": 0, "legendary": False},
}
POSITIONS = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")


def payload(seconds: int = 0) -> dict:
    players = []
    for team in ("ORDER", "CHAOS"):
        for role in POSITIONS:
            name = team + role
            players.append({"riotId": name, "summonerName": name, "championName": "Champion" + role,
                            "team": team, "position": role, "level": 1,
                            "scores": {"kills": 0, "deaths": 0, "assists": 0, "creepScore": 0},
                            "isDead": False, "respawnTimer": 0, "items": []})
    return {"activePlayer": {"riotId": "ORDERTOP"}, "gameData": {"gameTime": seconds},
            "allPlayers": players, "events": {"Events": []}}


class FeatureTests(unittest.TestCase):
    def test_exact_features_and_shared_training_live_values(self) -> None:
        self.assertEqual(len(features.FEATURE_COLUMNS), 57)
        self.assertFalse(any("xp" in name or "total_gold" in name or name.startswith("gold_diff")
                             for name in features.FEATURE_COLUMNS))
        history = []
        historical_rows = []
        expected = []
        derived = {"component_gold_diff", "total_item_gold_diff", "max_carry_item_gold_diff"}
        derived.update(f"{name}_delta_{window}m" for name in ("kills_diff", "tower_diff") for window in (1, 3, 5))
        game = payload()
        for seconds in (0, 60, 180, 360):
            game["gameData"]["gameTime"] = seconds
            game["allPlayers"][0]["scores"]["kills"] = seconds // 60
            game["allPlayers"][0]["items"] = [{"itemID": 1}, {"itemID": 2}]
            if seconds:
                game["events"]["Events"] = [{"EventID": 1, "EventName": "TurretKilled",
                                             "EventTime": 30, "TurretKilled": "Turret_TChaos_L1_P1_1"}]
            now, players, events, _, _, _ = snapshot.normalize(game)
            frame, _ = features.build_frame(players, events, now, history, CATALOG)
            expected.append(frame)
            historical_rows.append({"match_id": "match", "blue_win": True, "players": players,
                                    **{k: v for k, v in frame.items() if k not in derived}})
            history.append({"minute": frame["minute"], **{key: frame[key] for key in features.TRACKED}})
        training = sampled_part(pl.DataFrame(historical_rows, strict=False), 0, 1, CATALOG)
        for original, row in zip(expected, training.iter_rows(named=True)):
            self.assertEqual({name: row[name] for name in features.FEATURE_COLUMNS}, original)
        sampled = sampled_part(pl.DataFrame(historical_rows, strict=False), 0, 3, CATALOG)
        for original, row in zip((expected[0], expected[3]), sampled.iter_rows(named=True)):
            self.assertEqual({name: row[name] for name in features.FEATURE_COLUMNS}, original)

    def test_components_and_carry_lead(self) -> None:
        players = [{"team_id": 100, "items": [1, 2]},
                   {"team_id": 200, "items": [1, 1, 1, 2, 3]}]
        item, _ = features.item_summary(players, CATALOG)
        self.assertEqual(item["legendary_gold_diff"], -6000)
        self.assertEqual(item["component_gold_diff"], 0)
        self.assertEqual(item["total_item_gold_diff"], -6000)
        self.assertEqual(item["max_carry_item_gold_diff"], -6000)


class VisibilityAndThreatTests(unittest.TestCase):
    def test_stale_enemy_jungle_is_only_an_inference(self) -> None:
        game = payload()
        game["allPlayers"][6]["scores"]["creepScore"] = 40
        _, players, _, _, active_team, _ = snapshot.normalize(game)
        tracker = visibility.VisibilityTracker()
        tracker.observe(players, active_team, 0, 90, 0.5)
        result = tracker.observe(players, active_team, 100, 90, 0.5)
        jungle = next(p for p in result["stale_players"] if p["role"] == "jungle")
        self.assertEqual(jungle["unchanged_seconds"], 100)
        self.assertEqual(result["role_cs_diffs"]["jungle"], {"raw": -40, "confidence_discounted": -20})
        self.assertIn("not proof", result["note"])
        players[6]["is_dead"] = True
        self.assertFalse(any(p["role"] == "jungle" for p in tracker.observe(players, active_team, 120, 90, 0.5)["stale_players"]))

    def test_base_collapse_warns_without_probability_override(self) -> None:
        game = payload(1000)
        for player in game["allPlayers"][:3]:
            player["isDead"] = True
            player["respawnTimer"] = 30
        game["events"]["Events"] = [
            {"EventID": 1, "EventName": "TurretKilled", "EventTime": 900, "TurretKilled": "Turret_TOrder_L1_P0_1"},
            {"EventID": 2, "EventName": "TurretKilled", "EventTime": 920, "TurretKilled": "Turret_TOrder_L2_P0_2"},
            {"EventID": 3, "EventName": "InhibKilled", "EventTime": 930, "InhibKilled": "Inhib_TOrder_L1_P1_3"},
        ]
        _, players, _, _, _, _ = snapshot.normalize(game)
        frame = {"max_carry_item_gold_diff": -3000, "baron_active_diff": -1, "elder_active_diff": 0}
        config = {"inhibitor_duration_seconds": 300, "nexus_turret_respawn_seconds": 180, "critical_nexus_turrets": 2,
                  "critical_defenders_dead": 3, "critical_attackers_alive": 2, "carry_item_gold_threshold": 2500}
        result = guardrails.assess(game, players, 1000, frame, [], {"stale_players": []}, config)
        self.assertIn("CRITICAL_BASE_THREAT", result["flags"])
        self.assertIn("CARRY_ITEM_SPIKE", result["flags"])
        self.assertTrue(result["teams"]["blue"]["critical"])
        self.assertIn("not adjusted", result["note"])
        expired = guardrails.assess(game, players, 1101, frame, [], {"stale_players": []}, config)
        self.assertNotIn("CRITICAL_BASE_THREAT", expired["flags"])
        game["events"]["Events"].append({"EventID": 4, "EventName": "InhibRespawned", "EventTime": 990,
                                          "InhibRespawned": "Inhib_TOrder_L1_P1_3"})
        result = guardrails.assess(game, players, 1000, frame, [], {"stale_players": []}, config)
        self.assertNotIn("CRITICAL_BASE_THREAT", result["flags"])


class LiveSessionTests(unittest.TestCase):
    def test_multi_frame_replay_and_game_end(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "live.jsonl"
            replay = session.LiveSession()
            game = payload()
            game["allPlayers"][7]["championName"] = "Irelia"
            session_id = str(uuid.uuid4())
            with patch.object(session, "LOG", log):
                initial = replay.ingest(session_id, poller.prepare_payload(game), source="replay")
                game["gameData"]["gameTime"] = 120
                game["allPlayers"][7]["items"] = [{"itemID": 2065}, {"itemID": 2501}, {"itemID": 2502}]
                for player in game["allPlayers"][:3]:
                    player["isDead"] = True
                    player["respawnTimer"] = 30
                game["events"]["Events"] = [
                    {"EventID": 1, "EventName": "TurretKilled", "EventTime": 110,
                     "TurretKilled": "Turret_TOrder_L1_P0_1"},
                    {"EventID": 2, "EventName": "TurretKilled", "EventTime": 111,
                     "TurretKilled": "Turret_TOrder_L2_P0_2"},
                    {"EventID": 3, "EventName": "InhibKilled", "EventTime": 112,
                     "InhibKilled": "Inhib_TOrder_L1_P1_3"},
                ]
                current = replay.ingest(session_id, poller.prepare_payload(game), source="replay")
                self.assertEqual(current["model"], "live_realtime")
                self.assertEqual(list(current["frame"]), features.FEATURE_COLUMNS)
                self.assertFalse(current["probability_adjusted"])
                self.assertAlmostEqual(current["blue_win_prob"] + current["red_win_prob"], 1)
                self.assertIn("CRITICAL_BASE_THREAT", current["base_threat"]["flags"])
                self.assertIn("CARRY_ITEM_SPIKE", current["base_threat"]["flags"])
                self.assertTrue(any(p["role"] == "jungle" for p in current["data_confidence"]["stale_players"]))
                self.assertEqual(len(current["item_completions"]), 3)
                self.assertAlmostEqual(current["item_completions"][0]["blue_wpa_delta"],
                                       current["blue_win_prob"] - initial["blue_win_prob"])
                self.assertEqual(current["source"], "replay")
                game["events"]["Events"].append({"EventID": 4, "EventName": "GameEnd", "Result": "Lose"})
                result = replay.ingest(session_id, poller.prepare_payload(game), source="replay")
                self.assertEqual((result["status"], result["winner"]), ("finished", "red"))
                records = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertEqual(len(records), 3)
                self.assertNotIn("ORDERTOP", log.read_text())


if __name__ == "__main__":
    unittest.main()
