#!/usr/bin/env python3
"""[KAN-316] [BATCH QR CODE REQUEST] handled natively in Edgar.

Python port of ``processQRCodeGenerationTelegramLogs`` in tokenomics
``google_app_scripts/1N6o00N9VtRK_L3e0NQXEsmC6QME1KObZdmdbJgo0Tbgj_7P-ElNL5THn/
process_qr_code_generation_telegram_logs.js``.

Scope: the SHEET PART ONLY -- see "Left on GAS" below.

What the Apps Script does, per Telegram Chat Logs row whose col G starts with
``[BATCH QR CODE REQUEST]``:

1. skip the message id when QR Code Generation col D already lists it;
2. resolve the reporter by matching the message's ``My Digital Signature`` line
   against Contributors Digital Signatures col E;
3. append a 15-column row to QR Code Generation (A:O) with
   L = ``PENDING`` when Telegram Chat Logs col P reads ``success``, otherwise
   L = ``NOT PROCESSED - sig verify failed`` plus the col N note;
4. only when col P verified: create ``Quantity`` serialized rows on the
   Agroverse QR codes tab, flip L -> ``PROCESSING`` with the batch id, stamp the
   zip download URL into col J, write the first/last QR rows into cols H/I,
   trigger the GitHub Actions zip/PNG pipeline (GAS only) and email the
   requester (GAS only).

Left on GAS (deliberately NOT ported)
=====================================
* QR PNG rendering and the ``batch_files/*.zip`` commit into
  ``TrueSightDAO/lineage-assets`` (``triggerBatchGitHubWebhook`` + Actions).
* The requester email (``sendEmailNotification``) and the Telegram notification.
* ``syncProcessingQRCodeGenerationFromGitHub`` /
  ``applyQrGenerationGithubProcessed_`` -- that heal loop reads GitHub commit
  metadata, so it stays where the GitHub token lives.

Cron coexistence -- the claim is the intake row's status
=======================================================
Apps Script's only gate is "message id not already on QR Code Generation col D",
so a claim cannot flip a cell the cron reads. As in KAN-315 the spec therefore
declares ``intake_status = 'EDGAR CLAIMED'`` and :func:`claim` writes nothing:
the submit route stamps that value into Telegram Chat Logs col J as it appends
the intake row. :func:`release` restores 'Pending' but only while the cell still
reads our claim, so a row already resolved is never re-exposed.

The native audit row doubles as the GAS suppression guard: Apps Script skips any
message id already on QR Code Generation col D, so once Edgar has written the
row the cron will not re-process it.

Sheets touched
==============
Ops ``1qbZZ...`` -> Telegram Chat Logs (read A:S + the col J claim);
Main Ledger ``1GE7P...`` -> QR Code Generation (read col D, append A:O, patch
L/J/N/H/I), Agroverse QR codes (append via KAN-313's
``donation_mint.qr_code_row``), Contributors Digital Signatures (read A:E).

Deliberate differences from Apps Script
=======================================
* The reporter comes from the signature-VERIFIED submitter when Edgar has one
  (KAN-311); the signature lookup is only the fallback, because message text is
  attacker controlled. Apps Script always uses the lookup.
* The lookup prefers an ACTIVE row on Contributors Digital Signatures; Apps
  Script takes the last row whose col E matches, ignoring status.
* Field-label regexes tolerate an optional leading dash and trailing blanks, so
  a hand-typed request parses like a formatted one.
* A text value Sheets would read as a formula is written as text.
* An append failure RAISES so the runner releases the claim, instead of logging
  and skipping the row.
* The Agroverse QR codes row layout is NOT re-derived here -- it is KAN-313's
  ``donation_mint.qr_code_row``, the single owner of that 20-column shape.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..sheets import base as sheets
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
SIGNATURES_TAB = "Contributors Digital Signatures"
CURRENCIES_TAB = "Currencies"

# Telegram Chat Logs read window (Apps Script TELEGRAM_LOG_READ_LAST_COL = 18)
CL_UPDATE_ID = 0  # A
CL_CHATROOM_ID = 1  # B
CL_CHATROOM_NAME = 2  # C
CL_MESSAGE_ID = 3  # D
CL_MESSAGE = 6  # G
CL_CLAIM_STATUS = 9  # J
CL_STATUS_DATE = 11  # L
CL_SIGNATURE_VER = 15  # P
CHAT_LOG_READ_LAST_COL = 18  # S

# QR Code Generation: the 15 columns Apps Script appends
QRG_MESSAGE_ID_COL = 3  # D
QRG_STATUS_COL = 11  # L
QRG_COLUMNS = 15

# Contributors Digital Signatures (rows 2+, cols A:5)
SIG_NAME_COL = 0  # A
SIG_STATUS_COL = 3  # D
SIG_VALUE_COL = 4  # E

SIG_VERIFIED_TOKEN = "success"
STATUS_PENDING = "PENDING"
STATUS_PROCESSING = "PROCESSING"
STATUS_FAILED = "FAILED"
STATUS_SIG_FAILED = "NOT PROCESSED \u2014 sig verify failed"
STATUS_CLAIMED = "EDGAR CLAIMED"
STATUS_OPEN_FALLBACK = "Pending"
QR_STATUS_MINTED = "MINTED"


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
    ("expected_zip_file", r"-?\s*Expected Zip File(?: Name)?:[ \t]*([^\n]*)"),
    ("download_location", r"-?\s*Download Location:[ \t]*([^\n]*)"),
    ("manager_name", r"-?\s*Manager Name:[ \t]*([^\n]*)"),
    ("timestamp", r"-?\s*Timestamp:[ \t]*([^\n]*)"),
)

_QUANTITY = re.compile(r"-?\s*Quantity:[ \t]*([0-9][0-9,]*)", re.I)
_SIG = re.compile(r"My Digital Signature:\s*([\s\S]*?)(?:\n\s*Request Transaction ID:|$)", re.I)
_REQ_ID = re.compile(r"Request Transaction ID:\s*([^\n]+)", re.I)
_BATCH_ID = re.compile(r"-?\s*Batch ID:[ \t]*([^\n]*)", re.I)


@dataclass
class Details:
    """``extractCurrencyName`` / ``extractQuantity`` / ... collected in one pass."""

    currency: str | None = None
    quantity: int = 0
    expected_zip_file: str | None = None
    download_location: str | None = None
    manager_name: str | None = None
    timestamp: str | None = None
    batch_id: str | None = None
    digital_signature: str | None = None
    request_transaction_id: str | None = None


def parse(message: str | None) -> Details:
    text = message or ""
    out = Details()
    for name, pattern in _TEXT_FIELDS:
        found = re.search(pattern, text, re.I)
        if found:
            setattr(out, name, found.group(1).strip())
    qty = _QUANTITY.search(text)
    if qty:
        out.quantity = _js_int(qty.group(1))
    batch = _BATCH_ID.search(text)
    if batch:
        out.batch_id = batch.group(1).strip() or None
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


def generated_message_ids() -> set:
    """``getProcessedMessageIds`` -- QR Code Generation col D, trimmed."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(QR_GEN_TAB)}!D2:D") or []
    return {_s(_cell(r, 0)) for r in rows if _s(_cell(r, 0))}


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
        "",  # H - Agroverse QR starting line (filled after generation)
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
    """``updateQRCodeGenerationStatus`` + the J/H/I stamps, in one batch_update."""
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


# --------------------------------------------------------------------------- QR rows
# --------------------------------------------------------------------------- QR rows

CURRENCY_COLS = {
    "product_image": 3,  # D
    "landing_page": 4,  # E
    "ledger": 5,  # F
    "farm_name": 6,  # G
    "state": 7,  # H
    "country": 8,  # I
    "year": 9,  # J
}


def agroverse_qr_codes() -> list:
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(QR_CODES_TAB)}!A2:A") or []
    return [_s(_cell(r, 0)) for r in rows if _s(_cell(r, 0))]


def last_qr_code_tail():
    """(prefix, n) of the last populated Agroverse QR codes col A value.

    AGROVERSE_QR_CODE_BATCH_GENERATION.md: a serialized code ends in ``_<n>``
    (e.g. ``2024OSCAR_20260121_12``). The next batch continues that sequence,
    which is what ``findNextRunningNumber`` computes from the sheet.
    """
    for code in reversed(agroverse_qr_codes()):
        m = re.match(r"^(.*_)(\d+)$", code)
        if m:
            return m.group(1), int(m.group(2))
    return None


def next_qr_codes(quantity: int) -> list:
    """The ``quantity`` next serialized codes, continuing the last batch prefix."""
    if quantity <= 0:
        raise NotApplicable("Quantity is missing or zero")
    tail = last_qr_code_tail()
    if tail is None:
        raise NotApplicable("no existing QR prefix on the Agroverse QR codes tab")
    prefix, last = tail
    return [f"{prefix}{last + i + 1}" for i in range(quantity)]


def currency_data_for(currency_name: str | None) -> dict:
    """The Currencies row for this currency, in ``qr_code_row``'s dict shape.

    A currency that is not on the Currencies tab yields just the product name --
    the same request Apps Script answers with ``autoDefineCurrencyIfMissing_``.
    """
    name = _s(currency_name)
    if not name:
        return {}
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CURRENCIES_TAB)}!A2:V") or []
    for row in rows:
        if _s(_cell(row, 0)).lower() == name.lower():
            out = {key: _s(_cell(row, idx)) for key, idx in CURRENCY_COLS.items()}
            out["product_name"] = _s(_cell(row, 0))
            return out
    return {"product_name": name}


def qr_code_today(details: "Details") -> str:
    """``today`` for ``qr_code_row`` col J -- yyyymmdd."""
    found = re.search(r"(\d{4})-(\d{2})-(\d{2})", _s(details.timestamp))
    if found:
        return "".join(found.groups())
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def create_agroverse_qr_rows(
    details: "Details", contributor_name: str, message_id: str, manager_name: str
) -> tuple:
    """``createQRCodeRecordsInAgroverse`` -- append the codes, report first/last row.

    The 20-column Agroverse QR codes row is built by KAN-313's
    ``donation_mint.qr_code_row`` -- the layout is never re-derived here.
    """
    codes = next_qr_codes(details.quantity)
    data = currency_data_for(details.currency)
    today = qr_code_today(details)
    before = len(agroverse_qr_codes())
    for code in codes:
        row = donation_mint.qr_code_row(code, data, today)
        sheets.append_row_raw(MAIN_LEDGER_ID, f"{_q(QR_CODES_TAB)}!A:T", row)
    start_row = before + 2  # +1 header row, +1 for the first appended row
    end_row = start_row + len(codes) - 1
    return codes, start_row, end_row


# --------------------------------------------------------------------------- claim


def _chat_status(row: int) -> str:
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!J{row}") or []
    return _s(rows[0][0]) if rows and rows[0] else ""


def _set_chat_status(row: int, status: str) -> None:
    sheets.batch_update(
        OPS_SHEET_ID, [{"range": f"{_q(CHAT_LOGS_TAB)}!J{row}", "values": [[status]]}]
    )


def claim(meta: IntakeMeta) -> None:
    """Decide the claim; the route then writes ``intake_status`` into col J.

    Nothing is written here -- the intake row does not exist yet. A message with
    neither a Currency nor a Quantity is not a request; leave it to GAS.
    """
    details = parse(meta.text)
    if not details.currency and not details.quantity:
        raise NotApplicable("no Currency/Quantity fields; Apps Script cannot use it either")


def release(meta: IntakeMeta) -> None:
    """Undo OUR claim only ('EDGAR CLAIMED' -> 'Pending'); idempotent."""
    found = chat_log_row(meta.update_id)
    if found is None:
        logger.warning("batch_qr: no chat row to release for %s", meta.update_id)
        return
    row, _ = found
    if _chat_status(row) != STATUS_CLAIMED:
        return
    _set_chat_status(row, STATUS_OPEN_FALLBACK)


def open_claims() -> list:
    """KAN-312: update ids whose chat row is still exactly EDGAR CLAIMED."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A2:J") or []
    return [
        _s(_cell(row, CL_UPDATE_ID))
        for row in rows
        if _s(_cell(row, CL_CLAIM_STATUS)) == STATUS_CLAIMED and _s(_cell(row, CL_UPDATE_ID))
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
    start_row: int = 0
    end_row: int = 0
    reason: str = ""
    qr_gen_row: int | None = None
    qr_codes: list = field(default_factory=list)
    values: list = field(default_factory=list)


def handle(ctx: NativeContext) -> Plan:
    text = ctx.text or ""
    details = parse(text)
    plan = Plan(currency=details.currency or "", quantity=details.quantity)
    if not text.lstrip().startswith(TAG):
        raise NotApplicable("not a [BATCH QR CODE REQUEST] message")

    message_id = _s(getattr(ctx.intake, "message_id", ""))
    existing = find_existing_qr_generation_row(message_id)
    if existing is not None:
        raise NotApplicable(f"message id {message_id} already on QR Code Generation row {existing}")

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
    manager = details.manager_name or contributor
    plan.contributor = contributor
    plan.manager = manager

    sig_raw = _cell(chat_row, CL_SIGNATURE_VER)
    verified = is_signature_verification_success(sig_raw)
    plan.signature_verified = verified
    status = STATUS_PENDING if verified else STATUS_SIG_FAILED
    notes = "" if verified else sig_failure_notes(sig_raw)

    values = qr_generation_row(
        chat_row=chat_row,
        contributor_name=contributor,
        message_text=text,
        status=status,
        expected_zip_file=details.expected_zip_file or "",
        download_location=details.download_location or "",
        processing_notes=notes,
        manager_name=manager,
    )
    append_qr_generation_row(values)
    plan.values = values
    plan.qr_gen_row = find_existing_qr_generation_row(message_id)

    if not verified:
        plan.outcome = STATUS_SIG_FAILED
        plan.reason = f"Telegram Chat Logs col P is not '{SIG_VERIFIED_TOKEN}' ({_s(sig_raw) or 'blank'})"
        logger.info(
            "batch_qr: audit row written, generation skipped (sig verify %s) for message %s",
            _s(sig_raw) or "blank",
            message_id,
        )
        return plan

    try:
        codes, start_row, end_row = create_agroverse_qr_rows(details, contributor, message_id, manager)
    except Exception as exc:
        logger.warning("batch_qr: QR creation failed for %s", message_id, exc_info=True)
        set_qr_generation_status(
            message_id, STATUS_FAILED, processing_notes=f"Failed to create QR codes: {exc}"
        )
        raise

    plan.qr_codes = codes
    plan.start_row = start_row
    plan.end_row = end_row
    plan.batch_id = details.batch_id or f"{_s(message_id)}-{_s(details.timestamp)}".strip("-")
    plan.outcome = STATUS_PROCESSING
    set_qr_generation_status(
        message_id,
        STATUS_PROCESSING,
        processing_notes=(
            f"QR codes created in Agroverse spreadsheet. Batch ID: {plan.batch_id}. "
            "GitHub zip/PNG pipeline left on GAS (triggerBatchGitHubWebhook not ported)."
        ),
        start_row=start_row,
        end_row=end_row,
    )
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
        intake_status=STATUS_CLAIMED,
    )
)
