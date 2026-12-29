#!/usr/bin/env python3
"""[ASSET RECEIPT EVENT] native in Edgar (KAN-305).

Port of ``tokenomics/google_app_scripts/asset_receipt_ingest/Code.gs``
``processAssetReceiptsFromTelegramChatLogs_`` (Code.gs:71). The GAS cron scans
'Telegram Chat Logs' col G for rows whose FIRST non-empty line carries the
[ASSET RECEIPT EVENT] tag, dedupes on Telegram Chat Logs col A (update_id)
against the 'Asset Receipts' audit tab -- ``loadKnownIds_`` (Code.gs:234), the
read is Code.gs:241 (``getRange(1, 1, lastRow, 7)``, col A is the key), the skip
is Code.gs:125 (``if (knownIds[updateId]) continue``) -- then, per event:

  1. creates a Currencies rate row (col A name, col B landed USD per unit)
     unless the currency is a "(Test ...)" currency -- the QA GUARD at
     Code.gs:178 skips the rate row and still writes the offchain leg;
  2. appends one POSITIVE leg to the main ledger's 'offchain transactions':
     A=now, B=description, C=fund handler, D=quantity, E=currency, G='N'
     (F left blank -- this is not a revenue row);
  3. writes the audit row that is also the dedupe key:
     [update_id, iso, currency, amount, fund_handler, offchain_row, status].

VALIDATION PRE-CHECK (new in this port; GAS never had it). A GAS ``setValues``
that fails data validation leaves a half-written A:B row and retries every run
(lesson 2026-12-21), so the target column's OWN DataValidation rule is read from
the sheet before anything is appended. Only a rule with ``strict == true`` can
reject a value; where strict is unset -- the live state of the main ledger's
'offchain transactions' cols C and E -- the write is allowed and an unrecognised
value is only logged as a warning. A strict rule that would reject the row
refuses the whole event with a 'REFUSED: ...' audit row and no ledger leg.

The last two GAS extras are ported here too: ``fillEmptyCurrencyCells_`` (fill an
existing Currencies row's EMPTY col D / col E from the receipt's Product Image /
Landing Page labels, never clobbering) and ``sortCurrencies_`` (re-sort the tab by
col A after a new rate row). The sort goes through the Sheets grid
``sortRange`` request, never a values rewrite -- the tab carries 53 ``=`` formulas in
col B that a values round-trip would freeze into numbers.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..config import get_settings
from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, register

logger = logging.getLogger("dao_protocol.native.asset_receipt")

FLOW = "asset_receipt"
TAG = "[ASSET RECEIPT EVENT]"
GAS_ACTION = "processAssetReceiptsFromTelegramChatLogs"

# Code.gs:36-41
OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CHAT_LOGS_TAB = "Telegram Chat Logs"
AUDIT_TAB = "Asset Receipts"
CURRENCIES_TAB = "Currencies"
OFFCHAIN_TAB = "offchain transactions"

# Code.gs fillEmptyCurrencyCells_: receipt label -> Currencies column number.
CURRENCIES_FILL_COLUMNS: tuple[tuple[str, int], ...] = (
    ("product_image", 4),  # D  Product Image
    ("landing_page", 5),  # E  landing_page
)

CLAIMED_MARK = "CLAIMED: Edgar native (KAN-305)"
RELEASED_MARK = "RELEASED to Apps Script (KAN-305)"

AUDIT_HEADERS = [
    "Telegram Update ID",
    "Timestamp",
    "Currency",
    "Amount",
    "Fund Handler",
    "Offchain Row",
    "Status",
]

TEST_CURRENCY_RE = re.compile(r"(\(test| test | test$)", re.IGNORECASE)
LABEL_RE = re.compile(r"^-\s*([A-Za-z][A-Za-z0-9_\s()/-]*):\s*(.*)$")
_AMOUNT_RE = re.compile(r"[\d.]+")
LANDED_COST_RE = re.compile(r"landed cost[^0-9]*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
CONTINUATION_RE = re.compile(r"^\s{2,}\S")


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def first_non_empty_line(text: str) -> str:
    """The tag is anchored to the first non-empty line (Code.gs:~136).

    A bare substring search anywhere in the text false-matches e.g.
    [CONTRIBUTION EVENT] rows that merely mention the tag in prose.
    """
    for line in str(text or "").split("\n"):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def is_asset_receipt(text: str) -> bool:
    return TAG in first_non_empty_line(text)


@dataclass
class Event:
    """One parsed submission; mirrors parseAssetReceiptFields_ (Code.gs)."""

    currency: str = ""
    amount_raw: str = ""
    description: str = ""
    fund_handler: str = ""
    product_image: str = ""
    landing_page: str = ""

    @property
    def quantity(self) -> float | None:
        """Event 'Amount' is the QUANTITY of units received, not a USD price."""
        if not self.amount_raw:
            return None
        try:
            return float(self.amount_raw)
        except ValueError:
            return None


def parse(text: str) -> Event:
    """parseAssetReceiptFields_: label lines before the '--------' signature block."""
    event = Event()
    body = str(text or "").split("--------")[0]
    lines = body.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or TAG in line:
            continue
        match = LABEL_RE.match(line)
        if not match:
            continue
        label = match.group(1).strip().lower()
        value = match.group(2).strip()
        if label == "currency":
            event.currency = value
        elif label == "amount":
            found = _AMOUNT_RE.search(value)
            event.amount_raw = found.group(0) if found else value
        elif label == "description":
            parts = [value]
            while i < len(lines) and CONTINUATION_RE.match(lines[i]):
                parts.append(lines[i].strip())
                i += 1
            event.description = "\n".join(parts)
        elif label == "fund handler":
            event.fund_handler = value
        elif label == "product image":
            event.product_image = value
        elif label == "landing page":
            event.landing_page = value
    return event


def is_test_currency(name: str) -> bool:
    """QA GUARD (Code.gs:178): a (Test ...) currency never gets a rate row."""
    return bool(TEST_CURRENCY_RE.search(str(name or "")))


def parse_landed_cost_from_description(text: str) -> float | None:
    match = LANDED_COST_RE.search(str(text or ""))
    return float(match.group(1)) if match else None


CONTRIBUTION_TAG = "[CONTRIBUTION EVENT]"


def parse_contribution_fields(text: str) -> dict[str, str | None]:
    """Minimal [CONTRIBUTION EVENT] parse -- Code.gs ``parseContributionFields_``.

    Only a USD-typed contribution pairs with an asset receipt. Edgar renders the field
    as "Contributor(s):", so the parenthesised label is normalised to 'contributors'
    before matching -- otherwise the lookup never fires against live log rows.
    """
    contributor: str | None = None
    amount: str | None = None
    for line in str(text or "").split("--------")[0].split("\n"):
        line = line.strip()
        if not line:
            continue
        match = LABEL_RE.match(line)
        if not match:
            continue
        label = match.group(1).strip().lower().replace("(", "").replace(")", "")
        value = match.group(2).strip()
        if label == "type" and "usd" not in value.lower():
            return {"contributor": contributor, "amount": amount}
        if label == "contributors":
            contributor = value
        elif label == "amount":
            found = _AMOUNT_RE.search(value)
            amount = found.group(0) if found else value
    return {"contributor": contributor, "amount": amount}


def _usd_amount(raw: object) -> float | None:
    """``Math.abs(parseFloat(...))`` over the extracted number, or None when unusable."""
    found = _AMOUNT_RE.search(str(raw or ""))
    if not found:
        return None
    try:
        return abs(float(found.group(0)))
    except ValueError:
        return None


def _chat_log_rows() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A:G") or []


def _event_row_index(rows: list, update_id: str) -> int | None:
    """0-based index of this submission's Telegram Chat Logs row (row 2 onward)."""
    want = str(update_id or "").strip()
    if not want:
        return None
    for i, row in enumerate(rows):
        if i and _cell(row, 0) == want:
            return i
    return None


def find_paired_contribution_unit_cost(
    update_id: str, fund_handler: str, quantity: float
) -> float | None:
    """Code.gs ``findPairedContributionUnitCost_`` (:340-352).

    Scan the Telegram Chat Logs rows BEFORE this event's row, backwards, for the nearest
    [CONTRIBUTION EVENT] whose Contributor matches the fund handler. The contribution
    carries the total USD spent, so unit cost = |USD| / quantity. None when nothing
    pairs -- the caller then falls back to the landed cost, then the raw amount.
    """
    if not fund_handler or not quantity or quantity <= 0:
        return None
    rows = _chat_log_rows()
    start = _event_row_index(rows, update_id)
    if start is None:
        return None
    handler = str(fund_handler).casefold()
    for j in range(start - 1, 0, -1):
        text = _cell(rows[j], 6)
        if CONTRIBUTION_TAG not in text:
            continue
        fields = parse_contribution_fields(text)
        if handler not in str(fields.get("contributor") or "").casefold():
            continue
        usd = _usd_amount(fields.get("amount"))
        if usd is None or usd <= 0:
            continue
        return usd / quantity
    return None


def unit_cost_for(update_id: str, event: Event, quantity: float) -> float:
    """Code.gs:164-171 -- the paired contribution first, then the landed cost embedded in
    the description, then the raw amount."""
    paired = find_paired_contribution_unit_cost(update_id, event.fund_handler, quantity)
    if paired:
        return paired
    return parse_landed_cost_from_description(event.description) or quantity


def _audit_rows() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(AUDIT_TAB)}!A:G") or []


def known_update_ids() -> set[str]:
    """The GAS dedupe set: 'Asset Receipts' col A, header row skipped."""
    return {_cell(row, 0) for i, row in enumerate(_audit_rows()) if i and _cell(row, 0)}


def audit_row_for(update_id: str) -> int | None:
    """1-based sheet row of the audit entry for ``update_id``, or None."""
    want = str(update_id or "").strip()
    if not want:
        return None
    for i, row in enumerate(_audit_rows()):
        if i and _cell(row, 0) == want:
            return i + 1
    return None


def _tab_rows(tab: str) -> list:
    return sheets.get_values(MAIN_LEDGER_ID, f"{_q(tab)}!A:Z") or []


def currency_row_index(currency: str) -> int | None:
    """1-based Currencies row whose col A is EXACTLY ``currency`` (Code.gs:293).

    Exact trimmed match, header skipped -- GAS's findCurrencyRow_ does not case-fold,
    and neither does this (a renamed currency is a NEW currency, not the old row).
    """
    want = str(currency or "").strip()
    if not want:
        return None
    for i, row in enumerate(_tab_rows(CURRENCIES_TAB)):
        if i and _cell(row, 0) == want:
            return i + 1
    return None


def _col_letter(index: int) -> str:
    """1-based column number -> sheet letter (1 -> A, 27 -> AA)."""
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _last_used_col(row: list) -> int:
    """1-based index of the row's last non-empty cell (1 when the row is blank)."""
    for idx in range(len(row) - 1, -1, -1):
        if _cell(row, idx):
            return idx + 1
    return 1


def fill_empty_currency_cells(event: Event, row: int) -> dict[int, str]:
    """Code.gs ``fillEmptyCurrencyCells_`` (:314) -- fill EMPTY col D / col E only.

    Runs against an EXISTING Currencies row (the GAS cron runs as owner and can write
    the protected area legitimately); a populated cell is never overwritten. A skipped
    column is deliberately silent -- only writes are logged.
    """
    if not row:
        return {}
    wanted = [
        (col, str(getattr(event, field_name) or "").strip())
        for field_name, col in CURRENCIES_FILL_COLUMNS
    ]
    wanted = [(col, value) for col, value in wanted if value]
    if not wanted:
        return {}
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CURRENCIES_TAB)}!A{row}:E{row}") or []
    existing = rows[0] if rows else []
    return {col: value for col, value in wanted if not _cell(existing, col - 1)}


def sort_currencies() -> int:
    """Code.gs ``sortCurrencies_`` (:303) -- re-sort the Currencies block by col A.

    The sort goes through the Sheets grid ``sortRange`` request (``sheets.sort_range``),
    NEVER a values round-trip: the live tab carries 53 ``=`` formulas in col B (Price in
    USD), and writing rendered values back with USER_ENTERED would freeze every one of
    them into a number. ``sortRange`` moves the cells themselves -- what GAS's
    ``range.sort(1)`` does.

    Returns the number of rows in the sorted block (0 = already ordered, nothing written).
    Trailing blank rows are not part of the block (GAS's getLastRow() excludes them).
    """
    block = list(_tab_rows(CURRENCIES_TAB)[1:])
    while block and not any(_cell(block[-1], i) for i in range(len(block[-1]))):
        block.pop()
    if len(block) < 2:
        return 0
    ordered = sorted(block, key=lambda row: (_cell(row, 0).casefold(), _cell(row, 0)))
    if ordered == block:
        return 0
    sheets.sort_range(
        MAIN_LEDGER_ID,
        CURRENCIES_TAB,
        start_row_index=1,
        end_row_index=1 + len(block),
        end_column_index=max(_last_used_col(row) for row in block),
        key_path=get_settings().google_sa_json_ledger,
    )
    return len(block)


def _fill_payload(row: int, cells: dict[int, str]) -> list[dict]:
    """One batch_update item per cell -- a single round trip for the whole fill."""
    return [
        {"range": f"{_q(CURRENCIES_TAB)}!{_col_letter(col)}{row}", "values": [[value]]}
        for col, value in sorted(cells.items())
    ]


# ------------------------------------------ ledger append eligibility (2026-12-21 lesson)
# A GAS setValues that fails data validation leaves a HALF-WRITTEN A:B row and retries on
# every run, so the native writer asks the target column's own DataValidation rule whether
# the row it is about to append will be accepted.
#
# ONLY a rule with strict == true can reject a value. Where strict is unset -- the live
# state of the main ledger's 'offchain transactions' (col C -> 'Contributors contact
# information'!A4:A1218, col E -> Currencies!A2:A1006, verified 2026-12-21) -- Sheets
# accepts any value, so an unrecognised value is a LOGGED WARNING, not a refusal. The rule
# itself is read from the sheet: no allowlist is hardcoded here.
OFFCHAIN_LEG_COLUMNS: tuple[tuple[str, int, str], ...] = (
    ("fund_handler", 2, "C"),
    ("currency", 4, "E"),
)
_RANGE_REF_RE = re.compile(
    r"^=?\s*'?(?P<tab>[^'!]+)'?!\s*\$?(?P<c1>[A-Z]+)\$?(?P<r1>\d+)?"
    r"(?::\s*\$?(?P<c2>[A-Z]+)\$?(?P<r2>\d+)?)?\s*$"
)


def _extract_rule(resp: dict) -> dict:
    """The DataValidation of the single cell a spreadsheets.get(ranges=...) returns."""
    grid = ((resp or {}).get("sheets") or [{}])[0]
    data = (grid.get("data") or [{}])[0]
    row = (data.get("rowData") or [{}])[0]
    cell = (row.get("values") or [{}])[0]
    return cell.get("dataValidation") or {}


def validation_rules() -> dict[tuple[str, str, str], dict]:
    """Read each offchain-leg column's DataValidation rule from the LIVE sheet.

    Returns {(spreadsheet_id, tab, col_letter): rule}; ``strict`` decides refusal.
    """
    service = sheets.sheets_service()
    out: dict[tuple[str, str, str], dict] = {}
    for _, _, letter in OFFCHAIN_LEG_COLUMNS:
        resp = (
            service.spreadsheets()
            .get(
                spreadsheetId=MAIN_LEDGER_ID,
                ranges=[f"{_q(OFFCHAIN_TAB)}!{letter}1"],
                includeGridData=True,
                fields="sheets(data(rowData(values(dataValidation))))",
            )
            .execute()
        )
        out[(MAIN_LEDGER_ID, OFFCHAIN_TAB, letter)] = _extract_rule(resp)
    return out


def _rule_allowlist(spreadsheet_id: str, rule: dict, cache: dict) -> set[str] | None:
    """The values ``rule`` permits, or None when its condition cannot be resolved.

    ONE_OF_LIST carries the values inline; ONE_OF_RANGE carries a range reference whose
    cells are read from the sheet (cached across the two columns of one handle() call).
    """
    condition = rule.get("condition") or {}
    values = [(v or {}).get("userEnteredValue", "") for v in (condition.get("values") or [])]
    kind = condition.get("type")
    if kind == "ONE_OF_LIST":
        return {str(v).strip() for v in values if str(v).strip()}
    if kind != "ONE_OF_RANGE" or not values:
        return None
    match = _RANGE_REF_RE.match(str(values[0] or ""))
    if not match:
        return None
    tab = match.group("tab").strip()
    rng = f"{match.group('c1')}{match.group('r1') or ''}"
    if match.group("c2"):
        rng = f"{rng}:{match.group('c2')}{match.group('r2') or ''}"
    key = (spreadsheet_id, tab, rng)
    if key not in cache:
        rows = sheets.get_values(spreadsheet_id, f"{_q(tab)}!{rng}") or []
        cache[key] = {_cell(row, 0) for row in rows if _cell(row, 0)}
    return cache[key]


def leg_validation(event: Event, rules: dict | None = None) -> tuple[list[str], list[str]]:
    """(refusals, warnings) for the offchain leg that is about to be appended.

    A STRICT rule that does not list the value refuses the event -- nothing is written.
    A non-strict rule (the live state of both columns) only logs a warning.
    """
    table = validation_rules() if rules is None else rules
    refusals: list[str] = []
    warnings: list[str] = []
    cache: dict = {}
    for field_name, _, letter in OFFCHAIN_LEG_COLUMNS:
        value = str(getattr(event, field_name) or "").strip()
        if not value:
            continue
        rule = table.get((MAIN_LEDGER_ID, OFFCHAIN_TAB, letter)) or {}
        if not rule:
            continue
        allow = _rule_allowlist(MAIN_LEDGER_ID, rule, cache)
        if allow is not None and value in allow:
            continue
        where = f"'{OFFCHAIN_TAB}' col {letter}"
        if rule.get("strict"):
            refusals.append(
                f"{where}: {value!r} is not among the values the column's STRICT data "
                f"validation permits -- Sheets would reject the row (a failed setValues "
                f"leaves a half-written A:B row that retries every run), so the event is "
                f"refused before anything is written"
            )
        else:
            warnings.append(
                f"{where}: {value!r} is not in the column's data validation allowlist, but "
                f"the rule is not strict, so the write is allowed (warning only)"
            )
    return refusals, warnings


@dataclass
class Plan:
    """What one submission writes. Returned in every mode (shadow evidence)."""

    update_id: str = ""
    currency: str = ""
    amount_raw: str = ""
    fund_handler: str = ""
    description: str = ""
    quantity: float = 0.0
    unit_cost: float = 0.0
    outcome: str = ""
    reason: str = ""
    offchain_row_number: int = 0
    audit_row: list = field(default_factory=list)
    offchain_row: list = field(default_factory=list)
    currency_rate_row: list = field(default_factory=list)
    currency_sort: bool = False
    currency_fill_row: int = 0
    currency_fill_cells: dict = field(default_factory=dict)
    refused: list = field(default_factory=list)
    notes: list = field(default_factory=list)


def _audit(plan: Plan, now: str, status: str) -> list:
    return [
        plan.update_id,
        now,
        plan.currency,
        plan.amount_raw,
        plan.fund_handler,
        plan.offchain_row_number or "",
        status,
    ]


def _close(plan: Plan, now: str, status: str) -> Plan:
    plan.outcome = status
    plan.reason = status
    plan.audit_row = _audit(plan, now, status)
    return plan


def _next_offchain_row() -> int:
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:A") or []
    return len(rows) + 1


def build_plan(event: Event, update_id: str, now: str, rules: dict | None = None) -> Plan:
    """Decide, and describe every cell / leg, without writing anything."""
    plan = Plan(
        update_id=update_id,
        currency=event.currency,
        amount_raw=event.amount_raw,
        fund_handler=event.fund_handler,
        description=event.description or f"Asset receipt: {event.currency}",
    )
    if not event.currency or not event.amount_raw or not event.fund_handler:
        return _close(plan, now, "SKIPPED: missing fields")
    quantity = event.quantity
    if quantity is None or quantity <= 0:
        return _close(plan, now, "SKIPPED: invalid amount")
    plan.quantity = quantity
    refusals, warnings = leg_validation(event, rules)
    plan.notes.extend(warnings)
    if refusals:
        plan.outcome = "REFUSED"
        plan.reason = "; ".join(refusals)
        plan.refused.extend(refusals)
        plan.audit_row = _audit(plan, now, "REFUSED: " + plan.reason)
        return plan
    plan.unit_cost = unit_cost_for(update_id, event, quantity)
    currency_row = currency_row_index(event.currency)
    if is_test_currency(event.currency):
        plan.notes.append(
            f"QA GUARD: skipped Currencies rate row for test currency {event.currency!r}"
        )
    elif currency_row is None:
        plan.currency_rate_row = [event.currency, plan.unit_cost]
        plan.currency_sort = True  # Code.gs:185, right after the append
    else:
        plan.currency_fill_row = currency_row
        plan.currency_fill_cells = fill_empty_currency_cells(event, currency_row)
        for col in sorted(plan.currency_fill_cells):
            plan.notes.append(
                f"Currencies fill-through: wrote col {_col_letter(col)} on existing row "
                f"{currency_row}"
            )
    plan.offchain_row_number = _next_offchain_row()
    plan.offchain_row = [
        now,
        plan.description,
        event.fund_handler,
        quantity,
        event.currency,
        "",
        "N",
    ]
    plan.audit_row = _audit(plan, now, "OK")
    plan.outcome = "OK"
    return plan


def claim(meta: IntakeMeta) -> None:
    """Publish the cron's dedupe key (audit col A = update_id) before the leg."""
    update_id = str(meta.update_id or "").strip()
    if not update_id or audit_row_for(update_id) is not None:
        return
    sheets.append_row_raw(
        OPS_SHEET_ID,
        f"{_q(AUDIT_TAB)}!A:G",
        [update_id, _now_iso(), "", "", "", "", CLAIMED_MARK],
    )


def release(meta: IntakeMeta) -> None:
    """Blank col A so the Apps Script cron processes this submission instead."""
    row = audit_row_for(meta.update_id)
    if row is None:
        logger.warning("asset_receipt: no claim row to release for %s", meta.update_id)
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {"range": f"{_q(AUDIT_TAB)}!A{row}", "values": [[""]]},
            {"range": f"{_q(AUDIT_TAB)}!G{row}", "values": [[RELEASED_MARK]]},
        ],
    )


def _write_audit(plan: Plan) -> None:
    """Complete the claim row if there is one, else append a fresh audit row."""
    row = audit_row_for(plan.update_id) if plan.update_id else None
    if row is None:
        sheets.append_row_raw(OPS_SHEET_ID, f"{_q(AUDIT_TAB)}!A:G", plan.audit_row)
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [{"range": f"{_q(AUDIT_TAB)}!C{row}:G{row}", "values": [list(plan.audit_row[2:7])]}],
    )


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in ``on`` mode write it and close the claim row."""
    event = parse(ctx.text)
    update_id = ctx.intake.update_id if ctx.intake is not None else ""
    plan = build_plan(event, update_id, _now_iso())
    if ctx.dry_run:
        return plan
    if plan.audit_row:
        _write_audit(plan)
    if plan.currency_rate_row:
        sheets.append_row_raw(
            MAIN_LEDGER_ID,
            f"{_q(CURRENCIES_TAB)}!A:B",
            plan.currency_rate_row,
            key_path=get_settings().google_sa_json_ledger,
        )
    if plan.currency_sort:
        sort_currencies()
    if plan.currency_fill_cells:
        sheets.batch_update(
            MAIN_LEDGER_ID,
            _fill_payload(plan.currency_fill_row, plan.currency_fill_cells),
            key_path=get_settings().google_sa_json_ledger,
        )
    if plan.offchain_row:
        sheets.append_row_raw(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:G", plan.offchain_row)
    for note in plan.notes:
        logger.info("asset_receipt: %s", note)
    for refusal in plan.refused:
        logger.info("asset_receipt: REFUSED -- %s", refusal)
    return plan


def dedupe_key(text: str) -> str:
    event = parse(text)
    return "|".join(part for part in (event.currency, event.amount_raw, event.fund_handler) if part)


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        replaces_actions=(GAS_ACTION,),
    )
)
