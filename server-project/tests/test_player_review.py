"""Player review uses own-team reconciled intervals and cached frame context."""
from unittest.mock import patch

import polars as pl
import pytest
from fastapi.testclient import TestClient

from src import api, player_review, player_wpa
from test_player_wpa import ROSTER, frame


def fixture():
    events = [
        {"type": "CHAMPION_KILL", "killer_id": 6, "victim_id": 1,
         "assisting_participant_ids": [7], "timestamp": 55000},
        {"type": "ELITE_MONSTER_KILL", "killer_id": 6, "monster_type": "DRAGON",
         "timestamp": 58000},
    ]
    rows = [frame(0, .5, 0), frame(1, .4, -.1, events, gold_change=-500),
            frame(2, .5, .1, [{"type": "CHAMPION_KILL", "killer_id": 1, "victim_id": 6}])]
    scored = pl.DataFrame(rows, strict=False)
    attribution = player_wpa.build_player_wpa(scored, ROSTER, match_id="NA1_12345")
    return scored, attribution


def test_blue_review_has_death_objective_economy_and_exact_attribution():
    scored, attribution = fixture()
    result = player_review.build_review(scored, attribution, 1, threshold_pp=0)
    swing = result["swings"][0]
    point = attribution["players"][0]["series"][1]
    assert swing["timestamp_ms"] == 60000
    assert swing["start_timestamp_ms"] == 0
    assert swing["drop"] == pytest.approx(point["player_wpa_delta"])
    assert swing["after"] - swing["before"] == pytest.approx(swing["drop"])
    assert swing["relative_economy_delta"]["total_gold"] == -500
    assert swing["role_opponent_id"] == 6
    assert swing["events"][0]["assister_ids"] == [7]
    assert swing["events"][0]["timestamp_ms"] == 55000
    assert "Player death recorded" in swing["drivers"]
    assert "Enemy objective or structure recorded" in swing["drivers"]
    assert "not proof" in swing["caveat"]
    assert sum(swing["attribution"][key] for key in ("event", "economy", "reconciliation")) == pytest.approx(swing["drop"])


def test_red_perspective_threshold_and_empty_review():
    scored, attribution = fixture()
    result = player_review.build_review(scored, attribution, 6, threshold_pp=0)
    assert [s["timestamp_ms"] for s in result["swings"]] == [120000]
    assert result["swings"][0]["drop"] == pytest.approx(-attribution["players"][5]["series"][2]["player_wpa_delta"])
    assert player_review.build_review(scored, attribution, 6, threshold_pp=100)["swings"] == []
    with pytest.raises(LookupError):
        player_review.build_review(scored, attribution, 99)


def test_review_api_is_cache_only_and_reports_bad_inputs():
    scored, attribution = fixture()
    client = TestClient(api.app)
    with patch.object(api.match_chart, "load_match", return_value=(scored, ROSTER, {
        "match_id": "NA1_12345", "source": "cache"})) as load, \
         patch.object(api.match_chart.predict, "score_match_wpa", return_value=scored), \
         patch.object(api.match_chart, "_item_names", return_value={}):
        response = client.get("/api/match-chart/NA1_12345/players/1/review?threshold_pp=0")
        assert response.status_code == 200
        assert response.json()["swings"]
        assert load.call_args.kwargs["allow_fetch"] is False
        assert client.get("/api/match-chart/NA1_12345/players/99/review").status_code == 404
        assert client.get("/api/match-chart/NA1_12345/players/1/review?threshold_pp=-1").status_code == 422
    with patch.object(api.match_chart, "load_match",
                      side_effect=api.match_chart.UnsupportedMatch("generate its match chart first")) as load:
        response = client.get("/api/match-chart/NA1_12345/players/1/review")
        assert response.status_code == 422
        assert "generate its match chart first" in response.json()["detail"]
        assert load.call_args.kwargs["allow_fetch"] is False
    with patch.object(api.match_chart, "load_match", side_effect=api.match_chart.MatchNotFound("Match not found")):
        assert client.get("/api/match-chart/NA1_12345/players/1/review").status_code == 404


def test_empty_and_misaligned_series():
    scored, attribution = fixture()
    assert player_review.build_review(scored.head(1), {
        **attribution, "players": [{**p, "series": p["series"][:1]} for p in attribution["players"]]
    }, 1)["swings"] == []
    with pytest.raises(ValueError, match="align"):
        player_review.build_review(scored.head(1), attribution, 1)


def test_threshold_includes_boundary_and_orders_by_drop():
    scored, attribution = fixture()
    series = attribution["players"][0]["series"]
    for point, delta, cumulative in zip(series, (0, -.01, -.03), (0, -.01, -.04)):
        point["player_wpa_delta"] = delta
        point["cumulative_player_wpa"] = cumulative
    result = player_review.build_review(scored, attribution, 1, threshold_pp=1)
    assert [s["timestamp_ms"] for s in result["swings"]] == [120000, 60000]
    assert [s["drop"] for s in result["swings"]] == [-.03, -.01]
