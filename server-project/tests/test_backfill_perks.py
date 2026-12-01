import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pyarrow as pa
import pyarrow.parquet as pq
import requests

import backfill_perks as backfill


def payload(match_id="NA1_20"):
    participants = []
    for participant_id in range(1, 11):
        participants.append({
            "participantId": participant_id, "championId": 10, "teamId": 100 if participant_id <= 5 else 200,
            "teamPosition": "TOP", "perks": {
                "styles": [
                    {"description": "primaryStyle", "style": 8000, "selections": [{"perk": x} for x in [8005, 1, 2, 3]]},
                    {"description": "subStyle", "style": 8100, "selections": [{"perk": x} for x in [4, 5]]},
                ],
                "statPerks": {"offense": 5008, "flex": 5002, "defense": 5001},
            },
        })
    return {"metadata": {"matchId": match_id}, "info": {"participants": participants}}


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.db = backfill.connect(self.path / "progress.db")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_seed_deduplicates_both_sources_and_sorts_numeric(self):
        index = self.path / "index.parquet"
        pq.write_table(pa.table({"match_id": ["NA1_9", "NA1_20"]}), index)
        snapshots = self.path / "snapshots"
        snapshots.mkdir()
        (snapshots / "NA1_20.ndjson.gz").touch()
        (snapshots / "EUW1_100.ndjson.gz").touch()
        backfill.seed_queue(self.db, index, snapshots)
        ids = [r[0] for r in self.db.execute("SELECT match_id FROM queue ORDER BY game_id DESC, match_id")]
        self.assertEqual(ids, ["EUW1_100", "NA1_20", "NA1_9"])
        backfill.seed_queue(self.db, index, snapshots)
        self.assertEqual(self.db.execute("SELECT count(*) FROM queue").fetchone()[0], 3)

    def test_extract_and_transactional_completion_and_export(self):
        with self.db:
            self.db.execute("INSERT INTO queue(match_id, game_id) VALUES ('NA1_20', 20)")
        rows = backfill.extract("NA1_20", payload())
        backfill.complete(self.db, "NA1_20", rows)
        with self.assertRaises((sqlite3.IntegrityError, RuntimeError)):
            backfill.complete(self.db, "NA1_20", rows)
        self.assertEqual(self.db.execute("SELECT count(*) FROM perks").fetchone()[0], 10)
        output = self.path / "out.parquet"
        backfill.export(self.db, output)
        records = pq.read_table(output).to_pylist()
        self.assertEqual(len(records), 10)
        self.assertEqual(records[0]["perk_ids"], [8005, 1, 2, 3, 4, 5])
        self.assertEqual(records[0]["stat_perks"], [5008, 5002, 5001])
        self.assertEqual(records[0]["keystone_id"], 8005)
        self.assertNotIn("puuid", records[0])

    def test_invalid_or_mismatched_response_is_not_saved(self):
        data = payload()
        data["info"]["participants"][0]["perks"]["styles"][0]["selections"].pop()
        with self.assertRaises(ValueError):
            backfill.extract("NA1_20", data)
        with self.assertRaises(ValueError):
            backfill.extract("NA1_21", payload())
        with self.assertRaises(ValueError):
            backfill.parse_match_id("BAD_123")

    def test_existing_queue_migration_preserves_rows_and_foreign_keys(self):
        path = self.path / "legacy.db"
        with sqlite3.connect(path) as old:
            old.executescript("""
                CREATE TABLE queue (
                    match_id TEXT PRIMARY KEY, game_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'done', 'not_found_404'))
                );
                CREATE INDEX queue_order ON queue(status, game_id DESC, match_id);
                CREATE TABLE perks (
                    match_id TEXT NOT NULL, participant_id INTEGER NOT NULL,
                    champion_id INTEGER NOT NULL, team_id INTEGER NOT NULL, role TEXT,
                    primary_style INTEGER NOT NULL, sub_style INTEGER NOT NULL,
                    keystone_id INTEGER NOT NULL, perk_ids TEXT NOT NULL, stat_perks TEXT NOT NULL,
                    PRIMARY KEY(match_id, participant_id),
                    FOREIGN KEY(match_id) REFERENCES queue(match_id)
                );
                INSERT INTO queue VALUES ('NA1_20', 20, 'done');
                INSERT INTO perks VALUES ('NA1_20', 1, 10, 100, NULL, 8000, 8100, 8005, '[]', '[]');
            """)
        db = backfill.connect(path)
        try:
            self.assertEqual(db.execute("SELECT status, invalid_attempts, error_reason FROM queue").fetchone(),
                             ("done", 0, None))
            self.assertEqual(db.execute("SELECT count(*) FROM perks").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute("DELETE FROM queue WHERE match_id='NA1_20'")
        finally:
            db.close()

    def test_invalid_attempts_persist_and_advance_to_next_match(self):
        with self.db:
            self.db.executemany("INSERT INTO queue(match_id, game_id) VALUES (?, ?)",
                                [("NA1_20", 20), ("NA1_19", 19)])
        session = Mock()
        bad = Mock(status_code=200)
        bad.json.return_value = payload()
        bad.json.return_value["info"]["participants"].pop()
        good = Mock(status_code=200)
        def finish():
            backfill.STOP.set()
            return payload("NA1_19")
        good.json.side_effect = finish
        session.get.side_effect = [bad, bad, bad, good]
        try:
            with patch.object(backfill, "seed_queue"), patch.object(backfill, "export"), \
                 patch.object(backfill, "reserve_request", return_value=0), \
                 patch.object(backfill, "dotenv_values", return_value={"RIOT_API_KEY": "test-key"}), \
                 patch.object(backfill, "defer") as defer:
                backfill.run(self.db, session)
            self.assertEqual(self.db.execute(
                "SELECT status, invalid_attempts, error_reason FROM queue WHERE match_id='NA1_20'"
            ).fetchone(), ("invalid_payload", 3, "ValueError: Expected 10 participants, got 9"))
            self.assertEqual(self.db.execute(
                "SELECT status FROM queue WHERE match_id='NA1_19'"
            ).fetchone()[0], "done")
            self.assertEqual([call.args[1] for call in defer.call_args_list], [1, 2])
            self.assertEqual(self.db.execute(
                "SELECT count(*) FROM perks WHERE match_id='NA1_20'"
            ).fetchone()[0], 0)
        finally:
            backfill.STOP.clear()

    def test_payload_error_categories_and_restart_persistence(self):
        with self.db:
            self.db.execute("INSERT INTO queue(match_id, game_id) VALUES ('NA1_20', 20)")
        session = Mock()
        response = Mock(status_code=200)
        session.get.return_value = response
        with patch.object(backfill, "reserve_request", return_value=0), \
             patch.object(backfill, "dotenv_values", return_value={"RIOT_API_KEY": "test-key"}):
            for value in (json.JSONDecodeError("Invalid JSON", "", 0), KeyError("info"),
                          TypeError("null perks"), ValueError("invalid rune")):
                response.json.side_effect = value
                with self.assertRaises(backfill.InvalidPayloadError) as error:
                    backfill.fetch_one(self.db, session, "NA1_20")
                if isinstance(value, json.JSONDecodeError):
                    self.assertIn("JSONDecodeError", str(error.exception))
            backfill.record_invalid_payload(self.db, "NA1_20", "first")
            self.db.close()
            self.db = backfill.connect(self.path / "progress.db")
            self.assertEqual(backfill.record_invalid_payload(self.db, "NA1_20", "second"), 2)
            self.assertEqual(backfill.record_invalid_payload(self.db, "NA1_20", "third"), 3)
            self.assertEqual(self.db.execute("SELECT status, error_reason FROM queue").fetchone(),
                             ("invalid_payload", "third"))

    def test_transient_errors_keep_retrying_with_capped_backoff(self):
        with self.db:
            self.db.execute("INSERT INTO queue(match_id, game_id) VALUES ('NA1_20', 20)")
        failures = [backfill.TransientError("connection") for _ in range(8)]
        def fetch_result(*args):
            if failures:
                raise failures.pop()
            backfill.STOP.set()
            return True
        try:
            with patch.object(backfill, "seed_queue"), patch.object(backfill, "export"), \
                 patch.object(backfill, "fetch_one", side_effect=fetch_result) as fetch, \
                 patch.object(backfill, "defer") as defer:
                backfill.run(self.db, Mock())
            self.assertEqual(fetch.call_count, 9)
            self.assertEqual([call.args[1] for call in defer.call_args_list], [1, 2, 4, 8, 16, 32, 60, 60])
            self.assertEqual(self.db.execute("SELECT invalid_attempts FROM queue").fetchone()[0], 0)
        finally:
            backfill.STOP.clear()

    def test_pacing_is_persistent_and_sliding(self):
        with patch.object(backfill.time, "time", return_value=1000):
            self.assertEqual(backfill.reserve_request(self.db), 0)
            self.assertAlmostEqual(backfill.reserve_request(self.db), 1.3)
        self.db.close()
        self.db = backfill.connect(self.path / "progress.db")
        with patch.object(backfill.time, "time", return_value=1001):
            self.assertAlmostEqual(backfill.reserve_request(self.db), 0.3)
        with self.db:
            self.db.execute("DELETE FROM requests")
            self.db.executemany("INSERT INTO requests VALUES (?)", [(880.5 + i,) for i in range(95)])
        with patch.object(backfill.time, "time", return_value=1000):
            self.assertAlmostEqual(backfill.reserve_request(self.db), 0.6)

    def test_http_statuses_retry_without_completing_and_404_completes(self):
        with self.db:
            self.db.execute("INSERT INTO queue(match_id, game_id) VALUES ('NA1_20', 20)")
        session = Mock()
        response = Mock(status_code=429, headers={"Retry-After": "42"})
        session.get.return_value = response
        with patch.object(backfill, "reserve_request", return_value=0), \
             patch.object(backfill, "dotenv_values", return_value={"RIOT_API_KEY": "test-key"}), \
             patch.object(backfill, "defer") as defer:
            self.assertFalse(backfill.fetch_one(self.db, session, "NA1_20"))
            defer.assert_called_with(self.db, 42.0)
            response.status_code = 403
            self.assertFalse(backfill.fetch_one(self.db, session, "NA1_20"))
            for status in (500, 502, 503, 504):
                response.status_code = status
                with self.assertRaises(backfill.TransientError):
                    backfill.fetch_one(self.db, session, "NA1_20")
            for error in (requests.ConnectionError(), requests.Timeout()):
                session.get.side_effect = error
                with self.assertRaises(backfill.TransientError):
                    backfill.fetch_one(self.db, session, "NA1_20")
            session.get.side_effect = None
            response.status_code = 404
            self.assertTrue(backfill.fetch_one(self.db, session, "NA1_20"))
        self.assertEqual(self.db.execute("SELECT status FROM queue").fetchone()[0], "not_found_404")
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])

    def test_notification_retries_failed_channel_without_repeating_success(self):
        config = {"NOTIFY_SSH_HOST": "host", "NOTIFY_SSH_USER": "user", "NOTIFY_WEBHOOK_URL": "https://example.test"}
        with patch.object(backfill, "dotenv_values", return_value=config), \
             patch.object(backfill, "notify_windows", side_effect=[False, True]) as ssh, \
             patch.object(backfill, "notify_webhook", return_value=True) as webhook:
            self.assertFalse(backfill.notify(self.db, Mock()))
            self.assertTrue(backfill.notify(self.db, Mock()))
            self.assertEqual(ssh.call_count, 2)
            self.assertEqual(webhook.call_count, 1)


if __name__ == "__main__":
    unittest.main()
