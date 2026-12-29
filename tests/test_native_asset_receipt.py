"""[KAN-305] [ASSET RECEIPT EVENT] native port.

Every expectation is taken from asset_receipt_ingest/Code.gs (tokenomics):
processAssetReceiptsFromTelegramChatLogs_ (Code.gs:71), loadKnownIds_
(Code.gs:234, read Code.gs:241, skip Code.gs:125), the QA GUARD
(Code.gs:178). The sheet layer is a fake holding the tabs the flow touches, so
the tests assert the exact cells appended, not just that "something" was
written.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from truesight_dao_client.server.config import get_settings
from truesight_dao_client.server.native import asset_receipt as ar

# The autouse _install_fake fixture patches ar.validation_rules to the live-shape
# rules, so keep a handle on the real one for the test that exercises it.
REAL_VALIDATION_RULES = ar.validation_rules
# the autouse fixture replaces sheets.sort_range with the fake, so the tests that
# exercise the REAL base.sort_range must reach it through this alias
REAL_SORT_RANGE = ar.sheets.sort_range

OPS = ar.OPS_SHEET_ID
MAIN = ar.MAIN_LEDGER_ID

OFFCHAIN_HEADERS = [
    "Date",
    "Description",
    "Fund Handler",
    "Amount",
    "Currency",
    "Is Revenue",
    "",
]
CURRENCIES_ROWS = [
    ["Currency", "Price in USD", "State", "", ""],
    ["Cacao Beans", "5", "Active", "", ""],
    ["Archived Asset", "1", "", "", ""],
    ["Short Row"],
    ["", "Orphan State Asset", "Live"],
    ["None Cell Asset", None, None],
]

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
        self.sorts: list[tuple] = []

    def get_values(self, spreadsheet_id, rng):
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
        if tab == "Currencies":
            assert key_path == get_settings().google_sa_json_ledger  # protected tab
        self.appends.append((ss, tab, list(values)))
        self.tabs.setdefault((ss, tab), []).append(list(values))

    def sort_range(
        self,
        spreadsheet_id,
        sheet_name,
        end_row_index,
        end_column_index,
        start_row_index=1,
        column_index=0,
        ascending=True,
        key_path=None,
    ):
        """Stand-in for sheets.sort_range: records the grid sort, sorts the block in place."""
        assert key_path == get_settings().google_sa_json_ledger  # protected Currencies tab
        self.sorts.append(
            (
                spreadsheet_id,
                sheet_name,
                start_row_index,
                end_row_index,
                end_column_index,
                column_index,
                ascending,
            )
        )
        rows = self.tabs.setdefault((spreadsheet_id, sheet_name), [])
        block = rows[start_row_index:end_row_index]
        block.sort(
            key=lambda row: str(row[column_index] if len(row) > column_index else "").casefold(),
            reverse=not ascending,
        )
        rows[start_row_index:end_row_index] = block
        return {}

    def batch_update(self, spreadsheet_id, data, key_path=None):
        self.updates.append((spreadsheet_id, data))
        for item in data:
            ss, tab, a1 = _split(spreadsheet_id, item["range"])
            rows = self.tabs.setdefault((ss, tab), [])
            m = _A1.match(a1)
            c1 = _ci(m.group(1))
            r1 = int(m.group(2)) if m.group(2) else 1
            for r_off, values_row in enumerate(item["values"]):
                while len(rows) < r1 + r_off:
                    rows.append([])
                row = rows[r1 - 1 + r_off]
                for offset, value in enumerate(values_row):
                    while len(row) <= c1 - 1 + offset:
                        row.append("")
                    row[c1 - 1 + offset] = value


CONTRIBUTORS_TAB = "Contributors contact information"
CONTRIBUTORS_ROWS = [["Contributors"], [], [], ["Gary Teh"], ["Kirsten"]]


CHAT_HEADER = ["update_id", "date", "chat", "message", "sender", "user", "text"]
CONTRIB_ROW_TEXT = (
    "[CONTRIBUTION EVENT]\n"
    "- Type: Time (USD)\n"
    "- Contributor(s): Gary Teh\n"
    "- Amount: 550 USD\n"
    "--------\n"
    "signed body"
)
RECEIPT_ROW_TEXT = (
    "[ASSET RECEIPT EVENT]\n"
    "- Currency: Fresh Asset\n"
    "- Amount: 100 pouches\n"
    "- Description: 100 pouches, landed cost 9.99 USD per pouch\n"
    "- Fund Handler: Gary Teh\n"
    "--------\n"
    "signed body"
)


def _chat_row(update_id, text):
    return [update_id, "2026-12-21", "chat", "msg", "sender", "user", text]


def _tabs(audit=None, offchain=None, currencies=None, contributors=None, chat_logs=None):
    return {
        (OPS, ar.AUDIT_TAB): audit if audit is not None else [list(ar.AUDIT_HEADERS)],
        (OPS, ar.CHAT_LOGS_TAB): (chat_logs if chat_logs is not None else [list(CHAT_HEADER)]),
        (MAIN, ar.OFFCHAIN_TAB): offchain if offchain is not None else [OFFCHAIN_HEADERS],
        (MAIN, CONTRIBUTORS_TAB): (
            contributors if contributors is not None else [list(r) for r in CONTRIBUTORS_ROWS]
        ),
        (MAIN, ar.CURRENCIES_TAB): (
            currencies if currencies is not None else [list(r) for r in CURRENCIES_ROWS]
        ),
    }


class _Holder:
    """Holds the default-tab fake (the autouse fixture installs it)."""

    s: FakeSheets


FAKE = _Holder()


@pytest.fixture(autouse=True)
def _install_fake(monkeypatch):
    fs = FakeSheets(_tabs())
    monkeypatch.setattr(ar.sheets, "get_values", fs.get_values)
    monkeypatch.setattr(ar.sheets, "append_row_raw", fs.append_row_raw)
    monkeypatch.setattr(ar.sheets, "batch_update", fs.batch_update)
    monkeypatch.setattr(ar.sheets, "sort_range", fs.sort_range)
    monkeypatch.setattr(ar, "validation_rules", lambda: LIVE_RULES)
    FAKE.s = fs
    return fs


# ------------------------------------- the DataValidation rules, as the live sheet has them
def _rule(ref=None, strict=False, kind="ONE_OF_RANGE"):
    values = [{"userEnteredValue": ref}] if ref is not None else []
    return {"condition": {"type": kind, "values": values}, "strict": strict}


CONTRIB_RANGE = "='Contributors contact information'!$A$4:$A$10"
CURRENCIES_RANGE = "=Currencies!$A$2:$A$10"
# Live state 2026-12-21: both offchain-leg columns validate against a range, neither strict.
LIVE_RULES = {
    (MAIN, ar.OFFCHAIN_TAB, "C"): _rule(CONTRIB_RANGE),
    (MAIN, ar.OFFCHAIN_TAB, "E"): _rule(CURRENCIES_RANGE),
}
STRICT_RULES = {
    (MAIN, ar.OFFCHAIN_TAB, "C"): _rule(CONTRIB_RANGE, strict=True),
    (MAIN, ar.OFFCHAIN_TAB, "E"): _rule(CURRENCIES_RANGE, strict=True),
}


class _Exec:
    def __init__(self, resp):
        self.resp = resp

    def execute(self):
        return self.resp


class _Spreadsheets:
    def __init__(self, calls, resp):
        self.calls = calls
        self.resp = resp

    def get(self, **kwargs):
        self.calls.append(kwargs)
        return _Exec(self.resp)


class _Service:
    def __init__(self, calls, resp):
        self.calls = calls
        self.resp = resp

    def spreadsheets(self):
        return _Spreadsheets(self.calls, self.resp)


class _Done:
    def __init__(self, resp):
        self.resp = resp

    def execute(self):
        return self.resp


class _GridService:
    """Grid API of the Sheets service: metadata get + batchUpdate, nothing else."""

    def __init__(self, calls, meta):
        self.calls = calls
        self.meta = meta

    def spreadsheets(self):
        return self

    def get(self, **kwargs):
        self.calls.append(("get", kwargs))
        return _Done(self.meta)

    def batchUpdate(self, **kwargs):
        self.calls.append(("batchUpdate", kwargs))
        return _Done({})


def _with_tabs(monkeypatch, **kwargs):
    """Re-install the fake with different tabs (chat logs, currencies, ...)."""
    fs = FakeSheets(_tabs(**kwargs))
    monkeypatch.setattr(ar.sheets, "get_values", fs.get_values)
    monkeypatch.setattr(ar.sheets, "append_row_raw", fs.append_row_raw)
    monkeypatch.setattr(ar.sheets, "batch_update", fs.batch_update)
    monkeypatch.setattr(ar.sheets, "sort_range", fs.sort_range)
    FAKE.s = fs
    return fs


RECEIPT = """[ASSET RECEIPT EVENT]
- Currency: Cacao Beans
- Amount: 100 pouches
- Description: 100 pouches of cacao
  landed cost 5.5 USD per pouch
- Fund Handler: Gary Teh
- Product Image: https://img.example/x.jpg
- Landing Page: https://agroverse.shop/x
--------
Signed by Gary Teh
The signed message body follows
"""


# --------------------------------------------------------------- tag anchoring
def test_first_non_empty_line_skips_leading_blanks():
    assert ar.first_non_empty_line("\n\n  [ASSET RECEIPT EVENT]\n- X: 1") == (
        "[ASSET RECEIPT EVENT]"
    )


def test_first_non_empty_line_blank_text_is_empty():
    assert ar.first_non_empty_line("   \n\t\n") == ""


def test_tag_is_anchored_to_the_first_non_empty_line():
    # A bare substring search (what the old cron effectively did) false-matches
    # a [CONTRIBUTION EVENT] that merely mentions the tag in prose.
    prose = "[CONTRIBUTION EVENT]\n- Description: this is not an [ASSET RECEIPT EVENT]"
    assert ar.is_asset_receipt(RECEIPT) is True
    assert ar.is_asset_receipt(prose) is False


# ---------------------------------------------------------------------- parse
def test_parse_reads_every_labelled_field():
    event = ar.parse(RECEIPT)
    assert event.currency == "Cacao Beans"
    assert event.amount_raw == "100"  # "100 pouches" -> the leading number
    assert event.fund_handler == "Gary Teh"
    assert event.product_image == "https://img.example/x.jpg"
    assert event.landing_page == "https://agroverse.shop/x"
    assert event.description == "100 pouches of cacao\nlanded cost 5.5 USD per pouch"
    assert event.quantity == 100.0


def test_parse_stops_at_the_signature_block_and_ignores_junk_lines():
    text = (
        "[ASSET RECEIPT EVENT]\n"
        "some prose line that is not a label\n"
        "- Currency: Cacao Beans\n"
        "--------\n"
        "- Amount: 99\n"
    )
    event = ar.parse(text)
    assert event.currency == "Cacao Beans"
    assert event.amount_raw == ""  # everything past '--------' is the signature


def test_parse_amount_without_digits_keeps_the_raw_value():
    event = ar.parse("[ASSET RECEIPT EVENT]\n- Amount: lots\n")
    assert event.amount_raw == "lots"
    assert event.quantity is None


def test_quantity_is_none_when_unparsable_or_absent():
    assert ar.Event(amount_raw="1..2").quantity is None
    assert ar.Event().quantity is None


# ------------------------------------------------------- unit cost / QA guard
def test_landed_cost_is_read_from_the_description():
    assert ar.parse_landed_cost_from_description("5 pouches\nlanded cost 12.75 USD") == 12.75
    assert ar.parse_landed_cost_from_description("no cost here") is None


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Test Widget", False),
        ("Widget (Test)", True),
        ("Widget test", True),
        ("Cacao Beans", False),
        ("", False),
    ],
)
def test_is_test_currency(name, expected):
    assert ar.is_test_currency(name) is expected


# ------------------------------------------------------------- the dedupe set
def test_known_update_ids_is_audit_col_a(monkeypatch):
    fs = FakeSheets(
        _tabs(
            audit=[
                list(ar.AUDIT_HEADERS),
                ["Edgar_1", "2026-12-21T00:00:00Z", "X", "1", "Gary Teh", "", "OK"],
                ["", "2026-12-21T00:00:00Z"],
                ["Edgar_2", "2026-12-21T00:00:00Z", "X", "1", "Gary Teh", "", "OK"],
            ]
        )
    )
    monkeypatch.setattr(ar.sheets, "get_values", fs.get_values)
    assert ar.known_update_ids() == {"Edgar_1", "Edgar_2"}
    assert ar.audit_row_for("Edgar_2") == 4
    assert ar.audit_row_for("Nope") is None
    assert ar.audit_row_for("") is None


# -------------------------------------------- data validation pre-check (2026-12-21)
def test_extract_rule_walks_the_grid_shape():
    resp = {
        "sheets": [{"data": [{"rowData": [{"values": [{"dataValidation": {"strict": True}}]}]}]}]
    }
    assert ar._extract_rule(resp) == {"strict": True}


@pytest.mark.parametrize(
    "resp",
    [
        {},
        {"sheets": []},
        {"sheets": [{}]},
        {"sheets": [{"data": [{}]}]},
        {"sheets": [{"data": [{"rowData": [{}]}]}]},
        {"sheets": [{"data": [{"rowData": [{"values": [{}]}]}]}]},
    ],
)
def test_extract_rule_missing_layers_is_an_empty_rule(resp):
    assert ar._extract_rule(resp) == {}


def test_validation_rules_reads_both_columns_with_grid_data(monkeypatch):
    monkeypatch.setattr(ar, "validation_rules", REAL_VALIDATION_RULES)
    calls: list[dict] = []
    resp = {"sheets": [{"data": [{"rowData": [{"values": [{"dataValidation": {"x": 1}}]}]}]}]}
    monkeypatch.setattr(ar.sheets, "sheets_service", lambda *a, **k: _Service(calls, resp))
    rules = ar.validation_rules()
    assert set(rules) == {
        (MAIN, ar.OFFCHAIN_TAB, "C"),
        (MAIN, ar.OFFCHAIN_TAB, "E"),
    }
    assert [c["ranges"] for c in calls] == [
        [f"{ar._q(ar.OFFCHAIN_TAB)}!C1"],
        [f"{ar._q(ar.OFFCHAIN_TAB)}!E1"],
    ]
    assert calls[0]["includeGridData"] is True
    assert calls[0]["fields"].startswith("sheets(data(rowData(values(dataValidation)")


def test_rule_allowlist_one_of_list_is_inline_and_skips_blanks():
    rule = _rule(kind="ONE_OF_LIST")
    rule["condition"]["values"] = [
        {"userEnteredValue": "Cacao Beans"},
        {"userEnteredValue": "  "},
    ]
    assert ar._rule_allowlist(MAIN, rule, {}) == {"Cacao Beans"}


def test_rule_allowlist_of_an_unsupported_condition_is_none():
    assert ar._rule_allowlist(MAIN, _rule(kind="TEXT_CONTAINS"), {}) is None
    assert ar._rule_allowlist(MAIN, _rule(), {}) is None  # ONE_OF_RANGE, no value
    assert ar._rule_allowlist(MAIN, _rule("not a range"), {}) is None


def test_rule_allowlist_reads_the_referenced_range_once():
    cache: dict = {}
    rule = _rule(CURRENCIES_RANGE)
    first = ar._rule_allowlist(MAIN, rule, cache)
    assert "Cacao Beans" in first
    assert ar._rule_allowlist(MAIN, rule, cache) is first  # second call is cached
    assert len(cache) == 1


def test_rule_allowlist_handles_a_single_cell_reference():
    # No ':' at all -- c1/r1 only, the c2 branch is not taken.
    assert "Cacao Beans" in ar._rule_allowlist(MAIN, _rule("=Currencies!$A$2"), {})


def test_rule_allowlist_handles_column_only_and_open_ended_ranges():
    assert "Cacao Beans" in ar._rule_allowlist(MAIN, _rule("=Currencies!$A:$A"), {})
    assert "Cacao Beans" in ar._rule_allowlist(MAIN, _rule("=Currencies!$A$2:$A"), {})


def test_leg_validation_accepts_a_value_the_strict_rule_lists():
    refusals, warnings = ar.leg_validation(ar.parse(RECEIPT), STRICT_RULES)
    assert (refusals, warnings) == ([], [])


def test_leg_validation_skips_blank_fields_and_columns_with_no_rule():
    assert ar.leg_validation(ar.Event(), LIVE_RULES) == ([], [])
    # only col C carries a rule here; the currency column is simply not checked
    refusals, warnings = ar.leg_validation(ar.parse(RECEIPT), LIVE_RULES)
    assert (refusals, warnings) == ([], [])


def test_leg_validation_non_strict_rule_warns_but_does_not_refuse():
    event = ar.parse(RECEIPT.replace("Gary Teh", "Nobody At All"))
    refusals, warnings = ar.leg_validation(event, LIVE_RULES)
    assert refusals == []
    assert len(warnings) == 1
    assert "not strict" in warnings[0]
    assert "Nobody At All" in warnings[0]


def test_leg_validation_strict_rule_refuses_each_bad_column():
    event = ar.parse(RECEIPT.replace("Gary Teh", "Nobody At All"))
    event.currency = "Ghost Asset"
    refusals, warnings = ar.leg_validation(event, STRICT_RULES)
    assert warnings == []
    assert len(refusals) == 2
    assert all("STRICT data" in r for r in refusals)


def test_leg_validation_strict_rule_with_an_unresolvable_allowlist_refuses():
    rules = {
        (MAIN, ar.OFFCHAIN_TAB, "E"): {
            "condition": {"type": "TEXT_CONTAINS", "values": []},
            "strict": True,
        }
    }
    refusals, _warnings = ar.leg_validation(ar.parse(RECEIPT), rules)
    assert len(refusals) == 1


def test_leg_validation_reads_the_rules_itself_when_not_given_any():
    refusals, warnings = ar.leg_validation(ar.parse(RECEIPT))
    assert (refusals, warnings) == ([], [])


def test_a_strict_rule_refuses_the_event_and_plans_no_leg(monkeypatch):
    monkeypatch.setattr(ar, "validation_rules", lambda: STRICT_RULES)
    event = ar.parse(RECEIPT.replace("Gary Teh", "Nobody At All"))
    plan = ar.build_plan(event, "Edgar_9", "2026-12-21T00:00:00Z")
    assert plan.outcome == "REFUSED"
    assert plan.refused and len(plan.refused) == 1
    assert plan.offchain_row == []  # no leg, no half-written row
    assert plan.currency_rate_row == []
    assert plan.audit_row[0] == "Edgar_9"
    assert plan.audit_row[6].startswith("REFUSED: ")


def test_a_non_strict_rule_warns_and_still_plans_the_leg():
    event = ar.parse(RECEIPT.replace("Gary Teh", "Nobody At All"))
    plan = ar.build_plan(event, "Edgar_w", "2026-12-21T00:00:00Z")
    assert plan.outcome == "OK"
    assert any("not strict" in note for note in plan.notes)
    assert plan.offchain_row[2] == "Nobody At All"


def test_test_currency_gets_no_rate_row_and_only_a_warning():
    event = ar.parse(RECEIPT.replace("Cacao Beans", "Widget (Test)"))
    plan = ar.build_plan(event, "Edgar_7", "2026-12-21T00:00:00Z")
    assert plan.outcome == "OK"
    assert plan.currency_rate_row == []
    assert any("QA GUARD" in note for note in plan.notes)
    assert any("not strict" in note for note in plan.notes)


# ------------------------------------------------------------------ build_plan
def test_missing_fields_is_skipped():
    plan = ar.build_plan(ar.parse("[ASSET RECEIPT EVENT]\n- Currency: X\n"), "U1", "NOW")
    assert plan.outcome == "SKIPPED: missing fields"
    assert plan.audit_row == ["U1", "NOW", "X", "", "", "", "SKIPPED: missing fields"]
    assert plan.offchain_row == []


def test_invalid_amount_is_skipped():
    text = "[ASSET RECEIPT EVENT]\n- Currency: Cacao Beans\n- Amount: 0\n- Fund Handler: Gary Teh\n"
    plan = ar.build_plan(ar.parse(text), "U2", "NOW")
    assert plan.outcome == "SKIPPED: invalid amount"
    assert plan.audit_row[6] == "SKIPPED: invalid amount"


def test_happy_path_plan_shape():
    plan = ar.build_plan(ar.parse(RECEIPT), "U3", "NOW")
    assert plan.outcome == "OK"
    assert plan.quantity == 100.0
    assert plan.unit_cost == 5.5  # landed cost from the description wins
    assert plan.currency_rate_row == []  # Cacao Beans already has a rate row
    assert plan.offchain_row_number == 2  # header is the only offchain row
    assert plan.offchain_row == [
        "NOW",
        "100 pouches of cacao\nlanded cost 5.5 USD per pouch",
        "Gary Teh",
        100.0,
        "Cacao Beans",
        "",
        "N",
    ]
    assert plan.audit_row == ["U3", "NOW", "Cacao Beans", "100", "Gary Teh", 2, "OK"]


def test_new_currency_gets_a_rate_row_at_the_landed_cost():
    event = ar.parse(RECEIPT.replace("Cacao Beans", "SunMint Pledge"))
    plan = ar.build_plan(event, "U4", "NOW")
    assert plan.currency_rate_row == ["SunMint Pledge", 5.5]


def test_unit_cost_falls_back_to_the_raw_amount_without_a_landed_cost():
    text = (
        "[ASSET RECEIPT EVENT]\n- Currency: SunMint Pledge\n- Amount: 7\n- Fund Handler: Gary Teh\n"
    )
    plan = ar.build_plan(ar.parse(text), "U5", "NOW")
    assert plan.unit_cost == 7.0
    assert plan.description == "Asset receipt: SunMint Pledge"


# ------------------------------------------------------------ claim / release
def test_claim_writes_a_dedupe_marker_native_can_see():
    meta = SimpleNamespace(update_id="Edgar_1")
    ar.claim(meta)
    assert FAKE.s.appends[-1] == (
        OPS,
        ar.AUDIT_TAB,
        ["Edgar_1", FAKE.s.appends[-1][2][1], "", "", "", "", ar.CLAIMED_MARK],
    )
    assert "Edgar_1" in ar.known_update_ids()


def test_claim_is_idempotent_and_ignores_a_blank_update_id():
    ar.claim(SimpleNamespace(update_id="Edgar_1"))
    before = len(FAKE.s.appends)
    ar.claim(SimpleNamespace(update_id="Edgar_1"))
    ar.claim(SimpleNamespace(update_id=""))
    assert len(FAKE.s.appends) == before


def test_release_blanks_col_a_so_the_cron_reprocesses():
    ar.claim(SimpleNamespace(update_id="Edgar_1"))
    ar.release(SimpleNamespace(update_id="Edgar_1"))
    row = FAKE.s.tabs[(OPS, ar.AUDIT_TAB)][-1]
    assert row[0] == ""
    assert row[6] == ar.RELEASED_MARK
    assert "Edgar_1" not in ar.known_update_ids()


def test_release_without_a_claim_row_is_a_noop():
    ar.release(SimpleNamespace(update_id="Never_Claimed"))
    assert FAKE.s.updates == []


# --------------------------------------------------------------------- handle
def _ctx(text, *, dry_run=False, update_id=None):
    intake = None if update_id is None else SimpleNamespace(update_id=update_id)
    return SimpleNamespace(text=text, dry_run=dry_run, intake=intake)


def test_dry_run_writes_nothing():
    plan = ar.handle(_ctx(RECEIPT, dry_run=True))
    assert plan.outcome == "OK"
    assert FAKE.s.appends == []


def test_handle_appends_offchain_leg_and_completes_the_claim_row():
    ar.claim(SimpleNamespace(update_id="Edgar_1"))
    audit_before = len(FAKE.s.tabs[(OPS, ar.AUDIT_TAB)])
    plan = ar.handle(_ctx(RECEIPT, update_id="Edgar_1"))
    assert plan.outcome == "OK"

    # the claim row was COMPLETED, not duplicated
    assert len(FAKE.s.tabs[(OPS, ar.AUDIT_TAB)]) == audit_before
    audit = FAKE.s.tabs[(OPS, ar.AUDIT_TAB)][-1]
    assert audit[0] == "Edgar_1"
    assert audit[2:5] == ["Cacao Beans", "100", "Gary Teh"]
    assert audit[5] == 2
    assert audit[6] == "OK"

    leg = FAKE.s.tabs[(MAIN, ar.OFFCHAIN_TAB)][-1]
    assert leg[1] == "100 pouches of cacao\nlanded cost 5.5 USD per pouch"
    assert leg[2] == "Gary Teh"
    assert leg[3] == 100.0 and isinstance(leg[3], float)
    assert leg[4] == "Cacao Beans"
    assert leg[5] == ""  # F is not written for an asset receipt
    assert leg[6] == "N"  # not revenue


def test_handle_adds_the_currencies_rate_row_for_a_new_currency():
    ar.handle(_ctx(RECEIPT.replace("Cacao Beans", "SunMint Pledge")))
    # the rate row is written BEFORE the leg it prices, so the leg is appended last
    assert FAKE.s.appends[-2] == (MAIN, ar.CURRENCIES_TAB, ["SunMint Pledge", 5.5])
    assert FAKE.s.appends[-1][1] == ar.OFFCHAIN_TAB


def test_handle_without_intake_appends_a_standalone_audit_row():
    ar.handle(_ctx(RECEIPT))
    audit = FAKE.s.tabs[(OPS, ar.AUDIT_TAB)][-1]
    assert audit[6] == "OK"
    assert audit[0] == ""


def test_handle_writes_only_the_audit_row_when_refused(monkeypatch):
    monkeypatch.setattr(ar, "validation_rules", lambda: STRICT_RULES)
    ar.handle(_ctx(RECEIPT.replace("Gary Teh", "Nobody At All")))
    assert FAKE.s.tabs[(MAIN, ar.OFFCHAIN_TAB)] == [OFFCHAIN_HEADERS]
    audit = FAKE.s.tabs[(OPS, ar.AUDIT_TAB)][-1]
    assert audit[6].startswith("REFUSED: ")


def test_dedupe_key_names_the_submission():
    assert ar.dedupe_key(RECEIPT) == "Cacao Beans|100|Gary Teh"
    assert ar.dedupe_key("nothing here") == ""


# ------------------------------------------------- the last two labels, the orphan State row,
# a plan with no audit row, and the QA-guard note reaching the logger
LABEL_RECEIPT = (
    "[ASSET RECEIPT EVENT]\n"
    "- Currency: Cacao Beans\n"
    "- Amount: 10\n"
    "- Fund Handler: Gary Teh\n"
    "- Product Image: https://img.example/beans.png\n"
    "- Landing Page: https://lp.example/beans\n"
)


def test_parse_reads_the_product_image_and_landing_page_labels():
    event = ar.parse(LABEL_RECEIPT)
    assert event.product_image == "https://img.example/beans.png"
    assert event.landing_page == "https://lp.example/beans"


def test_currency_row_index_is_an_exact_match_and_skips_the_header():
    # CURRENCIES_ROWS carries an ["", "Orphan State Asset", "Live"] row: no name -> no entry.
    assert ar.currency_row_index("Cacao Beans") == 2
    assert ar.currency_row_index("  Cacao Beans  ") == 2  # trimmed
    assert ar.currency_row_index("cacao beans") is None  # NOT case-folded (GAS parity)
    assert ar.currency_row_index("Currency") is None  # the header is not a data row
    assert ar.currency_row_index("") is None
    assert ar.currency_row_index(None) is None
    assert ar.currency_row_index("Nope") is None


def test_handle_with_no_audit_row_writes_nothing(monkeypatch):
    """The guard matters: a plan with no audit row must not touch either sheet."""
    monkeypatch.setattr(ar, "build_plan", lambda *a, **k: ar.Plan(update_id="Edgar_kan305_x"))
    plan = ar.handle(_ctx(RECEIPT))
    assert plan.audit_row == []
    assert FAKE.s.appends == []
    assert FAKE.s.updates == []


def test_handle_writes_the_leg_but_no_rate_row_for_a_test_currency():
    plan = ar.handle(_ctx(RECEIPT.replace("Cacao Beans", "Widget (Test)")))
    assert any("QA GUARD" in note for note in plan.notes)
    assert not any(a[1] == ar.CURRENCIES_TAB for a in FAKE.s.appends)
    assert FAKE.s.appends[-1][1] == ar.OFFCHAIN_TAB


def test_parse_ignores_an_unrecognised_label_line():
    """An unknown '- Batch: ...' line matches LABEL_RE but no handler arm: ignored, not fatal.

    The unknown label sits MID-receipt (another line follows it) so the last elif of the
    dispatch chain is evaluated False and control returns to the loop head -- the arc a
    trailing unknown label cannot exercise, because the loop exits instead of re-entering.
    """
    event = ar.parse(
        "[ASSET RECEIPT EVENT]\n- Currency: Cacao Beans\n- Batch: 2026A\n- Fund Handler: Gary Teh\n"
    )
    assert event.currency == "Cacao Beans"
    assert event.fund_handler == "Gary Teh"


# ------------------------------- B3: the paired [CONTRIBUTION EVENT] unit cost
def test_parse_contribution_fields_reads_the_contributor_and_usd_amount():
    fields = ar.parse_contribution_fields(CONTRIB_ROW_TEXT)
    assert fields["contributor"] == "Gary Teh"
    assert fields["amount"] == "550"


def test_parse_contribution_fields_aborts_on_a_non_usd_type():
    """Only a USD-typed contribution pairs: the Type line stops the parse outright."""
    text = "[CONTRIBUTION EVENT]\n- Type: Time (Minutes)\n- Contributor(s): Gary Teh\n"
    fields = ar.parse_contribution_fields(text)
    assert fields == {"contributor": None, "amount": None}


def test_parse_contribution_fields_keeps_an_amount_with_no_digits_verbatim():
    text = "[CONTRIBUTION EVENT]\n- Contributor(s): Gary Teh\n- Amount: TBD\n"
    assert ar.parse_contribution_fields(text)["amount"] == "TBD"


def test_parse_contribution_fields_ignores_unlabelled_lines():
    text = "[CONTRIBUTION EVENT]\nnot a field\n- Contributor(s): Gary Teh\n- Amount: 5"
    fields = ar.parse_contribution_fields(text)
    assert fields == {"contributor": "Gary Teh", "amount": "5"}


def test_usd_amount_variants():
    assert ar._usd_amount("550") == 550.0
    assert ar._usd_amount("-550") == 550.0  # Math.abs
    assert ar._usd_amount("") is None
    assert ar._usd_amount(None) is None
    assert ar._usd_amount(".") is None  # the regex matches, float() refuses


def test_event_row_index_skips_the_header_and_needs_an_update_id():
    rows = [CHAT_HEADER, _chat_row("Edgar_p0", "x"), _chat_row("Edgar_p1", "y")]
    assert ar._event_row_index(rows, "Edgar_p1") == 2
    assert ar._event_row_index(rows, "update_id") is None  # the header is not a row
    assert ar._event_row_index(rows, "Edgar_nope") is None
    assert ar._event_row_index(rows, "") is None


def test_paired_contribution_gives_usd_over_quantity(monkeypatch):
    logs = [
        CHAT_HEADER,
        _chat_row("Edgar_c1", CONTRIB_ROW_TEXT),
        _chat_row("Edgar_r1", RECEIPT_ROW_TEXT),
    ]
    _with_tabs(monkeypatch, chat_logs=logs)
    assert ar.find_paired_contribution_unit_cost("Edgar_r1", "Gary Teh", 100) == 5.5


def test_paired_contribution_scans_backwards_and_takes_the_nearest_match(monkeypatch):
    nearer = CONTRIB_ROW_TEXT.replace("550", "300")
    logs = [
        CHAT_HEADER,
        _chat_row("Edgar_c0", CONTRIB_ROW_TEXT),
        _chat_row("Edgar_c1", nearer),
        _chat_row("Edgar_r1", RECEIPT_ROW_TEXT),
    ]
    _with_tabs(monkeypatch, chat_logs=logs)
    assert ar.find_paired_contribution_unit_cost("Edgar_r1", "Gary Teh", 100) == 3.0


def test_paired_contribution_skips_other_handlers_and_other_tags(monkeypatch):
    other = CONTRIB_ROW_TEXT.replace("Gary Teh", "Kirsten")
    not_a_contribution = "[SALES EVENT]\n- Contributor(s): Gary Teh\n- Amount: 550 USD\n"
    logs = [
        CHAT_HEADER,
        _chat_row("Edgar_c0", CONTRIB_ROW_TEXT),
        _chat_row("Edgar_c1", not_a_contribution),
        _chat_row("Edgar_c2", other),
        _chat_row("Edgar_r1", RECEIPT_ROW_TEXT),
    ]
    _with_tabs(monkeypatch, chat_logs=logs)
    # the Kirsten row and the SALES row are skipped; the earlier Gary row still wins
    assert ar.find_paired_contribution_unit_cost("Edgar_r1", "Gary Teh", 100) == 5.5


def test_paired_contribution_skips_rows_with_no_usable_amount(monkeypatch):
    tbd = CONTRIB_ROW_TEXT.replace("550", "TBD")
    zero = CONTRIB_ROW_TEXT.replace("550", "0")
    logs = [
        CHAT_HEADER,
        _chat_row("Edgar_c0", CONTRIB_ROW_TEXT.replace("550", "200")),
        _chat_row("Edgar_c1", tbd),
        _chat_row("Edgar_c2", zero),
        _chat_row("Edgar_r1", RECEIPT_ROW_TEXT),
    ]
    _with_tabs(monkeypatch, chat_logs=logs)
    assert ar.find_paired_contribution_unit_cost("Edgar_r1", "Gary Teh", 100) == 2.0


def test_paired_contribution_returns_none_when_nothing_pairs(monkeypatch):
    logs = [CHAT_HEADER, _chat_row("Edgar_r1", RECEIPT_ROW_TEXT)]
    _with_tabs(monkeypatch, chat_logs=logs)
    assert ar.find_paired_contribution_unit_cost("Edgar_r1", "Gary Teh", 100) is None
    # no handler / no quantity / unknown row: all short-circuit to None
    assert ar.find_paired_contribution_unit_cost("Edgar_r1", "", 100) is None
    assert ar.find_paired_contribution_unit_cost("Edgar_r1", "Gary Teh", 0) is None
    assert ar.find_paired_contribution_unit_cost("Edgar_unknown", "Gary Teh", 100) is None
    assert ar.find_paired_contribution_unit_cost("", "Gary Teh", 100) is None


def test_paired_contribution_ignores_a_row_that_is_itself_the_first_data_row(monkeypatch):
    """range(start - 1, 0, -1) stops before the header -- nothing precedes row 2."""
    logs = [CHAT_HEADER, _chat_row("Edgar_r1", RECEIPT_ROW_TEXT)]
    _with_tabs(monkeypatch, chat_logs=logs)
    assert ar.find_paired_contribution_unit_cost("Edgar_r1", "Gary Teh", 100) is None


def test_unit_cost_for_prefers_the_pair_then_the_landed_cost_then_the_amount(monkeypatch):
    logs = [
        CHAT_HEADER,
        _chat_row("Edgar_c1", CONTRIB_ROW_TEXT),
        _chat_row("Edgar_r1", RECEIPT_ROW_TEXT),
    ]
    _with_tabs(monkeypatch, chat_logs=logs)
    event = ar.parse(RECEIPT_ROW_TEXT)
    assert ar.unit_cost_for("Edgar_r1", event, 100) == 5.5
    # no pair -> the description's landed cost (9.99), as GAS falls back
    assert ar.unit_cost_for("Edgar_c1", event, 100) == 9.99
    # no pair and no landed cost -> the raw amount
    bare = ar.parse("[ASSET RECEIPT EVENT]\n- Currency: X\n- Amount: 100\n- Fund Handler: Gary Teh")
    assert ar.unit_cost_for("Edgar_c1", bare, 100) == 100


def test_build_plan_writes_the_paired_unit_cost_into_the_currencies_row(monkeypatch):
    logs = [
        CHAT_HEADER,
        _chat_row("Edgar_c1", CONTRIB_ROW_TEXT),
        _chat_row("Edgar_r1", RECEIPT_ROW_TEXT),
    ]
    _with_tabs(monkeypatch, chat_logs=logs)
    event = ar.parse(RECEIPT_ROW_TEXT)
    plan = ar.build_plan(event, "Edgar_r1", "2026-12-21T00:00:00Z")
    assert plan.outcome == "OK"
    assert plan.unit_cost == 5.5  # NOT the 9.99 landed cost in the description
    assert plan.currency_rate_row == ["Fresh Asset", 5.5]


def test_build_plan_falls_back_to_the_landed_cost_when_no_contribution_pairs(monkeypatch):
    logs = [CHAT_HEADER, _chat_row("Edgar_r1", RECEIPT_ROW_TEXT)]
    _with_tabs(monkeypatch, chat_logs=logs)
    event = ar.parse(RECEIPT_ROW_TEXT)
    plan = ar.build_plan(event, "Edgar_r1", "2026-12-21T00:00:00Z")
    assert plan.unit_cost == 9.99
    assert plan.currency_rate_row == ["Fresh Asset", 9.99]


# ------------- B4: fillEmptyCurrencyCells_ + sortCurrencies_
def test_col_letter_covers_single_double_and_rollover_columns():
    assert ar._col_letter(1) == "A"
    assert ar._col_letter(5) == "E"
    assert ar._col_letter(26) == "Z"
    assert ar._col_letter(27) == "AA"
    assert ar._col_letter(52) == "AZ"


def test_last_used_col_ignores_trailing_blanks_and_defaults_to_one():
    assert ar._last_used_col(["a", "b", "", ""]) == 2
    assert ar._last_used_col(["", "", ""]) == 1
    assert ar._last_used_col([]) == 1


def test_fill_empty_currency_cells_writes_both_empty_labels():
    event = ar.parse(RECEIPT)
    cells = ar.fill_empty_currency_cells(event, 2)  # Cacao Beans row: D and E empty
    assert cells == {4: "https://img.example/x.jpg", 5: "https://agroverse.shop/x"}


def test_fill_empty_currency_cells_never_overwrites_a_populated_cell(monkeypatch):
    currencies = [
        ["Currency", "Price in USD", "State"],
        ["Cacao Beans", "5", "Active", "https://already.png", ""],
    ]
    _with_tabs(monkeypatch, currencies=currencies)
    event = ar.parse(RECEIPT)
    assert ar.fill_empty_currency_cells(event, 2) == {5: "https://agroverse.shop/x"}


def test_fill_empty_currency_cells_needs_a_row_and_a_label():
    assert ar.fill_empty_currency_cells(ar.parse(RECEIPT), 0) == {}
    bare = ar.parse("[ASSET RECEIPT EVENT]\n- Currency: X\n")
    assert ar.fill_empty_currency_cells(bare, 2) == {}


def test_fill_empty_currency_cells_tolerates_a_row_the_read_did_not_return(monkeypatch):
    fs = FakeSheets({})
    monkeypatch.setattr(ar.sheets, "get_values", lambda *a, **k: [])
    assert ar.fill_empty_currency_cells(ar.parse(RECEIPT), 2) == {
        4: "https://img.example/x.jpg",
        5: "https://agroverse.shop/x",
    }
    assert fs.appends == []


def test_build_plan_asks_for_a_sort_when_it_appends_a_rate_row(monkeypatch):
    monkeypatch.setattr(ar, "find_paired_contribution_unit_cost", lambda *a: None)
    event = ar.parse(RECEIPT_ROW_TEXT)  # "Fresh Asset" is not on the Currencies tab
    plan = ar.build_plan(event, "Edgar_s1", "2026-12-21T00:00:00Z")
    assert plan.currency_rate_row == ["Fresh Asset", 9.99]
    assert plan.currency_sort is True
    assert plan.currency_fill_cells == {}
    assert plan.currency_fill_row == 0


def test_build_plan_plans_the_fill_through_for_an_existing_currency():
    event = ar.parse(RECEIPT)  # "Cacao Beans" already has a row, D and E empty
    plan = ar.build_plan(event, "Edgar_f1", "2026-12-21T00:00:00Z")
    assert plan.currency_rate_row == []
    assert plan.currency_sort is False
    assert plan.currency_fill_row == 2
    assert plan.currency_fill_cells == {
        4: "https://img.example/x.jpg",
        5: "https://agroverse.shop/x",
    }
    assert any("fill-through" in note for note in plan.notes)


def test_fill_payload_is_one_item_per_cell():
    payload = ar._fill_payload(2, {4: "img", 5: "lp"})
    assert payload == [
        {"range": f"{ar._q(ar.CURRENCIES_TAB)}!D2", "values": [["img"]]},
        {"range": f"{ar._q(ar.CURRENCIES_TAB)}!E2", "values": [["lp"]]},
    ]


def test_handle_sorts_after_appending_a_new_rate_row(monkeypatch):
    monkeypatch.setattr(ar, "find_paired_contribution_unit_cost", lambda *a: None)
    currencies = [
        ["Currency", "Price in USD", "State"],
        ["Zzz Asset", "1", "Active"],
        ["Cacao Beans", "5", "Active"],
    ]
    fs = _with_tabs(monkeypatch=monkeypatch, currencies=currencies)
    plan = ar.handle(_ctx(RECEIPT_ROW_TEXT))
    assert plan.currency_rate_row[0] == "Fresh Asset"
    names = [r[0] for r in fs.tabs[(MAIN, ar.CURRENCIES_TAB)][1:]]
    assert names == sorted(names, key=str.casefold)


def test_handle_applies_the_fill_through_on_an_existing_currency():
    plan = ar.handle(_ctx(RECEIPT))
    assert plan.currency_fill_cells
    row = plan.currency_fill_row
    tab = FAKE.s.tabs[(MAIN, ar.CURRENCIES_TAB)]
    assert tab[row - 1][3] == "https://img.example/x.jpg"
    assert tab[row - 1][4] == "https://agroverse.shop/x"


# --------------------------------------------------------------------------- B5
# The Currencies re-sort must move CELLS (grid sortRange), never rewrite VALUES:
# the 53 =formulas in col B would be frozen into numbers by a values round-trip.


def test_sheets_sort_range_sends_a_grid_sort_request(monkeypatch):
    calls: list[tuple] = []
    meta = {"sheets": [{"properties": {"sheetId": 42, "title": "Currencies"}}]}
    monkeypatch.setattr(ar.sheets, "sheets_service", lambda *a, **k: _GridService(calls, meta))
    REAL_SORT_RANGE(MAIN, ar.CURRENCIES_TAB, end_row_index=9, end_column_index=7)

    (kind_get, get_kwargs), (kind_sort, sort_kwargs) = calls
    assert kind_get == "get"
    assert get_kwargs["spreadsheetId"] == MAIN
    assert "sheets(properties(sheetId,title))" in get_kwargs["fields"]
    assert kind_sort == "batchUpdate"
    assert sort_kwargs["spreadsheetId"] == MAIN
    request = sort_kwargs["body"]["requests"][0]["sortRange"]
    assert request["range"] == {
        "sheetId": 42,
        "startRowIndex": 1,
        "endRowIndex": 9,
        "startColumnIndex": 0,
        "endColumnIndex": 7,
    }
    assert request["sortSpecs"] == [{"dimensionIndex": 0, "sortOrder": "ASCENDING"}]
    # a grid sort carries NO values payload
    assert "data" not in sort_kwargs["body"]


def test_sheets_sort_range_descending_and_custom_key_column(monkeypatch):
    calls: list[tuple] = []
    meta = {"sheets": [{"properties": {"sheetId": 7, "title": "Currencies"}}]}
    monkeypatch.setattr(ar.sheets, "sheets_service", lambda *a, **k: _GridService(calls, meta))
    REAL_SORT_RANGE(
        MAIN,
        ar.CURRENCIES_TAB,
        end_row_index=4,
        end_column_index=3,
        start_row_index=2,
        column_index=2,
        ascending=False,
    )
    request = calls[1][1]["body"]["requests"][0]["sortRange"]
    assert request["range"]["startRowIndex"] == 2
    assert request["sortSpecs"] == [{"dimensionIndex": 2, "sortOrder": "DESCENDING"}]


def test_sheets_sort_range_refuses_an_unknown_sheet_name(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        ar.sheets, "sheets_service", lambda *a, **k: _GridService(calls, {"sheets": []})
    )
    with pytest.raises(KeyError):
        REAL_SORT_RANGE(MAIN, "No Such Tab", end_row_index=3, end_column_index=2)
    assert [c[0] for c in calls] == ["get"]


def test_sort_currencies_uses_the_grid_sort_and_never_rewrites_values(monkeypatch):
    fs = _with_tabs(
        monkeypatch,
        currencies=[
            ["Currency", "Price in USD", "State"],
            ["Beta", "=B2*2", "Active"],
            ["apple", "5", "Active"],
        ],
    )
    assert ar.sort_currencies() == 2
    assert fs.sorts == [(MAIN, ar.CURRENCIES_TAB, 1, 3, 3, 0, True)]
    # THE regression guard: the sort path writes no values at all
    assert fs.updates == []
    assert [row[0] for row in fs.tabs[(MAIN, ar.CURRENCIES_TAB)][1:]] == ["apple", "Beta"]


def test_sort_currencies_is_a_no_op_when_already_ordered(monkeypatch):
    fs = _with_tabs(
        monkeypatch,
        currencies=[
            ["Currency", "Price in USD", "State"],
            ["apple", "5", "Active"],
            ["Beta", "1", "Active"],
        ],
    )
    assert ar.sort_currencies() == 0
    assert fs.sorts == []
    assert fs.updates == []


def test_sort_currencies_trims_trailing_blanks_and_ignores_a_lone_row(monkeypatch):
    fs = _with_tabs(
        monkeypatch,
        currencies=[
            ["Currency", "Price in USD", "State"],
            ["Cacao Beans", "5", "Active"],
            ["", "", ""],
        ],
    )
    assert ar.sort_currencies() == 0
    assert fs.sorts == []
