"""KAN-340: Etsy Open API v3 access for Edgar -- OAuth (PKCE) + token refresh + calls.

Replaces the Apps Script ``setupEtsyOAuth`` / ``completeEtsyOAuth`` / ``getEtsyAccessToken_``
in ``agroverse_shop_checkout`` (which were never completed: no refresh token was ever
minted). Consent is one-time, by the shop owner (Gary, KAN-345):

1. On the Edgar box run ``truesight-dao-etsy-auth-link``. It writes a pending
   ``{state, code_verifier}`` next to the token file and prints the Etsy consent URL.
2. The owner opens it and clicks Allow. Etsy redirects to ``/etsy/callback`` (route in
   ``routes/etsy.py``), which checks ``state``, exchanges the code with the verifier and
   stores the token.
3. Every later call goes through :func:`access_token`, which refreshes the 1-hour access
   token with the 90-day refresh token (and stores the rotated refresh token) under a
   file lock, so the web process and the worker never refresh twice at once.

No browser-facing route can START a consent: only someone with a shell on the box can mint
the pending state, so a stranger cannot connect a different Etsy account.

The token file holds secrets. It lives under ``config/etsy/`` (git-ignored), is written
0600, and is never logged. ``x-api-key`` is ``<keystring>:<shared secret>`` (Etsy requires
both since 2025; the keystring alone answers 403).
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import urllib.parse
from pathlib import Path

import requests

from ..config import get_settings

logger = logging.getLogger("dao_protocol.etsy")

API_BASE = "https://openapi.etsy.com/v3"
AUTH_URL = "https://www.etsy.com/oauth/connect"
TOKEN_URL = "https://api.etsy.com/v3/public/oauth/token"
SCOPES = (
    "transactions_r",
    "transactions_w",
    "shops_r",
    "shops_w",  # shop announcement, sale message, title (Gary 2026-12-27)
    "email_r",
    "listings_r",
    "listings_w",
)

# Refresh this long before the access token's own expiry.
REFRESH_MARGIN_S = 300
# A consent link the owner has not used in this long is refused.
PENDING_TTL_S = 14 * 24 * 3600
TIMEOUT_S = 30

_DEFAULT_TOKEN_FILE = Path(__file__).resolve().parents[3] / "config" / "etsy" / "etsy_token.json"


class EtsyError(RuntimeError):
    """Etsy refused a call, or Edgar is not connected to Etsy yet."""


class NotConnected(EtsyError):
    """No stored token: the one-time consent (KAN-345) has not happened."""


# -- paths + file helpers ----------------------------------------------------------


def token_path() -> Path:
    configured = (get_settings().etsy_token_file or "").strip()
    return Path(configured) if configured else _DEFAULT_TOKEN_FILE


def pending_path() -> Path:
    return token_path().with_name("etsy_oauth_pending.json")


def _write_secret_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


@contextlib.contextmanager
def _locked():
    lock = token_path().with_name("etsy_token.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# -- credentials ---------------------------------------------------------------------


def _keystring() -> str:
    key = (get_settings().etsy_keystring or "").strip()
    if not key:
        raise EtsyError("DAO_PROTOCOL_ETSY_KEYSTRING is not set")
    return key


def api_key_header() -> str:
    secret = (get_settings().etsy_shared_secret or "").strip()
    if not secret:
        raise EtsyError("DAO_PROTOCOL_ETSY_SHARED_SECRET is not set")
    return f"{_keystring()}:{secret}"


def shop_id() -> str:
    return str(get_settings().etsy_shop_id).strip()


# -- consent (PKCE) ------------------------------------------------------------------


def code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def start_consent(now: float | None = None) -> str:
    """Mint a pending ``state`` + PKCE verifier and return the consent URL."""
    now = time.time() if now is None else now
    verifier = secrets.token_urlsafe(64)[:128]
    state = secrets.token_urlsafe(24)
    _write_secret_json(pending_path(), {"state": state, "code_verifier": verifier, "created": now})
    query = {
        "response_type": "code",
        "client_id": _keystring(),
        "redirect_uri": get_settings().etsy_redirect_uri,
        "scope": " ".join(SCOPES),
        "state": state,
        "code_challenge": code_challenge(verifier),
        "code_challenge_method": "S256",
    }
    return AUTH_URL + "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)


def _store_token(payload: dict, now: float) -> dict:
    access = payload.get("access_token") or ""
    refresh = payload.get("refresh_token") or ""
    if not access or not refresh:
        raise EtsyError("Etsy token response had no access/refresh token")
    record = {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": now + float(payload.get("expires_in") or 3600),
        # Etsy access tokens are "<user_id>.<token>".
        "user_id": access.split(".", 1)[0],
        "updated": now,
    }
    _write_secret_json(token_path(), record)
    return record


def complete_consent(code: str, state: str, now: float | None = None) -> dict:
    """Exchange the callback's ``code`` for tokens. Raises EtsyError on any mismatch."""
    now = time.time() if now is None else now
    pending = _read_json(pending_path())
    if not pending:
        raise EtsyError("no consent in progress: run truesight-dao-etsy-auth-link first")
    if not state or not hmac.compare_digest(str(pending.get("state", "")), state):
        raise EtsyError("state does not match the consent in progress")
    if now - float(pending.get("created") or 0) > PENDING_TTL_S:
        raise EtsyError("consent link expired: run truesight-dao-etsy-auth-link again")
    if not code:
        raise EtsyError("Etsy returned no authorization code")
    resp = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "client_id": _keystring(),
            "redirect_uri": get_settings().etsy_redirect_uri,
            "code": code,
            "code_verifier": pending["code_verifier"],
        },
        timeout=TIMEOUT_S,
    )
    if resp.status_code != 200:
        raise EtsyError(f"Etsy token exchange failed: HTTP {resp.status_code}")
    with _locked():
        record = _store_token(resp.json(), now)
    pending_path().unlink(missing_ok=True)
    logger.info("etsy: connected (user %s)", record["user_id"])
    return record


# -- tokens ----------------------------------------------------------------------------


def status() -> dict:
    """Connection state, safe to show anyone (no secret values)."""
    record = _read_json(token_path())
    return {
        "connected": bool(record and record.get("refresh_token")),
        "shop_id": shop_id(),
        "user_id": (record or {}).get("user_id", ""),
        "consent_pending": pending_path().exists(),
    }


def access_token(now: float | None = None) -> str:
    """A valid access token, refreshing (and storing the rotated refresh token) if due."""
    now = time.time() if now is None else now
    with _locked():
        record = _read_json(token_path())
        if not record or not record.get("refresh_token"):
            raise NotConnected("Edgar is not connected to Etsy yet (KAN-345)")
        if float(record.get("expires_at") or 0) - REFRESH_MARGIN_S > now:
            return record["access_token"]
        resp = requests.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "client_id": _keystring(),
                "refresh_token": record["refresh_token"],
            },
            timeout=TIMEOUT_S,
        )
        if resp.status_code != 200:
            # Keep the stored token: a transient failure must not force a new consent.
            raise EtsyError(f"Etsy token refresh failed: HTTP {resp.status_code}")
        return _store_token(resp.json(), now)["access_token"]


# -- API calls ---------------------------------------------------------------------------


def _headers(auth: bool) -> dict:
    headers = {"x-api-key": api_key_header()}
    if auth:
        headers["Authorization"] = f"Bearer {access_token()}"
    return headers


def get(path: str, params: dict | None = None, auth: bool = True) -> dict:
    resp = requests.get(API_BASE + path, headers=_headers(auth), params=params, timeout=TIMEOUT_S)
    if resp.status_code != 200:
        raise EtsyError(f"Etsy GET {path} failed: HTTP {resp.status_code} {resp.text[:200]}")
    return resp.json()


def post(path: str, data: dict) -> dict:
    resp = requests.post(API_BASE + path, headers=_headers(True), data=data, timeout=TIMEOUT_S)
    if resp.status_code not in (200, 201):
        raise EtsyError(f"Etsy POST {path} failed: HTTP {resp.status_code} {resp.text[:200]}")
    return resp.json()


def auth_link_main() -> None:
    """Console script ``truesight-dao-etsy-auth-link``: print a fresh consent URL."""
    print(start_consent())
    print(
        "\nOpen this link as the AgroverseCacao shop owner and click Allow. "
        f"Etsy returns to {get_settings().etsy_redirect_uri}. The link expires in 14 days."
    )


def api_main(argv: list[str] | None = None) -> None:
    """Console script ``truesight-dao-etsy-api``: read-only Etsy API calls for analytics.

    Envoy and Sophia run it over SSH on Edgar (``ssh dao_protocol truesight-dao-etsy-api
    /application/shops/{shop_id}/receipts limit=25``) rather than holding copies of the
    token: Etsy rotates the refresh token on every refresh, so a second copy would break the
    first one at its next refresh. Only GET is allowed; ``{shop_id}`` is filled in. Prints
    the JSON response. Responses can hold buyer names and addresses: keep them internal.
    """
    import argparse
    import json
    import sys

    ap = argparse.ArgumentParser(prog="truesight-dao-etsy-api", description=api_main.__doc__)
    ap.add_argument("path", help="API path under /application/, e.g. /application/shops/{shop_id}")
    ap.add_argument("params", nargs="*", help="query parameters as key=value")
    args = ap.parse_args(argv)
    path = args.path.replace("{shop_id}", shop_id())
    if not path.startswith("/application/") or ".." in path or "?" in path:
        ap.error("path must start with /application/ (put query parameters after it as key=value)")
    params = {}
    for kv in args.params:
        key, sep, value = kv.partition("=")
        if not sep or not key:
            ap.error(f"bad parameter {kv!r}: use key=value")
        params[key] = value
    try:
        data = get(path, params or None)
    except EtsyError as e:
        print(f"error: {e}", file=sys.stderr)
        raise SystemExit(1) from None
    json.dump(data, sys.stdout, indent=2)
    print()
