"""KAN-306 R4: native getPendingPayoutRegistrations / getTreeRecipientMap."""

from __future__ import annotations

import pytest

from truesight_dao_client.server.native import payout_registrations_read as pr
from truesight_dao_client.server.native import qr_codes

PRIVATE = "private-sheet"
KEY = "/keys/ledger-manager.json"

REG_HEADER = [
    "created_at_utc",
    "telegram_update_id",
    "pk_hash",
    "program_slug",
    "pix_key_type",
    "pix_key",
    "pix_key_masked",
    "submission_source",
    "status",
    "supersedes_row",
    "error_message",
]


def _reg(created, pk, status, masked="***1234", slug="crf-anapu", kind="cpf"):
    return [created, "u", pk, slug, kind, "RAW-SECRET-KEY", masked, "dapp", status, "", ""]


class _Meta:
    def __init__(self, titles, calls):
        self.titles, self.calls = titles, calls

    def spreadsheets(self):
        return self

    def get(self, spreadsheetId, fields):
        self.calls.append(("meta", spreadsheetId))
        return self

    def execute(self):
        return {"sheets": [{"properties": {"title": t}} for t in self.titles] + [{}]}


@pytest.fixture
def fake(monkeypatch):
    state = {"tabs": {}, "calls": [], "keys": []}

    def service(key_path=None):
        state["keys"].append(key_path)
        return _Meta(list(state["tabs"]), state["calls"])

    def get_values(sid, rng, key_path=None, value_render_option=None):
        assert sid == PRIVATE and value_render_option == "UNFORMATTED_VALUE"
        state["keys"].append(key_path)
        tab = rng.split("'")[1]
        return state["tabs"][tab]

    monkeypatch.setattr(pr.sheets, "sheets_service", service)
    monkeypatch.setattr(pr.sheets, "get_values", get_values)
    monkeypatch.setenv(pr.PRIVATE_SHEET_ENV, PRIVATE)
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", KEY)
    return state


# --- pending registrations ------------------------------------------------------------


def test_pending_lists_masked_fields_newest_first_and_never_the_raw_key(fake):
    fake["tabs"][pr.PAYOUT_REG_TAB] = [
        REG_HEADER,
        _reg("2026-09-24T16:07:18.237Z", "h1", "SUPERSEDED"),
        _reg("2026-10-01T00:00:00.000Z", "h1", "ACTIVE"),
        _reg("2026-09-30T00:00:00.000Z", "h2", "ACTIVE", masked="***9"),
    ]
    out = pr.get_pending_payout_registrations()
    assert out["status"] == "success" and out["data"]["count"] == 3
    items = out["data"]["items"]
    assert [i["row"] for i in items] == [3, 4, 2]
    assert items[0] == {
        "row": 3,
        "status": "ACTIVE",
        "submitted_date": "2026-10-01T00:00:00.000Z",
        "program_slug": "crf-anapu",
        "pk_hash": "h1",
        "pix_key_type": "cpf",
        "pix_key_masked": "***1234",
    }
    assert "RAW-SECRET-KEY" not in repr(out)
    assert set(fake["keys"]) == {KEY}


def test_pending_status_filter_is_case_insensitive(fake):
    fake["tabs"][pr.PAYOUT_REG_TAB] = [
        REG_HEADER,
        _reg("a", "h1", "superseded"),
        _reg("b", "h1", "ACTIVE"),
    ]
    out = pr.get_pending_payout_registrations(" active ")
    assert [i["row"] for i in out["data"]["items"]] == [3]
    assert pr.get_pending_payout_registrations("")["data"]["count"] == 2
    assert pr.get_pending_payout_registrations("all")["data"]["count"] == 2


def test_pending_equal_dates_put_the_later_row_first_like_v8(fake):
    fake["tabs"][pr.PAYOUT_REG_TAB] = [
        REG_HEADER,
        _reg("same", "h1", "A"),
        _reg("same", "h2", "A"),
        _reg("same", "h3", "A"),
    ]
    rows = [i["row"] for i in pr.get_pending_payout_registrations()["data"]["items"]]
    assert rows == [4, 3, 2]


def test_pending_js_string_rules_and_short_rows(fake):
    fake["tabs"][pr.PAYOUT_REG_TAB] = [
        ["status", "created_at_utc", "pk_hash", "program_slug", None, ""],
        ["ACTIVE", 45000.5, 0, True],
        ["ACTIVE", 45000.0, False],
        [],
    ]
    items = pr.get_pending_payout_registrations()["data"]["items"]
    by_row = {i["row"]: i for i in items}
    assert by_row[2]["submitted_date"] == "45000.5"
    assert by_row[2]["pk_hash"] == ""  # String(0 || '')
    assert by_row[2]["program_slug"] == "true"
    assert by_row[3]["submitted_date"] == "45000"
    assert by_row[2]["pix_key_type"] == "" and by_row[2]["pix_key_masked"] == ""
    assert len(items) == 3


def test_pending_missing_or_empty_tab(fake):
    assert pr.get_pending_payout_registrations() == pr._empty()
    fake["tabs"][pr.PAYOUT_REG_TAB] = [REG_HEADER]
    assert pr.get_pending_payout_registrations() == pr._empty()
    fake["tabs"][pr.PAYOUT_REG_TAB] = []
    assert pr.get_pending_payout_registrations() == pr._empty()


# --- tree recipient map ---------------------------------------------------------------


def test_tree_map_first_row_per_tree_skips_blanks(fake):
    fake["tabs"][pr.TREE_TAB] = [
        ["pk_hash", "", "tree_id", "lat"],
        ["p1", "x", "T1", 1],
        ["p2", "x", "T1", 1],
        ["", "x", "T2", 1],
        ["p3", "x", "", 1],
        [" p4 ", "x", 77.0],
        [None, "x", "T5"],
    ]
    out = pr.get_tree_recipient_map()
    assert out == {
        "status": "success",
        "data": {
            "count": 2,
            "items": [{"tree_id": "T1", "pk_hash": "p1"}, {"tree_id": "77", "pk_hash": "p4"}],
        },
    }


def test_tree_map_missing_tab_rows_or_columns(fake):
    assert pr.get_tree_recipient_map() == pr._empty()
    fake["tabs"][pr.TREE_TAB] = [["tree_id", "pk_hash"]]
    assert pr.get_tree_recipient_map() == pr._empty()
    fake["tabs"][pr.TREE_TAB] = [["tree_id", "other"], ["T1", "p"]]
    assert pr.get_tree_recipient_map() == pr._empty()


# --- dispatch / errors ----------------------------------------------------------------


def test_actions_dispatch_before_every_other_parameter(fake):
    fake["tabs"][pr.TREE_TAB] = [["tree_id", "pk_hash"], ["T1", "p1"]]
    fake["tabs"][pr.PAYOUT_REG_TAB] = [REG_HEADER, _reg("a", "h1", "ACTIVE")]
    out = qr_codes.handle_query({"action": " getTreeRecipientMap ", "list": "true"})
    assert out["data"]["items"] == [{"tree_id": "T1", "pk_hash": "p1"}]
    out = qr_codes.handle_query({"action": "getPendingPayoutRegistrations", "status": "x"})
    assert out["data"]["count"] == 0


def test_unknown_action_falls_through_to_the_ledger_dispatch():
    out = qr_codes.handle_query({"action": "processPayoutEventsFromTelegramChatLogs"})
    assert out["status"] == "error" and "No supported read parameter" in out["message"]


def test_unset_sheet_id_and_api_errors_become_the_script_error_shape(fake, monkeypatch):
    monkeypatch.delenv(pr.PRIVATE_SHEET_ENV)
    out = pr.handle_action(pr.ACTION_TREE_MAP, {})
    assert out["status"] == "error" and pr.PRIVATE_SHEET_ENV in out["message"]

    monkeypatch.setenv(pr.PRIVATE_SHEET_ENV, PRIVATE)

    def boom(key_path=None):
        raise RuntimeError("")

    monkeypatch.setattr(pr.sheets, "sheets_service", boom)
    assert pr.handle_action(pr.ACTION_PENDING, {}) == {
        "status": "error",
        "message": "RuntimeError",
    }


def test_js_string_none_is_blank():
    assert pr._js_string(None) == ""
    assert pr._js_string(False) == "false"
