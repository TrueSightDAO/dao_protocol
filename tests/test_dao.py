"""Tests for POST /dao/submit_contribution (PR5b/PR5c). verify/sheets/dispatch mocked.

Note: there is no general "duplicate signature" rejection in the route. Intake
uniqueness is enforced by ``telegram_raw_log._row_present`` (read-back guard) and
per-event dedup lives in the event handlers -- notably the SALES EVENT QR dedup via
``qr_code_sales.already_recorded`` -> 409. A ``truesight_dao_client.server.dedup``
module was imported here but has never existed in this repo (verified: no add/delete
commit for a dedup module in history, and production code never references
``is_duplicate``), so the import is removed rather than resurrecting dead code.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from truesight_dao_client.server import dispatch
from truesight_dao_client.server.crypto import verify
from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.sheets import telegram_raw_log

client = TestClient(create_app())

SIGNED = (
    "[SALES EVENT]\nItem: QR123\n--------\n"
    "My Digital Signature: PUBKEY\nRequest Transaction ID: SIG123=="
)


@pytest.fixture(autouse=True)
def _stub_sheets_and_dispatch(monkeypatch):
    calls = {"logged": [], "dispatched": []}
    monkeypatch.setattr(
        telegram_raw_log,
        "add_record",
        lambda text, **k: (
            calls["logged"].append((text, k.get("signature_verification"))) or True
        ),
    )
    monkeypatch.setattr(
        dispatch, "dispatch_event", lambda text: calls["dispatched"].append(text)
    )
    return calls


def test_get_not_allowed():
    assert client.get("/dao/submit_contribution").status_code == 405


def test_no_signature_format_logs_no_dispatch(_stub_sheets_and_dispatch):
    r = client.post(
        "/dao/submit_contribution", data={"text": "just a note, no markers"}
    )
    assert r.status_code == 200
    assert r.json()["signature_verification"] == "no_signature_format"
    assert len(_stub_sheets_and_dispatch["logged"]) == 1  # always logs
    assert _stub_sheets_and_dispatch["dispatched"] == []  # no dispatch


def test_valid_signature_logs_and_dispatches(monkeypatch, _stub_sheets_and_dispatch):
    monkeypatch.setattr(verify, "verify", lambda t: {"success": True, "message": "ok"})
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.status_code == 200
    body = r.json()
    assert body["signature_verification"] == "success"
    # The route returns fileUploadedToGithub (no `googleSheetLogged` key has ever been
    # part of this payload); the chat-log write is asserted via the stub below.
    assert body["fileUploadedToGithub"] is False
    assert _stub_sheets_and_dispatch["logged"][0][1] == "success"
    assert _stub_sheets_and_dispatch["dispatched"] == [SIGNED]  # dispatched on success


def test_failed_signature_logs_no_dispatch(monkeypatch, _stub_sheets_and_dispatch):
    monkeypatch.setattr(
        verify, "verify", lambda t: {"success": False, "message": "bad"}
    )
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.json()["signature_verification"] == "failed"
    assert _stub_sheets_and_dispatch["dispatched"] == []


SIGNED_SALE = (
    "[SALES EVENT]\n- Item: Ceremonial Cacao 250g\n- QR Code: QR123\n--------\n"
    "My Digital Signature: PUBKEY\nRequest Transaction ID: SIG123=="
)


def test_duplicate_sales_qr_is_409(monkeypatch, _stub_sheets_and_dispatch):
    """The dedup the route actually implements: a QR already on QR Code Sales -> 409.

    (Replaces an older test of a general ``dedup.is_duplicate`` rejection that the
    route has never had.)
    """
    from truesight_dao_client.server.sheets import qr_code_sales

    monkeypatch.setattr(verify, "verify", lambda t: {"success": True})
    monkeypatch.setattr(qr_code_sales, "already_recorded", lambda qr: True)
    r = client.post("/dao/submit_contribution", data={"text": SIGNED_SALE})
    assert r.status_code == 409
    assert "already has a sales record" in r.json()["error"]
    assert _stub_sheets_and_dispatch["dispatched"] == []  # rejected before dispatch
    assert _stub_sheets_and_dispatch["logged"] == []  # and before logging


def test_sales_qr_not_yet_recorded_proceeds(monkeypatch, _stub_sheets_and_dispatch):
    """Counterpart: a fresh QR is not blocked, and dispatches normally."""
    from truesight_dao_client.server.sheets import qr_code_sales

    monkeypatch.setattr(verify, "verify", lambda t: {"success": True})
    monkeypatch.setattr(qr_code_sales, "already_recorded", lambda qr: False)
    r = client.post("/dao/submit_contribution", data={"text": SIGNED_SALE})
    assert r.status_code == 200
    assert _stub_sheets_and_dispatch["dispatched"] == [SIGNED_SALE]


def test_verify_error_is_recorded(monkeypatch, _stub_sheets_and_dispatch):
    def boom(t):
        raise verify.VerificationError("bad key")

    monkeypatch.setattr(verify, "verify", boom)
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.json()["signature_verification"] == "error"
    assert _stub_sheets_and_dispatch["dispatched"] == []
