#!/usr/bin/env python3
"""KAN-311: the QR-code-update guardian override must be authorised ONLY by the
signature-verified submitter, never by the '- Guardian Override Signer:' text line.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from truesight_dao_client.server.native import qr_code_update as m

NOW = datetime(2026, 1, 21, 12, 0, tzinfo=timezone.utc)
QR = "2024OSCAR_20260121_12"

HEADERS = ["QR Code"] + [f"h{i}" for i in range(1, 38)]
HEADERS[11] = "Owner Email"  # col L
HEADERS[12] = "Tree Guardian Name"  # col M
HEADERS[13] = "Tree Guardian Email"  # col N


def _row(owner="alice@example.com", guardian="Bob", guardian_email="bob@example.com"):
    row = [""] * 38
    row[0] = QR
    row[11] = owner
    row[12] = guardian
    row[13] = guardian_email
    return row


def _fake_sheets(monkeypatch, rows):
    calls = {"get_values": [], "batch_update": []}

    def get_values(spreadsheet_id, range_a1):
        calls["get_values"].append((spreadsheet_id, range_a1))
        return [list(HEADERS)] + [list(r) for r in rows]

    def batch_update(spreadsheet_id, data):
        calls["batch_update"].append((spreadsheet_id, data))

    monkeypatch.setattr(m.sheets, "get_values", get_values)
    monkeypatch.setattr(m.sheets, "batch_update", batch_update)
    return calls


def _text(*lines):
    return "[QR CODE UPDATE EVENT]\n" + "\n".join(lines)


# --- the reported vulnerability -------------------------------------------------


def test_text_named_admin_is_refused_for_an_ordinary_verified_signer(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    update = m.parse(
        _text(
            f"- QR Code: {QR}",
            "- Tree Guardian Name: Mallory Attacker",
            "- Guardian Override Signer: admin@truesight.me",
        )
    )
    assert update.override_signer == "admin@truesight.me"
    plan = m.build_plan(update, NOW, verified_signer="mallory@example.com")
    assert plan.refused, "the text-only override must not be honoured"
    assert "Tree Guardian Name" in plan.refused[0]
    assert plan.cells == {}
    assert plan.outcome == "no updates made"
    # the text signer is preserved for audit only
    assert plan.override_text_ignored == "admin@truesight.me"


def test_verified_admin_signer_may_override(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    update = m.parse(
        _text(
            f"- QR Code: {QR}",
            "- Tree Guardian Name: Carol Owner",
            "- Guardian Override Signer: admin@truesight.me",
        )
    )
    plan = m.build_plan(update, NOW, verified_signer="ADMIN@truesight.me")
    assert plan.refused == []
    assert plan.cells["M2"] == "Carol Owner"
    assert plan.outcome == "updated"
    assert plan.tracking["Guardian Name Updated"] == "Carol Owner"


def test_verified_governor_signer_may_override(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    monkeypatch.setattr(m, "GOVERNOR_EMAILS", frozenset({"gary@truesight.me"}))
    update = m.parse(_text(f"- QR Code: {QR}", "- Tree Guardian Email: gary@truesight.me"))
    plan = m.build_plan(update, NOW, verified_signer="gary@truesight.me")
    assert plan.refused == []
    assert plan.cells["N2"] == "gary@truesight.me"


def test_absent_verified_signer_is_refused(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    update = m.parse(
        _text(
            f"- QR Code: {QR}",
            "- Tree Guardian Name: Carol Owner",
            "- Guardian Override Signer: admin@truesight.me",
        )
    )
    # no verified signer supplied at all -> fail closed
    plan = m.build_plan(update, NOW)
    assert any("Tree Guardian Name" in r for r in plan.refused)
    assert plan.cells == {}


# --- New Email (Owner Email, col L) is gated by the same rule -------------------


def test_new_email_overwriting_an_existing_owner_needs_a_verified_admin(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    text = _text(f"- QR Code: {QR}", "- New Email: attacker@example.com")

    refused = m.build_plan(m.parse(text), NOW, verified_signer="mallory@example.com")
    assert any(r.startswith("Owner Email") for r in refused.refused)
    assert refused.cells == {}

    allowed = m.build_plan(m.parse(text), NOW, verified_signer="sophia@truesight.me")
    assert allowed.refused == []
    assert allowed.cells["L2"] == "attacker@example.com"


def test_new_email_on_an_unowned_row_needs_no_override(monkeypatch):
    _fake_sheets(monkeypatch, [_row(owner="", guardian="", guardian_email="")])
    plan = m.build_plan(
        m.parse(_text(f"- QR Code: {QR}", "- New Email: newowner@example.com")),
        NOW,
        verified_signer="mallory@example.com",
    )
    assert plan.refused == []
    assert plan.cells["L2"] == "newowner@example.com"


# --- helpers -------------------------------------------------------------------


def test_ctx_verified_signer_reads_the_signature_verified_email():
    assert (
        m._ctx_verified_signer(SimpleNamespace(submitter_email=" admin@truesight.me "))
        == "admin@truesight.me"
    )
    assert m._ctx_verified_signer(SimpleNamespace(submitter="x@y.zz")) == "x@y.zz"
    assert m._ctx_verified_signer(SimpleNamespace(submitter_email=None, verified_email="")) is None
    assert m._ctx_verified_signer(SimpleNamespace(submitter_email="   ")) is None
    assert m._ctx_verified_signer(SimpleNamespace()) is None


def test_normalize_email_and_governor_roster_parsing():
    assert m.normalize_email(None) == ""
    assert m.normalize_email("  Admin@Truesight.ME ") == "admin@truesight.me"
    assert m._parse_governor_emails("") == frozenset()
    assert m._parse_governor_emails(" A@x.io , ,b@Y.io ") == frozenset({"a@x.io", "b@y.io"})


def test_is_authorized_override_signer():
    assert m.is_authorized_override_signer("admin@truesight.me") is True
    assert m.is_authorized_override_signer("sophia@truesight.me") is True
    assert m.is_authorized_override_signer("ordinary@example.com") is False
    assert m.is_authorized_override_signer(None) is False
