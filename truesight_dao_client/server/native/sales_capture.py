"""[SALES EVENT] capture, native in Edgar (KAN-289).

Port of the ``[SALES EVENT]`` path of ``parseTelegramChatLogs`` in tokenomics
``google_app_scripts/1dsWecVwbN0dOvilIz9r8DNt7LD3Ay13V8G9qliow4tZtF5LHsvQOFpF7/
Parse Telegram ChatLogs.js`` (the SALES_PROCESSING webhook). For one signed submission it
does what the script does for that chat-log row:

* parse ``- Item:`` / ``- Sales price:`` and the optional DApp lines (``parseSalesEvent``,
  ``matchOptionalSalesField_`` + ``looksLikeLabelLeak_``);
* refuse -- by recording an ``IGNORED`` row with the script's own remark -- a sale with no
  QR or price, a QR already on ``QR Code Sales``, or a sold-by / cash collector that is not
  in ``Contributors contact information`` (col A name or col H Telegram handle);
* mark the QR ``SOLD`` + stamp the Sold Date (``updateAgroverseQrStatus``), sync Owner
  email (L), Buyer Name (AI) and the Stripe checkout row (``applySalesEventLedgerFields``);
* write the ``QR Code Sales`` row A-T exactly as ``rowToAppend`` (J = '' so the two
  booking stages -- still Apps Script, KAN-290/291 -- pick it up).

Only the structured ``[SALES EVENT]`` reaches this flow: Edgar receives signed DApp
submissions, never the free-text Telegram messages the script also mines with Grok. Those
stay with the Apps Script cron.

Coexistence with the cron (it dedupes on ``QR Code Sales`` col B = Telegram message id):
:func:`claim` appends a stub row carrying the update id (A), the message id (B) and
``CLAIMED_BY`` in the status column J. The cron skips the message (col B), and both booking
stages skip the row (they only take a blank J). :func:`handle` completes that same row in
place; :func:`release` blanks A/B and sets J to ``RELEASED_BY`` so the cron appends its
own row instead, and the stub stays inert (non-blank J).

Not ported: the Telegram "New QR code detected" chat notification runs only when
``DAO_PROTOCOL_TELEGRAM_API_TOKEN`` is configured (as for tree planting), and the
treasury-cache publisher ping is left to the publisher's own 30-minute safety cron.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, managed_ledger_key, register

logger = logging.getLogger("dao_protocol.native.sales_capture")

FLOW = "sales_capture"
TAG = "[SALES EVENT]"
GAS_ACTION = "parseTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CHAT_LOGS_TAB = "Telegram Chat Logs"
SALES_TAB = "QR Code Sales"
CONTRIBUTORS_TAB = "Contributors contact information"
QR_TAB = "Agroverse QR codes"
LEDGER_LISTING_TAB = "Shipment Ledger Listing"
STRIPE_TAB = "Stripe Social Media Checkout ID"

SHEET_TZ = ZoneInfo("America/Los_Angeles")  # the Main Ledger's spreadsheet timezone

# Telegram Chat Logs (0-based)
CL_CHAT_ID = 1  # B
CL_MESSAGE_ID = 3  # D
CL_CONTRIBUTOR = 4  # E
CL_SALES_DATE = 11  # L

# QR Code Sales (0-based), as the script writes A-T
QS_MESSAGE_ID = 1  # B
QS_QR = 4  # E
QS_STATUS = 9  # J
SALES_WIDTH = 20  # QR_SALES_APPEND_COL_COUNT

# Contributors contact information
CT_NAME = 0  # A
CT_HANDLE = 7  # H

# Agroverse QR codes (0-based)
QR_CODE = 0  # A
QR_LEDGER = 2  # C
QR_STATUS = 3  # D
QR_INVENTORY_TYPE = 8  # I
QR_OWNER_EMAIL = 11  # L
QR_SOLD_DATE = 26  # AA
QR_BUYER_NAME = 34  # AI

LISTING_LEDGER_URL = 11  # Shipment Ledger Listing col L -- the only valid AGL ledger URLs

# Stripe Social Media Checkout ID (0-based)
STRIPE_SESSION = 2  # C
STRIPE_SHIPPING = 12  # M
STRIPE_TRACKING = 13  # N
STRIPE_QR = 15  # P

STATUS_IGNORED = "IGNORED"
CLAIMED_BY = "Edgar native (KAN-289) - claimed"
RELEASED_BY = "Edgar native (KAN-289) - released to Apps Script"

TELEGRAM_TOKEN_ENV = "DAO_PROTOCOL_TELEGRAM_API_TOKEN"

REMARK_SKIPPED_DUPLICATE_QR = (
    "IGNORED: QR in message already on QR Code Sales; structured parse had no sale (Grok skipped)."
)
REMARK_DUPLICATE = (
    "IGNORED: Duplicate QR code already on QR Code Sales when this message was processed."
)
REMARK_BAD_CONTRIBUTOR = (
    "IGNORED: [SALES EVENT] with QR/price but sold-by or cash proceeds not in Contributors sheet."
)


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _raw(row: list, idx: int):
    return row[idx] if 0 <= idx < len(row) else ""


def col_letter(index0: int) -> str:
    n = index0 + 1
    letters = ""
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


# --- parse (parseSalesEvent and its guards) ----------------------------------------


def normalize_message(message: str) -> str:
    """``normalizeMessageForParsing_``: NBSP and unicode dashes break the line regexes."""
    m = str(message or "")
    m = m.replace(" ", " ")
    m = re.sub(r"[–—−]", "-", m)
    return re.sub(r"[  ]", "\n", m)


def _optional(raw: str) -> str:
    """``normalizeSalesEventOptionalField``: blank and '(none)' are empty."""
    t = (raw or "").strip()
    return "" if not t or re.fullmatch(r"\(none\)|none", t, re.I) else t


def looks_like_label_leak(value: object) -> bool:
    """``looksLikeLabelLeak_``: the value is really the NEXT label line, not a value."""
    v = str("" if value is None else value).strip()
    if not v:
        return False
    if v[0] == "-":
        return True
    if "@" in v:
        return False
    return bool(re.match(r"^[A-Z][A-Za-z0-9 /&()_-]{0,60}:", v)) and v.index(":") != len(v) - 1


def _optional_field(message: str, label: str) -> str:
    """``matchOptionalSalesField_``: never let an empty value swallow the next line."""
    m = re.search(r"- " + re.escape(label) + r":[^\S\n]*([^\n]*)", message or "", re.I)
    raw = _optional(m.group(1) if m else "")
    return "" if looks_like_label_leak(raw) else raw


@dataclass
class Sale:
    qr_code: str = ""
    sale_price: float | None = None
    owner_email: str = ""
    buyer_name: str = ""
    buyer_email: str = ""
    stripe_session_id: str = ""
    shipping_provider: str = ""
    tracking_number: str = ""
    sold_by: str = ""
    cash_proceeds_collected_by: str = ""


def parse(message: str) -> Sale:
    """``parseSalesEvent`` on the normalised text. qr/price blank when either is missing."""
    m = normalize_message(message)
    item = re.search(r"- Item:\s*([^\n]+)", m, re.I)
    price = re.search(r"- Sales price:\s*\$?([0-9]+\.?[0-9]*)", m, re.I)
    qr_code = item.group(1).strip() if item else ""
    sale_price = float(price.group(1)) if price else None
    if not qr_code or not sale_price:
        return Sale()
    owner_email = _optional_field(m, "Owner email")
    sold_by = re.search(r"- Sold by:\s*([^\n]+)", m, re.I)
    cash = re.search(r"- Cash proceeds collected by:\s*([^\n]+)", m, re.I)
    return Sale(
        qr_code=qr_code,
        sale_price=sale_price,
        owner_email=owner_email,
        buyer_name=_optional_field(m, "Buyer Name") or _optional_field(m, "Buyer"),
        buyer_email=_optional_field(m, "Buyer Email") or owner_email,
        stripe_session_id=_optional_field(m, "Stripe Session ID"),
        shipping_provider=_optional_field(m, "Shipping Provider"),
        tracking_number=_optional_field(m, "Tracking number"),
        sold_by=(sold_by.group(1) if sold_by else "").strip(),
        cash_proceeds_collected_by=(cash.group(1) if cash else "").strip(),
    )


_KNOWN_QR_TOKEN = re.compile(r"\b(20\d{2}[A-Za-z0-9][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+)\b")


def find_any_known_qr(message: str, on_sheet: set[str]) -> str:
    """``findAnyKnownQrInMessage_``: the first Agroverse-style token already on the sheet."""
    for token in _KNOWN_QR_TOKEN.findall(str(message or "")):
        if token in on_sheet:
            return token
    return ""


def hinted_qr(message: str) -> str:
    """``tryExtractQrCodeForDuplicateCheck_``: best-effort QR id, no LLM."""
    m = str(message or "")
    for pattern in (
        r"qr_code=([A-Za-z0-9_]+)",
        r"\[QR CODE EVENT\]\s*([A-Za-z0-9_]+)",
        r"-\s*Item:\s*([^\n\r]+)",
        r"\b(20\d{2}[A-Za-z][A-Za-z0-9]*_\d{8}_[A-Za-z0-9_]+)\b",
    ):
        found = re.search(pattern, m, re.I)
        if found and found.group(1):
            return found.group(1).strip()
    return ""


class NeedsGrok(RuntimeError):
    """The structured parse found no sale and no known QR: the script would ask Grok.

    Edgar has no LLM fallback, so it raises and the runner releases the claim -- the
    Apps Script cron then processes the message exactly as before.
    """


def _price_cell(price: float):
    """GAS ``parseFloat`` -> a JS number: 25 stays 25, 12.5 stays 12.5."""
    return int(price) if float(price).is_integer() else price


# --- sheet reads ---------------------------------------------------------------------


def _rows(spreadsheet_id: str, a1: str) -> list:
    return sheets.get_values(spreadsheet_id, a1) or []


def _contributors() -> list:
    return _rows(MAIN_LEDGER_ID, f"{_q(CONTRIBUTORS_TAB)}!A:H")


def is_valid_contributor(name: str, contributors: list) -> bool:
    """``isValidContributor``: col H handle (as-is or with @), or col A name, exact."""
    for row in contributors[1:]:
        handle = _cell(row, CT_HANDLE)
        if handle and (handle == name or handle == f"@{name}"):
            return True
        if _cell(row, CT_NAME) == name:
            return True
    return False


def reporter_name(name: str, contributors: list) -> str:
    """``getReporterName(null, name)``: col A exact, else the @handle in col H, else as-is."""
    for row in contributors[1:]:
        if _cell(row, CT_NAME) == name:
            return _cell(row, CT_NAME) or name
    for row in contributors[1:]:
        if _cell(row, CT_HANDLE) == f"@{name}":
            return _cell(row, CT_NAME) or name
    return name


def _qr_rows() -> list:
    return _rows(MAIN_LEDGER_ID, f"{_q(QR_TAB)}!A:AI")


def _qr_row_index(qr_rows: list, code: str) -> int | None:
    """0-based index of the exact QR in ``Agroverse QR codes`` col A (skipping the header)."""
    for i, row in enumerate(qr_rows):
        if i and _cell(row, QR_CODE) == code:
            return i
    return None


def _valid_ledger_urls() -> set[str]:
    rows = _rows(MAIN_LEDGER_ID, f"{_q(LEDGER_LISTING_TAB)}!A:L")
    return {_cell(r, LISTING_LEDGER_URL) for r in rows[1:] if _cell(r, LISTING_LEDGER_URL)}


def ledger_url_for(qr_value: str, qr_rows: list, valid: set[str]) -> str:
    """``getAgroverseQrLedgerUrl_`` + ``validLedgerUrlOrBlank_``: '' unless all codes agree."""
    codes = [c.strip() for c in str(qr_value or "").split(",") if c.strip()]

    def one(code: str) -> str:
        idx = _qr_row_index(qr_rows, code)
        if idx is None:
            return ""
        url = _cell(qr_rows[idx], QR_LEDGER)
        return url if url and url in valid else ""

    if not codes:
        return ""
    if len(codes) == 1:
        return one(codes[0])
    distinct = {u for u in (one(c) for c in codes) if u}
    return distinct.pop() if len(distinct) == 1 else ""


def _sales_rows() -> list:
    return _rows(OPS_SHEET_ID, f"{_q(SALES_TAB)}!A:T")


def _chat_log_row(message_id: str) -> list:
    rows = _rows(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A:L")
    for row in reversed(rows):
        if _cell(row, CL_MESSAGE_ID) == str(message_id).strip():
            return row
    return []


def _stub_row(update_id: str, message_id: str, rows: list | None = None) -> int | None:
    """1-based ``QR Code Sales`` row of our claim stub (A = update id, B = message id)."""
    rows = _sales_rows() if rows is None else rows
    for i in range(len(rows) - 1, 0, -1):
        if _cell(rows[i], 0) == update_id and _cell(rows[i], QS_MESSAGE_ID) == message_id:
            return i + 1
    return None


# --- plan --------------------------------------------------------------------------


@dataclass
class Plan:
    outcome: str = ""  # "" | IGNORED | CAPTURED | DUPLICATE
    remark: str = ""
    sale: Sale = field(default_factory=Sale)
    sales_row: list = field(default_factory=list)  # QR Code Sales A-T
    qr_cells: dict = field(default_factory=dict)  # Agroverse QR codes A1 -> value
    stripe_cells: dict = field(default_factory=dict)  # Stripe tab A1 -> value
    notify_chat_id: str = ""
    sold_by: str = ""


def _ignored_row(meta: IntakeMeta, sales_date, remark: str) -> list:
    """``appendIgnoredQrSalesRow_``: A,B,C, blank D-G, H date, blank I, J=IGNORED, R remark."""
    row = [meta.update_id, meta.message_id, meta.text, "", "", "", "", sales_date or "", ""]
    row += [STATUS_IGNORED, "", "", "", "", "", "", "", remark, "", ""]
    return row


def build_plan(meta: IntakeMeta, now: datetime) -> Plan:
    """Decide every write for this submission. Reads, never writes."""
    chat = _chat_log_row(meta.message_id)
    sales_date = _raw(chat, CL_SALES_DATE) or ""
    sale = parse(meta.text)
    plan = Plan(sale=sale)

    def ignore(remark: str) -> Plan:
        plan.outcome = STATUS_IGNORED
        plan.remark = remark
        plan.sales_row = _ignored_row(meta, sales_date, remark)
        return plan

    sales_rows = _sales_rows()
    own = _stub_row(meta.update_id, meta.message_id, sales_rows)
    on_sheet = {
        _cell(r, QS_QR) for i, r in enumerate(sales_rows) if i and i + 1 != own and _cell(r, QS_QR)
    }
    if not sale.qr_code or not sale.sale_price:
        # extractQrCodeAndPrice: skip Grok when the body names a QR already on the sheet.
        normalized = normalize_message(meta.text)
        if on_sheet and (
            find_any_known_qr(normalized, on_sheet) or hinted_qr(normalized) in on_sheet
        ):
            return ignore(REMARK_SKIPPED_DUPLICATE_QR)
        raise NeedsGrok("sales_capture: no structured sale and no known QR -- Grok fallback")
    if sale.qr_code in on_sheet:
        return ignore(REMARK_DUPLICATE)

    contributors = _contributors()
    reporter = re.search(r"\[SALES EVENT\][\s\S]*?- Sold by: ([^\n]+)", meta.text, re.I)
    sold_by_raw = (
        sale.sold_by
        or (reporter.group(1).strip() if reporter else "")
        or _cell(chat, CL_CONTRIBUTOR)
    )
    cash_raw = sale.cash_proceeds_collected_by or sold_by_raw
    if not is_valid_contributor(sold_by_raw, contributors) or not is_valid_contributor(
        cash_raw, contributors
    ):
        return ignore(REMARK_BAD_CONTRIBUTOR)
    sold_by = reporter_name(sold_by_raw, contributors)
    cash = reporter_name(cash_raw, contributors)

    qr_rows = _qr_rows()
    idx = _qr_row_index(qr_rows, sale.qr_code)
    if idx is not None:
        r = idx + 1
        plan.qr_cells[f"{col_letter(QR_STATUS)}{r}"] = "SOLD"
        plan.qr_cells[f"{col_letter(QR_SOLD_DATE)}{r}"] = now.astimezone(SHEET_TZ).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        if sale.owner_email and not looks_like_label_leak(sale.owner_email):
            plan.qr_cells[f"{col_letter(QR_OWNER_EMAIL)}{r}"] = sale.owner_email
        if sale.buyer_name and not looks_like_label_leak(sale.buyer_name):
            plan.qr_cells[f"{col_letter(QR_BUYER_NAME)}{r}"] = sale.buyer_name
    else:
        logger.info("sales_capture: QR %s not on Agroverse QR codes; status not set", sale.qr_code)
    plan.stripe_cells = _stripe_writes(sale)

    ledger = ledger_url_for(sale.qr_code, qr_rows, _valid_ledger_urls())
    inventory_type = _raw(qr_rows[idx], QR_INVENTORY_TYPE) if idx is not None else ""
    plan.sales_row = [
        meta.update_id,
        meta.message_id,
        meta.text,
        cash,
        sale.qr_code,
        _price_cell(sale.sale_price),
        ledger,
        sales_date,
        inventory_type or "",
        "",  # J blank: the booking stages take this row
        "",
        sale.owner_email,
        sale.stripe_session_id,
        sale.shipping_provider,
        sale.tracking_number,
        sold_by,
        cash,
        "",
        sale.buyer_name,
        sale.buyer_email,
    ]
    # KAN-290/291: hand the sale straight to native booking -- a non-blank J means the
    # Apps Script tokenizers never see it as bookable, so only one writer can book it.
    plan.sales_row[9] = _booking_handoff(ledger)
    plan.outcome = "CAPTURED"
    plan.sold_by = sold_by
    plan.notify_chat_id = _cell(chat, CL_CHAT_ID)
    return plan


def _booking_handoff(ledger: str) -> str:
    """The col J hand-over marker for the native booking flow that owns this sale, or ''.

    agl4 -> KAN-290 main ledger; any other named ledger -> KAN-291 managed ledgers. Only
    when that flow is ON; otherwise J stays blank and the Apps Script tokenizers book it.
    """
    from . import sales_main_ledger as main, sales_managed_ledger as managed
    from .runner import MODE_ON, resolve_mode

    if main.is_agl4(ledger):
        return main.BOOKING_MARKER if resolve_mode(main.FLOW) == MODE_ON else ""
    if managed.is_managed(ledger):
        return managed.BOOKING_MARKER if resolve_mode(managed.FLOW) == MODE_ON else ""
    return ""


def _stripe_writes(sale: Sale) -> dict:
    """``updateStripeCheckoutMetadata``: newest row whose col C is the session id."""
    sid = sale.stripe_session_id
    if not sid or not re.match(r"^cs_(live|test)_", sid):
        return {}
    rows = _rows(MAIN_LEDGER_ID, f"{_q(STRIPE_TAB)}!A:P")
    for i in range(len(rows) - 1, 0, -1):
        if _cell(rows[i], STRIPE_SESSION) == sid.strip():
            r = i + 1
            out = {}
            if sale.shipping_provider:
                out[f"{col_letter(STRIPE_SHIPPING)}{r}"] = sale.shipping_provider
            if sale.tracking_number:
                out[f"{col_letter(STRIPE_TRACKING)}{r}"] = sale.tracking_number
            out[f"{col_letter(STRIPE_QR)}{r}"] = sale.qr_code
            return out
    logger.info("sales_capture: no Stripe checkout row for the session; nothing to sync")
    return {}


# --- claim / release / handle ------------------------------------------------------------


def claim(meta: IntakeMeta) -> None:
    """Append the stub whose col B (message id) the cron dedupes on, J = CLAIMED_BY."""
    row = [""] * SALES_WIDTH
    row[0] = meta.update_id
    row[QS_MESSAGE_ID] = meta.message_id
    row[QS_STATUS] = CLAIMED_BY
    sheets.append_row_raw(OPS_SHEET_ID, f"{_q(SALES_TAB)}!A:T", row)


def release(meta: IntakeMeta) -> None:
    """Hand the submission to the cron: blank A/B, J = RELEASED_BY. Only our own claim."""
    rows = _sales_rows()
    row = None
    for i in range(len(rows) - 1, 0, -1):
        if _cell(rows[i], 0) == meta.update_id:
            row = i + 1
            break
    if row is None:
        logger.warning("sales_capture: no claim row to release for %s", meta.update_id)
        return
    if _cell(rows[row - 1], QS_STATUS) != CLAIMED_BY:
        logger.error(
            "sales_capture: NOT releasing %s (row %s) -- already completed; re-exposing it "
            "would capture the sale twice",
            meta.update_id,
            row,
        )
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {"range": f"{_q(SALES_TAB)}!A{row}:B{row}", "values": [["", ""]]},
            {"range": f"{_q(SALES_TAB)}!J{row}", "values": [[RELEASED_BY]]},
        ],
    )


def open_claims() -> list[str]:
    """KAN-312: update ids whose stub is still exactly CLAIMED."""
    return [
        _cell(r, 0)
        for i, r in enumerate(_sales_rows())
        if i and _cell(r, QS_STATUS) == CLAIMED_BY and _cell(r, 0)
    ]


def _notify(plan: Plan) -> None:
    """``sendQrCodeNotification``. Skipped when no token is configured."""
    token = os.environ.get(TELEGRAM_TOKEN_ENV, "").strip()
    if not token or not plan.notify_chat_id:
        logger.info("sales_capture: Telegram notification skipped (no token or chat id)")
        return
    inventory = plan.sales_row[8] or "Unknown"
    text = (
        f"{plan.sale.qr_code}\n\n New QR code detected {inventory} by {plan.sold_by}. "
        "Recorded in the Google Sheet. \n\n"
        "Review here: https://truesight.me/physical-assets/serialized/sold"
    )
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": plan.notify_chat_id, "text": text},
            timeout=30,
        )
    except Exception:
        logger.exception("sales_capture: Telegram notification failed")


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in ``on`` mode write it into the claimed stub row."""
    if ctx.intake is None:
        raise RuntimeError("sales_capture: no intake meta -- nothing to complete")
    meta = ctx.intake
    plan = build_plan(meta, datetime.now(timezone.utc))
    if ctx.dry_run:
        return plan
    row = _stub_row(meta.update_id, meta.message_id)
    if row is None:
        raise RuntimeError(f"sales_capture: claim row for {meta.update_id} vanished")
    if plan.qr_cells:
        sheets.batch_update(
            MAIN_LEDGER_ID,
            [{"range": f"{_q(QR_TAB)}!{a1}", "values": [[v]]} for a1, v in plan.qr_cells.items()],
        )
    if plan.stripe_cells:
        # KAN-335: this tab is protected; only the ledger-manager SA is an editor.
        sheets.batch_update(
            MAIN_LEDGER_ID,
            [
                {"range": f"{_q(STRIPE_TAB)}!{a1}", "values": [[v]]}
                for a1, v in plan.stripe_cells.items()
            ],
            key_path=managed_ledger_key(),
        )
    sheets.batch_update(
        OPS_SHEET_ID,
        [{"range": f"{_q(SALES_TAB)}!A{row}:T{row}", "values": [plan.sales_row]}],
    )
    if plan.outcome == "CAPTURED":
        _notify(plan)
    logger.info("sales_capture: %s %s (row %s)", plan.outcome, plan.sale.qr_code, row)
    return plan


def dedupe_key(text: str) -> str:
    return parse(text).qr_code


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
