"""Book a non-AGL4 [SALES EVENT] onto its managed shipment ledger, native in Edgar (KAN-291).

Port of ``processNonAgl4Transactions`` in tokenomics
``google_app_scripts/1duQFfTO0Pj0lC4tPVNmMOhNOS1GvJgzqVxXbsEDu-eqt_64DwxvrOVyl/
sales_update_managed_agl_ledgers.js`` (the SALES_NON_AGL4 webhook), for the one sale this
submission captured. For a ``QR Code Sales`` row whose col G names a ledger other than agl4:

* the contract name comes from col G (``extractAglContractName``) and the ledger
  spreadsheet from ``Shipment Ledger Listing`` col L -> col AB, else by following the
  URL's redirects (``resolveRedirect``);
* a row that cannot be routed is BLOCKED exactly as the script blocks it -- J = BLOCKED,
  K = ``BLOCKED: <reason>`` -- a terminal state a human fixes;
* the idempotency guard (``qrCodesBookedIn_``) marks ACCOUNTED without appending when the
  ledger already carries a non-zero leg naming this QR;
* otherwise the script's three ``Transactions`` legs go out in ONE append::

    [date, message, sold-by,         -1,    inventory type,            'Assets']
    [date, message, cash collector,  price, 'USD',                     'Assets']
    [date, message, 'SunMint Tree Planting Contract - <name>', 1, 'Cacao Tree To Be Planted', 'Liability']

  and K = the landed rows (RAW text), J = ACCOUNTED.

Coexistence is the KAN-290 hand-over: with this flow ON, :mod:`.sales_capture` writes
J = :data:`BOOKING_MARKER` for such a sale, so the Apps Script tokenizer (which only takes
a blank J) never sees it. A row without the marker raises :class:`NotNativelyCaptured`
(SKIPPED) and the webhook fires as before. A failed append blanks J and fails the flow,
so the webhook books it; a hand-over left unbooked is released by the KAN-312 sweeper.

Like the script, the legs are written without a data-validation check: blocking a real
sale on a validation rule the script never applied would be a regression.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

import requests

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register, managed_ledger_key
from .sales_main_ledger import (
    OPS_SHEET_ID,
    QS_CASH,
    QS_DATE,
    QS_INVENTORY,
    QS_LEDGER,
    QS_MESSAGE,
    QS_MESSAGE_ID,
    QS_PRICE,
    QS_QR,
    QS_SOLD_BY,
    QS_STATUS,
    QS_UPDATE_ID,
    SALES_TAB,
    TELEGRAM_CHAT_ID,
    TELEGRAM_TOKEN_ENV,
    TREE_CURRENCY,
    _cell,
    _raw,
    _who,
)

logger = logging.getLogger("dao_protocol.native.sales_managed_ledger")

FLOW = "sales_managed_ledger"
TAG = "[SALES EVENT]"
GAS_ACTION = "processNonAgl4Transactions"

MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
LEDGER_LISTING_TAB = "Shipment Ledger Listing"
DEST_TAB = "Transactions"

BOOKING_MARKER = "EDGAR BOOKING (KAN-291)"
STATUS_ACCOUNTED = "ACCOUNTED"
STATUS_BLOCKED = "BLOCKED"
MAX_REDIRECTS = 10

_PREFIXES = ("https://agroverse.shop/", "https://truesight.me/sunmint/")
_NAME_RE = re.compile(r"^[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*$")
_JS_REDIRECTS = (
    re.compile(r"""window\.location\.(?:replace|href)\s*=\s*['"]([^'"]+)['"]""", re.I),
    re.compile(r"""window\.location\.replace\(['"]([^'"]+)['"]\)""", re.I),
    re.compile(r"""<meta\s+http-equiv=['"]refresh['"]\s+content=['"]\d+;url=([^'"]+)['"]""", re.I),
)
_SHEET_ID_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]+)")
_ITEM_RE = re.compile(r"-\s*Item:\s*([^\s\n]+)")


class NotNativelyCaptured(NotApplicable):
    """This submission's sale was not handed to this flow: the Apps Script books it."""


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def extract_agl_contract_name(url: object) -> str:
    """``extractAglContractName``: 'agl13' from the canonical or deep-link form, else ''."""
    if not isinstance(url, str):
        return ""
    trimmed = url.strip()
    rest = next((trimmed[len(p) :] for p in _PREFIXES if trimmed.startswith(p)), None)
    if rest is None:
        return ""
    parts = [seg for seg in rest.split("#")[0].split("?")[0].split("/") if seg]
    if not parts:
        return ""
    name = parts[0]
    if len(parts) > 1:
        name = parts[1 if parts[0].lower() == "shipments" else 0]
    name = re.sub(r"\.html?$", "", name, flags=re.I)
    if not _NAME_RE.match(name) or name.lower() == "index":
        return ""
    return name


def is_managed(ledger: object) -> bool:
    """A col G this flow (not the agl4 tokenizer) books: a value whose contract is not agl4."""
    return bool(str(ledger or "").strip()) and extract_agl_contract_name(ledger) != "agl4"


def _js_redirect(content: str) -> str:
    for pattern in _JS_REDIRECTS:
        m = pattern.search(content or "")
        if m:
            return m.group(1)
    return ""


def resolve_redirect(url: str) -> str:
    """``resolveRedirect``: Shipment Ledger Listing L -> AB, else follow the URL's redirects."""
    try:
        for row in sheets.get_values(MAIN_LEDGER_ID, f"{_q(LEDGER_LISTING_TAB)}!A2:AB") or []:
            if _cell(row, 11) and _cell(row, 11) == url.strip() and _cell(row, 27):
                return _cell(row, 27)
    except Exception as err:
        logger.warning("sales_managed_ledger: listing lookup failed (%s); following redirects", err)
    current = url
    try:
        for _ in range(MAX_REDIRECTS):
            resp = requests.get(current, allow_redirects=False, timeout=30)
            if 300 <= resp.status_code < 400:
                location = resp.headers.get("Location") or resp.headers.get("location")
                if not location:
                    target = _js_redirect(resp.text)
                    if not target:
                        return ""
                    current = urljoin(current, target)
                    continue
                current = location
                continue
            target = _js_redirect(resp.text)
            if not target:
                return current
            current = urljoin(current, target)
        logger.warning("sales_managed_ledger: more than %s redirects for %s", MAX_REDIRECTS, url)
        return ""
    except Exception as err:
        logger.warning("sales_managed_ledger: redirect resolution failed for %s: %s", url, err)
        return ""


def booked_qr_codes(ledger_id: str) -> set[str]:
    """``qrCodesBookedIn_``: QR codes with a NON-ZERO leg (col B ``- Item:``, col D amount)."""
    found: set[str] = set()
    for row in (
        sheets.get_values(ledger_id, f"{_q(DEST_TAB)}!B2:D", key_path=managed_ledger_key()) or []
    ):
        m = _ITEM_RE.search(_cell(row, 0))
        if not m:
            continue
        try:
            amount = float(str(_raw(row, 2)).replace(",", ""))
        except ValueError:
            continue
        if amount:
            found.add(m.group(1).strip())
    return found


def legs_for(row: list, contract: str) -> list[list]:
    """The script's ``destRowsToInsert`` for one QR Code Sales row."""
    date = _raw(row, QS_DATE) or ""
    message = _raw(row, QS_MESSAGE) or ""
    price = _raw(row, QS_PRICE) or 0
    inventory = _raw(row, QS_INVENTORY) or ""
    return [
        [date, message, _who(row, QS_SOLD_BY), -1, inventory, "Assets"],
        [date, message, _who(row, QS_CASH), price, "USD", "Assets"],
        [
            date,
            message,
            f"SunMint Tree Planting Contract - {contract}",
            1,
            TREE_CURRENCY,
            "Liability",
        ],
    ]


@dataclass
class Plan:
    outcome: str = ""  # DRY_RUN | ACCOUNTED | BLOCKED
    sales_row: int | None = None
    qr_code: str = ""
    contract: str = ""
    ledger_url: str = ""
    reason: str = ""
    legs: list = field(default_factory=list)
    lines: str = ""


def _sales_rows() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(SALES_TAB)}!A:Q") or []


def _row_for(update_id: str, message_id: str) -> tuple[int, list] | tuple[None, None]:
    rows = _sales_rows()
    for i in range(len(rows) - 1, 0, -1):
        r = rows[i]
        if _cell(r, QS_UPDATE_ID) == update_id and _cell(r, QS_MESSAGE_ID) == message_id:
            return i + 1, r
    return None, None


def _set(row: int, col: str, value) -> None:
    sheets.batch_update(
        OPS_SHEET_ID, [{"range": f"{_q(SALES_TAB)}!{col}{row}", "values": [[value]]}]
    )


def _telegram(text: str) -> None:
    token = os.environ.get(TELEGRAM_TOKEN_ENV, "").strip()
    if not token:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
            timeout=30,
        )
    except Exception:
        logger.exception("sales_managed_ledger: Telegram notification failed")


def _route(row: list) -> tuple[str, str, str, str]:
    """(contract, ledger url, ledger spreadsheet id, block reason) for a row."""
    value = _raw(row, QS_LEDGER)
    contract = extract_agl_contract_name(value)
    if not contract:
        return "", "", "", f'column G does not name a routable ledger: "{value}"'
    url = resolve_redirect(str(value))
    m = _SHEET_ID_RE.search(url or "")
    if not url or "docs.google.com/spreadsheets" not in url or not m:
        return (
            contract,
            url,
            "",
            f"ledger URL did not redirect to a spreadsheet (got: {url or 'nothing'})",
        )
    return contract, url, m.group(1), ""


def handle(ctx: NativeContext) -> Plan:
    """Book the sale this submission captured onto its managed ledger, if handed over."""
    if ctx.intake is None:
        raise NotNativelyCaptured("sales_managed_ledger: no intake meta")
    number, row = _row_for(ctx.intake.update_id, ctx.intake.message_id)
    if row is None:
        raise NotNativelyCaptured("sales_managed_ledger: no QR Code Sales row for this submission")
    if not ctx.dry_run and (
        _cell(row, QS_STATUS) != BOOKING_MARKER or not is_managed(_raw(row, QS_LEDGER))
    ):
        raise NotNativelyCaptured(
            f"sales_managed_ledger: row {number} was not handed over (J={_cell(row, QS_STATUS)!r})"
        )
    plan = Plan(sales_row=number, qr_code=_cell(row, QS_QR))
    plan.contract, plan.ledger_url, ledger_id, plan.reason = _route(row)
    if not plan.reason:
        try:
            booked = booked_qr_codes(ledger_id)
        except Exception as err:
            plan.reason = f"destination ledger unreachable ({err})"
    if plan.reason:
        plan.outcome = "DRY_RUN" if ctx.dry_run else STATUS_BLOCKED
        if not ctx.dry_run:
            _block(number, plan)
        return plan
    plan.legs = legs_for(row, plan.contract)
    if ctx.dry_run:
        plan.outcome = "DRY_RUN"
        return plan
    if plan.qr_code and plan.qr_code in booked:
        logger.info(
            "sales_managed_ledger: %s already on %s -- ACCOUNTED, no append",
            plan.qr_code,
            ledger_id,
        )
        _set(number, "J", STATUS_ACCOUNTED)
        plan.outcome = STATUS_ACCOUNTED
        return plan
    try:
        response = sheets.append_rows(
            ledger_id, f"{_q(DEST_TAB)}!A:F", plan.legs, key_path=managed_ledger_key()
        )
        landed = sheets.appended_rows(response)
        if len(landed) != len(plan.legs):
            raise RuntimeError(f"append reported rows {landed!r} for {len(plan.legs)} legs")
    except Exception:
        _set(number, "J", "")  # the script's webhook books it
        raise
    plan.lines = ",".join(str(n) for n in landed)
    sheets.update_cell_raw(OPS_SHEET_ID, f"{_q(SALES_TAB)}!K{number}", plan.lines)
    _set(number, "J", STATUS_ACCOUNTED)
    plan.outcome = STATUS_ACCOUNTED
    if plan.qr_code:
        _telegram(
            f"{plan.qr_code} \n\nTransactions for QR code ({plan.contract}) by {_who(row, QS_CASH)} "
            f"have been completed and recorded in the managed ledger. \n\nReview here: {plan.ledger_url}"
        )
    logger.info(
        "sales_managed_ledger: row %s ACCOUNTED on %s at %s", number, plan.contract, plan.lines
    )
    return plan


def _block(number: int, plan: Plan) -> None:
    """``blockRow_`` + ``notifyBlockedRows_`` for the one row: J = BLOCKED, K = the cause."""
    sheets.update_cell_raw(OPS_SHEET_ID, f"{_q(SALES_TAB)}!K{number}", f"BLOCKED: {plan.reason}")
    _set(number, "J", STATUS_BLOCKED)
    logger.warning("sales_managed_ledger: row %s BLOCKED -- %s", number, plan.reason)
    qr = f" · {plan.qr_code}" if plan.qr_code else ""
    _telegram(
        f"[BLOCKED] 1 sale row(s) on 'QR Code Sales' could not be routed to a ledger and were NOT booked:"
        f"\n\n  row {number}{qr} · {plan.reason}\n\nThese now read BLOCKED in column J with the cause in "
        "column K. They will not retry on their own - a human must fix the row. See KAN-208."
    )


def open_claims() -> list[str]:
    """KAN-312: update ids of rows still carrying the hand-over marker (never booked)."""
    return [
        _cell(r, QS_UPDATE_ID)
        for i, r in enumerate(_sales_rows())
        if i and _cell(r, QS_STATUS) == BOOKING_MARKER and _cell(r, QS_UPDATE_ID)
    ]


def release(meta: IntakeMeta) -> None:
    """KAN-312: blank col J of an unbooked hand-over so the Apps Script tokenizer books it."""
    rows = _sales_rows()
    for i in range(len(rows) - 1, 0, -1):
        if _cell(rows[i], QS_UPDATE_ID) == meta.update_id:
            if _cell(rows[i], QS_STATUS) == BOOKING_MARKER:
                _set(i + 1, "J", "")
            return
    logger.warning("sales_managed_ledger: no row to release for %s", meta.update_id)


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
