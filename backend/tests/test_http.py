"""HTTP layer: auth, CORS, request ids, health, routes (#8, #16, #24, #25, #27)."""

import time
import unittest
from unittest import mock

import jwt as pyjwt
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.utils import jwt as jwt_utils
from tests.fakes import make_settings


def build_app() -> FastAPI:
    """The real app without its startup hook (no database at import)."""
    from app.main import create_app

    app = create_app()
    app.router.lifespan_context = _no_lifespan
    return app


from contextlib import asynccontextmanager


@asynccontextmanager
async def _no_lifespan(app):
    yield


class RouteTests(unittest.TestCase):
    def test_websocket_mounted_once_under_ws(self):
        from starlette.websockets import WebSocketDisconnect

        client = TestClient(build_app())
        # The endpoint exists at /ws/{job_id}: without a ticket it closes
        # with a policy violation (1008) rather than "no such route".
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect("/ws/job-1") as ws:
                ws.receive_text()
        self.assertEqual(ctx.exception.code, 1008)
        with self.assertRaises(Exception) as ctx:
            with client.websocket_connect("/ws/ws/job-1") as ws:
                ws.receive_text()
        self.assertNotEqual(getattr(ctx.exception, "code", None), 1008)

    def test_liveness_and_request_id(self):
        client = TestClient(build_app())
        res = client.get("/health/live")
        self.assertEqual(res.status_code, 200)
        self.assertRegex(res.headers["x-request-id"], r"^[0-9a-f]{16}$")
        res = client.get("/health/live", headers={"X-Request-ID": "trace-abc.1"})
        self.assertEqual(res.headers["x-request-id"], "trace-abc.1")
        res = client.get("/health/live", headers={"X-Request-ID": "bad id\nwith newline"})
        self.assertNotIn("bad", res.headers["x-request-id"])

    def test_cors_only_for_listed_origins(self):
        client = TestClient(build_app())
        ok = client.options(
            "/api/models",
            headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "GET"},
        )
        self.assertEqual(ok.headers.get("access-control-allow-origin"), "http://localhost:3000")
        self.assertIsNone(ok.headers.get("access-control-allow-credentials"))
        bad = client.options(
            "/api/models",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
        )
        self.assertIsNone(bad.headers.get("access-control-allow-origin"))

    def test_requests_without_a_token_are_rejected(self):
        client = TestClient(build_app())
        self.assertEqual(client.get("/api/history").status_code, 401)

    def test_validation_errors_are_422(self):
        app = build_app()
        from app.auth import get_current_user

        app.dependency_overrides[get_current_user] = lambda: {"sub": "u1"}
        client = TestClient(app)
        self.assertEqual(client.post("/api/analysis", json={"ticker": "AA;PL"}).status_code, 422)
        self.assertEqual(client.get("/api/history?limit=5000").status_code, 422)

    def test_health_reports_database_down(self):
        app = build_app()
        client = TestClient(app)
        with mock.patch("app.health.run_query", side_effect=RuntimeError("down")):
            res = client.get("/health")
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json()["checks"]["database"], "unreachable")


class TokenTests(unittest.TestCase):
    def setUp(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.settings = make_settings()
        signing = mock.Mock()
        signing.key = self.key.public_key()
        client = mock.Mock()
        client.get_signing_key_from_jwt.return_value = signing
        patcher = mock.patch.object(jwt_utils, "_jwks_client", return_value=client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def token(self, **claims):
        body = {"sub": "u1", "aud": "authenticated", "exp": int(time.time()) + 600, **claims}
        return pyjwt.encode(body, self.key, algorithm="ES256", headers={"kid": "k1"})

    def test_valid_token(self):
        payload = jwt_utils.verify_supabase_token(self.token(), self.settings)
        self.assertEqual(payload["sub"], "u1")

    def test_expired_token(self):
        self.assertIsNone(jwt_utils.verify_supabase_token(self.token(exp=int(time.time()) - 5), self.settings))

    def test_wrong_audience(self):
        self.assertIsNone(jwt_utils.verify_supabase_token(self.token(aud="anon"), self.settings))

    def test_forged_signature(self):
        other = ec.generate_private_key(ec.SECP256R1())
        forged = pyjwt.encode(
            {"sub": "u1", "aud": "authenticated", "exp": int(time.time()) + 600}, other, algorithm="ES256"
        )
        self.assertIsNone(jwt_utils.verify_supabase_token(forged, self.settings))

    def test_garbage(self):
        self.assertIsNone(jwt_utils.verify_supabase_token("not-a-jwt", self.settings))


class NewsRefreshTests(unittest.TestCase):
    def test_manual_refresh_cooldown(self):
        from app.services.news_service import NewsService

        svc = NewsService.__new__(NewsService)
        svc.settings = make_settings(news_manual_refresh_seconds=300)
        svc._manual_refresh_at = {}
        self.assertTrue(svc.allow_manual_refresh("u1"))
        self.assertFalse(svc.allow_manual_refresh("u1"))
        self.assertTrue(svc.allow_manual_refresh("u2"))


class LoggingTests(unittest.TestCase):
    def test_setup_logging_is_idempotent(self):
        import logging

        from app.config.logging import setup_logging

        setup_logging()
        setup_logging()
        named = [h for h in logging.getLogger().handlers if h.get_name() == "tradingagents-stdout"]
        self.assertEqual(len(named), 1)


if __name__ == "__main__":
    unittest.main()
