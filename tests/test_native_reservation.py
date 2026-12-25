"""[KAN-320] tests for the native [RESERVATION EVENT] flow.

Every branch of ``truesight_dao_client/server/native/reservation.py`` runs against an
in-process fake of the sheets layer: no spreadsheet, no ledger, no network.
"""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import reservation as rsv
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
)
from truesight_dao_client.server.sheets import base as real_sheets

OPS = rsv.OPS_SHEET_ID
MAIN = rsv.MAIN_LEDGER_ID
AGL = "1AGL9ledgerSheetId_abc"
QR = "2024OSCAR_20251201_7"
UPD = "Edgar_U900"
MSG = "M-900"
AGL_URL = f"https://docs.google.com/spreadsheets/d/{AGL}/edit#gid=0"


def event(**over) -> str:
    fields = {
        "Buyer": "Carla",
        "Buyer Email": "carla@example.com",
        "QR Code": QR,
        "Payment Collected By": "Gary Teh",
        "Currency": "usd",
        "Sale Price": "$25.00",
        "Note": "pickup Friday",
        "Attached Filename": "(none)",
        "Submission Source": "dapp",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"[RESERVATION EVENT]\n{body}\n--------\nMy Digital Signature: PK\n"


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


_A1 = re.compile(
    r"^'(?P<tab>(?:[^']|'')+)'!(?P<c1>[A-Z]+)(?P<r1>\d*)(?::(?P<c2>[A-Z]+)(?P<r2>\d*))?$"
)


class FakeSheets:
    quoted_prefix = staticmethod(real_sheets.quoted_prefix)
    appended_rows = staticmethod(real_sheets.appended_rows)

    def __init__(self):
        self.tabs: dict = {}
        self.calls: list = []
        self.fail_append = False
        self.empty_append_response = False
        self.keys: list = []

    @staticmethod
    def _parse(rng):
        m = _A1.match(rng)
        assert m, rng
        tab = m["tab"].replace("''", "'")
        c1 = _col(m["c1"])
        r1 = int(m["r1"]) if m["r1"] else 1
        c2 = _col(m["c2"]) if m["c2"] else c1
        r2 = int(m["r2"]) if m["r2"] else (r1 if not m["c2"] else None)
        return tab, c1, r1, c2, r2

    def get_values(self, sid, rng, *a, **k):
        tab, c1, r1, c2, r2 = self._parse(rng)
        grid = self.tabs.get((sid, tab))
        if grid is None:
            return None
        last = len(grid) if r2 is None else min(r2, len(grid))
        return [list(row[c1 : c2 + 1]) for row in grid[r1 - 1 : last]]

    def sheet_id(self, sid, tab, key_path=None):
        self.keys.append(("sheet_id", key_path))
        if (sid, tab) not in self.tabs:
            raise KeyError(tab)
        return 0

    def append_row_raw(self, sid, rng, row, key_path=None):
        tab = self._parse(rng)[0]
        self.calls.append(("append", sid, tab))
        self.keys.append(("append", key_path))
        if self.fail_append and sid == AGL:
            raise RuntimeError("ledger down")
        grid = self.tabs[(sid, tab)]
        grid.append(list(row))
        if self.empty_append_response:
            return {}
        return {"updates": {"updatedRange": f"'{tab}'!A{len(grid)}:F{len(grid)}"}}

    def batch_update(self, sid, data, *a, **k):
        self.calls.append(("batch_update", sid, tuple(d["range"] for d in data)))
        for item in data:
            tab, c1, r1, _c2, _r2 = self._parse(item["range"])
            grid = self.tabs[(sid, tab)]
            for dr, vals in enumerate(item["values"]):
                while len(grid) < r1 + dr:
                    grid.append([])
                row = grid[r1 + dr - 1]
                while len(row) < c1 + len(vals):
                    row.append("")
                for dc, v in enumerate(vals):
                    row[c1 + dc] = v


def qr_row(code=QR, ledger=AGL_URL, col_l=""):
    row = [""] * 30
    row[0], row[2], row[3], row[11] = code, ledger, "MINTED", col_l
    return row


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    fake.tabs[(OPS, rsv.CHAT_LOGS_TAB)] = [
        ["Update ID"],
        [UPD, "", "", MSG, "", "", "msg", "", "", "", "", "20261225"],
    ]
    fake.tabs[(OPS, rsv.SALES_TAB)] = [["Telegram Update ID"] + [""] * 17]
    fake.tabs[(MAIN, rsv.QR_TAB)] = [["QR Code"], qr_row("OTHER"), qr_row()]
    fake.tabs[(AGL, rsv.AGL_TX_TAB)] = [["Date"]]
    monkeypatch.setattr(rsv, "sheets", fake)
    monkeypatch.setattr(rsv, "resolve_redirect", lambda url: "")
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", "/keys/ledger.json")
    return fake


def meta(text="", update_id=UPD, message_id=MSG) -> IntakeMeta:
    return IntakeMeta(text=text, update_id=update_id, message_id=message_id)


def ctx(text, dry_run=False, no_intake=False):
    return NativeContext(
        text=text,
        flow=rsv.FLOW,
        mode="on",
        dry_run=dry_run,
        intake=None if no_intake else meta(text),
    )


def sales(fs):
    return fs.tabs[(OPS, rsv.SALES_TAB)]


def claimed(fs, text):
    rsv.claim(meta(text))
    fs.calls.clear()


# --------------------------------------------------------------------------- parsing


def test_small_helpers():
    assert rsv._text("=1") == "'=1" and rsv._text("a") == "a" and rsv._text(2) == 2
    assert rsv._cell([None], 0) == "" and rsv._cell([" x "], 0) == "x" and rsv._cell([], 3) == ""
    assert rsv._col(0) == "A" and rsv._col(26) == "AA"
    assert rsv._num_str(25) == "25" and rsv._num_str(2.5) == "2.5"
    assert rsv._ledger_spreadsheet_id(AGL_URL) == AGL
    assert rsv._ledger_spreadsheet_id("https://agroverse.shop/agl9") == ""


@pytest.mark.parametrize(
    "value, leak",
    [
        ("", False),
        (None, False),
        ("- Stripe Session ID: x", True),
        ("Stripe Session ID: cs_123", True),
        ("a@b.com", False),
        ("Note:", False),  # the only colon is the last character
        ("lowercase: x", False),
        ("Gary Teh", False),
    ],
)
def test_label_leak(value, leak):
    assert rsv._looks_like_label_leak(value) is leak


def test_optional():
    assert (
        rsv._optional("(none)") == "" and rsv._optional("None") == "" and rsv._optional(None) == ""
    )
    assert rsv._optional(" x ") == "x"


@pytest.mark.parametrize(
    "raw, out",
    [
        ("$25.00", 25),
        ("1,250.5", 1250.5),
        ("1.2.3", 1.2),
        (".5", 0.5),
        ("abc", ""),
        (".", ""),
        ("", ""),
    ],
)
def test_price_parse_float(raw, out):
    assert rsv._price(raw) == out


def test_field_does_not_swallow_the_next_line():
    text = "- Buyer Email:\n- Stripe Session ID: cs_1\n"
    assert rsv._field(text, "Buyer Email") == ""
    assert rsv._field("- Note: - QR Code: x", "Note") == ""  # a leaked label


def test_parse_event():
    assert rsv.parse_event("no tag") is None
    ev = rsv.parse_event(event())
    assert ev.qr_code == QR and ev.currency == "USD" and ev.sale_price == 25
    assert ev.buyer_email == "carla@example.com" and ev.note == "pickup Friday"
    assert ev.attached_filename == "" and ev.submission_source == "dapp"
    assert rsv.parse_event(event(Currency=None)).currency == "USD"


# --------------------------------------------------------------------------- ledger routing


def test_qr_ledger_url(monkeypatch):
    seen = []
    monkeypatch.setattr(rsv, "resolve_redirect", lambda url: seen.append(url) or "resolved")
    assert rsv.qr_ledger_url(qr_row()) == AGL_URL
    assert rsv.qr_ledger_url(qr_row(ledger="https://agroverse.shop/agl9", col_l=AGL_URL)) == AGL_URL
    assert rsv.qr_ledger_url(qr_row(ledger="https://agroverse.shop/agl9")) == "resolved"
    assert rsv.qr_ledger_url(qr_row(ledger="", col_l="owner@example.com")) == "resolved"
    assert seen == ["https://agroverse.shop/agl9", "owner@example.com"]
    assert rsv.qr_ledger_url(qr_row(ledger="")) == ""


def test_ledger_tab_prefers_transactions(fs):
    assert rsv.ledger_tab(AGL) == rsv.AGL_TX_TAB
    fs.tabs[(MAIN, rsv.MAIN_LEDGER_TAB)] = [["Date"]]
    assert rsv.ledger_tab(MAIN) == rsv.MAIN_LEDGER_TAB
    assert rsv.ledger_tab("nope") == ""
    assert ("sheet_id", "/keys/ledger.json") in fs.keys


# --------------------------------------------------------------------------- build_plan


def test_plan_ignored_missing_fields(fs):
    plan = rsv.build_plan(meta(event(**{"Sale Price": "n/a"})))
    assert plan.outcome == rsv.STATUS_IGNORED and plan.remark == rsv.REMARK_MISSING
    row = plan.sales_row
    assert row[0] == UPD and row[1] == MSG and row[7] == "20261225" and row[9] == "IGNORED"
    assert row[11] == "" and row[17] == rsv.REMARK_MISSING
    assert rsv.build_plan(meta("no tag")).outcome == rsv.STATUS_IGNORED
    assert rsv.build_plan(meta(event(**{"QR Code": None}))).remark == rsv.REMARK_MISSING


def test_plan_ignored_unknown_qr(fs):
    plan = rsv.build_plan(meta(event(**{"QR Code": "NOPE"}), message_id="M-unknown"))
    assert plan.remark == "IGNORED: QR NOPE not found in Agroverse QR codes (mint first)."
    assert plan.sales_row[11] == ""  # buyer email only on the RESERVED path
    assert plan.sales_date == ""  # no chat log row for this message id


def test_plan_reserved(fs):
    plan = rsv.build_plan(meta(event()))
    assert plan.outcome == rsv.STATUS_RESERVED
    assert plan.ledger == {"spreadsheet_id": AGL, "tab": rsv.AGL_TX_TAB}
    assert plan.qr_cells == {"D3": "RESERVED", "L3": "carla@example.com"}
    assert plan.sales_row[11] == "carla@example.com"
    assert plan.sales_row[17] == (
        "RESERVATION: cash leg NOT BOOKED; USD 25 collected by Gary Teh; note: pickup Friday;"
        " inventory + liability legs deferred to settlement."
    )


def test_plan_reserved_without_ledger_or_email(fs):
    fs.tabs[(MAIN, rsv.QR_TAB)][2] = qr_row(ledger="")
    plan = rsv.build_plan(meta(event(**{"Buyer Email": "none", "Note": None})))
    assert plan.ledger == {}
    assert plan.qr_cells == {"D3": "RESERVED"}
    assert "; note:" not in plan.sales_row[17]


def test_plan_ledger_without_a_known_tab(fs):
    del fs.tabs[(AGL, rsv.AGL_TX_TAB)]
    assert rsv.build_plan(meta(event())).ledger == {}


def test_missing_tabs_read_as_empty(fs):
    del fs.tabs[(MAIN, rsv.QR_TAB)]
    assert rsv._qr_rows() == []
    assert rsv.build_plan(meta(event())).outcome == rsv.STATUS_IGNORED


# --------------------------------------------------------------------------- claims


def test_claim_release_open_claims(fs):
    with pytest.raises(NotApplicable, match="no message id"):
        rsv.claim(meta(message_id=""))
    rsv.claim(meta())
    stub = sales(fs)[1]
    assert stub[0] == UPD and stub[1] == MSG and stub[9] == rsv.CLAIMED_BY
    with pytest.raises(NotApplicable, match="already on"):
        rsv.claim(meta(update_id="Edgar_other"))
    assert rsv.open_claims() == [UPD]
    rsv.release(meta())
    assert sales(fs)[1][:2] == ["", ""] and sales(fs)[1][9] == rsv.RELEASED_BY
    assert rsv.open_claims() == []


def test_release_guards(fs, caplog):
    rsv.release(meta())  # nothing claimed
    assert "no claim row" in caplog.text
    sales(fs).append([UPD, MSG] + [""] * 7 + ["RESERVED"])
    sales(fs).append(["Edgar_other", "M-1"] + [""] * 16)
    rsv.release(meta())
    assert "NOT releasing" in caplog.text
    assert sales(fs)[1][9] == "RESERVED"


def test_stub_row_lookup(fs):
    sales(fs).append([UPD, "M-other"])
    sales(fs).append(["x", MSG])
    assert rsv._stub_row(UPD, MSG) is None
    sales(fs).append([UPD, MSG] + [""] * 7 + [rsv.CLAIMED_BY])
    assert rsv._stub_row(UPD, MSG) == 4


# --------------------------------------------------------------------------- handle


def test_handle_guards(fs):
    with pytest.raises(RuntimeError, match="no intake meta"):
        rsv.handle(ctx(event(), no_intake=True))
    with pytest.raises(RuntimeError, match="vanished"):
        rsv.handle(ctx(event()))


def test_handle_dry_run_writes_nothing(fs):
    plan = rsv.handle(ctx(event(), dry_run=True))
    assert plan.outcome == rsv.STATUS_RESERVED and fs.calls == []


def test_handle_reserved_books_cash_then_record_then_qr(fs):
    claimed(fs, event())
    plan = rsv.handle(ctx(event()))
    assert plan.cash_leg_row == 2
    leg = fs.tabs[(AGL, rsv.AGL_TX_TAB)][1]
    assert leg[0] == "20261225" and leg[2] == "Gary Teh" and leg[4] == "USD" and leg[5] == "Assets"
    assert leg[3] == 25 and isinstance(leg[3], int)  # a NUMBER, never text
    assert ("append", "/keys/ledger.json") in fs.keys
    row = sales(fs)[1]
    assert row[9] == "RESERVED" and row[17].startswith("RESERVATION: cash leg row 2; USD 25")
    qr = fs.tabs[(MAIN, rsv.QR_TAB)][2]
    assert qr[3] == "RESERVED" and qr[11] == "carla@example.com" and qr[26] == ""
    order = [c[1] for c in fs.calls]
    assert order == [AGL, OPS, MAIN]


def test_handle_cash_leg_failure_books_nothing(fs):
    claimed(fs, event())
    fs.fail_append = True
    with pytest.raises(RuntimeError, match="ledger down"):
        rsv.handle(ctx(event()))
    assert sales(fs)[1][9] == rsv.CLAIMED_BY  # still releasable: nothing was booked


def test_handle_append_without_range(fs):
    claimed(fs, event())
    fs.empty_append_response = True
    plan = rsv.handle(ctx(event()))
    assert plan.cash_leg_row == ""
    assert "cash leg NOT BOOKED" in sales(fs)[1][17]


def test_handle_reserved_without_ledger(fs):
    fs.tabs[(MAIN, rsv.QR_TAB)][2] = qr_row(ledger="")
    claimed(fs, event())
    plan = rsv.handle(ctx(event()))
    assert plan.cash_leg_row == ""
    assert [c[1] for c in fs.calls] == [OPS, MAIN]


def test_handle_ignored_writes_only_the_record(fs):
    text = event(**{"QR Code": "NOPE"})
    claimed(fs, text)
    plan = rsv.handle(ctx(text))
    assert plan.outcome == rsv.STATUS_IGNORED
    assert [c[1] for c in fs.calls] == [OPS]
    assert sales(fs)[1][9] == "IGNORED"


def test_formula_guard_on_ledger_text(fs):
    text = event(**{"Payment Collected By": "=HYPERLINK(1)"})
    claimed(fs, text)
    rsv.handle(ctx(text))
    assert fs.tabs[(AGL, rsv.AGL_TX_TAB)][1][2] == "'=HYPERLINK(1)"


# --------------------------------------------------------------------------- spec


def test_dedupe_key_and_spec():
    assert rsv.dedupe_key(event()) == QR
    assert rsv.dedupe_key("no tag") == ""
    spec = REGISTRY[rsv.FLOW]
    assert spec is rsv.SPEC
    assert spec.replaces_actions == ("processReservationTelegramLogs",)
    assert (
        spec.claim is rsv.claim
        and spec.release is rsv.release
        and spec.open_claims is rsv.open_claims
    )
