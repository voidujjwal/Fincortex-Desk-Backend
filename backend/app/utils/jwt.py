"""Verify Supabase access tokens.

Supabase signs access tokens with an asymmetric key (ES256/RS256) and
publishes the public half at /auth/v1/.well-known/jwks.json. Those tokens are
verified locally: signature, expiry and audience, with no network call per
request (the key set is fetched once and cached).

Projects still on the legacy shared secret (HS256) cannot be verified
locally without that secret, so they fall back to asking Supabase, and the
answer is cached briefly so a page load does not make one call per request.
"""

import hashlib
import logging
import threading
import time
from typing import Any, Dict, Optional

import jwt as pyjwt
from jwt import PyJWKClient

from app.config.settings import Settings, get_settings

logger = logging.getLogger("tradingagents.auth")

AUDIENCE = "authenticated"
REMOTE_CACHE_SECONDS = 60
_REMOTE_CACHE_MAX = 10_000

_jwks_clients: dict[str, PyJWKClient] = {}
_remote_cache: dict[str, tuple[float, Dict[str, Any]]] = {}
_lock = threading.Lock()


def _jwks_client(settings: Settings) -> PyJWKClient:
    url = settings.supabase_url.rstrip("/") + "/auth/v1/.well-known/jwks.json"
    with _lock:
        client = _jwks_clients.get(url)
        if client is None:
            client = PyJWKClient(url, cache_keys=True, lifespan=3600, timeout=5)
            _jwks_clients[url] = client
    return client


def verify_supabase_token(
    token: str, settings: Optional[Settings] = None
) -> Optional[Dict[str, Any]]:
    """The token's claims if it is a valid, unexpired Supabase session, else None."""
    settings = settings or get_settings()
    try:
        alg = pyjwt.get_unverified_header(token).get("alg")
    except pyjwt.PyJWTError:
        return None

    if alg in ("ES256", "RS256"):
        try:
            key = _jwks_client(settings).get_signing_key_from_jwt(token).key
        except pyjwt.PyJWKClientError as exc:
            # Unknown key id or the key set could not be fetched: ask Supabase.
            logger.warning("JWKS lookup failed, checking token with Supabase: %s", exc)
            return _verify_remotely(token, settings)
        try:
            return pyjwt.decode(token, key, algorithms=[alg], audience=AUDIENCE)
        except pyjwt.PyJWTError as exc:
            logger.info("Rejected token: %s", exc)
            return None

    return _verify_remotely(token, settings)


def _verify_remotely(token: str, settings: Settings) -> Optional[Dict[str, Any]]:
    """Ask Supabase whether the token is valid; cache a yes for a minute."""
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = time.monotonic()
    with _lock:
        hit = _remote_cache.get(digest)
    if hit and hit[0] > now:
        return hit[1]

    try:
        from app.database import get_supabase_client

        user_response = get_supabase_client(settings).auth.get_user(token)
        if user_response is None or user_response.user is None:
            return None
    except Exception as exc:
        logger.info("Supabase rejected token: %s", exc)
        return None

    try:
        payload = pyjwt.decode(token, options={"verify_signature": False})
    except pyjwt.PyJWTError:
        return None
    # Never cache past the token's own expiry.
    expires = min(now + REMOTE_CACHE_SECONDS, now + max(0, float(payload.get("exp", 0)) - time.time()))
    with _lock:
        if len(_remote_cache) >= _REMOTE_CACHE_MAX:
            for key in [k for k, (exp, _) in _remote_cache.items() if exp <= now]:
                del _remote_cache[key]
            if len(_remote_cache) >= _REMOTE_CACHE_MAX:
                _remote_cache.clear()
        _remote_cache[digest] = (expires, payload)
    return payload


def extract_token(authorization: Optional[str]) -> Optional[str]:
    """Extract the Bearer token from an Authorization header."""
    if not authorization:
        return None
    if authorization.startswith("Bearer "):
        return authorization[7:]
    return authorization
