"""[KAN-306] native ``assetVerify`` (Edgar GET) -- parity with the Apps Script.

Every expectation is lifted from tokenomics
``google_app_scripts/1rLl94jQ9tDYdRvudnP0prPY5SEjvM07R4gPs6-vRyZEpSJhUqbiE3CZY/web_app.js``.
The sheet layer is a fake holding the four ranges the endpoint reads, so the tests assert
the exact cells written (the column-C timestamp) and the exact JSON body.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from truesight_dao_client.server.native import asset_verify as av
from truesight_dao_client.server.routes import asset_verify as route

SIG = "MIICIjANBgkqhkiG9w0BAQEFAAOCAg8AMI-test-signature"
STAMP = "20261221 09:08:07"


def contact_row(name: str, signature: str) -> list:
    row = [""] * 18
    row[av.CONTACT_NAME_COL] = name
    row[av.CONTACT_SIGNATURE_COL] = signature
    return row


def sig_row(name: str, signature: str, status: str) -> list:
    row = [""] * 5
    row[av.SIG_NAME_COL] = name
    row[av.SIG_STATUS_COL] = status
    row[av.SIG_SIGNATURE_COL] = signature
    return row


def voting_row(name: str, rights) -> list:
    row = [""] * 8
    row[av.VOTING_NAME_COL] = name
    row[av.VOTING_RIGHTS_COL] = rights
    return row


class FakeLedger:
    """Stands in for the Main Ledger: four reads, one write (column C)."""

    def __init__(self, contact, signatures, voting, e1=""):
        self.tabs = {
            av.CONTACT_TAB: [["contributor_name"] + [""] * 17] + list(contact),
            av.SIGNATURES_TAB: [["name", "b", "last_seen", "status", "signature"]]
            + list(signatures),
            av.VOTING_TAB: [[""] * 8] + list(voting),
        }
        self.e1 = e1
        self.writes: list = []
        self.empty_e1 = False

    def get_values(self, spreadsheet_id, a1_range, key_path=None, value_render_option=None, **_kw):
        assert spreadsheet_id == av.MAIN_LEDGER_ID
        assert key_path is None
        # GAS reads these cells with Range.getValue(), which returns the RAW value. The Sheets
        # API default (FORMATTED_VALUE) returns the cell's displayed text, which truncates a
        # 2dp-formatted voting rights / circulating supply cell. Every read must ask for raw.
        assert value_render_option == av.UNFORMATTED
        if f"'{av.LEDGER_TAB}'!E1" in a1_range:
            return [] if self.empty_e1 else [[self.e1]]
        for tab, rows in self.tabs.items():
            if f"'{tab}'!" in a1_range:
                return rows
        raise AssertionError(f"unexpected range: {a1_range}")

    def update_cell(self, spreadsheet_id, a1_range, value, key_path=None):
        assert spreadsheet_id == av.MAIN_LEDGER_ID
        assert key_path is None
        self.writes.append((a1_range, value))
        return {"updatedCells": 1}


@pytest.fixture
def ledger(monkeypatch):
    """Install a fake Main Ledger; returns it so a test can assert the writes."""

    def _install(**kwargs) -> FakeLedger:
        fake = FakeLedger(**kwargs)
        monkeypatch.setattr(av.sheets, "get_values", fake.get_values)
        monkeypatch.setattr(av.sheets, "update_cell", fake.update_cell)
        return fake

    return _install


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(route.router)
    return TestClient(app, raise_server_exceptions=False)


# --- error branches before any sheet read -------------------------------------------------


def test_missing_signature_short_circuits_before_any_sheet_read(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("ledger must not be read without a signature")

    monkeypatch.setattr(av.sheets, "get_values", boom)
    assert av.respond_for_signature(None, False) == {"error": av.MISSING_SIGNATURE_ERROR}
    assert av.respond_for_signature("", True) == {"error": av.MISSING_SIGNATURE_ERROR}


# --- findContributorBySignature -----------------------------------------------------------


def test_contact_sheet_match_returns_name_and_does_not_stamp(ledger):
    fake = ledger(contact=[contact_row("Gary Teh", SIG)], signatures=[], voting=[])
    assert av.respond_for_signature(SIG, False) == {"contributor_name": "Gary Teh"}
    assert fake.writes == []


def test_contact_match_is_column_r_only(ledger):
    """GAS compares ``contactData[i][17]``; the same value elsewhere must not match."""
    row = contact_row("Wrong Column", "")
    row[3] = SIG
    ledger(contact=[row], signatures=[], voting=[])
    assert av.respond_for_signature(SIG, False) == {"error": av.NOT_FOUND_ERROR}


def test_digital_signature_active_match_stamps_column_c(ledger, monkeypatch):
    monkeypatch.setattr(av, "timestamp_now", lambda: STAMP)
    fake = ledger(contact=[], signatures=[sig_row("Sophia", SIG, "ACTIVE")], voting=[])
    assert av.respond_for_signature(SIG, False) == {"contributor_name": "Sophia"}
    assert fake.writes == [(f"'{av.SIGNATURES_TAB}'!C2", STAMP)]


def test_digital_signature_inactive_still_stamps_then_errors(ledger, monkeypatch):
    """The timestamp is written regardless of status, THEN the status is checked."""
    monkeypatch.setattr(av, "timestamp_now", lambda: STAMP)
    fake = ledger(contact=[], signatures=[sig_row("Old", SIG, "REVOKED")], voting=[])
    assert av.respond_for_signature(SIG, False) == {"error": av.NOT_ACTIVE_ERROR}
    assert fake.writes == [(f"'{av.SIGNATURES_TAB}'!C2", STAMP)]


def test_contact_sheet_wins_over_digital_signatures(ledger, monkeypatch):
    monkeypatch.setattr(av, "timestamp_now", lambda: STAMP)
    fake = ledger(
        contact=[contact_row("From Contact", SIG)],
        signatures=[sig_row("From Signatures", SIG, "ACTIVE")],
        voting=[],
    )
    assert av.respond_for_signature(SIG, False) == {"contributor_name": "From Contact"}
    assert fake.writes == []


def test_not_found_error(ledger):
    ledger(
        contact=[contact_row("Someone", "other-sig")],
        signatures=[sig_row("Someone", "other-sig", "ACTIVE")],
        voting=[],
    )
    assert av.respond_for_signature(SIG, False) == {"error": av.NOT_FOUND_ERROR}


def test_short_rows_never_raise(ledger):
    """Rows shorter than the column under test read as undefined in JS, not a crash."""
    ledger(contact=[[], ["short"]], signatures=[[], ["short"]], voting=[[]])
    assert av.respond_for_signature(SIG, False) == {"error": av.NOT_FOUND_ERROR}


def test_header_row_is_never_matched(ledger):
    """GAS loops from i = 1, so a signature sitting in the header is ignored."""
    fake = ledger(contact=[], signatures=[], voting=[])
    fake.tabs[av.CONTACT_TAB][0] = contact_row("Header Trap", SIG)
    assert av.respond_for_signature(SIG, False) == {"error": av.NOT_FOUND_ERROR}


# --- the full=true block ------------------------------------------------------------------


def test_full_response_shape(ledger):
    ledger(
        contact=[contact_row("Gary Teh", SIG)],
        signatures=[],
        voting=[voting_row("Gary Teh", 123.456789)],
        e1=1000,
    )
    out = av.respond_for_signature(
        SIG, True, holdings=av.Holdings(1000.0, 500.0, 2500.0, 12.3456789)
    )
    assert out == {
        "contributor_name": "Gary Teh",
        "voting_rights": 123.456789,
        "voting_rights_circulated": 1000,
        "total_assets": 4000.0,
        "asset_per_circulated_voting_right": 4.0,
        "usd_provisions_for_cash_out": 12.34568,
    }


def test_per_share_divides_the_unrounded_total(ledger):
    """total_assets is rounded for output only; the quotient uses the raw sum."""
    ledger(
        contact=[contact_row("A", SIG)],
        signatures=[],
        voting=[voting_row("A", 1)],
        e1=2,
    )
    out = av.respond_for_signature(SIG, True, holdings=av.Holdings(2.000005, 0.0, 0.0, 0.0))
    assert out["total_assets"] == 2.00001
    assert out["asset_per_circulated_voting_right"] == 1.0  # 2.000005/2, not 2.00001/2


def test_full_without_a_voting_row_errors(ledger):
    ledger(
        contact=[contact_row("A", SIG)],
        signatures=[],
        voting=[voting_row("Someone Else", 5)],
        e1=10,
    )
    assert av.respond_for_signature(SIG, True, holdings=av.Holdings(1, 1, 1, 1)) == {
        "error": av.NO_VOTING_ERROR
    }


def test_blank_voting_rights_cell_counts_as_found(ledger):
    """JS compares ``=== null``, so an empty cell is a FOUND value, not a miss."""
    ledger(
        contact=[contact_row("A", SIG)],
        signatures=[],
        voting=[voting_row("A", "")],
        e1=10,
    )
    out = av.respond_for_signature(SIG, True, holdings=av.Holdings(1, 1, 1, 1))
    assert out["voting_rights"] == ""
    assert "error" not in out


def test_zero_circulated_guards_the_division(ledger):
    ledger(
        contact=[contact_row("A", SIG)],
        signatures=[],
        voting=[voting_row("A", 1)],
        e1=0,
    )
    out = av.respond_for_signature(SIG, True, holdings=av.Holdings(1, 1, 1, 1))
    assert out["asset_per_circulated_voting_right"] == 0.0


@pytest.mark.parametrize("circulated", ["", None])
def test_blank_circulated_also_guards_the_division(ledger, circulated):
    ledger(
        contact=[contact_row("A", SIG)],
        signatures=[],
        voting=[voting_row("A", 1)],
        e1=circulated,
    )
    out = av.respond_for_signature(SIG, True, holdings=av.Holdings(1, 1, 1, 1))
    assert out["asset_per_circulated_voting_right"] == 0.0
    assert out["voting_rights_circulated"] == circulated


def test_formatted_text_cells_are_emitted_as_js_numbers(ledger):
    """The Sheets API returns the cell's FORMATTED TEXT; GAS's getValue() returns a JS number.

    Regression: with a string circulating supply (column E1 of ``Ledger history``) the
    endpoint 500'd with ``unsupported operand type(s) for /: 'float' and 'str'``, and would
    have emitted both numbers as JSON *strings* rather than the numbers GAS sends.
    """
    ledger(
        contact=[contact_row("Gary Teh", SIG)],
        signatures=[],
        voting=[voting_row("Gary Teh", "1040396.3553048001")],
        e1="2502899.252149198",
    )
    out = av.respond_for_signature(SIG, True, holdings=av.Holdings(1000.0, 0.0, 0.0, 0.0))
    assert out["voting_rights"] == 1040396.3553048001
    assert out["voting_rights_circulated"] == 2502899.252149198
    assert isinstance(out["voting_rights"], float)
    assert isinstance(out["voting_rights_circulated"], float)
    assert out["asset_per_circulated_voting_right"] == 0.0004  # 1000 / 2502899.252149198


def test_formatted_text_with_thousands_separators_still_parses(ledger):
    ledger(
        contact=[contact_row("A", SIG)],
        signatures=[],
        voting=[voting_row("A", "1,040,396.36")],
        e1="2,502,899.25",
    )
    out = av.respond_for_signature(SIG, True, holdings=av.Holdings(1000.0, 0.0, 0.0, 0.0))
    assert out["voting_rights"] == 1040396.36
    assert out["voting_rights_circulated"] == 2502899.25


def test_full_without_injected_holdings_uses_default_holdings(ledger, monkeypatch):
    from truesight_dao_client.server.native import asset_verify_providers as providers

    ledger(
        contact=[contact_row("A", SIG)],
        signatures=[],
        voting=[voting_row("A", 1)],
        e1=10,
    )
    monkeypatch.setattr(providers, "load_holdings", lambda: av.Holdings(1.0, 2.0, 3.0, 4.0))
    out = av.respond_for_signature(SIG, True)
    assert out["total_assets"] == 6.0
    assert out["usd_provisions_for_cash_out"] == 4.0


def test_default_holdings_delegates_to_the_four_providers(monkeypatch):
    from truesight_dao_client.server.native import asset_verify_providers as providers

    monkeypatch.setattr(providers, "load_holdings", lambda: av.Holdings(1, 2, 3, 4))
    assert av.default_holdings() == av.Holdings(1, 2, 3, 4)


def test_to_fixed5_is_half_up_not_bankers_rounding():
    assert av._to_fixed5(2.000005) == 2.00001
    assert av._to_fixed5(0.000004) == 0.0


# --- ledger read --------------------------------------------------------------------------


def test_read_ledger_reads_the_four_ranges(ledger):
    ledger(contact=[], signatures=[], voting=[], e1=42)
    rows = av.read_ledger()
    assert rows.voting_rights_circulated == 42
    assert len(rows.contact_rows) == 1  # header only
    assert len(rows.signature_rows) == 1
    assert len(rows.voting_rows) == 1


def test_read_ledger_with_an_empty_e1_response(ledger):
    fake = ledger(contact=[], signatures=[], voting=[])
    fake.empty_e1 = True
    assert av.read_ledger().voting_rights_circulated == ""


def test_timestamp_now_matches_the_gas_format():
    import re

    assert re.fullmatch(r"\d{8} \d{2}:\d{2}:\d{2}", av.timestamp_now())


# --- the HTTP route ----------------------------------------------------------------------


def test_route_signature_only(ledger, client):
    ledger(contact=[contact_row("Gary Teh", SIG)], signatures=[], voting=[])
    response = client.get("/dao/asset-verify", params={"signature": SIG})
    assert response.status_code == 200
    assert response.json() == {"contributor_name": "Gary Teh"}


def test_route_full_must_be_the_exact_string_true(ledger, client):
    """GAS does ``e.parameter.full === 'true'`` -- full=1 is NOT a full response."""
    ledger(
        contact=[contact_row("Gary Teh", SIG)],
        signatures=[],
        voting=[voting_row("Gary Teh", 7)],
        e1=1,
    )
    response = client.get("/dao/asset-verify", params={"signature": SIG, "full": "1"})
    assert response.json() == {"contributor_name": "Gary Teh"}


def test_route_missing_signature(ledger, client):
    ledger(contact=[], signatures=[], voting=[])
    response = client.get("/dao/asset-verify")
    assert response.json() == {"error": av.MISSING_SIGNATURE_ERROR}


def test_route_full_true_returns_the_full_body(ledger, client, monkeypatch):
    from truesight_dao_client.server.native import asset_verify_providers as providers

    ledger(
        contact=[contact_row("Gary Teh", SIG)],
        signatures=[],
        voting=[voting_row("Gary Teh", 7)],
        e1=2,
    )
    monkeypatch.setattr(providers, "load_holdings", lambda: av.Holdings(1.0, 1.0, 1.0, 0.5))
    response = client.get("/dao/asset-verify", params={"signature": SIG, "full": "true"})
    assert response.status_code == 200
    assert response.json()["total_assets"] == 3.0
