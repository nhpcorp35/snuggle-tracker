"""Auth tests: HTML form login + session cookie, and Basic Auth compatibility.

Stubs heavy native deps so these run without web3 wheels.
"""
import base64
import hashlib
import hmac
import os
import sys
import time
import types
import unittest
from unittest.mock import patch

# Auth module reads PASSWORD at import time — set before importing app.
os.environ["PASSWORD"] = "test-password-secret"
os.environ.pop("SESSION_SECRET", None)
os.environ.pop("USERNAME", None)

if "web3" not in sys.modules:
    web3_mod = types.ModuleType("web3")

    class _Web3:
        @staticmethod
        def to_checksum_address(addr):
            return addr

        @staticmethod
        def keccak(text=None, hexstr=None, primitive=None):
            source = text if text is not None else (hexstr if hexstr is not None else primitive)
            if isinstance(source, str):
                source = source.encode()
            digest = hashlib.sha256(source or b"").digest()

            class _HexBytes(bytes):
                def hex(self):  # noqa: A003 — mirror HexBytes API used by app.py
                    return "0x" + super().hex()

            return _HexBytes(digest)

        class HTTPProvider:
            def __init__(self, *a, **k):
                pass

        def __init__(self, *a, **k):
            pass

        def is_connected(self):
            return False

    web3_mod.Web3 = _Web3
    sys.modules["web3"] = web3_mod

if "snuggle_adapter" not in sys.modules:
    sa_mod = types.ModuleType("snuggle_adapter")
    sa_mod.fetch_snuggle_positions = lambda *a, **k: []
    sa_mod.block_for_timestamp = lambda *a, **k: 0
    sa_mod.holdings_at_block = lambda *a, **k: {}
    sa_mod.VAULT_ADDRESS = "0x0000000000000000000000000000000000000001"
    sa_mod.VIEWHELPER_ADDRESS = "0x0000000000000000000000000000000000000002"
    sa_mod.MAXFI_VAULT_ADDRESS = "0x0000000000000000000000000000000000000003"
    sa_mod.MAXFI_VIEWHELPER_ADDRESS = "0x0000000000000000000000000000000000000004"
    sys.modules["snuggle_adapter"] = sa_mod

# Capture background threads before they start spinning.
with patch("threading.Thread") as _thread_cls:
    _thread_cls.return_value.start = lambda: None
    import app as tracker  # noqa: E402


def _basic(user: str, password: str) -> str:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return f"Basic {token}"


class AuthTestCase(unittest.TestCase):
    def setUp(self):
        tracker._PASSWORD = "test-password-secret"
        tracker._USERNAME = ""
        self.client = tracker.app.test_client()

    def test_login_page_has_autofill_fields(self):
        resp = self.client.get("/login")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('name="username"', html)
        self.assertIn('autocomplete="username"', html)
        self.assertIn('name="password"', html)
        self.assertIn('autocomplete="current-password"', html)
        self.assertIn('type="password"', html)
        self.assertIn('method="POST"', html)
        self.assertIn('action="/login"', html)
        self.assertNotIn("WWW-Authenticate", resp.headers)

    def test_html_request_redirects_to_login_without_www_authenticate(self):
        resp = self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.headers["Location"].startswith("/login?"))
        self.assertIn("next=", resp.headers["Location"])
        self.assertNotIn("WWW-Authenticate", resp.headers)

    def test_api_request_returns_json_401_without_www_authenticate(self):
        resp = self.client.get("/api/health", headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.get_json(), {"error": "Unauthorized"})
        self.assertNotIn("WWW-Authenticate", resp.headers)

    def test_basic_auth_still_works_on_api(self):
        resp = self.client.get(
            "/api/health",
            headers={"Authorization": _basic("anyuser", "test-password-secret")},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertTrue(body.get("ok"))

    def test_basic_auth_blank_username(self):
        """Automated alert/sheet scripts use a blank username — keep working."""
        resp = self.client.get(
            "/api/health",
            headers={"Authorization": _basic("", "test-password-secret")},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json().get("ok"))

    def test_basic_auth_wrong_password_rejected(self):
        resp = self.client.get(
            "/api/health",
            headers={"Authorization": _basic("anyuser", "wrong")},
        )
        self.assertEqual(resp.status_code, 401)
        self.assertNotIn("WWW-Authenticate", resp.headers)

    def test_form_login_sets_session_cookie_and_redirects(self):
        resp = self.client.post(
            "/login",
            data={"username": "alice", "password": "test-password-secret", "next": "/"},
            headers={"Accept": "text/html"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/")
        cookies = resp.headers.getlist("Set-Cookie")
        self.assertTrue(any(tracker._SESSION_COOKIE in c for c in cookies))
        joined = "; ".join(cookies)
        self.assertIn("HttpOnly", joined)
        self.assertIn("SameSite=Lax", joined)
        # Follow-up request with cookie reaches the app (index HTML).
        resp2 = self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual(resp2.status_code, 200)
        self.assertIn("Snuggle Tracker", resp2.get_data(as_text=True))

    def test_form_login_wrong_password_shows_error(self):
        resp = self.client.post(
            "/login",
            data={"username": "alice", "password": "nope", "next": "/"},
            headers={"Accept": "text/html"},
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn("Invalid username or password", html)
        self.assertFalse(any(tracker._SESSION_COOKIE in c for c in resp.headers.getlist("Set-Cookie")))

    def test_open_redirect_rejected(self):
        resp = self.client.post(
            "/login",
            data={
                "username": "alice",
                "password": "test-password-secret",
                "next": "https://evil.example/phish",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/")

        resp = self.client.post(
            "/login",
            data={
                "username": "alice",
                "password": "test-password-secret",
                "next": "//evil.example/phish",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/")

    def test_session_cookie_max_age_about_30_days(self):
        before = int(time.time())
        resp = self.client.post(
            "/login",
            data={"username": "alice", "password": "test-password-secret", "next": "/"},
        )
        cookie = next(c for c in resp.headers.getlist("Set-Cookie") if tracker._SESSION_COOKIE in c)
        # Extract cookie value and verify signed expiry ~30d out.
        value = cookie.split(";", 1)[0].split("=", 1)[1]
        expiry_str, sig = value.rsplit(".", 1)
        expiry = int(expiry_str)
        self.assertGreaterEqual(expiry - before, tracker._SESSION_MAX_AGE - 5)
        self.assertLessEqual(expiry - before, tracker._SESSION_MAX_AGE + 5)
        expected = hmac.new(
            tracker._session_signing_key(),
            expiry_str.encode(),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(sig, expected)

    def test_secure_cookie_when_forwarded_proto_https(self):
        resp = self.client.post(
            "/login",
            data={"username": "alice", "password": "test-password-secret", "next": "/"},
            headers={"X-Forwarded-Proto": "https"},
        )
        cookie = next(c for c in resp.headers.getlist("Set-Cookie") if tracker._SESSION_COOKIE in c)
        self.assertIn("Secure", cookie)

    def test_optional_username_env_enforced_on_form_only(self):
        tracker._USERNAME = "expected-user"
        # Form rejects wrong username
        resp = self.client.post(
            "/login",
            data={"username": "wrong", "password": "test-password-secret", "next": "/"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Invalid username or password", resp.get_data(as_text=True))

        # Form accepts matching username
        resp = self.client.post(
            "/login",
            data={"username": "expected-user", "password": "test-password-secret", "next": "/"},
        )
        self.assertEqual(resp.status_code, 302)

        # Basic Auth still ignores username (scripts unchanged)
        resp = self.client.get(
            "/api/health",
            headers={"Authorization": _basic("totally-different", "test-password-secret")},
        )
        self.assertEqual(resp.status_code, 200)

        # Blank Basic Auth username still works when USERNAME is set
        resp = self.client.get(
            "/api/health",
            headers={"Authorization": _basic("", "test-password-secret")},
        )
        self.assertEqual(resp.status_code, 200)

    def test_auth_disabled_when_no_password(self):
        tracker._PASSWORD = ""
        resp = self.client.get("/api/health")
        self.assertEqual(resp.status_code, 200)

    def test_tampered_cookie_rejected(self):
        resp = self.client.post(
            "/login",
            data={"username": "alice", "password": "test-password-secret", "next": "/"},
        )
        self.assertEqual(resp.status_code, 302)
        # Overwrite with a forged cookie
        self.client.set_cookie(tracker._SESSION_COOKIE, "9999999999.deadbeef")
        resp = self.client.get("/api/health")
        self.assertEqual(resp.status_code, 401)


if __name__ == "__main__":
    unittest.main()
