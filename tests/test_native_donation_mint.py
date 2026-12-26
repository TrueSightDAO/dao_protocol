"""[KAN-313] tests for the native [DONATION MINT EVENT] flow.

Every branch of ``truesight_dao_client/server/native/donation_mint.py`` is exercised
against an in-process fake of the sheets layer: nothing here touches a spreadsheet.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from truesight_dao_client.server.native import donation_mint as dm
from truesight_dao_client.server.native.base import REGISTRY, flows_for_tags

CURRENCY = "SunMint Tree Planting Pledge - QR Code"
LEDGER_URL = "https://truesight.me/sunmint/bec"
MANAGED_ID = "1BECmanagedLedgerSheetId0000000000000"
TODAY = "20261223"
PROOF = "https://github.com/TrueSightDAO/qr_codes/blob/main/proof.jpg"
GARY_PK = "PUBKEYGARY"
SENTINEL_PK = "PUBKEYSENTINEL"
OUTSIDER_PK = "PUBKEYOUTSIDER"
QR_CODE = "PLEDGE_20261223_abcd1234"

# KAN-311: the signer as Edgar VERIFIED it -- never read out of the message text.
GOVERNOR = dm.Submitter(name="Gary Teh", email="gary@truesight.me", is_governor=True)
SENTINEL = dm.Submitter(name="Sentinel Sam", email="sentinel@truesight.me")
MALLORY = dm.Submitter(name="Outsider Olga", email="olga@example.com")

CURRENCY_ROW = [
    CURRENCY,
    25,
    "TRUE",
    "img.png",
    "https://truesight.me/pledge",
    LEDGER_URL,
    "",
    "",
    "",
    "",
]
CURRENCY_DATA = {
    "product_name": CURRENCY,
    "product_image": "img.png",
    "landing_page": "https://truesight.me/pledge",
    "ledger": LEDGER_URL,
    "farm_name": "",
    "state": "",
    "country": "",
    "year": "",
}


def contact_row(name, flag):
    return [name] + [""] * 21 + [flag]


def shipment_row(url, resolved):
    row = [""] * 28
    row[11] = url
    row[27] = resolved
    return row


class FakeSheets:
    """The four sheets primitives the flow uses, in memory."""

    def __init__(self):
        self.tabs: dict = {}
        self.cells: dict = {}
        self.raise_tabs: set = set()
        self.appended: list = []
        self.updates: list = []
        self.batch_updates: list = []
        self.next_row = 100
        self.drop_appended_rows = False

    def _tab(self, a1_range):
        tab, _, rng = a1_range.partition("!")
        return tab.strip().strip("'").upper(), rng.upper()

    def get_values(self, spreadsheet_id, a1_range, key_path=None):
        name, rng = self._tab(a1_range)
        if name in self.raise_tabs:
            raise RuntimeError(f"no such tab: {a1_range}")
        if (name, rng) in self.cells:
            return [[self.cells[(name, rng)]]]
        return [list(row) for row in self.tabs.get(name, [])]

    def append_row_raw(self, spreadsheet_id, a1_range, row, key_path=None):
        name, _ = self._tab(a1_range)
        self.next_row += 1
        self.appended.append((spreadsheet_id, name, list(row)))
        return {"updates": {"updatedRange": f"{name}!A{self.next_row}"}}

    def appended_rows(self, response):
        if self.drop_appended_rows:
            return []
        rng = ((response or {}).get("updates") or {}).get("updatedRange", "")
        match = re.search(r"A(\d+)", rng)
        return [int(match.group(1))] if match else []

    def update_cell(self, spreadsheet_id, a1_range, value, key_path=None):
        self.updates.append((spreadsheet_id, a1_range, value))
        return {}

    def batch_update(self, spreadsheet_id, data, key_path=None):
        self.batch_updates.append((spreadsheet_id, data))
        return {}

    def batched_rows(self):
        """Every row written through batch_update, in order."""
        return [d["values"][0] for _sid, data in self.batch_updates for d in data]

    def appended_in(self, tab):
        return [row for _sid, name, row in self.appended if name == tab]


def seed(fake):
    fake.tabs = {
        "CURRENCIES": [list(CURRENCY_ROW)],
        "GOVERNORS": [["Gary Teh"], ["Sophia Truesight"]],
        "CONTRIBUTORS DIGITAL SIGNATURES": [
            ["Gary Teh", "", "", "", GARY_PK],
            ["Sentinel Sam", "", "", "", " " + SENTINEL_PK + " "],
            ["Outsider Olga", "", "", "", OUTSIDER_PK],
            ["No Key Ned", "", "", "", ""],
        ],
        "CONTRIBUTORS CONTACT INFORMATION": [
            contact_row("Sentinel Sam", "TRUE"),
            contact_row("Gary Teh", "FALSE"),
            contact_row("", "TRUE"),
        ],
        "AGROVERSE QR CODES": [["PLEDGE_20260101_existing"]],
        "SHIPMENT LEDGER LISTING": [
            shipment_row(LEDGER_URL, f"https://docs.google.com/spreadsheets/d/{MANAGED_ID}/edit")
        ],
        "DONATION PLEDGE": [],
        "OFFCHAIN TRANSACTIONS": [],
        "TRANSACTIONS": [],
    }
    fake.cells[("GOVERNORS", "E12:E12")] = "TRUE"
    return fake


@pytest.fixture
def fake(monkeypatch):
    sheets_fake = seed(FakeSheets())
    monkeypatch.setattr(dm.sheets, "get_values", sheets_fake.get_values)
    monkeypatch.setattr(dm.sheets, "append_row_raw", sheets_fake.append_row_raw)
    monkeypatch.setattr(dm.sheets, "appended_rows", sheets_fake.appended_rows)
    monkeypatch.setattr(dm.sheets, "update_cell", sheets_fake.update_cell)
    monkeypatch.setattr(dm.sheets, "batch_update", sheets_fake.batch_update)
    return sheets_fake


def donation_text(
    qr=QR_CODE,
    currency=CURRENCY,
    donor_name="Jane Donor",
    donor_email="jane@example.com",
    amount="50",
    proof=PROOF,
    landing_page="",
    signature=GARY_PK,
):
    lines = ["[DONATION MINT EVENT]", f"- QR Code: {qr}", f"- Currency: {currency}"]
    if donor_name is not None:
        lines.append(f"- Donor Name: {donor_name}")
    if donor_email is not None:
        lines.append(f"- Donor Email: {donor_email}")
    if amount is not None:
        lines.append(f"- Donation Amount: {amount}")
    lines.append(f"- Destination Contribution File Location: {proof}")
    if landing_page:
        lines.append(f"- Landing Page: {landing_page}")
    lines += ["--------", f"My Digital Signature: {signature}"]
    return "\n".join(lines)


def ctx(
    text,
    update_id="9001",
    message_id="77",
    dry_run=False,
    intake=True,
    submitter=GOVERNOR,
):
    meta = dm.IntakeMeta(text=text, update_id=update_id, message_id=message_id) if intake else None
    return dm.NativeContext(
        text=text,
        flow=dm.FLOW,
        mode="shadow" if dry_run else "on",
        dry_run=dry_run,
        intake=meta,
        submitter=submitter,
    )


# ------------------------------------------------------------------ parsing helpers


def test_parse_fields_reads_the_event_body():
    fields = dm.parse_fields(donation_text())
    assert fields["qr_code"] == QR_CODE
    assert fields["currency"] == CURRENCY
    assert fields["donation_amount"] == "50"
    assert fields["destination_contribution_file_location"] == PROOF
    assert "my_digital_signature" not in fields  # everything past `--------` is dropped


def test_parse_fields_cuts_at_the_dashes_marker():
    text = f"[DONATION MINT EVENT]\n- QR Code: {QR_CODE}\n--------\n- QR Code: OTHER"
    assert dm.parse_fields(text)["qr_code"] == QR_CODE


def test_parse_fields_skips_blank_tag_and_unparseable_lines():
    text = "[DONATION MINT EVENT]\n\n- Currency: " + CURRENCY + "\njust some words\nCurrency: X"
    fields = dm.parse_fields(text)
    assert fields["currency"] == "X"  # the later bare line wins, no dash required
    assert "just_some_words" not in fields


def test_parse_fields_empty_text():
    assert dm.parse_fields("") == {}


def test_build_event_takes_the_signature_from_the_message_tail():
    text = donation_text()
    event = dm.build_event(dm.parse_fields(text), text)
    assert event.qr_code == QR_CODE
    assert event.donor_name == "Jane Donor"
    assert event.donor_email == "jane@example.com"
    assert event.donation_amount == "50"
    assert event.visual_proof_url == PROOF
    assert event.submitted_by == GARY_PK


def test_build_event_without_a_signature_line():
    text = f"[DONATION MINT EVENT]\n- QR Code: {QR_CODE}"
    event = dm.build_event(dm.parse_fields(text), text)
    assert event.submitted_by == ""


@pytest.mark.parametrize(
    "raw,expected",
    [("50", 50.0), ("50.5 units", 50.5), (".5", 0.5), ("", None), ("abc", None), (None, None)],
)
def test_js_parse_float(raw, expected):
    assert dm.js_parse_float(raw) == expected


def test_cell_and_string_helpers():
    assert dm._cell(["a"], 5) == ""
    assert dm._cell([None], 0) == ""
    assert dm._cell(["a"], 0) == "a"
    assert dm._s(None) == ""
    assert dm._s("  x  ") == "x"


def test_iso_now_is_javascript_isoformat():
    moment = datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=timezone.utc)
    assert dm.iso_now(moment) == "2026-01-02T03:04:05.678Z"


def test_date_str_uses_the_script_timezone(monkeypatch):
    """Default = the GAS project's appsscript.json zone (America/Bahia, UTC-3)."""
    monkeypatch.delenv(dm.SCRIPT_TIMEZONE_ENV, raising=False)
    assert dm.SCRIPT_TIMEZONE_DEFAULT == "America/Bahia"
    # 01:00Z is still the previous day in Bahia but the same day in UTC.
    assert dm.date_str(datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc)) == "20261222"


def test_date_str_honours_an_env_timezone(monkeypatch):
    monkeypatch.setenv(dm.SCRIPT_TIMEZONE_ENV, "UTC")
    assert dm.date_str(datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc)) == "20261223"


def test_date_str_unknown_timezone_degrades_to_utc(monkeypatch):
    monkeypatch.setenv(dm.SCRIPT_TIMEZONE_ENV, "Mars/Olympus")
    assert dm.date_str(datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc)) == "20261223"


# ------------------------------------------------------------------ currency lookup


def test_find_currency_returns_the_currencies_row(fake):
    assert dm.find_currency(CURRENCY) == CURRENCY_DATA
    assert dm.find_currency(CURRENCY.lower()) == CURRENCY_DATA


def test_find_currency_empty_name_is_none(fake):
    assert dm.find_currency("") is None
    assert dm.find_currency(None) is None


def test_find_currency_skips_blank_non_serializable_and_other_rows(fake):
    fake.tabs["CURRENCIES"] = [
        ["", 25, "TRUE", "", "", "", "", "", "", ""],
        ["Other Tree Planting Pledge - QR Code", 25, "FALSE", "", "", "", "", "", "", ""],
        ["Cacao Bag", 25, "TRUE", "", "", "", "", "", "", ""],
    ]
    assert dm.find_currency("Other Tree Planting Pledge - QR Code") is None


def test_find_currency_accepts_a_real_boolean_serializable(fake):
    fake.tabs["CURRENCIES"] = [
        ["Bool Tree Planting Pledge - QR Code", 25, True, "", "", "", "", "", "", ""]
    ]
    found = dm.find_currency("Bool Tree Planting Pledge - QR Code")
    assert found["product_name"] == "Bool Tree Planting Pledge - QR Code"


def test_ledger_name_prefers_the_agl_segment():
    assert dm.ledger_name_from({"ledger": "https://truesight.me/agl4"}) == "AGL4"


def test_ledger_name_falls_back_to_the_last_path_segment():
    assert dm.ledger_name_from({"ledger": "https://truesight.me/sunmint/bec/?a=1#b"}) == "BEC"


def test_ledger_name_without_a_url_is_blank():
    assert dm.ledger_name_from({"ledger": ""}) == ""
    assert dm.ledger_name_from(None) == ""


# ------------------------------------------------------------------ sheet readers


def test_read_governors_lower_cases_the_key(fake):
    fake.tabs["GOVERNORS"] = [["Gary Teh"], [""], ["Sophia Truesight"]]
    assert dm.read_governors() == {"gary teh": "Gary Teh", "sophia truesight": "Sophia Truesight"}


def test_read_active_signatures_strips_key_whitespace_and_skips_blanks(fake):
    signatures = dm.read_active_signatures()
    assert signatures[GARY_PK] == "Gary Teh"
    assert signatures[SENTINEL_PK] == "Sentinel Sam"
    assert "" not in signatures


def test_read_sentinels_returns_only_the_true_flag(fake):
    assert dm.read_sentinels() == {"sentinel sam": "Sentinel Sam"}


def test_read_sentinels_failure_is_swallowed(fake):
    fake.raise_tabs.add("CONTRIBUTORS CONTACT INFORMATION")
    assert dm.read_sentinels() == {}


def test_read_allow_sentinels_true(fake):
    assert dm.read_allow_sentinels() is True


def test_read_allow_sentinels_false(fake):
    fake.cells[("GOVERNORS", "E12:E12")] = "FALSE"
    assert dm.read_allow_sentinels() is False


def test_read_allow_sentinels_blank_falls_back_to_default(fake):
    fake.cells.pop(("GOVERNORS", "E12:E12"))
    fake.tabs.pop("GOVERNORS")
    assert dm.read_allow_sentinels() is dm.ALLOW_SENTINELS_DEFAULT


def test_read_allow_sentinels_failure_falls_back_to_default(fake):
    fake.raise_tabs.add("GOVERNORS")
    assert dm.read_allow_sentinels() is dm.ALLOW_SENTINELS_DEFAULT


# ------------------------------------------------------------------ signer resolution


def test_resolve_signer_without_a_key_is_unsigned(fake):
    assert dm.resolve_signer("") == {
        "is_authorized": False,
        "is_governor": False,
        "is_sentinel": False,
        "signer_name": "",
    }


def test_resolve_signer_with_an_unknown_key_is_unsigned(fake):
    assert dm.resolve_signer("NOT-A-KEY")["is_authorized"] is False


def test_resolve_signer_governor(fake):
    signer = dm.resolve_signer(GARY_PK)
    assert signer["is_authorized"] is True
    assert signer["is_governor"] is True
    assert signer["is_sentinel"] is False
    assert signer["signer_name"] == "Gary Teh"


def test_resolve_signer_sentinel_is_authorized(fake):
    signer = dm.resolve_signer(SENTINEL_PK)
    assert signer["is_authorized"] is True
    assert signer["is_sentinel"] is True
    assert signer["is_governor"] is False


def test_resolve_signer_sentinel_ignores_the_advisory_switch(fake):
    fake.cells[("GOVERNORS", "E12:E12")] = "FALSE"
    assert dm.resolve_signer(SENTINEL_PK)["is_authorized"] is True


def test_resolve_signer_outsider_is_not_authorized(fake):
    assert dm.resolve_signer(OUTSIDER_PK)["is_authorized"] is False


# ------------------------------------------------------------------ QR code row


def test_qr_code_row_is_create_qr_code_row_column_for_column():
    row = dm.qr_code_row(QR_CODE, CURRENCY_DATA, TODAY)
    assert row == [
        QR_CODE,
        "https://truesight.me/pledge",
        LEDGER_URL,
        "MINTED",
        "",
        "",
        "",
        "",
        CURRENCY,
        TODAY,
        dm.QR_BLOB_BASE + QR_CODE + ".png",
        "",
        "",
        "",
        "",
        "",
        "",
        "",
        "img.png",
        25,
    ]
    assert len(row) == 20


def test_qr_code_row_tolerates_missing_currency_data():
    row = dm.qr_code_row(QR_CODE, None, TODAY)
    assert row[1] == ""
    assert row[8] == ""
    assert row[18] == ""
    assert row[19] == 25


def test_donation_qr_row_applies_the_donation_overrides():
    event = dm.DonationMint(
        qr_code=QR_CODE,
        currency=CURRENCY,
        donor_email="jane@example.com",
        donation_amount="50",
        landing_page="https://truesight.me/u/jane",
    )
    row = dm.donation_qr_row(event, CURRENCY_DATA, "Gary Teh", TODAY)
    assert len(row) == 22
    assert row[1] == "https://truesight.me/u/jane"
    assert row[11] == "jane@example.com"
    assert row[19] == 50.0
    assert row[20] == "Gary Teh"
    assert row[21] == "BEC"


@pytest.mark.parametrize("amount", ["", "0", "not-a-number"])
def test_donation_qr_row_keeps_the_default_price_without_a_positive_amount(amount):
    event = dm.DonationMint(qr_code=QR_CODE, currency=CURRENCY, donation_amount=amount)
    row = dm.donation_qr_row(event, CURRENCY_DATA, "", TODAY)
    assert row[19] == 25
    assert row[11] == ""
    assert row[1] == "https://truesight.me/pledge"
    assert row[20] == ""


# ------------------------------------------------------------------ ledger resolution


def test_resolve_managed_ledger_sheet_id(fake):
    assert dm.resolve_managed_ledger_sheet_id(LEDGER_URL) == MANAGED_ID


def test_resolve_managed_ledger_sheet_id_unknown_url(fake):
    assert dm.resolve_managed_ledger_sheet_id("https://truesight.me/nope") == ""


def test_resolve_managed_ledger_sheet_id_empty_url(fake):
    assert dm.resolve_managed_ledger_sheet_id("") == ""


def test_resolve_managed_ledger_sheet_id_without_a_drive_id(fake):
    fake.tabs["SHIPMENT LEDGER LISTING"] = [shipment_row(LEDGER_URL, "https://truesight.me/bec")]
    assert dm.resolve_managed_ledger_sheet_id(LEDGER_URL) == ""


def test_tab_exists(fake):
    assert dm._tab_exists(MANAGED_ID, dm.TRANSACTIONS_TAB) is True


def test_tab_exists_when_the_api_errors(fake):
    fake.raise_tabs.add("TRANSACTIONS")
    assert dm._tab_exists(MANAGED_ID, dm.TRANSACTIONS_TAB) is False


def test_append_offchain_transaction_books_the_managed_ledger(fake):
    event = dm.DonationMint(
        qr_code=QR_CODE,
        currency=CURRENCY,
        donor_name="Jane Donor",
        donation_amount="50",
        visual_proof_url=PROOF,
    )
    ref = dm.append_offchain_transaction(event, CURRENCY_DATA, "Gary Teh", TODAY)
    assert ref == f"ledger:{MANAGED_ID}#101"
    row = fake.appended_in("TRANSACTIONS")[0]
    assert row[:3] == [TODAY, row[1], "Gary Teh"]
    assert (
        row[1]
        == f"[DONATION MINT] {QR_CODE} \u2014 donor: Jane Donor (donation: $50) \u2014 proof: {PROOF}"
    )
    assert row[3:] == [1, CURRENCY, "Assets"]


def test_append_offchain_transaction_falls_back_to_the_main_offchain_tab(fake):
    fake.tabs["SHIPMENT LEDGER LISTING"] = []
    event = dm.DonationMint(qr_code=QR_CODE, currency=CURRENCY, visual_proof_url=PROOF)
    ref = dm.append_offchain_transaction(event, CURRENCY_DATA, "Gary Teh", TODAY)
    assert ref == "101"
    row = fake.appended_in("OFFCHAIN TRANSACTIONS")[0]
    assert row[1] == f"[DONATION MINT] {QR_CODE} \u2014 proof: {PROOF}"
    assert row[3:] == [1, CURRENCY, "", ""]


def test_append_offchain_transaction_falls_back_when_the_transactions_tab_is_missing(fake):
    fake.raise_tabs.add("TRANSACTIONS")
    event = dm.DonationMint(qr_code=QR_CODE, currency=CURRENCY, visual_proof_url=PROOF)
    ref = dm.append_offchain_transaction(event, CURRENCY_DATA, "Gary Teh", TODAY)
    assert ref == "101"
    assert fake.appended_in("OFFCHAIN TRANSACTIONS")


def test_append_offchain_transaction_without_an_offchain_tab_raises(fake):
    fake.tabs["SHIPMENT LEDGER LISTING"] = []
    fake.raise_tabs.add("OFFCHAIN TRANSACTIONS")
    event = dm.DonationMint(qr_code=QR_CODE, currency=CURRENCY, visual_proof_url=PROOF)
    with pytest.raises(RuntimeError, match="offchain transactions sheet not found"):
        dm.append_offchain_transaction(event, CURRENCY_DATA, "Gary Teh", TODAY)


def test_append_offchain_transaction_without_currency_data(fake):
    fake.tabs["SHIPMENT LEDGER LISTING"] = []
    event = dm.DonationMint(qr_code=QR_CODE, currency=CURRENCY, visual_proof_url=PROOF)
    dm.append_offchain_transaction(event, None, "Gary Teh", TODAY)
    assert fake.appended_in("OFFCHAIN TRANSACTIONS")


def test_append_and_locate_without_a_row_number_raises(fake):
    fake.drop_appended_rows = True
    with pytest.raises(RuntimeError, match="reported no row"):
        dm.append_qr_row(
            dm.DonationMint(qr_code=QR_CODE, currency=CURRENCY), CURRENCY_DATA, "Gary", TODAY
        )


def test_append_qr_row_returns_the_row_number(fake):
    event = dm.DonationMint(qr_code=QR_CODE, currency=CURRENCY, donation_amount="50")
    assert dm.append_qr_row(event, CURRENCY_DATA, "Gary Teh", TODAY) == 101
    row = fake.appended_in("AGROVERSE QR CODES")[0]
    assert row[0] == QR_CODE
    assert row[20] == "Gary Teh"
    assert row[21] == "BEC"


# ------------------------------------------------------------------ validation gates


def test_validate_rejects_a_missing_qr_id(fake):
    verdict = dm.validate(dm.DonationMint(currency=CURRENCY))
    assert verdict.status == dm.REJECTED_MISSING_QR_ID
    assert verdict.ok is False


def test_validate_rejects_a_currency_off_the_pledge_pattern(fake):
    verdict = dm.validate(dm.DonationMint(qr_code=QR_CODE, currency="Cacao Bag"))
    assert verdict.status == dm.REJECTED_INVALID_CURRENCY


def test_validate_rejects_a_pledge_currency_missing_from_the_tab(fake):
    verdict = dm.validate(
        dm.DonationMint(qr_code=QR_CODE, currency="Other Tree Planting Pledge - QR Code")
    )
    assert verdict.status == dm.REJECTED_INVALID_CURRENCY


def test_validate_rejects_a_missing_visual_proof(fake):
    verdict = dm.validate(dm.DonationMint(qr_code=QR_CODE, currency=CURRENCY))
    assert verdict.status == dm.REJECTED_NO_VISUAL_PROOF


def test_validate_rejects_a_proof_off_github(fake):
    verdict = dm.validate(
        dm.DonationMint(
            qr_code=QR_CODE, currency=CURRENCY, visual_proof_url="https://example.com/proof.jpg"
        )
    )
    assert verdict.status == dm.REJECTED_INVALID_PROOF_URL


def test_validate_rejects_an_unresolved_signer(fake):
    verdict = dm.validate(
        dm.DonationMint(
            qr_code=QR_CODE, currency=CURRENCY, visual_proof_url=PROOF, submitted_by="NOPE"
        )
    )
    assert verdict.status == dm.REJECTED_NOT_AUTHORIZED
    assert "<unresolved>" in verdict.error_message


def test_validate_rejects_a_resolved_but_unauthorized_signer(fake):
    verdict = dm.validate(
        dm.DonationMint(
            qr_code=QR_CODE, currency=CURRENCY, visual_proof_url=PROOF, submitted_by=OUTSIDER_PK
        )
    )
    assert verdict.status == dm.REJECTED_NOT_AUTHORIZED
    assert "Outsider Olga" in verdict.error_message


def test_validate_rejects_a_qr_code_collision(fake):
    verdict = dm.validate(
        dm.DonationMint(
            qr_code="PLEDGE_20260101_existing",
            currency=CURRENCY,
            visual_proof_url=PROOF,
            submitted_by=GARY_PK,
        )
    )
    assert verdict.status == dm.REJECTED_QR_CODE_COLLISION
    assert verdict.governor_name == "Gary Teh"


def test_validate_approves_a_governor_mint(fake):
    verdict = dm.validate(
        dm.DonationMint(
            qr_code=QR_CODE, currency=CURRENCY, visual_proof_url=PROOF, submitted_by=GARY_PK
        )
    )
    assert verdict.ok is True
    assert verdict.status == dm.STATUS_MINTED
    assert verdict.authority == "governor"
    assert verdict.governor_name == "Gary Teh"


def test_validate_approves_a_sentinel_mint(fake):
    verdict = dm.validate(
        dm.DonationMint(
            qr_code=QR_CODE, currency=CURRENCY, visual_proof_url=PROOF, submitted_by=SENTINEL_PK
        )
    )
    assert verdict.ok is True
    assert verdict.authority == "sentinel"


def test_qr_code_exists(fake):
    assert dm.qr_code_exists("PLEDGE_20260101_existing") is True
    assert dm.qr_code_exists(QR_CODE) is False
    assert dm.qr_code_exists("") is False


# ------------------------------------------------------------------ pledge row + claim


def test_pledge_row_is_the_fifteen_column_append():
    event = dm.DonationMint(
        qr_code=QR_CODE,
        currency=CURRENCY,
        donor_name="Jane Donor",
        donor_email="jane@example.com",
        donation_amount="50",
        visual_proof_url=PROOF,
        submitted_by=GARY_PK,
    )
    row = dm.pledge_row(
        update_id="9001",
        message_id="77",
        status=dm.STATUS_MINTED,
        event=event,
        governor_name="Gary Teh",
        qr_row=101,
        offchain_ref="ledger:x#9",
        created_at="2026-12-23T00:00:00.000Z",
    )
    assert row == [
        "2026-12-23T00:00:00.000Z",
        "9001",
        "77",
        "minted",
        QR_CODE,
        CURRENCY,
        "Jane Donor",
        "jane@example.com",
        "50",
        GARY_PK,
        "Gary Teh",
        PROOF,
        "101",
        "ledger:x#9",
        "",
    ]
    assert len(row) == dm.PLEDGE_WIDTH


def test_pledge_row_minimal_has_blank_optional_columns():
    row = dm.pledge_row(update_id="9001", message_id="77", status=dm.CLAIMED)
    assert row[1:4] == ["9001", "77", dm.CLAIMED]
    assert row[4:12] == [""] * 8
    assert row[12:15] == ["", "", ""]
    assert row[0].endswith("Z")


def test_claim_appends_a_claimed_row(fake):
    dm.claim(dm.IntakeMeta(text="", update_id="9001", message_id="77"))
    row = fake.appended_in("DONATION PLEDGE")[0]
    assert row[1] == "9001"
    assert row[2] == "77"
    assert row[3] == dm.CLAIMED


def test_claim_without_an_update_id_does_nothing(fake):
    dm.claim(dm.IntakeMeta(text="", update_id="", message_id="77"))
    dm.claim(None)
    assert fake.appended == []


def test_claim_is_idempotent(fake):
    fake.tabs["DONATION PLEDGE"] = [["", "9001", "77", dm.CLAIMED]]
    dm.claim(dm.IntakeMeta(text="", update_id="9001", message_id="77"))
    assert fake.appended == []


def test_release_blanks_the_claim_update_id(fake):
    fake.tabs["DONATION PLEDGE"] = [["", "9001", "77", dm.CLAIMED]]
    dm.release(dm.IntakeMeta(text="", update_id="9001", message_id="77"))
    assert fake.batch_updates == [
        (dm.OPS_SHEET_ID, [{"range": "'Donation Pledge'!B2", "values": [[""]]}])
    ]


def test_release_without_a_claim_does_nothing(fake):
    dm.release(dm.IntakeMeta(text="", update_id="9001", message_id="77"))
    dm.release(None)
    assert fake.batch_updates == []


def test_release_never_hands_back_a_terminal_row(fake):
    fake.tabs["DONATION PLEDGE"] = [["", "9001", "77", dm.STATUS_MINTED]]
    dm.release(dm.IntakeMeta(text="", update_id="9001", message_id="77"))
    assert fake.batch_updates == []


def test_open_claims_lists_only_open_claims(fake):
    fake.tabs["DONATION PLEDGE"] = [
        ["", "9001", "77", dm.CLAIMED],
        ["", "9002", "78", dm.STATUS_MINTED],
        ["", "", "79", dm.CLAIMED],
    ]
    assert dm.open_claims() == ["9001"]


def test_terminal_row_ignores_claims_and_blank_status(fake):
    fake.tabs["DONATION PLEDGE"] = [
        ["", "9001", "77", dm.CLAIMED],
        ["", "9002", "78", ""],
    ]
    assert dm._terminal_row("9001") is None
    assert dm._terminal_row("9002") is None
    assert dm._claimed_row("9001") == 2


# ------------------------------------------------------------------ dedupe probes


def test_dedupe_key_is_the_qr_id():
    assert dm.dedupe_key(donation_text()) == QR_CODE


def test_seen_is_true_only_for_a_minted_row(fake):
    fake.tabs["DONATION PLEDGE"] = [
        ["", "9001", "77", dm.CLAIMED, QR_CODE],
        ["", "9002", "78", dm.STATUS_MINTED, QR_CODE],
    ]
    assert dm.seen(donation_text()) is True


def test_seen_is_false_without_a_minted_row_or_a_qr_id(fake):
    fake.tabs["DONATION PLEDGE"] = [["", "9001", "77", dm.CLAIMED, QR_CODE]]
    assert dm.seen(donation_text()) is False
    assert dm.seen("no qr id here") is False


# ------------------------------------------------------------------ handler


def test_handle_dry_run_reports_the_verdict_and_writes_nothing(fake):
    result = dm.handle(ctx(donation_text(), dry_run=True, intake=False))
    assert result["status"] == dm.STATUS_MINTED
    assert result["authority"] == "governor"
    assert fake.appended == []
    assert fake.batch_updates == []


def test_handle_refuses_without_an_intake_update_id(fake):
    with pytest.raises(RuntimeError, match="no intake update id"):
        dm.handle(ctx(donation_text(), intake=False))


def test_handle_refuses_an_empty_intake_update_id(fake):
    with pytest.raises(RuntimeError, match="no intake update id"):
        dm.handle(ctx(donation_text(), update_id=""))


def test_handle_skips_an_update_id_that_already_has_a_terminal_row(fake):
    fake.tabs["DONATION PLEDGE"] = [["", "9001", "77", dm.STATUS_MINTED]]
    with pytest.raises(dm.NotApplicable):
        dm.handle(ctx(donation_text()))


def test_handle_records_a_rejected_event(fake):
    text = donation_text(proof="https://example.com/proof.jpg")
    result = dm.handle(ctx(text))
    assert result["status"] == dm.REJECTED_INVALID_PROOF_URL
    row = fake.appended_in("DONATION PLEDGE")[0]
    assert row[3] == dm.REJECTED_INVALID_PROOF_URL
    assert "github.com/TrueSightDAO" in row[14]
    assert fake.appended_in("AGROVERSE QR CODES") == []


def test_handle_mints_qr_row_ledger_row_and_pledge_row(fake):
    result = dm.handle(ctx(donation_text()))
    assert result["status"] == dm.STATUS_MINTED
    assert result["qr_row"] == 101  # the QR append is the first write
    assert result["offchain_tx"] == f"ledger:{MANAGED_ID}#102"
    pledge = fake.appended_in("DONATION PLEDGE")[0]
    assert pledge[3] == dm.STATUS_MINTED
    assert pledge[12] == "101"
    assert pledge[13] == f"ledger:{MANAGED_ID}#102"
    assert pledge[10] == "Gary Teh"
    assert pledge[14] == ""


def test_handle_fills_the_claimed_row_instead_of_appending(fake):
    fake.tabs["DONATION PLEDGE"] = [["", "9001", "77", dm.CLAIMED]]
    result = dm.handle(ctx(donation_text()))
    assert result["status"] == dm.STATUS_MINTED
    assert fake.appended_in("DONATION PLEDGE") == []
    assert len(fake.updates) == 0  # no per-cell writes at all
    assert len(fake.batch_updates) == 1  # ONE request for the whole row
    _sid, data = fake.batch_updates[0]
    assert _sid == dm.OPS_SHEET_ID
    assert data[0]["range"] == "'Donation Pledge'!A2:O2"
    row = data[0]["values"][0]
    assert len(row) == dm.PLEDGE_WIDTH
    assert row[3] == dm.STATUS_MINTED
    assert row[12] == "101"


def test_handle_records_an_error_when_the_currency_row_vanishes(fake, monkeypatch):
    calls = {"count": 0}
    real = dm.find_currency

    def flaky(name):
        calls["count"] += 1
        return real(name) if calls["count"] == 1 else None

    monkeypatch.setattr(dm, "find_currency", flaky)
    result = dm.handle(ctx(donation_text()))
    assert result["status"] == dm.STATUS_ERROR
    assert "Currency not configured in Currencies tab" in result["error_message"]
    assert fake.appended_in("DONATION PLEDGE")[0][3] == dm.STATUS_ERROR


def test_handle_records_an_error_when_the_qr_append_fails(fake, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("sheets exploded")

    monkeypatch.setattr(dm, "append_qr_row", boom)
    result = dm.handle(ctx(donation_text()))
    assert result["status"] == dm.STATUS_ERROR
    assert result["error_message"] == "sheets exploded"
    pledge = fake.appended_in("DONATION PLEDGE")[0]
    assert pledge[3] == dm.STATUS_ERROR
    assert pledge[14] == "sheets exploded"


def test_handle_records_a_ledger_failure_but_still_mints(fake, monkeypatch):
    def boom(*_args, **_kwargs):
        raise ValueError("ledger down")

    monkeypatch.setattr(dm, "append_offchain_transaction", boom)
    result = dm.handle(ctx(donation_text()))
    assert result["status"] == dm.STATUS_MINTED
    assert result["offchain_tx"] == "ERROR: ledger down"
    pledge = fake.appended_in("DONATION PLEDGE")[0]
    assert pledge[13] == "ERROR: ledger down"


def test_handle_reports_sentinel_authority(fake):
    result = dm.handle(ctx(donation_text(signature=SENTINEL_PK), submitter=SENTINEL))
    assert result["authority"] == "sentinel"
    assert fake.appended_in("DONATION PLEDGE")[0][10] == "Sentinel Sam"


# ------------------------------------------------------------------ registration


def test_flow_is_registered_for_the_donation_mint_tag():
    spec = REGISTRY[dm.FLOW]
    assert spec.event_tags == (dm.TAG,)
    assert spec.spreadsheet_id == dm.OPS_SHEET_ID
    assert spec.handler is dm.handle
    assert spec.seen is dm.seen
    assert spec.dedupe_key is dm.dedupe_key
    assert spec.claim is dm.claim
    assert spec.release is dm.release
    assert spec.open_claims is dm.open_claims
    assert spec.replaces_actions == ("processDonationMintsFromTelegramChatLogs",)
    assert spec in flows_for_tags(donation_text())


# ------------------------------------------------------------------ KAN-311: verified signer


def test_signer_from_submitter_governor(fake):
    signer = dm.signer_from_submitter(GOVERNOR)
    assert signer == {
        "is_authorized": True,
        "is_governor": True,
        "is_sentinel": False,
        "signer_name": "Gary Teh",
    }


def test_signer_from_submitter_sentinel(fake):
    signer = dm.signer_from_submitter(SENTINEL)
    assert signer == {
        "is_authorized": True,
        "is_governor": False,
        "is_sentinel": True,
        "signer_name": "Sentinel Sam",
    }


def test_signer_from_submitter_unauthorized_member(fake):
    assert dm.signer_from_submitter(MALLORY) == {
        "is_authorized": False,
        "is_governor": False,
        "is_sentinel": False,
        "signer_name": "Outsider Olga",
    }


def test_signer_from_submitter_without_a_submitter_is_unsigned(fake):
    assert dm.signer_from_submitter(None)["is_authorized"] is False


def test_signer_from_submitter_without_a_name_is_unsigned(fake):
    assert dm.signer_from_submitter(dm.Submitter(name="  ", email=""))["is_authorized"] is False


def test_handle_authorizes_on_the_verified_submitter_not_the_text(fake):
    """A governor's public key floated on a BODY line must not nominate the signer."""
    spoof = donation_text(signature=GARY_PK).replace(
        "- Currency: ",
        "- My Digital Signature: " + GARY_PK + "\n- Currency: ",
    )
    # The body line really is the first header in the text -- that is the hole.
    assert dm.build_event(dm.parse_fields(spoof), spoof).submitted_by == GARY_PK
    result = dm.handle(ctx(spoof, submitter=MALLORY))
    assert result["status"] == dm.REJECTED_NOT_AUTHORIZED


def test_handle_rejects_without_a_verified_submitter(fake):
    result = dm.handle(ctx(donation_text(), submitter=None))
    assert result["status"] == dm.REJECTED_NOT_AUTHORIZED
    assert fake.appended_in("DONATION PLEDGE")[-1][3] == dm.REJECTED_NOT_AUTHORIZED


def test_handle_dry_run_falls_back_to_the_text_signature(fake):
    result = dm.handle(ctx(donation_text(), dry_run=True, intake=False, submitter=None))
    assert result["status"] == dm.STATUS_MINTED
    assert result["authority"] == "governor"


# ------------------------------------------------------------------ formula injection


def test_text_guards_the_formula_prefixes():
    assert dm._text("=HYPERLINK(1)") == "'=HYPERLINK(1)"
    assert dm._text("+1") == "'+1"
    assert dm._text("-1") == "'-1"
    assert dm._text("@SUM(A1)") == "'@SUM(A1)"
    assert dm._text("Jane Donor") == "Jane Donor"
    assert dm._text(25) == 25  # numbers are never touched


def test_formula_like_donor_text_is_written_as_text(fake):
    """USER_ENTERED would evaluate '=HYPERLINK(1)' -- the cells must be written as text."""
    result = dm.handle(
        ctx(
            donation_text(
                donor_name="=HYPERLINK(1)",
                donor_email="+evil@example.com",
                landing_page="-2+3",
            )
        )
    )
    assert result["status"] == dm.STATUS_MINTED

    qr_row = fake.appended_in("AGROVERSE QR CODES")[-1]
    assert qr_row[1] == "'-2+3"  # B landing page
    assert qr_row[11] == "'+evil@example.com"  # L donor email
    assert qr_row[19] == 50.0  # T price stays a NUMBER

    # the minted Donation Pledge row
    pledge = fake.appended_in("DONATION PLEDGE")[0]
    assert len(pledge) == dm.PLEDGE_WIDTH
    assert pledge[6] == "'=HYPERLINK(1)"  # G donor name
    assert pledge[7] == "'+evil@example.com"  # H donor email
    assert pledge[8] == "50"  # I donation_amount, no formula prefix

    ledger = fake.appended_in("TRANSACTIONS")[-1]
    assert ledger[1].startswith("[DONATION MINT]")
    assert ledger[3] == 1  # the +1 Pledge unit stays a NUMBER


def test_qr_png_url_points_at_lineage_assets_not_archived_repo():
    # The label renderer uploads to whatever repo column K names; qr_codes is archived.
    assert dm.QR_BLOB_BASE == "https://github.com/TrueSightDAO/lineage-assets/blob/main/pngs/"
    assert "qr_codes" not in dm.QR_BLOB_BASE
