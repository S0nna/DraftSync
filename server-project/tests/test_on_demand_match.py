"""Offline tests for Match-V5 conversion and safe on-demand caching."""
from __future__ import annotations

import json
import fcntl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import polars as pl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import backfill_perks
import on_demand_match as demand
from predict import _artifacts, score_match_wpa


def fixture():
    match_id = "NA1_123"
    roles = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
    players = [{
        "participantId": i, "puuid": f"player-{i}", "championId": i,
        "championName": f"Champion{i}", "teamId": 100 if i <= 5 else 200,
        "teamPosition": roles[(i - 1) % 5], "win": i <= 5,
        "riotIdGameName": f"name{i}", "riotIdTagline": "TAG",
    } for i in range(1, 11)]
    match = {"metadata": {"matchId": match_id}, "info": {
        "queueId": 420, "gameVersion": "16.23.1.1", "participants": players,
    }}
    frames = []
    for minute in range(6):
        state = {str(i): {
            "participantId": i, "totalGold": 500 + minute * (100 if i <= 5 else 80),
            "currentGold": 500, "level": minute + 1, "xp": minute * 100,
            "minionsKilled": minute, "jungleMinionsKilled": 0,
        } for i in range(1, 11)}
        events = []
        if minute == 1:
            events = [{"type": "CHAMPION_KILL", "timestamp": 59000, "killerId": 1,
                       "victimId": 6, "assistingParticipantIds": [2]}]
        frames.append({"timestamp": minute * 60000, "participantFrames": state, "events": events})
    timeline = {"metadata": {"matchId": match_id}, "info": {
        "participants": [{"participantId": p["participantId"], "puuid": p["puuid"]} for p in players],
        "frames": frames,
    }}
    return match, timeline


class OnDemandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache_patch = patch.object(demand, "CACHE", self.root / "cache")
        self.cache_patch.start()
        self.addCleanup(self.cache_patch.stop)

    def test_feature_pipeline_and_participant_pairing(self):
        match, timeline = fixture()
        frames, players = demand.engineer_match("NA1_123", match, timeline)
        columns = _artifacts()[2]
        self.assertEqual(len(columns), 75)
        self.assertEqual(frames.select(columns).columns, columns)
        self.assertTrue(all(frames.schema[name] == pl.Float64 for name in columns))
        self.assertEqual(frames["gold_diff"].to_list(), [0., 100., 200., 300., 400., 500.])
        self.assertEqual(frames["top_kills_diff"].to_list(), [0., 1., 1., 1., 1., 1.])
        self.assertEqual(frames["gold_diff_delta_3m"][-1], 300.)
        probabilities = score_match_wpa(frames)["win_prob"].to_list()
        self.assertEqual(len(probabilities), 6)
        self.assertTrue(all(0 <= value <= 1 for value in probabilities))
        self.assertEqual(players[0]["puuid"], "player-1")
        self.assertEqual(players[0]["teamId"], 100)
        timeline["info"]["participants"][0]["puuid"] = "wrong"
        with self.assertRaisesRegex(ValueError, "identities do not match"):
            demand.engineer_match("NA1_123", match, timeline)

    def test_cached_raw_can_be_engineered_offline_then_reused(self):
        match, timeline = fixture()
        for suffix, payload in (("match", match), ("timeline", timeline)):
            demand.atomic_write(demand.CACHE / "raw" / f"NA1_123.{suffix}.json",
                                json.dumps(payload).encode())
        with patch.object(demand.requests, "Session", side_effect=AssertionError("network used")):
            frames, participants = demand.load_on_demand("na1-123", no_fetch=True)
            with patch.object(demand, "engineer_match", side_effect=AssertionError("reprocessed")):
                cached, cached_participants = demand.load_on_demand("NA1_123", no_fetch=True)
        self.assertTrue(frames.equals(cached))
        self.assertEqual(participants, cached_participants)
        self.assertEqual((demand.CACHE / "raw" / "NA1_123.match.json").stat().st_mode & 0o777, 0o600)

    def test_missing_offline_and_invalid_ids(self):
        with patch.object(demand.requests, "Session", side_effect=AssertionError("network used")):
            with self.assertRaisesRegex(ValueError, "no-fetch"):
                demand.load_on_demand("NA1_123", no_fetch=True)
            with self.assertRaises(ValueError):
                demand.load_on_demand("123", no_fetch=True)
            with self.assertRaises(ValueError):
                demand.load_on_demand("NA1_123", no_fetch=True, refresh=True)
        self.assertEqual(backfill_perks.parse_match_id("NA1_123")[0], "americas")
        self.assertEqual(backfill_perks.parse_match_id("EUW1_123")[0], "europe")
        self.assertEqual(backfill_perks.parse_match_id("KR_123")[0], "asia")

    def test_indexed_match_takes_precedence_and_missing_match_falls_back(self):
        with patch.object(demand, "load_indexed_match", return_value=("indexed", [])), \
             patch.object(demand, "load_on_demand", side_effect=AssertionError("unexpected fallback")):
            self.assertEqual(demand.get_match("NA1_123", refresh=True)[0], "indexed")
        with patch.object(demand, "load_indexed_match", side_effect=demand.MatchNotFound("missing")), \
             patch.object(demand, "load_on_demand", return_value=("cached", [])) as fallback:
            self.assertEqual(demand.get_match("NA1_123", no_fetch=True)[0], "cached")
            fallback.assert_called_once_with("NA1_123", no_fetch=True, refresh=False)

    def test_rate_limit_reports_retry_after_and_defers_shared_limiter(self):
        db = backfill_perks.connect(self.root / "progress.db")
        self.addCleanup(db.close)
        response = Mock(status_code=429, headers={"Retry-After": "17"})
        session = Mock()
        session.get.return_value = response
        with patch.object(demand, "dotenv_values", return_value={"RIOT_API_KEY": "test-key"}), \
             patch.object(backfill_perks, "reserve_request", return_value=0), \
             patch.object(backfill_perks, "defer") as defer:
            with self.assertRaisesRegex(RuntimeError, "retry after 17.0 seconds"):
                demand.fetch_payload(db, session, "NA1_123", True)
        self.assertEqual(defer.call_args.args[1], 17)
        self.assertTrue(session.get.call_args.args[0].endswith("/NA1_123/timeline"))

    def test_fetch_once_and_refresh(self):
        match, timeline = fixture()
        db_path = self.root / "progress.db"
        with backfill_perks.connect(db_path) as db:
            with db:
                backfill_perks.put_state(db, "seeded", 1)
        responses = []
        for data in (match, timeline, match, timeline):
            response = Mock(status_code=200)
            response.json.return_value = data
            responses.append(response)
        session = MagicMock()
        session.get.side_effect = responses
        session.__enter__.return_value = session
        session.__exit__.return_value = False
        with patch.object(backfill_perks, "DB_PATH", db_path), \
             patch.object(backfill_perks, "INTERIM", self.root), \
             patch.object(demand.requests, "Session", return_value=session), \
             patch.object(demand, "dotenv_values", return_value={"RIOT_API_KEY": "test-key"}), \
             patch.object(backfill_perks, "reserve_request", return_value=0):
            frames, _ = demand.load_on_demand("NA1_123")
            cached, _ = demand.load_on_demand("NA1_123")
            self.assertEqual(session.get.call_count, 2)
            self.assertTrue(frames.equals(cached))
            refreshed, _ = demand.load_on_demand("NA1_123", refresh=True)
            self.assertEqual(session.get.call_count, 4)
            self.assertTrue(frames.equals(refreshed))

    def test_active_backfill_blocks_fetch(self):
        db_path = self.root / "progress.db"
        db_path.touch()
        with (self.root / "perks_backfill.lock").open("w") as lock, \
             patch.object(backfill_perks, "DB_PATH", db_path), \
             patch.object(backfill_perks, "INTERIM", self.root), \
             patch.object(demand.requests, "Session", side_effect=AssertionError("network used")):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(RuntimeError, "backfill is running"):
                demand.load_on_demand("NA1_123")


if __name__ == "__main__":
    unittest.main()
