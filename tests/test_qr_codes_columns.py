"""Tests for the Agroverse QR codes adapter's column resolution.

Regression guard: the adapter used hard-coded 1-based positions written against a
22-column layout. The tab now has 31 columns, so `COL_OWNER = 19` pointed at
`Product Image` (S) while the owner's email lives in `Owner Email` (L), and the
`A:V` read range could not see `Tree Guardian Name` (AD) at all.

The fixture below is the LIVE header row, captured verbatim from the sheet. Anyone
who adds/moves a column will break these tests on purpose -- resolve by label.
"""

from __future__ import annotations

import pytest

from truesight_dao_client.server.sheets import base, qr_codes

# Verbatim header row, columns A..AE (31 columns), captured from the live tab.
LIVE_HEADER = [
    "qr_code",
    "landing_page",
    "ledger",
    "status",
    "farm name",
    "state",
    "country",
    "Year",
    "Currency",
    "QR code creation date (YYYYMMDD)",
    "QR code location",
    "Owner Email",
    "Onboarding Email \nSent Date",
    "Tree Planting Date\n(YYYYMMDD)",
    "Latitude",
    "Longitude",
    "Planting Video URL",
    "Tree Seedling Photo URL",
    "Product Image",
    "Price",
    "Manager \nName",
    "Ledger Name",
    "Review Email \nSent Date",
    "Review Click Through Date",
    "Review Submit Date",
    "Stripe Session ID",
    "Sold Date",
    "Tree Planted Notification Sent Date",
    "Linked Plot ID",
    "Tree Guardian Name",
    "Tree ID",
]


def test_live_header_is_31_columns():
    assert len(LIVE_HEADER) == 31


def test_resolve_columns_maps_every_field_to_the_real_column():
    cols = qr_codes.resolve_columns(LIVE_HEADER)
    assert cols == {
        "qr_code": 1,  # A
        "status": 4,  # D
        "currency": 9,  # I
        "owner_email": 12,  # L
        "manager_name": 21,  # U
        "ledger_name": 22,  # V
        "price": 20,  # T
        "farm": 5,  # E
        "year": 8,  # H
        "guardian_name": 30,  # AD
    }


def test_owner_email_is_L_not_the_old_positional_19():
    """The exact defect: 19 is Product Image, not Owner Email."""
    cols = qr_codes.resolve_columns(LIVE_HEADER)
    assert cols["owner_email"] == 12
    assert LIVE_HEADER[cols["owner_email"] - 1] == "Owner Email"
    assert LIVE_HEADER[19 - 1] == "Product Image"  # what COL_OWNER=19 really read


def test_guardian_name_is_AD_and_within_the_read_range():
    cols = qr_codes.resolve_columns(LIVE_HEADER)
    assert cols["guardian_name"] == 30
    assert LIVE_HEADER[cols["guardian_name"] - 1] == "Tree Guardian Name"
    # A:V (22) could never reach column 30 -- the range must cover AD.
    assert qr_codes.READ_RANGE == "A:AE"


def test_header_newlines_and_case_are_normalised():
    cols = qr_codes.resolve_columns(LIVE_HEADER)
    # 'Manager \nName' and 'Tree Planting Date\n(YYYYMMDD)' both carry newlines.
    assert cols["manager_name"] == 21


def test_missing_required_column_raises():
    broken = [h for h in LIVE_HEADER if h != "Owner Email"]
    with pytest.raises(ValueError, match="owner_email"):
        qr_codes.resolve_columns(broken)


def test_missing_guardian_column_is_tolerated():
    """Old sheets legitimately lack AD; the rest must still work."""
    broken = [h for h in LIVE_HEADER if h != "Tree Guardian Name"]
    cols = qr_codes.resolve_columns(broken)
    assert "guardian_name" not in cols
    assert cols["owner_email"] == 12


def test_ambiguous_duplicate_label_raises():
    dup = LIVE_HEADER + ["Owner Email"]
    with pytest.raises(ValueError, match="ambiguous"):
        qr_codes.resolve_columns(dup)


# ---- query() behaviour against the real header --------------------------------


def _row(**over):
    """Build a full-width data row matching LIVE_HEADER."""
    values = {
        "qr_code": "",
        "landing_page": "",
        "ledger": "",
        "status": "",
        "farm name": "",
        "state": "",
        "country": "",
        "Year": "",
        "Currency": "",
        "QR code creation date (YYYYMMDD)": "",
        "QR code location": "",
        "Owner Email": "",
        "Onboarding Email \nSent Date": "",
        "Tree Planting Date\n(YYYYMMDD)": "",
        "Latitude": "",
        "Longitude": "",
        "Planting Video URL": "",
        "Tree Seedling Photo URL": "",
        "Product Image": "",
        "Price": "",
        "Manager \nName": "",
        "Ledger Name": "",
        "Review Email \nSent Date": "",
        "Review Click Through Date": "",
        "Review Submit Date": "",
        "Stripe Session ID": "",
        "Sold Date": "",
        "Tree Planted Notification Sent Date": "",
        "Linked Plot ID": "",
        "Tree Guardian Name": "",
        "Tree ID": "",
    }
    values.update(over)
    return [values[h] for h in LIVE_HEADER]


@pytest.fixture
def fake_sheet(monkeypatch):
    rows_holder = {"rows": []}

    def fake_get_values(spreadsheet_id, a1_range, key_path=None):
        return rows_holder["rows"]

    monkeypatch.setattr(base, "get_values", fake_get_values)
    monkeypatch.setattr(qr_codes, "_key", lambda: None)
    return rows_holder


def test_query_owner_filter_does_not_match_product_image_url(fake_sheet):
    """The old bug: owner filter substring-matched the Product Image URL."""
    fake_sheet["rows"] = [
        LIVE_HEADER,
        _row(
            **{
                "qr_code": "QR1",
                "Owner Email": "buyer@example.com",
                "Product Image": "https://cdn.example.com/buyer@example.com.png",
            }
        ),
        _row(
            **{
                "qr_code": "QR2",
                "Owner Email": "someoneelse@example.com",
                "Product Image": "https://cdn.example.com/x.png",
            }
        ),
    ]
    res = qr_codes.query(owner="buyer@example.com")
    assert [r["qr_code"] for r in res] == ["QR1"]
    assert res[0]["owner"] == "buyer@example.com"


def test_query_surfaces_guardian_name(fake_sheet):
    fake_sheet["rows"] = [
        LIVE_HEADER,
        _row(
            **{
                "qr_code": "QR1",
                "Owner Email": "buyer@example.com",
                "Tree Guardian Name": "Gary Teh",
            }
        ),
    ]
    res = qr_codes.query()
    assert res[0]["guardian_name"] == "Gary Teh"


def test_query_reports_source_row_of_the_actual_row_not_the_result_ordinal(fake_sheet):
    """With a filter that skips rows, an ordinal mislabels provenance."""
    fake_sheet["rows"] = [
        LIVE_HEADER,
        _row(**{"qr_code": "SKIPPED", "Manager \nName": "someone else"}),
        _row(**{"qr_code": "KEPT", "Manager \nName": "Gary Teh"}),
    ]
    res = qr_codes.query(manager="gary teh")
    assert [r["qr_code"] for r in res] == ["KEPT"]
    assert res[0]["source_row"] == 3  # header=1, skipped=2, kept=3


def test_query_fails_closed_when_a_required_column_is_missing(fake_sheet):
    fake_sheet["rows"] = [[h for h in LIVE_HEADER if h != "Owner Email"]]
    res = qr_codes.query(owner="buyer@example.com")
    assert len(res) == 1 and "error" in res[0]
    assert "owner_email" in res[0]["error"]
    # Never silently return rows when the owner column cannot be identified.
    assert all("qr_code" not in r for r in res)
