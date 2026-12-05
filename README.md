# DraftSync

- **Desktop app:** Tauri reads League Client data in read-only mode and keeps the user’s database and pool locally.
- **Collector:** A separate Node service fetches Riot Match-V5 data into private, sanitized snapshots.
- **Backup agent:** Archives and verifies collector data independently of the desktop app.
- **Web API:** Python ETL builds Parquet indexes and model artifacts; FastAPI serves analytics through a restricted public gateway.
- **Links:** [Server project guide](server-project/README.md) · [Live site](https://dndtracker.giize.com/draftsync).

DraftSync is a local-first desktop companion for League of Legends Champion Select. It includes a role-based champion pool, a draft planner, patch-aware matchup and synergy analytics, and read-only League Client integration.

## Architecture

```mermaid
flowchart LR
  subgraph Client[Player PC]
    Riot[Riot APIs + Data Dragon] --> App[Tauri desktop app]
    League[League Client, read-only] --> App
    App --> Local[Local database + cached assets]
    League --> Poller[Optional live-client poller]
  end

  subgraph Analytics[DraftSync analytics service]
    Riot --> Collector[Private Node collector]
    Collector --> Snapshots[Private sanitized snapshots]
    Snapshots --> ETL[Python ETL + feature builders]
    ETL --> Store[Parquet indexes + model artifacts]
    Store --> API[FastAPI + DuckDB + inference]
    Poller -->|private trusted connection| API
    API --> Gateway[Restricted public gateway]
    Gateway --> Site[Public explorer and charts<br/>dndtracker.giize.com/draftsync]
  end
```

The desktop app keeps its database and cached assets on the player's PC. The analytics service processes private snapshots into Parquet indexes and model artifacts. The public website exposes allowlisted explorer and chart routes; SQL, raw prediction, and live-client endpoints stay private.

## Requirements

- Node.js 20.19+ and npm
- Rust stable and the platform prerequisites required by Tauri 2
- A Riot personal development key in the `RIOT_API_KEY` environment variable or an untracked `.env` file

Copy `.env.example` to `.env` and add your personal key. In the desktop app the key is read by the Rust process and is never sent to the webview. The separate Node collector also reads the key from its environment. `.env` is ignored by git. Riot development keys expire; create a replacement if the API reports `401` or `403`.

The separate LAN explorer supports local username/password accounts and per-role champion pools without OAuth configuration; see [server setup](server-project/README.md#local-accounts-and-champion-pools). Plain LAN HTTP exposes passwords and session cookies to network observers, so use a unique password and a trusted network; HTTPS or an SSH tunnel is safer.

## Development

```powershell
npm.cmd install
npm.cmd run tauri dev
```

Run the frontend checks with `npm.cmd test` and `npm.cmd run build`. The application database and cached Data Dragon assets are stored in the operating system's DraftSync app-data directory.

`cargo build` creates a development executable that expects the Vite development server at `http://127.0.0.1:1420`. Use `npm.cmd run tauri dev` to start both together.

To build a standalone executable with the frontend embedded, run `npm.cmd run tauri -- build --no-bundle`. The executable is written to `src-tauri\target\release\draftsync.exe`. Launch it with the project root as the working directory if you want it to load the project's `.env` file, or set `RIOT_API_KEY` in the environment.

## Features

- Champion names, portraits, and patch metadata come only from the official Data Dragon service.
- Match ingestion uses the official Riot Match-V5 API, is restricted to ranked solo/duo queue `420`, records patch versions, and avoids refetching match IDs already stored locally.
- The desktop importer's Riot API requests share 20-per-second and 100-per-120-seconds token buckets and retry `429` responses with exponential backoff. The separate collector has its own, lower budget; the two are not coordinated.
- Analytics use patch-isolated, prior-smoothed win rates. Recommendations combine matchup and synergy deltas, editable personal pool weights, and team-composition balance.
- Suggested bans rank champions with unfavorable cached lane matchups against your current-role pool; visible picks and bans are excluded. Results require imported matches and are not global tier lists. Pick-score breakdowns and team class coverage use locally cached data and broad Data Dragon classes; they are not win probabilities or exact damage/CC profiles.
- League Client integration reads the local lockfile and polls Champion Select every two seconds. It distinguishes visible hovers, locked picks, and picks whose lock status is unavailable; opposing hovers are shown only when the client exposes them. It never issues client actions.
- The last draft is kept locally through game launch and the match, including temporary client disconnections or app restarts, and is cleared when the game ends or the client returns to a lobby or matchmaking.
- Your role is detected from the local player's assigned position in Champion Select and follows assignment changes. If the client does not provide an assignment, select the role manually.
- No third-party matchup sources, advertising, or telemetry are used.

## Riot ID and region

To collect your own match history, enter your PUUID and select the Match-V5 routing region used by your account. The application stores match data locally; it does not upload it.

## Build-analysis foundation

Build recommendations are not available yet. The offline evidence filter in `src/buildEvidence.ts` implements the requested minimum of 300 item observations across two patches, including 100 on the current patch, and a 1% pick rate for comparable champion, role, and item-decision cohorts. Previous-patch observations receive half weight unless the caller has verified that both the champion and item were unchanged. Its smoothed-rate output is observational only: it is not a model-adjusted estimate or evidence of causation.

The current and previous distinct major.minor patches are identified from Data Dragon's version list. Multiple Data Dragon versions of the same balance patch are treated as one patch; the previous patch is cached for offline use. The version list alone does not say whether an item or champion changed.

The experimental collector below saves per-frame snapshots and selected timeline events without player identifiers. The records include the eventual outcome as a label. Training must use only information available before each purchase, not the end-of-frame state or outcome, and split evaluation data by match to avoid leakage.

Official patch-change verification and the build recommendation UI are not implemented. Data Dragon versions alone cannot establish whether a champion or item changed. The experimental offline WPA baseline described below is not ready for recommendations.

## Experimental collection pilot

The collector is a separate Node program; it does not feed the desktop app or train a model. Offline fixtures and a live Linux Mint pilot exercise collection, resumption, and backups. An abrupt process termination was tested; an actual power outage and sustained multi-region coverage have not been verified.

On the Linux Mint pilot machine, install Node.js 24 and npm and verify them with `node --version` and `npm --version`. Copy the project without `.env`, `node_modules`, build products, or private data. From the copied project directory:

```sh
npm ci --omit=dev
cp .env.example .env
chmod 600 .env
```

Edit `.env` locally and add `RIOT_API_KEY`. Do not put the key in commands, source files, logs, or shared backups. Node loads it only for the process. Protect the output directory using the machine's file permissions. Then start a small pilot:

```sh
COLLECTOR_MAX_MATCHES=10 COLLECTOR_MAX_SECONDS=600 node --env-file=.env collector/collect.mjs
```

For manual runs, defaults are 100 saved matches and 3,600 seconds; allowed ranges are 1-10,000 matches and 1-172,800 seconds. These are run bounds, not guaranteed deadlines for an in-flight network request or disk operation. Run again with the same data directory to resume. Set `DRAFTSYNC_COLLECTOR_DIR` to an absolute, persistent private directory if the default `collector-data` in the working directory is unsuitable.

The collector uses one persistent, global budget of at most 15 Riot requests per second and 45 per 120 seconds, including ladder discovery, match lists, details, timelines, and retries. `429` responses use backoff and Riot's retry delay. This is intentionally below half the personal-key long-window budget, **not** a separate allowance per region. Do not run the desktop importer, another collector, or any other Riot API client using the same key concurrently: their budgets are not coordinated. The key expires and must be replaced on `401`/`403`; other API errors stop the run and require investigation before retrying.

Discovery scans Emerald and Diamond divisions plus Master, Grandmaster, and Challenger on NA1, EUW1, and KR. It takes the latest 20 ranked solo/duo match IDs per seed and keeps only the current and previous distinct Data Dragon patches. `seedTier` is the seed player's rank at discovery, not proof of every participant's rank at match time. In continuous mode, seed lists become eligible for refresh after six hours and completed ladder scans after 24 hours. Region and seed-tier selection rotate, but the backlog and request budget can delay these intervals substantially. A seed's latest 20 games may omit games played between scans. The resulting sample is not random or necessarily representative.

The SQLite index contains seed PUUIDs, match IDs, request reservations, and progress; treat the entire data directory as private. Completed matches are individual gzip-compressed NDJSON files under `snapshots`, with one schema-versioned record per timeline frame containing match and patch metadata, participant champion/team/outcome/role, frame statistics and selected events. Raw Riot match and timeline responses and PUUIDs are not written to those output records. The match summary and timeline are fetched separately, paired by participant ID and a PUUID digest, and validated before snapshotting. Newly verified snapshots carry `pairingVerified: true`; older snapshots do not establish PUUID-verified pairing. The temporary sanitized summary checkpoint includes these digests and is cleared after completion; they are also removed from quarantined summaries. Existing interrupted checkpoints made before digest support cannot be independently paired and require investigation rather than an automatic refetch.

Newly collected matches also include each participant's seven final item IDs from the summary as post-game validation labels. Completed-match summaries are not retained separately. Older snapshots do not contain these labels and their discarded summaries cannot be recovered from this cache; they are not refetched. Final items and match outcome must never be used as pre-purchase prediction features. To compare a simple event-based inventory reconstruction against available final labels, run `./node-runtime/bin/node collector/inventory-audit.mjs` from the pilot directory. The audit reports exact final-inventory matches and counts of missing, extra, and invalidly removed item IDs; a final match alone does not validate intermediate inventories or item classification. Mismatch counts are diagnostic, not proof of the causes. Both replays treat a same-timestamp destruction followed by purchase of an elixir as immediate consumption; this rule needs further validation and does not alter saved events.

For the narrower requested scope, run `./node-runtime/bin/node collector/item-audit.mjs`. It counts recorded tier-one and tier-two boot purchases, including recorded purchases of automatically upgraded boots, candidate epic purchases before the first candidate legendary purchase, and candidate legendary purchases, ignoring later epics. It reports per-item candidates, purchase timestamp ordering, and previous-frame availability. It also checks whether items still held in final inventories have corresponding non-undone purchase events, including simple transformed-item links from Data Dragon. The epic and legendary categories are recipe/price proxies, not validated official tier labels. A final-inventory check cannot validate purchases of items subsequently sold, exact timing, the first-item boundary, or the absence of false positives. Unknown undo IDs remain unresolved. This audit is diagnostic only and does not enable WPA or recommendations.

Generate the two-patch static item catalog with `./node-runtime/bin/node collector/generate-legendary-allowlist.mjs`. It downloads static client item metadata from CommunityDragon's `items.cdtb.bin.json` and Riot's Data Dragon item metadata, records both source URLs and SHA-256 hashes, and writes `collector/legendary-allowlist.json`. No match, matchup, or synergy data comes from CommunityDragon. The observed client field is `epicness: 5` for known Legendary items and `4` for known components, not `mItemTier: 4`; anchor checks make generation fail if this changes. Items must have Data Dragon's Summoner's Rift map flag; boots and consumables are excluded, Mejai's is included, and metadata-linked transformations are canonicalized. All five named support quest upgrades are currently tier 5 and included; any non-tier-5 upgrades are listed separately. The client tier's semantics, map availability flags, and transformation coverage are not independently validated.

Run `./node-runtime/bin/node collector/builds-report.mjs > pilot-builds.json` to replay the private snapshots using the bundled static catalog without network access. The report retains sold purchases, applies both sides of identifiable undos, tracks all purchased item IDs in the bag, and reports `1st Item`, `2nd Item`, `3rd Item`, and `4+ Items` counts. A participant contributes at most once per item in `4+`. Active Legendary final-inventory reconciliation and sold-timeline consistency are reported separately; bucket counts require both checks. Bag-capacity checks account for known stack sizes and trinket slots, but missing automatic grants and consumptions can make the simulated bag inaccurate. Unmatched removal IDs and simulated capacity violations are reported, not silently discarded. Missing final labels are reported and excluded from bucket counts. Failure categories can overlap. Passing the checks does **not** prove sold-item or purchase order, resolve zero-ID undos, or validate classification.

Support quest upgrades can appear without a corresponding purchase event. After a recorded destruction of Bounty of Worlds (`3867`), a later sale can identify the upgrade, or a uniquely attributable final upgrade can account for it during post-game reconciliation. Inferred evolutions are kept separate from purchase buckets and are never prediction features. Some timelines do contain a same-timestamp `ITEM_PURCHASED` for an upgrade; those are treated as recorded purchases without duplicating the evolution. Ambiguous cases remain explicitly unresolved. The final item does not reliably establish the upgrade's purchase order.

If Riot reports ten players split into two teams of five with no winning player on either team, the collector quarantines the match rather than assigning an unreliable outcome or retrying it indefinitely. Its sanitized details and reason remain in SQLite and appear in the report. Other validation failures still stop the run for investigation; do not assume every failed match is safe to exclude.

Stopping with Ctrl+C or SIGTERM lets the collector finish its current operation and release its lock. On Linux, a lock with a verified dead owner or a previous boot ID is recovered automatically. If a legacy, incomplete, or recovery lock remains, stop the service and verify that **no** collector is running against the data directory before removing only `collector.lock` or `collector.lock.recovery`; never remove an active lock. SQLite progress and request reservations survive restarts; details are checkpointed before timeline retrieval. A request interrupted before its checkpoint can be repeated after a crash, and file/directory durability depends on the operating system and storage. A missing completed file stops the collector rather than silently refetching it.

### Installed pilot service and Windows monitoring

The pilot machine's `draftsync-collector.service` is a systemd user service with lingering enabled. It starts at boot, runs in continuous mode, and restarts after exits. Check or control it on the Mint machine:

```sh
systemctl --user status draftsync-collector.service
journalctl --user -u draftsync-collector.service -n 50 --no-pager
systemctl --user stop draftsync-collector.service
systemctl --user start draftsync-collector.service
cd ~/draftsync-pilot
./node-runtime/bin/node collector/report.mjs
```

Because this is a **user** service, use `journalctl --user -u draftsync-collector.service`; plain `journalctl -u ...` checks the system journal and can appear empty. The collector routes Match-V5 requests using the platform prefix in each returned match ID, since a PUUID's regional history can include another platform in the same routing region.

The report groups completed matches by source platform and seed tier and inspects up to the first 100 match IDs for patch, short games, roles, frames, and purchase events. This is a convenience sample, not a statistical validation or a measurement of all participants' ranks. The current minute-level frames are only coarse pre-purchase proxies; some purchases have no preceding frame. Inventory reconstruction, missing features, confounding, leakage prevention, and model calibration still require validation before build recommendations.

For a full exploratory cohort report, run `./node-runtime/bin/node collector/analysis.mjs > pilot-analysis.json` from the pilot directory. It uses the static client-tier catalog, fetches patch and champion metadata from Data Dragon, snapshots the list of completed matches, and aggregates saved files while collection continues. Regenerate the catalog when a new patch appears; analysis fails if the current or previous patch is missing. The output includes champion/role cohorts, patch and region counts, threshold eligibility, descriptive current-patch Wilson intervals, and smoothed rates using a 50% prior of strength 12 and half-weight previous-patch observations. The first-item definition and replay are not independently validated. Decision counts include only players reaching such a purchase; wins and intervals are observational and may reflect game state, survival, selection, and correlated matches. Threshold eligibility does not establish a causal or statistically significant advantage, and patch changes remain unverified. Keep the report private alongside the collector data.

An experimental, non-LLM WPA pipeline is available with `./node-runtime/bin/node collector/wpa.mjs > pilot-wpa.json`. Inspired by [Coachless's published definition](https://coachless.gg/wpa), it compares outcomes with predicted win probabilities before purchases. It trains logistic regression on one deterministically selected frame per eligible match regardless of final-item labels, fits calibration on separate matches, and evaluates on a third match-level holdout. Features include team gold, levels, XP, CS and cumulative tower, inhibitor, dragon, Baron and voidgrub kill differentials through that frame. Older snapshots can lack a killer team for neutral-monster events: those kills are not assigned to either side, and a separate unattributed-kill feature and coverage counts make this limitation explicit. New snapshots retain Riot's `killerTeamId`. Purchase predictions use the prior frame only.

The report includes model parameters, holdout Brier score, log loss, calibration bins and a one-purchase-per-match calibration check. Item cohorts include only individual participants passing active-inventory reconciliation and sold-timeline checks, without requiring the other nine participants to pass. Older labeled snapshots lack recorded PUUID-pairing verification; the report separates their counts from verified pairing. Pick rates and observation counts use those participants across all splits and remain visible even while WPA is gated. `heldOutDecisions` and held-out observation counts are separate: only held-out purchases with a previous frame contribute to WPA or its thresholds. The item sample and purchase-state check use post-game selection and can be biased; neither is an online decision rule.

The model omits player skill, champion matchups and exact purchase-time state; purchase order uses the client-tier catalog and replay above, which are not independently validated. Positions one, two, and three are separate; fourth and later candidate legendary purchases are grouped as `4+`, without counting boots. In the `4+` group, each player counts once in the denominator and at most once per item, using their first eligible purchase of that item in the group. A player may contribute to several items, so item pick rates in this group need not sum to 100%; purchases within a game are correlated. WPA remains `null` until item classification and purchase order are independently validated, both model quality checks pass, and the 300 total / 100 current-patch / 1% thresholds are met on held-out observations. Each item reports `wpaStatus` explaining its gate. Even then, model calibration on held-out games does not establish calibration for each item cohort, and WPA is observational rather than proof of causation. The experimental report does not feed the app or make recommendations. Previous-patch counts receive half weight for the estimate because gameplay changes are not verified; weights do not reduce the raw counts used for thresholds.

On the Windows computer, `DraftSyncPilotAuthAlert` checks the machine at logon and approximately every five minutes. It displays a key dialog **only** after a Riot `401` or `403`, not based on key age; the dialog reappears after dismissal until a Riot request succeeds. A separate service dialog warns once if the service remains inactive or the server unreachable for at least 10 minutes; it does not ask for a new key. The dialogs require Windows to be on and signed in with an accessible desktop. `status.json` and `monitor.log` in `%USERPROFILE%\.draftsync-pilot` record connection and service status.

To replace a rejected key, on Mint run the following and enter the key at the hidden prompt. The service reloads the file on its next restart; a successful Riot request clears the alert.

```sh
cd ~/draftsync-pilot
umask 077
read -rsp 'Riot API key: ' RIOT_KEY; echo
printf 'RIOT_API_KEY=%s\n' "$RIOT_KEY" > .env
unset RIOT_KEY
systemctl --user restart draftsync-collector.service
```

`DraftSyncPilotBackup` runs at Windows logon and daily at 03:00 when Windows is available. It makes a SQLite online backup and archives every snapshot marked complete in that index, then downloads and SHA-256-checks it before replacing the previous Windows backup. The private archive and `backup.log` are in `%USERPROFILE%\.draftsync-pilot`; the Linux machine also retains a copy under `~/draftsync-pilot`. This is a single latest backup, not versioned storage; it runs only when Windows can connect, and storage usage grows with collected data. Check the log regularly and maintain additional independent backups if needed. The backup excludes the API key but includes seed PUUIDs and must remain private.

To restore, stop the collector, move the existing data directory aside, extract the archive to a new `collector-data` directory, verify the SQLite index and snapshots, and restart the service. Do not mix an index with snapshots from a different backup. Backup recovery was tested with an extracted index and its referenced snapshot.

Run offline checks with `npm run test:collector` and `npm test` after installing development dependencies.

## Draft website

`website/index.html` and `website/style.css` provide a static pilot site with no build step or runtime dependencies. Its interactive concept uses fictional numbers and clearly marks in-game functionality and WPA as planned or unavailable. The privacy notice and terms are drafts that require review, especially if deployment, logging, data handling, or product features change. There is no public download or item analytics in the app yet.

The Mint website serves DraftSync separately at `https://dndtracker.giize.com/draftsync/` while continuing to proxy the existing root application. The Riot-provided domain-verification text is installed at both `/riot.txt` and `/draftsync/riot.txt`; update both if Riot supplies a new value. Verification still requires Riot to check and accept it. Acceptance of a hosted subdomain is not guaranteed. The restricted public explorer and match API replace the old static site; the collector, API key, SQL console and live-client endpoints remain private. See `server-project/README.md`.
