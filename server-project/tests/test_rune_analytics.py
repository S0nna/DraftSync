"""Rune cohort, matchup gating and backfill index regression tests."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from src import build_rune_index, rune_analytics as analytics


def player(keystone: int, won: bool, enemy: int = 2) -> dict:
    return {"keystone_id": keystone, "primary_style": 8000, "sub_style": 8100,
            "perk_ids": [keystone, 1, 2, 3, 4, 5], "stat_perks": [5008, 5008, 5011],
            "won": won, "enemy_id": enemy}


CHAMPIONS = {str(i): {"name": f"Enemy {i}", "tags": ["Fighter", "Tank"], "image": f"Enemy{i}"}
             for i in range(2, 9)}
RUNES = {str(i): {"name": f"Rune {i}"} for i in [1, 2, 3, 4, 5, 8000, 8100, 8005, 8008]}


class AnalysisTests(unittest.TestCase):
    def test_primary_and_low_sample_alternative(self):
        primary = [player(8005, i < 250) for i in range(500)]
        secondary = [player(8008, i < 48) for i in range(50)]
        result = analytics.analyze(primary + secondary, CHAMPIONS, RUNES, {}, "TOP", "1.1.1")
        self.assertEqual(result["primary"]["n"], 500)
        self.assertEqual(result["secondary"][0]["n"], 50)
        self.assertTrue(result["secondary"][0]["low_confidence"])
        self.assertEqual(result["secondary"][0]["primary_minor_slots"][0][0]["id"], 1)
        self.assertEqual([x["id"] for x in result["secondary"][0]["selected_secondary_runes"]], [4, 5])
        self.assertEqual(result["secondary"][0]["selected_secondary_pair"]["n"], 50)
        self.assertEqual(result["secondary"][0]["matchups"]["top_5_champs"][0]["primary_n"], 500)
        self.assertEqual(len(result["secondary"][0]["matchups"]["classes"]), 2)

    def test_pickrate_sample_and_performance_gates(self):
        primary = [player(8005, i < 300) for i in range(500)]
        for candidate in ([player(8008, True) for _ in range(49)],
                          [player(8008, False) for _ in range(100)]):
            self.assertEqual(analytics.analyze(primary + candidate, CHAMPIONS, RUNES, {}, "TOP", "1.1.1")["secondary"], [])
        primary = [player(8005, i < 4900) for i in range(5000)]
        candidate = [player(8008, True) for _ in range(100)]
        self.assertEqual(analytics.analyze(primary + candidate, CHAMPIONS, RUNES, {}, "TOP", "1.1.1")["secondary"], [])

    def test_three_matchups_can_qualify_despite_poor_overall_wilson(self):
        primary, secondary = [], []
        for enemy in (2, 3, 4):
            primary += [player(8005, i < 10, enemy) for i in range(30)]
            secondary += [player(8008, i < 20, enemy) for i in range(30)]
        primary += [player(8005, True, 5) for _ in range(410)]
        secondary += [player(8008, False, 5) for _ in range(110)]
        result = analytics.analyze(primary + secondary, CHAMPIONS, RUNES, {"TOP": {"Enemy 2": "Tank lane"}}, "TOP", "1.1.1")
        self.assertEqual(len(result["secondary"]), 1)
        matchup = result["secondary"][0]["matchups"]
        self.assertEqual(len(matchup["top_5_champs"]), 3)
        self.assertEqual(matchup["archetypes"][0]["name"], "Tank lane")
        self.assertEqual(matchup["archetypes"][0]["secondary_n"], 30)

    def test_alternatives_are_capped_and_sorted_by_wilson(self):
        primary = [player(8005, i < 500) for i in range(1000)]
        alternatives = []
        for key, wins in ((8006, 160), (8007, 180), (8008, 190)):
            alternatives += [player(key, i < wins) for i in range(200)]
        result = analytics.analyze(primary + alternatives, CHAMPIONS, RUNES, {}, "TOP", "1.1.1")
        self.assertEqual([row["keystone"]["id"] for row in result["secondary"]], [8008, 8007])
        self.assertTrue(all(not row["low_confidence"] for row in result["secondary"]))

    def test_empty_and_sparse_matchups(self):
        self.assertIsNone(analytics.analyze([], CHAMPIONS, RUNES, {}, "TOP", "1.1.1")["primary"])
        a = [player(8005, True, 2) for _ in range(24)]
        b = [player(8008, True, 2) for _ in range(30)]
        result = analytics._matchups(a, b, CHAMPIONS, {}, "TOP", "1.1.1")
        self.assertEqual(result, {"top_5_champs": [], "archetypes": [], "classes": []})


class FakeResponse:
    def __init__(self, value):
        self.value = value

    def raise_for_status(self):
        pass

    def json(self):
        return self.value


class FakeSession:
    def get(self, url, timeout):
        if url == build_rune_index.VERSIONS_URL:
            return FakeResponse(["1.1.1"])
        if url.endswith("champion.json"):
            return FakeResponse({"data": {"A": {"key": "1", "name": "A", "id": "A", "tags": ["Fighter"]}}})
        return FakeResponse([{"id": 8000, "name": "Precision", "icon": "tree.png",
                              "slots": [{"runes": [{"id": 8008, "name": "First", "icon": "first.png"},
                                                   {"id": 8005, "name": "Second", "icon": "second.png"}]}]}])


class IndexTests(unittest.TestCase):
    def test_backfill_join_uses_identity_and_unique_opponent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            matches = root / "matches.parquet"
            perks = root / "perks.parquet"
            output = root / "runes.duckdb"
            roster = [{"participant_id": 1, "champion_id": 1, "team_id": 100},
                      {"participant_id": 6, "champion_id": 2, "team_id": 200}]
            pq.write_table(pa.Table.from_pylist([{"match_id": "M", "game_version": "1.1",
                                                  "blue_win": True, "roster": roster}]), matches)
            def row(pid, champ, team):
                return {"match_id": "M", "participant_id": pid, "champion_id": champ, "team_id": team,
                        "role": "TOP", "primary_style": 8000, "sub_style": 8100,
                        "keystone_id": 8005, "perk_ids": [8005, 1, 2, 3, 4, 5],
                        "stat_perks": [5008, 5008, 5011]}
            pq.write_table(pa.Table.from_pylist([row(1, 1, 100), row(6, 2, 200)]), perks)
            build_rune_index.build(perks, matches, output, FakeSession())
            db = duckdb.connect(str(output), read_only=True)
            try:
                self.assertEqual(db.execute("SELECT champion_id, won, enemy_id FROM players ORDER BY champion_id").fetchall(),
                                 [(1, True, 2), (2, False, 1)])
                self.assertEqual(json.loads(db.execute("SELECT champions FROM metadata").fetchone()[0])["1"]["name"], "A")
                runes = json.loads(db.execute("SELECT runes FROM metadata").fetchone()[0])
                self.assertEqual(list(runes), ["8000", "8008", "8005"])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
