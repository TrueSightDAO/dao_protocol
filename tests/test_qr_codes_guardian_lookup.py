"""KAN-299: ``qr_codes.qrs_for_guardian_email`` -- exact, case-insensitive AJ match."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.sheets import base, qr_codes
from tests.test_qr_codes_columns import LIVE_HEADER

AJ = LIVE_HEADER.index("Tree Guardian Email")


def _row(qr: str, guardian_email: str = "") -> list:
    row = [""] * len(LIVE_HEADER)
    row[0] = qr
    row[3] = "ASSIGNED_TO_TREE"
    row[AJ] = guardian_email
    return row


@pytest.fixture
def sheet(monkeypatch):
    data: dict = {"rows": None, "raise": False}

    def fake_get_values(*args, **kwargs):
        if data["raise"]:
            raise RuntimeError("boom")
        return data["rows"]

    monkeypatch.setattr(base, "get_values", fake_get_values)
    monkeypatch.setattr(qr_codes, "_key", lambda: "unused.json")
    return data


def test_exact_case_insensitive_match(sheet):
    sheet["rows"] = [
        LIVE_HEADER,
        _row("QR_1", " Guardian@Example.com "),
        _row("QR_2", "other@example.com"),
        _row("QR_3", "guardian@example.com"),
        _row("QR_4", ""),
    ]
    assert qr_codes.qrs_for_guardian_email("GUARDIAN@example.com") == ["QR_1", "QR_3"]


def test_no_substring_match(sheet):
    sheet["rows"] = [LIVE_HEADER, _row("QR_1", "joann@example.com")]
    assert qr_codes.qrs_for_guardian_email("ann@example.com") == []


def test_gmail_dots_are_significant(sheet):
    sheet["rows"] = [LIVE_HEADER, _row("QR_1", "first.last@gmail.com")]
    assert qr_codes.qrs_for_guardian_email("firstlast@gmail.com") == []


def test_skips_blank_rows_and_rows_without_qr(sheet):
    sheet["rows"] = [LIVE_HEADER, [], _row("", "g@example.com"), _row("QR_9", "g@example.com")]
    assert qr_codes.qrs_for_guardian_email("g@example.com") == ["QR_9"]


def test_blank_email_returns_empty_without_reading(sheet):
    sheet["raise"] = True  # would fail if the sheet were read
    assert qr_codes.qrs_for_guardian_email("   ") == []
    assert qr_codes.qrs_for_guardian_email(None) == []  # type: ignore[arg-type]


def test_read_error_returns_none(sheet):
    sheet["raise"] = True
    assert qr_codes.qrs_for_guardian_email("g@example.com") is None


def test_empty_sheet_returns_none(sheet):
    sheet["rows"] = []
    assert qr_codes.qrs_for_guardian_email("g@example.com") is None


def test_unresolvable_header_returns_none(sheet):
    sheet["rows"] = [["nothing", "useful"], _row("QR_1", "g@example.com")]
    assert qr_codes.qrs_for_guardian_email("g@example.com") is None


def test_sheet_without_guardian_column_returns_none(sheet):
    header = LIVE_HEADER[:AJ]  # an older tab with no Tree Guardian Email column
    sheet["rows"] = [header, _row("QR_1")[:AJ]]
    assert qr_codes.qrs_for_guardian_email("g@example.com") is None
