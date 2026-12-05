"""Local account, session and per-account pool tests."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src import api, personal_pool


ORIGIN = {"Origin": "http://localhost:8000"}


class PersonalPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        database = patch.object(personal_pool, "DATABASE", Path(self.directory.name) / "pool.sqlite3")
        database.start()
        self.addCleanup(database.stop)
        self.client = TestClient(api.app, base_url="http://localhost:8000")

    def account(self, action: str, username: str, password: str = "test-password") -> object:
        return self.client.post(f"/api/auth/{action}", json={"username": username, "password": password},
                                headers=ORIGIN)

    def test_registration_password_hash_session_login_and_logout(self) -> None:
        response = self.account("register", "Player")
        self.assertEqual(response.status_code, 200)
        self.assertIn("HttpOnly", response.headers["set-cookie"])
        self.assertIn("SameSite=lax", response.headers["set-cookie"])
        self.assertEqual(self.client.get("/api/auth/me").json()["user"], {"name": "Player"})
        with personal_pool.connect() as db:
            row = db.execute("SELECT salt, password_hash FROM local_accounts").fetchone()
        self.assertNotEqual(row[1], b"test-password")
        self.assertEqual(personal_pool.password_hash("test-password", row[0]), row[1])
        self.assertEqual(self.account("register", "player").status_code, 409)
        self.assertEqual(self.client.post("/api/auth/logout", headers={"Origin": "http://evil.example"}).status_code, 403)
        self.assertEqual(self.client.post("/api/auth/logout", headers=ORIGIN).status_code, 200)
        self.assertIsNone(self.client.get("/api/auth/me").json()["user"])
        self.assertEqual(self.account("login", "player", "wrong-pass").status_code, 401)
        self.assertEqual(self.account("login", "missing", "wrong-pass").status_code, 401)
        self.assertEqual(self.account("login", "PLAYER").status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me").json()["user"]["name"], "Player")

    def test_validation_origin_limits_and_secure_cookie(self) -> None:
        self.assertEqual(self.account("register", "bad name").status_code, 400)
        response = self.account("register", "Alice", "short")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("short", response.text)
        self.assertEqual(self.client.post("/api/auth/register", json={"username": "Alice", "password": "test-password"},
                                          headers={"Origin": "http://evil.example"}).status_code, 403)
        self.assertEqual(self.client.post("/api/auth/login", json={"username": "Alice", "password": "test-password"}).status_code, 403)
        with patch.object(personal_pool, "AUTH_ATTEMPT_LIMIT", 2):
            self.assertEqual(self.account("login", "Alice").status_code, 429)
        secure = TestClient(api.app, base_url="https://example.test")
        response = secure.post("/api/auth/register", json={"username": "Secure", "password": "test-password"},
                               headers={"Origin": "https://example.test"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Secure", response.headers["set-cookie"])

    def test_session_rotation_expiry_and_legacy_google_sessions(self) -> None:
        self.account("register", "Alice")
        old = self.client.cookies.get(personal_pool.SESSION_COOKIE)
        self.account("login", "Alice")
        new = self.client.cookies.get(personal_pool.SESSION_COOKIE)
        self.assertNotEqual(old, new)
        self.client.cookies.set(personal_pool.SESSION_COOKIE, old, domain="localhost.local", path="/")
        self.assertIsNone(self.client.get("/api/auth/me").json()["user"])
        self.client.cookies.set(personal_pool.SESSION_COOKIE, new, domain="localhost.local", path="/")
        with personal_pool.connect() as db:
            db.execute("UPDATE local_sessions SET expires = ?", (int(time.time()) - 1,))
            db.execute("CREATE TABLE sessions (digest TEXT PRIMARY KEY, subject TEXT, name TEXT, expires INTEGER)")
            db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", ("old", "google-sub", "Google user", int(time.time()) + 600))
            db.execute("INSERT INTO champion_pools VALUES (?, ?, ?)", ("google-sub", "TOP", "Ahri"))
        self.assertIsNone(self.client.get("/api/auth/me").json()["user"])
        with personal_pool.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM champion_pools WHERE subject = 'google-sub'").fetchone()[0], 1)

    def test_pools_are_isolated_by_user_and_role_and_validate_before_replace(self) -> None:
        self.assertEqual(self.client.get("/api/champion-pool?role=TOP").status_code, 401)
        self.account("register", "Alice")
        with patch.object(personal_pool.draft_suggestions, "draft_options",
                          return_value={"champions": ["Ahri", "Annie"]}):
            put = lambda role, champions: self.client.put(
                "/api/champion-pool", json={"role": role, "champions": champions}, headers=ORIGIN)
            self.assertEqual(put("TOP", ["ahri"]).json()["champions"], ["Ahri"])
            self.assertEqual(put("MID", ["Annie"]).json()["role"], "MIDDLE")
            self.assertEqual(put("TOP", ["invalid"]).status_code, 400)
            self.assertEqual(self.client.get("/api/champion-pool?role=TOP").json()["champions"], ["Ahri"])
            self.assertEqual(self.client.get("/api/champion-pool?role=MIDDLE").json()["champions"], ["Annie"])
            self.assertEqual(self.client.put("/api/champion-pool", json={"role": "TOP", "champions": []},
                                             headers={"Origin": "http://evil.example"}).status_code, 403)
            self.account("register", "Bob")
            self.assertEqual(self.client.get("/api/champion-pool?role=TOP").json()["champions"], [])
            self.assertEqual(put("TOP", ["Annie"]).status_code, 200)
            self.account("login", "Alice")
            self.assertEqual(self.client.get("/api/champion-pool?role=TOP").json()["champions"], ["Ahri"])
            self.assertEqual(put("TOP", []).json()["champions"], [])

    def test_pool_suggestions_use_current_users_role_pool(self) -> None:
        self.account("register", "Alice")
        with personal_pool.connect() as db:
            subject = db.execute("SELECT subject FROM local_accounts WHERE username_key = 'alice'").fetchone()[0]
            db.execute("INSERT INTO champion_pools VALUES (?, ?, ?)", (subject, "TOP", "Ahri"))
            db.execute("INSERT INTO champion_pools VALUES (?, ?, ?)", ("other", "TOP", "Annie"))
        with patch.object(api.draft_data, "recommend", return_value={
            "patch": "16.23", "personal_pool": {"recommendations": [], "unavailable": []}
        }) as recommend:
            response = self.client.post("/api/draft-suggestions/pool", json={"role": "TOP"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(recommend.call_args.kwargs["personal_pool"], ["Ahri"])


if __name__ == "__main__":
    unittest.main()
