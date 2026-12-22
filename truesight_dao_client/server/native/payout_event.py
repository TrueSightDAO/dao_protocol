#!/usr/bin/env python3
"""[PAYOUT EVENT] native in Edgar (KAN-287).

Port of ``tokenomics/google_app_scripts/1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT/
process_payout_event_telegram_logs.js`` (``processPayoutEventsFromTelegramChatLogs``).

A ``[PAYOUT EVENT]`` is the RECEIPT of an outbound PIX transfer to a planter. Per event:

  1. dedupe: an update id already on the Tier-1 ``payouts`` tab (ops workbook) is done;
     no ``bank_ref`` -> a ``REJECTED_MISSING_BANK_REF`` Tier-1 row and nothing else; a
     ``(bank_ref, tree_planting_id)`` pair already on Tier-1 -> a retry of the same
     transfer, nothing written;
  2. SunMint settlement legs (``fpeBookLedger_``) when the event names a tree: resolve the
     'SunMint Tree Planting' row (col D = tree id), its Linked QR (col R), the QR's own ledger
     ('Agroverse QR codes' col C; 'Shipment Ledger Listing' L -> AB for a managed one), then
     book one of three leg shapes (``compute_legs``), with a leading +1 'Cacao Tree - To Be
     Paid For' for a CFR tree whose liability was never accrued;
  3. the Tier-1 row (15 cols) on ``payouts``; for a CFR payout also the Tier-2 row (17 cols)
     on ``payout events`` in the PRIVATE ``cfr program`` workbook;
  4. Telegram Chat Logs col R = ``PROCESSED:PAYOUT_EVENT``.

The col R marker rides on the intake row via ``FlowSpec.intake_marker`` (KAN-288), so the
hourly cron never sees an Edgar-claimed row unmarked. A CFR event is only claimed when the
private workbook is configured (``CFR_PROGRAM_SPREADSHEET_ID``); otherwise the claim refuses
and Apps Script keeps the event.

Deliberate differences from GAS, all fail-safe:

* parsing stops at the '--------' signature terminator. GAS folds the signature lines into
  the last field (104 live ``submission_source`` cells carry 'My Digital Signature: ...');
  KAN-286 made the same call;
* the main-ledger legs go out in ONE ``values.append``. A read or write failure before any
  money moves raises, so the runner releases col R and the cron books the event. After money
  moves nothing raises: a managed leg that landed with the main append failing is recorded
  exactly as GAS does (``LEDGER_NOT_BOOKED`` / ``PARTIAL_WRITE_1_OF_N``);
* the shadow (dry-run) plan masks ``bank_ref``.

Authorization: none beyond a verified signature, as in GAS (the DApp form is governor-facing).
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register, managed_ledger_key

logger = logging.getLogger("dao_protocol.native.payout_event")

FLOW = "payout_event"
TAG = "[PAYOUT EVENT]"
GAS_ACTION = "processPayoutEventsFromTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
PRIVATE_SHEET_ENV = "CFR_PROGRAM_SPREADSHEET_ID"

CHAT_LOGS_TAB = "Telegram Chat Logs"
TIER1_TAB = "payouts"
TIER2_TAB = "payout events"
OFFCHAIN_TAB = "offchain transactions"
MANAGED_TAB = "Transactions"
QR_TAB = "Agroverse QR codes"
LISTING_TAB = "Shipment Ledger Listing"
SUNMINT_TAB = "SunMint Tree Planting"

PROCESSED_MARKER = "PROCESSED:PAYOUT_EVENT"
SCAN_BATCH = 200
CFR_SLUG = "crf-anapu"
CFR_HOST = "cfr.truesight.me"
CFR_PROGRAM_ACCOUNT = "CFR Anapu Farmer Payouts"
DEFAULT_CURRENCY = "BRL"
UNLINKED_RECIPIENT = "unlinked_recipient"
UNLINKED_TREES = "unlinked"

TO_BE_PAID = "Cacao Tree - To Be Paid For"
PLANTED_UNASSIGNED = "Cacao Tree Planted - Unassigned"
MAIN_LEDGER_URLS = ("https://agroverse.shop/agl4", "https://truesight.me/sunmint/main")
CASH_IS_REVENUE = ""
INVENTORY_IS_REVENUE = "N"

SUNMINT_TREE_ID_COL = 3  # D
SUNMINT_LINKED_QR_COL = 17  # R
QR_LEDGER_URL_COL = 2  # C
LISTING_URL_COL = 11  # L
LISTING_RESOLVED_COL = 27  # AB

LEDGER_TZ = ZoneInfo("America/Los_Angeles")

TIER1_HEADERS = [
    "created_at_utc",
    "telegram_update_id",
    "program_slug",
    "submission_source",
    "recipient_pk_hash",
    "amount",
    "currency",
    "tree_planting_id",
    "bank_ref_type",
    "bank_ref",
    "paid_at",
    "receipt_url",
    "status",
    "supersedes_row",
    "error_message",
]
TIER2_HEADERS = TIER1_HEADERS + ["cohort", "student_ref"]

_ALIASES = {
    "program": "program_slug",
    "planting_identity_pk_hash": "recipient_pk_hash",
    "tree_planting_ids": "tree_planting_id",
    "trees": "tree_planting_id",
}
_LABEL_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-()]*):\s*(.*)$")
_JS_NUMBER_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_SHEET_ID_RE = re.compile(r"/d/([a-zA-Z0-9_-]+)")


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _now_iso() -> str:
    """GAS ``new Date().toISOString()``: millisecond precision, Z suffix."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _now_in(tz: ZoneInfo) -> str:
    return datetime.now(tz).strftime("%m/%d/%Y %H:%M:%S")


# --- parse ---------------------------------------------------------------------------------


def is_payout_event(text: str) -> bool:
    """isPayoutEvent_: the tag opens the first non-empty line."""
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip().startswith(TAG)
    return False


def norm_key(key: str) -> str:
    """payoutEventNormKey_."""
    k = re.sub(r"[^a-z0-9]+", "_", str(key or "").lower()).strip("_")
    return _ALIASES.get(k, k)


def parse(text: str) -> dict[str, str]:
    """parsePayoutEventText_, stopping at the '--------' signature terminator."""
    result: dict[str, str] = {}
    last_key = None
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith(TAG):
            continue
        if line == "--------":
            break
        is_field = line.startswith("-")
        match = _LABEL_RE.match(line[1:].strip()) if is_field else None
        if match:
            last_key = norm_key(match.group(1))
            result[last_key] = match.group(2).strip()
        elif last_key:
            result[last_key] = (result[last_key] + " " if result[last_key] else "") + line
    return result


def clean(value) -> str:
    """payoutEventCleanValue_."""
    s = str("" if value is None else value).strip()
    if re.fullmatch(r"\(pending governor assignment\)", s, re.I) or re.fullmatch(r"n/a", s, re.I):
        return ""
    return s


def normalise_tree_ids(raw) -> str:
    """payoutEventNormaliseTreeIds_: split on , ; newline; dedupe in order; ', '-joined."""
    out: list[str] = []
    for part in re.split(r"[,\n;]+", str("" if raw is None else raw).strip()):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return ", ".join(out)


def is_cfr(program_slug: str, submission_source: str) -> bool:
    """payoutEventIsCfr_."""
    if str(program_slug or "").strip().lower() == CFR_SLUG:
        return True
    src = str(submission_source or "").strip().lower()
    if not src:
        return False
    match = re.match(r"^[a-z][a-z0-9+.-]*://([^/?#]+)", src)
    host = match.group(1) if match else re.sub(r"[/?#].*$", "", src)
    return re.sub(r":\d+$", "", host) == CFR_HOST


def dedup_key(bank_ref: str, tree_ids: str) -> str:
    """payoutEventDedupKey_."""
    return str(bank_ref or "").strip() + "\0" + normalise_tree_ids(tree_ids)


def js_number(value) -> float:
    """JavaScript ``Number(x)`` for the shapes a payload carries ('' is 0; junk is NaN)."""
    s = str("" if value is None else value).strip()
    if not s:
        return 0.0
    return float(s) if _JS_NUMBER_RE.match(s) else float("nan")


def _num(f: float) -> float | int:
    return int(f) if f.is_integer() else f


@dataclass
class Payout:
    """The ``base`` object GAS builds for one event."""

    created_at_utc: str = ""
    telegram_update_id: str = ""
    telegram_message_id: str = ""
    program_slug: str = ""
    submission_source: str = ""
    recipient_pk_hash: str = ""
    amount: str = ""
    currency: str = ""
    tree_planting_id: str = ""
    bank_ref_type: str = ""
    bank_ref: str = ""
    paid_at: str = ""
    receipt_url: str = ""
    status: str = ""
    supersedes_row: str = ""
    error_message: str = ""
    cohort: str = ""
    student_ref: str = ""

    @property
    def cfr(self) -> bool:
        return is_cfr(self.program_slug, self.submission_source)

    def row(self, tier2: bool = False) -> list[str]:
        """payoutEventBuildRow_."""
        cells = [str(getattr(self, h)) for h in TIER1_HEADERS]
        return cells + [self.cohort, self.student_ref] if tier2 else cells


def build_payout(fields: dict, created_at: str, update_id: str, message_id: str) -> Payout:
    return Payout(
        created_at_utc=created_at,
        telegram_update_id=update_id,
        telegram_message_id=message_id,
        program_slug=clean(fields.get("program_slug") or fields.get("program")),
        submission_source=clean(fields.get("submission_source")),
        recipient_pk_hash=clean(fields.get("recipient_pk_hash"))
        or clean(fields.get("recipient"))
        or UNLINKED_RECIPIENT,
        amount=clean(fields.get("amount")),
        currency=clean(fields.get("currency")) or DEFAULT_CURRENCY,
        tree_planting_id=normalise_tree_ids(fields.get("tree_planting_id")) or UNLINKED_TREES,
        bank_ref_type=clean(fields.get("bank_ref_type")),
        bank_ref=clean(fields.get("bank_ref")),
        paid_at=clean(fields.get("paid_at")),
        receipt_url=clean(fields.get("receipt_url")),
        status=clean(fields.get("status")) or "live",
        cohort=clean(fields.get("cohort")),
        student_ref=clean(fields.get("student_ref")),
    )


# --- legs ----------------------------------------------------------------------------------


@dataclass
class Leg:
    target: str  # 'main' | 'qr'
    amount: float | int
    literal: str
    kind: str
    is_revenue: str
    contributor: str


def compute_legs(
    amount_raw: str,
    currency: str,
    contributor: str,
    committed: bool,
    qr_ledger_is_main: bool,
    accrued: bool = True,
) -> list[Leg]:
    """fpeComputeLegs_ + fpeSettlementLegs_ (the SS0.11 leg shapes)."""
    amount = js_number(amount_raw)
    currency = str(currency or "").strip()
    who = str(contributor or "").strip()
    if amount != amount or not currency:  # NaN
        return []
    amt = _num(amount)

    def cash(target: str, value) -> Leg:
        return Leg(target, value, currency, "cash", CASH_IS_REVENUE, who)

    def inv(value, literal: str) -> Leg:
        return Leg("main", value, literal, "inventory", INVENTORY_IS_REVENUE, who)

    lead = [] if accrued else [inv(1, TO_BE_PAID)]
    if committed and qr_ledger_is_main:
        return lead + [cash("main", -amt), inv(-1, TO_BE_PAID)]
    if committed:
        return lead + [cash("qr", -amt), cash("main", amt), inv(-1, TO_BE_PAID)]
    return lead + [cash("main", -amt), inv(-1, TO_BE_PAID), inv(1, PLANTED_UNASSIGNED)]


def ledger_holder(p: Payout) -> str:
    """fpeLedgerHolder_."""
    return CFR_PROGRAM_ACCOUNT if p.cfr else p.recipient_pk_hash


def tree_is_accrued(tree_id: str, sunmint_row: int, descriptions: list[str] | None) -> bool:
    """fpeTreeIsAccrued_: a positive To Be Paid For names the tree id or its SunMint row."""
    if descriptions is None:
        return True
    marker = re.compile(rf"SunMint Tree Planting row {sunmint_row}(?!\d)")
    return any((tree_id and tree_id in d) or marker.search(d) for d in descriptions)


# --- reads ---------------------------------------------------------------------------------


def _sunmint_row(tree_id: str) -> tuple[int, str] | None:
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!A2:R") or []
    for i, row in enumerate(rows):
        if _cell(row, SUNMINT_TREE_ID_COL) == tree_id:
            return i + 2, _cell(row, SUNMINT_LINKED_QR_COL)
    return None


def _qr_ledger_url(qr_code: str) -> str:
    for row in sheets.get_values(MAIN_LEDGER_ID, f"{_q(QR_TAB)}!A2:C") or []:
        if _cell(row, 0) == qr_code:
            return _cell(row, QR_LEDGER_URL_COL)
    return ""


def _listing_spreadsheet_url(ledger_url: str) -> str:
    for row in sheets.get_values(MAIN_LEDGER_ID, f"{_q(LISTING_TAB)}!A2:AB") or []:
        if _cell(row, LISTING_URL_COL) == ledger_url:
            return _cell(row, LISTING_RESOLVED_COL)
    return ""


def _accrual_descriptions() -> list[str]:
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:E") or []
    out = []
    for row in rows:
        if _cell(row, 4) != TO_BE_PAID:
            continue
        if js_number(_cell(row, 3)) > 0:
            out.append(str(row[1]) if len(row) > 1 and row[1] is not None else "")
    return out


def _sheet_tz(spreadsheet_id: str) -> ZoneInfo:
    meta = (
        sheets.sheets_service(managed_ledger_key())
        .spreadsheets()
        .get(spreadsheetId=spreadsheet_id, fields="properties.timeZone")
        .execute()
    )
    return ZoneInfo(meta["properties"]["timeZone"])


# --- plan ----------------------------------------------------------------------------------


@dataclass
class Settlement:
    """fpeBookLedger_'s decision, before any write."""

    reason: str = ""  # '' = bookable
    tree_id: str = ""
    sunmint_row: int | None = None
    linked_qr: str = ""
    managed_ledger_id: str = ""
    accrued: bool = True
    legs: list[Leg] = field(default_factory=list)
    description: str = ""


def plan_settlement(p: Payout) -> Settlement:
    """Every read fpeBookLedger_ makes; raises on a read failure (nothing has moved)."""
    s = Settlement()
    ids = [t.strip() for t in p.tree_planting_id.split(",")]
    ids = [t for t in ids if t and t != UNLINKED_TREES]
    if not ids:
        s.reason = "NO_TREE_PLANTING_ID"
        return s
    hit = None
    for tree_id in ids:
        hit = _sunmint_row(tree_id)
        if hit:
            s.tree_id = tree_id
            break
    if hit is None:
        s.reason = "SUNMINT_ROW_NOT_FOUND"
        return s
    s.sunmint_row, s.linked_qr = hit
    committed = bool(s.linked_qr)
    is_main = False
    if committed:
        ledger_url = _qr_ledger_url(s.linked_qr)
        if not ledger_url:
            s.reason = "QR_LEDGER_UNRESOLVED"
            return s
        is_main = ledger_url in MAIN_LEDGER_URLS
        if not is_main:
            match = _SHEET_ID_RE.search(_listing_spreadsheet_url(ledger_url))
            if not match:
                s.reason = "QR_LEDGER_UNRESOLVED"
                return s
            s.managed_ledger_id = match.group(1)
    if p.cfr:
        s.accrued = tree_is_accrued(s.tree_id, s.sunmint_row, _accrual_descriptions())
    s.legs = compute_legs(p.amount, p.currency, ledger_holder(p), committed, is_main, s.accrued)
    if not s.legs:
        s.reason = "BAD_AMOUNT_OR_CURRENCY"
        return s
    s.description = f"[FARMER PAYMENT EVENT] {p.bank_ref} - tree {s.tree_id}"
    return s


@dataclass
class Plan:
    payout: Payout
    outcome: str = ""  # ALREADY_RECORDED | REJECTED | DUPLICATE | RECORDED
    settlement: Settlement | None = None
    tier1_row: list = field(default_factory=list)
    tier2_row: list = field(default_factory=list)
    main_rows: list = field(default_factory=list)
    managed_rows: list = field(default_factory=list)

    def masked(self) -> "Plan":
        """The shadow-log copy: bank_ref never leaves the box in a log line."""
        ref = self.payout.bank_ref
        if not ref:
            return self
        hidden = ref[:4] + "…"

        def scrub(rows: list) -> list:
            return [
                [str(c).replace(ref, hidden) if isinstance(c, str) else c for c in r] for r in rows
            ]

        return replace(
            self,
            payout=replace(self.payout, bank_ref=hidden),
            tier1_row=scrub([self.tier1_row])[0] if self.tier1_row else [],
            tier2_row=scrub([self.tier2_row])[0] if self.tier2_row else [],
            main_rows=scrub(self.main_rows),
            managed_rows=scrub(self.managed_rows),
            settlement=replace(self.settlement, description="")
            if self.settlement is not None
            else None,
        )


def _tier1_index() -> tuple[set[str], set[str]]:
    """(update ids, dedup keys) already on Tier-1 (payoutEventCollectBankRefs_)."""
    values = sheets.get_values(OPS_SHEET_ID, f"{_q(TIER1_TAB)}!A:O") or []
    if not values:
        return set(), set()
    header = [str(h or "").strip() for h in values[0]]
    b_idx = header.index("bank_ref") if "bank_ref" in header else None
    t_idx = header.index("tree_planting_id") if "tree_planting_id" in header else None
    ids, keys = set(), set()
    for row in values[1:]:
        if _cell(row, 1):
            ids.add(_cell(row, 1))
        if b_idx is not None and _cell(row, b_idx):
            keys.add(dedup_key(_cell(row, b_idx), _cell(row, t_idx) if t_idx is not None else ""))
    return ids, keys


def build_plan(p: Payout, seen_ids: set[str], seen_keys: set[str]) -> Plan:
    """The dedupe/reject decisions of the scan loop; the settlement is read lazily."""
    plan = Plan(payout=p)
    if p.telegram_update_id in seen_ids:
        plan.outcome = "ALREADY_RECORDED"
        return plan
    if not p.bank_ref:
        p.status = "REJECTED_MISSING_BANK_REF"
        p.error_message = (
            "No bank_ref (PIX E2E id / TXID) in the [PAYOUT EVENT]; cannot reconcile the transfer."
        )
        plan.outcome = "REJECTED"
        plan.tier1_row = p.row()
        return plan
    if dedup_key(p.bank_ref, p.tree_planting_id) in seen_keys:
        plan.outcome = "DUPLICATE"
        return plan
    plan.outcome = "RECORDED"
    return plan


def apply_settlement(plan: Plan, s: Settlement, main_now: str, managed_now: str) -> None:
    """Row shapes for the legs plus the status/error the Tier rows carry."""
    plan.settlement = s
    p = plan.payout
    if not s.reason:
        for leg in s.legs:
            if leg.target == "main":
                plan.main_rows.append(
                    [
                        main_now,
                        s.description,
                        leg.contributor,
                        leg.amount,
                        leg.literal,
                        "",
                        leg.is_revenue,
                    ]
                )
            else:
                plan.managed_rows.append(
                    [managed_now, s.description, leg.contributor, leg.amount, leg.literal, "Assets"]
                )
        p.status = "BOOKED"
    elif s.reason != "NO_TREE_PLANTING_ID":
        p.status = "LEDGER_NOT_BOOKED"
        p.error_message = f"SunMint settlement not booked: {s.reason}"
    _finish_rows(plan)


def _finish_rows(plan: Plan) -> None:
    plan.tier1_row = plan.payout.row()
    plan.tier2_row = plan.payout.row(tier2=True) if plan.payout.cfr else []


# --- I/O -----------------------------------------------------------------------------------


def _private_sheet_id() -> str:
    return os.environ.get(PRIVATE_SHEET_ENV, "").strip()


def _chat_log_tail() -> tuple[int, list, list]:
    col_a, col_r = sheets.batch_get(
        OPS_SHEET_ID, [f"{_q(CHAT_LOGS_TAB)}!A:A", f"{_q(CHAT_LOGS_TAB)}!R:R"]
    )
    start = max(1, len(col_a) - SCAN_BATCH)
    return start + 1, col_a[start:], col_r[start:]


def _key_for(spreadsheet_id: str) -> str | None:
    """The private workbook is shared with the ledger-manager SA only (KAN-287)."""
    return managed_ledger_key() if spreadsheet_id == _private_sheet_id() else None


def _ensure_tab(spreadsheet_id: str, tab: str, headers: list[str]) -> None:
    """payoutEventEnsureTab_ for an existing tab: write headers onto a blank row 1 only."""
    key = _key_for(spreadsheet_id)
    got = sheets.get_values(spreadsheet_id, f"{_q(tab)}!1:1", key_path=key) or []
    first = [str(c).strip() for c in (got[0] if got else [])]
    if not any(first):
        sheets.batch_update(
            spreadsheet_id, [{"range": f"{_q(tab)}!A1", "values": [headers]}], key_path=key
        )
    elif first[: len(headers)] != headers:
        raise RuntimeError(f"payout_event: {tab} row 1 is not the expected header row")


def claim(meta: IntakeMeta) -> None:
    """Writes nothing (the route stamps col R). Refuses what Apps Script must keep."""
    if not is_payout_event(meta.text):
        raise NotApplicable("tag does not open the message")
    fields = parse(meta.text)
    if is_cfr(
        clean(fields.get("program_slug") or fields.get("program")),
        clean(fields.get("submission_source")),
    ):
        if not _private_sheet_id():
            raise NotApplicable(f"CFR payout and {PRIVATE_SHEET_ENV} is not set")


def release(meta: IntakeMeta) -> None:
    """Blank col R of the intake row so the Apps Script cron handles the event."""
    first, col_a, col_r = _chat_log_tail()
    for i, a in enumerate(col_a):
        if _cell(a, 0) == meta.update_id:
            if _cell(col_r[i] if i < len(col_r) else [], 0) == PROCESSED_MARKER:
                sheets.update_cell_raw(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!R{first + i}", "")
            return
    logger.warning("payout_event: no intake row to release for %s", meta.update_id)


def open_claims() -> list[str]:
    """Edgar-stamped intake rows with no Tier-1 row (a DUPLICATE retry also lists here; the
    sweeper hands it to the cron, which marks it a duplicate and books nothing)."""
    first, col_a, col_r = _chat_log_tail()
    seen_ids, _ = _tier1_index()
    out = []
    for i, a in enumerate(col_a):
        update_id = _cell(a, 0)
        marked = _cell(col_r[i] if i < len(col_r) else [], 0) == PROCESSED_MARKER
        if marked and update_id.startswith("Edgar_") and update_id not in seen_ids:
            out.append(update_id)
    return out


def _write_legs(plan: Plan) -> None:
    """Managed leg first, then all main legs in one append. Raises only before money moves."""
    s = plan.settlement
    if plan.managed_rows:
        sheets.append_rows(
            s.managed_ledger_id,
            f"{_q(MANAGED_TAB)}!A:F",
            plan.managed_rows,
            key_path=managed_ledger_key(),
        )
    try:  # every leg shape carries at least one main leg
        sheets.append_rows(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:G", plan.main_rows)
    except Exception as exc:
        if not plan.managed_rows:
            raise
        written, total = len(plan.managed_rows), len(plan.managed_rows) + len(plan.main_rows)
        plan.payout.status = "LEDGER_NOT_BOOKED"
        plan.payout.error_message = (
            f"SunMint settlement not booked: PARTIAL_WRITE_{written}_OF_{total}"
        )
        _finish_rows(plan)
        logger.error(
            "payout_event: main legs failed after the managed leg (%s)", type(exc).__name__
        )


def handle(ctx: NativeContext) -> Plan:
    if not is_payout_event(ctx.text):
        raise NotApplicable("tag does not open the message")
    meta = ctx.intake
    if meta is None and not ctx.dry_run:
        raise RuntimeError("payout_event: on-mode run without a claimed intake row")
    payout = build_payout(
        parse(ctx.text), _now_iso(), meta.update_id if meta else "", meta.message_id if meta else ""
    )
    seen_ids, seen_keys = _tier1_index()
    plan = build_plan(payout, seen_ids, seen_keys)
    if plan.outcome == "RECORDED":
        settlement = plan_settlement(payout)
        managed_now = (
            _now_in(_sheet_tz(settlement.managed_ledger_id))
            if settlement.managed_ledger_id and not settlement.reason
            else ""
        )
        apply_settlement(plan, settlement, _now_in(LEDGER_TZ), managed_now)
    if ctx.dry_run:
        return plan.masked()
    if plan.outcome in ("ALREADY_RECORDED", "DUPLICATE"):
        logger.info("payout_event: %s %s -- nothing written", meta.update_id, plan.outcome)
        return plan
    if plan.tier2_row and not _private_sheet_id():
        raise RuntimeError(f"payout_event: CFR payout but {PRIVATE_SHEET_ENV} is not set")
    if plan.outcome == "RECORDED" and not plan.settlement.reason:
        _write_legs(plan)
    # The money (if any) has moved: from here log, never raise -- a release would re-book.
    try:
        _ensure_tab(OPS_SHEET_ID, TIER1_TAB, TIER1_HEADERS)
        sheets.append_row(OPS_SHEET_ID, f"{_q(TIER1_TAB)}!A:O", plan.tier1_row)
    except Exception as exc:
        logger.error(
            "payout_event: Tier-1 row for %s not written (%s)", meta.update_id, type(exc).__name__
        )
    if plan.tier2_row:
        try:
            _ensure_tab(_private_sheet_id(), TIER2_TAB, TIER2_HEADERS)
            sheets.append_row(
                _private_sheet_id(),
                f"{_q(TIER2_TAB)}!A:Q",
                plan.tier2_row,
                key_path=managed_ledger_key(),
            )
        except Exception as exc:
            logger.error(
                "payout_event: Tier-2 row for %s not written (%s)",
                meta.update_id,
                type(exc).__name__,
            )
    return plan


def dedupe_key(text: str) -> str:
    fields = parse(text)
    bank_ref = clean(fields.get("bank_ref"))
    if not bank_ref:
        return ""
    trees = normalise_tree_ids(fields.get("tree_planting_id")) or UNLINKED_TREES
    return dedup_key(bank_ref, trees).replace("\0", "|")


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
