"""[KAN-317] tests for the native [STORE ADD EVENT] flow.

Every branch of ``truesight_dao_client/server/native/store_add.py`` runs against an
in-process fake of the sheets layer: nothing here touches a spreadsheet.
"""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import retail_field_report as rfr
from truesight_dao_client.server.native import store_add as sa
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
)
from truesight_dao_client.server.sheets import base as real_sheets

HL = sa.HIT_LIST_SPREADSHEET_ID
TG = sa.TELEGRAM_SPREADSHEET_ID
UPD = "Edgar_U77"
MSG = "M-77"
PK = "PUBKEY_BOB"

FULL_HEADERS = (
    ["Shop Name", "Status", "Priority", "Address", "City", "State", "Shop Type", "Phone", "Email"]
    + ["Website", "Instagram", "Notes", "Sales Process Notes", "Latitude", "Longitude"]
    + ["Contact Date", "Contact Method", "Status Updated By", "Status Updated Date", "Store Key"]
    + list(sa.HIT_LIST_OPENING_HOUR_HEADERS)
    + [sa.GOOGLE_LISTING_HEADER]
)


def event(sig: str | None = PK, **over) -> str:
    fields = {
        "Shop Name": "Cacao Corner",
        "Address": "1 Main St",
        "City": "Tacoma",
        "State": "WA",
        "Shop Type": "Cafe",
        "Status": None,
        "Phone": "+1 555 0100",
        "Referred By": "Ana",
        "Notes": "Loves single origin",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    tail = (
        f"\n--------\n\nMy Digital Signature: {sig}\n\nRequest Transaction ID: TX-77\n"
        if sig
        else ""
    )
    return f"{sa.TAG}\n\nnot a label\n{body}{tail}"


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


_A1 = re.compile(
    r"^'(?P<tab>(?:[^']|'')+)'(?:!(?P<c1>[A-Z]+)(?P<r1>\d*)(?::(?P<c2>[A-Z]+)(?P<r2>\d*))?)?$"
)


class FakeSheets:
    quoted_prefix = staticmethod(real_sheets.quoted_prefix)
    appended_rows = staticmethod(real_sheets.appended_rows)

    def __init__(self):
        self.tabs: dict = {}
        self.calls: list = []
        self.empty_append_response = False

    @staticmethod
    def _parse(rng):
        m = _A1.match(rng)
        assert m, rng
        tab = m["tab"].replace("''", "'")
        if not m["c1"]:
            return tab, 0, 1, 10_000, None
        c1 = _col(m["c1"])
        r1 = int(m["r1"]) if m["r1"] else 1
        c2 = _col(m["c2"]) if m["c2"] else c1
        r2 = int(m["r2"]) if m["r2"] else (r1 if not m["c2"] else None)
        return tab, c1, r1, c2, r2

    def get_values(self, sid, rng, *a, **k):
        tab, c1, r1, c2, r2 = self._parse(rng)
        if (sid, tab) not in self.tabs:
            raise RuntimeError(f"Unable to parse range: {rng}")
        grid = self.tabs[(sid, tab)]
        last = len(grid) if r2 is None else min(r2, len(grid))
        return [list(row[c1 : c2 + 1]) for row in grid[r1 - 1 : last]]

    def append_row_raw(self, sid, rng, row, *a, **k):
        tab = self._parse(rng)[0]
        self.calls.append(("append", tab))
        grid = self.tabs[(sid, tab)]
        grid.append(list(row))
        if self.empty_append_response:
            return {}
        n = len(grid)
        return {"updates": {"updatedRange": f"'{tab}'!A{n}:Z{n}"}}

    def batch_update(self, sid, data, *a, **k):
        self.calls.append(("batch_update", tuple(d["range"] for d in data)))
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

    def update_cell(self, sid, rng, value, *a, **k):
        self.batch_update(sid, [{"range": rng, "values": [[value]]}])

    def grid(self, sid, tab):
        return self.tabs[(sid, tab)]


def _hit_row(**cells):
    row = [""] * len(FULL_HEADERS)
    for header, value in cells.items():
        row[FULL_HEADERS.index(header.replace("_", " "))] = value
    return row


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    fake.tabs[(HL, sa.HIT_LIST_SHEET)] = [
        list(FULL_HEADERS),
        _hit_row(Shop_Name="Old Shop", City="Seattle", Store_Key="old-shop__seattle"),
        [""] * 3,  # a blank row is skipped
    ]
    fake.tabs[(HL, sa.DAPP_REMARKS_SHEET)] = [list(rfr.DAPP_BASE_HEADERS + rfr.DAPP_LINK_HEADERS)]
    fake.tabs[(TG, sa.STORE_ADDS_SHEET)] = [list(sa.STORE_ADDS_HEADERS)]
    monkeypatch.setattr(sa, "sheets", fake)
    monkeypatch.setattr(rfr, "sheets", fake)
    return fake


def meta(text="", update_id=UPD) -> IntakeMeta:
    return IntakeMeta(text=text, update_id=update_id, message_id=MSG)


def ctx(text, dry_run=False, no_intake=False):
    return NativeContext(
        text=text,
        flow=sa.FLOW,
        mode="on",
        dry_run=dry_run,
        intake=None if no_intake else meta(text),
    )


def adds(fs):
    return fs.grid(TG, sa.STORE_ADDS_SHEET)


def claimed(fs, text):
    sa.claim(meta(text))
    fs.calls.clear()


# --------------------------------------------------------------------------- utils


def test_utils():
    assert sa._cell([None], 0) == ""
    assert sa._cell([], 0) == ""
    assert sa._s(None) == ""
    assert sa._text("=1") == "'=1"
    assert sa._text(1) == 1
    assert re.match(r"^\d{4}-\d\d-\d\dT.*Z$", sa._now())
    assert sa._col_letter(0) == "A"
    assert sa._col_letter(48) == "AV"
    c = ctx("x", no_intake=True)
    assert sa._update_id(c) == "" and sa._message_id(c) == ""
    assert sa._index_of(["a"], "b") == -1


def test_store_key():
    assert sa.normalize_for_key(None) == ""
    assert sa.normalize_for_key("") == ""
    assert sa.normalize_for_key("  Cacão  Corner! ") == "caco-corner"
    assert sa.create_store_key("Cacao Corner", "", "Tacoma", None) == "cacao-corner__tacoma"


def test_parse():
    assert sa.parse("no tag").error == "Missing event tag."
    fields = sa.parse(event()).fields
    assert fields["shop_name"] == "Cacao Corner"
    assert fields["referred_by"] == "Ana"
    assert "my_digital_signature" not in fields
    assert sa.parse(f"{sa.TAG}\nShop Name: X").fields == {"shop_name": "X"}


def test_store_adds_row():
    row = sa.store_adds_row(update_id=UPD, status="added", hit_list_row=None, notes="=x")
    assert len(row) == sa.STORE_ADDS_WIDTH
    assert row[1] == UPD and row[3] == "added" and row[9] == "" and row[13] == "'=x"
    assert sa.store_adds_row(hit_list_row=12)[9] == "12"


# --------------------------------------------------------------------------- claims


def test_claim_release_open_claims(fs):
    with pytest.raises(NotApplicable, match="no update id"):
        sa.claim(meta(update_id=""))
    adds(fs).append(sa.store_adds_row(update_id="OTHER", status="added"))
    sa.claim(meta())
    assert adds(fs)[2][1] == UPD and adds(fs)[2][3] == sa.CLAIMED and adds(fs)[2][2] == MSG
    with pytest.raises(NotApplicable, match="already on"):
        sa.claim(meta())
    assert sa.open_claims() == [UPD]
    sa.release(meta())
    assert adds(fs)[2] == [""] * sa.STORE_ADDS_WIDTH
    assert sa.open_claims() == []
    sa.release(meta())  # nothing left


def test_store_adds_tab_empty(fs):
    fs.tabs[(TG, sa.STORE_ADDS_SHEET)] = []
    assert sa._store_adds_rows() == []


# --------------------------------------------------------------------------- hit list helpers


def test_read_grid_requires_header(fs):
    fs.tabs[(HL, sa.HIT_LIST_SHEET)] = []
    with pytest.raises(RuntimeError, match="no header row"):
        sa._read_grid()


def test_missing_header_writes():
    assert sa._missing_header_writes(list(FULL_HEADERS), len(FULL_HEADERS)) == []
    writes = sa._missing_header_writes(["Shop Name", ""], 3)
    assert writes[0] == {"range": "'Hit List'!D1", "values": [["Store Key"]]}
    assert writes[-1]["values"] == [[sa.GOOGLE_LISTING_HEADER]]
    assert len(writes) == 16


def test_scan_requires_shop_name():
    with pytest.raises(RuntimeError, match="Shop Name"):
        sa._scan([["City"]], ["City"], "k")


def test_scan_backfills_until_match():
    headers = ["Shop Name", "City", "Store Key", "Status"]
    grid = [
        headers,
        ["A Shop", "Tacoma", "", ""],  # backfilled, no match
        ["B Shop", "Tacoma", "B-SHOP__TACOMA", "Partnered"],  # stored key, case-insensitive
        ["C Shop", "Tacoma", "", ""],  # never reached
    ]
    backfills, match = sa._scan(grid, headers, "b-shop__tacoma")
    assert backfills == [{"range": "'Hit List'!C2", "values": [["a-shop__tacoma"]]}]
    assert match == (3, "B Shop", "Partnered")


def test_scan_without_key_column():
    headers = ["Shop Name", "City"]
    backfills, match = sa._scan([headers, ["A Shop", "Tacoma"]], headers, "a-shop__tacoma")
    assert backfills == [] and match == (2, "A Shop", "")
    _, match = sa._scan([headers, ["!!!", ""]], headers, "x")
    assert match is None


def test_touch_count_formula():
    f = sa.touch_count_formula(9, "warmup")
    assert f.startswith("=IF($AD9<>\"\", COUNTIFS('Email Agent Follow Up'!$C:$C, $AD9,")
    assert f.endswith("'Email Agent Follow Up'!$J:$J, \"warmup\"), 0))")


def test_build_row_optional_fields():
    headers = ["Shop Name", "Sales Process Notes", "Monday Open", sa.GOOGLE_LISTING_HEADER, "Notes"]
    index = {h: i for i, h in enumerate(headers)}
    kw = dict(
        shop_name="S",
        address="",
        city="",
        state="",
        shop_type="",
        store_status="Research",
        submitted_by="",
        store_key="s",
    )
    row = sa._build_row(
        headers, index, {"monday_open": "09:00", "google_listing": "OPERATIONAL"}, remarks="", **kw
    )
    assert row[0] == "S"
    assert row[1].count("\n") == 0 and row[1].endswith("| DApp] Added via DApp.")
    assert row[2] == "09:00" and row[3] == "OPERATIONAL"
    assert row[4].endswith(" by DApp.")
    row = sa._build_row(headers, index, {}, remarks="hi", **kw)
    assert row[1].count("\n") == 1 and "| DApp] hi\n" in row[1]
    assert row[2] == "" and row[3] == ""


# --------------------------------------------------------------------------- handle: errors


def test_handle_no_tag_records_error(fs):
    text = "Shop Name: X"
    claimed(fs, text)
    plan = sa.handle(ctx(text))
    assert plan.outcome == sa.ERROR and plan.error_message == "Missing event tag."
    assert adds(fs)[1][3] == sa.ERROR


def test_handle_missing_shop_name(fs):
    text = event(**{"Shop Name": None})
    claimed(fs, text)
    plan = sa.handle(ctx(text))
    assert plan.error_message == "Missing required field: shop_name"
    row = adds(fs)[1]
    assert row[3] == sa.ERROR and row[4] == "" and row[11] == PK and row[14] == plan.error_message


def test_handle_missing_location(fs):
    text = event(Address=None, City=None, State=None)
    claimed(fs, text)
    plan = sa.handle(ctx(text))
    assert plan.error_message.startswith("At least one of address / city / state")
    assert adds(fs)[1][4] == "Cacao Corner"


def test_handle_empty_store_key(fs):
    text = event(**{"Shop Name": "!!!", "Address": "@@", "City": None, "State": None})
    claimed(fs, text)
    plan = sa.handle(ctx(text))
    assert plan.error_message == "Missing required fields to determine uniqueness"
    assert len(fs.grid(HL, sa.HIT_LIST_SHEET)) == 3


def test_handle_dry_run_error_writes_nothing(fs):
    plan = sa.handle(ctx(event(**{"Shop Name": None}), dry_run=True))
    assert plan.outcome == sa.ERROR and fs.calls == []


def test_handle_guards(fs):
    with pytest.raises(RuntimeError, match="no intake meta"):
        sa.handle(ctx(event(**{"Shop Name": None}), no_intake=True))
    with pytest.raises(RuntimeError, match="is gone"):
        sa.handle(ctx(event(**{"Shop Name": None})))


# --------------------------------------------------------------------------- handle: duplicate


def test_handle_duplicate(fs):
    text = event(**{"Shop Name": "Old Shop", "Address": None, "City": "Seattle", "State": None})
    claimed(fs, text)
    plan = sa.handle(ctx(text))
    assert plan.outcome == sa.DUPLICATE and plan.hit_list_row == 2
    row = adds(fs)[1]
    assert row[3] == sa.DUPLICATE and row[9] == "2" and row[10] == "Old Shop"
    assert row[12] == "Ana" and row[13] == "Loves single origin"
    assert len(fs.grid(HL, sa.HIT_LIST_SHEET)) == 3


def test_handle_duplicate_dry_run(fs):
    fs.grid(HL, sa.HIT_LIST_SHEET)[1][FULL_HEADERS.index("Store Key")] = ""
    text = event(**{"Shop Name": "Old Shop", "Address": None, "City": "Seattle", "State": None})
    plan = sa.handle(ctx(text, dry_run=True))
    assert plan.outcome == sa.DUPLICATE
    assert fs.calls == []  # the backfill is planned, never written


# --------------------------------------------------------------------------- handle: added


def test_handle_adds_store(fs):
    claimed(fs, event())
    plan = sa.handle(ctx(event()))
    assert plan.outcome == sa.ADDED and plan.hit_list_row == 4
    hit = fs.grid(HL, sa.HIT_LIST_SHEET)
    new = hit[3]
    h = FULL_HEADERS.index
    assert new[h("Shop Name")] == "Cacao Corner"
    assert new[h("Status")] == "Research" and new[h("Priority")] == "Medium"
    assert new[h("Phone")] == "'+1 555 0100"
    assert new[h("Store Key")] == "cacao-corner__1-main-st__tacoma__wa"
    assert new[h("Status Updated By")] == PK
    assert "] Referred by Ana — Loves single origin\n" in new[h("Sales Process Notes")]
    assert new[sa.HIT_LIST_COL_AU - 1].startswith('=IF($AD4<>""')
    assert "follow_up" in new[sa.HIT_LIST_COL_AV - 1]
    # the blank-key row above was not touched; Old Shop already had its key
    dapp = fs.grid(HL, sa.DAPP_REMARKS_SHEET)[1]
    assert dapp[1] == "Cacao Corner" and dapp[3] == "Referred by Ana — Loves single origin"
    assert dapp[4] == PK and dapp[6] == "Yes"
    row = adds(fs)[1]
    assert row[3] == sa.ADDED and row[9] == "" and row[8] == "Cafe" and row[11] == PK


def test_handle_adds_with_header_writes_backfills_and_status(fs):
    fs.tabs[(HL, sa.HIT_LIST_SHEET)] = [
        ["Shop Name", "City", "Store Key", "Status"],
        ["Old Shop", "Seattle", "", "Prospect"],
    ]
    text = event(sig=None, Status="Contacted", **{"Referred By": None, "Notes": None})
    claimed(fs, text)
    plan = sa.handle(ctx(text))
    assert plan.outcome == sa.ADDED
    hit = fs.grid(HL, sa.HIT_LIST_SHEET)
    assert hit[0][4] == "Monday Open" and hit[0][-1] == sa.GOOGLE_LISTING_HEADER
    assert hit[1][2] == "old-shop__seattle"  # backfilled
    assert hit[2][3] == "Contacted"
    dapp = fs.grid(HL, sa.DAPP_REMARKS_SHEET)[1]
    assert dapp[3] == "" and dapp[4] == ""


def test_handle_add_without_append_range(fs, caplog):
    fs.empty_append_response = True
    claimed(fs, event())
    plan = sa.handle(ctx(event()))
    assert plan.outcome == sa.ADDED and plan.hit_list_row is None
    assert "AU/AV formulas not written" in caplog.text
    assert len(fs.grid(HL, sa.HIT_LIST_SHEET)[3]) == len(FULL_HEADERS)


def test_handle_add_dry_run(fs):
    plan = sa.handle(ctx(event(), dry_run=True))
    assert plan.outcome == sa.ADDED and plan.hit_list_row is None
    assert fs.calls == []
    assert plan.as_dict()["outcome"] == sa.ADDED


# --------------------------------------------------------------------------- spec


def test_dedupe_key_and_spec():
    assert sa.dedupe_key(event()) == "TX-77"
    assert sa.dedupe_key("") == ""
    spec = REGISTRY[sa.FLOW]
    assert spec is sa.SPEC
    assert spec.replaces_actions == ("processStoreAddsFromTelegramChatLogs",)
    assert (
        spec.claim is sa.claim and spec.release is sa.release and spec.open_claims is sa.open_claims
    )
