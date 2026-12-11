"""Tests for KAN-236 My Trees token endpoint (POST /dao/my-trees-hash).

The token MUST be byte-identical to lineage-assets' build_trees_index.py, otherwise the
endpoint hands out paths that match no cache file -- so the golden vector is pinned here.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from truesight_dao_client.server.crypto import blind_index
from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.routes import dao as dao_module

client = TestClient(create_app())

GOLDEN_EMAIL = "buyer@example.com"
GOLDEN_PEPPER = "test-pepper"
GOLDEN_TOKEN = "38167d1f1b4a4cf5"


def _use_pepper(monkeypatch, pepper: str) -> None:
    monkeypatch.setattr(
        dao_module,
        "get_settings",
        lambda: SimpleNamespace(owner_email_pepper=pepper),
    )


# ---- blind index math ----------------------------------------------------------


def test_blind_index_golden_vector():
    assert (
        blind_index.compute_owner_email_hash(GOLDEN_EMAIL, GOLDEN_PEPPER)
        == GOLDEN_TOKEN
    )


def test_blind_index_case_and_whitespace_insensitive():
    canon = blind_index.compute_owner_email_hash(GOLDEN_EMAIL, GOLDEN_PEPPER)
    assert (
        blind_index.compute_owner_email_hash("  BUYER@Example.COM  ", GOLDEN_PEPPER)
        == canon
    )


def test_blind_index_different_pepper_differs():
    assert blind_index.compute_owner_email_hash(GOLDEN_EMAIL, "other") != GOLDEN_TOKEN


def test_blind_index_fails_closed_without_pepper():
    assert blind_index.compute_owner_email_hash(GOLDEN_EMAIL, "") is None
    assert blind_index.compute_owner_email_hash(GOLDEN_EMAIL, None) is None


def test_blind_index_empty_email_is_none():
    assert blind_index.compute_owner_email_hash("   ", GOLDEN_PEPPER) is None


# ---- endpoint ------------------------------------------------------------------


def test_endpoint_returns_golden_token_json(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    r = client.post("/dao/my-trees-hash", json={"email": GOLDEN_EMAIL})
    assert r.status_code == 200
    assert r.json()["token"] == GOLDEN_TOKEN
    assert r.json()["cache_path"] == f"trees/{GOLDEN_TOKEN}.json"


def test_endpoint_accepts_form_body(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    r = client.post("/dao/my-trees-hash", data={"email": GOLDEN_EMAIL})
    assert r.status_code == 200
    assert r.json()["token"] == GOLDEN_TOKEN


def test_endpoint_normalises_email(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    r = client.post("/dao/my-trees-hash", json={"email": "  BUYER@Example.COM  "})
    assert r.json()["token"] == GOLDEN_TOKEN


def test_endpoint_cors_header_present(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    r = client.post("/dao/my-trees-hash", json={"email": GOLDEN_EMAIL})
    assert r.headers.get("access-control-allow-origin") == "*"


def test_endpoint_fails_closed_without_pepper(monkeypatch):
    _use_pepper(monkeypatch, "")
    r = client.post("/dao/my-trees-hash", json={"email": GOLDEN_EMAIL})
    assert r.status_code == 503
    assert "token" not in r.json()


def test_endpoint_rejects_missing_email(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    r = client.post("/dao/my-trees-hash", json={})
    assert r.status_code == 400


def test_endpoint_rejects_non_email(monkeypatch):
    _use_pepper(monkeypatch, GOLDEN_PEPPER)
    r = client.post("/dao/my-trees-hash", json={"email": "not-an-email"})
    assert r.status_code == 400
