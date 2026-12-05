"""Offline tests for the match lookup / win-probability chart flow."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import polars as pl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
import match_chart as mc

FEATURES = json.loads((ROOT / "models" / "live_win_prob" / "feature_columns.json").read_text())
PLAYERS = [{"participant_id": i, "team_id": 100 if i <= 5 else 200, "role": "TOP", "items": []} for i in range(1, 11)]


def make_frames(match_id: str, minutes: int = 6) -> pl.DataFrame:
    rows = []
    for m in range(minutes):
        row = {name: 0.0 for name in FEATURES}
        row.update(minute=float(m), gold_diff=300.0 * m, xp_diff=100.0 * m, cs_diff=2.0 * m,
                   legendary_gold_diff=500.0 * (m > 3))
        row.update(match_id=match_id, timestamp_ms=m * 60_000, patch="16.23.1", blue_win=True, players=PLAYERS,
                   events=[], new_blue_legendary_item_ids=[], new_red_legendary_item_ids=[])
        if m == 2:
            row["events"] = [
                {"type": "ELITE_MONSTER_KILL", "killer_team_id": 100, "killer_id": 1, "monster_type": "DRAGON",
                 "monster_sub_type": "FIRE_DRAGON", "payload_json": "{}"},
                {"type": "BUILDING_KILL", "killer_team_id": 0, "team_id": 200, "building_type": "TOWER_BUILDING",
                 "payload_json": "{}"},
            ] + [{"type": "CHAMPION_KILL", "killer_team_id": 100, "killer_id": 1, "victim_id": 6,
                  "payload_json": "{}"}] * 3
        if m == 4:
            row["new_blue_legendary_item_ids"] = [3031]
        rows.append(row)
    return pl.DataFrame(rows, strict=False)


ROSTER = [{"participant_id": i, "team_id": 100 if i <= 5 else 200, "role": "TOP", "champion": f"Champ{i}"}
          for i in range(1, 11)]


class NormalizeTests(unittest.TestCase):
    def test_numeric_id_uses_selected_server(self) -> None:
        self.assertEqual(mc.normalize_match_id("5123456789", "NA1"), ("NA1_5123456789", "NA1"))
        self.assertEqual(mc.normalize_match_id(" 5123456789 ", None), ("NA1_5123456789", "NA1"))

    def test_prefixed_id_respects_prefix(self) -> None:
        self.assertEqual(mc.normalize_match_id("euw1_5123456789", "NA1"), ("EUW1_5123456789", "EUW1"))
        self.assertEqual(mc.normalize_match_id("NA1 5123456789", "KR"), ("NA1_5123456789", "NA1"))

    def test_invalid_inputs(self) -> None:
        for bad in ("abc", "XX9_5123456789", "NA1_", "12"):
            with self.assertRaises(mc.InvalidMatchId):
                mc.normalize_match_id(bad, "NA1")
        with self.assertRaises(mc.InvalidMatchId):
            mc.normalize_match_id("5123456789", "MARS")

    def test_regional_routing(self) -> None:
        self.assertEqual(mc.route_for("NA1"), "americas")
        self.assertEqual(mc.route_for("euw1"), "europe")
        self.assertEqual(mc.route_for("KR"), "asia")
        self.assertEqual(mc.route_for("VN2"), "sea")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for browser parser tests")
    def test_lolprofile_url_parser(self) -> None:
        html = (ROOT / "src" / "chart.html").read_text(encoding="utf-8")
        servers = html[html.index("const SERVERS ="):html.index("for (const s of SERVERS)")]
        parser = html[html.index("const REGIONS ="):html.index("const gameInput =")]
        script = servers + parser + """
            const assert = require('node:assert/strict');
            assert.deepEqual(parseMatchUrl('https://lolprofile.net/match/euw/5123456789'),
                             {id:'EUW1_5123456789', region:'EUW1'});
            assert.deepEqual(parseMatchUrl('https://www.lolprofile.net/match?gameId=NA1_5123456789'),
                             {id:'NA1_5123456789', region:'NA1'});
            assert.equal(parseMatchUrl('https://lolprofile.net/summoner/euw/player-123456'), null);
            assert.equal(parseMatchUrl('https://notlolprofile.net/match/euw/5123456789'), null);
        """
        subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)


class ChartTests(unittest.TestCase):
    def test_exact_event_details_and_missing_timestamps(self) -> None:
        row = {"events": [
            {"type": "CHAMPION_KILL", "killer_id": 1, "victim_id": 6,
             "assisting_participant_ids": [2], "timestamp": 123456},
            {"type": "ELITE_MONSTER_KILL", "killer_id": 6, "monster_type": "BARON_NASHOR",
             "timestamp": 125000},
            {"type": "ITEM_PURCHASED", "participant_id": 1, "item_id": 3031, "timestamp": 126000},
        ], "new_legendary_item_ids": [{"team_id": 100, "item_id": 3031},
                                      {"team_id": 200, "item_id": 3031}]}
        events = mc._frame_events(row, {1: "Ahri", 2: "Annie", 6: "Olaf"}, {1: 100, 2: 100, 6: 200},
                                  {3031: "Infinity Edge"})
        kill = events[0]
        self.assertEqual((kill["timestamp_ms"], kill["team"], kill["killer"], kill["victim"]),
                         (123456, "blue", "Ahri", "Olaf"))
        self.assertEqual(kill["victim_team"], "red")
        self.assertEqual(kill["assisters"], ["Annie"])
        self.assertEqual((events[1]["team"], events[1]["timestamp_ms"]), ("red", 125000))
        purchases = [e for e in events if e["type"] == "item"]
        self.assertEqual(len(purchases), 2)
        self.assertEqual((purchases[0]["timestamp_ms"], purchases[0]["champion"]), (126000, "Ahri"))
        self.assertEqual([purchase["item_name"] for purchase in purchases], ["Infinity Edge", "Infinity Edge"])
        self.assertNotIn("timestamp_ms", purchases[1])

    def test_model_has_75_features_and_chart_aligns(self) -> None:
        self.assertEqual(len(FEATURES), 75)
        chart = mc.build_chart(make_frames("NA1_1"), ROSTER, match_id="NA1_1", server="NA1", source="cache",
                               queue_id=450)
        json.dumps(chart)
        self.assertEqual(len(chart["series"]), 6)
        point = chart["series"][3]
        self.assertAlmostEqual(point["blue_win_prob"] + point["red_win_prob"], 1.0)
        self.assertEqual(point["gold_diff"], 900.0)
        self.assertEqual(point["feature_deltas"]["gold_diff"], 300.0)
        self.assertTrue(all("timestamp_ms" in swing for swing in chart["swings"]))
        self.assertTrue(chart["match"]["blue_win"])
        self.assertEqual(chart["match"]["patch"], "16.23")
        self.assertEqual(len(chart["match"]["blue_team"]), 5)
        self.assertIn("not ranked", chart["warning"])
        labels = [e["label"] for e in chart["series"][2]["events"]]
        self.assertIn("Fire Dragon", labels[0])
        self.assertIn("Tower destroyed", labels)
        self.assertTrue(any(l.startswith("Fight: Blue 3 - 0") for l in labels))
        item = chart["series"][4]["events"][0]
        self.assertEqual(item["type"], "item")
        self.assertIn("wpa_delta", item)
        self.assertLessEqual(len(chart["swings"]), mc.SWING_LIMIT)


class LookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.patches = [
            patch.object(mc, "WEB_CACHE", base / "web"), patch.object(mc, "ON_DEMAND_RAW", base / "none"),
            patch.object(mc, "INDEX", base / "missing.parquet"), patch.object(mc, "PROCESSED", base / "proc"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def riot_fixture(self, match_id: str):
        match = {"metadata": {"matchId": match_id}, "info": {"queueId": 420, "gameVersion": "16.23.1.1",
                                                              "participants": []}}
        return match, {"metadata": {"matchId": match_id}, "info": {"frames": []}}

    def fake_session(self, match_id: str):
        match, timeline = self.riot_fixture(match_id)

        def get(url, **kwargs):
            response = MagicMock(status_code=200, headers={})
            response.json.return_value = timeline if url.endswith("/timeline") else match
            return response
        session = MagicMock()
        session.get.side_effect = get
        return session

    def cache_player_match(self, match_id: str, created: int, *, name: str = "GUMMYBE4R LOW",
                           tagline: str = "ZMANI", queue: int = 420, timeline: bool = True) -> None:
        payload = {"metadata": {"matchId": match_id}, "info": {
            "queueId": queue, "gameCreation": created,
            "participants": [{"riotIdGameName": name, "riotIdTagline": tagline}],
        }}
        mc._atomic_write(mc.WEB_CACHE / f"{match_id}.match.json", payload)
        if timeline:
            mc._atomic_write(mc.WEB_CACHE / f"{match_id}.timeline.json",
                             {"metadata": {"matchId": match_id}, "info": {"frames": []}})

    def test_find_latest_cached_player_match_exact_riot_id_and_server(self) -> None:
        self.cache_player_match("NA1_5000001", 100)
        self.cache_player_match("NA1_5000002", 200)
        self.cache_player_match("NA1_5000003", 300, tagline="OTHER")
        self.cache_player_match("NA1_5000004", 400, queue=450)
        self.cache_player_match("EUW1_5000005", 500)
        self.cache_player_match("NA1_5000006", 600, timeline=False)
        self.assertEqual(mc.find_cached_player_match("gummybe4r low#zmani", "NA1"), "NA1_5000002")

    def test_find_cached_match_requires_riot_id_and_ranked_cache(self) -> None:
        self.cache_player_match("NA1_5000001", 100, name="Other")
        with self.assertRaisesRegex(mc.MatchNotFound, "does not fetch Riot data"):
            mc.find_cached_player_match("GUMMYBE4R LOW#ZMANI", "NA1")
        for invalid in ("GUMMYBE4R LOW", "#ZMANI", "GUMMYBE4R LOW#"):
            with self.subTest(invalid=invalid), self.assertRaises(mc.InvalidMatchId):
                mc.find_cached_player_match(invalid, "NA1")

    def test_latest_cached_chart_disallows_fetch(self) -> None:
        with patch.object(mc, "find_cached_player_match", return_value="NA1_5000002"), \
             patch.object(mc, "load_match", return_value=(pl.DataFrame(), [], {
                 "match_id": "NA1_5000002", "server": "NA1", "source": "cache",
             })) as load, patch.object(mc, "build_chart", return_value={"match": {}}):
            mc.latest_cached_player_chart("GUMMYBE4R LOW#ZMANI", "NA1")
        self.assertFalse(load.call_args.kwargs["allow_fetch"])

    def test_fetch_latest_player_match_id_routes_and_encodes(self) -> None:
        session = MagicMock()
        session.get.side_effect = [
            MagicMock(status_code=200, json=lambda: {"puuid": "p-1"}),
            MagicMock(status_code=200, json=lambda: ["NA1_5000009"]),
        ]
        with patch.object(mc, "_api_key", return_value="k"):
            self.assertEqual(mc.fetch_latest_player_match_id("GUMMYBE4R LOW#ZMANI", "NA1", session), "NA1_5000009")
        urls = [call.args[0] for call in session.get.call_args_list]
        self.assertTrue(urls[0].endswith("/by-riot-id/GUMMYBE4R%20LOW/ZMANI"))
        self.assertIn("/by-puuid/p-1/ids?queue=420", urls[1])

    def test_fetch_latest_unknown_account_is_not_found(self) -> None:
        session = MagicMock()
        session.get.return_value = MagicMock(status_code=404, headers={})
        with patch.object(mc, "_api_key", return_value="k"), self.assertRaises(mc.MatchNotFound):
            mc.fetch_latest_player_match_id("Nobody#NA1", "NA1", session)

    def test_latest_player_chart_falls_back_to_cache_when_riot_fails(self) -> None:
        self.cache_player_match("NA1_5000002", 200)
        loaded = (pl.DataFrame(), [], {"match_id": "NA1_5000002", "server": "NA1", "source": "cache"})
        with patch.object(mc, "fetch_latest_player_match_id", side_effect=mc.RiotUnavailable("down")), \
             patch.object(mc, "load_match", return_value=loaded) as load, \
             patch.object(mc, "build_chart", return_value={"match": {}}):
            mc.latest_player_chart("GUMMYBE4R LOW#ZMANI", "NA1")
        self.assertEqual(load.call_args.args[0], "NA1_5000002")
        self.assertFalse(load.call_args.kwargs["allow_fetch"])
        with patch.object(mc, "fetch_latest_player_match_id", side_effect=mc.RiotUnavailable("down")), \
             self.assertRaises(mc.RiotUnavailable):
            mc.latest_player_chart("Nobody#NA1", "NA1")

    def test_riot_fallback_routes_and_caches(self) -> None:
        session = self.fake_session("NA1_5123456789")
        engineer = types.SimpleNamespace(engineer_match=MagicMock(return_value=(
            make_frames("NA1_5123456789"),
            [{"participantId": i, "teamId": 100 if i <= 5 else 200, "role": "MIDDLE", "championName": f"C{i}"}
             for i in range(1, 11)])))
        with patch.dict(sys.modules, {"on_demand_match": engineer}), patch.object(mc, "_api_key", return_value="k"):
            first = mc.match_chart("5123456789", "NA1", session)
            urls = [call.args[0] for call in session.get.call_args_list]
            self.assertEqual(urls[0], "https://americas.api.riotgames.com/lol/match/v5/matches/NA1_5123456789")
            self.assertTrue(urls[1].endswith("/NA1_5123456789/timeline"))
            self.assertEqual(first["match"]["source"], "riot")
            self.assertEqual(first["match"]["queue_id"], 420)
            self.assertIsNone(first["warning"])
            second = mc.match_chart("NA1_5123456789", "EUW1", session)
            self.assertEqual(session.get.call_count, 2)
            self.assertEqual(second["match"]["source"], "cache")

    def test_riot_errors_map_to_chart_errors(self) -> None:
        for status, error in ((404, mc.MatchNotFound), (429, mc.RateLimited), (403, mc.ApiKeyError)):
            session = MagicMock()
            session.get.return_value = MagicMock(status_code=status, headers={"Retry-After": "3"})
            with patch.object(mc, "_api_key", return_value="k"), self.assertRaises(error):
                mc.match_chart("5123456781", "NA1", session)

    def test_403_with_valid_key_means_match_not_served(self) -> None:
        session = MagicMock()
        session.get.side_effect = lambda url, **kw: MagicMock(
            status_code=200 if "status/v4" in url else 403, headers={})
        with patch.object(mc, "_api_key", return_value="k"), self.assertRaises(mc.MatchNotFound):
            mc.match_chart("5123456781", "NA1", session)
        self.assertIn("https://na1.api.riotgames.com/lol/status/v4/platform-data", session.get.call_args.args[0])

    def test_missing_key_is_reported(self) -> None:
        with patch.dict("os.environ", {}, clear=True), patch.object(mc, "dotenv_values", return_value={}):
            with self.assertRaises(mc.ApiKeyError):
                mc._api_key()

    def test_attribution_lookup_does_not_fetch_uncached_matches(self) -> None:
        session = MagicMock()
        with self.assertRaisesRegex(mc.UnsupportedMatch, "generate its match chart first"):
            mc.load_match("5123456781", "NA1", session, allow_fetch=False)
        session.get.assert_not_called()

    def test_attribution_lookup_does_not_fetch_when_cache_is_incomplete(self) -> None:
        match, _ = self.riot_fixture("NA1_5123456781")
        session = MagicMock()
        with patch.object(mc, "_read_cached", side_effect=[match, None]), \
             self.assertRaisesRegex(mc.UnsupportedMatch, "generate its match chart first"):
            mc.load_match("5123456781", "NA1", session, allow_fetch=False)
        session.get.assert_not_called()

    def test_indexed_match_skips_riot(self) -> None:
        base = Path(self.tmp.name)
        part = base / "proc" / "frames.parquet"
        part.mkdir(parents=True)
        make_frames("NA1_5000077").write_parquet(part / "part-0.parquet")
        pl.DataFrame({"match_id": ["NA1_5000077"], "source_file": ["part-0.parquet"], "game_version": ["16.23.1.1"],
                      "blue_win": [True], "roster": [[{"participant_id": 1, "team_id": 100, "role": "TOP",
                                                       "champion": "Ahri"}]]}).write_parquet(base / "idx.parquet")
        session = MagicMock()
        with patch.object(mc, "INDEX", base / "idx.parquet"):
            chart = mc.match_chart("5000077", "NA1", session)
        session.get.assert_not_called()
        self.assertEqual(chart["match"]["source"], "index")
        self.assertEqual(chart["match"]["blue_team"][0]["champion"], "Ahri")
        self.assertEqual(len(chart["series"]), 6)


if __name__ == "__main__":
    unittest.main()
