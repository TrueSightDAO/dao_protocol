"""Tests for the native ``GET /dao/qr-codes`` port (KAN-306 R2).

Mirrors ``qr_code_web_service.js`` -> ``doGetWebLedger_``.
"""

from __future__ import annotations

import pytest

from truesight_dao_client.server.native import qr_codes

QR_TAB = qr_codes.QR_CODE_TAB
STRIPE_TAB = qr_codes.STRIPE_TAB
CONTRIB_TAB = qr_codes.CONTRIBUTORS_TAB


class FakeLedger:
    """Stands in for ``sheets.get_values`` -- keyed by the quoted tab in the A1 range."""

    def __init__(self, rows=None, error=None):
        self.rows = rows or {}
        self.error = error
        self.calls = []

    def __call__(self, spreadsheet_id, a1_range, key_path=None, value_render_option=None):
        self.calls.append((spreadsheet_id, a1_range, value_render_option))
        if self.error is not None:
            raise self.error
        for tab, rows in self.rows.items():
            if f"\x27{tab}\x27!" in a1_range:
                return rows
        return []


def qr_row(
    qr,
    status="MINTED",
    ledger="",
    currency="",
    email="",
    manager="",
    session="",
    width=26,
):
    row = [""] * width
    row[0] = qr
    if width > 2:
        row[2] = ledger
    if width > 3:
        row[3] = status
    if width > 8:
        row[8] = currency
    if width > 11:
        row[11] = email
    if width > 20:
        row[20] = manager
    if width > 25:
        row[25] = session
    return row


def stripe_row(session, provider="", tracking="", qr=""):
    row = [""] * 16
    row[0] = session
    row[10] = provider
    row[11] = tracking
    row[13] = qr
    return row


@pytest.fixture
def ledger(monkeypatch):
    def install(rows=None, error=None):
        fake = FakeLedger(rows=rows, error=error)
        monkeypatch.setattr(qr_codes.sheets, "get_values", fake)
        return fake

    return install


# --------------------------------------------------------------------------- helpers


def test_s_collapses_falsy_values():
    assert qr_codes._s(None) == ""
    assert qr_codes._s(0) == ""
    assert qr_codes._s(0.0) == ""
    assert qr_codes._s(False) == ""
    assert qr_codes._s(True) == "true"
    assert qr_codes._s(7) == "7"
    assert qr_codes._s("hi") == "hi"


def test_cell_is_ragged_safe():
    assert qr_codes._cell(["a", "b"], 1) == "b"
    assert qr_codes._cell(["a"], 5) == ""
    assert qr_codes._cell(["a"], -1) == ""


def test_is_truthy_matches_gas_helper():
    assert qr_codes._is_truthy(True) is True
    assert qr_codes._is_truthy(None) is False
    assert qr_codes._is_truthy("") is False
    assert qr_codes._is_truthy("true") is True
    assert qr_codes._is_truthy("1") is True
    assert qr_codes._is_truthy("yes") is True
    assert qr_codes._is_truthy("false") is False
    assert qr_codes._is_truthy(["1"]) is True
    assert qr_codes._is_truthy([]) is False


def test_error_message_falls_back_to_the_class_name():
    assert qr_codes._error_message(ValueError("boom")) == "boom"
    assert qr_codes._error_message(ValueError("")) == "ValueError"


def test_every_read_asks_for_unformatted_values(ledger):
    fake = ledger({QR_TAB: [], STRIPE_TAB: [], CONTRIB_TAB: []})
    qr_codes.list_contributor_names()
    qr_codes.list_unassigned_stripe_sessions()
    assert [c[2] for c in fake.calls] == [qr_codes.UNFORMATTED] * 3
    assert fake.calls[0][1] == "\x27Contributors Digital Signatures\x27!A2:E"
    assert fake.calls[1][1] == "\x27Agroverse QR codes\x27!A2:Z"
    assert fake.calls[2][1] == "\x27Stripe Social Media Checkout ID\x27!C2:R"


# ------------------------------------------------------------------ contributor names


def test_contributor_names_dedupes_and_sorts_case_insensitively(ledger):
    ledger(
        {
            CONTRIB_TAB: [
                ["alice", "", "", "", "pub1"],
                ["Alice", "", "", "", "pub2"],
                ["Bob", "", "", "", ""],
                ["", "", "", "", "pub3"],
                ["carl", "", "", "", "pub4"],
            ]
        }
    )
    assert qr_codes.list_contributor_names() == {
        "status": "success",
        "names": ["alice", "carl"],
    }


def test_contributor_names_empty_sheet(ledger):
    ledger({CONTRIB_TAB: []})
    assert qr_codes.list_contributor_names() == {"status": "success", "names": []}


# ------------------------------------------------------- unassigned stripe sessions


def test_unassigned_sessions_skips_assigned_and_dedupes(ledger):
    ledger(
        {
            QR_TAB: [
                qr_row("QR_A", session="sess_z"),
                qr_row("QR_B", session=""),  # no Z -> nothing assigned
            ],
            STRIPE_TAB: [
                stripe_row("sess_z", "UPS", "1Z"),  # assigned via column Z
                stripe_row("sess_p", qr="QR_X"),  # assigned via legacy column P
                stripe_row(""),  # blank session row
                stripe_row("sess_ok", "USPS", "9400"),
                stripe_row("sess_ok", "USPS", "9401"),  # duplicate session
            ],
        }
    )
    assert qr_codes.list_unassigned_stripe_sessions() == {
        "status": "success",
        "items": [
            {
                "stripe_session_id": "sess_ok",
                "shipping_provider": "USPS",
                "tracking_number": "9401",
            }
        ],
    }


def test_unassigned_sessions_returns_the_qr_own_session_for_prefill(ledger):
    ledger(
        {
            QR_TAB: [qr_row("QR_A", session="sess_z"), qr_row("QR_B", session="sess_zz")],
            STRIPE_TAB: [
                stripe_row("sess_z", "UPS", "1Z"),
                stripe_row("sess_p", qr="QR_A"),
            ],
        }
    )
    got = qr_codes.list_unassigned_stripe_sessions("QR_A")
    assert [i["stripe_session_id"] for i in got["items"]] == ["sess_p", "sess_z"]


def test_unassigned_sessions_empty_stripe_sheet(ledger):
    ledger({QR_TAB: [qr_row("QR_A", session="sess_z")], STRIPE_TAB: []})
    assert qr_codes.list_unassigned_stripe_sessions("QR_A") == {
        "status": "success",
        "items": [],
    }


# ------------------------------------------------------- stripe lookup for one QR code


def test_stripe_lookup_primary_path_uses_column_z(ledger):
    ledger(
        {
            QR_TAB: [qr_row("QR_A", session="sess_z")],
            STRIPE_TAB: [stripe_row("sess_z", "UPS", "1Z"), stripe_row("other")],
        }
    )
    assert qr_codes.lookup_stripe_checkout_by_qr_code("QR_A") == {
        "stripe_session_id": "sess_z",
        "shipping_provider": "UPS",
        "tracking_number": "1Z",
    }


def test_stripe_lookup_falls_back_to_legacy_column_p(ledger):
    ledger(
        {
            QR_TAB: [qr_row("QR_A", session="")],
            STRIPE_TAB: [stripe_row("sess_p", "USPS", "9400", qr="QR_A")],
        }
    )
    assert qr_codes.lookup_stripe_checkout_by_qr_code("QR_A") == {
        "stripe_session_id": "sess_p",
        "shipping_provider": "USPS",
        "tracking_number": "9400",
    }


def test_stripe_lookup_blank_qr_returns_the_empty_shape(ledger):
    ledger({QR_TAB: [], STRIPE_TAB: []})
    assert qr_codes.lookup_stripe_checkout_by_qr_code("") == {
        "stripe_session_id": "",
        "shipping_provider": "",
        "tracking_number": "",
    }


def test_stripe_lookup_no_stripe_rows(ledger):
    ledger({QR_TAB: [qr_row("QR_A", session="sess_z")], STRIPE_TAB: []})
    assert qr_codes.lookup_stripe_checkout_by_qr_code("QR_A") == {
        "stripe_session_id": "",
        "shipping_provider": "",
        "tracking_number": "",
    }


def test_stripe_lookup_returns_empty_when_nothing_matches(ledger):
    ledger(
        {
            QR_TAB: [qr_row("QR_A", session="sess_z")],
            STRIPE_TAB: [stripe_row("someone_else")],
        }
    )
    assert qr_codes.lookup_stripe_checkout_by_qr_code("QR_A")["stripe_session_id"] == ""


# ------------------------------------------------------------------------- list_all


def test_list_all_keeps_sold_and_drops_blank_codes(ledger):
    ledger({QR_TAB: [qr_row("QR_1", status="SOLD"), qr_row("", status="MINTED")]})
    assert qr_codes.list_all_qr_codes() == {
        "status": "success",
        "qr_codes": ["QR_1"],
    }


def test_list_all_no_data(ledger):
    ledger({QR_TAB: []})
    assert qr_codes.list_all_qr_codes() == {
        "status": "error",
        "message": "No data found in sheet starting from row 2",
    }


# --------------------------------------------------------------------- list / members


@pytest.mark.parametrize(
    "status",
    ["SOLD", "RESERVED", "ASSIGNED_TO_TREE", "TREE_PLANTING_FUNDS_TRANSFERRED"],
)
def test_list_excludes_the_four_terminal_statuses(ledger, status):
    ledger({QR_TAB: [qr_row("QR_1", status=status)]})
    assert qr_codes.list_available_qr_codes() == {"status": "success", "qr_codes": []}


def test_list_includes_other_statuses_and_normalises_case(ledger):
    ledger({QR_TAB: [qr_row("QR_1", status=" minted "), qr_row("QR_2", status="")]})
    assert qr_codes.list_available_qr_codes() == {
        "status": "success",
        "qr_codes": ["QR_1", "QR_2"],
    }


def test_list_no_data(ledger):
    ledger({QR_TAB: []})
    assert qr_codes.list_available_qr_codes()["status"] == "error"


def test_list_with_members_projects_the_five_fields(ledger):
    ledger(
        {
            QR_TAB: [
                qr_row(
                    "QR_1",
                    status="CONSIGNMENT",
                    ledger="AGL1",
                    currency="Cacao",
                    manager="Kirsten",
                ),
                qr_row("QR_2", status="SOLD"),
            ]
        }
    )
    assert qr_codes.list_qr_codes_with_members() == {
        "status": "success",
        "items": [
            {
                "qr_code": "QR_1",
                "status": "CONSIGNMENT",
                "currency": "Cacao",
                "ledger_shortcut": "AGL1",
                "contributor_name": "Kirsten",
            }
        ],
    }


def test_list_with_members_no_data(ledger):
    ledger({QR_TAB: []})
    assert qr_codes.list_qr_codes_with_members()["status"] == "error"


# ------------------------------------------------------------------------- lookup


def test_lookup_returns_the_documented_key_set(ledger):
    ledger(
        {
            QR_TAB: [
                qr_row(
                    "QR_1",
                    status="SOLD",
                    ledger="AGL2",
                    currency="Cacao",
                    email="buyer@example.com",
                    manager="Kirsten",
                    session="sess_z",
                )
            ],
            STRIPE_TAB: [stripe_row("sess_z", "UPS", "1Z")],
        }
    )
    assert qr_codes.lookup_qr_code("QR_1") == {
        "status": "success",
        "qr_code": "QR_1",
        "currency": "Cacao",
        "ledger_shortcut": "AGL2",
        "qr_status": "SOLD",
        "email": "buyer@example.com",
        "manager_name": "Kirsten",
        "stripe_session_id": "sess_z",
        "shipping_provider": "UPS",
        "tracking_number": "1Z",
    }


def test_lookup_missing_qr_code_parameter(ledger):
    ledger({QR_TAB: []})
    assert qr_codes.lookup_qr_code(None) == {
        "status": "error",
        "message": "Missing required parameter: qr_code",
    }


def test_lookup_no_data(ledger):
    ledger({QR_TAB: []})
    assert qr_codes.lookup_qr_code("QR_1")["status"] == "error"


def test_lookup_unknown_qr_code(ledger):
    ledger({QR_TAB: [qr_row("QR_1")]})
    assert qr_codes.lookup_qr_code("QR_9") == {
        "status": "error",
        "message": "QR code not found: QR_9",
    }


# -------------------------------------------------------------------- handle_query


def test_handle_query_dispatches_each_read(ledger):
    ledger(
        {
            CONTRIB_TAB: [["alice", "", "", "", "pub"]],
            QR_TAB: [qr_row("QR_1", status="MINTED", session="")],
            STRIPE_TAB: [stripe_row("sess_ok")],
        }
    )
    assert qr_codes.handle_query({"list_contributor_names": "true"})["names"] == ["alice"]
    assert qr_codes.handle_query({"list_unassigned_stripe_sessions": "yes"})["status"] == "success"
    assert qr_codes.handle_query({"list_all": "true"})["qr_codes"] == ["QR_1"]
    assert qr_codes.handle_query({"list": "true"})["qr_codes"] == ["QR_1"]
    assert qr_codes.handle_query({"list_with_members": "true"})["items"][0]["qr_code"] == "QR_1"
    assert qr_codes.handle_query({"lookup": "true", "qr_code": "QR_1"})["qr_code"] == "QR_1"


def test_handle_query_requires_the_exact_string_true_for_list_and_lookup(ledger):
    ledger({QR_TAB: [qr_row("QR_1")]})
    out = qr_codes.handle_query({"list": "1"})
    assert out["status"] == "error"
    assert "No supported read parameter" in out["message"]
    assert qr_codes.handle_query({"lookup": "1", "qr_code": "QR_1"})["status"] == "error"
    assert qr_codes.handle_query({"list_all": "1"})["status"] == "error"
    assert qr_codes.handle_query({"list_with_members": "1"})["status"] == "error"


def test_handle_query_refuses_the_governor_gated_tree_list():
    out = qr_codes.handle_query({"list_sold_pending_tree": "true"})
    assert out["status"] == "error"
    assert "governor-gated" in out["message"]


def test_handle_query_refuses_the_gas_write_fallthrough():
    out = qr_codes.handle_query({"qr_code": "QR_1", "email_address": "a@b.com"})
    assert out["status"] == "error"
    assert "not part of this GET port" in out["message"]


def test_handle_query_with_no_parameters_at_all():
    assert qr_codes.handle_query()["status"] == "error"
    assert qr_codes.handle_query({})["status"] == "error"


def test_handle_query_turns_a_raised_sheets_error_into_the_json_error_shape(ledger):
    ledger(error=RuntimeError("Sheets said no"))
    out = qr_codes.handle_query({"list": "true"})
    assert out == {"status": "error", "message": "Sheets said no"}


def test_handle_query_reports_a_blank_exception_by_type_name(ledger):
    ledger(error=RuntimeError(""))
    out = qr_codes.handle_query({"lookup": "true", "qr_code": "QR_1"})
    assert out == {"status": "error", "message": "RuntimeError"}


# -------------------------------------------------------------------------- the route


def test_route_serves_the_query_params_verbatim(ledger):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from truesight_dao_client.server.routes import qr_codes as route

    ledger({QR_TAB: [qr_row("QR_1", status="MINTED")]})
    app = FastAPI()
    app.include_router(route.router)
    client = TestClient(app)

    resp = client.get("/dao/qr-code-lookup", params={"list": "true"})
    assert resp.status_code == 200
    assert resp.json() == {"status": "success", "qr_codes": ["QR_1"]}

    resp = client.get("/dao/qr-code-lookup", params={"lookup": "true", "qr_code": "QR_1"})
    assert resp.json()["qr_code"] == "QR_1"

    resp = client.get("/dao/qr-code-lookup")
    assert resp.json()["status"] == "error"
