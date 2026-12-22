"""Tests for KAN-236 My Trees token endpoint (POST /dao/my-trees-hash).

The token MUST be byte-identical to lineage-assets' build_trees_index.py, otherwise the
endpoint hands out paths that match no cache file -- so the golden vector is pinned here.

Since 2026-12-14 the endpoint is PRIVATE: it requires a signed request and the signer must
own the requested address. These tests pin both the golden token (unchanged contract) and
the auth rules, including a regression test for the original vulnerability: an unsigned
``{"email": ...}`` used to mint a token for ANY address.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from truesight_dao_client.server.crypto import blind_index
from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.routes import dao as dao_module
from truesight_dao_client.server.sheets import (
    contributors_digital_signatures as sigs_module,
)

client = TestClient(create_app())

GOLDEN_EMAIL = "buyer@example.com"
GOLDEN_PEPPER = "test-pepper"
GOLDEN_TOKEN = "38167d1f1b4a4cf5"


_key_cache: list = [None, None]


def _keypair():
    """One RSA key for the module (generation is slow); sign the same key every test."""
    if _key_cache[0] is None:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        der = key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        _key_cache[0] = key
        _key_cache[1] = base64.b64encode(der).decode()
    return _key_cache[0], _key_cache[1]


def _signed_text(email: str, ts: datetime | None = None, tamper: bool = False) -> str:
    """Build a dao-client style signed payload requesting ``email``."""
    key, pub_b64 = _keypair()
    stamp = (ts or datetime.now(timezone.utc)).isoformat()
    body = f"[MY TREES REQUEST]\n\n- Email: {email}\n\n- Timestamp: {stamp}\n\n--------"
    message = body.strip()
    sig = base64.b64encode(
        key.sign(message.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    ).decode()
    if tamper:
        # Signed one address, then edited the payload to request another.
        body = body.replace(email, "attacker@example.com")
    return f"{body}\nMy Digital Signature: {pub_b64}\nRequest Transaction ID: {sig}"


def _use_pepper(monkeypatch, pepper: str) -> None:
    monkeypatch.setattr(
        dao_module,
        "get_settings",
        lambda: SimpleNamespace(owner_email_pepper=pepper),
    )


def _signer(monkeypatch, email: str = GOLDEN_EMAIL, status: str = "ACTIVE") -> None:
    """Make the sheet lookup return a row for the test key."""
    monkeypatch.setattr(
        sigs_module,
        "find_by_public_key",
        lambda pk: {"status": status, "email": email} if pk else None,
    )
    monkeypatch.setattr(
        dao_module.sigs,
        "find_by_public_key",
        lambda pk: {"status": status, "email": email} if pk else None,
    )


@pytest.fixture(autouse=True)
def _no_guardian_sheet(monkeypatch):
    """Never touch the live QR sheet; tests that care override this stub."""
    monkeypatch.setattr(dao_module.qr_codes_sheet, "qrs_for_guardian_email", lambda e: [])


def _ok_env(monkeypatch) -> None:
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    _signer(monkeypatch)


# ---------------------------------------------------------------- golden contract


def test_signed_request_returns_golden_token(monkeypatch):
    _ok_env(monkeypatch)
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.status_code == 200, r.text
    assert r.json()["token"] == GOLDEN_TOKEN
    assert r.json()["cache_path"] == f"trees/{GOLDEN_TOKEN}.json"


def test_golden_token_matches_blind_index():
    """The pinned vector must agree with the blind-index helper itself."""
    assert (
        blind_index.compute_owner_email_hash(GOLDEN_EMAIL, GOLDEN_PEPPER)
        == GOLDEN_TOKEN
    )


def test_accepts_form_body(monkeypatch):
    _ok_env(monkeypatch)
    r = client.post("/dao/my-trees-hash", data={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.status_code == 200, r.text
    assert r.json()["token"] == GOLDEN_TOKEN


def test_cors_header_present(monkeypatch):
    _ok_env(monkeypatch)
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert "access-control-allow-origin" in {k.lower() for k in r.headers}


# --------------------------------------------------- REGRESSION: the vulnerability


def test_unsigned_bare_email_is_rejected(monkeypatch):
    """THE regression test.

    Before 2026-12-14 a bare ``{"email": ...}`` minted a token for ANY address, handing
    out any buyer's tree list. It must now be refused.
    """
    _ok_env(monkeypatch)
    r = client.post("/dao/my-trees-hash", json={"email": GOLDEN_EMAIL})
    assert r.status_code == 401
    assert "token" not in r.json()


def test_unsigned_bare_email_form_body_is_rejected(monkeypatch):
    _ok_env(monkeypatch)
    r = client.post("/dao/my-trees-hash", data={"email": GOLDEN_EMAIL})
    assert r.status_code == 401
    assert "token" not in r.json()


def test_empty_body_is_rejected(monkeypatch):
    _ok_env(monkeypatch)
    r = client.post("/dao/my-trees-hash", json={})
    assert r.status_code == 401


# --------------------------------------------------------------- signature failures


def test_tampered_payload_is_rejected(monkeypatch):
    """Signed for buyer@, then edited to request attacker@ -> signature no longer matches."""
    _ok_env(monkeypatch)
    r = client.post(
        "/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL, tamper=True)}
    )
    assert r.status_code == 401


def test_garbage_signature_is_rejected(monkeypatch):
    _ok_env(monkeypatch)
    r = client.post("/dao/my-trees-hash", json={"text": "not a signed payload at all"})
    assert r.status_code == 401


# -------------------------------------------------------------------- ownership


def test_inactive_key_is_rejected(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    _signer(monkeypatch, status="VERIFYING")
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.status_code == 403


def test_signer_who_does_not_own_the_address_is_rejected(monkeypatch):
    """A valid ACTIVE key must not be able to read someone else's trees."""
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    _signer(monkeypatch, email="someone.else@example.com")
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.status_code == 403
    assert "token" not in r.json()


def test_email_is_taken_from_signed_payload_not_body(monkeypatch):
    """An unsigned side-channel email must not override the signed one."""
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    _signer(monkeypatch, email="someone.else@example.com")
    r = client.post(
        "/dao/my-trees-hash",
        json={
            "text": _signed_text("victim@example.com"),
            "email": "someone.else@example.com",
        },
    )
    assert r.status_code == 403
    assert "token" not in r.json()


def test_email_compare_is_case_insensitive(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    _signer(monkeypatch, email="buyer@example.com")
    r = client.post(
        "/dao/my-trees-hash", json={"text": _signed_text("BUYER@Example.COM")}
    )
    assert r.status_code == 200, r.text
    assert r.json()["token"] == GOLDEN_TOKEN


def test_gmail_dots_are_not_stripped(monkeypatch):
    """Deliberate: no Gmail dot/plus folding, so the exact checkout address is required."""
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    _signer(monkeypatch, email="buyer@example.com")
    r = client.post(
        "/dao/my-trees-hash", json={"text": _signed_text("buy.er@example.com")}
    )
    assert r.status_code == 403


# ----------------------------------------------------------------- replay window


def test_stale_timestamp_is_rejected(monkeypatch):
    _ok_env(monkeypatch)
    old = datetime.now(timezone.utc) - timedelta(minutes=30)
    r = client.post(
        "/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL, ts=old)}
    )
    assert r.status_code == 401
    assert "token" not in r.json()


def test_future_timestamp_is_rejected(monkeypatch):
    _ok_env(monkeypatch)
    future = datetime.now(timezone.utc) + timedelta(minutes=30)
    r = client.post(
        "/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL, ts=future)}
    )
    assert r.status_code == 401


def test_timestamp_inside_window_is_accepted(monkeypatch):
    _ok_env(monkeypatch)
    recent = datetime.now(timezone.utc) - timedelta(minutes=2)
    r = client.post(
        "/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL, ts=recent)}
    )
    assert r.status_code == 200, r.text


# --------------------------------------------------------------------- fail closed


def test_fails_closed_without_pepper(monkeypatch):
    monkeypatch.setattr(
        dao_module, "get_settings", lambda: SimpleNamespace(owner_email_pepper="")
    )
    _signer(monkeypatch)
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.status_code == 503
    assert "token" not in r.json()


def test_lookup_failure_fails_closed(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)

    def boom(pk):
        raise RuntimeError("sheets down")

    monkeypatch.setattr(dao_module.sigs, "find_by_public_key", boom)
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.status_code == 503
    assert "token" not in r.json()


# ---------------------------------------------------------------- KAN-299 guardian trees


def test_guardian_qrs_returned_for_the_verified_address(monkeypatch):
    _ok_env(monkeypatch)
    seen = []

    def fake(email):
        seen.append(email)
        return ["2024_20261027_10"]

    monkeypatch.setattr(dao_module.qr_codes_sheet, "qrs_for_guardian_email", fake)
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.status_code == 200, r.text
    assert r.json()["guardian_qrs"] == ["2024_20261027_10"]
    assert "guardian_lookup" not in r.json()
    # Looked up with the address from the SIGNED payload, lower-cased.
    assert seen == [GOLDEN_EMAIL]


def test_guardian_qrs_empty_list_by_default(monkeypatch):
    _ok_env(monkeypatch)
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.json()["guardian_qrs"] == []


def test_guardian_lookup_failure_still_returns_token(monkeypatch):
    _ok_env(monkeypatch)
    monkeypatch.setattr(dao_module.qr_codes_sheet, "qrs_for_guardian_email", lambda e: None)
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.status_code == 200
    body = r.json()
    assert body["token"] == GOLDEN_TOKEN
    assert body["guardian_qrs"] == []
    assert body["guardian_lookup"] == "unavailable"


def test_guardian_lookup_not_called_when_signer_does_not_own_address(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    _signer(monkeypatch, email="someone-else@example.com")
    called = []
    monkeypatch.setattr(
        dao_module.qr_codes_sheet, "qrs_for_guardian_email", lambda e: called.append(e) or []
    )
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert r.status_code == 403
    assert called == []


def test_response_never_contains_the_guardian_email(monkeypatch):
    _ok_env(monkeypatch)
    monkeypatch.setattr(
        dao_module.qr_codes_sheet, "qrs_for_guardian_email", lambda e: ["QR_A"]
    )
    r = client.post("/dao/my-trees-hash", json={"text": _signed_text(GOLDEN_EMAIL)})
    assert GOLDEN_EMAIL not in r.text
