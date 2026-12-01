"""Backfill Match-V5 participant perks into a durable SQLite queue and Parquet."""
from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Event

import pyarrow as pa
import pyarrow.parquet as pq
import requests
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
INTERIM = ROOT / "data" / "interim"
INDEX = ROOT / "data" / "processed" / "matches_index.parquet"
SNAPSHOTS = Path.home() / "draftsync-pilot" / "collector-data" / "snapshots"
DB_PATH = INTERIM / "perks_progress.db"
OUTPUT = INTERIM / "match_perks.parquet"
ENV = ROOT / ".env"

ROUTES = {
    **dict.fromkeys(("NA1", "BR1", "LA1", "LA2"), "americas"),
    **dict.fromkeys(("EUW1", "EUN1", "TR1", "RU"), "europe"),
    **dict.fromkeys(("KR", "JP1"), "asia"),
    **dict.fromkeys(("OC1", "PH2", "SG2", "TH2", "TW2", "VN2"), "sea"),
}
MATCH_ID = re.compile(r"^([A-Z0-9]+)_([0-9]+)$")
SCHEMA = pa.schema([
    ("match_id", pa.string()), ("participant_id", pa.int32()),
    ("champion_id", pa.int32()), ("team_id", pa.int32()), ("role", pa.string()),
    ("primary_style", pa.int32()), ("sub_style", pa.int32()),
    ("keystone_id", pa.int32()), ("perk_ids", pa.list_(pa.int32())),
    ("stat_perks", pa.list_(pa.int32())),
])
STOP = Event()
LOG = logging.getLogger("backfill_perks")


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS queue (
            match_id TEXT PRIMARY KEY, game_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending', 'done', 'not_found_404', 'invalid_payload')),
            invalid_attempts INTEGER NOT NULL DEFAULT 0,
            error_reason TEXT
        );
        CREATE INDEX IF NOT EXISTS queue_order ON queue(status, game_id DESC, match_id);
        CREATE TABLE IF NOT EXISTS perks (
            match_id TEXT NOT NULL, participant_id INTEGER NOT NULL,
            champion_id INTEGER NOT NULL, team_id INTEGER NOT NULL, role TEXT,
            primary_style INTEGER NOT NULL, sub_style INTEGER NOT NULL,
            keystone_id INTEGER NOT NULL, perk_ids TEXT NOT NULL, stat_perks TEXT NOT NULL,
            PRIMARY KEY(match_id, participant_id),
            FOREIGN KEY(match_id) REFERENCES queue(match_id)
        );
        CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS requests (requested_at REAL NOT NULL);
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(queue)")}
    if "invalid_attempts" not in columns:
        with db:
            db.execute("BEGIN")
            db.execute("""
                CREATE TABLE queue_new (
                    match_id TEXT PRIMARY KEY, game_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'done', 'not_found_404', 'invalid_payload')),
                    invalid_attempts INTEGER NOT NULL DEFAULT 0,
                    error_reason TEXT
                )
            """)
            db.execute("INSERT INTO queue_new(match_id, game_id, status) SELECT match_id, game_id, status FROM queue")
            db.execute("DROP TABLE queue")
            db.execute("ALTER TABLE queue_new RENAME TO queue")
            db.execute("CREATE INDEX queue_order ON queue(status, game_id DESC, match_id)")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("Foreign key violation during queue migration")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def state(db: sqlite3.Connection, key: str, default: str = "") -> str:
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def put_state(db: sqlite3.Connection, key: str, value: object) -> None:
    db.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?, ?)", (key, str(value)))


def parse_match_id(match_id: str) -> tuple[str, int]:
    match = MATCH_ID.fullmatch(match_id)
    if not match or match[1] not in ROUTES:
        raise ValueError(f"Unsupported match ID: {match_id!r}")
    number = int(match[2])
    if number > 9223372036854775807:
        raise ValueError(f"Match ID exceeds SQLite integer range: {match_id!r}")
    return ROUTES[match[1]], number


def seed_queue(db: sqlite3.Connection, index: Path, snapshots: Path) -> None:
    if state(db, "seeded") == "1":
        return
    if not index.is_file() and not snapshots.is_dir():
        raise FileNotFoundError("Neither the match index nor snapshot directory exists")
    count = 0
    with db:
        def add(match_id: str) -> None:
            nonlocal count
            _, game_id = parse_match_id(match_id)
            db.execute("INSERT OR IGNORE INTO queue(match_id, game_id) VALUES (?, ?)",
                       (match_id, game_id))
            count += 1

        if index.is_file():
            parquet = pq.ParquetFile(index)
            for batch in parquet.iter_batches(columns=["match_id"], batch_size=10000):
                for match_id in batch.column(0).to_pylist():
                    add(match_id)
        if snapshots.is_dir():
            for path in snapshots.glob("*.ndjson.gz"):
                add(path.name[:-len(".ndjson.gz")])
        if not count:
            raise ValueError("No match IDs found in the index or snapshot directory")
        put_state(db, "seeded", 1)
        # Let any collector request window drain before this process starts.
        put_state(db, "not_before", time.time() + 120)
    LOG.info("Queue initialized with %d unique matches", db.execute("SELECT count(*) FROM queue").fetchone()[0])


def extract(match_id: str, payload: dict) -> list[tuple]:
    if payload["metadata"]["matchId"] != match_id:
        raise ValueError("Match-V5 returned a different match ID")
    participants = payload["info"]["participants"]
    if len(participants) != 10:
        raise ValueError(f"Expected 10 participants, got {len(participants)}")
    rows = []
    for participant_index, participant in enumerate(participants, 1):
        styles = {s["description"]: s for s in participant["perks"]["styles"]}
        primary, secondary = styles["primaryStyle"], styles["subStyle"]
        selected = [s["perk"] for s in primary["selections"]]
        selected += [s["perk"] for s in secondary["selections"]]
        shards = participant["perks"]["statPerks"]
        stats = [shards["offense"], shards["flex"], shards["defense"]]
        if len(primary["selections"]) != 4 or len(secondary["selections"]) != 2:
            raise ValueError(
                f"Participant {participant_index}: expected four primary and two secondary runes, "
                f"got {len(primary['selections'])} and {len(secondary['selections'])}"
            )
        values = [participant["participantId"], participant["championId"], participant["teamId"],
                  primary["style"], secondary["style"], *selected, *stats]
        for field, value in zip(
            ("participantId", "championId", "teamId", "primaryStyle", "subStyle",
             "primary rune 1", "primary rune 2", "primary rune 3", "primary rune 4",
             "secondary rune 1", "secondary rune 2", "offense", "flex", "defense"),
            values,
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                detail = str(value) if type(value) is int else type(value).__name__
                raise ValueError(f"Participant {participant_index}: invalid {field} ({detail})")
        role = participant.get("teamPosition") or participant.get("individualPosition") or participant.get("role") or None
        rows.append((match_id, participant["participantId"], participant["championId"],
                     participant["teamId"], role, primary["style"], secondary["style"],
                     selected[0], json.dumps(selected), json.dumps(stats)))
    if {row[1] for row in rows} != set(range(1, 11)):
        raise ValueError("Participant IDs must be unique and range from 1 to 10")
    return rows


def complete(db: sqlite3.Connection, match_id: str, rows: list[tuple] | None) -> None:
    with db:
        if rows is not None:
            db.executemany("INSERT INTO perks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        cursor = db.execute("UPDATE queue SET status=? WHERE match_id=? AND status='pending'",
                            ("done" if rows is not None else "not_found_404", match_id))
        if cursor.rowcount != 1:
            raise RuntimeError("Attempted to complete a non-pending match")


def record_invalid_payload(db: sqlite3.Connection, match_id: str, reason: str) -> int:
    with db:
        cursor = db.execute("""
            UPDATE queue
            SET invalid_attempts=invalid_attempts+1, error_reason=?,
                status=CASE WHEN invalid_attempts+1 >= 3 THEN 'invalid_payload' ELSE 'pending' END
            WHERE match_id=? AND status='pending'
        """, (reason, match_id))
        if cursor.rowcount != 1:
            raise RuntimeError("Attempted to mark a non-pending match invalid")
        return db.execute("SELECT invalid_attempts FROM queue WHERE match_id=?", (match_id,)).fetchone()[0]


def export(db: sqlite3.Connection, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".match_perks-", suffix=".parquet", dir=output.parent)
    os.close(fd)
    try:
        with pq.ParquetWriter(temp_name, SCHEMA, compression="zstd") as writer:
            cursor = db.execute("SELECT * FROM perks ORDER BY match_id, participant_id")
            while True:
                rows = cursor.fetchmany(10000)
                if not rows:
                    break
                records = []
                for row in rows:
                    records.append(dict(zip(SCHEMA.names, (*row[:8], json.loads(row[8]), json.loads(row[9])))))
                writer.write_table(pa.Table.from_pylist(records, schema=SCHEMA))
        with open(temp_name, "rb") as file:
            os.fsync(file.fileno())
        os.replace(temp_name, output)
        directory = os.open(output.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    LOG.info("Exported %d participant rows", db.execute("SELECT count(*) FROM perks").fetchone()[0])


def reserve_request(db: sqlite3.Connection) -> float:
    """Reserve a request time persistently; return seconds to wait if not yet safe."""
    now = time.time()
    with db:
        db.execute("DELETE FROM requests WHERE requested_at <= ?", (now - 120,))
        times = [r[0] for r in db.execute("SELECT requested_at FROM requests ORDER BY requested_at")]
        earliest = float(state(db, "not_before", "0"))
        if times:
            earliest = max(earliest, times[-1] + 1.3)
        if len(times) >= 95:
            earliest = max(earliest, times[-95] + 120.1)
        if earliest > now:
            return earliest - now
        db.execute("INSERT INTO requests VALUES (?)", (now,))
    return 0


def retry_after(value: str | None) -> float:
    if not value:
        return 60.0
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            return max(0.0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 60.0


def defer(db: sqlite3.Connection, seconds: float) -> None:
    with db:
        put_state(db, "not_before", max(float(state(db, "not_before", "0")), time.time() + seconds))


def fetch_one(db: sqlite3.Connection, session: requests.Session, match_id: str) -> bool:
    """Return whether this match was durably completed."""
    route, _ = parse_match_id(match_id)
    delay = reserve_request(db)
    if delay:
        STOP.wait(delay)
        return False
    config = dotenv_values(ENV)
    key = config.get("RIOT_API_KEY")
    if not key:
        LOG.error("RIOT_API_KEY missing from .env; retrying in 60 seconds")
        defer(db, 60)
        return False
    url = f"https://{route}.api.riotgames.com/lol/match/v5/matches/{match_id}"
    try:
        response = session.get(url, headers={"X-Riot-Token": key}, timeout=(10, 30), allow_redirects=False)
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise TransientError(type(exc).__name__) from exc
    if response.status_code == 404:
        complete(db, match_id, None)
    elif response.status_code == 200:
        try:
            rows = extract(match_id, response.json())
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            raise InvalidPayloadError(f"{type(exc).__name__}: {exc}") from exc
        complete(db, match_id, rows)
    elif response.status_code == 429:
        wait = max(1.0, retry_after(response.headers.get("Retry-After")))
        LOG.warning("Riot rate limit: retrying after %.1f seconds", wait)
        defer(db, wait)
        return False
    elif response.status_code in (401, 403):
        LOG.error("Riot rejected the API key (HTTP %d); update .env; retrying in 60 seconds", response.status_code)
        defer(db, 60)
        return False
    elif 500 <= response.status_code < 600:
        raise TransientError(f"Riot HTTP {response.status_code}")
    else:
        LOG.error("Unexpected Riot HTTP %d for %s; retrying in 60 seconds", response.status_code, match_id)
        defer(db, 60)
        return False
    return True


class TransientError(Exception):
    pass


class InvalidPayloadError(Exception):
    pass


def notify_windows(host: str, user: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", host) or not re.fullmatch(r"[A-Za-z0-9._-]+", user):
        LOG.error("Invalid NOTIFY_SSH_HOST or NOTIFY_SSH_USER")
        return False
    name = "DraftSyncPerks-" + uuid.uuid4().hex
    popup = (
        "Add-Type -AssemblyName PresentationFramework; "
        "[System.Windows.MessageBox]::Show('DraftSync: Rune backfill complete!') | Out-Null; "
        f"Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false"
    )
    encoded_popup = base64.b64encode(popup.encode("utf-16le")).decode("ascii")
    command = (
        "$ErrorActionPreference='Stop'; "
        f"$a=New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -EncodedCommand {encoded_popup}'; "
        "$p=New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive; "
        f"Register-ScheduledTask -TaskName '{name}' -Action $a -Principal $p | Out-Null; "
        f"Start-ScheduledTask -TaskName '{name}'"
    )
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    try:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", f"{user}@{host}",
             "powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.error("Windows notification failed (%s)", type(exc).__name__)
        return False
    if result.returncode:
        LOG.error("Windows notification scheduling failed (SSH exit %d)", result.returncode)
        return False
    LOG.info("Windows interactive notification scheduled")
    return True


def notify_webhook(session: requests.Session, url: str) -> bool:
    try:
        if "discord.com/api/webhooks/" in url or "discordapp.com/api/webhooks/" in url:
            response = session.post(url, json={"content": "DraftSync: Rune backfill complete!"},
                                    timeout=(10, 30), allow_redirects=False)
        else:
            response = session.post(url, data=b"DraftSync: Rune backfill complete!",
                                    timeout=(10, 30), allow_redirects=False)
        if 200 <= response.status_code < 300:
            LOG.info("Completion notification delivered")
            return True
        LOG.error("Notification failed with HTTP %d; will retry", response.status_code)
    except requests.RequestException as exc:
        LOG.error("Notification failed (%s); will retry", type(exc).__name__)
    return False


def notify(db: sqlite3.Connection, session: requests.Session) -> bool:
    config = dotenv_values(ENV)
    host, user = config.get("NOTIFY_SSH_HOST"), config.get("NOTIFY_SSH_USER")
    url = config.get("NOTIFY_WEBHOOK_URL")
    if bool(host) != bool(user):
        LOG.error("Both NOTIFY_SSH_HOST and NOTIFY_SSH_USER are required")
    if not (host and user) and not url:
        LOG.error("No completion notification configured; will retry")
        return False
    if host and user and state(db, "ssh_notified") != "1":
        if notify_windows(host, user):
            with db:
                put_state(db, "ssh_notified", 1)
    if url and state(db, "webhook_notified") != "1":
        if notify_webhook(session, url):
            with db:
                put_state(db, "webhook_notified", 1)
    return (not host or not user or state(db, "ssh_notified") == "1") and (
        not url or state(db, "webhook_notified") == "1")


def run(db: sqlite3.Connection, session: requests.Session) -> None:
    seed_queue(db, INDEX, SNAPSHOTS)
    export(db, OUTPUT)
    completed_since_export = 0
    backoff = 1.0
    while not STOP.is_set():
        row = db.execute("SELECT match_id FROM queue WHERE status='pending' ORDER BY game_id DESC, match_id LIMIT 1").fetchone()
        if not row:
            if completed_since_export:
                export(db, OUTPUT)
                completed_since_export = 0
            if state(db, "notified") != "1" and notify(db, session):
                with db:
                    put_state(db, "notified", 1)
            STOP.wait(60)
            continue
        try:
            if fetch_one(db, session, row[0]):
                completed_since_export += 1
                backoff = 1.0
                LOG.info("Completed %s (%d since export)", row[0], completed_since_export)
                if completed_since_export >= 1000:
                    export(db, OUTPUT)
                    completed_since_export = 0
        except TransientError as exc:
            LOG.warning("%s for %s; retrying in %.0f seconds", exc, row[0], backoff)
            defer(db, backoff)
            backoff = min(backoff * 2, 60)
        except InvalidPayloadError as exc:
            attempts = record_invalid_payload(db, row[0], str(exc))
            if attempts >= 3:
                LOG.error("Skipping %s after %d invalid Match-V5 payload attempts: %s", row[0], attempts, exc)
                backoff = 1.0
            else:
                delay = min(2 ** (attempts - 1), 60)
                LOG.warning("Invalid Match-V5 payload for %s (attempt %d/3): %s; retrying in %d seconds",
                            row[0], attempts, exc, delay)
                defer(db, delay)
    if completed_since_export:
        export(db, OUTPUT)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    INTERIM.mkdir(parents=True, exist_ok=True)
    os.umask(0o077)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())
    with open(INTERIM / "perks_backfill.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with connect(DB_PATH) as db, requests.Session() as session:
            run(db, session)


if __name__ == "__main__":
    main()
