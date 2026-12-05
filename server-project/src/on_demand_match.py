"""Fetch and engineer a single match without modifying the indexed dataset."""
from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import duckdb
import polars as pl
import requests
import yaml
from dotenv import dotenv_values

import backfill_perks as backfill
import build_features
import ingest
from predict import MODEL_DIR, _artifacts


ROOT = Path(__file__).resolve().parents[1]
PROCESSED = ROOT / "data" / "processed"
CACHE = ROOT / "data" / "on_demand_cache"
COLLECTOR = Path.home() / "draftsync-pilot" / "collector"


class MatchNotFound(ValueError):
    def __init__(self, message: str, match_id: str | None = None):
        super().__init__(message)
        self.match_id = match_id


def resolve_match(connection: duckdb.DuckDBPyConnection, index: Path, match_id: str | None) -> tuple[str, str]:
    path = str(index)
    if match_id is None:
        rows = connection.execute(
            "SELECT match_id, source_file FROM read_parquet(?) ORDER BY match_id LIMIT 1", [path]
        ).fetchall()
    else:
        rows = connection.execute(
            "SELECT match_id, source_file FROM read_parquet(?) WHERE match_id = ? LIMIT 2", [path, match_id]
        ).fetchall()
        if not rows:
            candidate = match_id.strip()
            if re.fullmatch(r"[0-9]+", candidate):
                rows = connection.execute(
                    "SELECT match_id, source_file FROM read_parquet(?) "
                    "WHERE regexp_extract(match_id, '^[A-Za-z0-9]+_([0-9]+)$', 1) = ? "
                    "ORDER BY match_id LIMIT 6",
                    [path, candidate],
                ).fetchall()
            elif re.fullmatch(r"[A-Za-z0-9]+[_ -]+[0-9]+", candidate):
                normalized = re.sub(r"[_ -]+", "_", candidate).upper()
                rows = connection.execute(
                    "SELECT match_id, source_file FROM read_parquet(?) "
                    "WHERE upper(match_id) = ? ORDER BY match_id LIMIT 6",
                    [path, normalized],
                ).fetchall()
        if not rows or len(rows) > 1:
            samples = connection.execute(
                "SELECT DISTINCT match_id FROM read_parquet(?) ORDER BY match_id LIMIT 5", [path]
            ).fetchall()
            examples = ", ".join(row[0] for row in samples) or "(index is empty)"
            if rows:
                candidates = ", ".join(row[0] for row in rows[:5])
                more = ", ..." if len(rows) > 5 else ""
                raise ValueError(
                    f"Ambiguous match ID {match_id!r}: {candidates}{more}. "
                    f"Use the exact indexed ID. Sample match IDs: {examples}"
                )
            raise MatchNotFound(f"Match not found in index: {match_id!r}. Sample match IDs: {examples}")
    if not rows:
        raise ValueError("Match index is empty")
    return rows[0]


def load_indexed_match(match_id: str | None) -> tuple[pl.DataFrame, list[dict]]:
    index = PROCESSED / "matches_index.parquet"
    if not index.is_file():
        raise FileNotFoundError(f"Match index not found: {index}")
    with duckdb.connect(config={"threads": 2, "memory_limit": "1GB"}) as connection:
        match_id, source_file = resolve_match(connection, index, match_id)
        if not source_file or Path(source_file).name != source_file or not source_file.startswith("part-") or not source_file.endswith(".parquet"):
            raise ValueError(f"Invalid frame partition in index for {match_id}: {source_file!r}")
        partition = PROCESSED / "frames.parquet" / source_file
        if not partition.is_file():
            raise FileNotFoundError(f"Indexed frame partition not found: {partition}")
        _, _, features, _ = _artifacts()
        columns = list(dict.fromkeys(["match_id", "timestamp_ms", "minute", *features]))
        selection = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
        frames = pl.from_arrow(connection.sql(
            f"SELECT {selection} FROM read_parquet(?) WHERE match_id = ? ORDER BY timestamp_ms",
            params=[str(partition), match_id],
        ).to_arrow_table())
        if frames.is_empty():
            raise MatchNotFound(f"No frames found in indexed partition for {match_id}", match_id)
        roster = connection.execute(
            "SELECT roster FROM read_parquet(?) WHERE match_id = ?", [str(index), match_id]
        ).fetchone()[0]
    participants = [{
        "puuid": None, "riotIdGameName": None, "riotIdTagline": None,
        "championName": p.get("champion"), "teamId": p.get("team_id"),
        "role": p.get("role"), "participantId": p.get("participant_id"),
    } for p in (roster or [])]
    return frames, participants


def get_match(match_id: str | None, no_fetch: bool = False, refresh: bool = False) -> tuple[pl.DataFrame, list[dict]]:
    if no_fetch and refresh:
        raise ValueError("--no-fetch and --refresh cannot be used together")
    try:
        return load_indexed_match(match_id)
    except MatchNotFound as exc:
        if not match_id:
            raise
        return load_on_demand(exc.match_id or match_id, no_fetch=no_fetch, refresh=refresh)


def canonical_id(value: str) -> str:
    candidate = re.sub(r"[_ -]+", "_", value.strip()).upper()
    backfill.parse_match_id(candidate)
    return candidate


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".on-demand-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_payload(payload: Any, match_id: str) -> dict:
    if not isinstance(payload, dict) or not isinstance(payload.get("metadata"), dict):
        raise ValueError(f"Invalid Riot payload for {match_id}: missing metadata")
    if payload["metadata"].get("matchId") != match_id or not isinstance(payload.get("info"), dict):
        raise ValueError(f"Invalid Riot payload for {match_id}: incorrect match ID or missing info")
    return payload


def fetch_payload(db, session: requests.Session, match_id: str, timeline: bool) -> dict:
    route, _ = backfill.parse_match_id(match_id)
    url = f"https://{route}.api.riotgames.com/lol/match/v5/matches/{match_id}"
    if timeline:
        url += "/timeline"
    for attempt in range(3):
        key = dotenv_values(backfill.ENV).get("RIOT_API_KEY")
        if not key:
            raise ValueError("RIOT_API_KEY missing from .env")
        while True:
            delay = backfill.reserve_request(db)
            if not delay:
                break
            time.sleep(delay)
        try:
            response = session.get(url, headers={"X-Riot-Token": key}, timeout=(10, 30), allow_redirects=False)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == 2:
                raise RuntimeError(f"Riot request failed after 3 attempts: {type(exc).__name__}") from exc
            delay = 2 ** attempt
            backfill.defer(db, delay)
            continue
        if response.status_code == 429:
            delay = max(1.0, backfill.retry_after(response.headers.get("Retry-After")))
            backfill.defer(db, delay)
            raise RuntimeError(f"Riot rate limit (HTTP 429); retry after {delay:.1f} seconds")
        if response.status_code in (401, 403):
            raise RuntimeError(f"Riot rejected the API key (HTTP {response.status_code}); regenerate/update .env")
        if 500 <= response.status_code < 600 and attempt < 2:
            backfill.defer(db, 2 ** attempt)
            continue
        if response.status_code != 200:
            raise RuntimeError(f"Riot request failed for {match_id} (HTTP {response.status_code})")
        try:
            return validate_payload(response.json(), match_id)
        except requests.exceptions.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON from Riot for {match_id}") from exc
    raise RuntimeError(f"Riot request failed for {match_id} after 3 attempts")


def model_features() -> list[str]:
    _, _, columns, _ = _artifacts()
    with (MODEL_DIR / "active_features.yaml").open(encoding="utf-8") as file:
        trained_config = yaml.safe_load(file)
    _, current_config = build_features._settings()
    if build_features._active_features(trained_config) != build_features._active_features(current_config):
        raise ValueError("Current feature plugins differ from the model's training configuration")
    with (MODEL_DIR / "legendary_items.json").open(encoding="utf-8") as file:
        trained_items = json.load(file)
    with (ROOT / "config" / "legendary_items.json").open(encoding="utf-8") as file:
        current_items = json.load(file)
    if trained_items != current_items:
        raise ValueError("Current legendary item catalog differs from the model's training catalog")
    return columns


def cache_signature() -> str:
    model_features()
    files = [
        ROOT / "src" / "ingest.py", ROOT / "src" / "build_features.py",
        ROOT / "src" / "on_demand_snapshots.mjs",
        MODEL_DIR / "feature_columns.json", MODEL_DIR / "active_features.yaml",
        MODEL_DIR / "legendary_items.json",
        COLLECTOR / "snapshots.mjs", COLLECTOR / "participant-pairing.mjs",
        *sorted((ROOT / "src" / "features").glob("*.py")),
    ]
    digest = hashlib.sha256()
    for path in files:
        if not path.is_file():
            raise FileNotFoundError(f"Pipeline file not found: {path}")
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def engineer_match(match_id: str, match: dict, timeline: dict) -> tuple[pl.DataFrame, list[dict]]:
    validate_payload(match, match_id)
    validate_payload(timeline, match_id)
    columns = model_features()
    if not (COLLECTOR / "snapshots.mjs").is_file() or not (COLLECTOR / "participant-pairing.mjs").is_file():
        raise FileNotFoundError(f"Original collector snapshot adapter not found in {COLLECTOR}")
    result = subprocess.run(
        ["node", str(ROOT / "src" / "on_demand_snapshots.mjs"), str(COLLECTOR)],
        input=json.dumps({"match": match, "timeline": timeline}), text=True,
        capture_output=True, check=False,
    )
    if result.returncode:
        raise ValueError(f"Collector snapshot conversion failed: {result.stderr.strip()}")
    snapshots = json.loads(result.stdout)
    CACHE.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".snapshots-", suffix=".ndjson.gz", dir=CACHE)
    try:
        with os.fdopen(fd, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb") as file:
            for frame in snapshots:
                file.write(json.dumps(frame).encode("utf-8") + b"\n")
        rows = ingest._process_file(temp)
    finally:
        os.unlink(temp)
    if not rows:
        raise ValueError(f"No valid training-compatible frames for {match_id}")
    standardized = pl.DataFrame(rows, schema=ingest.FRAME_SCHEMA, orient="row", strict=False)
    with (MODEL_DIR / "active_features.yaml").open(encoding="utf-8") as file:
        enabled = build_features._active_features(yaml.safe_load(file))
    frames = build_features.engineer(standardized, enabled)
    missing = [column for column in columns if column not in frames.columns]
    invalid = [column for column in columns if column in frames.columns and frames.schema[column] != pl.Float64]
    if missing or invalid:
        raise ValueError(f"Model feature schema mismatch: missing={missing}, non-Float64={invalid}")
    participants = [{
        "puuid": p.get("puuid"), "riotIdGameName": p.get("riotIdGameName"),
        "riotIdTagline": p.get("riotIdTagline"), "championName": p.get("championName"),
        "teamId": p.get("teamId"), "role": p.get("teamPosition"),
        "participantId": p.get("participantId"),
    } for p in match["info"]["participants"]]
    return frames, participants


def load_on_demand(value: str, no_fetch: bool = False, refresh: bool = False) -> tuple[pl.DataFrame, list[dict]]:
    if no_fetch and refresh:
        raise ValueError("--no-fetch and --refresh cannot be used together")
    match_id = canonical_id(value)
    CACHE.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock_dir = CACHE / ".locks"
    lock_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(lock_dir / f"{match_id}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _load_on_demand(match_id, no_fetch, refresh)


def _load_on_demand(match_id: str, no_fetch: bool, refresh: bool) -> tuple[pl.DataFrame, list[dict]]:
    processed = CACHE / f"{match_id}.parquet"
    match_path = CACHE / "raw" / f"{match_id}.match.json"
    timeline_path = CACHE / "raw" / f"{match_id}.timeline.json"
    metadata_path = CACHE / f"{match_id}.participants.json"
    signature = cache_signature()
    if processed.is_file() and metadata_path.is_file() and not refresh:
        with metadata_path.open(encoding="utf-8") as file:
            metadata = json.load(file)
        if metadata["signature"] == signature:
            return pl.read_parquet(processed), metadata["participants"]
    payloads = []
    for path in (match_path, timeline_path):
        if path.is_file() and not refresh:
            with path.open(encoding="utf-8") as file:
                payloads.append(validate_payload(json.load(file), match_id))
        else:
            payloads.append(None)
    if any(payload is None for payload in payloads):
        if no_fetch:
            raise ValueError(f"Match {match_id} is not indexed or cached; --no-fetch prevents Riot requests")
        if not backfill.DB_PATH.is_file():
            raise FileNotFoundError("Shared Riot rate-limit database is missing; start the backfill first")
        with (backfill.INTERIM / "perks_backfill.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Riot backfill is running; stop it before fetching an on-demand match") from exc
            with backfill.connect(backfill.DB_PATH) as db, requests.Session() as session:
                if backfill.state(db, "seeded") != "1":
                    raise RuntimeError("Shared Riot rate limiter is not initialized; start the backfill first")
                for index, path in enumerate((match_path, timeline_path)):
                    if payloads[index] is None:
                        payloads[index] = fetch_payload(db, session, match_id, bool(index))
                        atomic_write(path, json.dumps(payloads[index]).encode("utf-8"))
    frames, participants = engineer_match(match_id, *payloads)
    with tempfile.NamedTemporaryFile(prefix=".on-demand-", suffix=".parquet", dir=CACHE, delete=False) as file:
        temp = file.name
    try:
        frames.write_parquet(temp, compression="zstd", statistics=True)
        atomic_write(metadata_path, json.dumps({"signature": None, "participants": []}).encode("utf-8"))
        os.replace(temp, processed)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    atomic_write(metadata_path, json.dumps({"signature": signature, "participants": participants}).encode("utf-8"))
    return frames, participants
