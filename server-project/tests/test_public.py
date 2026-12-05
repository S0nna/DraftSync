"""Tests for the public website and restricted API facade."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

import requests
from fastapi.testclient import TestClient

from src import api, personal_pool, public


class PublicSiteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        for target, name, value in (
            (personal_pool, "DATABASE", Path(self.directory.name) / "pools.sqlite3"),
            (public, "budget", public.RequestBudget()),
        ):
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)
        backend = TestClient(api.app, base_url="https://dndtracker.giize.com")
        def private_request(method, url, **kwargs):
            return backend.request(method, urlsplit(url).path, params=kwargs["params"],
                                   content=kwargs["data"], headers=kwargs["headers"])
        change = patch.object(public, "request_private", side_effect=private_request)
        change.start()
        self.addCleanup(change.stop)
        self.client = TestClient(public.app, base_url="https://dndtracker.giize.com")

    def test_ui_links_use_public_prefix_and_hide_sql(self) -> None:
        explorer = self.client.get("/")
        self.assertEqual(explorer.status_code, 200)
        self.assertIn('href="/draftsync/chart"', explorer.text)
        self.assertIn('src="/draftsync/champion-icons.js"', explorer.text)
        self.assertIn('request("/draftsync/api/matches?', explorer.text)
        self.assertIn('<button data-tab="sql" hidden>', explorer.text)
        chart = self.client.get("/chart")
        self.assertIn('href="/draftsync/explore"', chart.text)
        self.assertIn('name="riot_id" placeholder="GameName#TAG"', chart.text)
        self.assertIn('requestChart("/draftsync/api/match-chart"', chart.text)
        self.assertIn('fetch(`/draftsync/api/match-chart/', chart.text)
        self.assertEqual(self.client.get("/champion-icons.js").status_code, 200)

    def test_only_approved_api_routes_are_public(self) -> None:
        for method, path in (
            ("POST", "/api/sql"), ("GET", "/api/live"), ("POST", "/api/live/frame"),
            ("POST", "/api/predict"), ("GET", "/docs"), ("GET", "/openapi.json"),
            ("GET", "/api/matches/%3Fquery"), ("GET", "/api/match-chart/NA1_123/players/11/review"),
        ):
            self.assertEqual(self.client.request(method, path).status_code, 404, path)
        with patch.object(api, "_chart_response", return_value={"match": {"match_id": "NA1_123"}}) as chart:
            response = self.client.get("/api/match-chart/NA1_123")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["match"]["match_id"], "NA1_123")
            chart.assert_called_once_with("NA1_123", "NA1")
        self.assertEqual(self.client.get("/api/auth/me").json()["user"], None)
        self.assertEqual(self.client.get("/api/match-chart/NA1_123", headers={"Host": "invalid.example"}).status_code, 400)

    def test_upstream_failure_is_explicit(self) -> None:
        with patch.object(public, "request_private", side_effect=requests.ConnectionError("offline")):
            response = self.client.get("/api/auth/me")
        self.assertEqual(response.status_code, 503)
        self.assertIn("unavailable", response.json()["detail"])

    def test_https_cookie_is_scoped_to_public_prefix_and_origin_checked(self) -> None:
        response = self.client.post(
            "/api/auth/register", json={"username": "PublicTest", "password": "test-password"},
            headers={"Origin": "https://dndtracker.giize.com"},
        )
        self.assertEqual(response.status_code, 200)
        cookie = response.headers["set-cookie"]
        self.assertIn("Path=/draftsync;", cookie)
        self.assertIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        session = cookie.split(";", 1)[0]
        self.assertEqual(self.client.get("/api/auth/me", headers={"Cookie": session}).json()["user"]["name"], "PublicTest")
        self.assertEqual(self.client.post(
            "/api/auth/logout", headers={"Origin": "https://elsewhere.test", "Cookie": session},
        ).status_code, 403)

    def test_request_budgets_are_bounded_and_reset(self) -> None:
        budget = public.RequestBudget()
        for _ in range(10):
            self.assertTrue(budget.allow("client", True, 100))
        self.assertFalse(budget.allow("client", True, 100))
        self.assertTrue(budget.allow("client", False, 100))
        self.assertTrue(budget.allow("other", True, 100))
        self.assertTrue(budget.allow("client", True, 161))
        self.assertNotIn("other", budget.clients)


if __name__ == "__main__":
    unittest.main()
