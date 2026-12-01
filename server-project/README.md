# Draftsync Win Probability and WPA

The pipeline streams match snapshots into typed, match-preserving Parquet partitions, then builds a training matrix from enabled feature plugins. Raw snapshots stay read-only. Run scripts from the project root with `.venv/bin/python src/<script>.py`.

## Initial setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python src/schema_inspect.py
.venv/bin/python src/sync_ddragon.py
```

`sync_ddragon.py` uses the latest Data Dragon patch by default; `--patch VERSION` selects a dataset patch explicitly.

## Dry run, full ETL, and training

Always validate a 1,000-match sample first:

```bash
.venv/bin/python src/ingest.py --limit 1000
.venv/bin/python src/build_features.py
.venv/bin/python -c "import polars as pl; d=pl.scan_parquet('data/processed/frames.parquet/*.parquet'); print(d.collect_schema()); print(d.select(pl.len()).collect())"
```

When the sample output is sound, run without `--limit` to process the full snapshot directory. Partitions are written at match boundaries; `--chunk-rows` bounds the approximate row count per partition and `--workers` is capped at four. The feature builder writes corresponding partitions under `data/processed/frames.parquet/`. Train with:

```bash
.venv/bin/python src/train_model.py
```

The split is by unique `match_id`, not by frame. Model, validation calibrator, evaluation report, calibration plot, feature columns, and config snapshots are saved under `models/live_win_prob/`.

## Adding a feature plugin

1. Add `src/features/<name>.py` with `def extract(df: pl.DataFrame) -> pl.DataFrame`. Use standardized `players` and `events` columns from interim Parquet; keep calculations causal (only use the current and earlier frames).
2. Add `<name>: true` under `features` in `config/features.yaml`. Feature modules with an `extract` function are discovered automatically.
3. Re-run `src/build_features.py` against interim data, then `src/train_model.py`.

No raw gzip files need to be parsed again when adding a plugin. Interim Parquet preserves each player's frame-level stats and reconstructed item IDs, plus normalized frame events and their source payloads.

## Inference and WPA

`src/predict.py` exposes `predict_win_prob`, `compute_wpa_delta`, and `score_match_wpa`. Inference frames must use the standardized schema and include per-player `team_id`, stats, and current `items`; raw collector snapshots alone do not include full inventory state, so reconstruct inventories across a match with ingestion before scoring. The match scorer returns calibrated probabilities, per-frame WPA deltas, and newly completed legendary IDs.

## Data explorer

Build the compact indexes after processing data and training, and rebuild them whenever either the model or processed frames change:

```bash
.venv/bin/python src/sync_champions_runes.py --patch 16.23.1
.venv/bin/python src/build_indexes.py
.venv/bin/python src/explore.py summary --champion Pyke --vs Thresh
.venv/bin/python src/explore.py matches --champion Pyke --vs Thresh --same-lane --role SUPPORT --limit 20
.venv/bin/python src/explore.py match EUN1_4024717434
.venv/bin/python src/explore.py items --champion Pyke --vs Thresh --same-lane --order 2 --min-games 20
.venv/bin/python src/explore.py runes --champion Pyke --vs Thresh --role SUPPORT --min-games 30
.venv/bin/python src/explore.py sql "SELECT game_version, count(*) AS games FROM matches_index GROUP BY game_version"
```

Use the same Data Dragon version for champion/rune sync and item sync; omit `--patch` to use the current latest version. The first index build reads only the first valid line of each raw snapshot for participant metadata, because existing interim data does not retain champions or runes. Later builds reuse cached rosters from `matches_index.parquet`; use `--refresh-metadata` after updating the lookup maps or enriching raw participant headers. The raw folder is never modified. `--limit-parts 1 --output-dir data/processed/champion_sample` makes a small test index without replacing the full indexes.

Start the web app persistently using the user service (the server must have user lingering enabled):

```bash
systemctl --user link "$HOME/draftsync/draftsync-api.service"
systemctl --user enable --now draftsync-api.service
systemctl --user status draftsync-api.service
journalctl --user -u draftsync-api.service
```

Open `http://10.0.0.111:8000/explore` for the dashboard, `http://10.0.0.111:8000/api/overview` for JSON, or `http://10.0.0.111:8000/docs` for the API schema. The CLI and API SQL console expose `frames`, `matches_index`, `participants_index`, and `item_wpa_events` (also available as quoted names such as `"frames.parquet"`). SQL accepts a single read-only SELECT/WITH query, blocks external file access outside the allowed Parquet files, and returns at most 500 rows.

If port 8000 is not reachable over the LAN, run `ssh -o BatchMode=yes -L 8000:127.0.0.1:8000 server@10.0.0.111` on the client and open `http://127.0.0.1:8000/explore`. LAN access may also require the host's network administrator to allow the port.

On 2026-11-30, port 8000 was listening on `0.0.0.0` and direct LAN HTTP returned 200 after an earlier timeout. UFW was active, but its rules could not be inspected without root. If an administrator confirms it is blocking the port, they can run `sudo ufw allow 8000/tcp`.
The API is running under the enabled user service; user lingering is enabled so the service survives logouts.

The service has **no authentication** and allows all CORS origins: anyone who can reach it, including a web page opened by a LAN user, can query this dataset. Run it only on a trusted network; bind to `127.0.0.1` and use an SSH tunnel if LAN access is not intended. Read-only SQL and response limits do not prevent expensive queries.

The prediction endpoints accept engineered feature rows, not raw collector snapshots: POST `{"frame": {...}}` to `/api/predict` or `{"prev_frame": {...}, "curr_frame": {...}}` to `/api/wpa-delta`. See `models/live_win_prob/feature_columns.json` for required fields.

The match, item, and rune endpoints accept `champion`, `vs_champion`, `role`, and `patch`; `same_lane=true` requires an enemy champion and matches only uniquely assigned opposing roles. Roles accept TOP, JUNGLE, MIDDLE/MID, BOTTOM/BOT, and UTILITY/SUPPORT. Item filters also accept `order=1`, `2`, `3`, or `4+`, `keystone`, and `rune`; URL-encode `4+` as `4%2B`. Minimum games counts distinct matches. Rune win rates and 15-minute **team** gold differences use the selected player's side. The current model is unchanged and does not use champion or rune metadata for prediction.

The summary reports blue win rate without player filters, or matched-player win rate with champion, opponent, or keystone filters. Multiple qualifying players in a match each contribute to the latter.

Rune fields are unknown when absent in source headers, not inferred. `/api/overview` reports rune coverage and `runes_available` based on any observed rune metadata; the dashboard hides rune controls and roster columns when none exists. The CLI omits unknown runes from drafts and reports an empty breakdown without empty tables. Filters exclude players with unknown runes. Rune pages include shard IDs and display known shard names; unknown IDs remain explicit. Current stat-shard names supplement Data Dragon's rune catalog, which does not include shards.

The indexed snapshots contain no rune selections; collector sanitization strips perks before snapshot creation. The Match-V5 backfiller below stores rune metadata separately; it does not yet update indexes, CLI, or API.

## Match-V5 perk backfill

`src/backfill_perks.py` queues the union of the processed match index and snapshot filenames on first start, deduplicated and ordered by descending numeric game ID. The queue is a fixed snapshot: new matches are not added on restart. SQLite WAL progress and raw participant rows are in `data/interim/perks_progress.db`; `data/interim/match_perks.parquet` is an atomic, rebuildable export refreshed every 1,000 completed matches, at graceful shutdown, at completion, and on startup. It contains `match_id`, `participant_id`, `champion_id`, `team_id`, `role`, `primary_style`, `sub_style`, `keystone_id`, six `perk_ids` (primary then secondary), and three `stat_perks` (offense, flex, defense); PUUIDs are omitted. HTTP 404s are recorded without participant rows. Malformed responses are retried up to three failed attempts per match, persisted across restarts; thereafter the queue records `invalid_payload` and the last `error_reason` and advances without participant rows.

The private `.env` must contain `RIOT_API_KEY`; update it in place when the key expires. The service reloads it before each request. Request reservations and 429 delays persist across restarts; transient network and server failures are retried with exponential backoff. The first run waits two minutes to let the previous collector's rate-limit window drain. Do not run another Riot client with the same key concurrently. A process crash between Riot responding and the SQLite commit can cause a repeat request; completed database entries are never intentionally fetched again.

```bash
systemctl --user status draftsync-perk-backfill.service
journalctl --user -u draftsync-perk-backfill -f
.venv/bin/python -c "import sqlite3; c=sqlite3.connect('data/interim/perks_progress.db'); print(c.execute('select status, count(*) from queue group by status').fetchall())"
systemctl --user stop draftsync-perk-backfill.service
systemctl --user start draftsync-perk-backfill.service
```

The pilot collector service was disabled to prevent rate-limit competition. The backfill service stays active after completion and retries failed notification channels. `NOTIFY_WEBHOOK_URL` in `.env` enables an ntfy-style text POST or Discord webhook; subscribe to the configured ntfy topic on Windows to receive it. Optional `NOTIFY_SSH_HOST` and `NOTIFY_SSH_USER` enable a Windows MessageBox via an interactive Windows scheduled task over noninteractive SSH. This requires Windows OpenSSH, key authentication, an active desktop session and permission to create/run user scheduled tasks. Configured SSH and webhook channels are both attempted and tracked independently; successful channels are not retried. SSH task scheduling is not proof that the popup was seen. Keep `.env` private.

Item completion events come from legendary purchase events, including purchases sold or transformed within the same frame. Purchases undone in the same frame are excluded; an undo in a later frame does not erase the earlier event. If player events are absent, positive inventory changes are used as a fallback and simultaneous fallback additions have unknown order. Slot order counts observed completions for that player, including later repurchases. Event minutes use purchase timestamps when available; `timestamp_ms` identifies the containing snapshot. `wpa_delta` in the item table is signed for the purchasing team; `blue_wpa_delta` is the original blue-side frame change, and `purchaser_win` is that team's outcome. All items completed within one frame receive the same frame WPA, which is an association, not a causal attribution. Match duration is the last retained snapshot time rather than the precise match end; 15-minute gold is the first frame in `[15, 16)` minutes, and `max_wpa_swing` is the maximum absolute frame-to-frame WPA.
