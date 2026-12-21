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


def chat_row(update_id=UPDATE_ID, message_id=MESSAGE_ID, contribution=MESSAGE, status_date=None):
    row = [""] * 20
    row[0], row[1], row[2], row[3] = update_id, "-1003919341801", "TrueSight DAO", message_id
    row[4], row[6], row[11] = "Gary Teh", contribution, status_date
    return row


class FakeSheets:
    """In-memory stand-in for sheets.base with the calls the flow uses."""

    def __init__(self, inventory=None, chat=None):
        self.inventory = [list(INVENTORY_HEADERS)] + list(inventory or [])
        self.chat = list(chat if chat is not None else [chat_row()])
        self.appends: list = []
        self.updates: list = []

    quoted_prefix = staticmethod(lambda tab: f"'{tab}'")

    def get_values(self, sid, rng):
        assert sid == im.OPS_SHEET_ID, sid
        if "Inventory Movement" in rng:
            return [[row[0] if row else ""] for row in self.inventory]
        if "Telegram Chat Logs" in rng:
            return self.chat
        raise AssertionError(rng)

    def append_row_raw(self, sid, rng, row):
        self.appends.append((sid, rng, row))
        self.inventory.append(list(row))
        return {}

    def batch_update(self, sid, data):
        self.updates.append((sid, data))
        for item in data:
            a1 = item["range"].split("!")[1]
            first = a1.split(":")[0]
            number = int(first[1:])
            while len(self.inventory) < number:
                self.inventory.append([""] * im.MOVEMENT_ROW_WIDTH)
            self.inventory[number - 1] = list(item["values"][0])
        return {}

    def cells(self):
        return {
            d["range"].split("!")[1]: d["values"][0][0] for _, data in self.updates for d in data
        }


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
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    plan = im.handle(ctx())
    assert plan.outcome == "recorded" and plan.chat_row == 1 and plan.movement_row == 2
    assert fake.inventory[1] == [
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
        "",
        "",
        "NEW",
    ]
    assert plan.cells["A2"] == UPDATE_ID and plan.cells["N2"] == "NEW"
    assert plan.cells["K2"] == 3.0


def test_dry_run_computes_the_row_but_writes_nothing(fake):
    im.claim(IntakeMeta(text=MESSAGE, update_id=UPDATE_ID, message_id=MESSAGE_ID))
    fake.updates.clear()
    plan = im.handle(ctx(dry_run=True))
    assert plan.cells["I2"] == "Gary Teh" and plan.outcome == "recorded"
    assert fake.updates == []


def test_handle_without_an_intake_row_does_nothing(fake):
    assert im.handle(ctx(intake=None)).outcome == "skipped: no intake row to complete"
    assert fake.updates == []


def test_handle_reports_a_missing_telegram_chat_logs_row(fake, monkeypatch):
    monkeypatch.setattr(im, "_chat_row_for", lambda message_id: (0, None))
    assert im.handle(ctx()).outcome == "skipped: Telegram Chat Logs row not found"


def test_handle_skips_a_row_that_is_not_an_inventory_movement(fake):
    fake.chat = [chat_row(contribution="[SALES EVENT]\n- QR Code: X")]
    assert im.handle(ctx()).outcome == "skipped: not an [INVENTORY MOVEMENT] row"


def test_handle_skips_a_row_whose_contribution_cell_is_not_text(fake):
    row = chat_row()
    row[6] = 1234
    fake.chat = [row]
    assert im.handle(ctx()).outcome == "skipped: not an [INVENTORY MOVEMENT] row"


def test_handle_records_a_parse_error_as_the_outcome(fake):
    fake.chat = [chat_row(contribution="[INVENTORY MOVEMENT]\n- Manager Name: Kirsten")]
    plan = im.handle(ctx())
    assert plan.outcome == "skipped: Invalid report format: Missing required fields"
    assert fake.updates == []


def test_handle_fails_loudly_when_the_claim_row_vanished(fake):
    assert im.handle(ctx()).outcome == "skipped: claim row vanished"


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
