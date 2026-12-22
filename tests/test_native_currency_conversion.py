"""[KAN-304] [CURRENCY CONVERSION EVENT] native port.

Every expectation is taken from CurrencyConversion.js (tokenomics). The sheet layer is a
fake that WHITELISTS the (spreadsheet id, tab) pairs this flow touches and returns
STRINGS like the Sheets API, so the tests assert the exact cells written -- not just that
"something" was written.
"""

from __future__ import annotations

import re

import pytest

from truesight_dao_client.server.native import currency_conversion as cc
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext

OPS = cc.OPS_SHEET_ID
MAIN = cc.MAIN_LEDGER_ID
UPDATE_ID = "910001"
MESSAGE_ID = "4242"
REQ_ID = "0xabc123"

_A1 = re.compile(r"^([A-Z]+)(\d+)?(?::([A-Z]+)(\d+)?)?$")

INTAKE_HEADER = [
    "Telegram Update ID",
    "Telegram Message ID",
    "Currency Conversion Log Message",
    "Reporter Name",
    "Warehouse Manager",
    "Ledger Name",
    "Ledger URL",
    "Source Currency",
    "Source Amount",
    "Target Currency",
    "Target Amount",
    "Conversion Date",
    "Description",
    "Status",
    "Ledger Lines Number",
]

EVENT = """[CURRENCY CONVERSION EVENT]
- Ledger: offchain
- Ledger URL: 
- Warehouse Manager: Gary Teh
- Source Currency: USD
- Source Amount: 100.00
- Target Currency: BRL
- Target Amount: 520.00
- Implied Rate: 5.2
- Conversion Date: 20261221
- Description: USD to BRL conversion
- Attached Filename: receipt.pdf
- Destination Currency Conversion File Location: https://example.com/receipts/receipt.pdf
My Digital Signature: AQID-sig-gary
Request Transaction ID: 0xabc123
"""


def _ci(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n


def _dv(source: str, strict: bool = False) -> dict:
    """A ONE_OF_RANGE dataValidation block, as the Sheets API returns it.

    ``strict`` is the whole point of Envoy review B1: strict means Sheets REJECTS a value
    outside the list, absent/unset means it only WARNS and stores it anyway.
    """
    dv: dict = {"condition": {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": source}]}}
    if strict:
        dv["strict"] = True
    return dv


# What the two ledgers really carry (measured 2026-12-21): the shipment ledgers' C/E/F are
# STRICT, the Main Ledger's offchain C/E are not.
MAIN_VALIDATION = {
    (MAIN, cc.OFFCHAIN_TAB, 2): _dv("='Contributors contact information'!$A$4:$A$1218"),
    (MAIN, cc.OFFCHAIN_TAB, 4): _dv("=Currencies!$A$2:$A$1006"),
}


class FakeSheets:
    """Sheets v4 stand-in: whitelisted tabs, STRING cells (what the API really returns)."""

    def __init__(self, tabs: dict, validations: dict | None = None):
        self.tabs = tabs
        self.validations = dict(MAIN_VALIDATION if validations is None else validations)
        self.appends: list[tuple] = []
        self.raws: list[tuple] = []
        self.updates: list[tuple] = []

    def _rows(self, spreadsheet_id: str, rng: str):
        tab, _, a1 = rng.partition("!")
        key = (spreadsheet_id, tab.strip("'"))
        if key not in self.tabs:
            raise KeyError(f"{key} is not a tab this flow touches (the fake whitelists real tabs)")
        return self.tabs[key], a1

    def get_values(self, spreadsheet_id: str, rng: str):
        rows, a1 = self._rows(spreadsheet_id, rng)
        m = _A1.match(a1)
        c1 = _ci(m.group(1))
        r1 = int(m.group(2)) if m.group(2) else 1
        c2 = _ci(m.group(3)) if m.group(3) else c1
        r2 = int(m.group(4)) if m.group(4) else len(rows)
        width = c2 - c1 + 1
        out = []
        for row in rows[r1 - 1 : r2]:
            cells = [str(c) for c in row[c1 - 1 : c2]]
            cells += [""] * (width - len(cells))
            out.append(cells)
        return out

    def append_row_raw(self, spreadsheet_id: str, rng: str, values: list):
        rows, _ = self._rows(spreadsheet_id, rng)
        self.appends.append((spreadsheet_id, rng, list(values)))
        rows.append(list(values))

    def batch_update(self, spreadsheet_id: str, data: list):
        self.updates.append((spreadsheet_id, data))
        for item in data:
            rows, a1 = self._rows(spreadsheet_id, item["range"])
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

    def column_data_validation(self, spreadsheet_id: str, tab: str, col_index: int, **kw):
        """The rule the live API would return for that column (None = no rule)."""
        return self.validations.get((spreadsheet_id, tab, col_index))

    def update_cell_raw(self, spreadsheet_id: str, a1_range: str, value, key_path=None):
        self.raws.append((spreadsheet_id, a1_range, value))
        self.batch_update(spreadsheet_id, [{"range": a1_range, "values": [[value]]}])


def build(over: dict | None = None) -> FakeSheets:
    tabs = {
        (OPS, cc.INTAKE_TAB): [list(INTAKE_HEADER)],
        (MAIN, cc.OFFCHAIN_TAB): [
            ["Date", "Description", "Fund Handler", "Amount", "Inventory Type"]
        ],
        (OPS, cc.CHAT_LOGS_TAB): [["update_id", "", "", "message_id", "", "", "msg"]],
        # The two allowlists the Main Ledger's own validation ranges point at.
        (MAIN, "Currencies"): [["Currency"], ["USD"], ["BRL"]],
        (MAIN, "Contributors contact information"): [
            ["Name"],
            ["(header filler)"],
            ["(header filler)"],
            ["Gary Teh"],
        ],
    }
    tabs.update(over or {})
    return FakeSheets(tabs)


@pytest.fixture
def fake(monkeypatch):
    fs = build()
    monkeypatch.setattr(cc.sheets, "get_values", fs.get_values)
    monkeypatch.setattr(cc.sheets, "append_row_raw", fs.append_row_raw)
    monkeypatch.setattr(cc.sheets, "batch_update", fs.batch_update)
    monkeypatch.setattr(cc.sheets, "update_cell_raw", fs.update_cell_raw)
    monkeypatch.setattr(cc.sheets, "column_data_validation", fs.column_data_validation)
    return fs


def meta(text: str = EVENT, name: str | None = None) -> IntakeMeta:
    return IntakeMeta(text=text, update_id=UPDATE_ID, message_id=MESSAGE_ID, contributor_name=name)


def ctx(text: str = EVENT, dry_run: bool = False, name: str | None = None) -> NativeContext:
    return NativeContext(
        text=text, flow=cc.FLOW, mode="on", dry_run=dry_run, intake=meta(text, name)
    )


def intake_row(fs: FakeSheets) -> list:
    return fs.tabs[(OPS, cc.INTAKE_TAB)][1]


def legs(fs: FakeSheets) -> list:
    return [values for (_, rng, values) in fs.appends if cc.OFFCHAIN_TAB in rng]


# ------------------------------------------------------- canonical labels (review B3)

CANON = ["USD", "BRL", "Brazilian Reis", "EUR", "SGD", "GBP"]

# Captured at IMPORT time, i.e. BEFORE the autouse fixture below stubs the fetch out.
# A test that exercises the real fetch (and patches urlopen itself) restores this first --
# otherwise it would assert against the fixture's CANON stub and its own fake never runs.
_REAL_FETCH = cc._fetch_canonical_currencies


@pytest.fixture(autouse=True)
def _canonical(monkeypatch):
    """No test may reach the network for currencies.json -- pin the canonical list."""
    cc._CANONICAL_CACHE.clear()
    monkeypatch.setattr(cc, "_fetch_canonical_currencies", lambda: list(CANON))
    yield
    cc._CANONICAL_CACHE.clear()


def _text(source: str, target: str, wm: str | None = "Gary Teh") -> str:
    out = EVENT.replace("- Source Currency: USD", f"- Source Currency: {source}")
    out = out.replace("- Target Currency: BRL", f"- Target Currency: {target}")
    if wm is None:
        out = out.replace("- Warehouse Manager: Gary Teh\n", "")
    return out


# ------------------------------------------------------------------ parse (:173-246)


def test_parse_reads_every_field_the_gas_regexes_read():
    e = cc.parse(EVENT)
    assert e.ledger_name == "offchain"
    assert e.ledger_url == ""  # blank in the DApp payload, must not eat the next line
    assert e.warehouse_manager == "Gary Teh"
    assert e.source_currency == "USD"
    assert e.source_amount == 100.0
    assert e.target_currency == "BRL"
    assert e.target_amount == 520.0
    assert e.conversion_date == "20261221"
    assert e.request_transaction_id == REQ_ID
    assert e.digital_signature == "AQID-sig-gary"
    assert e.offchain is True


def test_parse_never_uppercases_a_currency_label():
    # :79-87 -- the 2026-09-18 'BRAZILIAN REIS' incident: upper-casing minted a NEW label
    # and split the case-sensitive off-chain balance rollup in two.
    e = cc.parse(EVENT.replace("Source Currency: USD", "Source Currency: brazilian reis"))
    assert e.source_currency == "brazilian reis"


def test_amounts_parse_through_a_comma_thousands_separator():
    e = cc.parse(EVENT.replace("Source Amount: 100.00", "Source Amount: 1,250.50"))
    assert e.source_amount == 1250.50


# --------------------------------------------------- the claim marker (:75, :371, :597)


def test_claim_publishes_a_status_the_gas_filter_skips(fake):
    cc.claim(meta())
    row = intake_row(fake)
    # CurrencyConversion.js:371 -- `if (row[CC_STATUS_COL] !== 'NEW') continue;`
    assert str(row[cc.CC_STATUS_COL]) != "NEW"
    assert row[cc.CC_STATUS_COL] == cc.STATUS_CLAIMED


def test_claim_row_carries_the_ids_the_gas_ingest_dedupes_on(fake):
    cc.claim(meta())
    row = intake_row(fake)
    # :263-264 -- currencyConversionRecordExists matches on BOTH ids, so GAS's own ingest
    # (:597) cannot mint a second intake row for this submission.
    assert row[cc.CC_UPDATE_ID_COL] == UPDATE_ID
    assert row[cc.CC_MESSAGE_ID_COL] == MESSAGE_ID
    assert len(row) == cc.INTAKE_WIDTH  # same 15-column shape as rowToAppend (:294-310)


def test_claim_does_not_append_a_second_row_for_the_same_submission(fake):
    cc.claim(meta())
    cc.claim(meta())
    assert len(fake.tabs[(OPS, cc.INTAKE_TAB)]) == 2  # header + one row


def test_release_hands_the_row_back_to_apps_script(fake):
    cc.claim(meta())
    cc.release(meta())
    assert intake_row(fake)[cc.CC_STATUS_COL] == "NEW"


def test_claim_refuses_a_row_it_cannot_parse_so_gas_keeps_it(fake):
    with pytest.raises(RuntimeError):
        cc.claim(meta(EVENT.replace("Target Amount: 520.00", "Target Amount: 0")))
    assert len(fake.tabs[(OPS, cc.INTAKE_TAB)]) == 1  # nothing claimed


# ------------------------------------------------------ the ledger legs (:484-516)


def test_handle_appends_both_legs_with_numeric_amounts(fake):
    cc.claim(meta())
    plan = cc.handle(ctx())
    debit, credit = legs(fake)
    assert len(debit) == 5  # offchain transactions has no Category column (:477)
    assert debit[3] == -100.0 and isinstance(debit[3], float)
    assert credit[3] == 520.0 and isinstance(credit[3], float)
    assert debit[4] == "USD" and credit[4] == "BRL"
    assert debit[2] == credit[2] == "Gary Teh"
    assert plan.ledger_lines == "2,3"  # header is row 1, so the legs land at 2 and 3


def test_handle_marks_processed_and_writes_the_lines_as_raw_text(fake):
    cc.claim(meta())
    cc.handle(ctx())
    row = intake_row(fake)
    assert row[cc.CC_STATUS_COL] == "PROCESSED"
    assert row[cc.CC_LEDGER_LINES_COL] == "2,3"
    # Written RAW: '3298,3299' under USER_ENTERED would land as the number 32983299 (:510-516).
    assert [a1 for (_, a1, _) in fake.raws] == [f"'{cc.INTAKE_TAB}'!O2"]


def test_dry_run_appends_nothing_and_leaves_the_claim_status(fake):
    cc.claim(meta())
    plan = cc.handle(ctx(dry_run=True))
    assert legs(fake) == []
    assert plan.ledger_lines == ""
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_CLAIMED


def test_a_same_currency_row_is_marked_failed_and_no_leg_is_appended(fake):
    text = EVENT.replace("Target Currency: BRL", "Target Currency: USD")
    fs_row = [UPDATE_ID, MESSAGE_ID, text, "", "Gary Teh", "offchain", "", "USD", "100.00"]
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(fs_row + ["USD", "100.00", "20261221", "", "NEW", ""])
    cc.handle(ctx(text))
    assert legs(fake) == []
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_FAILED


def test_an_append_that_does_not_grow_the_tab_raises(fake, monkeypatch):
    cc.claim(meta())
    monkeypatch.setattr(fake, "append_row_raw", lambda *a, **k: None)
    monkeypatch.setattr(cc.sheets, "append_row_raw", fake.append_row_raw)
    with pytest.raises(RuntimeError, match="did not grow"):
        cc.handle(ctx())


def test_a_replayed_event_does_not_append_the_pair_again(fake):
    replayed = [
        UPDATE_ID,
        MESSAGE_ID,
        EVENT,
        "",
        "Gary Teh",
        "offchain",
        "",
        "USD",
        "100.00",
        "BRL",
        "520.00",
        "20261221",
        "",
        "NEW",
        "",
    ]
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(replayed)
    fake.tabs[(MAIN, cc.OFFCHAIN_TAB)].append(
        ["20261221", f"already booked {REQ_ID}", "Gary Teh", "-100", "USD"]
    )
    plan = cc.handle(ctx())
    assert legs(fake) == []  # :457-461 -- idempotency scan wins
    assert plan.ledger_lines == "2"
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_PROCESSED


def test_a_managed_ledger_raises_so_the_runner_releases_the_claim(fake):
    text = EVENT.replace("- Ledger: offchain", "- Ledger: AGL15").replace(
        "- Ledger URL: ", "- Ledger URL: https://docs.google.com/spreadsheets/d/AGL15xx/edit"
    )
    with pytest.raises(RuntimeError, match="managed-ledger"):
        cc.handle(ctx(text))


def test_the_flow_is_registered_on_the_package_import():
    import truesight_dao_client.server.native as native

    spec = native.REGISTRY[cc.FLOW]
    assert spec.event_tags == (cc.TAG,)
    assert spec.claim is cc.claim and spec.release is cc.release
    assert spec.replaces_actions == (cc.GAS_ACTION,)


# ------------------------------------------- release safety / the duplicate stub (#236, #239)


def test_claim_flips_a_gas_authored_new_row_instead_of_appending_a_twin(fake):
    # GAS's own ingest minted the row and left it 'NEW' -- the :371 filter still lets the
    # cron take it, so the claim has to BE the cell flip.
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(
        [
            UPDATE_ID,
            MESSAGE_ID,
            EVENT,
            "",
            "Gary Teh",
            "offchain",
            "",
            "USD",
            "100.00",
            "BRL",
            "520.00",
            "20261221",
            "",
            "NEW",
            "",
        ]
    )
    cc.claim(meta())
    assert len(fake.tabs[(OPS, cc.INTAKE_TAB)]) == 2  # no twin row
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_CLAIMED


def test_release_never_un_marks_a_row_handle_already_completed(fake):
    cc.claim(meta())
    cc.handle(ctx())
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_PROCESSED
    cc.release(meta())
    # Un-marking here would hand a booked event back to the Apps Script cron (#236/#239).
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_PROCESSED


def test_release_never_un_marks_a_failed_row(fake):
    text = EVENT.replace("Target Currency: BRL", "Target Currency: USD")
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(
        [
            UPDATE_ID,
            MESSAGE_ID,
            text,
            "",
            "Gary Teh",
            "offchain",
            "",
            "USD",
            "100.00",
            "USD",
            "100.00",
            "20261221",
            "",
            "NEW",
            "",
        ]
    )
    cc.handle(ctx(text))
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_FAILED
    cc.release(meta(text))
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_FAILED


def test_release_is_a_noop_on_a_row_that_is_already_new(fake):
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(
        [
            UPDATE_ID,
            MESSAGE_ID,
            EVENT,
            "",
            "Gary Teh",
            "offchain",
            "",
            "USD",
            "100.00",
            "BRL",
            "520.00",
            "20261221",
            "",
            "NEW",
            "",
        ]
    )
    cc.release(meta())
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_NEW


def test_release_still_returns_our_own_unfinished_claim_to_the_cron(fake):
    cc.claim(meta())
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_CLAIMED
    cc.release(meta())
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_NEW


def test_the_duplicate_path_leaves_no_stub_claimed(fake):
    # A prior run already resolved this submission. handle() must write nothing AND must
    # not leave (or put back) a claim: outcome DUPLICATE, status untouched.
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(
        [
            UPDATE_ID,
            MESSAGE_ID,
            EVENT,
            "",
            "Gary Teh",
            "offchain",
            "",
            "USD",
            "100.00",
            "BRL",
            "520.00",
            "20261221",
            "",
            cc.STATUS_PROCESSED,
            "2,3",
        ]
    )
    plan = cc.handle(ctx())
    assert plan.outcome == "DUPLICATE"
    assert legs(fake) == []
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_PROCESSED
    assert intake_row(fake)[cc.CC_LEDGER_LINES_COL] == "2,3"  # audit trail preserved


def test_every_outcome_stamps_a_plan_outcome(fake):
    cc.claim(meta())
    assert cc.handle(ctx(dry_run=True)).outcome == "DRY_RUN"
    assert cc.handle(ctx()).outcome == "PROCESSED"


# ------------------------------------------------- parity comparator (checklist item 7)


def test_compare_leg_matches_gas_written_rows_across_cell_types():
    planned = ["20261221", "USD to BRL conversion", "Gary Teh", -100.0, "USD"]
    # Sheets returns strings; a typed date cell comes back as a datetime-shaped string.
    actual = ["2026-12-21", "USD  to  BRL conversion", "Gary Teh", "-100.00", "USD"]
    assert cc.compare_leg(planned, actual) == []


def test_compare_leg_reports_a_real_divergence():
    planned = ["20261221", "USD to BRL conversion", "Gary Teh", -100.0, "USD"]
    actual = ["20261221", "USD to BRL conversion", "Gary Teh", "-100.00", "BRL"]
    diffs = cc.compare_leg(planned, actual)
    assert len(diffs) == 1 and diffs[0].startswith("col5")


# ---------------- ledger append eligibility: the target column's OWN rule decides (B1)


def test_a_non_strict_mismatch_is_written_and_only_warns(fake):
    """The Main Ledger's offchain C/E are NOT strict -- refusing would drop a real row."""
    leg = cc.Leg(MAIN, cc.OFFCHAIN_TAB, ["20261221", "d", "Nobody At All", -1.0, "USD"])
    refusal, warnings = cc.check_leg(leg)
    assert refusal == ""
    assert any("Contributors contact information" in w for w in warnings)


def test_a_strict_mismatch_is_refused_before_anything_is_written(fake):
    fake.validations[(MAIN, cc.OFFCHAIN_TAB, 2)] = _dv(
        "='Contributors contact information'!$A$4:$A$1218", strict=True
    )
    leg = cc.Leg(MAIN, cc.OFFCHAIN_TAB, ["20261221", "d", "Nobody At All", -1.0, "USD"])
    refusal, warnings = cc.check_leg(leg)
    assert cc.STRICT_COLON in refusal
    assert "Contributors contact information" in refusal
    assert warnings == []


def test_a_leg_whose_values_are_in_the_allowlist_passes_silently(fake):
    leg = cc.Leg(MAIN, cc.OFFCHAIN_TAB, ["20261221", "d", "Gary Teh", -1.0, "USD"])
    assert cc.check_leg(leg) == ("", [])


def test_a_column_with_no_validation_rule_is_not_checked(fake):
    leg = cc.Leg(MAIN, "Some Other Tab", ["20261221", "d", "Ghost", -1.0, "XYZ"])
    assert cc.check_leg(leg) == ("", [])


def test_a_validation_that_is_not_an_allowlist_is_skipped(fake):
    fake.validations[(MAIN, cc.OFFCHAIN_TAB, 2)] = {
        "condition": {"type": "NUMBER_GREATER_THAN", "values": [{"userEnteredValue": "0"}]},
        "strict": True,
    }
    leg = cc.Leg(MAIN, cc.OFFCHAIN_TAB, ["20261221", "d", "Nobody At All", -1.0, "USD"])
    assert cc.check_leg(leg) == ("", [])


def test_an_allowlist_rule_whose_source_range_cannot_be_read_is_skipped(fake):
    fake.validations[(MAIN, cc.OFFCHAIN_TAB, 2)] = _dv("=", strict=True)
    leg = cc.Leg(MAIN, cc.OFFCHAIN_TAB, ["20261221", "d", "Nobody At All", -1.0, "USD"])
    assert cc.check_leg(leg) == ("", [])


def test_a_blank_cell_is_never_validated(fake):
    fake.validations[(MAIN, cc.OFFCHAIN_TAB, 2)] = _dv("=Currencies!$A$2:$A$1006", strict=True)
    leg = cc.Leg(MAIN, cc.OFFCHAIN_TAB, ["20261221", "d", "", -1.0, "USD"])
    assert cc.check_leg(leg) == ("", [])


def test_a_managed_ledger_leg_reads_its_own_strict_entities_and_states(fake):
    agl = "1Uo5p3nzWsD6HIw98tCiNYSBmSjXeGkdmopsXpket1Mc"  # AGL4
    fake.tabs[(agl, "Entities")] = [["Ledger Entities"], ["TrueSight DAO"], ["Gary Teh"]]
    fake.tabs[(agl, "States")] = [["Currency"], ["USD"]]
    fake.validations[(agl, cc.TRANSACTIONS_TAB, 2)] = _dv("=Entities!$A$2:$A$1745", strict=True)
    fake.validations[(agl, cc.TRANSACTIONS_TAB, 4)] = _dv("=States!$A$2:$A$1000", strict=True)
    ok = cc.Leg(agl, cc.TRANSACTIONS_TAB, ["20261221", "d", "Gary Teh", -1.0, "USD", "Assets"])
    assert cc.check_leg(ok) == ("", [])
    ghost = cc.Leg(agl, cc.TRANSACTIONS_TAB, ["20261221", "d", "Ghost", -1.0, "USD", "Assets"])
    assert "Entities!A2:A1745" in cc.check_leg(ghost)[0]


def test_the_allowlist_is_read_once_for_both_legs(fake, monkeypatch):
    calls: list = []
    real = fake.get_values

    def counting(spreadsheet_id, rng):
        calls.append(rng)
        return real(spreadsheet_id, rng)

    monkeypatch.setattr(cc.sheets, "get_values", counting)
    cc.claim(meta())
    cc.handle(ctx())
    allowlist_reads = [c for c in calls if "Currencies" in c or "Contributors contact" in c]
    assert len(allowlist_reads) == 2  # one per allowlist tab, not one per leg


def test_handle_refuses_and_marks_failed_when_the_column_is_strict(fake):
    fake.validations[(MAIN, cc.OFFCHAIN_TAB, 2)] = _dv(
        "='Contributors contact information'!$A$4:$A$1218", strict=True
    )
    text = EVENT.replace("Warehouse Manager: Gary Teh", "Warehouse Manager: Nobody At All")
    row = [UPDATE_ID, MESSAGE_ID, text, "", "Nobody At All", "offchain", ""]
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(
        row + ["USD", "100.00", "BRL", "520.00", "20261221", "", "NEW", ""]
    )
    plan = cc.handle(ctx(text))
    assert legs(fake) == []  # nothing appended: no half-written row, no retry loop
    assert cc.STRICT_COLON in plan.refused
    assert plan.outcome == "FAILED"
    assert intake_row(fake)[cc.CC_STATUS_COL] == cc.STATUS_FAILED


def test_handle_writes_the_legs_when_the_column_only_warns(fake, caplog):
    """Same mismatch, non-strict column: write it (GAS would) and leave a warning."""
    text = EVENT.replace("Warehouse Manager: Gary Teh", "Warehouse Manager: Nobody At All")
    row = [UPDATE_ID, MESSAGE_ID, text, "", "Nobody At All", "offchain", ""]
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(
        row + ["USD", "100.00", "BRL", "520.00", "20261221", "", "NEW", ""]
    )
    plan = cc.handle(ctx(text))
    assert len(legs(fake)) == 2
    assert plan.outcome == "PROCESSED"
    assert "NOT strict" in caplog.text


# ------------------------------------ the verified contributor name (review B2)


def test_claim_writes_the_verified_contributor_name_into_column_d(fake):
    cc.claim(meta(name="Gary Teh"))
    assert intake_row(fake)[cc.CC_REPORTER_NAME_COL] == "Gary Teh"


def test_claim_leaves_column_d_blank_when_no_name_was_verified(fake):
    """Never guessed: no verified name -> the cell stays empty (GAS resolves it at :589)."""
    cc.claim(meta())
    assert intake_row(fake)[cc.CC_REPORTER_NAME_COL] == ""


def test_handle_backfills_column_d_on_a_row_that_lost_the_name(fake):
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(
        [
            UPDATE_ID,
            MESSAGE_ID,
            EVENT,
            "",
            "Gary Teh",
            "offchain",
            "",
            "USD",
            "100.00",
            "BRL",
            "520.00",
            "20261221",
            "",
            "NEW",
            "",
        ]
    )
    plan = cc.handle(ctx(name="Gary Teh"))
    assert intake_row(fake)[cc.CC_REPORTER_NAME_COL] == "Gary Teh"
    assert plan.outcome == "PROCESSED"


def test_handle_never_overwrites_a_reporter_name_already_on_the_row(fake):
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(
        [
            UPDATE_ID,
            MESSAGE_ID,
            EVENT,
            "Whoever GAS resolved",
            "Gary Teh",
            "offchain",
            "",
            "USD",
            "100.00",
            "BRL",
            "520.00",
            "20261221",
            "",
            "NEW",
            "",
        ]
    )
    cc.handle(ctx(name="Gary Teh"))
    assert intake_row(fake)[cc.CC_REPORTER_NAME_COL] == "Whoever GAS resolved"


def test_row_reporter_returns_blank_for_a_row_outside_the_tab(fake):
    assert cc._row_reporter(99) == ""
    assert cc._row_reporter(0) == ""


def test_num_parses_and_returns_none_for_blank_and_junk():
    assert cc._num("") is None
    assert cc._num(None) is None
    assert cc._num("  ") is None
    assert cc._num("not-a-number") is None
    assert cc._num("1,234.5") == 1234.5


def test_extract_request_transaction_id_reads_the_line():
    assert cc.extract_request_transaction_id(EVENT) == REQ_ID
    assert cc.extract_request_transaction_id("no id here") == ""


def test_build_plan_refuses_when_a_currency_is_missing():
    event = cc.parse(EVENT.replace("Target Currency: BRL", "Target Currency: "))
    event.target_currency = ""
    assert cc.build_plan(event, EVENT, "now").refused == "Invalid amounts/currencies"


def test_build_plan_refuses_a_non_positive_source_amount():
    event = cc.parse(EVENT)
    event.source_amount = 0.0
    assert cc.build_plan(event, EVENT, "now").refused == "Invalid amounts/currencies"


def test_build_plan_refuses_a_nan_amount():
    event = cc.parse(EVENT)
    event.source_amount = float("nan")
    assert cc.build_plan(event, EVENT, "now").refused == "Non-numeric amount"


def test_build_plan_declares_a_non_yyyymmdd_date_unsupported():
    text = EVENT.replace("Conversion Date: 20261221", "Conversion Date: 21/12/2026")
    plan = cc.build_plan(cc.parse(text), text, "now")
    assert "chat-log fallback not ported" in plan.unsupported


def test_claim_raises_when_the_plan_is_unsupported(fake):
    text = EVENT.replace("Conversion Date: 20261221", "Conversion Date: 21/12/2026")
    with pytest.raises(RuntimeError, match="chat-log fallback"):
        cc.claim(meta(text))


def test_intake_row_lookup_returns_none_without_any_ids(fake):
    assert cc._intake_row_for("", "") is None


def test_row_status_of_an_out_of_range_row_is_blank(fake):
    assert cc._row_status(999) == ""


def test_release_with_no_intake_row_is_a_noop(fake):
    cc.release(meta())  # nothing to release, and nothing raised


def test_find_existing_ledger_lines_without_a_request_id_is_blank(fake):
    assert cc.find_existing_ledger_lines(MAIN, cc.OFFCHAIN_TAB, "") == ""


def test_a_leg_shorter_than_the_validated_column_skips_that_column(fake):
    leg = cc.Leg(MAIN, cc.OFFCHAIN_TAB, ["20261221", "only two cells"])
    assert cc.check_leg(leg) == ("", [])


def test_handle_refuses_to_write_without_intake_meta(fake):
    c = NativeContext(text=EVENT, flow=cc.FLOW, mode="on", dry_run=False, intake=None)
    with pytest.raises(RuntimeError, match="no intake meta"):
        cc.handle(c)


def test_handle_raises_when_the_intake_row_vanished_after_the_claim(fake, monkeypatch):
    cc.claim(meta())
    monkeypatch.setattr(cc, "_intake_row_for", lambda *a, **k: None)
    with pytest.raises(RuntimeError, match="vanished"):
        cc.handle(ctx())


def test_dedupe_key_is_the_request_transaction_id():
    assert cc.dedupe_key(EVENT) == REQ_ID
    assert cc.dedupe_key("nothing") == ""


def test_norm_cell_handles_blank_and_none():
    assert cc._norm_cell("") == ""
    assert cc._norm_cell(None) == ""


def test_intake_row_lookup_scans_past_a_non_matching_row(fake):
    fake.tabs[(OPS, cc.INTAKE_TAB)].append(
        ["999", "888", "other event", "", "Gary Teh", "offchain", "", "USD", "1.00"]
    )
    assert cc._intake_row_for(UPDATE_ID, MESSAGE_ID) is None
    assert cc._intake_row_for("999", "888") == 2


def test_canonicalize_matches_the_canonical_list_case_insensitively():
    assert cc.canonicalize_currency("brazilian reis") == "Brazilian Reis"
    assert cc.canonicalize_currency("BRAZILIAN REIS") == "Brazilian Reis"
    assert cc.canonicalize_currency("  usd  ") == "USD"


def test_canonicalize_returns_an_unknown_label_trimmed_and_never_uppercased(caplog):
    """The 2026-09-18 incident: upper-casing mints a NEW, separate balance label."""
    with caplog.at_level("WARNING"):
        assert cc.canonicalize_currency("  Bitcoin Cash ") == "Bitcoin Cash"
    assert "not in the canonical list" in caplog.text


def test_canonicalize_does_not_fetch_for_a_blank_label(monkeypatch):
    def boom():
        raise AssertionError("blank label must not trigger a fetch (:123)")

    monkeypatch.setattr(cc, "_fetch_canonical_currencies", boom)
    assert cc.canonicalize_currency("") == ""
    assert cc.canonicalize_currency(None) == ""
    assert cc.canonicalize_currency("   ") == ""


def test_the_canonical_list_is_cached_for_an_hour(monkeypatch):
    calls = []
    monkeypatch.setattr(cc, "_fetch_canonical_currencies", lambda: calls.append(1) or list(CANON))
    cc.canonical_currencies(now=1000.0)
    cc.canonical_currencies(now=1000.0 + 3599.0)
    assert len(calls) == 1
    cc.canonical_currencies(now=1000.0 + 3601.0)
    assert len(calls) == 2


def test_a_failed_canonical_fetch_raises_instead_of_writing_the_raw_label(monkeypatch):
    def boom():
        raise OSError("raw.githubusercontent.com unreachable")

    monkeypatch.setattr(cc, "_fetch_canonical_currencies", boom)
    with pytest.raises(cc.CanonicalCurrencyUnavailable) as exc:
        cc.canonicalize_currency("USD")
    assert "refusing to write 'USD'" in str(exc.value)


def test_handle_raises_on_a_failed_fetch_so_the_runner_releases_to_gas(fake, monkeypatch):
    def boom():
        raise OSError("network down")

    cc.claim(meta())
    monkeypatch.setattr(cc, "_fetch_canonical_currencies", boom)
    # claim() canonicalises too, so it warmed the 1h cache and handle() would answer from
    # it without ever calling boom. Clear it so the failure path is actually exercised.
    cc._CANONICAL_CACHE.clear()
    with pytest.raises(cc.CanonicalCurrencyUnavailable):
        cc.handle(ctx())
    assert legs(fake) == []
    # release() returns None by contract; it is the ROW that matters -- the claim must be
    # undone so the Apps Script cron picks the row up again.
    cc.release(meta())  # the runner's leg: hand the row back to the GAS cron
    assert cc._row_status(cc._intake_row_for("910001", "4242")) == cc.STATUS_NEW


def test_handle_writes_the_canonical_label_not_the_typed_one(fake):
    cc.claim(meta(_text("brazilian reis", "USD")))
    cc.handle(ctx(_text("brazilian reis", "USD")))
    wrote = legs(fake)
    assert wrote[0][4] == "Brazilian Reis"
    assert wrote[1][4] == "USD"


def test_claim_canonicalizes_the_currency_it_stores_in_the_intake_row(fake):
    cc.claim(meta(_text("brazilian reis", "USD")))
    assert intake_row(fake)[7] == "Brazilian Reis"
    assert intake_row(fake)[9] == "USD"


# --------------------------------------------- warehouse manager fallback (review B4)


def test_build_plan_falls_back_to_the_reporter_when_no_warehouse_manager():
    plan = cc.build_plan(
        cc.parse(_text("USD", "BRL", wm=None)), EVENT, "2026-12-22", reporter="Kirsten"
    )
    assert [leg.values[2] for leg in plan.legs] == ["Kirsten", "Kirsten"]


def test_an_explicit_warehouse_manager_beats_the_reporter_fallback():
    plan = cc.build_plan(cc.parse(EVENT), EVENT, "2026-12-22", reporter="Kirsten")
    assert [leg.values[2] for leg in plan.legs] == ["Gary Teh", "Gary Teh"]


def test_a_blank_warehouse_manager_and_no_reporter_still_writes_blank():
    plan = cc.build_plan(cc.parse(_text("USD", "BRL", wm=None)), EVENT, "2026-12-22")
    assert [leg.values[2] for leg in plan.legs] == ["", ""]


def test_handle_writes_the_verified_reporter_into_both_legs(fake):
    cc.claim(meta(_text("USD", "BRL", wm=None), name="Kirsten"))
    cc.handle(ctx(_text("USD", "BRL", wm=None), name="Kirsten"))
    assert [values[2] for values in legs(fake)] == ["Kirsten", "Kirsten"]


def test_the_claim_row_warehouse_manager_also_falls_back_to_the_reporter(fake):
    cc.claim(meta(_text("USD", "BRL", wm=None), name="Kirsten"))
    assert intake_row(fake)[4] == "Kirsten"


def test_fetch_canonical_currencies_parses_the_json_array(monkeypatch):
    payload = cc.json.dumps(["USD", " USD ", "", "Brazilian Reis"]).encode()

    class _Resp:
        status = 200

        def read(self):
            return payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cc.urllib.request, "urlopen", lambda *a, **k: _Resp())
    monkeypatch.setattr(cc, "_fetch_canonical_currencies", _REAL_FETCH)
    # GAS :102 pushes every non-blank trimmed value with NO dedupe (arr.forEach + push),
    # so the duplicate survives the port -- canonicalizeCurrency_ returns the first match.
    assert cc._fetch_canonical_currencies() == ["USD", "USD", "Brazilian Reis"]


def test_fetch_canonical_currencies_accepts_a_wrapped_object(monkeypatch):
    payload = cc.json.dumps({"currencies": ["USD", "BRL"]}).encode()

    class _Resp:
        status = 200

        def read(self):
            return payload

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cc.urllib.request, "urlopen", lambda *a, **k: _Resp())
    monkeypatch.setattr(cc, "_fetch_canonical_currencies", _REAL_FETCH)
    assert cc._fetch_canonical_currencies() == ["USD", "BRL"]


def test_fetch_canonical_currencies_raises_on_a_non_200(monkeypatch):
    class _Resp:
        status = 404

        def read(self):
            return b"[]"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cc.urllib.request, "urlopen", lambda *a, **k: _Resp())
    monkeypatch.setattr(cc, "_fetch_canonical_currencies", _REAL_FETCH)
    with pytest.raises(RuntimeError, match="HTTP 404"):
        cc._fetch_canonical_currencies()
