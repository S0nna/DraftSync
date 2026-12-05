#!/usr/bin/env python3
"""Poll Riot on the game PC and send minimal snapshots to Draftsync."""
from __future__ import annotations

import argparse
import json
import math
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from . import snapshot
else:
    import snapshot


LIVE_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"
LOCAL_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()),
)
SERVER_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _read(url: str, data: dict | None = None, local: bool = False) -> dict:
    body = None if data is None else json.dumps(data, allow_nan=False).encode("utf-8")
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with (LOCAL_OPENER if local else SERVER_OPENER).open(request, timeout=5 if local else 30) as response:
        value = json.load(response)
    if not isinstance(value, dict):
        raise ValueError("Endpoint returned a non-object JSON response")
    return value


def prepare_payload(raw: dict) -> dict:
    snapshot.normalize(raw)
    players = []
    for player in raw["allPlayers"]:
        entry = {key: player[key] for key in ("riotId", "summonerName", "riotIdGameName", "championName",
                                               "team", "position", "level", "isDead", "respawnTimer") if key in player}
        if isinstance(player.get("scores"), dict):
            entry["scores"] = {key: player["scores"][key] for key in ("kills", "deaths", "assists", "creepScore")
                               if key in player["scores"]}
        if isinstance(player.get("items"), list):
            entry["items"] = [{key: item[key] for key in ("itemID", "count") if key in item}
                              for item in player["items"]]
        players.append(entry)
    block = raw.get("events")
    events = block.get("Events") if isinstance(block, dict) else None
    active = raw.get("activePlayer") or {}
    relevant = {"TurretKilled", "InhibKilled", "InhibRespawned", "DragonKill", "HordeKill",
                "HeraldKill", "BaronKill", "GameEnd"}
    projected = [{key: event[key] for key in ("EventID", "EventName", "EventTime", "KillerName",
                                               "TurretKilled", "InhibKilled", "InhibRespawned", "DragonType", "Result")
                  if key in event} for event in (events if isinstance(events, list) else [])
                 if event.get("EventName") in relevant]
    return {"gameData": {"gameTime": raw["gameData"]["gameTime"]}, "allPlayers": players,
            "activePlayer": {key: active.get(key) for key in ("riotId", "summonerName")},
            "events": {"Events": projected} if isinstance(events, list) else None}


def _display(status: dict) -> None:
    if "blue_win_prob" not in status:
        print(f"Live status: {status.get('status', 'unknown')}", flush=True)
        return
    print(f"{status['status']} {status['game_time_seconds'] / 60:.2f}m | "
          f"Blue {status['blue_win_prob']:.1%} Red {status['red_win_prob']:.1%}", flush=True)
    threat = status.get("base_threat", {})
    print(f"  Situation: {', '.join(threat.get('flags', []))} | "
          f"Confidence: {status.get('data_confidence', {}).get('badge', 'unknown')}", flush=True)
    key_drivers = status.get("key_drivers", {})
    if key_drivers:
        print(f"  Item gold diff: {key_drivers['total_item_gold_diff']:+} | "
              f"Strongest-player diff: {key_drivers['max_carry_item_gold_diff']:+}", flush=True)
    for team, state in threat.get("teams", {}).items():
        if state["nexus_turrets_destroyed"] or state["inhibitors_down"] or state["defenders_dead"]:
            print(f"  {team}: nexus turrets down {state['nexus_turrets_destroyed']}, "
                  f"inhibitors down {state['inhibitors_down']}, defenders dead {state['defenders_dead']}", flush=True)
            for death in state["death_timers"]:
                print(f"    {death['champion'] or death['role']}: respawn {death['respawn_seconds']}s", flush=True)
    for player in status.get("data_confidence", {}).get("stale_players", []):
        print(f"  Unconfirmed: {player['team']} {player['champion'] or player['role']} "
              f"unchanged {player['unchanged_seconds']:.0f}s", flush=True)
    for driver in status.get("feature_drivers", []):
        print(f"  {driver['feature']}: {driver['value']} "
              f"(raw log-odds contribution {driver['raw_log_odds_contribution']:+.3f})", flush=True)
    for event in status.get("item_completions", []):
        print(f"  {event['team']} {event['item_name']}: team frame WPA "
              f"{event['team_wpa_delta']:+.2%} (observational, not causal)", flush=True)
    for warning in status.get("warnings", []):
        print(f"  Warning: {warning}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default="http://127.0.0.1:8000")
    parser.add_argument("--interval", type=float, help="Override the server-configured polling interval")
    parser.add_argument("--replay", type=Path, help="JSON file containing one frame or an array of frames")
    parser.add_argument("--monitor", action="store_true", help="View server status without polling the game")
    args = parser.parse_args()
    parsed = urlsplit(args.server)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        parser.error("--server must be an HTTP(S) origin without a path")
    if args.interval is not None and (not math.isfinite(args.interval) or not 1 <= args.interval <= 300):
        parser.error("--interval must be between 1 and 300 seconds")
    if args.replay and args.monitor:
        parser.error("--replay and --monitor cannot be combined")
    server = args.server.rstrip("/")
    interval = args.interval
    while interval is None:
        try:
            interval = float(_read(server + "/api/live/config")["poll_interval_seconds"])
            if not math.isfinite(interval) or not 1 <= interval <= 300:
                raise ValueError("Server returned an invalid polling interval")
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError, KeyError, OSError) as exc:
            print(f"Cannot read live configuration; retrying in 20s: {exc}", file=sys.stderr, flush=True)
            interval = None
            time.sleep(20)
    if args.replay:
        with args.replay.open(encoding="utf-8") as handle:
            replay = json.load(handle)
        frames = replay if isinstance(replay, list) else [replay]
        if not frames:
            parser.error("replay must contain at least one frame")
        session_id = str(uuid.uuid4())
        for frame in frames:
            _display(_read(server + "/api/live/frame", {"session_id": session_id, "data": prepare_payload(frame),
                                                        "interval_seconds": interval, "source": "replay"}))
        return
    session_id = str(uuid.uuid4())
    last_time = -1.0
    finished = False
    offline_since = None
    waiting = False
    while True:
        try:
            if args.monitor:
                _display(_read(server + "/api/live"))
            else:
                try:
                    frame = _read(LIVE_URL, local=True)
                except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                    if not waiting:
                        print(f"Waiting for the local game client: {exc}", file=sys.stderr, flush=True)
                        waiting = True
                        offline_since = time.monotonic()
                    time.sleep(interval)
                    continue
                waiting = False
                game_time = snapshot.number(frame.get("gameData", {}).get("gameTime"), "gameTime")
                if game_time < last_time or (offline_since is not None and
                                             (finished or time.monotonic() - offline_since > 60)):
                    session_id = str(uuid.uuid4())
                    last_time = -1.0
                    finished = False
                offline_since = None
                status = _read(server + "/api/live/frame",
                               {"session_id": session_id, "data": prepare_payload(frame),
                                "interval_seconds": interval, "source": "live"})
                last_time = game_time
                finished = status.get("status") == "finished"
                _display(status)
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError, OSError) as exc:
            print(f"Live update failed: {exc}", file=sys.stderr, flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
