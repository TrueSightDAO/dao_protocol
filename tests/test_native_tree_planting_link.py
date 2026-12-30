"""[KAN-285] [TREE PLANTING LINK EVENT] + [TREE PLANTING REJECT EVENT] native port.

Every expectation is taken from process_tree_planting_link.js (tokenomics). The sheet
layer is a fake holding the tabs the flow touches, so the tests assert the exact cells
written, not just that "something" was written.
"""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import tree_planting_link as tpl
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext

OPS = tpl.OPS_SHEET_ID
MAIN = tpl.MAIN_LEDGER_ID
QR = "2024OSCAR_20260121_12"
SIG = "AQID-sig-gary"
SIG2 = "AQID-sig-plain"
RESOLVED = "https://docs.google.com/spreadsheets/d/1Uo5p3AAAAAAAAAAAAAAAAAAAA/edit"
LEDGER_URL = "https://truesight.me/sunmint/ledger-x"
NOW = "2026-12-21T10:00:00Z"

# ---------------------------------------------------------------- fake sheet layer
_A1 = re.compile(r"^([A-Z]+)(\d+)?(?::([A-Z]+)(\d+)?)?$")


def _ci(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n


def _split(spreadsheet_id: str, rng: str) -> tuple[str, str, str]:
    tab, _, a1 = rng.partition("!")
    return spreadsheet_id, tab.strip("'"), a1


class FakeSheets:
    """A tiny sheets v4 stand-in: parsed A1 ranges over { (id, tab): rows }."""

    def __init__(self, tabs):
        self.tabs = tabs
        self.appends: list[tuple] = []
        self.updates: list[tuple] = []
        self.keys: list[tuple] = []

    def get_values(self, spreadsheet_id, rng, key_path=None):
        ss, tab, a1 = _split(spreadsheet_id, rng)
        rows = self.tabs.get((ss, tab))
        if rows is None:
            return []
        m = _A1.match(a1)
        c1 = _ci(m.group(1))
        r1 = int(m.group(2)) if m.group(2) else 1
        c2 = _ci(m.group(3)) if m.group(3) else c1
        r2 = int(m.group(4)) if m.group(4) else len(rows)
        width = c2 - c1 + 1
        out = []
        for row in rows[r1 - 1 : r2]:
            cells = list(row[c1 - 1 : c2])
            cells += [""] * (width - len(cells))
            out.append(cells)
        return out

    def append_row_raw(self, spreadsheet_id, rng, values, key_path=None):
        ss, tab, _ = _split(spreadsheet_id, rng)
        self.keys.append((tab, key_path))
        self.appends.append((ss, tab, list(values)))
        self.tabs.setdefault((ss, tab), []).append(list(values))

    def batch_update(self, spreadsheet_id, items):
        self.updates.append((spreadsheet_id, items))
        for item in items:
            ss, tab, a1 = _split(spreadsheet_id, item["range"])
            rows = self.tabs.setdefault((ss, tab), [])
            m = _A1.match(a1)
            c1 = _ci(m.group(1))
            r1 = int(m.group(2) or 1)
            for d_row, vals in enumerate(item["values"]):
                r = r1 + d_row
                while len(rows) < r:
                    rows.append([])
                row = rows[r - 1]
                for d_col, v in enumerate(vals):
                    c = c1 + d_col
                    while len(row) < c:
                        row.append("")
                    row[c - 1] = v


def mk(n: int, cells: dict | None = None) -> list:
    row = [""] * n
    for idx, val in (cells or {}).items():
        row[idx] = val
    return row


def sm(cells: dict | None = None) -> list:
    """A SunMint Tree Planting row (A..V), status NEW unless overridden."""
    return mk(22, {tpl.SM_STATUS_COL: "NEW", **(cells or {})})


def build(over: dict | None = None) -> FakeSheets:
    tabs = {
        (MAIN, tpl.QR_TAB): [
            mk(29, {0: "qr_code", 2: "Ledger URL", 3: "status"}),
            mk(29, {0: QR, 2: LEDGER_URL, 3: "SOLD", 11: "owner@example.com"}),
        ],
        (MAIN, tpl.LEDGER_LISTING_TAB): [
            mk(28, {11: "Ledger URL", 27: "Resolved URL"}),
            mk(28, {11: LEDGER_URL + "/", 27: RESOLVED}),
        ],
        (MAIN, tpl.CURRENCIES_TAB): [
            mk(21, {0: "Currency"}),
            mk(21, {0: tpl.CUSTOMER_LIABILITY_LITERAL, 20: "1.5 USD"}),
        ],
        (MAIN, tpl.SIGNATURES_TAB): [
            mk(5, {0: "Name", 4: "Signature"}),
            mk(5, {0: "Gary Teh", 4: SIG}),
            mk(5, {0: "Plain Contributor", 4: SIG2}),
        ],
        (MAIN, tpl.GOVERNORS_TAB): [mk(26, {0: "Name"}), mk(26, {0: "Gary Teh"})],
        (MAIN, tpl.SENTINELS_TAB): [
            mk(26, {0: "Name"}),
            mk(26, {0: "Sentinel One", 22: "TRUE"}),
            mk(26, {0: "Plain Contributor", 22: "FALSE"}),
        ],
        (MAIN, tpl.OFFCHAIN_TAB): [mk(5, {0: "Date"})],
        (OPS, tpl.SUNMINT_TAB): [
            mk(22, {3: "msg", 21: "txid", 12: "status"}),
            sm(
                {
                    tpl.SM_UPDATE_ID_COL: "u1",
                    tpl.SM_MESSAGE_ID_COL: "555",
                    tpl.SM_TXID_COL: "TXID1",
                    tpl.SM_STATUS_DATE_COL: "20261201",
                    tpl.SM_PHOTO_COL: "https://img/x.jpg",
                    tpl.SM_CONTRIBUTOR_COL: "Farmer A",
                    tpl.SM_LATITUDE_COL: "1.23",
                    tpl.SM_LONGITUDE_COL: "4.56",
                }
            ),
        ],
        (OPS, tpl.PLOTS_TAB): [
            mk(20, {0: "plot", 19: "farmer"}),
            mk(20, {0: "PLOT-1", 4: "active", 19: "Farmer A"}),
        ],
        (OPS, tpl.TRACKING_TAB): [mk(8, {i: h for i, h in enumerate(tpl.TRACKING_HEADERS)})],
        (OPS, tpl.CHAT_LOGS_TAB): [mk(6, {0: "Update ID"}), mk(6, {0: "3541", 1: "u0"})],
    }
    tabs.update(over or {})
    return FakeSheets(tabs)


class MailSpy:
    """Stands in for tree_planted_notification.notify; records every call."""

    def __init__(self, result=None):
        self.calls: list[tuple] = []
        self.result = result or {"owner": "sent", "guardian": "none"}

    def __call__(self, planting, owner_email, guardian_email, guardian_name):
        self.calls.append((planting, owner_email, guardian_email, guardian_name))
        return dict(self.result)


@pytest.fixture(autouse=True)
def mail(monkeypatch):
    spy = MailSpy()
    monkeypatch.setattr(tpl.tree_mail, "notify", spy)
    return spy


@pytest.fixture(autouse=True)
def map_pings(monkeypatch):
    """Stands in for tree_planting.ping_tree_index_rebuild; counts the pings."""
    calls: list[int] = []

    def ping():
        calls.append(1)
        return True

    monkeypatch.setattr(tpl.tree_planting, "ping_tree_index_rebuild", ping)
    return calls


@pytest.fixture
def fake(monkeypatch):
    f = build()
    monkeypatch.setattr(tpl.sheets, "get_values", f.get_values)
    monkeypatch.setattr(tpl.sheets, "append_row_raw", f.append_row_raw)
    monkeypatch.setattr(tpl.sheets, "batch_update", f.batch_update)
    return f


def install(monkeypatch, f):
    monkeypatch.setattr(tpl.sheets, "get_values", f.get_values)
    monkeypatch.setattr(tpl.sheets, "append_row_raw", f.append_row_raw)
    monkeypatch.setattr(tpl.sheets, "batch_update", f.batch_update)
    return f


def link_text(qr=QR, msg="555", txid="", plot="", sig=SIG, tag=tpl.LINK_TAG, reason=""):
    out = [tag]
    if qr:
        out.append(f"- QR Code: {qr}")
    if msg:
        out.append(f"- SunMint Submission Message ID: {msg}")
    if txid:
        out.append(f"- SunMint Submission Transaction ID: {txid}")
    if plot:
        out.append(f"- Plot ID: {plot}")
    if reason:
        out.append(f"- Reason: {reason}")
    out.append("- Updated by: Gary Teh")
    out.append("--------")
    out.append(f"My Digital Signature: {sig}")
    return "\n".join(out)


def ctx(text, dry_run=True, intake=None):
    return NativeContext(text=text, flow=tpl.FLOW, mode="shadow", dry_run=dry_run, intake=intake)


def meta(text, update_id="9001", message_id="777"):
    return IntakeMeta(text=text, update_id=update_id, message_id=message_id)


# ---------------------------------------------------------------- parse / helpers
def test_normalize_message_repairs_transport_damage():
    raw = "\ufeff[TREE PLANTING LINK EVENT]\r\n- QR Code:\u00a0X\u2013Y\r- Reason: a\u2212b\u2010c"
    out = tpl.normalize_message(raw)
    assert out.startswith("[TREE PLANTING LINK EVENT]\n- QR Code: X-Y\n- Reason: a-b-c")
    assert "\r" not in out and "\ufeff" not in out


def test_parse_full_event():
    ev = tpl.parse(link_text(txid="TXID9", plot="PLOT-1", reason="duplicate") + "\n")
    assert ev.qr_code == QR
    assert ev.sunmint_message_id == "555"
    assert ev.sunmint_txid == "TXID9"
    assert ev.plot_id == "PLOT-1"
    assert ev.updated_by == "Gary Teh"
    assert ev.public_signature == SIG
    assert ev.reason == "duplicate"
    assert ev.is_reject is False


def test_parse_empty_text_yields_blanks():
    ev = tpl.parse("")
    assert ev.qr_code == "" and ev.public_signature == "" and ev.reason == ""
    assert ev.is_reject is False


def test_parse_detects_reject_tag():
    ev = tpl.parse(link_text(tag=tpl.REJECT_TAG, reason="tree replanted elsewhere"))
    assert ev.is_reject is True
    assert ev.reason == "tree replanted elsewhere"


def test_col_letter_and_cell_helpers():
    assert tpl._col_letter(0) == "A"
    assert tpl._col_letter(28) == "AC"
    assert tpl._col_letter(-1) == ""
    assert tpl._cell(["a"], 0) == "a"
    assert tpl._cell(["a"], 5) == ""
    assert tpl._cell([None], 0) == ""


def test_now_iso_shape():
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", tpl._now_iso())


def test_spreadsheet_id_from_url():
    assert tpl._spreadsheet_id_from_url(RESOLVED).startswith("1Uo5p3")
    assert tpl._spreadsheet_id_from_url("https://example.com/no-id") == ""


# ---------------------------------------------------------------- authorization
def test_resolve_operator_name(fake):
    assert tpl.resolve_operator_name("") == ""
    assert tpl.resolve_operator_name("UNKNOWN-SIG") == ""
    assert tpl.resolve_operator_name(SIG) == "Gary Teh"


def test_is_governor_and_blank_name(fake):
    assert tpl.is_governor("Gary Teh") is True
    assert tpl.is_governor("Nobody") is False
    assert tpl.is_governor("") is False


def test_is_sentinel(fake):
    assert tpl.is_sentinel("Sentinel One") is True
    assert tpl.is_sentinel("Plain Contributor") is False
    assert tpl.is_sentinel("Nobody") is False


def test_is_authorized_operator(fake):
    assert tpl.is_authorized_operator("Gary Teh") is True
    assert tpl.is_authorized_operator("Sentinel One") is True
    assert tpl.is_authorized_operator("Plain Contributor") is False


# ---------------------------------------------------------------- url / charge / source
def test_normalize_ledger_url():
    assert tpl.normalize_ledger_url("") == ""
    assert (
        tpl.normalize_ledger_url("https://Truesight.me/sunmint/ledger-x/shipments/?q=1#f")
        == "https://truesight.me/sunmint/ledger-x"
    )
    assert tpl.normalize_ledger_url("https://x.me/ledger/index.html") == "https://x.me/ledger"


def test_resolve_managed_ledger(fake):
    assert tpl.resolve_managed_ledger("") == ""
    assert tpl.resolve_managed_ledger(LEDGER_URL) == RESOLVED
    assert tpl.resolve_managed_ledger("https://truesight.me/sunmint/other") == ""


def test_resolve_managed_ledger_matched_but_blank(monkeypatch):
    f = build(
        {
            (MAIN, tpl.LEDGER_LISTING_TAB): [
                mk(28, {11: "Ledger URL"}),
                mk(28, {11: LEDGER_URL, 27: ""}),
            ]
        }
    )
    install(monkeypatch, f)
    assert tpl.resolve_managed_ledger(LEDGER_URL) == ""


def test_normalize_amount():
    assert tpl.normalize_amount(1.5) == 1.5
    assert tpl.normalize_amount(3) == 3.0
    assert tpl.normalize_amount(True) != tpl.normalize_amount(True)  # nan
    assert tpl.normalize_amount("1,200.50") == 1200.5
    assert tpl.normalize_amount("1.5 BRL") == 1.5
    assert tpl.normalize_amount("") != tpl.normalize_amount("")
    assert tpl.normalize_amount("N/A") != tpl.normalize_amount("N/A")
    assert tpl.normalize_amount(None) != tpl.normalize_amount(None)


def test_resolve_tree_charge(fake):
    assert tpl.resolve_tree_charge("") != tpl.resolve_tree_charge("")
    assert tpl.resolve_tree_charge(tpl.CUSTOMER_LIABILITY_LITERAL) == 1.5
    assert tpl.resolve_tree_charge("no such literal") != tpl.resolve_tree_charge("x")


def test_resolve_tree_charge_case_insensitive_and_unpriced(monkeypatch):
    f = build(
        {
            (MAIN, tpl.CURRENCIES_TAB): [
                mk(21, {0: "Currency"}),
                mk(21, {0: tpl.CUSTOMER_LIABILITY_LITERAL.upper(), 20: ""}),
            ]
        }
    )
    install(monkeypatch, f)
    assert tpl.resolve_tree_charge(tpl.CUSTOMER_LIABILITY_LITERAL) != tpl.resolve_tree_charge("y")


def test_resolve_source_committed_when_no_pool(fake):
    assert tpl.resolve_source("") == "committed"
    assert tpl.resolve_source("Farmer A") == "committed"


def test_resolve_source_pool_when_balance(fake):
    f = fake
    f.tabs[(MAIN, tpl.OFFCHAIN_TAB)] += [
        mk(5, {2: "Someone Else", 3: "5", 4: tpl.POOL_LITERAL}),
        mk(5, {2: "Farmer A", 3: "not-a-number", 4: tpl.POOL_LITERAL}),
        mk(5, {2: "Farmer A", 3: "1", 4: tpl.POOL_LITERAL}),
    ]
    assert tpl.resolve_source("Farmer A") == "pool"
    assert tpl.resolve_source("Someone Else") == "pool"


def test_resolve_source_sub_unit_balance_is_committed(monkeypatch):
    f = build(
        {
            (MAIN, tpl.OFFCHAIN_TAB): [
                mk(5, {0: "Date"}),
                mk(5, {2: "Farmer A", 3: "0.5", 4: tpl.POOL_LITERAL}),
            ]
        }
    )
    install(monkeypatch, f)
    assert tpl.resolve_source("Farmer A") == "committed"


# ---------------------------------------------------------------- legs
def test_compute_legs_refuses_blank_parties():
    assert tpl.compute_legs("", "Farmer A", "committed", 1.5, False) == []
    assert tpl.compute_legs("Gary Teh", "", "committed", 1.5, False) == []


def test_compute_legs_committed_books_liability_and_cash_pair():
    legs = tpl.compute_legs("Gary Teh", "Farmer A", "committed", 1.5, False)
    assert [(lg.target, lg.amount, lg.literal, lg.category) for lg in legs] == [
        ("qr", -1, tpl.CUSTOMER_LIABILITY_LITERAL, "Liability"),
        ("qr", -1.5, tpl.TRANSFER_CURRENCY, "Assets"),
        ("main", 1.5, tpl.TRANSFER_CURRENCY, "Assets"),
    ]


def test_compute_legs_pool_adds_the_pool_leg():
    legs = tpl.compute_legs("Gary Teh", "Farmer A", "pool", 1.5, False)
    assert len(legs) == 4
    assert (legs[1].target, legs[1].amount, legs[1].literal, legs[1].category) == (
        "main",
        -1,
        tpl.POOL_LITERAL,
        "N",
    )


def test_compute_legs_main_routed_qr_books_liability_on_main_only():
    legs = tpl.compute_legs("Gary Teh", "Farmer A", "committed", None, True)
    assert [(lg.target, lg.amount, lg.category) for lg in legs] == [("main", -1, "")]


def test_compute_legs_no_charge_no_cash_legs():
    legs = tpl.compute_legs("Gary Teh", "Farmer A", "committed", None, False)
    assert [lg.kind for lg in legs] == ["inventory"]


def test_compute_legs_fails_closed_on_unbookable_amount():
    assert tpl.compute_legs("Gary Teh", "Farmer A", "pool", float("nan"), False) == []
    assert tpl.compute_legs("Gary Teh", "Farmer A", "pool", float("inf"), False) == []
    assert tpl.compute_legs("Gary Teh", "Farmer A", "committed", 0, False) == []


# ---------------------------------------------------------------- sunmint / plot lookup
def test_resolve_sunmint_row_by_txid_and_message_id():
    rows = [
        mk(22, {}),
        sm({tpl.SM_TXID_COL: "T1", tpl.SM_MESSAGE_ID_COL: "555"}),
    ]
    assert tpl.resolve_sunmint_row(rows, "T1", "") == (2, "")
    assert tpl.resolve_sunmint_row(rows, "", "555") == (2, "")
    assert tpl.resolve_sunmint_row(rows, "", "")[0] == -1


def test_resolve_sunmint_row_prefers_the_one_live_twin():
    rows = [
        mk(22, {}),
        sm({tpl.SM_TXID_COL: "T1", tpl.SM_STATUS_COL: "INVALID"}),
        sm({tpl.SM_TXID_COL: "T1", tpl.SM_STATUS_COL: "NEW"}),
    ]
    assert tpl.resolve_sunmint_row(rows, "T1", "") == (3, "")


def test_resolve_sunmint_row_fails_closed_on_ambiguity():
    dead = [
        mk(22, {}),
        sm({tpl.SM_TXID_COL: "T1", tpl.SM_STATUS_COL: "INVALID"}),
        sm({tpl.SM_TXID_COL: "T1", tpl.SM_STATUS_COL: "INVALID"}),
    ]
    row, reason = tpl.resolve_sunmint_row(dead, "T1", "")
    assert row == -1 and "all rows sharing this transaction id are INVALID" == reason

    live = [
        mk(22, {}),
        sm({tpl.SM_TXID_COL: "T1"}),
        sm({tpl.SM_TXID_COL: "T1"}),
    ]
    row, reason = tpl.resolve_sunmint_row(live, "T1", "")
    assert row == -1 and "ambiguous" in reason


def test_resolve_sunmint_row_falls_back_to_message_id_after_txid_miss():
    rows = [mk(22, {}), sm({tpl.SM_TXID_COL: "OTHER", tpl.SM_MESSAGE_ID_COL: "555"})]
    assert tpl.resolve_sunmint_row(rows, "T1", "555") == (2, "")
    assert tpl.resolve_sunmint_row(rows, "T1", "999")[0] == -1


def test_resolve_plot(fake):
    assert tpl.resolve_plot("") is None
    assert tpl.resolve_plot("PLOT-1") == ("PLOT-1", "Farmer A")
    assert tpl.resolve_plot("PLOT-UNKNOWN") is None


def test_resolve_plot_rejects_retracted_and_unattributed(monkeypatch):
    f = build(
        {
            (OPS, tpl.PLOTS_TAB): [
                mk(20, {0: "plot"}),
                mk(20, {0: "PLOT-2", 4: "invalid", 19: "Farmer A"}),
                mk(20, {0: "PLOT-3", 4: "active", 19: ""}),
            ]
        }
    )
    install(monkeypatch, f)
    assert tpl.resolve_plot("PLOT-2") is None
    assert tpl.resolve_plot("PLOT-3") is None


# ---------------------------------------------------------------- cfr attribution
def test_source_host():
    assert tpl.source_host("") == ""
    assert tpl.source_host("https://cfr.truesight.me/f/1") == "cfr.truesight.me"
    assert tpl.source_host("cfr.truesight.me/f/1") == "cfr.truesight.me"
    assert tpl.source_host("https://cfr.truesight.me:443/f") == "cfr.truesight.me"


def test_farmer_for_sunmint_row_cfr_from_col_u():
    row = sm({tpl.SM_SUBMISSION_SOURCE_COL: "https://cfr.truesight.me/f/1"})
    assert tpl.farmer_for_sunmint_row(row) == tpl.CFR_PROGRAM_ACCOUNT


def test_farmer_for_sunmint_row_cfr_from_payload():
    row = sm(
        {
            tpl.SM_CONTRIBUTION_COL: "[TREE PLANTING EVENT]\n- Submission Source: https://cfr.truesight.me/f/2"
        }
    )
    assert tpl.farmer_for_sunmint_row(row) == tpl.CFR_PROGRAM_ACCOUNT


def test_farmer_for_sunmint_row_defaults_to_col_j():
    assert tpl.farmer_for_sunmint_row(sm({tpl.SM_CONTRIBUTOR_COL: "Farmer A"})) == "Farmer A"


# ---------------------------------------------------------------- plan: guards
def test_build_plan_refuses_missing_identifiers(fake):
    plan = tpl.build_plan(tpl.parse(link_text(msg="", txid="", plot="")), NOW)
    assert plan.outcome == "REJECTED" and "Missing QR Code" in plan.reason
    plan = tpl.build_plan(tpl.parse(link_text(qr="")), NOW)
    assert plan.outcome == "REJECTED"


def test_build_plan_refuses_unsigned_and_unauthorized(fake):
    plan = tpl.build_plan(tpl.parse(link_text(sig="")), NOW)
    assert plan.outcome == "REJECTED" and plan.refused
    plan = tpl.build_plan(tpl.parse(link_text(sig="UNKNOWN")), NOW)
    assert plan.outcome == "REJECTED"
    plan = tpl.build_plan(tpl.parse(link_text(sig=SIG2)), NOW)
    assert plan.reason == "Signer is not a registered governor or sentinel"


def test_build_plan_accepts_a_sentinel_signer(fake):
    plan = tpl.build_plan(tpl.parse(link_text(sig="SIG-SENTINEL")), NOW)
    assert plan.outcome == "REJECTED"  # no such signature registered
    fake.tabs[(MAIN, tpl.SIGNATURES_TAB)].append(mk(5, {0: "Sentinel One", 4: "SIG-SENTINEL"}))
    plan = tpl.build_plan(tpl.parse(link_text(sig="SIG-SENTINEL")), NOW)
    assert plan.outcome == "LINKED"


def test_build_plan_refuses_unknown_qr(fake):
    plan = tpl.build_plan(tpl.parse(link_text(qr="NO_SUCH_QR")), NOW)
    assert plan.reason == "QR code not found"


def test_build_plan_refuses_wrong_qr_status(monkeypatch):
    f = build(
        {
            (MAIN, tpl.QR_TAB): [
                mk(29, {0: "qr_code"}),
                mk(29, {0: QR, 2: LEDGER_URL, 3: "IN PLOT"}),
            ]
        }
    )
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "REJECTED" and "expected SOLD" in plan.reason


def test_build_plan_refuses_unresolvable_ledger(monkeypatch):
    f = build({(MAIN, tpl.LEDGER_LISTING_TAB): [mk(28, {11: "Ledger URL"})]})
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "REJECTED" and plan.reason.startswith("Could not resolve managed ledger")


def test_build_plan_refuses_unbookable_tree_charge(monkeypatch):
    f = build(
        {
            (MAIN, tpl.CURRENCIES_TAB): [
                mk(21, {0: "Currency"}),
                mk(21, {0: tpl.CUSTOMER_LIABILITY_LITERAL, 20: "N/A"}),
            ]
        }
    )
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "REJECTED" and "Tree charge unbookable" in plan.reason


# ---------------------------------------------------------------- plan: tree link
def test_build_plan_tree_link_happy(fake):
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "LINKED" and plan.reason == ""
    assert plan.qr_row == 2 and plan.sunmint_row == 2
    assert plan.qr_ledger_id.startswith("1Uo5p3")
    assert plan.cells == {
        "D2": "ASSIGNED_TO_TREE",
        "N2": "20261201",
        "O2": "1.23",
        "P2": "4.56",
        "R2": "https://img/x.jpg",
    }
    assert plan.sunmint_cells == {"M2": "LINKED", "R2": QR, "S2": NOW}
    assert [lg.kind for lg in plan.legs] == ["inventory", "cash", "cash"]
    assert plan.tracking["G"] == NOW and plan.tracking["H"] == tpl.PROCESSED_BY


def test_build_plan_tree_link_refuses_non_new_sunmint(monkeypatch):
    f = build(
        {
            (OPS, tpl.SUNMINT_TAB): [
                mk(22, {}),
                sm({tpl.SM_MESSAGE_ID_COL: "555", tpl.SM_STATUS_COL: "LINKED"}),
            ]
        }
    )
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "REJECTED" and "expected NEW" in plan.reason


def test_build_plan_tree_link_refuses_missing_sunmint_row(fake):
    plan = tpl.build_plan(tpl.parse(link_text(msg="999")), NOW)
    assert plan.outcome == "REJECTED"
    assert plan.reason.startswith("SunMint submission not found: ")


def test_build_plan_tree_link_routes_agl4_to_main(monkeypatch):
    f = build(
        {
            (MAIN, tpl.QR_TAB): [
                mk(29, {0: "qr_code"}),
                mk(29, {0: QR, 2: "https://agroverse.shop/agl4", 3: "SOLD"}),
            ],
            (MAIN, tpl.LEDGER_LISTING_TAB): [
                mk(28, {11: "Ledger URL"}),
                mk(28, {11: "https://agroverse.shop/agl4", 27: RESOLVED}),
            ],
        }
    )
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "LINKED"
    assert [(lg.target, lg.amount, lg.kind) for lg in plan.legs] == [("main", -1, "inventory")]
    # GAS appendTreePlantingLedgerFulfillment_: a main-routed link discharges the customer
    # liability against the program account, not the operator (ledger: "…Contract - agl4").
    assert plan.legs[0].contributor == "SunMint Tree Planting Contract - agl4"


def test_build_plan_tree_link_pool_source_books_four_legs(fake):
    fake.tabs[(MAIN, tpl.OFFCHAIN_TAB)].append(mk(5, {2: "Farmer A", 3: "1", 4: tpl.POOL_LITERAL}))
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert len(plan.legs) == 4
    assert plan.legs[1].literal == tpl.POOL_LITERAL


def test_build_plan_tree_link_without_a_farmer_books_under_the_operator(fake):
    fake.tabs[(OPS, tpl.SUNMINT_TAB)][1][tpl.SM_CONTRIBUTOR_COL] = ""
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "LINKED"
    assert plan.legs[0].contributor == "Gary Teh"


# ---------------------------------------------------------------- plan: plot link
def test_build_plan_plot_link_happy(fake):
    plan = tpl.build_plan(tpl.parse(link_text(msg="", plot="PLOT-1")), NOW)
    assert plan.outcome == "LINKED"
    assert plan.cells == {"D2": "ASSIGNED_TO_TREE", "AC2": "PLOT-1"}
    assert plan.sunmint_cells == {}
    assert plan.legs[0].literal == tpl.CUSTOMER_LIABILITY_LITERAL


def test_build_plan_plot_link_refuses_unknown_plot(fake):
    plan = tpl.build_plan(tpl.parse(link_text(msg="", plot="PLOT-NOPE")), NOW)
    assert plan.outcome == "REJECTED"
    assert plan.reason == 'Plot "PLOT-NOPE" not found, invalidated, or missing Farmer'


def test_build_plan_plot_link_refuses_unbookable_charge(monkeypatch):
    f = build({(MAIN, tpl.CURRENCIES_TAB): [mk(21, {0: "Currency"})]})
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text(msg="", plot="PLOT-1")), NOW)
    assert plan.outcome == "REJECTED" and "Tree charge unbookable" in plan.reason


# ---------------------------------------------------------------- plan: reject
def test_build_plan_reject_invalidates_every_twin(monkeypatch):
    f = build(
        {
            (OPS, tpl.SUNMINT_TAB): [
                mk(22, {}),
                sm({tpl.SM_MESSAGE_ID_COL: "555", tpl.SM_STATUS_COL: "NEW"}),
                sm({tpl.SM_MESSAGE_ID_COL: "555", tpl.SM_STATUS_COL: "NEW"}),
                sm({tpl.SM_UPDATE_ID_COL: "555", tpl.SM_STATUS_COL: "LINKED"}),
                sm({tpl.SM_MESSAGE_ID_COL: "555", tpl.SM_STATUS_COL: "INVALID"}),
                sm({tpl.SM_MESSAGE_ID_COL: "OTHER", tpl.SM_STATUS_COL: "NEW"}),
            ]
        }
    )
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text(tag=tpl.REJECT_TAG, reason="replanted")), NOW)
    assert plan.outcome == "REJECTED"
    assert plan.reason == "replanted"
    assert plan.sunmint_cells == {"M2": "INVALID", "M3": "INVALID", "M4": "INVALID"}
    assert plan.cells == {} and plan.legs == []


def test_build_plan_reject_by_txid_only(monkeypatch):
    f = build(
        {
            (OPS, tpl.SUNMINT_TAB): [
                mk(22, {}),
                sm({tpl.SM_TXID_COL: "TXID1", tpl.SM_MESSAGE_ID_COL: "zzz"}),
            ]
        }
    )
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text(tag=tpl.REJECT_TAG, msg="", txid="TXID1")), NOW)
    assert plan.sunmint_cells == {"M2": "INVALID"}
    assert plan.reason == "Marked invalid by governor (rows 2)"


def test_build_plan_reject_refuses_when_nothing_matches(monkeypatch):
    f = build({(OPS, tpl.SUNMINT_TAB): [mk(22, {}), sm({tpl.SM_MESSAGE_ID_COL: "OTHER"})]})
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text(tag=tpl.REJECT_TAG)), NOW)
    assert plan.reason == "SunMint submission not found (reject path)"


def test_build_plan_reject_refuses_when_already_invalid(monkeypatch):
    f = build(
        {
            (OPS, tpl.SUNMINT_TAB): [
                mk(22, {}),
                sm({tpl.SM_MESSAGE_ID_COL: "555", tpl.SM_STATUS_COL: "INVALID"}),
            ]
        }
    )
    install(monkeypatch, f)
    plan = tpl.build_plan(tpl.parse(link_text(tag=tpl.REJECT_TAG, reason="x")), NOW)
    assert plan.reason == "All SunMint rows for submission already INVALID (reject path)"


# ---------------------------------------------------------------- claim / release
def test_claim_publishes_the_predicted_chat_log_row(fake):
    tpl.claim(meta(link_text(), update_id="9001"))
    ss, tab, values = fake.appends[-1]
    assert (ss, tab) == (OPS, tpl.TRACKING_TAB)
    assert values[0] == 3  # the next Telegram Chat Logs row
    assert values[1] == "9001"
    assert values[2] == QR
    assert values[3] == "555"
    assert values[7] == tpl.CLAIMED_BY


def test_claim_raises_when_the_predicted_row_was_taken(monkeypatch):
    """No blank-col-A fallback: a claim the cron cannot see is worse than no claim."""
    f = build()
    install(monkeypatch, f)
    real = f.get_values
    calls = {"n": 0}

    def racing(spreadsheet_id, rng):
        out = real(spreadsheet_id, rng)
        calls["n"] += 1
        if calls["n"] == 1:  # another writer appended between the two reads
            f.tabs[(OPS, tpl.CHAT_LOGS_TAB)].append(mk(6, {0: "9999"}))
        return out

    monkeypatch.setattr(tpl.sheets, "get_values", racing)
    with pytest.raises(RuntimeError):
        tpl.claim(meta(link_text(), update_id="9002"))
    assert f.appends == []  # nothing published -> the cron keeps the event


def test_release_blanks_the_claim_row(fake):
    fake.tabs[(OPS, tpl.TRACKING_TAB)].append(mk(8, {0: 3, 1: "9001", 2: QR, 7: tpl.CLAIMED_BY}))
    tpl.release(meta(link_text(), update_id="9001"))
    row = fake.tabs[(OPS, tpl.TRACKING_TAB)][1]
    assert row[0] == "" and row[1] == "" and row[7] == tpl.RELEASED_BY


def test_release_without_a_claim_row_is_a_no_op(fake):
    tpl.release(meta(link_text(), update_id=""))
    tpl.release(meta(link_text(), update_id="nope"))
    assert fake.updates == []


def test_complete_tracking_writes_outcome_and_reason_not_col_a(fake):
    with pytest.raises(RuntimeError):
        tpl._complete_tracking(meta(link_text(), update_id="missing"), tpl.Plan(qr_code=QR))

    fake.tabs[(OPS, tpl.TRACKING_TAB)].append(mk(8, {0: "", 1: "9001", 7: tpl.CLAIMED_BY}))
    fake.tabs[(OPS, tpl.CHAT_LOGS_TAB)].append(mk(6, {0: "9002", 3: "777"}))
    plan = tpl.Plan(qr_code=QR, outcome="LINKED", reason="", tracking={"G": NOW, "H": "x"})
    plan.tracking["Written At"] = NOW  # an unknown key is logged, never written
    tpl._complete_tracking(meta(link_text(), update_id="9001"), plan)
    row = fake.tabs[(OPS, tpl.TRACKING_TAB)][1]
    assert row[0] == ""  # col A belongs to _correct_claim_row, which runs first
    assert row[2] == QR and row[4] == "LINKED"
    assert row[6] == NOW and row[7] == "x"


# ---------------------------------------------------------------- writes
def test_write_legs_targets_both_ledgers(fake):
    plan = tpl.Plan(
        qr_code=QR,
        description="desc",
        qr_ledger_id="1Uo5p3AAAAAAAAAAAAAAAAAAAA",
        tracking={"G": NOW},
        legs=[
            tpl.Leg("qr", -1, tpl.CUSTOMER_LIABILITY_LITERAL, "inventory", "Gary Teh", "Liability"),
            tpl.Leg("main", 1.5, tpl.TRANSFER_CURRENCY, "cash", "Farmer A", "Assets"),
        ],
    )
    assert tpl._write_legs(plan) == 2
    qr_append = fake.appends[0]
    main_append = fake.appends[1]
    assert qr_append[0].startswith("1Uo5p3") and qr_append[1] == tpl.TRANSACTIONS_TAB
    assert qr_append[2] == [
        NOW,
        "desc",
        "Gary Teh",
        -1,
        tpl.CUSTOMER_LIABILITY_LITERAL,
        "Liability",
    ]
    assert main_append[0] == MAIN and main_append[1] == tpl.OFFCHAIN_TAB
    assert main_append[2] == [NOW, "desc", "Farmer A", 1.5, tpl.TRANSFER_CURRENCY, "", ""]


def test_write_legs_stops_when_the_qr_ledger_is_unknown(fake):
    plan = tpl.Plan(
        qr_code=QR,
        qr_ledger_id="",
        tracking={"G": NOW},
        legs=[tpl.Leg("qr", -1, "x", "inventory", "Gary Teh", "Liability")],
    )
    assert tpl._write_legs(plan) == 0
    assert fake.appends == []


# ---------------------------------------------------------------- handle
def test_handle_dry_run_writes_nothing(fake):
    plan = tpl.handle(ctx(link_text()))
    assert plan.outcome == "LINKED"
    assert fake.appends == [] and fake.updates == []


def test_handle_reports_refusals_without_writing(fake):
    plan = tpl.handle(ctx(link_text(qr="NO_SUCH_QR")))
    assert plan.outcome == "REJECTED" and plan.refused == [plan.reason]
    assert fake.updates == [] and fake.appends == []


def test_handle_on_writes_cells_legs_and_completes_the_claim(fake):
    fake.tabs[(OPS, tpl.TRACKING_TAB)].append(mk(8, {0: "", 1: "9001", 7: tpl.CLAIMED_BY}))
    fake.tabs[(OPS, tpl.CHAT_LOGS_TAB)].append(mk(6, {0: "9002", 3: "777"}))
    text = link_text()
    plan = tpl.handle(ctx(text, dry_run=False, intake=meta(text)))
    assert plan.outcome == "LINKED"
    written_tabs = [(_t, values[0] if values else None) for _ss, _t, values in fake.appends]
    stamp = plan.tracking["G"]  # the run stamp (live clock unless frozen)
    assert (tpl.TRANSACTIONS_TAB, stamp) in written_tabs
    assert (tpl.OFFCHAIN_TAB, stamp) in written_tabs
    targets = {ss for ss, _, _ in fake.appends}
    assert targets == {MAIN, "1Uo5p3AAAAAAAAAAAAAAAAAAAA"}
    updated_tabs = {ss for ss, _ in fake.updates}
    assert updated_tabs == {OPS, MAIN}
    tracking = fake.tabs[(OPS, tpl.TRACKING_TAB)][1]
    assert tracking[0] == 3 and tracking[4] == "LINKED"


def test_handle_on_plot_link_touches_no_sunmint_row(fake):
    text = link_text(msg="", plot="PLOT-1")
    plan = tpl.handle(ctx(text, dry_run=False, intake=None))
    assert plan.outcome == "LINKED" and plan.sunmint_cells == {}
    assert all(tab != tpl.SUNMINT_TAB for _, tab, _ in fake.appends)
    assert fake.tabs[(MAIN, tpl.QR_TAB)][1][tpl.LINKED_PLOT_ID_COL] == "PLOT-1"


def test_handle_on_reject_writes_only_the_sunmint_status(fake):
    text = link_text(tag=tpl.REJECT_TAG, reason="replanted")
    plan = tpl.handle(ctx(text, dry_run=False, intake=None))
    assert plan.outcome == "REJECTED"
    assert plan.cells == {} and plan.legs == []
    assert fake.appends == []
    assert fake.tabs[(OPS, tpl.SUNMINT_TAB)][1][tpl.SM_STATUS_COL] == "INVALID"


def test_handle_on_flags_legs_that_could_not_be_booked(monkeypatch):
    f = build(
        {
            (MAIN, tpl.LEDGER_LISTING_TAB): [
                mk(28, {11: "Ledger URL"}),
                mk(28, {11: LEDGER_URL, 27: "https://example.com/a-managed-ledger"}),
            ]
        }
    )
    install(monkeypatch, f)
    plan = tpl.handle(ctx(link_text(), dry_run=False, intake=None))
    assert plan.legs and plan.qr_ledger_id == ""
    assert plan.reason == "Ledger fulfillment not booked - see log"


# ---------------------------------------------------------------- registry
def test_dedupe_key_and_flow_spec_registration():
    assert tpl.dedupe_key(link_text()) == QR
    assert tpl.dedupe_key("") == ""
    from truesight_dao_client.server.native import base

    assert tpl.SPEC.name == tpl.FLOW
    assert tpl.SPEC.event_tags == (tpl.LINK_TAG, tpl.REJECT_TAG)
    assert tpl.SPEC.replaces_actions == (tpl.GAS_ACTION,)
    assert tpl.SPEC.handler is tpl.handle and tpl.SPEC.claim is tpl.claim
    assert base.REGISTRY[tpl.FLOW] is tpl.SPEC
    assert tpl.FLOW in [s.name for s in base.flows_for_tags(link_text())]


def test_gas_dedupe_marker_is_the_documented_tracking_tab():
    assert tpl.TRACKING_TAB == "Tree Planting Link"
    assert tpl.TRACKING_HEADERS[0] == "Row Number"


def test_chat_log_row_for_blank_and_absent(fake):
    """A blank message id, and an id that is in no column, both resolve to None."""
    fake.tabs[(OPS, tpl.CHAT_LOGS_TAB)].append(mk(6, {0: "9002", 3: "777"}))
    assert tpl._chat_log_row_for("") is None
    assert tpl._chat_log_row_for("not-in-the-tab") is None


def test_handle_on_records_every_refusal(fake):
    """handle() logs each refusal: plan.refused must carry the reason, not just release it."""
    fake.tabs[(OPS, tpl.TRACKING_TAB)].append(mk(8, {0: "", 1: "9001", 7: tpl.CLAIMED_BY}))
    fake.tabs[(OPS, tpl.CHAT_LOGS_TAB)].append(mk(6, {0: "9002", 3: "777"}))
    text = link_text(qr="")
    plan = tpl.handle(ctx(text, dry_run=False, intake=meta(text)))
    assert plan.outcome == "REJECTED"
    assert plan.refused == [plan.reason]
    assert "Missing QR Code" in plan.refused[0]


# ------------------------------------------------- review fixes: col A + ordering
def test_correct_claim_row_writes_the_real_chat_log_row(fake):
    fake.tabs[(OPS, tpl.TRACKING_TAB)].append(mk(8, {0: "", 1: "9001", 7: tpl.CLAIMED_BY}))
    fake.tabs[(OPS, tpl.CHAT_LOGS_TAB)].append(mk(6, {0: "9002", 3: "777"}))
    assert tpl._correct_claim_row(meta(link_text(), update_id="9001")) == 2
    assert fake.tabs[(OPS, tpl.TRACKING_TAB)][1][0] == 3
    _, items = fake.updates[-1]
    assert len(items) == 1 and items[0]["range"].endswith("!A2")


def test_correct_claim_row_raises_when_the_claim_row_vanished(fake):
    with pytest.raises(RuntimeError):
        tpl._correct_claim_row(meta(link_text(), update_id="missing"))
    assert fake.updates == []


def test_correct_claim_row_raises_when_the_intake_row_is_missing(fake):
    """No stale predicted col A: the cron would replay the event and double-book the legs."""
    fake.tabs[(OPS, tpl.TRACKING_TAB)].append(mk(8, {0: 3, 1: "9001", 7: tpl.CLAIMED_BY}))
    with pytest.raises(RuntimeError):
        tpl._correct_claim_row(meta(link_text(), update_id="9001"))
    assert fake.updates == []  # nothing guessed, nothing written


def test_handle_on_corrects_col_a_before_booking_any_leg(monkeypatch):
    """Col A is the crons' replay guard -- it must land before the money moves."""
    f = build()
    install(monkeypatch, f)
    order: list[str] = []
    real_batch, real_append = f.batch_update, f.append_row_raw

    def batch(ss, items):
        order.append("update:" + items[0]["range"].split("!")[0].strip("'"))
        real_batch(ss, items)

    def append(ss, rng, values, key_path=None):
        order.append("append:" + rng.split("!")[0].strip("'"))
        real_append(ss, rng, values)

    monkeypatch.setattr(tpl.sheets, "batch_update", batch)
    monkeypatch.setattr(tpl.sheets, "append_row_raw", append)
    f.tabs[(OPS, tpl.TRACKING_TAB)].append(mk(8, {0: "", 1: "9001", 7: tpl.CLAIMED_BY}))
    f.tabs[(OPS, tpl.CHAT_LOGS_TAB)].append(mk(6, {0: "9002", 3: "777"}))
    text = link_text()
    tpl.handle(ctx(text, dry_run=False, intake=meta(text)))
    track = order.index("update:" + tpl.TRACKING_TAB)
    legs = [i for i, e in enumerate(order) if e.startswith("append:")]
    assert legs and track < legs[0]


def test_handle_on_raises_when_the_intake_row_is_missing(monkeypatch):
    """GENERAL CHECK: no handle() path may return leaving a stale PREDICTED col A behind.

    Col A is the Apps Script cron's replay guard (``processedRowNumbers``). Continuing with
    the predicted number would make the cron fail to recognise the event as processed and
    replay it -- appending every leg a second time. Raising is the documented runner
    contract: ANY exception releases the claim, so the cron picks the event up normally.
    """
    f = build()
    install(monkeypatch, f)
    f.tabs[(OPS, tpl.TRACKING_TAB)].append(mk(8, {0: "", 1: "9001", 7: tpl.CLAIMED_BY}))
    text = link_text()
    with pytest.raises(RuntimeError):
        tpl.handle(ctx(text, dry_run=False, intake=meta(text)))
    assert f.appends == []


# ---------------------------------------------------------------- customer contributor
def test_customer_contributor_main_route_uses_the_program_account():
    assert (
        tpl.customer_contributor("Gary Teh", "https://agroverse.shop/agl4", True)
        == "SunMint Tree Planting Contract - agl4"
    )
    assert tpl.customer_contributor("Gary Teh", "", True) == (
        "SunMint Tree Planting Contract - main"
    )
    assert tpl.customer_contributor("Gary Teh", "https://agroverse.shop/agl4", False) == "Gary Teh"


# ---------------------------------------------------------------- notifications
GUARDIAN_COLS = {tpl.GUARDIAN_NAME_COL: "Kit Guardian", tpl.GUARDIAN_EMAIL_COL: "kit@example.com"}


def _with_guardian(monkeypatch):
    f = build(
        {
            (MAIN, tpl.QR_TAB): [
                mk(36, {0: "qr_code", 2: "Ledger URL", 3: "status"}),
                mk(36, {0: QR, 2: LEDGER_URL, 3: "SOLD", 11: "owner@example.com", **GUARDIAN_COLS}),
            ]
        }
    )
    return install(monkeypatch, f)


def test_build_plan_tree_link_carries_owner_guardian_and_planting(monkeypatch):
    _with_guardian(monkeypatch)
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "LINKED"
    assert plan.owner_email == "owner@example.com"
    assert plan.guardian_email == "kit@example.com" and plan.guardian_name == "Kit Guardian"
    p = plan.planting
    assert (p.qr_code, p.planting_date, p.latitude, p.longitude, p.photo_url) == (
        QR,
        "20261201",
        "1.23",
        "4.56",
        "https://img/x.jpg",
    )


def test_handle_on_tree_link_emails_and_stamps_col_ab(monkeypatch, mail):
    f = _with_guardian(monkeypatch)
    plan = tpl.handle(ctx(link_text(), dry_run=False, intake=None))
    assert plan.outcome == "LINKED"
    assert len(mail.calls) == 1
    _p, owner, guardian, name = mail.calls[0]
    assert (owner, guardian, name) == ("owner@example.com", "kit@example.com", "Kit Guardian")
    assert plan.notified == {"owner": "sent", "guardian": "none"}
    stamp = f.tabs[(MAIN, tpl.QR_TAB)][1][tpl.NOTIFICATION_SENT_COL]
    assert re.match(r"^\d{4}-\d{2}-\d{2}T", stamp)


def test_handle_on_tree_link_leaves_col_ab_blank_when_nothing_sent(monkeypatch, mail):
    f = _with_guardian(monkeypatch)
    mail.result = {"owner": "error", "guardian": "error"}
    tpl.handle(ctx(link_text(), dry_run=False, intake=None))
    assert len(mail.calls) == 1
    assert f.tabs[(MAIN, tpl.QR_TAB)][1][tpl.NOTIFICATION_SENT_COL] == ""


def test_no_email_on_dry_run_refusal_reject_or_plot_link(fake, mail):
    tpl.handle(ctx(link_text()))  # dry run
    tpl.handle(ctx(link_text(qr="NO_SUCH_QR"), dry_run=False))
    tpl.handle(ctx(link_text(tag=tpl.REJECT_TAG, reason="x"), dry_run=False))
    plan = tpl.handle(ctx(link_text(msg="", plot="PLOT-1"), dry_run=False))
    assert plan.outcome == "LINKED" and plan.planting is None
    assert mail.calls == []


def test_send_notifications_needs_a_qr_row(mail):
    plan = tpl.Plan(qr_code=QR, planting=tpl.tree_mail.Planting(qr_code=QR))
    tpl._send_notifications(plan)
    assert mail.calls == []


def test_the_qr_ledger_leg_uses_the_ledger_writer_key(fake, monkeypatch):
    """KAN-285: the managed-ledger leg is written by agroverse-ledger-manager."""
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", "/keys/ledger-manager.json")
    plan = tpl.Plan(
        qr_code=QR,
        description="desc",
        qr_ledger_id="1Uo5p3AAAAAAAAAAAAAAAAAAAA",
        tracking={"G": NOW},
        legs=[tpl.Leg("qr", -1, tpl.CUSTOMER_LIABILITY_LITERAL, "inventory", "X", "Liability")],
    )
    tpl._write_legs(plan)
    assert fake.keys == [(tpl.TRANSACTIONS_TAB, "/keys/ledger-manager.json")]


def test_handle_on_tree_link_pings_the_map_rebuild(fake, map_pings):
    """The impact map must show a new link right away, not after the daily rebuild
    (QR 2025_20261025_6, 2026-12-27: linked 22:04, map still NEW until the next day)."""
    plan = tpl.handle(ctx(link_text(), dry_run=False, intake=None))
    assert plan.outcome == "LINKED" and plan.sunmint_cells
    assert map_pings == [1] and plan.map_refresh is True


def test_handle_on_reject_pings_the_map_rebuild(fake, map_pings):
    plan = tpl.handle(ctx(link_text(tag=tpl.REJECT_TAG, reason="replanted"), dry_run=False, intake=None))
    assert plan.outcome == "REJECTED" and map_pings == [1]


def test_plot_link_dry_run_and_refusals_do_not_ping(fake, map_pings):
    tpl.handle(ctx(link_text(msg="", plot="PLOT-1"), dry_run=False, intake=None))
    tpl.handle(ctx(link_text()))
    tpl.handle(ctx(link_text(qr="NO_SUCH_QR"), dry_run=False, intake=None))
    assert map_pings == []


# ---------------------------------------------------------------- per-currency tree charge
PLEDGE = "Butterfly Effect Club Tree Planting Pledge - QR Code"


def _charge_build(pledge_charge: str):
    return build(
        {
            (MAIN, tpl.QR_TAB): [
                mk(29, {0: "qr_code", 2: "Ledger URL", 3: "status"}),
                mk(29, {0: QR, 2: LEDGER_URL, 3: "SOLD", 8: PLEDGE}),
            ],
            (MAIN, tpl.CURRENCIES_TAB): [
                mk(21, {0: "Currency"}),
                mk(21, {0: tpl.CUSTOMER_LIABILITY_LITERAL, 20: "5"}),
                mk(21, {0: PLEDGE, 20: pledge_charge}),
            ],
        }
    )


def test_tree_charge_uses_the_qr_currency_own_charge(monkeypatch):
    install(monkeypatch, _charge_build("1"))
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "LINKED" and plan.qr_currency == PLEDGE
    cash = [lg.amount for lg in plan.legs if lg.kind == "cash"]
    assert cash == [-1.0, 1.0]


def test_tree_charge_falls_back_to_default_when_currency_unpriced(monkeypatch):
    install(monkeypatch, _charge_build(""))
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert plan.outcome == "LINKED"
    assert [lg.amount for lg in plan.legs if lg.kind == "cash"] == [-5.0, 5.0]


def test_tree_charge_falls_back_when_currency_charge_not_positive(monkeypatch):
    install(monkeypatch, _charge_build("0"))
    plan = tpl.build_plan(tpl.parse(link_text()), NOW)
    assert [lg.amount for lg in plan.legs if lg.kind == "cash"] == [-5.0, 5.0]
