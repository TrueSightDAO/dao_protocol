#!/usr/bin/env python3
"""[KAN-313] [DONATION MINT EVENT] native port.

Python port of ``processDonationMintsFromTelegramChatLogs`` and its helpers in
tokenomics ``google_app_scripts/1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT/
process_donation_mint_telegram_logs.js`` (line numbers below are that file), plus
``createQRCodeRow`` from ``qr_code_web_service.js`` in the same Apps Script project.

What Apps Script does for one donation mint (:711-898)
======================================================
1. ``parseDonationMintEventText_`` (:217) turns the submission body into a
   ``key -> value`` map (body cut at ``--------``, one leading ``-`` stripped, keys
   lower-cased with whitespace folded to ``_``).
2. ``validateDonationMintEvent_`` (:373) decides a pre-mint disposition, in this
   order: ``REJECTED_MISSING_QR_ID`` -> ``REJECTED_INVALID_CURRENCY`` (currency name
   must end in ``tree planting pledge - qr code`` AND be a ``Serializable=TRUE`` row on
   ``Currencies``) -> ``REJECTED_NO_VISUAL_PROOF`` -> ``REJECTED_INVALID_PROOF_URL``
   (must point at ``github.com/TrueSightDAO/``) -> ``REJECTED_NOT_AUTHORIZED`` (the
   ``My Digital Signature`` line must resolve to a Governor OR a Sentinel) ->
   ``REJECTED_QR_CODE_COLLISION`` (col A of ``Agroverse QR codes``).
3. Authorized: one row is appended to ``Agroverse QR codes`` (``createQRCodeRow``
   column-for-column + the donation overrides in
   ``appendDonationMintToAgroverseQrCodes_`` :505), then one ``+1`` Pledge unit to the
   currency's OWN managed ledger ``Transactions`` tab (``Assets``) or, when no managed
   ledger resolves, to the Main Ledger ``offchain transactions`` (:653). A ledger-write
   failure is recorded, not fatal (:836).
4. One ``Donation Pledge`` row A:O records the outcome. Col B (``telegram_update_id``)
   is the dedupe gate: the scanner builds ``seenUpdateIds`` from it (:742) and skips
   any update id already present.

Cron coexistence -- the claim
=============================
:func:`claim` appends the ``Donation Pledge`` row itself with
``status = EDGAR CLAIMED`` BEFORE the intake row exists, so the Apps Script cron (still
running as the backstop) sees the update id in col B and skips the submission.
:func:`handle` then fills that same row -- cell by cell, because the sheets layer
exposes a single-cell updater rather than a range writer -- with the terminal status,
the QR row number and the ledger row number. :func:`release` blanks col B while the
claim is still open so Apps Script picks the event up as if Edgar never had; a row that
already carries a terminal status is never handed back.

Deliberate differences from Apps Script
=======================================
* **Authority (KAN-311)** -- the signer is the identity Edgar VERIFIED
  (``ctx.submitter``, from the signature it checked), not the ``My Digital Signature:``
  line. ``_SIG.search`` takes the FIRST header anywhere in the submission, so a member
  could sign with their own key and float a governor's public key on a body line. The
  text parse is kept only for a dry run, where nothing is written.
* No ``ensureDonationPledgeSheet_`` header repair (:162): Edgar appends to the existing
  ``Donation Pledge`` tab and a missing/unwritable tab is a hard error, never a silent
  header rewrite.
* No ``LockService`` and no hourly trigger self-installer (:915): the runner holds the
  per-spreadsheet advisory lock, and the GAS cron remains the backstop schedule.
* ``ALLOW SENTINELS`` (``Governors!E12``) is read for telemetry only, exactly as the
  current GAS does (:347): authorization is ``governor OR sentinel``, so
  ``REJECTED_SENTINELS_DISABLED`` is dead code there and is never emitted here.
* Nothing user-typed is written into a cell that Sheets could read as a FORMULA: the
  fields copied into the pledge row are the parsed event text, the resolved governor
  display name, and row numbers.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import (
    FlowSpec,
    IntakeMeta,
    NativeContext,
    NotApplicable,
    Submitter,
    managed_ledger_key,
    register,
)

logger = logging.getLogger("dao_protocol.native.donation_mint")

FLOW = "donation_mint"
TAG = "[DONATION MINT EVENT]"
GAS_ACTION = "processDonationMintsFromTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
PLEDGE_TAB = "Donation Pledge"

MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
QR_TAB = "Agroverse QR codes"
CURRENCIES_TAB = "Currencies"
GOVERNORS_TAB = "Governors"
SIGS_TAB = "Contributors Digital Signatures"
CONTACT_TAB = "Contributors contact information"
SHIPMENT_TAB = "Shipment Ledger Listing"
OFFCHAIN_TAB = "offchain transactions"
TRANSACTIONS_TAB = "Transactions"

# ``Governors!E12`` -- advisory only (:303).
ALLOW_SENTINELS_CELL = "E12"
ALLOW_SENTINELS_DEFAULT = True

# ``Contributors contact information``: row 3 is the header, ``Is Sentinel`` is col W.
CONTACT_FIRST_ROW = 4
CONTACT_SENTINEL_COL = 22

SCRIPT_TIMEZONE_ENV = "DAO_PROTOCOL_SCRIPT_TIMEZONE"
SCRIPT_TIMEZONE_DEFAULT = "America/Bahia"

# Column K must name lineage-assets/pngs/: the label renderer (tokenomics
# qr-code-batch-webhook.yml) uploads to the repo this URL names, and
# TrueSightDAO/qr_codes was archived 2026-06-11 (read-only), so the old base made
# every Edgar-minted batch fail with "Repository was archived" (2026-12-26). Same
# value as the GAS QR_GEN_TELEGRAM_GITHUB_BLOB_BASE_URL.
QR_BLOB_BASE = "https://github.com/TrueSightDAO/lineage-assets/blob/main/pngs/"

# Donation Pledge columns, 0-based (DONATION_PLEDGE_HEADERS, :144).
PLEDGE_WIDTH = 15
PL_UPDATE_ID = 1  # B telegram_update_id -- the dedupe gate
PL_STATUS = 3  # D status
PL_QR_CODE = 4  # E qr_code

CLAIMED = "EDGAR CLAIMED"
STATUS_MINTED = "minted"
STATUS_ERROR = "error"
REJECTED_MISSING_QR_ID = "REJECTED_MISSING_QR_ID"
REJECTED_INVALID_CURRENCY = "REJECTED_INVALID_CURRENCY"
REJECTED_NO_VISUAL_PROOF = "REJECTED_NO_VISUAL_PROOF"
REJECTED_INVALID_PROOF_URL = "REJECTED_INVALID_PROOF_URL"
REJECTED_NOT_AUTHORIZED = "REJECTED_NOT_AUTHORIZED"
REJECTED_QR_CODE_COLLISION = "REJECTED_QR_CODE_COLLISION"

CURRENCY_PATTERN = re.compile(r"tree planting pledge - qr code$", re.IGNORECASE)
PROOF_URL = re.compile(r"^https?://(www\.)?github\.com/TrueSightDAO/", re.IGNORECASE)


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""


def _s(value: object) -> str:
    return str(value if value is not None else "").strip()


def _text(value: object) -> object:
    """USER text written into a cell as TEXT, so Sheets cannot read it as a formula.

    Every write in this flow goes through ``valueInputOption=USER_ENTERED`` (see
    ``sheets/base.py``), so a donor name of ``=HYPERLINK("http://evil","x")`` -- or
    anything else a donor can type -- would be EVALUATED by the sheet, not stored. A
    leading apostrophe is the Sheets text marker: it is not part of the value.
    Numbers and anything else non-string pass through untouched.
    """
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def iso_now(when: datetime | None = None) -> str:
    """``new Date().toISOString()`` -- UTC, millisecond precision."""
    moment = (when or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def date_str(when: datetime | None = None) -> str:
    """``Utilities.formatDate(new Date(), Session.getScriptTimeZone(), 'yyyyMMdd')``."""
    from zoneinfo import ZoneInfo

    moment = when or datetime.now(timezone.utc)
    name = os.environ.get(SCRIPT_TIMEZONE_ENV, "").strip() or SCRIPT_TIMEZONE_DEFAULT
    try:
        zone = ZoneInfo(name)
    except Exception:  # an unknown zone must not fail the mint
        logger.warning("donation_mint: unknown script timezone %r -- using UTC", name)
        zone = timezone.utc
    return moment.astimezone(zone).strftime("%Y%m%d")


# --------------------------------------------------------------------------- parsing

_KV = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-]*):\s*(.*)$")
_SIG = re.compile(r"My Digital Signature:\s*([^\n]+)")
_JS_FLOAT = re.compile(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)")


def parse_fields(text: str) -> dict:
    """``parseDonationMintEventText_`` (:217) -- the submission body as a map."""
    out: dict[str, str] = {}
    if not text:
        return out
    body = str(text).split("--------", 1)[0] or str(text)
    for raw in re.split(r"\r?\n", body):
        line = (raw or "").strip()
        if not line:
            continue
        if line.startswith(TAG):
            continue
        if line.startswith("-"):
            line = line[1:].strip()
        match = _KV.match(line)
        if not match:
            continue
        key = re.sub(r"\s+", "_", match.group(1).strip().lower())
        out[key] = match.group(2).strip()
    return out


@dataclass
class DonationMint:
    """The parsed ``[DONATION MINT EVENT]`` -- the ``base`` object of :385."""

    qr_code: str = ""
    currency: str = ""
    donor_name: str = ""
    donor_email: str = ""
    donation_amount: str = ""
    landing_page: str = ""
    visual_proof_url: str = ""
    submitted_by: str = ""


def build_event(fields: dict, full_message: str) -> DonationMint:
    """The event's fields plus the signer's public signature from the message tail."""
    match = _SIG.search(full_message or "")
    return DonationMint(
        qr_code=_s(fields.get("qr_code")),
        currency=_s(fields.get("currency")),
        donor_name=_s(fields.get("donor_name")),
        donor_email=_s(fields.get("donor_email")),
        donation_amount=_s(fields.get("donation_amount")),
        landing_page=_s(fields.get("landing_page")),
        visual_proof_url=_s(fields.get("destination_contribution_file_location")),
        submitted_by=_s(match.group(1)) if match else "",
    )


def js_parse_float(raw: object) -> float | None:
    """JS ``parseFloat``: the longest leading decimal, None where JS gives NaN."""
    match = _JS_FLOAT.match(_s(raw))
    return float(match.group(1)) if match else None


# --------------------------------------------------------------------------- sheet reads


def find_currency(currency_name: str) -> dict | None:
    """``findCurrencyForDonationMint_`` (:578) -- ``Currencies`` A:J, serializable only."""
    needle = _s(currency_name).lower()
    if not needle:
        return None
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CURRENCIES_TAB)}!A2:J") or []
    for row in rows:
        name = _s(_cell(row, 0))
        serializable = _cell(row, 2) is True or _s(_cell(row, 2)).upper() == "TRUE"
        if not name or not serializable:
            continue
        if name.lower() != needle:
            continue
        return {
            "product_name": name,
            "product_image": _s(_cell(row, 3)),
            "landing_page": _s(_cell(row, 4)),
            "ledger": _s(_cell(row, 5)),
            "farm_name": _s(_cell(row, 6)),
            "state": _s(_cell(row, 7)),
            "country": _s(_cell(row, 8)),
            "year": _s(_cell(row, 9)),
        }
    return None


def ledger_name_from(currency_data: dict | None) -> str:
    """``ledgerNameFromCurrencies_`` (:545) -- ``AGL4`` or the last URL path segment."""
    url = _s((currency_data or {}).get("ledger"))
    if not url:
        return ""
    match = _AGL_SEGMENT.search(url)
    if match:
        return match.group(1).upper()
    path = re.split(r"[?#]", url)[0].rstrip("/")
    segments = path.split("/")
    return _s(segments[-1] if segments else "").upper()


_AGL_SEGMENT = re.compile(r"/(agl\d+)\b", re.IGNORECASE)


def read_governors() -> dict:
    """``readDonationMintGovernors_`` (:236) -- lower-cased name -> display name."""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(GOVERNORS_TAB)}!A2:A") or []
    out: dict[str, str] = {}
    for row in rows:
        name = _s(_cell(row, 0))
        if name:
            out[name.lower()] = name
    return out


def read_active_signatures() -> dict:
    """``readDonationMintActiveSignatures_`` (:256) -- public key -> display name."""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SIGS_TAB)}!A2:H") or []
    out: dict[str, str] = {}
    for row in rows:
        name = _s(_cell(row, 0))
        key = re.sub(r"\s+", "", _s(_cell(row, 4)))
        if name and key:
            out[key] = name
    return out


def read_sentinels() -> dict:
    """``readDonationMintSentinels_`` (:274) -- ``Is Sentinel = TRUE`` on the contact tab."""
    try:
        rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CONTACT_TAB)}!A{CONTACT_FIRST_ROW}:W") or []
    except Exception as exc:  # the whole body is one try/catch in Apps Script
        logger.warning("donation_mint: sentinel lookup failed: %s", exc)
        return {}
    out: dict[str, str] = {}
    for row in rows:
        name = _s(_cell(row, 0))
        flag = _s(_cell(row, CONTACT_SENTINEL_COL)).upper()
        if name and flag == "TRUE":
            out[name.lower()] = name
    return out


def read_allow_sentinels() -> bool:
    """``readDonationMintAllowSentinels_`` (:303) -- advisory telemetry only."""
    try:
        rows = (
            sheets.get_values(
                MAIN_LEDGER_ID, f"{_q(GOVERNORS_TAB)}!{ALLOW_SENTINELS_CELL}:{ALLOW_SENTINELS_CELL}"
            )
            or []
        )
    except Exception as exc:
        logger.warning("donation_mint: ALLOW SENTINELS lookup failed: %s", exc)
        return ALLOW_SENTINELS_DEFAULT
    raw = _s(_cell(rows[0], 0)).upper() if rows else ""
    if raw == "TRUE":
        return True
    if raw == "FALSE":
        return False
    return ALLOW_SENTINELS_DEFAULT


def _unsigned() -> dict:
    """The no-authority verdict shape (``resolveDonationMintSigner_``'s unsigned return)."""
    return {
        "is_authorized": False,
        "is_governor": False,
        "is_sentinel": False,
        "signer_name": "",
    }


def signer_from_submitter(submitter: Submitter | None) -> dict:
    """The signer as Edgar VERIFIED it (KAN-311) -- never from the message text.

    ``Submitter.name`` is the ACTIVE ``Contributors Digital Signatures`` row the submit
    route checked the signature against, and ``is_governor`` is the Governors-tab lookup
    on that name, so authority is the same ``governor OR sentinel`` rule as :327 without
    trusting a single byte of the message body.

    The Apps Script path reads the signer out of the text with
    ``/My Digital Signature:\\s*([^\\n]+)/`` -- a ``search``, so it takes the FIRST header
    ANYWHERE in the submission. A member can therefore sign with their own key and float
    a governor's public key on a body line above the separator and pass as that governor.
    Edgar authorizes on the signature it verified instead: ``__init__`` (``crypto.verify``)
    reads the header AFTER the ``--------`` separator only.
    """
    if submitter is None:
        return _unsigned()
    name = _s(submitter.name)
    if not name:
        return _unsigned()
    is_governor = bool(submitter.is_governor)
    is_sentinel = bool(read_sentinels().get(name.lower()))
    return {
        "is_authorized": is_governor or is_sentinel,
        "is_governor": is_governor,
        "is_sentinel": is_sentinel,
        "signer_name": name,
    }


def resolve_signer(public_signature: str) -> dict:
    """``resolveDonationMintSigner_`` (:327) -- authorized = governor OR sentinel."""
    key = re.sub(r"\s+", "", _s(public_signature))
    if not key:
        return _unsigned()
    signer_name = read_active_signatures().get(key, "")
    if not signer_name:
        return _unsigned()
    lowered = signer_name.lower()
    is_governor = bool(read_governors().get(lowered))
    is_sentinel = bool(read_sentinels().get(lowered))
    if is_sentinel and not read_allow_sentinels():
        logger.info(
            "donation_mint: Sentinel %r authorized; ALLOW SENTINELS reads FALSE but is advisory only",
            signer_name,
        )
    return {
        "is_authorized": is_governor or is_sentinel,
        "is_governor": is_governor,
        "is_sentinel": is_sentinel,
        "signer_name": signer_name,
    }


def qr_code_exists(qr_code: str) -> bool:
    """``qrCodeAlreadyExistsOnAgroverseQrCodes_`` (:472) -- col A collision gate."""
    needle = _s(qr_code)
    if not needle:
        return False
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(QR_TAB)}!A2:A") or []
    return any(_s(_cell(row, 0)) == needle for row in rows)


# --------------------------------------------------------------------------- validation


@dataclass
class Verdict:
    ok: bool
    status: str
    error_message: str = ""
    governor_name: str = ""
    authority: str = ""


def validate(event: DonationMint, signer: dict | None = None) -> Verdict:
    """``validateDonationMintEvent_`` (:373) -- the gates, in Apps Script's order.

    ``signer`` is the VERIFIED submitter (:func:`signer_from_submitter`). Only when it is
    omitted -- a text-only dry run, which writes nothing -- does the ``My Digital
    Signature:`` line get resolved the Apps Script way. That parse is spoofable, so the
    write path never uses it.
    """
    if signer is None:
        signer = resolve_signer(event.submitted_by)
    if not event.qr_code:
        return Verdict(
            False,
            REJECTED_MISSING_QR_ID,
            "QR Code field is required (client-generated, e.g. PLEDGE_YYYYMMDD_8hex)",
        )
    if not CURRENCY_PATTERN.search(event.currency) or not find_currency(event.currency):
        return Verdict(
            False,
            REJECTED_INVALID_CURRENCY,
            "Currency is not a serializable tree-planting pledge on the Currencies tab: "
            + event.currency,
        )
    if not event.visual_proof_url:
        return Verdict(
            False,
            REJECTED_NO_VISUAL_PROOF,
            "Destination Contribution File Location is required (visual proof URL)",
        )
    if not PROOF_URL.search(event.visual_proof_url):
        return Verdict(
            False,
            REJECTED_INVALID_PROOF_URL,
            "Visual proof URL must point to github.com/TrueSightDAO/...: " + event.visual_proof_url,
        )
    if not signer["is_authorized"]:
        who = signer["signer_name"] or "<unresolved>"
        return Verdict(
            False,
            REJECTED_NOT_AUTHORIZED,
            "Signer is neither a Governor nor a Sentinel (signer=" + who + ")",
            governor_name=signer["signer_name"],
        )
    if qr_code_exists(event.qr_code):
        return Verdict(
            False,
            REJECTED_QR_CODE_COLLISION,
            "QR code "
            + event.qr_code
            + " already exists on Agroverse QR codes -- refusing to overwrite.",
            governor_name=signer["signer_name"],
        )
    return Verdict(
        True,
        STATUS_MINTED,
        governor_name=signer["signer_name"],
        authority="governor" if signer["is_governor"] else "sentinel",
    )


# --------------------------------------------------------------------------- QR code row


def qr_code_row(qr_code: str, currency_data: dict | None, today: str) -> list:
    """``createQRCodeRow`` (qr_code_web_service.js) -- the 20-column row, verbatim.

    Shared builder: KAN-316 (the [BATCH QR CODE REQUEST] port) reuses this rather than
    re-deriving the ``Agroverse QR codes`` layout.
    """
    data = currency_data or {}
    return [
        _text(qr_code),  # A: QR Code value
        _text(data.get("landing_page", "")),  # B: Landing page
        data.get("ledger", ""),  # C: Ledger
        "MINTED",  # D: Status
        data.get("farm_name", ""),  # E: Farm name
        data.get("state", ""),  # F: State
        data.get("country", ""),  # G: Country
        data.get("year", ""),  # H: Year
        data.get("product_name", ""),  # I: Product name
        today,  # J: date yyyymmdd
        QR_BLOB_BASE + qr_code + ".png",  # K: GitHub URL
        "",  # L: Email (overridden for donations)
        "",  # M
        "",  # N
        "",  # O
        "",  # P
        "",  # Q
        "",  # R
        data.get("product_image", ""),  # S: Product image
        25,  # T: Price (default -- overridden for donations)
    ]


def donation_qr_row(
    event: DonationMint, currency_data: dict | None, governor_name: str, today: str
) -> list:
    """``appendDonationMintToAgroverseQrCodes_`` (:505) -- builder + donation overrides."""
    row = qr_code_row(event.qr_code, currency_data, today)
    if event.landing_page:
        row[1] = _text(event.landing_page)
    if event.donor_email:
        row[11] = _text(event.donor_email)
    amount = js_parse_float(event.donation_amount)
    if amount is not None and amount > 0:
        row[19] = amount
    while len(row) < 22:
        row.append("")
    row[20] = governor_name or ""
    row[21] = ledger_name_from(currency_data)
    return row


def append_qr_row(
    event: DonationMint, currency_data: dict | None, governor_name: str, today: str
) -> int:
    """The row number the mint landed on in ``Agroverse QR codes``."""
    row = donation_qr_row(event, currency_data, governor_name, today)
    return _append_and_locate(MAIN_LEDGER_ID, f"{_q(QR_TAB)}!A:V", row, "Agroverse QR codes")


# --------------------------------------------------------------------------- ledger row

_SHEET_ID_IN_URL = re.compile(r"/d/([a-zA-Z0-9_-]+)")


def resolve_managed_ledger_sheet_id(ledger_url: str) -> str:
    """``resolveManagedLedgerSheetId_`` (:635) -- col L URL -> col AB resolved sheet id."""
    needle = _s(ledger_url)
    if not needle:
        return ""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SHIPMENT_TAB)}!A2:AB") or []
    for row in rows:
        if _s(_cell(row, 11)) != needle:
            continue
        match = _SHEET_ID_IN_URL.search(_s(_cell(row, 27)))
        return match.group(1) if match else ""
    return ""


def _tab_exists(spreadsheet_id: str, tab: str, key_path: str | None = None) -> bool:
    """``getSheetByName(tab) !== null`` -- a missing tab surfaces as an API error."""
    try:
        sheets.get_values(spreadsheet_id, f"{_q(tab)}!A1:A1", key_path=key_path)
    except Exception:
        return False
    return True


def _append_and_locate(
    spreadsheet_id: str,
    a1_range: str,
    row: list,
    label: str,
    key_path: str | None = None,
) -> int:
    """Append one row and return the row number it landed on."""
    response = sheets.append_row_raw(spreadsheet_id, a1_range, row, key_path=key_path)
    rows = sheets.appended_rows(response or {})
    if not rows:
        raise RuntimeError(f"donation_mint: the {label} append reported no row")
    return rows[0]


def append_offchain_transaction(
    event: DonationMint, currency_data: dict | None, governor_name: str, today: str
) -> str:
    """``appendDonationMintOffchainTransaction_`` (:653) -- the +1 Pledge asset leg.

    The program's own managed ledger ``Transactions`` tab when the currency's ``ledger``
    URL resolves, else the Main Ledger ``offchain transactions``. Returns the row ref
    Apps Script puts in ``Donation Pledge`` col N (``ledger:<id>#<row>`` or the row).
    """
    description = _text(
        "[DONATION MINT] "
        + _s(event.qr_code)
        + (f" \u2014 donor: {event.donor_name}" if event.donor_name else "")
        + (f" (donation: ${event.donation_amount})" if event.donation_amount else "")
        + " \u2014 proof: "
        + _s(event.visual_proof_url)
    )
    key_path = managed_ledger_key()
    sheet_id = resolve_managed_ledger_sheet_id((currency_data or {}).get("ledger", ""))
    if sheet_id and _tab_exists(sheet_id, TRANSACTIONS_TAB, key_path):
        row = [today, description, _s(governor_name), 1, _s(event.currency), "Assets"]
        number = _append_and_locate(
            sheet_id, f"{_q(TRANSACTIONS_TAB)}!A:F", row, TRANSACTIONS_TAB, key_path=key_path
        )
        return f"ledger:{sheet_id}#{number}"
    if not _tab_exists(MAIN_LEDGER_ID, OFFCHAIN_TAB):
        raise RuntimeError("offchain transactions sheet not found")
    row = [today, description, _s(governor_name), 1, _s(event.currency), "", ""]
    number = _append_and_locate(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:G", row, OFFCHAIN_TAB)
    return str(number)


# --------------------------------------------------------------------------- pledge rows


def pledge_row(
    update_id: str,
    message_id: str,
    status: str,
    event: DonationMint | None = None,
    governor_name: str = "",
    qr_row: int | None = None,
    offchain_ref: str | None = None,
    error_message: str = "",
    created_at: str | None = None,
) -> list:
    """``appendDonationPledgeRow_`` (:194) -- the 15-column Donation Pledge row A:O."""
    item = event or DonationMint()
    return [
        created_at or iso_now(),  # A created_at_utc
        _s(update_id),  # B telegram_update_id
        _s(message_id),  # C telegram_message_id
        _s(status),  # D status
        _text(_s(item.qr_code)),  # E qr_code
        _text(_s(item.currency)),  # F currency
        _text(_s(item.donor_name)),  # G donor_name
        _text(_s(item.donor_email)),  # H donor_email
        _text(_s(item.donation_amount)),  # I donation_amount
        _text(_s(item.submitted_by)),  # J submitted_by
        _text(_s(governor_name)),  # K governor_name
        _text(_s(item.visual_proof_url)),  # L visual_proof_url
        "" if qr_row is None else str(qr_row),  # M agroverse_qr_row
        "" if offchain_ref is None else str(offchain_ref),  # N offchain_tx_row
        _s(error_message),  # O error_message
    ]


def _pledge_rows() -> list:
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(PLEDGE_TAB)}!A2:O") or []
    return [(index + 2, row) for index, row in enumerate(rows)]


def _claimed_row(update_id: str) -> int | None:
    for number, row in _pledge_rows():
        if _s(_cell(row, PL_UPDATE_ID)) == _s(update_id) and _s(_cell(row, PL_STATUS)) == CLAIMED:
            return number
    return None


def _terminal_row(update_id: str) -> int | None:
    for number, row in _pledge_rows():
        status = _s(_cell(row, PL_STATUS))
        if _s(_cell(row, PL_UPDATE_ID)) == _s(update_id) and status and status != CLAIMED:
            return number
    return None


def _write_pledge(row: list, target_row: int | None) -> int:
    """Append the pledge row, or fill the row this flow already claimed."""
    if target_row is None:
        return _append_and_locate(OPS_SHEET_ID, f"{_q(PLEDGE_TAB)}!A:O", row, PLEDGE_TAB)
    # ONE request for A:O -- 15 update_cell calls burn 15x the write quota and can leave
    # the row half-written if one of them fails.
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {
                "range": f"{_q(PLEDGE_TAB)}!A{target_row}:O{target_row}",
                "values": [list(row[:PLEDGE_WIDTH])],
            }
        ],
    )
    return target_row


def _record(
    intake: IntakeMeta,
    verdict: Verdict,
    event: DonationMint,
    status: str,
    target_row: int | None,
    error_message: str = "",
    qr_row: int | None = None,
    offchain_ref: str | None = None,
) -> int:
    return _write_pledge(
        pledge_row(
            update_id=intake.update_id,
            message_id=intake.message_id,
            status=status,
            event=event,
            governor_name=verdict.governor_name,
            qr_row=qr_row,
            offchain_ref=offchain_ref,
            error_message=error_message,
        ),
        target_row,
    )


# --------------------------------------------------------------------------- claim / release


def claim(intake: IntakeMeta) -> None:
    """Reserve the Donation Pledge row so the Apps Script cron cannot also mint this event."""
    if not intake or not _s(intake.update_id):
        return
    if _claimed_row(intake.update_id) is not None:
        return
    _write_pledge(
        pledge_row(
            update_id=intake.update_id,
            message_id=intake.message_id,
            status=CLAIMED,
            created_at=iso_now(),
        ),
        None,
    )


def release(intake: IntakeMeta) -> None:
    """Blank the claim while it is still open, handing the event back to Apps Script."""
    if not intake or not _s(intake.update_id):
        return
    number = _claimed_row(intake.update_id)
    if number is None:
        return
    sheets.batch_update(OPS_SHEET_ID, [{"range": f"{_q(PLEDGE_TAB)}!B{number}", "values": [[""]]}])


def open_claims() -> list:
    """Update ids of claims still in the CLAIMED state (KAN-312 stale-claim sweeper)."""
    return [
        _s(_cell(row, PL_UPDATE_ID))
        for _, row in _pledge_rows()
        if _s(_cell(row, PL_STATUS)) == CLAIMED and _s(_cell(row, PL_UPDATE_ID))
    ]


# --------------------------------------------------------------------------- dedupe probes


def dedupe_key(text: str) -> str:
    """Stable, non-PII join key for :mod:`parity` -- the QR id this event mints."""
    return build_event(parse_fields(text or ""), text or "").qr_code


def seen(text: str) -> bool:
    """True when the event's QR id already has a terminal ``minted`` pledge row."""
    qr_code = dedupe_key(text)
    if not qr_code:
        return False
    return any(
        _s(_cell(row, PL_QR_CODE)) == qr_code and _s(_cell(row, PL_STATUS)) == STATUS_MINTED
        for _, row in _pledge_rows()
    )


# --------------------------------------------------------------------------- handler


def handle(ctx: NativeContext) -> dict:
    """One ``[DONATION MINT EVENT]`` end to end (:711-898), for a single submission."""
    text = ctx.text or ""
    event = build_event(parse_fields(text), text)
    # KAN-311: authority is the signature Edgar actually verified. A ``My Digital
    # Signature:`` line inside the body must never be able to nominate the signer, so the
    # text parse survives only for a dry run (nothing written) or a verified submitter.
    if ctx.submitter is not None:
        signer = signer_from_submitter(ctx.submitter)
    elif ctx.dry_run:
        signer = resolve_signer(event.submitted_by)
    else:
        signer = _unsigned()
    verdict = validate(event, signer=signer)

    if ctx.dry_run:
        return {
            "status": verdict.status,
            "qr_code": event.qr_code,
            "governor_name": verdict.governor_name,
            "authority": verdict.authority,
            "error_message": verdict.error_message,
        }

    intake = ctx.intake
    if intake is None or not _s(intake.update_id):
        raise RuntimeError("donation_mint: the runner gave no intake update id; refusing to write")

    target = _claimed_row(intake.update_id)
    if target is None and _terminal_row(intake.update_id) is not None:
        raise NotApplicable(
            f"donation_mint: update id {intake.update_id} already has a terminal Donation Pledge row"
        )

    if not verdict.ok:
        _record(
            intake,
            verdict,
            event,
            verdict.status,
            target,
            error_message=verdict.error_message,
        )
        return {
            "status": verdict.status,
            "qr_code": event.qr_code,
            "error_message": verdict.error_message,
        }

    currency_data = find_currency(event.currency)  # :806 -- TOCTOU re-check
    if currency_data is None:
        message = (
            "Currency not configured in Currencies tab (Serializable=TRUE, landing_page set): "
            + event.currency
        )
        _record(intake, verdict, event, STATUS_ERROR, target, error_message=message)
        return {"status": STATUS_ERROR, "qr_code": event.qr_code, "error_message": message}

    today = date_str()
    try:
        qr_row = append_qr_row(event, currency_data, verdict.governor_name, today)
    except Exception as exc:  # :864 -- the outer catch, the mint did not happen
        message = _s(exc)
        logger.warning("donation_mint: QR append failed for %s: %s", event.qr_code, message)
        _record(intake, verdict, event, STATUS_ERROR, target, error_message=message)
        return {"status": STATUS_ERROR, "qr_code": event.qr_code, "error_message": message}

    try:
        offchain_ref = append_offchain_transaction(
            event, currency_data, verdict.governor_name, today
        )
    except Exception as exc:  # :836 -- recorded on the row, never fatal
        logger.warning("donation_mint: offchain ledger write failed for %s: %s", event.qr_code, exc)
        offchain_ref = f"ERROR: {_s(exc)}"

    _record(
        intake,
        verdict,
        event,
        STATUS_MINTED,
        target,
        qr_row=qr_row,
        offchain_ref=offchain_ref,
    )
    return {
        "status": STATUS_MINTED,
        "qr_code": event.qr_code,
        "qr_row": qr_row,
        "offchain_tx": offchain_ref,
        "authority": verdict.authority,
    }


FLOW_SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        # The lock granularity is the sheet that holds the dedupe gate (Donation Pledge col B).
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        seen=seen,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
