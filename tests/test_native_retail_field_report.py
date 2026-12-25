"""[KAN-317] tests for the native [RETAIL FIELD REPORT EVENT] flow.

Every branch of ``truesight_dao_client/server/native/retail_field_report.py`` runs against
an in-process fake of the sheets layer: nothing here touches a spreadsheet.
"""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import retail_field_report as rfr
from truesight_dao_client.server.native.base import (
    REGISTRY,
    IntakeMeta,
    NativeContext,
    NotApplicable,
)
from truesight_dao_client.server.sheets import base as real_sheets

HL = rfr.HIT_LIST_ID
UPD = "SFR_20261225000000"
PK = "PUBKEY_ALICE"
SHOP = "Hawthorn & Honey"

HIT_HEADERS = [
    "Shop Name",
    "Status",
    "Shop Type",
    "Instagram",
    "Owner Name",
    "Contact Person",
    "Email",
    "Cell Phone",
    "Phone",
    "Website",
    "Follow Up Date",
    "Visit Date",
    "Contact Date",
    "Contact Method",
    "Sales Process Notes",
    "Deferred Until",
    "Status Updated By",
    "Status Updated Date",
]
DAPP_HEADERS = rfr.DAPP_BASE_HEADERS + rfr.DAPP_LINK_HEADERS
REPORT_HEADERS = ["created_at_utc"] + [""] * 13


def report_text(sig: str | None = PK, **over) -> str:
    fields = {
        "Shop Name": SHOP,
        "New Status": "Partnered",
        "Store Key": "hawthorn-honey__tacoma",
        "Update ID": UPD,
        "Remarks": "Met the owner",
        "Attachment GitHub URL": "https://github.com/TrueSightDAO/x/blob/main/store/a.jpg",
        "Attachment Raw URL": "https://raw.githubusercontent.com/TrueSightDAO/x/main/store/a.jpg",
        "Attachment Filename": "a.jpg",
        "Attachment MIME Type": "image/jpeg",
    }
    fields.update(over)
    body = "\n".join(f"- {k}: {v}" for k, v in fields.items() if v is not None)
    tail = f"\n--------\n\nMy Digital Signature: {sig}\n" if sig else "\n--------\n"
    return f"{rfr.TAG}\n{body}{tail}"


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


_A1 = re.compile(
    r"^'(?P<tab>(?:[^']|'')+)'(?:!(?P<c1>[A-Z]+)(?P<r1>\d*)(?::(?P<c2>[A-Z]+)(?P<r2>\d*))?)?$"
)


class FakeSheets:
    """The sheets primitives retail_field_report uses, over in-memory grids."""

    quoted_prefix = staticmethod(real_sheets.quoted_prefix)

    def __init__(self):
        self.tabs: dict = {}
        self.calls: list = []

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
        self.tabs[(sid, tab)].append(list(row))

    def _put(self, sid, rng, vals):
        tab, c1, r1, _c2, _r2 = self._parse(rng)
        grid = self.tabs[(sid, tab)]
        for dr, row_vals in enumerate(vals):
            while len(grid) < r1 + dr:
                grid.append([])
            row = grid[r1 + dr - 1]
            while len(row) < c1 + len(row_vals):
                row.append("")
            for dc, v in enumerate(row_vals):
                row[c1 + dc] = v

    def batch_update(self, sid, data, *a, **k):
        self.calls.append(("batch_update", [d["range"] for d in data]))
        for item in data:
            self._put(sid, item["range"], item["values"])

    def update_cell(self, sid, rng, value, *a, **k):
        self.calls.append(("update_cell", rng))
        self._put(sid, rng, [[value]])

    def sheets_service(self):
        fake = self

        class _Req:
            def __init__(self, body):
                self.body = body

            def execute(self):
                for req in self.body["requests"]:
                    title = req["addSheet"]["properties"]["title"]
                    fake.tabs[(HL, title)] = []
                return {}

        class _Spreadsheets:
            def batchUpdate(self, spreadsheetId, body):
                fake.calls.append(("add_sheet", spreadsheetId))
                return _Req(body)

        class _Service:
            def spreadsheets(self):
                return _Spreadsheets()

        return _Service()

    # helpers for tests
    def grid(self, tab):
        return self.tabs[(HL, tab)]


@pytest.fixture
def fs(monkeypatch):
    fake = FakeSheets()
    fake.tabs[(HL, rfr.HIT_LIST_TAB)] = [
        list(HIT_HEADERS),
        ["Other Shop", "Prospect"],
        [SHOP, "Prospect"] + [""] * 12 + ["old note"],
    ]
    fake.tabs[(HL, rfr.REPORTS_TAB)] = [list(REPORT_HEADERS)]
    fake.tabs[(HL, rfr.DAPP_REMARKS_TAB)] = [list(DAPP_HEADERS)]
    monkeypatch.setattr(rfr, "sheets", fake)
    return fake


def ctx(text: str, dry_run: bool = False) -> NativeContext:
    meta = IntakeMeta(text=text, update_id="Edgar_U1", message_id="M1")
    return NativeContext(text=text, flow=rfr.FLOW, mode="on", dry_run=dry_run, intake=meta)


def meta(text: str) -> IntakeMeta:
    return IntakeMeta(text=text, update_id="Edgar_U1", message_id="M1")


# --------------------------------------------------------------------------- helpers


def test_small_helpers():
    assert rfr._s(None) == ""
    assert rfr._s("  x ") == "x"
    assert rfr._text("=SUM(A1)") == "'=SUM(A1)"
    assert rfr._text("+55 11") == "'+55 11"
    assert rfr._text("plain") == "plain"
    assert rfr._text(5) == 5
    assert rfr._col_letter(1) == "A"
    assert rfr._col_letter(27) == "AA"
    assert rfr._cell(["a"], 0) == "a"
    assert rfr._cell(["a"], 3) == ""
    assert rfr._cell(None, 0) == ""
    assert rfr._now_iso().endswith("Z")
    assert re.match(r"^\d\d/\d\d/\d{4} \d\d:\d\d:\d\d$", rfr._now_sheet_date())


def test_parse_body_only():
    assert rfr.parse("") == {}
    text = (
        f"{rfr.TAG}\n\n- Shop Name: A\nNew Status: B\nnot a label line\n"
        "- Follow Up Date: 2026-12-30\n--------\nMy Digital Signature: PK\nIgnored: x\n"
    )
    out = rfr.parse(text)
    assert out == {"shop_name": "A", "new_status": "B", "follow_up_date": "2026-12-30"}
    # no separator: the whole text is the body
    assert rfr.parse("Shop Name: Z") == {"shop_name": "Z"}


def test_signature_and_ids():
    assert rfr.signature(report_text()) == PK
    assert rfr.signature("") == ""
    assert rfr.submission_id(report_text()) == PK
    assert rfr.submission_id(report_text(sig=None, **{"My Digital Signature": "B1"})) == "B1"
    assert rfr.submission_id(report_text(sig=None, **{"Digital Signature": "B2"})) == "B2"
    assert rfr.submission_id(report_text(sig=None)) == ""
    assert rfr.dedupe_key(report_text()) == UPD


def test_derive_github_path():
    assert rfr.derive_github_path("") == ""
    url = "https://github.com/TrueSightDAO/x/blob/main/store/a/b.jpg"
    assert rfr.derive_github_path(url) == "store/a/b.jpg"
    tree = "https://github.com/o/r/tree/dev/dir"
    assert rfr.derive_github_path(tree) == "dir"


def test_is_claim():
    row = [""] * 14
    row[rfr.DEDUP_COL] = UPD
    assert rfr._is_claim(row)
    assert rfr._is_claim([""] * 6 + [UPD])
    row[0] = "2026"
    assert not rfr._is_claim(row)


# --------------------------------------------------------------------------- reports tab


def test_append_and_fill_report_rows(fs):
    params = rfr._report_params(rfr.parse(report_text()), UPD, PK)
    aid = rfr.append_stores_visits_field_report_row_(params)
    grid = fs.grid(rfr.REPORTS_TAB)
    assert grid[1][1] == aid
    assert grid[1][rfr.DEDUP_COL] == UPD
    assert len(grid[1]) == rfr.REPORTS_WIDTH
    aid2 = rfr.fill_stores_visits_field_report_row_(2, params)
    assert grid[1][1] == aid2 and aid2 != aid
    assert fs.calls[-1] == ("batch_update", [f"'{rfr.REPORTS_TAB}'!A2:N2"])


def test_report_params_raw_falls_back_to_blob_and_truncates():
    fields = rfr.parse(report_text(**{"Attachment Raw URL": None, "Remarks": "x" * 2500}))
    params = rfr._report_params(fields, UPD, PK)
    assert params["github_raw_url"] == params["github_blob_url"]
    assert params["github_path"] == "store/a.jpg"
    assert len(params["remarks"]) == rfr.REMARKS_MAX
    assert params["hit_list_row"] == ""


# --------------------------------------------------------------------------- DApp Remarks


def test_ensure_dapp_remarks_creates_missing_tab(fs):
    del fs.tabs[(HL, rfr.DAPP_REMARKS_TAB)]
    headers = rfr._ensure_dapp_remarks_sheet()
    assert headers == DAPP_HEADERS
    assert fs.grid(rfr.DAPP_REMARKS_TAB) == [DAPP_HEADERS]
    assert ("add_sheet", HL) in fs.calls


def test_ensure_dapp_remarks_adds_link_headers(fs):
    fs.tabs[(HL, rfr.DAPP_REMARKS_TAB)] = [
        list(rfr.DAPP_BASE_HEADERS) + ["Update ID"],
        ["s1"] * 9 + ["", "", "wide"],
    ]
    headers = rfr._ensure_dapp_remarks_sheet()
    assert headers[-2:] == ["Attachment Raw URL", "Attachment GitHub URL"]
    # getLastColumn() is the widest row (12), so new headers land at M and N
    row1 = fs.grid(rfr.DAPP_REMARKS_TAB)[0]
    assert row1[12] == "Attachment Raw URL"
    assert row1[13] == "Attachment GitHub URL"


def test_ensure_dapp_remarks_empty_tab(fs):
    fs.tabs[(HL, rfr.DAPP_REMARKS_TAB)] = []
    headers = rfr._ensure_dapp_remarks_sheet()
    assert headers == list(rfr.DAPP_LINK_HEADERS)


def test_ensure_dapp_remarks_complete_is_untouched(fs):
    assert rfr._ensure_dapp_remarks_sheet() == DAPP_HEADERS
    assert fs.calls == []


@pytest.mark.parametrize(
    "processed, flag, has_at",
    [(True, "Yes", True), (None, "Status Applied", False), (False, "No", False)],
)
def test_log_dapp_submission(fs, processed, flag, has_at):
    fs.tabs[(HL, rfr.DAPP_REMARKS_TAB)] = [list(DAPP_HEADERS) + ["Extra"]]
    sid = rfr.log_dapp_submission_(SHOP, "Partnered", "=hi", PK, processed, UPD, " r ", "")
    row = fs.grid(rfr.DAPP_REMARKS_TAB)[1]
    assert row[0] == sid
    assert row[1:5] == [SHOP, "Partnered", "'=hi", PK]
    assert re.match(r"^\d\d/\d\d/\d{4} ", row[5])
    assert row[6] == flag
    assert (row[7] == row[5]) if has_at else (row[7] == "")
    assert row[8:11] == [UPD, "r", ""]
    assert row[11] == ""  # a header with no colMap entry stays blank


def test_log_dapp_submission_blank_args(fs):
    rfr.log_dapp_submission_(None, None, None, None, None, None, None, None)
    row = fs.grid(rfr.DAPP_REMARKS_TAB)[1]
    assert row[1:5] == ["", "", "", ""]


def _dapp_row(update_id, sig, raw="", blob=""):
    row = [""] * len(DAPP_HEADERS)
    row[DAPP_HEADERS.index("Update ID")] = update_id
    row[DAPP_HEADERS.index("Submitted By")] = sig
    row[DAPP_HEADERS.index("Attachment Raw URL")] = raw
    row[DAPP_HEADERS.index("Attachment GitHub URL")] = blob
    return row


def test_link_urls_appends_to_latest_matching_row(fs):
    grid = fs.grid(rfr.DAPP_REMARKS_TAB)
    grid.append(_dapp_row(UPD, PK))  # row 2: older match
    grid.append(_dapp_row(UPD, PK, raw="old-raw"))  # row 3: latest match
    grid.append(_dapp_row(UPD, "SOMEONE ELSE"))  # row 4: signature mismatch
    grid.append(_dapp_row("OTHER", PK))  # row 5: other update id
    rfr.link_field_report_urls_to_dapp_remarks_(UPD, PK, "new-raw", "new-blob")
    raw_i = DAPP_HEADERS.index("Attachment Raw URL")
    blob_i = DAPP_HEADERS.index("Attachment GitHub URL")
    assert grid[2][raw_i] == "old-raw\nnew-raw"
    assert grid[2][blob_i] == "new-blob"
    assert grid[1][raw_i] == ""
    assert len(fs.calls) == 1


def test_link_urls_row_without_signature_matches(fs):
    fs.grid(rfr.DAPP_REMARKS_TAB).append(_dapp_row(UPD, ""))
    rfr.link_field_report_urls_to_dapp_remarks_(UPD, PK, "r", "")
    assert fs.grid(rfr.DAPP_REMARKS_TAB)[1][DAPP_HEADERS.index("Attachment Raw URL")] == "r"


def test_link_urls_no_signature_needle(fs):
    fs.grid(rfr.DAPP_REMARKS_TAB).append(_dapp_row(UPD, "ANY"))
    rfr.link_field_report_urls_to_dapp_remarks_(UPD, "", "", "b")
    assert fs.grid(rfr.DAPP_REMARKS_TAB)[1][-1] == "b"


def test_link_urls_match_without_urls_writes_nothing(fs):
    fs.grid(rfr.DAPP_REMARKS_TAB).append(_dapp_row(UPD, PK))
    rfr.link_field_report_urls_to_dapp_remarks_(UPD, PK, "", "")
    assert fs.calls == []


def test_link_urls_no_match_and_guards(fs):
    rfr.link_field_report_urls_to_dapp_remarks_("", PK, "r", "b")  # no update id
    rfr.link_field_report_urls_to_dapp_remarks_(UPD, PK, "r", "b")  # header only
    fs.tabs[(HL, rfr.DAPP_REMARKS_TAB)] = []
    rfr.link_field_report_urls_to_dapp_remarks_(UPD, PK, "r", "b")  # empty tab
    fs.tabs[(HL, rfr.DAPP_REMARKS_TAB)] = [list(rfr.DAPP_BASE_HEADERS)]
    rfr.link_field_report_urls_to_dapp_remarks_(UPD, PK, "r", "b")  # no Update ID col
    fs.tabs[(HL, rfr.DAPP_REMARKS_TAB)] = [["Update ID"], [UPD]]
    rfr.link_field_report_urls_to_dapp_remarks_(UPD, PK, "r", "b")  # no URL cols
    assert fs.calls == []


def test_link_urls_only_blob_column_no_signature_column(fs):
    fs.tabs[(HL, rfr.DAPP_REMARKS_TAB)] = [["Update ID", "Attachment GitHub URL"], [UPD, ""]]
    rfr.link_field_report_urls_to_dapp_remarks_(UPD, PK, "r", "b")
    assert fs.grid(rfr.DAPP_REMARKS_TAB)[1] == [UPD, "b"]


# --------------------------------------------------------------------------- hit list


def test_update_store_status_full(fs):
    sid = rfr.update_store_status(
        SHOP,
        "Partnered",
        PK,
        "Met the owner",
        "ignored-submitter",
        new_shop_type="Cafe",
        new_instagram="@hh",
        owner_name="Ann",
        contact_person="Bo",
        email="a@b.c",
        cell_phone="+1 555",
        phone="555",
        website="hh.com",
        follow_up_date="2026-12-30",
        visit_date="2026-12-24",
        contact_date="2026-12-24",
        contact_method="Visit",
        field_report_update_id=UPD,
        deferred_until="2027-01-05",
    )
    row = fs.grid(rfr.HIT_LIST_TAB)[2]
    h = HIT_HEADERS.index
    assert row[h("Status")] == "Partnered"
    assert row[h("Shop Type")] == "Cafe"
    assert row[h("Cell Phone")] == "'+1 555"
    assert row[h("Deferred Until")] == "2027-01-05"
    assert row[h("Status Updated By")] == PK
    assert row[h("Status Updated Date")].endswith("Z")
    notes = row[h("Sales Process Notes")]
    assert notes.startswith("old note\n\n[") and notes.endswith(f"| {PK}] Met the owner")
    # one batch_update for every Hit List cell
    hit_calls = [c for c in fs.calls if c[0] == "batch_update"]
    assert len(hit_calls) == 1
    dapp = fs.grid(rfr.DAPP_REMARKS_TAB)[1]
    assert dapp[0] == sid
    assert dapp[4] == PK
    assert dapp[6] == "Status Applied"
    assert dapp[8] == UPD


def test_update_store_status_creates_missing_columns(fs):
    fs.tabs[(HL, rfr.HIT_LIST_TAB)] = [["Shop Name", "Status"], [SHOP, "Prospect"]]
    rfr.update_store_status(SHOP, "Cold", "", "", "", owner_name="Ann")
    grid = fs.grid(rfr.HIT_LIST_TAB)
    assert grid[0] == [
        "Shop Name",
        "Status",
        "Status Updated By",
        "Status Updated Date",
        "Owner Name",
    ]
    assert grid[1][1] == "Cold"
    assert grid[1][2] == ""  # no signature and no submitter: Status Updated By left alone
    assert grid[1][3].endswith("Z")
    assert grid[1][4] == "Ann"
    header_writes = [c for c in fs.calls if c[0] == "update_cell"]
    assert len(header_writes) == 3


def test_update_store_status_first_new_note_and_submitter_fallback(fs):
    fs.tabs[(HL, rfr.HIT_LIST_TAB)] = [list(HIT_HEADERS), [SHOP, "Prospect"]]
    rfr.update_store_status(SHOP, "Cold", "", "first", "SUBMITTER")
    row = fs.grid(rfr.HIT_LIST_TAB)[1]
    notes = row[HIT_HEADERS.index("Sales Process Notes")]
    assert notes.startswith("[") and notes.endswith("| SUBMITTER] first")
    assert row[HIT_HEADERS.index("Status Updated By")] == "SUBMITTER"


def test_update_store_status_remarks_without_notes_column(fs):
    fs.tabs[(HL, rfr.HIT_LIST_TAB)] = [
        ["Shop Name", "Status", "Status Updated By", "Status Updated Date"],
        [SHOP, "x"],
    ]
    rfr.update_store_status(SHOP, "Cold", PK, "dropped remark", "")
    assert fs.grid(rfr.HIT_LIST_TAB)[1][:3] == [SHOP, "Cold", PK]


def test_update_store_status_errors(fs):
    fs.tabs[(HL, rfr.HIT_LIST_TAB)] = [list(HIT_HEADERS)]
    with pytest.raises(RuntimeError, match="no data"):
        rfr.update_store_status(SHOP, "x", PK, "", "")
    fs.tabs[(HL, rfr.HIT_LIST_TAB)] = [
        ["Status", "Status Updated By", "Status Updated Date"],
        ["x"],
    ]
    with pytest.raises(RuntimeError, match="required columns"):
        rfr.update_store_status(SHOP, "x", PK, "", "")
    fs.tabs[(HL, rfr.HIT_LIST_TAB)] = [list(HIT_HEADERS), ["Nobody", "x"]]
    with pytest.raises(RuntimeError, match="not found"):
        rfr.update_store_status(SHOP, "x", PK, "", "")


def test_update_store_status_empty_tab(fs):
    fs.tabs[(HL, rfr.HIT_LIST_TAB)] = []
    with pytest.raises(RuntimeError, match="no data"):
        rfr.update_store_status(SHOP, "x", PK, "", "")


# --------------------------------------------------------------------------- claim / release


def test_claim_appends_marker_row(fs):
    rfr.claim(meta(report_text()))
    row = fs.grid(rfr.REPORTS_TAB)[1]
    assert row[rfr.DEDUP_COL] == UPD and rfr._is_claim(row)
    assert rfr.open_claims() == [UPD]


def test_claim_not_applicable(fs):
    with pytest.raises(NotApplicable, match="no Update ID"):
        rfr.claim(meta(report_text(**{"Update ID": None})))
    rfr.claim(meta(report_text()))
    with pytest.raises(NotApplicable, match="already on"):
        rfr.claim(meta(report_text()))


def test_release(fs):
    rfr.release(meta(report_text(**{"Update ID": None})))  # nothing to key on
    rfr.release(meta(report_text()))  # no claim at all
    assert fs.calls == []
    other = ["2026"] + [""] * 5 + ["SFR_OTHER"]
    fs.grid(rfr.REPORTS_TAB).append(other)  # a different report sits above our claim
    rfr.claim(meta(report_text()))
    rfr.release(meta(report_text()))
    assert fs.grid(rfr.REPORTS_TAB)[2] == [""] * rfr.REPORTS_WIDTH
    assert fs.grid(rfr.REPORTS_TAB)[1] == other
    assert rfr.open_claims() == []


def test_release_keeps_a_finished_report(fs):
    row = ["2026"] + [""] * 13
    row[rfr.DEDUP_COL] = UPD
    fs.grid(rfr.REPORTS_TAB).append(row)
    rfr.release(meta(report_text()))
    assert fs.grid(rfr.REPORTS_TAB)[1][0] == "2026"
    assert rfr.open_claims() == []


# --------------------------------------------------------------------------- handle


def test_handle_not_applicable(fs):
    with pytest.raises(NotApplicable, match="no Update ID"):
        rfr.handle(ctx(report_text(**{"Update ID": None})))
    with pytest.raises(NotApplicable, match="no shop_name or new_status"):
        rfr.handle(ctx(report_text(**{"New Status": None})))
    with pytest.raises(NotApplicable, match="no shop_name or new_status"):
        rfr.handle(ctx(report_text(**{"Shop Name": None})))
    row = ["2026"] + [""] * 13
    row[rfr.DEDUP_COL] = UPD
    fs.grid(rfr.REPORTS_TAB).append(row)
    with pytest.raises(NotApplicable, match="already has a report row"):
        rfr.handle(ctx(report_text()))


def test_handle_dry_run_writes_nothing(fs):
    plan = rfr.handle(ctx(report_text(), dry_run=True))
    assert plan.outcome == "WOULD_PROCESS"
    assert plan.report_row is None
    assert "append A:N" in plan.reason
    assert plan.row[1] == "<uuid>"
    rfr.claim(meta(report_text()))
    fs.calls.clear()
    plan = rfr.handle(ctx(report_text(), dry_run=True))
    assert plan.report_row == 2
    assert "fill claim row 2" in plan.reason
    assert fs.calls == []


def test_handle_fills_the_claim_row(fs):
    rfr.claim(meta(report_text()))
    plan = rfr.handle(ctx(report_text()))
    assert plan.outcome == "PROCESSED"
    assert plan.report_row == 2
    reports = fs.grid(rfr.REPORTS_TAB)
    assert len(reports) == 2  # filled in place, no second row
    assert reports[1][1] == plan.attachment_id
    assert reports[1][3] == SHOP
    assert reports[1][7] == PK
    assert reports[1][12].startswith("https://raw.githubusercontent.com/")
    assert fs.grid(rfr.HIT_LIST_TAB)[2][1] == "Partnered"
    dapp = fs.grid(rfr.DAPP_REMARKS_TAB)[1]
    assert dapp[8] == UPD
    assert dapp[9].startswith("https://raw.githubusercontent.com/")
    assert dapp[10].startswith("https://github.com/")
    assert rfr.open_claims() == []


def test_handle_appends_without_a_claim(fs):
    plan = rfr.handle(ctx(report_text(**{"Attachment Raw URL": None})))
    assert plan.report_row is None
    reports = fs.grid(rfr.REPORTS_TAB)
    assert len(reports) == 2
    assert reports[1][12] == reports[1][11]  # raw falls back to the blob URL


def test_spec_registered():
    spec = REGISTRY[rfr.FLOW]
    assert spec is rfr.SPEC
    assert spec.event_tags == (rfr.TAG,)
    assert spec.replaces_actions == ("processRetailFieldReportsFromTelegramChatLogs",)
    assert spec.spreadsheet_id == HL
    assert spec.claim is rfr.claim and spec.release is rfr.release
