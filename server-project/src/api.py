"""FastAPI explorer and prediction endpoints."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import explorer_data as data
from . import draft_suggestions as draft_data
from . import match_chart
from . import player_wpa
from . import player_review
from . import personal_pool
from . import rune_analytics as rune_data
from . import rune_matrix
from .live.session import live_session
from .live.settings import settings as live_settings


app = FastAPI(title="Draftsync Data Explorer")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)


class SQLRequest(BaseModel):
    query: str = Field(min_length=1, max_length=50_000)


class PredictionRequest(BaseModel):
    frame: dict[str, Any]


class DraftSuggestionRequest(BaseModel):
    role: str = Field(min_length=1, max_length=20)
    patch: str | None = Field(default=None, min_length=1, max_length=20)
    allied_champions: list[str] = Field(default_factory=list, max_length=4)
    enemy_champions: list[str] = Field(default_factory=list, max_length=5)
    allied_roles: dict[str, str] | None = Field(default=None, max_length=4)
    enemy_roles: dict[str, str] | None = Field(default=None, max_length=5)
    banned_champions: list[str] = Field(default_factory=list, max_length=10)
    limit: int = Field(default=10, ge=1, le=50)


class ChampionPoolRequest(BaseModel):
    role: str = Field(min_length=1, max_length=20)
    champions: list[str] = Field(max_length=250)


class AccountRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str


class WPARequest(BaseModel):
    prev_frame: dict[str, Any]
    curr_frame: dict[str, Any]


class MatchChartRequest(BaseModel):
    game_id: str = Field(min_length=1, max_length=40)
    server: str = "NA1"


class LiveFrameRequest(BaseModel):
    session_id: str
    data: dict[str, Any]
    interval_seconds: float = Field(default=20, ge=1, le=300)
    source: Literal["live", "replay"] = "live"


class RuneReference(BaseModel):
    id: int
    name: str
    icon: str | None


class RuneStatistic(RuneReference):
    wins: int
    n: int
    win_rate: float
    pick_rate: float


class RunePair(BaseModel):
    runes: list[RuneReference]
    wins: int
    n: int
    win_rate: float
    pick_rate: float


class SecondaryRunePath(BaseModel):
    path: RuneStatistic
    runes: list[RuneStatistic]
    pairs: list[RunePair]


class RuneSetup(BaseModel):
    keystone: RuneReference
    primary_path: RuneReference
    wins: int
    n: int
    win_rate: float
    pick_rate: float
    wilson_lower: float
    primary_minor_slots: list[list[RuneStatistic]]
    secondary_paths: list[RuneStatistic]
    selected_secondary_path: RuneStatistic | None
    selected_secondary_runes: list[RuneStatistic]
    selected_secondary_pair: RunePair | None
    secondary_runes_by_path: list[SecondaryRunePath]
    shards: list[list[RuneStatistic]]


class RuneMatchup(BaseModel):
    name: str
    champion_id: int | None
    icon: str | None
    primary_wr: float
    secondary_wr: float
    primary_raw_wr: float
    secondary_raw_wr: float
    delta: float
    primary_n: int
    secondary_n: int
    low_sample: bool


class RuneMatchups(BaseModel):
    top_5_champs: list[RuneMatchup]
    archetypes: list[RuneMatchup]
    classes: list[RuneMatchup]


class SecondaryRuneSetup(RuneSetup):
    low_confidence: bool
    guidance: str
    matchups: RuneMatchups


class RuneAnalyticsResponse(BaseModel):
    champion: str
    role: str
    patch: str
    data_dragon_version: str
    n: int
    primary: RuneSetup | None
    secondary: list[SecondaryRuneSetup]


class RuneMatrixSelection(BaseModel):
    keystone: int | None = None
    primary: list[int | None] = Field(default_factory=lambda: [None, None, None], min_length=3, max_length=3)
    secondary_path: int | None = None
    secondary: list[int] = Field(default_factory=list, max_length=2)
    shards: list[int | None] = Field(default_factory=lambda: [None, None, None], min_length=3, max_length=3)


class RuneMatrixRequest(BaseModel):
    champion: str = Field(min_length=1, max_length=100)
    role: str = Field(min_length=1, max_length=20)
    patch: str = Field(min_length=1, max_length=20)
    selection: RuneMatrixSelection = Field(default_factory=RuneMatrixSelection)


class ObservationalMetric(BaseModel):
    n: int
    wpa_n: int
    pick_rate: float
    wpa: float | None
    low_sample: bool


class MatrixOption(RuneReference, ObservationalMetric):
    slot: int | None
    position: int | None = None


class MatrixMatchup(BaseModel):
    name: str
    champion_id: int | None
    icon: str | None
    primary_wpa: float
    alternative_wpa: float
    delta: float
    primary_n: int
    alternative_n: int
    low_sample: bool
    gold_diff: float | None
    cs_diff: float | None
    kills: float | None
    deaths: float | None
    gold_n: int
    cs_n: int
    kills_n: int
    deaths_n: int
    archetype: str | None
    explanation: str | None


class MatrixMatchups(BaseModel):
    top_5_champs: list[MatrixMatchup]
    archetypes: list[MatrixMatchup]
    classes: list[MatrixMatchup]


class MatrixKeystone(MatrixOption):
    tree_id: int
    mechanic: str | None
    matchups: MatrixMatchups | None


class MatrixGroup(BaseModel):
    key: str
    denominator: int
    options: list[MatrixOption]


class RuneMatrixResponse(BaseModel):
    champion: str
    role: str
    patch: str
    data_dragon_version: str
    n: int
    primary_id: int | None
    selection: dict[str, Any]
    selected: ObservationalMetric | None = None
    trees: list[RuneReference]
    keystones: list[MatrixKeystone]
    groups: list[MatrixGroup]


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/explore")


@app.get("/explore", response_class=HTMLResponse)
def explorer() -> str:
    return (Path(__file__).parent / "explorer.html").read_text(encoding="utf-8")


@app.get("/champion-icons.js")
def champion_icons() -> FileResponse:
    return FileResponse(Path(__file__).parent / "champion-icons.js", media_type="application/javascript")


@app.get("/chart", response_class=HTMLResponse)
def chart_page() -> str:
    return (Path(__file__).parent / "chart.html").read_text(encoding="utf-8")


def _chart_response(game_id: str, server: str) -> dict[str, Any]:
    try:
        return match_chart.match_chart(game_id, server)
    except match_chart.ChartError as exc:
        headers = {"Retry-After": str(int(getattr(exc, "retry_after", 1)) + 1)} if exc.status == 429 else None
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=headers) from exc


@app.get("/api/match-chart/recent")
def recent_player_match_chart(
    riot_id: str = Query(min_length=3, max_length=100),
    server: str = Query(default="NA1", min_length=2, max_length=5),
) -> dict[str, Any]:
    try:
        return match_chart.latest_player_chart(riot_id, server)
    except match_chart.ChartError as exc:
        headers = {"Retry-After": str(int(getattr(exc, "retry_after", 1)) + 1)} if exc.status == 429 else None
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=headers) from exc


@app.get("/api/match-chart/{match_id}")
def match_chart_get(match_id: str, server: str = "NA1") -> dict[str, Any]:
    return _chart_response(match_id, server)


@app.post("/api/match-chart")
def match_chart_post(request: MatchChartRequest) -> dict[str, Any]:
    return _chart_response(request.game_id, request.server)


def _player_attribution(match_id: str, server: str):
    try:
        frames, roster, metadata = match_chart.load_match(match_id, server, allow_fetch=False)
        items = (player_wpa.indexed_items(metadata["match_id"], match_chart.PROCESSED)
                 if metadata["source"] == "index" else [])
        scored = match_chart.predict.score_match_wpa(frames)
        attribution = player_wpa.build_player_wpa(
            scored, roster, match_id=metadata["match_id"],
            items=items, item_names=match_chart._item_names())
        return scored, attribution
    except match_chart.ChartError as exc:
        headers = {"Retry-After": str(int(getattr(exc, "retry_after", 1)) + 1)} if exc.status == 429 else None
        raise HTTPException(status_code=exc.status, detail=str(exc), headers=headers) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/match-chart/{match_id}/player-wpa")
def match_player_wpa(match_id: str, server: str = "NA1") -> dict[str, Any]:
    return _player_attribution(match_id, server)[1]


@app.get("/api/match-chart/{match_id}/players/{participant_id}/review")
def match_player_review(match_id: str, participant_id: int, server: str = "NA1",
                        threshold_pp: float = Query(default=1.0, ge=0, le=100)) -> dict[str, Any]:
    scored, attribution = _player_attribution(match_id, server)
    try:
        return player_review.build_review(scored, attribution, participant_id, threshold_pp)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/overview")
def overview(champion: str | None = None, vs_champion: str | None = None,
             keystone: str | None = None) -> dict[str, Any]:
    result = data.overview(champion, vs_champion, keystone)
    return {**result, "runes_available": result["rune_coverage"]["with_runes"] > 0}


@app.get("/api/matches")
def matches(
    region: str | None = None,
    patch: str | None = None,
    min_duration: float | None = Query(default=None, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    champion: str | None = None,
    vs_champion: str | None = None,
    same_lane: bool = False,
    role: str | None = None,
    keystone: str | None = None,
) -> dict[str, Any]:
    try:
        return data.matches(region, patch, min_duration, limit, offset, champion=champion,
                            vs_champion=vs_champion, same_lane=same_lane, role=role, keystone=keystone)
    except data.ExplorerInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/matches/{match_id}")
def match(match_id: str) -> dict[str, Any]:
    result = data.match_timeline(match_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Match not found")
    return result


@app.get("/api/items")
def items(
    role: str | None = None,
    patch: str | None = None,
    min_games: int = Query(default=20, ge=1),
    sort: str = "wpa_delta",
    limit: int = Query(default=200, ge=1, le=500),
    champion: str | None = None,
    vs_champion: str | None = None,
    same_lane: bool = False,
    order: str | None = None,
    keystone: str | None = None,
    rune: str | None = None,
    min_pick_rate: float = Query(default=0.0, ge=0, le=1),
) -> dict[str, Any]:
    try:
        return data.items(role, patch, min_games, sort, limit, champion=champion,
                          vs_champion=vs_champion, same_lane=same_lane, order=order,
                          keystone=keystone, rune=rune, min_pick_rate=min_pick_rate)
    except data.ExplorerInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/item-suggestions")
def item_suggestions(champion: str, role: str, patch: str, order: str, opponent: str | None = None,
                     minute: float | None = None, gold_diff: float | None = None,
                     min_games: int = Query(default=50, ge=1)) -> dict[str, Any]:
    try:
        return data.item_suggestions(champion, role, patch, opponent, order, minute, gold_diff, min_games)
    except data.ExplorerInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/runes")
def runes(champion: str | None = None, vs_champion: str | None = None,
          role: str | None = None, patch: str | None = None,
          min_games: int = Query(default=30, ge=1), same_lane: bool = False,
          keystone: str | None = None) -> dict[str, Any]:
    try:
        return data.rune_breakdown(champion, vs_champion, role, patch, min_games, same_lane, keystone)
    except data.ExplorerInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/rune-analytics", response_model=RuneAnalyticsResponse)
def rune_analytics(champion: str, role: str, patch: str) -> dict[str, Any]:
    try:
        return rune_data.rune_analytics(champion, role, patch)
    except rune_data.RuneInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/rune-matrix", response_model=RuneMatrixResponse)
def rune_explorer(request: RuneMatrixRequest) -> dict[str, Any]:
    try:
        return rune_matrix.rune_matrix(request.champion, request.role, request.patch, request.selection.model_dump())
    except rune_data.RuneInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/draft-suggestions/options")
def draft_suggestion_options() -> dict[str, Any]:
    try:
        return draft_data.draft_options()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/auth/register")
def auth_register(request: Request, payload: AccountRequest) -> JSONResponse:
    return personal_pool.register(request, payload.username, payload.password)


@app.post("/api/auth/login")
def auth_login(request: Request, payload: AccountRequest) -> JSONResponse:
    return personal_pool.login(request, payload.username, payload.password)


@app.get("/api/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    user = personal_pool.current_user(request)
    return {"available": True, "user": {"name": user["name"]} if user else None}


@app.post("/api/auth/logout")
def auth_logout(request: Request) -> JSONResponse:
    return personal_pool.logout(request)


@app.get("/api/champion-pool")
def champion_pool_get(request: Request, role: str) -> dict[str, Any]:
    user = personal_pool.authenticated(request)
    try:
        role = draft_data.canonical_role(role)
    except draft_data.DraftInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"role": role, "champions": personal_pool.get_pool(user["subject"], role)}


@app.put("/api/champion-pool")
def champion_pool_put(request: Request, payload: ChampionPoolRequest) -> dict[str, Any]:
    user = personal_pool.authenticated(request, mutation=True)
    try:
        role = draft_data.canonical_role(payload.role)
        champions = personal_pool.put_pool(user["subject"], role, payload.champions)
    except draft_data.DraftInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"role": role, "champions": champions}


@app.post("/api/draft-suggestions")
def draft_suggestions(request: DraftSuggestionRequest) -> dict[str, Any]:
    try:
        extra = {"banned_champions": request.banned_champions} if request.banned_champions else {}
        return draft_data.recommend(
            request.role, request.allied_champions, request.enemy_champions,
            patch=request.patch, limit=request.limit,
            allied_roles=request.allied_roles, enemy_roles=request.enemy_roles,
            **extra,
        )
    except draft_data.DraftInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/draft-suggestions/pool")
def pool_draft_suggestions(request: Request, payload: DraftSuggestionRequest) -> dict[str, Any]:
    user = personal_pool.authenticated(request)
    try:
        role = draft_data.canonical_role(payload.role)
        pool = personal_pool.get_pool(user["subject"], role)
        result = draft_data.recommend(
            role, payload.allied_champions, payload.enemy_champions,
            patch=payload.patch, limit=payload.limit, allied_roles=payload.allied_roles,
            enemy_roles=payload.enemy_roles, banned_champions=payload.banned_champions,
            personal_pool=pool,
        )
        return {"role": role, "patch": result["patch"], **result["personal_pool"]}
    except draft_data.DraftInputError as exc:
        raise HTTPException(400, str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(503, str(exc)) from exc


@app.post("/api/sql")
def sql(request: SQLRequest) -> dict[str, Any]:
    try:
        return data.query_sql(request.query)
    except data.ExplorerInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/predict")
def predict(request: PredictionRequest) -> dict[str, Any]:
    try:
        probability = data.predict(request.frame)
        return {"blue_win_prob": probability, "red_win_prob": 1.0 - probability,
                "feature_drivers": data.drivers(request.frame),
                "drivers_note": "Contributions are raw model log-odds, before calibration."}
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/wpa-delta")
def wpa_delta(request: WPARequest) -> dict[str, Any]:
    try:
        delta = data.wpa_delta(request.prev_frame, request.curr_frame)
        return {"wpa_delta": delta, "red_wpa_delta": -delta,
                "note": "Frame-level association, not a causal item effect."}
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/live")
def live() -> dict[str, Any]:
    return live_session.snapshot()


@app.get("/api/live/config")
def live_config() -> dict[str, Any]:
    config = live_settings()
    return {"poll_interval_seconds": config["poll_interval_seconds"]}


@app.post("/api/live/frame")
def live_frame(request: LiveFrameRequest) -> dict[str, Any]:
    try:
        return live_session.ingest(request.session_id, request.data, request.interval_seconds, request.source)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
