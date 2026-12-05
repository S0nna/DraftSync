"""Tests for indexed win-probability charts."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import poc_win_prob_chart as chart
import on_demand_match as demand


class ChartTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.processed = Path(self.temp.name)
        (self.processed / "frames.parquet").mkdir()
        pq.write_table(pa.table({
            "match_id": ["M1"], "source_file": ["part-000.parquet"],
            "roster": [[{"participant_id": 1, "team_id": 100, "role": "TOP", "champion": "Test"}]],
        }), self.processed / "matches_index.parquet")
        pq.write_table(pa.table({
            "match_id": ["M1", "M2", "M1"],
            "timestamp_ms": [60000, 0, 0],
            "minute": [1.0, 0.0, 0.0],
            "feature": [2.0, 9.0, 1.0],
        }), self.processed / "frames.parquet" / "part-000.parquet")

    def test_loads_only_indexed_match_in_time_order(self) -> None:
        with patch.object(demand, "PROCESSED", self.processed), \
             patch.object(demand, "_artifacts", return_value=(None, None, ["minute", "feature"], "")):
            frames, participants = demand.load_indexed_match(None)
            self.assertEqual(frames["match_id"].to_list(), ["M1", "M1"])
            self.assertEqual(frames["feature"].to_list(), [1.0, 2.0])
            self.assertEqual(participants[0]["teamId"], 100)
            self.assertIsNone(participants[0]["puuid"])
            with self.assertRaisesRegex(ValueError, "Match not found"):
                demand.load_indexed_match("missing")

    def test_invalid_or_missing_partition_is_reported(self) -> None:
        with patch.object(demand, "PROCESSED", self.processed):
            for source in ("../part-000.parquet", "part-missing.parquet"):
                pq.write_table(pa.table({"match_id": ["M1"], "source_file": [source]}),
                               self.processed / "matches_index.parquet")
                with self.subTest(source=source), self.assertRaises((ValueError, FileNotFoundError)):
                    demand.load_indexed_match("M1")

    def test_exact_normalized_missing_and_ambiguous_ids(self) -> None:
        index = self.processed / "matches_index.parquet"
        pq.write_table(pa.table({
            "match_id": ["NA1_123", "EUW1_123", "NA1_456"],
            "source_file": ["part-000.parquet"] * 3,
        }), index)
        with duckdb.connect() as connection:
            for value, expected in (("NA1_123", "NA1_123"), (" na1-123 ", "NA1_123"),
                                    ("456", "NA1_456"), (" 456 ", "NA1_456")):
                with self.subTest(value=value):
                    self.assertEqual(demand.resolve_match(connection, index, value)[0], expected)
            with self.assertRaisesRegex(ValueError, "Ambiguous match ID.*EUW1_123.*NA1_123.*Sample match IDs"):
                demand.resolve_match(connection, index, "123")
            for missing in ("999", "KR_123", "NA1_123' OR 1=1 --"):
                with self.subTest(value=missing), self.assertRaisesRegex(ValueError, "Match not found.*Sample match IDs"):
                    demand.resolve_match(connection, index, missing)

    def test_red_flips_probability_and_swing_and_writes_png(self) -> None:
        scored = pl.DataFrame({
            "match_id": ["M1", "M1"], "minute": [0.0, 1.0],
            "win_prob": [0.25, 0.6], "wpa_delta": [0.0, 0.35],
        })
        with patch.object(chart, "score_match_wpa", return_value=scored):
            red = chart.score_frames(scored, "red")
        self.assertAlmostEqual(red["win_prob"][0], 0.75)
        self.assertAlmostEqual(red["win_prob"][1], 0.4)
        self.assertAlmostEqual(red["wpa_delta"][1], -0.35)
        output = self.processed / "chart.png"
        chart.save_chart(red, "red", output)
        self.assertEqual(output.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()
