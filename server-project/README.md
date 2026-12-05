# DraftSync Server: Project Guide

This package powers the public analytics site at [dndtracker.giize.com/draftsync](https://dndtracker.giize.com/draftsync/). It is the Python data and API service behind DraftSync's match explorer, charts, draft and item suggestions, rune analytics, and optional local champion pools. The website uses static HTML, CSS, and JavaScript served by FastAPI; there is no frontend build step.

## Stack in one view

```text
Riot Match-V5 + sanitized collector snapshots + Data Dragon metadata
                         ↓
       ingest.py → interim Parquet → feature plugins → frame Parquet
                         ↓
       train_model.py → historical win-probability model
       build_indexes.py → match, participant, item-event indexes
                         ↓
 FastAPI (api.py) → DuckDB queries / model inference → explorer.html + chart.html
                         ↑
 public.py allowlisted gateway → HTTPS reverse proxy → public website
```

The offline ETL and optional live-client pipeline are independent: live polling does not write to or retrain the historical dataset. Riot credentials, raw responses, private caches, databases, and generated training data belong in local runtime storage, never in Git.

## Main components

| Area | Files | Responsibility |
| --- | --- | --- |
| Web app | `src/explorer.html`, `src/chart.html`, `src/champion-icons.js` | Static explorer, match chart, draft picker, rune views, and client-side API calls. |
| API | `src/api.py` | FastAPI routes, validation, and response models. It serves the explorer and chart directly for local use. |
| Public boundary | `src/public.py`, `draftsync-public.service`, `draftsync-public.nginx.conf` | Serves the site under `/draftsync`, rewrites asset/API paths, forwards a strict route allowlist, and applies request/concurrency limits. The gateway service binds to loopback. |
| Data queries | `src/explorer_data.py`, `src/explore.py` | Shared bounded DuckDB queries for the HTTP API and CLI. SQL access is read-only and limited to approved local Parquet files. |
| Match charts | `src/match_chart.py`, `src/on_demand_match.py`, `src/on_demand_snapshots.mjs` | Loads indexed/cached matches, optionally fetches Match-V5 data, constructs frame series, and caches private raw responses. |
| Historical model | `src/features/`, `src/build_features.py`, `src/train_model.py`, `src/predict.py`, `models/live_win_prob/` | Builds causal frame features, trains and calibrates the historical LightGBM model, and scores matches. |
| Indexes | `src/build_indexes.py`, `src/participant_index.py` | Builds match, participant, and item-event indexes consumed by analytics and charts. |
| Draft suggestions | `src/train_draft_model.py`, `src/draft_suggestions.py`, `models/draft_suggestions/v1/` | Trains the v1 candidate model and combines it with patch-specific role baselines, matchup evidence, and sample filters. |
| Player WPA | `src/player_wpa.py`, `src/player_review.py` | Allocates frame-level model movement across players using event/economy heuristics and supports negative-swing review. |
| Rune analytics | `src/backfill_perks.py`, `src/build_rune_index.py`, `src/build_rune_wpa.py`, `src/rune_analytics.py`, `src/rune_matrix.py` | Backfills Match-V5 perks, builds rune cohorts and observational WPA summaries, and serves rune comparisons. |
| Local accounts | `src/personal_pool.py` | Stores local accounts, hashed passwords, sessions, and per-role champion pools in SQLite. |
| Live model | `src/live/`, `src/live_client.py`, `src/live_poller.py`, `models/live_realtime/` | Projects local Live Client Data, engineers a separate 57-feature frame, estimates probability, and tracks data visibility and base-pressure indicators. |

## Data layout and contracts

Paths are relative to this package unless configured in `config/paths.yaml`.

- Raw collector snapshots are input-only. Never edit, delete, or write generated files into the raw snapshot directory.
- `data/interim/` holds ingested and backfill state. `data/processed/` holds frame partitions and derived indexes. The main indexes are `frames.parquet`, `matches_index.parquet`, `participants_index.parquet`, and `item_wpa_events.parquet`.
- `data/on_demand_cache/` contains private Riot match/timeline responses and engineered chart data. Treat it as sensitive; raw records can contain player identifiers.
- Rune analytics and rune WPA use separate DuckDB indexes under `data/processed/`. The local account database and live-session log are runtime data, not source artifacts.
- `config/features.yaml` selects historical feature plugins. `config/paths.yaml` defines data locations. Champion/rune context and live guardrail thresholds live under `config/`.
- Model files, their feature-column lists, calibration method, item catalog, and evaluation report are a versioned unit. Deploy or replace them together; never silently pair a model with a different feature order or item catalog.

The historical model predicts Blue-side win probability from 75 features. The real-time model is separate: 57 features, Blue-minus-Red values, and an item catalog currently based on Data Dragon 16.23.1. Live evaluation on complete historical frames does not prove calibration on fog-limited live observations. Do not treat `feature_drivers` as calibrated contributions; they are raw log-odds contributions.

## Behavior and interpretation

- Match ingestion is ranked solo/duo focused. Match IDs, Riot IDs, and on-demand requests submitted through the public chart reach the service; Riot-ID lookup uses the configured Riot key and shared request pacing.
- Match and analytics routes are public. The public gateway allowlist intentionally excludes SQL, raw prediction, live-client, and API documentation routes.
- The underlying FastAPI app has unauthenticated SQL, prediction, and live endpoints and permissive CORS. Keep it unreachable from the public internet; publish only through the restricted gateway.
- Player WPA, item WPA, rune WPA, and matchup deltas are observational. Attribution heuristics are explanations of model movement, not proof of causal impact.
- Draft suggestion v1's held-out ROC-AUC is 0.513 and log loss is 0.6931, close to chance. Its probability is not a dependable prediction; the displayed ranking also uses heuristic match-history signals and sample floors. Keep the metrics and caveat visible.
- Accounts use salted scrypt password hashes and opaque, HttpOnly, SameSite=Lax cookies. HTTPS is required for secure cookie transport. Do not reuse passwords.
- `src/live/poller.py` reads the local League client and sends projected match data to the API. Its HTTPS certificate check is disabled only for Riot's fixed loopback client endpoint. Poller-to-server traffic must use a trusted or encrypted network. Live sessions are in memory; accepted feature frames are appended to a local JSONL log without names or raw payloads.

## Local development

From this directory, install Python dependencies and bind the development API to loopback:

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn src.api:app --host 127.0.0.1 --port 8000
```

On Windows, use `.venv\Scripts\python.exe` instead of `.venv/bin/python`. Data-backed routes need compatible local data indexes and model artifacts. Set `RIOT_API_KEY` in the process environment only for features that call Riot; a local `.env` is ignored by Git. Never put keys, raw snapshots, caches, account data, or logs in source control.

Useful build order for a fresh local dataset:

1. Inspect the collector schema with `src/schema_inspect.py`; sync static metadata with `src/sync_ddragon.py` and `src/sync_champions_runes.py` as needed.
2. Ingest a small sample first: `python src/ingest.py --limit 1000`; then build features with `python src/build_features.py`.
3. Build the historical model with `python src/train_model.py` and indexes with `python src/build_indexes.py`. Keep train/validation/test splits grouped by `match_id` and preserve causal feature timing.
4. Train draft or live candidates into a new versioned output directory. Inspect held-out metrics and calibration before replacing a serving artifact.
5. Rune indexes require the separate perk backfill. Build them with `python src/build_rune_index.py` and, for rune WPA, `python src/build_rune_wpa.py` after their input indexes exist.

The tests are in `tests/`. Run Python tests with `python -m unittest discover -s tests`; run browser-script tests with `node --test`. Tests and data builds may require optional local datasets or model artifacts.

## Agent guardrails

Keep changes reproducible and scoped. Use at most four workers for ETL, stream or query large Parquet data, and never modify raw snapshots. Do not commit runtime data or credentials. If changing a feature, update its schema/feature list, retrain into a new artifact directory, and keep evaluation tied to match-level splits. If changing a public endpoint, update both the API and the gateway allowlist plus its tests. Do not expose the underlying API service directly.
