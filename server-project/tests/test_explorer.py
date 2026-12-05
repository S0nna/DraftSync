"""Focused tests for item attribution and the read-only explorer."""
from __future__ import annotations

import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import duckdb
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import build_indexes
import explorer_data
import explore
from participant_index import build_participant_index
from src import api


class IndexTests(unittest.TestCase):
    def test_sample_build_requires_separate_output_directory(self) -> None:
        result = subprocess.run([sys.executable, str(ROOT / "src" / "build_indexes.py"), "--limit-parts", "1"],
                                capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires a separate --output-dir", result.stderr)

    def test_participant_runes_and_order(self) -> None:
        rune_map = {
            "8000": {"name": "Precision"}, "8100": {"name": "Domination"},
            "8005": {"name": "Press the Attack", "is_keystone": True},
            "9111": {"name": "Triumph", "is_keystone": False},
            "8135": {"name": "Treasure Hunter", "is_keystone": False},
        }
        participants = [
            {"participantId": 1, "teamId": 100, "role": "TOP", "championId": 1,
             "perks": {"styles": [
                 {"description": "primaryStyle", "style": 8000, "selections": [{"perk": 8005}, {"perk": 9111}]},
                 {"description": "subStyle", "style": 8100, "selections": [{"perk": 8135}]},
             ], "statPerks": {"offense": 5008}}},
            {"participantId": 6, "teamId": 200, "role": "TOP", "championId": 2},
        ]
        roster = build_indexes.participant_roster(participants, {"1": "Annie", "2": "Olaf"}, rune_map)
        self.assertEqual((roster[0]["keystone"], roster[0]["secondary_tree"]), ("Press the Attack", "Domination"))
        self.assertEqual(roster[0]["sub_runes"], ["Triumph", "Treasure Hunter"])
        self.assertEqual(roster[0]["stat_shards"], [5008])
        self.assertIsNone(roster[1]["keystone"])
        frames = pl.DataFrame([
            {"match_id": "NA1_1", "patch": "1", "minute": float(i), "timestamp_ms": i * 60000,
             "blue_win": True, "gold_diff": 0.0, "wpa_delta": 0.1,
             "players": [{"participant_id": 1, "team_id": 100, "role": "TOP", "items": list(range(1, i + 1))}]}
            for i in range(5)
        ])
        with patch.object(build_indexes, "score_match_wpa", return_value=frames):
            matches, events = build_indexes.build_part(frames, "p.parquet", {i: {"name": str(i)} for i in range(1, 5)}, {"NA1_1": roster})
        self.assertEqual([event["item_slot_order"] for event in events], ["1", "2", "3", "4+"])
        self.assertEqual(events[0]["lane_opponent"], "Olaf")
        self.assertEqual(events[0]["won"], 1)
        self.assertEqual(matches[0]["blue_top_keystone"], "Press the Attack")

    def test_same_frame_order_uses_purchase_events(self) -> None:
        rows = [
            {"match_id": "NA1_1", "patch": "1", "minute": 0.0, "timestamp_ms": 0,
             "blue_win": True, "gold_diff": 0.0, "wpa_delta": 0.0,
             "players": [{"participant_id": 1, "team_id": 100, "role": "TOP", "items": []}],
             "events": []},
            {"match_id": "NA1_1", "patch": "1", "minute": 1.0, "timestamp_ms": 60000,
             "blue_win": True, "gold_diff": 0.0, "wpa_delta": 0.1,
             "players": [{"participant_id": 1, "team_id": 100, "role": "TOP", "items": [2, 1]}],
             "events": [{"type": "ITEM_PURCHASED", "participant_id": 1, "item_id": 1, "timestamp": 1},
                        {"type": "ITEM_PURCHASED", "participant_id": 1, "item_id": 2, "timestamp": 2}]},
        ]
        frame = pl.DataFrame(rows, strict=False)
        with patch.object(build_indexes, "score_match_wpa", return_value=frame):
            _, events = build_indexes.build_part(frame, "p.parquet", {1: {"name": "First"}, 2: {"name": "Second"}})
        self.assertEqual([(e["item_id"], e["item_slot_order"]) for e in events], [(1, "1"), (2, "2")])
        rows[1]["events"] = []
        frame = pl.DataFrame(rows, strict=False)
        with patch.object(build_indexes, "score_match_wpa", return_value=frame):
            _, events = build_indexes.build_part(frame, "p.parquet", {1: {"name": "First"}, 2: {"name": "Second"}})
        self.assertTrue(all(e["item_slot_order"] is None for e in events))

    def test_purchase_sold_same_frame_is_kept_but_undo_is_excluded(self) -> None:
        rows = [
            {"match_id": "NA1_1", "patch": "1", "minute": 0.0, "timestamp_ms": 0,
             "blue_win": True, "gold_diff": 0.0, "wpa_delta": 0.0,
             "players": [{"participant_id": 1, "team_id": 100, "role": "TOP", "items": []}],
             "events": []},
            {"match_id": "NA1_1", "patch": "1", "minute": 2.0, "timestamp_ms": 120000,
             "blue_win": True, "gold_diff": 0.0, "wpa_delta": 0.1,
             "players": [{"participant_id": 1, "team_id": 100, "role": "TOP", "items": [2]}],
             "events": [
                 {"type": "ITEM_PURCHASED", "participant_id": 1, "item_id": 1, "timestamp": 61000},
                 {"type": "ITEM_SOLD", "participant_id": 1, "item_id": 1, "timestamp": 62000},
                 {"type": "ITEM_PURCHASED", "participant_id": 1, "item_id": 2, "timestamp": 63000},
                 {"type": "ITEM_PURCHASED", "participant_id": 1, "item_id": 3, "timestamp": 64000},
                 {"type": "ITEM_UNDO", "participant_id": 1, "before_id": 3, "timestamp": 65000},
             ]},
        ]
        frame = pl.DataFrame(rows, strict=False)
        with patch.object(build_indexes, "score_match_wpa", return_value=frame):
            _, events = build_indexes.build_part(frame, "p.parquet", {i: {"name": str(i)} for i in range(1, 4)})
        self.assertEqual([(e["item_id"], e["item_slot_order"]) for e in events], [(1, "1"), (2, "2")])
        self.assertAlmostEqual(events[0]["minute"], 61000 / 60000)

    def test_inventory_differences_and_team_wpa(self) -> None:
        players = [
            {"participant_id": 1, "team_id": 100, "role": "TOP", "items": []},
            {"participant_id": 6, "team_id": 200, "role": "JUNGLE", "items": []},
        ]
        frame = pl.DataFrame([
            {
                "match_id": "NA1_1", "patch": "1", "minute": 0.0, "timestamp_ms": 0,
                "blue_win": True, "gold_diff": 0.0, "wpa_delta": 0.0, "players": players,
            },
            {
                "match_id": "NA1_1", "patch": "1", "minute": 15.1, "timestamp_ms": 906000,
                "blue_win": True, "gold_diff": 450.0, "wpa_delta": -0.2,
                "players": [
                    {**players[0], "items": [123]},
                    {**players[1], "items": [123]},
                ],
            },
            {
                "match_id": "NA1_1", "patch": "1", "minute": 16.0, "timestamp_ms": 960000,
                "blue_win": True, "gold_diff": 600.0, "wpa_delta": 0.03,
                "players": [
                    {**players[0], "items": [123]},
                    {**players[1], "items": [123]},
                ],
            },
        ], strict=False)
        with patch.object(build_indexes, "score_match_wpa", return_value=frame):
            matches, events = build_indexes.build_part(frame, "part-000.parquet", {123: {"name": "Item"}})
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["gold_diff_15m"], 450.0)
        self.assertAlmostEqual(matches[0]["max_wpa_swing"], 0.2)
        self.assertEqual(len(events), 2)
        self.assertEqual([event["wpa_delta"] for event in events], [-0.2, 0.2])
        self.assertEqual([event["purchaser_win"] for event in events], [True, False])


class SQLTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        sample = ROOT / "data" / "processed" / "champion_sample"
        if not (sample / "matches_index.parquet").exists():
            sample = ROOT / "data" / "processed"
        if not (sample / "matches_index.parquet").exists():
            raise unittest.SkipTest("explorer indexes are unavailable")
        cls.index_patch = patch.object(explorer_data, "INDEX", sample / "matches_index.parquet")
        cls.events_patch = patch.object(explorer_data, "EVENTS", sample / "item_wpa_events.parquet")
        cls.index_patch.start()
        cls.events_patch.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.index_patch.stop()
        cls.events_patch.stop()

    def test_safe_select_and_limit(self) -> None:
        result = explorer_data.query_sql("SELECT match_id FROM frames")
        self.assertEqual(len(result["rows"]), explorer_data.MAX_SQL_ROWS)
        self.assertTrue(result["truncated"])

    def test_blocks_writes_external_files_and_multiple_statements(self) -> None:
        for query in (
            "COPY (SELECT 1) TO '/tmp/blocked'",
            "SELECT * FROM read_csv('/etc/passwd')",
            "SELECT 1; SELECT 2",
            "SET enable_external_access = true",
        ):
            with self.subTest(query=query), self.assertRaises(explorer_data.ExplorerInputError):
                explorer_data.query_sql(query)

    def test_match_and_item_filters(self) -> None:
        matches = explorer_data.matches("EUN1", "16.22", 15, 5, 0)
        self.assertTrue(matches["matches"])
        self.assertTrue(all(row["region"] == "EUN1" and row["duration_minutes"] >= 15 for row in matches["matches"]))
        item_rows = explorer_data.items("TOP", "16.22", 1, limit=3)["items"]
        self.assertTrue(item_rows)
        self.assertTrue(all(row["games"] >= 1 for row in item_rows))


class ChampionFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        frame_dir = root / "frames"
        frame_dir.mkdir()
        pq.write_table(pa.table({"match_id": ["NA1_1"]}), frame_dir / "part-000.parquet")
        players = build_indexes.participant_roster([
            {"participantId": 1, "teamId": 100, "role": "TOP", "championId": 1,
             "perks": {"styles": [
                 {"description": "primaryStyle", "style": 8000, "selections": [{"perk": 8005}, {"perk": 9111}]},
                 {"description": "subStyle", "style": 8100, "selections": []}]}},
            {"participantId": 6, "teamId": 200, "role": "TOP", "championId": 2},
            {"participantId": 7, "teamId": 200, "role": "JUNGLE", "championId": 3},
        ], {"1": "Annie", "2": "Olaf", "3": "Pyke"}, {
            "8000": {"name": "Precision"}, "8100": {"name": "Domination"},
            "8005": {"name": "Press the Attack", "is_keystone": True},
            "9111": {"name": "Triumph", "is_keystone": False},
        })
        pq.write_table(pa.Table.from_pylist([{
            "match_id": "NA1_1", "region": "NA1", "game_version": "1", "duration_minutes": 20,
            "blue_win": True, "gold_diff_15m": 500, "frame_count": 20, "roster": players,
        }], schema=build_indexes.MATCH_SCHEMA), root / "matches.parquet")
        connection = duckdb.connect()
        try:
            build_participant_index(connection, root / "matches.parquet", root / "participants_index.parquet")
        finally:
            connection.close()
        pq.write_table(pa.Table.from_pylist([{
            "match_id": "NA1_1", "game_version": "1", "champion": "Annie", "role": "TOP",
            "enemy_champions": ["Olaf", "Pyke"], "lane_opponent": "Olaf", "keystone": "Press the Attack",
            "sub_runes": ["Triumph"], "item_slot_order": "2", "item_id": 100, "item_name": "Test",
            "minute": 15, "wpa_delta": 0.1, "purchaser_win": True,
        }], schema=build_indexes.EVENT_SCHEMA), root / "events.parquet")
        self.patches = [
            patch.object(explorer_data, "FRAMES", frame_dir),
            patch.object(explorer_data, "INDEX", root / "matches.parquet"),
            patch.object(explorer_data, "EVENTS", root / "events.parquet"),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self) -> None:
        for item in self.patches:
            item.stop()
        self.temp.cleanup()

    def test_opponent_and_player_filters_are_correlated(self) -> None:
        def find(enemy, same_lane):
            return explorer_data.matches(None, None, None, 10, 0, champion="annie",
                                         vs_champion=enemy, same_lane=same_lane)["total"]
        self.assertEqual(find("Pyke", False), 1)
        self.assertEqual(find("Pyke", True), 0)
        self.assertEqual(find("Olaf", True), 1)
        self.assertEqual(explorer_data.matches(None, None, None, 10, 0, champion="Annie", keystone="Wrong")["total"], 0)

    def test_item_and_rune_filters(self) -> None:
        def item(**kwargs):
            return explorer_data.items(None, None, 1, champion="Annie", **kwargs)["items"]
        self.assertEqual(len(item(vs_champion="Pyke", order="2", rune="Triumph")), 1)
        self.assertEqual(item(vs_champion="Pyke", same_lane=True), [])
        self.assertEqual(item(order="1"), [])
        result = explorer_data.rune_breakdown(champion="Annie", vs_champion="Olaf", min_games=1)
        self.assertEqual(result["keystones"][0]["win_rate"], 1.0)
        self.assertEqual(result["secondary_trees"][0]["avg_gold_diff_15m"], 500)
        self.assertEqual(result["sub_runes"][0]["name"], "Triumph")
        summary = explorer_data.overview(keystone="Press the Attack")
        self.assertEqual(summary["total_matches"], 1)
        self.assertEqual(summary["win_rate"], 1.0)
        self.assertEqual(summary["rune_coverage"]["with_runes"], 1)

    def test_items_can_filter_below_one_percent_pick_rate(self) -> None:
        template = pq.read_table(explorer_data.EVENTS).to_pylist()[0]
        rows = []
        for index in range(101):
            rows.append({**template, "match_id": f"NA1_{index}", "item_id": 100, "item_name": "Frequent"})
        rows.append({**template, "match_id": "NA1_0", "item_id": 200, "item_name": "Rare"})
        pq.write_table(pa.Table.from_pylist(rows, schema=build_indexes.EVENT_SCHEMA), explorer_data.EVENTS)

        result = explorer_data.items(None, None, 1, champion="Annie")
        by_id = {item["item_id"]: item for item in result["items"]}
        self.assertAlmostEqual(by_id[200]["pick_rate"], 1 / 101)
        filtered = explorer_data.items(None, None, 1, champion="Annie",
                                       min_pick_rate=explorer_data.MIN_ITEM_PICK_RATE)
        self.assertEqual([item["item_id"] for item in filtered["items"]], [100])

        with patch.object(api.data, "_connect", side_effect=explorer_data._connect):
            response = TestClient(api.app).get("/api/items", params={
                "champion": "Annie", "min_games": 1, "min_pick_rate": "0.01"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["item_id"] for item in response.json()["items"]], [100])

    def test_suggestions_change_weighting_and_use_team_perspective(self) -> None:
        rows, frames = [], []
        for item_id in (100, 200):
            for i in range(60):
                match_id = f"NA1_{item_id}_{i}"
                # First twenty games are the matchup, last twenty have comparable state.
                won = i < 20 if item_id == 100 else i >= 20
                rows.append({"match_id": match_id, "game_version": "1.2.3", "champion": "Annie",
                             "role": "TOP", "lane_opponent": "Olaf" if i < 20 else "Other",
                             "item_slot_order": "1", "item_id": item_id, "item_name": str(item_id),
                             "minute": 15 if i >= 40 else 30, "timestamp_ms": 900000,
                             "team_id": 200, "purchaser_win": won})
                frames.append({"match_id": match_id, "timestamp_ms": 900000, "gold_diff": -1000.0})
        pq.write_table(pa.Table.from_pylist(rows, schema=build_indexes.EVENT_SCHEMA), explorer_data.EVENTS)
        pq.write_table(pa.Table.from_pylist(frames), explorer_data.FRAMES / "part-000.parquet")
        early = explorer_data.item_suggestions("Annie", "TOP", "1.2", "Olaf", "1", 15, 1000, min_games=1)
        self.assertEqual(early["items"][0]["item_id"], 100)
        self.assertEqual(early["items"][0]["matchup_games"], 20)
        self.assertEqual(early["items"][0]["state_games"], 20)
        for row in rows:
            row["item_slot_order"] = "3"
        pq.write_table(pa.Table.from_pylist(rows, schema=build_indexes.EVENT_SCHEMA), explorer_data.EVENTS)
        late = explorer_data.item_suggestions("Annie", "TOP", "1.2", "Olaf", "3", 15, 1000, min_games=1)
        self.assertEqual(late["items"][0]["item_id"], 200)
        wrong_gold = explorer_data.item_suggestions("Annie", "TOP", "1.2", "Olaf", "3", 15, -10000, min_games=1)
        self.assertTrue(all(item["state_games"] == 0 for item in wrong_gold["items"]))
        self.assertEqual(explorer_data.item_suggestions("Annie", "TOP", "2.0", "Olaf", "3", 15, 1000, 1)["items"], [])
        with self.assertRaises(explorer_data.ExplorerInputError):
            explorer_data.item_suggestions("Annie", "TOP", "1.2", "Olaf", "0", 15, 1000)

    def test_suggestion_floors_and_optional_context(self) -> None:
        rows = []
        for item_id, count in ((100, 9801), (200, 100), (300, 50), (400, 49)):
            for i in range(count):
                rows.append({"match_id": f"NA1_{item_id}_{i}", "game_version": "1.2.3",
                             "champion": "Annie", "role": "TOP", "lane_opponent": "Olaf",
                             "item_slot_order": "1", "item_id": item_id, "item_name": str(item_id),
                             "minute": 15, "timestamp_ms": 900000, "team_id": 100, "purchaser_win": True})
        pq.write_table(pa.Table.from_pylist(rows, schema=build_indexes.EVENT_SCHEMA), explorer_data.EVENTS)
        pq.write_table(pa.table({"match_id": ["unmatched"], "timestamp_ms": [900000], "gold_diff": [0.0]}),
                       explorer_data.FRAMES / "part-000.parquet")
        result = explorer_data.item_suggestions("Annie", "TOP", "1.2", None, "1", None, None, 1)
        items = {item["item_id"]: item for item in result["items"]}
        self.assertEqual(set(items), {100, 200})
        self.assertEqual(items[200]["games"], 100)
        self.assertEqual(items[200]["cohort_games"], 10000)
        self.assertEqual(items[200]["pick_rate"], 0.01)
        self.assertEqual(items[200]["matchup_games"], 0)
        self.assertEqual(items[200]["state_games"], 0)
        self.assertEqual(result["filtering"]["minimum_games"], 50)
        with patch.object(api.data, "_connect", side_effect=explorer_data._connect):
            response = TestClient(api.app).get("/api/item-suggestions", params={
                "champion": "Annie", "role": "TOP", "patch": "1.2", "order": "1", "min_games": 1})
            self.assertEqual(response.status_code, 200)
            self.assertEqual({item["item_id"] for item in response.json()["items"]}, {100, 200})
            response = TestClient(api.app).get("/api/item-suggestions", params={
                "champion": "Annie", "role": "TOP", "patch": "1.2", "order": "1", "minute": 15})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(explorer_data.item_suggestions("Annie", "TOP", "1.2", None, "1", None, None, 101)["items"][0]["item_id"], 100)
        self.assertEqual(explorer_data.item_suggestions("Annie", "TOP", "1.2", None, "1", None, None, 20000)["items"], [])
        with self.assertRaises(explorer_data.ExplorerInputError):
            explorer_data.item_suggestions("Annie", "TOP", "1.2", None, "1", 15, None)
        pq.write_table(pa.Table.from_pylist([row for row in rows if row["item_id"] in (300, 400)],
                                            schema=build_indexes.EVENT_SCHEMA), explorer_data.EVENTS)
        result = explorer_data.item_suggestions("Annie", "TOP", "1.2", None, "1", None, None, 1)
        self.assertEqual([(item["item_id"], item["games"]) for item in result["items"]], [(300, 50)])

    def test_ambiguous_role_is_not_a_direct_matchup(self) -> None:
        rows = pq.read_table(explorer_data.INDEX).to_pylist()
        rows[0]["roster"][2]["role"] = "TOP"
        pq.write_table(pa.Table.from_pylist(rows, schema=build_indexes.MATCH_SCHEMA), explorer_data.INDEX)
        connection = duckdb.connect()
        try:
            build_participant_index(connection, explorer_data.INDEX, explorer_data.INDEX.parent / "participants_index.parquet")
        finally:
            connection.close()
        result = explorer_data.matches(None, None, None, 10, 0, champion="Annie", vs_champion="Olaf", same_lane=True)
        self.assertEqual(result["total"], 0)
        self.assertEqual(explorer_data.matches(None, None, None, 10, 0, champion="Annie", vs_champion="Olaf")["total"], 1)

    def test_partial_rune_metadata_counts_as_available(self) -> None:
        rows = pq.read_table(explorer_data.INDEX).to_pylist()
        player = rows[0]["roster"][0]
        player.update(keystone=None, primary_tree=None, secondary_tree=None, sub_runes=[], stat_shards=[5008])
        pq.write_table(pa.Table.from_pylist(rows, schema=build_indexes.MATCH_SCHEMA), explorer_data.INDEX)
        connection = duckdb.connect()
        try:
            build_participant_index(connection, explorer_data.INDEX, explorer_data.INDEX.parent / "participants_index.parquet")
        finally:
            connection.close()
        coverage = explorer_data.overview()["rune_coverage"]
        self.assertEqual((coverage["with_keystone"], coverage["with_runes"]), (0, 1))


class RuneAvailabilityTests(unittest.TestCase):
    def test_recent_riot_id_chart_route_is_registered_before_match_id_route(self) -> None:
        paths = [route.path for route in api.app.routes]
        self.assertLess(paths.index("/api/match-chart/recent"), paths.index("/api/match-chart/{match_id}"))
        with patch.object(api.match_chart, "latest_cached_player_chart", return_value={"match": {}}) as lookup:
            response = TestClient(api.app).get("/api/match-chart/recent", params={
                "riot_id": "GUMMYBE4R LOW#ZMANI", "server": "NA1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"match": {}})
        lookup.assert_called_once_with("GUMMYBE4R LOW#ZMANI", "NA1")

    def test_api_availability_uses_all_rune_metadata(self) -> None:
        for count in (0, 1):
            with self.subTest(count=count), patch.object(api.data, "overview", return_value={
                "rune_coverage": {"players": 2, "with_keystone": 0, "with_runes": count}
            }):
                self.assertEqual(api.overview()["runes_available"], bool(count))

    def test_cli_omits_empty_breakdown_tables(self) -> None:
        report = {"sample_players": 10, "players_with_keystone": 0,
                  "keystones": [], "secondary_trees": [], "sub_runes": []}
        with patch.object(sys, "argv", ["explore.py", "runes"]), \
             patch.object(explore.data, "rune_breakdown", return_value=report), \
             explore.console.capture() as capture:
            explore.main()
        self.assertIn("No rune breakdowns available", capture.get())
        self.assertNotIn("Secondary Trees", capture.get())

    def test_cli_drafts_show_known_runes_without_unknown_placeholders(self) -> None:
        row = {"match_id": "NA1_1", "duration_minutes": 20, "game_version": "1", "blue_win": True}
        for team in ("blue", "red"):
            for role in ("top", "jungle", "mid", "bot", "support"):
                row[f"{team}_{role}"] = "Annie"
                row[f"{team}_{role}_keystone"] = None
        row["blue_top_keystone"] = "Electrocute"
        with patch.object(sys, "argv", ["explore.py", "matches"]), \
             patch.object(explore.data, "matches", return_value={"total": 1, "matches": [row]}), \
             explore.console.capture() as capture:
            explore.main()
        self.assertIn("Electrocute", capture.get())
        self.assertNotIn("rune unknown", capture.get())


if __name__ == "__main__":
    unittest.main()
