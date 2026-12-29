"""[KAN-283] [INVENTORY MOVEMENT] native port -- slice 1 parity with the Apps Script.

Every expectation is taken from
``tokenomics/google_app_scripts/1wONDeDw.../process_movement_telegram_logs.js``
(``processTelegramChatLogsToInventoryMovement``). The sheet layer is a fake holding
the two tabs the flow reads, so the tests assert the exact cells written.
"""

from __future__ import annotations

import logging

import pytest

from truesight_dao_client.server.native import base, inventory_movement as im
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext

MESSAGE = """[INVENTORY MOVEMENT]
- Manager Name: Kirsten
- Recipient Name: Gary Teh
- Inventory Item: Ceremonial Cacao
- QR Code: 2024OSCAR_20260121_12
- Quantity: 3
- Destination Inventory File Location: AGL16"""

UPDATE_ID = "1796165086123456"
MESSAGE_ID = "Edgar_m_002"

INVENTORY_HEADERS = [
    "Telegram Update ID",
    "Telegram Chatroom ID",
    "Telegram Chatroom Name",
    "Telegram Message ID",
    "Contributor Name",
    "Contribution Made",
    "Status Date",
    "Sender Name",
    "Recipient Name",
    "Currency",
    "Amount",
    "Ledger",
    "Ledger URL",
    "Status",
]


def chat_row(
    update_id=UPDATE_ID,
    message_id=MESSAGE_ID,
    contribution=MESSAGE,
    status_date=None,
    is_governor="YES",
    is_sentinel="",
):
    row = [""] * 20
    row[0], row[1], row[2], row[3] = update_id, "-1003919341801", "TrueSight DAO", message_id
    row[4], row[6], row[11] = "Gary Teh", contribution, status_date
    # Governor flag on by default: every live [INVENTORY MOVEMENT] row Edgar
    # writes carries it, and it is what lets the flow past the auth gate.
    row[18], row[19] = is_governor, is_sentinel
    return row


AGL13_URL = "https://docs.google.com/spreadsheets/d/AGL13_ID/edit"
AGL4_URL = "https://docs.google.com/spreadsheets/d/AGL4_ID/edit"


def shipment_row(name, url):
    row = [""] * 28
    row[0], row[11], row[27] = name, url, url
    return row


MAIN_URL = "https://docs.google.com/spreadsheets/d/MAIN_ID/edit"


def catalog():
    """ledger_catalog()'s output shape: [ledger_name, resolved_url] pairs."""
    return [["AGL13", AGL13_URL], ["AGL4", AGL4_URL], ["MAIN", MAIN_URL]]


def shipment_rows():
    return [
        shipment_row("AGL13", AGL13_URL),
        shipment_row("AGL4", AGL4_URL),
        shipment_row("MAIN", "https://docs.google.com/spreadsheets/d/MAIN_ID/edit"),
    ]


def qr_row(code="2024OSCAR_20260121_12", currency="", shortcut=""):
    """One ``Agroverse QR codes`` row: A=code, C=ledger shortcut, I=currency.

    The default carries an EMPTY currency and an empty shortcut so the tab is
    transparent to every pre-B3 test: ``lookup_qr`` finds the row, then
    ``qr.currency or None`` falls back to the typed Inventory Item.
    """
    row = [""] * 9
    row[im.QR_CODE_COL] = code
    row[im.QR_LEDGER_COL] = shortcut
    row[im.QR_CURRENCY_COL] = currency
    return row


class FakeSheets:
    """In-memory stand-in for sheets.base with the calls the flow uses."""

    def __init__(self, inventory=None, chat=None, shipment=None, qr=None, contributors=None):
        self.validations: dict = {}
        self.named_ranges: dict = {}
        self.inventory = [list(INVENTORY_HEADERS)] + list(inventory or [])
        self.chat = list(chat if chat is not None else [chat_row()])
        self.shipment = [list(row) for row in shipment] if shipment is not None else shipment_rows()
        self.qr = [list(row) for row in (qr if qr is not None else [qr_row()])]
        # rows 1-4 are the script's header block (data starts at row 5), so the
        # first empty cell the recipient write can land on is row 5.
        self.contributors = [
            list(row)
            for row in (contributors if contributors is not None else [["Name"], [""], [""], [""]])
        ]
        self.appends: list = []
        self.updates: list = []
        # appended leg rows, keyed by (spreadsheet, tab) so a leg never lands in
        # the Inventory Movement tab it describes
        self.ledgers: dict = {}

    quoted_prefix = staticmethod(lambda tab: f"'{tab}'")

    def get_values(self, sid, rng):
        if sid == im.MAIN_LEDGER_ID and "Shipment Ledger Listing" in rng:
            return self.shipment
        if sid == im.MAIN_LEDGER_ID and im.QR_TAB in rng:
            return [list(row) for row in self.qr]
        if sid == im.MAIN_LEDGER_ID and im.CONTRIBUTORS_TAB in rng:
            return [list(row) for row in self.contributors]
        assert sid == im.OPS_SHEET_ID, sid
        if "Inventory Movement" in rng:
            # settle_ledgers reads A1:O while handle() writes A2:N -- both want
            # full rows. Falling through to the column-A branch made every row
            # read as a blank status, so settle() found nothing to book.
            if rng.endswith("!A1:N") or rng.endswith("!A1:O"):
                return [list(row) for row in self.inventory]
            if ":N" in rng:
                n = int(rng.split("!A")[1].split(":")[0])
                return [list(self.inventory[n - 1])] if 0 < n <= len(self.inventory) else [[]]
            return [[row[0] if row else ""] for row in self.inventory]
        if "Telegram Chat Logs" in rng and "!O" in rng:
            n = int(rng.split("!O")[1])
            row = self.chat[n - 1] if 0 < n <= len(self.chat) else []
            return [[row[14] if len(row) > 14 else ""]]
        if "Telegram Chat Logs" in rng:
            return self.chat
        raise AssertionError(rng)

    def append_row_raw(self, sid, rng, row, key_path=None):
        """Append and return a real ``updatedRange`` -- col O is built from it.

        A leg goes to whichever ledger tab it names, not to the Inventory
        Movement tab; returning ``{}`` made every landed row number 0.
        """
        self.appends.append((sid, rng, row))
        tab = rng.split("!")[0].strip("'")
        if tab == im.INVENTORY_TAB:
            self.inventory.append(list(row))
            n = len(self.inventory)
        else:
            rows = self.ledgers.setdefault((sid, tab), [])
            rows.append(list(row))
            n = len(rows)
        return {"updatedRange": f"'{tab}'!A{n}:{chr(65 + len(row) - 1)}{n}"}

    @staticmethod
    def _set_cell(rows, number, col_index, value):
        while len(rows) < number:
            rows.append([""])
        row = rows[number - 1]
        while len(row) <= col_index:
            row.append("")
        row[col_index] = value

    def batch_update(self, sid, data):
        self.updates.append((sid, data))
        for item in data:
            tab, a1 = item["range"].split("!")
            tab = tab.strip("'")
            head = a1.split(":")[0]
            col = ord(head[0]) - 65
            number = int(head[1:])
            if tab == im.INVENTORY_TAB:
                while len(self.inventory) < number:
                    self.inventory.append([""] * im.MOVEMENT_ROW_WIDTH)
                if ":" in a1:
                    # A2:N2 -- handle() writes the whole movement row
                    self.inventory[number - 1] = list(item["values"][0])
                else:
                    # N2 -- a single status/number stamp. Replacing the row here
                    # would wipe the movement the stamp is describing.
                    self._set_cell(self.inventory, number, col, item["values"][0][0])
            elif tab == im.QR_TAB:
                self._set_cell(self.qr, number, col, item["values"][0][0])
            elif tab == im.CONTRIBUTORS_TAB:
                self._set_cell(self.contributors, number, col, item["values"][0][0])
            else:
                raise AssertionError(f"unexpected write to {tab}")
        return {}

    def cells(self):
        return {
            d["range"].split("!")[1]: d["values"][0][0] for _, data in self.updates for d in data
        }

    def data_validations(self, sid, sheet_name, key_path=None):
        return dict(self.validations.get(sheet_name, {}))

    def named_range_values(self, sid, name, key_path=None):
        return list(self.named_ranges.get(name, []))


@pytest.fixture
def fake(monkeypatch):
    f = FakeSheets()
    monkeypatch.setattr(im, "sheets", f)
    return f


def ctx(text=MESSAGE, mode="on", dry_run=False, intake=("x",)):
    meta = (
        None
        if intake is None
        else IntakeMeta(text=text, update_id=UPDATE_ID, message_id=MESSAGE_ID)
    )
    return NativeContext(text=text, flow=im.FLOW, mode=mode, dry_run=dry_run, intake=meta)


def test_flow_is_registered_off_by_default_and_replaces_its_gas_action():
    spec = base.REGISTRY[im.FLOW]
    assert spec.event_tags == ("[INVENTORY MOVEMENT]",)
    assert spec.spreadsheet_id == im.OPS_SHEET_ID
    assert spec.replaces_actions == ("processTelegramChatLogs",)
    assert spec.claim is im.claim and spec.release is im.release
    assert spec.handler is im.handle


def test_parse_every_field():
    report = im.parse(MESSAGE)
    assert (report.manager_name, report.recipient_name) == ("Kirsten", "Gary Teh")
    assert report.item == "Ceremonial Cacao"
    assert report.qr_code == "2024OSCAR_20260121_12"
    assert report.quantity == 3.0
    assert report.currency == "Ceremonial Cacao"
    assert report.error == ""


def test_parse_accepts_a_leading_number_and_a_bare_quantity_line():
    report = im.parse(MESSAGE.replace("Quantity: 3", "Quantity: 2.5 kg"))
    assert report.quantity == 2.5
    assert im._parse_float("nope") != im._parse_float("nope")  # NaN, like parseFloat


@pytest.mark.parametrize("bad", [None, "", 17])
def test_parse_rejects_missing_text(bad):
    assert im.parse(bad).error == "Invalid or empty report text"


def test_parse_requires_the_inventory_movement_header():
    report = im.parse(MESSAGE.replace("[INVENTORY MOVEMENT]", "[SALES EVENT]"))
    assert report.error == "Invalid report format: Missing [INVENTORY MOVEMENT] header"


@pytest.mark.parametrize("field_label", ["- Manager Name:", "- Recipient Name:", "- Quantity:"])
def test_parse_requires_the_three_required_fields(field_label):
    text = "\n".join(line for line in MESSAGE.split("\n") if not line.startswith(field_label))
    assert im.parse(text).error == "Invalid report format: Missing required fields"


def test_parse_lets_the_qr_currency_override_the_typed_item():
    report = im.parse(MESSAGE, qr_currency="SunMint Tree Planting Pledge - QR Code")
    assert report.currency == "SunMint Tree Planting Pledge - QR Code"


def test_parse_errors_when_neither_item_nor_qr_currency_is_known():
    text = "\n".join(
        line for line in MESSAGE.split("\n") if not line.startswith("- Inventory Item:")
    )
    assert im.parse(text).error == "Invalid report format: Missing inventory item or QR code"


@pytest.mark.parametrize("raw", ["0", "-1", "abc"])
def test_parse_quantity_must_be_a_positive_number(raw):
    report = im.parse(MESSAGE.replace("Quantity: 3", f"Quantity: {raw}"))
    assert report.error == "Invalid quantity: Must be a positive number"


def test_an_optional_qr_line_is_kept_as_none_when_absent():
    text = "\n".join(line for line in MESSAGE.split("\n") if not line.startswith("- QR Code:"))
    assert im.parse(text).qr_code is None


def test_update_id_is_written_as_a_number_because_includes_is_strict():
    assert im._update_id_cell("1796165086123456") == 1796165086123456
    assert im._update_id_cell("Edgar_1") == "Edgar_1"


def test_claim_appends_a_placeholder_row_holding_the_update_id(fake):
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    ((sid, rng, row),) = fake.appends
    assert sid == im.OPS_SHEET_ID and rng == "'Inventory Movement'!A:N"
    assert row[0] == int(UPDATE_ID)
    assert row[1:] == [""] * (im.MOVEMENT_ROW_WIDTH - 1)


def test_a_non_numeric_update_id_is_claimed_verbatim(fake):
    im.claim(IntakeMeta(text=MESSAGE, update_id="Edgar_1", message_id=MESSAGE_ID))
    assert fake.appends[0][2][0] == "Edgar_1"


def test_release_blanks_the_claim_row_so_the_cron_reprocesses(fake):
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    im.release(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    assert fake.updates[0][1][0]["range"] == "'Inventory Movement'!A2:N2"
    assert fake.updates[0][1][0]["values"] == [[""] * im.MOVEMENT_ROW_WIDTH]
    assert fake.inventory[1][0] == ""


def test_release_without_a_claim_row_only_warns(fake, caplog):
    with caplog.at_level(logging.WARNING):
        im.release(IntakeMeta(text=MESSAGE, update_id="999", message_id=MESSAGE_ID))
    assert fake.updates == []
    assert "no claim row to release" in caplog.text


def test_on_mode_completes_the_claim_row_with_the_exact_new_row(fake):
    """handle() writes A-N, then self-settles THAT row (settle_ledgers(only_row=)).

    The write is the exact new row; the settle only advances N to PROCESSED and
    stamps O with the leg range it booked. Nothing in A-M is touched.
    """
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx())
    assert plan.outcome == "recorded" and plan.chat_row == 1 and plan.movement_row == 2
    assert fake.inventory[1][:13] == [
        UPDATE_ID,
        "-1003919341801",
        "TrueSight DAO",
        MESSAGE_ID,
        "Gary Teh",
        MESSAGE,
        "",
        "Kirsten",
        "Gary Teh",
        "Ceremonial Cacao",
        3.0,
        im.OFFCHAIN_NAME,
        im.OFFCHAIN_URL,
    ]
    assert fake.inventory[1][13] == im.STATUS_PROCESSED
    assert fake.inventory[1][14] == "1,2"


def test_dry_run_computes_the_row_but_writes_nothing(fake):
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    fake.updates.clear()
    plan = im.handle(ctx(dry_run=True))
    assert plan.cells["I2"] == "Gary Teh" and plan.outcome == "recorded"
    assert fake.updates == []


def test_handle_without_an_intake_row_does_nothing(fake):
    with pytest.raises(im.InventoryMovementSkip) as exc:
        im.handle(ctx(intake=None))
    assert str(exc.value) == "no intake row to complete"
    assert fake.updates == []


def test_handle_reports_a_missing_telegram_chat_logs_row(fake, monkeypatch):
    monkeypatch.setattr(im, "_chat_row_for", lambda message_id: (0, None))
    with pytest.raises(im.InventoryMovementSkip) as exc:
        im.handle(ctx())
    assert str(exc.value) == "Telegram Chat Logs row not found"


def test_handle_skips_a_row_that_is_not_an_inventory_movement(fake):
    fake.chat = [chat_row(contribution="[SALES EVENT]\n- QR Code: X")]
    with pytest.raises(im.InventoryMovementSkip) as exc:
        im.handle(ctx())
    assert str(exc.value) == "not an [INVENTORY MOVEMENT] row"


def test_handle_skips_a_row_whose_contribution_cell_is_not_text(fake):
    row = chat_row()
    row[6] = 1234
    fake.chat = [row]
    with pytest.raises(im.InventoryMovementSkip) as exc:
        im.handle(ctx())
    assert str(exc.value) == "not an [INVENTORY MOVEMENT] row"


def test_handle_records_a_parse_error_as_the_outcome(fake):
    fake.chat = [chat_row(contribution="[INVENTORY MOVEMENT]\n- Manager Name: Kirsten")]
    with pytest.raises(im.InventoryMovementSkip) as exc:
        im.handle(ctx())
    assert str(exc.value) == "Invalid report format: Missing required fields"
    assert fake.updates == []


def test_handle_fails_loudly_when_the_claim_row_vanished(fake):
    with pytest.raises(im.InventoryMovementSkip) as exc:
        im.handle(ctx())
    assert str(exc.value) == "claim row vanished"


def test_short_and_sparse_chat_rows_are_tolerated(fake):
    fake.chat = [["only", "three", "cells"], chat_row(status_date=None)]
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx())
    assert plan.chat_row == 2
    assert fake.inventory[1][6] == ""


def test_handle_finds_the_newest_matching_chat_row(fake):
    fake.chat = [chat_row(message_id=MESSAGE_ID), chat_row(message_id=MESSAGE_ID)]
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    assert im.handle(ctx()).chat_row == 2


def test_dedupe_key_is_the_qr_code():
    assert im.dedupe_key(MESSAGE) == "2024OSCAR_20260121_12"
    assert im.dedupe_key("[INVENTORY MOVEMENT]\n- Manager Name: X") == ""


def test_chat_row_lookup_returns_none_when_no_row_carries_the_message_id(fake):
    fake.chat = [chat_row(message_id="other"), chat_row(message_id="another")]
    assert im._chat_row_for("Edgar_missing") == (0, None)


# --------------------------------------------------------------------------- #
# phase 2 -- port of processInventoryMovementToLedgers                        #
# --------------------------------------------------------------------------- #

MOVEMENT_HEADERS = [
    "Telegram Update ID",
    "Telegram Chatroom ID",
    "Telegram Chatroom Name",
    "Telegram Message ID",
    "Contributor Name",
    "Contribution Made",
    "Status Date",
    "SENDER NAME",
    "RECIPIENT NAME",
    "CURRENCY",
    "AMOUNT",
    "LEDGER_NAME",
    "LEDGER_URL",
    "STATUS",
    "RECORD ROWS",
]

MAIN_URL = f"https://docs.google.com/spreadsheets/d/{im.MAIN_LEDGER_ID}/edit"
AGL6_URL = "https://docs.google.com/spreadsheets/d/agl6sheetid/edit?gid=1930053694"
AGL6_ID = "agl6sheetid"
CONTRIBUTION = "[INVENTORY MOVEMENT] manager name: Val Lapidus"


def movement_row(
    update_id="469027232",
    sender="Val Lapidus",
    recipient="Kirsten Ritschel",
    currency="Cacao Nibs Kraft Pouch",
    amount="30",
    ledger_name="offchain",
    ledger_url=MAIN_URL,
    status="NEW",
    contribution=CONTRIBUTION,
    status_date="20250709",
):
    return [
        update_id,
        "-1002190388985",
        "TrueSight DAO",
        "6354",
        "kikiscocoa",
        contribution,
        status_date,
        sender,
        recipient,
        currency,
        amount,
        ledger_name,
        ledger_url,
        status,
        "",
    ]


class FakeBook:
    """Multi-spreadsheet fake keyed by (spreadsheet id, tab) -- what phase 2 needs."""

    def __init__(self, sheets):
        self.validations: dict = {}
        self.named_ranges: dict = {}
        self.books = {k: [list(r) for r in v] for k, v in sheets.items()}
        self.updates: list = []
        self.appends: list = []

    quoted_prefix = staticmethod(lambda tab: f"'{tab}'")

    @staticmethod
    def _split(rng):
        tab, a1 = rng.split("!")
        return tab.strip("'"), a1

    def get_values(self, sid, rng):
        tab, a1 = self._split(rng)
        if (sid, tab) not in self.books:
            raise AssertionError(f"unexpected read {sid}/{tab}")
        rows = self.books[(sid, tab)]
        if a1.endswith(":A"):
            return [[r[0] if r else ""] for r in rows]
        if a1.startswith("O") and a1[1:].isdigit():
            n = int(a1[1:])
            row = rows[n - 1] if 0 < n <= len(rows) else []
            return [[row[14] if len(row) > 14 else ""]]
        return rows

    def append_row_raw(self, sid, rng, row, key_path=None):
        """Append and return the real ``updatedRange`` -- col O depends on it.

        Not a stamp, so it is deliberately absent from ``updates``.
        """
        tab, _ = self._split(rng)
        rows = self.books.setdefault((sid, tab), [])
        rows.append(list(row))
        self.appends.append((sid, tab, list(row)))
        return {"updatedRange": f"'{tab}'!A{len(rows)}:{chr(65 + len(row) - 1)}{len(rows)}"}

    def batch_update(self, sid, data):
        self.updates.append((sid, data))
        for item in data:
            tab, a1 = self._split(item["range"])
            head = a1.split(":")[0]
            col = ord(head[0]) - 65
            row = int(head[1:])
            rows = self.books.setdefault((sid, tab), [])
            for i, values in enumerate(item["values"]):
                while len(rows) < row + i:
                    rows.append([])
                target = rows[row - 1 + i]
                while len(target) < col + len(values):
                    target.append("")
                for j, value in enumerate(values):
                    target[col + j] = value
        return {}

    def tab(self, sid, name):
        return self.books[(sid, name)]

    def stamps(self):
        """Only the N/O stamps written back onto the Inventory Movement tab."""
        return {
            d["range"].split("!")[1]: d["values"][0][0]
            for sid, data in self.updates
            if sid == im.OPS_SHEET_ID
            for d in data
        }

    def data_validations(self, sid, sheet_name, key_path=None):
        return dict(self.validations.get(sheet_name, {}))

    def named_range_values(self, sid, name, key_path=None):
        return list(self.named_ranges.get(name, []))


@pytest.fixture
def p2(monkeypatch):
    def build(inventory_rows=None, offchain=None, transactions=None, shipment=None):
        book = FakeBook(
            {
                (im.OPS_SHEET_ID, im.INVENTORY_TAB): [list(MOVEMENT_HEADERS)]
                + list(inventory_rows or []),
                (im.MAIN_LEDGER_ID, im.OFFCHAIN_SHEET_NAME): list(
                    offchain or [["Status Date", "Contribution Made", "Name"]]
                ),
                (AGL6_ID, im.AGL_SHEET_NAME): list(
                    transactions or [["Status Date", "Contribution Made", "Name"]]
                ),
                (im.MAIN_LEDGER_ID, im.SHIPMENT_TAB): list(
                    shipment
                    or [
                        [
                            "Ledger ID",
                            "Shipment Date",
                            "",
                            "",
                            "",
                            "",
                            "",
                            "",
                            "",
                            "",
                            "",
                            "Ledger URL",
                        ]
                    ]
                ),
            }
        )
        monkeypatch.setattr(im, "sheets", book)
        return book

    return build


def NOW_TIME():
    from datetime import datetime, timezone

    return datetime(2026, 12, 21, tzinfo=timezone.utc)


def settle(dry_run=False, only_row=2):
    """Edgar settles its OWN row. ``only_row`` is the row ``handle()`` just wrote."""
    from datetime import datetime, timezone

    return im.settle_ledgers(
        datetime(2026, 12, 21, tzinfo=timezone.utc), dry_run=dry_run, only_row=only_row
    )


def test_spreadsheet_id_is_extracted_from_a_ledger_url():
    assert im.spreadsheet_id_from_url(AGL6_URL) == AGL6_ID
    assert im.spreadsheet_id_from_url("") == ""
    assert im.spreadsheet_id_from_url("https://agroverse.shop/agl6") == ""


def test_a_url_that_already_names_a_spreadsheet_is_returned_untouched(p2):
    book = p2()
    assert im.resolve_ledger_url(AGL6_URL) == AGL6_URL
    assert book.updates == []


def test_a_blank_ledger_url_resolves_to_nothing(p2):
    p2()
    assert im.resolve_ledger_url("") == ""
    assert im.resolve_ledger_url(None) == ""


def test_the_short_url_is_resolved_through_shipment_ledger_listing_col_ab(p2):
    short = "https://agroverse.shop/agl6"
    shipment = [["AGL6"] + [""] * 10 + [short] + [""] * 15 + [AGL6_URL]]
    p2(shipment=shipment)
    assert im.resolve_ledger_url(short) == AGL6_URL


def test_a_listed_url_with_a_blank_resolved_cell_resolves_to_nothing(p2):
    short = "https://agroverse.shop/agl6"
    p2(shipment=[["AGL6"] + [""] * 10 + [short]])
    assert im.resolve_ledger_url(short) == ""


def test_an_unlisted_url_resolves_to_nothing(p2):
    p2()
    assert im.resolve_ledger_url("https://agroverse.shop/nope") == ""


def test_offchain_movement_books_both_legs_into_the_main_ledger(p2):
    book = p2(inventory_rows=[movement_row()])
    plans = settle()
    assert [p.outcome for p in plans] == ["recorded"]
    plan = plans[0]
    assert (plan.spreadsheet_id, plan.sheet_name) == (im.MAIN_LEDGER_ID, im.OFFCHAIN_SHEET_NAME)
    assert plan.first == 2
    assert plan.rows == [
        ["20250709", CONTRIBUTION, "Val Lapidus", -30.0, "Cacao Nibs Kraft Pouch", ""],
        ["20250709", CONTRIBUTION, "Kirsten Ritschel", 30.0, "Cacao Nibs Kraft Pouch", ""],
    ]
    assert book.tab(im.MAIN_LEDGER_ID, im.OFFCHAIN_SHEET_NAME)[1:] == plan.rows
    assert book.stamps() == {"N2": "PROCESSED", "O2": "2,3"}


def test_agl_movement_books_into_the_transactions_tab_with_the_assets_marker(p2):
    row = movement_row(
        currency="8 Ounce Package Kraft Pouch - AGL6",
        amount="11",
        ledger_name="AGL6",
        ledger_url=AGL6_URL,
    )
    book = p2(inventory_rows=[row])
    plan = settle()[0]
    assert (plan.spreadsheet_id, plan.sheet_name) == (AGL6_ID, im.AGL_SHEET_NAME)
    assert plan.rows == [
        [
            "20250709",
            CONTRIBUTION,
            "Val Lapidus",
            -11.0,
            "8 Ounce Package Kraft Pouch - AGL6",
            "Assets",
        ],
        [
            "20250709",
            CONTRIBUTION,
            "Kirsten Ritschel",
            11.0,
            "8 Ounce Package Kraft Pouch - AGL6",
            "Assets",
        ],
    ]
    assert book.stamps() == {"N2": "PROCESSED", "O2": "2,3"}
    # The legs are APPENDED -- no positional batch_update ever targets the ledger.
    assert [sid for sid, _, _ in book.appends] == [AGL6_ID, AGL6_ID]
    assert {sid for sid, _ in book.updates} == {im.OPS_SHEET_ID}


def test_an_agl_movement_naming_a_short_url_is_routed_via_the_listing(p2):
    short = "https://agroverse.shop/agl6"
    shipment = [["AGL6"] + [""] * 10 + [short] + [""] * 15 + [AGL6_URL]]
    row = movement_row(ledger_name="AGL6", ledger_url=short)
    p2(inventory_rows=[row], shipment=shipment)
    plan = settle()[0]
    assert (plan.spreadsheet_id, plan.sheet_name) == (AGL6_ID, im.AGL_SHEET_NAME)


def test_an_unresolvable_ledger_url_is_stamped_as_an_error(p2):
    row = movement_row(ledger_name="AGL6", ledger_url="https://agroverse.shop/nope")
    book = p2(inventory_rows=[row])
    plan = settle()[0]
    assert plan.outcome == "error: Could not resolve ledger URL"
    assert plan.rows == []
    assert book.stamps() == {"N2": "ERROR: Could not resolve ledger URL"}


def test_a_movement_naming_a_ledger_but_no_url_is_stamped_invalid(p2):
    row = movement_row(ledger_name="AGL6", ledger_url="")
    book = p2(inventory_rows=[row])
    plan = settle()[0]
    assert plan.outcome == "error: Invalid ledger URL"
    assert book.stamps() == {"N2": "ERROR: Invalid ledger URL"}


@pytest.mark.parametrize(
    "override",
    [
        {"amount": "0"},
        {"amount": ""},
        {"recipient": ""},
        {"currency": ""},
        {"update_id": ""},
    ],
)
def test_an_incomplete_row_is_skipped_and_nothing_is_written(p2, override):
    book = p2(inventory_rows=[movement_row(**override)])
    plan = settle()[0]
    assert plan.outcome == "skipped: incomplete row"
    assert (plan.rows, plan.cells) == ([], {})
    assert book.updates == []


def test_only_a_pending_status_is_booked(p2):
    book = p2(
        inventory_rows=[
            movement_row(update_id="1", status="PROCESSED"),
            movement_row(update_id="2", status="NEW"),
            movement_row(update_id="3", status="ERROR: Processing failed"),
        ]
    )
    assert settle(only_row=2) == []  # already PROCESSED
    assert settle(only_row=4) == []  # ERROR
    assert book.updates == []
    plans = settle(only_row=3)
    assert [p.update_id for p in plans] == ["2"]
    assert book.stamps() == {"N3": "PROCESSED", "O3": "2,3"}


def test_edgar_settles_only_the_row_it_named(p2):
    """A pending row Edgar did NOT write must be left for the GAS cron."""
    book = p2(
        inventory_rows=[
            movement_row(update_id="999", status="NEW"),  # created by the GAS cron
            movement_row(update_id="888", status="NEW"),  # the row Edgar wrote
        ]
    )
    plans = settle(only_row=3)
    assert [p.update_id for p in plans] == ["888"]
    assert book.stamps() == {"N3": "PROCESSED", "O3": "2,3"}
    assert [r[13] for r in book.tab(im.OPS_SHEET_ID, im.INVENTORY_TAB)[1:]] == [
        "NEW",
        "PROCESSED",
    ]


def test_a_real_settle_without_only_row_is_refused(p2):
    """Edgar must never become a second, unsynchronised phase-2 runner."""
    book = p2(inventory_rows=[movement_row()])
    with pytest.raises(ValueError, match="only_row is required"):
        settle(only_row=None)
    assert book.updates == [] and book.appends == []
    # A read-only dry-run of every pending row stays available.
    assert im.settle_ledgers(NOW_TIME(), dry_run=True)


def test_a_dry_run_decides_every_row_but_writes_nothing(p2):
    book = p2(inventory_rows=[movement_row()])
    plans = settle(dry_run=True)
    assert plans[0].outcome == "recorded"
    assert plans[0].rows[1][3] == 30.0
    assert book.updates == []


def test_an_empty_inventory_tab_settles_nothing(p2):
    book = p2()
    assert settle() == []
    assert book.updates == []


# --- cols L/M: currencySource selection (resolve_ledger) -----------------------


def test_ledger_prefix_routes_to_that_ledger():
    got = im.resolve_ledger("[AGL13] Cacao Nibs", catalog(), "AGL13")
    assert got.error == "" and got.ledger_name == "AGL13" and got.ledger_url == AGL13_URL


def test_ledger_prefix_match_is_case_insensitive():
    got = im.resolve_ledger("[agl13] Cacao Nibs", catalog(), "agl13")
    assert got.ledger_name == "AGL13" and got.ledger_url == AGL13_URL


def test_ledger_prefix_unknown_ledger_falls_back_to_offchain():
    got = im.resolve_ledger("[AGL99] Cacao", catalog(), "AGL99")
    assert got.ledger_name == im.OFFCHAIN_NAME and got.ledger_url == im.OFFCHAIN_URL
    assert "not in the catalog" in got.reason


def test_ledger_prefix_with_empty_url_falls_back_to_offchain():
    catalog_ = [["AGL13", ""]]
    got = im.resolve_ledger("[AGL13] Cacao", catalog_, "AGL13")
    assert got.ledger_name == im.OFFCHAIN_NAME and "not in the catalog" in got.reason


def test_ledger_prefix_with_no_catalog_falls_back_to_offchain():
    got = im.resolve_ledger("[AGL13] Cacao", None, "AGL13")
    assert got.ledger_name == im.OFFCHAIN_NAME


def test_unprefixed_currency_that_names_a_ledger_is_routed():
    got = im.resolve_ledger("Cacao Nibs (Kilograms) Santos 20260213 - AGL13", catalog())
    assert got.error == "" and got.ledger_name == "AGL13" and got.ledger_url == AGL13_URL


def test_agl4_keeps_its_explicit_offchain_rule():
    got = im.resolve_ledger("Cacao - AGL4", catalog())
    assert got.ledger_name == im.OFFCHAIN_NAME and "agl4" in got.reason


def test_two_ledgers_named_without_a_prefix_is_an_error():
    got = im.resolve_ledger("Cacao AGL13 and AGL4", catalog())
    assert got.error.startswith("ambiguous: names multiple ledgers (")
    assert "agl13" in got.error and "agl4" in got.error


def test_ledger_token_absent_from_the_catalog_falls_back_to_offchain():
    got = im.resolve_ledger("Cacao - AGL99", catalog())
    assert got.ledger_name == im.OFFCHAIN_NAME and "not in the catalog" in got.reason


def test_currency_naming_no_ledger_defaults_to_offchain():
    got = im.resolve_ledger("Ceremonial Cacao", catalog())
    assert got.ledger_name == im.OFFCHAIN_NAME and got.reason == "no ledger named"


def test_named_ledger_with_no_configured_url_is_an_error():
    catalog_ = [["AGL13", ""], ["AGL4", AGL4_URL]]
    got = im.resolve_ledger("Cacao - AGL13", catalog_)
    assert got.error == "ledger AGL13 named but no ledger_url configured"


def test_catalog_rows_that_name_no_ledger_are_ignored():
    catalog_ = [["MAIN", ""], ["AGL13", AGL13_URL]]
    got = im.resolve_ledger("Cacao - AGL13", catalog_)
    assert got.ledger_name == "AGL13"


def test_parse_keeps_the_ledger_prefix_from_the_inventory_item():
    report = im.parse(MESSAGE.replace("Ceremonial Cacao", "[AGL13] Ceremonial Cacao"))
    assert report.ledger_prefix == "AGL13"
    assert report.currency == "[AGL13] Ceremonial Cacao"


def test_qr_code_currency_wins_over_the_typed_inventory_item():
    report = im.parse(MESSAGE, qr_currency="Cacao - AGL13")
    assert report.currency == "Cacao - AGL13" and report.error == ""


def test_handle_writes_the_resolved_ledger_into_cols_L_and_M(fake):
    message = MESSAGE.replace("Ceremonial Cacao", "Cacao - AGL13")
    im.claim(IntakeMeta(text=message, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    fake.chat[0] = chat_row(contribution=message)
    plan = im.handle(ctx())
    assert plan.outcome == "recorded"
    assert fake.inventory[1][11] == "AGL13" and fake.inventory[1][12] == AGL13_URL


def test_handle_records_offchain_in_cols_L_and_M(fake):
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx())
    assert plan.outcome == "recorded"
    assert fake.inventory[1][11] == im.OFFCHAIN_NAME
    assert fake.inventory[1][12] == im.OFFCHAIN_URL


def test_ambiguous_ledger_is_skipped_rather_than_booked(fake):
    message = MESSAGE.replace("Ceremonial Cacao", "Cacao AGL13 and AGL4")
    im.claim(IntakeMeta(text=message, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    fake.chat[0] = chat_row(contribution=message)
    with pytest.raises(im.InventoryMovementSkip) as exc:
        im.handle(ctx())
    assert str(exc.value).startswith("routing guard: ambiguous")
    assert fake.inventory[1][11] == "" and fake.inventory[1][12] == ""


def test_ledger_catalog_reads_name_and_resolved_url(fake):
    assert fake.shipment[0][0] == "AGL13"
    catalog = im.ledger_catalog()
    assert ["AGL13", AGL13_URL] in catalog
    assert ["", ""] not in catalog


def test_a_claim_stub_row_is_invisible_to_the_phase_2_cron(p2):
    """The claim stub (col A only, blank col N) must not be swept by phase 2.

    GAS process_movement_telegram_logs.js L1343-1349:
        const status = row[13]; // Column N: Status
        if (status !== 'NEW') { ... return; }
    A blank status is a plain skip -- no ERROR stamp, no zero-amount legs.
    """
    book = p2()
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    stub = book.tab(im.OPS_SHEET_ID, im.INVENTORY_TAB)[1]
    assert stub[0] == int(UPDATE_ID) and stub[13] == ""
    book.updates.clear()
    assert settle(only_row=2) == []
    assert book.updates == []


def test_a_claim_stub_is_swept_once_the_real_row_lands(p2):
    """Only the completed row (N = NEW) is booked; the stub is still ignored."""
    book = p2(inventory_rows=[])
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    rows = book.tab(im.OPS_SHEET_ID, im.INVENTORY_TAB)
    rows.append(movement_row(update_id=UPDATE_ID))
    assert settle(only_row=2) == []  # the stub row is still a skip
    plans = settle(only_row=3)
    assert [p.row for p in plans] == [3]
    assert book.stamps() == {"N3": "PROCESSED", "O3": "2,3"}


def test_col_j_is_written_without_the_ledger_prefix():
    """JS L1103/L1163: col J takes originalCurrency, i.e. currency minus the [AGL#] prefix."""
    report = im.parse(
        MESSAGE.replace("- Inventory Item: Ceremonial Cacao", "- Inventory Item: [AGL13] USD")
    )
    assert report.currency == "[AGL13] USD"
    assert report.original_currency == "USD"
    assert report.ledger_prefix == "AGL13"
    row = im.build_movement_row(
        chat_row(),
        report,
        im.LedgerResolution(
            ledger_name="AGL13", ledger_url="https://docs.google.com/spreadsheets/d/x/edit"
        ),
    )
    assert row[9] == "USD"


def test_col_j_is_untouched_when_the_currency_carries_no_prefix():
    """An inline ledger token is part of the item name, so col J keeps it whole."""
    report = im.parse(
        MESSAGE.replace("- Inventory Item: Ceremonial Cacao", "- Inventory Item: Cacao - AGL8")
    )
    assert report.original_currency == "Cacao - AGL8"
    assert report.ledger_prefix is None


# --- _apply_ledger failure paths: no double-booking on a partial write --------


def _boom_on(book, nth):
    """Make the nth ledger append raise, the way a Sheets 503 would."""
    real = book.append_row_raw
    calls = {"n": 0}

    def wrapper(sid, rng, row, key_path=None):
        calls["n"] += 1
        if calls["n"] == nth:
            raise RuntimeError("Sheets API 503")
        return real(sid, rng, row, key_path=key_path)

    book.append_row_raw = wrapper
    return calls


def test_a_failed_first_leg_resets_the_row_to_new_for_the_gas_retry(p2, caplog):
    """Nothing landed, so the row goes back to NEW -- the GAS cron can retry it."""
    book = p2(inventory_rows=[movement_row()])
    _boom_on(book, 1)
    plans = settle()
    assert plans[0].outcome == "error: RuntimeError: Sheets API 503"
    assert book.stamps() == {"N2": "NEW"}
    offchain = book.tab(im.MAIN_LEDGER_ID, im.OFFCHAIN_SHEET_NAME)
    assert len(offchain) == 1  # the header only -- no leg landed
    assert "row reset to NEW for the GAS retry" in caplog.text


def test_a_failed_second_leg_is_stamped_error_and_never_retried(p2, caplog):
    """One leg landed: resetting to NEW would double-book it on the next sweep."""
    book = p2(inventory_rows=[movement_row()])
    _boom_on(book, 2)
    plans = settle()
    assert plans[0].outcome == "error: RuntimeError: Sheets API 503"
    assert book.stamps() == {"N2": "ERROR: RuntimeError: Sheets API 503"}
    # The one leg that did land is left alone, and flagged for manual repair.
    offchain = book.tab(im.MAIN_LEDGER_ID, im.OFFCHAIN_SHEET_NAME)
    assert len(offchain) == 2  # the header + exactly one leg
    assert "HALF-BOOKED" in caplog.text
    # A re-sweep of the row is a no-op: ERROR is not a pending status.
    assert settle() == []


# --- attachments (GAS L1056/L1068-1074) --------------------------------------

ATTACHED_MESSAGE = """[INVENTORY MOVEMENT]
- Manager Name: Kirsten
- Recipient Name: Gary Teh
- Inventory Item: Ceremonial Cacao
- QR Code: 2024OSCAR_20260121_12
- Quantity: 3
- Attached Filename: IMG_5274.jpeg
- Destination Inventory File Location: https://github.com/TrueSightDAO/.github/tree/main/assets/inventory_1_img_5274.jpeg"""


def test_parse_reads_the_two_attachment_lines():
    report = im.parse(ATTACHED_MESSAGE)
    assert report.attached_filename == "IMG_5274.jpeg"
    assert report.destination.startswith("https://github.com/TrueSightDAO/.github/")


def test_parse_leaves_the_attachment_fields_empty_when_absent():
    report = im.parse(MESSAGE)
    assert report.attached_filename == ""
    assert report.destination == "AGL16"  # present here, but no filename -> gate stays shut


def test_file_ids_come_from_the_row_before_the_movement_row(fake):
    assert im._file_ids_for_chat_row(1) == []  # no previous row to read
    fake.chat = [[*([""] * 14), "id1, id2 ,"], chat_row()]
    assert im._file_ids_for_chat_row(2) == ["id1", "id2"]


def test_file_ids_are_empty_when_the_previous_row_has_no_col_o(fake):
    fake.chat = [[*([""] * 14)], chat_row()]
    assert im._file_ids_for_chat_row(2) == []


def test_the_upload_gate_needs_ids_a_filename_and_a_real_destination():
    ok = im.InventoryReport(attached_filename="a.jpg", destination="https://x/y")
    assert im.attachment_upload_pending(["f1"], ok) is True
    assert im.attachment_upload_pending([], ok) is False
    assert (
        im.attachment_upload_pending(["f1"], im.InventoryReport(destination="https://x/y")) is False
    )
    no_dest = im.InventoryReport(attached_filename="a.jpg", destination="")
    assert im.attachment_upload_pending(["f1"], no_dest) is False
    marker = im.InventoryReport(attached_filename="a.jpg", destination="No file attached")
    assert im.attachment_upload_pending(["f1"], marker) is False


def test_handle_defers_an_event_whose_upload_gas_still_owns(fake):
    fake.chat = [[*([""] * 14), "telegram_file_id"], chat_row(contribution=ATTACHED_MESSAGE)]
    im.claim(IntakeMeta(text=ATTACHED_MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    fake.updates.clear()
    with pytest.raises(im.InventoryMovementSkip, match="attachment upload pending for 1 file id"):
        im.handle(ctx(text=ATTACHED_MESSAGE))
    assert fake.updates == []  # nothing booked; the claim is released by the runner


def test_handle_records_when_the_destination_is_no_file_attached(fake):
    message = ATTACHED_MESSAGE.replace(
        "- Destination Inventory File Location: https://github.com/TrueSightDAO/.github/tree/main/assets/inventory_1_img_5274.jpeg",
        "- Destination Inventory File Location: No file attached",
    )
    fake.chat = [[*([""] * 14), "telegram_file_id"], chat_row(contribution=message)]
    im.claim(IntakeMeta(text=message, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    fake.updates.clear()
    plan = im.handle(ctx(text=message))
    assert plan.outcome == "recorded" and plan.cells["I2"] == "Gary Teh"


def _booked_row(update_id=UPDATE_ID, status="PROCESSED"):
    """A movement row someone already completed (col A = update id, col N set)."""
    row = [""] * im.MOVEMENT_ROW_WIDTH
    row[0] = update_id
    row[im.MOV_STATUS] = status
    return row


def test_row_status_reads_col_n_and_tolerates_a_short_row():
    assert im._row_status([]) == ""
    assert im._row_status([""] * 10) == ""
    assert im._row_status(["0"] * 13 + ["PROCESSED"]) == "PROCESSED"
    assert im._row_status(["0"] * 13 + ["  NEW  "]) == "NEW"


def test_release_refuses_to_unmark_a_row_handle_already_completed(fake, caplog):
    """Item 8: the legs are already booked -- blanking A:N would let the cron
    process the same update id again and book them a second time."""
    fake.inventory.append(_booked_row())
    with caplog.at_level(logging.WARNING):
        im.release(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    assert fake.updates == []
    assert fake.inventory[1][im.MOV_STATUS] == "PROCESSED"
    assert "already completed" in caplog.text


def test_a_completed_row_for_the_same_update_id_is_a_duplicate_and_releases_its_stub(fake):
    """The cron (or an earlier native run) booked it first: nothing to write."""
    fake.inventory.append(_booked_row())
    fake.inventory.append([])  # a malformed row must not break the scan
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx())
    assert plan.outcome == "duplicate: already booked at row 2"
    assert len(fake.appends) == 1  # no second movement row was appended
    assert fake.inventory[3][0] == ""  # our own stub was released
    assert fake.inventory[3][im.MOV_STATUS] == ""
    assert fake.inventory[1][im.MOV_STATUS] == "PROCESSED"  # the booked row untouched


def test_the_duplicate_path_releases_nothing_in_dry_run(fake):
    fake.inventory.append(_booked_row())
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx(dry_run=True))
    assert plan.outcome == "duplicate: already booked at row 2"
    assert fake.updates == []  # a shadow run must not mutate the claim


# --- authorization (B1): port of inventoryMovementStatusFromTelegramRow_ -------

GOV_KEY = "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA54jNZdN4xkaGOVKEY"
MGR_KEY = "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA54jNZdN4xkaMGRKEY"
BOT_KEY = "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA54jNZdN4xkaBOTKEY"
STALE_KEY = "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA54jNZdN4xkaSTALEKEY"
NOBODY_KEY = "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA54jNZdN4xkaUNKNOWN"


def signed(key, extra=""):
    """A movement body carrying ``key`` -- each signer test needs its own."""
    return (
        MESSAGE
        + "\n--------\n\nMy Digital Signature: "
        + key
        + "\nRequest Transaction ID: t-1"
        + extra
    )


SIGNED = signed(GOV_KEY)
APPROVED_BY_GOVERNOR = signed(
    BOT_KEY, "\n- Approved By: Gary Teh | Key FP: a1b2c3 | Session: https://x"
)
APPROVED_BY_NOBODY = signed(BOT_KEY, "\n- Approved By: Random Person | Key FP: zzz")

GOVERNORS = [
    ["Board of Governors"],
    ["Governors are caretakers of our community."],
    [],
    ["Number of Governor Positions", "10"],
    ["Governors of our DAO"],
    ["Governor"],
    ["Gary Teh"],
    ["Jacob Nelan"],
    [],
    ["Kirsten Ritschel"],
]

SIGNATURES = [
    ["Contributor Name", "Created Time Stamp", "Last Active", "Status", "Digital Signature"],
    ["Gary Teh", "", "", "ACTIVE", GOV_KEY],
    ["Paloma Ruiz", "", "", "ACTIVE", MGR_KEY],
    ["Sophia Truesight", "", "", "ACTIVE", BOT_KEY],
    ["Retired Signer", "", "", "INACTIVE", STALE_KEY],
]

MINIMAL_GOVERNORS = [["Number of Governor Positions", "10"], ["Gary Teh"], ["Jacob Nelan"]]


class AuthBook:
    """Just the two Main Ledger tabs ``authorize`` reads -- keyed by tab name."""

    quoted_prefix = staticmethod(lambda tab: f"'{tab}'")

    def __init__(self, governors=None, signatures=None):
        self.tabs = {
            "Governors": GOVERNORS if governors is None else governors,
            "Contributors Digital Signatures": SIGNATURES if signatures is None else signatures,
        }
        self.reads: list = []

    def get_values(self, sid, rng):
        assert sid == im.MAIN_LEDGER_ID, sid
        tab, a1 = rng.split("!")
        tab = tab.strip("'")
        rows = self.tabs[tab]
        self.reads.append((tab, a1))
        return [[row[0] if row else ""] for row in rows] if a1.endswith(":A") else rows


def auth_ctx(contribution, manager="Kirsten Ritschel", **kw):
    return im.authorize(
        chat_row(contribution=contribution, is_governor="", is_sentinel=""),
        contribution,
        manager,
    )


def test_authorize_accepts_the_chat_log_governor_flag(fake):
    allowed, reason = im.authorize(chat_row(), MESSAGE, "Kirsten Ritschel")
    assert allowed is True
    assert reason == "chat log Is Governor = YES"


def test_authorize_accepts_the_sentinel_flag(fake):
    allowed, reason = im.authorize(
        chat_row(is_governor="", is_sentinel="TRUE"), MESSAGE, "Kirsten Ritschel"
    )
    assert allowed is True
    assert reason == "chat log Is Sentinel = TRUE"


def test_authorize_refuses_a_body_with_no_signature(fake):
    allowed, reason = im.authorize(
        chat_row(is_governor="", is_sentinel=""), MESSAGE, "Kirsten Ritschel"
    )
    assert allowed is False
    assert reason == "no digital signature in the contribution"


def test_authorize_accepts_a_governor_signed_movement(monkeypatch):
    book = AuthBook()
    monkeypatch.setattr(im, "sheets", book)
    allowed, reason = auth_ctx(SIGNED, manager="Somebody Else")
    assert allowed is True
    assert reason == "Gary Teh is a registered governor"
    assert ("Governors", "A:A") in book.reads
    assert ("Contributors Digital Signatures", "A:E") in book.reads


def test_authorize_accepts_the_warehouse_manager_signing_for_itself(monkeypatch):
    monkeypatch.setattr(im, "sheets", AuthBook())
    allowed, reason = auth_ctx(signed(MGR_KEY), manager="Paloma Ruiz")
    assert allowed is True
    assert reason == "Paloma Ruiz signed as the warehouse manager"


def test_authorize_accepts_a_trusted_agent_approved_by_a_governor(monkeypatch):
    monkeypatch.setattr(im, "sheets", AuthBook())
    allowed, reason = auth_ctx(APPROVED_BY_GOVERNOR, manager="Kirsten Ritschel")
    assert allowed is True
    assert reason == "trusted agent Sophia Truesight approved by Gary Teh"


def test_authorize_refuses_a_trusted_agent_with_no_approval(monkeypatch):
    monkeypatch.setattr(im, "sheets", AuthBook())
    allowed, reason = auth_ctx(signed(BOT_KEY), manager="Kirsten Ritschel")
    assert allowed is False
    assert reason == (
        "Sophia Truesight is not a governor, the manager, or an approved trusted agent"
    )


def test_authorize_refuses_a_trusted_agent_approved_by_a_non_governor(monkeypatch):
    monkeypatch.setattr(im, "sheets", AuthBook())
    allowed, reason = auth_ctx(APPROVED_BY_NOBODY, manager="Kirsten Ritschel")
    assert allowed is False
    assert reason == (
        "Sophia Truesight is not a governor, the manager, or an approved trusted agent"
    )


def test_authorize_refuses_an_unknown_signature(monkeypatch):
    monkeypatch.setattr(im, "sheets", AuthBook())
    body = MESSAGE + "\nMy Digital Signature: " + NOBODY_KEY
    allowed, reason = auth_ctx(body)
    assert allowed is False
    assert reason == "signature does not match an ACTIVE contributor"


def test_authorize_refuses_a_retired_signing_key(monkeypatch):
    monkeypatch.setattr(im, "sheets", AuthBook())
    body = MESSAGE + "\nMy Digital Signature: " + STALE_KEY
    allowed, reason = auth_ctx(body)
    assert allowed is False
    assert reason == "signature does not match an ACTIVE contributor"


def test_governor_names_ignores_the_banner_rows_above_the_header(monkeypatch):
    monkeypatch.setattr(im, "sheets", AuthBook())
    names = im._governor_names()
    assert names == {"gary teh", "jacob nelan", "kirsten ritschel"}


def test_governor_names_falls_back_to_every_row_when_the_header_is_renamed(monkeypatch):
    monkeypatch.setattr(im, "sheets", AuthBook(governors=MINIMAL_GOVERNORS))
    assert im._governor_names() == {"number of governor positions", "gary teh", "jacob nelan"}


def test_extract_public_key_handles_a_missing_or_unsigned_body():
    assert im.extract_public_key(None) is None
    assert im.extract_public_key("") is None
    assert im.extract_public_key(MESSAGE) is None
    assert im.extract_public_key(SIGNED) == GOV_KEY


def test_handle_refuses_an_unauthorized_movement(fake):
    fake.chat = [chat_row(contribution=MESSAGE, is_governor="", is_sentinel="")]
    with pytest.raises(im.InventoryMovementSkip) as exc:
        im.handle(ctx())
    assert str(exc.value) == "unauthorized: no digital signature in the contribution"
    assert fake.updates == []


def test_governor_names_is_empty_when_the_roster_has_no_entries(monkeypatch):
    """The header is the last row: no governor names, and no crash."""
    monkeypatch.setattr(im, "sheets", AuthBook(governors=[["Governor"]]))
    assert im._governor_names() == set()


def test_signer_name_is_none_when_only_the_header_row_exists(monkeypatch):
    monkeypatch.setattr(im, "sheets", AuthBook(signatures=SIGNATURES[:1]))
    assert im._signer_name(GOV_KEY) is None


def test_authorize_refuses_another_members_inventory(monkeypatch):
    """Governor ruling 2026-12-22: a non-governor may move ONLY what they manage.

    Paloma Ruiz holds an ACTIVE signing key but is not a governor, not a sentinel,
    and the row's Manager Name is Kirsten Ritschel -- so this is somebody else's
    inventory and it must be refused before any ledger leg is written.
    """
    monkeypatch.setattr(im, "sheets", AuthBook())
    allowed, reason = auth_ctx(signed(MGR_KEY), manager="Kirsten Ritschel")
    assert allowed is False
    assert reason == ("Paloma Ruiz is not a governor, the manager, or an approved trusted agent")
    # the manager's own name on the row is what would have let it through
    allowed_own, reason_own = auth_ctx(signed(MGR_KEY), manager="Paloma Ruiz")
    assert allowed_own is True
    assert reason_own == "Paloma Ruiz signed as the warehouse manager"


# --- B3: the QR code's currency + ledger shortcut drive the booking -----------


def test_handle_routes_the_ledger_through_the_qr_codes_own_ledger_shortcut(fake):
    """GAS L726-753: the QR row's col C shortcut picks the ledger."""
    fake.qr = [qr_row(currency="Ceremonial Cacao", shortcut="AGL13")]
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx())
    assert plan.outcome == "recorded"
    assert fake.inventory[1][11] == "AGL13" and fake.inventory[1][12] == AGL13_URL


def test_handle_skips_an_unknown_qr_code(fake):
    """Refused, not a Logger.log warning -- nobody can point at a physical bag."""
    fake.qr = [qr_row(code="2025SOMEONEELSE_20260101_1")]
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    appends_before = len(fake.appends)  # claim() appends the stub; it is not the booking
    with pytest.raises(im.InventoryMovementSkip) as exc:
        im.handle(ctx())
    assert "unknown QR code: 2024OSCAR_20260121_12" in str(exc.value)
    assert len(fake.appends) == appends_before  # nothing was booked
    assert fake.updates == []  # and the claim row was left alone


def test_handle_leaves_the_qr_tab_alone_when_no_qr_code_is_named(fake):
    """No QR line -> lookup_qr is never called (an empty tab must not matter)."""
    message = "\n".join(line for line in MESSAGE.split("\n") if not line.startswith("- QR Code:"))
    im.claim(IntakeMeta(text=message, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    fake.chat[0] = chat_row(contribution=message)
    fake.qr = []
    plan = im.handle(ctx())
    assert plan.outcome == "recorded"


def test_lookup_qr_returns_none_for_a_missing_or_blank_code(fake):
    assert im.lookup_qr(None) is None
    assert im.lookup_qr("   ") is None


# --- B2: the recipient + QR-manager side effects of a booked movement -------


def test_side_effects_add_the_unknown_recipient_and_set_the_qr_manager(fake):
    """GAS L1128-1150: addNewRecipient + updateAgroverseQrManagerName."""
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx())
    assert plan.outcome == "recorded"
    assert fake.contributors[4][im.CONTRIBUTORS_NAME_COL] == "Gary Teh"  # row 5
    assert fake.qr[1][im.QR_MANAGER_COL] == "Gary Teh"  # row 2, col U
    # the side effects all target the Main Ledger; the only OPS write is the
    # status stamp settle_ledgers() puts on the Inventory Movement row itself.
    side_effects = [u for u in fake.updates if im.INVENTORY_TAB not in str(u)]
    assert side_effects and all(u[0] == im.MAIN_LEDGER_ID for u in side_effects)


def test_side_effects_do_not_duplicate_an_existing_recipient(fake):
    """recipientExists(): the name is there, so only the QR manager is written."""
    fake.contributors = [["Name"], [""], [""], [""], ["Someone"], ["Gary Teh"]]
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx())
    assert [d["range"] for d in plan.side_effects] == ["'Agroverse QR codes'!U2"]
    assert fake.contributors[4] == ["Someone"]


def test_side_effects_are_skipped_when_no_recipient_is_named(fake):
    """A blank Recipient Name writes nothing at all."""
    message = MESSAGE.replace("- Recipient Name: Gary Teh", "- Recipient Name:")
    im.claim(IntakeMeta(text=message, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    fake.chat[0] = chat_row(contribution=message)
    plan = im.handle(ctx(text=message))
    assert plan.outcome == "recorded"
    assert plan.side_effects == []


def test_side_effect_writes_are_planned_but_not_made_on_a_dry_run(fake):
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx(dry_run=True))
    assert [d["range"] for d in plan.side_effects] == [
        "'Contributors contact information'!A5",
        "'Agroverse QR codes'!U2",
    ]
    assert fake.updates == []


def test_a_failed_side_effect_is_logged_and_the_movement_still_stands(fake, monkeypatch, caplog):
    """The booking is already recorded -- raising would release a real row."""
    real = fake.batch_update

    def boom(sid, data):
        if sid == im.MAIN_LEDGER_ID:
            raise RuntimeError("no permission")
        return real(sid, data)

    monkeypatch.setattr(fake, "batch_update", boom)
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    with caplog.at_level("WARNING"):
        plan = im.handle(ctx())
    assert plan.outcome == "recorded"
    assert "side effects failed: no permission" in caplog.text


def test_plan_recipient_add_fills_the_first_gap():
    """addNewRecipient writes into a gap, not past the end of the tab."""
    column = [["Name"], [""], [""], [""], ["A"], ["B"], [""], ["D"]]
    assert im.plan_recipient_add("Gary Teh", column).row == 7


def test_plan_recipient_add_appends_when_the_tab_is_full():
    column = [["Name"], [""], [""], [""], ["A"], ["B"]]
    assert im.plan_recipient_add("Gary Teh", column).row == 7


def test_plan_recipient_add_ignores_case_and_blanks():
    column = [["Name"], [""], [""], [""], ["gary teh"]]
    add = im.plan_recipient_add("  Gary Teh  ", column)
    assert add.exists is True and add.row is None
    blank = im.plan_recipient_add("   ", column)
    assert blank.name == "" and blank.exists is False and blank.row is None


# --- B4: the ledger tab's data validation gates the leg values ---------------

RANGE_RULE = {
    "strict": True,
    "condition": {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": "State"}]},
}
CACAO = "Cacao Nibs Kraft Pouch"  # movement_row()'s default currency


def list_rule(allowed, strict=True):
    return {
        "strict": strict,
        "condition": {
            "type": "ONE_OF_LIST",
            "values": [{"userEnteredValue": v} for v in allowed],
        },
    }


class AnyTab(dict):
    """Answers for whichever ledger tab settle() targets."""

    def get(self, key, default=None):
        return super().get("any", default)


def pending_book(p2, rules=None):
    book = p2(inventory_rows=[movement_row(update_id="2", status="NEW")])
    if rules is not None:
        book.validations = AnyTab({"any": rules})
    return book


def test_a_strict_validation_that_rejects_a_leg_refuses_the_whole_write(p2):
    book = pending_book(p2, {5: list_rule(["Something Else"])})
    plan = settle(only_row=2)[0]
    assert plan.outcome.startswith("skipped: ")
    assert "column E (State) data validation rejects 'Cacao Nibs" in plan.outcome
    assert book.appends == []  # not one leg appended -- no partial write
    assert book.stamps()["N2"].startswith("ERROR: ")


def test_a_strict_validation_listing_the_leg_value_still_books(p2):
    book = pending_book(p2, {5: list_rule([CACAO])})
    assert settle(only_row=2)[0].outcome == "recorded"
    assert book.stamps()["N2"] == im.STATUS_PROCESSED


def test_a_non_strict_rule_is_a_warning_not_a_refusal(p2):
    pending_book(p2, {5: list_rule(["Something Else"], strict=False)})
    assert settle(only_row=2)[0].outcome == "recorded"


def test_a_one_of_range_rule_resolves_its_named_range(p2):
    book = pending_book(p2, {5: RANGE_RULE})
    book.named_ranges = {"State": ["Something Else", "Water"]}
    assert settle(only_row=2)[0].outcome.startswith("skipped: ")

    book2 = pending_book(p2, {5: RANGE_RULE})  # same rule, now satisfied
    book2.named_ranges = {"State": [CACAO]}
    assert settle(only_row=2)[0].outcome == "recorded"


def test_an_unreadable_rule_is_never_a_refusal(fake):
    """An empty allowed list (no items / a missing named range) means 'unknown'."""
    assert im._allowed_values("sid", list_rule([]), "State") is None
    assert im._allowed_values("sid", RANGE_RULE, "State") is None

    # ...and through the guard itself: an unreadable strict rule must not refuse
    fake.validations = {"offchain": {5: list_rule([])}}
    assert im._leg_validation_refusal("sid", "offchain", [["a", "b", "c", "d", "e"]]) == ""


def test_the_guard_ignores_an_unvalidated_column_and_a_short_leg(fake):
    assert im._leg_validation_refusal("sid", "offchain", [[], []]) == ""
    fake.validations = {"offchain": {5: {"strict": True}}}
    fake.named_ranges = {"State": [CACAO]}
    assert im._leg_validation_refusal("sid", "offchain", [["a", "b"]]) == ""


# --- B5: the "movement booked" Telegram alert -------------------------------


class FakePost:
    def __init__(self):
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))


def booked_row():
    return im.LedgerRow(
        row=2,
        update_id="469027232",
        sheet_name="offchain",
        cells={"O2": "10,11"},
    )


def test_the_alert_is_skipped_when_no_token_is_configured(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    posted = FakePost()
    monkeypatch.setattr(im.requests, "post", posted)
    im.notify(booked_row())
    assert posted.calls == []
    assert "skipped: no Telegram token configured" in caplog.text


def test_the_alert_posts_the_booked_movement_when_a_token_is_set(monkeypatch):
    monkeypatch.setenv(im.TELEGRAM_TOKEN_ENV, "123:abc")
    posted = FakePost()
    monkeypatch.setattr(im.requests, "post", posted)
    im.notify(booked_row())
    url, kwargs = posted.calls[0]
    assert url.endswith("/bot123:abc/sendMessage")
    assert kwargs["json"]["chat_id"] == im.TELEGRAM_CHAT_ID
    assert "469027232" in kwargs["json"]["text"]


def test_a_failed_alert_never_fails_the_settle(monkeypatch):
    monkeypatch.setenv(im.TELEGRAM_TOKEN_ENV, "123:abc")

    def boom(url, **kwargs):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(im.requests, "post", boom)
    im.notify(booked_row())  # must not raise: the legs are already booked


def test_a_booked_settle_sends_the_alert(p2, monkeypatch):
    sent = []
    monkeypatch.setattr(im, "notify", sent.append)
    pending_book(p2)
    assert settle(only_row=2)[0].outcome == "recorded"
    assert [p.row for p in sent] == [2]


# --- QR ledger shortcut routing (GAS L752-838) --------------------------------------------

_CAT = [
    ["AGL8", "https://docs.google.com/spreadsheets/d/AGL8ID/edit"],
    ["AGL 10", "https://docs.google.com/spreadsheets/d/AGL10ID/edit"],
    ["SEF-1", "https://docs.google.com/spreadsheets/d/SEF1ID/edit"],
    ["SEF2", "https://docs.google.com/spreadsheets/d/SEF2ID/edit"],
    ["AGL4", "https://docs.google.com/spreadsheets/d/AGL4ID/edit"],
    ["AGL99", ""],
    ["", "x"],
]


@pytest.mark.parametrize(
    "shortcut,name",
    [
        ("https://agroverse.shop/agl8", "AGL8"),  # 5: id from a URL
        ("agl8", "AGL8"),  # 1: exact (case-folded)
        ("AGL10ID", "AGL 10"),  # 2: the ledger URL contains it
        ("SEF1", "SEF-1"),  # 3: normalised
        ("AGL-10", "AGL 10"),  # 3 / 4
        ("agl 10 shipment", "AGL 10"),  # 4: AGL number
        ("https://agroverse.shop/sef2", "SEF2"),  # 5: id from a URL, non-agl
    ],
)
def test_qr_shortcut_matches_like_the_script(shortcut, name):
    r = im.resolve_qr_shortcut(shortcut, _CAT)
    assert r.ledger_name == name and r.ledger_url and not r.error


def test_qr_shortcut_agl4_and_misses_go_offchain():
    assert (
        im.resolve_qr_shortcut("https://agroverse.shop/agl4", _CAT).ledger_name == im.OFFCHAIN_NAME
    )
    assert (
        im.resolve_qr_shortcut("https://agroverse.shop/agl77", _CAT).ledger_name == im.OFFCHAIN_NAME
    )
    assert im.resolve_qr_shortcut("agl99", _CAT).ledger_name == im.OFFCHAIN_NAME  # no URL
    assert (
        im.resolve_qr_shortcut("https://agroverse.shop/pp3", _CAT).ledger_name == im.OFFCHAIN_NAME
    )
    # "sef-1" carries no sef<digits> id, so the script misses it too
    assert (
        im.resolve_qr_shortcut("https://agroverse.shop/sef1", _CAT).ledger_name == im.OFFCHAIN_NAME
    )
    assert (
        im.resolve_qr_shortcut("https://agroverse.shop/agl8", None).ledger_name == im.OFFCHAIN_NAME
    )


# --- KAN-285: managed-ledger I/O goes through the ledger-manager key ------------


def test_ledger_key_uses_ledger_manager_for_managed_ledgers_only(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", "/keys/ledger-manager.json")
    assert im._ledger_key("AGL8-SHEET") == "/keys/ledger-manager.json"
    assert im._ledger_key(im.MAIN_LEDGER_ID) is None
    monkeypatch.delenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON")
    assert im._ledger_key("AGL8-SHEET") is None


def test_managed_ledger_append_and_validation_read_use_ledger_manager_key(monkeypatch):
    monkeypatch.setenv("DAO_PROTOCOL_CFR_PROGRAM_SA_JSON", "/keys/ledger-manager.json")
    seen = []

    def data_validations(sid, sheet_name, key_path=None):
        seen.append(("validations", sid, key_path))
        return {}

    def append_row_raw(sid, rng, row, key_path=None):
        seen.append(("append", sid, key_path))
        return {"updatedRange": "'Transactions'!A10:F10"}

    monkeypatch.setattr(im.sheets, "data_validations", data_validations)
    monkeypatch.setattr(im.sheets, "append_row_raw", append_row_raw)
    monkeypatch.setattr(im.sheets, "batch_update", lambda *a, **k: None)
    plan = im.LedgerRow(
        row=803,
        update_id="u",
        outcome="recorded",
        spreadsheet_id="AGL8-SHEET",
        sheet_name="Transactions",
        rows=[
            ["d", "x", "Gary Teh", -1, "item", "Assets"],
            ["d", "x", "Donna", 1, "item", "Assets"],
        ],
    )
    im._apply_ledger(plan)
    assert seen == [
        ("validations", "AGL8-SHEET", "/keys/ledger-manager.json"),
        ("append", "AGL8-SHEET", "/keys/ledger-manager.json"),
        ("append", "AGL8-SHEET", "/keys/ledger-manager.json"),
    ]


def test_updated_range_read_from_the_real_append_response_shape():
    real = {"spreadsheetId": "s", "updates": {"updatedRange": "'Transactions'!A432:F432"}}
    assert im._updated_range_of(real) == "'Transactions'!A432:F432"
    assert im._row_number_of(im._updated_range_of(real)) == 432
    assert im._updated_range_of({"updatedRange": "'T'!A7:F7"}) == "'T'!A7:F7"
    assert im._updated_range_of(None) == ""
