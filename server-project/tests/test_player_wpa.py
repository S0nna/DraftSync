"""Reconciliation and event context for player WPA."""
import sys
from pathlib import Path

import polars as pl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from player_wpa import build_player_wpa


ROLES = ["TOP", "JUNGLE", "MIDDLE", "BOTTOM", "UTILITY"]
ROSTER = [{"participant_id": i, "team_id": 100 if i <= 5 else 200,
           "role": ROLES[(i - 1) % 5], "champion": f"C{i}"} for i in range(1, 11)]


def frame(minute, probability, delta, events=None, gold_change=0):
    players = [{**p, "total_gold": 1000 + minute * 100 + (gold_change if p["participant_id"] == 1 else 0),
                "xp": 1000 + minute * 100, "level": 1 + minute,
                "minions_killed": minute * 5, "jungle_minions_killed": 0} for p in ROSTER]
    return {"minute": minute, "timestamp_ms": minute * 60000, "win_prob": probability,
            "wpa_delta": delta, "gold_diff": gold_change, "players": players, "events": events or []}


def build(rows, **kwargs):
    return build_player_wpa(pl.DataFrame(rows, strict=False), ROSTER, match_id="NA1_12345", **kwargs)


def test_reconciles_every_step_and_reports_player_metadata():
    rows = [frame(0, .5, 0), frame(1, .6, .1, gold_change=500),
            frame(2, .53, -.07, gold_change=1000)]
    result = build(rows)
    assert len(result["players"]) == 10
    for i, row in enumerate(rows):
        assert sum(p["series"][i]["player_wpa_delta"] for p in result["players"]) == pytest.approx(row["wpa_delta"])
    player = result["players"][0]
    assert player["champion"] == "C1"
    assert player["final_cumulative_wpa"] == pytest.approx(player["series"][-1]["cumulative_player_wpa"])
    assert player["peak_wpa"] >= player["trough_wpa"]


def test_death_kill_assist_and_objective_are_not_spread_to_unrelated_players():
    events = [{"type": "CHAMPION_KILL", "killer_id": 1, "victim_id": 6,
               "assisting_participant_ids": [2]},
              {"type": "ELITE_MONSTER_KILL", "killer_id": 1, "monster_type": "DRAGON",
               "assisting_participant_ids": [2]}]
    result = build([frame(0, .5, 0), frame(1, .6, .1, events)])
    players = {p["participant_id"]: p["series"][1] for p in result["players"]}
    assert players[1]["player_wpa_delta"] > players[2]["player_wpa_delta"] > 0
    assert players[6]["player_wpa_delta"] > 0  # Red death helps Blue.
    assert players[3]["player_wpa_delta"] == 0
    assert any(e["label"] == "Death" for e in players[6]["events"])


def test_item_context_flags_fight_objective_and_gold_swing():
    events = [{"type": "CHAMPION_KILL", "killer_id": 1, "victim_id": 6},
              {"type": "CHAMPION_KILL", "killer_id": 2, "victim_id": 7},
              {"type": "ELITE_MONSTER_KILL", "killer_id": 1, "monster_type": "BARON_NASHOR"}]
    item = {"timestamp_ms": 60000, "participant_id": 1, "item_id": 3031, "item_name": "Infinity Edge"}
    result = build([frame(0, .5, 0), frame(1, .6, .1, events, 1600)], items=[item])
    point = result["players"][0]["series"][1]
    context = point["breakdown"]["item_context"][0]
    assert set(context["cooccurrence_flags"]) == {"fight", "objective", "large_gold_swing"}
    assert "not causal" in context["caveat"]
    assert context in point["events"]


def test_counter_trend_and_item_timestamp_are_preserved():
    events = [{"type": "CHAMPION_KILL", "killer_id": 6, "victim_id": 1, "timestamp": 60000},
              {"type": "CHAMPION_KILL", "killer_id": 2, "timestamp": 120000}]
    item = {"timestamp_ms": 60000, "minute": 1.0, "participant_id": 2, "item_id": 3031}
    result = build([frame(0, .5, 0), frame(1, .4, -.1, events)], items=[item])
    players = {p["participant_id"]: p["series"][1] for p in result["players"]}
    assert players[1]["player_wpa_delta"] < 0
    assert players[2]["player_wpa_delta"] > 0
    assert "fight" not in players[2]["breakdown"]["item_context"][0]["cooccurrence_flags"]
    assert sum(p["player_wpa_delta"] for p in players.values()) == pytest.approx(-.1)


def test_missing_evidence_is_visible_and_incomplete_roster_is_rejected():
    rows = [frame(0, .5, 0), frame(1, .51, .01)]
    result = build(rows)
    assert all(p["series"][1]["breakdown"]["fallback_gold_weighting"] for p in result["players"])
    assert sum(p["series"][1]["player_wpa_delta"] for p in result["players"]) == pytest.approx(.01)
    with pytest.raises(ValueError, match="ten identified"):
        build_player_wpa(pl.DataFrame([{**rows[0], "players": []}], strict=False), ROSTER[:3], match_id="x")
