#!/usr/bin/env python3
"""[KAN-316] [BATCH QR CODE REQUEST] handled natively in Edgar.

Python port of ``processQRCodeGenerationTelegramLogs`` in tokenomics
``google_app_scripts/1N6o00N9VtRK_L3e0NQXEsmC6QME1KObZdmdbJgo0Tbgj_7P-ElNL5THn/
process_qr_code_generation_telegram_logs.js``.

Per Telegram Chat Logs row tagged [BATCH QR CODE REQUEST] the Apps Script:

Cron coexistence -- the claim lives on QR Code Generation, not col J
====================================================================
``processQRCodeGenerationTelegramLogs`` never reads Telegram Chat Logs col J: its only
gates are the col-A watermark and "message id already present on QR Code Generation col
D". A claim therefore has to occupy that dedupe key, so :func:`claim` appends the QR
Code Generation row carrying Status ``EDGAR CLAIMED`` BEFORE the intake row exists (the
contributor_add pattern, KAN-314). :func:`handle` fills A:O of that same row in ONE
batch_update and never appends a second row; any other pre-existing col D row is
``NotApplicable``. :func:`release` blanks A:O while the row still says CLAIMED, handing
the event back to Apps Script unchanged.

Cron coexistence -- the claim lives on QR Code Generation, not col J
====================================================================
``processQRCodeGenerationTelegramLogs`` never reads Telegram Chat Logs col J: its only
gates are the col-A watermark and "message id already present on QR Code Generation col
D". A claim therefore has to occupy that dedupe key, so :func:`claim` appends the QR
Code Generation row carrying Status ``EDGAR CLAIMED`` BEFORE the intake row exists (the
contributor_add pattern, KAN-314). :func:`handle` fills A:O of that same row in ONE
batch_update and never appends a second row; any other pre-existing col D row is
``NotApplicable``. :func:`release` blanks A:O while the row still says CLAIMED, handing
the event back to Apps Script unchanged.

The native audit row doubles as the GAS suppression guard: Apps Script skips any
message id already on QR Code Generation col D, so once Edgar has written the row
the cron will not re-process it.

Cron coexistence -- the claim lives on QR Code Generation, not col J
====================================================================
``processQRCodeGenerationTelegramLogs`` never reads Telegram Chat Logs col J: its only
gates are the col-A watermark and "message id already present on QR Code Generation col
D". A claim therefore has to occupy that dedupe key, so :func:`claim` appends the QR
Code Generation row carrying Status ``EDGAR CLAIMED`` BEFORE the intake row exists (the
contributor_add pattern, KAN-314). :func:`handle` fills A:O of that same row in ONE
batch_update and never appends a second row; any other pre-existing col D row is
``NotApplicable``. :func:`release` blanks A:O while the row still says CLAIMED, handing
the event back to Apps Script unchanged.

Left on GAS (deliberately NOT ported)
=====================================
* ``sendQRCodeGenerationNotification`` (:240) -- the Telegram chat message. Edgar
  has no Telegram bot token, so the notification is skipped; the ledger row and
  the requester email are the record of what happened.
* ``applyQrGenerationGithubProcessed_`` / ``syncProcessingQRCodeGenerationFromGitHub``
  -- the PROCESSING heal loop that reads GitHub commit metadata.

Everything else, including the PNG pipeline trigger and the requester email, IS
ported (see :func:`trigger_batch_github_webhook` and
:func:`send_email_notification`).

Deliberate differences from Apps Script
=======================================
* The reporter comes from the signature-VERIFIED submitter when Edgar has one
  (KAN-311); the signature lookup is only the fallback, because message text is
  attacker controlled.
* A missing currency, a bad ledger or a QR-creation failure marks L=FAILED and
  returns -- the audit row is terminal, exactly as the cron leaves it -- instead
  of an unhandled throw.
* Text Sheets would read as a formula is written as text.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import string
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import requests

from ..config import get_settings
from ..sheets import base as sheets
from ..services import order_notification
from . import currency_definition as cd
from . import donation_mint
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.batch_qr")

FLOW = "batch_qr"
TAG = "[BATCH QR CODE REQUEST]"
GAS_ACTION = "processQRCodeGenerationTelegramLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
QR_GEN_TAB = "QR Code Generation"
QR_CODES_TAB = "Agroverse QR codes"
CURRENCIES_TAB = "Currencies"
SIGNATURES_TAB = "Contributors Digital Signatures"
SHIPMENT_LEDGER_LISTING_TAB = "Shipment Ledger Listing"

# Apps Script constants (:32-:41)
GITHUB_DISPATCH_REPO = "TrueSightDAO/tokenomics"
ZIP_FILE_DOWNLOAD_BASE_URL = (
    "https://raw.githubusercontent.com/TrueSightDAO/lineage-assets/main/batch_files/"
)
DISPATCH_EVENT_TYPE = "qr-code-batch-generation"
GITHUB_PAT_ENV = "DAO_PROTOCOL_GITHUB_PAT"
DEFAULT_GITHUB_ACTOR_TIMEOUT_S = 30.0

# America/Bahia is the script timezone the QR value date is formatted in.
QR_TZ = ZoneInfo("America/Bahia")

# Telegram Chat Logs read window (Apps Script TELEGRAM_LOG_READ_LAST_COL = 18)
CL_UPDATE_ID = 0  # A
CL_CHATROOM_ID = 1  # B
CL_CHATROOM_NAME = 2  # C
CL_MESSAGE_ID = 3  # D
CL_MESSAGE = 6  # G
CL_CLAIM_STATUS = 9  # J  (unused since KAN-316 r2: the claim lives on QR Code Generation)

# QR Code Generation cols A:O. Col D (message id) is the dedupe key Apps Script reads;
# col L carries our claim / the processing status.
QR_GEN_WIDTH = 15
QR_GEN_UPDATE_ID = 0  # A
QR_GEN_MESSAGE_ID = 3  # D
QR_GEN_STATUS = 11  # L
CL_STATUS_DATE = 11  # L
CL_SIGNATURE_VER = 15  # P

# Contributors Digital Signatures (rows 2+, cols A:F; email lives in col F)
SIG_NAME_COL = 0  # A
SIG_STATUS_COL = 3  # D
SIG_VALUE_COL = 4  # E
SIG_EMAIL_COL = 5  # F

# Currencies (findCurrencyInAgroverse reads A:J)
CUR_NAME_COL = 0  # A
CUR_SERIALIZABLE_COL = 2  # C
CUR_PRODUCT_IMAGE_COL = 3  # D
CUR_LANDING_PAGE_COL = 4  # E
CUR_LEDGER_COL = 5  # F
CUR_FARM_NAME_COL = 6  # G
CUR_STATE_COL = 7  # H
CUR_COUNTRY_COL = 8  # I
CUR_YEAR_COL = 9  # J

SIG_VERIFIED_TOKEN = "success"
STATUS_PENDING = "PENDING"
STATUS_PROCESSING = "PROCESSING"
STATUS_FAILED = "FAILED"
STATUS_SIG_FAILED = "NOT PROCESSED \u2014 sig verify failed"
STATUS_CLAIMED = "EDGAR CLAIMED"
STATUS_OPEN_FALLBACK = "Pending"

DEFAULT_FROM = "TrueSight DAO <admin+edgar@truesight.me>"
EMAIL_SUBJECT = "QR Code Generation Complete - TrueSight DAO"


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


def _js_int(raw: object) -> int:
    """JS ``parseInt(...)``: the first integer, 0 when absent."""
    m = re.search(r"-?\d+", _s(raw).replace(",", ""))
    return int(m.group(0)) if m else 0


def is_signature_verification_success(cell: object) -> bool:
    """``isTelegramSignatureVerificationSuccess_`` -- col P, trimmed, 'success'."""
    return _s(cell).lower() == SIG_VERIFIED_TOKEN


def sig_failure_notes(raw_verification: object) -> str:
    """``buildSigFailureProcessingNotes_`` -- the QR Code Generation col N note."""
    v = _s(raw_verification) or "(blank)"
    return (
        "Not processed: digital signature verification did not succeed on ingest "
        f"(Telegram Chat Logs column P = {v}). No QR rows created in Agroverse."
    )


# --------------------------------------------------------------------------- parsing

_TEXT_FIELDS = (
    ("currency", r"-?\s*Currency:[ \t]*([^\n]*)"),
    ("expected_zip_file", r"-?\s*Expected Zip File:[ \t]*([^\n]*)"),
    ("download_location", r"-?\s*Download Location:[ \t]*([^\n]*)"),
    ("manager_name", r"-?\s*Manager Name:[ \t]*([^\n]*)"),
    ("timestamp", r"-?\s*Timestamp:[ \t]*([^\n]*)"),
)

_QUANTITY = re.compile(r"-?\s*Quantity:[ \t]*([^\n]*)")
_SIG = re.compile(r"My Digital Signature:\s*([\s\S]*?)(?:\n\s*Request Transaction ID:|$)", re.I)
_REQ_ID = re.compile(r"Request Transaction ID:\s*([^\n]+)", re.I)


@dataclass
class Details:
    """``extractCurrencyName`` / ``extractQuantity`` / ... collected in one pass."""

    currency: str = "Unknown"
    quantity: int = 0
    expected_zip_file: str | None = None
    download_location: str | None = None
    manager_name: str | None = None
    timestamp: str | None = None
    digital_signature: str | None = None
    request_transaction_id: str | None = None


def parse(message: str | None) -> Details:
    """The ``extract*`` helpers, with their own 'Unknown' / 'N/A' / 0 defaults."""
    text = message or ""
    out = Details()
    for name, pattern in _TEXT_FIELDS:
        found = re.search(pattern, text, re.I | re.M)
        if found:
            setattr(out, name, found.group(1).strip())
    qty = _QUANTITY.search(text)
    if qty:
        out.quantity = _js_int(qty.group(1))
    sig = _SIG.search(text)
    if sig:
        out.digital_signature = sig.group(1).strip()
    req = _REQ_ID.search(text)
    if req:
        out.request_transaction_id = req.group(1).strip()
    out.currency = out.currency or "Unknown"
    out.expected_zip_file = out.expected_zip_file or "N/A"
    out.download_location = out.download_location or "N/A"
    out.manager_name = out.manager_name or ""
    return out


def dedupe_key(text: str) -> str:
    """Stable non-PII id for the shadow log: the signed Request Transaction ID."""
    req = _REQ_ID.search(text or "")
    return req.group(1).strip() if req else ""


# --------------------------------------------------------------------------- lookups


def find_contributor_by_signature(signature: str | None) -> str | None:
    """The owner of this key on Contributors Digital Signatures.

    Apps Script walks every row and keeps the last col E match (status ignored).
    Here an ACTIVE row wins; the last match is the fallback.
    """
    want = _s(signature)
    if not want:
        return None
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SIGNATURES_TAB)}!A2:E") or []
    name: str | None = None
    fallback: str | None = None
    for row in rows:
        if _s(_cell(row, SIG_VALUE_COL)) != want:
            continue
        owner = _s(_cell(row, SIG_NAME_COL)) or None
        fallback = owner
        if _s(_cell(row, SIG_STATUS_COL)).upper() == "ACTIVE":
            name = owner
    return name or fallback


def contributor_email_for_signature(signature: str | None) -> str | None:
    """``getContributorEmailFromSignature`` (:1286) -- col E match -> col F email."""
    want = _s(signature)
    if not want:
        return None
    try:
        rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SIGNATURES_TAB)}!E2:F") or []
    except Exception:  # noqa: BLE001 - Apps Script logs and returns null
        logger.warning("batch_qr: contributor email lookup failed", exc_info=True)
        return None
    for row in rows:
        if _s(_cell(row, 0)) == want:
            email = _s(_cell(row, 1))
            if email:
                return email
    return None


def find_existing_qr_generation_row(message_id: str | None) -> int | None:
    """``findExistingQRCodeGenerationRow``: 1-based row whose col D is message_id."""
    want = _s(message_id)
    if not want:
        return None
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(QR_GEN_TAB)}!D2:D") or []
    for offset in range(len(rows) - 1, -1, -1):
        if _s(_cell(rows[offset], 0)) == want:
            return offset + 2
    return None


def chat_log_row(update_id: str | None) -> tuple | None:
    """(1-based row, values A:S) for the Telegram Chat Logs row of this update id."""
    want = _s(update_id)
    if not want:
        return None
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A2:S") or []
    for offset in range(len(rows) - 1, -1, -1):
        if _s(_cell(rows[offset], CL_UPDATE_ID)) == want:
            return offset + 2, rows[offset]
    return None


def get_telegram_submission_text_by_message_id(message_id: str | None) -> str:
    """``getTelegramSubmissionTextByMessageId_`` (:940) -- chat logs col D -> col G."""
    want = _s(message_id)
    if not want:
        return ""
    try:
        rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!D2:G") or []
    except Exception:  # noqa: BLE001 - Apps Script logs and returns ''
        logger.warning("batch_qr: submission-text lookup failed", exc_info=True)
        return ""
    for row in rows:
        if _s(_cell(row, 0)) == want:
            return _s(_cell(row, 3))
    return ""


# --------------------------------------------------------------------------- ledger guard


def extract_ledger_id(url: object) -> str:
    """``extractLedgerId_`` (:759) -- upper-cased ledger id, '' when underivable."""
    s = _s(url)
    if not s:
        return ""
    for pattern, prefix in (
        (r"/shipments/([A-Za-z0-9_-]+)", ""),
        (r"/agl([0-9]+)", "AGL"),
        (r"/sunmint/([A-Za-z0-9_-]+)", ""),
    ):
        m = re.search(pattern, s, re.I)
        if m:
            return (prefix + m.group(1)).upper()
    tail = re.sub(r"[?#].*$", "", s)
    tail = re.sub(r"/+$", "", tail).split("/")[-1]
    return tail.upper() if tail else ""


def canonical_ledger_url(ledger_url: object) -> str:
    """``canonicalLedgerUrl_`` (:837) -- agroverse.shop/aglN form, else the input."""
    raw = _s(ledger_url)
    if not raw:
        return ""
    if re.match(r"^https?://", raw, re.I) and not re.match(
        r"^https?://(www\.)?agroverse\.shop(/|$)", raw, re.I
    ):
        return raw  # foreign host -- never rewrite someone else's URL
    stripped = re.sub(r"[?#].*$", "", raw)
    m = re.search(r"(?:/shipments)?/agl([0-9]+)(?:/index\.html)?/?$", stripped, re.I)
    if not m:
        return raw
    return "https://agroverse.shop/agl" + m.group(1)


def build_valid_ledger_listing() -> dict | None:
    """``buildValidLedgerListing_`` (:855) -- id -> canonical col L URL.

    Returns None (guard disabled) when the reference tab cannot be read, which is
    the Apps Script's own deliberately fail-open semantics.
    """
    listing: dict = {}
    try:
        rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SHIPMENT_LEDGER_LISTING_TAB)}!L2:L")
    except Exception:  # noqa: BLE001 - guard disabled, as in Apps Script
        logger.warning(
            "batch_qr: Shipment Ledger Listing tab unreadable - ledger guard disabled",
            exc_info=True,
        )
        return None
    if rows is None:
        logger.warning(
            "batch_qr: tab %r not found - ledger guard disabled", SHIPMENT_LEDGER_LISTING_TAB
        )
        return None
    for row in rows:
        raw = _s(_cell(row, 0))
        if not raw:
            continue
        ledger_id = extract_ledger_id(raw)
        if ledger_id:
            listing[ledger_id] = canonical_ledger_url(raw)
    return listing


def canonical_ledger_url_from_listing(ledger_url: object, listing: dict | None) -> str:
    """``canonicalLedgerUrlFromListing_`` (:886)."""
    ledger_id = extract_ledger_id(ledger_url)
    if not ledger_id or not listing:
        return ""
    return listing.get(ledger_id, "")


def validate_ledger_url(
    ledger_url: object, valid_ids: dict | None, listing: dict | None
) -> str | None:
    """``validateLedgerUrl_`` (:794) -- None when valid, else the GAS reason string."""
    if valid_ids is None:
        return None  # guard disabled
    raw = _s(ledger_url)
    if not raw:
        return "it is blank"
    ledger_id = extract_ledger_id(raw)
    if not ledger_id:
        return 'cannot parse a ledger id from "' + raw + '"'
    if ledger_id not in valid_ids:
        return (
            '"'
            + raw
            + '" resolves to ledger "'
            + ledger_id
            + '", which is not listed in '
            + SHIPMENT_LEDGER_LISTING_TAB
            + " col L"
        )
    canonical = canonical_ledger_url_from_listing(raw, listing)
    if canonical and canonical != raw:
        return (
            '"'
            + raw
            + '" resolves to ledger "'
            + ledger_id
            + '" but is not the canonical '
            + SHIPMENT_LEDGER_LISTING_TAB
            + ' col L URL ("'
            + canonical
            + '"). '
            "Agroverse QR codes col C must equal col L exactly (KAN-208)."
        )
    return None


# --------------------------------------------------------------------------- currency


def find_currency_in_agroverse(currency_name: str | None) -> dict | None:
    """``findCurrencyInAgroverse`` (:905) -- a Serializable TRUE Currencies row.

    Col C must read true/TRUE/True; a non-serializable currency cannot carry QR
    codes, so it is treated as absent.
    """
    want = _s(currency_name).lower()
    if not want:
        return None
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CURRENCIES_TAB)}!A2:J") or []
    for row in rows:
        name = _s(_cell(row, CUR_NAME_COL))
        serializable = _cell(row, CUR_SERIALIZABLE_COL)
        is_serializable = serializable is True or _s(serializable).lower() == "true"
        if name and is_serializable and name.lower() == want:
            return {
                "product_name": name,
                "product_image": _s(_cell(row, CUR_PRODUCT_IMAGE_COL)),
                "landing_page": _s(_cell(row, CUR_LANDING_PAGE_COL)),
                "ledger": _s(_cell(row, CUR_LEDGER_COL)),
                "farm_name": _s(_cell(row, CUR_FARM_NAME_COL)),
                "state": _s(_cell(row, CUR_STATE_COL)),
                "country": _s(_cell(row, CUR_COUNTRY_COL)),
                "year": _s(_cell(row, CUR_YEAR_COL)),
            }
    return None


def auto_define_currency_if_missing(request_text: str | None, currency_name: str | None) -> bool:
    """``autoDefineCurrencyIfMissing_`` (:982) -- PR4 QR self-serve currency.

    Writes a QR-ready Currencies row from the request's inline define-fields, but
    only when the request carries Currency + Serializable=TRUE + Landing Page,
    Ledger, Farm Name, State, Country, Year. Never touches an existing row.
    The parse / serializable inference / insert / sort are
    :mod:`currency_definition`'s own helpers (KAN-315) -- single source of truth.
    """
    if not request_text or not currency_name:
        return False
    try:
        if cd.currency_definition_record_exists(currency_name):
            return False  # already a row -- never overwrite
        details = cd.parse(str(request_text))
        details.currency = currency_name  # trust the QR-request name over the re-parse
        if details.sku_product_id and details.serializable != "FALSE":
            inferred = cd.resolve_serializable_from_sku_stock(details.sku_product_id)
            if inferred is not None:
                details.serializable = "TRUE" if inferred else "FALSE"
        serializable = (details.serializable or "TRUE").upper() == "TRUE"
        required = (
            details.landing_page,
            details.ledger,
            details.farm_name,
            details.state,
            details.country,
            details.year,
        )
        if not serializable or any(not value for value in required):
            logger.info(
                "batch_qr: autoDefineCurrencyIfMissing_ %r missing QR-ready fields "
                "- not auto-defining",
                currency_name,
            )
            return False
        cd.insert_currency_definition_record(details)
        cd.sort_currencies_az()
        logger.info("batch_qr: auto-defined QR-ready Currencies row for %r", currency_name)
        return True
    except Exception:  # noqa: BLE001 - Apps Script logs and returns false
        logger.warning("batch_qr: autoDefineCurrencyIfMissing_ failed", exc_info=True)
        return False


# --------------------------------------------------------------------------- QR values


def qr_date_str() -> str:
    """``Utilities.formatDate(new Date(), Session.getScriptTimeZone(), 'yyyyMMdd')``."""
    return datetime.now(QR_TZ).strftime("%Y%m%d")


def qr_year_prefix(year: str | None) -> str:
    """``year || today.getFullYear().toString()``."""
    return _s(year) or datetime.now(QR_TZ).strftime("%Y")


def agroverse_qr_codes() -> list:
    """Agroverse QR codes col A, rows 2+, non-empty, in sheet order."""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(QR_CODES_TAB)}!A2:A") or []
    return [_s(_cell(r, 0)) for r in rows if _s(_cell(r, 0))]


def find_last_non_empty_row_in_column_a() -> int:
    """``findLastNonEmptyRowInColumnA`` (:1074) -- 1 when there is no data row."""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(QR_CODES_TAB)}!A2:A") or []
    for index in range(len(rows) - 1, -1, -1):
        if _s(_cell(rows[index], 0)):
            return index + 2
    return 1


def find_next_running_number(year_prefix: str, date_str: str) -> int:
    """``findNextRunningNumber`` (:1048) -- 1 + max n for THIS prefix + date."""
    pattern = re.compile("^" + re.escape(year_prefix) + "_" + re.escape(date_str) + r"_(\d+)$")
    max_number = 0
    for code in agroverse_qr_codes():
        m = pattern.match(code)
        if m:
            max_number = max(max_number, int(m.group(1)))
    return max_number + 1


def generate_qr_code_values(year: str | None, date_str: str, quantity: int) -> list:
    """``generateQRCodeValue`` (:1036) applied ``quantity`` times.

    ``<currencyData.year>_<today yyyyMMdd in America/Bahia>_<n>`` where n is 1 +
    the highest running number already on Agroverse QR codes col A for that exact
    prefix and date -- never a continuation of some other batch's numbering.
    """
    prefix = qr_year_prefix(year)
    start = find_next_running_number(prefix, date_str)
    return [f"{prefix}_{date_str}_{start + i}" for i in range(quantity)]


def generate_batch_id() -> str:
    """``generateBatchId`` (:1128) -- BATCH_<yyyyMMdd_HHmmss>_<6 upper alnum>."""
    timestamp = datetime.now(QR_TZ).strftime("%Y%m%d_%H%M%S")
    random_id = "".join(random.choice(string.ascii_uppercase + string.digits) for _ in range(6))
    return f"BATCH_{timestamp}_{random_id}"


def generate_zip_file_name(currency_name: str | None, batch_id: str) -> str:
    """``generateZipFileName`` (:1136) -- cleaned currency name + batch id + .zip."""
    clean = re.sub(r"[^a-zA-Z0-9\s]", "", _s(currency_name))
    clean = re.sub(r"\s+", "_", clean)[:30]
    return f"{clean}_{batch_id}.zip"


# --------------------------------------------------------------------------- QR row


def create_qr_code_row(qr_code_value: str, currency_data: dict, manager_name: str) -> list:
    """``createQRCodeRow`` (:1093) -- 26 columns, A:Z.

    A:T come from KAN-313's ``donation_mint.qr_code_row`` (the single owner of
    that 20-column layout); U carries the manager and V:Z stay blank.
    """
    today = qr_date_str()
    row = list(donation_mint.qr_code_row(qr_code_value, currency_data, today))
    manager = _s(manager_name)
    row.append(manager)  # U: Manager Name (GAS falls back to contributor, done by caller)
    row.extend(["", "", "", "", ""])  # V: batch id, W: zip, X: email, Y: msg id, Z: source
    return row


def append_qr_rows(rows: list) -> None:
    """Append every generated row in ONE Sheets append call."""
    return sheets.append_rows(
        MAIN_LEDGER_ID, f"{_q(QR_CODES_TAB)}!A:Z", [[_text(v) for v in row] for row in rows]
    )


# --------------------------------------------------------------------------- pipeline


def trigger_batch_github_webhook(
    start_row: int,
    end_row: int,
    zip_file_name: str,
    contributor_name: str,
    message_id: str,
    manager_name: str,
) -> tuple:
    """``triggerBatchGitHubWebhook`` (:1143) -- repository_dispatch, never raises.

    Returns ``(success, message)`` with the Apps Script's own wording, including
    the 'not configured' message when DAO_PROTOCOL_GITHUB_PAT is unset.
    """
    token = (os.environ.get(GITHUB_PAT_ENV) or "").strip()
    if not token:
        return (
            False,
            "GitHub token not configured. Please set GITHUB_TOKEN in Script Properties.",
        )
    payload = {
        "event_type": DISPATCH_EVENT_TYPE,
        "client_payload": {
            "start_row": str(start_row),
            "end_row": str(end_row),
            "zip_file_name": zip_file_name,
            "contributor_name": contributor_name or "",
            "manager_name": _s(manager_name) or (contributor_name or ""),
            "message_id": _s(message_id),
            "timestamp": datetime.now(QR_TZ).isoformat(),
        },
    }
    url = f"https://api.github.com/repos/{GITHUB_DISPATCH_REPO}/dispatches"
    try:
        resp = requests.post(
            url,
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github.v3+json",
                "Content-Type": "application/json",
                "User-Agent": "TrueSightDAO-Edgar-QRCodeGenerator",
            },
            data=json.dumps(payload),
            timeout=DEFAULT_GITHUB_ACTOR_TIMEOUT_S,
        )
        if resp.status_code == 204:
            return (
                True,
                f"Batch GitHub Actions webhook triggered successfully for rows "
                f"{start_row}-{end_row}. Workflow will generate QR codes and create zip file.",
            )
        return (
            False,
            f"Failed to trigger batch webhook. Response: {resp.status_code} - {resp.text}",
        )
    except Exception as exc:  # noqa: BLE001 - Apps Script returns, never throws
        logger.warning("batch_qr: GitHub dispatch failed", exc_info=True)
        return (False, f"Error triggering batch webhook: {exc}")


# --------------------------------------------------------------------------- email


def email_body(
    currency_name: str,
    quantity: int,
    batch_id: str,
    zip_file_name: str,
    zip_file_url: str,
    start_line: int,
    end_line: int,
) -> str:
    """``sendEmailNotification``'s body (:1330), verbatim."""
    return "\n".join(
        [
            "Your QR code generation request has been completed successfully!",
            "",
            "\U0001f4e6 Request Details:",
            f"- Currency: {currency_name}",
            f"- Quantity: {quantity} QR codes",
            f"- Batch ID: {batch_id}",
            "",
            "\U0001f4ca Generated Records:",
            f"- Starting Line: {start_line}",
            f"- Ending Line: {end_line}",
            f"- Total Records: {end_line - start_line + 1}",
            "",
            "\U0001f517 Download Information:",
            f"- Zip File: {zip_file_name}",
            f"- Download URL: {zip_file_url}",
            "",
            f"\U0001f4c5 Completed: {datetime.now(QR_TZ).isoformat()}",
            "",
            "You can now download the zip file containing all your generated QR codes "
            "from the link above.",
            "",
            "Best regards,",
            "TrueSight DAO QR Code System",
        ]
    )


def send_email_notification(
    to_email: str,
    currency_name: str,
    quantity: int,
    batch_id: str,
    zip_file_name: str,
    zip_file_url: str,
    start_line: int,
    end_line: int,
) -> bool:
    """``sendEmailNotification`` (:1330) via ``order_notification._gmail_send``.

    Same pattern as ``services/tree_planted_notification._send``: no token on the
    box or a send failure is logged and returns False -- an email never fails a
    committed mint.
    """
    settings = get_settings()
    token_path = (getattr(settings, "gmail_token_json", "") or "").strip()
    if not token_path or not os.path.isfile(token_path):
        logger.info("batch_qr: QR-complete email skipped: Gmail token not found")
        return False
    msg = EmailMessage()
    msg["To"] = to_email
    msg["From"] = (getattr(settings, "tree_notification_from", "") or "").strip() or DEFAULT_FROM
    msg["Subject"] = EMAIL_SUBJECT
    msg.set_content(
        email_body(
            currency_name,
            quantity,
            batch_id,
            zip_file_name,
            zip_file_url,
            start_line,
            end_line,
        )
    )
    try:
        order_notification._gmail_send(
            msg, token_path, float(getattr(settings, "gmail_timeout_s", 30.0) or 30.0)
        )
    except Exception:  # noqa: BLE001 - never fail a mint over an email
        logger.warning("batch_qr: QR-complete email failed (%s)", to_email, exc_info=True)
        return False
    logger.info("batch_qr: QR-complete email sent (%s)", to_email)
    return True


# --------------------------------------------------------------------------- writers


def qr_generation_row(
    *,
    chat_row: list,
    contributor_name: str,
    message_text: str,
    status: str,
    expected_zip_file: str,
    download_location: str = "",
    processing_notes: str = "",
    manager_name: str = "",
) -> list:
    """``qrCodeGenerationTab.appendRow([...])`` -- cols A:O in that exact order."""
    return [
        _cell(chat_row, CL_UPDATE_ID),  # A - Telegram Update ID
        _cell(chat_row, CL_CHATROOM_ID),  # B - Telegram Chatroom ID
        _cell(chat_row, CL_CHATROOM_NAME),  # C - Telegram Chatroom Name
        _cell(chat_row, CL_MESSAGE_ID),  # D - Telegram Message ID
        contributor_name,  # E - Contributor Name
        message_text,  # F - Contribution Made
        _cell(chat_row, CL_STATUS_DATE),  # G - Status date
        "",  # H - Agroverse QR starting line
        "",  # I - Agroverse QR ending line
        "",  # J - Zip file download URL
        expected_zip_file,  # K - Zip file name
        status,  # L - Status
        download_location or "",  # M - Download Location
        processing_notes,  # N - Processing Notes
        manager_name,  # O - Manager Name
    ]


def append_qr_generation_row(row: list) -> None:
    """Append the audit row. A failure RAISES so the runner releases the claim."""
    sheets.append_row_raw(OPS_SHEET_ID, f"{_q(QR_GEN_TAB)}!A:O", [_text(v) for v in row])


def set_qr_generation_status(
    message_id: str | None,
    status: str,
    *,
    processing_notes: str | None = None,
    zip_file_url: str | None = None,
    start_row: int | None = None,
    end_row: int | None = None,
) -> bool:
    """``updateQRCodeGenerationStatus`` (:538) + the J / H / I stamps."""
    row = find_existing_qr_generation_row(message_id)
    if row is None:
        logger.warning("batch_qr: no QR Code Generation row for message %s", message_id)
        return False
    data = [{"range": f"{_q(QR_GEN_TAB)}!L{row}", "values": [[status]]}]
    if processing_notes is not None:
        data.append({"range": f"{_q(QR_GEN_TAB)}!N{row}", "values": [[processing_notes]]})
    if zip_file_url is not None:
        data.append({"range": f"{_q(QR_GEN_TAB)}!J{row}", "values": [[zip_file_url]]})
    if start_row is not None:
        data.append({"range": f"{_q(QR_GEN_TAB)}!H{row}", "values": [[str(start_row)]]})
    if end_row is not None:
        data.append({"range": f"{_q(QR_GEN_TAB)}!I{row}", "values": [[str(end_row)]]})
    sheets.batch_update(OPS_SHEET_ID, data)
    return True


# --------------------------------------------------------------------------- mint


@dataclass
class MintResult:
    """``createQRCodeRecordsInAgroverse``'s return object."""

    success: bool = False
    error: str = ""
    batch_id: str = ""
    zip_file_name: str = ""
    zip_file_url: str = ""
    start_row: int = 0
    end_row: int = 0
    codes: list = field(default_factory=list)
    webhook_triggered: bool = False
    webhook_message: str = ""


def create_qr_records(
    details: Details,
    contributor_name: str,
    message_id: str,
    manager_name: str,
    request_text: str | None = None,
) -> MintResult:
    """``createQRCodeRecordsInAgroverse`` (:653).

    Fails closed on a missing/non-serializable currency and on a Currencies col F
    ledger that does not resolve to Shipment Ledger Listing col L, with the Apps
    Script's own messages.
    """
    currency_name = details.currency or "Unknown"
    currency_data = find_currency_in_agroverse(currency_name)
    if currency_data is None:
        text = _s(request_text) or get_telegram_submission_text_by_message_id(message_id)
        if auto_define_currency_if_missing(text, currency_name):
            currency_data = find_currency_in_agroverse(currency_name)
    if currency_data is None:
        return MintResult(success=False, error=f"Currency not found: {currency_name}")

    # Fail closed on a bad Ledger (AGROVERSE_QR_LEDGER_COLUMN.md).
    listing = build_valid_ledger_listing()
    valid_ids = None if listing is None else {k: True for k in listing}
    ledger_problem = validate_ledger_url(currency_data.get("ledger"), valid_ids, listing)
    if ledger_problem:
        return MintResult(
            success=False,
            error=(
                'Refusing to mint "' + currency_name + '": Currencies col F (ledger) is '
                "invalid - " + ledger_problem + ". Point that Currencies row at a ledger "
                "listed in " + SHIPMENT_LEDGER_LISTING_TAB + " col L before generating QR codes."
            ),
        )
    # Normalise to the exact col L string before it reaches col C (KAN-208).
    currency_data["ledger"] = canonical_ledger_url_from_listing(
        currency_data.get("ledger"), listing
    ) or canonical_ledger_url(currency_data.get("ledger"))

    # GAS quirk kept: the zip name falls back to a FRESH batch id, so the name and
    # the Batch ID in the notes can differ when Expected Zip File is absent.
    zip_file_name = details.expected_zip_file or generate_zip_file_name(
        currency_name, generate_batch_id()
    )
    batch_id = generate_batch_id()
    manager_for_sheet = _s(manager_name) or contributor_name
    quantity = details.quantity
    if quantity <= 0:
        return MintResult(success=False, error="Quantity must be at least 1")

    codes = generate_qr_code_values(currency_data.get("year"), qr_date_str(), quantity)
    rows = [create_qr_code_row(code, currency_data, manager_for_sheet) for code in codes]
    # The append RESPONSE is the row-number authority (sheets.appended_rows): exact even
    # when another writer appends at the same moment, unlike last-non-empty+1.
    estimated_start = find_last_non_empty_row_in_column_a() + 1
    landed = sheets.appended_rows(append_qr_rows(rows) or {})
    start_row = landed[0] if landed else estimated_start
    end_row = landed[-1] if landed else estimated_start + quantity - 1
    webhook_ok, webhook_message = trigger_batch_github_webhook(
        start_row, end_row, zip_file_name, contributor_name, message_id, manager_for_sheet
    )
    return MintResult(
        success=True,
        batch_id=batch_id,
        zip_file_name=zip_file_name,
        zip_file_url=ZIP_FILE_DOWNLOAD_BASE_URL + zip_file_name,
        start_row=start_row,
        end_row=end_row,
        codes=codes,
        webhook_triggered=webhook_ok,
        webhook_message=webhook_message,
    )


# --------------------------------------------------------------------------- claim


def _qr_gen_rows() -> list:
    """QR Code Generation rows A2:O (row 2 = first data row)."""
    return sheets.get_values(OPS_SHEET_ID, f"{_q(QR_GEN_TAB)}!A2:O") or []


def _qr_gen_status(row: int) -> str:
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(QR_GEN_TAB)}!L{row}") or []
    return _s(rows[0][0]) if rows and rows[0] else ""


def claimed_qr_gen_row(message_id: str) -> int | None:
    """Sheet row of OUR still-open claim for ``message_id`` (the last one, if ever two)."""
    want = _s(message_id)
    if not want:
        return None
    rows = _qr_gen_rows()
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if _s(_cell(row, QR_GEN_MESSAGE_ID)) == want and _s(_cell(row, QR_GEN_STATUS)) == STATUS_CLAIMED:
            return i + 2
    return None


def fill_qr_generation_row(row: int, values: list) -> None:
    """Write A:O of OUR claimed row in ONE batch_update -- never a second append."""
    sheets.batch_update(
        OPS_SHEET_ID,
        [{"range": f"{_q(QR_GEN_TAB)}!A{row}:O{row}", "values": [[_text(v) for v in values]]}],
    )


def claim(meta: IntakeMeta) -> None:
    """Append the QR Code Generation row Apps Script dedupes on, BEFORE the intake row.

    ``processQRCodeGenerationTelegramLogs`` never reads Telegram Chat Logs col J -- its
    only gates are the col-A watermark and "message id already on QR Code Generation col
    D". So the claim has to occupy that key: the row is appended here carrying
    ``EDGAR CLAIMED`` in col L (the contributor_add pattern, KAN-314) and :func:`handle`
    fills A:O of that same row. A message without a Currency or Quantity is not a
    request; leave it to Apps Script.
    """
    update_id = _s(meta.update_id)
    message_id = _s(meta.message_id)
    if not message_id:
        raise NotApplicable("no telegram message id to claim")
    details = parse(meta.text)
    if details.currency == "Unknown" and not details.quantity:
        raise NotApplicable("no Currency/Quantity fields; Apps Script cannot use it either")
    if find_existing_qr_generation_row(message_id) is not None:
        raise NotApplicable(f"message id {message_id} is already on {QR_GEN_TAB}")
    row = [""] * QR_GEN_WIDTH
    row[QR_GEN_UPDATE_ID] = update_id
    row[QR_GEN_MESSAGE_ID] = message_id
    row[QR_GEN_STATUS] = STATUS_CLAIMED
    sheets.append_row_raw(OPS_SHEET_ID, f"{_q(QR_GEN_TAB)}!A:O", [_text(v) for v in row])


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-open claim so Apps Script processes the event; never a result."""
    row = claimed_qr_gen_row(_s(meta.message_id))
    if row is None:
        logger.info("batch_qr: no open claim to release for message %s", meta.message_id)
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [{"range": f"{_q(QR_GEN_TAB)}!A{row}:O{row}", "values": [[""] * QR_GEN_WIDTH]}],
    )


def open_claims() -> list:
    """KAN-312: update ids still carrying the claim marker on QR Code Generation."""
    return [
        _s(_cell(r, QR_GEN_UPDATE_ID))
        for r in _qr_gen_rows()
        if _s(_cell(r, QR_GEN_STATUS)) == STATUS_CLAIMED and _s(_cell(r, QR_GEN_UPDATE_ID))
    ]



# --------------------------------------------------------------------------- handler


@dataclass
class Plan:
    outcome: str = "SKIPPED"
    currency: str = ""
    quantity: int = 0
    contributor: str = ""
    manager: str = ""
    signature_verified: bool = False
    batch_id: str = ""
    zip_file_name: str = ""
    start_row: int = 0
    end_row: int = 0
    reason: str = ""
    qr_gen_row: int | None = None
    qr_codes: list = field(default_factory=list)
    webhook_triggered: bool = False
    webhook_message: str = ""
    email_sent: bool = False
    email_to: str = ""
    values: list = field(default_factory=list)


def handle(ctx: NativeContext) -> Plan:
    text = ctx.text or ""
    details = parse(text)
    plan = Plan(currency=details.currency, quantity=details.quantity)
    if not text.lstrip().startswith(TAG):
        raise NotApplicable("not a [BATCH QR CODE REQUEST] message")

    message_id = _s(getattr(ctx.intake, "message_id", ""))
    existing = find_existing_qr_generation_row(message_id)
    claimed = claimed_qr_gen_row(message_id)
    if existing is not None and claimed is None:
        # Somebody else's row (Apps Script's, or an earlier resolved one) -- hands off.
        raise NotApplicable(
            f"message id {message_id} already on QR Code Generation row {existing} and not as our claim"
        )

    found = chat_log_row(_s(getattr(ctx.intake, "update_id", "")))
    if found is None:
        raise NotApplicable("no Telegram Chat Logs row for this update id yet")
    _, chat_row = found

    # KAN-311: the message text is attacker controlled; the signature-VERIFIED
    # submitter is the authority. The signature lookup is only the fallback.
    contributor = _s(getattr(ctx.submitter, "name", "")) or find_contributor_by_signature(
        details.digital_signature
    )
    contributor = contributor or "Unknown"  # Apps Script's own default
    manager = _s(details.manager_name) or contributor
    plan.contributor = contributor
    plan.manager = manager

    sig_raw = _cell(chat_row, CL_SIGNATURE_VER)
    verified = is_signature_verification_success(sig_raw)
    plan.signature_verified = verified
    values = qr_generation_row(
        chat_row=chat_row,
        contributor_name=contributor,
        message_text=text,
        status=STATUS_PENDING if verified else STATUS_SIG_FAILED,
        expected_zip_file=details.expected_zip_file or "N/A",
        download_location=details.download_location or "N/A",
        processing_notes="" if verified else sig_failure_notes(sig_raw),
        manager_name=manager,
    )
    if claimed is not None:
        # OUR claim row: fill A:O in one write, never a second append (KAN-314 pattern).
        fill_qr_generation_row(claimed, values)
        plan.qr_gen_row = claimed
    else:
        append_qr_generation_row(values)
        plan.qr_gen_row = find_existing_qr_generation_row(message_id)
    plan.values = values

    if not verified:
        plan.outcome = STATUS_SIG_FAILED
        plan.reason = (
            f"Telegram Chat Logs col P is not '{SIG_VERIFIED_TOKEN}' ({_s(sig_raw) or 'blank'})"
        )
        logger.info(
            "batch_qr: audit row written, generation skipped (sig verify %s) for message %s",
            _s(sig_raw) or "blank",
            message_id,
        )
        return plan

    try:
        result = create_qr_records(details, contributor, message_id, manager, request_text=text)
    except Exception as exc:  # noqa: BLE001 - Apps Script catches and marks FAILED
        logger.warning("batch_qr: QR creation raised for %s", message_id, exc_info=True)
        result = MintResult(success=False, error=str(exc))

    if not result.success:
        set_qr_generation_status(
            message_id, STATUS_FAILED, processing_notes=f"Failed to create QR codes: {result.error}"
        )
        plan.outcome = STATUS_FAILED
        plan.reason = result.error
        logger.warning("batch_qr: %s failed for message %s", result.error, message_id)
        return plan

    plan.qr_codes = list(result.codes)
    plan.batch_id = result.batch_id
    plan.zip_file_name = result.zip_file_name
    plan.start_row = result.start_row
    plan.end_row = result.end_row
    plan.webhook_triggered = result.webhook_triggered
    plan.webhook_message = result.webhook_message
    plan.outcome = STATUS_PROCESSING

    notes = f"QR codes created in Agroverse spreadsheet. Batch ID: {result.batch_id}. " + (
        "GitHub webhook triggered successfully."
        if result.webhook_triggered
        else "GitHub webhook failed: " + result.webhook_message
    )
    set_qr_generation_status(
        message_id,
        STATUS_PROCESSING,
        processing_notes=notes,
        zip_file_url=result.zip_file_url,
        start_row=result.start_row,
        end_row=result.end_row,
    )

    # KAN-311: the VERIFIED submitter's own address wins; the signature lookup is
    # only the fallback for a bare context.
    email = _s(getattr(ctx.submitter, "email", "")) or contributor_email_for_signature(
        details.digital_signature
    )
    if email:
        plan.email_to = email
        plan.email_sent = send_email_notification(
            email,
            details.currency,
            details.quantity,
            result.batch_id,
            result.zip_file_name,
            result.zip_file_url,
            result.start_row,
            result.end_row,
        )
    else:
        logger.info(
            "batch_qr: no contributor email for signature -- notification skipped (message %s)",
            message_id,
        )
    # The Telegram sendQRCodeGenerationNotification (:240) is deliberately not ported:
    # Edgar has no Telegram bot token, so the notification is skipped.
    return plan


# --------------------------------------------------------------------------- spec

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
    )
)
