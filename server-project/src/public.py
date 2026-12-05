"""Restricted public facade for the DraftSync website."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import defaultdict, deque
from pathlib import Path
from threading import Lock

import requests
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

PREFIX = "/draftsync"
SOURCE = Path(__file__).parent
PRIVATE_API = "http://127.0.0.1:8000"
PUBLIC_ROUTES = {
    ("GET", "/api/overview"),
    ("GET", "/api/matches"),
    ("GET", r"/api/matches/[A-Za-z0-9_-]{1,40}"),
    ("GET", "/api/items"),
    ("GET", "/api/item-suggestions"),
    ("GET", "/api/runes"),
    ("GET", "/api/rune-analytics"),
    ("POST", "/api/rune-matrix"),
    ("GET", "/api/draft-suggestions/options"),
    ("POST", "/api/draft-suggestions"),
    ("POST", "/api/draft-suggestions/pool"),
    ("GET", "/api/auth/me"),
    ("POST", "/api/auth/register"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("GET", "/api/champion-pool"),
    ("PUT", "/api/champion-pool"),
    ("GET", "/api/match-chart/recent"),
    ("GET", r"/api/match-chart/[A-Za-z0-9_-]{1,40}"),
    ("POST", "/api/match-chart"),
    ("GET", r"/api/match-chart/[A-Za-z0-9_-]{1,40}/player-wpa"),
    ("GET", r"/api/match-chart/[A-Za-z0-9_-]{1,40}/players/(?:[1-9]|10)/review"),
}
LOG = logging.getLogger(__name__)


class RequestBudget:
    """Bound requests per address and globally in the single public worker."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.clients: dict[str, deque[float]] = defaultdict(deque)
        self.chart_clients: dict[str, deque[float]] = defaultdict(deque)
        self.global_requests: deque[float] = deque()
        self.global_charts: deque[float] = deque()
        self.last_cleanup = 0.0

    def allow(self, address: str, chart: bool, now: float) -> bool:
        with self.lock:
            if now - self.last_cleanup >= 60:
                for groups in (self.clients, self.chart_clients):
                    for key in list(groups):
                        while groups[key] and groups[key][0] <= now - 60:
                            groups[key].popleft()
                        if not groups[key]:
                            del groups[key]
                self.last_cleanup = now
            buckets = [(self.global_requests, 180)]
            if chart:
                buckets.append((self.global_charts, 30))
            for bucket, _ in buckets:
                while bucket and bucket[0] <= now - 60:
                    bucket.popleft()
            if any(len(bucket) >= limit for bucket, limit in buckets):
                return False
            buckets.append((self.clients[address], 60))
            if chart:
                buckets.append((self.chart_clients[address], 10))
            if any(len(bucket) >= limit for bucket, limit in buckets):
                return False
            for bucket, _ in buckets:
                bucket.append(now)
            return True


app = FastAPI(title="DraftSync public", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["dndtracker.giize.com", "localhost", "127.0.0.1"])
budget = RequestBudget()
slots = asyncio.Semaphore(3)


@app.middleware("http")
async def protect_public_service(request: Request, call_next):
    if request.client is None:
        return JSONResponse({"detail": "Client address unavailable."}, status_code=400)
    if request.url.path.startswith("/api/"):
        chart = request.url.path == "/api/match-chart" or bool(
            re.fullmatch(r"/api/match-chart/[^/]+", request.url.path)
        )
        if not budget.allow(request.client.host, chart, time.monotonic()):
            return JSONResponse({"detail": "Request limit reached; try again in a minute."},
                                status_code=429, headers={"Retry-After": "60"})
    if slots.locked():
        return JSONResponse({"detail": "DraftSync is busy; try again shortly."},
                            status_code=503, headers={"Retry-After": "5"})
    async with slots:
        response = await call_next(request)
    response.raw_headers = [
        (name, value.replace(b"Path=/;", b"Path=/draftsync;"))
        if name.lower() == b"set-cookie" else (name, value)
        for name, value in response.raw_headers
    ]
    return response


def public_html(filename: str) -> str:
    html = (SOURCE / filename).read_text(encoding="utf-8")
    html = html.replace('href="/explore', f'href="{PREFIX}/explore')
    html = html.replace('href="/chart', f'href="{PREFIX}/chart')
    html = html.replace('src="/champion-icons.js"', f'src="{PREFIX}/champion-icons.js"')
    html = html.replace('"/api/', f'"{PREFIX}/api/').replace('`/api/', f'`{PREFIX}/api/')
    html = html.replace('"/api/match-chart"', f'"{PREFIX}/api/match-chart"')
    html = re.sub(r'(<input name="riot_id" placeholder=")[^"]*(")',
                  r'\g<1>GameName#TAG\2', html)
    return html.replace('<button data-tab="sql">SQL console</button>',
                        '<button data-tab="sql" hidden>SQL console</button>')


@app.get("/", response_class=HTMLResponse)
@app.get("/explore", response_class=HTMLResponse)
def explorer() -> str:
    return public_html("explorer.html")


@app.get("/chart", response_class=HTMLResponse)
def chart() -> str:
    return public_html("chart.html")


@app.get("/champion-icons.js")
def champion_icons() -> FileResponse:
    return FileResponse(SOURCE / "champion-icons.js", media_type="application/javascript")


def request_private(method: str, url: str, **kwargs):
    with requests.Session() as session:
        session.trust_env = False
        return session.request(method, url, **kwargs)


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
async def public_api(request: Request, path: str) -> Response:
    target = "/api/" + path
    if not any(request.method == method and re.fullmatch(pattern, target)
               for method, pattern in PUBLIC_ROUTES):
        return JSONResponse({"detail": "Not found."}, status_code=404)
    if request.client is None:
        return JSONResponse({"detail": "Client address unavailable."}, status_code=400)
    body = await request.body()
    if len(body) > 120_000:
        return JSONResponse({"detail": "Request too large."}, status_code=413)
    headers = {
        name: request.headers[name]
        for name in ("accept", "content-type", "cookie", "origin", "user-agent")
        if name in request.headers
    }
    headers.update({
        "Host": request.headers["host"],
        "X-Forwarded-For": request.client.host,
        "X-Forwarded-Proto": request.url.scheme,
    })
    try:
        upstream = await run_in_threadpool(
            request_private, request.method, PRIVATE_API + target,
            params=list(request.query_params.multi_items()), data=body, headers=headers,
            timeout=90, allow_redirects=False,
        )
    except requests.RequestException as exc:
        LOG.warning("Private DraftSync API request failed: %s", exc)
        return JSONResponse({"detail": "DraftSync service is unavailable."}, status_code=503)
    forwarded = {
        name: upstream.headers[name]
        for name in ("content-type", "retry-after", "set-cookie")
        if name in upstream.headers
    }
    return Response(content=upstream.content, status_code=upstream.status_code, headers=forwarded)
