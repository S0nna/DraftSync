"""Look up any League match (indexed, cached or via Riot Match-V5) and build a win-probability chart."""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import quote

import polars as pl
import requests
from dotenv import dotenv_values

SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import predict  # noqa: E402  (shares the model cache with on_demand_match)

ROOT = SRC_DIR.parent
PROCESSED = ROOT / "data" / "processed"
INDEX = PROCESSED / "matches_index.parquet"
WEB_CACHE = ROOT / "data" / "interim" / "web_match_cache"
ON_DEMAND_RAW = ROOT / "data" / "on_demand_cache" / "raw"
ENV = ROOT / ".env"

# Same routing as backfill_perks.py (OC1 is served by the SEA cluster in Match-V5).
ROUTES = {
    **dict.fromkeys(("NA1", "BR1", "LA1", "LA2"), "americas"),
    **dict.fromkeys(("EUW1", "EUN1", "TR1", "RU"), "europe"),
    **dict.fromkeys(("KR", "JP1"), "asia"),
    **dict.fromkeys(("OC1", "PH2", "SG2", "TH2", "TW2", "VN2"), "sea"),
}
DEFAULT_SERVER = "NA1"
SUPPORTED_QUEUE = 420
SWING_LIMIT = 5


class ChartError(Exception):
    status = 500


class InvalidMatchId(ChartError, ValueError):
    status = 400


class MatchNotFound(ChartError):
    status = 404


class UnsupportedMatch(ChartError):
    status = 422


class ApiKeyError(ChartError):
    status = 503


class RiotUnavailable(ChartError):
    status = 502


class RateLimited(ChartError):
    status = 429

    def __init__(self, message: str, retry_after: float = 1.0):
        super().__init__(message)
        self.retry_after = retry_after


def route_for(server: str) -> str:
    try:
        return ROUTES[server.strip().upper()]
    except KeyError:
        raise InvalidMatchId(f"Unsupported server {server!r}; choose one of {', '.join(ROUTES)}") from None


def normalize_match_id(game_id: str | int, server: str | None = None) -> tuple[str, str]:
    """Return (match_id, platform). A pasted platform prefix wins over the selected server."""
    selected = (server or DEFAULT_SERVER).strip().upper()
    route_for(selected)
    text = str(game_id).strip().upper()
    if re.fullmatch(r"[0-9]{5,15}", text):
        return f"{selected}_{text}", selected
    found = re.fullmatch(r"([A-Z0-9]+)[_\s-]+([0-9]{5,15})", text)
    if not found:
        raise InvalidMatchId(f"Invalid game ID {str(game_id)!r}; use a number like 5123456789 or NA1_5123456789")
    platform, number = found.groups()
    route_for(platform)
    return f"{platform}_{number}", platform


# ---------------------------------------------------------------- raw cache + Riot

class _Budget:
    """Conservative in-process budget; deliberately independent of the backfill's rate-limit database."""

    def __init__(self, windows: tuple[tuple[int, float], ...] = ((5, 1.0), (40, 120.0))):
        self.windows = windows
        self.stamps: deque[float] = deque()
        self.lock = threading.Lock()

    def acquire(self, max_wait: float = 5.0) -> None:
        while True:
            with self.lock:
                now = time.monotonic()
                longest = max(span for _, span in self.windows)
                while self.stamps and now - self.stamps[0] > longest:
                    self.stamps.popleft()
                wait = 0.0
                for limit, span in self.windows:
                    recent = [s for s in self.stamps if now - s <= span]
                    if len(recent) >= limit:
                        wait = max(wait, span - (now - recent[-limit]))
                if wait <= 0:
                    self.stamps.append(now)
                    return
            if wait > max_wait:
                raise RateLimited(f"Local Riot request budget exhausted; retry in {wait:.0f}s", wait)
            time.sleep(wait)


_budget = _Budget()
_match_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _validate(payload: Any, match_id: str) -> dict:
    meta = payload.get("metadata") if isinstance(payload, dict) else None
    if not isinstance(meta, dict) or meta.get("matchId") != match_id or not isinstance(payload.get("info"), dict):
        raise RiotUnavailable(f"Riot returned an unexpected payload for {match_id}")
    return payload


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".web-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _read_cached(match_id: str, kind: str) -> dict | None:
    for directory in (WEB_CACHE, ON_DEMAND_RAW):
        path = directory / f"{match_id}.{kind}.json"
        if path.is_file():
            try:
                return _validate(json.loads(path.read_text(encoding="utf-8")), match_id)
            except (ValueError, OSError, ChartError):
                continue
    return None


def _api_key() -> str:
    key = os.environ.get("RIOT_API_KEY") or dotenv_values(ENV).get("RIOT_API_KEY")
    if not key:
        raise ApiKeyError("RIOT_API_KEY is missing; add your Riot key to .env (dev keys expire every 24 hours)")
    return key


def _key_is_valid(session: requests.Session, probe_url: str) -> bool:
    _budget.acquire()
    try:
        return session.get(probe_url, headers={"X-Riot-Token": _api_key()}, timeout=(10, 30),
                           allow_redirects=False).status_code == 200
    except requests.RequestException:
        return False


def _riot_get(session: requests.Session, url: str, match_id: str, probe_url: str | None = None,
              *, raw: bool = False) -> Any:
    for attempt in range(3):
        _budget.acquire()
        try:
            response = session.get(url, headers={"X-Riot-Token": _api_key()}, timeout=(10, 30), allow_redirects=False)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == 2:
                raise RiotUnavailable(f"Could not reach Riot ({type(exc).__name__})") from exc
            time.sleep(2 ** attempt)
            continue
        status = response.status_code
        if status == 200:
            try:
                body = response.json()
                return body if raw else _validate(body, match_id)
            except ValueError as exc:
                raise RiotUnavailable(f"Riot returned invalid JSON for {match_id}") from exc
        if status == 404:
            return None
        if status == 429:
            try:
                retry = max(1.0, float(response.headers.get("Retry-After", 1)))
            except ValueError:
                retry = 1.0
            raise RateLimited(f"Riot rate limit hit; retry in {retry:.0f}s", retry)
        if status == 403 and probe_url and _key_is_valid(session, probe_url):
            return None  # Riot answers 403 (not 404) for match IDs it does not serve
        if status in (401, 403):
            raise ApiKeyError(f"Riot rejected the API key (HTTP {status}); regenerate your 24-hour dev key and update .env")
        if status >= 500 and attempt < 2:
            time.sleep(2 ** attempt)
            continue
        raise RiotUnavailable(f"Riot request failed (HTTP {status})")
    raise RiotUnavailable(f"Riot request failed for {match_id}")


def get_raw_match(match_id: str, platform: str, session: requests.Session | None = None,
                  *, allow_fetch: bool = True) -> tuple[dict, dict, str]:
    """Return (match, timeline, source); source is 'cache' or 'riot'."""
    with _locks_guard:
        lock = _match_locks.setdefault(match_id, threading.Lock())
    with lock:
        match, timeline = _read_cached(match_id, "match"), _read_cached(match_id, "timeline")
        if match and timeline:
            return match, timeline, "cache"
        if not allow_fetch:
            raise UnsupportedMatch(f"Match {match_id} is not cached; generate its match chart first")
        base = f"https://{route_for(platform)}.api.riotgames.com/lol/match/v5/matches/{match_id}"
        owned = session is None
        session = session or requests.Session()
        try:
            if match is None:
                probe = f"https://{platform.lower()}.api.riotgames.com/lol/status/v4/platform-data"
                match = _riot_get(session, base, match_id, probe)
                if match is None:
                    raise MatchNotFound(f"Match {match_id} was not found on Riot's servers")
                _atomic_write(WEB_CACHE / f"{match_id}.match.json", match)
            timeline = _riot_get(session, base + "/timeline", match_id)
            if timeline is None:
                raise UnsupportedMatch(f"Riot has no timeline for {match_id} (too old or unsupported queue)")
            _atomic_write(WEB_CACHE / f"{match_id}.timeline.json", timeline)
        finally:
            if owned:
                session.close()
        return match, timeline, "riot"


# ---------------------------------------------------------------- local index

def load_indexed(match_id: str) -> tuple[pl.DataFrame, dict] | None:
    """Return (frames, index_row) for an indexed match, or None when it is not indexed."""
    if not INDEX.is_file():
        return None
    import duckdb

    with duckdb.connect(config={"threads": 2, "memory_limit": "1GB"}) as connection:
        cursor = connection.execute("SELECT * FROM read_parquet(?) WHERE match_id = ? LIMIT 1", [str(INDEX), match_id])
        row = cursor.fetchall()
        if not row:
            return None
        meta = dict(zip([column[0] for column in cursor.description], row[0]))
        source = meta.get("source_file") or ""
        partition = PROCESSED / "frames.parquet" / source
        if Path(source).name != source or not source.endswith(".parquet") or not partition.is_file():
            raise UnsupportedMatch(f"Indexed frame partition is unavailable for {match_id}")
        frames = connection.sql(
            "SELECT * FROM read_parquet(?) WHERE match_id = ? ORDER BY timestamp_ms",
            params=[str(partition), match_id],
        ).pl()
    if frames.is_empty():
        raise UnsupportedMatch(f"No frames found for indexed match {match_id}")
    return frames, meta


# ---------------------------------------------------------------- chart assembly

def _item_names() -> dict[int, str]:
    path = ROOT / "config" / "legendary_items.json"
    with path.open(encoding="utf-8") as handle:
        return {int(key): value.get("name", f"Item {key}") for key, value in json.load(handle).items()}


def _team(team_id: Any) -> str | None:
    return {100: "blue", 200: "red"}.get(team_id)


def _payload(event: dict) -> dict:
    try:
        return json.loads(event.get("payload_json") or "{}")
    except ValueError:
        return {}


def _frame_events(row: dict, champions: dict[int, str], teams: dict[int, int], items: dict[int, str]) -> list[dict]:
    found: list[dict] = []
    kills = {"blue": 0, "red": 0}
    for event in row.get("events") or []:
        kind = event.get("type")
        team = _team(event.get("killer_team_id") or teams.get(event.get("killer_id")))
        timestamp = event.get("timestamp")
        killer = champions.get(event.get("killer_id"))
        victim = champions.get(event.get("victim_id"))
        assists = [champions.get(pid, f"Player {pid}") for pid in event.get("assisting_participant_ids") or []]
        details = {"timestamp_ms": timestamp, "killer": killer, "victim": victim,
                   "victim_team": _team(teams.get(event.get("victim_id"))), "assisters": assists}
        monster = f"{event.get('monster_type') or ''} {event.get('monster_sub_type') or ''}".upper()
        if kind == "CHAMPION_KILL":
            if team:
                kills[team] += 1
            found.append({"type": "kill", "team": team, "label": f"{killer or 'Unknown'} killed {victim or 'Unknown'}",
                          **details})
        elif kind == "CHAMPION_SPECIAL_KILL":
            extra = _payload(event)
            who = champions.get(event.get("killer_id"), "?")
            length = int(extra.get("multiKillLength") or 0)
            if extra.get("killType") == "KILL_ACE":
                found.append({"type": "ace", "team": team, "label": f"{team or '?'} team ace".capitalize(), **details})
            elif length >= 3:
                name = {3: "Triple", 4: "Quadra", 5: "Penta"}.get(length, f"{length}x")
                found.append({"type": "multikill", "team": team, "label": f"{who} {name} kill", **details})
        elif kind == "ELITE_MONSTER_KILL" and team:
            label = None
            if "ELDER" in monster:
                label = ("elder", "Elder Dragon")
            elif "DRAGON" in monster:
                sub = (event.get("monster_sub_type") or "dragon").replace("_DRAGON", "").replace("_", " ").title()
                label = ("dragon", f"{sub} Dragon")
            elif "BARON" in monster:
                label = ("baron", "Baron Nashor")
            elif "HERALD" in monster:
                label = ("herald", "Rift Herald")
            elif "HORDE" in monster or "VOIDGRUB" in monster:
                label = ("voidgrub", "Voidgrub")
            if label:
                found.append({"type": label[0], "team": team, "label": label[1], **details})
        elif kind == "DRAGON_SOUL_GIVEN":
            found.append({"type": "soul", "team": _team(event.get("team_id")), "label": "Dragon Soul", **details})
        elif kind == "BUILDING_KILL":
            building = str(event.get("building_type") or "").upper()
            team = team or _team({100: 200, 200: 100}.get(event.get("team_id")))
            if "INHIBITOR" in building:
                found.append({"type": "inhibitor", "team": team, "label": "Inhibitor destroyed", **details})
            elif "TOWER" in building:
                found.append({"type": "tower", "team": team, "label": "Tower destroyed", **details})
    if sum(kills.values()) >= 3:
        found.append({"type": "fight", "team": "blue" if kills["blue"] > kills["red"] else
                      "red" if kills["red"] > kills["blue"] else None,
                      "label": f"Fight: Blue {kills['blue']} - {kills['red']} Red kills"})
    delta = row.get("wpa_delta") or 0.0
    purchases = [e for e in row.get("events") or [] if e.get("type") == "ITEM_PURCHASED"
                 and e.get("item_id") in items and not any(
                     u.get("type") == "ITEM_UNDO" and u.get("participant_id") == e.get("participant_id")
                     and u.get("before_id") == e.get("item_id") and (u.get("timestamp") or 0) >= (e.get("timestamp") or 0)
                     for u in row.get("events") or [])]
    for event in purchases:
        pid, item_id = event.get("participant_id"), event["item_id"]
        team = _team(teams.get(pid))
        found.append({"type": "item", "team": team, "item_id": item_id,
                      "item_name": items[item_id],
                      "champion": champions.get(pid), "timestamp_ms": event.get("timestamp"),
                      "label": f"{champions.get(pid) or (team or '?').capitalize()} completed {items[item_id]}"})
    for entry in row.get("new_legendary_item_ids") or []:
        team = _team(entry["team_id"])
        if any(e["item_id"] == entry["item_id"] and _team(teams.get(e.get("participant_id"))) == team for e in purchases):
            continue
        found.append({"type": "item", "team": team, "item_id": entry["item_id"],
                      "item_name": items.get(entry["item_id"], f"Item {entry['item_id']}"),
                      "label": f"{(team or '?').capitalize()} completed {items.get(entry['item_id'], entry['item_id'])}",
                      "wpa_delta": delta if team == "blue" else -delta})
    return found


def _roster(index_roster: list[dict] | None, participants: list[dict] | None) -> list[dict]:
    result = []
    for player in index_roster or []:
        result.append({"participant_id": player.get("participant_id"), "team_id": player.get("team_id"),
                       "role": player.get("role"), "champion": player.get("champion")})
    for player in participants or []:
        name = player.get("summonerName") or player.get("riotIdGameName")
        if name and player.get("riotIdTagline"):
            name += "#" + player["riotIdTagline"]
        result.append({"participant_id": player.get("participantId"), "team_id": player.get("teamId"),
                       "role": player.get("role"), "champion": player.get("championName"),
                       "summoner_name": name})
    return result


def build_chart(frames: pl.DataFrame, roster: list[dict], *, match_id: str, server: str, source: str,
                patch: str | None = None, blue_win: bool | None = None, queue_id: int | None = None) -> dict:
    scored = predict.score_match_wpa(frames)
    if scored.is_empty():
        raise UnsupportedMatch(f"No frames to score for {match_id}")
    items = _item_names()
    champions = {p["participant_id"]: p["champion"] for p in roster}
    teams = {p["participant_id"]: p["team_id"] for p in roster}
    series, swings = [], []
    previous = None
    feature_columns = json.loads((ROOT / "models" / "live_win_prob" / "feature_columns.json").read_text(encoding="utf-8"))
    for row in scored.iter_rows(named=True):
        for player in row.get("players") or []:
            teams.setdefault(player["participant_id"], player["team_id"])
        prob = float(row["win_prob"])
        point = {
            "minute": round(float(row["minute"]), 2), "timestamp_ms": row["timestamp_ms"],
            "blue_win_prob": prob, "red_win_prob": 1.0 - prob,
            "gold_diff": row.get("gold_diff"), "xp_diff": row.get("xp_diff"), "cs_diff": row.get("cs_diff"),
            "legendary_gold_diff": row.get("legendary_gold_diff"), "wpa_delta": float(row["wpa_delta"]),
            "events": _frame_events(row, champions, teams, items),
            "feature_deltas": {
                name: float(row[name] - previous[name]) for name in feature_columns
                if previous is not None and row.get(name) is not None and previous.get(name) is not None
                and row[name] != previous[name]
            },
        }
        series.append(point)
        previous = row
    for point in sorted(series[1:], key=lambda p: abs(p["wpa_delta"]), reverse=True)[:SWING_LIMIT]:
        swings.append({"minute": point["minute"], "timestamp_ms": point["timestamp_ms"],
                       "wpa_delta": point["wpa_delta"], "events": point["events"]})
    first = scored.row(0, named=True)
    if blue_win is None and first.get("blue_win") is not None:
        blue_win = bool(first["blue_win"])
    patch = patch or first.get("patch")
    warning = None
    if queue_id not in (None, SUPPORTED_QUEUE):
        warning = f"Queue {queue_id} is not ranked solo/duo (420); the model was trained on queue 420 only."
    return {
        "match": {
            "match_id": match_id, "server": server, "source": source,
            "patch": ".".join(str(patch).split(".")[:2]) if patch else None,
            "duration_minutes": series[-1]["minute"], "blue_win": blue_win, "queue_id": queue_id,
            "blue_team": [p for p in roster if p["team_id"] == 100],
            "red_team": [p for p in roster if p["team_id"] == 200],
        },
        "series": series, "swings": swings, "warning": warning,
    }


def load_match(game_id: str | int, server: str | None = None, session: requests.Session | None = None,
               *, allow_fetch: bool = True):
    match_id, platform = normalize_match_id(game_id, server)
    indexed = load_indexed(match_id)
    if indexed:
        frames, meta = indexed
        return frames, _roster(meta.get("roster"), None), {
            "match_id": match_id, "server": platform, "source": "index",
            "patch": meta.get("game_version"), "blue_win": meta.get("blue_win")}
    match, timeline, source = get_raw_match(match_id, platform, session, allow_fetch=allow_fetch)
    import on_demand_match

    try:
        frames, participants = on_demand_match.engineer_match(match_id, match, timeline)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        raise UnsupportedMatch(f"Could not build frames for {match_id}: {exc}") from exc
    info = match["info"]
    return frames, _roster(None, participants), {
        "match_id": match_id, "server": platform, "source": source,
        "patch": info.get("gameVersion"), "queue_id": info.get("queueId")}


def find_cached_player_match(riot_id: str, server: str) -> str:
    """Find a player's newest complete ranked match among existing Match-V5 caches."""
    platform = server.strip().upper()
    route_for(platform)
    if riot_id.count("#") != 1:
        raise InvalidMatchId("Enter a Riot ID in GameName#TAG format")
    game_name, tagline = (part.strip() for part in riot_id.split("#", 1))
    if not game_name or not tagline:
        raise InvalidMatchId("Enter a Riot ID in GameName#TAG format")

    candidates: list[tuple[int, str]] = []
    seen: set[str] = set()
    for directory in (WEB_CACHE, ON_DEMAND_RAW):
        if not directory.is_dir():
            continue
        for path in directory.glob("*.match.json"):
            match_id = path.name[:-len(".match.json")]
            if match_id in seen or not match_id.startswith(platform + "_"):
                continue
            seen.add(match_id)
            match = _read_cached(match_id, "match")
            if not match:
                continue
            info = match.get("info") or {}
            if info.get("queueId") != SUPPORTED_QUEUE:
                continue
            participants = info.get("participants") or []
            found = any(
                str(player.get("riotIdGameName") or "").strip().casefold() == game_name.casefold()
                and str(player.get("riotIdTagline") or "").strip().lstrip("#").casefold() == tagline.casefold()
                for player in participants
            )
            if not found:
                continue
            if not any((cache_dir / f"{match_id}.timeline.json").is_file()
                       for cache_dir in (WEB_CACHE, ON_DEMAND_RAW)):
                continue
            timestamp = info.get("gameCreation") or info.get("gameStartTimestamp") or 0
            try:
                created_at = int(timestamp)
            except (TypeError, ValueError):
                created_at = 0
            candidates.append((created_at, match_id))

    if not candidates:
        raise MatchNotFound(
            f"No complete cached ranked match for {game_name}#{tagline} was found in {platform}. "
            "This lookup only searches matches already cached by DraftSync; it does not fetch Riot data."
        )
    return max(candidates)[1]


def fetch_latest_player_match_id(riot_id: str, server: str, session: requests.Session | None = None) -> str:
    """Ask Riot (account-v1 + match-v5) for the player's newest ranked solo/duo match ID."""
    platform = server.strip().upper()
    region = route_for(platform)
    if riot_id.count("#") != 1:
        raise InvalidMatchId("Enter a Riot ID in GameName#TAG format")
    game_name, tagline = (part.strip() for part in riot_id.split("#", 1))
    if not game_name or not tagline:
        raise InvalidMatchId("Enter a Riot ID in GameName#TAG format")
    label = f"{game_name}#{tagline}"
    owned = session is None
    session = session or requests.Session()
    try:
        account_host = "asia" if region == "sea" else region  # account-v1 has no sea cluster
        account = _riot_get(
            session,
            f"https://{account_host}.api.riotgames.com/riot/account/v1/accounts/by-riot-id/"
            f"{quote(game_name, safe='')}/{quote(tagline, safe='')}", label, raw=True)
        puuid = account.get("puuid") if isinstance(account, dict) else None
        if not puuid:
            raise MatchNotFound(f"Riot has no account named {label}")
        ids = _riot_get(
            session,
            f"https://{region}.api.riotgames.com/lol/match/v5/matches/by-puuid/{quote(puuid, safe='')}/ids"
            f"?queue={SUPPORTED_QUEUE}&start=0&count=1", label, raw=True)
    finally:
        if owned:
            session.close()
    if not isinstance(ids, list) or not ids:
        raise MatchNotFound(f"Riot lists no recent ranked solo/duo games for {label}")
    match_id = str(ids[0]).upper()
    if not match_id.startswith(platform + "_"):
        match_id = normalize_match_id(match_id, platform)[0]
    return match_id


def latest_player_chart(riot_id: str, server: str, session: requests.Session | None = None) -> dict:
    """Chart the player's newest ranked match, using Riot for the lookup and for anything not cached.

    If Riot is unreachable or rejects the request, fall back to the newest locally cached match.
    """
    try:
        match_id = fetch_latest_player_match_id(riot_id, server, session)
        frames, roster, metadata = load_match(match_id, server, session)
    except InvalidMatchId:
        raise
    except (ApiKeyError, RateLimited, RiotUnavailable, MatchNotFound, UnsupportedMatch) as exc:
        try:
            cached = find_cached_player_match(riot_id, server)
        except MatchNotFound:
            raise exc from None
        frames, roster, metadata = load_match(cached, server, allow_fetch=False)
    return build_chart(frames, roster, **metadata)


def latest_cached_player_chart(riot_id: str, server: str) -> dict:
    match_id = find_cached_player_match(riot_id, server)
    frames, roster, metadata = load_match(match_id, server, allow_fetch=False)
    return build_chart(frames, roster, **metadata)


def match_chart(game_id: str | int, server: str | None = None, session: requests.Session | None = None) -> dict:
    frames, roster, metadata = load_match(game_id, server, session)
    return build_chart(frames, roster, **metadata)
