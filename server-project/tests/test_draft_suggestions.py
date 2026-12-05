"""Training, fallback-prior and inference tests for draft recommendations."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from src import api, draft_suggestions, explorer_data, train_draft_model


ROLES = ("TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY")
ARCHETYPES = {
    "TOP": {
        "TOP-0": "Sustained Duelist / Skirmisher",
        "TOP-1": "Frontline / Tank",
    }
}


def match_row(index: int) -> dict:
    roster = []
    for team_id, offset in ((100, 0), (200, 1)):
        for role_index, role in enumerate(ROLES):
            champion = f"{role}-{(index + offset + role_index) % 4}"
            roster.append({
                "participant_id": team_id + role_index + 1,
                "team_id": team_id,
                "role": role,
                "champion_id": role_index * 10 + (index + offset) % 4,
                "champion": champion,
                "keystone": None,
                "primary_tree": None,
                "secondary_tree": None,
                "primary_runes": [],
                "secondary_runes": [],
                "sub_runes": [],
                "stat_shards": [],
            })
    return {
        "match_id": f"NA1_{index + 1000}",
        "game_version": "16.23",
        "blue_win": index % 2 == 0,
        "roster": roster,
    }


class DraftModelTests(unittest.TestCase):
    def test_exact_prior_dominates_archetype_prior_and_missing_data_falls_back(self) -> None:
        bundle = {
            "archetypes": {
                "TOP": {
                    "Candidate": "Sustained Duelist / Skirmisher",
                    "Opponent": "Frontline / Tank",
                }
            },
            "priors": {
                "baseline": {("16.23", "TOP", "Candidate"): [100, 50]},
                "role": {("16.23", "TOP"): [100, 50]},
                "exact": {("16.23", "TOP", "Candidate", "Opponent"): [100, 70]},
                "archetype": {
                    ("16.23", "TOP", "Sustained Duelist / Skirmisher", "Frontline / Tank"): [100, 80]
                },
            },
        }
        specific = draft_suggestions._matchup_stats(
            bundle, "16.23", "TOP", "Candidate", "Opponent", 0.5
        )
        self.assertGreater(specific["blended_delta"], 0)
        self.assertLess(specific["blended_delta"], specific["exact_delta"])
        self.assertEqual(specific["exact_n"], 100)
        bundle["priors"]["exact"] = {}
        sparse = draft_suggestions._matchup_stats(
            bundle, "16.23", "TOP", "Candidate", "Opponent", 0.5
        )
        self.assertAlmostEqual(sparse["blended_delta"], 0.35 * sparse["archetype_delta"])
        unmapped = draft_suggestions._matchup_stats(
            bundle, "16.23", "TOP", "Candidate", "Unmapped", 0.5
        )
        self.assertEqual(unmapped["archetype_n"], 0)
        self.assertEqual(unmapped["blended_delta"], 0.0)

    def test_training_evaluation_and_unmapped_inference_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            index = root / "matches_index.parquet"
            pq.write_table(pa.Table.from_pylist([match_row(i) for i in range(80)]), index)
            archetypes = root / "archetypes.json"
            archetypes.write_text(json.dumps(ARCHETYPES), encoding="utf-8")
            output = root / "models" / "v-test"

            metrics = train_draft_model.train(
                index, output, version="v-test", test_size=0.2,
                n_estimators=12, archetypes_path=archetypes,
            )
            evaluation = metrics["evaluation"]
            self.assertEqual(metrics["valid_matches"], 80)
            self.assertEqual(metrics["test_matches"], 16)
            self.assertGreater(metrics["validation_matches"], 0)
            self.assertIsNotNone(evaluation["log_loss"])
            self.assertIsNotNone(metrics["raw_test_evaluation"]["log_loss"])
            self.assertIsNotNone(evaluation["roc_auc"])
            self.assertIsNotNone(evaluation["top_1_accuracy"])
            self.assertGreater(evaluation["top_1_comparisons"], 0)
            self.assertTrue((output / "model.joblib").is_file())
            self.assertTrue((output / "metrics.json").is_file())
            self.assertTrue((output / "metadata.json").is_file())

            options = draft_suggestions.draft_options(output / "model.joblib")
            self.assertEqual(options["roles"], list(ROLES))
            self.assertEqual(options["patches"], ["16.23"])
            self.assertIn("TOP-1", options["champions"])
            self.assertEqual(len(options["champions"]), len(set(options["champions"])))

            with patch.object(draft_suggestions, "MIN_CANDIDATE_GAMES", 0), \
                 patch.object(draft_suggestions, "MIN_ROLE_PICK_RATE", 0):
                result = draft_suggestions.recommend(
                    "TOP", ["JUNGLE-2"], ["TOP-1"], patch="16.23.1",
                    model_path=output / "model.joblib",
                )
            self.assertEqual(result["patch"], "16.23")
            self.assertEqual(result["role"], "TOP")
            picks = result["recommendations"]
            self.assertEqual(len(picks), 3)
            self.assertEqual([pick["score"] for pick in picks],
                             sorted((pick["score"] for pick in picks), reverse=True))
            self.assertNotIn("JUNGLE-2", [pick["champion"] for pick in picks])
            self.assertNotIn("TOP-1", [pick["champion"] for pick in picks])
            self.assertTrue(all(0 <= pick["sample_size_confidence"] <= 1 for pick in picks))
            self.assertTrue(all(pick["sample_size_confidence"] < 1 for pick in picks))
            self.assertTrue(all("exact" in pick["matchup_context"] for pick in picks))
            unmapped = next(pick for pick in picks if pick["champion"] == "TOP-2")
            self.assertIsNone(unmapped["matchup_context"]["candidate_archetype"])
            self.assertTrue(math.isfinite(unmapped["score"]))
            self.assertTrue(math.isfinite(unmapped["matchup_context"]["prior_delta"]))

    def test_candidate_filter_boundaries_and_empty_results(self) -> None:
        model = Mock()
        model.predict_proba.side_effect = lambda matrix: np.tile([0.45, 0.55], (len(matrix), 1))
        calibrator = Mock()
        calibrator.predict.side_effect = lambda probabilities: probabilities
        names = ["BelowGames", "AtFloor", "BelowRate", "Low", "AtWarningBoundary", "Drafted"]
        counts = [199, 500, 499, 999, 1000, 5000]
        bundle = {
            "version": "test", "patches": ["16.23"],
            "name_map": {name.casefold(): name for name in names},
            "champions_by_role": {"TOP": names},
            "archetypes": {}, "calibration_method": "isotonic",
            "model": model, "calibrator": calibrator,
            "category_maps": {name: {} for name in draft_suggestions.CATEGORICAL_FEATURES},
            "priors": {
                "baseline": {("16.23", "TOP", name): [count, count // 2]
                             for name, count in zip(names, counts)},
                "role": {("16.23", "TOP"): [100000, 50000]},
                "exact": {}, "archetype": {},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.joblib"
            path.touch()
            with patch.object(draft_suggestions, "_load_bundle", return_value=bundle):
                result = draft_suggestions.recommend("TOP", ["Drafted"], ["BelowGames"], model_path=path)
                self.assertEqual(result["filtering"]["filtered_candidates"], 1)
                picks = {pick["champion"]: pick for pick in result["recommendations"]}
                self.assertEqual(set(picks), {"AtFloor", "Low", "AtWarningBoundary"})
                self.assertEqual(picks["AtFloor"]["role_pick_rate"], 0.005)
                self.assertTrue(picks["AtFloor"]["low_sample"])
                self.assertTrue(picks["Low"]["low_sample"])
                self.assertFalse(picks["AtWarningBoundary"]["low_sample"])
                self.assertEqual(picks["Low"]["matchup_context"]["exact"][0]["n"], 0)
                self.assertEqual(model.predict_proba.call_args.args[0].shape[0], 3)

                overall = draft_suggestions.recommend("TOP", [], [], model_path=path, limit=1)
                personal = draft_suggestions.recommend(
                    "TOP", [], [], model_path=path, limit=1,
                    banned_champions=["Drafted"],
                    personal_pool=["AtFloor", "Low", "BelowGames", "Drafted"],
                )
                banned_overall = draft_suggestions.recommend(
                    "TOP", [], [], model_path=path, limit=1, banned_champions=["Drafted"])
                self.assertEqual(personal["recommendations"], banned_overall["recommendations"])
                self.assertEqual(personal["filtering"], banned_overall["filtering"])
                self.assertEqual(
                    {row["champion"] for row in personal["personal_pool"]["recommendations"]},
                    {"AtFloor", "Low"},
                )
                self.assertEqual(
                    {row["champion"]: row["reason"] for row in personal["personal_pool"]["unavailable"]},
                    {"BelowGames": "below sample or pick-rate floor", "Drafted": "picked or banned"},
                )
                same_draft = draft_suggestions.recommend(
                    "TOP", [], [], model_path=path, limit=1, personal_pool=["Low"])
                self.assertEqual(same_draft["recommendations"], overall["recommendations"])

                bundle["priors"]["role"][("16.23", "TOP")] = [200000, 100000]
                bundle["champions_by_role"]["TOP"] = ["AtWarningBoundary", "Low"]
                result = draft_suggestions.recommend("TOP", [], [], model_path=path)
                self.assertEqual(len(result["recommendations"]), 1)
                self.assertTrue(result["recommendations"][0]["low_sample"])

                bundle["priors"]["role"][("16.23", "TOP")] = [40000, 20000]
                bundle["priors"]["baseline"][("16.23", "TOP", "AtFloor")] = [200, 100]
                bundle["champions_by_role"]["TOP"] = ["AtFloor", "BelowGames"]
                result = draft_suggestions.recommend("TOP", [], [], model_path=path)
                self.assertEqual([pick["champion"] for pick in result["recommendations"]], ["AtFloor"])
                self.assertEqual(result["filtering"]["filtered_candidates"], 1)
                model.reset_mock()
                bundle["priors"]["baseline"][("16.23", "TOP", "AtFloor")] = [199, 100]
                result = draft_suggestions.recommend("TOP", [], [], model_path=path)
                self.assertEqual(result["recommendations"], [])
                self.assertEqual(result["filtering"]["filtered_candidates"], 2)
                model.predict_proba.assert_not_called()
                result = draft_suggestions.recommend("TOP", ["AtFloor", "BelowGames"], [], model_path=path)
                self.assertEqual(result["recommendations"], [])
                self.assertEqual(result["filtering"]["undrafted_candidates"], 0)

    def test_request_validation_and_api_route(self) -> None:
        request = api.DraftSuggestionRequest(
            role="MID", allied_champions=["Annie"], enemy_champions=["Ahri"], limit=3,
        )
        expected = {"role": "MIDDLE", "patch": None, "recommendations": []}
        with patch.object(draft_suggestions, "recommend", return_value=expected) as recommend:
            result = api.draft_suggestions(request)
        recommend.assert_called_once_with(
            "MID", ["Annie"], ["Ahri"], patch=None, limit=3,
            allied_roles=None, enemy_roles=None,
        )
        self.assertEqual(result, expected)
        role_request = api.DraftSuggestionRequest(
            role="TOP", enemy_champions=["Ahri", "Annie"],
            enemy_roles={"TOP": "Ahri", "JUNGLE": "Annie"},
        )
        with patch.object(draft_suggestions, "recommend", return_value=expected) as recommend:
            api.draft_suggestions(role_request)
        self.assertEqual(recommend.call_args.kwargs["enemy_roles"], {"TOP": "Ahri", "JUNGLE": "Annie"})
        with patch.object(draft_suggestions, "recommend", side_effect=FileNotFoundError("missing index")):
            with self.assertRaises(api.HTTPException) as error:
                api.draft_suggestions(role_request)
            self.assertEqual(error.exception.status_code, 503)
        with patch.object(draft_suggestions, "draft_options", return_value={"champions": ["Annie"]}):
            self.assertEqual(api.draft_suggestion_options(), {"champions": ["Annie"]})
        with patch.object(draft_suggestions, "draft_options", side_effect=FileNotFoundError("missing model")):
            with self.assertRaises(api.HTTPException) as error:
                api.draft_suggestion_options()
            self.assertEqual(error.exception.status_code, 503)

    def test_unknown_roles_and_duplicate_champions_fail_explicitly(self) -> None:
        with self.assertRaises(draft_suggestions.DraftInputError):
            draft_suggestions.canonical_role("UNKNOWN")
        with self.assertRaises(draft_suggestions.DraftInputError):
            draft_suggestions._resolve_names(
                ["Annie", " annie "], {"annie": "Annie"}, "Allied"
            )

    def test_role_aware_matchup_ranking_and_ties(self) -> None:
        model = Mock()
        model.predict_proba.side_effect = lambda matrix: np.tile([0.5, 0.5], (len(matrix), 1))
        calibrator = Mock()
        calibrator.predict.side_effect = lambda values: values
        names = ["A", "B", "Opponent", "Jungler"]
        bundle = {
            "version": "test", "patches": ["16.23"],
            "name_map": {name.casefold(): name for name in names},
            "champions_by_role": {"TOP": ["B", "A"]}, "archetypes": {},
            "calibration_method": "isotonic", "model": model, "calibrator": calibrator,
            "category_maps": {name: {} for name in draft_suggestions.CATEGORICAL_FEATURES},
            "priors": {
                "baseline": {("16.23", "TOP", "A"): [600, 300],
                             ("16.23", "TOP", "B"): [600, 330]},
                "role": {("16.23", "TOP"): [10000, 5000]},
                "exact": {("16.23", "TOP", "A", "Opponent"): [100, 70],
                          ("16.23", "TOP", "B", "Opponent"): [100, 25]},
                "archetype": {},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "model.joblib"
            path.touch()
            with patch.object(draft_suggestions, "_load_bundle", return_value=bundle), \
                 patch.object(explorer_data, "enemy_jungle_matchups",
                              return_value={"A": (100, 40), "B": (100, 60)}) as jungle:
                result = draft_suggestions.recommend(
                    "TOP", [], ["Opponent", "Jungler"], model_path=path,
                    enemy_roles={"TOP": "Opponent", "JUNGLE": "Jungler"},
                )
                self.assertEqual([pick["champion"] for pick in result["recommendations"]], ["A", "B"])
                a = result["recommendations"][0]
                self.assertEqual(a["matchup_context"]["lane"]["exact_raw_rate"], 0.7)
                self.assertAlmostEqual(a["matchup_context"]["lane"]["exact_delta"],
                                       (70 + 20 * a["baseline_win_rate"]) / 120 - a["baseline_win_rate"])
                self.assertEqual(a["matchup_context"]["jungle"]["raw_win_rate"], 0.4)
                self.assertGreater(a["score_components"]["lane"], 0)
                self.assertLess(a["score_components"]["jungle"], 0)
                self.assertAlmostEqual(a["score"], sum(a["score_components"].values()))
                jungle.assert_called_once_with("16.23", "TOP", "Jungler")

                swapped = draft_suggestions.recommend(
                    "TOP", [], ["Opponent", "Jungler"], model_path=path,
                    enemy_roles={"JUNGLE": "Opponent", "TOP": "Jungler"},
                )
                self.assertEqual(swapped["recommendations"][0]["matchup_context"]["lane"]["against"], "Jungler")
                self.assertNotEqual(result["recommendations"][0]["score"], swapped["recommendations"][0]["score"])
                with self.assertRaises(draft_suggestions.DraftInputError):
                    draft_suggestions.recommend("TOP", [], ["Opponent"], model_path=path,
                                               enemy_roles={"TOP": "Jungler"})
                with self.assertRaises(draft_suggestions.DraftInputError):
                    draft_suggestions.recommend("TOP", ["A"], [], model_path=path,
                                               allied_roles={"TOP": "A"})
                with self.assertRaises(draft_suggestions.DraftInputError):
                    draft_suggestions.recommend("TOP", [], ["Opponent", "Jungler"], model_path=path,
                                               enemy_roles={"MID": "Opponent", "MIDDLE": "Jungler"})

                bundle["champions_by_role"]["JUNGLE"] = ["A"]
                bundle["priors"]["baseline"][("16.23", "JUNGLE", "A")] = [600, 300]
                bundle["priors"]["role"][("16.23", "JUNGLE")] = [10000, 5000]
                bundle["priors"]["exact"][("16.23", "JUNGLE", "A", "Jungler")] = [100, 60]
                jungle.reset_mock()
                jg = draft_suggestions.recommend("JUNGLE", [], ["Jungler"], model_path=path,
                                                 enemy_roles={"JUNGLE": "Jungler"})
                self.assertIsNotNone(jg["recommendations"][0]["matchup_context"]["lane"])
                self.assertIsNone(jg["recommendations"][0]["matchup_context"]["jungle"])
                jungle.assert_not_called()

                bundle["priors"]["baseline"][("16.23", "TOP", "A")] = [600, 300]
                bundle["priors"]["baseline"][("16.23", "TOP", "D")] = [600, 300]
                bundle["champions_by_role"]["TOP"] = ["A", "D"]
                shuffler = Mock()
                shuffler.shuffle.side_effect = lambda rows: rows.reverse()
                with patch.object(draft_suggestions.random, "Random", return_value=shuffler):
                    result = draft_suggestions.recommend("TOP", [], [], model_path=path)
                self.assertEqual([pick["champion"] for pick in result["recommendations"]], ["D", "A"])
                self.assertEqual([pick["rank"] for pick in result["recommendations"]], [1, 1])

    def test_jungle_index_uses_opposing_unique_roles_and_patch(self) -> None:
        connection = duckdb.connect()
        connection.execute("""CREATE TABLE participants_index
            (match_id VARCHAR, game_version VARCHAR, team_id INTEGER, role VARCHAR,
             champion VARCHAR, role_unique BOOLEAN, won BOOLEAN)""")
        connection.executemany("INSERT INTO participants_index VALUES (?, ?, ?, ?, ?, ?, ?)", [
            ("1", "16.23", 100, "TOP", "A", True, True),
            ("1", "16.23", 200, "JUNGLE", "J", True, False),
            ("2", "16.23", 100, "TOP", "A", True, False),
            ("2", "16.23", 200, "JUNGLE", "J", False, True),
            ("3", "16.22", 100, "TOP", "A", True, True),
            ("3", "16.22", 200, "JUNGLE", "J", True, False),
            ("4", "16.23", 100, "TOP", "B", True, False),
            ("4", "16.23", 100, "JUNGLE", "J", True, False),
        ])
        with patch.object(explorer_data, "_connect", return_value=connection):
            self.assertEqual(explorer_data.enemy_jungle_matchups("16.23", "TOP", "J"), {"A": (1, 1)})


if __name__ == "__main__":
    unittest.main()
