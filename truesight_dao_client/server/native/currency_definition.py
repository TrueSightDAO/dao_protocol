#!/usr/bin/env python3
"""[KAN-315] [CURRENCY DEFINITION EVENT] handled natively in Edgar.

Python port of ``processCurrencyDefinitionsFromTelegramChatLogs`` in tokenomics
``google_app_scripts/1N6o00N9VtRK_L3e0NQXEsmC6QME1KObZdmdbJgo0Tbgj_7P-ElNL5THn/
process_currency_definitions_telegram_logs.js`` (620 lines).

Per Telegram Chat Logs row tagged [CURRENCY DEFINITION EVENT] the Apps Script:
status gate (col J blank / 'Pending' / 'NEW') -> parse -> require Currency and a
My Digital Signature -> validate the signature is an ACTIVE row on Contributors
Digital Signatures -> infer Serializable from the SKU's real stock when a SKU
Product ID is supplied -> skip a name that already exists on Currencies -> append
a 22-column row A:V -> write 'Successfully Completed' into chat-log col J -> sort
the Currencies tab A->Z.

Cron coexistence -- the claim is the intake row's status
========================================================
The Apps Script's only gate is col J: ``status !== '' && status !== 'Pending' &&
status !== 'NEW' -> skip``. A claim runs BEFORE the intake row exists, so it cannot
flip that cell; instead the spec declares ``intake_status = 'EDGAR CLAIMED'`` and the
submit route writes that value into col J as it appends the row (KAN-315, the col J
twin of KAN-288's col R marker). :func:`claim` only decides whether to claim.
:func:`release` puts 'Pending' back, but only while the cell still reads our claim, so
a row already resolved ('Successfully Completed') is never re-exposed.

Sheets touched
==============
Ops 1qbZZ... -> Telegram Chat Logs (read + col J); Main Ledger 1GE7P... ->
Currencies (append), Agroverse SKUs (read), Contributors Digital Signatures (read).

Deliberate differences from Apps Script
=======================================
* The Apps Script re-derives the reporter from the signature text; Edgar has ALREADY
  verified the signer against an ACTIVE key (KAN-311), so :func:`handle` trusts
  ``ctx.submitter`` and falls back to the signature lookup only when it is absent.
* Every case Apps Script skips (no Currency, no signature, inactive signer, name
  already on Currencies) raises ``NotApplicable``: the runner releases the claim and
  the row is left 'Pending' exactly as the cron leaves it.
* An insert failure RAISES so the runner releases the claim, instead of logging and
  skipping the row the way ``insertCurrencyDefinitionRecord`` returns false.
* A text value Sheets would read as a formula is written as text.
* The A->Z sort reuses ``asset_receipt.sort_currencies`` (grid ``sortRange``, so the
  col B price formulas move with their rows) and is best-effort, as in Apps Script.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from ..config import get_settings
from ..sheets import base as sheets
from . import asset_receipt
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.currency_definition")

FLOW = "currency_definition"
TAG = "[CURRENCY DEFINITION EVENT]"
GAS_ACTION = "processCurrencyDefinitionsFromTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CURRENCIES_TAB = "Currencies"
SKUS_TAB = "Agroverse SKUs"
SIGNATURES_TAB = "Contributors Digital Signatures"

CL_UPDATE_ID = 0  # A
CL_MESSAGE_ID = 3  # D
CL_MESSAGE = 6  # G
CL_STATUS = 9  # J
SKU_PRODUCT_ID_COL = 0  # A
SKU_STORE_INVENTORY_COL = 8  # I
SIG_NAME_COL = 0  # A
SIG_STATUS_COL = 3  # D
SIG_VALUE_COL = 4  # E

STATUS_BLANK = ""
STATUS_PENDING = "Pending"
STATUS_NEW = "NEW"
STATUS_DONE = "Successfully Completed"
STATUS_CLAIMED = "EDGAR CLAIMED"
OPEN_STATUSES = (STATUS_BLANK, STATUS_PENDING, STATUS_NEW)


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""


def _s(value: object) -> str:
    return str(value if value is not None else "").strip()


def _text(value: object) -> object:
    """A string Sheets would read as a formula is written as text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _js_float(raw: object) -> float:
    """JS ``parseFloat(...) || 0``: the longest leading decimal, 0.0 when NaN."""
    m = re.match(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)", _s(raw))
    return float(m.group(1)) if m else 0.0


# --------------------------------------------------------------------------- parsing

_TEXT_FIELDS = (
    ("currency", r"- Currency:[ \t]*([^\n]*)"),
    ("serializable", r"- Serializable:[ \t]*([^\n]*)"),
    ("product_image", r"- Product Image:[ \t]*([^\n]*)"),
    ("landing_page", r"- Landing Page:[ \t]*([^\n]*)"),
    ("ledger", r"- Ledger:[ \t]*([^\n]*)"),
    ("farm_name", r"- Farm Name:[ \t]*([^\n]*)"),
    ("state", r"- State:[ \t]*([^\n]*)"),
    ("country", r"- Country:[ \t]*([^\n]*)"),
    ("year", r"- Year:[ \t]*([^\n]*)"),
    ("sku_product_id", r"- SKU Product ID:[ \t]*([^\n]*)"),
    ("raw_request_text", r"- Raw Request Text:[ \t]*([^\n]*)"),
    ("composition_json_url", r"- Composition JSON:[ \t]*([^\n]*)"),
    ("inventory_type", r"- Inventory Type:[ \t]*([^\n]*)"),
    ("sale_type", r"- Sale Type:[ \t]*([^\n]*)"),
    ("gtin", r"- GTIN:[ \t]*([^\n]*)"),
    ("hs_code", r"- HS Code:[ \t]*([^\n]*)"),
    ("source_documents", r"- Source Documents:[ \t]*([^\n]*)"),
    ("fda_product_code", r"- FDA Product Code:[ \t]*([^\n]*)"),
)

_NUM_FIELDS = (
    ("price_in_usd", r"- Price in USD:[ \t]*\$?([0-9,]*\.?[0-9]+)"),
    ("unit_weight_grams", r"- Unit Weight \(grams\):[ \t]*([0-9,]*\.?[0-9]+)"),
    ("unit_weight_ounces", r"- Unit Weight \(ounces\):[ \t]*([0-9,]*\.?[0-9]+)"),
    ("tree_charge", r"- Tree Charge:[ \t]*([0-9,]*\.?[0-9]+)"),
)

_SIG = re.compile(r"My Digital Signature:\s*([\s\S]*?)(?:\n\s*Request Transaction ID:|$)", re.I)
_REQ_ID = re.compile(r"Request Transaction ID:\s*([^\n]+)", re.I)


@dataclass
class Details:
    """``parseCurrencyDefinitionMessage``'s object; every field is optional."""

    currency: str | None = None
    price_in_usd: float | None = None
    serializable: str | None = None
    product_image: str | None = None
    landing_page: str | None = None
    ledger: str | None = None
    farm_name: str | None = None
    state: str | None = None
    country: str | None = None
    year: str | None = None
    unit_weight_grams: float | None = None
    unit_weight_ounces: float | None = None
    sku_product_id: str | None = None
    raw_request_text: str | None = None
    composition_json_url: str | None = None
    inventory_type: str | None = None
    sale_type: str | None = None
    gtin: str | None = None
    hs_code: str | None = None
    source_documents: str | None = None
    tree_charge: float | None = None
    fda_product_code: str | None = None
    digital_signature: str | None = None
    request_transaction_id: str | None = None


def parse(message: str | None) -> Details:
    """Same regexes and same precedence as the Apps Script parser."""
    text = message or ""
    out = Details()
    for name, pattern in _TEXT_FIELDS:
        found = re.search(pattern, text, re.I)
        if found:
            value = found.group(1).strip()
            setattr(out, name, value.upper() if name == "serializable" else value)
    for name, pattern in _NUM_FIELDS:
        found = re.search(pattern, text, re.I)
        if found:
            setattr(out, name, float(found.group(1).replace(",", "")))
    sig = _SIG.search(text)
    if sig:
        out.digital_signature = sig.group(1).strip()
    req = _REQ_ID.search(text)
    if req:
        out.request_transaction_id = req.group(1).strip()
    return out


def dedupe_key(text: str) -> str:
    """Stable non-PII id for the shadow log: the signed Request Transaction ID."""
    req = _REQ_ID.search(text or "")
    return req.group(1).strip() if req else ""


# --------------------------------------------------------------------------- lookups


def find_contributor_by_signature(signature: str | None) -> str | None:
    """``findContributorByDigitalSignature``: the FIRST owner of this key, if ACTIVE."""
    want = _s(signature)
    if not want:
        return None
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SIGNATURES_TAB)}!A2:E") or []
    for row in rows:
        if _s(_cell(row, SIG_VALUE_COL)) == want:
            if _s(_cell(row, SIG_STATUS_COL)).upper() == "ACTIVE":
                return _s(_cell(row, SIG_NAME_COL))
            return None
    return None


def resolve_serializable_from_sku_stock(sku_product_id: str | None) -> bool | None:
    """``resolveSerializableFromSkuStock_``: real stock decides QR-readiness; None = unknown."""
    want = _s(sku_product_id)
    if not want:
        return None
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SKUS_TAB)}!A2:I") or []
    for row in rows:
        if _s(_cell(row, SKU_PRODUCT_ID_COL)) != want:
            continue
        return _js_float(_cell(row, SKU_STORE_INVENTORY_COL)) > 0
    return None


def currency_definition_record_exists(currency_name: str | None) -> bool:
    """``currencyDefinitionRecordExists``: Currencies col A, trimmed lowercase, rows 2+."""
    want = _s(currency_name).lower()
    if not want:
        return False
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CURRENCIES_TAB)}!A2:A") or []
    return any(_s(_cell(row, 0)).lower() == want for row in rows)


def currency_row(details: Details) -> list:
    """``insertCurrencyDefinitionRecord``'s newRow -- cols A:V in that exact order.

    ``details.x || ''`` in the Apps Script is represented by ``or ""`` here, so a
    zero price or a missing field lands blank exactly as it does there.
    """
    return [
        details.currency or "",
        details.price_in_usd or "",
        details.serializable or "TRUE",
        details.product_image or "",
        details.landing_page or "",
        details.ledger or "",
        details.farm_name or "",
        details.state or "",
        details.country or "",
        details.year or "",
        details.unit_weight_grams or "",
        details.unit_weight_ounces or "",
        details.sku_product_id or "",
        details.raw_request_text or "",
        details.composition_json_url or "",
        details.inventory_type or "",
        details.sale_type or "",
        details.gtin or "",
        details.hs_code or "",
        details.source_documents or "",
        details.tree_charge or "",
        details.fda_product_code or "",
    ]


def insert_currency_definition_record(details: Details) -> None:
    """Append the row. A failure RAISES so the runner releases the claim."""
    row = [_text(value) for value in currency_row(details)]
    sheets.append_row_raw(
        MAIN_LEDGER_ID,
        f"{_q(CURRENCIES_TAB)}!A:V",
        row,
        key_path=get_settings().google_sa_json_ledger,
    )


def sort_currencies_az() -> bool:
    """``sortCurrenciesAZ`` (:311) -- best-effort; never raises."""
    try:
        asset_receipt.sort_currencies()
        return True
    except Exception:
        logger.warning("currency_definition: Currencies sort failed (best-effort)", exc_info=True)
        return False


# --------------------------------------------------------------------------- chat log


def _chat_log_row_for(update_id: str) -> int | None:
    """1-based Telegram Chat Logs row whose col A is ``update_id``, or None."""
    want = _s(update_id)
    if not want:
        return None
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A2:A") or []
    for offset in range(len(rows) - 1, -1, -1):
        if _s(_cell(rows[offset], 0)) == want:
            return offset + 2
    return None


def _chat_status(row: int) -> str:
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!J{row}") or []
    return _s(rows[0][0]) if rows and rows[0] else ""


def _set_chat_status(row: int, status: str) -> None:
    sheets.batch_update(
        OPS_SHEET_ID, [{"range": f"{_q(CHAT_LOGS_TAB)}!J{row}", "values": [[status]]}]
    )


def claim(meta: IntakeMeta) -> None:
    """Decide the claim; the route then writes ``intake_status`` into col J.

    Nothing is written here -- the intake row does not exist yet. A message without a
    Currency is left to Apps Script (which skips it too).
    """
    if not parse(meta.text).currency:
        raise NotApplicable("no Currency field; Apps Script skips it too")


def release(meta: IntakeMeta) -> None:
    """Undo OUR claim only ('EDGAR CLAIMED' -> 'Pending'); idempotent, never un-resolves."""
    row = _chat_log_row_for(meta.update_id)
    if row is None:
        logger.warning("currency_definition: no chat row to release for %s", meta.update_id)
        return
    if _chat_status(row) != STATUS_CLAIMED:
        return
    _set_chat_status(row, STATUS_PENDING)


def open_claims() -> list[str]:
    """KAN-312: update ids whose chat row is still exactly EDGAR CLAIMED."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A2:J") or []
    return [
        _s(_cell(row, CL_UPDATE_ID))
        for row in rows
        if _s(_cell(row, CL_STATUS)) == STATUS_CLAIMED and _s(_cell(row, CL_UPDATE_ID))
    ]


# --------------------------------------------------------------------------- handler


@dataclass
class Plan:
    outcome: str = "SKIPPED"
    currency: str = ""
    reporter: str = ""
    serializable: str = ""
    reason: str = ""
    chat_row: int | None = None
    values: list = field(default_factory=list)


def handle(ctx: NativeContext) -> Plan:
    details = parse(ctx.text)
    plan = Plan(currency=details.currency or "")
    if not details.currency:
        raise NotApplicable("could not parse the Currency field")
    if not details.digital_signature:
        raise NotApplicable("no My Digital Signature in the message")
    # KAN-311: the message text is attacker controlled; the signature-VERIFIED signer
    # is the authority. The signature lookup is only the fallback for a bare context.
    reporter = _s(getattr(ctx.submitter, "name", "")) or find_contributor_by_signature(
        details.digital_signature
    )
    if not reporter:
        raise NotApplicable("signature is not an ACTIVE contributor")
    plan.reporter = reporter
    if details.sku_product_id and details.serializable != "FALSE":
        inferred = resolve_serializable_from_sku_stock(details.sku_product_id)
        if inferred is not None:
            details.serializable = "TRUE" if inferred else "FALSE"
    plan.serializable = details.serializable or "TRUE"
    if currency_definition_record_exists(details.currency):
        raise NotApplicable(f'Currency "{details.currency}" already exists')
    plan.values = currency_row(details)
    if ctx.dry_run:
        plan.outcome = "WOULD_INSERT"
        return plan
    if ctx.intake is None:
        raise RuntimeError("currency_definition: no intake meta -- nothing claimed to complete")
    chat_row = _chat_log_row_for(ctx.intake.update_id)
    if chat_row is None:
        raise RuntimeError(f"currency_definition: intake row {ctx.intake.update_id} not found")
    if _chat_status(chat_row) != STATUS_CLAIMED:
        raise RuntimeError(f"currency_definition: chat row {chat_row} is not claimed")
    insert_currency_definition_record(details)
    _set_chat_status(chat_row, STATUS_DONE)
    plan.outcome = "PROCESSED"
    plan.chat_row = chat_row
    sort_currencies_az()
    return plan


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
        intake_status=STATUS_CLAIMED,
    )
)
