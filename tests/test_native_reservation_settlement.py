"""[KAN-320 part 2] tests for the native [RESERVATION SETTLEMENT EVENT] flow."""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from truesight_dao_client.server.native import reservation as rsv
from truesight_dao_client.server.native import reservation_settlement as rs
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
)
from truesight_dao_client.server.sheets import base as real_sheets

OPS, MAIN = rsv.OPS_SHEET_ID, rsv.MAIN_LEDGER_ID
AGL = "1AGL9ledgerSheetId_abc"
AGL_URL = f"https://docs.google.com/spreadsheets/d/{AGL}/edit#gid=0"
QR = "2024OSCAR_20251201_7"
UPD, MSG = "Edgar_U901", "M-901"
NOW = datetime(2026, 12, 25, 20, 0, 0, tzinfo=timezone.utc)

_A1 = re.compile(
    r"^'(?P<tab>(?:[^']|'')+)'!(?P<c1>[A-Z]+)(?P<r1>\d*)(?::(?P<c2>[A-Z]+)(?P<r2>\d*))?$"
)


def _col(letters):
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def event(**over) -> str:
    fields = {"QR Code": QR, "Buyer Email": "buyer@example.com", "Note": "picked up, payment done"}
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    return f"[RESERVATION SETTLEMENT EVENT]\n{body}\n--------\nMy Digital Signature: PK\n"


class FakeSheets:
    quoted_prefix = staticmethod(real_sheets.quoted_prefix)
    appended_rows = staticmethod(real_sheets.appended_rows)

    def __init__(self):
        self.tabs: dict = {}
        self.calls: list = []
        self.fail_legs = False

    @staticmethod
    def _parse(rng):
        m = _A1.match(rng)
        assert m, rng
        c1 = _col(m["c1"])
        r1 = int(m["r1"]) if m["r1"] else 1
        c2 = _col(m["c2"]) if m["c2"] else c1
        r2 = int(m["r2"]) if m["r2"] else (r1 if not m["c2"] else None)
        return m["tab"].replace("''", "'"), c1, r1, c2, r2

    def get_values(self, sid, rng, *a, **k):
        tab, c1, r1, c2, r2 = self._parse(rng)
        grid = self.tabs.get((sid, tab))
        if grid is None:
            return None
        last = len(grid) if r2 is None else min(r2, len(grid))
        return [list(row[c1 : c2 + 1]) for row in grid[r1 - 1 : last]]

    def sheet_id(self, sid, tab, key_path=None):
        if (sid, tab) not in self.tabs:
            raise KeyError(tab)
        return 0

    def append_row_raw(self, sid, rng, row, key_path=None):
        self.calls.append(("append", sid))
        self.tabs[(sid, self._parse(rng)[0])].append(list(row))
        return {}

    def append_rows(self, sid, rng, rows, key_path=None):
        tab = self._parse(rng)[0]
        self.calls.append(("append_rows", sid, key_path))
        if self.fail_legs:
            raise RuntimeError("ledger down")
        grid = self.tabs[(sid, tab)]
        first = len(grid) + 1
        grid.extend(list(r) for r in rows)
        return {"updates": {"updatedRange": f"'{tab}'!A{first}:G{len(grid)}"}}

    def batch_update(self, sid, data, *a, **k):
        self.calls.append(("batch_update", sid))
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


def qr_row(code=QR, status="RESERVED", ledger=AGL_URL, holder="Kirsten", owner=""):
    row = [""] * 30
    row[0], row[2], row[3], row[8], row[11], row[20] = (
        code,
        ledger,
        status,
        "Oscar 50g bar",
        owner,
        holder,
    )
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
    monkeypatch.setattr(rs, "sheets", fake)
    monkeypatch.setattr(rsv, "resolve_redirect", lambda url: "")
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", "/keys/ledger.json")
    return fake


@pytest.fixture
def notices(monkeypatch):
    sent = []
    monkeypatch.setattr(rs, "_notify", lambda plan: sent.append(plan.settlement.qr_code))
    return sent


def meta(text="", update_id=UPD, message_id=MSG):
    return IntakeMeta(text=text, update_id=update_id, message_id=message_id)


def ctx(text, dry_run=False, no_intake=False):
    return NativeContext(
        text=text,
        flow=rs.FLOW,
        mode="on",
        dry_run=dry_run,
        intake=None if no_intake else meta(text),
    )


def sales(fs):
    return fs.tabs[(OPS, rsv.SALES_TAB)]


def qr(fs):
    return fs.tabs[(MAIN, rsv.QR_TAB)][2]


def run(fs, text):
    rs.claim(meta(text))
    return rs.handle(ctx(text))


# --------------------------------------------------------------------------- helpers


def test_safe_remark_and_agl():
    assert rs.safe_remark("Sold!  the SALES   purchase, payment ok") == "! the , ok"
    assert rs.safe_remark(None) == ""
    assert rs.agl_contract_name("https://agroverse.shop/agl6") == "agl6"
    assert rs.agl_contract_name("https://truesight.me/sunmint/agl9") == "agl9"
    assert rs.agl_contract_name(AGL_URL) == "" and rs.agl_contract_name(None) == ""


def test_parse_event():
    assert rs.parse_event("[SALES EVENT]") is None
    ev = rs.parse_event(event(Note="(none)").lower().replace("2024oscar", "2024OSCAR"))
    assert ev.qr_code == QR and ev.note == "" and ev.buyer_email == "buyer@example.com"


def test_leg_values_shape():
    plan = rs.Plan(
        message="=sold to x",
        sales_date="20261225",
        holder="Kirsten",
        inventory_type="Bar",
        agl="agl6",
    )
    assert rs.leg_values(plan) == [
        ["20261225", "'= to x", "Kirsten", -1, "Bar", "", True],
        [
            "20261225",
            "'= to x",
            "SunMint Tree Planting Contract - agl6",
            1,
            "Cacao Tree To Be Planted",
            "Liability",
            True,
        ],
    ]


# --------------------------------------------------------------------------- plans


def test_plan_settles(fs):
    plan = rs.build_plan(meta(event()), now=NOW)
    assert (
        plan.outcome == "SOLD"
        and plan.holder == "Kirsten"
        and plan.inventory_type == "Oscar 50g bar"
    )
    assert plan.agl == "agl4"  # col C is a docs URL, so the Apps Script default
    assert plan.owner_email == "buyer@example.com"
    assert plan.ledger == {"spreadsheet_id": AGL, "tab": "Transactions"}
    assert plan.qr_cells == {"D3": "SOLD", "AA3": "2026-12-25 12:00:00"}
    assert plan.sales_date == "20261225"


def test_plan_owner_email_from_qr_and_agl_from_shortcut(fs, monkeypatch):
    fs.tabs[(MAIN, rsv.QR_TAB)][2] = qr_row(
        ledger="https://agroverse.shop/agl6", owner="owner@example.com"
    )
    monkeypatch.setattr(rsv, "resolve_redirect", lambda url: AGL_URL)
    plan = rs.build_plan(meta(event()))
    assert (
        plan.agl == "agl6"
        and plan.owner_email == "owner@example.com"
        and plan.ledger["spreadsheet_id"] == AGL
    )


def test_plan_without_ledger(fs, monkeypatch):
    fs.tabs[(MAIN, rsv.QR_TAB)][2] = qr_row(ledger="https://agroverse.shop/agl6")
    assert rs.build_plan(meta(event())).ledger == {}
    del fs.tabs[(AGL, rsv.AGL_TX_TAB)]
    monkeypatch.setattr(rsv, "resolve_redirect", lambda url: AGL_URL)
    assert rs.build_plan(meta(event())).ledger == {}


@pytest.mark.parametrize(
    "text", ["[SALES EVENT]", event(**{"QR Code": None}), event(**{"QR Code": "NOPE"})]
)
def test_plan_ignored_missing(fs, text):
    plan = rs.build_plan(meta(text))
    assert plan.outcome == "IGNORED" and plan.remark == rs.REMARK_MISSING


@pytest.mark.parametrize("status, shown", [("SOLD", "SOLD"), ("", "blank"), ("minted", "MINTED")])
def test_plan_ignored_not_reserved(fs, status, shown):
    fs.tabs[(MAIN, rsv.QR_TAB)][2] = qr_row(status=status)
    plan = rs.build_plan(meta(event()))
    assert plan.remark == f"IGNORED: QR {QR} is {shown}, not RESERVED - nothing to settle."


# --------------------------------------------------------------------------- handle


def test_handle_settles_in_money_safe_order(fs, notices):
    plan = run(fs, event())
    legs = fs.tabs[(AGL, rsv.AGL_TX_TAB)]
    assert [r[2:6] for r in legs[1:]] == [
        ["Kirsten", -1, "Oscar 50g bar", ""],
        ["SunMint Tree Planting Contract - agl4", 1, "Cacao Tree To Be Planted", "Liability"],
    ]
    assert "payment" not in legs[1][1].lower()
    row = sales(fs)[1]
    assert row[0] == UPD and row[1] == MSG and row[9] == "SOLD" and row[11] == "buyer@example.com"
    assert row[17] == (
        "SETTLEMENT: goods legs rows 2,3 (-1 Oscar 50g bar off Kirsten; +1 Cacao Tree To Be "
        "Planted liability); note: picked up, done; QR -> SOLD, buyer notified."
    )
    assert qr(fs)[3] == "SOLD" and qr(fs)[26]
    assert [c[0] for c in fs.calls[-3:]] == ["append_rows", "batch_update", "batch_update"]
    assert fs.calls[-3][2] == "/keys/ledger.json"
    assert plan.leg_rows == "2,3" and notices == [QR]
    assert rs.open_claims() == []


def test_handle_not_booked_without_ledger(fs, notices):
    fs.tabs[(MAIN, rsv.QR_TAB)][2] = qr_row(ledger="")
    plan = run(fs, event(Note=None))
    assert plan.leg_rows == "" and "goods legs rows NOT BOOKED" in sales(fs)[1][17]
    assert sales(fs)[1][17].endswith("liability); QR -> SOLD, buyer notified.")
    assert qr(fs)[3] == "SOLD"


def test_handle_ignored_writes_only_the_sales_row(fs, notices):
    fs.tabs[(MAIN, rsv.QR_TAB)][2] = qr_row(status="MINTED")
    plan = run(fs, event())
    assert plan.outcome == "IGNORED" and sales(fs)[1][9] == "IGNORED" and sales(fs)[1][11] == ""
    assert qr(fs)[3] == "MINTED" and notices == [] and len(fs.tabs[(AGL, rsv.AGL_TX_TAB)]) == 1


def test_handle_legs_failure_leaves_claim_releasable(fs, notices):
    fs.fail_legs = True
    rs.claim(meta(event()))
    with pytest.raises(RuntimeError, match="ledger down"):
        rs.handle(ctx(event()))
    assert sales(fs)[1][9] == rs.CLAIMED_BY and rs.open_claims() == [UPD]
    rs.release(meta(event()))
    assert sales(fs)[1][:2] == ["", ""] and sales(fs)[1][9] == rs.RELEASED_BY


def test_handle_dry_run_and_errors(fs, notices):
    assert rs.handle(ctx(event(), dry_run=True)).outcome == "SOLD"
    assert len(sales(fs)) == 1 and notices == []
    with pytest.raises(RuntimeError, match="no intake meta"):
        rs.handle(ctx(event(), no_intake=True))
    with pytest.raises(RuntimeError, match="vanished"):
        rs.handle(ctx(event()))


# --------------------------------------------------------------------------- claims


def test_claim_refusals(fs):
    with pytest.raises(NotApplicable, match="no message id"):
        rs.claim(meta(event(), message_id=" "))
    sales(fs).append(["x", MSG])
    with pytest.raises(NotApplicable, match="already on"):
        rs.claim(meta(event()))


def test_release_guards(fs, notices, caplog):
    rs.release(meta(event()))
    assert "no claim row" in caplog.text
    run(fs, event())
    rs.release(meta(event()))
    assert "NOT releasing" in caplog.text and sales(fs)[1][9] == "SOLD"


def test_open_claims_ignores_part_one_claims(fs):
    sales(fs).append(["U-part1", "M-1"] + [""] * 7 + [rsv.CLAIMED_BY])
    sales(fs).append(["", "M-2"] + [""] * 7 + [rs.CLAIMED_BY])
    rs.claim(meta(event()))
    assert rs.open_claims() == [UPD]


# --------------------------------------------------------------------------- notify + spec


class _Resp:
    status_code = 200


def test_notify(monkeypatch):
    plan = rs.Plan(settlement=rs.Settlement(qr_code=QR, buyer_email="buyer@example.com"), holder="")
    monkeypatch.delenv(rs.TOKEN_ENV, raising=False)
    rs._notify(plan)  # no token: skipped
    monkeypatch.setenv(rs.TOKEN_ENV, "tok")
    sent = {}
    monkeypatch.setattr(
        rs.requests, "post", lambda url, json, timeout: sent.update(url=url, body=json) or _Resp()
    )
    rs._notify(plan)
    assert sent["url"] == "https://api.telegram.org/bottok/sendMessage"
    assert sent["body"]["chat_id"] == rs.DAO_GROUP_CHAT_ID
    assert sent["body"]["text"].startswith(
        f"{QR}\n\n Transactions for QR code by  have been completed"
    )
    assert "@" not in sent["body"]["text"]

    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(rs.requests, "post", boom)
    rs._notify(plan)  # never raises


def test_dedupe_key_and_spec():
    assert rs.dedupe_key(event()) == QR and rs.dedupe_key("x") == ""
    spec = REGISTRY[rs.FLOW]
    assert spec is rs.SPEC and spec.claim is rs.claim and spec.release is rs.release
    assert spec.replaces_actions == ("processReservationSettlementTelegramLogs",)
