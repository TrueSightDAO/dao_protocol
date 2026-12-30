#!/usr/bin/env python3
"""[TREE PLANTING LINK EVENT] + [TREE PLANTING REJECT EVENT] native in Edgar (KAN-285).

Python port of ``processTreePlantingLinksFromTelegramChatLogs`` in tokenomics
``google_app_scripts/1UrBgqLnn.../process_tree_planting_link.js``.

Cron coexistence. ``process_qr_code_updates.js`` (L509) skips a row when its tracking tab
carries the chat-log row number **or** the update id. THIS file's cron is stricter: it
builds ONLY ``processedRowNumbers`` from **col A** (the Telegram Chat Logs row number --
``process_tree_planting_link.js`` ~L843-848, skip at ~L895). So the claim here publishes a
ROW NUMBER, not an update id: :func:`claim` predicts the row the intake append will land
on (verified empty first -- a guess is never allowed to point at a real event) and
:func:`_complete_tracking` rewrites col A from the row resolved via the message id.

On a tree link the "your tree has been planted" email goes to the QR owner (col L, the Apps
Script behaviour) and, separately, to the tree guardian (col AJ) when one is on file; col AB is
stamped when either is sent (:func:`_send_notifications`).

After a committed tree link Edgar issues the tree's certificate when a guardian name is on
file, and refreshes the lineage-assets cache (``certificates/tree_certificate.py``).

Not ported yet: the immediate ``tree-index-rebuild`` repository_dispatch fired by the reject path.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..certificates import tree_certificate
from ..services import tree_planted_notification as tree_mail
from ..sheets import base as sheets
from . import tree_planting
from .base import FlowSpec, IntakeMeta, NativeContext, register, managed_ledger_key

logger = logging.getLogger("dao_protocol.native.tree_planting_link")

FLOW = "tree_planting_link"
LINK_TAG = "[TREE PLANTING LINK EVENT]"
REJECT_TAG = "[TREE PLANTING REJECT EVENT]"
GAS_ACTION = "processTreePlantingLinksFromTelegramChatLogs"

# Ops spreadsheet (SOURCE_SHEET_URL): chat logs, tracking tab, SunMint rows, plots.
OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
TRACKING_TAB = "Tree Planting Link"
SUNMINT_TAB = "SunMint Tree Planting"
PLOTS_TAB = "SunMint Plots"

# Main DAO ledger (DESTINATION_SHEET_URL).
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
QR_TAB = "Agroverse QR codes"
OFFCHAIN_TAB = "offchain transactions"
CURRENCIES_TAB = "Currencies"
GOVERNORS_TAB = "Governors"
SENTINELS_TAB = "Contributors contact information"
SIGNATURES_TAB = "Contributors Digital Signatures"
LEDGER_LISTING_TAB = "Shipment Ledger Listing"
TRANSACTIONS_TAB = "Transactions"  # managed-ledger tab

PROCESSED_BY = "Edgar native (KAN-285)"
CLAIMED_BY = "Edgar native (KAN-285) - claimed"
RELEASED_BY = "Edgar native (KAN-285) - released to Apps Script"

QR_CODE_COL = 0
LEDGER_URL_COL = 2
STATUS_COL_DEST = 3
QR_CURRENCY_COL = 8  # I: the QR's own Currencies literal (per-currency tree charge)
TREE_PLANTING_DATE_COL = 13
LATITUDE_COL = 14
LONGITUDE_COL = 15
PHOTO_COL = 17
OWNER_EMAIL_COL = 11
NOTIFICATION_SENT_COL = 27
LINKED_PLOT_ID_COL = 28
GUARDIAN_NAME_COL = 29
GUARDIAN_EMAIL_COL = 35  # AJ: private, never published (KAN-251)

SM_UPDATE_ID_COL = 0
SM_MESSAGE_ID_COL = 3
SM_CONTRIBUTION_COL = 5
SM_STATUS_DATE_COL = 6
SM_PHOTO_COL = 8
SM_CONTRIBUTOR_COL = 9
SM_LATITUDE_COL = 10
SM_LONGITUDE_COL = 11
SM_STATUS_COL = 12
SM_LINKED_QR_COL = 17
SM_LINKED_AT_COL = 18
SM_SUBMISSION_SOURCE_COL = 20
SM_TXID_COL = 21

PLOT_ID_COL = 0
PLOT_STATUS_COL = 4
PLOT_FARMER_COL = 19

LISTING_URL_COL = 11
LISTING_RESOLVED_COL = 27
TREE_CHARGE_COL = 20  # Currencies col U (the per-tree INFRA charge)

CUSTOMER_LIABILITY_LITERAL = "Cacao Tree To Be Planted"
# GAS appendTreePlantingLedgerFulfillment_: a MAIN-routed link discharges the customer liability
# against the program account, "SunMint Tree Planting Contract - " + the last path segment of the
# QR's ledger URL (verified in the ledger: contributor "SunMint Tree Planting Contract - agl4").
CUSTOMER_PROGRAM_ACCOUNT_PREFIX = "SunMint Tree Planting Contract - "
POOL_LITERAL = "Cacao Tree Planted - Unassigned"
TRANSFER_CURRENCY = "USD"
CFR_PROGRAM_ACCOUNT = "CFR Anapu Farmer Payouts"
CFR_ORIGIN_HOST = "cfr.truesight.me"

# Ledger URLs whose sale-time "Cacao Tree To Be Planted" liability is booked on the MAIN ledger's
# offchain transactions tab (not on their own sub-ledger), so no cash transfer is needed:
# verbatim from TPL_MAIN_LEDGER_LEDGER_URLS (process_tree_planting_link.js L62-65).
MAIN_LEDGER_LEDGER_URLS: tuple[str, ...] = (
    "https://agroverse.shop/agl4",
    "https://truesight.me/sunmint/main",
)

TRACKING_HEADERS = [
    "Row Number",
    "Telegram Update ID",
    "QR Code",
    "SunMint Submission Message ID",
    "Outcome",
    "Reason",
    "Processed Timestamp",
    "Updated By",
]


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _col_letter(idx: int) -> str:
    """0-based column index -> A1 letters ("A", ..., "Z", "AA", "AC")."""
    if idx < 0:
        return ""
    letters = ""
    idx += 1
    while idx:
        idx, rem = divmod(idx - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _spreadsheet_id_from_url(url: str) -> str:
    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})", str(url or ""))
    return m.group(1) if m else ""


@dataclass
class Event:
    qr_code: str = ""
    sunmint_message_id: str = ""
    sunmint_txid: str = ""
    plot_id: str = ""
    updated_by: str = ""
    public_signature: str = ""
    reason: str = ""
    is_reject: bool = False


def normalize_message(raw: str) -> str:
    """CRLF, unicode dashes and NBSP -> what the Apps Script line regexes expect."""
    m = str(raw or "")
    m = re.sub(r"^\ufeff", "", m)
    m = m.replace("\r\n", "\n").replace("\r", "\n")
    m = re.sub(r"[\u2013\u2014\u2212\u2010\u2011]", "-", m)
    return m.replace("\u00a0", " ")


def _first(text: str, pattern: str) -> str:
    m = re.search(pattern, text, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def parse(text: str) -> Event:
    """Same fields from the same regexes as ``extractTreePlantingLinkInfo_``."""
    m = normalize_message(text)
    return Event(
        qr_code=_first(m, r"-\s+QR Code:\s*([^\n]+)"),
        sunmint_message_id=_first(m, r"-\s+SunMint Submission Message ID:\s*([^\n]+)"),
        sunmint_txid=_first(m, r"-\s+SunMint Submission Transaction ID:\s*([^\n]+)"),
        plot_id=_first(m, r"-\s+Plot ID:\s*([^\n]+)"),
        updated_by=_first(m, r"-\s+Updated by:\s*([^\n]+)"),
        public_signature=_first(m, r"My Digital Signature:\s*([^\n]+)"),
        reason=_first(m, r"-\s+Reason:\s*([^\n]+)"),
        is_reject=REJECT_TAG in m,
    )


def resolve_operator_name(public_signature: str) -> str:
    """Name whose registered public signature matches ('' when none)."""
    want = str(public_signature or "").strip()
    if not want:
        return ""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(SIGNATURES_TAB)}!A:E") or []
    for i, row in enumerate(rows):
        if i and _cell(row, 4) == want:
            return _cell(row, 0)
    return ""


def _name_in_tab(tab: str, name: str) -> list | None:
    wanted = str(name or "").strip().lower()
    if not wanted:
        return None
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(tab)}!A:Z") or []
    for i, row in enumerate(rows):
        if i and _cell(row, 0).lower() == wanted:
            return row
    return None


def is_governor(name: str) -> bool:
    return _name_in_tab(GOVERNORS_TAB, name) is not None


def is_sentinel(name: str) -> bool:
    row = _name_in_tab(SENTINELS_TAB, name)
    return row is not None and _cell(row, 22).upper() == "TRUE"


def is_authorized_operator(name: str) -> bool:
    return is_governor(name) or is_sentinel(name)


def normalize_ledger_url(url: str) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    u = re.sub(r"[?#].*$", "", u)
    u = re.sub(r"/index\.html?$", "", u, flags=re.IGNORECASE)
    u = re.sub(r"/shipments(?=/|$)", "", u, flags=re.IGNORECASE)
    return re.sub(r"/+$", "", u).lower()


def resolve_managed_ledger(ledger_url: str) -> str:
    """Resolved spreadsheet URL for a QR's ledger URL, via ``Shipment Ledger Listing``."""
    want = normalize_ledger_url(ledger_url)
    if not want:
        return ""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(LEDGER_LISTING_TAB)}!A:AB") or []
    matched_unresolved = False
    for i, row in enumerate(rows):
        if not i:
            continue
        row_url = _cell(row, LISTING_URL_COL)
        if not row_url or normalize_ledger_url(row_url) != want:
            continue
        resolved = _cell(row, LISTING_RESOLVED_COL)
        if resolved:
            return resolved
        matched_unresolved = True
    if matched_unresolved:
        logger.warning("tree_planting_link: %r matched but col AB is blank", ledger_url)
    else:
        logger.warning("tree_planting_link: no Shipment Ledger Listing row for %r", ledger_url)
    return ""


def normalize_amount(raw: object) -> float:
    """``"1.5 BRL"`` / ``"1,200"`` -> float; ``nan`` when nothing numeric (fail closed)."""
    if isinstance(raw, bool):
        return float("nan")
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw if raw is not None else "").replace(",", "").strip()
    if not s:
        return float("nan")
    m = re.match(r"[-+]?[0-9]*\.?[0-9]+", s)
    return float(m.group(0)) if m else float("nan")


def resolve_tree_charge(tree_literal: str) -> float:
    """Per-tree INFRA charge from ``Currencies`` col U, keyed by the literal (nan = unbookable)."""
    key = str(tree_literal or "").strip().lower()
    if not key:
        return float("nan")
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CURRENCIES_TAB)}!A:U") or []
    for i, row in enumerate(rows):
        if i and _cell(row, 0).lower() == key:
            return normalize_amount(_cell(row, TREE_CHARGE_COL))
    return float("nan")


def resolve_source(farmer_contributor: str) -> str:
    """'pool' when the farmer has an open unassigned-planted unit on main, else 'committed'."""
    if not str(farmer_contributor or "").strip():
        return "committed"
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:E") or []
    balance = 0.0
    for i, row in enumerate(rows):
        if not i or _cell(row, 4) != POOL_LITERAL:
            continue
        if _cell(row, 2) != str(farmer_contributor).strip():
            continue
        try:
            balance += float(_cell(row, 3) or 0)
        except ValueError:
            continue
    return "pool" if balance >= 1 else "committed"


@dataclass
class Leg:
    target: str  # 'main' | 'qr'
    amount: float
    literal: str
    kind: str  # 'inventory' | 'cash'
    contributor: str
    category: str


def compute_legs(
    customer_contributor: str,
    farmer_contributor: str,
    source: str,
    amount: float | None,
    qr_routes_to_main: bool,
) -> list[Leg]:
    """The link-time ledger effect (``tplComputeLegs_``). ``[]`` when not bookable."""
    customer = str(customer_contributor or "").strip()
    farmer = str(farmer_contributor or "").strip()
    if not customer or not farmer:
        return []
    cust_target = "main" if qr_routes_to_main else "qr"
    legs = [
        Leg(
            target=cust_target,
            amount=-1,
            literal=CUSTOMER_LIABILITY_LITERAL,
            kind="inventory",
            contributor=customer,
            category="" if cust_target == "main" else "Liability",
        )
    ]
    if source == "pool":
        legs.append(Leg("main", -1, POOL_LITERAL, "inventory", farmer, "N"))
    if not qr_routes_to_main and amount is not None:
        value = normalize_amount(amount)
        if not value > 0 or value == float("inf"):
            return []
        legs.append(Leg("qr", -value, TRANSFER_CURRENCY, "cash", farmer, "Assets"))
        legs.append(Leg("main", value, TRANSFER_CURRENCY, "cash", farmer, "Assets"))
    return legs


def customer_contributor(operator: str, ledger_url: str, routes_to_main: bool) -> str:
    """Who discharges the sale-time customer liability on this link.

    Mirrors ``appendTreePlantingLedgerFulfillment_``: a main-routed QR books the leg against
    ``"SunMint Tree Planting Contract - " + ledgerName`` where ledgerName is the last path
    segment of the QR's ledger URL (falling back to ``main`` when the URL is empty, matching
    GAS's ``|| 'main'``); every other route keeps the operator.
    """
    if not routes_to_main:
        return operator
    parts = [part for part in str(ledger_url or "").strip().split("/") if part]
    return CUSTOMER_PROGRAM_ACCOUNT_PREFIX + (parts[-1] if parts else "main")


def resolve_sunmint_row(rows: list, txid: str, message_id: str) -> tuple[int, str]:
    """(1-based row, reason). txid first (stable), then the legacy message-id fallback.

    A txid is NOT unique (double-ingested twins share it): prefer the single non-INVALID
    hit and fail closed when more than one is live rather than link a sold bag to the
    wrong tree.
    """
    txid = str(txid or "").strip()
    message_id = str(message_id or "").strip()

    def status(ri: int) -> str:
        return _cell(rows[ri - 1], SM_STATUS_COL).upper()

    if txid:
        hits = [k + 1 for k in range(1, len(rows)) if _cell(rows[k], SM_TXID_COL) == txid]
        if len(hits) == 1:
            return hits[0], ""
        if hits:
            live = [ri for ri in hits if status(ri) != "INVALID"]
            if len(live) == 1:
                return live[0], ""
            if not live:
                return -1, "all rows sharing this transaction id are INVALID"
            return -1, "ambiguous transaction id (multiple non-INVALID rows share it)"
    if message_id:
        for k in range(1, len(rows)):
            if _cell(rows[k], SM_MESSAGE_ID_COL) == message_id:
                return k + 1, ""
    return -1, "SunMint submission not found (txid and message id both unmatched)"


def resolve_plot(plot_id: str) -> tuple[str, str] | None:
    """(plot id, farmer) from the plot REGISTRY, or None (unregistered / retracted)."""
    want = str(plot_id or "").strip()
    if not want:
        return None
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(PLOTS_TAB)}!A:T") or []
    for i, row in enumerate(rows):
        if not i or _cell(row, PLOT_ID_COL) != want:
            continue
        if _cell(row, PLOT_STATUS_COL).lower() == "invalid":
            return None
        farmer = _cell(row, PLOT_FARMER_COL)
        return (want, farmer) if farmer else None
    return None


def source_host(value: str) -> str:
    s = str(value or "").strip()
    if not s:
        return ""
    m = re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://([^/\s?#]+)", s)
    host = m.group(1) if m else s.split("/")[0]
    return re.sub(r":\d+$", "", host).lower()


def is_cfr_sunmint_row(row: list) -> bool:
    """True when a SunMint row came from the cfr.truesight.me form (col U, else col F)."""
    if source_host(_cell(row, SM_SUBMISSION_SOURCE_COL)) == CFR_ORIGIN_HOST:
        return True
    payload = _cell(row, SM_CONTRIBUTION_COL)
    m = re.search(r"^- Submission Source:\s*(\S+)", payload, re.MULTILINE)
    return bool(m) and source_host(m.group(1)) == CFR_ORIGIN_HOST


def farmer_for_sunmint_row(row: list) -> str:
    """CFR plantings carry no verified contributor -> the named program account."""
    if is_cfr_sunmint_row(row):
        return CFR_PROGRAM_ACCOUNT
    return _cell(row, SM_CONTRIBUTOR_COL)


@dataclass
class Plan:
    """What one submission writes. Returned in every mode (shadow evidence)."""

    qr_code: str
    outcome: str = ""
    reason: str = ""
    description: str = ""
    qr_row: int | None = None
    sunmint_row: int | None = None
    cells: dict[str, object] = field(default_factory=dict)
    sunmint_cells: dict[str, object] = field(default_factory=dict)
    legs: list[Leg] = field(default_factory=list)
    qr_ledger_id: str = ""
    refused: list[str] = field(default_factory=list)
    tracking: dict[str, object] = field(default_factory=dict)
    planting: "tree_mail.Planting | None" = None
    owner_email: str = ""
    guardian_email: str = ""
    guardian_name: str = ""
    qr_currency: str = ""
    notified: dict[str, str] = field(default_factory=dict)
    certificate: dict[str, object] = field(default_factory=dict)
    map_refresh: bool | None = None  # tree-index rebuild ping result; None = not needed


def _refuse(plan: Plan, reason: str) -> Plan:
    plan.outcome = "REJECTED"
    plan.reason = reason
    plan.refused.append(reason)
    return plan


def _qr_row(rows: list, qr_code: str) -> int | None:
    for i, row in enumerate(rows):
        if i and _cell(row, QR_CODE_COL) == qr_code:
            return i + 1
    return None


def build_plan(event: Event, now: str) -> Plan:
    """Decide, and describe every cell / leg, without writing anything."""
    plan = Plan(qr_code=event.qr_code, description=event.updated_by, tracking={"G": now})

    if not event.qr_code or not (event.sunmint_message_id or event.sunmint_txid or event.plot_id):
        return _refuse(
            plan, "Missing QR Code, or neither a SunMint Submission Message ID nor a Plot ID"
        )

    operator = resolve_operator_name(event.public_signature)
    if not operator or not is_authorized_operator(operator):
        return _refuse(plan, "Signer is not a registered governor or sentinel")
    plan.tracking["H"] = PROCESSED_BY

    if event.is_reject:
        return _build_reject(plan, event, operator)

    qr_rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(QR_TAB)}!A:AJ") or []
    qr_row = _qr_row(qr_rows, event.qr_code)
    if qr_row is None:
        return _refuse(plan, "QR code not found")
    plan.qr_row = qr_row
    row = qr_rows[qr_row - 1]
    plan.owner_email = _cell(row, OWNER_EMAIL_COL)
    plan.guardian_email = _cell(row, GUARDIAN_EMAIL_COL)
    plan.guardian_name = _cell(row, GUARDIAN_NAME_COL)
    plan.qr_currency = _cell(row, QR_CURRENCY_COL)
    status = _cell(row, STATUS_COL_DEST).upper()
    if status not in ("SOLD", "TREE_PLANTING_FUNDS_TRANSFERRED"):
        return _refuse(
            plan, f'QR status is "{status}", expected SOLD or TREE_PLANTING_FUNDS_TRANSFERRED'
        )

    ledger_url = _cell(row, LEDGER_URL_COL)
    resolved = resolve_managed_ledger(ledger_url)
    if not resolved:
        return _refuse(plan, f'Could not resolve managed ledger for "{ledger_url}"')
    plan.qr_ledger_id = _spreadsheet_id_from_url(resolved)
    routes_to_main = str(ledger_url).strip() in MAIN_LEDGER_LEDGER_URLS

    if not event.sunmint_message_id and event.plot_id:
        return _build_plot_link(plan, event, operator, routes_to_main, ledger_url)
    return _build_tree_link(plan, event, operator, routes_to_main, ledger_url)


def _charge_or_refuse(plan: Plan, routes_to_main: bool) -> tuple[float | None, bool]:
    """A main-routed QR needs no transfer; anything else must resolve a charge (fails CLOSED)."""
    if routes_to_main:
        return None, True
    # A currency may carry its own per-tree charge in Currencies col U (e.g. the
    # Butterfly Effect pledge, sold at USD 1 per tree, discharges USD 1 -- not the
    # default). Blank/unpriced -> the program-wide "Cacao Tree To Be Planted" charge.
    charge = resolve_tree_charge(plan.qr_currency) if plan.qr_currency else float("nan")
    if not charge > 0:
        charge = resolve_tree_charge(CUSTOMER_LIABILITY_LITERAL)
    if not charge > 0:
        _refuse(plan, f'Tree charge unbookable (Currencies col U, "{CUSTOMER_LIABILITY_LITERAL}")')
        return None, False
    return charge, True


def _build_plot_link(
    plan: Plan, event: Event, operator: str, routes_to_main: bool, ledger_url: str
) -> Plan:
    plot = resolve_plot(event.plot_id)
    if plot is None:
        return _refuse(plan, f'Plot "{event.plot_id}" not found, invalidated, or missing Farmer')
    plot_id, farmer = plot
    charge, ok = _charge_or_refuse(plan, routes_to_main)
    if not ok:
        return plan
    plan.cells = {
        f"{_col_letter(STATUS_COL_DEST)}{plan.qr_row}": "ASSIGNED_TO_TREE",
        f"{_col_letter(LINKED_PLOT_ID_COL)}{plan.qr_row}": plot_id,
    }
    customer = customer_contributor(operator, ledger_url, routes_to_main)
    plan.legs = compute_legs(customer, farmer, resolve_source(farmer), charge, routes_to_main)
    plan.outcome = "LINKED"
    plan.reason = "" if plan.legs else "Ledger fulfillment not booked - see log"
    return plan


def _build_tree_link(
    plan: Plan, event: Event, operator: str, routes_to_main: bool, ledger_url: str
) -> Plan:
    charge, ok = _charge_or_refuse(plan, routes_to_main)
    if not ok:
        return plan
    sunmint = sheets.get_values(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!A:V") or []
    sunmint_row, reason = resolve_sunmint_row(sunmint, event.sunmint_txid, event.sunmint_message_id)
    if sunmint_row == -1:
        return _refuse(plan, "SunMint submission not found: " + reason)
    plan.sunmint_row = sunmint_row
    row = sunmint[sunmint_row - 1]
    status = _cell(row, SM_STATUS_COL).upper()
    if status != "NEW":
        return _refuse(plan, f'SunMint submission status is "{status}", expected NEW')
    marker = "G"
    plan.cells = {
        f"{_col_letter(STATUS_COL_DEST)}{plan.qr_row}": "ASSIGNED_TO_TREE",
        f"{_col_letter(TREE_PLANTING_DATE_COL)}{plan.qr_row}": _cell(row, SM_STATUS_DATE_COL),
        f"{_col_letter(LATITUDE_COL)}{plan.qr_row}": _cell(row, SM_LATITUDE_COL),
        f"{_col_letter(LONGITUDE_COL)}{plan.qr_row}": _cell(row, SM_LONGITUDE_COL),
        f"{_col_letter(PHOTO_COL)}{plan.qr_row}": _cell(row, SM_PHOTO_COL),
    }
    plan.sunmint_cells = {
        f"{_col_letter(SM_STATUS_COL)}{sunmint_row}": "LINKED",
        f"{_col_letter(SM_LINKED_QR_COL)}{sunmint_row}": plan.qr_code,
        f"{_col_letter(SM_LINKED_AT_COL)}{sunmint_row}": plan.tracking[marker],
    }
    plan.planting = tree_mail.Planting(
        qr_code=plan.qr_code,
        planting_date=_cell(row, SM_STATUS_DATE_COL),
        latitude=_cell(row, SM_LATITUDE_COL),
        longitude=_cell(row, SM_LONGITUDE_COL),
        photo_url=_cell(row, SM_PHOTO_COL),
    )
    farmer = farmer_for_sunmint_row(row) or operator
    customer = customer_contributor(operator, ledger_url, routes_to_main)
    plan.legs = compute_legs(customer, farmer, resolve_source(farmer), charge, routes_to_main)
    plan.outcome = "LINKED"
    plan.reason = "" if plan.legs else "Ledger fulfillment not booked - see log"
    return plan


def _build_reject(plan: Plan, event: Event, operator: str) -> Plan:
    """Invalidate EVERY SunMint row carrying the tree id (a duplicate NEW twin is how a
    rejected tree came back on reload)."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!A:V") or []
    tree_id = event.sunmint_message_id
    hits = []
    for k in range(1, len(rows)):
        row = rows[k]
        by_id = bool(tree_id) and (
            _cell(row, SM_MESSAGE_ID_COL) == tree_id or _cell(row, SM_UPDATE_ID_COL) == tree_id
        )
        by_txid = bool(event.sunmint_txid) and _cell(row, SM_TXID_COL) == event.sunmint_txid
        if by_id or by_txid:
            hits.append(k + 1)
    if not hits:
        return _refuse(plan, "SunMint submission not found (reject path)")
    invalidated = []
    for ri in hits:
        if _cell(rows[ri - 1], SM_STATUS_COL).upper() in ("NEW", "LINKED"):
            invalidated.append(ri)
            plan.sunmint_cells[f"{_col_letter(SM_STATUS_COL)}{ri}"] = "INVALID"
    if not invalidated:
        return _refuse(plan, "All SunMint rows for submission already INVALID (reject path)")
    plan.outcome = "REJECTED"
    plan.reason = event.reason or (
        f"Marked invalid by governor (rows {', '.join(map(str, invalidated))})"
    )
    logger.info("tree_planting_link: %s INVALID on rows %s by %s", tree_id, invalidated, operator)
    return plan


def _tracking_rows() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(TRACKING_TAB)}!A:H") or []


def _tracking_row_for(update_id: str) -> int | None:
    want = str(update_id or "").strip()
    if not want:
        return None
    for i, row in enumerate(_tracking_rows()):
        if i and _cell(row, 1) == want:
            return i + 1
    return None


def _next_chat_log_row() -> int:
    return len(sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A:A") or []) + 1


def _chat_log_row_is_empty(row: int) -> bool:
    got = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A{row}:A{row}") or [[""]]
    return not _cell(got[0] if got else [""], 0)


def _chat_log_row_for(message_id: str) -> int | None:
    needle = str(message_id or "").strip()
    if not needle:
        return None
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A:F") or []
    for i, row in enumerate(rows):
        if i and any(_cell(row, c) == needle for c in range(len(row))):
            return i + 1
    return None


def claim(meta: IntakeMeta) -> None:
    """Publish the cron's dedupe key (col A = chat-log row number) before the intake row exists."""
    event = parse(meta.text)
    predicted = _next_chat_log_row()
    if not _chat_log_row_is_empty(predicted):
        raise RuntimeError(
            f"tree_planting_link: chat-log row {predicted} is already occupied -- "
            f"cannot publish a dedupe key the cron honours for {meta.update_id}"
        )
    sheets.append_row_raw(
        OPS_SHEET_ID,
        f"{_q(TRACKING_TAB)}!A:H",
        [
            predicted,
            meta.update_id,
            event.qr_code,
            event.sunmint_message_id or event.sunmint_txid or event.plot_id,
            "",
            "",
            _now_iso(),
            CLAIMED_BY,
        ],
    )


def open_claims() -> list[str]:
    """KAN-312: update ids whose tracking row is still exactly CLAIMED (col H)."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(TRACKING_TAB)}!A2:H") or []
    return [_cell(row, 1) for row in rows if _cell(row, 7) == CLAIMED_BY and _cell(row, 1)]


def release(meta: IntakeMeta) -> None:
    """Blank col A/B so the Apps Script cron processes this submission instead."""
    row = _tracking_row_for(meta.update_id)
    if row is None:
        logger.warning("tree_planting_link: no claim row to release for %s", meta.update_id)
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {"range": f"{_q(TRACKING_TAB)}!A{row}:B{row}", "values": [["", ""]]},
            {"range": f"{_q(TRACKING_TAB)}!H{row}", "values": [[RELEASED_BY]]},
        ],
    )


def _correct_claim_row(meta: IntakeMeta) -> int:
    """Rewrite col A of the claim row with the REAL Telegram Chat Logs row number.

    ``claim()`` can only publish a *predicted* row number -- the intake row does not
    exist yet. By the time ``handle()`` runs the row does exist, and its number is what
    the Apps Script cron's ``processedRowNumbers`` set actually matches on. So it is
    corrected before any ledger leg is booked: while col A still holds the prediction
    the cron could replay an event whose money has already moved. Raises when the intake
    row cannot be found, so the runner releases the claim instead of leaving the stale
    prediction in place.
    """
    row = _tracking_row_for(meta.update_id)
    if row is None:
        raise RuntimeError(f"claim row for {meta.update_id} vanished")
    chat_row = _chat_log_row_for(meta.message_id)
    if chat_row is None:
        # GENERAL CHECK (never strand / never replay): col A is what the Apps Script cron's
        # processedRowNumbers matches on. Leaving the PREDICTED number there does not strand
        # the event -- it makes the cron fail to recognise it as processed and replay it,
        # appending the legs a second time. Raise instead: the runner's documented contract
        # is that ANY exception releases the claim, so the cron picks the event up normally.
        raise RuntimeError(
            f"intake row for {meta.message_id} not found -- refusing to leave a stale "
            "predicted chat-log row number in col A"
        )
    sheets.batch_update(
        OPS_SHEET_ID,
        [{"range": f"{_q(TRACKING_TAB)}!A{row}", "values": [[chat_row]]}],
    )
    return row


def _complete_tracking(meta: IntakeMeta, plan: Plan) -> None:
    """Finish the claim row (outcome, reason, tracking cells). Col A is written earlier."""
    row = _tracking_row_for(meta.update_id)
    if row is None:
        raise RuntimeError(f"claim row for {meta.update_id} vanished")
    data = [
        {"range": f"{_q(TRACKING_TAB)}!C{row}", "values": [[plan.qr_code]]},
        {"range": f"{_q(TRACKING_TAB)}!E{row}", "values": [[plan.outcome]]},
        {"range": f"{_q(TRACKING_TAB)}!F{row}", "values": [[plan.reason]]},
    ]
    for key, value in plan.tracking.items():
        if len(key) == 1:
            data.append({"range": f"{_q(TRACKING_TAB)}!{key}{row}", "values": [[value]]})
        else:
            logger.warning("tree_planting_link: tracking key %r ignored", key)
    sheets.batch_update(OPS_SHEET_ID, data)


def _write_legs(plan: Plan) -> int:
    """Append each leg. No rollback: Sheets has no cross-sheet transaction."""
    written = 0
    for leg in plan.legs:
        if leg.target == "main":
            sheets.append_row_raw(
                MAIN_LEDGER_ID,
                f"{_q(OFFCHAIN_TAB)}!A:G",
                [
                    plan.tracking.get("G", ""),
                    plan.description,
                    leg.contributor,
                    leg.amount,
                    leg.literal,
                    "",
                    "N" if leg.kind == "inventory" else "",
                ],
            )
        else:
            if not plan.qr_ledger_id:
                logger.error("tree_planting_link: no QR ledger id for a qr-target leg")
                break
            sheets.append_row_raw(
                plan.qr_ledger_id,
                f"{_q(TRANSACTIONS_TAB)}!A:F",
                [
                    plan.tracking.get("G", ""),
                    plan.description,
                    leg.contributor,
                    leg.amount,
                    leg.literal,
                    leg.category or "Assets",
                ],
                key_path=managed_ledger_key(),
            )
        written += 1
    return written


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in ``on`` mode write it and complete the claim row."""
    event = parse(ctx.text)
    plan = build_plan(event, _now_iso())
    plan.description = ctx.text
    if ctx.dry_run:
        return plan
    if ctx.intake is not None:
        _correct_claim_row(ctx.intake)  # the cron's replay guard lands first
    if plan.legs and not _write_legs(plan):
        plan.reason = plan.reason or "Ledger fulfillment not booked - see log"
    if plan.sunmint_cells:
        sheets.batch_update(
            OPS_SHEET_ID,
            [
                {"range": f"{_q(SUNMINT_TAB)}!{a1}", "values": [[v]]}
                for a1, v in plan.sunmint_cells.items()
            ],
        )
    if plan.cells:
        sheets.batch_update(
            MAIN_LEDGER_ID,
            [{"range": f"{_q(QR_TAB)}!{a1}", "values": [[v]]} for a1, v in plan.cells.items()],
        )
    if ctx.intake is not None:
        _complete_tracking(ctx.intake, plan)
    _send_notifications(plan)
    _issue_certificate(plan)
    _refresh_map(plan)
    for refusal in plan.refused:
        logger.info("tree_planting_link: %s REFUSED -- %s", plan.qr_code, refusal)
    return plan


def _issue_certificate(plan: Plan) -> None:
    """A committed TREE link: issue the certificate (if the guardian is named) and refresh
    the lineage-assets cache. Plot-only links have no tree to certify; rejects link nothing.
    Never raises (tree_certificate swallows and reports)."""
    if plan.planting is None or plan.qr_row is None or plan.outcome != "LINKED":
        return
    plan.certificate = tree_certificate.issue_for_qr(plan.qr_code, sync_always=True)
    logger.info("tree_planting_link: %s certificate %s", plan.qr_code, plan.certificate)


def _refresh_map(plan: Plan) -> None:
    """A link or reject changed a SunMint row's status: ask sunmint to rebuild
    trees/index.geojson now, so the impact map (truesight.me/sunmint.html?qr=<qr>) shows
    the tree's new status and QR the same minute instead of after the daily rebuild.
    The GAS this replaced pinged on every event; the native port only pinged on planting.
    Best-effort: ping_tree_index_rebuild never raises."""
    if not plan.sunmint_cells:
        return
    plan.map_refresh = tree_planting.ping_tree_index_rebuild()
    logger.info("tree_planting_link: %s tree-index rebuild ping %s", plan.qr_code, plan.map_refresh)


def _send_notifications(plan: Plan) -> None:
    """Email the owner and guardian after a committed tree link; stamp col AB on any send."""
    if plan.planting is None or plan.qr_row is None:
        return
    plan.notified = tree_mail.notify(
        plan.planting, plan.owner_email, plan.guardian_email, plan.guardian_name
    )
    if "sent" in plan.notified.values():
        sheets.batch_update(
            MAIN_LEDGER_ID,
            [
                {
                    "range": f"{_q(QR_TAB)}!{_col_letter(NOTIFICATION_SENT_COL)}{plan.qr_row}",
                    "values": [[_now_iso()]],
                }
            ],
        )
    logger.info("tree_planting_link: %s notifications %s", plan.qr_code, plan.notified)


def dedupe_key(text: str) -> str:
    return parse(text).qr_code or ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(LINK_TAG, REJECT_TAG),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
