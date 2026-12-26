import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

os.environ["GROQ_API_KEY"] = "test-groq-key"
os.environ["GEMINI_API_KEY"] = "test-gemini-key"
os.environ["AUTH_USERNAME"] = "TestUser"
os.environ["AUTH_PASSWORD"] = "test-only-account-password"
os.environ["AUTH_SECRET"] = "test-only-session-signing-key-not-a-real-secret"

import jwt
from fastapi.testclient import TestClient

from app.auth import COOKIE_NAME
from app.main import app
from app.sso import claim_ticket_id


TEST_SSO_SECRET = "test-only-sso-secret-with-at-least-32-bytes"


def make_ticket(**overrides):
    now = int(time.time())
    claims = {
        "iss": "PortfolioHub",
        "aud": "tender-ai",
        "sub": "TestUser",
        "iat": now,
        "exp": now + 60,
        "jti": f"test-ticket-{now}-{os.urandom(8).hex()}",
    }
    claims.update(overrides)
    return jwt.encode(claims, TEST_SSO_SECRET, algorithm="HS256")


class SSOConsumeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "sso-replays.sqlite"
        self.environment = patch.dict(
            os.environ,
            {
                "DATABASE_URL": f"sqlite:///{database_path}",
                "PORTFOLIO_HUB_SSO_SECRET": TEST_SSO_SECRET,
                "PORTFOLIO_HUB_SSO_USERNAME": "TestUser",
                "RENDER": "false",
                "COOKIE_SECURE": "false",
            },
        )
        self.environment.start()
        self.client = TestClient(app, follow_redirects=False)

    def tearDown(self):
        self.client.close()
        self.environment.stop()
        self.temp_dir.cleanup()

    def test_valid_ticket_sets_regular_session_cookie_and_redirects_home(self):
        ordinary_login = self.client.post(
            "/login",
            json={"username": "TestUser", "password": "test-only-account-password"},
        )
        response = self.client.post(
            "/sso/consume?next=https://example.invalid",
            data={"ticket": make_ticket(roles=["admin"])},
        )

        ordinary_cookie_attributes = ordinary_login.headers["set-cookie"].split(
            ";",
            1,
        )[1]
        sso_cookie_attributes = response.headers["set-cookie"].split(";", 1)[1]
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn(COOKIE_NAME, response.cookies)
        self.assertEqual(sso_cookie_attributes, ordinary_cookie_attributes)
        self.assertIn("; httponly", response.headers["set-cookie"].lower())
        self.assertNotIn("; secure", response.headers["set-cookie"].lower())
        self.assertTrue(self.client.get("/auth/status").json()["authenticated"])

    def test_production_requires_https_and_uses_regular_session_cookie(self):
        with patch.dict(os.environ, {"RENDER": "true"}):
            insecure_response = self.client.post(
                "/sso/consume",
                data={"ticket": make_ticket()},
            )

        with patch.dict(
            os.environ,
            {"RENDER": "false", "COOKIE_SECURE": "false"},
        ):
            secure_response = self.client.post(
                "/sso/consume",
                data={"ticket": make_ticket()},
                headers={"x-forwarded-proto": "https"},
            )

        self.assertEqual(insecure_response.status_code, 403)
        self.assertEqual(insecure_response.headers["cache-control"], "no-store")
        self.assertEqual(secure_response.status_code, 303)
        self.assertIn("; httponly", secure_response.headers["set-cookie"].lower())
        self.assertNotIn("; secure", secure_response.headers["set-cookie"].lower())

    def test_missing_form_field_response_is_not_cached(self):
        response = self.client.post("/sso/consume")

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_rejects_bad_signature_issuer_audience_expiry_and_future_iat(self):
        invalid_tickets = (
            jwt.encode(
                {
                    "iss": "PortfolioHub",
                    "aud": "tender-ai",
                    "sub": "TestUser",
                    "iat": int(time.time()),
                    "exp": int(time.time()) + 60,
                    "jti": "wrong-signature",
                },
                "different-test-secret-that-is-long-enough",
                algorithm="HS256",
            ),
            make_ticket(iss="WrongIssuer"),
            make_ticket(aud="wrong-audience"),
            make_ticket(iat=int(time.time()) - 120, exp=int(time.time()) - 60),
            make_ticket(iat=int(time.time()) + 60, exp=int(time.time()) + 120),
        )

        for ticket in invalid_tickets:
            with self.subTest(ticket_type="invalid"):
                response = self.client.post("/sso/consume", data={"ticket": ticket})
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertNotIn(COOKIE_NAME, response.cookies)

    def test_rejects_missing_required_claim(self):
        ticket = jwt.encode(
            {
                "iss": "PortfolioHub",
                "aud": "tender-ai",
                "sub": "TestUser",
                "iat": int(time.time()),
                "exp": int(time.time()) + 60,
            },
            TEST_SSO_SECRET,
            algorithm="HS256",
        )

        response = self.client.post("/sso/consume", data={"ticket": ticket})

        self.assertEqual(response.status_code, 401)

    def test_missing_or_weak_shared_secret_fails_closed(self):
        for secret in ("", "short-test-secret"):
            with self.subTest(secret_configured=bool(secret)):
                with patch.dict(os.environ, {"PORTFOLIO_HUB_SSO_SECRET": secret}):
                    response = self.client.post(
                        "/sso/consume",
                        data={"ticket": make_ticket()},
                    )

                self.assertEqual(response.status_code, 503)
                self.assertNotIn(COOKIE_NAME, response.cookies)

    def test_rejects_unknown_or_not_configured_account(self):
        unknown_user = self.client.post(
            "/sso/consume",
            data={"ticket": make_ticket(sub="UnknownUser")},
        )
        with patch("app.auth.AUTH_USERNAME", "AnotherConfiguredUser"):
            disallowed_configured_user = self.client.post(
                "/sso/consume",
                data={"ticket": make_ticket()},
            )

        self.assertEqual(unknown_user.status_code, 403)
        self.assertEqual(disallowed_configured_user.status_code, 403)

    def test_rejects_reuse_of_ticket_id(self):
        ticket = make_ticket()
        first_response = self.client.post("/sso/consume", data={"ticket": ticket})
        replay_response = self.client.post("/sso/consume", data={"ticket": ticket})

        self.assertEqual(first_response.status_code, 303)
        self.assertEqual(replay_response.status_code, 409)
        self.assertEqual(replay_response.headers["cache-control"], "no-store")

    def test_parallel_replay_requests_create_exactly_one_session(self):
        ticket = make_ticket()
        self.assertTrue(claim_ticket_id("warm-up-test-jti", int(time.time()) + 60))

        def consume():
            with TestClient(app, follow_redirects=False) as client:
                return client.post("/sso/consume", data={"ticket": ticket}).status_code

        with ThreadPoolExecutor(max_workers=8) as executor:
            statuses = list(executor.map(lambda _: consume(), range(8)))

        self.assertEqual(statuses.count(303), 1)
        self.assertEqual(statuses.count(409), 7)

    def test_standard_login_still_creates_session(self):
        response = self.client.post(
            "/login",
            json={"username": "TestUser", "password": "test-only-account-password"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(COOKIE_NAME, response.cookies)
        self.assertTrue(self.client.get("/auth/status").json()["authenticated"])


if __name__ == "__main__":
    unittest.main()
