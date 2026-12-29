import hashlib
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from app import db
from app.auth import hash_password
from app.config import settings
from app.main import app


PASSWORD = "Initial-Secret-128"


class EmailRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir = settings.data_dir
        self.old_public_base_url = settings.public_base_url
        settings.data_dir = self.temp_dir.name
        settings.public_base_url = "https://testserver"
        db.init_db()
        self.admin = db.create_user(
            "email-auth-admin",
            hash_password(PASSWORD),
            role="super_admin",
        )
        self.admin_client = TestClient(app, base_url="https://testserver")
        login = self.admin_client.post(
            "/api/auth/login",
            json={"username": "email-auth-admin", "password": PASSWORD},
        )
        if login.status_code != 200:
            raise AssertionError(f"Could not log in test admin: {login.text}")

    def tearDown(self):
        settings.data_dir = self.old_data_dir
        settings.public_base_url = self.old_public_base_url
        self.temp_dir.cleanup()

    def _approve(self, email):
        response = self.admin_client.post(
            "/api/admin/authorized-emails",
            json={"email": email, "status": "approved"},
        )
        self.assertEqual(response.status_code, 200, response.text)

    @staticmethod
    def _token_from_link(link, key):
        return parse_qs(urlparse(link).query)[key][0]

    def test_registration_requires_approved_company_email_and_verified_link(self):
        denied = self.admin_client.post(
            "/api/auth/register",
            json={"name": "Taylor", "email": "taylor@company.example", "password": PASSWORD},
        )
        self.assertEqual(denied.status_code, 403)
        self.assertIn("approved company accounts", denied.json()["detail"])

        self._approve("Taylor@Company.Example")
        delivered = []
        with patch("app.main._send_account_email", side_effect=lambda *args: delivered.append(args)):
            registered = self.admin_client.post(
                "/api/auth/register",
                json={
                    "name": "Taylor Smith",
                    "email": "taylor@company.example",
                    "password": PASSWORD,
                },
            )

        self.assertEqual(registered.status_code, 200, registered.text)
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][0], "taylor@company.example")
        token = self._token_from_link(delivered[0][2], "verify")
        unverified_login = self.admin_client.post(
            "/api/auth/login",
            json={"username": "taylor@company.example", "password": PASSWORD},
        )
        self.assertEqual(unverified_login.status_code, 403)

        verified = self.admin_client.post("/api/auth/verify-email", json={"token": token})
        self.assertEqual(verified.status_code, 200, verified.text)
        self.assertEqual(
            self.admin_client.post(
                "/api/auth/login",
                json={"username": "taylor@company.example", "password": PASSWORD},
            ).status_code,
            200,
        )
        reused = self.admin_client.post("/api/auth/verify-email", json={"token": token})
        self.assertEqual(reused.status_code, 400)

    def test_password_reset_token_is_single_use_and_expired_tokens_fail(self):
        email = "reset@company.example"
        self._approve(email)
        delivered = []
        with patch("app.main._send_account_email", side_effect=lambda *args: delivered.append(args)):
            self.admin_client.post(
                "/api/auth/register",
                json={"name": "Reset User", "email": email, "password": PASSWORD},
            )
        verification_token = self._token_from_link(delivered[-1][2], "verify")
        self.admin_client.post(
            "/api/auth/verify-email",
            json={"token": verification_token},
        )

        delivered.clear()
        with patch("app.main._send_account_email", side_effect=lambda *args: delivered.append(args)):
            requested = self.admin_client.post(
                "/api/auth/forgot-password",
                json={"email": email},
            )
        self.assertEqual(requested.status_code, 200, requested.text)
        reset_token = self._token_from_link(delivered[-1][2], "reset")
        reset = self.admin_client.post(
            "/api/auth/reset-password",
            json={"token": reset_token, "password": "Replacement-Secret-456"},
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(
            self.admin_client.post(
                "/api/auth/reset-password",
                json={"token": reset_token, "password": "Replacement-Secret-789"},
            ).status_code,
            400,
        )

        account = db.get_user_by_username(email)
        expired_token = "expired-verification-token-value-123456"
        db.create_auth_email_token(
            str(account["id"]),
            hashlib.sha256(expired_token.encode("ascii")).hexdigest(),
            "verify_email",
            (datetime.now(timezone.utc) - timedelta(minutes=1))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
        )
        expired = self.admin_client.post(
            "/api/auth/verify-email",
            json={"token": expired_token},
        )
        self.assertEqual(expired.status_code, 400)

    def test_existing_users_without_email_continue_to_sign_in(self):
        user = db.create_user(
            "legacy-user",
            hash_password(PASSWORD),
        )
        client = TestClient(app, base_url="https://testserver")
        response = client.post(
            "/api/auth/login",
            json={"username": user["username"], "password": PASSWORD},
        )
        self.assertEqual(response.status_code, 200, response.text)


if __name__ == "__main__":
    unittest.main()
