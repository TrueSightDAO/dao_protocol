"""KAN-300: [DAO Inventory Expense Event] native port (inventory_expense)."""

from __future__ import annotations

import hashlib
import re

import pytest

from truesight_dao_client.server.native import base as nbase
from truesight_dao_client.server.native import inventory_expense as ie

OPS = ie.OPS_SHEET_ID
MAIN = ie.MAIN_LEDGER_ID
AGL = "1aglLEDGERid"
SES = ie.SES_TAB
CHAT = ie.CHAT_LOGS_TAB


def _event(**over):
    fields = {
        "DAO Member Name": "Kirsten Ritschel",
        "Target Ledger": "offchain",
        "Inventory Type": "USD",
        "Inventory Quantity": "14.09",
        "Description": "UPS label",
    }
    fields.update(over)
    lines = ["[DAO Inventory Expense Event]"]
    lines += [f"- {k}: {v}" for k, v in fields.items() if v is not None]
    lines += ["--------", "", "My Digital Signature: KEY", "", "Request Transaction ID: TX1"]
    return "\n".join(lines)


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


_A1 = re.compile(r"^([A-Z]+)(\d*)(?::([A-Z]+)(\d*))?$")


class FakeSheets:
    def __init__(self):
        self.tables: dict = {}
        self.dv: dict = {}
        self.appends: list = []
        self.updates: list = []
        self.keys: list = []

    def table(self, sid, tab):
        return self.tables.setdefault((sid, tab), [])

    @staticmethod
    def _split(rng):
        tab, _, a1 = rng.rpartition("!")
        return tab.strip("'"), a1

    def get_values(self, sid, rng, key_path=None, **k):
        self.keys.append((sid, key_path))
        tab, a1 = self._split(rng)
        m = _A1.match(a1)
        c0 = _col(m.group(1))
        c1 = _col(m.group(3) or m.group(1))
        r0 = int(m.group(2) or 1)
        r1 = int(m.group(4)) if m.group(4) else None
        rows = self.table(sid, tab)[r0 - 1 : r1]
        return [list(r[c0 : c1 + 1]) for r in rows]

    def append_row_raw(self, sid, rng, row, key_path=None):
        self.keys.append((sid, key_path))
        tab, _ = self._split(rng)
        t = self.table(sid, tab)
        t.append(list(row))
        self.appends.append((sid, tab, list(row)))
        return {"updates": {"updatedRange": f"'{tab}'!A{len(t)}:F{len(t)}"}}

    def batch_update(self, sid, data, key_path=None):
        for d in data:
            tab, a1 = self._split(d["range"])
            m = _A1.match(a1)
            r, c = int(m.group(2)), _col(m.group(1))
            t = self.table(sid, tab)
            row = t[r - 1]
            for j, v in enumerate(d["values"][0]):
                while len(row) <= c + j:
                    row.append("")
                row[c + j] = v
            self.updates.append((tab, a1, d["values"][0]))
        return {}

    def column_data_validation(self, sid, tab, col, key_path=None):
        return self.dv.get((sid, tab, col))

    quoted_prefix = staticmethod(lambda tab: "'" + tab + "'")


@pytest.fixture
def fs(monkeypatch):
    f = FakeSheets()
    for name in ("get_values", "append_row_raw", "batch_update", "column_data_validation", "quoted_prefix"):
        monkeypatch.setattr(ie.sheets, name, getattr(f, name))
    monkeypatch.setattr(ie, "_today", lambda: 20261221)
    monkeypatch.setattr(ie, "managed_ledger_key", lambda: "LM.json")
    monkeypatch.setattr(ie, "resolve_redirect", lambda url: "")
    f.table(OPS, SES).append(["Telegram Update ID"] + [""] * 13)
    f.table(OPS, CHAT).append(["Telegram Update ID"] + [""] * 19)
    f.table(MAIN, ie.GOVERNORS_TAB).extend([["Board of Governors"], ["Governor"], ["Gary Teh"]])
    f.table(MAIN, ie.CONTRIBUTORS_TAB).extend([["h"], ["h"], ["Contributor Name"]])
    f.table(MAIN, ie.OFFCHAIN_TAB).append(["Date", "Description"])
    f.table(AGL, ie.TRANSACTIONS_TAB).append(["Date", "Description"])
    listing = [""] * 28
    listing[0], listing[11], listing[27] = "AGL15", "https://agroverse.shop/agl15", f"https://docs.google.com/spreadsheets/d/{AGL}/edit"
    f.table(MAIN, ie.SHIPMENT_TAB).extend([["Shipment ID"], listing])
    notices: list = []
    monkeypatch.setattr(ie, "notify", notices.append)
    f.notices = notices
    return f


def _meta(text=None, name="Gary Teh", uid="Edgar_20261221222817_034", mid="Edgar_20261221222817_033"):
    return nbase.IntakeMeta(text=text or _event(), update_id=uid, message_id=mid, contributor_name=name)


def _intake(fs, meta, governor="NO", date=20261221):
    row = [meta.update_id, ie.CHAT_ID, ie.CHAT_NAME, meta.message_id, "Edgar", "", meta.text] + [""] * 13
    row[ie.CL_STATUS_DATE] = str(date)
    row[ie.CL_GOVERNOR] = governor
    fs.table(OPS, CHAT).append(row)


def _ctx(meta, dry_run=False):
    return nbase.NativeContext(text=meta.text, flow=ie.FLOW, mode="on", dry_run=dry_run, intake=meta)


def _stringify(fs):
    """What a FORMATTED read returns: every stored cell as text."""
    for key, rows in fs.tables.items():
        fs.tables[key] = [[c if isinstance(c, str) else ie._js_number(c) for c in r] for r in rows]


# ------------------------------------------------------------------ parsing


def test_parse_reads_every_field_order_independently():
    e = ie.parse(_event(**{"Description": "multi\nline", "Target Ledger": "AGL15"}))
    assert (e.dao_member_name, e.target_ledger, e.inventory_type, e.quantity, e.description) == (
        "Kirsten Ritschel",
        "AGL15",
        "USD",
        14.09,
        "multi\nline",
    )


def test_parse_fallback_labels_and_crlf():
    text = _event(**{"Inventory Type": None, "Inventory Quantity": None, "Item": "Bar", "Cost": "2"})
    e = ie.parse(text.replace("\n", "\r\n"))
    assert (e.inventory_type, e.quantity) == ("Bar", 2.0)


def test_parse_takes_the_member_from_outside_the_body():
    text = "[DAO Inventory Expense Event]\n- Inventory Type: USD\n- Inventory Quantity: 1\n- Description: d\n--------\nMy Digital Signature: K\n- DAO Member Name: Ann"
    assert ie.parse(text).dao_member_name == "Ann"


def test_parse_without_a_signature_block_uses_the_whole_message():
    text = "[DAO Inventory Expense Event]\n- DAO Member Name: Ann\n- Inventory Type: USD\n- Inventory Quantity: 3\n- Description: d"
    assert ie.parse(text).quantity == 3.0


@pytest.mark.parametrize(
    "text",
    [
        "[SALES EVENT]\n- DAO Member Name: A",
        _event(**{"DAO Member Name": None}),
        _event(**{"Inventory Type": None}),
        _event(**{"Inventory Quantity": None}),
        _event(**{"Description": None}),
        _event(**{"Inventory Quantity": "USD 5"}),
        _event(**{"Inventory Quantity": "Infinity"}),
        None,
    ],
)
def test_parse_returns_none_where_apps_script_does(text):
    assert ie.parse(text) is None


@pytest.mark.parametrize(
    "raw,expected",
    [("14.09 USD", 14.09), (" .5", 0.5), ("-3", -3.0), ("+2e2", 200.0), ("1,000", 1.0), ("x", None), ("", None)],
)
def test_js_parse_float(raw, expected):
    assert ie.js_parse_float(raw) == expected


def test_hash_key_matches_generate_hash_key():
    want = hashlib.sha256(b"Edgar_1-Kirsten Ritschel-20261221").hexdigest()[:16]
    assert ie.hash_key("Edgar_1", "Kirsten Ritschel", 20261221) == want


def test_split_inventory_type():
    assert ie.split_inventory_type("[AGL16] Brazilian Reis") == ("AGL16", "Brazilian Reis")
    assert ie.split_inventory_type(" USD ") == ("", "USD")


def test_text_guard_and_hash_cell():
    assert ie._text("=IMPORTXML(1)") == "'=IMPORTXML(1)"
    assert ie._text("plain") == "plain"
    assert ie._text(5) == 5
    assert ie._hash_cell("1234567890123456") == "'1234567890123456"
    assert ie._hash_cell("12e45") == "'12e45"
    assert ie._hash_cell("4f724909255a5aec") == "4f724909255a5aec"


def test_ses_row_shape():
    meta = _meta(text=_event(**{"Inventory Type": "[AGL16] USD", "Target Ledger": None}))
    row = ie.ses_row(meta, ie.parse(meta.text), 20261221, "abc", ie.CLAIMED)
    assert row[:4] == [meta.update_id, ie.CHAT_ID, "Edgar Direct", meta.message_id]
    assert row[4:5] == ["Gary Teh"] and row[6:] == [20261221, "Kirsten Ritschel", "USD", -14.09, "abc", "", "AGL16", ie.CLAIMED]


def test_js_number():
    assert ie._js_number(-2.0) == "-2"
    assert ie._js_number(-9.34) == "-9.34"
    assert ie._js_number("x") == "x"


def test_dedupe_key():
    assert ie.dedupe_key(_event()) == "TX1"
    assert ie.dedupe_key("") == ""


# ------------------------------------------------------------------ authority


def test_governor_and_sentinel_lookups(fs):
    assert ie.is_governor("gary teh") and not ie.is_governor("Ann") and not ie.is_governor("")
    w = [""] * 23
    fs.table(MAIN, ie.CONTRIBUTORS_TAB).extend([[""], ["Sophia  Truesight"] + w[1:22] + ["TRUE"], ["Ann"] + w[1:]])
    assert ie.is_sentinel("sophia truesight")
    assert not ie.is_sentinel("Ann") and not ie.is_sentinel("Nobody") and not ie.is_sentinel("")


def test_processing_status_paths(fs, monkeypatch):
    yes = [""] * 20
    yes[ie.CL_GOVERNOR] = "yes"
    assert ie.processing_status(yes, "X", "Y")[0] == ie.AUTHORIZED
    assert ie.processing_status([], "Ann B", "ann  b")[0] == ie.AUTHORIZED
    assert ie.processing_status([], "Gary Teh", "Ann")[0] == ie.AUTHORIZED
    monkeypatch.setattr(ie, "is_sentinel", lambda n: n == "S")
    assert ie.processing_status([], "S", "Ann")[0] == ie.AUTHORIZED
    assert ie.processing_status([], "Bob", "Ann") == (ie.UNAUTHORIZED, ie.processing_status([], "Bob", "Ann")[1])
    assert ie.processing_status([], "", "")[0] == ie.UNAUTHORIZED


# ------------------------------------------------------------------ ledger routing


def test_ledger_name_priority():
    e = ie.parse(_event(**{"Target Ledger": "AGL15"}))
    assert ie.ledger_name_for(e, "AGL8") == "AGL8"
    assert ie.ledger_name_for(e, "offchain") == "AGL15"
    e = ie.parse(_event(**{"Target Ledger": "offchain", "Inventory Type": "[AGL16] USD"}))
    assert ie.ledger_name_for(e, "offchain") == "AGL16"
    assert ie.ledger_name_for(ie.parse(_event()), "") == ""


@pytest.mark.parametrize(
    "config,target,hit",
    [
        ("AGL15", "agl15", True),
        ("AGL 15", "AGL-15", True),
        ("AGL 15 (BR)", "agl15", True),
        ("AGL 15 (BR)", "agl 16", False),
        ("SEF1", "https://agroverse.shop/sef1", True),
        ("PP2", "https://x/sef1", False),
        ("Other", "https://x/sef1", False),
        ("Other", "nothing", False),
    ],
)
def test_matching_strategies(config, target, hit):
    assert ie._matches(config, target) is hit


def test_ledger_configs_resolve_and_dedupe(fs, monkeypatch):
    rows = fs.table(MAIN, ie.SHIPMENT_TAB)
    for name, url in (("AGL15-dup", "https://agroverse.shop/agl15"), ("", "u"), ("NOURL", ""), ("HTTP", "https://h"), ("DEAD", "https://d")):
        r = [""] * 28
        r[0], r[11] = name, url
        rows.append(r)
    monkeypatch.setattr(ie, "resolve_redirect", lambda u: "https://docs.google.com/spreadsheets/d/H/edit" if u == "https://h" else "")
    assert [n for n, _ in ie.ledger_configs()] == ["AGL15", "HTTP"]


def test_resolve_target(fs, monkeypatch):
    assert ie.resolve_target("") is ie.OFFCHAIN
    assert ie.resolve_target("agl 15") == ie.LedgerTarget("AGL15", AGL, ie.TRANSACTIONS_TAB, True)
    assert ie.resolve_target("AGL99") is ie.OFFCHAIN
    monkeypatch.setattr(ie, "ledger_configs", lambda: [("AGL7", "https://not-a-sheet")])
    assert ie.resolve_target("AGL7") is ie.OFFCHAIN


def test_strict_refusal(fs):
    target = ie.LedgerTarget("AGL15", AGL, ie.TRANSACTIONS_TAB, True)
    row = ["20261221", "desc", "Kirsten Ritschel", -1.0, "USD", "Assets"]
    assert ie.strict_refusal(target, row) == ""
    fs.dv[(AGL, ie.TRANSACTIONS_TAB, 1)] = {"condition": {"type": "ONE_OF_RANGE"}, "strict": False}
    fs.dv[(AGL, ie.TRANSACTIONS_TAB, 3)] = {"condition": {"type": "NUMBER_GREATER"}, "strict": True}
    fs.dv[(AGL, ie.TRANSACTIONS_TAB, 5)] = {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "Assets"}]}, "strict": True}
    fs.dv[(AGL, ie.TRANSACTIONS_TAB, 2)] = {
        "condition": {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": "='Entities'!$A$2:$A$9"}]},
        "strict": True,
    }
    fs.table(AGL, "Entities").extend([["Entity"], ["Kirsten Ritschel"]])
    assert ie.strict_refusal(target, row) == ""
    assert "col C" in ie.strict_refusal(target, row[:2] + ["Bob"] + row[3:])
    assert "col F" in ie.strict_refusal(target, row[:5] + ["Liabilities"])
    fs.dv[(AGL, ie.TRANSACTIONS_TAB, 4)] = {"condition": {"type": "ONE_OF_RANGE", "values": []}, "strict": True}
    assert ie.strict_refusal(target, row[:4] + ["", "Assets"]) == ""
    assert ie.strict_refusal(target, row) == ""


def test_book_reports_the_landed_row(fs, monkeypatch):
    assert ie.book(ie.OFFCHAIN, ["d", "b", "c", -1.0, "USD"]) == 2
    monkeypatch.setattr(ie.sheets, "append_row_raw", lambda *a, **k: {})
    with pytest.raises(RuntimeError, match="no row"):
        ie.book(ie.OFFCHAIN, ["d"])


def test_ledger_row_shapes():
    ses = ["u", ie.CHAT_ID, ie.CHAT_NAME, "m", "Gary Teh", "TEXT", "20261221"]
    e = ie.parse(_event(**{"Inventory Type": "[AGL15] USD"}))
    managed = ie.ledger_row(ses, e, "abc", True)
    assert managed[0] == "20261221" and managed[2:] == ["Kirsten Ritschel", -14.09, "USD", "Assets"]
    assert managed[1] == (
        "TEXT reported by Edgar Direct \n\n\nAutomated processing by Edgar via script: "
        + ie.SCRIPT_URL
        + "\n\nEdgar Scoring Hash Key: abc"
    )
    assert len(ie.ledger_row(ses, e, "abc", False)) == 5


def test_notification_text():
    ses = ["u", "-1002190388985", "Edgar Direct", "m", "Gary Teh", "TEXT", "20261221", "K", "USD", -2.0, "h"]
    text = ie.notification(ses, 7, None)
    assert text.startswith("New DAO Inventory Expense Recorded\n\nScored Expense Submissions Row: 7\n")
    assert "Amount: -2\n" in text and "Offchain Transaction Row: Not recorded\n\n" in text
    assert text.endswith("Review here: https://truesight.me/physical-transactions/expenses")
    assert "Offchain Transaction Row: 9\n" in ie.notification(ses, 7, 9)


def test_notify(monkeypatch):
    posts = []
    monkeypatch.setattr(ie.requests, "post", lambda url, json, timeout: posts.append((url, json)))
    monkeypatch.delenv(ie.TELEGRAM_TOKEN_ENV, raising=False)
    ie.notify("hi")
    assert posts == []
    monkeypatch.setenv(ie.TELEGRAM_TOKEN_ENV, "T")
    ie.notify("hi")
    assert posts == [("https://api.telegram.org/botT/sendMessage", {"chat_id": "-1002190388985", "text": "hi"})]

    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(ie.requests, "post", boom)
    ie.notify("hi")  # logged, not raised


def test_today_is_a_yyyymmdd_number():
    assert 20260101 < ie._today() < 21000101


# ------------------------------------------------------------------ claim / release


def test_claim_appends_the_ses_marker(fs):
    meta = _meta()
    ie.claim(meta)
    sid, tab, row = fs.appends[-1]
    assert (sid, tab) == (OPS, SES)
    assert row[10] == ie.hash_key(meta.message_id, "Kirsten Ritschel", 20261221)
    assert row[13] == ie.CLAIMED
    assert ie.open_claims() == [meta.update_id]


@pytest.mark.parametrize("meta", [_meta(text="[SALES EVENT]"), _meta(name=None)])
def test_claim_declines(fs, meta):
    with pytest.raises(nbase.NotApplicable):
        ie.claim(meta)


def test_claim_declines_an_already_scored_hash(fs):
    meta = _meta()
    ie.claim(meta)
    with pytest.raises(nbase.NotApplicable, match="already scored"):
        ie.claim(meta)


def test_release_blanks_only_an_unbooked_claim(fs):
    meta = _meta()
    ie.release(meta)  # nothing to release
    ie.claim(meta)
    ie.release(meta)
    assert fs.table(OPS, SES)[-1] == [""] * 14
    ie.claim(_meta(mid="other"))
    fs.table(OPS, SES)[-1][11] = 55
    ie.release(meta)
    assert fs.table(OPS, SES)[-1][11] == 55


# ------------------------------------------------------------------ handle


def _claimed(fs, governor="NO", **event):
    meta = _meta(text=_event(**event))
    ie.claim(meta)
    _intake(fs, meta, governor=governor)
    _stringify(fs)
    return meta


def test_handle_books_offchain_and_notifies(fs):
    meta = _claimed(fs)
    plan = ie.handle(_ctx(meta))
    assert (plan.outcome, plan.ledger, plan.ledger_row) == ("PROCESSED", "offchain", 2)
    ses = fs.table(OPS, SES)[-1]
    assert ses[11] == 2 and ses[13] == ie.AUTHORIZED
    sid, tab, row = fs.appends[-1]
    assert (sid, tab, len(row)) == (MAIN, ie.OFFCHAIN_TAB, 5)
    assert row[0] == "20261221" and row[3] == -14.09
    assert (MAIN, "LM.json") in fs.keys
    assert "Offchain Transaction Row: 2" in fs.notices[-1]


def test_handle_books_a_managed_ledger(fs):
    meta = _claimed(fs, **{"Target Ledger": "AGL15"})
    plan = ie.handle(_ctx(meta))
    assert (plan.ledger, plan.ledger_row) == ("AGL15", 2)
    assert fs.appends[-1][1] == ie.TRANSACTIONS_TAB and fs.appends[-1][2][-1] == "Assets"


def test_handle_reuses_an_existing_ledger_row(fs):
    meta = _claimed(fs)
    key = fs.table(OPS, SES)[-1][10]
    fs.table(MAIN, ie.OFFCHAIN_TAB).append(["d", f"x Edgar Scoring Hash Key: {key}"])
    before = len(fs.appends)
    plan = ie.handle(_ctx(meta))
    assert plan.ledger_row == 2 and len(fs.appends) == before


def test_handle_does_not_book_a_strictly_rejected_row(fs):
    meta = _claimed(fs, **{"Target Ledger": "AGL15"})
    fs.dv[(AGL, ie.TRANSACTIONS_TAB, 5)] = {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "X"}]}, "strict": True}
    plan = ie.handle(_ctx(meta))
    assert plan.outcome == "NOT_BOOKED" and plan.refused
    assert fs.table(OPS, SES)[-1][11] == "" and fs.table(OPS, SES)[-1][13] == ie.AUTHORIZED
    assert "Not recorded" in fs.notices[-1]


def test_handle_unauthorized_writes_status_only(fs):
    meta = _meta(name="Bob")
    ie.claim(meta)
    _intake(fs, meta)
    _stringify(fs)
    plan = ie.handle(_ctx(meta))
    assert plan.outcome == "UNAUTHORIZED" and fs.table(OPS, SES)[-1][13] == ie.UNAUTHORIZED
    assert fs.notices == []


def test_handle_governor_flag_authorizes(fs):
    meta = _meta(name="Bob")
    ie.claim(meta)
    _intake(fs, meta, governor="YES")
    _stringify(fs)
    assert ie.handle(_ctx(meta)).reason == "chat log Governor = YES"


def test_handle_dry_run_and_guards(fs):
    meta = _meta()
    assert ie.handle(_ctx(meta, dry_run=True)).outcome == "DRY_RUN"
    with pytest.raises(nbase.NotApplicable):
        ie.handle(_ctx(_meta(text="[SALES EVENT]")))
    with pytest.raises(RuntimeError, match="no intake meta"):
        ie.handle(nbase.NativeContext(text=meta.text, flow=ie.FLOW, mode="on", dry_run=False))
    with pytest.raises(RuntimeError, match="is gone"):
        ie.handle(_ctx(meta))
    ie.claim(meta)
    with pytest.raises(RuntimeError, match="not found"):
        ie.handle(_ctx(meta))
    _intake(fs, meta, date=20261222)
    _stringify(fs)
    with pytest.raises(RuntimeError, match="status date"):
        ie.handle(_ctx(meta))


def test_handle_a_resolved_row_is_a_duplicate(fs):
    meta = _claimed(fs)
    ie.handle(_ctx(meta))
    assert ie.handle(_ctx(meta)).outcome == "DUPLICATE"


def test_spec_is_registered():
    spec = nbase.REGISTRY[ie.FLOW]
    assert spec.event_tags == (ie.TAG,) and spec.replaces_actions == (ie.GAS_ACTION,)
    assert spec.claim is ie.claim and spec.open_claims is ie.open_claims


def test_handle_finds_an_earlier_claim_among_later_rows(fs):
    first = _meta(text=_event(), uid="Edgar_20261221000000_001", mid="Edgar_20261221000000_000")
    second = _meta(text=_event(), uid="Edgar_20261221000001_003", mid="Edgar_20261221000001_002")
    for m in (first, second):
        ie.claim(m)
        _intake(fs, m)
    _stringify(fs)
    assert ie.handle(_ctx(first)).outcome == "PROCESSED"
