"""Live feature mapping and session replay tests."""
from __future__ import annotations

import copy
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src import api, live_client

FIXTURE = ROOT / "tests" / "fixtures" / "live_allgamedata.json"


def fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class LiveAdapterTests(unittest.TestCase):
    def test_feature_schema_and_missing_fields(self) -> None:
        payload = fixture()
        del payload["allPlayers"][1]["items"]
        payload["allPlayers"][1]["scores"]["kills"] = None
        payload["allPlayers"][1]["level"] = None
        payload["allPlayers"][1]["position"] = "NONE"
        frame, _, _, _, warnings = live_client.adapt(payload, [])
        columns = json.loads((ROOT / "models" / "live_win_prob" / "feature_columns.json").read_text())
        self.assertEqual(list(frame), columns)
        self.assertEqual(len(frame), 75)
        self.assertEqual(frame["gold_diff"], 0)
        self.assertEqual(frame["xp_diff"], 0)
        self.assertEqual(frame["top_level_diff"], 0)
        self.assertEqual(frame["cs_diff"], 5)
        self.assertEqual(frame["jungle_jungle_minions_killed_diff"], 0)
        self.assertTrue(any("inventories" in warning for warning in warnings))
        self.assertTrue(any("Role top" in warning for warning in warnings))

    def test_objectives_deduplicate_and_expire(self) -> None:
        payload = fixture()
        payload["gameData"]["gameTime"] = 400
        payload["events"]["Events"] += [
            {"EventID": 1, "EventName": "TurretKilled", "EventTime": 200,
             "TurretKilled": "Turret_TChaos_L1_P1_1"},
            {"EventID": 2, "EventName": "DragonKill", "EventTime": 210, "KillerName": "Blue", "DragonType": "Fire"},
            {"EventID": 3, "EventName": "HordeKill", "EventTime": 220, "KillerName": "Red"},
            {"EventID": 4, "EventName": "BaronKill", "EventTime": 230, "KillerName": "Blue"},
            {"EventID": 4, "EventName": "BaronKill", "EventTime": 230, "KillerName": "Blue"},
            {"EventID": 5, "EventName": "DragonKill", "EventTime": 300, "KillerName": "Red", "DragonType": "Elder"},
            {"EventID": 6, "EventName": "HeraldKill", "EventTime": 320, "KillerName": "Unknown"},
        ]
        frame, _, _, _, warnings = live_client.adapt(payload, [])
        self.assertEqual((frame["tower_diff"], frame["dragon_diff"], frame["voidgrub_diff"]), (1, 1, -1))
        self.assertEqual((frame["baron_active_diff"], frame["elder_active_diff"]), (1, -1))
        self.assertTrue(any("attributed" in warning for warning in warnings))
        payload["gameData"]["gameTime"] = 451
        frame, *_ = live_client.adapt(payload, [])
        self.assertEqual((frame["baron_active_diff"], frame["elder_active_diff"]), (0, 0))

    def test_rolling_deltas_use_offline_cutoff(self) -> None:
        payload = fixture()
        payload["gameData"]["gameTime"] = 360
        payload["allPlayers"][0]["items"] = [{"itemID": 2065, "count": 1}]
        history = [
            {"match_id": "live", "minute": 0.9, "gold_diff": 0, "legendary_count_diff": -1},
            {"match_id": "live", "minute": 2.9, "gold_diff": 0, "legendary_count_diff": 0},
            {"match_id": "live", "minute": 5.2, "gold_diff": 0, "legendary_count_diff": 1},
            {"match_id": "live", "minute": 5.3, "gold_diff": 0, "legendary_count_diff": 9},
        ]
        frame, *_ = live_client.adapt(payload, history)
        self.assertEqual([frame[f"legendary_diff_delta_{w}m"] for w in (1, 3, 5)], [0, 1, 2])
        self.assertEqual([frame[f"gold_diff_delta_{w}m"] for w in (1, 3, 5)], [0, 0, 0])

    def test_actual_model_scores_live_frame(self) -> None:
        frame, *_ = live_client.adapt(fixture(), [])
        result = api.predict(api.PredictionRequest(frame=frame))
        self.assertGreaterEqual(result["blue_win_prob"], 0)
        self.assertLessEqual(result["blue_win_prob"], 1)
        self.assertAlmostEqual(result["blue_win_prob"] + result["red_win_prob"], 1)
        self.assertEqual(len(result["feature_drivers"]), 5)


class LiveSessionTests(unittest.TestCase):
    def test_replay_completion_missing_inventory_and_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "live.jsonl"
            session = live_client.LiveSession()
            session_id = str(uuid.uuid4())
            with patch.object(live_client, "LOG", log), \
                 patch.object(live_client.explorer_data, "predict", return_value=0.6), \
                 patch.object(live_client.explorer_data, "drivers", return_value=[]), \
                 patch.object(live_client.explorer_data, "wpa_delta", return_value=0.12):
                payload = fixture()
                session.ingest(session_id, payload)
                payload["gameData"]["gameTime"] = 65
                payload["allPlayers"].reverse()
                payload["allPlayers"][1]["items"] = [{"itemID": 2065}]
                result = session.ingest(session_id, payload)
                self.assertEqual(result["item_completions"][0]["blue_wpa_delta"], 0.12)
                self.assertEqual(result["item_completions"][0]["team"], "blue")
                session.ingest(session_id, payload)
                payload["gameData"]["gameTime"] = 70
                del payload["allPlayers"][1]["items"]
                session.ingest(session_id, payload)
                payload["gameData"]["gameTime"] = 75
                payload["allPlayers"][1]["items"] = [{"itemID": 2065}]
                self.assertEqual(session.ingest(session_id, payload)["item_completions"], [])
                payload["events"]["Events"].append({"EventID": 1, "EventName": "GameEnd", "Result": "Win"})
                result = session.ingest(session_id, payload)
                self.assertEqual((result["status"], result["winner"]), ("finished", "blue"))
                records = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertEqual(len(records), 5)
                self.assertNotIn("Blue#TEST", log.read_text())
                with self.assertRaises(ValueError):
                    older = copy.deepcopy(payload)
                    older["gameData"]["gameTime"] = 10
                    session.ingest(session_id, older)

    def test_disabled_gate(self) -> None:
        session = live_client.LiveSession()
        with patch.object(live_client, "enabled", return_value=False):
            self.assertEqual(session.snapshot(), {"status": "disabled"})
            with self.assertRaises(PermissionError):
                session.ingest(str(uuid.uuid4()), fixture())


class LiveReplayTests(unittest.TestCase):
    def test_poller_replay_over_http(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = dict(os.environ, LIVE_TEST_LOG=str(Path(directory) / "live.jsonl"))
            script = (
                "import os; from pathlib import Path; import uvicorn; "
                "from src.live import session; session.LOG=Path(os.environ['LIVE_TEST_LOG']); "
                f"uvicorn.run('src.api:app', host='127.0.0.1', port={port}, log_level='error')"
            )
            server = subprocess.Popen([sys.executable, "-c", script], cwd=ROOT, env=env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            origin = f"http://127.0.0.1:{port}"
            try:
                for _ in range(100):
                    if server.poll() is not None:
                        self.fail(f"server exited: {server.stderr.read().decode()}")
                    try:
                        with urllib.request.urlopen(origin + "/api/live", timeout=1) as response:
                            self.assertEqual(json.load(response)["status"], "waiting")
                        break
                    except OSError:
                        time.sleep(0.1)
                else:
                    self.fail("server did not start")
                result = subprocess.run(
                    [sys.executable, str(ROOT / "src" / "live" / "poller.py"), "--server", origin,
                     "--replay", str(FIXTURE)], cwd=ROOT, capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Blue", result.stdout)
                with urllib.request.urlopen(origin + "/api/live", timeout=5) as response:
                    status = json.load(response)
                self.assertEqual(status["status"], "active")
                self.assertEqual(status["source"], "replay")
                self.assertEqual(status["model"], "live_realtime")
                self.assertEqual(len(status["frame"]), 57)
                self.assertFalse(status["probability_adjusted"])
                self.assertEqual(len(status["feature_drivers"]), 5)
                self.assertTrue((Path(directory) / "live.jsonl").is_file())
                legacy = subprocess.run([sys.executable, str(ROOT / "src" / "live_poller.py"), "--help"],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(legacy.returncode, 0, legacy.stderr)
            finally:
                server.terminate()
                server.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()
