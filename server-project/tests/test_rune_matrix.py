"""Tests for observational rune matrices and scored frame extraction."""
from __future__ import annotations

import unittest
from unittest.mock import patch

import polars as pl
from pydantic import ValidationError

from src import api, build_rune_wpa, rune_matrix
from src.rune_analytics import RuneInputError


def row(key=8005, primary=1, secondary=(4, 5), shard=5008, wpa=.1, enemy=2):
    return {"keystone_id": key, "primary_style": 8000, "sub_style": 8100,
            "perk_ids": [key, primary, 2, 3, *secondary], "stat_perks": [shard, 5008, 5011],
            "enemy_id": enemy, "wpa": wpa, "gold_diff": 100, "cs_diff": 3,
            "kills": 1, "deaths": 2}


RUNES = {str(i): {"name": str(i), "slot": slot, "tree_id": tree} for i, slot, tree in
         [(1, 1, 8000), (6, 1, 8000), (9, 1, 8000), (2, 2, 8000), (3, 3, 8000),
          (4, 1, 8100), (5, 2, 8100), (7, 3, 8100), (10, 1, 8200)]}
RUNES.update({"8000": {"name": "Precision", "tree_id": 8000},
              "8100": {"name": "Path A", "tree_id": 8100},
              "8200": {"name": "Path B", "tree_id": 8200}})
CHAMPIONS = {"2": {"name": "Enemy", "image": "Enemy", "tags": ["Fighter"]}}


class FrameMetricTests(unittest.TestCase):
    def test_team_sign_and_missing_fifteen_minute_frame(self):
        players = [{"participant_id": 1, "team_id": 100, "total_gold": 1000, "minions_killed": 20,
                    "jungle_minions_killed": 2, "kills": 1, "deaths": 0},
                   {"participant_id": 6, "team_id": 200, "total_gold": 900, "minions_killed": 18,
                    "jungle_minions_killed": 1, "kills": 0, "deaths": 1}]
        scored = pl.DataFrame([
            {"match_id": "M", "timestamp_ms": 0, "minute": 0., "win_prob": .5, "players": players},
            {"match_id": "M", "timestamp_ms": 900000, "minute": 15., "win_prob": .6, "players": players},
            {"match_id": "N", "timestamp_ms": 0, "minute": 0., "win_prob": .5, "players": players},
        ])
        result = build_rune_wpa.frame_metrics(scored)
        self.assertEqual(len(result), 2)
        self.assertAlmostEqual(result[0]["wpa"], .1)
        self.assertAlmostEqual(result[1]["wpa"], -.1)
        self.assertEqual(result[0]["cs"], 22)


class MatrixTests(unittest.TestCase):
    def analyze(self, rows, selection=None):
        return rune_matrix.analyze(rows, CHAMPIONS, RUNES, {"TOP": {"Enemy": "Poke / Ranged Harass"}},
                                   {"_verified_patches": ["1.1"],
                                    "8008": {"mechanic": "mechanic", "archetypes": {"Poke / Ranged Harass": "sustain"}}},
                                   "TOP", "1.1.1", selection or {})

    def test_options_condition_on_other_selections_and_keep_missing_wpa_explicit(self):
        rows = [row(primary=1, wpa=.2), row(primary=1, wpa=None), row(primary=6, wpa=-.1)]
        result = self.analyze(rows, {"keystone": 8005, "primary": [1, None, None]})
        option = next(x for x in result["groups"][0]["options"] if x["id"] == 1)
        self.assertEqual((option["n"], option["wpa_n"], option["pick_rate"]), (2, 1, 2 / 3))
        self.assertAlmostEqual(option["wpa"], .2)
        shard = result["groups"][-3]["options"][0]
        self.assertEqual((shard["n"], shard["wpa_n"]), (2, 1))

    def test_secondary_choices_are_conditioned_on_other_rune(self):
        rows = [row(secondary=(4, 5)), row(secondary=(4, 7)), row(secondary=(5, 7))]
        result = self.analyze(rows, {"secondary_path": 8100, "secondary": [4]})
        options = next(group for group in result["groups"] if group["key"] == "secondary")["options"]
        option = next(item for item in options if item["id"] == 5)
        self.assertEqual((option["n"], option["pick_rate"]), (1, .5))

    def test_unobserved_legal_options_are_available_without_fabricated_wpa(self):
        result = self.analyze([row()], {"primary": [9, None, None], "secondary_path": 8200,
                                        "secondary": [10]})
        option = next(x for x in result["groups"][0]["options"] if x["id"] == 9)
        self.assertEqual(option["n"], 0)
        self.assertIsNone(option["wpa"])
        self.assertEqual(result["selected"]["n"], 0)

    def test_keystone_comparison_uses_smoothed_wpa_and_curated_context(self):
        rows = [row(wpa=.1) for _ in range(50)] + [row(key=8008, wpa=.2) for _ in range(30)]
        result = self.analyze(rows)
        alternative = result["keystones"][1]
        matchup = alternative["matchups"]["top_5_champs"][0]
        self.assertAlmostEqual(matchup["delta"], 6 / 42 - 5 / 62)
        self.assertEqual(matchup["archetype"], "Poke / Ranged Harass")
        self.assertEqual(matchup["explanation"], "sustain")
        self.assertEqual(matchup["gold_n"], 30)
        self.assertTrue(matchup["low_sample"])

    def test_keystones_keep_their_primary_tree_and_unobserved_trees(self):
        domination = {**row(key=8112), "primary_style": 8100}
        result = self.analyze([row(), domination])
        self.assertEqual({item["id"]: item["tree_id"] for item in result["keystones"]},
                         {8005: 8000, 8112: 8100})
        self.assertEqual({item["id"] for item in result["trees"]}, {8000, 8100, 8200})

    def test_positions_follow_metadata_order_not_pick_rate_or_id(self):
        runes = {
            "8008": {"name": "First keystone", "tree_id": 8000, "slot": 0},
            "8005": {"name": "Second keystone", "tree_id": 8000, "slot": 0},
            "9": {"name": "First primary", "tree_id": 8000, "slot": 1},
            "1": {"name": "Second primary", "tree_id": 8000, "slot": 1},
            "8": {"name": "First secondary", "tree_id": 8100, "slot": 1},
            "4": {"name": "Second secondary", "tree_id": 8100, "slot": 1},
            **{key: value for key, value in RUNES.items() if key not in {"9", "1", "4"}},
        }
        result = rune_matrix.analyze([row(), row(), row(key=8008), row(key=9999)],
                                     CHAMPIONS, runes, {}, {}, "TOP", "1.1.1",
                                     {"secondary_path": 8100})
        keystones = {item["id"]: item["position"] for item in result["keystones"]}
        self.assertEqual(keystones, {8005: 1, 8008: 0, 9999: None})
        primary = {item["id"]: item["position"] for item in result["groups"][0]["options"]}
        self.assertEqual((primary[9], primary[1]), (0, 1))
        secondary = next(group for group in result["groups"] if group["key"] == "secondary")
        positions = {item["id"]: item["position"] for item in secondary["options"]}
        self.assertEqual((positions[8], positions[4]), (0, 1))

    def test_shard_positions_are_patch_scoped(self):
        result = rune_matrix.analyze([row()], CHAMPIONS, RUNES, {}, {}, "TOP", "16.23.1", {})
        shards = [{item["id"]: item["position"] for item in group["options"]}
                  for group in result["groups"] if group["key"].startswith("shard_")]
        self.assertEqual(shards, [{5008: 0, 5005: 1, 5007: 2},
                                  {5008: 0, 5010: 1, 5001: 2},
                                  {5011: 0, 5013: 1, 5001: 2}])
        unknown_patch = self.analyze([row()])
        self.assertIsNone(unknown_patch["groups"][-3]["options"][0]["position"])

    def test_unmapped_and_sparse_buckets_are_excluded(self):
        rows = [row(wpa=.1) for _ in range(30)] + [row(key=8008, wpa=.2) for _ in range(24)]
        result = self.analyze(rows)
        self.assertFalse(result["keystones"][1]["matchups"]["top_5_champs"])
        self.assertEqual(self.analyze([])["groups"], [])
        with self.assertRaises(RuneInputError):
            self.analyze(rows, {"secondary_path": 8100, "secondary": [4, 4]})

    def test_api_response_and_invalid_selection(self):
        response = {"champion": "Example", "role": "TOP", "patch": "1.1",
                    "data_dragon_version": "1.1.1", **self.analyze([row()])}
        with patch.object(rune_matrix, "rune_matrix", return_value=response):
            request = api.RuneMatrixRequest(champion="Example", role="TOP", patch="1.1")
            result = api.RuneMatrixResponse.model_validate(api.rune_explorer(request))
            self.assertEqual(result.keystones[0].wpa_n, 1)
            self.assertEqual(result.keystones[0].tree_id, 8000)
            self.assertIsNone(result.keystones[0].position)
            self.assertIn(8200, [tree.id for tree in result.trees])
            with self.assertRaises(ValidationError):
                api.RuneMatrixRequest(champion="Example", role="TOP", patch="1.1", selection={"primary": [1]})


if __name__ == "__main__":
    unittest.main()
