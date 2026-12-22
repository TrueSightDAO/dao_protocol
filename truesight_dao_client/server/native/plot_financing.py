#!/usr/bin/env python3
"""[PLOT FINANCING EVENT] native in Edgar (KAN-288).

Port of ``tokenomics/google_app_scripts/1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT/
process_plot_financing_event_telegram_logs.js`` (``processPlotFinancingEventsFromTelegramChatLogs``).

A cash ADVANCE from the DAO that finances N trees on a SunMint plot. Per event GAS:

  1. resolves the plot's row in the ops workbook's 'SunMint Plots' (col A = Plot ID) --
     absent -> nothing booked, status LEDGER_NOT_BOOKED / PLOT_NOT_FOUND;
  2. books TWO legs on the MAIN ledger's 'offchain transactions' (A:G):
       [now, desc, farmer, -amount, currency,                          '', '' ]
       [now, desc, farmer,  N,      'Cacao Tree Planted - Unassigned', '', 'N']
     where desc = '[PLOT FINANCING EVENT] <bank ref> - plot <plot id>' -- strictly
     positive amount and tree count and a non-blank currency, else nothing is booked
     (BAD_AMOUNT_TREE_COUNT_OR_CURRENCY);
  3. seeds 'SunMint Plots' col T (Farmer) with the event's farmer when col T is blank --
     never overwrites;
  4. appends a 'Plot Financing' tracking row (12 cols, PF_TRACKING_HEADERS);
  5. stamps 'Telegram Chat Logs' col R of the intake row with
     'PROCESSED:PLOT_FINANCING_EVENT' -- the cron's ONLY dedupe gate.

Claim. That col R marker is on the intake row itself, which does not exist when a
flow claims. So this flow declares ``intake_marker``: the submit route writes the
marker into col R as the intake row is appended (one write, no window for the
hourly cron). ``claim`` itself writes nothing. ``release`` blanks col R again so the
cron books the event; ``open_claims`` lists Edgar-stamped rows with no tracking row.

Two deliberate differences from GAS, both fail-safe:

* the two legs go out in ONE ``values.append`` (contiguous, all-or-nothing) instead of
  two ``appendRow`` calls that GAS could leave half-written;
* a failure BEFORE the legs land raises, so the runner releases col R and the cron
  books the event. After the legs land nothing raises: a seed or tracking failure is
  logged, because releasing then would let the cron book the money a second time.

Authorization: none, as in GAS -- any signature-verified contributor may submit this
event. Kept for parity; flagged to the governor on KAN-288.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.plot_financing")

FLOW = "plot_financing"
TAG = "[PLOT FINANCING EVENT]"
GAS_ACTION = "processPlotFinancingEventsFromTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CHAT_LOGS_TAB = "Telegram Chat Logs"
OFFCHAIN_TAB = "offchain transactions"
PLOTS_TAB = "SunMint Plots"
TRACKING_TAB = "Plot Financing"

PLOTS_PLOT_ID_COL = 0  # A
PLOTS_FARMER_COL = 19  # T

PROCESSED_MARKER = "PROCESSED:PLOT_FINANCING_EVENT"
SCAN_BATCH = 200  # PF_SCAN_BATCH: the cron only looks at the last 200 intake rows
PLANTED_UNASSIGNED = "Cacao Tree Planted - Unassigned"
CASH_IS_REVENUE = ""
INVENTORY_IS_REVENUE = "N"

STATUS_BOOKED = "BOOKED"
STATUS_NOT_BOOKED = "LEDGER_NOT_BOOKED"
REASON_PLOT_NOT_FOUND = "PLOT_NOT_FOUND"
REASON_BAD_INPUT = "BAD_AMOUNT_TREE_COUNT_OR_CURRENCY"

# GAS `new Date()` lands as a date-time in EACH spreadsheet's own zone. Written
# USER_ENTERED in that zone's wall time it parses to the same serial (zones read live).
LEDGER_TZ = ZoneInfo("America/Los_Angeles")  # main ledger
OPS_TZ = ZoneInfo("America/Buenos_Aires")  # ops workbook (tracking tab)

TRACKING_HEADERS = [
    "Submitted At",
    "Telegram Update ID",
    "Telegram Message ID",
    "Plot ID",
    "Farmer",
    "Tree Count",
    "Amount",
    "Currency",
    "Bank Ref",
    "Receipt URL",
    "Status",
    "Error Message",
]

_FIELD_MAP = {
    "plot id": "plot_id",
    "farmer": "farmer",
    "tree count": "tree_count",
    "amount": "amount",
    "currency": "currency",
    "date": "date",
    "bank ref": "bank_ref",
    "receipt url": "receipt_url",
    "notes": "notes",
    "submission source": "submission_source",
}
_LINE_RE = re.compile(r"^\s*-\s*([^:]+):\s*(.*)$")
_NUM_RE = re.compile(r"-?\d+(\.\d+)?")


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _now_sheet(tz: ZoneInfo) -> str:
    return datetime.now(tz).strftime("%m/%d/%Y %H:%M:%S")


def is_plot_financing(text: str) -> bool:
    """isPlotFinancingEvent_: the tag must OPEN the message, not merely be mentioned."""
    return str(text or "").lstrip().startswith(TAG)


@dataclass
class Event:
    plot_id: str = ""
    farmer: str = ""
    tree_count: str = ""
    amount: str = ""
    currency: str = ""
    date: str = ""
    bank_ref: str = ""
    receipt_url: str = ""
    notes: str = ""
    submission_source: str = ""


def parse(text: str) -> Event:
    """pfParseText_: every '- key: value' line; unknown keys ignored; last one wins."""
    event = Event()
    for line in str(text or "").split("\n"):
        match = _LINE_RE.match(line)
        if not match:
            continue
        attr = _FIELD_MAP.get(match.group(1).strip().lower())
        if attr:
            setattr(event, attr, match.group(2).strip())
    return event


def num(value) -> str:
    """pfNum_: drop commas, take the first number in the string; '' when there is none."""
    s = str("" if value is None else value).replace(",", "").strip()
    match = _NUM_RE.search(s)
    return match.group(0) if match else ""


def _number(s: str) -> float | int:
    f = float(s)
    return int(f) if f.is_integer() else f


@dataclass
class Leg:
    amount: float | int
    literal: str
    kind: str
    is_revenue: str
    contributor: str


def compute_legs(event: Event) -> list[Leg]:
    """pfComputeLegs_: [] unless amount and tree count are > 0 and a currency is given."""
    currency = event.currency.strip()
    amount_s, trees_s = num(event.amount), num(event.tree_count)
    if not currency or not amount_s or not trees_s:
        return []
    amount, trees = _number(amount_s), _number(trees_s)
    if amount <= 0 or trees <= 0:
        return []
    who = event.farmer.strip()
    return [
        Leg(-amount, currency, "cash", CASH_IS_REVENUE, who),
        Leg(trees, PLANTED_UNASSIGNED, "inventory", INVENTORY_IS_REVENUE, who),
    ]


def description(event: Event) -> str:
    return f"{TAG} {event.bank_ref} - plot {event.plot_id}"


@dataclass
class Plan:
    event: Event
    status: str = STATUS_NOT_BOOKED
    reason: str = ""
    plot_row: int | None = None
    registry_farmer: str = ""
    legs: list[Leg] = field(default_factory=list)
    ledger_rows: list[list] = field(default_factory=list)
    seed: str = ""  # SEEDED | ALREADY_SET | MISMATCH_EXISTING | NO_FARMER_IN_EVENT
    tracking_row: list = field(default_factory=list)


def resolve_plot(plot_id: str, rows: list) -> tuple[int, str] | None:
    """pfResolvePlotRow_: (1-based row, col T farmer) of the first exact col A match."""
    want = str(plot_id or "").strip()
    if not want:
        return None
    for i in range(1, len(rows)):
        if _cell(rows[i], PLOTS_PLOT_ID_COL) == want:
            return i + 1, _cell(rows[i], PLOTS_FARMER_COL)
    return None


def seed_decision(registry_farmer: str, event_farmer: str) -> str:
    """pfSeedPlotFarmer_'s branch, without the write."""
    name = event_farmer.strip()
    if not name:
        return "NO_FARMER_IN_EVENT"
    if registry_farmer:
        return "ALREADY_SET" if registry_farmer == name else "MISMATCH_EXISTING"
    return "SEEDED"


def build_plan(
    event: Event,
    plots: list,
    now: str,
    update_id: str,
    message_id: str,
    tracked_at: str | None = None,
) -> Plan:
    """Pure: everything the event would write, in GAS order.

    ``now`` stamps the ledger legs; ``tracked_at`` (default ``now``) the tracking row --
    the two workbooks sit in different time zones.
    """
    plan = Plan(event=event)
    hit = resolve_plot(event.plot_id, plots)
    if hit is None:
        plan.reason = REASON_PLOT_NOT_FOUND
    else:
        plan.plot_row, plan.registry_farmer = hit
        plan.legs = compute_legs(event)
        if not plan.legs:
            plan.reason = REASON_BAD_INPUT
        else:
            plan.status = STATUS_BOOKED
            desc = description(event)
            plan.ledger_rows = [
                [now, desc, leg.contributor, leg.amount, leg.literal, "", leg.is_revenue]
                for leg in plan.legs
            ]
            plan.seed = seed_decision(plan.registry_farmer, event.farmer)
            if plan.seed == "MISMATCH_EXISTING":
                logger.warning(
                    "plot_financing: plot %s registry farmer differs from the event's; "
                    "booked under the event's farmer, registry left unchanged (as GAS)",
                    event.plot_id,
                )
    plan.tracking_row = [
        tracked_at or now,
        update_id,
        message_id,
        event.plot_id,
        event.farmer,
        num(event.tree_count),
        num(event.amount),
        event.currency,
        event.bank_ref,
        event.receipt_url,
        plan.status,
        plan.reason,
    ]
    return plan


def _plots() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(PLOTS_TAB)}!A:T") or []


def _ensure_tracking_tab() -> None:
    """pfEnsureTrackingTab_ (header row only; the tab exists on the ops workbook)."""
    got = sheets.get_values(OPS_SHEET_ID, f"{_q(TRACKING_TAB)}!A1:L1") or []
    if not got or not any(str(c).strip() for c in got[0]):
        sheets.append_row_raw(OPS_SHEET_ID, f"{_q(TRACKING_TAB)}!A:L", TRACKING_HEADERS)


def _tracked_update_ids() -> set[str]:
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(TRACKING_TAB)}!B2:B") or []
    return {_cell(r, 0) for r in rows if _cell(r, 0)}


def _chat_log_tail() -> tuple[int, list, list]:
    """(first row number, col A values, col R values) of the cron's last-200-row window."""
    col_a, col_r = sheets.batch_get(
        OPS_SHEET_ID, [f"{_q(CHAT_LOGS_TAB)}!A:A", f"{_q(CHAT_LOGS_TAB)}!R:R"]
    )
    start = max(1, len(col_a) - SCAN_BATCH)
    return start + 1, col_a[start:], col_r[start:]


def claim(meta: IntakeMeta) -> None:
    """Nothing to write: the route stamps ``intake_marker`` on the intake row itself."""
    if not is_plot_financing(meta.text):
        raise NotApplicable("tag does not open the message")


def release(meta: IntakeMeta) -> None:
    """Blank col R of the intake row so the Apps Script cron books the event."""
    first, col_a, col_r = _chat_log_tail()
    for i, a in enumerate(col_a):
        if _cell(a, 0) == meta.update_id:
            if _cell(col_r[i] if i < len(col_r) else [], 0) == PROCESSED_MARKER:
                sheets.update_cell_raw(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!R{first + i}", "")
            return
    logger.warning("plot_financing: no intake row to release for %s", meta.update_id)


def open_claims() -> list[str]:
    """KAN-312: Edgar-stamped intake rows (col R marker) that have no tracking row yet."""
    first, col_a, col_r = _chat_log_tail()
    tracked = _tracked_update_ids()
    out = []
    for i, a in enumerate(col_a):
        update_id = _cell(a, 0)
        marked = _cell(col_r[i] if i < len(col_r) else [], 0) == PROCESSED_MARKER
        if marked and update_id.startswith("Edgar_") and update_id not in tracked:
            out.append(update_id)
    return out


def handle(ctx: NativeContext) -> Plan:
    if not is_plot_financing(ctx.text):
        raise NotApplicable("tag does not open the message")
    meta = ctx.intake
    plan = build_plan(
        parse(ctx.text),
        _plots(),
        _now_sheet(LEDGER_TZ),
        meta.update_id if meta else "",
        meta.message_id if meta else "",
        _now_sheet(OPS_TZ),
    )
    if ctx.dry_run:
        return plan
    if meta is None:
        raise RuntimeError("plot_financing: on-mode run without a claimed intake row")
    if meta.update_id in _tracked_update_ids():
        logger.info("plot_financing: %s already tracked -- not booking twice", meta.update_id)
        return plan
    if plan.ledger_rows:
        # Raises before money moves -> the runner releases col R to the cron.
        response = sheets.append_rows(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:G", plan.ledger_rows)
        landed = sheets.appended_rows(response)
        logger.info("plot_financing: %s booked on offchain rows %s", meta.update_id, landed)
    # From here the money has moved: log failures, never raise (a release would re-book).
    if plan.seed == "SEEDED":
        try:
            sheets.update_cell(
                OPS_SHEET_ID, f"{_q(PLOTS_TAB)}!T{plan.plot_row}", plan.event.farmer.strip()
            )
        except Exception as exc:
            plan.seed = "SEED_ERROR"
            logger.error("plot_financing: farmer seed failed (%s)", type(exc).__name__)
    try:
        _ensure_tracking_tab()
        sheets.append_row(OPS_SHEET_ID, f"{_q(TRACKING_TAB)}!A:L", plan.tracking_row)
    except Exception as exc:
        logger.error(
            "plot_financing: tracking row for %s not written (%s) -- add it by hand",
            meta.update_id,
            type(exc).__name__,
        )
    return plan


def dedupe_key(text: str) -> str:
    event = parse(text)
    return f"{event.plot_id}|{event.bank_ref}" if event.plot_id else ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
        intake_marker=PROCESSED_MARKER,
    )
)
