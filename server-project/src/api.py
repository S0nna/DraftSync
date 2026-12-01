"""FastAPI explorer and prediction endpoints."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import explorer_data as data


app = FastAPI(title="Draftsync Data Explorer")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)


class SQLRequest(BaseModel):
    query: str = Field(min_length=1, max_length=50_000)


class PredictionRequest(BaseModel):
    frame: dict[str, Any]


class WPARequest(BaseModel):
    prev_frame: dict[str, Any]
    curr_frame: dict[str, Any]


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/explore")


@app.get("/explore", response_class=HTMLResponse)
def explorer() -> str:
    return (Path(__file__).parent / "explorer.html").read_text(encoding="utf-8")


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
) -> dict[str, Any]:
    try:
        return data.items(role, patch, min_games, sort, limit, champion=champion,
                          vs_champion=vs_champion, same_lane=same_lane, order=order,
                          keystone=keystone, rune=rune)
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


@app.post("/api/sql")
def sql(request: SQLRequest) -> dict[str, Any]:
    try:
        return data.query_sql(request.query)
    except data.ExplorerInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/predict")
def predict(request: PredictionRequest) -> dict[str, float]:
    try:
        return {"blue_win_prob": data.predict(request.frame)}
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/wpa-delta")
def wpa_delta(request: WPARequest) -> dict[str, float]:
    try:
        return {"wpa_delta": data.wpa_delta(request.prev_frame, request.curr_frame)}
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
