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

from truesight_dao_client.server.native import asset_receipt as ar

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

    def append_row_raw(self, spreadsheet_id, rng, values):
        ss, tab, _ = _split(spreadsheet_id, rng)
        self.appends.append((ss, tab, list(values)))
        self.tabs.setdefault((ss, tab), []).append(list(values))

    def batch_update(self, spreadsheet_id, data, key_path=None):
        self.updates.append((spreadsheet_id, data))
        for item in data:
            ss, tab, a1 = _split(spreadsheet_id, item["range"])
            rows = self.tabs.setdefault((ss, tab), [])
            m = _A1.match(a1)
            c1 = _ci(m.group(1))
            r1 = int(m.group(2)) if m.group(2) else 1
            row = rows[r1 - 1]
            for offset, value in enumerate(item["values"][0]):
                while len(row) <= c1 - 1 + offset:
                    row.append("")
                row[c1 - 1 + offset] = value


def _tabs(audit=None, offchain=None, entities=None, currencies=None):
    return {
        (OPS, ar.AUDIT_TAB): audit if audit is not None else [list(ar.AUDIT_HEADERS)],
        (MAIN, ar.OFFCHAIN_TAB): offchain if offchain is not None else [OFFCHAIN_HEADERS],
        (MAIN, ar.ENTITIES_TAB): (
            entities if entities is not None else [["Gary Teh", "", " "], ["Kirsten"]]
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


# --------------------------------------------- Entities / State pre-write check
def test_entities_is_case_folded_and_skips_blanks():
    assert ar.entities() == {"gary teh", "kirsten"}


def test_currency_states_maps_name_to_state():
    states = ar.currency_states()
    assert states["cacao beans"] == "Active"
    assert states["archived asset"] == ""
    assert states["short row"] == ""  # a short row cannot shift the State column


def test_currency_states_without_a_state_heading_is_empty(monkeypatch):
    fs = FakeSheets(_tabs(currencies=[["Currency", "Price"], ["Cacao Beans", "5"]]))
    monkeypatch.setattr(ar.sheets, "get_values", fs.get_values)
    assert ar.currency_states() == {}


def test_refuses_when_the_fund_handler_is_not_in_entities():
    event = ar.parse(RECEIPT.replace("Gary Teh", "Nobody At All"))
    assert event.fund_handler == "Nobody At All"
    reasons = ar.refusal_reasons(event)
    assert len(reasons) == 1
    assert "Entities" in reasons[0]
    plan = ar.build_plan(event, "Edgar_9", "2026-12-21T00:00:00Z")
    assert plan.outcome == "REFUSED"
    assert plan.offchain_row == []  # no leg, no half-written row
    assert plan.currency_rate_row == []
    assert plan.audit_row[0] == "Edgar_9"
    assert plan.audit_row[6].startswith("REFUSED: Fund Handler")


def test_refuses_when_an_existing_currency_has_no_state():
    event = ar.parse(RECEIPT.replace("Cacao Beans", "Archived Asset"))
    reasons = ar.refusal_reasons(event)
    assert len(reasons) == 1
    assert "empty State" in reasons[0]


def test_both_refusals_are_reported_together():
    event = ar.parse(RECEIPT.replace("Cacao Beans", "Archived Asset").replace("Gary", "Guy"))
    plan = ar.build_plan(event, "Edgar_8", "2026-12-21T00:00:00Z")
    assert len(plan.refused) == 2
    assert "; " in plan.reason


def test_test_currency_skips_the_state_check_and_gets_no_rate_row():
    event = ar.parse(RECEIPT.replace("Cacao Beans", "Widget (Test)"))
    assert ar.refusal_reasons(event) == []
    plan = ar.build_plan(event, "Edgar_7", "2026-12-21T00:00:00Z")
    assert plan.outcome == "OK"
    assert plan.currency_rate_row == []
    assert any("QA GUARD" in note for note in plan.notes)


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


def test_handle_writes_only_the_audit_row_when_refused():
    ar.handle(_ctx(RECEIPT.replace("Gary Teh", "Nobody At All")))
    assert FAKE.s.tabs[(MAIN, ar.OFFCHAIN_TAB)] == [OFFCHAIN_HEADERS]
    audit = FAKE.s.tabs[(OPS, ar.AUDIT_TAB)][-1]
    assert audit[6].startswith("REFUSED: Fund Handler")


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


def test_currency_states_skips_a_row_whose_name_cell_is_blank():
    # CURRENCIES_ROWS carries an ["", "Orphan State Asset", "Live"] row: no name -> no entry.
    assert "orphan state asset" not in " ".join(ar.currency_states())


def test_handle_with_no_audit_row_writes_nothing(monkeypatch):
    """The guard matters: a plan with no audit row must not touch either sheet."""
    monkeypatch.setattr(ar, "build_plan", lambda *a, **k: ar.Plan(update_id="Edgar_kan305_x"))
    plan = ar.handle(_ctx(RECEIPT))
    assert plan.audit_row == []
    assert FAKE.s.appends == []
    assert FAKE.s.updates == []


def test_handle_writes_the_leg_but_no_rate_row_for_a_test_currency():
    plan = ar.handle(_ctx(RECEIPT.replace("Cacao Beans", "Widget (Test)")))
    assert plan.notes and "QA GUARD" in plan.notes[0]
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
