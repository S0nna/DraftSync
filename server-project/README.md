# DraftSync Server

This project powers the public DraftSync analytics website at [dndtracker.giize.com/draftsync](https://dndtracker.giize.com/draftsync/).

It provides match browsing and charts, player WPA reviews, champion and item suggestions, rune analytics, and optional local accounts for saved champion pools. Match charts can use an indexed match or a Riot ID lookup; Riot IDs and requested match identifiers are sent to the DraftSync service when those features are used.

## Data and model notes

- Match and analytics responses on the public website are available to all visitors.
- Player WPA and rune WPA are observational associations. They do not establish that a player action or item caused a win-probability change.
- Draft suggestions combine match history with heuristic matchup and sample-size signals. The v1 draft model's held-out ROC-AUC is 0.513 and log loss is 0.6931; its output should not be treated as a reliable win prediction.
- The live win-probability model was evaluated on historical, full-visibility snapshots. That evaluation does not establish calibration on partial live-client data.
- Personal champion pools require an account. Passwords are salted and hashed; session cookies are scoped to the website. Use a unique password.

## Public and private services

The website is served through a restricted public gateway. The gateway exposes only the routes needed by the website. The underlying API also includes SQL, raw prediction, live-client, and administrative documentation endpoints; those endpoints are unauthenticated and must remain unreachable from the public internet. Keep the underlying API bound to a private interface or protected by network controls, and route public traffic only through the restricted gateway.

The public website and its match analytics are intentionally internet-accessible. Do not place API keys, raw collector snapshots, Riot responses, private match caches, account databases, or deployment credentials in this repository. Configure `RIOT_API_KEY` through the local environment when a feature requires Riot API access.

## Local development

Use a supported Python environment and install the dependencies listed in `requirements.txt`:

```bash
cd server-project
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn src.api:app --host 127.0.0.1 --port 8000
```

On Windows, use `.venv\Scripts\python.exe` in place of `.venv/bin/python`. Data-backed endpoints also require the corresponding local indexes and model artifacts. Keep those datasets and caches private. Do not expose the development API directly to the internet.

The tests are under `tests/`. Run them from this directory with:

```bash
.venv/bin/python -m unittest discover -s tests
```

## Deployment documentation

This repository is public, so this README intentionally omits private host addresses, account names, filesystem locations, and deployment history. Keep operational instructions and credentials in private documentation outside the repository.